#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgtune
"""
rewrite.py  —  쿼리를 고쳐서 빨라질 수 있는 곳 찾기

  쿼리 글자를 보고 찾는다(SQL 파서가 아니라 모양을 알아보는 방식). 결과가 항상 같은 것만 고친 SQL 을 만들고,
  두 쿼리를 EXPLAIN 해서 cost 를 비교한다. 결과가 달라질 수 있는 것은 설명만 한다.
  쿼리를 실행하지 않는다.
"""

from __future__ import annotations
import re

import analyzer
import sqlguard
import verifier
import workload

_I = sqlguard._IDENT
_COL = r"(?P<col>(?:" + _I + r"\s*\.\s*)?" + _I + r")"
_VAL = r"(?P<val>\$\d+|'[^']*'(?:\s*::\s*date)?|date\s+(?:'[^']*'|\$\d+)|CAST\s*\(\s*(?:\$\d+|'[^']*')\s+AS\s+date\s*\)|current_date)"
_END = r"(?=\s*(?:\)|;|$|\bAND\b|\bOR\b|\bGROUP\b|\bORDER\b|\bLIMIT\b|\bUNION\b|\bHAVING\b|\bWINDOW\b|\bFOR\b|\bOFFSET\b|\bFETCH\b))"


def _day(v: str) -> str:
    v = v.strip()
    return v if v.lower().startswith(("cast", "current_date", "date")) or "::" in v else f"CAST({v} AS date)"


def _range(m) -> str:
    c, v = m.group("col"), _day(m.group("val"))
    return f"{c} >= {v} AND {c} < {v} + 1"


_DATE = [re.compile(r"(?<![\w.\"])date\s*\(\s*" + _COL + r"\s*\)\s*=\s*" + _VAL + _END, re.I),
         re.compile(r"(?<![\w.\"])" + _COL + r"\s*::\s*date\s*=\s*" + _VAL + _END, re.I),
         re.compile(r"(?<![\w.\"])CAST\s*\(\s*" + _COL + r"\s+AS\s+date\s*\)\s*=\s*" + _VAL + _END, re.I)]
_ANY = re.compile(r"(?P<val>\$\d+|'[^']*'|\b\d+)\s*=\s*ANY\s*\(\s*(?P<col>(?:" + _I + r"\s*\.\s*)?" + _I + r")\s*\)", re.I)

_NOT_ANY = re.compile(r"\bNOT\s*\(*\s*" + _ANY.pattern, re.I)


def _sub(rx, repl, sql: str) -> str:
    """문자열 안의 글자에 속지 않게 code_only 로 찾고, 바꿀 때는 원문을 쓴다."""
    code, out, pos = sqlguard.code_only(sql), [], 0
    for m in rx.finditer(code):
        real = rx.match(sql, m.start())
        if not real or real.end() != m.end():
            continue
        out += [sql[pos:m.start()], repl(real)]
        pos = m.end()
    return "".join(out) + sql[pos:]


def _dates(sql: str) -> str:
    for rx in _DATE:
        sql = _sub(rx, _range, sql)
    return sql


def _arrays(sql: str) -> str:
    if _NOT_ANY.search(sqlguard.code_only(sql)):
        return sql                       # NULL 이 있으면 NOT 의 결과가 달라진다
    return _sub(_ANY, lambda m: f"{m.group('col')} @> ARRAY[{m.group('val')}]", sql)


