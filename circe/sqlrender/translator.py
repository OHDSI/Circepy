from __future__ import annotations

import bisect
import functools
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from .patterns import (
    MAX_TABLE_NAME_LENGTH,
    _get_patterns_generation,
    get_global_session_id,
    load_patterns,
)
from .tokenizer import HINT_KEY_WORD, Token, tokenize_sql

_BLANK_LINES_RE = re.compile(r"(?m)^[ \t]*\r?\n")
_QUOTED_CONCAT_RE = re.compile(r"""(['\"])((?!\1).|\1{2})*\1""")
_SPLIT_SCAN_RE = re.compile(r"['\"();\-/]")


class SqlTranslateError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class _Block:
    start: int = 0
    end: int = 0
    text: str = ""
    in_quotes: bool = False
    is_variable: bool = False
    reg_ex: str | None = None


@dataclass(slots=True)
class _MatchedPattern:
    start: int = -1
    end: int = -1
    start_token: int = -1
    variable_to_value: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _CompiledRule:
    blocks: tuple[_Block, ...]
    required_literals: tuple[str, ...]
    tail_literals: tuple[str, ...]
    replacement: str
    can_batch: bool
    spans_semicolon_regex: bool


@functools.lru_cache(maxsize=512)
def _compile_regex(regex: str) -> re.Pattern[str]:
    return re.compile(regex, re.DOTALL | re.MULTILINE | re.IGNORECASE)


def _parse_blocks(pattern: str) -> tuple[_Block, ...]:
    tokens = tokenize_sql(pattern.lower())
    blocks: list[_Block] = []

    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        text = tok.text
        end = tok.end
        is_variable = len(text) > 2 and text[0] == "@"
        reg_ex: str | None = None

        if text == "@@" and i < n - 2 and tokens[i + 1].text == "(":
            escape = False
            nesting = 0
            for j in range(i + 2, n):
                if escape:
                    escape = False
                elif tokens[j].text == "\\":
                    escape = True
                elif tokens[j].text == "(":
                    nesting += 1
                elif tokens[j].text == ")":
                    if nesting == 0:
                        text = "@@" + tokens[j + 1].text
                        reg_ex = pattern[tokens[i + 1].end : tokens[j].start]
                        end = tokens[j + 1].end
                        is_variable = True
                        i = j + 1
                        break
                    nesting -= 1

        blocks.append(
            _Block(
                start=tok.start,
                end=end,
                text=text,
                in_quotes=tok.in_quotes,
                is_variable=is_variable,
                reg_ex=reg_ex,
            )
        )
        i += 1

    if blocks and blocks[0].is_variable and blocks[0].reg_ex is None:
        raise SqlTranslateError(
            "Error in search pattern: pattern cannot start or end with a non-regex variable: " + pattern
        )
    if blocks and blocks[-1].is_variable and blocks[-1].reg_ex is None:
        raise SqlTranslateError(
            "Error in search pattern: pattern cannot start or end with a non-regex variable: " + pattern
        )

    return tuple(blocks)


@functools.lru_cache(maxsize=4096)
def _parse_search_pattern_cached(
    pattern: str,
) -> tuple[tuple[_Block, ...], tuple[str, ...], tuple[str, ...], bool, bool]:
    blocks = _parse_blocks(pattern)
    required = tuple(dict.fromkeys(b.text for b in blocks if not b.is_variable))
    tail = (
        tuple(dict.fromkeys(b.text for b in blocks[1:] if not b.is_variable))
        if blocks and not blocks[0].is_variable
        else ()
    )
    has_mid_semi = any(not b.is_variable and b.text == ";" for b in blocks[:-1])
    regex_spans_semi = any(
        b.is_variable and b.reg_ex is not None and _compile_regex(b.reg_ex).fullmatch(";\n") is not None
        for b in blocks
    )
    return blocks, required, tail, has_mid_semi, regex_spans_semi


def parse_search_pattern(pattern: str) -> list[_Block]:
    return list(_parse_blocks(pattern))


def _matches(regex: str, string: str) -> bool:
    return bool(_compile_regex(regex).fullmatch(string))


