# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""실제 PostgreSQL 통합 테스트.

  PGPLANWISE_TEST_DSN="host=/tmp port=5432 user=postgres dbname=postgres" python3 -m unittest tests.test_integration
  (없으면 건너뜀. pgplanwise_it 스키마를 만들고 끝나면 지움. hypopg 가 있으면 verify 테스트도 수행)
"""
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import analyzer  # noqa: E402
import index_check  # noqa: E402
import pgexec  # noqa: E402
import sqlguard  # noqa: E402
import tunelog  # noqa: E402
import verifier  # noqa: E402

DSN = os.environ.get("PGPLANWISE_TEST_DSN")


def q(sql, **v):
    return pgexec.run_psql(DSN, sql, v).strip()


@unittest.skipUnless(DSN, "PGPLANWISE_TEST_DSN 미설정")
class IntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        q("""
DROP SCHEMA IF EXISTS pgplanwise_it CASCADE;
CREATE SCHEMA pgplanwise_it;
SET search_path = pgplanwise_it;
CREATE TABLE orders (id int PRIMARY KEY, status varchar(10), amt int, "Region" int, note text);
INSERT INTO orders SELECT g, CASE WHEN g % 100 = 0 THEN 'A' ELSE 'B' END, g % 1000, g % 50, 'n' || g
  FROM generate_series(1, 200000) g;
