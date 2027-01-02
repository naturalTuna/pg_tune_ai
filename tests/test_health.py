# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""health. 통합 테스트는 문제 상황을 실제로 만들어 확인한다."""
import json
import os
import subprocess
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import health  # noqa: E402
import htmlreport  # noqa: E402
import pgexec  # noqa: E402
import workload  # noqa: E402

DSN, STANDBY = os.environ.get("PGPLANWISE_TEST_DSN"), os.environ.get("PGPLANWISE_TEST_STANDBY")
DB, MB, GB = "pgplanwise_hc", health.MB, health.GB


class UnitTest(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual(health.parse_size("64GB"), 64 * GB)
        self.assertEqual(health.parse_size("1.5 g"), int(1.5 * GB))
        for bad in ("", "abc", "0", "-1GB"):
            with self.assertRaises(ValueError):
                health.parse_size(bad)
        self.assertEqual([health.setting_size(health.tidy(x)) for x in (2006 * MB, 401 * MB, 100 * GB, 5 * MB)],
                         ["1792MB", "384MB", "100GB", "16MB"])

    def test_pick_work_mem(self):
        pick = health.pick_work_mem
        self.assertEqual(pick([(10 * MB, 100), (30 * MB, 5)], 4 * MB, 64 * MB), (16 * MB, []))      # 90% 만 해결하면 됨
        self.assertEqual(pick([(10 * MB, 10), (500 * MB, 100)], 4 * MB, 64 * MB), (16 * MB, [1]))   # 큰 것은 따로
        self.assertEqual(pick([(500 * MB, 100)], 4 * MB, 64 * MB), (None, [0]))
        self.assertEqual(pick([(3 * MB, 100)], 4 * MB, 64 * MB), (None, []))                        # 이미 충분
        self.assertEqual(pick([], 4 * MB, 64 * MB), (None, []))

    def ctx(self, **conf):
        c = health.Ctx.__new__(health.Ctx)
        c.ram, c.standby, c.num = conf.pop("ram", None), False, 180000
        c.conf = {k: {"setting": str(v), "unit": u, "boot_val": None, "pending_restart": False} for k, (v, u) in conf.items()}
        return c

    def test_memory(self):
        c = self.ctx(ram=64 * GB, shared_buffers=(16384, "8kB"), effective_cache_size=(524288, "8kB"), maintenance_work_mem=(65536, "kB"))
        got = {f["object"]: f["evidence"]["recommended"] for f in health.memory_settings(c)}
        self.assertEqual(got, {"shared_buffers": 16 * GB, "effective_cache_size": 44 * GB, "maintenance_work_mem": 2 * GB})
        c = self.ctx(ram=64 * GB, shared_buffers=(16 * GB // 8192, "8kB"), effective_cache_size=(48 * GB // 8192, "8kB"),
                     maintenance_work_mem=(2 * MB, "kB"))
        self.assertEqual(health.memory_settings(c), [])

    def test_wraparound(self):
        c = self.ctx(autovacuum_freeze_max_age=(200000000, None), autovacuum_multixact_freeze_max_age=(400000000, None))
        c.db = "other"
        c.rows = lambda sql: [{"datname": "a", "age": 1300000000}, {"datname": "b", "age": 320000000},
                              {"datname": "c", "age": 190000000}] if "datfrozenxid" in sql else []
        self.assertEqual([(f["object"], f["severity"]) for f in health.xid_wraparound(c)], [("a", "high"), ("b", "medium")])


SETUP = """
CREATE EXTENSION pg_stat_statements;
CREATE TABLE parent (id int PRIMARY KEY, v text);
INSERT INTO parent SELECT g, 'x' FROM generate_series(1, 2000) g;
CREATE TABLE child (id serial PRIMARY KEY, a int, pid int REFERENCES parent, "Pid2" int REFERENCES parent(id));
INSERT INTO child (a, pid, "Pid2") SELECT g, g % 2000 + 1, g % 2000 + 1 FROM generate_series(1, 50000) g;
CREATE INDEX child_pid ON child (pid, a);
SELECT setval('child_id_seq', 1990000000);
CREATE TABLE fat AS SELECT g AS a, repeat('y', 500) AS b FROM generate_series(1, 400000) g;
CREATE TABLE tight AS SELECT g AS a, repeat('y', 500) AS b FROM generate_series(1, 250000) g;
CREATE TABLE dirty (id int PRIMARY KEY, v int) WITH (autovacuum_enabled = off);
INSERT INTO dirty SELECT g, g FROM generate_series(1, 50000) g;
CREATE TABLE "No Pk" AS SELECT g AS a FROM generate_series(1, 5000) g;
ALTER TABLE fat SET (autovacuum_enabled = off); ALTER TABLE tight SET (autovacuum_enabled = off);
ALTER TABLE parent SET (autovacuum_enabled = off); ALTER TABLE child SET (autovacuum_enabled = off);
ANALYZE;
UPDATE dirty SET v = v + 1; UPDATE dirty SET v = v + 1;
DELETE FROM fat WHERE a % 5 <> 0;
"""
SORT = "SELECT count(*) FROM (SELECT a, b FROM tight WHERE a < 20000 ORDER BY b, a OFFSET 1) x"


@unittest.skipUnless(DSN, "PGPLANWISE_TEST_DSN 미설정")
class HealthIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pgexec.run_psql(DSN, f"DROP DATABASE IF EXISTS {DB};")
        pgexec.run_psql(DSN, f"CREATE DATABASE {DB};")
        cls.dsn = workload.db_dsn(DSN, DB)
        pgexec.run_psql(cls.dsn, SETUP)
        pgexec.run_psql(cls.dsn, "VACUUM ANALYZE fat;")
        pgexec.run_psql(cls.dsn, "SELECT pg_create_physical_replication_slot('pgplanwise_hc_slot', true);")
        pgexec.run_psql(cls.dsn, "SELECT pg_stat_statements_reset(); SET work_mem = '4MB'; SET max_parallel_workers_per_gather = 0; " + SORT + ";")
        time.sleep(1)                         # PG14 이하는 통계가 늦게 반영됨
        cls.r = health.run(cls.dsn, 64 * GB)

    @classmethod
    def tearDownClass(cls):
        pgexec.run_psql(DSN, "SELECT pg_drop_replication_slot('pgplanwise_hc_slot');")
        pgexec.run_psql(DSN, f"DROP DATABASE IF EXISTS {DB};")

    def get(self, check, r=None):
        return {f["object"]: f for f in (r or self.r)["findings"] if f["check"] == check}

    def test_every_check_runs(self):
        self.assertEqual(self.r["skipped"], [])

    def test_schema(self):
        fk = self.get("fk_without_index")
        self.assertEqual(list(fk), ["child"])                                  # pid 는 (pid, a) 가 받쳐 줌
        self.assertEqual(fk["child"]["evidence"]["columns"], ["Pid2"])
        self.assertIn('ON child ("Pid2");', fk["child"]["sql"][0])
        seq = self.get("sequence_exhaustion")["public.child_id_seq"]
        self.assertEqual((seq["severity"], seq["evidence"]["limit"]), ("high", 2147483647))      # bigint 시퀀스라도 컬럼이 int
        self.assertIn('"No Pk"', self.get("no_primary_key"))
        self.assertNotIn("parent", self.get("no_primary_key"))

    def test_vacuum(self):
        self.assertIn("dirty", self.get("dead_tuples"))
        self.assertIn("dirty", self.get("autovacuum_off"))
        bloat = self.get("table_bloat")
        self.assertEqual(list(bloat), ["fat"])                                 # 꽉 찬 tight 는 나오면 안 됨
        e = bloat["fat"]["evidence"]
        self.assertAlmostEqual(e["wasted_bytes"] / e["bytes"], 0.8, delta=0.06)

    def test_recommended_work_mem_really_avoids_disk(self):
        f = self.get("work_mem").get("work_mem")
        self.assertIsNotNone(f)
        plan = "EXPLAIN (ANALYZE, COSTS off, TIMING off) " + SORT + ";"
        none = "SET max_parallel_workers_per_gather = 0; "
        self.assertIn("Disk:", pgexec.run_psql(self.dsn, none + "SET work_mem = '4MB'; " + plan))
        self.assertIn("Memory:", pgexec.run_psql(self.dsn, none + f"SET work_mem = '{f['evidence']['recommended'] // 1024}kB'; " + plan))

    def test_slot_and_settings(self):
        self.assertIn("pgplanwise_hc_slot", self.get("replication_slot"))
        self.assertIn("shared_buffers", self.get("memory_setting"))
        self.assertEqual(self.r["ram_source"], "option")

    def test_sessions(self):
        """열린 채 멈춘 트랜잭션과 그 때문에 기다리는 세션."""
        clean, env = pgexec._env(self.dsn)
        old, health.T["long_xact_min"] = health.T["long_xact_min"], 0
        ps = []
        try:
            for sql in ("BEGIN; SELECT txid_current(); LOCK TABLE parent;", "SELECT count(*) FROM parent;"):
                p = subprocess.Popen(["psql", "-X", "-q", "-d", clean], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, env=env, encoding="utf-8")
                ps.append(p)
                p.stdin.write(sql + "\n")
                p.stdin.flush()
                time.sleep(1)
            r = health.run(self.dsn, only=["vacuum", "activity"])      # 테이블이 잠겨 있어도 끝까지 점검해야 함
            self.assertEqual(r["skipped"], [])
            self.assertIn("dirty", self.get("dead_tuples", r))
            self.assertTrue(any("아무것도 안 하는 상태" in f["message"] for f in self.get("long_transaction", r).values()))
            waits = self.get("lock_wait", r)
            self.assertEqual(len(waits), 1)
            self.assertEqual(len(list(waits.values())[0]["evidence"]["blockers"]), 1)
            self.assertEqual({f["category"] for f in r["findings"]} - {"vacuum", "activity"}, set())
        finally:
            health.T["long_xact_min"] = old
            for p in ps:
                p.stdin.close()
                p.wait(timeout=20)

    def test_output(self):
        text = health.format_report(self.r)
        self.assertIn("트랜잭션", text)
        self.assertNotIn("shared_buffers: shared_buffers", text)
        with open(os.path.join(ROOT, "docs", "json.md"), encoding="utf-8") as f:
            doc = f.read()
        self.assertEqual([c for c in {f["check"] for f in self.r["findings"]} if f"`{c}`" not in doc], [])
        h = htmlreport.render([dict(json.loads(json.dumps(self.r)), command="health", schema_version=1)], "t")
        self.assertIn("DB 상태 점검", h)
        self.assertIn("&quot;No Pk&quot;", h)

    def test_low_privilege(self):
        pgexec.run_psql(self.dsn, "DROP ROLE IF EXISTS pgplanwise_hc_low; CREATE ROLE pgplanwise_hc_low LOGIN PASSWORD 'x'; GRANT pg_monitor TO pgplanwise_hc_low;")
        try:
            r = health.run(self.dsn + " user=pgplanwise_hc_low password=x")
            self.assertEqual(r["skipped"], [])
            self.assertIsNone(r["ram_bytes"])
            self.assertIn("dirty", self.get("dead_tuples", r))
        finally:
            pgexec.run_psql(self.dsn, "DROP ROLE pgplanwise_hc_low;")

    @unittest.skipUnless(STANDBY, "PGPLANWISE_TEST_STANDBY 미설정")
    def test_standby(self):
        r = health.run(STANDBY)
        self.assertEqual(r["skipped"], [])
        self.assertTrue(r["standby"])
        self.assertEqual(self.get("dead_tuples", r), {})


if __name__ == "__main__":
    unittest.main()
