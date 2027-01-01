#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgtune
"""
workload.py  —  느린 쿼리 Top N 일괄 진단  [naturalTuna]

  pg_stat_statements 상위 N개 → 쿼리마다 EXPLAIN + 규칙 진단 → 인덱스 후보를 모아
  hypopg 로 "관련 쿼리 전체" 에 대해 비교 → 여러 쿼리에 도움 되는 인덱스를 우선순위로 추천

  - 전부 READ ONLY 트랜잭션 + ROLLBACK, EXPLAIN 만 사용 (ANALYZE 없음 = 쿼리를 실행하지 않음)
  - $1 이 있는 쿼리는 EXPLAIN (GENERIC_PLAN) 으로 진단 (PG16+). PG15 이하는 건너뛰고 이유를 표시
  - 추천 SQL 은 출력만 한다. 실행하지 않음

  JSON 형식: docs/workload_json.md (바꿀 때 SCHEMA_VERSION 과 문서를 같이 수정)
"""

from __future__ import annotations
import json
import re
import uuid
from datetime import datetime, timezone

import analyzer
import pgexec
import sqlguard
import verifier

SCHEMA_VERSION = 1
MIN_GAIN = 0.05            # 원래 cost 의 5% 이상 줄어야 "도움 되는 쿼리" 로 센다
WRITE_COST_US = 10.0       # 인덱스 1개가 쓰기 1행에 더하는 시간 가정. 실측(PG18, 전부 캐시)은 0.6 ~ 3us, 디스크 I/O 를 감안해 넉넉히
MAX_CANDS_PER_TABLE = 30   # 테이블당 hypopg 로 비교할 후보 수 상한
GENERIC_PLAN_MIN = 160000

SORTS = {"total": "total_ms", "mean": "total_ms / greatest(calls, 1)", "calls": "calls"}
SORT_LABEL = {"total": "총 실행시간", "mean": "평균 실행시간", "calls": "호출 수"}

LIMITS = {
    "generic_plan": "$n 쿼리는 값을 모르는 일반 계획으로 진단 — 값 쏠림(특정 값만 아주 적거나 많은 경우)이 반영되지 않음. "
                    "쏠림이 큰 = 조건은 쿼리별로 따로 표시",
    "estimate_only": "쿼리를 실행하지 않음 — 실제 실행시간이 아니라 플래너 cost(추정) 비교. "
                     "절감 시간은 총 실행시간 × cost 감소율로 계산한 추정치",
    "write_cost": "쓰기 부담은 pg_stat_statements 에 남은 쓰기 행 수 × 행당 가정 시간(--write-cost-us)으로 계산한 추정치. "
                  "DELETE, VACUUM, WAL 증가와 WITH / 트리거 / 함수 안의 쓰기는 포함하지 않음",
}
NOTES = {
    "in_list_squashed": "IN 목록이 하나로 합쳐져 저장됨(PG18+) — 목록 길이가 반영되지 않아 cost 가 실제보다 낮을 수 있음",
    "limit_param": "LIMIT 값이 $n — 플래너가 전체 행의 10% 를 읽는다고 가정함",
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


def server_info(dsn: str) -> dict:
    out = pgexec.run_psql(dsn, "SELECT json_build_object('db', current_database(), "
                               "'num', current_setting('server_version_num')::int, "
                               "'version', current_setting('server_version'));")
    return json.loads(out)


# 모니터링 도구 / pgtune 자신의 카탈로그 조회는 Top N 자리를 차지하지 않게 뺀다
_SYSTEM = re.compile(r"\b(pg_catalog|information_schema|hypopg\w*|pg_stat\w*|pg_class|pg_index|pg_indexes|pg_database|"
                     r"pg_settings|pg_namespace|pg_attribute|pg_extension|pg_locks|pg_proc|pg_roles|pg_type)\b", re.I)
_SESSION_FN = re.compile(r"\b(set_config|current_setting|current_database|current_schema|version|pg_backend_pid|"
                         r"pg_is_in_recovery)\s*\(", re.I)
_TARGET = {"SELECT", "WITH", "INSERT", "UPDATE", "DELETE", "MERGE", "VALUES", "TABLE"}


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
        raise RuntimeError("pg_stat_statements 가 접속한 DB 에 없음 — 접속 DB 에서 "
                           "CREATE EXTENSION pg_stat_statements; (shared_preload_libraries 등록과 재시작도 필요)")
    view = f"{sqlguard.quote_ident(sch)}.pg_stat_statements"
    sql = f"""
WITH s AS (
  SELECT s.queryid, s.query, s.calls, s.total_exec_time, s.rows, s.shared_blks_hit, s.shared_blks_read, s.temp_blks_written
  FROM {view} s JOIN pg_database d ON d.oid = s.dbid WHERE d.datname = :'pgtune_db'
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
     SELECT * FROM g WHERE calls >= :pgtune_min ORDER BY {SORTS[sort]} DESC, queryid LIMIT :pgtune_lim) t));
"""
    try:
        data = json.loads(pgexec.run_psql(dsn, sql, {"pgtune_db": db, "pgtune_min": int(min_calls),
                                                     "pgtune_lim": max(top * 10, 500)}))
    except RuntimeError as e:
        if "total_exec_time" in str(e):
            raise RuntimeError("pg_stat_statements 버전이 오래됨 — ALTER EXTENSION pg_stat_statements UPDATE; 후 다시 실행")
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
        raise RuntimeError("다른 계정의 쿼리가 보이지 않음 — GRANT pg_read_all_stats TO <접속 계정>; 이 필요")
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


def parse_write(sql: str) -> dict | None:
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
  FROM json_to_recordset(:'pgtune_w'::json) r(i int, schema name, rel name)) t WHERE root IS NOT NULL;
