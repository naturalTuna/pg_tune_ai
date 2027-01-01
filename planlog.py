#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgtune
"""
planlog.py  —  auto_explain 로그 진단

  EXPLAIN 을 다시 하는 것이 아니라 "그때 실제로 쓰인 계획" 을 본다. 가끔만 느린 쿼리, 특정 값에서만 느린 쿼리에 쓴다.

  서버 설정: auto_explain.log_format = json 필수 (text 형식은 개수만 알려 준다)
             auto_explain.log_analyze = on 이면 실제 행 수 / 시간까지 진단
  --dsn 을 주면 로그의 쿼리를 workload 와 같은 방법(hypopg)으로 묶어서 검증한다. 로그의 쿼리를 실행하지는 않는다.

  로그에는 실제 값이 들어 있으므로, 출력할 때는 쿼리와 조건의 값을 ? 로 바꾼다.
"""

from __future__ import annotations
import csv
import gzip
import hashlib
import io
import json
import re
import sys

import analyzer
import sqlguard
import workload
import advanced

_DURATION = re.compile(r"duration: ([\d.]+) ms  plan:\s*")
_TIME = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d")
_PREPARE = re.compile(r"^\s*PREPARE\s+" + sqlguard._IDENT + r"\s*(?:\([^)]*\))?\s*AS\s+", re.I)


# ---------------------------------------------------------------------------
# 로그 읽기: 형식에 상관없이 (시각, DB, 메시지) 로
# ---------------------------------------------------------------------------
def _open(path: str):
    if path == "-":
        return sys.stdin
    raw = gzip.open(path, "rb") if path.endswith(".gz") else open(path, "rb")
    return io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="")


def _stderr_records(lines):
    """이어지는 줄은 탭으로 시작한다."""
    head, body = None, []
    for ln in lines:
        if ln.startswith("\t"):
            if head is not None:
                body.append(ln[1:])
            continue
        if head is not None:
            yield head[0], None, head[1] + "".join(body)
        m = _DURATION.search(ln)
        t = _TIME.search(ln) if m else None
        head, body = ((t.group(0) if t else None, ln[m.start():]), []) if m else (None, [])
    if head is not None:
        yield head[0], None, head[1] + "".join(body)


def _csv_records(lines):
    csv.field_size_limit(1 << 30)
    for row in csv.reader(lines):
        if len(row) > 13 and "duration:" in row[13]:
            yield row[0], row[2], row[13]


def _json_records(lines):
    for ln in lines:
        if "duration:" not in ln:
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        yield d.get("timestamp"), d.get("dbname"), d.get("message") or ""


def records(f):
    first = ""
    for first in f:
        if first.strip():
            break

    def lines():
        yield first
        yield from f
    if first.startswith('{"timestamp"'):
        return _json_records(lines())
    if re.match(r'\d{4}-\d\d-\d\d [^",]*,("|,)', first):
        return _csv_records(lines())
    return _stderr_records(lines())


def parse(message: str) -> tuple | None:
    """(ms, root) / root 가 None 이면 text 형식, False 면 깨진 JSON. 계획 로그가 아니면 None."""
    m = _DURATION.match(message)
    if not m:
        return None
    body = message[m.end():].strip()
    if not body.startswith("{"):
        return float(m.group(1)), None
    try:
        root = json.loads(body, strict=False)
        return float(m.group(1)), root if "Plan" in root else False
    except ValueError:
        return float(m.group(1)), False


# ---------------------------------------------------------------------------
# 묶기
# ---------------------------------------------------------------------------
def collect(paths: list, min_ms: float = 0, log_db: str | None = None) -> dict:
    groups, info = {}, {"plans": 0, "text_format": 0, "broken": 0, "system": 0, "from": None, "to": None}
    for path in paths:
        f = _open(path)
        try:
            for when, db, msg in records(f):
                if log_db and db is not None and db != log_db:
                    continue
                p = parse(msg)
                if not p or p[0] < min_ms:
                    continue
                ms, root = p
                if not root:
                    info["text_format" if root is None else "broken"] += 1
                    continue
                sql = _PREPARE.sub("", root.get("Query Text") or "", count=1)
                try:
                    kw, code = sqlguard.first_keyword(sql), sqlguard.code_only(sql)
                except sqlguard.SqlGuardError:
                    kw, code = "", ""
                if kw not in workload._TARGET or workload.is_system_query(code):
                    info["system"] += 1
                    continue
                info["plans"] += 1
                t = _TIME.search(when or "")
                when = t.group(0) if t else None
                if when:
                    info["from"] = min(info["from"] or when, when)
                    info["to"] = max(info["to"] or when, when)
                text = sqlguard.mask_literals(sql)
                g = groups.setdefault(text, {"query": text, "calls": 0, "total_ms": 0.0, "max_ms": -1.0, "rows": 0})
                g["calls"] += 1
                g["total_ms"] += ms
                plan = root["Plan"]
                top = (plan.get("Plans") or [plan])[0] if plan.get("Node Type") == "ModifyTable" else plan
                g["rows"] = None if g["rows"] is None or "Actual Rows" not in top else g["rows"] + top["Actual Rows"]
                if ms > g["max_ms"]:
                    g.update(max_ms=ms, root=root, sql=sql)
        finally:
            if f is not sys.stdin:
                f.close()
    info["groups"] = sorted(groups.values(), key=lambda g: (-g["total_ms"], g["query"]))
    return info


