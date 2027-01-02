# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""rewrite / script / capture / trend."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import applyscript  # noqa: E402
import htmlreport  # noqa: E402
import pgexec  # noqa: E402
import rewrite  # noqa: E402
import trend  # noqa: E402
import workload  # noqa: E402

DSN, DB = os.environ.get("PGPLANWISE_TEST_DSN"), "pgplanwise_rw"


class SuggestTest(unittest.TestCase):
    def names(self, sql):
        return [x["check"] for x in rewrite.suggest(sql)]

    def new(self, sql):
        return next((x["rewritten"] for x in rewrite.suggest(sql) if x["rewritten"]), None)

    def test_dates(self):
        self.assertEqual(self.new("SELECT 1 FROM o WHERE date(o.at) = $1 AND x = 2"),
                         "SELECT 1 FROM o WHERE o.at >= CAST($1 AS date) AND o.at < CAST($1 AS date) + 1 AND x = 2")
        self.assertEqual(self.new("SELECT 1 FROM o WHERE at::date = date $1"), "SELECT 1 FROM o WHERE at >= date $1 AND at < date $1 + 1")
        self.assertEqual(self.new("SELECT 1 FROM o WHERE CAST(at AS date) = '2026-01-01'"),
                         "SELECT 1 FROM o WHERE at >= CAST('2026-01-01' AS date) AND at < CAST('2026-01-01' AS date) + 1")
        for same in ("SELECT 1 FROM o WHERE date(at) > $1", "SELECT 1 FROM o WHERE date(at) = $1 + 3", "SELECT 1 FROM o WHERE mydate(at) = $1"):
            self.assertIsNone(self.new(same), same)

    def test_arrays(self):
        self.assertEqual(self.new("SELECT 1 FROM o WHERE $1 = ANY(o.tags)"), "SELECT 1 FROM o WHERE o.tags @> ARRAY[$1]")
        self.assertIsNone(self.new("SELECT 1 FROM o WHERE NOT ($1 = ANY(tags))"))       # NULL 이 있으면 결과가 달라짐
        self.assertEqual(self.names("SELECT 1 FROM o WHERE id = ANY($1)"), [])

    def test_explain_only(self):
        for sql, want in (
                ("SELECT 1 FROM a WHERE id NOT IN (SELECT x FROM b)", "not_in_subquery"),
                ("SELECT 1 FROM a WHERE (SELECT count(*) FROM b WHERE b.x = a.id) > $1", "count_exists"),
                ("SELECT 1 FROM a ORDER BY id LIMIT $1 OFFSET $2", "offset_paging"),
                ("SELECT 1 FROM a ORDER BY random() LIMIT 1", "order_by_random"),
                ("SELECT 1 FROM a UNION SELECT 1 FROM b", "union_dedup"),
                ("SELECT 1 FROM a JOIN b ON lower(a.x) = b.x", "function_on_join"),
                ("SELECT 1 FROM a WHERE to_char(at, $1) = $2", "to_char_filter"),
                ("SELECT DISTINCT a.x FROM a JOIN b ON a.id = b.id", "distinct_on_join")):
            self.assertEqual(self.names(sql), [want])
            self.assertIsNone(self.new(sql))
        for ok in ("SELECT 1 FROM a WHERE id NOT IN (1, 2)", "SELECT 1 FROM a UNION ALL SELECT 1 FROM b", "SELECT 1 FROM a LIMIT 1 OFFSET 0",
                   "SELECT 'NOT IN (SELECT 1) UNION date(at) = ''x''' FROM a", "SELECT count(*) FROM a WHERE n > 0"):
            self.assertEqual(self.names(ok), [], ok)


def cap(hour, queries, size=1 << 20, since="s", day=1):
    return {"kind": trend.KIND, "schema_version": 1, "at": f"2027-01-{day:02d}T{hour:02d}:00:00+00:00", "database": "d", "server_version": "18",
            "server_version_num": 180000, "stats_since": since, "tables": {"public.t": {"bytes": size, "rows": 1}},
            "queries": [{"queryid": i, "query": f"q{i}", "calls": c, "ms": ms, "rows": c, "blocks": c * 10, "temp": 0} for i, c, ms in queries]}