def _matches_end(regex: str, string: str) -> int:
    trimmed = string.rstrip()
    start = -1
    for m in _compile_regex(regex).finditer(trimmed):
        if m.end() == len(trimmed):
            start = m.start()
    return start


def _search_with_end(
    sql: str,
    tokens: Sequence[Token],
    parsed_pattern: Sequence[_Block],
    start_token: int = 0,
    *,
    max_start: int | None = None,
) -> tuple[_MatchedPattern, int]:
    if not parsed_pattern:
        return _MatchedPattern(), -1

    match_count = 0
    var_start = 0
    nest_stack: list[str] = []
    in_pattern_quote = False
    matched = _MatchedPattern()
    n_tokens = len(tokens)
    n_pat = len(parsed_pattern)
    first_block = parsed_pattern[0]
    first_is_plain = not first_block.is_variable
    first_text = first_block.text
    start_limit = n_tokens if max_start is None or max_start > n_tokens else max_start

    cursor = start_token
    while cursor < n_tokens:
        if match_count == 0 and first_is_plain:
            while cursor < start_limit:
                tok = tokens[cursor]
                if tok.text == first_text and not tok.in_quotes:
                    break
                cursor += 1
            if cursor >= start_limit:
                break

        token = tokens[cursor]
        block = parsed_pattern[match_count]

        if block.is_variable:
            # Regex variable at end of pattern or followed by another variable
            if block.reg_ex is not None and (
                match_count == n_pat - 1 or parsed_pattern[match_count + 1].is_variable
            ):
                m = _compile_regex(block.reg_ex).match(sql[token.start :])
                if m and m.start() == 0:
                    if match_count == 0:
                        matched.start = token.start
                        matched.start_token = cursor
                    end_pos = token.start + m.end()
                    matched.variable_to_value[block.text] = sql[token.start : end_pos]
                    match_count += 1
                    if match_count == n_pat:
                        matched.end = end_pos
                        while cursor < n_tokens and tokens[cursor].start < end_pos:
                            cursor += 1
                        return matched, cursor
                    if parsed_pattern[match_count].is_variable:
                        var_start = end_pos
                    while cursor < n_tokens and tokens[cursor].start < end_pos:
                        cursor += 1
                    cursor -= 1
                else:
                    match_count = 0
                cursor += 1
                continue

            # Check for token match after the variable
            if (
                not nest_stack
                and match_count < n_pat - 1
                and token.text == parsed_pattern[match_count + 1].text
            ):
                if block.reg_ex is not None and match_count == 0:
                    # First element is regex. Find last part of string prior to
                    # subsequent token that matches the regex:
                    m_end = _matches_end(block.reg_ex, sql[var_start : token.start])
                    if m_end != -1:
                        matched.variable_to_value[block.text] = sql[var_start + m_end : token.start]
                        matched.start = var_start + m_end
                        matched.start_token = cursor
                        match_count += 2
                        if match_count == n_pat:
                            matched.end = token.end
                            return matched, cursor + 1
                        if parsed_pattern[match_count].is_variable:
                            var_start = tokens[cursor + 1].start if cursor < n_tokens - 1 else -1
                        if token.text in ("'", '"'):
                            in_pattern_quote = not in_pattern_quote
                    else:
                        match_count = 0
                        cursor = matched.start_token
                elif block.reg_ex is not None and not _matches(block.reg_ex, sql[var_start : token.start]):
                    # Content didn't match regex
                    match_count = 0
                    cursor = matched.start_token
                else:
                    # No regex or matched regex
                    matched.variable_to_value[block.text] = sql[var_start : token.start]
                    match_count += 2
                    if match_count == n_pat:
                        matched.end = token.end
                        return matched, cursor + 1
                    if parsed_pattern[match_count].is_variable:
                        var_start = tokens[cursor + 1].start if cursor < n_tokens - 1 else -1
                    if token.text in ("'", '"'):
                        in_pattern_quote = not in_pattern_quote
                cursor += 1
                continue

            # Not allowed to span multiple SQL statements or outside of nesting
            if match_count != 0 and not nest_stack and not in_pattern_quote and token.text in (";", ")"):
                match_count = 0
                cursor = matched.start_token + 1
                continue

            # Track nesting
            if nest_stack:
                top = nest_stack[-1]
                if top in ('"', "'"):
                    if token.text == top:
                        nest_stack.pop()
                elif token.text in ('"', "'") or (not in_pattern_quote and token.text == "("):
                    nest_stack.append(token.text)
                elif not in_pattern_quote and token.text == ")" and top == "(":
                    nest_stack.pop()
            elif token.text in ('"', "'") or (not in_pattern_quote and token.text == "("):
                nest_stack.append(token.text)
            cursor += 1
            continue

        # Non-variable: check if token matches current part of pattern
        if token.text == block.text and (match_count != 0 or not token.in_quotes):
            if match_count == 0:
                matched.start = token.start
                matched.start_token = cursor
            match_count += 1
            if match_count == n_pat:
                matched.end = token.end
                return matched, cursor + 1
            if parsed_pattern[match_count].is_variable:
                var_start = tokens[cursor + 1].start if cursor < n_tokens - 1 else -1
            if token.text in ("'", '"'):
                in_pattern_quote = not in_pattern_quote
        elif match_count != 0:
            match_count = 0
            cursor = matched.start_token

        cursor += 1

        # If at end of sql and still didn't finish pattern, we're not going to finish it
        if match_count != 0 and cursor >= n_tokens:
            match_count = 0
            cursor = matched.start_token + 1

    matched.start = -1
    return matched, -1