# (이름, 찾는 모양, 설명, 조치, 고치는 함수 또는 None)
CHECKS = [
    ("date_cast", lambda c: any(rx.search(c) for rx in _DATE), "컬럼을 date 로 바꿔서 비교 — 컬럼의 인덱스와 파티션 프루닝을 쓰지 못함",
     "하루를 범위로 바꾸면 결과는 같고 인덱스를 쓸 수 있음", _dates),
    ("any_array_column", lambda c: bool(_ANY.search(c)), "값 = ANY(배열 컬럼) — 배열 컬럼의 GIN 인덱스를 쓰지 못함",
     "@> 로 바꾸면 GIN 인덱스를 쓸 수 있음. 인덱스가 없으면 차이 없음 (배열 컬럼이 아니라 배열 값이면 그대로 둘 것)", _arrays),
    ("not_in_subquery", lambda c: bool(re.search(r"\bNOT\s+IN\s*\(\s*(?:SELECT|WITH)\b", c, re.I)),
     "NOT IN (서브쿼리) — 조인으로 바꾸지 못해 느리고, 서브쿼리에 NULL 이 하나라도 있으면 결과가 0건이 됨",
     "NOT EXISTS (SELECT 1 FROM ... WHERE ... = ...) 로 바꿀 것. NULL 이 있을 때 결과가 달라지므로 의도한 쪽인지 확인", None),
    ("count_exists", lambda c: bool(re.search(r"\(\s*SELECT\s+count\s*\([^)]*\)\s+FROM\b[^()]*(?:\([^()]*\)[^()]*)*\)\s*(?:(?:>|=|<>)\s*0\b|>=\s*1\b|(?:>=?|=|<>)\s*\$\d+)", c, re.I)),
     "서브쿼리에서 전부 세어 비교 (count(*) > 0)", "있는지만 보는 것이라면 EXISTS (SELECT 1 ...). 하나만 찾으면 멈춤", None),
    ("offset_paging", lambda c: bool(re.search(r"\bOFFSET\s+(?:\$\d+|[1-9]\d{2,})", c, re.I)),
     "OFFSET 페이지 넘기기 — 앞의 행을 전부 읽고 버리므로 뒤쪽 페이지일수록 느림",
     "마지막으로 본 값 다음부터 읽는 방식으로: WHERE (정렬컬럼, id) < (마지막 값, 마지막 id) ORDER BY ... LIMIT n", None),
    ("order_by_random", lambda c: bool(re.search(r"\bORDER\s+BY\s+random\s*\(\s*\)", c, re.I)),
     "ORDER BY random() — 전체를 읽고 정렬해야 몇 건을 고름", "TABLESAMPLE 이나 id 범위에서 무작위로 고르는 방법 검토", None),
    ("union_dedup", lambda c: bool(re.search(r"\bUNION\b(?!\s+ALL\b)", c, re.I)),
     "UNION 은 중복을 없애려고 전체를 정렬 / 해시함", "두 쪽이 겹치지 않거나 중복이 있어도 되면 UNION ALL", None),
    ("function_on_join", lambda c: bool(re.search(r"\bON\b[^;]*?\b(?:lower|upper|trim|coalesce|substr|substring|to_char)\s*\([^)]*\)\s*=", c, re.I)),
     "조인 조건에 함수를 씌움 — 그 컬럼의 일반 인덱스를 쓰지 못하고 행 수 추정도 틀림",
     "저장할 때 값을 맞춰 두거나 같은 식의 표현식 인덱스를 만들 것", None),
    ("to_char_filter", lambda c: bool(re.search(r"\bto_char\s*\(\s*(?:" + _I + r"\s*\.\s*)?" + _I + r"\s*,\s*(?:\$\d+|'[^']*')\s*\)\s*(?:=|>|<|>=|<=|BETWEEN\b|IN\b|LIKE\b)", c, re.I)),
     "날짜를 to_char 로 바꿔서 비교 — 인덱스를 쓰지 못하고 행마다 문자열을 만듦",
     "날짜 범위로 비교: col >= '2027-01-01' AND col < '2027-02-01'", None),
    ("distinct_on_join", lambda c: bool(re.search(r"^\s*SELECT\s+DISTINCT\b(?!\s+ON\b)[^;]*\bJOIN\b", c, re.I) and not re.search(r"\bGROUP\s+BY\b", c, re.I)),
     "조인으로 늘어난 행을 DISTINCT 로 줄임", "한쪽은 있는지만 확인하는 용도라면 JOIN 대신 EXISTS. 그러면 늘어나지 않아 DISTINCT 도 필요 없음", None),
]


def suggest(sql: str) -> list:
    """[{check, message, suggestion, rewritten}] — rewritten 은 결과가 같은 경우만, 아니면 None."""
    code = sqlguard.code_only(sql)
    out = []
    for name, find, msg, how, fix in CHECKS:
        if not find(code):
            continue
        new = fix(sql) if fix else None
        out.append({"check": name, "message": msg, "suggestion": how, "rewritten": new if new and new != sql else None})
    return out


def _explain(ex, sql: str) -> dict:
    sql = workload.fix_typed_params(sql, ex.version()) if workload.has_params(sql) else sql
    return ex.run([{"sql": sql, "generic": workload.has_params(sql)}])[0][0]["Plan"]