"""


def fetch_writes(dsn: str, tdsn: str, db: str, search_path: str | None) -> dict:
    """{최상위 테이블: [{kind, rows, set_cols}]}"""
    sch = verifier.run_sql(dsn, "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
                                "WHERE e.extname = 'pg_stat_statements';").strip()
    rows = json.loads(pgexec.run_psql(dsn, f"""
SELECT coalesce(json_agg(t), '[]') FROM (
  SELECT min(query) AS query, sum(rows)::bigint AS rows
  FROM {sqlguard.quote_ident(sch)}.pg_stat_statements s JOIN pg_database d ON d.oid = s.dbid
  WHERE d.datname = :'pgtune_db' AND queryid IS NOT NULL AND query ~* '\\m(insert|update|merge|copy)\\M'
  GROUP BY queryid HAVING sum(rows) > 0) t;""", {"pgtune_db": db}))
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
    variables = {"pgtune_w": json.dumps([{"i": i, "schema": s, "rel": r} for (s, r), i in names.items()])}
    pre = ""
    if search_path:
        variables["pgtune_sp"] = search_path
        pre = "SELECT set_config('search_path', :'pgtune_sp', false) \\g /dev/null\n"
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
         'nulls', s.null_frac, 'freqs', s.most_common_freqs)), '[]')
FROM json_to_recordset(:'pgtune_c'::json) r(rel text, col name)
JOIN pg_class c ON c.oid = to_regclass(r.rel) JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_stats s ON s.schemaname = n.nspname AND s.tablename = c.relname AND s.attname = r.col
               AND s.inherited = (c.relkind = 'p');
"""


def skew_of(nd: float, nulls: float, freqs: list | None) -> dict | None:
    """{kind, avg, rare, common} (0 ~ 1). rare: 평균으로는 흔해 보이지만 드문 값이 있음 / common: 그 반대."""
    if not freqs or not nd or nd < 2:
        return None
    avg = (1 - nulls) / nd
    rare = min(freqs)
    left = nd - len(freqs)
    if left >= 1:
        rare = min(rare, max(1 - nulls - sum(freqs), 0) / left)
    common = max(freqs)
    if avg >= 0.05 and rare <= avg / 10:
        return {"kind": "rare", "avg": avg, "rare": rare, "common": common}
    if common >= 0.1 and common >= avg * 10:
        return {"kind": "common", "avg": avg, "rare": rare, "common": common}
    return None