def search(
    sql: str,
    parsed_pattern: Sequence[_Block],
    start_token: int = 0,
    *,
    tokens: Sequence[Token] | None = None,
) -> _MatchedPattern:
    """Search ``sql`` for ``parsed_pattern`` starting at ``start_token``.

    When ``tokens`` is supplied it must be the output of ``tokenize_sql(sql.lower())``.
    """
    toks = tokenize_sql(sql.lower()) if tokens is None else tokens
    matched, _ = _search_with_end(sql, toks, parsed_pattern, start_token)
    return matched


def _substitute(replace_pattern: str, variables: dict[str, str]) -> str:
    replacement = replace_pattern
    for var_name, var_value in variables.items():
        replacement = replacement.replace(var_name, var_value)
    return replacement


def _has_balanced_state(text: str) -> bool:
    """Return True if ``text`` leaves quote and comment state completely closed."""
    in_sq = False
    in_dq = False
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if not in_sq and not in_dq:
            if (
                ch == "-"
                and i + 1 < n
                and text[i + 1] == "-"
                and (n - i < 6 or text[i + 2 : i + 6].lower() != HINT_KEY_WORD)
            ):
                nl = text.find("\n", i + 2)
                if nl == -1:
                    return False
                i = nl + 1
                continue
            if ch == "/" and i + 1 < n and text[i + 1] == "*":
                end = text.find("*/", i + 1)
                if end == -1:
                    return False
                i = end + 2
                continue
            if ch == "'":
                in_sq = True
            elif ch == '"':
                in_dq = True
        elif (ch == "'" and in_sq) or (ch == '"' and in_dq):
            in_sq = False
            in_dq = False
        i += 1
    return not in_sq and not in_dq


def _chunk_ends_cleanly(sql: str) -> bool:
    """Return True if ``sql`` ends with closed quotes/comments and balanced parens."""
    n = len(sql)
    pos = 0
    depth = 0
    in_sq = False
    in_dq = False
    find_interesting = _SPLIT_SCAN_RE.search
    while pos < n:
        m = find_interesting(sql, pos)
        if m is None:
            break
        idx = m.start()
        ch = sql[idx]
        if in_sq:
            if ch == "'":
                in_sq = False
            pos = idx + 1
            continue
        if in_dq:
            if ch == '"':
                in_dq = False
            pos = idx + 1
            continue
        if ch == "-":
            if (
                idx + 1 < n
                and sql[idx + 1] == "-"
                and (n - idx < 6 or sql[idx + 2 : idx + 6].lower() != HINT_KEY_WORD)
            ):
                nl = sql.find("\n", idx + 2)
                if nl == -1:
                    return False
                pos = nl + 1
                continue
            pos = idx + 1
            continue
        if ch == "/":
            if idx + 1 < n and sql[idx + 1] == "*":
                end = sql.find("*/", idx + 1)
                if end == -1:
                    return False
                pos = end + 2
                continue
            pos = idx + 1
            continue
        if ch == "'":
            in_sq = True
        elif ch == '"':
            in_dq = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
        pos = idx + 1
    return not in_sq and not in_dq and depth == 0


