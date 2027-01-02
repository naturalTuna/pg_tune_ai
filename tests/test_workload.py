# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""workload 단위 테스트 (DB 불필요): 쿼리 텍스트 처리 / 기존 인덱스 비교 / 묶기."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import workload as w  # noqa: E402


class TextTest(unittest.TestCase):
    def test_has_params(self):
        self.assertTrue(w.has_params("SELECT * FROM t WHERE a=$1"))
        for s in ("SELECT 1", "SELECT '$1'", "SELECT a$1 FROM t", "SELECT 1 -- $1", "SELECT $$x$$"):
            self.assertFalse(w.has_params(s), s)

    def test_fix_typed_params(self):
        for src, want in (
            ("d >= date $1", "d >= CAST($1 AS date)"),
            ("t < timestamp with time zone $2", "t < CAST($2 AS timestamp with time zone)"),
            ("t < timestamp(3) $2", "t < CAST($2 AS timestamp(3))"),
            ("now() - interval $1", "now() - CAST($1 AS interval)"),
            ("now() - interval $1 day", "now() - CAST($1 AS interval day)"),
            ("extract($1 FROM created_at)", "pg_catalog.extract($1, created_at)"),
        ):
            self.assertEqual(w.fix_typed_params(src), want)

    def test_extract_on_pg13(self):
        self.assertEqual(w.fix_typed_params("extract($1 FROM d)", 130023), "pg_catalog.date_part($1, d)")

    def test_fix_leaves_others(self):
        for s in ("a = $1", "$1::date", "o.date = $1", "x AND $1", "'date $1' = a", "LIMIT $1", "a IN ($1)",
                  '"date" = $1', "update_date $1"):
            self.assertEqual(w.fix_typed_params(s), s)

    def test_notes(self):
        self.assertEqual(w.query_notes("SELECT 1 FROM t WHERE a IN ($1 /*, ... */) AND b LIKE $2 LIMIT $3", False),
                         ["in_list_squashed", "limit_param", "like_param"])

    def test_compact_params(self):
        self.assertEqual(w.compact_params("a=$3 AND b=$1 AND c=$3 AND d='$9'"), "a=$2 AND b=$1 AND c=$2 AND d='$9'")

    def test_supported_versions(self):
        import json
        import re
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "manifest.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["requires"]["pg"], {"min": w.PG_MIN, "max": w.PG_MAX})
        with open(os.path.join(root, ".github", "workflows", "test.yml"), encoding="utf-8") as f:
            ci = re.search(r"^ +pg: \[([^\]]+)\]", f.read(), re.M).group(1)
        self.assertEqual(sorted(int(x) for x in re.findall(r"\d+", ci)), list(range(w.PG_MIN, w.PG_MAX + 1)))
        self.assertIsNone(w.check_version(130000))
        self.assertIsNone(w.check_version(190002))
        self.assertIn("20", w.check_version(200000))
        with self.assertRaises(RuntimeError):
            w.check_version(120022)

    def test_infer_limit(self):
        f = w.infer_limit
        self.assertEqual(f("SELECT * FROM t WHERE a=$1 LIMIT $2", 200, 10), "SELECT * FROM t WHERE a=$1 LIMIT 20")
        for s, rows, calls in (("SELECT * FROM t LIMIT $1", 199, 10),                 # 매번 같은 행 수가 아님
                               ("SELECT * FROM t LIMIT $1", 0, 10), ("SELECT * FROM t LIMIT $1", 20, 1),
                               ("SELECT * FROM t LIMIT $1 OFFSET $2", 200, 10),
                               ("SELECT * FROM (SELECT * FROM t LIMIT $1) x", 200, 10)):
            self.assertIsNone(f(s, rows, calls), s)

    def test_system_query(self):
        for s in ("SELECT $1", "SELECT set_config($1, $2, $3)", "SELECT * FROM pg_stat_activity", "SELECT version()"):
            self.assertTrue(w.is_system_query(s), s)
        for s in ("SELECT app.slow_report($1)", "SELECT a FROM t", "UPDATE t SET a = $1", "SELECT * FROM pg_orders"):
            self.assertFalse(w.is_system_query(s), s)

    def test_db_dsn(self):
        self.assertEqual(w.db_dsn("host=h dbname=a", "b'c"), "host=h dbname=a dbname='b\\'c'")
        self.assertEqual(w.db_dsn("postgresql://u@h:5432/a?sslmode=require", "x y"),
                         "postgresql://u@h:5432/x%20y?sslmode=require")
        self.assertEqual(w.db_dsn("app", "b"), "dbname='b'")


