#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgtune
"""
nodes.py  —  HA 전체 노드의 인덱스 사용 횟수를 합친다

  idx_scan 은 노드마다 따로 센다. 스탠바이에서만 쓰는 조회용 인덱스는 프라이머리에서 0 으로 보이므로,
  --node 로 나머지 노드를 알려 주면 합쳐서 판단한다. 모든 노드에서 SELECT 만 한다.

  - 물리 복제 노드만 (system_identifier 가 같아야 함). 인덱스는 OID 로 맞춘다
  - 같은 노드를 두 번 적으면(VIP 등) 한 번만 센다
  - 접속해 본 노드 수가 복제 연결 수보다 적으면 complete = False → 삭제 판단을 미룬다
"""

from __future__ import annotations
import json
import re

import lang
import pgexec
import sqlguard

_URI = re.compile(r"postgres(ql)?://", re.I)

NODE_Q = """
SELECT json_build_object(
  'node', coalesce(nullif(:'HOST', ''), 'local') || ':' || :'PORT',
  'sysid', (SELECT system_identifier::text FROM pg_control_system()),
  'started', pg_postmaster_start_time()::text,
  'standby', pg_is_in_recovery(),
  'stats_since', (SELECT stats_reset::text FROM pg_stat_database WHERE datname = current_database()),
  'db', (SELECT oid::text FROM pg_database WHERE datname = current_database()),
  -- 논리 복제와 백업 도구의 연결은 노드가 아님
  'replicas', (SELECT count(*) FROM pg_stat_replication r LEFT JOIN pg_replication_slots s ON s.active_pid = r.pid
               WHERE s.slot_type IS DISTINCT FROM 'logical'
                 AND coalesce(r.application_name, '') !~ '^(pg_basebackup|pg_receivewal|pg_rewind|barman)'),
  'scans', (SELECT coalesce(json_object_agg(indexrelid::text, idx_scan), '{}') FROM pg_stat_user_indexes));
"""


def node_dsn(main: str, node: str) -> str:
    """--node 값. 'host=10.0.0.2' 처럼 다른 부분만 적으면 나머지는 --dsn 을 따른다."""
    if _URI.match(node) or _URI.match(main) or "=" not in node:
        return node
    return f"{main} {node}"            # 같은 키는 뒤에 쓴 값이 적용됨


def _read(dsn: str) -> dict:
    return json.loads(pgexec.run_psql(dsn, NODE_Q))


def collect(dsn: str, others: list | None = None) -> dict:
    """{nodes: [{node, standby, stats_since}], scans: {index oid: 합계}, by_node: {oid: {node: n}}, missing, complete}

    complete: 이 클러스터의 모든 노드를 봤다고 할 수 있는지. 스탠바이가 없는 단일 서버도 True."""
    seen = []
    for i, d in enumerate([dsn] + [node_dsn(dsn, o) for o in others or []]):
        try:
            n = _read(d)
        except RuntimeError as e:
            if i == 0:
                raise
            raise RuntimeError(lang.t(f"--node {sqlguard.mask_dsn(others[i - 1])} 접속 실패: {e}", f"--node {sqlguard.mask_dsn(others[i - 1])} connection failed: {e}"))
        if seen and (n["sysid"], n["db"]) != (seen[0]["sysid"], seen[0]["db"]):
            raise RuntimeError(lang.t(f"--node {n['node']} 은 같은 클러스터의 같은 DB 가 아님 "
                               "(물리 복제 노드만 합칠 수 있음. 논리 복제 대상은 인덱스가 따로 관리됨)", f"--node {n['node']} is not the same database of the same cluster (only physical replication nodes can be combined)"))
        if all(n["started"] != s["started"] for s in seen):
            seen.append(n)
    by_node, scans = {}, {}
    names = {}
    for n in seen:                     # 같은 이름이 겹치면 구분
        names[n["node"]] = names.get(n["node"], 0) + 1
        label = n["node"] + (f"#{names[n['node']]}" if names[n["node"]] > 1 else "")
        n["node"] = label
        for oid, c in n["scans"].items():
            by_node.setdefault(oid, {})[label] = c or 0
            scans[oid] = scans.get(oid, 0) + (c or 0)
    links = sum(n["replicas"] for n in seen)
    primary = any(not n["standby"] for n in seen)
    missing = max(links + 1 - len(seen), 0) if primary else max(links + 1 - len(seen), 0) + 1
    return {"nodes": [{k: n[k] for k in ("node", "standby", "stats_since")} for n in seen],
            "scans": scans, "by_node": by_node, "ha": links > 0 or len(seen) > 1 or not primary,
            "missing": missing, "complete": missing == 0}


def merge(indexes: list, info: dict) -> None:
    """index_check.fetch_indexes 결과의 idx_scan 을 모든 노드의 합계로 바꾼다."""
    for ix in indexes:
        oid = str(ix["index_oid"])
        ix["idx_scan"] = info["scans"].get(oid, ix["idx_scan"] or 0)
        ix["idx_scan_by_node"] = info["by_node"].get(oid, {})


def note(info: dict) -> str:
    """사용 횟수를 어디까지 믿을 수 있는지 한 줄."""
    if not info["ha"]:
        return ""
    n = len(info["nodes"])
    if info["complete"]:
        return f"HA 노드 {n}개의 사용 횟수를 합친 값"
    return (f"⚠ HA 구성인데 노드 {n}개만 확인함 (확인 못 한 노드 {info['missing']}개 이상) — "
            "스탠바이에서 쓰는 인덱스일 수 있으니 --node 로 모두 지정하기 전에는 지우지 말 것")
