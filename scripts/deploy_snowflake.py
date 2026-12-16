#!/usr/bin/env python3
import os
import re
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")

from datetime import datetime, timezone

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization
import snowflake.connector

from ordering import compute_deployment_order

ALLOWED_ENVS = {"QUA", "PRD"}

ENVIRONMENT_NAME = {"QUA": "QUA", "PRD": "PRD"}

REQUIRED_SECRETS = [
    "SNOWFLAKE_ACCOUNT",
    "SNOWFLAKE_USER",
    "SNOWFLAKE_PRIVATE_KEY",
    "SNOWFLAKE_ROLE",
    "SNOWFLAKE_WAREHOUSE",
]


def log(message: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] {message}")


def write_step_summary(markdown: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write(markdown)


def describe_snowflake_error(exc: Exception) -> str:
    parts = [f"{exc.__class__.__name__}: {exc}"]
    errno = getattr(exc, "errno", None)
    sqlstate = getattr(exc, "sqlstate", None)
    sfqid = getattr(exc, "sfqid", None)
    if errno is not None:
        parts.append(f"errno={errno}")
    if sqlstate:
        parts.append(f"sqlstate={sqlstate}")
    if sfqid:
        parts.append(f"query_id={sfqid} (cf. Snowflake > Query History)")
    return " | ".join(parts)

def load_private_key(pem: str, passphrase: str | None) -> bytes:
    key = serialization.load_pem_private_key(
        pem.encode("utf-8"),
        password=passphrase.encode("utf-8") if passphrase else None,
        backend=default_backend(),
    )
    return key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def force_target_env(sql: str, target_env: str) -> str:
    pattern = re.compile(r"(vEnv\s+varchar\s*:=\s*)'[^']*'", re.IGNORECASE)
    new_sql, count = pattern.subn(rf"\1'{target_env}'", sql, count=1)
    if count == 0:
        raise ValueError("Variable vEnv introuvable dans le script : déploiement refusé.")
    return new_sql


NON_PROD_PREFIX = "NP_"

WAREHOUSE_PATTERN = re.compile(r"(\bWAREHOUSE\s*=\s*)([A-Za-z0-9_:]+)", re.IGNORECASE)


def force_target_warehouse_env(sql: str, target_env: str) -> str:

    def repl(match: re.Match) -> str:
        clause, name = match.group(1), match.group(2)
        if name.startswith(":"):
            return match.group(0)
        bare = name[len(NON_PROD_PREFIX):] if name.upper().startswith(NON_PROD_PREFIX) else name
        new_name = bare if target_env == "PRD" else f"{NON_PROD_PREFIX}{bare}"
        return f"{clause}{new_name}"

    return WAREHOUSE_PATTERN.sub(repl, sql)


ARTIFACT_DIR = os.environ.get("DEPLOYMENT_ARTIFACT_DIR", "deployment_artifact")


def write_combined_deployment_file(
    target_env: str,
    order: list[str],
    reasons: list[str],
    sql_by_file: dict[str, str],
    results: list[tuple[str, bool, str]],
) -> str:
    os.makedirs(ARTIFACT_DIR, exist_ok=True)
    status_by_file = {f: ok for f, ok, _ in results}

    def status_label(f: str) -> str:
        if f not in status_by_file:
            return "PLANIFIÉ (pas encore exécuté)"
        return "OK" if status_by_file[f] else "ÉCHEC"

    banner_width = 70
    blocks = [
        f"-- Fichier de déploiement regroupé — cible {target_env}",
        f"-- Généré le {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"-- {len(order)} fichier(s), dans l'ordre de déploiement calculé "
        "(voir manifest.md pour le détail des dépendances).",
        "",
    ]
    for i, f in enumerate(order, start=1):
        blocks.append("-" * banner_width)
        blocks.append(f"-- [{i}/{len(order)}] {f}  ({status_label(f)})")
        blocks.append("-" * banner_width)
        blocks.append(sql_by_file.get(f, "-- (non généré : échec avant substitution)"))
        blocks.append("")

    out_path = os.path.join(ARTIFACT_DIR, f"deployment_{target_env}.sql")
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(blocks))

    manifest_lines = [
        f"# Déploiement {target_env}",
        "",
        "## Ordre de déploiement",
        "",
    ]
    mark_by_label = {"OK": "✅", "ÉCHEC": "❌", "PLANIFIÉ (pas encore exécuté)": "⏳"}
    for i, f in enumerate(order, start=1):
        mark = mark_by_label[status_label(f)]
        manifest_lines.append(f"{i}. {mark} `{f}`")
    manifest_lines += ["", "## Dépendances détectées", ""]
    manifest_lines += [f"- {r}" for r in reasons] or ["- (aucune)"]
    manifest_path = os.path.join(ARTIFACT_DIR, "manifest.md")
    with open(manifest_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(manifest_lines) + "\n")

    log(f"📦 Fichier de déploiement regroupé écrit : {out_path}")
    return out_path


def connect() -> snowflake.connector.SnowflakeConnection:
    private_key_der = load_private_key(
        os.environ["SNOWFLAKE_PRIVATE_KEY"],
        os.environ.get("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"),
    )
    return snowflake.connector.connect(
        account=os.environ["SNOWFLAKE_ACCOUNT"],
        user=os.environ["SNOWFLAKE_USER"],
        private_key=private_key_der,
        role=os.environ["SNOWFLAKE_ROLE"],
        warehouse=os.environ["SNOWFLAKE_WAREHOUSE"],
    )


