#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgtune
"""
advanced.py  —  B-tree 로 풀기 어려운 경우: BRIN 대안, GIN / GiST / LIKE 용 인덱스, 파티셔닝

  BRIN       hypopg 로 비교할 수 있다. 추천된 B-tree 를 훨씬 작은 BRIN 으로 대신해도 되는지 본다
  GIN / GiST hypopg 가 지원하지 않는다. 조건 모양과 추정 행 수로 고르고 "미검증" 으로 표시한다
  파티셔닝   효과를 미리 계산할 방법이 없다. 근거가 되는 숫자를 보여주고 판단은 사람이 한다
"""

from __future__ import annotations
import json
import re

import analyzer
import pgexec
import sqlguard
import workload

BRIN_MIN_BYTES = 256 << 20       # 이보다 작은 테이블은 B-tree 도 작아서 바꿀 이유가 없음
BRIN_MIN_CORR = 0.95             # 저장된 순서와 값의 순서가 거의 같아야 함
BRIN_KEEP = 0.3                  # B-tree 가 줄여 주는 cost 의 이 비율 이상. 플래너는 행이 순서대로 쌓인 것을 반영하지 않아
                                 # BRIN 의 cost 를 실제보다 크게 본다 (50만 행 실측: cost 는 45%, 시간은 57% 감소) → 낮게 잡음
SPECIAL_MIN_PAGES = 1000         # 8MB
SPECIAL_MAX_SEL = 0.05           # 조건에 맞는 행이 이보다 많으면 인덱스를 타지 않을 가능성이 큼
PARTITION_MIN_BYTES = 20 << 30
PARTITION_TARGET_BYTES = 20 << 30
PARTITION_MIN_SHARE = 0.7
PARTITION_MIN_DAYS = 60

_RANGE_OPS = ("<", ">", "<=", ">=")


# ---------------------------------------------------------------------------
# BRIN
# ---------------------------------------------------------------------------
def brin_alternative(ex, queries: list, chosen: list, tables: dict) -> None:
    """추천된 B-tree 후보에 c["brin"] 을 붙인다 (없으면 None)."""
    for c in chosen:
        c["brin"] = None
        t = tables.get(c["rel"]) or {}
        col = c["cols"][0]
        info = (t.get("columns") or {}).get(col) or {}
        if (len(c["cols"]) > 1 or c.get("pred") or col.startswith("(") or (t.get("bytes") or 0) < BRIN_MIN_BYTES
                or abs(info.get("corr") or 0) < BRIN_MIN_CORR):
            continue
        mine = [q for q in queries if q["queryid"] in c["qids"]]
        refs = [(op, eq) for q in mine for r, _, cond in workload.scan_conditions(q["plan"])
                if ((tables.get(r) or {}).get("root") or r) == c["table"]
                for _, k, op, eq in analyzer.cond_refs(cond) if k == col]
        if not refs or any(eq or op not in _RANGE_OPS for op, eq in refs):
            continue                     # 한 건씩 찾는 조회가 있으면 BRIN 은 느림
        rest = [x["ddl"] for x in chosen if x is not c]
        ddl = f"CREATE INDEX ON {c['rel']} USING brin ({sqlguard.quote_ident(col)})"
        try:
            none = workload.measure(ex, mine, rest)[0]
            tree = workload.measure(ex, mine, rest + [c["ddl"]])[0]
            brin, used, _ = workload.measure(ex, mine, rest + [ddl])
        except (RuntimeError, ValueError):
            continue
        helped = [q for q in mine if none[q["queryid"]] > tree[q["queryid"]] * 1.05]
        keep = [(none[i] - brin[i]) / (none[i] - tree[i]) for i in (q["queryid"] for q in helped)]
        if keep and min(keep) >= BRIN_KEEP and all(used[q["queryid"]] for q in helped):
            c["brin"] = {"ddl": ddl + ";", "estimated_size_bytes": ex.index_sizes([ddl])[0],
                         "benefit_kept_pct": round(min(min(keep), 1) * 100), "correlation": round(info["corr"], 3)}


# ---------------------------------------------------------------------------
# GIN / GiST / LIKE
# ---------------------------------------------------------------------------
_OP = re.compile(r"^(?P<l>.+?) (?P<op>~~\*?|~\*?|@>|<@|&&|@@|@\?|\?\||\?&|\?) (?P<r>.+)$", re.S)
_CAST = re.compile(r"^\(?(" + sqlguard._IDENT + r")\)?(?:::(?:text|character varying|bpchar))?$")
_FUNC = re.compile(r"^(?:lower|upper|to_tsvector)\((?:'[\w.]+'::regconfig, )?\(?(" + sqlguard._IDENT + r")\)?(?:::text)?\)$")
_LITERAL = re.compile(r"^'((?:[^']|'')*)'")
_TEXT = ("text", "character varying", "character", "citext")
WRITE_NOTE = "GIN 은 쓰기가 B-tree 보다 무거우므로 쓰기가 많은 테이블이면 적용 뒤 INSERT 시간도 확인할 것"


