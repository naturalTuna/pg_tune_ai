#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgtune
"""
advice.py  —  PG19 의 pg_plan_advice (contrib 기본 포함) 로 실행계획 제어

  pg_hint_plan 과 다른 점
    - 쿼리에 주석을 달지 않고 설정값(pg_plan_advice.advice)으로 준다
    - 조인 방식은 "안쪽에 오는 테이블" 을 적는다: HASH_JOIN(c)
    - 인덱스 스캔은 인덱스 이름까지 적는다: INDEX_SCAN(o o_cid_idx)
    - 적용됐는지 EXPLAIN 이 알려 준다 (matched / not matched / failed ...)
    - 행 수 보정(Rows)은 없다

  from_plan() 은 실행계획을 advice 로 옮긴다 → 업그레이드로 계획이 나빠졌을 때 예전 계획을 되살리는 데 쓴다.
"""

from __future__ import annotations
import re

import lang
import analyzer
import pgexec
import sqlguard

PG_MIN = 190000
LOAD = "LOAD 'pg_plan_advice';"


def available(dsn: str, num: int) -> tuple:
    """(쓸 수 있는지, 못 쓰는 이유)"""
    if num < PG_MIN:
        return False, lang.t("pg_plan_advice 는 PG19 부터", "pg_plan_advice needs PG19 or later")
    try:
        pgexec.run_psql(dsn, LOAD)
        return True, ""
    except RuntimeError as e:
        msg = str(e)
        if "permission denied" in msg or "not allowed" in msg or "superuser" in msg:
            return False, lang.t("LOAD 'pg_plan_advice' 권한 없음 — superuser 로 실행하거나 session_preload_libraries 에 추가", "no permission to LOAD 'pg_plan_advice' - run as superuser or add it to session_preload_libraries")
        if "could not access file" in msg:
            return False, lang.t("pg_plan_advice 미설치 — postgresql-contrib 패키지 확인", "pg_plan_advice is not installed - check the postgresql-contrib package")
        return False, msg.strip().splitlines()[-1]


def check(text: str) -> str:
    """우리가 만든 것이든 사용자가 준 것이든 advice 문법에 쓰는 글자만 허용."""
    if not text or not re.fullmatch(r"[\w\s(){}#/@.$\"]+", text):
        raise sqlguard.SqlGuardError(lang.t("advice 에 쓸 수 없는 글자가 있음", "advice contains characters that are not allowed"))
    return text


def set_sql(text: str, local: bool = False) -> str:
    return f"SET {'LOCAL ' if local else ''}pg_plan_advice.advice = '{check(text)}';"


def feedback(root: dict) -> list:
    """[(advice 항목, 상태)] — EXPLAIN 이 알려 준 적용 결과."""
    return re.findall(r"^(.+?) /\* (.+?) \*/$", root.get("Supplied Plan Advice") or "", re.M)


def applied(root: dict) -> bool:
    fb = feedback(root)
    return bool(fb) and all(s == "matched" for _, s in fb)


# ---------------------------------------------------------------------------
# 실행계획 → advice
# ---------------------------------------------------------------------------
class Unsupported(ValueError):
    pass


_SCAN = {"Seq Scan": "SEQ_SCAN", "Index Scan": "INDEX_SCAN", "Index Only Scan": "INDEX_ONLY_SCAN", "Bitmap Heap Scan": "BITMAP_HEAP_SCAN",
         "Tid Scan": "TID_SCAN", "Tid Range Scan": "TID_SCAN"}
_LEAF = ("Function Scan", "Values Scan", "CTE Scan", "Table Function Scan", "Foreign Scan", "Sample Scan")
_JOIN = ("Nested Loop", "Hash Join", "Merge Join")
_THROUGH = ("Hash", "Sort", "Incremental Sort", "Materialize", "Memoize", "Gather", "Gather Merge", "Limit", "Result", "LockRows",
            "ModifyTable", "WindowAgg", "ProjectSet")
_TOP = ("Aggregate", "Group", "Unique")      # 조인 위에 있을 때만. 조인 아래에 있으면 서브쿼리가 있던 계획


