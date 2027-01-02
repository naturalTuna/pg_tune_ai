# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""workload 통합 테스트 (기준 PG 18, 지원 13 ~ 19).

  PGPLANWISE_TEST_DSN 필요. 대상 서버는 shared_preload_libraries 에 pg_stat_statements 가 있어야 함.
  pgplanwise_wl DB 를 만들고 끝나면 지운다.
  버전별로 결과가 다른 것(skip scan, IN 목록)은 버전별로 나눠 검사한다.
"""
import json
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import pgexec  # noqa: E402
import workload  # noqa: E402

DSN = os.environ.get("PGPLANWISE_TEST_DSN")
DB = "pgplanwise_wl"

SETUP = """
CREATE SCHEMA app; CREATE SCHEMA ext;
CREATE EXTENSION pg_stat_statements SCHEMA ext;
CREATE EXTENSION hypopg SCHEMA ext;
CREATE TABLE app.orders (id int PRIMARY KEY, status varchar(10), cust_id int, created_at timestamp, amt int,
                         "Region" int, ref int, memo int, grp int, note text);
INSERT INTO app.orders SELECT g, CASE WHEN g % 100 = 0 THEN 'A' ELSE 'B' END, 1 + g % 10000,
  timestamp '2024-01-01' + (g % 50000) * interval '10 minutes', g % 1000, g % 50, g, g, g % 3, md5(g::text)
  FROM generate_series(1, 100000) g;
CREATE INDEX orders_ref ON app.orders (ref, memo);
CREATE INDEX orders_cust ON app.orders (cust_id);
CREATE TABLE app.p (id int, d date, v int) PARTITION BY RANGE (d);
CREATE TABLE app.p1 PARTITION OF app.p FOR VALUES FROM ('2024-01-01') TO ('2024-07-01');
CREATE TABLE app.p2 PARTITION OF app.p FOR VALUES FROM ('2024-07-01') TO ('2025-01-01');
INSERT INTO app.p SELECT g, date '2024-01-01' + g % 360, g % 1000 FROM generate_series(1, 60000) g;
-- 테스트 도중 통계가 바뀌어 결과가 달라지지 않게
CREATE TABLE app.jobs (id int PRIMARY KEY, kind int, done_at timestamp, created_at timestamp, st text, amt int, tag text);
INSERT INTO app.jobs SELECT g, g % 500, CASE WHEN g % 200 <> 0 THEN timestamp '2024-01-01' END,
  timestamp '2024-01-01' + g * interval '1 minute', CASE WHEN g % 1000 = 0 THEN 'SECRETVAL' ELSE 'OK' END, g, CASE WHEN g % 1000 = 1 THEN 'SECRETVAL' ELSE 'OK' END
  FROM generate_series(1, 100000) g;
