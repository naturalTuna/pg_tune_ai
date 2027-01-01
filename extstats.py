#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgtune
"""
extstats.py  —  CREATE STATISTICS 추천

  플래너는 a = ? AND b = ? 를 서로 무관하다고 보고 비율을 곱한다. 실제로는 "도시를 알면 지역이 정해지는" 관계라면
  행 수를 수십 ~ 수백 배 적게 보고, Nested Loop 처럼 적은 행에만 좋은 계획을 고른다.

  추천 조건 (둘 다 만족할 때만)
    1. 추정 행 수와 실제 반환 행 수가 10배 이상 다르다
    2. 테이블 일부(최대 3만 행)를 읽어 보니 정말 컬럼끼리 얽혀 있다
  표본은 TABLESAMPLE SYSTEM 으로 읽는다. 표본의 값은 출력하지 않는다.
"""

from __future__ import annotations
import itertools
import json

import analyzer
import pgexec
import sqlguard

MIN_RATIO = 10.0        # 추정과 실제가 이 배수 이상 다를 때만
MIN_ROWS = 100          # 몇 행 차이는 계획에 영향이 없음
SAMPLE_ROWS = 30000     # ANALYZE 기본 표본과 같은 크기
MIN_DEGREE = 0.5        # 한 컬럼이 다른 컬럼을 정하는 정도 (1 = 완전히 정해짐)
MAX_COLS = 4

INFO_Q = """
SELECT json_build_object('kind', c.relkind, 'rows', greatest(c.reltuples, 0), 'schema', n.nspname, 'table', c.relname,
  'have', (SELECT coalesce(json_agg(json_build_object('kinds', s.stxkind::text[], 'cols',
             (SELECT json_agg(a.attname) FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attnum = ANY (s.stxkeys::int2[])))), '[]')
           FROM pg_statistic_ext s WHERE s.stxrelid = c.oid))
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.oid = to_regclass(:'pgtune_rel');
"""


def sample(dsn: str, rel: str, cols: list, rows: float) -> dict:
    """표본에서 {n, degree: {(a, b): a 가 b 를 정하는 정도}, groups: 조합 수, singles: [컬럼별 종류 수]}"""
    q = [sqlguard.quote_ident(c) for c in cols]
    pct = min(100.0, max(SAMPLE_ROWS * 150.0 / max(rows, 1), 0.0001))
    pairs = list(itertools.permutations(range(len(cols)), 2))
    # a 값이 2행 이상 나온 묶음만 본다 (1행짜리는 무조건 "정해진" 것으로 보임)
    deg = ", ".join(f"(SELECT coalesce(sum(n) FILTER (WHERE d = 1)::float8 / nullif(sum(n), 0), 0) FROM "
                    f"(SELECT count(*) AS n, count(DISTINCT c{b}) AS d FROM s WHERE c{a} IS NOT NULL GROUP BY c{a} "
                    f"HAVING count(*) > 1) x)" for a, b in pairs)
    sql = (f"WITH s AS MATERIALIZED (SELECT {', '.join(f'{c} AS c{i}' for i, c in enumerate(q))} FROM {rel} "
           f"TABLESAMPLE SYSTEM ({pct:.6f}) REPEATABLE (1) LIMIT {SAMPLE_ROWS}) "
           f"SELECT json_build_object('n', (SELECT count(*) FROM s), 'deg', json_build_array({deg}), "
           f"'groups', (SELECT count(*) FROM (SELECT DISTINCT * FROM s) x), 'singles', json_build_array("
           + ", ".join(f"(SELECT count(DISTINCT c{i}) FROM s)" for i in range(len(cols))) + "));")
    r = json.loads(pgexec.run_psql(dsn, pgexec.wrap_tx(sql, readonly=True)))
    return {"n": r["n"], "degree": dict(zip(pairs, r["deg"])), "groups": r["groups"], "singles": r["singles"]}


def _ddl(info: dict, cols: list, kind: str) -> str:
    name = "_".join([info["table"]] + cols)[:55] + "_st"
    sch = sqlguard.quote_ident(info["schema"]) + "."
    return (f"CREATE STATISTICS {sch}{sqlguard.quote_ident(name)} ({kind}) ON "
            f"{', '.join(sqlguard.quote_ident(c) for c in cols)} FROM {sch}{sqlguard.quote_ident(info['table'])};")


