#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgtune
"""
rules.py  —  규칙 파일 (JSON)

  프로그램을 다시 설치하지 않고 판단 기준을 바꾸거나 규칙을 더한다. 폐쇄망에는 이 파일만 반입하면 된다.
    pgtune.py rules --dump > rules.json        지금 쓰는 값 전부를 파일로
    pgtune.py --rules rules.json workload ...  또는 환경변수 PGTUNE_RULES

  {
    "format": 1,
    "version": "2027.01",
    "thresholds": {"health.cache_hit": 0.95},         기본값과 다른 것만 적어도 됨
    "disabled": ["low_cache_hit"],                    끌 규칙 (진단 규칙 / health 점검 이름)
    "plan_rules": [                                   실행계획의 노드를 보는 규칙 추가
      {"id": "big_cte", "severity": "medium", "pg_min": 13, "pg_max": 19,
       "when": [{"field": "Node Type", "op": "==", "value": "CTE Scan"},
                {"field": "Plan Rows", "op": ">", "value": 100000}],
       "message": "CTE 결과 {Plan Rows}행을 다시 읽음", "suggestion": "NOT MATERIALIZED 검토"}]
  }
  파일의 내용은 비교에만 쓰고 SQL 로 실행하지 않는다.
"""

from __future__ import annotations
import hashlib
import importlib
import json
import re
import lang

FORMAT = 1
SEVERITIES = ("high", "medium", "low", "info")

# 이름: (모듈, 사전 이름 또는 None, 키, 설명)
THRESHOLDS = {
    "plan.bad_estimate_ratio": ("analyzer", "T", "bad_estimate_ratio", "추정과 실제 행 수가 이 배수 이상 다르면 보고"),
    "plan.bad_estimate_rows": ("analyzer", "T", "bad_estimate_rows", "둘 중 큰 쪽이 이 행 수 미만이면 무시"),
    "plan.seq_scan_rows": ("analyzer", "T", "seq_scan_rows", "이만큼 읽은 전체 스캔부터 보고"),
    "plan.index_filter_rows": ("analyzer", "T", "index_filter_rows", "인덱스로 찾은 뒤 버린 행이 이만큼이면 보고"),
    "plan.nested_loop_loops": ("analyzer", "T", "nested_loop_loops", "Nested Loop 안쪽을 이만큼 반복하면 보고"),
    "plan.sort_rows": ("analyzer", "T", "sort_rows", "LIMIT 을 위해 이만큼 정렬하면 보고"),
    "plan.heap_fetches": ("analyzer", "T", "heap_fetches", "Index Only Scan 의 heap fetch 기준"),
    "plan.subplan_loops": ("analyzer", "T", "subplan_loops", "상관 서브쿼리 반복 기준"),
    "plan.cache_read_blocks": ("analyzer", "T", "cache_read_blocks", "디스크에서 이만큼 읽었을 때만 적중률을 봄"),
    "workload.min_gain": ("workload", None, "MIN_GAIN", "인덱스가 이 비율 이상 cost 를 줄여야 추천"),
    "workload.write_cost_us": ("workload", None, "WRITE_COST_US", "인덱스 1개가 쓰기 1행에 더하는 시간 가정 (--write-cost-us 가 우선)"),
    "workload.partial_max_sel": ("workload", None, "PARTIAL_MAX_SEL", "맞는 행이 이 비율 이하일 때만 partial 인덱스"),
    "workload.max_include_cols": ("workload", None, "MAX_INCLUDE_COLS", "INCLUDE 에 넣는 최대 컬럼 수"),
    "workload.max_include_width": ("workload", None, "MAX_INCLUDE_WIDTH", "INCLUDE 컬럼의 최대 폭 합계 (바이트)"),
    "workload.brin_min_bytes": ("advanced", None, "BRIN_MIN_BYTES", "이 크기 이상 테이블만 BRIN 대안을 봄"),
    "workload.special_max_sel": ("advanced", None, "SPECIAL_MAX_SEL", "맞는 행이 이 비율 이하일 때만 GIN / GiST 추천"),
    "workload.partition_min_bytes": ("advanced", None, "PARTITION_MIN_BYTES", "이 크기 이상 테이블만 파티셔닝 검토"),
    "workload.partition_target_bytes": ("advanced", None, "PARTITION_TARGET_BYTES", "파티션 하나의 목표 크기"),
    "workload.stats_min_ratio": ("extstats", None, "MIN_RATIO", "추정이 이 배수 이상 틀릴 때만 CREATE STATISTICS 검토"),
    "compare.worse": ("upgrade", None, "WORSE", "계획이 바뀌고 cost 가 이 배수를 넘으면 나빠짐"),
    "compare.cost_up": ("upgrade", None, "COST_ONLY", "계획은 같은데 cost 가 이 배수 이상이면 보고"),
    "effect.same": ("effect", None, "SAME", "이 비율 이내의 시간 차이는 같은 것으로 봄"),
}
_HEALTH = {
    "xid_high": "트랜잭션 ID 나이가 이 값을 넘으면 심각", "xid_over_freeze": "autovacuum_freeze_max_age 의 몇 배부터 주의",
    "dead_over_threshold": "죽은 행이 autovacuum 시작 기준의 몇 배부터 보고", "dead_min_rows": "죽은 행이 이보다 적으면 무시",
    "big_table_rows": "이 행 수부터 autovacuum 기준을 낮추라고 권함", "stale_stats_ratio": "ANALYZE 뒤 이 비율 이상 바뀌면 보고",
    "bloat_ratio": "빈 공간이 이 비율 이상이면 보고", "bloat_min_bytes": "빈 공간이 이 크기 이상이면 보고",
    "long_xact_min": "이 시간(분) 넘게 열린 트랜잭션 보고", "fk_min_rows": "이 행 수 이상 테이블의 외래키만",
    "sequence_used": "시퀀스를 이 비율 이상 쓰면 보고", "no_pk_min_rows": "이 행 수 이상이면 기본키 확인",
    "checkpoint_req_ratio": "요청 체크포인트가 이 비율 이상이면 보고", "cache_hit": "적중률이 이보다 낮으면 보고",
    "connections_used": "접속을 이 비율 이상 쓰면 보고", "slot_wal_bytes": "슬롯이 붙잡은 WAL 이 이 크기 이상이면 심각",
    "seq_scan_rows": "전체 스캔 한 번에 이만큼 읽으면", "seq_scan_count": "그런 스캔이 이 횟수 이상이면 보고",
    "hot_min_updates": "UPDATE 가 이만큼 있을 때만 HOT 비율을 봄", "hot_ratio": "HOT 이 이 비율보다 낮으면 보고",
    "work_mem_global_max": "전체에 권하는 work_mem 상한",
}
THRESHOLDS.update({f"health.{k}": ("health", "T", k, d) for k, d in _HEALTH.items()})

