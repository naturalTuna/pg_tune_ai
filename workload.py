#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""
workload.py  —  느린 쿼리 Top N 일괄 진단  [naturalTuna]

  pg_stat_statements 상위 N개 → 쿼리마다 EXPLAIN + 규칙 진단 → 인덱스 후보를 모아
  hypopg 로 "관련 쿼리 전체" 에 대해 비교 → 여러 쿼리에 도움 되는 인덱스를 우선순위로 추천

  - 전부 READ ONLY 트랜잭션 + ROLLBACK, EXPLAIN 만 사용 (ANALYZE 없음 = 쿼리를 실행하지 않음)
  - $1 이 있는 쿼리는 EXPLAIN (GENERIC_PLAN) 으로 진단. PG15 이하는 이 옵션이 없어
    PREPARE + plan_cache_mode=force_generic_plan 으로 같은 계획을 구한다
  - 추천 SQL 은 출력만 한다. 실행하지 않음

  JSON 형식: docs/workload_json.md (바꿀 때 SCHEMA_VERSION 과 문서를 같이 수정)
"""

import json
import re
import uuid
from datetime import datetime, timezone

import lang
from compat import from_iso
import analyzer
import extstats
import index_check
import nodes
import pgexec
import rules
import sqlguard
import verifier

SCHEMA_VERSION = 1
MIN_GAIN = 0.05            # 원래 cost 의 5% 이상 줄어야 "도움 되는 쿼리" 로 센다
WRITE_COST_US = 10.0       # 인덱스 1개가 쓰기 1행에 더하는 시간 가정. 실측(PG18, 전부 캐시)은 0.6 ~ 3us, 디스크 I/O 를 감안해 넉넉히
MIN_INCLUDE_COST = 100.0   # INCLUDE 는 cost 가 이만큼은 줄어야 추천 (PK 로 1행 찾는 쿼리마다 추천되는 것 방지)
MAX_INCLUDE_COLS, MAX_INCLUDE_WIDTH = 4, 64      # INCLUDE 컬럼 수 / 평균 폭 합계(bytes) 상한
PARTIAL_MAX_SEL = 0.5      # 조건에 맞는 행이 이 비율 이하일 때만 partial 인덱스를 후보로 만든다
MAX_CANDS_PER_TABLE = 30   # 테이블당 hypopg 로 비교할 후보 수 상한
GENERIC_PLAN_MIN = 160000

SORTS = {"total": "total_ms", "mean": "total_ms / greatest(calls, 1)", "calls": "calls"}
SORT_LABEL = {"total": "총 실행시간", "mean": "평균 실행시간", "calls": "호출 수"}

LIMITS = {
    "generic_plan": "$n 쿼리는 값을 모르는 일반 계획으로 진단. = 조건의 값 쏠림이 크면 통계의 흔한 값 / 드문 값으로 "
                    "계산해 반영하지만, 범위 조건의 쏠림은 반영되지 않음",
    "estimate_only": "쿼리를 실행하지 않음 — 실제 실행시간이 아니라 플래너 cost(추정) 비교. "
                     "절감 시간은 총 실행시간 × cost 감소율로 계산한 추정치",
    "write_cost": "쓰기 부담은 pg_stat_statements 에 남은 쓰기 행 수 × 행당 가정 시간(--write-cost-us)으로 계산한 추정치. "
                  "DELETE, VACUUM, WAL 증가와 WITH / 트리거 / 함수 안의 쓰기는 포함하지 않음",
}
NOTES = {
    "in_list_squashed": "IN 목록이 하나로 합쳐져 저장됨(PG18+) — 목록 길이가 반영되지 않아 cost 가 실제보다 낮을 수 있음",
    "limit_param": "LIMIT 값이 $n — 플래너가 전체 행의 10% 를 읽는다고 가정함",
    "limit_inferred": "LIMIT 값을 호출당 반환 행 수(매번 같음)로 추정해 넣고 진단함",
    "like_param": "LIKE 값이 $n — '%...' 로 시작하는 검색이면 B-tree 대신 pg_trgm GIN 인덱스가 필요함",
    "rewritten": "pg_stat_statements 가 저장한 형태(date $1, extract($1 FROM ..))는 문법 오류라 같은 뜻으로 바꿔서 진단함",
}


# ---------------------------------------------------------------------------
# 접속 / 수집
# ---------------------------------------------------------------------------
def db_dsn(dsn: str, db: str) -> str:
    """DSN 의 접속 DB 만 바꾼다."""
    if re.match(r"postgres(ql)?://", dsn, re.I):
        from urllib.parse import quote, urlsplit, urlunsplit
        u = urlsplit(dsn)
        return urlunsplit((u.scheme, u.netloc, "/" + quote(db, safe=""), u.query, u.fragment))
    val = "'" + db.replace("\\", "\\\\").replace("'", "\\'") + "'"
    return (dsn + " " if "=" in dsn else "") + f"dbname={val}"      # 같은 키는 뒤에 쓴 값이 적용됨


PG_MIN, PG_MAX = 13, 19      # 지원 범위. manifest.json 의 requires.pg, CI 매트릭스와 같아야 함 (테스트로 확인)


def check_version(num: int) -> "str | None":
    """지원보다 낮으면 오류, 높으면 경고 문구. 범위 안이면 None."""
    major = num // 10000
    if major < PG_MIN:
        raise RuntimeError(lang.t(f"PostgreSQL {major} 은 지원하지 않음 (지원: {PG_MIN} ~ {PG_MAX})", f"PostgreSQL {major} is not supported (supported: {PG_MIN} to {PG_MAX})"))
    if major > PG_MAX:
        return lang.t(f"PostgreSQL {major} 은 테스트하지 않은 버전 (지원: {PG_MIN} ~ {PG_MAX}) — 결과가 정확하지 않을 수 있음", f"PostgreSQL {major} is untested (supported: {PG_MIN} to {PG_MAX}) - results may be inaccurate")
    return None


def server_info(dsn: str) -> dict:
    out = pgexec.run_psql(dsn, "SELECT json_build_object('db', current_database(), "
                               "'num', current_setting('server_version_num')::int, "
                               "'version', current_setting('server_version'));")
    return json.loads(out)


# 모니터링 도구 / pgplanwise 자신의 카탈로그 조회는 Top N 자리를 차지하지 않게 뺀다
_SYSTEM = re.compile(r"\b(pg_catalog|information_schema|hypopg\w*|pg_stat\w*|pg_class|pg_index|pg_indexes|pg_database|"
                     r"pg_settings|pg_namespace|pg_attribute|pg_extension|pg_locks|pg_proc|pg_roles|pg_type)\b", re.I)
_SESSION_FN = re.compile(r"\b(set_config|current_setting|current_database|current_schema|version|pg_backend_pid|"
                         r"pg_is_in_recovery)\s*\(", re.I)
_TARGET = {"SELECT", "WITH", "INSERT", "UPDATE", "DELETE", "MERGE", "VALUES", "TABLE"}


# 진단 대상이 아닌 문장이 많아도 LIMIT 안에 실제 쿼리가 들어오게 DB 에서 먼저 거른다
_UTILITY = (r"^\s*(explain|prepare|execute|deallocate|set|reset|show|begin|start|commit|rollback|savepoint|release|"
            r"discard|declare|fetch|close|copy|vacuum|analyze|create|alter|drop|grant|revoke|truncate|refresh|call|do)\M")


def is_system_query(code: str) -> bool:
    """카탈로그 조회, 또는 테이블을 안 읽는 상태 확인용 쿼리(SELECT 1, set_config ...) 인지.
    SELECT my_func($1) 처럼 사용자 함수를 부르는 쿼리는 느릴 수 있으므로 남긴다."""
    if _SYSTEM.search(code):
        return True
    return (sqlguard.first_keyword(code) == "SELECT" and not re.search(r"\bFROM\b", code, re.I)
            and ("(" not in code or bool(_SESSION_FN.search(code))))


def fetch_top(dsn: str, db: str, top: int, sort: str, min_calls: int) -> dict:
    """pg_stat_statements 상위 쿼리. 같은 queryid 는 계정 / toplevel 구분 없이 합산."""
    sch = pgexec.run_psql(dsn, "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
                               "WHERE e.extname = 'pg_stat_statements';").strip()
    if not sch:
        raise RuntimeError(lang.t("pg_stat_statements 가 접속한 DB 에 없음 — 접속 DB 에서 "
                           "CREATE EXTENSION pg_stat_statements; (shared_preload_libraries 등록과 재시작도 필요)", "pg_stat_statements is not installed in the connected database - run CREATE EXTENSION pg_stat_statements; there (shared_preload_libraries and a restart are also needed)"))
    view = f"{sqlguard.quote_ident(sch)}.pg_stat_statements"
    sql = f"""
WITH s AS (
  SELECT s.queryid, s.query, s.calls, s.total_exec_time, s.rows, s.shared_blks_hit, s.shared_blks_read, s.temp_blks_written
  FROM {view} s JOIN pg_database d ON d.oid = s.dbid WHERE d.datname = :'pgplanwise_db'
), g AS (
  SELECT queryid::text AS queryid, min(query) AS query, sum(calls)::bigint AS calls,
         sum(total_exec_time)::float8 AS total_ms, sum(rows)::bigint AS rows,
         sum(shared_blks_hit)::bigint AS shared_blks_hit, sum(shared_blks_read)::bigint AS shared_blks_read,
         sum(temp_blks_written)::bigint AS temp_blks_written
  FROM s WHERE queryid IS NOT NULL GROUP BY queryid
)
SELECT json_build_object(
  'hidden', (SELECT count(*) FROM s WHERE queryid IS NULL),
  'db_total_ms', (SELECT coalesce(sum(total_ms), 0) FROM g),
  'rows', (SELECT coalesce(json_agg(t), '[]') FROM (
     SELECT * FROM g WHERE calls >= :pgplanwise_min AND query !~* :'pgplanwise_util' ORDER BY {SORTS[sort]} DESC, queryid LIMIT :pgplanwise_lim) t));
"""
    try:
        data = json.loads(pgexec.run_psql(dsn, sql, {"pgplanwise_db": db, "pgplanwise_min": int(min_calls), "pgplanwise_util": _UTILITY,
                                                     "pgplanwise_lim": max(top * 10, 500)}))
    except RuntimeError as e:
        if "total_exec_time" in str(e):
            raise RuntimeError(lang.t("pg_stat_statements 버전이 오래됨 — ALTER EXTENSION pg_stat_statements UPDATE; 후 다시 실행", "pg_stat_statements is outdated - run ALTER EXTENSION pg_stat_statements UPDATE; and try again"))
        raise
    rows, system = [], 0
    for r in data["rows"]:
        try:
            kw, code = sqlguard.first_keyword(r["query"]), sqlguard.code_only(r["query"])
        except sqlguard.SqlGuardError:
            kw, code = "SELECT", ""          # 해석 못 한 쿼리는 진단 단계에서 이유와 함께 건너뜀
        if kw not in _TARGET:
            continue
        if is_system_query(code):
            system += 1
            continue
        r["mean_ms"] = r["total_ms"] / max(r["calls"], 1)
        rows.append(r)
        if len(rows) == top:
            break
    if not rows and data["hidden"]:
        raise RuntimeError(lang.t("다른 계정의 쿼리가 보이지 않음 — GRANT pg_read_all_stats TO <접속 계정>; 이 필요", "queries of other roles are not visible - GRANT pg_read_all_stats TO <login role>; is needed"))
    try:
        since = pgexec.run_psql(dsn, f"SELECT stats_reset FROM {view}_info;").strip() or None     # PG14+
    except RuntimeError:
        since = None
    return {"rows": rows, "hidden": data["hidden"], "system": system,
            "db_total_ms": data["db_total_ms"], "stats_since": since}


# ---------------------------------------------------------------------------
# 쓰기 부담: 같은 집계 기간의 쓰기 행 수 (카탈로그 카운터는 초기 적재까지 섞여 기간이 다름)
# ---------------------------------------------------------------------------
_NAME = r"(" + sqlguard._IDENT + r")(?:\s*\.\s*(" + sqlguard._IDENT + r"))?"
_WRITE = re.compile(r"^[\s(]*(?:(INSERT)\s+INTO|(UPDATE)(?:\s+ONLY)?|(MERGE)\s+INTO(?:\s+ONLY)?|(COPY))\s+" + _NAME, re.I)
_COPY_FROM = re.compile(r"^\s*(?:\([^)]*\)\s*)?FROM\b", re.I)


def _fold(tok: str) -> str:
    return sqlguard.unquote_ident(tok) if tok.startswith('"') else tok.lower()


def parse_write(sql: str) -> "dict | None":
    """쓰기 문장 → {schema, rel, kind, set_cols}. DELETE 는 인덱스를 바로 고치지 않으므로 세지 않는다."""
    try:
        code = sqlguard.code_only(sql)
    except sqlguard.SqlGuardError:
        return None
    m = _WRITE.match(code)
    if not m:
        return None
    kind = next(k for k in m.groups()[:4] if k).upper()
    if kind == "COPY" and not _COPY_FROM.match(code[m.end():]):
        return None
    a, b = m.group(5), m.group(6)
    cols = []
    if kind == "UPDATE":
        # SET 절에서 = 왼쪽에 온 컬럼. 표현식 안의 비교까지 잡힐 수 있지만 부담을 크게 잡는 쪽이라 괜찮음
        part = re.split(r"\bWHERE\b", re.split(r"\bSET\b", code[m.end():], maxsplit=1, flags=re.I)[-1],
                        maxsplit=1, flags=re.I)[0]
        cols = [_fold(c) for c in re.findall(r"(?<![\w\".])(" + sqlguard._IDENT + r")\s*=", part)]
        for group in re.findall(r"\(([^()]*)\)\s*=", part):
            cols += [_fold(c.strip()) for c in group.split(",") if _ONE_IDENT.match(c.strip())]
    return {"schema": _fold(a) if b else None, "rel": _fold(b or a), "kind": kind, "set_cols": cols}


WRITE_Q = """
SELECT coalesce(json_agg(t), '[]') FROM (
  SELECT r.i, (SELECT format('%I.%I', rn.nspname, rc.relname)
               FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
               JOIN pg_class rc ON rc.oid = coalesce(pg_partition_root(c.oid), c.oid)
               JOIN pg_namespace rn ON rn.oid = rc.relnamespace
               WHERE c.relname = r.rel AND c.relkind IN ('r', 'p')
                 AND (n.nspname = r.schema OR (r.schema IS NULL AND n.nspname = ANY (current_schemas(false))))
               ORDER BY array_position(current_schemas(false), n.nspname) LIMIT 1) AS root
  FROM json_to_recordset(:'pgplanwise_w'::json) r(i int, schema name, rel name)) t WHERE root IS NOT NULL;