def _fuses_boundary(sql: str, start: int, end: int, rep: str) -> bool:
    """Return True if replacing ``sql[start:end]`` with ``rep`` fuses a comment or words."""
    n = len(sql)
    left = sql[start - 1] if start > 0 else ""
    right = sql[end] if end < n else ""
    if not rep:
        if left and right:
            if (left + right) in ("--", "/*"):
                return True
            if (left.isalnum() or left in "_@") and (right.isalnum() or right in "_@"):
                return True
        return False
    if left and (left + rep[0]) in ("--", "/*"):
        return True
    return bool(right and (rep[-1] + right) in ("--", "/*"))


def _can_batch_rule(parsed_pattern: Sequence[_Block], replace_pattern: str) -> bool:
    if not parsed_pattern:
        return False
    first_block = parsed_pattern[0]
    last_block = parsed_pattern[-1]
    first_text = first_block.text
    if (
        first_block.is_variable
        or (last_block.is_variable and last_block.reg_ex is not None)
        or replace_pattern.startswith("@@")
        or first_text in ("'", '"')
        or first_text in replace_pattern.lower()
        or not _has_balanced_state(replace_pattern)
    ):
        return False
    if replace_pattern == "":
        return len(parsed_pattern) == 1
    return len(tokenize_sql(replace_pattern)) > 0


def _sequential_replace_from(
    sql: str,
    tokens: list[Token],
    parsed_pattern: Sequence[_Block],
    replace_pattern: str,
    start_token: int,
    changed: bool,
) -> tuple[str, list[Token], bool]:
    first_text = parsed_pattern[0].text
    matched, _ = _search_with_end(sql, tokens, parsed_pattern, start_token)
    while matched.start != -1:
        changed = True
        rep = _substitute(replace_pattern, matched.variable_to_value)
        sql = sql[: matched.start] + rep + sql[matched.end :]

        repl_tokens = tokenize_sql(rep)
        delta = 0 if len(repl_tokens) == 0 else 1
        if delta > 0 and replace_pattern.startswith("@@") and rep.lower().strip().startswith(first_text):
            delta = 0

        tokens = []
        tokens = tokenize_sql(sql.lower())
        matched, _ = _search_with_end(sql, tokens, parsed_pattern, matched.start_token + delta)

    return sql, tokens, changed


def _search_and_replace_tokens(
    sql: str,
    tokens: list[Token],
    parsed_pattern: Sequence[_Block],
    replace_pattern: str,
    can_batch: bool,
    *,
    max_start: int | None = None,
) -> tuple[str, list[Token], bool]:
    if not parsed_pattern:
        return sql, tokens, False

    if not can_batch:
        matched, _ = _search_with_end(sql, tokens, parsed_pattern, 0, max_start=max_start)
        if matched.start == -1:
            return sql, tokens, False
        return _sequential_replace_from(
            sql, tokens, parsed_pattern, replace_pattern, matched.start_token, False
        )

    first_text = parsed_pattern[0].text
    edits: list[tuple[int, int, str]] = []
    byte_shift = 0
    fallback_byte: int | None = None
    cursor = 0
    while True:
        matched, end_tok = _search_with_end(sql, tokens, parsed_pattern, cursor, max_start=max_start)
        if matched.start == -1:
            break
        rep = _substitute(replace_pattern, matched.variable_to_value)
        if (
            first_text in rep.lower()
            or not _has_balanced_state(rep)
            or _fuses_boundary(sql, matched.start, matched.end, rep)
        ):
            fallback_byte = matched.start + byte_shift
            break
        edits.append((matched.start, matched.end, rep))
        byte_shift += len(rep) - (matched.end - matched.start)
        cursor = end_tok

    changed = False
    if edits:
        changed = True
        parts: list[str] = []
        prev = 0
        for start_idx, end_idx, rep in edits:
            parts.append(sql[prev:start_idx])
            parts.append(rep)
            prev = end_idx
        parts.append(sql[prev:])
        sql = "".join(parts)
        tokens = []
        tokens = tokenize_sql(sql.lower())

    if fallback_byte is None:
        return sql, tokens, changed

    starts = [t.start for t in tokens]
    resume_tok = bisect.bisect_left(starts, fallback_byte)
    return _sequential_replace_from(sql, tokens, parsed_pattern, replace_pattern, resume_tok, changed)


