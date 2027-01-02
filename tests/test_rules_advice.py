# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""규칙 파일 / PG19 pg_plan_advice. PG19 미만에서는 advice 를 쓰지 않는 것을 확인한다."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import advice  # noqa: E402
import analyzer  # noqa: E402
import health  # noqa: E402
import pgexec  # noqa: E402
import rules  # noqa: E402
import sqlguard  # noqa: E402
import upgrade  # noqa: E402
import workload  # noqa: E402

DSN, DB = os.environ.get("PGPLANWISE_TEST_DSN"), "pgplanwise_adv"


def write(d):
    p = os.path.join(tempfile.mkdtemp(), "rules.json")
    with open(p, "w", encoding="utf-8") as f:
        f.write(d if isinstance(d, str) else json.dumps(d, ensure_ascii=False))
    return p


RULE = {"id": "big_cte", "severity": "medium", "when": [{"field": "Node Type", "op": "==", "value": "CTE Scan"},
                                                        {"field": "Plan Rows", "op": ">", "value": 1000}],
        "message": "CTE {Plan Rows}행 {없는 것}", "suggestion": "s"}
PLAN = {"Plan": {"Node Type": "CTE Scan", "Alias": "c", "Plan Rows": 5000, "Total Cost": 1}}


class RulesTest(unittest.TestCase):
    def tearDown(self):
        rules.reset()
        rules.server_num = None

    def ids(self):
        return [f["rule"] for f in analyzer.analyze_plan(PLAN)["findings"]]

    def test_thresholds(self):
        before = rules.current()
        rules.load(write({"format": 1, "version": "v1", "thresholds": {"health.cache_hit": 0.95, "plan.seq_scan_rows": 7, "workload.min_gain": 0.2}}))
        self.assertEqual((health.T["cache_hit"], analyzer.T["seq_scan_rows"], workload.MIN_GAIN), (0.95, 7, 0.2))
        self.assertEqual((rules.loaded["version"], len(rules.loaded["sha256"])), ("v1", 64))
        rules.load(write({"format": 1, "thresholds": {"plan.sort_rows": 5}}))           # 다시 읽으면 앞 파일의 값은 남지 않음
        self.assertEqual((health.T["cache_hit"], analyzer.T["sort_rows"]), (0.9, 5))
        rules.reset()
        self.assertEqual(rules.current(), before)

    def test_dump_is_valid(self):
        self.assertEqual(rules.validate(rules.dump()), [])

    def test_custom_rule(self):
        rules.load(write({"format": 1, "plan_rules": [RULE]}))
        self.assertEqual(self.ids(), ["big_cte"])
        self.assertEqual(analyzer.analyze_plan(PLAN)["findings"][0]["message"], "CTE 5,000행 ")
        rules.load(write({"format": 1, "plan_rules": [dict(RULE, pg_min=19)]}))
        rules.server_num = 180000
        self.assertEqual(self.ids(), [])
        rules.server_num = 190000
        self.assertEqual(self.ids(), ["big_cte"])
        rules.load(write({"format": 1, "plan_rules": [RULE], "disabled": ["big_cte"]}))
        self.assertEqual(self.ids(), [])

    def test_bad_files(self):
        for d, want in (("{", "JSON 이 아님"), ({}, "format"), ({"format": 1, "x": 1}, "알 수 없는 항목: x"),
                        ({"format": 1, "thresholds": {"nope": 1}}, "nope"), ({"format": 1, "thresholds": {"plan.sort_rows": "1"}}, "숫자"),
                        ({"format": 1, "thresholds": {"plan.sort_rows": 1.5}}, "정수"), ({"format": 1, "disabled": ["nope"]}, "nope"),
                        ({"format": 1, "plan_rules": [dict(RULE, id="bad_estimate")]}, "이미 있는 이름"),
                        ({"format": 1, "plan_rules": [dict(RULE, when=[])]}, "조건이 하나 이상"),
                        ({"format": 1, "plan_rules": [dict(RULE, when=[{"field": "a", "op": "~", "value": 1}])]}, "op("),
                        ({"format": 1, "plan_rules": [dict(RULE, severity="x")]}, "severity")):
            with self.assertRaises(ValueError) as cm:
                rules.load(write(d))
            self.assertIn(want, str(cm.exception))
        self.assertIsNone(rules.loaded)

    def test_every_rule_name_listed(self):
        """코드에서 쓰는 이름이 목록에 없으면 끌 수 없다."""
        for mod, names in (("analyzer.py", analyzer.RULE_NAMES), ("health.py", health.CHECK_NAMES)):
            with open(os.path.join(ROOT, mod), encoding="utf-8") as f:
                src = f.read()
            import re
            self.assertEqual(set(re.findall(r'(?:Finding\(\s*|finding\()"(\w+)"', src)), set(names))

    def test_cli(self):
        def run(*a, **env):
            return subprocess.run([sys.executable, os.path.join(ROOT, "pgplanwise.py")] + list(a), stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", env=dict(os.environ, **env))
        good, bad = write({"format": 1, "version": "A", "thresholds": {"health.cache_hit": 0.5}}), write({"format": 2})
        self.assertIn("* health.cache_hit = 0.5 (기본 0.9)", run("rules", "--check", good).stdout)
        self.assertIn("version A", run("rules", PGPLANWISE_RULES=good).stdout)
        self.assertEqual((run("rules", "--check", bad).returncode, run("--rules", bad, "rules").returncode), (1, 1))
        self.assertEqual(json.loads(run("--rules", good, "rules", "--dump").stdout)["thresholds"]["health.cache_hit"], 0.5)


def scan(alias, kind="Seq Scan", **kw):
    return dict({"Node Type": kind, "Relation Name": alias, "Alias": alias}, **kw)


class AdviceTextTest(unittest.TestCase):
    def test_from_plan(self):
        p = {"Node Type": "Aggregate", "Plans": [{"Node Type": "Hash Join", "Plans": [
            {"Node Type": "Nested Loop", "Plans": [scan("a"), {"Node Type": "Memoize", "Plans": [scan("B", "Index Scan", **{"Index Name": "b_i"})]}]},
            {"Node Type": "Hash", "Plans": [{"Node Type": "Merge Join", "Plans": [scan("c"), {"Node Type": "Sort", "Plans": [scan("d")]}]}]}]}]}
        self.assertEqual(advice.from_plan(p), 'JOIN_ORDER(a "B" (c d)) SEQ_SCAN(a) INDEX_SCAN("B" b_i) NESTED_LOOP_MEMOIZE("B") SEQ_SCAN(c) '
                                              'SEQ_SCAN(d) MERGE_JOIN_PLAIN(d) HASH_JOIN((c d)) NO_GATHER(a "B" c d)')
        self.assertEqual(advice.from_plan({"Node Type": "Gather", "Plans": [scan("a")]}), "SEQ_SCAN(a) GATHER(a)")

    def test_unsupported(self):
        for p in ({"Node Type": "Append", "Plans": [scan("a"), scan("b")]},
                  {"Node Type": "Nested Loop", "Plans": [scan("a"), scan("a")]},
                  {"Node Type": "Hash Join", "Plans": [scan("a"), {"Node Type": "Hash", "Plans": [{"Node Type": "Aggregate", "Plans": [scan("b")]}]}]}):
            with self.assertRaises(ValueError):
                advice.from_plan(p)

    def test_injection_rejected(self):
        for t in ("x'; DROP TABLE t; --", "a\\b", "", "a;b"):
            with self.assertRaises(sqlguard.SqlGuardError):
                advice.set_sql(t)


SETUP = """
CREATE EXTENSION pg_stat_statements;
CREATE TABLE c (id int PRIMARY KEY, grp int, nm text); CREATE TABLE o (id int PRIMARY KEY, cid int, amt int);
INSERT INTO c SELECT g, g % 100, 'n' FROM generate_series(1, 20000) g;
INSERT INTO o SELECT g, g % 20000 + 1, g % 1000 FROM generate_series(1, 200000) g;
CREATE INDEX o_cid ON o (cid); CREATE INDEX c_grp ON c (grp);
ALTER TABLE c SET (autovacuum_enabled = off); ALTER TABLE o SET (autovacuum_enabled = off);
"""
Q = "SELECT c.nm, sum(o.amt) FROM c JOIN o ON o.cid = c.id WHERE c.grp = 5 GROUP BY 1"


@unittest.skipUnless(DSN, "PGPLANWISE_TEST_DSN 미설정")
class AdviceIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pgexec.run_psql(DSN, f"DROP DATABASE IF EXISTS {DB};")
        pgexec.run_psql(DSN, f"CREATE DATABASE {DB};")
        cls.dsn = workload.db_dsn(DSN, DB)
        pgexec.run_psql(cls.dsn, SETUP)
        pgexec.run_psql(cls.dsn, "VACUUM ANALYZE c; ")
        pgexec.run_psql(cls.dsn, "VACUUM ANALYZE o;")
        cls.new = workload.server_info(cls.dsn)["num"] >= advice.PG_MIN

    @classmethod
    def tearDownClass(cls):
        pgexec.run_psql(DSN, f"DROP DATABASE IF EXISTS {DB};")

    def cli(self, *a):
        return subprocess.run([sys.executable, os.path.join(ROOT, "pgplanwise.py")] + list(a), stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")

    def test_hint_advice(self):
        r = self.cli("hint", "--dsn", self.dsn, "--sql", Q, "--advice", "SEQ_SCAN(c)", "--format", "json")
        if not self.new:
            self.assertEqual(r.returncode, 1)
            self.assertIn("PG19", r.stderr)
            return
        self.assertEqual(r.returncode, 0, r.stderr)
        x = json.loads(r.stdout)
        self.assertEqual((x["hint_backend"], x["results"][0]["applied"], x["results"][0]["plan_changed"]), ("pg_plan_advice", True, True))
        r = json.loads(self.cli("hint", "--dsn", self.dsn, "--sql", Q, "--advice", "SEQ_SCAN(zz)", "--format", "json").stdout)
        self.assertFalse(r["results"][0]["applied"])

    def test_tune_uses_builtin_on_19(self):
        """인덱스가 있는데 전체 스캔을 하는 경우 → PG19 면 pg_plan_advice 로 실험."""
        dsn = self.dsn + " options='-c random_page_cost=1000 -c cpu_index_tuple_cost=5'"
        r = json.loads(self.cli("tune", "--dsn", dsn, "--sql", "SELECT * FROM c WHERE grp = 5", "--format", "json", "--no-log", "--no-hypo").stdout)
        e = r["experiments"]
        if not self.new:
            self.assertNotEqual(e["hint_backend"], "pg_plan_advice")
            return
        self.assertEqual(e["hint_backend"], "pg_plan_advice")
        self.assertIn(("INDEX_SCAN(c public.c_grp)", True), [(x["label"], x["applied"]) for x in e["results"]])

    def test_restore_old_plan(self):
        """계획이 바뀌어 cost 가 커진 상황 (다른 버전 대신 cost 설정을 바꿔 만든다)."""
        pgexec.run_psql(self.dsn, "SELECT pg_stat_statements_reset(); SELECT id, amt FROM o WHERE cid = 5;")
        before = upgrade.snapshot(self.dsn, min_calls=1)
        worse = self.dsn + " options='-c random_page_cost=1000 -c cpu_index_tuple_cost=5'"
        r = upgrade.compare(before, upgrade.snapshot(worse, queries=before["queries"]))
        upgrade.restore_plans(worse, None, before, r)
        q = next(q for q in r["queries"] if "cid" in q["query"])
        self.assertEqual(q["status"], "worse")
        if not self.new:
            self.assertIsNone(q["plan_advice"])
            return
        self.assertIn("BITMAP_HEAP_SCAN(o)", q["plan_advice"]["advice"])
        self.assertIn("되돌릴 수 있음", upgrade.format_report(r))

    def test_join_plan_round_trip(self):
        """계획 → advice → 다른 조건의 서버에서도 같은 계획."""
        if not self.new:
            return
        old = analyzer.explain_json(self.dsn, Q, False)["Plan"]
        text = advice.from_plan(old)
        other = self.dsn + " options='-c random_page_cost=1000 -c cpu_index_tuple_cost=5 -c parallel_setup_cost=0'"
        self.assertNotEqual(upgrade.shape(analyzer.explain_json(other, Q, False)["Plan"]), upgrade.shape(old))
        root = analyzer.explain_json(other, Q, False, prefix=advice.LOAD + advice.set_sql(text))
        self.assertTrue(advice.applied(root), advice.feedback(root))
        self.assertEqual((upgrade._access(root["Plan"]), upgrade._joins(root["Plan"])), (upgrade._access(old), upgrade._joins(old)))


if __name__ == "__main__":
    unittest.main()