"""


def fetch_writes(dsn: str, tdsn: str, db: str, search_path: "str | None") -> dict:
    """{최상위 테이블: [{kind, rows, set_cols}]}"""
    sch = verifier.run_sql(dsn, "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
                                "WHERE e.extname = 'pg_stat_statements';").strip()
    if not sch:
        return {}                # 로그만으로 진단할 때는 없어도 됨
    rows = json.loads(pgexec.run_psql(dsn, f"""
SELECT coalesce(json_agg(t), '[]') FROM (
  SELECT min(query) AS query, sum(rows)::bigint AS rows
  FROM {sqlguard.quote_ident(sch)}.pg_stat_statements s JOIN pg_database d ON d.oid = s.dbid
  WHERE d.datname = :'pgplanwise_db' AND queryid IS NOT NULL AND query ~* '\\m(insert|update|merge|copy)\\M'
  GROUP BY queryid HAVING sum(rows) > 0) t;""", {"pgplanwise_db": db}))
    found = []
    for r in rows:
        w = parse_write(r["query"])
        if w:
            found.append(dict(w, i=len(found), rows=r["rows"]))
    if not found:
        return {}
    # 테이블 이름 목록은 스크립트 크기와 무관하게 중복 제거해서 넘긴다 (psql 인자 길이 제한)
    names = {}
    for w in found:
        names.setdefault((w["schema"], w["rel"]), len(names))
    variables = {"pgplanwise_w": json.dumps([{"i": i, "schema": s, "rel": r} for (s, r), i in names.items()])}
    pre = ""
    if search_path:
        variables["pgplanwise_sp"] = search_path
        pre = "SELECT set_config('search_path', :'pgplanwise_sp', false) \\g /dev/null\n"
    roots = {x["i"]: x["root"] for x in json.loads(pgexec.run_psql(tdsn, pre + WRITE_Q, variables))}
    out = {}
    for w in found:
        root = roots.get(names[(w["schema"], w["rel"])])
        if root:
            out.setdefault(root, []).append({"kind": w["kind"], "rows": w["rows"], "set_cols": w["set_cols"]})
    return out


def index_write_rows(cols, writes: list, hot_ratio: float) -> int:
    """이 인덱스를 고쳐야 하는 쓰기 행 수. UPDATE 는 인덱스 컬럼을 바꾸면 전부, 아니면 HOT 이 아닌 비율만."""
    keys = {analyzer._col_name(c) for c in cols if not c.startswith("(")}
    expr = " ".join(c for c in cols if c.startswith("("))
    total = 0.0
    for w in writes:
        if w["kind"] != "UPDATE" or keys & set(w["set_cols"]) \
                or any(re.search(rf"\b{re.escape(c)}\b", expr) for c in w["set_cols"]):
            total += w["rows"]
        else:
            total += w["rows"] * (1 - hot_ratio)
    return round(total)


# ---------------------------------------------------------------------------
# 값 쏠림: 일반 계획은 "평균적인 값" 하나로 계산하므로, 실제 분포가 크게 다르면 표시
# ---------------------------------------------------------------------------
STATS_Q = """
SELECT coalesce(json_agg(json_build_object('rel', r.rel, 'col', r.col, 'nd',
         CASE WHEN s.n_distinct < 0 THEN -s.n_distinct * greatest(c.reltuples, 0) ELSE s.n_distinct END,
         'nulls', s.null_frac, 'freqs', s.most_common_freqs,
         -- 아래 값 3개는 DB 안의 EXPLAIN 에만 쓰고 결과에는 절대 넣지 않는다
         'common_val', (s.most_common_vals::text::text[])[1],
         'other_val', (s.histogram_bounds::text::text[])[(cardinality(s.histogram_bounds::text::text[]) + 1) / 2],
         'rare_val', (s.most_common_vals::text::text[])[(SELECT i FROM unnest(s.most_common_freqs) WITH ORDINALITY u(f, i)
                                                         ORDER BY f, i LIMIT 1)])), '[]')
FROM json_to_recordset(:'pgplanwise_c'::json) r(rel text, col name)
JOIN pg_class c ON c.oid = to_regclass(r.rel) JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_stats s ON s.schemaname = n.nspname AND s.tablename = c.relname AND s.attname = r.col
               AND s.inherited = (c.relkind = 'p');