def classify(part: str, alias: str | None, columns: dict) -> dict | None:
    """조건 하나 → {key, method, opclass, extension, message} 또는 None."""
    m = _OP.match(part)
    if not m:
        return None
    left, op, right = m.group("l"), m.group("op"), m.group("r")
    if alias:
        left = re.sub(rf"(?<![\w$\"]){re.escape(sqlguard.quote_ident(alias))}\.", "", left)
    plain = _CAST.match(left)
    func = None if plain else _FUNC.match(left)
    if not plain and not func:
        return None
    col = sqlguard.unquote_ident((plain or func).group(1))
    typ = (columns.get(col) or {}).get("type")
    if not typ:
        return None
    key = sqlguard.quote_ident(col) if plain else f"({left})"
    if func:
        typ = "tsvector" if left.startswith("to_tsvector") else "text"
    out = {"key": key, "column": col, "extension": None, "opclass": None, "method": "gin"}
    if op in ("~~", "~~*", "~", "~*") and typ in _TEXT:
        lit = _LITERAL.match(right)
        pat = lit.group(1) if lit else None
        if pat is not None:
            head = re.match(r"[^%_\\]*", pat).group(0)
            if op == "~~" and head:
                return dict(out, method="btree", opclass="text_pattern_ops",
                            message="앞부분이 고정된 LIKE. DB 의 정렬 규칙이 C 가 아니면 일반 B-tree 는 못 쓰고 이 연산자 클래스가 필요")
            if max((len(w) for w in re.findall(r"\w+", pat)), default=0) < 3:
                return None             # 3글자 미만이면 trigram 으로 좁히지 못함
        return dict(out, opclass="gin_trgm_ops", extension="pg_trgm",
                    message=("문자열 중간을 찾는 검색. 일반 인덱스로는 전체를 읽어야 함. 긴 문자열이면 인덱스가 테이블만큼 커질 수 있음" if pat is not None else
                             "LIKE / 정규식 검색. 검색어가 3글자 이상일 때 효과가 있음. 항상 'abc%' 처럼 앞이 고정돼 있다면 "
                             "대신 B-tree (text_pattern_ops) 가 더 작고 빠름. 긴 문자열이면 인덱스가 테이블만큼 커질 수 있음"))
    if typ == "jsonb" and op in ("@>", "@?", "@@"):
        return dict(out, opclass="jsonb_path_ops", message="jsonb 안의 값을 찾는 조건")
    if typ == "jsonb" and op in ("?", "?|", "?&"):
        return dict(out, message="jsonb 에 키가 있는지 찾는 조건")
    if typ.endswith("[]") and op in ("@>", "&&", "<@"):
        return dict(out, message="배열의 원소를 찾는 조건")
    if typ == "tsvector" and op == "@@":
        return dict(out, message="전문 검색 조건")
    if re.search(r"range$", typ) and op in ("@>", "&&", "<@"):
        return dict(out, method="gist", message="기간 / 범위가 겹치거나 포함되는지 찾는 조건")
    return None