def search_and_replace(sql: str, parsed_pattern: Sequence[_Block], replace_pattern: str) -> str:
    if not parsed_pattern:
        return sql
    tokens = tokenize_sql(sql.lower())
    can_batch = _can_batch_rule(parsed_pattern, replace_pattern)
    sql, _, _ = _search_and_replace_tokens(sql, tokens, parsed_pattern, replace_pattern, can_batch)
    return sql


def _strip_blank_lines(sql: str) -> str:
    return _BLANK_LINES_RE.sub("", sql)


def _split_line_statements(sql: str) -> list[str]:
    """Split ``sql`` after line-ending top-level semicolons without allocating tokens."""
    chunks: list[str] = []
    n = len(sql)
    pos = 0
    prev = 0
    depth = 0
    in_sq = False
    in_dq = False
    find_interesting = _SPLIT_SCAN_RE.search

    while pos < n:
        m = find_interesting(sql, pos)
        if m is None:
            break
        idx = m.start()
        ch = sql[idx]
        if in_sq:
            if ch == "'":
                in_sq = False
            pos = idx + 1
            continue
        if in_dq:
            if ch == '"':
                in_dq = False
            pos = idx + 1
            continue
        if ch == "-":
            if (
                idx + 1 < n
                and sql[idx + 1] == "-"
                and (n - idx < 6 or sql[idx + 2 : idx + 6].lower() != HINT_KEY_WORD)
            ):
                nl = sql.find("\n", idx + 2)
                if nl == -1:
                    break
                pos = nl + 1
                continue
            pos = idx + 1
            continue
        if ch == "/":
            if idx + 1 < n and sql[idx + 1] == "*":
                end = sql.find("*/", idx + 1)
                if end == -1:
                    break
                pos = end + 2
                continue
            pos = idx + 1
            continue
        if ch == "'":
            in_sq = True
            pos = idx + 1
            continue
        if ch == '"':
            in_dq = True
            pos = idx + 1
            continue
        if ch == "(":
            depth += 1
            pos = idx + 1
            continue
        if ch == ")":
            if depth > 0:
                depth -= 1
            pos = idx + 1
            continue

        # ch == ";"
        pos = idx + 1
        if depth == 0:
            end = pos
            while end < n and sql[end] in " \t":
                end += 1
            if end == n:
                chunks.append(sql[prev:end])
                prev = end
                pos = end
            elif sql[end] == "\n":
                end += 1
                chunks.append(sql[prev:end])
                prev = end
                pos = end
            elif sql[end] == "\r" and end + 1 < n and sql[end + 1] == "\n":
                end += 2
                chunks.append(sql[prev:end])
                prev = end
                pos = end

    if prev < n:
        chunks.append(sql[prev:])
    return chunks if chunks else [sql]


def _index_vocab(tokens: Sequence[Token], vocab: frozenset[str]) -> dict[str, int]:
    """Map each token text in ``vocab`` to its last index in ``tokens``."""
    last_pos: dict[str, int] = {}
    for idx, tok in enumerate(tokens):
        txt = tok.text
        if txt in vocab:
            last_pos[txt] = idx
    return last_pos