def ix(keys, options=None, **kw):
    return dict({"name": "public.ix", "valid": True, "am": "btree", "plain": True, "constraint": False,
                 "include": [], "predicate": None, "keys": keys, "options": options or [0] * len(keys)}, **kw)


class ExistingIndexTest(unittest.TestCase):
    def test_covered(self):
        self.assertTrue(w.covered_by(["a"], [ix(["a", "b"])]))
        self.assertTrue(w.covered_by(["a", "b"], [ix(["a", "b"])]))
        self.assertTrue(w.covered_by(["Region"], [ix(['"Region"'])]))
        self.assertTrue(w.covered_by(["(date(created_at))"], [ix(["date(created_at)"])]))
        self.assertTrue(w.covered_by(["a", "b DESC"], [ix(["a", "b"], [3, 0])]))       # 거꾸로 읽으면 같음

    def test_not_covered(self):
        self.assertIsNone(w.covered_by(["a", "b"], [ix(["a"])]))
        self.assertIsNone(w.covered_by(["b"], [ix(["a", "b"])]))
        self.assertIsNone(w.covered_by(["a", "b DESC"], [ix(["a", "b"])]))
        for kw in ({"valid": False}, {"am": "hash"}, {"plain": False}):                # INVALID / hash / partial
            self.assertIsNone(w.covered_by(["a"], [ix(["a"], **kw)]))

    def test_replaceable(self):
        self.assertEqual(w.replaceable(["a", "b"], [ix(["a"])]), ["public.ix"])
        self.assertEqual(w.replaceable(["a", "b"], [ix(["a"], constraint=True)]), [])  # PK / UNIQUE
        self.assertEqual(w.replaceable(["a"], [ix(["a"])]), [])
        self.assertEqual(w.replaceable(["a"], [ix(["a"])], ["b"]), ["public.ix"])                    # INCLUDE 만 추가
        self.assertEqual(w.replaceable(["a", "b"], [ix(["a"], include=["z"])]), [])                   # 기존 INCLUDE 가 빠짐
        self.assertEqual(w.replaceable(["a", "b"], [ix(["a"])], pred="x IS NULL"), [])                # partial 은 대신 못 함

    def test_covered_include_and_partial(self):
        self.assertTrue(w.covered_by(["a"], [ix(["a", "b"])], ["b"]))
        self.assertIsNone(w.covered_by(["a"], [ix(["a"])], ["b"]))
        self.assertTrue(w.covered_by(["a"], [ix(["a"], predicate="(x IS NULL)")], pred="x IS NULL"))
        self.assertIsNone(w.covered_by(["a"], [ix(["a"], predicate="x IS NULL")]))

    def test_invalid(self):
        self.assertEqual(w.invalid_same(["a"], [ix(["a"], valid=False)]), ["public.ix"])


def q(i, ms, *cands):
    return {"queryid": i, "total_ms": ms, "cands": [{"rel": "public.t", "cols": list(c)} for c in cands]}


