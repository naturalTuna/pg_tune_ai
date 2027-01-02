#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""
upgrade.py  —  업그레이드 전후 실행계획 비교  [naturalTuna]

  1) 구버전:  pgplanwise.py snapshot --dsn "..." --out before.json          (pg_stat_statements 상위 쿼리 + 계획)
  2) 신버전:  pgplanwise.py compare --before before.json --dsn "..."        (같은 쿼리의 계획을 떠서 비교)
     파일끼리: pgplanwise.py snapshot --queries before.json --out after.json 후 compare --before ... --after ...

  - 두 서버가 서로 접속할 수 없어도 됨 (파일 하나만 옮기면 됨)
  - 쿼리는 실행하지 않음: READ ONLY + EXPLAIN (ANALYZE 없음)
  - $1 쿼리는 PREPARE + plan_cache_mode=force_generic_plan 으로 값 없이 계획을 구함.
    GENERIC_PLAN 옵션(PG16+)과 같은 계획이고 PG12 부터 되므로 양쪽 버전에 같은 방법을 쓴다

  JSON 형식: docs/compare_json.md
"""

import json
import os
from datetime import datetime, timezone

import lang
import advice as plan_advice
import analyzer
import pgexec
import rules
import sqlguard
import verifier
import workload

SCHEMA_VERSION = 1
SNAPSHOT_KIND = "pgplanwise_snapshot"
WORSE, BETTER = 1.2, 1 / 1.2      # 계획이 바뀌고 cost 가 이 배수를 넘으면 나빠짐 / 좋아짐
COST_ONLY = 2.0                   # 계획은 같은데 cost 만 이 배수 이상이면 데이터 / 통계 차이 의심
ROWS_DIFF = 1.5                   # 테이블 행 수가 이 배수 이상 다르면 비교 조건이 다름

STATUS = {
    "error": "신버전에서 오류", "worse": "계획이 바뀌고 나빠짐", "cost_up": "계획은 같지만 cost 증가",
    "changed": "계획이 바뀜 (cost 비슷)", "better": "좋아짐", "same": "같음",
    "not_compared": "구버전에서 계획을 못 구함",
}
ORDER = list(STATUS)

SETTINGS = ["work_mem", "effective_cache_size", "shared_buffers", "random_page_cost", "seq_page_cost", "cpu_tuple_cost",
            "cpu_index_tuple_cost", "cpu_operator_cost", "effective_io_concurrency", "default_statistics_target",
            "max_parallel_workers_per_gather", "parallel_setup_cost", "parallel_tuple_cost", "jit", "jit_above_cost",
            "from_collapse_limit", "join_collapse_limit", "hash_mem_multiplier", "constraint_exclusion", "geqo_threshold"]


# ---------------------------------------------------------------------------
# 스냅샷
# ---------------------------------------------------------------------------
def fetch_settings(dsn: str) -> dict:
    return json.loads(pgexec.run_psql(
        dsn, "SELECT coalesce(json_object_agg(name, current_setting(name)), '{}') FROM pg_settings "
             "WHERE name LIKE 'enable\\_%' OR name IN (SELECT json_array_elements_text(:'pgplanwise_n'::json));",
        {"pgplanwise_n": json.dumps(SETTINGS)}))


SIZE_Q = """
SELECT coalesce(json_object_agg(r, json_build_object(
  'rows', (SELECT sum(greatest(x.reltuples, 0))::bigint FROM pg_class x WHERE x.relkind <> 'p' AND (x.oid = c.oid
             OR x.oid IN (SELECT relid FROM pg_partition_tree(c.oid)))),
  'bytes', (SELECT coalesce(sum(pg_relation_size(x.oid)), 0) FROM pg_class x WHERE x.oid = c.oid
             OR x.oid IN (SELECT relid FROM pg_partition_tree(c.oid))),
  'analyzed', EXISTS (SELECT 1 FROM pg_stats s JOIN pg_namespace n ON n.nspname = s.schemaname
                      WHERE n.oid = c.relnamespace AND s.tablename = c.relname))), '{}')
