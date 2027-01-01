#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgtune
"""
trend.py  —  기간별 비교

  capture  지금의 누적 통계를 파일로 저장한다 (cron 으로 하루 한 번 등). 쿼리를 실행하지 않는다
  trend    세 시점의 파일로 [이전 구간] 과 [최근 구간] 을 비교한다
           → 느려진 쿼리, 새로 생긴 쿼리, 호출이 늘어난 쿼리, 테이블 증가량

  누적값끼리 빼서 구간의 값을 구한다. 그 사이 통계가 초기화되면 초기화 뒤의 값만 쓰고 그렇다고 알린다.
"""

from __future__ import annotations
import glob
import json
import os
from datetime import datetime, timezone

import lang
import effect
import pgexec
import sqlguard
import workload

KIND, SCHEMA_VERSION = "pgtune_capture", 1
MAX_QUERIES = 2000
SLOWER, MORE_CALLS = 1.5, 3.0        # 평균 시간 / 시간당 호출이 이 배수를 넘으면 보고
MIN_MS = 1000.0                      # 구간 합계가 1초도 안 되는 쿼리는 무시
MIN_CALLS = 5


def capture(dsn: str, db: str | None = None) -> dict:
    info = workload.server_info(dsn)
    target = db or info["db"]
    tdsn = workload.db_dsn(dsn, target) if target != info["db"] else dsn
    sch = pgexec.run_psql(dsn, "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
                               "WHERE e.extname = 'pg_stat_statements';").strip()
    if not sch:
        raise RuntimeError(lang.t("pg_stat_statements 가 접속한 DB 에 없음", "pg_stat_statements is not installed in the connected database"))
    view = f"{sqlguard.quote_ident(sch)}.pg_stat_statements"
    queries = json.loads(pgexec.run_psql(dsn, f"""
SELECT coalesce(json_agg(t), '[]') FROM (
  SELECT queryid::text AS queryid, min(query) AS query, sum(calls)::bigint AS calls, sum(total_exec_time)::float8 AS ms, sum(rows)::bigint AS rows,
         sum(shared_blks_hit + shared_blks_read)::bigint AS blocks, sum(temp_blks_written)::bigint AS temp
  FROM {view} s JOIN pg_database d ON d.oid = s.dbid WHERE d.datname = :'pgtune_db' AND queryid IS NOT NULL
  GROUP BY queryid ORDER BY 4 DESC LIMIT {MAX_QUERIES}) t;""", {"pgtune_db": target}))
    try:
        since = pgexec.run_psql(dsn, f"SELECT stats_reset FROM {view}_info;").strip() or None
    except RuntimeError:
        since = None
    tables = json.loads(pgexec.run_psql(tdsn, """
SELECT coalesce(json_object_agg(format('%I.%I', n.nspname, c.relname), json_build_object(
  'bytes', (SELECT sum(x.relpages)::bigint * 8192 FROM pg_class x WHERE x.oid = c.oid OR x.oid = c.reltoastrelid
            OR x.oid IN (SELECT indexrelid FROM pg_index WHERE indrelid = c.oid)),
  'rows', greatest(c.reltuples, 0)::bigint)), '{}')
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_';"""))
    return {"kind": KIND, "schema_version": SCHEMA_VERSION, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "database": target, "server_version": info["version"], "server_version_num": info["num"],
            "stats_since": since, "queries": [q for q in queries if not _ours(q["query"])], "tables": tables}


def _ours(sql: str) -> bool:
    try:
        return workload.is_system_query(sqlguard.code_only(sql))
    except sqlguard.SqlGuardError:
        return False