"""


def skew_of(nd: float, nulls: float, freqs: "list | None") -> "dict | None":
    """{kind, avg, rare, common, share} (0 ~ 1). rare: 평균으로는 흔해 보이지만 드문 값이 있음 / common: 그 반대.
    share: 흔한 값들이 차지하는 행의 비율."""
    if not freqs or not nd or nd < 2:
        return None
    avg = (1 - nulls) / nd
    rare = min(freqs)
    left = nd - len(freqs)
    if left >= 1:
        rare = min(rare, max(1 - nulls - sum(freqs), 0) / left)
    common = max(freqs)
    total = max(1 - nulls, 1e-9)
    rest = max(total - sum(freqs), 0)           # 목록에 없는 값들이 차지하는 비율
    if avg >= 0.05 and rare <= avg / 10:
        few = sum(f for f in freqs if f <= avg / 10) + (rest if left >= 1 and rest / left <= avg / 10 else 0)
        return {"kind": "rare", "avg": avg, "rare": rare, "common": common, "share": 1 - min(few / total, 1)}
    if common >= 0.1 and common >= avg * 10:
        return {"kind": "common", "avg": avg, "rare": rare, "common": common,
                "share": min(sum(f for f in freqs if f >= avg * 10) / total, 1)}
    return None


def param_equalities(plan: dict) -> list:
    """[(테이블, 컬럼, 전체 스캔인지, n)] — 컬럼 = $n 조건만. IN 목록이면 n 은 None."""
    out = []
    for n in analyzer.walk(plan):
        rel = analyzer.qual_rel(n)
        if not rel or n.get("Node Type") == "ModifyTable":
            continue
        for key in ("Filter", "Index Cond", "Recheck Cond"):
            cond = analyzer.normalize_cond(n.get(key))
            for m in analyzer._COLREF.finditer(cond):
                p = re.match(r"(ANY\s*\(.*?)?\$(\d+)", cond[m.end(3):].lstrip()) if m.group(3) == "=" else None
                if p:
                    item = (_full(rel), sqlguard.unquote_ident(m.group(2)), n["Node Type"] == "Seq Scan",
                            None if p.group(1) else int(p.group(2)))
                    if item not in out:
                        out.append(item)
    return out


def _pct(v: float) -> str:
    p = v * 100
    return "0.01% 미만" if p < 0.01 else f"{p:.2g}%" if p < 10 else f"{p:.0f}%"


def find_skew(dsn: str, queries: list, tables: dict) -> None:
    """queries[*]['skew'] 를 채운다. 실제 값은 내보내지 않고 비율만 쓴다."""
    eqs = {id(q): param_equalities(q["plan"]) if q["generic"] else [] for q in queries}
    pairs = sorted({(r, c) for v in eqs.values() for r, c, _, _ in v})
    stats = {}
    if pairs:
        for s in json.loads(pgexec.run_psql(dsn, STATS_Q, {"pgplanwise_c": json.dumps(
                [{"rel": r, "col": c} for r, c in pairs])})):
            left = (s["nd"] or 0) - len(s["freqs"] or [])
            stats[(s["rel"], s["col"])] = (skew_of(s["nd"], s["nulls"], s["freqs"]), s["rare_val"], s["common_val"],
                                           s["other_val"] if left >= 1 and s["other_val"] is not None else s["rare_val"])
    for q in queries:
        q["skew"], seen = [], set()
        for rel, col, seq, param in eqs[id(q)]:
            k, rare_val, common_val, few_val = stats.get((rel, col), (None,) * 4)
            root = (tables.get(rel) or {}).get("root") or rel
            # 드문 값 문제는 지금 전체 스캔일 때만 의미가 있음. 파티션은 부모 기준으로 한 번만
            if not k or (k["kind"] == "rare" and not seq) or (root, col) in seen:
                continue
            seen.add((root, col))
            if k["kind"] == "rare":
                msg = (f"{col} 은 값 쏠림이 심함 — 일반 계획의 가정 {_pct(k['avg'])}, 가장 드문 값 {_pct(k['rare'])}. "
                       f"드문 값을 주로 조회하면 인덱스가 유리할 수 있음")
            else:
                msg = (f"{col} 은 값 쏠림이 심함 — 일반 계획의 가정 {_pct(k['avg'])}, 가장 흔한 값 {_pct(k['common'])}. "
                       f"흔한 값으로 조회하면 인덱스 효과가 작음")
            q["skew"].append({"table": root, "column": col, "kind": k["kind"],
                              "assumed_pct": round(k["avg"] * 100, 4), "rarest_pct": round(k["rare"] * 100, 4),
                              "commonest_pct": round(k["common"] * 100, 4),
                              "message": msg, "by_value": None, "partial_index": None})
            if param and common_val is not None and few_val is not None and common_val != few_val:
                # 한 쿼리에 쏠린 컬럼이 여럿이면 차이가 가장 큰 것 하나만 값을 넣어 본다
                gap = k["common"] / max(k["rare"], 1e-9)
                if gap > q.get("_values", (0,))[0]:
                    q["_values"] = (gap, q["skew"][-1], param, common_val, few_val, k["share"])
            if k["kind"] == "rare" and param and rare_val is not None and min(k["rare"], 1) > 0:
                q.setdefault("_rare", []).append((q["skew"][-1], param, rare_val))


_COUNTLESS = ("Aggregate", "Group", "Unique", "Limit", "SetOp", "WindowAgg")


def returned_rows(plan: dict) -> "float | None":
    """쿼리가 돌려줄(또는 고칠) 행 수 추정. 집계나 LIMIT 이 있으면 행 수로 조건의 비율을 알 수 없으므로 None."""
    if plan.get("Node Type") == "ModifyTable":
        plan = (plan.get("Plans") or [{}])[0]
    if any(n.get("Node Type") in _COUNTLESS for n in analyzer.walk(plan)):
        return None
    return float(plan.get("Plan Rows", 0))


def common_share(actual: float, common: "float | None", few: "float | None", share: float) -> tuple:
    """(흔한 값으로 조회하는 비율, 근거). 호출당 행 수가 두 경우 사이 어디인지로 계산하고,
    행 수로 알 수 없으면 값의 빈도만큼 조회한다고 가정한다."""
    if common is None or few is None or common < 2 * max(few, 1):
        return share, "frequency"
    return min(max((actual - few) / (common - few), 0.0), 1.0), "rows"


def apply_values(dsn: str, ex: "Explainer", queries: list) -> None:
    """쏠림이 큰 $n 에 통계의 흔한 값 / 드문 값을 넣어 본다. 이 쿼리의 cost 는 두 cost 의 가중 평균이 된다.
    q["variants"] = [(비중, {sql, generic})...]"""
    for q in queries:
        if "_values" not in q:
            continue
        _, info, param, common, few, share = q.pop("_values")
        rx = re.compile(rf"(?<![\w$])\${param}(?!\d)")
        trial = []
        for val in (common, few):
            lit = "'" + val.replace("'", "''") + "'"
            sql = _sub_code(rx, lambda m: lit, q["sql"])
            trial.append({"sql": sql, "generic": has_params(sql)})
        try:
            roots = ex.run(trial)[0]
        except (RuntimeError, ValueError):
            continue                     # 값이 그 자리에 안 맞는 형태 → 일반 계획 그대로
        est = [returned_rows(r["Plan"]) for r in roots]
        if q["rows"] is None:                # 로그에 실제 행 수가 없음
            p, basis = share, "frequency"
        else:
            p, basis = common_share(q["rows"] / max(q["calls"], 1), est[0], est[1], share)
        q["variants"] = [(p, trial[0]), (1 - p, trial[1])]
        costs = [verifier.top_cost(r["Plan"]) for r in roots]
        q["cost"] = p * costs[0] + (1 - p) * costs[1]
        q["est_rows"] = None if None in est else p * est[0] + (1 - p) * est[1]
        info["by_value"] = {"common_share_pct": round(p * 100, 1), "basis": basis,
                            "common_cost": costs[0], "rare_cost": costs[1],
                            "common_cost_after": None, "rare_cost_after": None}
        # 드문 값일 때만 나오는 후보도 비교 대상에 넣는다
        for r in roots:
            res = analyzer.analyze_plan(r, dsn=dsn, generic=q["generic"])
            for c in res["index_candidates"]:
                item = {"rel": _full(c["relation"]), "cols": c["columns"]}
                if item not in q["cands"]:
                    q["cands"].append(item)


def measure(ex: "Explainer", queries: list, ddls: list, hide: "list | None" = None) -> tuple:
    """queries 를 한 번에 EXPLAIN → ({queryid: cost}, {queryid: 마지막 ddl 을 썼는지}, {queryid: 값별 cost})"""
    flat, parts = [], []
    for q in queries:
        vs = q.get("variants") or [(1.0, q)]
        parts.append((q["queryid"], [w for w, _ in vs], len(flat)))
        flat += [v for _, v in vs]
    roots, oids = ex.run(flat, ddls, hide)
    cost, used, each = {}, {}, {}
    for qid, ws, at in parts:
        plans = [r["Plan"] for r in roots[at:at + len(ws)]]
        each[qid] = [verifier.top_cost(p) for p in plans]
        cost[qid] = sum(w * c for w, c in zip(ws, each[qid]))
        used[qid] = bool(oids) and any(_uses(p, oids[-1]) for p in plans)
    return cost, used, each


STAT_LABEL = {"dependencies": "= 조건 컬럼끼리 얽혀 있음", "ndistinct": "GROUP BY 조합 수가 실제보다 많게 추정됨"}


def suggest_statistics(dsn: str, queries: list) -> list:
    """추정 행 수와 호출당 실제 행 수가 크게 다른 쿼리에서 CREATE STATISTICS 가 도움 될 곳을 찾는다."""
    found, cache = {}, {}
    for q in queries:
        if q["rows"] is None:
            continue
        plan = q["plan"]
        body = (plan.get("Plans") or [plan])[0] if plan.get("Node Type") == "ModifyTable" else plan
        if any(n.get("Node Type") in ("Limit", "SetOp", "WindowAgg", "Unique") for n in analyzer.walk(body)):
            continue
        est = q.get("est_rows") if q.get("est_rows") is not None else float(body.get("Plan Rows", 0))
        act = q["rows"] / max(q["calls"], 1)
        for rel, cols, kind in extstats.wanted(body, est, act):
            key = (_full(rel), tuple(sorted(cols)), kind)
            if key not in cache:
                try:
                    cache[key] = extstats.check(dsn, key[0], cols, kind)
                except (RuntimeError, ValueError):      # 비교할 수 없는 타입, 권한 등
                    cache[key] = None
            if cache[key]:
                s = found.setdefault(cache[key]["ddl"], dict(cache[key], message=STAT_LABEL[kind], queries=[]))
                s["queries"].append({"queryid": q["queryid"], "rank": q["rank"], "estimated_rows": round(est),
                                     "actual_rows": round(act, 1)})
    return sorted(found.values(), key=lambda s: (min(x["rank"] for x in s["queries"]), s["ddl"]))


def suggest_rare_partial(ex: "Explainer", queries: list, chosen: list, tables: dict) -> None:
    """드문 값을 실제로 넣어 보고, 그 값만 담는 partial 인덱스가 도움이 되는지 확인해 skew 에 붙인다.
    얼마나 자주 드문 값으로 조회하는지는 알 수 없어 우선순위 점수에는 넣지 않는다.
    값은 DB 안 비교에만 쓰고 DDL 에는 '<드문 값>' 으로 적는다."""
    have = [c["ddl"] for c in chosen]
    for q in queries:
        for info, param, val in q.pop("_rare", []):
            lit = "'" + val.replace("'", "''") + "'"
            rx = re.compile(rf"(?<![\w$])\${param}(?!\d)")
            rel, col = info["table"], info["column"]
            conds = " AND ".join(c for r, _, c in scan_conditions(q["plan"])
                                 if ((tables.get(r) or {}).get("root") or r) == rel)
            known = (tables.get(rel) or {}).get("columns") or {}
            keys = [c for c in _eq_range(conds) if c != col and c in known] or [col]
            sql = _sub_code(rx, lambda m: lit, q["sql"])
            trial = {"sql": sql, "generic": has_params(sql)}
            ddl = make_ddl(rel, keys, pred=f"{sqlguard.quote_ident(col)} = {lit}")
            try:
                before = verifier.top_cost(ex.run([trial], have)[0][0]["Plan"])
                roots, oids = ex.run([trial], have + [ddl])
            except (RuntimeError, ValueError):
                continue
            after = verifier.top_cost(roots[0]["Plan"])
            if before - after >= max(MIN_GAIN * before, MIN_INCLUDE_COST) and _uses(roots[0]["Plan"], oids[-1]):
                info["partial_index"] = {
                    "ddl_template": make_ddl(rel, keys, pred=f"{sqlguard.quote_ident(col)} = '<드문 값>'") + ";",
                    "cost_before": before, "cost_after": after, "estimated_size_bytes": ex.index_sizes([ddl])[0]}


# ---------------------------------------------------------------------------
# 기존 인덱스 정리: 만들 것과 지울 것을 같이 보여준다
# ---------------------------------------------------------------------------
CLEANUP_LABEL = {"replaced": "추천 인덱스가 대신함", "duplicate": "다른 기존 인덱스와 중복",
                 "unused": "통계 기간 동안 사용 기록 없음", "invalid": "INVALID — 조회에 안 쓰이고 쓰기 비용만 발생"}


def plan_cleanup(dsn: str, ex: "Explainer", indexes: list, chosen: list, cost_with, base: dict, tables: dict,
                 writes: dict, write_cost_us: float, others: "list | None" = None) -> dict:
    """진단한 쿼리가 읽는 테이블의 기존 인덱스 중 지워도 되는 후보.
    hypopg 로 그 인덱스를 숨겼을 때 진단한 쿼리가 5% 이상 나빠지면 뺀다."""
    roots = {(t.get("root") or r): t for r, t in tables.items()}
    found, idxs = {}, []
    ha, every = nodes.collect(dsn, others), index_check.fetch_indexes(dsn)
    nodes.merge(every, ha)
    for ix in every:
        rel = f"{sqlguard.quote_ident(ix['schema_name'])}.{sqlguard.quote_ident(ix['table_name'])}"
        if rel in tables or rel in roots:
            idxs.append(dict(ix, rel=rel))
    by_name = {ix["qual_index"]: ix for ix in idxs}

    def add(name, reason, by=None):
        if name in by_name:
            f = found.setdefault(name, {"ix": by_name[name], "reasons": [], "by": None})
            f["reasons"].append(reason)
            f["by"] = f["by"] or by

    for ix in idxs:
        if not ix["is_valid"] and not ix["is_partition_child"]:
            add(ix["qual_index"], "invalid")
    for x in indexes:
        for name in x["replaces_existing"]:
            add(name, "replaced", f"추천 {x['priority']}번")
    for d in index_check.check_duplicates(idxs):
        name = next(i["qual_index"] for i in idxs if i["index_name"] == d.index_name and i["table_name"] == d.table_name)
        add(name, "duplicate", d.evidence["covering_index"])
    for ix in idxs:
        if ix["is_valid"] and index_check.check_unused(ix):
            add(ix["qual_index"], "unused")

    hide = bool(cost_with) and bool(base) and ex.can_hide()
    hidden, full = [], cost_with(chosen) if hide else {}
    items = []
    for name, f in found.items():
        ix, checked = f["ix"], False
        if f["reasons"] != ["invalid"] and hide:
            try:
                cost = cost_with(chosen, hidden + [name])
            except (RuntimeError, ValueError):
                cost = None
            if cost is not None:
                if any(cost[q] - full[q] >= MIN_GAIN * base[q] for q in base if base[q] > 0):
                    continue              # 진단한 쿼리가 쓰고 있음 → 지우라고 하지 않음
                hidden.append(name)
                checked = True
        t = tables.get(ix["rel"]) or roots.get(ix["rel"]) or {}
        rows = index_write_rows([c if _ONE_IDENT.match(c) else f"({c})" for c in ix["key_defs"] + ix["include_defs"]],
                                writes.get(t.get("root") or ix["rel"], []), t.get("hot_ratio") or 0)
        items.append({"index": name, "table": ix["rel"], "definition": ix["indexdef"], "reasons": f["reasons"],
                      "covered_by": f["by"], "ddl": f"DROP INDEX CONCURRENTLY {name};",
                      "size_bytes": ix["index_bytes"], "idx_scan": ix["idx_scan"],
                      "idx_scan_by_node": ix["idx_scan_by_node"], "write_rows": rows,
                      "estimated_write_saved_ms": round(rows * write_cost_us / 1000, 1), "workload_checked": checked})
    return {"items": sorted(items, key=lambda i: (-i["estimated_write_saved_ms"], -i["size_bytes"], i["index"])),
            "stats_since": index_check.fetch_stats_reset(dsn) if items else None,
            "ha": ha["ha"], "nodes": ha["nodes"], "nodes_missing": ha["missing"]}


# ---------------------------------------------------------------------------
# 정규화된 쿼리 텍스트 처리
# ---------------------------------------------------------------------------
_PARAM = re.compile(r"(?<![\w$])\$\d+")
_TZ = r"(?:\s*\(\s*\d+\s*\))?(?:\s+with(?:out)?\s+time\s+zone)?"
_FIELD = r"(?:year|month|day|hour|minute|second)"
_TYPED = re.compile(
    r"(?<![\w$.\"])(?:(?P<iv>interval)\s*(?P<ivp>\$\d+)(?P<fld>\s+" + _FIELD + r"(?:\s+to\s+" + _FIELD + r")?\b)?"
    r"|(?P<ty>(?:timestamp|time)" + _TZ + r"|date|timestamptz|timetz|numeric|decimal|integer|int|bigint|smallint|"
    r"real|float|boolean|bool|text|uuid|inet|cidr|json|jsonb|bytea)\s*(?P<p>\$\d+))", re.I)
_EXTRACT = re.compile(r"(?<![\w$.\"])extract\s*\(\s*(\$\d+)\s+from\b", re.I)
_LIKE = re.compile(r"\b(?:I?LIKE)\s*\(?\s*\$\d+", re.I)
_LIMIT = re.compile(r"\b(?:LIMIT|FETCH\s+(?:FIRST|NEXT))\s*\(?\s*\$\d+", re.I)


def has_params(sql: str) -> bool:
    return bool(_PARAM.search(sqlguard.code_only(sql)))


def max_param(sql: str) -> int:
    """가장 큰 $n. 없으면 0."""
    return max([int(p[1:]) for p in _PARAM.findall(sqlguard.code_only(sql))], default=0)


def compact_params(sql: str) -> str:
    """$n 번호의 빈자리를 없앤다 ($1, $3 → $1, $2). 일부를 실제 값으로 바꾸면 빈자리가 생기는데
    PREPARE 는 쓰이지 않은 번호의 타입을 알 수 없다고 거부한다."""
    nums = sorted({int(p[1:]) for p in _PARAM.findall(sqlguard.code_only(sql))})
    new = {n: i for i, n in enumerate(nums, 1)}
    return _sub_code(_PARAM, lambda m: f"${new[int(m.group(0)[1:])]}", sql)


def _sub_code(rx, repl, sql: str) -> str:
    """주석 / 문자열 밖에서만 치환 (code_only 는 원문과 길이가 같음)."""
    out, pos = [], 0
    for m in rx.finditer(sqlguard.code_only(sql)):
        out += [sql[pos:m.start()], repl(m)]
        pos = m.end()
    return "".join(out) + sql[pos:]


def fix_typed_params(sql: str, ver: int = PG_MAX * 10000) -> str:
    """date '2024-01-01' 은 pg_stat_statements 에 'date $1' 로 남는데 이 형태는 문법 오류
    → CAST($1 AS date). extract(year FROM x) 도 같은 이유로 함수 호출 형태로 바꾼다.
    PG13 에는 extract 함수가 없고 EXTRACT 가 date_part 로 처리된다."""
    func = "extract" if ver >= 140000 else "date_part"
    def typed(m):
        if m.group("iv"):
            return f"CAST({m.group('ivp')} AS interval{m.group('fld') or ''})"
        return f"CAST({m.group('p')} AS {m.group('ty')})"
    sql = _sub_code(_TYPED, typed, sql)
    return _sub_code(_EXTRACT, lambda m: f"pg_catalog.{func}({m.group(1)},", sql)


_OFFSET = re.compile(r"\bOFFSET\b", re.I)


def infer_limit(sql: str, rows: int, calls: int) -> "str | None":
    """LIMIT $n 을 실제 값으로 바꾼 쿼리. 플래너는 LIMIT $n 을 "전체의 10%" 로 가정해 순위가 뒤바뀔 수 있다.
    호출마다 반환 행 수가 똑같았을 때만(rows 가 calls 로 나누어떨어짐) 그 값을 LIMIT 으로 본다.
    맨 바깥의 LIMIT 하나뿐이고 OFFSET 이 없을 때만 — 그 외에는 None."""
    code = sqlguard.code_only(sql)
    found = list(_LIMIT.finditer(code))
    if len(found) != 1 or _OFFSET.search(code) or calls < 2 or rows < calls or rows % calls:
        return None
    m = found[0]
    if code[:m.start()].count("(") != code[:m.start()].count(")"):
        return None
    p = _PARAM.search(code, m.start())
    return sql[:p.start()] + str(rows // calls) + sql[p.end():]


def query_notes(sql: str, rewritten: bool) -> list:
    code = sqlguard.code_only(sql)
    out = []
    if re.search(r"\$\d+\s*/\*, \.\.\. \*/", sql):
        out.append("in_list_squashed")
    if _LIMIT.search(code):
        out.append("limit_param")
    if _LIKE.search(code):
        out.append("like_param")
    if rewritten:
        out.append("rewritten")
    return out


# ---------------------------------------------------------------------------
# EXPLAIN 일괄 실행
# ---------------------------------------------------------------------------
_PREPARED = "pgplanwise_q"      # 이름을 바꿔 가며 쓰면 실행할 때마다 pg_stat_statements 에 새 항목이 생김


class Explainer:
    """여러 쿼리를 한 세션(READ ONLY + ROLLBACK)에서 EXPLAIN. 가상 인덱스를 얹어서도 실행."""

    def __init__(self, dsn: str, search_path: "str | None" = None, hypopg: "str | None" = None):
        self.dsn, self.search_path = dsn, search_path
        self.hypopg = sqlguard.quote_ident(hypopg) if hypopg else None
        self._ver = None
        self.prelude = []          # EXPLAIN 전에 같은 트랜잭션에서 실행할 문장 (내부에서 만든 것만)

    def version(self) -> int:
        if self._ver is None:
            self._ver = server_info(self.dsn)["num"]
        return self._ver

    def _how(self, q: dict) -> dict:
        """$n 쿼리를 이 서버에서 EXPLAIN 하는 방법을 정한다."""
        if not q.get("generic"):
            return q
        sql = compact_params(q["sql"])
        return {"sql": sql, "generic": True} if self.version() >= GENERIC_PLAN_MIN \
            else {"sql": sql, "generic": False, "prepare": max_param(sql)}

    def run(self, queries: list, ddls: "list | None" = None, hide: "list | None" = None) -> tuple:
        """queries: [{sql, generic}] → ([root...], [가상 인덱스 oid...]). hide: 없는 것으로 칠 기존 인덱스"""
        queries = [self._how(q) for q in queries]
        mark = "__PGT_" + uuid.uuid4().hex
        variables, body = {}, []
        # pgplanwise 의 EXPLAIN 이 pg_stat_statements 에 쌓여 실제 쿼리를 밀어내지 않게 (superuser 만 바꿀 수 있는 설정)
        body.append("SELECT set_config('pg_stat_statements.track', 'none', true) FROM pg_roles "
                    "WHERE rolname = current_user AND rolsuper;")
        # DSN 에 options= 가 있으면 PGOPTIONS 의 timeout 이 무시되므로 세션에서 다시 지정
        for i, (name, val) in enumerate((("statement_timeout", pgexec.STATEMENT_TIMEOUT),
                                         ("lock_timeout", pgexec.LOCK_TIMEOUT), ("search_path", self.search_path))):
            if val:
                variables[f"pgplanwise_s{i}"] = val
                body.append(f"SELECT set_config('{name}', :'pgplanwise_s{i}', true);")
        if ddls or hide:
            body.append(f"SELECT {self.hypopg}.hypopg_reset();")
        for i, h in enumerate(hide or []):
            variables[f"pgplanwise_h{i}"] = h
            body.append(f"SELECT {self.hypopg}.hypopg_hide_index(:'pgplanwise_h{i}'::regclass);")
        for i, d in enumerate(ddls or []):
            variables[f"pgplanwise_d{i}"] = sqlguard.index_ddl(d)
            body += [f"SELECT '{mark}';", f"SELECT indexrelid FROM {self.hypopg}.hypopg_create_index(:'pgplanwise_d{i}');"]
        body += self.prelude
        for q in queries:
            if q.get("prepare"):      # $n 개수. 값은 NULL 로 넘기지만 일반 계획이라 쓰이지 않음 (PG12+)
                # 파티션 프루닝을 켜 두면 NULL 로 넘긴 값 때문에 파티션이 전부 계획에서 빠진다
                body += ["SET LOCAL plan_cache_mode = force_generic_plan;", "SET LOCAL enable_partition_pruning = off;",
                         f"PREPARE {_PREPARED} AS {sqlguard.single_statement(q['sql'])}\n;", f"SELECT '{mark}';",
                         f"EXPLAIN (VERBOSE, SETTINGS, FORMAT JSON) EXECUTE {_PREPARED}({', '.join(['NULL'] * q['prepare'])});",
                         f"DEALLOCATE {_PREPARED};", "RESET enable_partition_pruning;", "RESET plan_cache_mode;"]
                continue
            opts = "GENERIC_PLAN, " if q["generic"] else ""
            # 쿼리가 -- 주석으로 끝나도 ';' 가 먹히지 않게 줄바꿈
            body += [f"SELECT '{mark}';",
                     f"EXPLAIN ({opts}VERBOSE, SETTINGS, FORMAT JSON) {sqlguard.single_statement(q['sql'])}\n;"]
        if ddls or hide:
            body += [f"SELECT '{mark}';", f"SELECT {self.hypopg}.hypopg_reset();"]
        if hide:
            body.append(f"SELECT {self.hypopg}.hypopg_unhide_all_indexes();")
        out = pgexec.run_psql(self.dsn, pgexec.wrap_tx("\n".join(body), readonly=True), variables)
        parts = out.split(mark)[1:]
        n = len(ddls or [])
        return ([json.loads(p[p.index("["):p.rindex("]") + 1])[0] for p in parts[n:n + len(queries)]],
                [p.split()[0] for p in parts[:n]])

    def can_hide(self) -> bool:
        """hypopg 1.4+ 의 hypopg_hide_index 를 쓸 수 있는지."""
        return bool(self.hypopg) and pgexec.run_psql(
            self.dsn, f"SELECT to_regprocedure('{self.hypopg}.hypopg_hide_index(oid)') IS NOT NULL;").strip() == "t"

    def index_sizes(self, ddls: list) -> list:
        """가상 인덱스 예상 크기(bytes). 계산할 수 없으면 None."""
        mark, out = "__PGT_" + uuid.uuid4().hex, []
        for d in ddls:
            try:
                txt = pgexec.run_psql(self.dsn, pgexec.wrap_tx(
                    f"SELECT '{mark}' || {self.hypopg}.hypopg_relation_size(indexrelid) "
                    f"FROM {self.hypopg}.hypopg_create_index(:'pgplanwise_d');\nSELECT {self.hypopg}.hypopg_reset();",
                    readonly=True), {"pgplanwise_d": sqlguard.index_ddl(d)})
                out.append(int(txt.split(mark)[1].split()[0]))
            except (RuntimeError, ValueError, IndexError):
                out.append(None)
        return out


def _err(e: Exception) -> str:
    lines = [ln.strip() for ln in str(e).splitlines() if ln.strip()]
    for ln in lines:
        if "ERROR:" in ln or "FATAL:" in ln:
            return ln.split("ERROR:")[-1].split("FATAL:")[-1].strip()
    return lines[-1] if lines else type(e).__name__


def _skip_reason(r: dict, e: Exception) -> tuple:
    if isinstance(e, sqlguard.SqlGuardError):
        return "guard_rejected", f"안전 검사에서 거부: {e}"
    msg = _err(e)
    hint = ""
    if "does not exist" in msg and "relation" in msg:
        hint = " (스키마를 생략한 쿼리면 --search-path 로 지정)"
    elif "permission denied" in msg:
        hint = " (EXPLAIN 도 그 문장의 권한이 필요 — UPDATE / DELETE 는 읽기 전용 계정으로 진단할 수 없음)"
    elif "could not determine data type" in msg or "is not unique" in msg:
        hint = " ($n 의 타입을 알 수 없음 — tune --sql 에 실제 값을 넣어 진단)"
    return "explain_failed", f"EXPLAIN 실패: {msg}{hint}"


# ---------------------------------------------------------------------------
# 인덱스 후보 / 기존 인덱스
# ---------------------------------------------------------------------------
_ONE_IDENT = re.compile(r"^" + sqlguard._IDENT + r"$")


def _full(rel: str) -> str:
    """public 생략 표기 → 항상 schema.table (search_path 와 무관하게 같은 테이블을 가리키도록)."""
    return f"public.{rel}" if _ONE_IDENT.match(rel) else rel


def index_filter_candidates(plan: dict) -> list:
    """이미 인덱스를 타지만 Filter 가 남는 스캔 → (인덱스 조건 + Filter 의 = 컬럼 + 범위 컬럼 1개) 후보.
    analyzer 의 index_then_filter 는 실제로 버린 행수가 있어야(ANALYZE) 동작하므로 추정 계획용으로 따로 만든다.
    효과가 없으면 hypopg 비교에서 걸러진다."""
    out = []
    for n in analyzer.walk(plan):
        rel = analyzer.qual_rel(n)
        if not rel or n.get("Node Type") not in ("Index Scan", "Index Only Scan", "Bitmap Heap Scan") or "Filter" not in n:
            continue
        cond = analyzer.cond_refs(n.get("Index Cond") or n.get("Recheck Cond"))
        filt = analyzer.cond_refs(n["Filter"])
        eq = [c for _, c, op, _ in cond if op == "="] + [c for _, c, _, is_eq in filt if is_eq]
        rng = [c for _, c, op, _ in cond + filt if op in ("<", ">", "<=", ">=") and c not in eq]
        cols = list(dict.fromkeys(eq + rng[:1]))
        if len(cols) > 1:
            out.append(analyzer.IndexCandidate(rel, cols, "인덱스로 찾은 뒤 Filter 가 남음", make_ddl(rel, cols)))
    return out


def make_ddl(rel: str, cols, include=(), pred: "str | None" = None) -> str:
    return (f"CREATE INDEX ON {rel} ({', '.join(analyzer._col_sql(c) for c in cols)})"
            + (f" INCLUDE ({', '.join(sqlguard.quote_ident(c) for c in include)})" if include else "")
            + (f" WHERE {pred}" if pred else ""))


def _key(col: str) -> tuple:
    """후보 컬럼 → (정의, indoption). DESC 의 기본은 NULLS FIRST → 3."""
    if col.startswith("("):
        return re.sub(r"\s+", "", col[1:-1]), 0
    base = analyzer._col_name(col)
    return sqlguard.quote_ident(base), (3 if col[len(base):].strip().upper() == "DESC" else 0)


def _is_prefix(short: list, long: list) -> bool:
    """short 가 long 의 앞부분인가. 전부 반대 방향이면 거꾸로 읽으면 되므로 같은 것으로 본다."""
    head = long[:len(short)]
    return bool(short) and len(head) == len(short) and (
        head == short or head == [(d, o ^ 3) for d, o in short])


TABLE_Q = """
SELECT coalesce(json_object_agg(r, t), '{}') FROM (
  SELECT r, json_build_object(
    'root', (SELECT format('%I.%I', n.nspname, p.relname) FROM pg_class p JOIN pg_namespace n ON n.oid = p.relnamespace
             WHERE p.oid = coalesce(pg_partition_root(c.oid), c.oid)),
    'partitioned', c.relkind = 'p', 'bytes', c.relpages * 8192::bigint, 'rows', c.reltuples,
    'hot_ratio', (SELECT coalesce(sum(s.n_tup_hot_upd)::float8 / nullif(sum(s.n_tup_upd), 0), 0) FROM pg_stat_all_tables s
                  WHERE s.relid = c.oid OR s.relid IN (SELECT relid FROM pg_partition_tree(c.oid))),
    'columns', (SELECT json_object_agg(a.attname, json_build_object('width', s.avg_width, 'nulls', s.null_frac,
                  'type', format_type(a.atttypid, NULL), 'corr', s.correlation,
                  'bool', a.atttypid = 'bool'::regtype,
                  'vals', CASE WHEN a.atttypid = 'bool'::regtype THEN s.most_common_vals::text END, 'freqs',
                  CASE WHEN a.atttypid = 'bool'::regtype THEN s.most_common_freqs END))
                FROM pg_attribute a LEFT JOIN pg_namespace tn ON tn.oid = c.relnamespace
                LEFT JOIN pg_stats s ON s.schemaname = tn.nspname AND s.tablename = c.relname AND s.attname = a.attname
                                    AND s.inherited = (c.relkind = 'p')
                WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped),
    'indexes', (SELECT coalesce(json_agg(json_build_object(
        'name', format('%I.%I', n.nspname, ic.relname), 'valid', i.indisvalid, 'am', am.amname,
        'predicate', pg_get_expr(i.indpred, i.indrelid, true),
        'plain', NOT EXISTS (SELECT 1 FROM unnest(i.indclass::oid[]) o JOIN pg_opclass oc ON oc.oid = o WHERE NOT oc.opcdefault)
                 AND NOT EXISTS (SELECT 1 FROM generate_series(0, i.indnkeyatts - 1) k
                                 JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[k] AND i.indkey[k] <> 0
                                 WHERE a.attcollation <> i.indcollation[k]),
        'constraint', i.indisunique OR i.indisprimary OR EXISTS (SELECT 1 FROM pg_constraint x WHERE x.conindid = i.indexrelid),
        'keys', ARRAY(SELECT pg_get_indexdef(i.indexrelid, k, true) FROM generate_series(1, i.indnkeyatts) k ORDER BY k),
        'options', ARRAY(SELECT i.indoption[k] FROM generate_series(0, i.indnkeyatts - 1) k ORDER BY k),
        'include', ARRAY(SELECT a.attname FROM generate_series(i.indnkeyatts, i.indnatts - 1) k
                         JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[k] ORDER BY k))
        ORDER BY ic.relname), '[]')
      FROM pg_index i JOIN pg_class ic ON ic.oid = i.indexrelid JOIN pg_namespace n ON n.oid = ic.relnamespace
      JOIN pg_am am ON am.oid = ic.relam WHERE i.indrelid = c.oid)) AS t
  FROM json_array_elements_text(:'pgplanwise_rels'::json) r JOIN pg_class c ON c.oid = to_regclass(r)) x;