class IndexFilterTest(unittest.TestCase):
    def cols(self, **node):
        base = {"Node Type": "Bitmap Heap Scan", "Relation Name": "t", "Schema": "public"}
        return [c.columns for c in w.index_filter_candidates(dict(base, **node))]

    def test_equality_then_one_range(self):
        self.assertEqual(self.cols(**{"Recheck Cond": "(t.a = $1)", "Filter": "((t.r > $2) AND (t.s < $3) AND (t.b = $4))"}),
                         [["a", "b", "r"]])

    def test_join_key(self):
        self.assertEqual(self.cols(**{"Node Type": "Index Scan", "Index Cond": "(t.a = o.id)", "Filter": "(t.b = $1)"}),
                         [["a", "b"]])

    def test_none(self):
        self.assertEqual(self.cols(**{"Recheck Cond": "(t.a = $1)"}), [])
        self.assertEqual(self.cols(**{"Recheck Cond": "(t.a = $1)", "Filter": "(t.b <> $2)"}), [])

    def test_sort_for_limit_keeps_equality(self):
        import analyzer
        plan = {"Node Type": "Limit", "Plans": [{"Node Type": "Sort", "Sort Key": ["t.c DESC"], "Plans": [
            {"Node Type": "Bitmap Heap Scan", "Relation Name": "t", "Schema": "public", "Alias": "t",
             "Plan Rows": 5000, "Recheck Cond": "(t.a = $1)"}]}]}
        f = analyzer.rule_sort_for_limit(plan, None, {})
        self.assertEqual(analyzer.derive_index_candidates([f])[0].ddl, "CREATE INDEX ON t (a, c DESC)")


COLS = {"gone": {"width": 8, "nulls": 0.9}, "done": {"width": 8, "nulls": 0.01}, "amt": {"width": 4, "nulls": 0},
        "active": {"width": 1, "nulls": 0, "bool": True, "vals": "{f,t}", "freqs": [0.95, 0.05]},
        "note": {"width": 300, "nulls": 0}, "kind": {"width": 4, "nulls": 0}, "nostat": {"width": None, "nulls": None}}


class PartialTest(unittest.TestCase):
    def preds(self, cond):
        return [p for _, p, _ in w.const_predicates(cond, COLS)]

    def test_const_predicates(self):
        self.assertEqual(self.preds("((t.done IS NULL) AND t.active AND (t.amt = $1))"), ["done IS NULL", "active"])
        self.assertEqual(self.preds("(gone IS NOT NULL)"), ["gone IS NOT NULL"])

    def test_not_useful_or_unsafe(self):
        for c in ("(t.gone IS NULL)", "(NOT t.active)", "(t.nostat IS NULL)", "((t.done IS NULL) OR t.active)",
                  "(t.kind = 1)", "(t.note = ') AND (done IS NULL'::text)"):
            self.assertEqual(self.preds(c), [], c)

    def test_candidates_drop_predicate_column_and_use_sort(self):
        plan = {"Node Type": "Sort", "Sort Key": ["t.amt DESC"], "Plans": [
            {"Node Type": "Seq Scan", "Relation Name": "t", "Schema": "public", "Alias": "t",
             "Filter": "((t.done IS NULL) AND (t.kind = $1))"}]}
        qq = {"plan": plan, "generic": True, "cands": [{"rel": "public.t", "cols": ["done", "kind"]}]}
        w.add_partial_candidates([qq], {"public.t": {"root": "public.t", "columns": COLS}})
        self.assertEqual([c["cols"] for c in qq["cands"] if c.get("pred") == "done IS NULL"], [["kind"], ["kind", "amt DESC"]])

    def test_ddl(self):
        self.assertEqual(w.make_ddl("public.t", ["a DESC"], ["B"], "x IS NULL"),
                         'CREATE INDEX ON public.t (a DESC) INCLUDE ("B") WHERE x IS NULL')


class IncludeTest(unittest.TestCase):
    def test_include_for(self):
        f = w.include_for
        self.assertEqual(f(["kind"], ["SELECT sum(amt), count(*) FROM t WHERE kind = $1"], COLS), ["amt"])
        self.assertIsNone(f(["kind"], ["SELECT * FROM t WHERE kind = $1"], COLS))
        self.assertIsNone(f(["kind"], ["SELECT t.* FROM t WHERE kind = $1"], COLS))
        self.assertIsNone(f(["kind"], ["SELECT note FROM t WHERE kind = $1"], COLS))           # 너무 넓음
        self.assertIsNone(f(["kind"], ["SELECT kind FROM t WHERE kind = $1"], COLS))           # 더할 것이 없음
        self.assertIsNone(f(["kind"], ["SELECT nostat FROM t WHERE kind = $1"], COLS))         # 폭을 모름

    def refine(self, after):
        c = {"cols": ["a"], "ddl": "k"}
        v = {"cols": ["a"], "ddl": "v"}
        out = w.refine_include([c], [], {"1": 10000.0}, {"1": 1}, lambda cs: {"1": after if cs[0] is v else 2000.0},
                               lambda x: [v] if x is c else [])
        return out[0]["ddl"]

    def test_refine(self):
        self.assertEqual(self.refine(50.0), "v")
        self.assertEqual(self.refine(1800.0), "k")             # 원래의 2% 만 더 줄어듦 → INCLUDE 안 붙임

    def test_existing_cols(self):
        self.assertEqual(w.existing_cols(ix(["a", '"B"', "lower(c)"], [3, 0, 0])), ["a DESC", "B", "(lower(c))"])
        self.assertIsNone(w.existing_cols(ix(["a"], [2])))