_QUOTED = re.compile(r"'(?:[^']|'')*'")


def _mask(v):
    """진단 근거에 남은 실제 값을 가린다."""
    if isinstance(v, str):
        return sqlguard.mask_literals(v) if re.search(r"[=<>~(]", v) else _QUOTED.sub("?", v)
    if isinstance(v, list):
        return [_mask(x) for x in v]
    if isinstance(v, dict):
        return {k: _mask(x) for k, x in v.items()}
    return v


def _clean(findings: list) -> list:
    return [dict(f, message=_QUOTED.sub("?", f["message"]), suggestion=_QUOTED.sub("?", f["suggestion"]),
                 evidence=_mask(f["evidence"])) for f in findings]


def run(paths: list, dsn: str | None = None, top: int = 20, min_ms: float = 0, log_db: str | None = None,
        search_path: str | None = None, write_cost_us: float = workload.WRITE_COST_US) -> dict:
    info = collect(paths, min_ms, log_db)
    picked = info["groups"][:top]
    queries = []
    for rank, g in enumerate(picked, 1):
        res = analyzer.analyze_plan(g["root"], dsn=dsn)
        g.update(queryid=hashlib.md5(g["query"].encode("utf-8")).hexdigest()[:16], rank=rank, res=res,
                 cands=[{"rel": c["relation"], "cols": c["columns"]} for c in res["index_candidates"]])
        queries.append({
            "query_id": g["queryid"], "rank": rank, "query": g["query"], "calls": g["calls"],
            "total_ms": round(g["total_ms"], 3), "mean_ms": round(g["total_ms"] / g["calls"], 3),
            "max_ms": round(g["max_ms"], 3), "analyzed": res["analyzed"], "tables": res["relations"],
            "findings": _clean(res["findings"]), "hotspots": res["hotspots"]})
    out = {
        "files": [p.replace("\\", "/").split("/")[-1] for p in paths], "period": {"from": info["from"], "to": info["to"]},
        "database": None, "server_version": None,
        "summary": {"plans": info["plans"], "queries": len(info["groups"]), "diagnosed": len(picked),
                    "total_ms": round(sum(g["total_ms"] for g in info["groups"]), 3),
                    "text_format_plans": info["text_format"], "broken_plans": info["broken"], "hypopg": False},
        "indexes": [], "statistics": [], "special_indexes": [], "skipped": [], "queries": queries}
    if dsn and picked:
        w = workload.run(dsn, top=top, search_path=search_path, write_cost_us=write_cost_us, source={
            "rows": [{"queryid": g["queryid"], "query": g["sql"], "calls": g["calls"], "total_ms": g["total_ms"],
                      "mean_ms": g["total_ms"] / g["calls"], "rows": g["rows"], "shared_blks_hit": 0,
                      "shared_blks_read": 0, "temp_blks_written": 0} for g in picked],
            "hidden": 0, "system": 0, "db_total_ms": 0, "stats_since": None})
        out.update(database=w["database"], server_version=w["server_version"], statistics=w["statistics"])
        out["summary"]["hypopg"] = w["summary"]["hypopg"]
        for x in w["indexes"]:
            for q in x["queries"]:
                q["query_id"] = q.pop("queryid")
        out["special_indexes"] = w["special_indexes"]
        for x in w["statistics"] + w["special_indexes"]:
            for q in x["queries"]:
                q["query_id"] = q.pop("queryid")
        out["indexes"] = w["indexes"]
        out["skipped"] = [{"query_id": s["queryid"], "rank": s["rank"], "reason": s["reason"],
                           "message": _QUOTED.sub("?", s["message"])} for s in w["skipped"]]
    else:
        for n, c in enumerate(workload.merge_static(workload.pool_candidates(picked)), 1):
            out["indexes"].append({
                "priority": n, "table": c["rel"], "columns": c["cols"], "include": [], "predicate": None,
                "ddl": c["ddl"] + ";", "ddl_concurrently": c["ddl"].replace("CREATE INDEX ON", "CREATE INDEX CONCURRENTLY ON", 1) + ";",
                "verified": False, "estimated_saved_ms": None, "estimated_saved_pct": None,
                "queries": [{"query_id": q["queryid"], "rank": q["rank"], "calls": q["calls"]}
                            for q in sorted({id(q): q for q in c["sources"]}.values(), key=lambda q: q["rank"])]})
    return out