disabled: set = set()
plan_rules: list = []
loaded: dict | None = None           # {"version", "sha256", "file"}
server_num: int | None = None        # pg_min / pg_max 판단용. 모르면 모든 규칙 적용
_defaults: dict = {}


def _slot(name: str) -> tuple:
    mod, box, key, _ = THRESHOLDS[name]
    m = importlib.import_module(mod)
    return (getattr(m, box), key) if box else (vars(m), key)


def current() -> dict:
    return {n: _slot(n)[0][_slot(n)[1]] for n in THRESHOLDS}


def defaults() -> dict:
    return {**current(), **_defaults}


def known_rules() -> set:
    import analyzer
    import health
    return set(analyzer.RULE_NAMES) | set(health.CHECK_NAMES)


_OPS = {"==": lambda a, b: a == b, "!=": lambda a, b: a != b, ">": lambda a, b: a > b, ">=": lambda a, b: a >= b,
        "<": lambda a, b: a < b, "<=": lambda a, b: a <= b, "contains": lambda a, b: str(b) in str(a), "exists": lambda a, b: True}


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def validate(d) -> list:
    """잘못된 것들의 설명. 비어 있으면 정상."""
    if not isinstance(d, dict) or d.get("format") != FORMAT:
        return [lang.t(f"format 이 {FORMAT} 이어야 함", f"format must be {FORMAT}")]
    bad = [lang.t(f"알 수 없는 항목: {k}", f"unknown item: {k}") for k in set(d) - {"format", "version", "thresholds", "disabled", "plan_rules"}]
    th = d.get("thresholds", {})
    if not isinstance(th, dict):
        bad, th = bad + [lang.t("thresholds 는 객체여야 함", "thresholds must be an object")], {}
    for k, v in th.items():
        if k not in THRESHOLDS:
            bad.append(lang.t(f"알 수 없는 기준값: {k}", f"unknown threshold: {k}"))
        elif not _number(v) or v < 0:
            bad.append(lang.t(f"{k}: 0 이상의 숫자여야 함", f"{k}: must be a number, 0 or greater"))
        elif isinstance(defaults()[k], int) and int(v) != v:
            bad.append(lang.t(f"{k}: 정수여야 함", f"{k}: must be an integer"))
    rules_, ids = d.get("plan_rules", []), set()
    if not isinstance(rules_, list):
        bad, rules_ = bad + [lang.t("plan_rules 는 배열이어야 함", "plan_rules must be an array")], []
    for i, r in enumerate(rules_, 1):
        if not isinstance(r, dict):
            bad.append(lang.t(f"plan_rules {i}번: 객체여야 함", f"plan_rules #{i}: must be an object"))
            continue
        rid = r.get("id")
        where = lang.t(f"plan_rules {i}번 ({rid})", f"plan_rules #{i} ({rid})")
        if not isinstance(rid, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", rid):
            bad.append(lang.t(f"{where}: id 는 영문 소문자, 숫자, _ 만", f"{where}: id allows only lowercase letters, digits and _"))
        elif rid in known_rules() or rid in ids:
            bad.append(lang.t(f"{where}: 이미 있는 이름", f"{where}: name already exists"))
        ids.add(rid if isinstance(rid, str) else None)
        bad += [lang.t(f"{where}: 알 수 없는 항목 {k}", f"{where}: unknown item {k}") for k in set(r) - {"id", "severity", "pg_min", "pg_max", "when", "message", "suggestion"}]
        if r.get("severity") not in SEVERITIES:
            bad.append(lang.t(f"{where}: severity 는 {', '.join(SEVERITIES)} 중 하나", f"{where}: severity must be one of {', '.join(SEVERITIES)}"))
        bad += [lang.t(f"{where}: {k} 가 필요함", f"{where}: {k} is required") for k in ("message", "suggestion") if not isinstance(r.get(k), str) or not r.get(k)]
        bad += [lang.t(f"{where}: {k} 는 메이저 버전 숫자", f"{where}: {k} must be a major version number") for k in ("pg_min", "pg_max") if k in r and not isinstance(r[k], int)]
        when = r.get("when")
        if not isinstance(when, list) or not when:
            bad.append(lang.t(f"{where}: when 에 조건이 하나 이상 필요함", f"{where}: when needs at least one condition"))
            continue
        for w in when:
            if not isinstance(w, dict) or not isinstance(w.get("field"), str) or w.get("op") not in _OPS or ("value" not in w and w["op"] != "exists"):
                bad.append(lang.t(f"{where}: 조건은 field, op({' '.join(_OPS)}), value", f"{where}: a condition needs field, op({' '.join(_OPS)}), value"))
    dis = d.get("disabled", [])
    if not isinstance(dis, list):
        bad.append(lang.t("disabled 는 배열이어야 함", "disabled must be an array"))
    else:
        bad += [lang.t(f"disabled: 없는 규칙 {x}", f"disabled: no such rule {x}") for x in dis if x not in known_rules() and x not in ids]
    return bad


def load(path: str) -> None:
    global loaded, disabled, plan_rules
    with open(path, "rb") as f:
        raw = f.read()
    try:
        d = json.loads(raw.decode("utf-8"))
    except ValueError as e:
        raise ValueError(lang.t(f"규칙 파일 {path}: JSON 이 아님 ({e})", f"rules file {path}: not JSON ({e})"))
    bad = validate(d)
    if bad:
        raise ValueError(lang.t(f"규칙 파일 {path}:\n  - ", f"rules file {path}:\n  - ") + "\n  - ".join(bad))
    reset()
    _defaults.update(current())
    for k, v in d.get("thresholds", {}).items():
        box, key = _slot(k)
        box[key] = int(v) if isinstance(box[key], int) else float(v)
    disabled, plan_rules = set(d.get("disabled", [])), d.get("plan_rules", [])
    loaded = {"version": str(d.get("version", "")), "sha256": hashlib.sha256(raw).hexdigest(), "file": path.replace("\\", "/").split("/")[-1]}


def reset() -> None:
    global loaded, disabled, plan_rules
    for k, v in _defaults.items():
        box, key = _slot(k)
        box[key] = v
    _defaults.clear()
    loaded, disabled, plan_rules = None, set(), []


def dump() -> dict:
    return {"format": FORMAT, "version": (loaded or {}).get("version", ""), "thresholds": current(),
            "disabled": sorted(disabled), "plan_rules": plan_rules}


def _match(w: dict, node: dict) -> bool:
    have, want = node.get(w["field"]), w.get("value")
    if have is None:
        return False
    if w["op"] in (">", ">=", "<", "<=") and not (_number(have) and _number(want)):
        return False
    return _OPS[w["op"]](have, want)


def custom(node: dict) -> list:
    """파일에 적은 plan_rules 중 이 노드에 맞는 것."""
    major = server_num // 10000 if server_num else None
    out = []
    for r in plan_rules:
        if major and not r.get("pg_min", 0) <= major <= r.get("pg_max", 999):
            continue
        if r["id"] not in disabled and all(_match(w, node) for w in r["when"]):
            text = re.sub(r"\{([^{}]+)\}", lambda m: f"{node[m.group(1)]:,}" if _number(node.get(m.group(1))) else str(node.get(m.group(1), "")), r["message"])
            out.append((r, text))
    return out