@functools.lru_cache(maxsize=64)
def _compile_dialect_rules(
    generation: int,
    target_dialect: str,
    session_id: str,
    oracle_temp_prefix: str,
) -> tuple[tuple[_CompiledRule, ...], frozenset[str], bool, tuple[_CompiledRule, ...]]:
    del generation  # cache-invalidation key incremented by set_replacement_patterns_path
    replacement_patterns = load_patterns()[target_dialect]
    compiled: list[_CompiledRule] = []
    vocab: set[str] = set()
    any_mid_semi = False
    semi_regex_rules: list[_CompiledRule] = []

    for pattern, replacement in replacement_patterns:
        blocks, req, tail, has_mid_semi, spans_semi_re = _parse_search_pattern_cached(pattern)
        if has_mid_semi:
            any_mid_semi = True
        rep = replacement.replace("%session_id%", session_id).replace("%temp_prefix%", oracle_temp_prefix)
        rule = _CompiledRule(
            blocks=blocks,
            required_literals=req,
            tail_literals=tail,
            replacement=rep,
            can_batch=_can_batch_rule(blocks, rep),
            spans_semicolon_regex=spans_semi_re,
        )
        compiled.append(rule)
        vocab.update(req)
        if spans_semi_re:
            semi_regex_rules.append(rule)

    return tuple(compiled), frozenset(vocab), any_mid_semi, tuple(semi_regex_rules)


def _translate_chunk(
    sql: str,
    compiled_rules: tuple[_CompiledRule, ...],
    vocab: frozenset[str],
) -> str:
    tokens = tokenize_sql(sql.lower())
    last_pos = _index_vocab(tokens, vocab)
    blank_stripped = False

    for rule_idx, rule in enumerate(compiled_rules):
        if rule_idx == 1 and not blank_stripped:
            # Original translate() strips blank lines after rule 0 even when rule 0 is a no-op.
            stripped = _strip_blank_lines(sql)
            blank_stripped = True
            if stripped != sql:
                sql = stripped
                tokens = []
                tokens = tokenize_sql(sql.lower())
                last_pos = _index_vocab(tokens, vocab)

        req = rule.required_literals
        if req and not all(r in last_pos for r in req):
            continue

        max_start = min(last_pos[r] for r in rule.tail_literals) if rule.tail_literals else None
        sql, tokens, changed = _search_and_replace_tokens(
            sql,
            tokens,
            rule.blocks,
            rule.replacement,
            rule.can_batch,
            max_start=max_start,
        )
        if changed:
            stripped = _strip_blank_lines(sql)
            blank_stripped = True
            if stripped != sql:
                sql = stripped
                tokens = []
                tokens = tokenize_sql(sql.lower())
            last_pos = _index_vocab(tokens, vocab)

    return sql


def _replace_all(s: str, search_str: str, replace_str: str) -> str:
    pos = 0
    while True:
        pos = s.find(search_str, pos)
        if pos == -1:
            break
        s = s[:pos] + replace_str + s[pos + len(search_str) :]
        pos += len(replace_str)
    return s


def translate(
    sql: str,
    target_dialect: str,
    session_id: str | None = None,
    temp_emulation_schema: str | None = None,
) -> str:
    patterns = load_patterns()

    if session_id is None:
        session_id = get_global_session_id()
    else:
        if len(session_id) != 8:
            raise SqlTranslateError(f"Session ID has length {len(session_id)}, should be 8")
        if not session_id[0].isalpha():
            raise SqlTranslateError("Session ID does not start with a letter")
        for ch in session_id[1:]:
            if not ch.isalnum():
                raise SqlTranslateError(f"Illegal character in session ID: {ch}")

    oracle_temp_prefix = ""
    if temp_emulation_schema is not None:
        oracle_temp_prefix = temp_emulation_schema + "."

    if target_dialect not in patterns:
        supported = ", ".join(sorted(patterns.keys()))
        raise SqlTranslateError(
            f"Don't know how to translate to {target_dialect}. Valid target dialects are {supported}"
        )

    lower = target_dialect.lower()
    if lower == "bigquery":
        from .bigquery_spark import translate_bigquery

        sql = translate_bigquery(sql)
    elif lower == "spark":
        from .bigquery_spark import translate_spark

        sql = translate_spark(sql)

    compiled, vocab, any_mid_semi, semi_regex_rules = _compile_dialect_rules(
        _get_patterns_generation(),
        target_dialect,
        session_id,
        oracle_temp_prefix,
    )

    can_split = not any_mid_semi
    if can_split and semi_regex_rules:
        sql_low = sql.lower()
        for rule in semi_regex_rules:
            if not rule.required_literals or all(lit in sql_low for lit in rule.required_literals):
                can_split = False
                break

    chunks = _split_line_statements(sql) if can_split else [sql]

    if len(chunks) > 1:
        out_chunks: list[str] = []
        fell_back = False
        last_chunk_idx = len(chunks) - 1
        for idx, chunk in enumerate(chunks):
            translated_chunk = _translate_chunk(chunk, compiled, vocab)
            if idx < last_chunk_idx and not _chunk_ends_cleanly(translated_chunk):
                fell_back = True
                break
            out_chunks.append(translated_chunk)
        sql = _translate_chunk(sql, compiled, vocab) if fell_back else "".join(out_chunks)
    else:
        sql = _translate_chunk(sql, compiled, vocab)

    sql = _strip_blank_lines(sql)

    if lower in ("impala", "bigquery", "spark"):
        sql = _replace_with_concat(sql)

    return sql


