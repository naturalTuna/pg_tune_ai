# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""BRIN 대안 / GIN·GiST·LIKE 인덱스 / 파티셔닝."""
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import advanced  # noqa: E402
import htmlreport  # noqa: E402
import pgexec  # noqa: E402
import planlog  # noqa: E402
import workload  # noqa: E402

DSN, DB = os.environ.get("PGPLANWISE_TEST_DSN"), "pgplanwise_ad"
COLS = {"msg": {"type": "text"}, "v": {"type": "character varying"}, "doc": {"type": "jsonb"}, "tags": {"type": "text[]"},
        "tsv": {"type": "tsvector"}, "span": {"type": "int4range"}, "n": {"type": "integer"}, "Odd": {"type": "text"}}


class ClassifyTest(unittest.TestCase):
    def one(self, part):
        r = advanced.classify(part, "e", COLS)
        return r and (r["method"], r["key"], r["opclass"])

    def test_kinds(self):
        for part, want in (
                ("e.msg ~~ '%abc%'::text", ("gin", "msg", "gin_trgm_ops")),
                ("(e.v)::text ~~* $1", ("gin", "v", "gin_trgm_ops")),
                ("e.msg ~~ 'abc%'::text", ("btree", "msg", "text_pattern_ops")),
                ("e.msg ~~ '%ab%'::text", None),                         # 3글자 미만
                ("e.msg !~~ '%abc%'::text", None),
                ("lower(e.msg) ~~ $1", ("gin", "(lower(msg))", "gin_trgm_ops")),
                ('e."Odd" ~ $1', ("gin", '"Odd"', "gin_trgm_ops")),
                ("e.doc @> $1", ("gin", "doc", "jsonb_path_ops")),
                ("e.doc ? $1", ("gin", "doc", None)),
                ("e.tags && ARRAY[$1]", ("gin", "tags", None)),
                ("e.tsv @@ to_tsquery($1)", ("gin", "tsv", None)),
                ("to_tsvector('simple'::regconfig, e.msg) @@ to_tsquery($1)", ("gin", "(to_tsvector('simple'::regconfig, msg))", None)),
                ("e.span @> $1", ("gist", "span", None)),
                ("e.n = $1", None), ("(e.doc ->> 'k'::text) = $1", None), ("e.missing ~~ $1", None)):
            self.assertEqual(self.one(part), want, part)

    def test_period(self):
        g = 1 << 30
        self.assertEqual(advanced.pick_period(400 * g, 365), ("주", 52))
        self.assertEqual(advanced.pick_period(200 * g, 365), ("월", 12))
        self.assertEqual(advanced.pick_period(100 * g, 3650), ("년", 10))


SETUP = """
CREATE EXTENSION pg_stat_statements; CREATE EXTENSION hypopg; CREATE EXTENSION pg_trgm;
CREATE TABLE ev (id bigint PRIMARY KEY, at timestamptz, kind int, msg text, doc jsonb, tags text[], span int4range);
INSERT INTO ev SELECT g, '2026-01-01'::timestamptz + g * interval '1 min', g % 50, md5(g::text), jsonb_build_object('k', g % 5000),
  ARRAY['t' || g % 3000, 'u' || g % 7], int4range(g, g + 10) FROM generate_series(1, 120000) g;
ALTER TABLE ev SET (autovacuum_enabled = off);
"""
QUERIES = ["SELECT id FROM ev WHERE msg LIKE '%abcd%'", "SELECT id FROM ev WHERE doc @> '{\"k\":7}'", "SELECT id FROM ev WHERE tags && ARRAY['t5']",
           "SELECT id, kind FROM ev WHERE tags @> ARRAY['u1']", "SELECT id FROM ev WHERE span @> 500",
           "SELECT kind, count(*) FROM ev WHERE at >= '2026-02-01' AND at < '2026-02-03' GROUP BY kind",
           "DELETE FROM ev WHERE at < '2026-01-01 00:10'"]