def special_indexes(ex, queries: list, tables: dict) -> list:
    found = {}
    for q in queries:
        after = q.get("cost_after")
        if after is not None and after <= q["cost"] * 0.5:
            continue                     # B-tree 추천으로 이미 해결됨
        for rel, n, _ in workload.scan_conditions(q["plan"]):
            t = tables.get(rel) or {}
            top = t.get("root") or rel
            total = t.get("rows") or 0
            if n["Node Type"] != "Seq Scan" or (t.get("bytes") or 0) < SPECIAL_MIN_PAGES * 8192 or not total:
                continue
            est = n.get("Plan Rows", 0) * (2.4 if n.get("Parallel Aware") else 1)
            if q["rows"] is not None and len(q["rels"]) == 1 and workload.returned_rows(q["plan"]) is not None:
                est = q["rows"] / max(q["calls"], 1)
            if est > total * SPECIAL_MAX_SEL:
                continue
            for part in workload._split_and(n.get("Filter")):
                s = classify(part, n.get("Alias"), t.get("columns") or {})
                if not s or any(ix["valid"] and ix["am"] == s["method"] and s["key"].strip("()") in [k.strip("()") for k in ix["keys"]]
                                and (s["method"] != "btree" or not ix["plain"]) for ix in t.get("indexes", [])):
                    continue
                k = (top, s["method"], s["key"], s["opclass"])
                f = found.setdefault(k, dict(s, table=top, partitioned=(tables.get(top) or {}).get("partitioned"), hits={}))
                f["hits"][q["queryid"]] = (q, est / total)
    out = []
    for f in found.values():
        ddl = f"CREATE INDEX ON {f['table']} USING {f['method']} ({f['key']}{' ' + f['opclass'] if f['opclass'] else ''})"
        qs = [q for q, _ in f["hits"].values()]
        verified = False
        if f["method"] == "btree" and ex.hypopg:
            try:
                base, got = workload.measure(ex, qs, [])[0], workload.measure(ex, qs, [ddl])[0]
            except (RuntimeError, ValueError):
                continue
            if all(got[i] > base[i] * (1 - workload.MIN_GAIN) for i in got):
                continue
            verified = True
        out.append({
            "table": f["table"], "column": f["column"], "method": f["method"], "operator_class": f["opclass"], "ddl": ddl + ";",
            "ddl_concurrently": None if f["partitioned"] else ddl.replace("CREATE INDEX ON", "CREATE INDEX CONCURRENTLY ON", 1) + ";",
            "extension": f["extension"], "verified": verified, "message": f["message"],
            "matched_rows_pct": round(max(s for _, s in f["hits"].values()) * 100, 3),
            "total_ms": round(sum(q["total_ms"] for q in qs), 3),
            "queries": [{"queryid": q["queryid"], "rank": q["rank"], "calls": q["calls"]} for q in sorted(qs, key=lambda q: q["rank"])]})
    return sorted(out, key=lambda x: (-x["total_ms"], x["ddl"]))


# ---------------------------------------------------------------------------
# 파티셔닝
# ---------------------------------------------------------------------------
_DELETE = re.compile(r"^\s*DELETE\s+FROM\s+(?:ONLY\s+)?" + workload._NAME, re.I)
_PERIODS = (("년", 365.0), ("분기", 91.3), ("월", 30.4), ("주", 7.0), ("일", 1.0))


def pick_period(size: int, days: float) -> tuple:
    """(단위, 파티션 수) — 파티션 하나가 목표 크기를 넘지 않는 가장 긴 단위."""
    for name, d in _PERIODS:
        n = max(days / d, 1)
        if size / n <= PARTITION_TARGET_BYTES and n >= 4:
            return name, round(n)
    return "일", round(max(days, 1))


def fetch_deletes(dsn: str, db: str) -> list:
    """[(스키마, 테이블, 조건 본문, 행 수, 시간)] — 통계 기간의 DELETE."""
    sch = pgexec.run_psql(dsn, "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
                               "WHERE e.extname = 'pg_stat_statements';").strip()
    if not sch:
        return []
    rows = json.loads(pgexec.run_psql(dsn, f"""
SELECT coalesce(json_agg(t), '[]') FROM (
  SELECT min(query) AS query, sum(rows)::bigint AS rows, sum(total_exec_time)::float8 AS ms
  FROM {sqlguard.quote_ident(sch)}.pg_stat_statements s JOIN pg_database d ON d.oid = s.dbid
  WHERE d.datname = :'pgtune_db' AND query ~* '^\\s*delete\\M' GROUP BY queryid ORDER BY 2 DESC LIMIT 500) t;""", {"pgtune_db": db}))
    out = []
    for r in rows:
        try:
            code = sqlguard.code_only(r["query"])
        except sqlguard.SqlGuardError:
            continue
        m = _DELETE.match(code)
        if m:
            a, b = m.group(1), m.group(2)
            out.append((workload._fold(a) if b else None, workload._fold(b or a), code[m.end():], r["rows"], r["ms"]))
    return out


def _deleted_by(rel: str, col: str, deletes: list) -> tuple:
    sch, name = [sqlguard.unquote_ident(x) for x in re.findall(sqlguard._IDENT, rel)][:2]
    rx = re.compile(rf"(?<![\w\"]){re.escape(sqlguard.quote_ident(col))}\s*<", re.I)
    hit = [d for d in deletes if d[1] == name and d[0] in (None, sch) and rx.search(d[2])]
    return sum(d[3] for d in hit), sum(d[4] for d in hit)


