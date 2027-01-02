# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""업그레이드 비교(snapshot / compare) 테스트. 통합 테스트는 PGPLANWISE_TEST_DSN 필요."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import pgexec  # noqa: E402
import upgrade as u  # noqa: E402
import workload  # noqa: E402

DSN = os.environ.get("PGPLANWISE_TEST_DSN")
DB = "pgplanwise_up"


def scan(kind="Seq Scan", cost=100.0, rel="t", **kw):
    return dict({"Node Type": kind, "Relation Name": rel, "Schema": "public", "Alias": rel, "Total Cost": cost}, **kw)


def snap(plan, error=None, rows=100000, indexes=(), analyzed=True, settings=None, text="SELECT 1"):
    return {"kind": u.SNAPSHOT_KIND, "schema_version": 1, "generated_at": "x", "database": "d", "server_version": "1",
            "server_version_num": 1, "settings": settings or {},
            "tables": {"public.t": {"rows": rows, "bytes": 8192, "analyzed": analyzed, "indexes": list(indexes)}},
            "queries": [{"queryid": "1", "rank": 1, "query": text, "calls": 1, "total_ms": 5.0, "mean_ms": 5.0, "rows": 1,
                         "plan": plan, "error": error}]}


class CompareTest(unittest.TestCase):
    def one(self, a, b):
        return u.compare(a, b)["queries"][0]

    def test_status(self):
        ix = scan("Index Scan", 10, **{"Index Name": "i"})
        for a, b, want in ((scan(), scan(cost=130), "same"), (scan(), scan(cost=300), "cost_up"), (scan(), scan(cost=10), "better"), (ix, scan(), "worse"),
                           (scan(), ix, "better"), (scan(cost=10), ix, "changed")):
            self.assertEqual(self.one(snap(a), snap(b, indexes=["i (a)"]))["status"], want)
        self.assertEqual(self.one(snap(scan()), snap(None, "x"))["status"], "error")
        self.assertEqual(self.one(snap(None, "x"), snap(scan()))["status"], "not_compared")
        self.assertEqual(self.one(snap(scan()), snap(scan(), text="다른 쿼리"))["status"], "not_compared")

    def test_result_node_ignored(self):
        self.assertEqual(u.shape({"Node Type": "Result", "Plans": [scan()]}), u.shape(scan()))

    def test_advice(self):
        ix = scan("Index Scan", 10, **{"Index Name": "gone_ix"})
        r = self.one(snap(ix, indexes=["gone_ix (a)"]), snap(scan()))
        self.assertIn("gone_ix", r["advice"][0])
        self.assertEqual(r["differences"], ["t: Index Scan (gone_ix) → Seq Scan"])
        r = self.one(snap(ix, indexes=["gone_ix (a)"]), snap(scan(), indexes=["gone_ix (a)"], analyzed=False))
        self.assertIn("ANALYZE public.t", r["advice"][0])
        r = self.one(snap(ix, indexes=["gone_ix (a)"]), snap(scan(), indexes=["gone_ix (a)"], rows=1000))
        self.assertIn("행 수가 다름", r["advice"][0])

    def test_environment(self):
        r = u.compare(snap(scan(), settings={"work_mem": "4MB", "jit": "on"}, indexes=["a (x)"]),
                      snap(scan(), settings={"work_mem": "8MB", "jit": "on"}, rows=10))
        self.assertEqual(r["settings_changed"], [{"name": "work_mem", "before": "4MB", "after": "8MB"}])
        self.assertEqual(r["tables_differ"][0]["missing_indexes"], ["a (x)"])
        self.assertIn("먼저 확인", u.format_report(r))

    def test_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            u.save(p, snap(scan()))
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
            self.assertEqual(u.load_snapshot(p)["queries"][0]["rank"], 1)
            with self.assertRaises(RuntimeError):
                u.save(p, {})
            u.save(p, {"kind": "other"}, force=True)
            with self.assertRaises(ValueError):
                u.load_snapshot(p)


