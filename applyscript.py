#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgtune
"""
applyscript.py  —  workload 결과를 적용용 / 되돌리기용 SQL 파일로

  파일만 만들고 DB 에 접속하지 않는다. 검토한 사람이 psql 로 직접 실행한다.
  인덱스 이름을 미리 정해 두므로 되돌리기 스크립트가 정확히 그 인덱스만 지운다.
"""

from __future__ import annotations
import hashlib
import os
import re

import lang
import effect
import sqlguard
import workload


def index_name(x: dict) -> str:
    """테이블_컬럼_idx. 같은 키에 조건이나 INCLUDE 만 다른 인덱스와 겹치지 않게, 그런 것에는 짧은 해시를 붙인다."""
    table = sqlguard.unquote_ident(re.findall(sqlguard._IDENT, x["table"])[-1])
    cols = "_".join(re.sub(r"\W+", "_", c).strip("_") for c in x["columns"])
    tail = "_" + hashlib.md5(x["ddl"].encode("utf-8")).hexdigest()[:6] if x["include"] or x["predicate"] or "(" in cols else ""
    base = f"{table}_{cols}"
    while len((base + tail + "_ptidx").encode("utf-8")) > 63:
        base = base[:-1]
    return base + tail + "_ptidx"


def build(r: dict, pick: list | None = None, with_cleanup: bool = False) -> tuple:
    """(적용 SQL, 되돌리기 SQL)"""
    known = {x["priority"] for x in r["indexes"]}
    if pick and set(pick) - known:
        raise ValueError(lang.t(f"없는 추천 번호: {', '.join(map(str, sorted(set(pick) - known)))}", f"no such recommendation: {', '.join(map(str, sorted(set(pick) - known)))}"))
    chosen = [x for x in r["indexes"] if not pick or x["priority"] in pick]
    head = [f"-- pgtune workload {r['generated_at']} / {r['database']} (PostgreSQL {r['server_version']})"]
    up = head + ["-- 적용 스크립트. 내용을 검토한 뒤 실행:  psql -d " + r["database"] + " -f <이 파일>",
                 "-- CREATE INDEX CONCURRENTLY 는 트랜잭션 안에서 실행할 수 없음 (psql -1 사용 금지)", "",
                 "\\set ON_ERROR_STOP on", "\\timing on", "SET statement_timeout = 0;",
                 "-- CONCURRENTLY 는 먼저 시작한 트랜잭션이 끝나기를 기다린다. 다른 쿼리를 막지 않으므로 시간제한을 두지 않는다",
                 "-- (시간제한으로 끊기면 INVALID 인덱스가 남음). 오래 안 끝나면 pgtune.py health 로 긴 트랜잭션을 확인",
                 "SET lock_timeout = 0;", ""]
    down = head + ["-- 되돌리기 스크립트", "", "\\set ON_ERROR_STOP on", "SET statement_timeout = 0;", "SET lock_timeout = 0;", ""]
    names = []
    for x in chosen:
        name = sqlguard.quote_ident(index_name(x))
        sch = re.findall(sqlguard._IDENT, x["table"])[0]
        conc = bool(x["ddl_concurrently"])
        saved = f"추정 절감 {workload._dur(x['estimated_saved_ms'])} ({x['estimated_saved_pct']}%)" if x["verified"] else "효과 미검증"
        if x["verified"] and x["estimated_saved_pct"] < 1:
            saved += " — 효과가 작아 꼭 만들 필요는 없음"
        up.append(f"-- {x['priority']}. {saved}, 관련 쿼리 {', '.join('#' + str(q['rank']) for q in x['queries'])}"
                  + (f", 예상 크기 {workload._size(x['estimated_size_bytes'])}" if x.get("estimated_size_bytes") else ""))
        if not conc:
            up.append("--    파티션 부모 테이블이라 CONCURRENTLY 를 쓸 수 없음. 만드는 동안 쓰기가 막히므로 점검 시간에 실행")
            up.append("SET lock_timeout = '5s';")
        up += [re.sub(r"^CREATE INDEX (CONCURRENTLY )?ON", lambda m: f"CREATE INDEX {m.group(1) or ''}{name} ON",
                      x["ddl_concurrently"] or x["ddl"])] + ([] if conc else ["SET lock_timeout = 0;"]) + [""]
        down.append(f"DROP INDEX {'CONCURRENTLY ' if conc else ''}IF EXISTS {sch}.{name};")
        names.append(f"{sch}.{name}")
    for s in r.get("statistics") or []:
        up += [f"-- 확장 통계: {s['message']}", s["ddl"], s["analyze"], ""]
        down.append(f"DROP STATISTICS IF EXISTS {s['ddl'].split()[2]};")
    if names:
        arr = ", ".join("'" + n.replace("'", "''") + "'" for n in names)
        up += ["-- 확인: 전부 t 여야 함. f 면 만들다 실패한 것이므로 되돌리기 스크립트로 지우고 다시 실행",
               f"SELECT c.oid::regclass AS index, i.indisvalid AS valid, pg_size_pretty(pg_relation_size(c.oid)) AS size FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid",
               f"WHERE c.oid = ANY (ARRAY[{arr}]::regclass[]);", ""]
    if with_cleanup and r["cleanup"]["items"]:
        up += ["-- ------------------------------------------------------------------", "-- 아래는 기존 인덱스 삭제. 새 인덱스가 쓰이는 것을 며칠 확인한 뒤 주석을 풀고 실행"]
        if r["cleanup"].get("nodes_missing"):
            up.append("-- ⚠ 사용 횟수를 확인하지 못한 HA 노드가 있음. 확인하기 전에는 실행 금지")
        for c in r["cleanup"]["items"]:
            up.append(f"-- {c['ddl']}   -- {', '.join(workload.CLEANUP_LABEL[k] for k in c['reasons'])}, 사용 {c['idx_scan']:,}회")
            down.append(f"-- {c['index']} 를 지웠다면: {c['definition']};")
        up.append("")
    if not names and not r.get("statistics"):
        raise ValueError(lang.t("적용할 추천이 없음", "no recommendation to apply"))
    return "\n".join(up), "\n".join(down) + "\n"


def write(path: str, out: str, pick: list | None, with_cleanup: bool, force: bool) -> tuple:
    up, down = build(effect.load(path), pick, with_cleanup)
    stem = out[:-4] if out.lower().endswith(".sql") else out
    files = (stem + ".sql", stem + "_rollback.sql")
    if not force and any(os.path.exists(f) for f in files):
        raise RuntimeError(lang.t(f"{' 또는 '.join(files)} 가 이미 있음 — 다른 이름을 쓰거나 --force", f"{' or '.join(files)} already exists - use another name or --force"))
    for f, text in zip(files, (up, down)):
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as h:
            h.write(text)
    return files
