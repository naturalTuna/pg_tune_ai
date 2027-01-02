# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""현장용 명령: plan-log / effect / report."""
import csv
import gzip
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import analyzer  # noqa: E402
import effect  # noqa: E402
import htmlreport  # noqa: E402
import pgexec  # noqa: E402
import planlog  # noqa: E402
import sqlguard  # noqa: E402
import workload  # noqa: E402

DSN = os.environ.get("PGPLANWISE_TEST_DSN")
DB = "pgplanwise_fd"


def plan(sql, cond="(cust = 777)", rows=5, **kw):
    return {"Query Text": sql, "Plan": dict({
        "Node Type": "Seq Scan", "Relation Name": "ord", "Alias": "ord", "Startup Cost": 0, "Total Cost": 9000, "Plan Rows": 5,
        "Actual Startup Time": 0.1, "Actual Total Time": 50.0, "Actual Rows": rows, "Actual Loops": 1,
        "Filter": cond, "Rows Removed by Filter": 99995}, **kw)}


LOGS = [(50.0, plan("SELECT * FROM ord WHERE cust = 777\n  AND note <> 'SECRET''VAL';", "((cust = 777) AND (note <> 'SECRET''VAL'::text))")),
        (70.5, plan("SELECT * FROM ord WHERE cust = 888\n  AND note <> 'x';", "((cust = 888) AND (note <> 'x'::text))")),
        (10.0, plan("PREPARE q(int, text) AS SELECT id FROM ord WHERE cust = $1")),
        (99.0, plan("SELECT set_config('a', 'b', false)"))]


def stderr_log():
    out = "2027-01-01 10:00:00.000 KST [1] LOG:  checkpoint starting: time\n"
    for ms, p in LOGS:
        out += f"2027-01-01 10:00:01.000 KST [1] u@d LOG:  duration: {ms} ms  plan:\n"
        out += "".join("\t" + ln + "\n" for ln in json.dumps(p, indent=2, ensure_ascii=False).splitlines())
    out += "2027-01-01 10:00:02.000 KST [1] LOG:  duration: 5.0 ms  plan:\n\tQuery Text: SELECT 1\n\tResult  (cost=0..1)\n"
    return out + '2027-01-01 10:00:03.000 KST [1] LOG:  duration: 5.0 ms  plan:\n\t{\n\t  "Query Text": "SELECT\n'


def csv_log():
    f = io.StringIO()
    w = csv.writer(f, quoting=csv.QUOTE_ALL)
    for ms, p in LOGS:
        f.write("2027-01-01 10:00:01.000 KST,")       # PG 는 시각은 따옴표 없이, 문자열은 항상 따옴표로 쓴다
        w.writerow(["u", "app", "1", "[local]", "x", "1", "SELECT", "t", "0/1", "0", "LOG", "00000",
                    f"duration: {ms} ms  plan:\n" + json.dumps(p, indent=2)] + [""] * 9)
    return f.getvalue()


def json_log():
    return "".join(json.dumps({"timestamp": "2027-01-01 10:00:01.000 KST", "dbname": "app", "error_severity": "LOG",
                               "message": f"duration: {ms} ms  plan:\n" + json.dumps(p, indent=2)}) + "\n" for ms, p in LOGS)


