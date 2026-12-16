#!/usr/bin/env python3
import json
import re
from pathlib import Path

ENV_NAME_PREFIXES = ("DEV_", "QUA_", "PRD_", "NP_")

DEFAULT_ZONE_RANKS = {"brz": 0, "slv": 1, "gld": 2}

ZONE_CONFIG_FILENAME = "pipeline-zones.json"

COMMENT_PATTERN_BLOCK = re.compile(r"/\*.*?\*/", re.DOTALL)
COMMENT_PATTERN_LINE = re.compile(r"--[^\n]*")

DECLARE_VAR_PATTERN = re.compile(r"\b(v\w+)\s+varchar\s*:=\s*(.+?);", re.IGNORECASE | re.DOTALL)

CREATE_OBJECT_PATTERN = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:DYNAMIC\s+)?"
    r"(TABLE|VIEW|TASK|FUNCTION|PROCEDURE|STREAM|STAGE)\b"
    r"(?:(?!;).)*?IDENTIFIER\s*\(\s*:(\w+)\s*\)",
    re.IGNORECASE | re.DOTALL,
)

_TASK_TYPE = "TASK"

DEPENDS_ON_PATTERN = re.compile(r"--\s*depends-on\s*:\s*(.+)", re.IGNORECASE)


def strip_comments(sql: str) -> str:
    sql = COMMENT_PATTERN_BLOCK.sub("", sql)
    sql = COMMENT_PATTERN_LINE.sub("", sql)
    return sql


def load_zone_ranks() -> dict[str, int]:
    config_path = Path(ZONE_CONFIG_FILENAME)
    if not config_path.is_file():
        return dict(DEFAULT_ZONE_RANKS)
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        return {str(name).lower(): int(rank) for name, rank in raw.items()}
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        raise ValueError(f"{ZONE_CONFIG_FILENAME} invalide : {exc}") from exc


def zone_of(path: str, zone_ranks: dict[str, int] | None = None) -> str | None:
    ranks = zone_ranks if zone_ranks is not None else load_zone_ranks()
    for part in Path(path).parts:
        if part.lower() in ranks:
            return part.lower()
    return None


def _zone_rank(path: str, zone_ranks: dict[str, int]) -> int:
    zone = zone_of(path, zone_ranks)
    return zone_ranks[zone] if zone is not None else len(zone_ranks) + 1


def _type_rank(object_type: str) -> tuple[int, str]:
    return (1, object_type) if object_type == _TASK_TYPE else (0, object_type)


def parse_declared_vars(sql_no_comments: str) -> dict[str, str]:
    return {m.group(1): m.group(2).strip() for m in DECLARE_VAR_PATTERN.finditer(sql_no_comments)}


def resolve_var_literal(name: str, declared: dict[str, str], _seen: set[str] | None = None) -> str | None:
    seen = _seen if _seen is not None else set()
    if name in seen or name not in declared:
        return None
    seen.add(name)

    expr = declared[name].strip()
    literal = re.fullmatch(r"'([^']*)'", expr)
    if literal:
        return literal.group(1)

    tokens = [t.strip() for t in expr.split("||")]
    var_refs = [t[1:] for t in tokens if re.fullmatch(r":\w+", t)]
    if not var_refs:
        return None
    return resolve_var_literal(var_refs[-1], declared, seen)


def detect_object_name(sql_no_comments: str) -> tuple[str, str] | None:
    match = CREATE_OBJECT_PATTERN.search(sql_no_comments)
    if not match:
        return None

    obj_type, var_name = match.group(1).upper(), match.group(2)
    literal = resolve_var_literal(var_name, parse_declared_vars(sql_no_comments))
    if not literal:
        return None

    bare = literal.rsplit(".", 1)[-1]
    for prefix in ENV_NAME_PREFIXES:
        if bare.upper().startswith(prefix):
            bare = bare[len(prefix):]
            break
    return obj_type, bare


def read_depends_on_names(sql_raw: str) -> list[str]:
    names: list[str] = []
    for match in DEPENDS_ON_PATTERN.finditer(sql_raw):
        names += [n.strip() for n in match.group(1).split(",") if n.strip()]
    return names


class OrderingResult:
    def __init__(self, order: list[str], reasons: list[str]):
        self.order = order
        self.reasons = reasons


def compute_deployment_order(files: list[str]) -> OrderingResult:
    zone_ranks = load_zone_ranks()

    file_info: dict[str, dict] = {}
    for f in files:
        raw = Path(f).read_text(encoding="utf-8")
        clean = strip_comments(raw)
        detected = detect_object_name(clean)
        file_info[f] = {
            "clean": clean,
            "type": detected[0] if detected else "",
            "object": detected[1] if detected else None,
            "depends_on_names": read_depends_on_names(raw),
        }

    object_to_file = {
        data["object"]: f for f, data in file_info.items() if data["object"]
    }

    deps: dict[str, set[str]] = {f: set() for f in files}
    reasons: list[str] = []

    for f in files:
        for other_f, other_data in file_info.items():
            if other_f == f or not other_data["object"]:
                continue
            pattern = re.compile(rf"\b{re.escape(other_data['object'])}\b")
            if pattern.search(file_info[f]["clean"]) and other_f not in deps[f]:
                deps[f].add(other_f)
                reasons.append(f"{f} après {other_f} (référence détectée à '{other_data['object']}')")

        for name in file_info[f]["depends_on_names"]:
            target = object_to_file.get(name)
            if target and target != f and target not in deps[f]:
                deps[f].add(target)
                reasons.append(f"{f} après {target} (dérogation --depends-on: '{name}')")

    ordered: list[str] = []
    remaining = set(files)
    while remaining:
        ready = sorted(
            (f for f in remaining if deps[f] <= set(ordered)),
            key=lambda f: (_zone_rank(f, zone_ranks), _type_rank(file_info[f]["type"]), f),
        )
        if not ready:
            cycle = ", ".join(sorted(remaining))
            raise ValueError(f"Dépendance circulaire détectée entre : {cycle}")
        picked = ready[0]
        ordered.append(picked)
        remaining.discard(picked)

    return OrderingResult(ordered, reasons)