class MergeTest(unittest.TestCase):
    def test_pool_adds_reordered_variant(self):
        pool = w.pool_candidates([q("1", 10, ["a", "b"]), q("2", 5, ["b"])])
        self.assertEqual({c["ddl"]: (c["derived"], c["weight"]) for c in pool}, {
            "CREATE INDEX ON public.t (a, b)": (False, 10), "CREATE INDEX ON public.t (b)": (False, 5),
            "CREATE INDEX ON public.t (b, a)": (True, 15)})

    def test_lift_partitions(self):
        t = {"public.t": {"root": "public.parent"}}
        a, b = dict(q("1", 1, ["a"]), generic=True), dict(q("2", 1, ["a"]), generic=False)
        w.lift_partitions([a, b], t)
        self.assertEqual((a["cands"][0]["rel"], b["cands"][0]["rel"]), ("public.parent", "public.t"))

    def test_static_merge_without_hypopg(self):
        out = w.merge_static(w.pool_candidates([q("1", 10, ["a", "b"], ["a"]), q("2", 5, ["a"]), q("3", 99, ["c"])]))
        self.assertEqual([(c["ddl"], c["weight"]) for c in out],
                         [("CREATE INDEX ON public.t (c)", 99), ("CREATE INDEX ON public.t (a, b)", 15)])

    # --- 가짜 플래너: 쿼리마다 {인덱스 컬럼: cost} 중 최소 ---
    def choose(self, table, weight, cols):
        base = {i: 100.0 for i in table}
        cands = [{"rel": "public.t", "table": "public.t", "related": {"public.t"}, "cols": c, "ddl": w.make_ddl("public.t", c)}
                 for c in cols]

        def cost(i, cs):
            return min([100.0] + [table[i].get(",".join(c["cols"]), 100.0) for c in cs])

        def evaluate(chosen, c):
            costs = {i: cost(i, chosen + [c]) for i in table}
            return costs, {i: costs[i] < cost(i, chosen) for i in table}

        ch = w.select_indexes(cands, base, weight, evaluate)
        keep = w.prune(ch, base, lambda cs: {i: cost(i, cs) for i in table})
        return [",".join(p["cand"]["cols"]) for p in ch], [",".join(c["cols"]) for c in keep], ch

    def test_one_index_for_two_queries(self):
        ch, keep, res = self.choose({"1": {"a": 2, "a,b": 2}, "2": {"a,b": 3, "a": 40}}, {"1": 1000, "2": 500},
                                    [["a"], ["a", "b"]])
        self.assertEqual((ch, keep), (["a,b"], ["a,b"]))
        self.assertAlmostEqual(res[0]["saved"], 1000 * 0.98 + 500 * 0.97)

    def test_small_extra_gain_dropped(self):
        # (r,a) 로 이미 18 까지 줄었고 전용 (a) 는 15 → 추가 효과 3% → 안 만듦 (PG18 skip scan 상황)
        ch, _, _ = self.choose({"1": {"r,a": 1}, "2": {"r,a": 18, "a": 15}}, {"1": 1000, "2": 10}, [["r", "a"], ["a"]])
        self.assertEqual(ch, ["r,a"])

    def test_priority_uses_total_time(self):
        ch, _, _ = self.choose({"1": {"a": 1}, "2": {"b": 50}}, {"1": 10, "2": 1000}, [["a"], ["b"]])
        self.assertEqual(ch, ["b", "a"])

    def test_tie_prefers_fewer_columns(self):
        ch, _, _ = self.choose({"1": {"a": 2, "a,b": 2}}, {"1": 1}, [["a", "b"], ["a"]])
        self.assertEqual(ch, ["a"])

    def test_prefix_absorbed(self):
        # (a) 가 더 작아서 5% 넘게 이득이어도 (a,b) 를 만들면 (a) 는 따로 만들지 않음
        ch, _, _ = self.choose({"1": {"a": 40, "a,b": 50}, "2": {"a,b": 1}}, {"1": 1, "2": 1000}, [["a"], ["a", "b"]])
        self.assertEqual(ch, ["a,b"])

    def test_prune_superseded(self):
        # (a) 를 먼저 골랐지만 나중에 고른 (a,b) 가 쿼리 1도 처리 → (a) 제거
        ch, keep, _ = self.choose({"1": {"a": 2, "a,b": 5}, "2": {"a,b": 3}}, {"1": 1000, "2": 1},
                                  [["a"], ["a", "b"]])
        self.assertEqual((ch, keep), (["a", "a,b"], ["a,b"]))

    def test_unusable_candidate_ignored(self):
        self.assertEqual(w.select_indexes([{"table": "t", "related": {"t"}, "cols": ["a"], "ddl": "x"}],
                                          {"1": 1.0}, {"1": 1}, lambda ch, c: None), [])


