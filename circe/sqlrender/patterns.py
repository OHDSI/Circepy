from __future__ import annotations

import random
import string
import threading

_LOCK = threading.Lock()
_target_to_patterns: dict[str, list[tuple[str, str]]] | None = None
_global_session_id: str | None = None
_PATTERNS_PATH: str | None = None
_patterns_generation: int = 0

SESSION_ID_LENGTH = 8
MAX_TABLE_NAME_LENGTH = 63


def generate_session_id() -> str:
    """Generates a random string that can be used as a unique session identifier."""
    chars = string.ascii_lowercase + "0123456789"
    sb: list[str] = []
    sb.append(random.choice(string.ascii_lowercase))
    for _ in range(1, SESSION_ID_LENGTH):
        sb.append(random.choice(chars))
    return "".join(sb)


def get_global_session_id() -> str:
    """Get the global session ID. This ID is prefixed to all table names in the
    temp emulation schema to avoid collisions between sessions."""
    global _global_session_id
    sid = _global_session_id
    if sid is not None:
        return sid
    with _LOCK:
        if _global_session_id is None:
            _global_session_id = generate_session_id()
        return _global_session_id


def set_replacement_patterns_path(path: str | None) -> None:
    """Forces the replacement patterns to be loaded from the specified path."""
    global _target_to_patterns, _PATTERNS_PATH, _patterns_generation
    with _LOCK:
        _target_to_patterns = None
        _PATTERNS_PATH = path
        _patterns_generation += 1


def _get_patterns_generation() -> int:
    return _patterns_generation


def _safe_split(line: str, delimiter: str = ",") -> list[str]:
    """Split that takes escapes into account (port of Java StringUtils.safeSplit)."""
    result: list[str] = []
    if len(line) == 0:
        result.append("")
        return result
    literal = False
    escape = False
    startpos = 0
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == '"' and not escape:
            literal = not literal
        if not literal and ch == delimiter and not escape:
            result.append(line[startpos:i])
            startpos = i + 1
        escape = not escape if ch == "\\" else False
        i += 1
    result.append(line[startpos:i])
    return result


def _clean_column(col: str) -> str:
    if col.startswith('"') and col.endswith('"') and len(col) > 1:
        col = col[1:-1]
    col = col.replace('\\"', '"')
    col = col.replace("\\n", "\n")
    return col


def load_patterns() -> dict[str, list[tuple[str, str]]]:
    """Loads replacement patterns from the CSV file."""
    global _target_to_patterns
    cached = _target_to_patterns
    if cached is not None:
        return cached

    with _LOCK:
        if _target_to_patterns is not None:
            return _target_to_patterns

        loaded: dict[str, list[tuple[str, str]]] = {}

        if _PATTERNS_PATH is not None:
            import pathlib

            path = pathlib.Path(_PATTERNS_PATH)
            f = path.open("r", encoding="utf-8")
        else:
            from importlib.resources import files

            f = files("circe.sqlrender").joinpath("replacementPatterns.csv").open("r", encoding="utf-8")

        try:
            first = True
            for line in f:
                line = line.rstrip("\n").rstrip("\r")
                if first:
                    first = False
                    continue
                if not line:
                    continue
                columns = _safe_split(line, ",")
                if len(columns) < 3:
                    continue
                target = _clean_column(columns[0]).strip()
                pattern = _clean_column(columns[1])
                replacement = _clean_column(columns[2])

                pattern = pattern.replace("@", "@@")
                replacement = replacement.replace("@", "@@")

                loaded.setdefault(target, []).append((pattern, replacement))
        finally:
            f.close()

        _target_to_patterns = loaded
        return loaded


def get_supported_dialects() -> list[str]:
    patterns = load_patterns()
    return sorted(patterns.keys())