def partition_candidates(dsn: str, queries: list, tables: dict, deletes: list) -> list:
    out = []
    for rel, t in sorted(tables.items()):
        if (t.get("root") or rel) != rel or t.get("partitioned") or (t.get("bytes") or 0) < PARTITION_MIN_BYTES:
            continue
        mine = [q for q in queries if rel in q["rels"]]
        total = sum(q["total_ms"] for q in mine)
        best = None
        for col, info in (t.get("columns") or {}).items():
            if info.get("type") not in ("date", "timestamp without time zone", "timestamp with time zone"):
                continue
            uses = [q for q in mine if any(k == col and (eq or op in _RANGE_OPS) for r, _, cond in workload.scan_conditions(q["plan"])
                                           if r == rel for _, k, op, eq in analyzer.cond_refs(cond))]
            share = sum(q["total_ms"] for q in uses) / total if total else 0.0
            rows, ms = _deleted_by(rel, col, deletes)
            if (share >= PARTITION_MIN_SHARE or rows) and (best is None or (rows, share) > (best["rows"], best["share"])):
                best = {"col": col, "uses": uses, "share": share, "rows": rows, "ms": ms}
        if not best:
            continue
        q = sqlguard.quote_ident(best["col"])
        span = pgexec.run_psql(dsn, """
SELECT extract(epoch FROM max(v) - min(v)) / 86400 FROM pg_stats s, unnest(s.histogram_bounds::text::timestamptz[]) v
WHERE format('%I.%I', s.schemaname, s.tablename) = :'pgtune_rel' AND s.attname = :'pgtune_col' AND NOT s.inherited;""",
                               {"pgtune_rel": rel, "pgtune_col": best["col"]}).strip()
        days = float(span or 0)
        if days < PARTITION_MIN_DAYS:
            continue
        period, n = pick_period(t["bytes"], days)
        others = [x for x in mine if x not in best["uses"]]
        unique = [ix["name"] for ix in t["indexes"] if ix["constraint"] and q not in ix["keys"]]
        notes = []
        if unique:
            notes.append(f"파티션 테이블의 기본키 / 유니크 제약에는 {q} 이 들어가야 함. 바꿔야 하는 것: {', '.join(unique)}")
        if others:
            notes.append(f"{q} 조건이 없는 쿼리는 모든 파티션을 읽어 느려질 수 있음: {', '.join('#' + str(x['rank']) for x in others)}")
        notes.append("기존 테이블을 그대로 바꿀 수는 없음. 새 파티션 테이블을 만들어 옮기거나, 지금 테이블을 첫 파티션으로 ATTACH 하는 작업이 필요")
        out.append({"table": rel, "column": best["col"], "size_bytes": t["bytes"], "rows": round(t["rows"]), "span_days": round(days),
                    "period": period, "partitions": n, "queries_using_pct": round(best["share"] * 100, 1),
                    "deleted_rows": best["rows"], "delete_ms": round(best["ms"], 1), "notes": notes,
                    "ddl_template": f"PARTITION BY RANGE ({q})",
                    "queries": [{"queryid": x["queryid"], "rank": x["rank"]} for x in best["uses"]]})
    return sorted(out, key=lambda x: -x["size_bytes"])


def format_lines(special: list, parts: list) -> list:
    L = []
    if special:
        L += ["", "=== 특수 인덱스 후보 ===", "  (미검증 표시는 hypopg 가 지원하지 않아 효과를 계산하지 못한 것. 테스트 환경에서 만들어 보고 적용할 것)"]
        for x in special:
            L.append(f"  - {'' if x['verified'] else '[미검증] '}{x['ddl']}")
            if x["extension"]:
                L.append(f"      먼저 CREATE EXTENSION {x['extension']};  (contrib 에 포함)")
            L.append(f"      {x['message']}")
            L.append(f"      관련 쿼리 {', '.join('#' + str(q['rank']) for q in x['queries'])} (총 {workload._dur(x['total_ms'])}), "
                     f"조건에 맞는 행 {workload._pct(x['matched_rows_pct'] / 100)}")
        if any(x["method"] == "gin" for x in special):
            L.append(f"  ※ {WRITE_NOTE}")
    if parts:
        L += ["", "=== 파티셔닝 검토 ==="]
        for x in parts:
            L.append(f"  - {x['table']} ({workload._size(x['size_bytes'])}, 약 {x['rows']:,}행) → {x['ddl_template']}, {x['period']} 단위 약 {x['partitions']}개")
            L.append(f"      이 컬럼으로 거르는 쿼리가 진단한 시간의 {x['queries_using_pct']:.0f}%"
                     + (f", 이 컬럼으로 지운 행 {x['deleted_rows']:,} ({workload._dur(x['delete_ms'])}) → 파티션을 떼어 내면 바로 끝남" if x["deleted_rows"] else ""))
            L += [f"      · {n}" for n in x["notes"]]
    return L