def _replace_with_concat(val: str) -> str:
    tokens = _split_and_keep(val, _QUOTED_CONCAT_RE)
    result: list[str] = []
    for token in tokens:
        if "''" in token and _QUOTED_CONCAT_RE.match(token):
            result.append(_escape_quotes_for_concat(token))
        else:
            result.append(token)
    return "".join(result)


def _split_and_keep(val: str, regex: str | re.Pattern[str]) -> list[str]:
    result: list[str] = []
    pos = 0
    compiled = re.compile(regex) if isinstance(regex, str) else regex
    for m in compiled.finditer(val):
        if m.start() > pos:
            result.append(val[pos : m.start()])
        result.append(m.group())
        pos = m.end()
    if pos < len(val):
        result.append(val[pos:])
    return result


def _escape_quotes_for_concat(s: str) -> str:
    if s == "''":
        return s

    inner = s[1:-1]
    parts = _split_and_keep(inner, "''")
    concat_parts: list[str] = []
    for _i, part in enumerate(parts):
        if part == "''":
            concat_parts.append("'\\047'")
        else:
            escaped = part.replace("'", "")
            escaped = escaped.replace("\\", "\\\\")
            escaped = escaped.replace('"', "\\042")
            escaped = escaped.replace("/", "\\/")
            concat_parts.append("'" + escaped + "'")
    return "CONCAT(" + ",".join(concat_parts) + ")"


def check(sql: str, target_dialect: str) -> list[str]:
    warnings: list[str] = []

    # temp table names
    pattern = re.compile(r"#[0-9a-zA-Z_]+")
    long_temp_names: set[str] = set()
    for m in pattern.finditer(sql):
        name = m.group()
        if len(name) > MAX_TABLE_NAME_LENGTH - 8 - 1:
            long_temp_names.add(name)
    for name in sorted(long_temp_names):
        warnings.append(
            f"Temp table name '{name}' is too long. Temp table names should be shorter than "
            f"{MAX_TABLE_NAME_LENGTH - 8} characters to prevent some DMBSs from throwing an error."
        )

    # normal table names
    pattern2 = re.compile(r"(create|drop|truncate)\s+table +[0-9a-zA-Z_]+", re.IGNORECASE)
    long_names: set[str] = set()
    for m in pattern2.finditer(sql.lower()):
        full_match = sql[m.start() : m.end()]
        name = full_match[full_match.rindex(" ") + 1 :]
        if len(name) > MAX_TABLE_NAME_LENGTH and "#" + name not in long_temp_names:
            long_names.add(name)
    for name in sorted(long_names):
        warnings.append(
            f"Table name '{name}' is too long. Table names should be shorter than "
            f"{MAX_TABLE_NAME_LENGTH} characters to prevent some DMBSs from throwing an error."
        )

    return warnings


def generate_session_id() -> str:
    from .patterns import generate_session_id as _gen

    return _gen()


def set_replacement_patterns_path(path: str | None) -> None:
    from .patterns import set_replacement_patterns_path as _set

    _set(path)