CREATE TABLE victim (id int);
INSERT INTO victim SELECT generate_series(1, 10);
CREATE TABLE ic (a int, b int, c text);
CREATE INDEX ic_expr ON ic (a, lower(c));
CREATE INDEX ic_partial ON ic (a) WHERE b > 0;
CREATE INDEX ic_dup1 ON ic (b);
CREATE INDEX ic_dup2 ON ic (b);
CREATE INDEX ic_gin_like ON ic USING hash (b);
ANALYZE orders; ANALYZE victim;
""")
        cls.hypopg = q("SELECT count(*) FROM pg_available_extensions WHERE name='hypopg'") == "1"
        if cls.hypopg:
            q("CREATE EXTENSION IF NOT EXISTS hypopg")
        cls.dsn = DSN + " options='-c search_path=pgplanwise_it'"

    @classmethod
    def tearDownClass(cls):
        q("DROP SCHEMA IF EXISTS pgplanwise_it CASCADE")

    def victim_count(self):
        return int(q("SELECT count(*) FROM pgplanwise_it.victim"))

    # --- 데이터 보호 -------------------------------------------------------
    def test_analyze_cte_delete_not_committed(self):
        sql = "WITH d AS (DELETE FROM victim WHERE id <= 5 RETURNING *) SELECT count(*) FROM d"
        with self.assertRaises(RuntimeError) as cm:        # READ ONLY 트랜잭션 → 에러
            analyzer.explain_json(self.dsn, sql, analyze=True)
        self.assertIn("read-only", str(cm.exception))
        self.assertEqual(self.victim_count(), 10)

    def test_analyze_dml_rolled_back(self):
        root = analyzer.explain_json(self.dsn, "/* c */ DELETE FROM victim WHERE id <= 5", analyze=True)
        self.assertIn("Plan", root)
        self.assertEqual(self.victim_count(), 10)

    def test_multi_statement_rejected(self):
        with self.assertRaises(sqlguard.SqlGuardError):
            analyzer.explain_json(self.dsn, "SELECT 1; DROP TABLE victim", analyze=False)
        self.assertEqual(self.victim_count(), 10)

    def test_index_ddl_injection_blocked(self):
        with self.assertRaises(sqlguard.SqlGuardError):
            verifier.verify_candidate(self.dsn, "SELECT 1",
                                      "CREATE INDEX ON orders ((1)) $pgplanwise$); DROP TABLE victim; --")
        self.assertEqual(self.victim_count(), 10)

    # --- 정확도 -----------------------------------------------------------
    def test_varchar_candidate_column(self):
        root = analyzer.explain_json(self.dsn, "SELECT * FROM orders WHERE status = 'A'", analyze=True)
        res = analyzer.analyze_plan(root, self.dsn)
        ddls = [c["ddl"] for c in res["index_candidates"]]
        self.assertIn("CREATE INDEX ON pgplanwise_it.orders (status)", ddls)
        self.assertFalse(any("(text" in d for d in ddls))
        self.assertFalse(any(f["rule"] == "implicit_cast_on_column" for f in res["findings"]))

    def test_mixed_case_column_candidate(self):
        root = analyzer.explain_json(self.dsn, 'SELECT * FROM orders WHERE amt > 990 AND "Region" = 3',
                                     analyze=True)
        res = analyzer.analyze_plan(root, self.dsn)
        ddls = [c["ddl"] for c in res["index_candidates"]]
        self.assertIn('CREATE INDEX ON pgplanwise_it.orders ("Region", amt)', ddls)

    def test_hypopg_verify_quoted(self):
        if not self.hypopg:
            self.skipTest("hypopg 없음")
        r = verifier.verify_candidate(self.dsn, 'SELECT * FROM orders WHERE "Region" = 3 AND amt = 7',
                                      'CREATE INDEX ON pgplanwise_it.orders ("Region", amt)')
        self.assertTrue(r.adopted_by_planner)
        self.assertGreater(r.improvement_pct, 50)

    # --- index-check ------------------------------------------------------
    def test_index_check_duplicates(self):
        issues = [i for i in index_check.diagnose(DSN, 50) if i.table_name == "ic" and i.issue == "duplicate"]
        names = {i.index_name for i in issues}
        self.assertEqual(names, {"ic_dup1"})            # 완전 중복 1개만
        self.assertNotIn("ic_partial", names)            # partial 은 중복 아님
        self.assertNotIn("ic_expr", names)               # 표현식 인덱스

    # --- 비밀번호 노출 -----------------------------------------------------
    def test_password_masked_in_log_and_not_in_argv(self):
        d = tempfile.mkdtemp()
        old = os.getcwd()
        os.chdir(d)
        try:
            path = tunelog.write("analyze", "SELECT 1", "x", dsn="host=h password=topsecret", echo=False)
            with open(path, encoding="utf-8") as f:
                body = f.read()
            self.assertNotIn("topsecret", body)
            self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        finally:
            os.chdir(old)
        clean, env = pgexec._env("host=h password=topsecret dbname=x")
        self.assertNotIn("topsecret", clean)
        self.assertEqual(env["PGPASSWORD"], "topsecret")

    def test_timeouts_applied(self):
        """DSN 에 options= 가 있어도 기본 timeout 이 적용돼야 함 (libpq 는 이때 PGOPTIONS 를 무시)."""
        show = "SHOW statement_timeout; SHOW lock_timeout;"
        clean, pw = sqlguard.split_password(DSN)
        uri = "postgresql:///?" + "&".join(clean.split())
        for dsn in (DSN, self.dsn):
            self.assertEqual(pgexec.run_psql(dsn, show).split(), ["5min", "5s"], dsn)
        custom = DSN + " options='-c statement_timeout=9s'"           # 사용자가 DSN 에 적은 값은 존중
        self.assertEqual(pgexec.run_psql(custom, show).split(), ["9s", "5s"])
        os.environ["PGPASSWORD"], old = pw or "", os.environ.get("PGPASSWORD")
        try:
            for opt, want in (("-c%20search_path%3Dpgplanwise_it", ["5min", "5s"]),
                              ("-c%20statement_timeout%3D9s", ["9s", "5s"])):
                self.assertEqual(pgexec.run_psql(uri + "&options=" + opt, show).split(), want)
        finally:
            os.environ.pop("PGPASSWORD")
            if old is not None:
                os.environ["PGPASSWORD"] = old

    def test_cli_tune_runs(self):
        out = subprocess.run([sys.executable, os.path.join(ROOT, "pgplanwise.py"), "--statement-timeout", "60s",
                              "tune", "--dsn", self.dsn, "--sql", "SELECT * FROM orders WHERE status = 'A'",
                              "--no-log", "--no-hint"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("추천", out.stdout)


if __name__ == "__main__":
    unittest.main()