_KIND = {"dependencies": "f", "ndistinct": "d"}


def check(dsn: str, rel: str, cols: list, kind: str) -> dict | None:
    """컬럼들이 얽혀 있으면 추천 1건, 아니면 None. kind: dependencies (= 조건) / ndistinct (GROUP BY)"""
    cols = list(dict.fromkeys(cols))[:MAX_COLS]
    if len(cols) < 2:
        return None
    out = pgexec.run_psql(dsn, INFO_Q, {"pgtune_rel": rel}).strip()
    info = json.loads(out) if out else None
    # 파티션 테이블은 버전에 따라 부모의 확장 통계가 쓰이지 않아 제외
    if not info or info["kind"] != "r" or info["rows"] < 1000:
        return None
    s = sample(dsn, rel, cols, info["rows"])
    if s["n"] < 1000:
        return None
    if kind == "dependencies":
        tied = {p: d for p, d in s["degree"].items() if d >= MIN_DEGREE and s["singles"][p[0]] > 1 and s["singles"][p[1]] > 1}
        if not tied:
            return None
        keep = {i for p in tied for i in p}
        cols, strength = [c for i, c in enumerate(cols) if i in keep], max(tied.values())
    else:
        product = 1.0
        for d in s["singles"]:
            product *= max(d, 1)
        expect = min(product, s["n"] / 2)
        if s["groups"] * 3 > expect:
            return None
        strength = 1 - s["groups"] / expect
    if any(_KIND[kind] in h["kinds"] and set(cols) <= set(h["cols"] or []) for h in info["have"]):
        return None                     # 이미 있음. 추정이 틀린 이유는 다른 데 있음
    return {"table": rel, "columns": cols, "kind": kind, "ddl": _ddl(info, cols, kind),
            "analyze": f"ANALYZE {rel};", "correlation_pct": round(strength * 100, 1)}


def _off(est: float, act: float) -> bool:
    return max(est, act) >= MIN_ROWS and max(est, 1) / max(act, 1) >= MIN_RATIO or \
        act >= MIN_ROWS and act / max(est, 1) >= MIN_RATIO


def wanted(plan: dict, est: float, act: float) -> list:
    """[(테이블, 컬럼들, kind)] — 이 계획에서 확장 통계를 확인해 볼 곳. est / act 는 쿼리 전체의 추정 / 실제 행 수."""
    if not _off(est, act):
        return []
    nodes = list(analyzer.walk(plan))
    scans = [(analyzer.qual_rel(n), n) for n in nodes if analyzer.qual_rel(n) and n["Node Type"] != "ModifyTable"]
    agg = [n for n in nodes if n["Node Type"] in ("Aggregate", "Group") and n.get("Group Key")]
    if agg:
        # 묶음 수를 너무 많게 본 경우. 테이블 하나만 읽고 키가 전부 컬럼일 때만
        if est <= act or len({r for r, _ in scans}) != 1:
            return []
        keys = analyzer.sort_key_columns(agg[0]["Group Key"])
        return [(scans[0][0], keys, "ndistinct")] if len(keys) == len(agg[0]["Group Key"]) and len(keys) > 1 else []
    if act <= est:
        return []
    out = []
    for rel, n in scans:
        cond = " AND ".join(n[k] for k in ("Index Cond", "Recheck Cond", "Filter") if n.get(k))
        cols = list(dict.fromkeys(c for _, c, op, eq in analyzer.cond_refs(cond) if eq))
        if len(cols) > 1:
            out.append((rel, cols, "dependencies"))
    return out


def for_actual_plan(dsn: str, plan: dict) -> list:
    """실제 실행한 계획(EXPLAIN ANALYZE)에서 추천. 노드마다 추정 / 실제를 직접 비교한다."""
    out, seen = [], set()
    for n in analyzer.walk(plan):
        if "Actual Rows" not in n or not (analyzer.qual_rel(n) or n.get("Group Key")):
            continue
        for rel, cols, kind in wanted(n, n.get("Plan Rows", 0), n["Actual Rows"]):
            key = (rel, tuple(sorted(cols)), kind)
            if key in seen:
                continue
            seen.add(key)
            try:
                r = check(dsn, rel, cols, kind)
            except (RuntimeError, ValueError):
                r = None
            if r:
                out.append(dict(r, estimated_rows=n.get("Plan Rows", 0), actual_rows=n["Actual Rows"]))
    return out
