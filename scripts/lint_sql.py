#!/usr/bin/env python3
"""Lint des scripts SQL Snowflake avant déploiement.

Vérifie les bonnes pratiques attendues par l'équipe Manitowoc :
  - pas de SELECT * (hors COUNT(*))
  - utilisation de variables de session pour l'environnement / la base cible :
    une seule base par environnement (DEV/QUA/PRD), pas de nom de base en
    dur (DEV/QUA/PRD utilisé tel quel ailleurs que dans la déclaration de
    vEnv) ; les zones (BRZ/SLV/GLD) sont des schémas à l'intérieur de cette
    base, pas des bases séparées
  - présence d'un bloc DECLARE ... vEnv ... pour piloter l'environnement
  - en-tête de commentaire (Auteur / Date / Description) : recommandé mais
    optionnel — son absence est signalée (::warning::, visible dans le
    résumé de la PR) mais ne bloque jamais le déploiement
  - pas de mot de passe ou de clé en clair dans le script
  - vEnv doit toujours être déclaré avec une valeur non-prod ('QUA' ou
    'DEV') dans le fichier, jamais 'PRD' : le développeur peut committer
    indifféremment l'une ou l'autre selon l'environnement sur lequel il a
    testé localement, le déploiement remplace cette valeur en mémoire par
    la cible réelle (QUA ou PRD) à chaque fois, quelle que soit la valeur
    de départ dans le fichier (voir deploy_snowflake.py)
  - vEnv est la seule variable de session à déclarer : pas de vSchema /
    vTable / vTableComplet séparés — `USE DATABASE IDENTIFIER(:vEnv);` en
    début de bloc suffit à fixer la base, le schéma et l'objet restent
    écrits en dur (ex. `CREATE OR REPLACE DYNAMIC TABLE SILV.MA_TABLE`)
  - un warehouse (WAREHOUSE = ...) doit toujours être préfixé NP_ dans le
    fichier : le dépôt ne contient que le nom de warehouse non-prod, le
    préfixe NP_ n'est retiré qu'en mémoire au déploiement PRD (voir
    deploy_snowflake.py)
  - fichier rangé dans un dossier de zone reconnu (ordonnancement des
    dépendances entre scripts lors du déploiement, voir README section 5) —
    la convention de zones (noms, dossiers) se configure par dépôt via
    pipeline-zones.json, voir ordering.py ; par défaut sql/<brz|slv|gld>/

Un script est lui-même déployé par la pipeline sur QUA ou PRD uniquement
(jamais DEV, promu manuellement par le développeur) — voir
deploy_snowflake.py. Ni vEnv ni le warehouse ne sont jamais réécrits sur
disque par le déploiement : le fichier a donc toujours le même contenu,
quelle que soit la branche où on le regarde.

En plus du lint par fichier, ce script calcule et affiche (dans le résumé
de la PR, AVANT toute validation manuelle) l'ordre de déploiement détecté
automatiquement entre les fichiers de la PR, ainsi que la raison de chaque
dépendance — voir ordering.py. Une dépendance circulaire est traitée comme
une violation bloquante.

Usage: python lint_sql.py fichier1.sql fichier2.sql ...
Exit code != 0 si au moins un fichier contient une violation bloquante.
"""
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ordering import compute_deployment_order, load_zone_ranks, zone_of

sys.stdout.reconfigure(encoding="utf-8")


def log(message: str) -> None:
    """Log horodaté, pour pouvoir situer dans le temps une erreur dans les
    logs du job GitHub Actions (utile quand plusieurs fichiers sont lintés)."""
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] {message}")


def annotate(violation: "Violation") -> None:
    """Émet une annotation GitHub Actions pour que la violation s'affiche
    directement sur la ligne concernée dans l'onglet 'Files changed' de la
    PR, en plus du log texte habituel. ::error:: pour une violation
    bloquante, ::warning:: pour une violation non bloquante (ex.
    require-header-comment) qui ne doit pas être confondue avec une cause
    d'échec du job."""
    level = "error" if violation.blocking else "warning"
    print(
        f"::{level} file={violation.file},line={violation.line},title=lint:{violation.rule}::{violation.message}"
    )