class TrendTest(unittest.TestCase):
    def kinds(self, *caps):
        r = trend.compare(*caps)
        return {q["queryid"]: q["kinds"] for q in r["queries"]}, r

    def test_kinds(self):
        k, r = self.kinds(cap(0, [("a", 100, 1000), ("b", 10, 5000), ("s", 10, 5000)]), cap(1, [("a", 200, 2000), ("b", 20, 10000), ("s", 20, 10000)]),
                          cap(2, [("a", 300, 6000), ("b", 120, 60000), ("s", 30, 15000), ("n", 5, 3000), ("tiny", 5, 3)]))
        self.assertEqual(k, {"a": ["slower"], "b": ["more_calls"], "n": ["new"]})
        self.assertEqual([q["queryid"] for q in r["queries"]], ["b", "a", "n"])          # 늘어난 시간 순
        self.assertEqual(r["queries"][1]["extra_ms"], 3000)

    def test_different_lengths(self):
        """구간 길이가 달라도 시간당으로 비교한다."""
        k, _ = self.kinds(cap(0, [("a", 0, 0)]), cap(1, [("a", 100, 2000)]), cap(7, [("a", 700, 14000)]))
        self.assertEqual(k, {})

    def test_reset(self):
        k, r = self.kinds(cap(0, [("a", 100, 1000)]), cap(1, [("a", 200, 2000)]), cap(2, [("a", 50, 5000)], since="t"))
        self.assertTrue(r["stats_reset_between"])
        self.assertEqual((k["a"], r["queries"][0]["calls_after"]), (["slower"], 50))
        self.assertIn("초기화", trend.format_report(r))

    def test_growth(self):
        _, r = self.kinds(cap(0, []), cap(0, [], 50 << 20, day=2), cap(0, [], 101 << 20, day=3))
        self.assertEqual((r["growth"][0]["grown_bytes"], r["bytes_per_day"]), (100 << 20, 50 << 20))
        _, r = self.kinds(cap(0, []), cap(1, []), cap(2, [], 101 << 20))
        self.assertIsNone(r["bytes_per_day"])                                             # 몇 시간으로 하루치를 어림하지 않음
        trend.format_report(r)

    def test_pick(self):
        d = tempfile.mkdtemp()
        for h in (0, 1):
            trend.save(cap(h, []), d)
        with self.assertRaises(ValueError) as cm:
            trend.pick(d)
        self.assertIn("3개 이상", str(cm.exception))
        for h in (2, 3):
            trend.save(cap(h, []), d)
        self.assertEqual([c["at"][11:13] for c in trend.pick(d)], ["01", "02", "03"])
        trend.save(dict(cap(4, []), database="other"), d)
        with self.assertRaises(ValueError):
            trend.pick(d)
        self.assertEqual(len(trend.pick(d, "d")), 3)


def rec(n, cols, include=(), pred=None, conc=True, table="public.t"):
    ddl = workload.make_ddl(table, cols, include, pred) + ";"
    return {"priority": n, "table": table, "columns": cols, "include": list(include), "predicate": pred, "ddl": ddl, "verified": True,
            "ddl_concurrently": ddl.replace("INDEX ON", "INDEX CONCURRENTLY ON", 1) if conc else None, "estimated_saved_ms": 1, "estimated_saved_pct": 50,
            "estimated_size_bytes": 1, "queries": [{"rank": 1}]}


class ScriptTest(unittest.TestCase):
    R = {"generated_at": "x", "database": "d", "server_version": "18", "cleanup": {"items": []}, "statistics": []}

    def test_names(self):
        n = applyscript.index_name
        self.assertEqual(n(rec(1, ["a", "b DESC"])), "t_a_b_DESC_ptidx")
        self.assertNotEqual(n(rec(1, ["a"])), n(rec(1, ["a"], ["b"])))
        self.assertNotEqual(n(rec(1, ["a"], pred="x IS NULL")), n(rec(1, ["a"], pred="y IS NULL")))
        self.assertLessEqual(len(n(rec(1, ["아주긴컬럼이름" * 5])).encode("utf-8")), 63)
        self.assertEqual(n(rec(1, ["a"], table='"S".\"Big T\"')), "Big T_a_ptidx")

    def test_build(self):
        up, down = applyscript.build(dict(self.R, indexes=[rec(1, ["a"]), rec(2, ["b"], conc=False)]))
        self.assertIn("CREATE INDEX CONCURRENTLY t_a_ptidx ON public.t (a);", up)
        self.assertIn("CREATE INDEX t_b_ptidx ON public.t (b);", up)
        self.assertLess(up.index("lock_timeout = '5s'"), up.index("t_b_ptidx ON"))
        self.assertGreater(up.index("lock_timeout = '5s'"), up.index("t_a_ptidx ON"))      # CONCURRENTLY 에는 걸지 않음
        self.assertIn("DROP INDEX CONCURRENTLY IF EXISTS public.t_a_ptidx;", down)
        self.assertNotIn("t_a_ptidx", applyscript.build(dict(self.R, indexes=[rec(1, ["a"]), rec(2, ["b"])]), [2])[0])
        for bad in (dict(r=dict(self.R, indexes=[])), dict(r=dict(self.R, indexes=[rec(1, ["a"])]), pick=[9])):
            with self.assertRaises(ValueError):
                applyscript.build(**bad)


SETUP = """
CREATE EXTENSION pg_stat_statements; CREATE EXTENSION hypopg;
CREATE TABLE o (id int PRIMARY KEY, at timestamptz, naive timestamp, d date, tags text[], cid int, pad text);
INSERT INTO o SELECT g, '2026-01-01'::timestamptz + g * interval '7 min', '2026-01-01'::timestamp + g * interval '7 min', '2026-01-01'::date + g / 200,
  CASE WHEN g % 50 = 0 THEN NULL ELSE ARRAY['t' || g % 1000, NULL] END, g % 5000, repeat('x', 40) FROM generate_series(1, 60000) g;
CREATE INDEX o_at ON o (at); CREATE INDEX o_naive ON o (naive); CREATE INDEX o_tags ON o USING gin (tags);
ALTER TABLE o SET (autovacuum_enabled = off);
"""