def save(data: dict, directory: str) -> str:
    os.makedirs(directory, mode=0o700, exist_ok=True)
    stamp = datetime.fromisoformat(data["at"]).strftime("%Y%m%dT%H%M%SZ")
    path = os.path.join(directory, f"capture_{data['database'].replace(os.sep, '_')}_{stamp}.json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    return path


def load(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    if not isinstance(d, dict) or d.get("kind") != KIND:
        raise ValueError(lang.t(f"{path}: pgtune capture 파일이 아님", f"{path}: not a pgtune capture file"))
    if d.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(lang.t(f"{path}: 형식 버전 {d.get('schema_version')} 은 지원하지 않음", f"{path}: unsupported format version {d.get('schema_version')}"))
    return d


def pick(directory: str, db: str | None = None) -> list:
    """디렉토리에서 최근 세 개. DB 가 섞여 있으면 --db 필요."""
    docs = []
    for p in sorted(glob.glob(os.path.join(directory, "capture_*.json"))):
        d = load(p)
        if not db or d["database"] == db:
            docs.append(d)
    names = sorted({d["database"] for d in docs})
    if len(names) > 1:
        raise ValueError(lang.t(f"여러 DB 의 파일이 섞여 있음 ({', '.join(names)}) — --db 로 지정", f"files of several databases found ({', '.join(names)}) - choose one with --db"))
    if len(docs) < 3:
        raise ValueError(lang.t(f"비교하려면 capture 파일이 3개 이상 필요함 (지금 {len(docs)}개)", f"at least 3 capture files are needed (found {len(docs)})"))
    return sorted(docs, key=lambda d: d["at"])[-3:]


def _hours(a: dict, b: dict) -> float:
    return max((datetime.fromisoformat(b["at"]) - datetime.fromisoformat(a["at"])).total_seconds() / 3600, 1e-6)


def interval(a: dict, b: dict) -> tuple:
    """({queryid: {calls, ms, rows, blocks, query}}, 초기화 여부)"""
    reset = bool(a["stats_since"] and b["stats_since"] and a["stats_since"] != b["stats_since"])
    old, out = {q["queryid"]: q for q in a["queries"]}, {}
    for q in b["queries"]:
        o = old.get(q["queryid"])
        if o and not reset and q["calls"] >= o["calls"] and q["ms"] >= o["ms"] - 0.01:
            d = {k: q[k] - o[k] for k in ("calls", "ms", "rows", "blocks")}
        else:
            d = {k: q[k] for k in ("calls", "ms", "rows", "blocks")}
            reset = reset or bool(o)
        if d["calls"] > 0:
            out[q["queryid"]] = dict(d, query=q["query"])
    return out, reset


def compare(c1: dict, c2: dict, c3: dict) -> dict:
    if len({c["server_version_num"] // 10000 for c in (c1, c2, c3)}) > 1:
        raise ValueError(lang.t("그 사이 메이저 버전이 바뀜 — queryid 가 달라져 비교할 수 없음", "major version changed in between - queryid differs, cannot compare"))
    (p, r1), (n, r2) = interval(c1, c2), interval(c2, c3)
    hp, hn = _hours(c1, c2), _hours(c2, c3)
    known = {q["queryid"] for c in (c1, c2) for q in c["queries"]}
    items = []
    for i, b in n.items():
        if b["ms"] < MIN_MS:
            continue
        a = p.get(i)
        m2 = b["ms"] / b["calls"]
        x = {"queryid": i, "query": b["query"], "kinds": [], "calls_before": a["calls"] if a else 0, "calls_after": b["calls"],
             "mean_ms_before": round(a["ms"] / a["calls"], 3) if a else None, "mean_ms_after": round(m2, 3),
             "blocks_before": round(a["blocks"] / a["calls"], 1) if a else None, "blocks_after": round(b["blocks"] / b["calls"], 1),
             "total_ms_after": round(b["ms"], 1), "extra_ms": None}
        if i not in known:
            x["kinds"].append("new")
            x["extra_ms"] = round(b["ms"], 1)
        elif a:
            m1 = a["ms"] / a["calls"]
            if min(a["calls"], b["calls"]) >= MIN_CALLS and m2 > m1 * SLOWER:
                x["kinds"].append("slower")
            if b["calls"] / hn > a["calls"] / hp * MORE_CALLS:
                x["kinds"].append("more_calls")
            x["extra_ms"] = round(b["ms"] - a["ms"] * hn / hp, 1)       # 이전 구간과 같은 속도였다면 걸렸을 시간과의 차이
        if x["kinds"]:
            items.append(x)
    items.sort(key=lambda x: -x["extra_ms"])

    days = _hours(c1, c3) / 24
    growth = []
    for t, v in c3["tables"].items():
        o = c1["tables"].get(t)
        d = (v["bytes"] or 0) - ((o["bytes"] or 0) if o else 0)
        if d >= 1 << 20:
            growth.append({"table": t, "bytes": v["bytes"], "grown_bytes": d, "bytes_per_day": round(d / days) if days >= 0.5 else None, "new": o is None})
    growth.sort(key=lambda g: -g["grown_bytes"])
    return {"database": c3["database"], "server_version": c3["server_version"],
            "before": {"from": c1["at"], "to": c2["at"], "total_ms": round(sum(q["ms"] for q in p.values()), 1)},
            "after": {"from": c2["at"], "to": c3["at"], "total_ms": round(sum(q["ms"] for q in n.values()), 1)},
            "stats_reset_between": r1 or r2, "queries": items[:50], "growth": growth[:20],
            "total_bytes": sum(v["bytes"] or 0 for v in c3["tables"].values()),
            "bytes_per_day": None if days < 0.5 else round((sum(v["bytes"] or 0 for v in c3["tables"].values()) - sum(v["bytes"] or 0 for v in c1["tables"].values())) / days)}


KINDS = {"slower": "느려짐", "new": "새 쿼리", "more_calls": "호출 급증"}


def _rate(ms: float, a: str, b: str) -> float:
    return ms / max((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 3600, 1e-6)


def format_report(r: dict) -> str:
    a, b, lt = r["before"], r["after"], workload.local_time
    L = [f"=== 기간 비교: {r['database']} (PostgreSQL {r['server_version']}) ===",
         f"  이전 {lt(a['from'])} ~ {lt(a['to'])}: 시간당 실행시간 {workload._dur(_rate(a['total_ms'], a['from'], a['to']))}",
         f"  최근 {lt(b['from'])} ~ {lt(b['to'])}: 시간당 실행시간 {workload._dur(_rate(b['total_ms'], b['from'], b['to']))}"]
    if r["stats_reset_between"]:
        L.append("  ※ 그 사이 통계가 초기화되거나 밀려난 쿼리가 있음 — 그 쿼리는 초기화 뒤의 값만 비교")
    L += ["", "=== 달라진 쿼리 (늘어난 시간 순) ==="]
    for q in r["queries"]:
        L.append(f"- [{', '.join(KINDS[k] for k in q['kinds'])}] {'+' if q['extra_ms'] >= 0 else '-'}{workload._dur(abs(q['extra_ms']))}  [queryid {q['queryid']}]")
        L.append(f"    {workload._one_line(q['query'])}")
        if q["mean_ms_before"] is not None:
            L.append(f"    평균 {workload._dur(q['mean_ms_before'])} → {workload._dur(q['mean_ms_after'])}, 호출 {q['calls_before']:,} → {q['calls_after']:,}회, "
                     f"읽은 블록 {q['blocks_before']:,.0f} → {q['blocks_after']:,.0f}")
            if "slower" in q["kinds"]:
                same = abs(q["blocks_after"] - q["blocks_before"]) <= effect.SAME * max(q["blocks_before"], 1)
                L.append("    → " + ("읽은 블록은 그대로라 계획은 안 바뀐 듯. 잠금 대기, 디스크, 부하 확인" if same else
                                     "읽는 양이 늘었음. 계획이 바뀌었거나 데이터가 늘었는지 workload / tune 으로 확인"))
        else:
            L.append(f"    평균 {workload._dur(q['mean_ms_after'])}, 호출 {q['calls_after']:,}회")
    if not r["queries"]:
        L.append("  눈에 띄게 달라진 쿼리 없음")
    if r["growth"]:
        day = r["bytes_per_day"]
        L += ["", "=== 커진 테이블 (인덱스 포함" + (f", DB 전체 하루 약 {'-' if day < 0 else '+'}{workload._size(abs(day))}" if day is not None else "") + ") ==="]
        L += [f"  - {g['table']} {workload._size(g['bytes'])} (+{workload._size(g['grown_bytes'])}" + (f", 하루 약 {workload._size(g['bytes_per_day'])}" if g['bytes_per_day'] is not None else "") + ")"
              + (" 새 테이블" if g["new"] else "") for g in r["growth"]]
        L.append("  ※ 크기는 마지막 VACUUM / ANALYZE 때 기록된 값이라 조금 늦을 수 있음")
    return "\n".join(L)