def main(argv: list[str]) -> int:
    dry_run = "--dry-run" in argv
    argv = [a for a in argv if a != "--dry-run"]

    target_env = os.environ.get("TARGET_ENV", "")
    if target_env not in ALLOWED_ENVS:
        print(f"::error::TARGET_ENV invalide ou absent : '{target_env}' (attendu QUA ou PRD).")
        return 1

    if not dry_run:
        missing_secrets = [name for name in REQUIRED_SECRETS if not os.environ.get(name)]
        if missing_secrets:
            names = ", ".join(missing_secrets)
            env_name = ENVIRONMENT_NAME[target_env]
            log(f"❌ Secret(s) manquant(s) pour l'environnement {target_env} : {names}")
            print(
                f"::error title=Secrets manquants::L'Environment GitHub '{env_name}' n'a pas "
                f"(encore) ces secrets configurés : {names}. Voir README.md section 3.1 "
                "(Environment secrets)."
            )
            write_step_summary(
                f"### Déploiement {target_env}\n\n"
                f"❌ Secret(s) manquant(s) : {names}\n\n"
                f"À configurer dans Settings > Environments > {env_name} > Environment secrets.\n"
            )
            return 1

    files = [f for f in argv if f.strip()]
    if not files:
        log("Aucun fichier SQL à déployer.")
        return 0

    log(f"Déploiement demandé sur {target_env} pour {len(files)} fichier(s) : {', '.join(files)}")

    try:
        result = compute_deployment_order(files)
    except ValueError as exc:
        log(f"❌ Ordonnancement impossible : {exc}")
        print(f"::error title=Ordonnancement des dépendances::{exc}")
        write_step_summary(f"### Déploiement {target_env}\n\n❌ Ordonnancement impossible : {exc}\n")
        return 1

    files = result.order
    log("Ordre de déploiement retenu :")
    for f in files:
        log(f"  - {f}")
    for r in result.reasons:
        log(f"  (raison : {r})")

    results: list[tuple[str, bool, str]] = []
    sql_by_file: dict[str, str] = {}

    for file_path in files:
        try:
            with open(file_path, encoding="utf-8") as fh:
                sql = fh.read()
            sql = force_target_env(sql, target_env)
            sql = force_target_warehouse_env(sql, target_env)
            sql_by_file[file_path] = sql
        except Exception as exc:  # noqa: BLE001
            log(f"❌ Substitution impossible sur {file_path} : {exc}")
            print(f"::error file={file_path},title=Substitution vEnv/warehouse::{exc}")
            write_step_summary(f"### Déploiement {target_env}\n\n❌ Substitution impossible sur `{file_path}` : {exc}\n")
            write_combined_deployment_file(target_env, files, result.reasons, sql_by_file, results)
            return 1

    write_combined_deployment_file(target_env, files, result.reasons, sql_by_file, results)

    if dry_run:
        log(f"🔍 --dry-run : aperçu écrit, Snowflake non contacté ({len(files)} fichier(s)).")
        write_step_summary(
            f"### Aperçu du déploiement {target_env} (avant validation)\n\n"
            f"🔍 {len(files)} fichier(s), aucune exécution réelle. Voir l'artefact joint pour "
            "le SQL exact qui sera envoyé si ce déploiement est validé.\n"
        )
        return 0

    try:
        conn = connect()
    except Exception as exc:  # noqa: BLE001
        cause = describe_snowflake_error(exc)
        log(f"❌ Connexion à Snowflake impossible : {cause}")
        print(f"::error title=Connexion Snowflake::{cause}")
        write_step_summary(f"### Déploiement {target_env}\n\n❌ Connexion à Snowflake impossible : {cause}\n")
        return 1

    log(f"Connecté à Snowflake (account={os.environ['SNOWFLAKE_ACCOUNT']}, role={os.environ['SNOWFLAKE_ROLE']}, warehouse={os.environ['SNOWFLAKE_WAREHOUSE']})")
    try:
        cur = conn.cursor()
        for file_path in files:
            start = time.monotonic()
            log(f"--- Déploiement de {file_path} sur {target_env} ---")
            try:
                sql = sql_by_file[file_path]
                cur.execute(sql)
                rows = list(cur)
                for row in rows:
                    log(f"  résultat : {row}")

                elapsed = time.monotonic() - start
                log(f"✅ {file_path} déployé en {elapsed:.1f}s")
                results.append((file_path, True, rows[0][0] if rows else "OK"))
            except Exception as exc:  # noqa: BLE001
                elapsed = time.monotonic() - start
                cause = describe_snowflake_error(exc)
                log(f"❌ Échec sur {file_path} après {elapsed:.1f}s : {cause}")
                print(f"::error file={file_path},title=Échec du déploiement {target_env}::{cause}")
                results.append((file_path, False, cause))
                raise
    except Exception as exc:  # noqa: BLE001
        log(f"❌ Déploiement {target_env} interrompu : {exc.__class__.__name__}: {exc}")
        write_step_summary(_summary(target_env, results, interrupted=True))
        write_combined_deployment_file(target_env, files, result.reasons, sql_by_file, results)
        return 1
    finally:
        conn.close()

    log(f"✅ {len(files)} script(s) déployé(s) sur {target_env}.")
    write_step_summary(_summary(target_env, results, interrupted=False))
    write_combined_deployment_file(target_env, files, result.reasons, sql_by_file, results)
    return 0


def _summary(target_env: str, results: list[tuple[str, bool, str]], interrupted: bool) -> str:
    rows = "\n".join(
        f"| `{f}` | {'✅' if ok else '❌'} | {detail} |" for f, ok, detail in results
    )
    status = "❌ Interrompu (voir la cause ci-dessous)" if interrupted else "✅ Terminé"
    return (
        f"### Déploiement {target_env}\n\n"
        f"{status}\n\n"
        "| Fichier | Statut | Détail |\n"
        "|---|---|---|\n"
        f"{rows}\n"
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