class PlanLogTest(unittest.TestCase):
    def run_on(self, text, name="a.log", **kw):
        path = os.path.join(tempfile.mkdtemp(), name)
        data = text.encode("utf-8")
        with open(path, "wb") as f:
            f.write(gzip.compress(data) if name.endswith(".gz") else data)
        return planlog.run([path], **kw)

    def test_same_result_from_every_format(self):
        rs = [self.run_on(stderr_log()), self.run_on(csv_log(), "a.csv"), self.run_on(json_log(), "a.json"),
              self.run_on(csv_log(), "a.csv.gz")]
        for r in rs:
            self.assertEqual([(q["calls"], q["max_ms"]) for q in r["queries"]], [(2, 70.5), (1, 10.0)])
            self.assertEqual(r["queries"][0]["query"], "SELECT * FROM ord WHERE cust = ? AND note <> ?")
            self.assertEqual(r["period"]["from"], "2027-01-01 10:00:01")
            self.assertEqual([(x["ddl"], len(x["queries"]), x["verified"]) for x in r["indexes"]],
                             [("CREATE INDEX ON ord (cust);", 2, False)])          # <> 컬럼은 키에 넣지 않음
        self.assertEqual((rs[0]["summary"]["text_format_plans"], rs[0]["summary"]["broken_plans"]), (1, 1))

    def test_values_hidden(self):
        r = self.run_on(stderr_log())
        out = json.dumps(r, ensure_ascii=False) + planlog.format_report(r)
        for v in ("SECRET", "777", "888"):
            self.assertNotIn(v, out)

    def test_filters(self):
        self.assertEqual(self.run_on(stderr_log(), min_ms=60)["queries"][0]["calls"], 1)
        self.assertEqual(self.run_on(csv_log(), log_db="other")["queries"], [])
        self.assertIn("auto_explain", planlog.format_report(self.run_on("2027-01-01 LOG:  hello\n")))
        self.assertEqual(self.run_on("")["queries"], [])

    def test_mask_literals(self):
        m = sqlguard.mask_literals
        self.assertEqual(m("SELECT a1, \"c 2\" FROM t2 WHERE x = 1.5 AND y IN (1,2, 3) AND z = E'a\\'b' -- c\n LIMIT 5;"),
                         'SELECT a1, "c 2" FROM t2 WHERE x = ? AND y IN (?) AND z = ? LIMIT ?')
        self.assertEqual(m("WHERE a = $1 AND b = -3"), "WHERE a = $1 AND b = -?")

    def test_indexable_columns(self):
        self.assertEqual(analyzer.indexable_columns("((a = 1) AND (b <> 2) AND (c > 3) AND (c <> 5))"), ["a", "c"])


def old(**kw):
    return dict({"queryid": "1", "rank": 1, "query": "q", "calls": 100, "total_ms": 1000.0, "mean_ms": 10.0,
                 "shared_blks_hit": 900, "shared_blks_read": 100}, **kw)


class EffectTest(unittest.TestCase):
    def test_delta(self):
        d = effect.delta(old(), {"calls": 150, "total_ms": 1050.0, "blocks": 1100}, False)
        self.assertEqual(d, {"calls": 50, "ms": 50.0, "blocks": 100})
        d = effect.delta(old(), {"calls": 30, "total_ms": 30.0, "blocks": 60}, False)      # 호출 수가 줄었으면 초기화된 것
        self.assertEqual(d, {"calls": 30, "ms": 30.0, "blocks": 60})
        d = effect.delta(old(), {"calls": 200, "total_ms": 2000.0, "blocks": 60}, True)
        self.assertEqual(d["calls"], 200)
        self.assertIsNone(effect.delta(old(), None, False))

    def test_judge(self):
        self.assertEqual([effect.judge(10, x) for x in (1, 9, 11.9, 13)], ["faster", "same", "same", "slower"])
        self.assertEqual(effect.judge(0.001, 0.009), "same")

    def test_wrong_file(self):
        p = os.path.join(tempfile.mkdtemp(), "x.json")
        with open(p, "w") as f:
            f.write("[]")
        for fn in (effect.load, htmlreport.load):
            with self.assertRaises(ValueError):
                fn(p)


class ReportTest(unittest.TestCase):
    def test_escape_and_self_contained(self):
        r = planlog.run([self.log()])
        r["queries"][0]["query"] = "SELECT '<script>alert(1)</script>'"
        r["files"] = ["<img src=x>"]
        h = htmlreport.render([dict(r, command="plan-log", schema_version=1)], "제목 <b>", "A&B")
        for bad in ("<script", "<img", "제목 <b>", "http://", "https://", "url("):
            self.assertNotIn(bad, h)
        self.assertIn("&lt;script&gt;", h)
        self.assertIn("A&amp;B", h)

    def log(self):
        p = os.path.join(tempfile.mkdtemp(), "a.log")
        with open(p, "w", encoding="utf-8") as f:
            f.write(stderr_log())
        return p


SETUP = """
CREATE EXTENSION pg_stat_statements; CREATE EXTENSION hypopg;
CREATE TABLE ord (id int PRIMARY KEY, cust int, note text);
INSERT INTO ord SELECT g, g % 20000, repeat('x', 60) FROM generate_series(1, 100000) g;
ALTER TABLE ord SET (autovacuum_enabled = off);
"""