def param_equalities(plan: dict) -> list:
    """[(테이블, 컬럼, 전체 스캔인지)] — 컬럼 = $n 조건만."""
    out = []
    for n in analyzer.walk(plan):
        rel = analyzer.qual_rel(n)
        if not rel or n.get("Node Type") == "ModifyTable":
            continue
        for key in ("Filter", "Index Cond", "Recheck Cond"):
            cond = analyzer.normalize_cond(n.get(key))
            for m in analyzer._COLREF.finditer(cond):
                if m.group(3) == "=" and re.match(r"(?:ANY\s*\(.*?)?\$\d", cond[m.end(3):].lstrip()):
                    item = (_full(rel), sqlguard.unquote_ident(m.group(2)), n["Node Type"] == "Seq Scan")
                    if item not in out:
                        out.append(item)
    return out


def _pct(v: float) -> str:
    p = v * 100
    return "0.01% 미만" if p < 0.01 else f"{p:.2g}%" if p < 10 else f"{p:.0f}%"


def find_skew(dsn: str, queries: list, tables: dict) -> None:
    """queries[*]['skew'] 를 채운다. 실제 값은 내보내지 않고 비율만 쓴다."""
    eqs = {id(q): param_equalities(q["plan"]) if q["generic"] else [] for q in queries}
    pairs = sorted({(r, c) for v in eqs.values() for r, c, _ in v})
    stats = {}
    if pairs:
        for s in json.loads(pgexec.run_psql(dsn, STATS_Q, {"pgtune_c": json.dumps(
                [{"rel": r, "col": c} for r, c in pairs])})):
            stats[(s["rel"], s["col"])] = skew_of(s["nd"], s["nulls"], s["freqs"])
    for q in queries:
        q["skew"], seen = [], set()
        for rel, col, seq in eqs[id(q)]:
            k = stats.get((rel, col))
            root = (tables.get(rel) or {}).get("root") or rel
            # 드문 값 문제는 지금 전체 스캔일 때만 의미가 있음. 파티션은 부모 기준으로 한 번만
            if not k or (k["kind"] == "rare" and not seq) or (root, col) in seen:
                continue
            seen.add((root, col))
            if k["kind"] == "rare":
                msg = (f"{col} 은 값 쏠림이 심함 — 일반 계획은 {_pct(k['avg'])} 로 보지만 드문 값은 {_pct(k['rare'])}. "
                       f"드문 값을 주로 조회하면 인덱스가 유리할 수 있음 (그 값만 담는 partial 인덱스 포함)")
            else:
                msg = (f"{col} 은 값 쏠림이 심함 — 일반 계획은 {_pct(k['avg'])} 로 보지만 가장 흔한 값은 {_pct(k['common'])}. "
                       f"흔한 값으로 조회하면 인덱스 효과가 추정보다 작을 수 있음")
            q["skew"].append({"table": root, "column": col, "kind": k["kind"],
                              "assumed_pct": round(k["avg"] * 100, 4), "rarest_pct": round(k["rare"] * 100, 4),
                              "commonest_pct": round(k["common"] * 100, 4),
                              "message": msg + ". 실제 값으로 tune --sql 확인 권장"})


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


def _sub_code(rx, repl, sql: str) -> str:
    """주석 / 문자열 밖에서만 치환 (code_only 는 원문과 길이가 같음)."""
    out, pos = [], 0
    for m in rx.finditer(sqlguard.code_only(sql)):
        out += [sql[pos:m.start()], repl(m)]
        pos = m.end()
    return "".join(out) + sql[pos:]