def _names(tree) -> list:
    return [tree] if isinstance(tree, str) else [n for t in tree for n in _names(t)]


def _item(tree) -> str:
    return tree if isinstance(tree, str) else "(" + " ".join(_item(t) for t in tree) + ")"


def from_plan(plan: dict) -> str:
    """최상위 조인 문제 하나짜리 계획만. 서브쿼리 / 파티션 / 집합 연산이 섞이면 Unsupported."""
    out, gathered, seen = [], [], []

    def main_children(n):
        return [c for c in n.get("Plans") or [] if c.get("Parent Relationship") not in ("SubPlan", "InitPlan")]

    def go(n, in_join):
        t, kids = n["Node Type"], main_children(n)
        if t in _SCAN or t in _LEAF:
            name = sqlguard.quote_ident(n.get("Alias") or n.get("Relation Name") or "")
            if not name or name in seen:
                raise Unsupported(lang.t("별칭이 없거나 겹침", "missing or duplicate alias"))
            seen.append(name)
            if t in _SCAN:
                idx = f" {sqlguard.quote_ident(n['Index Name'])}" if t.startswith("Index") else ""
                out.append(f"{_SCAN[t]}({name}{idx})")
            return name
        if t in _JOIN and len(kids) == 2:
            outer, inner = go(kids[0], True), go(kids[1], True)
            w = kids[1]["Node Type"]
            kind = ("HASH_JOIN" if t == "Hash Join" else
                    "MERGE_JOIN_" + ("MATERIALIZE" if w == "Materialize" else "PLAIN") if t == "Merge Join" else
                    "NESTED_LOOP_" + {"Materialize": "MATERIALIZE", "Memoize": "MEMOIZE"}.get(w, "PLAIN"))
            out.append(f"{kind}({inner if isinstance(inner, str) else '(' + ' '.join(_names(inner)) + ')'})")
            return (outer if isinstance(outer, list) else [outer]) + [inner]
        if (t in _THROUGH or (t in _TOP and not in_join)) and len(kids) == 1:
            tree = go(kids[0], in_join)
            if t in ("Gather", "Gather Merge"):
                names = _names(tree)
                gathered.extend(names)
                out.append(f"{'GATHER' if t == 'Gather' else 'GATHER_MERGE'}({names[0] if len(names) == 1 else '(' + ' '.join(names) + ')'})")
            return tree
        raise Unsupported(lang.t(f"{t} 이 있는 계획은 옮길 수 없음", f"plans containing {t} cannot be converted"))

    tree = go(plan, False)
    if isinstance(tree, list):
        out.insert(0, "JOIN_ORDER(" + " ".join(_item(x) for x in tree) + ")")
    serial = [n for n in seen if n not in gathered]
    if serial:
        out.append(f"NO_GATHER({' '.join(serial)})")
    return check(" ".join(out))


def from_experiment(exp: dict, indexes: list) -> list:
    """analyzer 의 힌트 실험 → advice 들. 옮길 수 없으면 빈 목록. indexes: 그 테이블에서 쓸 수 있는 인덱스 이름."""
    kind, ex = exp["hint"].split("(", 1)[0], exp.get("extra") or {}
    if kind in ("HashJoin", "MergeJoin") and ex.get("inner"):
        return [f"{'HASH_JOIN' if kind == 'HashJoin' else 'MERGE_JOIN_PLAIN'}({sqlguard.quote_ident(ex['inner'])})"]
    if kind == "IndexScan" and ex.get("alias"):
        return [f"INDEX_SCAN({sqlguard.quote_ident(ex['alias'])} {i})" for i in indexes[:3]]
    if kind == "BitmapScan" and ex.get("alias"):
        return [f"BITMAP_HEAP_SCAN({sqlguard.quote_ident(ex['alias'])})"]
    return []


def how_to_apply(text: str) -> str:
    return (f"pg_plan_advice: 세션이나 트랜잭션에서 {set_sql(text, True)} 로 적용. 쿼리를 고칠 수 없으면 pg_stash_advice 로 queryid 에 고정")