class WriteTest(unittest.TestCase):
    def test_parse_write(self):
        p = w.parse_write
        self.assertEqual(p('INSERT INTO app."Orders" (a) VALUES ($1)'),
                         {"schema": "app", "rel": "Orders", "kind": "INSERT", "set_cols": []})
        self.assertEqual(p("/* x */ UPDATE ONLY T SET a = $1, \"B\" = b + $2 WHERE c = $3"),
                         {"schema": None, "rel": "t", "kind": "UPDATE", "set_cols": ["a", "B"]})
        self.assertEqual(p("UPDATE t x SET (a, b) = ($1, $2)")["set_cols"], ["a", "b"])
        self.assertEqual(p("COPY t (a, b) FROM STDIN")["kind"], "COPY")
        self.assertEqual(p("MERGE INTO t USING s ON $1 WHEN MATCHED THEN DO NOTHING")["rel"], "t")
        for s in ("COPY t TO STDOUT", "DELETE FROM t", "SELECT 1", "SELECT 'INSERT INTO t'"):
            self.assertIsNone(p(s), s)

    def test_index_write_rows(self):
        wr = [{"kind": "INSERT", "rows": 100, "set_cols": []}, {"kind": "UPDATE", "rows": 1000, "set_cols": ["a"]}]
        self.assertEqual(w.index_write_rows(["a"], wr, 0.9), 1100)              # 인덱스 컬럼을 바꿈 → 전부
        self.assertEqual(w.index_write_rows(["b DESC"], wr, 0.9), 200)          # HOT 90% → 10% 만
        self.assertEqual(w.index_write_rows(["(lower(a))"], wr, 0.9), 1100)
        self.assertEqual(w.index_write_rows(["a"], [], 0), 0)


class SkewTest(unittest.TestCase):
    def test_skew_of(self):
        self.assertEqual(w.skew_of(2, 0, [0.99, 0.01])["kind"], "rare")
        self.assertEqual(w.skew_of(1000, 0, [0.5, 0.001])["kind"], "common")
        self.assertEqual(w.skew_of(3, 0, [0.6, 0.3996])["kind"], "rare")        # MCV 에 없는 나머지 값이 드묾
        for args in ((2, 0, [0.5, 0.5]), (1000, 0, [0.002, 0.001]), (1000, 0, None), (1, 0, [1.0]), (0, 0, [0.9])):
            self.assertIsNone(w.skew_of(*args), args)

    def test_param_equalities(self):
        plan = {"Node Type": "Seq Scan", "Relation Name": "t", "Schema": "app",
                "Filter": "(((t.s)::text = $1) AND (t.r > $2) AND (t.x = ANY (ARRAY[$3, $4])) AND (t.k = o.id) AND (t.c = 5))"}
        self.assertEqual([(c, n) for _, c, _, n in w.param_equalities(plan)], [("s", 1), ("x", None)])


if __name__ == "__main__":
    unittest.main()