def fix_typed_params(sql: str) -> str:
    """date '2024-01-01' 은 pg_stat_statements 에 'date $1' 로 남는데 이 형태는 문법 오류
    → CAST($1 AS date). extract(year FROM x) 도 같은 이유로 함수 호출 형태로 바꾼다."""
    def typed(m):
        if m.group("iv"):
            return f"CAST({m.group('ivp')} AS interval{m.group('fld') or ''})"
        return f"CAST({m.group('p')} AS {m.group('ty')})"
    sql = _sub_code(_TYPED, typed, sql)
    return _sub_code(_EXTRACT, lambda m: f"pg_catalog.extract({m.group(1)},", sql)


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
class Explainer:
    """여러 쿼리를 한 세션(READ ONLY + ROLLBACK)에서 EXPLAIN. 가상 인덱스를 얹어서도 실행."""

    def __init__(self, dsn: str, search_path: str | None = None, hypopg: str | None = None):
        self.dsn, self.search_path = dsn, search_path
        self.hypopg = sqlguard.quote_ident(hypopg) if hypopg else None

    def run(self, queries: list, ddls: list | None = None) -> tuple:
        """queries: [{sql, generic}] → ([root...], [가상 인덱스 oid...])"""
        mark = "__PGT_" + uuid.uuid4().hex
        variables, body = {}, []
        # DSN 에 options= 가 있으면 PGOPTIONS 의 timeout 이 무시되므로 세션에서 다시 지정
        for i, (name, val) in enumerate((("statement_timeout", pgexec.STATEMENT_TIMEOUT),
                                         ("lock_timeout", pgexec.LOCK_TIMEOUT), ("search_path", self.search_path))):
            if val:
                variables[f"pgtune_s{i}"] = val
                body.append(f"SELECT set_config('{name}', :'pgtune_s{i}', true);")
        if ddls:
            body.append(f"SELECT {self.hypopg}.hypopg_reset();")
        for i, d in enumerate(ddls or []):
            variables[f"pgtune_d{i}"] = sqlguard.index_ddl(d)
            body += [f"SELECT '{mark}';", f"SELECT indexrelid FROM {self.hypopg}.hypopg_create_index(:'pgtune_d{i}');"]
        for q in queries:
            opts = "GENERIC_PLAN, " if q["generic"] else ""
            # 쿼리가 -- 주석으로 끝나도 ';' 가 먹히지 않게 줄바꿈
            body += [f"SELECT '{mark}';",
                     f"EXPLAIN ({opts}VERBOSE, SETTINGS, FORMAT JSON) {sqlguard.single_statement(q['sql'])}\n;"]
        if ddls:
            body += [f"SELECT '{mark}';", f"SELECT {self.hypopg}.hypopg_reset();"]
        out = pgexec.run_psql(self.dsn, pgexec.wrap_tx("\n".join(body), readonly=True), variables)
        parts = out.split(mark)[1:]
        n = len(ddls or [])
        return ([json.loads(p[p.index("["):p.rindex("]") + 1])[0] for p in parts[n:n + len(queries)]],
                [p.strip() for p in parts[:n]])


    def index_sizes(self, ddls: list) -> list:
        """가상 인덱스 예상 크기(bytes). 계산할 수 없으면 None."""
        mark, out = "__PGT_" + uuid.uuid4().hex, []
        for d in ddls:
            try:
                txt = pgexec.run_psql(self.dsn, pgexec.wrap_tx(
                    f"SELECT '{mark}' || {self.hypopg}.hypopg_relation_size(indexrelid) "
                    f"FROM {self.hypopg}.hypopg_create_index(:'pgtune_d');\nSELECT {self.hypopg}.hypopg_reset();",
                    readonly=True), {"pgtune_d": sqlguard.index_ddl(d)})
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