@unittest.skipUnless(DSN, "PGPLANWISE_TEST_DSN 미설정")
class RewriteIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pgexec.run_psql(DSN, f"DROP DATABASE IF EXISTS {DB};")
        pgexec.run_psql(DSN, f"CREATE DATABASE {DB};")
        cls.dsn, cls.dir = workload.db_dsn(DSN, DB), tempfile.mkdtemp()
        pgexec.run_psql(cls.dsn, SETUP)
        pgexec.run_psql(cls.dsn, "VACUUM ANALYZE o;")

    @classmethod
    def tearDownClass(cls):
        pgexec.run_psql(DSN, f"DROP DATABASE IF EXISTS {DB};")

    def cli(self, *args):
        out = subprocess.run([sys.executable, os.path.join(ROOT, "pgplanwise.py")] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def test_rewritten_query_returns_the_same_rows(self):
        for sql in ("SELECT id FROM o WHERE date(at) = '2026-03-08'", "SELECT id FROM o WHERE naive::date = date '2026-03-08' AND cid > 3",
                    "SELECT id FROM o WHERE CAST(at AS date) = '2026-03-08'::date", "SELECT id FROM o WHERE 't5' = ANY(tags)"):
            s = [x for q in rewrite.run(self.dsn, sql)["queries"] for x in q["suggestions"]]
            self.assertEqual(len(s), 1, sql)
            self.assertLess(s[0]["cost_after"], s[0]["cost_before"] * 0.5, sql)
            for tz in ("UTC", "America/New_York"):                  # 서머타임이 바뀌는 날 포함
                got = [pgexec.run_psql(self.dsn, f"SET timezone = '{tz}'; {q} ORDER BY id;") for q in (sql, s[0]["rewritten"])]
                self.assertTrue(got[0].strip())
                self.assertEqual(got[0], got[1], sql)

    def test_wrong_column_type_left_alone(self):
        self.assertEqual(rewrite.run(self.dsn, "SELECT id FROM o WHERE d::date = '2026-03-08'")["queries"], [])

    def test_flow(self):
        """capture → workload → script → 적용 → 되돌리기 → trend → report."""
        caps = os.path.join(self.dir, "caps")
        q = "".join(f"SELECT count(pad) FROM o WHERE cid = {i};" for i in range(40))
        pgexec.run_psql(self.dsn, "SELECT pg_stat_statements_reset();")
        for extra in ("", "SELECT count(*) FROM o WHERE date(at) = '2026-03-08';"):
            self.cli("capture", "--dsn", self.dsn, "--dir", caps)
            pgexec.run_psql(self.dsn, q + extra)
            time.sleep(1.1)
        self.cli("capture", "--dsn", self.dsn, "--dir", caps)
        old, trend.MIN_MS = trend.MIN_MS, 0.0
        try:
            r = trend.compare(*trend.pick(caps))
        finally:
            trend.MIN_MS = old
        self.assertEqual([x["query"] for x in r["queries"] if "new" in x["kinds"]], ["SELECT count(*) FROM o WHERE date(at) = $1"])

        files = {}
        for name, args in (("w", ["workload", "--min-calls", "1", "--no-log"]), ("r", ["rewrite", "--min-calls", "1"])):
            files[name] = os.path.join(self.dir, name + ".json")
            with open(files[name], "w", encoding="utf-8") as f:
                f.write(self.cli(*args, "--dsn", self.dsn, "--format", "json"))
        files["t"] = os.path.join(self.dir, "t.json")
        with open(files["t"], "w", encoding="utf-8") as f:
            f.write(self.cli("trend", "--dir", caps, "--format", "json"))
        out = os.path.join(self.dir, "apply.sql")
        self.cli("script", "--in", files["w"], "--out", out, "--with-cleanup")

        def psql(path):
            clean, env = pgexec._env(self.dsn)
            return subprocess.run(["psql", "-X", "-d", clean, "-f", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", env=env)
        count = "SELECT count(*) FILTER (WHERE indisvalid) FROM pg_index WHERE indexrelid::regclass::text LIKE '%ptidx';"
        r = psql(out)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertGreater(int(pgexec.run_psql(self.dsn, count)), 0)
        r = psql(out[:-4] + "_rollback.sql")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(int(pgexec.run_psql(self.dsn, count)), 0)

        page = os.path.join(self.dir, "r.html")
        self.cli("report", "--in", files["r"], "--in", files["t"], "--out", page)
        with open(page, encoding="utf-8") as f:
            h = f.read()
        for w in ("기간별 변화", "쿼리 고치기 제안"):
            self.assertTrue(w in h, w)
        with open(os.path.join(ROOT, "docs", "json.md"), encoding="utf-8") as f:
            doc = f.read()
        for name in ("r", "t"):
            with open(files[name], encoding="utf-8") as f:
                self.assertEqual([k for k in json.load(f) if f"`{k}`" not in doc], [])
        for c in rewrite.CHECKS:
            self.assertTrue(f"`{c[0]}`" in doc, c[0])


if __name__ == "__main__":
    unittest.main()