@unittest.skipUnless(DSN, "PGPLANWISE_TEST_DSN 미설정")
class FieldIntegrationTest(unittest.TestCase):
    """workload → 추천 적용 → effect → report 를 실제로 이어서."""
    @classmethod
    def setUpClass(cls):
        pgexec.run_psql(DSN, f"DROP DATABASE IF EXISTS {DB};")
        pgexec.run_psql(DSN, f"CREATE DATABASE {DB};")
        cls.dsn, cls.dir = workload.db_dsn(DSN, DB), tempfile.mkdtemp()
        pgexec.run_psql(cls.dsn, SETUP)
        pgexec.run_psql(cls.dsn, "VACUUM ANALYZE ord;")

    @classmethod
    def tearDownClass(cls):
        pgexec.run_psql(DSN, f"DROP DATABASE IF EXISTS {DB};")

    def cli(self, *args, rc=0):
        out = subprocess.run([sys.executable, os.path.join(ROOT, "pgplanwise.py")] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
        self.assertEqual(out.returncode, rc, out.stderr)
        return out.stdout

    def path(self, name, text=None):
        p = os.path.join(self.dir, name)
        if text is not None:
            with open(p, "w", encoding="utf-8") as f:
                f.write(text)
        return p

    def test_flow(self):
        q = "SELECT id, note FROM ord WHERE cust = {};\n"
        pgexec.run_psql(self.dsn, "SELECT pg_stat_statements_reset();")
        pgexec.run_psql(self.dsn, "".join(q.format(i) for i in range(20)))
        w = self.path("w.json", self.cli("workload", "--dsn", self.dsn, "--min-calls", "2", "--no-log", "--format", "json"))
        with open(w, encoding="utf-8") as f:
            ddl = json.load(f)["indexes"][0]["ddl"]
        r = json.loads(self.cli("effect", "--dsn", self.dsn, "--before", w, "--no-log", "--format", "json"))
        self.assertEqual((r["summary"]["no_data"], r["indexes"][0]["index"]), (1, None))
        pgexec.run_psql(self.dsn, ddl)
        pgexec.run_psql(self.dsn, "".join(q.format(i) for i in range(20)))
        e = self.path("e.json", self.cli("effect", "--dsn", self.dsn, "--before", w, "--no-log", "--format", "json"))
        with open(e, encoding="utf-8") as f:
            r = json.load(f)
        self.assertEqual((r["summary"]["faster"], r["summary"]["indexes_applied"]), (1, 1))
        x = r["queries"][0]
        self.assertEqual((x["calls_before"], x["calls_after"], x["indexes_applied"]), (20, 20, [1]))
        self.assertLess(x["blocks_after"], x["blocks_before"] / 10)
        self.assertGreater(r["summary"]["saved_ms_by_indexes"], 0)
        with open(os.path.join(ROOT, "docs", "json.md"), encoding="utf-8") as f:
            doc = f.read()
        keys = set(r) | set(x) | set(r["summary"]) | set(r["options"])
        self.assertEqual([k for k in keys if f"`{k}`" not in doc], [])
        self.assertIn("빨라짐", self.cli("effect", "--dsn", self.dsn, "--before", w, "--no-log"))

        i = self.path("i.json", self.cli("index-check", "--dsn", self.dsn, "--format", "json"))
        p = self.path("p.json", self.cli("plan-log", "--file", self.path("a.log", stderr_log()), "--no-log", "--format", "json"))
        sn = self.path("s.json")
        self.cli("snapshot", "--dsn", self.dsn, "--out", sn)
        c = self.path("c.json", self.cli("compare", "--before", sn, "--dsn", self.dsn, "--no-log", "--format", "json"))
        h = self.path("h.json", self.cli("health", "--dsn", self.dsn, "--no-log", "--format", "json"))
        out = self.path("r.html")
        args = ["report", "--out", out] + [a for f in (w, e, i, p, c, h) for a in ("--in", f)]
        self.cli(*args)
        self.cli(*args, rc=1)                                       # 있는 파일은 덮어쓰지 않음
        self.assertEqual(oct(os.stat(out).st_mode & 0o777), "0o600")
        with open(out, encoding="utf-8") as f:
            html = f.read()
        for name in [v for k, v in htmlreport.NAME.items() if k not in ("trend", "rewrite")]:
            self.assertTrue(name in html, name)

    def test_plan_log_verified(self):
        """로그의 쿼리를 실제 DB 에서 hypopg 로 검증."""
        pgexec.run_psql(self.dsn, "DROP INDEX IF EXISTS ord_cust_idx;")
        r = planlog.run([self.path("b.log", stderr_log())], self.dsn)
        self.assertTrue(r["summary"]["hypopg"])
        self.assertEqual([(x["table"], x["columns"][0], x["verified"]) for x in r["indexes"]], [("public.ord", "cust", True)])
        self.assertNotIn("SECRET", json.dumps(r))


if __name__ == "__main__":
    unittest.main()