@unittest.skipUnless(DSN, "PGPLANWISE_TEST_DSN 미설정")
class SnapshotTest(unittest.TestCase):
    """서버 하나로 '업그레이드 후 달라진 상태' 를 흉내 낸다: 인덱스와 함수를 없애고 설정을 바꿈."""
    @classmethod
    def setUpClass(cls):
        pgexec.run_psql(DSN, f"DROP DATABASE IF EXISTS {DB};")
        pgexec.run_psql(DSN, f"CREATE DATABASE {DB};")
        cls.dsn = workload.db_dsn(DSN, DB)
        pgexec.run_psql(cls.dsn, """
CREATE EXTENSION pg_stat_statements; CREATE SCHEMA app;
CREATE TABLE app.t (id int PRIMARY KEY, a int, d timestamp) WITH (autovacuum_enabled = off);
INSERT INTO app.t SELECT g, g % 5000, timestamp '2024-01-01' + g * interval '1 minute' FROM generate_series(1, 50000) g;
CREATE INDEX t_a ON app.t (a); ANALYZE app.t;
CREATE TABLE app.p (d date, v int) PARTITION BY RANGE (d);
CREATE TABLE app.p1 PARTITION OF app.p FOR VALUES FROM ('2024-01-01') TO ('2024-07-01');
CREATE TABLE app.p2 PARTITION OF app.p FOR VALUES FROM ('2024-07-01') TO ('2025-01-01');
INSERT INTO app.p SELECT date '2024-01-01' + g % 360, g FROM generate_series(1, 5000) g; ANALYZE app.p;
CREATE FUNCTION app.oldfn(int) RETURNS int LANGUAGE sql IMMUTABLE AS 'SELECT $1';
SELECT pg_stat_statements_reset();""")
        cls.work = ["SELECT * FROM app.t WHERE a = 5", "SELECT * FROM app.t WHERE id = app.oldfn(5)",
                    "SELECT count(*) FROM app.t WHERE d < date '2024-01-02'", "UPDATE app.t SET a = a WHERE id = 3"]
        pgexec.run_psql(cls.dsn, "".join(f"{s};\n" * 2 for s in cls.work))
        cls.tmp = tempfile.TemporaryDirectory()
        cls.before = os.path.join(cls.tmp.name, "before.json")
        cls.cli("snapshot", "--dsn", cls.dsn, "--out", cls.before, "--min-calls", "2")
        cls.state = pgexec.run_psql(cls.dsn, "SELECT sum(hashtext(t::text)::bigint) FROM app.t t;")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()
        pgexec.run_psql(DSN, f"DROP DATABASE IF EXISTS {DB};")

    @staticmethod
    def cli(*args, rc=0):
        p = subprocess.run([sys.executable, os.path.join(ROOT, "pgplanwise.py"), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
        if p.returncode != rc:
            raise AssertionError(p.stdout + p.stderr)
        return p.stdout + p.stderr

    def test_1_all_versions_get_plans(self):
        """$n 쿼리도 모든 지원 버전에서 계획을 구한다 (GENERIC_PLAN 이 없는 PG15 이하 포함)."""
        s = u.load_snapshot(self.before)
        self.assertEqual(len(s["queries"]), 4)
        self.assertEqual([q["error"] for q in s["queries"]], [None] * 4)
        self.assertTrue(all("$1" in q["query"] for q in s["queries"]))
        self.assertEqual(s["tables"]["app.t"]["rows"], 50000)
        self.assertIn("t_a (a)", s["tables"]["app.t"]["indexes"])
        self.assertIn("work_mem", s["settings"])
        self.assertEqual(pgexec.run_psql(self.dsn, "SELECT sum(hashtext(t::text)::bigint) FROM app.t t;"), self.state)

    def test_1_same_as_generic_plan(self):
        if workload.server_info(self.dsn)["num"] < 160000:
            return
        ex = workload.Explainer(self.dsn)
        for sql in ("SELECT * FROM app.t WHERE a = $1 AND id > $2", "SELECT count(*) FROM app.p WHERE d = $1 AND v > $2"):
            a, b = (ex.run([dict(q, sql=sql)])[0][0]["Plan"] for q in ({"generic": True}, {"generic": False, "prepare": 2}))
            self.assertEqual(a, b)

    def test_1_partitions_kept(self):
        """값을 NULL 로 넘겨도 파티션이 계획에서 사라지지 않아야 한다 (모든 버전)."""
        root = workload.Explainer(self.dsn).run([{"sql": "SELECT * FROM app.p WHERE d = $1", "prepare": 1}])[0][0]
        rels = {n.get("Relation Name") for n in u.analyzer.walk(root["Plan"])}
        self.assertLessEqual({"p1", "p2"}, rels)

    def test_2_no_change(self):
        r = json.loads(self.cli("compare", "--before", self.before, "--dsn", self.dsn, "--no-log", "--format", "json"))
        self.assertEqual(r["summary"]["same"], 4)
        self.assertEqual((r["tables_differ"], r["settings_changed"]), ([], []))

    def test_3_changed(self):
        pgexec.run_psql(self.dsn, "DROP INDEX app.t_a; DROP FUNCTION app.oldfn(int);")
        pgexec.run_psql(self.dsn, f"ALTER DATABASE {DB} SET random_page_cost = 1.1;")
        after = os.path.join(self.tmp.name, "after.json")
        self.cli("snapshot", "--dsn", self.dsn, "--queries", self.before, "--out", after)
        r = json.loads(self.cli("compare", "--before", self.before, "--after", after, "--no-log", "--format", "json"))
        st = {q["query"]: q for q in r["queries"]}
        self.assertEqual(st["SELECT * FROM app.t WHERE a = $1"]["status"], "worse")
        self.assertIn("t_a", st["SELECT * FROM app.t WHERE a = $1"]["advice"][0])
        self.assertEqual(st["SELECT * FROM app.t WHERE id = app.oldfn($1)"]["status"], "error")
        self.assertIn("random_page_cost", [x["name"] for x in r["settings_changed"]])
        self.assertEqual(r["tables_differ"][0]["missing_indexes"], ["t_a (a)"])
        with open(os.path.join(ROOT, "docs", "compare_json.md"), encoding="utf-8") as f:
            doc = f.read()
        keys = set(r) | set(r["summary"]) | set(r["before"]) | {k for q in r["queries"] for k in q}
        keys |= {k for x in r["tables_differ"] + r["settings_changed"] for k in x}
        self.assertEqual([k for k in sorted(keys) if f"`{k}`" not in doc], [])

    def test_bad_file_queries_rejected(self):
        s = u.load_snapshot(self.before)
        bad = [dict(s["queries"][0], query=x) for x in ("SELECT 1; DROP TABLE app.t", "DROP TABLE app.t", "COMMIT")]
        out = u.snapshot(self.dsn, queries=bad)
        self.assertTrue(all(q["error"] and not q["plan"] for q in out["queries"]))
        self.assertEqual(pgexec.run_psql(self.dsn, "SELECT count(*) FROM app.t;").strip(), "50000")


if __name__ == "__main__":
    unittest.main()
