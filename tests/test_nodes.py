# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""HA 노드 합산 / 확장 통계 / 값 쏠림 계산. 실제 스탠바이 테스트는 PGPLANWISE_TEST_DSN + PGPLANWISE_TEST_STANDBY 필요."""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import extstats  # noqa: E402
import index_check  # noqa: E402
import nodes  # noqa: E402
import pgexec  # noqa: E402
import workload  # noqa: E402

DSN, STANDBY = os.environ.get("PGPLANWISE_TEST_DSN"), os.environ.get("PGPLANWISE_TEST_STANDBY")


def fake(node, standby=True, scans=None, replicas=0, sysid="1", started=None):
    return {"node": node, "sysid": sysid, "started": started or node, "standby": standby, "stats_since": None,
            "db": "5", "replicas": replicas, "scans": scans or {}}


class NodesTest(unittest.TestCase):
    def collect(self, *ns):
        it, real = iter(ns), nodes._read
        nodes._read = lambda dsn: next(it)
        try:
            return nodes.collect("dbname=x", ["host=h"] * (len(ns) - 1))
        finally:
            nodes._read = real

    def test_node_dsn(self):
        self.assertEqual(nodes.node_dsn("host=a dbname=x", "host=b"), "host=a dbname=x host=b")
        self.assertEqual(nodes.node_dsn("host=a", "postgresql://b/x"), "postgresql://b/x")
        self.assertEqual(nodes.node_dsn("postgresql://a/x", "host=b dbname=x"), "host=b dbname=x")

    def test_sum(self):
        r = self.collect(fake("a", False, {"1": 0, "2": 3}, 1), fake("b", True, {"1": 7, "2": 1}))
        self.assertEqual((r["scans"], r["complete"], r["ha"]), ({"1": 7, "2": 4}, True, True))
        self.assertEqual(r["by_node"]["1"], {"a": 0, "b": 7})

    def test_single_server(self):
        r = self.collect(fake("a", False))
        self.assertEqual((r["ha"], r["complete"], nodes.note(r)), (False, True, ""))

    def test_missing(self):
        self.assertEqual(self.collect(fake("a", False, replicas=2), fake("b"))["missing"], 1)
        self.assertEqual(self.collect(fake("b", True))["missing"], 1)                       # 프라이머리를 못 봄
        self.assertEqual(self.collect(fake("b", True, replicas=1))["missing"], 2)           # 캐스케이드
        self.assertIn("--node", nodes.note(self.collect(fake("a", False, replicas=1))))

    def test_same_node_twice(self):
        r = self.collect(fake("vip", False, {"1": 5}, 1, started="t"), fake("a", False, {"1": 5}, 1, started="t"))
        self.assertEqual((r["scans"], r["missing"]), ({"1": 5}, 1))

    def test_other_cluster_rejected(self):
        with self.assertRaises(RuntimeError) as cm:
            self.collect(fake("a", False), fake("b", sysid="2"))
        self.assertIn("같은 클러스터", str(cm.exception))


class ValuesTest(unittest.TestCase):
    def test_share_of_common_values(self):
        s = workload.skew_of(3, 0, [0.998, 0.001, 0.001])
        self.assertEqual(s["kind"], "rare")
        self.assertAlmostEqual(s["share"], 0.998)
        s = workload.skew_of(20000, 0, [0.3])
        self.assertEqual((s["kind"], s["share"]), ("common", 0.3))

    def test_common_share_from_rows(self):
        self.assertEqual(workload.common_share(1, 1000, 1, 0.9), (0.0, "rows"))
        self.assertEqual(workload.common_share(5000, 1000, 1, 0.9), (1.0, "rows"))
        self.assertAlmostEqual(workload.common_share(500.5, 1000, 1, 0.9)[0], 0.5)
        self.assertEqual(workload.common_share(3, None, 1, 0.9), (0.9, "frequency"))
        self.assertEqual(workload.common_share(3, 1, 1, 0.9), (0.9, "frequency"))      # 두 값의 행 수가 비슷하면 알 수 없음

    def test_wanted(self):
        scan = {"Node Type": "Seq Scan", "Relation Name": "t", "Schema": "s", "Filter": "((t.a = $1) AND (t.b = $2))"}
        self.assertEqual(extstats.wanted(scan, 1, 250), [("s.t", ["a", "b"], "dependencies")])
        self.assertEqual(extstats.wanted(scan, 100, 250), [])
        self.assertEqual(extstats.wanted(scan, 1, 50), [])              # 행 수가 적으면 무시
        self.assertEqual(extstats.wanted(scan, 5000, 1), [])            # 더 적게 나온 것은 상관관계로 설명되지 않음
        agg = {"Node Type": "Aggregate", "Group Key": ["t.a", "t.b"], "Plans": [dict(scan, Filter="")]}
        self.assertEqual(extstats.wanted(agg, 50000, 2000), [("s.t", ["a", "b"], "ndistinct")])
        agg["Group Key"] = ["date(t.a)", "t.b"]
        self.assertEqual(extstats.wanted(agg, 50000, 2000), [])


@unittest.skipUnless(DSN and STANDBY, "PGPLANWISE_TEST_STANDBY 미설정")
class StandbyTest(unittest.TestCase):
    def test_index_used_only_on_standby(self):
        pgexec.run_psql(DSN, "DROP SCHEMA IF EXISTS pgplanwise_ha CASCADE; CREATE SCHEMA pgplanwise_ha;"
                             "CREATE TABLE pgplanwise_ha.t AS SELECT g AS a, g AS b FROM generate_series(1, 5000) g;"
                             "CREATE INDEX t_read ON pgplanwise_ha.t (a); CREATE INDEX t_none ON pgplanwise_ha.t (b);")
        try:
            for _ in range(50):
                try:
                    pgexec.run_psql(STANDBY, "SET enable_seqscan = off; SELECT a FROM pgplanwise_ha.t WHERE a = 5;")
                    break
                except RuntimeError:
                    time.sleep(0.2)                # 복제 지연

            def unused(others):
                return {i.index_name: i for i in index_check.diagnose(DSN, 50, others=others)
                        if i.issue == "unused" and i.table_name == "t"}
            alone = unused(None)
            self.assertEqual(set(alone), {"t_read", "t_none"})
            self.assertEqual(alone["t_read"].evidence["nodes_missing"], 1)
            self.assertIn("지우지 말 것", alone["t_read"].suggestion)
            for _ in range(50):                    # PG14 이하는 통계가 늦게 반영됨
                both = unused([STANDBY, STANDBY])
                if len(both) == 1:
                    break
                time.sleep(0.2)
            self.assertEqual(set(both), {"t_none"})
            self.assertEqual(both["t_none"].evidence["nodes_missing"], 0)
        finally:
            pgexec.run_psql(DSN, "DROP SCHEMA pgplanwise_ha CASCADE;")


if __name__ == "__main__":
    unittest.main()
