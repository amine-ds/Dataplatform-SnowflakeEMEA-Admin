#!/usr/bin/env python3
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ordering import compute_deployment_order, load_zone_ranks, zone_of

sys.stdout.reconfigure(encoding="utf-8")


def log(message: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] {message}")


def annotate(violation: "Violation") -> None:
    level = "error" if violation.blocking else "warning"
    print(
        f"::{level} file={violation.file},line={violation.line},title=lint:{violation.rule}::{violation.message}"
    )


def write_step_summary(markdown: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write(markdown)


ALLOWED_ENVS = {"DEV", "QUA", "PRD"}

WAREHOUSE_PATTERN = re.compile(r"\bWAREHOUSE\s*=\s*([A-Za-z0-9_:]+)", re.IGNORECASE)


@dataclass
class Violation:
    file: str
    line: int
    rule: str
    message: str
    blocking: bool = True


def strip_comments(sql: str) -> str:
    sql = re.sub(r"/\*.*?\*/", "", sql, flags=re.DOTALL)
    sql = re.sub(r"--[^\n]*", "", sql)
    return sql


def check_select_star(raw: str, path: str) -> list[Violation]:
    violations = []
    for i, line in enumerate(raw.splitlines(), start=1):
        clean = strip_comments(line)
        if re.search(r"\bSELECT\s+\*", clean, re.IGNORECASE):
            if not re.search(r"COUNT\s*\(\s*\*\s*\)", clean, re.IGNORECASE):
                violations.append(
                    Violation(path, i, "no-select-star", "SELECT * interdit : lister explicitement les colonnes.")
                )
    return violations


def check_env_variable(sql_no_comments: str, path: str) -> list[Violation]:
    violations = []
    if not re.search(r"\bvEnv\b\s+varchar", sql_no_comments, re.IGNORECASE):
        violations.append(
            Violation(
                path, 1, "require-venv-variable",
                "Variable vEnv (DECLARE vEnv varchar := ...) absente : "
                "l'environnement cible doit être piloté par variable, pas codé en dur.",
            )
        )
    return violations


VENV_DECLARATION_PATTERN = re.compile(r"vEnv\s+varchar\s*:=", re.IGNORECASE)

VENV_LITERAL_PATTERN = re.compile(r"vEnv\s+varchar\s*:=\s*'([^']*)'", re.IGNORECASE)

NON_PROD_VENV_VALUES = {"QUA", "DEV"}


def check_venv_not_baseline(sql_no_comments: str, path: str) -> list[Violation]:
    violations = []
    for i, line in enumerate(sql_no_comments.splitlines(), start=1):
        m = VENV_LITERAL_PATTERN.search(line)
        if m and m.group(1).upper() not in NON_PROD_VENV_VALUES:
            violations.append(
                Violation(
                    path, i, "no-prod-venv-in-file",
                    f"vEnv déclaré avec la valeur '{m.group(1)}' : le fichier doit toujours "
                    "déclarer vEnv varchar := 'QUA' ou 'DEV', jamais 'PRD' ; le déploiement "
                    "remplace cette valeur en mémoire par la cible réelle (QUA ou PRD) à "
                    "chaque fois, quelle que soit la valeur committée.",
                )
            )
    return violations

STRING_LITERAL_PATTERN = re.compile(r"'[^']*'")


def mask_string_literals(line: str) -> str:
    return STRING_LITERAL_PATTERN.sub(lambda m: " " * len(m.group(0)), line)


def check_hardcoded_db(sql_no_comments: str, path: str) -> list[Violation]:
    violations = []
    envs = "|".join(ALLOWED_ENVS)
    hardcoded_pattern = re.compile(rf"\b(?:{envs})\b")
    for i, line in enumerate(sql_no_comments.splitlines(), start=1):
        if VENV_DECLARATION_PATTERN.search(line):
            continue
        masked = mask_string_literals(line)
        warehouse_spans = [m.span(1) for m in WAREHOUSE_PATTERN.finditer(masked)]
        for m in hardcoded_pattern.finditer(masked):
            if any(start <= m.start() < end for start, end in warehouse_spans):
                continue
            violations.append(
                Violation(
                    path, i, "no-hardcoded-database",
                    f"Nom de base en dur détecté ('{m.group(0)}') : "
                    "utiliser la variable vEnv (ex. IDENTIFIER(:vEnv)) au lieu d'un littéral.",
                )
            )
    return violations


def check_header_comment(raw: str, path: str) -> list[Violation]:
    violations = []
    head = raw[:1500]
    has_header = bool(re.search(r"/\*.*?(Auteur|Date).*?\*/", head, re.IGNORECASE | re.DOTALL))
    if not has_header:
        violations.append(
            Violation(
                path, 1, "require-header-comment",
                "En-tête de commentaire recommandé mais absent (bloc /* ... Auteur / Date / "
                "Description ... */) — ceci est une recommandation, pas un blocage.",
                blocking=False,
            )
        )
    return violations


def check_secrets(raw: str, path: str) -> list[Violation]:
    violations = []
    patterns = [
        (r"IDENTIFIED\s+BY\s*'[^']+'", "Mot de passe en clair détecté (IDENTIFIED BY)."),
        (r"-----BEGIN (RSA )?PRIVATE KEY-----", "Clé privée en clair détectée dans le script."),
    ]
    for pattern, message in patterns:
        for i, line in enumerate(raw.splitlines(), start=1):
            if re.search(pattern, line, re.IGNORECASE):
                violations.append(Violation(path, i, "no-secrets-in-sql", message))
    return violations


NON_PROD_WAREHOUSE_PREFIX = "NP_"


def check_warehouse_missing_np_prefix(sql_no_comments: str, path: str) -> list[Violation]:
    violations = []
    for i, line in enumerate(sql_no_comments.splitlines(), start=1):
        for m in WAREHOUSE_PATTERN.finditer(line):
            name = m.group(1)
            if name.startswith(":"):
                continue
            if not name.upper().startswith(NON_PROD_WAREHOUSE_PREFIX):
                violations.append(
                    Violation(
                        path, i, "no-prod-warehouse-in-file",
                        f"Warehouse '{name}' committé sans préfixe {NON_PROD_WAREHOUSE_PREFIX} : "
                        "le fichier doit toujours contenir le nom de warehouse non-prod "
                        f"('{NON_PROD_WAREHOUSE_PREFIX}{name}'), le préfixe n'est retiré "
                        "qu'au déploiement en PRD, jamais sur disque.",
                    )
                )
    return violations


def check_zone_folder(path: str) -> list[Violation]:
    violations = []
    zones = load_zone_ranks()
    if zone_of(path, zones) is None:
        names = ", ".join(sorted(zones.keys()))
        violations.append(
            Violation(
                path, 1, "require-zone-folder",
                f"Le script doit être rangé dans un dossier de zone reconnu ({names}) "
                "pour que le déploiement respecte l'ordre des dépendances entre zones.",
            )
        )
    return violations


def lint_file(path: str) -> list[Violation]:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        log(f"❌ Impossible de lire {path} : {exc.__class__.__name__}: {exc}")
        return [Violation(path, 1, "unreadable-file", f"Fichier illisible ({exc.__class__.__name__}: {exc}).")]

    clean = strip_comments(raw)
    violations: list[Violation] = []
    violations += check_select_star(raw, path)
    violations += check_env_variable(clean, path)
    violations += check_hardcoded_db(clean, path)
    violations += check_header_comment(raw, path)
    violations += check_secrets(raw, path)
    violations += check_venv_not_baseline(clean, path)
    violations += check_warehouse_missing_np_prefix(clean, path)
    violations += check_zone_folder(path)

    blocking_count = sum(1 for v in violations if v.blocking)
    if blocking_count:
        log(f"❌ {path} : {blocking_count} violation(s) bloquante(s), {len(violations) - blocking_count} avertissement(s)")
    elif violations:
        log(f"⚠️ {path} : OK, {len(violations)} avertissement(s) non bloquant(s)")
    else:
        log(f"✅ {path} : OK")
    return violations


def main(argv: list[str]) -> int:
    files = [f for f in argv if f.strip()]
    if not files:
        log("Aucun fichier SQL à analyser.")
        return 0

    log(f"Lint de {len(files)} fichier(s) : {', '.join(files)}")

    all_violations: list[Violation] = []
    for file_path in files:
        all_violations += lint_file(file_path)

    order_section = ""
    try:
        result = compute_deployment_order(files)
        log("Ordre de déploiement détecté :")
        for f in result.order:
            log(f"  - {f}")
        if result.reasons:
            log("Dépendances détectées :")
            for r in result.reasons:
                log(f"  - {r}")
        order_rows = "\n".join(f"{i+1}. `{f}`" for i, f in enumerate(result.order))
        reason_rows = "\n".join(f"- {r}" for r in result.reasons) or "*(aucune dépendance détectée entre ces fichiers)*"
        order_section = (
            "\n### Ordre de déploiement détecté\n\n"
            f"{order_rows}\n\n"
            "**Dépendances détectées :**\n\n"
            f"{reason_rows}\n"
        )
    except ValueError as exc:
        log(f"❌ Ordonnancement impossible : {exc}")
        print(f"::error title=Ordonnancement des dépendances::{exc}")
        all_violations.append(Violation(files[0], 1, "circular-dependency", str(exc)))
        order_section = f"\n### Ordre de déploiement détecté\n\n❌ {exc}\n"
    except OSError as exc:
        log(f"⚠️ Ordonnancement non calculé (fichier illisible) : {exc}")

    blocking = [v for v in all_violations if v.blocking]
    warnings = [v for v in all_violations if not v.blocking]

    if not all_violations:
        log(f"✅ Lint OK sur {len(files)} fichier(s).")
        write_step_summary(
            f"### Lint SQL\n\n✅ {len(files)} fichier(s) analysé(s), aucune violation.\n\n"
            + "\n".join(f"- `{f}`" for f in files) + "\n"
            + order_section
        )
        return 0

    for v in all_violations:
        tag = "ERREUR" if v.blocking else "AVERTISSEMENT"
        log(f"  {tag} [{v.rule}] {v.file}:{v.line} → {v.message}")
        annotate(v)

    if blocking:
        log(f"❌ {len(blocking)} violation(s) bloquante(s) et {len(warnings)} avertissement(s) "
            f"sur {len({v.file for v in all_violations})} fichier(s) :")
        status_line = f"❌ {len(blocking)} violation(s) bloquante(s), {len(warnings)} avertissement(s)"
    else:
        log(f"⚠️ Lint OK (avec avertissement(s)) : {len(warnings)} avertissement(s) non bloquant(s) "
            f"sur {len({v.file for v in all_violations})} fichier(s), aucune violation bloquante.")
        status_line = f"⚠️ {len(warnings)} avertissement(s) non bloquant(s), aucune violation bloquante"

    summary_rows = "\n".join(
        f"| `{v.file}` | {v.line} | `{v.rule}` | {'Bloquant' if v.blocking else 'Avertissement'} | {v.message} |"
        for v in all_violations
    )
    write_step_summary(
        "### Lint SQL\n\n"
        f"{status_line} sur {len(files)} fichier(s) analysé(s).\n\n"
        "| Fichier | Ligne | Règle | Type | Cause |\n"
        "|---|---|---|---|---|\n"
        f"{summary_rows}\n"
        f"{order_section}"
    )

    return 1 if blocking else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
