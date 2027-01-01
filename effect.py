#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgtune
"""
effect.py  —  추천을 적용하기 전과 후의 실제 실행시간 비교

  1) 적용 직전  pgtune.py workload --format json --no-log > before.json
  2) 인덱스 등을 적용하고 평소처럼 운영
  3) 적용 후    pgtune.py effect --before before.json --dsn ...

  pg_stat_statements 는 누적값이라, 지금 값에서 before.json 의 값을 빼면 그 뒤에 실행된 것만 남는다.
  쿼리를 실행하지 않고, 추정 cost 가 아니라 실제로 걸린 시간을 비교한다.
"""

from __future__ import annotations
import json

import lang
import pgexec
import sqlguard
import workload

SAME = 0.20           # 20% 안쪽의 차이는 변화로 보지 않음 (같은 계획도 부하에 따라 이 정도는 흔들림)
VERDICT = {"slower": "느려짐", "faster": "빨라짐", "same": "비슷함", "no_data": "비교할 만큼 실행되지 않음"}


def load(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    if not isinstance(d, dict) or "queries" not in d or "indexes" not in d or "db_total_ms" not in d.get("summary", {}):
        raise ValueError(lang.t(f"{path}: workload --format json 으로 만든 파일이 아님", f"{path}: not a file created by workload --format json"))
    if d.get("schema_version") != workload.SCHEMA_VERSION:
        raise ValueError(lang.t(f"{path}: 형식 버전 {d.get('schema_version')} 은 지원하지 않음", f"{path}: unsupported format version {d.get('schema_version')}"))
    return d


def fetch_now(dsn: str, db: str, ids: list) -> tuple:
    """({queryid: 누적값}, 집계 시작)"""
    sch = pgexec.run_psql(dsn, "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
                               "WHERE e.extname = 'pg_stat_statements';").strip()
    if not sch:
        raise RuntimeError(lang.t("pg_stat_statements 가 접속한 DB 에 없음", "pg_stat_statements is not installed in the connected database"))
    view = f"{sqlguard.quote_ident(sch)}.pg_stat_statements"
    rows = json.loads(pgexec.run_psql(dsn, f"""
SELECT coalesce(json_agg(t), '[]') FROM (
  SELECT s.queryid::text AS queryid, sum(calls)::bigint AS calls, sum(total_exec_time)::float8 AS total_ms,
         sum(shared_blks_hit + shared_blks_read)::bigint AS blocks
  FROM {view} s JOIN pg_database d ON d.oid = s.dbid
  WHERE d.datname = :'pgtune_db' AND s.queryid::text IN (SELECT json_array_elements_text(:'pgtune_ids'::json))
  GROUP BY s.queryid) t;""", {"pgtune_db": db, "pgtune_ids": json.dumps(ids)}))
    try:
        since = pgexec.run_psql(dsn, f"SELECT stats_reset FROM {view}_info;").strip() or None
    except RuntimeError:
        since = None
    return {r["queryid"]: r for r in rows}, since


def delta(before: dict, now: dict | None, reset: bool) -> dict | None:
    """적용 뒤에 실행된 것만. 그 사이 초기화됐으면 지금 값이 곧 적용 뒤의 값."""
    if not now:
        return None
    if reset or now["calls"] < before["calls"] or now["total_ms"] < before["total_ms"] - 0.01:
        return {"calls": now["calls"], "ms": now["total_ms"], "blocks": now["blocks"]}
    return {"calls": now["calls"] - before["calls"], "ms": now["total_ms"] - before["total_ms"],
            "blocks": now["blocks"] - before["shared_blks_hit"] - before["shared_blks_read"]}


def pct(v: float) -> str:
    return f"{v:+.1f}%" if v < -95 else f"{v:+.0f}%"


def judge(a: float, b: float) -> str:
    if abs(a - b) < 0.01 or abs(a - b) <= SAME * a:
        return "same"
    return "faster" if b < a else "slower"


def only_cache(q: dict) -> bool:
    """시간은 달라졌는데 읽은 블록은 그대로 → 계획이 아니라 캐시나 부하 차이일 가능성이 큼."""
    return (q["verdict"] in ("faster", "slower") and not q["indexes_applied"]
            and abs(q["blocks_after"] - q["blocks_before"]) <= SAME * max(q["blocks_before"], 1))


def run(path: str, dsn: str, min_calls: int = 5) -> dict:
    before = load(path)
    info = workload.server_info(dsn)
    if info["num"] // 10000 != before["server_version_num"] // 10000:
        raise RuntimeError(lang.t(f"메이저 버전이 다름 ({before['server_version']} → {info['version']}) — queryid 가 바뀌어 비교할 수 없음. "
                           "업그레이드 비교는 snapshot / compare 사용", f"major version differs ({before['server_version']} -> {info['version']}) - queryid changed, cannot compare. Use snapshot / compare for upgrades"))
    db = before["database"]
    tdsn = workload.db_dsn(dsn, db) if db != info["db"] else dsn
    olds = before["queries"] + before["skipped"]
    now, since = fetch_now(dsn, db, [q["queryid"] for q in olds])
    reset = bool(before["stats_since"] and since and before["stats_since"] != since)

    tables = workload.fetch_tables(tdsn, sorted({x["table"] for x in before["indexes"]}))
    applied = []
    for x in before["indexes"]:
        ixs = (tables.get(x["table"]) or {}).get("indexes", [])
        applied.append({"priority": x["priority"], "ddl": x["ddl"], "index": workload.covered_by(
            x["columns"], ixs, x["include"], x["predicate"]), "helps": {q["queryid"] for q in x["queries"]}})
    done = set().union(*[x["helps"] for x in applied if x["index"]]) if applied else set()

    items = []
    for q in olds:
        d = delta(q, now.get(q["queryid"]), reset)
        item = {"queryid": q["queryid"], "rank": q["rank"], "query": q["query"], "calls_before": q["calls"],
                "mean_ms_before": q["mean_ms"], "calls_after": d["calls"] if d else 0, "mean_ms_after": None,
                "change_pct": None, "blocks_before": round((q["shared_blks_hit"] + q["shared_blks_read"]) / max(q["calls"], 1), 1),
                "blocks_after": None, "saved_ms": None, "verdict": "no_data",
                "indexes_applied": [x["priority"] for x in applied if x["index"] and q["queryid"] in x["helps"]]}
        if d and d["calls"] >= min_calls:
            m = d["ms"] / d["calls"]
            item.update(mean_ms_after=round(m, 3), blocks_after=round(d["blocks"] / d["calls"], 1),
                        change_pct=round((m / q["mean_ms"] - 1) * 100, 1) if q["mean_ms"] > 0 else None,
                        saved_ms=round((q["mean_ms"] - m) * d["calls"], 1), verdict=judge(q["mean_ms"], m))
        items.append(item)
    order = list(VERDICT)
    items.sort(key=lambda i: (order.index(i["verdict"]), -abs(i["saved_ms"] or 0), i["rank"]))
    target = [i for i in items if i["queryid"] in done and i["saved_ms"] is not None]
    return {
        "database": db, "server_version": info["version"], "before_at": before["generated_at"], "stats_since": since,
        "stats_reset_between": reset, "options": {"min_calls": min_calls},
        "summary": {**{v: sum(i["verdict"] == v for i in items) for v in VERDICT},
                    "indexes_applied": sum(1 for x in applied if x["index"]), "indexes_recommended": len(applied),
                    "saved_ms": round(sum(i["saved_ms"] or 0 for i in items), 1),
                    "saved_ms_by_indexes": round(sum(i["saved_ms"] for i in target), 1)},
        "indexes": [{k: x[k] for k in ("priority", "ddl", "index")} for x in applied], "queries": items}


def format_report(r: dict) -> str:
    s, ms = r["summary"], workload._dur

    def signed(v):
        return f"{ms(v)} 절약" if v >= 0 else f"{ms(-v)} 더 걸림"
    L = [f"=== 적용 전후 실제 시간 비교: {r['database']} (PostgreSQL {r['server_version']}) ===",
         f"  기준: {workload.local_time(r['before_at'])} 에 만든 workload 결과, 그 뒤 {r['options']['min_calls']}회 이상 실행된 쿼리만 판정",
         "  " + ", ".join(f"{VERDICT[k]} {s[k]}개" for k in VERDICT if s[k]),
         f"  적용 뒤 지금까지 합계 {signed(s['saved_ms'])}"
         + (f" (추천 인덱스와 관련된 쿼리만 {signed(s['saved_ms_by_indexes'])})" if s["indexes_applied"] else "")]
    if r["stats_reset_between"]:
        L.append("  ※ 그 사이 pg_stat_statements 가 초기화됨 — 초기화 뒤의 실행만 비교")
    L += ["", f"=== 추천 인덱스 적용 여부 ({s['indexes_applied']}/{s['indexes_recommended']}) ==="]
    L += [f"  {x['priority']}. " + (f"적용됨 {x['index']}" if x["index"] else "없음") + f" — {x['ddl']}" for x in r["indexes"]] \
        or ["  추천 인덱스가 없었음"]
    for v in VERDICT:
        qs = [q for q in r["queries"] if q["verdict"] == v]
        if not qs:
            continue
        L += ["", f"=== {VERDICT[v]} ({len(qs)}개) ==="]
        for q in qs:
            by = f"  [인덱스 {', '.join(map(str, q['indexes_applied']))}번]" if q["indexes_applied"] else ""
            if v == "no_data":
                L.append(f"#{q['rank']} 적용 뒤 {q['calls_after']:,}회{by}  {workload._one_line(q['query'], 90)}")
                continue
            L += [f"#{q['rank']} 평균 {ms(q['mean_ms_before'])} → {ms(q['mean_ms_after'])}"
                  + (f" ({pct(q['change_pct'])})" if q["change_pct"] is not None else "")
                  + f", 호출 {q['calls_after']:,}회, 읽은 블록 {q['blocks_before']:,.0f} → {q['blocks_after']:,.0f}{by}",
                  f"    {workload._one_line(q['query'])}"]
            if only_cache(q):
                L.append("    ※ 읽은 블록이 그대로라 계획이 아니라 캐시나 부하 차이일 수 있음")
    L += ["", "=== 한계 ===",
          "  - 시간은 그때의 부하와 캐시 상태에도 영향을 받음. 읽은 블록 수가 같이 줄었으면 계획이 좋아진 것",
          "  - before 파일을 만든 뒤 적용할 때까지의 실행도 '적용 뒤' 에 섞임 → 적용 직전에 만들 것",
          "  - 데이터가 늘었거나 조회하는 값이 달라졌으면 그 영향이 함께 들어 있음"]
    return "\n".join(L)