def _columns_ok(dsn: str, sql: str, plan: dict, check: str) -> bool:
    """글자만으로는 알 수 없는 것을 카탈로그로 확인: 날짜 컬럼이 맞는지, 배열 컬럼이 맞는지."""
    rels = sorted({workload._full(analyzer.qual_rel(n)) for n in analyzer.walk(plan) if analyzer.qual_rel(n)})
    types = {}
    for t in workload.fetch_tables(dsn, rels).values():
        for c, info in (t.get("columns") or {}).items():
            types.setdefault(c, set()).add(info["type"])
    code = sqlguard.code_only(sql)
    found = [m for rx in (_DATE if check == "date_cast" else [_ANY]) for m in rx.finditer(code)]
    for m in found:
        name = workload._fold(re.findall(_I, m.group("col"))[-1])
        ok = (lambda t: t.startswith("timestamp")) if check == "date_cast" else (lambda t: t.endswith("[]"))
        if not types.get(name) or not all(ok(t) for t in types[name]):
            return False
    return bool(found)


def verify(dsn: str, ex, sql: str, items: list) -> list:
    """고친 SQL 을 EXPLAIN 해서 cost_before / cost_after 를 붙인다. 컬럼 타입이 안 맞으면 그 제안을 뺀다."""
    out, plan = [], None
    for x in items:
        x = dict(x, cost_before=None, cost_after=None)
        if x["rewritten"]:
            try:
                plan = plan or _explain(ex, sql)
                if not _columns_ok(dsn, sql, plan, x["check"]):
                    continue
                x["cost_before"], x["cost_after"] = verifier.top_cost(plan), verifier.top_cost(_explain(ex, x["rewritten"]))
            except (RuntimeError, ValueError):
                x["rewritten"] = None
        out.append(x)
    return out


def run(dsn: str, sql: str | None = None, db: str | None = None, top: int = 50, sort: str = "total", min_calls: int = 10,
        search_path: str | None = None) -> dict:
    info = workload.server_info(dsn)
    target = db or info["db"]
    tdsn = workload.db_dsn(dsn, target) if target != info["db"] else dsn
    rows = [{"queryid": None, "query": sqlguard.single_statement(sql), "calls": None, "total_ms": None, "mean_ms": None}] if sql \
        else workload.fetch_top(dsn, target, top, sort, min_calls)["rows"]
    ex, out = workload.Explainer(tdsn, search_path), []
    for rank, r in enumerate(rows, 1):
        try:
            items = verify(tdsn, ex, r["query"], suggest(r["query"]))
        except sqlguard.SqlGuardError:
            continue
        if items:
            out.append({"queryid": r["queryid"], "rank": rank, "query": r["query"], "calls": r["calls"], "total_ms": r["total_ms"],
                        "suggestions": items})
    return {"database": target, "server_version": info["version"], "summary": {"queries": len(rows), "with_suggestions": len(out)}, "queries": out}


def format_report(r: dict) -> str:
    L = [f"=== 쿼리 고치기 제안: {r['database']} (PostgreSQL {r['server_version']}) ===",
         f"  확인한 쿼리 {r['summary']['queries']}개 중 {r['summary']['with_suggestions']}개"]
    for q in r["queries"]:
        L += ["", f"#{q['rank']}" + (f" 총 {workload._dur(q['total_ms'])} / 호출 {q['calls']:,}회" if q["calls"] else ""),
              f"    {workload._one_line(q['query'], 200)}"]
        for s in q["suggestions"]:
            L += [f"    - {s['message']}", f"      → {s['suggestion']}"]
            if s["rewritten"]:
                a, b = s["cost_before"], s["cost_after"]
                L += [f"      고친 쿼리 (결과는 같음): {' '.join(s['rewritten'].split())}",
                      f"      cost {a:,.0f} → {b:,.0f}" + ("" if b < a * 0.95 else " — 지금 있는 인덱스로는 줄지 않음. 그 컬럼에 인덱스를 만들면 쓸 수 있게 됨")]
    if not r["queries"]:
        L.append("  고칠 만한 모양을 찾지 못함")
    L += ["", "※ 쿼리의 글자 모양으로 찾은 것이라 놓치거나 잘못 짚을 수 있음. 결과가 같은지 확인하고 바꿀 것"]
    return "\n".join(L)