FROM json_array_elements_text(:'pgplanwise_r'::json) r JOIN pg_class c ON c.oid = to_regclass(r);
"""


def table_info(dsn: str, rels: list) -> dict:
    if not rels:
        return {}
    sizes = json.loads(pgexec.run_psql(dsn, SIZE_Q, {"pgplanwise_r": json.dumps(rels)}))
    meta = workload.fetch_tables(dsn, rels)
    return {r: dict(v, indexes=sorted(f"{i['name'].split('.')[-1]} ({', '.join(i['keys'])})"
                                      + (f" INCLUDE ({', '.join(i['include'])})" if i["include"] else "")
                                      + (f" WHERE {i['predicate']}" if i["predicate"] else "")
                                      + ("" if i["valid"] else " INVALID")
                                      for i in meta.get(r, {}).get("indexes", [])))
            for r, v in sizes.items()}


_KEEP = ("queryid", "rank", "query", "calls", "total_ms", "mean_ms", "rows")


def load_snapshot(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    if not isinstance(d, dict) or d.get("kind") not in (SNAPSHOT_KIND, "pgtune_snapshot"):
        raise ValueError(lang.t(f"{path}: pgplanwise snapshot 파일이 아님", f"{path}: not a pgplanwise snapshot file"))
    if d.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(lang.t(f"{path}: snapshot 형식 버전 {d.get('schema_version')} 은 지원하지 않음 (지원: {SCHEMA_VERSION})", f"{path}: unsupported snapshot format version {d.get('schema_version')} (supported: {SCHEMA_VERSION})"))
    return d


def snapshot(dsn: str, db: "str | None" = None, top: int = 100, sort: str = "total", min_calls: int = 1,
             search_path: "str | None" = None, queries: "list | None" = None) -> dict:
    """queries 가 있으면 pg_stat_statements 대신 그 쿼리들(다른 스냅샷의 queries)의 계획을 뜬다."""
    info = workload.server_info(dsn)
    target = db or info["db"]
    tdsn = workload.db_dsn(dsn, target) if target != info["db"] else dsn
    rows = queries
    if rows is None:
        rows = workload.fetch_top(dsn, target, top, sort, min_calls)["rows"]
    ex = workload.Explainer(tdsn, search_path)
    out, rels = [], set()
    for rank, r in enumerate(rows, 1):
        item = {k: r.get(k) for k in _KEEP}
        item.update(rank=r.get("rank") or rank, plan=None, error=None)
        try:
            # 파일에서 온 쿼리도 같은 검사를 거친다: 한 문장, SELECT / DML 만
            sql = sqlguard.single_statement(r["query"])
            if sqlguard.first_keyword(sql) not in workload._TARGET:
                raise sqlguard.SqlGuardError(lang.t("SELECT / INSERT / UPDATE / DELETE / MERGE 가 아님", "not SELECT / INSERT / UPDATE / DELETE / MERGE"))
            if workload.has_params(sql):
                sql = workload.fix_typed_params(sql, info["num"])
                sql = workload.infer_limit(sql, r.get("rows") or 0, r.get("calls") or 0) or sql
                sql = workload.compact_params(sql)
            root = ex.run([{"sql": sql, "generic": False, "prepare": workload.max_param(sql)}])[0][0]
            item["plan"] = root["Plan"]
            rels |= {workload._full(analyzer.qual_rel(n)) for n in analyzer.walk(root["Plan"]) if analyzer.qual_rel(n)}
        except (RuntimeError, ValueError) as e:
            item["error"] = workload._skip_reason(r, e)[1]
        out.append(item)
    return {"kind": SNAPSHOT_KIND, "schema_version": SCHEMA_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "database": target,
            "server_version": info["version"], "server_version_num": info["num"], "search_path": search_path,
            "settings": fetch_settings(tdsn), "tables": table_info(tdsn, sorted(rels)), "queries": out}


def save(path: str, data: dict, force: bool = False) -> None:
    """쿼리 원문이 들어 있으므로 0600. 있는 파일은 --force 없이는 덮어쓰지 않는다."""
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if force else os.O_EXCL)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise RuntimeError(lang.t(f"{path} 가 이미 있음 — 다른 이름을 쓰거나 --force", f"{path} already exists - use another name or --force"))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# 비교
# ---------------------------------------------------------------------------
def _node(n: dict) -> str:
    t = n["Node Type"]
    if n.get("Join Type") and n["Join Type"] != "Inner":
        t += f" ({n['Join Type']})"
    if n.get("Strategy") and t.startswith(("Aggregate", "SetOp")):
        t += f" ({n['Strategy']})"
    if n.get("Partial Mode") and n["Partial Mode"] != "Simple":
        t = f"{n['Partial Mode']} {t}"
    if n.get("Parallel Aware"):
        t = "Parallel " + t
    if n.get("Index Name"):
        t += f" using {n['Index Name']}"
    rel = analyzer.qual_rel(n)
    return t + (f" on {rel}" if rel else "")


_IGNORED = ("Result",)      # 버전에 따라 생겼다 없어지지만 비용이 거의 없는 노드


def shape(plan: dict) -> list:
    """cost / 행 수를 뺀 계획 모양: [(깊이, 노드 설명)]"""
    out = []

    def go(n, depth):
        skip = n["Node Type"] in _IGNORED and len(n.get("Plans") or []) == 1
        if not skip:
            out.append((depth, _node(n)))
        for c in n.get("Plans") or []:
            go(c, depth if skip else depth + 1)
    go(plan, 0)
    return out


def _access(plan: dict) -> dict:
    """{테이블: 읽는 방법들}"""
    out = {}
    for n in analyzer.walk(plan):
        rel = analyzer.qual_rel(n)
        if not rel or n["Node Type"] == "ModifyTable":
            continue
        idx = sorted({m["Index Name"] for m in analyzer.walk(n) if m.get("Index Name")}) \
            if n["Node Type"] in ("Bitmap Heap Scan", "Index Scan", "Index Only Scan") else []
        kind = ("Parallel " if n.get("Parallel Aware") else "") + n["Node Type"]
        out.setdefault(rel, set()).add(kind + (f" ({', '.join(idx)})" if idx else ""))
    return out


_JOINS = ("Nested Loop", "Hash Join", "Merge Join")


def _joins(plan: dict) -> list:
    return sorted(n["Node Type"] for n in analyzer.walk(plan) if n["Node Type"] in _JOINS)


def differences(a: dict, b: dict) -> list:
    """사람이 읽는 차이. 테이블 읽는 방법 → 조인 방식 → 그 외 순서."""
    out = []
    xa, xb = _access(a), _access(b)
    for rel in sorted(set(xa) | set(xb)):
        if xa.get(rel) != xb.get(rel):
            out.append(f"{rel}: {' + '.join(sorted(xa.get(rel) or ['안 읽음']))} → "
                       f"{' + '.join(sorted(xb.get(rel) or ['안 읽음']))}")
    ja, jb = _joins(a), _joins(b)
    if ja != jb:
        out.append(f"조인: {', '.join(ja) or '없음'} → {', '.join(jb) or '없음'}")
    if not out and shape(a) != shape(b):
        sa, sb = [s for _, s in shape(a)], [s for _, s in shape(b)]
        gone, new = [s for s in sa if s not in sb], [s for s in sb if s not in sa]
        out.append(f"노드: {', '.join(gone) or '-'} → {', '.join(new) or '-'}" if gone or new else "조인 순서 / 노드 배치가 바뀜")
    if not out:
        out.append("같은 노드지만 cost 가 크게 줄어듦 (예: PG18 은 인덱스 전체를 훑는 대신 skip scan)")
    return out


def _idx_names(plan: dict) -> set:
    return {n["Index Name"] for n in analyzer.walk(plan) if n.get("Index Name")}


def advice(before: dict, after: dict, a: dict, b: dict, status: str) -> list:
    """나빠진 쿼리의 확인 순서. before / after 는 스냅샷, a / b 는 계획."""
    out = []
    rels = sorted({workload._full(analyzer.qual_rel(n)) for n in analyzer.walk(a) if analyzer.qual_rel(n)})
    names = {i.split(" (")[0] for r in rels for i in (after["tables"].get(r) or {}).get("indexes", [])}
    missing = sorted(i for i in _idx_names(a) if sqlguard.quote_ident(i) not in names)
    if missing:
        out.append(f"구버전에서 쓰던 인덱스 {', '.join(missing)} 가 신버전에 없음 — 이관 누락인지 확인")
    for r in rels:
        ta, tb = before["tables"].get(r), after["tables"].get(r)
        if tb and not tb["analyzed"] and (tb["bytes"] or 0) > 0:
            out.append(f"{r} 통계가 없음 — ANALYZE {r}; 후 다시 비교")
        elif ta and tb and _rows_differ(ta["rows"], tb["rows"]):
            out.append(f"{r} 행 수가 다름 ({ta['rows']:,} → {tb['rows']:,}) — 데이터를 맞추거나 ANALYZE 후 다시 비교")
    if status in ("worse", "cost_up") and not out:
        out.append("실제 값으로 두 버전에서 EXPLAIN (ANALYZE, BUFFERS) 를 비교. "
                   "신버전이 실제로도 느리면 pgplanwise.py tune --sql \"...\" 로 진단")
    return out


def _rows_differ(x, y) -> bool:
    lo, hi = sorted((max(x or 0, 0), max(y or 0, 0)))
    return hi >= 1000 and hi > lo * ROWS_DIFF


def classify(a: dict, b: dict) -> str:
    ca, cb = verifier.top_cost(a), verifier.top_cost(b)
    ratio = cb / ca if ca > 0 else (1.0 if cb <= 0 else float("inf"))
    if shape(a) == shape(b):
        return "cost_up" if ratio >= COST_ONLY else "better" if ratio <= 1 / COST_ONLY else "same"
    return "worse" if ratio > WORSE else "better" if ratio < BETTER else "changed"


def restore_plans(dsn: str, search_path: "str | None", before: dict, r: dict) -> None:
    """PG19 이상: 나빠진 쿼리에 구버전 계획을 advice 로 주고, 신버전에서 정말 그 계획이 되는지 확인해 plan_advice 를 채운다."""
    worse = [q for q in r["queries"] if q["status"] == "worse"]
    if not worse or not plan_advice.available(dsn, r["after"]["server_version_num"])[0]:
        return
    plans = {q["query"]: q["plan"] for q in before["queries"]}
    for q in worse:
        old = plans[q["query"]]
        try:
            text = plan_advice.from_plan(old)
            sql = sqlguard.single_statement(q["query"])
            if workload.has_params(sql):
                sql = workload.fix_typed_params(sql, r["after"]["server_version_num"])
                sql = workload.compact_params(workload.infer_limit(sql, q["rows"] or 0, q["calls"] or 0) or sql)
            ex = workload.Explainer(dsn, search_path)
            ex.prelude = [plan_advice.LOAD, plan_advice.set_sql(text, True)]
            new = ex.run([{"sql": sql, "generic": False, "prepare": workload.max_param(sql)}])[0][0]["Plan"]
        except (RuntimeError, ValueError):
            continue                     # 옮길 수 없는 모양(서브쿼리, 파티션 등)
        if _access(new) == _access(old) and _joins(new) == _joins(old):
            q["plan_advice"] = {"advice": text, "cost": verifier.top_cost(new)}


def compare(before: dict, after: dict) -> dict:
    by_text = {q["query"]: q for q in after["queries"]}
    items = []
    for q in before["queries"]:
        n = by_text.get(q["query"])
        item = {k: q.get(k) for k in _KEEP}
        item.update(status="not_compared", cost_before=None, cost_after=None, differences=[], advice=[], message=q["error"], plan_advice=None)
        if q["plan"]:
            item["cost_before"] = verifier.top_cost(q["plan"])
            if n is None:
                item["message"] = "신버전 스냅샷에 이 쿼리가 없음"
            elif not n["plan"]:
                item.update(status="error", message=n["error"],
                            advice=["신버전에서 없어졌거나 바뀐 문법 / 함수 / 확장인지, 권한과 search_path 가 같은지 확인"])
            else:
                st = classify(q["plan"], n["plan"])
                item.update(status=st, cost_after=verifier.top_cost(n["plan"]), message=None,
                            differences=differences(q["plan"], n["plan"]) if st not in ("same", "cost_up") else [],
                            advice=advice(before, after, q["plan"], n["plan"], st) if st in ("worse", "cost_up", "changed") else [])
        items.append(item)
    items.sort(key=lambda i: (ORDER.index(i["status"]), -(i["total_ms"] or 0)))

    sa, sb = before["settings"], after["settings"]
    tables = []
    for r in sorted(set(before["tables"]) | set(after["tables"])):
        ta, tb = before["tables"].get(r), after["tables"].get(r)
        if not ta or not tb:
            continue        # 한쪽에서만 읽은 테이블(계획이 바뀐 결과)은 비교할 정보가 없음
        lost = [i for i in ta["indexes"] if i not in tb["indexes"]]
        if _rows_differ(ta["rows"], tb["rows"]) or (ta["analyzed"] and not tb["analyzed"]) or lost:
            tables.append({"table": r, "rows_before": ta["rows"], "rows_after": tb["rows"],
                           "analyzed_after": tb["analyzed"], "missing_indexes": lost})

    def side(s):
        return {k: s[k] for k in ("server_version", "server_version_num", "database", "generated_at")}
    return {
        "schema_version": SCHEMA_VERSION, "command": "compare", "rules": rules.loaded,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "before": side(before), "after": side(after),
        "summary": {s: sum(i["status"] == s for i in items) for s in ORDER},
        "settings_changed": [{"name": k, "before": sa[k], "after": sb[k]} for k in sorted(set(sa) & set(sb)) if sa[k] != sb[k]],
        "tables_differ": tables, "queries": items,
    }


# ---------------------------------------------------------------------------
# 출력
# ---------------------------------------------------------------------------
def format_report(r: dict, show_all: bool = False) -> str:
    a, b, s = r["before"], r["after"], r["summary"]
    L = [f"=== 업그레이드 비교: PostgreSQL {a['server_version']} → {b['server_version']} ({a['database']} / {b['database']}) ===",
         "  " + ", ".join(f"{STATUS[k]} {s[k]}개" for k in ORDER if s[k])]
    if r["tables_differ"]:
        L += ["", "=== 먼저 확인: 비교 조건이 다름 ==="]
        for t in r["tables_differ"]:
            if _rows_differ(t["rows_before"], t["rows_after"]):
                L.append(f"  - {t['table']} 행 수 {t['rows_before']:,} → {t['rows_after']:,}")
            if not t["analyzed_after"]:
                L.append(f"  - {t['table']} 통계 없음 — 신버전에서 ANALYZE 필요")
            for i in t["missing_indexes"]:
                L.append(f"  - {t['table']} 신버전에 없는 인덱스: {i}")
    if r["settings_changed"]:
        L += ["", "=== 달라진 설정 (계획에 영향) ==="]
        L += [f"  - {x['name']}: {x['before']} → {x['after']}" for x in r["settings_changed"]]

    for st in ORDER:
        qs = [q for q in r["queries"] if q["status"] == st]
        if not qs or (st == "same" and not show_all):
            continue
        L += ["", f"=== {STATUS[st]} ({len(qs)}개) ==="]
        for q in qs:
            L.append(f"#{q['rank']} 총 {workload._dur(q['total_ms'] or 0)} / 호출 {q['calls'] or 0:,}회  [queryid {q['queryid']}]")
            L.append(f"    {workload._one_line(q['query'])}")
            if q["cost_after"] is not None:
                L.append(f"    cost {q['cost_before']:,.0f} → {q['cost_after']:,.0f}")
            L += [f"    · {d}" for d in q["differences"]]
            if q["message"]:
                L.append(f"    이유: {q['message']}")
            L += [f"    → {x}" for x in q["advice"]]
            if q["plan_advice"]:
                L.append("    → 급하면 구버전 계획으로 되돌릴 수 있음 (신버전에서 같은 계획이 되는 것을 확인, "
                         f"cost {q['plan_advice']['cost']:,.0f}):")
                L.append(f"        {plan_advice.set_sql(q['plan_advice']['advice'], True)}")
    if any(q["plan_advice"] for q in r["queries"]):
        L += ["", "※ 되돌리기 전에 실제 시간을 꼭 비교할 것 — cost 만 커지고 실제로는 빨라졌을 수 있음.",
              "  쿼리를 고칠 수 없으면 pg_stash_advice 로 고정: SELECT pg_create_advice_stash('pgplanwise'); "
              "SELECT pg_set_stashed_advice('pgplanwise', <신버전의 queryid>, '<위의 내용>');"]
    L += ["", "=== 한계 ===",
          "  - 쿼리를 실행하지 않고 계획과 cost(추정)만 비교. cost 계산식이 버전마다 조금 달라 작은 차이는 의미 없음",
          "  - 신버전에 구버전과 비슷한 양의 데이터가 있고 ANALYZE 가 끝나 있어야 함 (통계만 옮기면 안 됨 — 플래너가 실제 파일 크기를 봄)",
          "  - $n 쿼리는 값을 모르는 일반 계획으로 비교 — 특정 값에서만 나빠지는 경우는 알 수 없음"]
    return "\n".join(L)
