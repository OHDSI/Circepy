"""Test general translation behavior - ported from OHDSI SqlRender test-translateSql.R"""

import pytest

from circe.sqlrender import translate
from circe.sqlrender.translator import SqlTranslateError, check


class TestGeneralTranslate:
    def test_invalid_target_dialect(self):
        with pytest.raises(SqlTranslateError, match="Don't know how to translate to"):
            translate("SELECT * FROM a;", target_dialect="pwd")

    def test_table_name_too_long_warning(self):
        warnings = check(
            "DROP TABLE abcdefghijklmnopqrstuvwxyz1234567890123456789012345678901234567890",
            "pdw",
        )
        assert len(warnings) > 0
        assert "too long" in warnings[0].lower()

    def test_no_warning_for_short_table_name(self):
        warnings = check("DROP TABLE short_name;", "pdw")
        assert len(warnings) == 0

    def test_list_supported_dialects(self):
        from circe.sqlrender.patterns import load_patterns

        patterns = load_patterns()
        for d in ("duckdb", "postgresql", "oracle", "bigquery"):
            assert d in patterns, f"Missing dialect: {d}"


class TestFastTokenizerAndBatching:
    def test_tokenizer_ascii_matches_unicode_fallback(self):
        from circe.sqlrender.tokenizer import _tokenize_unicode, tokenize_sql

        cases = [
            "",
            "SELECT 1;",
            "".join(chr(i) for i in range(128)),
            "SELECT 1 -- comment\n + 2 --hint keep\n + 3 --hintfoo keep\n + 4 --hi",
            "SELECT /* a */ 1 /**/ + /*/ 2 + /* unclosed",
            "/*/ SELECT 1; /* comment */",
            "/*/ SELECT 1 */",
            "SELECT /*/ 1 /*/ 2;",
            """SELECT '-- not comment', '/* also not */', "col--name", "a'b" FROM t;""",
            "SELECT @@var, @param, #temp_1 FROM cdm.person;",
            "SELECT café_1, 'naïve -- not comment' FROM über_table -- café comment\n;",
        ]
        for sql in cases:
            got = [(t.start, t.end, t.text, t.in_quotes) for t in tokenize_sql(sql)]
            expected = [(t.start, t.end, t.text, t.in_quotes) for t in _tokenize_unicode(sql)]
            assert got == expected, f"Token mismatch on {sql!r}"

    def test_nested_dateadd_and_self_referential_year(self):
        sql = (
            "SELECT DATEADD(day, 30, DATEADD(day, -7, start_date)) AS d,\n"
            "       DATEFROMPARTS(YEAR(start_date), 1, 1) AS jan1\n"
            "INTO #tmp\n"
            "FROM cdm.person;\n"
            "SELECT 1; SELECT 2;\n"
        )
        out = translate(sql, target_dialect="duckdb", session_id="abcd1234")
        assert "DATEADD" not in out
        assert "DATEFROMPARTS" not in out
        assert "YEAR(CAST(start_date AS DATE))" in out
        assert "CREATE TEMP TABLE tmp" in out
        assert "SELECT 1; SELECT 2;" in out

    def test_batched_unbalanced_and_retroactive_match_edge_cases(self):
        # Unbalanced `--comment` inside 2nd match must not drop 2nd or 3rd match
        spark_sql = "SELECT #t1.c1, #t2.c2--comment\n, #t3.c3 FROM t;"
        spark_out = translate(
            spark_sql,
            target_dialect="spark",
            session_id="abcd1234",
            temp_emulation_schema="work",
        )
        assert spark_out == "SELECT abcd1234t1.c1, abcd1234t2.c2--comment\n, abcd1234t3.c3 FROM t;"

        # `/*/` inside 2nd match must not drop 2nd or 3rd match
        duck_sql = "SELECT COUNT_BIG(x), COUNT_BIG(y /*/ ), COUNT_BIG(z);"
        duck_out = translate(duck_sql, target_dialect="duckdb", session_id="abcd1234")
        assert duck_out == "SELECT COUNT(x), COUNT(y /*/ ), COUNT(z);"

        # SQLite nested UNION must not retroactively strip outer paren
        sqlite_sql = "SELECT * FROM ((SELECT (1)) UNION SELECT 2) UNION SELECT 3;"
        sqlite_out = translate(sqlite_sql, target_dialect="sqlite", session_id="abcd1234")
        assert sqlite_out == "SELECT * FROM (SELECT (1) UNION SELECT 2) UNION SELECT 3;"

        # Adjacent-character comment fusion on empty deletion (`#` -> ``)
        assert translate("SELECT -#- #b;", target_dialect="duckdb") == "SELECT -- #b;"
        assert translate("SELECT /#* #b */ 1;", target_dialect="duckdb") == "SELECT /* #b */ 1;"

    def test_cross_statement_and_blank_line_edge_cases(self):
        # Bare \r must not be treated as a line-ending statement split
        assert (
            translate("CREATE INDEX i ON t (c);\rSELECT YEAR(d);", target_dialect="redshift")
            == "-- redshift does not support indexes\rSELECT YEAR(d);"
        )
        # Pre-existing blank line stripped before later rules
        assert (
            translate("ALTER TABLE t ALTER COLUMN col\n \nINT;", target_dialect="postgresql")
            == "ALTER TABLE t ALTER COLUMN col\nINT;"
        )
        # Regex spanning semicolon in PostgreSQL ALTER TABLE rule
        assert (
            translate("ALTER TABLE t ALTER COLUMN c;\n x INT;", target_dialect="postgresql")
            == "ALTER TABLE t  ALTER COLUMN c;\n TYPE  x INT;"
        )
        # Quote-stripping unmasking /* across statement boundary
        spark_out = translate(
            'SELECT "a/*b";\nSELECT COUNT_BIG(x);',
            target_dialect="spark",
            session_id="abcd1234",
            temp_emulation_schema="work",
        )
        assert "COUNT_BIG(x)" in spark_out
        # Oracle paren-creating rule across statement boundary
        oracle_out = translate(
            "SELECT <par_open> 1;\nSELECT 2 <par_close>;",
            target_dialect="oracle",
            session_id="abcd1234",
        )
        assert oracle_out == "SELECT ( 1;\nSELECT 2 ) FROM DUAL;"

    def test_bigquery_nbsp_and_regex_anchors_and_empty_pattern(self):
        from circe.sqlrender.tokenizer import tokenize_sql
        from circe.sqlrender.translator import parse_search_pattern, search, search_and_replace

        # Non-breaking space before BigQuery leading-regex `+` must not loop
        assert translate("SELECT a\xa0+ 'b';", target_dialect="bigquery") == "select CONCAT(a\xa0, 'b');"

        # Start anchor `^` in regex variable matches at token.start
        m = search("SELECT foo bar;", parse_search_pattern("foo @@(^bar)x"))
        assert m.start == 7

        # Trailing regex partial-token replacement
        assert (
            search_and_replace("bar 123bar 456", parse_search_pattern("bar @@([0-9]+)n"), "baz(@@n)")
            == "baz(123)baz(456)"
        )

        # Empty pattern does not raise IndexError
        assert search("", []).start == -1
        assert search("SELECT 1;", []).start == -1
        assert search_and_replace("SELECT 1;", [], "X") == "SELECT 1;"

        # Pre-tokenized search(tokens=...) matches default search()
        sql = "SELECT DATEADD(day, 5, start_date) FROM t;"
        pat = parse_search_pattern("DATEADD(day,@@days,@@date)")
        toks = tokenize_sql(sql.lower())
        assert search(sql, pat, tokens=toks) == search(sql, pat)

        # Immutable _Block prevents cache poisoning
        blocks = parse_search_pattern("SELECT @@a FROM @@b;")
        with pytest.raises(AttributeError):
            blocks[0].text = "POISONED"  # type: ignore[misc]

    def test_custom_mid_semicolon_pattern_still_matches(self, tmp_path):
        from circe.sqlrender.translator import set_replacement_patterns_path

        csv_path = tmp_path / "custom_patterns.csv"
        csv_path.write_text(
            'target,pattern,replacement\n"custom","SELECT 1; SELECT 2;","SELECT 3;"\n',
            encoding="utf-8",
        )
        try:
            set_replacement_patterns_path(str(csv_path))
            assert translate("SELECT 1;\nSELECT 2;", target_dialect="custom") == "SELECT 3;"
        finally:
            set_replacement_patterns_path(None)