def make_ddl(rel: str, cols) -> str:
    return f"CREATE INDEX ON {rel} ({', '.join(analyzer._col_sql(c) for c in cols)})"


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
    'partitioned', c.relkind = 'p',
    'hot_ratio', (SELECT coalesce(sum(s.n_tup_hot_upd)::float8 / nullif(sum(s.n_tup_upd), 0), 0) FROM pg_stat_all_tables s
                  WHERE s.relid = c.oid OR s.relid IN (SELECT relid FROM pg_partition_tree(c.oid))),
    'indexes', (SELECT coalesce(json_agg(json_build_object(
        'name', format('%I.%I', n.nspname, ic.relname), 'valid', i.indisvalid, 'am', am.amname,
        'plain', i.indpred IS NULL
                 AND NOT EXISTS (SELECT 1 FROM unnest(i.indclass::oid[]) o JOIN pg_opclass oc ON oc.oid = o WHERE NOT oc.opcdefault)
                 AND NOT EXISTS (SELECT 1 FROM generate_series(0, i.indnkeyatts - 1) k
                                 JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[k] AND i.indkey[k] <> 0
                                 WHERE a.attcollation <> i.indcollation[k]),
        'constraint', i.indisunique OR i.indisprimary OR EXISTS (SELECT 1 FROM pg_constraint x WHERE x.conindid = i.indexrelid),
        'keys', ARRAY(SELECT pg_get_indexdef(i.indexrelid, k, true) FROM generate_series(1, i.indnkeyatts) k ORDER BY k),
        'options', ARRAY(SELECT i.indoption[k] FROM generate_series(0, i.indnkeyatts - 1) k ORDER BY k),
        'include', i.indnatts - i.indnkeyatts)
        ORDER BY ic.relname), '[]')
      FROM pg_index i JOIN pg_class ic ON ic.oid = i.indexrelid JOIN pg_namespace n ON n.oid = ic.relnamespace
      JOIN pg_am am ON am.oid = ic.relam WHERE i.indrelid = c.oid)) AS t
  FROM json_array_elements_text(:'pgtune_rels'::json) r JOIN pg_class c ON c.oid = to_regclass(r)) x;