def write_step_summary(markdown: str) -> None:
    """Ajoute `markdown` au résumé du job (visible dans l'onglet Summary du
    run GitHub Actions). No-op si GITHUB_STEP_SUMMARY n'est pas défini
    (ex. exécution locale, hors CI)."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write(markdown)

# Codes d'environnement valides pour vEnv / la base (une seule base par
# environnement : voir check_hardcoded_db). Indépendant de la convention de
# nommage des warehouses (préfixe NP_, voir deploy_snowflake.py), qui ne
# dépend pas de ces codes.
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
    """Retire les commentaires -- et /* */ pour éviter les faux positifs."""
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
    """Un fichier versionné doit toujours déclarer `vEnv` avec une valeur
    non-prod (`'QUA'` ou `'DEV'`), jamais `'PRD'` : le développeur committe
    la valeur sur laquelle il a testé localement (même convention que pour
    le warehouse — voir check_warehouse_missing_np_prefix : le fichier
    contient toujours la valeur non-prod). deploy_snowflake.py
    (force_target_env) remplace cette valeur en mémoire par la cible réelle
    (QUA ou PRD) à chaque déploiement, quelle que soit la valeur de départ
    — y compris si le fichier committé porte `'DEV'`, qui n'est jamais une
    cible de déploiement elle-même."""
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
    """Remplace le contenu des chaînes '...' par des espaces, pour ne pas
    confondre du texte libre (ex. un commentaire COMMENT = '...truc DEV...')
    avec un identifiant utilisé en dur."""
    return STRING_LITERAL_PATTERN.sub(lambda m: " " * len(m.group(0)), line)


def check_hardcoded_db(sql_no_comments: str, path: str) -> list[Violation]:
    """Détecte un nom de base en dur : DEV/QUA/PRD utilisé tel quel comme
    identifiant (une seule base par environnement ; BRZ/SLV/GLD sont des
    schémas à l'intérieur, pas des bases séparées), sauf :
      - sur la ligne de déclaration de vEnv elle-même ('QUA' ou 'DEV' dans
        un fichier versionné — voir check_venv_not_baseline — ce n'est pas
        un hardcode à corriger) ;
      - dans une chaîne de caractères '...' (texte libre, ex. un COMMENT),
        qui n'est pas un identifiant ;
      - dans une clause WAREHOUSE = ... (gérée séparément, voir
        check_warehouse_missing_np_prefix, car on ne peut pas y mettre une
        variable de session en DDL)."""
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
    """Recommande (sans bloquer) un en-tête de commentaire (bloc
    /* ... Auteur / Date / Description ... */) en début de fichier. Signalé
    en ::warning:: si absent, mais blocking=False : ça n'empêche jamais le
    lint de passer ni le déploiement d'avoir lieu."""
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
    """Un fichier versionné doit toujours contenir le nom de warehouse
    non-prod (préfixé NP_) : c'est la seule valeur stockée dans le dépôt.
    Le préfixe NP_ n'est retiré qu'en mémoire, pour la requête envoyée à
    Snowflake lors d'un déploiement PRD (voir
    deploy_snowflake.force_target_warehouse_env) ; il ne doit jamais être
    absent d'un fichier committé (sinon une branche de ticket créée depuis
    PRD diverge de QUAL sur ce champ, pour un fichier qu'elle ne touche
    pourtant pas réellement)."""
    violations = []
    for i, line in enumerate(sql_no_comments.splitlines(), start=1):
        for m in WAREHOUSE_PATTERN.finditer(line):
            name = m.group(1)
            if name.startswith(":"):
                continue  # variable de session, rien à vérifier ici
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
        # Un fichier illisible est déjà remonté comme violation par
        # lint_file ; on n'essaie simplement pas de calculer l'ordre.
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