CREATE INDEX jobs_kind ON app.jobs (kind);
CREATE INDEX jobs_kind2 ON app.jobs (kind, id);
CREATE INDEX jobs_nouse ON app.jobs (amt, id);
-- city 를 알면 region, zip 이 정해지는 테이블 / 서로 무관한 테이블
CREATE TABLE app.addr (id int, city int, region int, zip int, pad text);
INSERT INTO app.addr SELECT g, g % 200, (g % 200) / 20, g % 200, repeat('x', 50) FROM generate_series(1, 60000) g;
CREATE TABLE app.free (a int, b int);
INSERT INTO app.free SELECT g % 200, (g / 200) % 10 FROM generate_series(1, 60000) g;
ALTER TABLE app.addr SET (autovacuum_enabled = off); ALTER TABLE app.free SET (autovacuum_enabled = off);
ALTER TABLE app.jobs SET (autovacuum_enabled = off);
ALTER TABLE app.orders SET (autovacuum_enabled = off);
ALTER TABLE app.p1 SET (autovacuum_enabled = off);
ALTER TABLE app.p2 SET (autovacuum_enabled = off);
ANALYZE;
"""
# VACUUM 은 여러 문장 중 하나로 보내면 안 되는 경우가 있어 따로 (visibility map 이 있어야 index-only scan)
VACUUM = "VACUUM ANALYZE app.jobs;"
# (이름, 실행할 SQL, 반복)
WORK = [
    ("region_amt", 'SELECT * FROM app.orders WHERE "Region" = 3 AND amt = 53', 12),
    ("amt", "SELECT * FROM app.orders WHERE amt = 7", 2),
    ("in_list", 'SELECT id FROM app.orders WHERE "Region" IN (1, 2, 3) AND amt = 5', 2),
    ("typed", "SELECT count(*) FROM app.orders WHERE created_at >= date '2024-03-01' "
              "AND created_at < date '2024-03-01' + interval '1 day'", 2),
    ("extract", "SELECT count(*) FROM app.orders WHERE extract(year FROM created_at) = 2030", 2),
    ("part", "SELECT count(*) FROM app.p WHERE d = '2024-03-01' AND v = 3", 2),
    ("upd", "UPDATE app.orders SET note = note WHERE amt = 11", 2),
    ("like", "SELECT count(*) FROM app.orders WHERE note LIKE '%zzz%'", 2),
    ("ambiguous", "SELECT 1 + 2, id FROM app.orders WHERE id = 5", 2),
    ("no_param", "SELECT count(*) FROM app.orders WHERE amt IS NULL", 2),
    ("no_schema", "SELECT count(*) FROM orders WHERE amt = 3", 2),
    ("sort_limit", "SELECT * FROM app.orders WHERE cust_id = 5 ORDER BY created_at DESC LIMIT 3", 2),
    ("skew", "SELECT count(*) FROM app.orders WHERE status = 'A'", 2),
    ("ins", "INSERT INTO app.p SELECT g, date '2024-02-01', 1 FROM generate_series(1, 5000) g", 2),
    ("del", "DELETE FROM app.p WHERE id < 0", 2),
    ("queue", "SELECT * FROM app.jobs WHERE done_at IS NULL ORDER BY created_at", 2),
    ("limit", "SELECT id FROM app.orders WHERE cust_id > 5 ORDER BY note LIMIT 7", 2),
    ("cover", "SELECT sum(amt) FROM app.jobs WHERE kind = 7", 2),
    ("pk", "SELECT amt FROM app.jobs WHERE id = 7", 2),
    ("rare", "SELECT count(*) FROM app.jobs WHERE st = 'SECRETVAL'", 2),
    ("rare_rows", "SELECT id, amt FROM app.jobs WHERE tag = 'SECRETVAL'", 2),
    ("tied", "SELECT id, pad FROM app.addr WHERE city = 7 AND region = 0 AND zip = 7", 2),
    ("tied_group", "SELECT city, zip, count(*) FROM app.addr GROUP BY city, zip", 2),
    ("free", "SELECT * FROM app.free WHERE a = 7 AND b = 3", 2),
    ("once", "SELECT max(amt) FROM app.orders", 1),
]


@unittest.skipUnless(DSN, "PGPLANWISE_TEST_DSN 미설정")
class WorkloadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pgexec.run_psql(DSN, f"DROP DATABASE IF EXISTS {DB};")
        pgexec.run_psql(DSN, f"CREATE DATABASE {DB};")
        cls.dsn = workload.db_dsn(DSN, DB)
        pgexec.run_psql(cls.dsn, SETUP)
        pgexec.run_psql(cls.dsn, VACUUM)
        pgexec.run_psql(cls.dsn, "SELECT ext.pg_stat_statements_reset();")
        pgexec.run_psql(cls.dsn, "".join("SET search_path = app;" * (n == "no_schema") + f"{s};\n" * k +
                                         "RESET search_path;\n" * (n == "no_schema") for n, s, k in WORK))
        cls.ver = workload.server_info(cls.dsn)["num"]
        cls.before = cls.snapshot()
        cls.r = workload.run(cls.dsn, top=50, min_calls=2)

    @classmethod
    def tearDownClass(cls):
        pgexec.run_psql(DSN, f"DROP DATABASE IF EXISTS {DB};")

    @classmethod
    def snapshot(cls):
        return pgexec.run_psql(cls.dsn, "SELECT count(*), sum(hashtext(o::text)::bigint) FROM app.orders o; "
                                        "SELECT indexrelid FROM pg_index ORDER BY 1;")

    def find(self, part, where="queries"):
        m = [q for q in self.r[where] if part in q["query"]]
        self.assertEqual(len(m), 1, f"{where}: {part} → {[x['query'] for x in self.r['queries'] + self.r['skipped']]}")
        return m[0]

    def ddls(self, jobs=True):
        return [x["ddl"] for x in self.r["indexes"] if jobs or x["table"] != "app.jobs"]

    # --- 모든 버전 -----------------------------------------------------------
    def test_nothing_changed(self):
        self.assertEqual(self.snapshot(), self.before)

    def test_no_param_query_diagnosed(self):
        self.assertEqual(self.find("amt IS NULL")["plan_type"], "literal")

    def test_min_calls_and_self_excluded(self):
        texts = " ".join(q["query"] for q in self.r["queries"] + self.r["skipped"])
        self.assertNotIn("max(amt)", texts)
        self.assertNotIn("pg_stat_statements", texts)
        self.assertNotIn("CREATE TABLE", texts)

    def test_json_contract(self):
        r = json.loads(json.dumps(self.r))
        self.assertEqual(r["schema_version"], 1)
        self.assertEqual(r["summary"]["queries"], len(r["queries"]) + len(r["skipped"]))
        for q in r["queries"] + r["skipped"]:
            self.assertIsInstance(q["queryid"], str)         # bigint 는 JS / Grafana 에서 깨짐
        self.assertEqual([x["priority"] for x in r["indexes"]], list(range(1, len(r["indexes"]) + 1)))
        net = [x["estimated_net_ms"] for x in r["indexes"]]
        self.assertEqual(net, sorted(net, reverse=True))
        with open(os.path.join(ROOT, "docs", "workload_json.md"), encoding="utf-8") as f:
            doc = f.read()
        keys = set(r) | set(r["summary"]) | {k for s in ("queries", "skipped", "indexes") for x in r[s] for k in x}
        keys |= {k for x in r["queries"] for s in x["skew"] for k in s} | set(r["options"])
        keys |= set(r["cleanup"]) | {k for x in r["cleanup"]["items"] for k in x}
        keys |= {k for q in r["queries"] for s in q["skew"] for k in s["partial_index"] or {}}
        keys |= {k for q in r["queries"] for s in q["skew"] for k in s["by_value"] or {}}
        keys |= {k for x in r["statistics"] for k in x} | {k for x in r["statistics"] for q in x["queries"] for k in q}
        keys |= {k for n in r["cleanup"]["nodes"] for k in n}
        keys |= {k for x in r["special_indexes"] + r["partitioning"] for k in x}
        keys |= {k for x in r["indexes"] for q in x["queries"] for k in q}
        self.assertEqual([k for k in sorted(keys) if f"`{k}`" not in doc], [])     # 문서에 없는 필드

    def test_own_statements_do_not_pile_up(self):
        """반복 실행해도 pg_stat_statements 항목이 늘지 않아야 함 — 실제 쿼리 통계를 밀어내지 않게."""
        count = "SELECT count(*) FROM ext.pg_stat_statements;"
        workload.run(self.dsn, top=50, min_calls=2)
        a = int(pgexec.run_psql(self.dsn, count))
        workload.run(self.dsn, top=50, min_calls=2)
        self.assertLessEqual(int(pgexec.run_psql(self.dsn, count)) - a, 2)
        self.assertEqual(int(pgexec.run_psql(
            self.dsn, "SELECT count(*) FROM ext.pg_stat_statements WHERE query ~* '^explain .*secretval';")), 0)

    def test_sort_and_top(self):
        r = workload.run(self.dsn, top=1, min_calls=2, sort="calls")
        got = r["queries"] + r["skipped"]
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["calls"], 12)

    def test_other_db_from_dsn(self):
        """pg_stat_statements 를 읽는 DB 와 진단할 DB 가 달라도 동작."""
        pgexec.run_psql(DSN, "CREATE EXTENSION IF NOT EXISTS pg_stat_statements;")
        r = workload.run(DSN, db=DB, top=50, min_calls=2)
        self.assertEqual(r["database"], DB)
        self.assertEqual([x["ddl"] for x in r["indexes"]], self.ddls())

    def test_existing_indexes(self):
        t = workload.fetch_tables(self.dsn, ["app.orders", "app.p1", "app.p"])
        ixs = t["app.orders"]["indexes"]
        self.assertEqual(workload.covered_by(["ref"], ixs), "app.orders_ref")
        self.assertEqual(workload.replaceable(["cust_id", "amt"], ixs), ["app.orders_cust"])
        self.assertEqual(workload.replaceable(["id", "amt"], ixs), [])          # PK 는 제외
        self.assertEqual((t["app.p1"]["root"], t["app.p"]["partitioned"]), ("app.p", True))

    def test_timeout_applied_even_with_dsn_options(self):
        ex = workload.Explainer(self.dsn + " options='-c search_path=app'")
        old, real, seen = pgexec.STATEMENT_TIMEOUT, pgexec.run_psql, []

        def spy(dsn, script, variables=None):      # 같은 트랜잭션 끝에서 실제 적용된 값을 읽는다
            seen.append(real(dsn, script.replace("ROLLBACK;", "SHOW statement_timeout;\nROLLBACK;"), variables))
            return seen[-1]
        pgexec.set_timeouts("7s")
        pgexec.run_psql = spy
        try:
            ex.run([{"sql": "SELECT 1 FROM orders", "generic": False}])
        finally:
            pgexec.run_psql = real
            pgexec.set_timeouts(old)
        self.assertEqual(seen[0].strip().splitlines()[-1], "7s")

    def test_low_privilege_message(self):
        pgexec.run_psql(self.dsn, "DROP ROLE IF EXISTS pgplanwise_low;")
        pgexec.run_psql(self.dsn, "CREATE ROLE pgplanwise_low LOGIN PASSWORD 'low-only';"
                                  "GRANT USAGE ON SCHEMA ext TO pgplanwise_low;")
        try:
            clean, _ = workload.sqlguard.split_password(self.dsn)
            low = clean + " user=pgplanwise_low password=low-only"
            with self.assertRaises(RuntimeError) as cm:
                workload.run(low, min_calls=1)
            self.assertIn("pg_read_all_stats", str(cm.exception))
        finally:
            pgexec.run_psql(self.dsn, "DROP OWNED BY pgplanwise_low; DROP ROLE pgplanwise_low;")

    def test_cli(self):
        for fmt in ("text", "json"):
            out = subprocess.run([sys.executable, os.path.join(ROOT, "pgplanwise.py"), "workload", "--dsn", self.dsn,
                                  "--min-calls", "2", "--no-log", "--format", fmt], stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("추천 인덱스" if fmt == "text" else '"schema_version": 1', out.stdout)

    # --- 버전별 기대값 --------------------------------------------------------
    def test_params(self):
        self.assertEqual(self.find('"Region" = $1')["plan_type"], "generic")
        self.assertIn("generic_plan", [x["code"] for x in self.r["limits"]])
        self.assertIn("rewritten", [n["code"] for n in self.find("date $1")["notes"]])
        self.assertIn("like_param", [n["code"] for n in self.find("LIKE $1")["notes"]])
        self.find("extract")
        self.assertEqual(self.find("$1 + $2, id", "skipped")["reason"], "explain_failed")
        self.assertIn("--search-path", self.find("FROM orders WHERE amt = $1", "skipped")["message"])

    def test_search_path_option(self):
        r = workload.run(self.dsn, top=50, min_calls=2, search_path="app")
        m = [q for q in r["queries"] if "FROM orders WHERE amt" in q["query"]]
        self.assertEqual(len(m), 1)
        self.assertEqual(m[0]["tables"], ["app.orders"])

    def test_merge(self):
        on_amt = [x for x in self.r["indexes"] if x["table"] == "app.orders" and "amt" in x["columns"]]
        both = [x for x in on_amt if set(x["columns"]) == {"Region", "amt"}]
        self.assertEqual(len(both), 1)                       # ("Region" = ?, amt = ?) 와 amt 단독이 하나로 묶임
        self.assertEqual(len(on_amt), 1, self.ddls())
        self.assertGreaterEqual(len(both[0]["queries"]), 3)
        upd = self.find("UPDATE app.orders")
        self.assertLess(upd["cost_after"], upd["cost"] * 0.5)
        self.assertEqual(upd["index_priorities"], [both[0]["priority"]])

    def test_partition(self):
        msg = " ".join(f["message"] for f in self.find("FROM app.p WHERE d = ")["findings"])
        self.assertNotIn("프루닝 실패", msg)
        part = [x for x in self.r["indexes"] if x["table"].startswith("app.p")]
        self.assertEqual({x["table"] for x in part}, {"app.p"})      # $n 쿼리는 파티션이 아니라 부모에 추천
        self.assertIn(["d", "v"], [x["columns"] for x in part])
        self.assertEqual({x["ddl_concurrently"] for x in part}, {None})

    def test_write_cost(self):
        w = workload.fetch_writes(self.dsn, self.dsn, DB, None)
        self.assertEqual([(x["kind"], x["rows"]) for x in w["app.p"]], [("INSERT", 10000)])       # DELETE 는 안 셈
        self.assertEqual({tuple(x["set_cols"]) for x in w["app.orders"] if x["kind"] == "UPDATE"}, {("note",)})
        pgexec.run_psql(self.dsn, "SET search_path = app; INSERT INTO p1 VALUES (1, '2024-03-03', 1);")
        self.assertEqual(sum(x["rows"] for x in workload.fetch_writes(self.dsn, self.dsn, DB, "app")["app.p"]), 10001)
        x = [x for x in self.r["indexes"] if x["table"] == "app.p" and x["columns"] == ["d", "v"]][0]
        self.assertEqual((x["write_rows"], x["estimated_write_ms"]), (10000, 100.0))
        self.assertAlmostEqual(x["estimated_net_ms"], x["estimated_saved_ms"] - 100, delta=0.2)
        free = workload.run(self.dsn, top=50, min_calls=2, write_cost_us=0)
        self.assertEqual({i["estimated_write_ms"] for i in free["indexes"]}, {0.0})

    def test_size(self):
        for x in self.r["indexes"]:
            self.assertGreater(x["estimated_size_bytes"], 0)
            self.assertEqual(x["existing_index_count"], {"app.orders": 3, "app.jobs": 4}.get(x["table"], 0))

    def test_skew(self):
        s = self.find("status = $1")["skew"]
        self.assertEqual([(x["table"], x["column"], x["kind"]) for x in s], [("app.orders", "status", "rare")])
        self.assertAlmostEqual(s[0]["assumed_pct"], 50, delta=1)
        self.assertLess(s[0]["rarest_pct"], 3)
        self.assertEqual([q["query"] for q in self.r["queries"] if q["skew"]
                          and not any(c in q["query"] for c in ("status", "st = $1", "tag"))], [])

    def test_values_in_score(self):
        """호출당 반환 행 수로 드문 값을 조회한다는 것을 알아내고, 그 값 기준으로 인덱스를 추천한다."""
        q = self.find("SELECT id, amt FROM app.jobs WHERE tag = $1")
        v = q["skew"][0]["by_value"]
        self.assertEqual(v["basis"], "rows")
        self.assertLess(v["common_share_pct"], 1)
        self.assertLess(v["rare_cost_after"], v["rare_cost"] * 0.2)
        self.assertAlmostEqual(v["common_cost_after"], v["common_cost"], delta=v["common_cost"] * 0.05)
        self.assertIn("tag", [x["columns"][0] for x in self.jobs()])
        self.assertTrue(q["index_priorities"])
        v = self.find("count(*) FROM app.orders WHERE status = $1")["skew"][0]["by_value"]
        self.assertEqual(v["basis"], "frequency")                # 집계라 행 수로는 알 수 없음
        self.assertAlmostEqual(v["common_share_pct"], 99, delta=1)

    def test_statistics(self):
        s = {(x["table"], x["kind"]): x for x in self.r["statistics"]}
        # orders 는 amt(g % 1000) 를 알면 Region(g % 50) 이 정해짐. 무관한 컬럼(app.free)은 제외
        self.assertEqual(set(s), {("app.addr", "dependencies"), ("app.addr", "ndistinct"), ("app.orders", "dependencies")})
        self.assertEqual(s["app.addr", "dependencies"]["columns"], ["city", "region", "zip"])
        before = s["app.addr", "dependencies"]["queries"][0]
        self.assertLess(before["estimated_rows"], before["actual_rows"] / 10)
        try:
            for x in s.values():                                 # 추천 그대로 실행되고 추정이 맞아야 함
                pgexec.run_psql(self.dsn, x["ddl"] + x["analyze"])
            ex = workload.Explainer(self.dsn)
            rows = [r["Plan"]["Plan Rows"] for r in ex.run([
                {"sql": q, "generic": False} for q in ("SELECT id FROM app.addr WHERE city = 7 AND region = 0 AND zip = 7",
                                                       "SELECT city, zip, count(*) FROM app.addr GROUP BY city, zip")])[0]]
            self.assertAlmostEqual(rows[0], 300, delta=60)
            self.assertAlmostEqual(rows[1], 200, delta=20)
            self.assertEqual(workload.run(self.dsn, top=50, min_calls=2)["statistics"], [])      # 이미 있으면 다시 권하지 않음
        finally:
            pgexec.run_psql(self.dsn, "".join(f"DROP STATISTICS {x['ddl'].split()[2]};" for x in s.values())
                            + "ANALYZE app.addr; ANALYZE app.orders;")

    def jobs(self):
        return [x for x in self.r["indexes"] if x["table"] == "app.jobs"]

    def test_partial_index(self):
        """값이 없는 조건이라 모든 버전에서 진단됨."""
        x = [x for x in self.jobs() if x["predicate"]]
        self.assertEqual([(i["predicate"], i["columns"]) for i in x], [("done_at IS NULL", ["created_at"])])
        self.assertLess(x[0]["estimated_size_bytes"], 200 * 1024)

    def test_limit_inferred(self):
        q = self.find("ORDER BY note LIMIT")
        self.assertEqual([n["code"] for n in q["notes"]], ["limit_inferred"])
        self.assertEqual(q["plan_type"], "generic")

    def test_include(self):
        inc = [(x["columns"], x["include"]) for x in self.jobs() if x["include"]]
        self.assertEqual(len(inc), 1, self.ddls())
        self.assertEqual((inc[0][0][0], inc[0][1]), ("kind", ["amt"]))
        # PK 로 1행 찾는 쿼리에는 INCLUDE 를 권하지 않음
        self.assertEqual(self.find("FROM app.jobs WHERE id = $1")["index_priorities"], [])

    def test_rare_value_partial(self):
        out = json.dumps(self.r, ensure_ascii=False) + workload.format_report(self.r)
        self.assertNotIn("SECRETVAL", out)                   # 실제 값은 어디에도 나오면 안 됨
        p = self.find("count(*) FROM app.jobs WHERE st = $1")["skew"][0]["partial_index"]
        self.assertIn("WHERE st = '<드문 값>'", p["ddl_template"])
        self.assertLess(p["cost_after"], p["cost_before"] * 0.2)

    def test_cleanup(self):
        c = {x["index"]: x for x in self.r["cleanup"]["items"]}
        self.assertEqual(c["app.jobs_nouse"]["reasons"], ["unused"])
        self.assertTrue(c["app.jobs_nouse"]["workload_checked"])
        self.assertIn("duplicate", c["app.jobs_kind"]["reasons"])
        self.assertNotIn("app.jobs_pkey", c)
        for x in c.values():
            self.assertTrue(x["ddl"].startswith("DROP INDEX CONCURRENTLY app."))
        self.assertIn("app.orders_ref", c)

    def test_cleanup_keeps_index_in_use(self):
        """숨기면 진단한 쿼리가 나빠지는 인덱스는 통계가 0 이어도 지우라고 하지 않는다."""
        pgexec.run_psql(self.dsn, "SELECT count(*) FROM app.jobs WHERE amt < 0 AND id IS NOT NULL;\n" * 2)
        pgexec.run_psql(self.dsn, "SELECT pg_stat_reset();")           # 쿼리 기록은 남고 사용 횟수만 0
        r = workload.run(self.dsn, top=50, min_calls=2)
        names = [x["index"] for x in r["cleanup"]["items"]]
        self.assertNotIn("app.jobs_nouse", names)

    def test_in_list_squashed(self):
        if self.ver >= 180000:                               # PG18: IN 목록이 $1 /*, ... */ 로 합쳐짐
            self.assertIn("in_list_squashed", [n["code"] for n in self.find("/*, ... */")["notes"]])
        else:
            codes = [n["code"] for q in self.r["queries"] for n in q["notes"]]
            self.assertNotIn("in_list_squashed", codes)

    def test_skip_scan(self):
        """(grp, amt) 가 있을 때 amt 단독 인덱스의 추가 효과: PG18 은 skip scan 으로 5% 미만 → 따로 추천 안 함."""
        ex = workload.Explainer(self.dsn, hypopg="ext")
        q = [{"sql": "SELECT * FROM app.orders WHERE amt = $1", "generic": True}]
        wide, one = "CREATE INDEX ON app.orders (grp, amt)", "CREATE INDEX ON app.orders (amt)"
        base, c_wide, c_both = (ex.run(q, d)[0][0]["Plan"]["Total Cost"] for d in ([], [wide], [wide, one]))
        extra = (c_wide - c_both) / base
        if self.ver >= 180000:
            self.assertLess(extra, workload.MIN_GAIN)
        else:
            self.assertGreater(extra, workload.MIN_GAIN)


if __name__ == "__main__":
    unittest.main()