"""


def fetch_tables(dsn: str, rels: list) -> dict:
    """{테이블: {root, partitioned, indexes}} — root 는 최상위 파티션 부모(없으면 자신)."""
    if not rels:
        return {}
    return json.loads(pgexec.run_psql(dsn, TABLE_Q, {"pgtune_rels": json.dumps(sorted(rels))}))


def _index_keys(ix: dict) -> list:
    # 표현식은 공백 차이만 무시하고 비교, 컬럼은 그대로
    return [(k if _ONE_IDENT.match(k) else re.sub(r"\s+", "", k.strip()), o)
            for k, o in zip(ix["keys"], ix["options"])]


def covered_by(cols, indexes: list) -> str | None:
    """후보와 같거나 후보를 앞부분으로 가진 기존 인덱스 이름."""
    want = [_key(c) for c in cols]
    for ix in indexes:
        if ix["valid"] and ix["am"] == "btree" and ix["plain"] and _is_prefix(want, _index_keys(ix)):
            return ix["name"]
    return None


def replaceable(cols, indexes: list) -> list:
    """후보를 만들면 필요 없어질 수 있는 기존 인덱스 (후보의 앞부분과 같고 제약용이 아닌 것)."""
    want = [_key(c) for c in cols]
    return [ix["name"] for ix in indexes
            if ix["valid"] and ix["am"] == "btree" and ix["plain"] and not ix["constraint"] and not ix["include"]
            and len(ix["keys"]) < len(want) and _is_prefix(_index_keys(ix), want)]


def invalid_same(cols, indexes: list) -> list:
    want = [_key(c) for c in cols]
    return [ix["name"] for ix in indexes if not ix["valid"] and _is_prefix(want, _index_keys(ix))]


def lift_partitions(queries: list, tables: dict) -> None:
    """$n 쿼리는 실행할 때 어느 파티션을 읽을지 모르므로, 파티션 하나에 나온 후보를 부모 테이블 후보로 올린다."""
    for q in queries:
        if q["generic"]:
            for c in q["cands"]:
                c["rel"] = (tables.get(c["rel"]) or {}).get("root") or c["rel"]


def pool_candidates(queries: list) -> list:
    """쿼리별 후보를 모은다. 한 후보가 다른 후보의 컬럼을 전부 포함하면 그 컬럼을 앞으로 옮긴 변형도 추가
    → (a, b) 와 (b) 가 있으면 (b, a) 하나로 둘 다 되는지 비교할 수 있음. 판단은 hypopg cost 로 한다."""
    pool = {}
    for q in queries:
        for c in q["cands"]:
            k = (c["rel"], tuple(c["cols"]))
            if k not in pool:
                pool[k] = {"rel": c["rel"], "cols": list(c["cols"]), "derived": False, "sources": []}
            pool[k]["sources"].append(q)
    for (rel, a) in list(pool):
        for (rel2, b) in list(pool):
            if rel == rel2 and len(b) < len(a) and set(b) < set(a) and a[:len(b)] != b:
                cols = b + tuple(c for c in a if c not in b)
                if (rel, cols) not in pool:
                    pool[(rel, cols)] = {"rel": rel, "cols": list(cols), "derived": True,
                                         "sources": pool[(rel, a)]["sources"] + pool[(rel, b)]["sources"]}
    out = list(pool.values())
    for c in out:
        c["ddl"] = make_ddl(c["rel"], c["cols"])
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
def _diagnose(dsn: str, ex: Explainer, rows: list, ver: int) -> tuple:
    ok, skipped = [], []
    for rank, r in enumerate(rows, 1):
        r["rank"] = rank
        try:
            generic = has_params(r["query"])
            if generic and ver < GENERIC_PLAN_MIN:
                skipped.append((r, "generic_plan_unsupported",
                                "값이 $n 으로 저장된 쿼리 — 일반 계획(GENERIC_PLAN)은 PG16 부터 지원. "
                                "실제 값을 넣어 pgtune.py tune --sql \"...\" 로 진단"))
                continue
            sql = sqlguard.single_statement(r["query"])
            fixed = fix_typed_params(sql) if generic else sql
            q = {"sql": fixed, "generic": generic}
            root = ex.run([q])[0][0]
        except (RuntimeError, ValueError) as e:
            skipped.append((r,) + _skip_reason(r, e))
            continue
        res = analyzer.analyze_plan(root, dsn=dsn, generic=generic)
        extra = index_filter_candidates(root["Plan"])
        if extra:      # 카탈로그에 없는 컬럼(파싱 오인) 제거
            extra = analyzer.validate_candidates(extra, analyzer.catalog_columns(dsn, res["relations"]))
        r.update(q, res=res, plan=root["Plan"], cost=verifier.top_cost(root["Plan"]), notes=query_notes(r["query"], fixed != sql),
                 rels=[_full(x) for x in res["relations"]],
                 cands=[{"rel": _full(c["relation"]), "cols": c["columns"]} for c in res["index_candidates"]]
                 + [{"rel": _full(c.relation), "cols": c.columns} for c in extra])
        ok.append(r)
    return ok, skipped


def _recommend(ex: Explainer, queries: list, tables: dict) -> tuple:
    """(추천 목록, 제외된 후보 목록)"""
    def root(rel):
        return (tables.get(rel) or {}).get("root") or rel

    excluded, cands, per_table = [], [], {}
    for c in pool_candidates(queries):
        by = covered_by(c["cols"], (tables.get(c["rel"]) or {}).get("indexes", []))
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
        return [{"cand": c, "gains": None, "saved": None} for c in merge_static(cands)], excluded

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
            roots, oids = ex.run([by_id[i] for i in c["qids"]], [x["ddl"] for x in chosen] + [c["ddl"]])
        except (RuntimeError, ValueError) as e:
            failed[c["ddl"]] = _err(e)
            return None
        plans = {i: r["Plan"] for i, r in zip(c["qids"], roots)}
        return ({i: verifier.top_cost(p) for i, p in plans.items()}, {i: _uses(p, oids[-1]) for i, p in plans.items()})

    def cost_with(cs):
        roots, _ = ex.run([by_id[i] for i in base], [x["ddl"] for x in cs])
        return {i: verifier.top_cost(r["Plan"]) for i, r in zip(base, roots)}

    chosen = select_indexes(cands, base, weight, evaluate)
    keep = prune(chosen, base, cost_with)
    if len(keep) < len(chosen):
        chosen = select_indexes(keep, base, weight, evaluate)     # 줄어든 구성으로 쿼리별 효과 다시 계산
    if chosen:
        for i, cost in cost_with([p["cand"] for p in chosen]).items():
            by_id[i]["cost_after"] = cost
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
    return chosen, excluded


def run(dsn: str, db: str | None = None, top: int = 20, sort: str = "total", min_calls: int = 10,
        search_path: str | None = None, write_cost_us: float = WRITE_COST_US) -> dict:
    info = server_info(dsn)
    target = db or info["db"]
    tdsn = db_dsn(dsn, target) if target != info["db"] else dsn
    data = fetch_top(dsn, target, top, sort, min_calls)
    hypo = verifier.hypopg_schema(tdsn)
    ex = Explainer(tdsn, search_path, hypo)
    ok, skipped = _diagnose(tdsn, ex, data["rows"], info["num"])
    tables = fetch_tables(tdsn, sorted({r for q in ok for r in q["rels"]} | {c["rel"] for q in ok for c in q["cands"]}))
    lift_partitions(ok, tables)
    missing = {c["rel"] for q in ok for c in q["cands"]} - set(tables)
    tables.update(fetch_tables(tdsn, sorted(missing)))
    find_skew(tdsn, ok, tables)
    recs, excluded = _recommend(ex, ok, tables)
    writes = fetch_writes(dsn, tdsn, target, search_path) if recs else {}
    for p in recs:
        t = tables.get(p["cand"]["rel"]) or {}
        # 파티션 1개에만 거는 인덱스도 테이블 전체 쓰기로 계산 (부담을 크게 잡는 쪽)
        p["write_rows"] = index_write_rows(p["cand"]["cols"], writes.get(t.get("root"), []), t.get("hot_ratio") or 0)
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
            "priority": n, "table": c["rel"], "columns": c["cols"], "ddl": c["ddl"] + ";",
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
            "replaces_existing": replaceable(c["cols"], t.get("indexes", [])),
            "invalid_existing": invalid_same(c["cols"], t.get("indexes", [])),
        })

    def stat(r):
        return {"queryid": r["queryid"], "rank": r["rank"], "query": r["query"], "calls": r["calls"],
                "total_ms": round(r["total_ms"], 3), "mean_ms": round(r["mean_ms"], 3), "rows": r["rows"],
                "shared_blks_hit": r["shared_blks_hit"], "shared_blks_read": r["shared_blks_read"],
                "temp_blks_written": r["temp_blks_written"]}

    limits = ["estimate_only", "write_cost"]
    if any(q["generic"] for q in ok):
        limits.insert(0, "generic_plan")
    return {
        "schema_version": SCHEMA_VERSION,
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
        "queries": [dict(stat(q), plan_type="generic" if q["generic"] else "literal",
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
    return f"{ms / 1000:,.1f}초" if ms >= 1000 else f"{ms:,.1f}ms"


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
            L.append("      예상 크기 " + (f"최대 약 {_size(x['estimated_size_bytes'])}" if x["estimated_size_bytes"] is not None
                                       else "알 수 없음") + f", 이 테이블의 기존 인덱스 {x['existing_index_count']}개")
        else:
            L.append("      미검증 후보 / 관련 쿼리 " + ", ".join(f"#{q['rank']}" for q in x["queries"]))
        if x["replaces_existing"]:
            L.append(f"      기존 {', '.join(x['replaces_existing'])} 는 이 인덱스로 대체될 수 있음 (생성 후 사용 여부를 보고 판단)")
        if x["invalid_existing"]:
            L.append(f"      ⚠ 같은 키의 INVALID 인덱스 {', '.join(x['invalid_existing'])} 있음 — 새로 만들기 전에 정리")
        if x["ddl_concurrently"] is None:
            L.append("      파티션 부모 테이블 — CONCURRENTLY 불가. 운영 중이면 파티션별로 먼저 만들고 ATTACH")
    if any(x["ddl_concurrently"] for x in r["indexes"]):
        L.append("  ※ 운영 중에는 CREATE INDEX CONCURRENTLY 사용. pgtune 은 추천만 하고 실행하지 않음")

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
        L += [f"    ※ {n['message']}" for n in q["skew"] + q["notes"]]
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