def format_report(r: dict) -> str:
    s, p = r["summary"], r["period"]
    L = [f"=== auto_explain 로그 진단: {', '.join(r['files'])} ===",
         f"  계획 {s['plans']:,}건, 쿼리 {s['queries']}종, 합계 {workload._dur(s['total_ms'])}"
         + (f" / {p['from']} ~ {p['to']}" if p["from"] else "")]
    if s["text_format_plans"]:
        L.append(f"  ⚠ text 형식 계획 {s['text_format_plans']:,}건은 읽지 못함 — auto_explain.log_format = json 으로 바꿀 것")
    if s["broken_plans"]:
        L.append(f"  ⚠ 깨진 계획 {s['broken_plans']:,}건 (로그가 잘렸거나 다른 줄과 섞임)")
    if not s["plans"]:
        L += ["  읽을 계획이 없음. 서버 설정 예:",
              "    session_preload_libraries = 'auto_explain'", "    auto_explain.log_min_duration = '1s'",
              "    auto_explain.log_format = json"]
        return "\n".join(L)
    L += ["", "=== 추천 인덱스 (우선순위) ==="]
    if not r["indexes"]:
        L.append("  추천할 인덱스 없음")
    elif not r["indexes"][0]["verified"]:
        L.append("  ⚠ 효과를 검증하지 않은 후보 — "
                 + ("대상 DB 에 hypopg 필요" if r["database"] else "--dsn 을 주면 hypopg 로 검증"))
    for x in r["indexes"]:
        L.append(f"  {x['priority']}. {x['ddl']}")
        L.append(("      추정 절감 " + workload._dur(x["estimated_saved_ms"]) + f" ({x['estimated_saved_pct']}%), " if x["verified"]
                  else "      ") + "관련 쿼리 " + ", ".join(f"#{q['rank']}" for q in x["queries"]))
    for x in r["statistics"]:
        L.append(f"  - {x['ddl']}  {x['analyze']}\n      {x['message']}")
    L += advanced.format_lines(r["special_indexes"], [])
    L += ["", "=== 쿼리별 진단 (가장 느렸던 실행 기준) ==="]
    skip = {x["rank"]: x for x in r["skipped"]}
    for q in r["queries"]:
        L += [f"#{q['rank']} 총 {workload._dur(q['total_ms'])} / 기록 {q['calls']:,}회 / 평균 {workload._dur(q['mean_ms'])} / "
              f"최대 {workload._dur(q['max_ms'])}", f"    {workload._one_line(q['query'])}"]
        for f in q["findings"]:
            rel = f" @{f['relation']}" if f["relation"] else ""
            L.append(f"    {analyzer.SEV.get(f['severity'], '[  ]')} {f['rule']}{rel}: {f['message']}")
            if f["rule"] != "seq_scan_inefficient":
                L.append(f"         → {f['suggestion']}")
        if not q["findings"]:
            L.append("    규칙 기준 특이사항 없음")
        if q["hotspots"]:      # 병렬이면 워커 시간의 합이라 숫자는 전체 시간보다 커질 수 있어 이름만 표시
            h = q["hotspots"][0]
            L.append(f"    시간이 가장 많이 든 곳: {h['node_type']}{' ' + h['relation'] if h['relation'] else ''}")
        if q["rank"] in skip:
            L.append(f"    ※ 인덱스 검증 못 함: {skip[q['rank']]['message']}")
    L += ["", "=== 한계 ===",
          "  - auto_explain.log_min_duration 보다 빠른 실행은 로그에 없으므로 호출 수와 총시간은 실제보다 적음",
          "  - 쿼리마다 가장 느렸던 실행 하나의 계획과 값으로 진단"]
    if any(not q["analyzed"] for q in r["queries"]):
        L.append("  - auto_explain.log_analyze = off 로 남은 계획은 추정값만 있어 행 수 오차와 시간은 진단하지 못함")
    return "\n".join(L)