@unittest.skipUnless(DSN, "PGPLANWISE_TEST_DSN 미설정")
class AdvancedIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pgexec.run_psql(DSN, f"DROP DATABASE IF EXISTS {DB};")
        pgexec.run_psql(DSN, f"CREATE DATABASE {DB};")
        cls.dsn = workload.db_dsn(DSN, DB)
        pgexec.run_psql(cls.dsn, SETUP)
        pgexec.run_psql(cls.dsn, "VACUUM ANALYZE ev;")
        pgexec.run_psql(cls.dsn, "SELECT pg_stat_statements_reset();")
        pgexec.run_psql(cls.dsn, "".join(f"{q};\n" * 2 for q in QUERIES))
        cls.old = advanced.BRIN_MIN_BYTES, advanced.PARTITION_MIN_BYTES, advanced.PARTITION_TARGET_BYTES
        advanced.BRIN_MIN_BYTES = advanced.PARTITION_MIN_BYTES = 1 << 20
        advanced.PARTITION_TARGET_BYTES = 10 << 20
        cls.r = workload.run(cls.dsn, min_calls=2)

    @classmethod
    def tearDownClass(cls):
        advanced.BRIN_MIN_BYTES, advanced.PARTITION_MIN_BYTES, advanced.PARTITION_TARGET_BYTES = cls.old
        pgexec.run_psql(DSN, f"DROP DATABASE IF EXISTS {DB};")

    def test_brin(self):
        x = next(x for x in self.r["indexes"] if x["columns"] == ["at"])
        b = x["brin_alternative"]
        self.assertIsNotNone(b)
        self.assertLess(b["estimated_size_bytes"] * 20, x["estimated_size_bytes"])

    def test_special_indexes_are_created_and_used(self):
        """추천 DDL 이 그대로 실행되고, 플래너가 실제로 쓴다. 15% 가 맞는 'u1' 조건은 추천하지 않는다."""
        s = {x["column"]: x for x in self.r["special_indexes"]}
        self.assertEqual({c: (x["method"], len(x["queries"])) for c, x in s.items()},
                         {"msg": ("gin", 1), "doc": ("gin", 1), "tags": ("gin", 1), "span": ("gist", 1)})
        self.assertEqual(s["msg"]["extension"], "pg_trgm")
        ddl = "".join(x["ddl"] for x in s.values())
        out = pgexec.run_psql(self.dsn, "BEGIN;" + ddl + "ANALYZE ev;" + "".join(
            f"EXPLAIN (COSTS off) {q};" for q in (QUERIES[0], QUERIES[1], QUERIES[2], QUERIES[4])) + "ROLLBACK;")
        self.assertNotIn("Seq Scan", out)
        pgexec.run_psql(self.dsn, ddl)                 # 이미 있으면 다시 권하지 않는다
        try:
            self.assertEqual(workload.run(self.dsn, min_calls=2)["special_indexes"], [])
        finally:
            pgexec.run_psql(self.dsn, "DROP INDEX ev_msg_idx, ev_doc_idx, ev_tags_idx, ev_span_idx;")

    def test_partitioning(self):
        p = self.r["partitioning"]
        self.assertEqual([(x["table"], x["column"]) for x in p], [("public.ev", "at")])
        self.assertGreater(p[0]["deleted_rows"], 0)
        self.assertAlmostEqual(p[0]["span_days"], 83, delta=2)
        self.assertIn("ev_pkey", " ".join(p[0]["notes"]))

    def test_small_tables_left_alone(self):
        advanced.BRIN_MIN_BYTES, advanced.PARTITION_MIN_BYTES, keep = 1 << 40, 1 << 40, (1 << 20, 1 << 20)
        try:
            r = workload.run(self.dsn, min_calls=2)
            self.assertEqual((r["partitioning"], {x["brin_alternative"] for x in r["indexes"]}), ([], {None}))
        finally:
            advanced.BRIN_MIN_BYTES, advanced.PARTITION_MIN_BYTES = keep

    def test_report(self):
        t = workload.format_report(self.r)
        for w in ("특수 인덱스 후보", "[미검증]", "파티셔닝 검토", "USING brin"):
            self.assertIn(w, t)
        h = htmlreport.render([json.loads(json.dumps(self.r))], "t")
        for w in ("특수 인덱스 후보", "파티셔닝 검토", "BRIN"):
            self.assertTrue(w in h, w)

    def test_prefix_like_from_log(self):
        """로그에는 값이 있으므로 앞이 고정된 LIKE 를 구분하고, B-tree 라서 hypopg 로 검증된다."""
        q = "SELECT id FROM ev WHERE msg LIKE 'abcd%'"
        plan = json.loads(pgexec.run_psql(self.dsn, f"EXPLAIN (ANALYZE, FORMAT JSON) {q};"))[0]
        path = os.path.join(ROOT, "tests", f".prefix_{os.getpid()}.log")
        body = json.dumps({"Query Text": q, "Plan": plan["Plan"]}, indent=1).replace("\n", "\n\t")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"2027-01-01 10:00:00 KST [1] LOG:  duration: 50.0 ms  plan:\n\t{body}\n")
        try:
            r = planlog.run([path], self.dsn)
        finally:
            os.unlink(path)
        c_locale = pgexec.run_psql(self.dsn, "SELECT datcollate IN ('C', 'POSIX') FROM pg_database WHERE datname = current_database();").strip() == "t"
        if c_locale:
            self.skipTest("C 로케일에서는 일반 B-tree 로 충분")
        self.assertEqual([(x["operator_class"], x["verified"]) for x in r["special_indexes"]], [("text_pattern_ops", True)])
        self.assertNotIn("abcd", json.dumps(r))


if __name__ == "__main__":
    unittest.main()