"""


def fetch_tables(dsn: str, rels: list) -> dict:
    """{테이블: {root, partitioned, indexes}} — root 는 최상위 파티션 부모(없으면 자신)."""
    if not rels:
        return {}
    return json.loads(pgexec.run_psql(dsn, TABLE_Q, {"pgplanwise_rels": json.dumps(sorted(rels))}))


def _index_keys(ix: dict) -> list:
    # 표현식은 공백 차이만 무시하고 비교, 컬럼은 그대로
    return [(k if _ONE_IDENT.match(k) else re.sub(r"\s+", "", k.strip()), o)
            for k, o in zip(ix["keys"], ix["options"])]


def _names(cols) -> set:
    return {analyzer._col_name(c) for c in cols}


def _pred_key(pred: "str | None") -> str:
    return re.sub(r"[\s()]+", "", pred or "").lower()


def _holds(ix: dict, include) -> bool:
    """INCLUDE 로 넣으려는 컬럼을 기존 인덱스가 키나 INCLUDE 로 이미 갖고 있는가."""
    have = {sqlguard.unquote_ident(k) for k in ix["keys"] if _ONE_IDENT.match(k)} | set(ix["include"])
    return set(include) <= have


def covered_by(cols, indexes: list, include=(), pred: "str | None" = None) -> "str | None":
    """후보와 같거나 후보를 앞부분으로 가진 기존 인덱스 이름. partial 은 조건까지 같아야 한다."""
    want = [_key(c) for c in cols]
    for ix in indexes:
        if (ix["valid"] and ix["am"] == "btree" and ix["plain"] and _pred_key(ix.get("predicate")) == _pred_key(pred)
                and _is_prefix(want, _index_keys(ix)) and _holds(ix, include)):
            return ix["name"]
    return None


def replaceable(cols, indexes: list, include=(), pred: "str | None" = None) -> list:
    """후보를 만들면 필요 없어질 수 있는 기존 인덱스 (후보의 앞부분과 같고 제약용이 아닌 것)."""
    want = [_key(c) for c in cols]
    have = _names(cols) | set(include)
    return [ix["name"] for ix in indexes
            if ix["valid"] and ix["am"] == "btree" and ix["plain"] and not ix["constraint"]
            and set(ix["include"]) <= have and _pred_key(ix.get("predicate")) == _pred_key(pred)
            and (len(ix["keys"]) < len(want) or (len(ix["keys"]) == len(want) and set(include) - set(ix["include"])))
            and _is_prefix(_index_keys(ix), want)]


def invalid_same(cols, indexes: list) -> list:
    want = [_key(c) for c in cols]
    return [ix["name"] for ix in indexes if not ix["valid"] and _is_prefix(want, _index_keys(ix))]


def lift_partitions(queries: list, tables: dict) -> None:
    """$n 쿼리는 실행할 때 어느 파티션을 읽을지 모르므로, 파티션 하나에 나온 후보를 부모 테이블 후보로 올린다."""
    for q in queries:
        if q["generic"]:
            for c in q["cands"]:
                c["rel"] = (tables.get(c["rel"]) or {}).get("root") or c["rel"]


def _split_and(cond: str) -> list:
    """최상위 AND 로만 나눈다. 바깥 괄호는 벗긴다."""
    s = (cond or "").strip()
    while s.startswith("(") and s.endswith(")"):
        depth = 0
        for i, ch in enumerate(s):
            depth += (ch == "(") - (ch == ")")
            if depth == 0:
                break
        if i != len(s) - 1:
            break
        s = s[1:-1].strip()
    out, depth, start, quote = [], 0, 0, ""
    i = 0
    while i < len(s):
        ch = s[i]
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch in "()":
            depth += 1 if ch == "(" else -1
        elif depth == 0 and s.startswith(" AND ", i):
            out.append(s[start:i])
            start = i = i + 5
            continue
        i += 1
    out.append(s[start:])
    return [s] if len(out) == 1 else [x for p in out for x in _split_and(p)]


_NULL_PRED = re.compile(r"^(?:" + sqlguard._IDENT + r"\.)?(" + sqlguard._IDENT + r") IS (NOT )?NULL$")
_BOOL_PRED = re.compile(r"^(NOT )?(?:" + sqlguard._IDENT + r"\.)?(" + sqlguard._IDENT + r")$")


def const_predicates(cond: str, columns: dict) -> list:
    """값($n) 없이 항상 같은 조건 → [(컬럼, partial 조건, 맞는 행 비율)]. IS [NOT] NULL 과 boolean 컬럼만.
    통계가 없거나 맞는 행이 절반을 넘으면 partial 로 만들 이유가 없으므로 뺀다."""
    out = []
    for part in _split_and(cond):
        m = _NULL_PRED.match(part)
        if m:
            col, neg = sqlguard.unquote_ident(m.group(1)), bool(m.group(2))
            nulls = (columns.get(col) or {}).get("nulls")
            sel = None if nulls is None else (1 - nulls if neg else nulls)
            pred = f"{sqlguard.quote_ident(col)} IS {'NOT ' if neg else ''}NULL"
        else:
            m = _BOOL_PRED.match(part)
            col = sqlguard.unquote_ident(m.group(2)) if m else ""
            c = columns.get(col) or {}
            if not c.get("bool"):
                continue
            want = "f" if m.group(1) else "t"
            vals = (c.get("vals") or "{}").strip("{}").split(",")
            sel = dict(zip(vals, c.get("freqs") or [])).get(want, 0.0) if c.get("freqs") else None
            pred = f"{'NOT ' if want == 'f' else ''}{sqlguard.quote_ident(col)}"
        if sel is not None and sel <= PARTIAL_MAX_SEL:
            out.append((col, pred, sel))
    return out


_SCANS = ("Seq Scan", "Index Scan", "Index Only Scan", "Bitmap Heap Scan")


def scan_conditions(plan: dict) -> list:
    """[(테이블, 노드, 조건들을 AND 로 이은 것)]"""
    out = []
    for n in analyzer.walk(plan):
        rel = analyzer.qual_rel(n)
        if rel and n.get("Node Type") in _SCANS:
            conds = [n.get(k) for k in ("Index Cond", "Recheck Cond", "Filter") if n.get(k)]
            out.append((_full(rel), n, " AND ".join(conds)))
    return out


def _eq_range(cond: str) -> list:
    refs = analyzer.cond_refs(cond)
    eq = [c for _, c, op, is_eq in refs if is_eq or op == "="]
    rng = [c for _, c, op, _ in refs if op in ("<", ">", "<=", ">=") and c not in eq]
    return list(dict.fromkeys(eq + rng[:1]))


def _sort_keys(plan: dict) -> dict:
    """{스캔 노드 id: 정렬 컬럼} — 한 테이블을 읽어 바로 정렬하는 경우만."""
    out = {}
    for n in analyzer.walk(plan):
        if n.get("Node Type") in ("Sort", "Incremental Sort"):
            child = (n.get("Plans") or [{}])[0]
            while child.get("Node Type") in ("Gather", "Gather Merge", "Result") and child.get("Plans"):
                child = child["Plans"][0]
            if child.get("Node Type") in _SCANS:
                out[id(child)] = analyzer.sort_key_columns(n.get("Sort Key", []), child.get("Alias")) or []
    return out


def add_partial_candidates(queries: list, tables: dict) -> None:
    """조건이 고정된 쿼리(deleted_at IS NULL, active ...)에 partial 인덱스 후보를 더한다.
    조건 컬럼은 키에서 뺀다 — 그래야 ORDER BY ... LIMIT 이 인덱스 순서를 그대로 쓸 수 있음."""
    for q in queries:
        extra, sorts = [], _sort_keys(q["plan"])
        for rel, node, cond in scan_conditions(q["plan"]):
            t = tables.get(rel) or {}
            top = (t.get("root") or rel) if q["generic"] else rel
            cols_info = (tables.get(top) or t).get("columns") or {}
            keysets = [c["cols"] for c in q["cands"] if c["rel"] == top] + [_eq_range(cond)]
            used = {m.get("Index Name") for m in analyzer.walk(node)} - {None}
            for ix in t.get("indexes", []):      # 지금 타는 인덱스의 partial 판 (정렬을 인덱스가 대신하고 있을 수 있음)
                if len(used) == 1 and ix["name"].split(".")[-1] == sqlguard.quote_ident(next(iter(used))):
                    cols = existing_cols(ix) or []
                    keysets += [cols[:i] for i in range(1, len(cols) + 1)]
            if sorts.get(id(node)):
                eq = [c for _, c, op, is_eq in analyzer.cond_refs(cond) if is_eq or op == "="]
                keysets.append(list(dict.fromkeys(eq + sorts[id(node)])))
            for col, pred, _ in const_predicates(cond, cols_info):
                for keys in keysets:
                    keys = [c for c in keys if analyzer._col_name(c) != col and (
                        c.startswith("(") or analyzer._col_name(c) in cols_info)] or [col]
                    item = {"rel": top, "cols": keys, "pred": pred}
                    if item not in extra:
                        extra.append(item)
        q["cands"] += extra


_STAR = re.compile(r"(?:\b(?:SELECT|DISTINCT|ALL|RETURNING)|,|\.)\s*\*", re.I)


def needed_columns(sql: str, columns: dict) -> "list | None":
    """쿼리 본문에 이름이 나오는 이 테이블의 컬럼. * 가 있으면 None.
    (실행계획의 Output 은 안 쓰는 컬럼까지 나오는 경우가 있어 쓰지 않음)"""
    code = sqlguard.code_only(sql)
    if _STAR.search(code):
        return None
    words = {_fold(w) for w in re.findall(sqlguard._IDENT, code)}
    return [c for c in columns if c in words]


def include_for(keys, sqls: list, columns: dict) -> "list | None":
    """keys 인덱스에 더하면 테이블을 안 읽어도 되는 컬럼. 만들 가치가 없으면 None."""
    need = []
    for s in sqls:
        cols = needed_columns(s, columns)
        if cols is None:
            return None
        need += [c for c in cols if c not in need]
    inc = [c for c in need if c not in _names(k for k in keys if not k.startswith("("))]
    widths = [(columns[c] or {}).get("width") for c in inc]
    if not inc or len(inc) > MAX_INCLUDE_COLS or None in widths or sum(widths) > MAX_INCLUDE_WIDTH:
        return None
    return inc


def existing_cols(ix: dict) -> "list | None":
    """기존 인덱스의 키를 후보 컬럼 표기로. 표기할 수 없는 정렬 옵션이면 None."""
    out = []
    for k, o in zip(ix["keys"], ix["options"]):
        if o not in (0, 3) or (o == 3 and not _ONE_IDENT.match(k)):
            return None
        out.append(f"({k})" if not _ONE_IDENT.match(k) else sqlguard.unquote_ident(k) + (" DESC" if o == 3 else ""))
    return out


def pool_candidates(queries: list) -> list:
    """쿼리별 후보를 모은다. 한 후보가 다른 후보의 컬럼을 전부 포함하면 그 컬럼을 앞으로 옮긴 변형도 추가
    → (a, b) 와 (b) 가 있으면 (b, a) 하나로 둘 다 되는지 비교할 수 있음. 판단은 hypopg cost 로 한다."""
    pool = {}
    for q in queries:
        for c in q["cands"]:
            k = (c["rel"], tuple(c["cols"]), c.get("pred"))
            if k not in pool:
                # partial 후보는 도구가 더해 본 것이라 탈락해도 목록에 남기지 않는다(derived)
                pool[k] = {"rel": c["rel"], "cols": list(c["cols"]), "pred": c.get("pred"),
                           "derived": bool(c.get("pred")), "sources": []}
            pool[k]["sources"].append(q)
    for (rel, a, pred) in list(pool):
        for (rel2, b, pred2) in list(pool):
            if rel == rel2 and pred == pred2 and len(b) < len(a) and set(b) < set(a) and a[:len(b)] != b:
                cols = b + tuple(c for c in a if c not in b)
                if (rel, cols, pred) not in pool:
                    pool[(rel, cols, pred)] = {"rel": rel, "cols": list(cols), "pred": pred, "derived": True,
                                               "sources": pool[(rel, a, pred)]["sources"] + pool[(rel, b, pred)]["sources"]}
    out = list(pool.values())
    for c in out:
        c["include"] = []
        c["ddl"] = make_ddl(c["rel"], c["cols"], pred=c["pred"])
        c["weight"] = sum({id(q): q["total_ms"] for q in c["sources"]}.values())
    return sorted(out, key=lambda c: (-c["weight"], c["derived"], c["ddl"]))


# ---------------------------------------------------------------------------
# 묶기: 효과가 가장 큰 후보부터 하나씩 고르고, 고른 것이 있다고 보고 나머지를 다시 계산
# ---------------------------------------------------------------------------
def _uses(plan: dict, oid: str) -> bool:
    return any(str(n.get("Index Name", "")).startswith(f"<{oid}>") for n in analyzer.walk(plan))


def gains(before: dict, after: dict, base: dict, used: dict) -> dict:
    """{쿼리: 원래 cost 대비 추가 감소율} — 5% 미만이거나 그 인덱스를 안 쓰면 제외."""
    out = {}
    for q, cost in after.items():
        g = (before[q] - cost) / base[q] if base[q] > 0 else 0.0
        if used.get(q) and g >= MIN_GAIN:
            out[q] = g
    return out


def _absorbed(c: dict, others: list) -> bool:
    """c 가 다른 인덱스의 앞부분인가 — (a, b) 를 만들면 (a) 는 따로 만들지 않는다 (기존 인덱스와 비교할 때와 같은 기준)."""
    k = [_key(x) for x in c["cols"]]
    return any(o is not c and o.get("rel") == c.get("rel") and len(o["cols"]) > len(k)
               and (not o.get("pred") or o.get("pred") == c.get("pred"))
               and set(c.get("include") or ()) <= _names(o["cols"]) | set(o.get("include") or ())
               and _is_prefix(k, [_key(x) for x in o["cols"]]) for o in others)


def select_indexes(cands: list, base: dict, weight: dict, evaluate) -> list:
    """evaluate(고른 후보들, 새 후보) → ({쿼리: cost}, {쿼리: 새 후보를 썼는지}) 또는 None(만들 수 없음).
    반환: [{cand, before, after, gains, saved}] — DB 없이 테스트할 수 있게 계산만 분리."""
    chosen, cur, cache, left = [], dict(base), {}, list(cands)
    while left:
        best = None
        for c in left:
            touched = [p["cand"] for p in chosen if p["cand"]["table"] in c["related"]]
            stamp = len(touched)
            if c["ddl"] not in cache or cache[c["ddl"]][0] != stamp:
                cache[c["ddl"]] = (stamp, evaluate([p["cand"] for p in chosen], c))
            r = cache[c["ddl"]][1]
            if r is None:
                continue
            g = gains(cur, r[0], base, r[1])
            saved = sum(weight[q] * v for q, v in g.items())
            # 점수가 사실상 같으면 컬럼이 적은 쪽
            if g and (best is None or saved > best["saved"] * 1.001
                      or (saved > best["saved"] * 0.999 and len(c["cols"]) < len(best["cand"]["cols"]))):
                best = {"cand": c, "before": {q: cur[q] for q in g}, "after": {q: r[0][q] for q in g},
                        "gains": g, "saved": saved, "costs": r[0]}
        if best is None:
            break
        chosen.append(best)
        cur.update(best.pop("costs"))
        left = [c for c in left if c is not best["cand"] and not _absorbed(c, [best["cand"]])]
    return chosen


def prune(chosen: list, base: dict, cost_with) -> list:
    """먼저 고른 인덱스가 나중에 고른 것으로 대체되는지 확인. 빼도 모든 쿼리가 5% 미만으로만 나빠지면 제거."""
    keep = [p["cand"] for p in chosen]
    keep = [c for c in keep if not _absorbed(c, keep)]
    if len(keep) < 2:
        return keep
    full = cost_with(keep)
    for c in list(keep):
        rest = [k for k in keep if k is not c]
        if not rest:
            break
        cost = cost_with(rest)
        if all(cost[q] - full[q] < MIN_GAIN * base[q] for q in base if base[q] > 0):
            keep, full = rest, cost
    return keep


def refine_include(chosen: list, existing: list, base: dict, weight: dict, cost_with, variants) -> list:
    """INCLUDE 로 테이블 읽기를 없애면 원래 cost 의 5% 이상(그리고 MIN_INCLUDE_COST 이상) 더 줄어드는지 확인.
    chosen: 추천 후보들, existing: 지금 쓰이는 기존 인덱스(후보 형태), variants(c) → INCLUDE 를 붙인 후보들."""
    cur = cost_with(chosen)
    while cur is not None:
        best = None
        for c in chosen + existing:
            for v in variants(c):
                trial = [v if x is c else x for x in chosen] if any(x is c for x in chosen) else chosen + [v]
                cost = cost_with(trial)
                if cost is None:
                    continue
                score = sum(weight[q] * (cur[q] - cost[q]) / base[q] for q in base if base[q] > 0
                            and cur[q] - cost[q] >= max(MIN_GAIN * base[q], MIN_INCLUDE_COST))
                worse = any(cost[q] - cur[q] >= MIN_GAIN * base[q] for q in base if base[q] > 0)
                if score > 0 and not worse and (best is None or score > best[0]):
                    best = (score, trial, cost, c)
        if best is None:
            return chosen
        _, chosen, cur, done = best
        existing = [e for e in existing if e is not done]
    return chosen


def merge_static(cands: list) -> list:
    """hypopg 가 없을 때: 다른 후보의 앞부분인 후보만 합친다 (효과는 검증하지 못함)."""
    cands = [c for c in cands if not c["derived"]]
    out = []
    for c in sorted(cands, key=lambda c: -len(c["cols"])):
        k = [_key(x) for x in c["cols"]]
        host = next((o for o in out if o["rel"] == c["rel"] and _is_prefix(k, [_key(x) for x in o["cols"]])), None)
        if host:
            host["sources"] = host["sources"] + [q for q in c["sources"] if q not in host["sources"]]
        else:
            out.append(dict(c))
    for c in out:
        c["weight"] = sum({id(q): q["total_ms"] for q in c["sources"]}.values())
    return sorted(out, key=lambda c: (-c["weight"], c["ddl"]))


# ---------------------------------------------------------------------------
# 전체 실행
# ---------------------------------------------------------------------------
def _diagnose(dsn: str, ex: Explainer, rows: list) -> tuple:
    ok, skipped = [], []
    for rank, r in enumerate(rows, 1):
        r["rank"] = rank
        try:
            generic = has_params(r["query"])
            sql = sqlguard.single_statement(r["query"])
            fixed = fix_typed_params(sql, ex.version()) if generic else sql
            notes = query_notes(r["query"], fixed != sql)
            limited = infer_limit(fixed, r["rows"], r["calls"]) if "limit_param" in notes and r["rows"] is not None else None
            if limited:
                fixed = limited
                notes[notes.index("limit_param")] = "limit_inferred"
            fixed = compact_params(fixed)      # 계획에 나오는 $n 과 쿼리의 $n 을 같게
            q = {"sql": fixed, "generic": generic and has_params(fixed)}
            root = ex.run([q])[0][0]
        except (RuntimeError, ValueError) as e:
            skipped.append((r,) + _skip_reason(r, e))
            continue
        res = analyzer.analyze_plan(root, dsn=dsn, generic=q["generic"])
        q["param"] = generic          # LIMIT 만 $n 이었으면 지금은 값이 다 있지만 원래는 $n 쿼리
        extra = index_filter_candidates(root["Plan"])
        if extra:      # 카탈로그에 없는 컬럼(파싱 오인) 제거
            extra = analyzer.validate_candidates(extra, analyzer.catalog_columns(dsn, res["relations"]))
        r.update(q, res=res, plan=root["Plan"], cost=verifier.top_cost(root["Plan"]), notes=notes,
                 rels=[_full(x) for x in res["relations"]],
                 cands=[{"rel": _full(c["relation"]), "cols": c["columns"]} for c in res["index_candidates"]]
                 + [{"rel": _full(c.relation), "cols": c.columns} for c in extra])
        ok.append(r)
    return ok, skipped


def _with_include(keep: list, queries: list, tables: dict, base: dict, weight: dict, cost_with) -> list:
    def root(rel):
        return (tables.get(rel) or {}).get("root") or rel

    def variants(c):
        """c 에 INCLUDE 를 붙인 후보: 쿼리 하나씩, 그리고 c 를 쓸 만한 쿼리 전부를 합친 것."""
        t = tables.get(c["rel"]) or {}
        if c.get("include"):
            return []
        sqls = [q["sql"] for q in c["sources"]]
        sets = []
        for s in [[x] for x in sqls] + ([sqls] if len(sqls) > 1 else []):
            inc = include_for(c["cols"], s, t.get("columns") or {})
            if inc and inc not in sets and not covered_by(c["cols"], t.get("indexes", []), inc, c.get("pred")):
                sets.append(inc)
        return [dict(c, include=i, ddl=make_ddl(c["rel"], c["cols"], i, c.get("pred")), derived=True) for i in sets]

    existing = {}
    for q in queries:
        for rel, n, _ in scan_conditions(q["plan"]):
            names = {m.get("Index Name") for m in analyzer.walk(n)} - {None}
            if n["Node Type"] not in ("Index Scan", "Bitmap Heap Scan") or len(names) != 1:
                continue
            for ix in (tables.get(rel) or {}).get("indexes", []):
                cols = existing_cols(ix)
                if (ix["name"].split(".")[-1] == sqlguard.quote_ident(next(iter(names))) and cols and ix["plain"]
                        and ix["am"] == "btree" and not ix["predicate"] and root(rel) == rel):
                    e = existing.setdefault(ix["name"], {"rel": rel, "cols": cols, "pred": None, "include": [],
                                                         "derived": True, "sources": []})
                    e["sources"].append(q)
    for c in keep:      # 이 인덱스가 만들어진 이유와 상관없이 같은 테이블의 쿼리도 INCLUDE 대상으로 본다
        c["sources"] = c["sources"] + [q for q in queries if q not in c["sources"]
                                       and c["rel"] in {root(r) for r in q["rels"]} | set(q["rels"])]

    def cost(cs):
        try:
            return cost_with(cs)
        except (RuntimeError, ValueError):
            return None
    return refine_include(keep, list(existing.values()), base, weight, cost, variants)


def _recommend(ex: Explainer, queries: list, tables: dict) -> tuple:
    """(추천 목록, 제외된 후보 목록, 비교용 cost 함수)"""
    def root(rel):
        return (tables.get(rel) or {}).get("root") or rel

    excluded, cands, per_table = [], [], {}
    for c in pool_candidates(queries):
        by = covered_by(c["cols"], (tables.get(c["rel"]) or {}).get("indexes", []), pred=c["pred"])
        if by:
            if not c["derived"]:
                excluded.append({"ddl": c["ddl"], "reason": "existing_index", "detail": f"기존 인덱스 {by} 와 겹침"})
            continue
        c["table"] = root(c["rel"])
        per_table[c["table"]] = per_table.get(c["table"], 0) + 1
        if per_table[c["table"]] > MAX_CANDS_PER_TABLE:
            if not c["derived"]:
                excluded.append({"ddl": c["ddl"], "reason": "too_many", "detail":
                                 f"테이블당 후보 {MAX_CANDS_PER_TABLE}개를 넘어 비교하지 않음"})
            continue
        cands.append(c)
    if not ex.hypopg:
        return [{"cand": c, "gains": None, "saved": None} for c in merge_static(cands)], excluded, None

    by_id = {q["queryid"]: q for q in queries}
    touch = {q["queryid"]: {root(r) for r in q["rels"]} for q in queries}
    base = {i: q["cost"] for i, q in by_id.items()}
    weight = {i: q["total_ms"] for i, q in by_id.items()}
    for c in cands:
        c["qids"] = [i for i in by_id if c["table"] in touch[i]]
        c["related"] = {c["table"]}.union(*(touch[i] for i in c["qids"])) if c["qids"] else {c["table"]}
    failed = {}

    def evaluate(chosen, c):
        try:
            cost, used, _ = measure(ex, [by_id[i] for i in c["qids"]], [x["ddl"] for x in chosen] + [c["ddl"]])
        except (RuntimeError, ValueError) as e:
            failed[c["ddl"]] = _err(e)
            return None
        return cost, used

    def cost_with(cs, hide=None):
        return measure(ex, [by_id[i] for i in base], [x["ddl"] for x in cs], hide)[0]

    chosen = select_indexes(cands, base, weight, evaluate)
    keep = prune(chosen, base, cost_with)
    final = _with_include(keep, queries, tables, base, weight, cost_with)
    if final != keep or len(keep) < len(chosen):
        for c in final:
            c["table"] = root(c["rel"])
            c["qids"] = [i for i in by_id if c["table"] in touch[i]]
            c["related"] = {c["table"]}.union(*(touch[i] for i in c["qids"])) if c["qids"] else {c["table"]}
        keep = final
        chosen = select_indexes(keep, base, weight, evaluate)     # 줄어든 구성으로 쿼리별 효과 다시 계산
    if base:
        cost, _, each = measure(ex, list(by_id.values()), [p["cand"]["ddl"] for p in chosen])
        for i, q in by_id.items():
            q["cost_after"] = cost[i]
            for s in q["skew"]:
                if s["by_value"]:
                    s["by_value"]["common_cost_after"], s["by_value"]["rare_cost_after"] = each[i]
    picked = [(p["cand"]["rel"], {analyzer._col_name(x) for x in p["cand"]["cols"]}) for p in chosen]
    for c in cands:
        if c["derived"] or any(p["cand"] is c for p in chosen):
            continue
        if c["ddl"] in failed:
            excluded.append({"ddl": c["ddl"], "reason": "error", "detail": f"가상 인덱스를 만들 수 없음: {failed[c['ddl']]}"})
        elif any(r == c["rel"] and {analyzer._col_name(x) for x in c["cols"]} <= cols for r, cols in picked):
            excluded.append({"ddl": c["ddl"], "reason": "merged", "detail": "같은 컬럼을 가진 추천 인덱스 하나로 묶음"})
        else:
            excluded.append({"ddl": c["ddl"], "reason": "no_gain",
                             "detail": "플래너가 쓰지 않거나, 추천 인덱스가 있으면 추가 효과가 5% 미만"})
    for p, size in zip(chosen, ex.index_sizes([p["cand"]["ddl"] for p in chosen])):
        p["size"] = size
    return chosen, excluded, cost_with


def run(dsn: str, db: "str | None" = None, top: int = 20, sort: str = "total", min_calls: int = 10,
        search_path: "str | None" = None, write_cost_us: "float | None" = None, others: "list | None" = None,
        source: "dict | None" = None) -> dict:
    """others: 같은 클러스터의 나머지 노드 DSN (미사용 인덱스 판정에만 씀)
    source: pg_stat_statements 대신 진단할 쿼리 (fetch_top 과 같은 모양). planlog 가 로그의 쿼리를 넘긴다"""
    write_cost_us = WRITE_COST_US if write_cost_us is None else write_cost_us
    info = server_info(dsn)
    target = db or info["db"]
    tdsn = db_dsn(dsn, target) if target != info["db"] else dsn
    data = source or fetch_top(dsn, target, top, sort, min_calls)
    hypo = verifier.hypopg_schema(tdsn)
    ex = Explainer(tdsn, search_path, hypo)
    ok, skipped = _diagnose(tdsn, ex, data["rows"])
    tables = fetch_tables(tdsn, sorted({r for q in ok for r in q["rels"]} | {c["rel"] for q in ok for c in q["cands"]}))
    find_skew(tdsn, ok, tables)
    apply_values(tdsn, ex, ok)
    lift_partitions(ok, tables)
    missing = {c["rel"] for q in ok for c in q["cands"]} - set(tables)
    tables.update(fetch_tables(tdsn, sorted(missing)))
    add_partial_candidates(ok, tables)
    recs, excluded, cost_with = _recommend(ex, ok, tables)
    chosen = [p["cand"] for p in recs]
    if hypo:
        suggest_rare_partial(ex, ok, chosen, tables)
        advanced.brin_alternative(ex, ok, chosen, tables)
    special = advanced.special_indexes(ex, ok, tables)
    partitions = advanced.partition_candidates(tdsn, ok, tables, advanced.fetch_deletes(dsn, target)) if ok else []
    statistics = suggest_statistics(tdsn, ok)
    writes = fetch_writes(dsn, tdsn, target, search_path) if ok else {}
    for p in recs:
        t = tables.get(p["cand"]["rel"]) or {}
        # 파티션 1개에만 거는 인덱스도 테이블 전체 쓰기로 계산 (부담을 크게 잡는 쪽)
        p["write_rows"] = index_write_rows(p["cand"]["cols"] + p["cand"].get("include", []), writes.get(t.get("root"), []), t.get("hot_ratio") or 0)
        p["write_ms"] = p["write_rows"] * write_cost_us / 1000
        p["net"] = None if p["saved"] is None else p["saved"] - p["write_ms"]
    if hypo:
        recs.sort(key=lambda p: (-p["net"], p["cand"]["ddl"]))

    diagnosed_ms = sum(q["total_ms"] for q in ok)
    helps = {}
    indexes = []
    for n, p in enumerate(recs, 1):
        c = p["cand"]
        t = tables.get(c["rel"]) or {}
        ids = sorted(p["gains"], key=lambda i: -p["gains"][i] * next(q["total_ms"] for q in ok if q["queryid"] == i)) \
            if p["gains"] is not None else [q["queryid"] for q in ok if q in c["sources"]]
        by = {q["queryid"]: q for q in ok}
        for i in ids:
            helps.setdefault(i, []).append(n)
        indexes.append({
            "priority": n, "table": c["rel"], "columns": c["cols"], "include": c.get("include", []),
            "predicate": c.get("pred"), "ddl": c["ddl"] + ";",
            # 파티션 부모 테이블에는 CONCURRENTLY 를 쓸 수 없음
            "ddl_concurrently": None if t.get("partitioned")
            else c["ddl"].replace("CREATE INDEX ON", "CREATE INDEX CONCURRENTLY ON", 1) + ";",
            "verified": p["gains"] is not None,
            "estimated_saved_ms": None if p["saved"] is None else round(p["saved"], 1),
            "estimated_saved_pct": None if p["saved"] is None or not diagnosed_ms
            else round(p["saved"] / diagnosed_ms * 100, 1),
            "write_rows": p["write_rows"], "estimated_write_ms": round(p["write_ms"], 1),
            "estimated_net_ms": None if p["net"] is None else round(p["net"], 1),
            "estimated_size_bytes": p.get("size"), "existing_index_count": len(t.get("indexes", [])),
            "total_calls": sum(by[i]["calls"] for i in ids),
            "queries": [{"queryid": i, "rank": by[i]["rank"], "calls": by[i]["calls"],
                         "cost_before": p["before"][i] if p["gains"] is not None else by[i]["cost"],
                         "cost_after": p["after"][i] if p["gains"] is not None else None,
                         "improvement_pct": round(p["gains"][i] * 100, 1) if p["gains"] is not None else None,
                         "estimated_saved_ms": round(p["gains"][i] * by[i]["total_ms"], 1)
                         if p["gains"] is not None else None} for i in ids],
            "replaces_existing": replaceable(c["cols"], t.get("indexes", []), c.get("include", []), c.get("pred")),
            "invalid_existing": invalid_same(c["cols"], t.get("indexes", [])),
            "brin_alternative": c.get("brin"),
        })

    cleanup = plan_cleanup(tdsn, ex, indexes, chosen, cost_with, {q["queryid"]: q["cost"] for q in ok}, tables,
                           writes, write_cost_us, [db_dsn(nodes.node_dsn(dsn, o), target) for o in others or []]) \
        if ok else {"items": [], "stats_since": None, "ha": False, "nodes": [], "nodes_missing": 0}

    def stat(r):
        return {"queryid": r["queryid"], "rank": r["rank"], "query": r["query"], "calls": r["calls"],
                "total_ms": round(r["total_ms"], 3), "mean_ms": round(r["mean_ms"], 3), "rows": r["rows"],
                "shared_blks_hit": r["shared_blks_hit"], "shared_blks_read": r["shared_blks_read"],
                "temp_blks_written": r["temp_blks_written"]}

    limits = ["estimate_only", "write_cost"]
    if any(q["generic"] for q in ok):
        limits.insert(0, "generic_plan")
    return {
        "schema_version": SCHEMA_VERSION, "command": "workload", "rules": rules.loaded,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "database": target, "server_version": info["version"], "server_version_num": info["num"],
        "stats_since": data["stats_since"],
        "options": {"top": top, "sort": sort, "min_calls": min_calls, "search_path": search_path,
                    "write_cost_us": write_cost_us},
        "summary": {
            "queries": len(data["rows"]), "diagnosed": len(ok), "skipped": len(skipped),
            "db_total_ms": round(data["db_total_ms"], 3), "diagnosed_total_ms": round(diagnosed_ms, 3),
            "hidden_statements": data["hidden"], "system_queries_excluded": data["system"],
            "hypopg": bool(hypo)},
        "indexes": indexes,
        "cleanup": cleanup,
        "statistics": statistics,
        "special_indexes": special,
        "partitioning": partitions,
        "queries": [dict(stat(q), plan_type="generic" if q["param"] else "literal",
                         cost=q["cost"], cost_after=q.get("cost_after", q["cost"] if hypo else None),
                         tables=q["rels"], findings=q["res"]["findings"], index_priorities=helps.get(q["queryid"], []),
                         skew=q["skew"], notes=[{"code": n, "message": NOTES[n]} for n in q["notes"]]) for q in ok],
        "skipped": [dict(stat(r), reason=code, message=msg) for r, code, msg in skipped],
        "excluded_candidates": excluded,
        "limits": [{"code": k, "message": LIMITS[k]} for k in limits],
    }


# ---------------------------------------------------------------------------
# 출력
# ---------------------------------------------------------------------------
def _dur(ms: float) -> str:
    if ms >= 3600000:
        return f"{ms / 3600000:,.1f}시간"
    if ms >= 60000:
        return f"{ms / 60000:,.1f}분"
    return f"{ms / 1000:,.1f}초" if ms >= 1000 else f"{ms:.2f}ms" if 0 < ms < 1 else f"{ms:,.1f}ms"


def local_time(iso: str) -> str:
    """ISO 8601(UTC) → 이 컴퓨터의 시간대로."""
    return from_iso(iso).astimezone().strftime("%Y-%m-%d %H:%M")


def _size(b: int) -> str:
    for unit in ("B", "kB", "MB", "GB"):
        if b < 1024 or unit == "GB":
            return f"{b:,.0f} {unit}" if unit != "GB" else f"{b:,.1f} GB"
        b /= 1024
    return ""


def _one_line(sql: str, width: int = 150) -> str:
    s = " ".join(sql.split())
    return s if len(s) <= width else s[:width - 3] + "..."


def format_report(r: dict) -> str:
    s, o = r["summary"], r["options"]
    share = f" (DB 전체 실행시간의 {s['diagnosed_total_ms'] / s['db_total_ms'] * 100:.0f}%)" if s["db_total_ms"] else ""
    L = [f"=== 워크로드 진단: {r['database']} (PostgreSQL {r['server_version']}) ===",
         f"  {SORT_LABEL[o['sort']]} 상위 {o['top']}개, 호출 {o['min_calls']}회 이상 / 통계 시작 {r['stats_since'] or '불명'}",
         f"  진단 {s['diagnosed']}개{share}, 건너뜀 {s['skipped']}개"]
    if s["hidden_statements"]:
        L.append(f"  ⚠ 권한이 없어 안 보이는 쿼리 {s['hidden_statements']}개 — GRANT pg_read_all_stats TO <접속 계정>;")
    if not s["hypopg"]:
        L.append("  ⚠ hypopg 없음 — 아래 인덱스는 효과를 검증하지 못한 후보. CREATE EXTENSION hypopg; 후 다시 실행 권장")
    if not s["queries"]:
        L.append("  조건에 맞는 쿼리가 없음 — --min-calls 를 낮추거나 --db 를 확인")

    L += ["", "=== 추천 인덱스 (우선순위) ==="]
    if not r["indexes"]:
        L.append("  추천할 인덱스 없음")
    for x in r["indexes"]:
        L.append(f"  {x['priority']}. {x['ddl']}")
        if x["verified"]:
            L.append(f"      추정 절감 {_dur(x['estimated_saved_ms'])} (진단한 쿼리 총시간의 {x['estimated_saved_pct']}%), "
                     f"도움 되는 쿼리 {len(x['queries'])}개")
            for q in x["queries"]:
                L.append(f"      - #{q['rank']} 호출 {q['calls']:,}회, cost {q['cost_before']:,.0f} → {q['cost_after']:,.0f} "
                         f"({q['improvement_pct']:.1f}%p 감소)")
            if x["write_rows"]:
                L.append(f"      쓰기 {x['write_rows']:,}행 → 추정 부담 {_dur(x['estimated_write_ms'])}, "
                         f"빼고 나면 {'-' if x['estimated_net_ms'] < 0 else ''}{_dur(abs(x['estimated_net_ms']))}")
            if x["estimated_net_ms"] <= 0:
                L.append("      ⚠ 쓰기 부담이 조회 절감보다 큼 — 만들기 전에 꼭 필요한지 검토"
                         + (" (아래 기존 인덱스를 대신하면 늘어나는 부담은 대부분 상쇄됨)" if x["replaces_existing"] else ""))
            if x["estimated_saved_pct"] < 1:
                L.append("      효과가 작음 — 전체의 1% 미만이라 급하지 않음")
            L.append("      예상 크기 " + (f"최대 약 {_size(x['estimated_size_bytes'])}" if x["estimated_size_bytes"] is not None
                                       else "알 수 없음") + f", 이 테이블의 기존 인덱스 {x['existing_index_count']}개")
        else:
            L.append("      미검증 후보 / 관련 쿼리 " + ", ".join(f"#{q['rank']}" for q in x["queries"]))
        if x["replaces_existing"]:
            L.append(f"      기존 {', '.join(x['replaces_existing'])} 는 이 인덱스로 대체될 수 있음 (생성 후 사용 여부를 보고 판단)")
        b = x.get("brin_alternative")
        if b:
            L.append(f"      대안: {b['ddl']}")
            L.append(f"        테이블이 이 컬럼 순서대로 쌓여 있어 BRIN 으로도 됨 (플래너 추정으로 B-tree 효과의 {b['benefit_kept_pct']}%, 실제는 대체로 더 나음). "
                     f"크기 {_size(b['estimated_size_bytes']) if b['estimated_size_bytes'] else '알 수 없음'}, 쓰기 부담도 거의 없음. "
                     "지난 행을 고치거나 순서가 섞이면 효과가 떨어짐")
        if x["invalid_existing"]:
            L.append(f"      ⚠ 같은 키의 INVALID 인덱스 {', '.join(x['invalid_existing'])} 있음 — 새로 만들기 전에 정리")
        if x["ddl_concurrently"] is None:
            L.append("      파티션 부모 테이블 — CONCURRENTLY 불가. 운영 중이면 파티션별로 먼저 만들고 ATTACH")
    if any(x["ddl_concurrently"] for x in r["indexes"]):
        L.append("  ※ 운영 중에는 CREATE INDEX CONCURRENTLY 사용. pgplanwise 는 추천만 하고 실행하지 않음")

    if r["cleanup"]["items"]:
        L += ["", f"=== 기존 인덱스 정리 후보 (사용 통계 시작 {r['cleanup']['stats_since'] or '불명'}) ==="]
        for x in r["cleanup"]["items"]:
            by = f" ({x['covered_by']})" if x["covered_by"] else ""
            L.append(f"  - {x['ddl']}")
            L.append(f"      {', '.join(CLEANUP_LABEL[c] for c in x['reasons'])}{by} / {_size(x['size_bytes'])}, "
                     f"사용 {x['idx_scan']:,}회"
                     + (f", 줄어드는 쓰기 부담 {_dur(x['estimated_write_saved_ms'])}" if x["write_rows"] else ""))
            L.append(f"      정의: {x['definition']}")
            if not x["workload_checked"] and x["reasons"] != ["invalid"]:
                L.append("      ⚠ 진단한 쿼리에 영향이 없는지 확인하지 못함 (hypopg 1.4 이상 필요)")
        L.append("  ※ 추천 인덱스를 먼저 만들고 확인한 뒤 지울 것. 진단한 쿼리 기준이라 월말 배치 등 목록에 없는 쿼리는 따로 확인")
        if s["skipped"]:
            L.append(f"  ⚠ 건너뛴 쿼리 {s['skipped']}개가 이 인덱스를 쓰는지는 확인하지 못함 — 사용 횟수를 함께 볼 것")
        L.append("  ※ 진단한 쿼리의 테이블만 봄. DB 전체는 pgplanwise.py index-check")
        if r["cleanup"]["ha"]:
            L.append("  " + nodes.note(dict(r["cleanup"], missing=r["cleanup"]["nodes_missing"],
                                            complete=not r["cleanup"]["nodes_missing"])))
            for n in r["cleanup"]["nodes"]:
                L.append(f"      {n['node']} ({'스탠바이' if n['standby'] else '프라이머리'}), 통계 시작 {n['stats_since'] or '불명'}")

    L += advanced.format_lines(r["special_indexes"], r["partitioning"])
    if r["statistics"]:
        L += ["", "=== 확장 통계 추천 (CREATE STATISTICS) ==="]
        for x in r["statistics"]:
            L.append(f"  - {x['ddl']}  {x['analyze']}")
            L.append(f"      {x['message']} (표본 확인 {x['correlation_pct']:.0f}%)")
            for q in x["queries"]:
                L.append(f"      - #{q['rank']} 추정 {q['estimated_rows']:,}행, 실제 호출당 {q['actual_rows']:,.0f}행")
        L.append("  ※ 행 수 추정을 바로잡는 것이라 계획이 꼭 바뀌지는 않음. 만든 뒤 ANALYZE 하고 EXPLAIN 으로 확인")

    L += ["", "=== 쿼리별 진단 ==="]
    for q in r["queries"]:
        L += [f"#{q['rank']} 총 {_dur(q['total_ms'])} / 호출 {q['calls']:,}회 / 평균 {_dur(q['mean_ms'])}  [queryid {q['queryid']}]",
              f"    {_one_line(q['query'])}"]
        for f in q["findings"]:
            rel = f" @{f['relation']}" if f["relation"] else ""
            L.append(f"    {analyzer.SEV.get(f['severity'], '[  ]')} {f['rule']}{rel}: {f['message']}")
            if f["rule"] != "seq_scan_inefficient":        # 전체 스캔의 조치는 위의 추천 인덱스
                L.append(f"         → {f['suggestion']}")
        if not q["findings"]:
            L.append("    규칙 기준 특이사항 없음")
        if q["index_priorities"]:
            L.append("    → 추천 인덱스 " + ", ".join(f"{n}번" for n in q["index_priorities"])
                     + (f" 적용 시 cost {q['cost']:,.0f} → {q['cost_after']:,.0f}" if q["cost_after"] is not None else ""))
        for n in q["skew"] + q["notes"]:
            L.append(f"    ※ {n['message']}")
            v = n.get("by_value")
            if v:
                def arrow(a, b):
                    return f"cost {a:,.0f}" + (f" → {b:,.0f}" if b is not None and abs(a - b) >= 1 else "")
                L.append(f"      흔한 값이면 {arrow(v['common_cost'], v['common_cost_after'])}, "
                         f"드문 값이면 {arrow(v['rare_cost'], v['rare_cost_after'])}")
                L.append(f"      흔한 값 조회 비율을 {v['common_share_pct']:.0f}% 로 보고 점수에 반영 ("
                         + ("호출당 반환 행 수로 계산" if v["basis"] == "rows" else "알 수 없어 값의 빈도와 같다고 가정") + ")")
            p = n.get("partial_index")
            if p:
                L.append(f"      드문 값만 담는 인덱스 (점수 미포함): {p['ddl_template']}")
                L.append(f"      가장 드문 값으로 확인하니 cost {p['cost_before']:,.0f} → {p['cost_after']:,.0f}"
                         + (f", 최대 약 {_size(p['estimated_size_bytes'])}" if p["estimated_size_bytes"] is not None else ""))
    if not r["queries"]:
        L.append("  진단한 쿼리 없음")

    if r["skipped"]:
        L += ["", "=== 건너뛴 쿼리 ==="]
        for q in r["skipped"]:
            L += [f"#{q['rank']} 총 {_dur(q['total_ms'])} / 호출 {q['calls']:,}회  [queryid {q['queryid']}]",
                  f"    {_one_line(q['query'])}", f"    이유: {q['message']}"]
    if r["excluded_candidates"]:
        L += ["", "=== 추천에서 뺀 후보 ==="]
        L += [f"  {c['ddl']}\n      {c['detail']}" for c in r["excluded_candidates"]]
    L += ["", "=== 한계 ==="] + [f"  - {x['message']}" for x in r["limits"]]
    return "\n".join(L)


import advanced  # noqa: E402  (advanced 가 이 모듈의 함수를 쓰므로 정의가 끝난 뒤에 불러온다)
