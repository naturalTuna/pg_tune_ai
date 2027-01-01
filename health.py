#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgtune
"""
health.py  —  DB 전체 상태 점검

  쿼리가 아니라 쿼리가 느려지게 만드는 바탕을 본다. 카탈로그와 통계 뷰만 읽고, 테이블 데이터는 읽지 않는다.

    vacuum    트랜잭션 ID 소진, 밀린 VACUUM, VACUUM 을 막는 것, 부풀어 오른 테이블, 오래된 통계
    schema    인덱스 없는 외래키, 끝나 가는 시퀀스, 기본키 없는 테이블
    config    위험한 설정, 메모리 / 체크포인트 / work_mem
    activity  복제 슬롯, 접속 수, 잠금 대기, 전체 스캔이 많은 테이블

  크기는 pg_relation_size() 대신 relpages 로 본다. 앞의 것은 잠긴 테이블에서 같이 기다려, 정작 문제가 있을 때 점검이 멈춘다.
  점검 하나가 권한 등으로 실패해도 나머지는 계속하고 skipped 에 이유를 남긴다.
"""

from __future__ import annotations
import json
import re

import lang
import pgexec
import rules
import sqlguard

GB, MB = 1 << 30, 1 << 20
ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}
CATEGORY = {"vacuum": "VACUUM / 통계", "schema": "테이블 구조", "config": "설정", "activity": "운영 상태"}

# 판단 기준. 여기만 바꾸면 된다
T = {
    "xid_high": 1_200_000_000,        # 21억에서 쓰기가 멈춤
    "xid_over_freeze": 1.5,           # autovacuum_freeze_max_age 의 몇 배부터 "밀림" 으로 볼지
    "dead_over_threshold": 2.0,       # autovacuum 시작 기준의 몇 배부터
    "dead_min_rows": 10_000,
    "big_table_rows": 20_000_000,     # 기본 scale factor 가 너무 느슨해지는 크기
    "stale_stats_ratio": 0.2,
    "bloat_ratio": 0.5,
    "bloat_min_bytes": 100 * MB,
    "long_xact_min": 30,
    "fk_min_rows": 1_000,
    "sequence_used": 0.75,
    "no_pk_min_rows": 1_000,
    "checkpoint_req_ratio": 0.3,
    "cache_hit": 0.9,
    "connections_used": 0.8,
    "slot_wal_bytes": 5 * GB,
    "seq_scan_rows": 100_000,         # 전체 스캔 한 번에 읽는 행
    "seq_scan_count": 1_000,
    "hot_min_updates": 100_000,
    "hot_ratio": 0.5,
    "work_mem_global_max": 64 * MB,   # 전체에 적용하라고 권하는 상한
}


def size(b: float) -> str:
    for unit, n in (("TB", 1 << 40), ("GB", GB), ("MB", MB)):
        if b >= n:
            return f"{b / n:,.1f} {unit}"
    return f"{b / 1024:,.0f} kB"


def setting_size(b: float) -> str:
    """postgresql.conf 에 쓰는 단위 (정수)."""
    if b >= 8 * GB or b >= GB and b % GB == 0:
        return f"{round(b / GB)}GB"
    return f"{max(round(b / MB), 1)}MB"


def tidy(b: float) -> int:
    """권장값을 외우기 쉬운 값으로 내림 (2006MB → 1792MB, 401MB → 384MB)."""
    step = GB if b >= 8 * GB else 256 * MB if b >= GB else 64 * MB if b >= 256 * MB else 16 * MB
    return max(int(b // step * step), 16 * MB)


def parse_size(s: str) -> int:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?\s*", s, re.I)
    if not m or float(m.group(1)) <= 0:
        raise ValueError(lang.t(f"크기 형식이 아님: {s} (예: 64GB)", f"invalid size: {s} (example: 64GB)"))
    return int(float(m.group(1)) * {"": 1, "k": 1 << 10, "m": MB, "g": GB, "t": 1 << 40}[m.group(2).lower()])


def _num(n: float) -> str:
    return f"{n / 1e8:,.1f}억" if n >= 1e8 else f"{n / 1e4:,.0f}만" if n >= 1e5 else f"{n:,.0f}"


def _span(minutes: float) -> str:
    return f"{minutes / 1440:,.1f}일" if minutes >= 2880 else f"{minutes / 60:,.1f}시간" if minutes >= 120 else f"{minutes:,.0f}분"


class Ctx:
    """점검들이 같이 쓰는 정보."""

    def __init__(self, dsn: str, ram: int | None = None):
        self.dsn = dsn
        b = self.one("SELECT current_setting('server_version_num')::int AS num, current_setting('server_version') AS version, "
                     "current_database() AS db, pg_is_in_recovery() AS standby, "
                     "(SELECT stats_reset::text FROM pg_stat_database WHERE datname = current_database()) AS stats_since")
        self.num, self.version, self.db, self.standby, self.stats_since = (b[k] for k in ("num", "version", "db", "standby", "stats_since"))
        self.conf = {r["name"]: r for r in self.rows(
            "SELECT name, setting, unit, source, boot_val, pending_restart FROM pg_settings")}
        self.ram, self.ram_source = ram, "option" if ram else None
        if not ram:
            try:        # superuser 나 pg_read_server_files 권한이 있을 때만 됨
                t = pgexec.run_psql(dsn, "SELECT pg_read_file('/proc/meminfo');")
                self.ram, self.ram_source = int(re.search(r"MemTotal:\s+(\d+) kB", t).group(1)) * 1024, "server"
            except (RuntimeError, AttributeError):
                pass

    def rows(self, sql: str, variables: dict | None = None) -> list:
        return json.loads(pgexec.run_psql(self.dsn, f"SELECT coalesce(json_agg(t), '[]') FROM ({sql}) t;", variables) or "[]")

    def one(self, sql: str) -> dict:
        return self.rows(sql)[0]

    def get(self, name: str) -> float:
        """숫자 설정. 메모리 / WAL 크기는 바이트로."""
        c = self.conf[name]
        mul = {"8kB": 8192, "kB": 1024, "MB": MB, "B": 1}.get(c["unit"], 1)
        return float(c["setting"]) * mul

    def is_default(self, name: str) -> bool:
        return self.conf[name]["setting"] == self.conf[name]["boot_val"]


def finding(check: str, severity: str, obj: str | None, message: str, suggestion: str, sql: list | None = None, **evidence) -> dict:
    return {"check": check, "severity": severity, "object": obj, "message": message, "suggestion": suggestion,
            "sql": sql or [], "evidence": evidence}


# ---------------------------------------------------------------------------
# vacuum
# ---------------------------------------------------------------------------
def xid_wraparound(c: Ctx) -> list:
    """트랜잭션 ID 소진. 21억이 차면 DB 가 쓰기를 거부한다."""
    out = []
    for kind, fn, col, guc in (("트랜잭션 ID", "age", "datfrozenxid", "autovacuum_freeze_max_age"),
                               ("멀티트랜잭션 ID", "mxid_age", "datminmxid", "autovacuum_multixact_freeze_max_age")):
        limit = c.get(guc)
        for r in c.rows(f"SELECT datname, {fn}({col})::bigint AS age FROM pg_database ORDER BY 2 DESC"):
            sev = "high" if r["age"] >= T["xid_high"] else "medium" if r["age"] >= limit * T["xid_over_freeze"] else None
            if not sev:
                continue
            tables = []
            if r["datname"] == c.db and not c.standby:
                tcol = "relfrozenxid" if fn == "age" else "relminmxid"
                zero = "<> '0'::xid"
                tables = [x["rel"] for x in c.rows(
                    f"SELECT c.oid::regclass::text AS rel FROM pg_class c WHERE relkind IN ('r', 'm', 't') AND {tcol} {zero} "
                    f"ORDER BY {fn}({tcol}) DESC LIMIT 3")]
            out.append(finding("xid_wraparound", sev, r["datname"],
                               f"{kind} 나이 {_num(r['age'])} / 한계 21억 ({r['age'] / 2 ** 31 * 100:.0f}%). "
                               f"autovacuum 이 강제로 정리하는 기준({_num(limit)})을 넘었는데도 줄지 않음",
                               "아래 '정리를 막는 것' 이 있으면 먼저 없애고, 나이가 많은 테이블부터 VACUUM (FREEZE). "
                               + (f"이 DB 에서 오래된 테이블: {', '.join(tables)}" if tables else "해당 DB 에 접속해서 실행"),
                               [f"VACUUM (FREEZE, VERBOSE) {t};" for t in tables], age=r["age"], limit=int(limit), tables=tables))
    return out


_OPT = ("coalesce((SELECT option_value FROM pg_options_to_table(c.reloptions) WHERE option_name = '{0}'), "
        "current_setting('{0}'))")


def _tables(c: Ctx) -> list:
    """사용자 테이블별 통계와 autovacuum 시작 기준."""
    cap = (f"nullif({_OPT.format('autovacuum_vacuum_max_threshold')}::float8, -1)" if c.num >= 180000 else "NULL::float8")
    return c.rows(f"""
SELECT c.oid::regclass::text AS rel, s.n_live_tup AS live, s.n_dead_tup AS dead, s.n_mod_since_analyze AS mod,
       s.n_tup_upd AS upd, s.n_tup_hot_upd AS hot, s.n_tup_del AS del,
       s.seq_scan, s.seq_tup_read, coalesce(s.idx_scan, 0) AS idx_scan,
       greatest(s.last_vacuum, s.last_autovacuum)::text AS last_vacuum,
       greatest(s.last_analyze, s.last_autoanalyze) IS NOT NULL AS analyzed,
       coalesce((SELECT option_value FROM pg_options_to_table(c.reloptions) WHERE option_name = 'autovacuum_enabled'), 'on')::bool AS av_on,
       {_OPT.format('autovacuum_vacuum_scale_factor')}::float8 AS scale,
       coalesce((SELECT option_value::int FROM pg_options_to_table(c.reloptions) WHERE option_name = 'fillfactor'), 100) AS fillfactor,
       least({_OPT.format('autovacuum_vacuum_threshold')}::float8
             + {_OPT.format('autovacuum_vacuum_scale_factor')}::float8 * greatest(c.reltuples, 0), {cap}) AS threshold
FROM pg_class c JOIN pg_stat_user_tables s ON s.relid = c.oid WHERE c.relkind IN ('r', 'm')""")


def vacuum_behind(c: Ctx) -> list:
    if c.standby:
        return []
    out = []
    conf_off = c.conf["autovacuum"]["setting"] == "off" or c.conf["track_counts"]["setting"] == "off"
    if conf_off:
        out.append(finding("autovacuum_off", "high", None, "autovacuum 이 꺼져 있음 (autovacuum 또는 track_counts = off)",
                           "켜지 않으면 테이블이 계속 커지고 통계가 낡음",
                           ["ALTER SYSTEM SET autovacuum = on;", "ALTER SYSTEM SET track_counts = on;", "SELECT pg_reload_conf();"]))
    for t in _tables(c):
        if not t["av_on"] and not conf_off:
            out.append(finding("autovacuum_off", "medium", t["rel"], "이 테이블만 autovacuum 이 꺼져 있음",
                               "일부러 끈 것이 아니면 되돌릴 것. 직접 VACUUM 하고 있다면 무시",
                               [f"ALTER TABLE {t['rel']} RESET (autovacuum_enabled);"]))
        total = t["live"] + t["dead"]
        if t["dead"] >= T["dead_min_rows"] and t["dead"] >= t["threshold"] * T["dead_over_threshold"]:
            out.append(finding("dead_tuples", "high" if t["dead"] > t["live"] else "medium", t["rel"],
                               f"죽은 행 {_num(t['dead'])} ({t['dead'] / max(total, 1) * 100:.0f}%). autovacuum 시작 기준"
                               f"({_num(t['threshold'])})의 {t['dead'] / max(t['threshold'], 1):.1f}배인데 정리되지 않음",
                               "정리를 막는 것이 없는지 먼저 확인. 없으면 autovacuum 이 느린 것이므로 "
                               "autovacuum_vacuum_cost_limit 을 높이거나 직접 실행",
                               [f"VACUUM (ANALYZE, VERBOSE) {t['rel']};"],
                               dead=t["dead"], live=t["live"], threshold=round(t["threshold"]), last_vacuum=t["last_vacuum"]))
        elif t["live"] >= T["big_table_rows"] and t["threshold"] >= t["live"] * 0.1:
            out.append(finding("vacuum_threshold", "low", t["rel"],
                               f"행이 {_num(t['live'])} 인데 죽은 행이 {_num(t['threshold'])} 쌓여야 autovacuum 이 시작됨",
                               "큰 테이블은 기준을 낮춰 자주, 조금씩 정리하게 하는 편이 좋음",
                               [f"ALTER TABLE {t['rel']} SET (autovacuum_vacuum_scale_factor = 0.02, autovacuum_analyze_scale_factor = 0.01);"],
                               live=t["live"], threshold=round(t["threshold"])))
        late = out and out[-1]["check"] == "dead_tuples" and out[-1]["object"] == t["rel"]     # VACUUM (ANALYZE) 를 이미 권함
        if total >= 1000 and not late and (not t["analyzed"] or t["mod"] > T["stale_stats_ratio"] * max(t["live"], 1)):
            out.append(finding("stale_statistics", "medium", t["rel"],
                               "ANALYZE 기록이 없음" if not t["analyzed"] else
                               f"마지막 ANALYZE 뒤 {_num(t['mod'])}행이 바뀜 ({t['mod'] / max(t['live'], 1) * 100:.0f}%)",
                               "통계가 낡으면 플래너가 행 수를 잘못 봄", [f"ANALYZE {t['rel']};"], changed=t["mod"], live=t["live"]))
        if t["upd"] >= T["hot_min_updates"] and t["hot"] < t["upd"] * T["hot_ratio"] and t["fillfactor"] == 100:
            out.append(finding("low_hot_update", "low", t["rel"],
                               f"UPDATE {_num(t['upd'])} 건 중 HOT 은 {t['hot'] / t['upd'] * 100:.0f}%. 나머지는 모든 인덱스까지 고쳐 씀",
                               "자주 바꾸는 컬럼에 걸린 안 쓰는 인덱스가 있는지 먼저 확인(index-check). "
                               "인덱스 컬럼을 바꾸지 않는 UPDATE 라면 페이지에 여유를 두면 HOT 이 늘어남",
                               [f"ALTER TABLE {t['rel']} SET (fillfactor = 90);   -- 새로 쓰는 페이지부터 적용"],
                               updates=t["upd"], hot_updates=t["hot"]))
    return out


def vacuum_blockers(c: Ctx) -> list:
    """VACUUM 이 죽은 행을 지우지 못하게 붙잡고 있는 것들."""
    out = []
    if c.standby:
        return out
    for r in c.rows(f"""
SELECT pid, usename, coalesce(application_name, '') AS app, state, extract(epoch FROM now() - xact_start) / 60 AS minutes,
       age(backend_xmin)::bigint AS age FROM pg_stat_activity
WHERE backend_type = 'client backend' AND pid <> pg_backend_pid() AND xact_start < now() - interval '{T['long_xact_min']} min'
ORDER BY xact_start LIMIT 10"""):
        idle = (r["state"] or "").startswith("idle in transaction")
        out.append(finding("long_transaction", "high" if idle and r["minutes"] >= T["long_xact_min"] * 2 else "medium", f"pid {r['pid']}",
                           f"{r['usename']} 의 트랜잭션이 {_span(r['minutes'])}째 열려 있음 ({'아무것도 안 하는 상태' if idle else r['state']})"
                           + (f", 앱 {r['app']}" if r["app"] else ""),
                           "그동안 지워진 행을 모든 테이블에서 정리하지 못함. 앱이 COMMIT 을 빠뜨렸는지 확인. 끊으려면 아래 SQL",
                           [f"SELECT pg_terminate_backend({r['pid']});"], minutes=round(r["minutes"]), xmin_age=r["age"]))
    for r in c.rows("SELECT gid, database, extract(epoch FROM now() - prepared) / 60 AS minutes FROM pg_prepared_xacts "
                    "WHERE prepared < now() - interval '10 min'"):
        out.append(finding("prepared_transaction", "high", r["gid"],
                           f"{r['database']} 의 2단계 커밋 트랜잭션이 {_span(r['minutes'])}째 끝나지 않음",
                           "트랜잭션 관리자가 잃어버린 것인지 확인하고 COMMIT PREPARED 또는 ROLLBACK PREPARED",
                           [], minutes=round(r["minutes"])))
    return out


def table_bloat(c: Ctx) -> list:
    """통계의 평균 폭으로 계산한 예상 크기와 실제 크기 비교 (추정)."""
    out = []
    for r in c.rows(f"""
SELECT rel, bytes, expected FROM (
  SELECT c.oid::regclass::text AS rel, c.relpages * 8192::bigint AS bytes,
         ceil(c.reltuples * (ceil((sum((1 - s.null_frac) * s.avg_width) + 24) / 8) * 8 + 4)
              / (8168.0 * coalesce((SELECT option_value::int FROM pg_options_to_table(c.reloptions) WHERE option_name = 'fillfactor'), 100) / 100)) * 8192
           AS expected, count(*) AS known, (SELECT count(*) FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped) AS cols
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  JOIN pg_stats s ON s.schemaname = n.nspname AND s.tablename = c.relname AND NOT s.inherited
  WHERE c.relkind IN ('r', 'm') AND c.reltuples >= 0 AND n.nspname NOT IN ('pg_catalog', 'information_schema')
    AND c.relpages > {T['bloat_min_bytes'] // 8192}
  GROUP BY c.oid, c.relpages, c.reltuples, c.reloptions) x
WHERE known = cols AND bytes - expected >= {T['bloat_min_bytes']} AND expected < bytes * {1 - T['bloat_ratio']}
ORDER BY bytes - expected DESC LIMIT 20"""):
        waste = r["bytes"] - r["expected"]
        out.append(finding("table_bloat", "medium", r["rel"],
                           f"{size(r['bytes'])} 중 약 {size(waste)} ({waste / r['bytes'] * 100:.0f}%) 가 빈 공간으로 추정",
                           "전체 스캔과 캐시가 그만큼 손해. 먼저 VACUUM 이 밀린 원인을 없앤 뒤, 점검 시간에 VACUUM FULL(테이블이 잠김) 이나 "
                           "pg_repack(거의 잠기지 않음, 별도 설치). 정확한 값은 pgstattuple 로 확인",
                           [f"SELECT * FROM pgstattuple_approx('{r['rel'].replace(chr(39), chr(39) * 2)}');"], bytes=r["bytes"], wasted_bytes=round(waste)))
    return out


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------
def fk_without_index(c: Ctx) -> list:
    out = []
    for r in c.rows(f"""
SELECT k.conrelid::regclass::text AS rel, k.conname, k.confrelid::regclass::text AS parent, greatest(t.reltuples, 0)::bigint AS rows,
       coalesce(p.n_tup_del, 0) AS parent_deletes,
       ARRAY(SELECT a.attname::text FROM unnest(k.conkey) WITH ORDINALITY u(n, o) JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = u.n ORDER BY u.o) AS cols
FROM pg_constraint k JOIN pg_class t ON t.oid = k.conrelid LEFT JOIN pg_stat_all_tables p ON p.relid = k.confrelid
WHERE k.contype = 'f' AND k.conparentid = 0
  AND NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = k.conrelid AND i.indisvalid AND i.indpred IS NULL
                  AND i.indnkeyatts >= cardinality(k.conkey)
                  AND (SELECT array_agg(x ORDER BY x) FROM unnest((i.indkey::int2[])[0:cardinality(k.conkey) - 1]) x)
                      = (SELECT array_agg(x ORDER BY x) FROM unnest(k.conkey) x))
  AND (t.reltuples >= {T['fk_min_rows']} OR t.relkind = 'p')
ORDER BY p.n_tup_del DESC NULLS LAST, t.reltuples DESC LIMIT 50"""):
        cols = ", ".join(sqlguard.quote_ident(x) for x in r["cols"])
        out.append(finding("fk_without_index", "medium" if r["parent_deletes"] else "low", r["rel"],
                           f"외래키 {r['conname']} ({cols}) 에 인덱스가 없음. {r['parent']} 에서 한 행 지울 때마다 {_num(r['rows'])}행을 전부 읽음"
                           + (f" (지금까지 DELETE {_num(r['parent_deletes'])}건)" if r["parent_deletes"] else ""),
                           f"{r['parent']} 의 행을 지우거나 키를 바꾸는 일이 있거나 두 테이블을 조인하면 만들 것. 둘 다 없으면 필요 없음",
                           [f"CREATE INDEX CONCURRENTLY ON {r['rel']} ({cols});"],
                           columns=r["cols"], parent=r["parent"], rows=r["rows"], parent_deletes=r["parent_deletes"]))
    return out


def sequence_exhaustion(c: Ctx) -> list:
    """시퀀스 자체의 한계와 그 값이 들어가는 컬럼 타입의 한계 중 작은 쪽."""
    out = []
    for r in c.rows("""
SELECT format('%I.%I', s.schemaname, s.sequencename) AS seq, s.last_value, s.increment_by,
       least(s.max_value, CASE a.atttypid WHEN 'int2'::regtype THEN 32767 WHEN 'int4'::regtype THEN 2147483647 ELSE s.max_value END) AS cap,
       d.refobjid::regclass::text AS rel, a.attname AS col, format_type(a.atttypid, NULL) AS type
FROM pg_sequences s JOIN pg_class q ON q.oid = format('%I.%I', s.schemaname, s.sequencename)::regclass
LEFT JOIN pg_depend d ON d.objid = q.oid AND d.classid = 'pg_class'::regclass AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a', 'i')
LEFT JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
WHERE s.last_value IS NOT NULL AND s.increment_by > 0 AND NOT s.cycle"""):
        used = r["last_value"] / r["cap"]
        if used < T["sequence_used"]:
            continue
        small = r["type"] in ("integer", "smallint")
        out.append(finding("sequence_exhaustion", "high" if used >= 0.9 else "medium", r["seq"],
                           f"{used * 100:.0f}% 사용 ({_num(r['last_value'])} / {_num(r['cap'])})"
                           + (f", {r['rel']}.{r['col']} 이 {r['type']} 타입" if r["rel"] else "") + ". 다 차면 INSERT 가 실패함",
                           "컬럼을 bigint 로 바꿔야 함. ALTER TYPE 은 테이블을 다시 쓰는 동안 잠그므로, 큰 테이블은 새 컬럼을 만들어 옮기는 방법 검토"
                           if small else "시퀀스의 MAXVALUE 를 늘릴 것",
                           [], last_value=r["last_value"], limit=r["cap"], used_pct=round(used * 100, 1)))
    return out


def no_primary_key(c: Ctx) -> list:
    return [finding("no_primary_key", "low", r["rel"], f"기본키도 유니크 인덱스도 없음 ({_num(r['rows'])}행)",
                    "중복 행을 막지 못하고, 논리 복제에서 UPDATE / DELETE 가 안 됨. 로그성 테이블이면 무시", rows=r["rows"])
            for r in c.rows(f"""
SELECT c.oid::regclass::text AS rel, c.reltuples::bigint AS rows FROM pg_class c JOIN pg_stat_user_tables s ON s.relid = c.oid
WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND c.reltuples >= {T['no_pk_min_rows']}
  AND NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = c.oid AND i.indisunique AND i.indpred IS NULL)
ORDER BY c.reltuples DESC LIMIT 20""")]


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------
def _set(name: str, value: str, restart: bool = False) -> list:
    return [f"ALTER SYSTEM SET {name} = '{value}';" + ("   -- 재시작 필요" if restart else "")] + ([] if restart else ["SELECT pg_reload_conf();"])


def unsafe_settings(c: Ctx) -> list:
    out = []
    for name, why in (("fsync", "정전이나 OS 장애가 나면 DB 전체가 깨질 수 있음"),
                      ("full_page_writes", "장애 때 반만 쓰인 페이지를 복구하지 못함")):
        if c.conf[name]["setting"] == "off":
            out.append(finding("unsafe_setting", "high", name, f"{name} = off — {why}", "성능을 위해 끄면 안 되는 설정. 켤 것", _set(name, "on")))
    wait = [n for n, r in c.conf.items() if r["pending_restart"]]
    if wait:
        out.append(finding("pending_restart", "info", None, f"바꿨지만 재시작해야 적용되는 설정: {', '.join(sorted(wait))}",
                           "다음 점검 때 재시작", settings=sorted(wait)))
    return out


def memory_settings(c: Ctx) -> list:
    out = []
    sb = c.get("shared_buffers")
    if not c.ram:
        if sb <= 128 * MB:
            out.append(finding("memory_setting", "medium", "shared_buffers", f"shared_buffers 가 기본값({setting_size(sb)})",
                               "전용 DB 서버라면 메모리의 25% 정도가 출발점. 서버 메모리를 --ram 으로 알려 주면 값을 계산함"))
        return out
    want = tidy(min(c.ram * 0.25, 40 * GB))         # 아주 큰 서버는 그 이상 늘려도 효과가 줄어듦
    if sb < want * 0.5:
        out.append(finding("memory_setting", "medium", "shared_buffers", f"shared_buffers {setting_size(sb)} — 메모리 {size(c.ram)} 에 비해 작음",
                           "전용 DB 서버 기준 메모리의 25% 가 출발점. 다른 프로그램과 같이 쓰는 서버면 더 작게",
                           _set("shared_buffers", setting_size(want), True), current=int(sb), recommended=int(want), ram=c.ram))
    elif sb > c.ram * 0.5:
        out.append(finding("memory_setting", "medium", "shared_buffers", f"shared_buffers {setting_size(sb)} — 메모리 {size(c.ram)} 의 절반이 넘음",
                           "OS 캐시와 work_mem 이 쓸 메모리가 부족해질 수 있음. 25 ~ 40% 로", current=int(sb), recommended=int(want), ram=c.ram))
    ec, want = c.get("effective_cache_size"), tidy(c.ram * 0.7)
    if ec < want * 0.6 or ec > c.ram:
        out.append(finding("memory_setting", "low", "effective_cache_size", f"effective_cache_size {setting_size(ec)} — 메모리 {size(c.ram)}",
                           "실제로 잡는 메모리가 아니라 플래너에게 알려 주는 값. 너무 작으면 인덱스를 덜 씀",
                           _set("effective_cache_size", setting_size(want)), current=int(ec), recommended=int(want), ram=c.ram))
    mw, want = c.get("maintenance_work_mem"), tidy(min(c.ram * 0.05, 2 * GB))
    if mw < want * 0.5:
        out.append(finding("memory_setting", "low", "maintenance_work_mem", f"maintenance_work_mem {setting_size(mw)}",
                           "VACUUM 과 인덱스 생성이 쓰는 메모리. autovacuum 워커마다 잡으므로 autovacuum_work_mem 을 따로 두는 것도 방법",
                           _set("maintenance_work_mem", setting_size(want)), current=int(mw), recommended=int(want), ram=c.ram))
    return out


def checkpoint_settings(c: Ctx) -> list:
    if c.standby:
        return []
    r = c.one("SELECT num_timed AS timed, num_requested AS req, stats_reset::text AS since FROM pg_stat_checkpointer" if c.num >= 170000 else
              "SELECT checkpoints_timed AS timed, checkpoints_req AS req, stats_reset::text AS since FROM pg_stat_bgwriter")
    total = r["timed"] + r["req"]
    if total < 20 or r["req"] < total * T["checkpoint_req_ratio"]:
        return []
    mw = c.get("max_wal_size")
    return [finding("checkpoint", "medium", "max_wal_size",
                    f"체크포인트 {total:,}번 중 {r['req'] / total * 100:.0f}% 가 시간이 되기 전에 일어남 (max_wal_size {setting_size(mw)} 가 먼저 참)",
                    "체크포인트가 잦으면 쓰기가 몰리고 WAL 도 늘어남. WAL 디스크 여유를 확인하고 늘릴 것. "
                    "백업이나 직접 실행한 CHECKPOINT 가 많았다면 무시",
                    _set("max_wal_size", setting_size(max(mw * 4, 4 * GB))), timed=r["timed"], requested=r["req"], since=r["since"])]


def pick_work_mem(needs: list, current: float, cap: float) -> tuple:
    """needs: [(필요한 바이트, 시간)] → (전체에 권할 값 또는 None, 그보다 커서 따로 지정할 쿼리 번호들).
    임시 파일을 쓴 시간의 90% 가 해결되는 가장 작은 값. cap 을 넘는 쿼리는 전체 설정으로 풀지 않는다."""
    small = sorted((n, t) for n, t in needs if n <= cap)
    big = [i for i, (n, _) in enumerate(needs) if n > cap]
    if not small:
        return None, big
    goal, acc = sum(t for _, t in small) * 0.9, 0.0
    for n, t in small:
        acc += t
        if acc >= goal:
            value = 4 * MB
            while value < n:
                value *= 2
            return (value if current < value <= cap else None), big
    return None, big


def work_mem(c: Ctx) -> list:
    """pg_stat_statements 에서 임시 파일을 쓴 쿼리들을 모아 work_mem 을 정한다."""
    sch = pgexec.run_psql(c.dsn, "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
                                 "WHERE e.extname = 'pg_stat_statements';").strip()
    off = finding("no_pg_stat_statements", "low", None, "pg_stat_statements 를 쓸 수 없음 (이 DB 에 없거나 서버가 로드하지 않음)",
                  "어떤 쿼리가 느린지 알 수 없고 workload 진단도 못 함. shared_preload_libraries 에 넣고 재시작한 뒤",
                  ["CREATE EXTENSION IF NOT EXISTS pg_stat_statements;"])
    if not sch:
        return [off]
    try:
        rows = c.rows(f"""
SELECT queryid::text AS queryid, left(regexp_replace(query, '\\s+', ' ', 'g'), 120) AS query, calls, total_exec_time AS ms,
       temp_blks_written::float8 * 8192 / calls AS temp
FROM {sqlguard.quote_ident(sch)}.pg_stat_statements s JOIN pg_database d ON d.oid = s.dbid
WHERE d.datname = current_database() AND temp_blks_written > 0 AND calls > 0 AND query !~* '^\\s*(create|vacuum|reindex|cluster|refresh)\\y'
ORDER BY temp_blks_written DESC LIMIT 100""")
    except RuntimeError as e:
        if "shared_preload_libraries" in str(e):
            return [off]
        raise
    if not rows:
        return []
    cur = c.get("work_mem")
    hash_mul = c.get("hash_mem_multiplier")
    # 임시 파일은 압축된 형태라 메모리에 올리면 2배 정도. 해시는 work_mem × hash_mem_multiplier 까지 쓸 수 있지만
    # 정렬인지 해시인지 여기서는 모르므로 정렬 기준(큰 쪽)으로 잡는다
    needs = [(cur + r["temp"] * 2, r["ms"]) for r in rows]
    cap = T["work_mem_global_max"]
    if c.ram:
        cap = min(cap, max(c.ram * 0.25 / max(c.get("max_connections") / 4, 1), 4 * MB))
    value, big = pick_work_mem(needs, cur, cap)
    out = []
    if value:
        out.append(finding("work_mem", "medium", "work_mem",
                           f"쿼리 {len(rows)}종이 메모리가 모자라 임시 파일을 씀 (work_mem {setting_size(cur)})",
                           f"{setting_size(value)} 면 그 시간의 90% 를 차지하는 쿼리가 메모리 안에서 끝날 것으로 추정. "
                           "정렬 / 해시 하나마다 잡는 메모리라 접속 수를 곱해도 괜찮은지 확인할 것",
                           _set("work_mem", setting_size(value)), current=int(cur), recommended=int(value),
                           hash_mem_multiplier=hash_mul, queries=[{"queryid": r["queryid"], "temp_bytes_per_call": round(r["temp"])} for r in rows[:10]]))
    for i in big[:5]:
        r = rows[i]
        out.append(finding("work_mem_query", "low", f"queryid {r['queryid']}",
                           f"호출마다 임시 파일 {size(r['temp'])} (호출 {r['calls']:,}회): {r['query']}",
                           "전체 work_mem 으로 풀기에는 큼. 이 쿼리를 쓰는 배치 계정이나 트랜잭션에만 지정하거나, 읽는 행을 먼저 줄일 것",
                           [f"SET LOCAL work_mem = '{setting_size(min(tidy(needs[i][0]) + 64 * MB, 2 * GB))}';"],
                           queryid=r["queryid"], temp_bytes_per_call=round(r["temp"])))
    return out


def other_settings(c: Ctx) -> list:
    out = []
    if c.get("random_page_cost") == 4:
        out.append(finding("random_page_cost", "info", "random_page_cost", "random_page_cost 가 하드디스크 기준(기본값 4)",
                           "SSD 나 대부분의 데이터가 캐시에 있는 서버면 1.1 정도. 플래너가 인덱스를 더 쓰게 됨. 하드디스크면 그대로",
                           _set("random_page_cost", "1.1")))
    if c.get("idle_in_transaction_session_timeout") == 0:
        out.append(finding("idle_timeout", "info", "idle_in_transaction_session_timeout", "트랜잭션을 연 채 멈춘 접속을 끊는 설정이 없음",
                           "그런 접속 하나가 DB 전체의 VACUUM 을 막음. 앱이 견딜 수 있는 시간으로",
                           _set("idle_in_transaction_session_timeout", "30min")))
    return out


# ---------------------------------------------------------------------------
# activity
# ---------------------------------------------------------------------------
def replication_slots(c: Ctx) -> list:
    out = []
    cur = "pg_last_wal_replay_lsn()" if c.standby else "pg_current_wal_lsn()"
    for r in c.rows(f"SELECT slot_name, slot_type, active, wal_status, pg_wal_lsn_diff({cur}, restart_lsn)::float8 AS keep, "
                    "age(coalesce(xmin, catalog_xmin))::bigint AS age FROM pg_replication_slots WHERE NOT temporary"):
        keep = r["keep"] or 0
        drop = [f"SELECT pg_drop_replication_slot('{r['slot_name']}');   -- 정말 안 쓰는 슬롯일 때만"]
        if r["wal_status"] == "lost":
            out.append(finding("replication_slot", "high", r["slot_name"], "필요한 WAL 이 이미 지워져 더는 쓸 수 없는 슬롯",
                               "연결된 복제는 다시 만들어야 함. 슬롯은 지울 것", drop))
        elif not r["active"] and not c.standby:
            out.append(finding("replication_slot", "high" if keep >= T["slot_wal_bytes"] else "medium", r["slot_name"],
                               f"연결이 끊긴 슬롯이 WAL {size(keep)} 를 붙잡고 있음",
                               "받는 쪽이 돌아오지 않으면 WAL 이 계속 쌓여 디스크가 참"
                               + ("" if c.get("max_slot_wal_keep_size") >= 0 else ". max_slot_wal_keep_size 로 상한을 두는 것도 권장"),
                               drop, retained_bytes=round(keep), xmin_age=r["age"]))
        elif keep >= T["slot_wal_bytes"]:
            out.append(finding("replication_slot", "medium", r["slot_name"], f"연결돼 있지만 WAL {size(keep)} 만큼 밀려 있음",
                               "받는 쪽의 적용 속도와 네트워크 확인", retained_bytes=round(keep)))
    return out


def connections(c: Ctx) -> list:
    r = c.one("SELECT count(*) AS used, count(*) FILTER (WHERE state = 'active') AS active FROM pg_stat_activity WHERE backend_type = 'client backend'")
    cap = c.get("max_connections")
    if r["used"] < cap * T["connections_used"]:
        return []
    return [finding("connections", "high" if r["used"] >= cap * 0.95 else "medium", None,
                    f"접속 {r['used']} / {cap:.0f} (그중 일하는 접속 {r['active']})",
                    "max_connections 를 늘리기보다 pgbouncer 같은 커넥션 풀로 줄이는 쪽이 좋음", used=r["used"], active=r["active"], limit=int(cap))]


def lock_waits(c: Ctx) -> list:
    return [finding("lock_wait", "high" if r["minutes"] >= 5 else "medium", f"pid {r['pid']}",
                    f"{_span(r['minutes'])}째 잠금 대기 ({r['usename']}). 막고 있는 pid: {', '.join(map(str, r['blockers']))}",
                    "막고 있는 세션이 무엇을 하는지 pg_stat_activity 에서 확인", minutes=round(r["minutes"], 1), blockers=r["blockers"])
            for r in c.rows("SELECT a.pid, a.usename, pg_blocking_pids(a.pid) AS blockers, "
                            "extract(epoch FROM now() - coalesce(l.waitstart, a.query_start)) / 60 AS minutes FROM pg_stat_activity a "
                            "JOIN LATERAL (SELECT min(waitstart) AS waitstart FROM pg_locks WHERE pid = a.pid AND NOT granted) l ON true "
                            "WHERE cardinality(pg_blocking_pids(a.pid)) > 0 ORDER BY 4 DESC LIMIT 10" if c.num >= 140000 else
                            "SELECT pid, usename, pg_blocking_pids(pid) AS blockers, extract(epoch FROM now() - query_start) / 60 AS minutes "
                            "FROM pg_stat_activity WHERE cardinality(pg_blocking_pids(pid)) > 0 ORDER BY 4 DESC LIMIT 10")]


def database_stats(c: Ctx) -> list:
    r = c.one("SELECT blks_hit::float8 AS hit, blks_read::float8 AS read, deadlocks, coalesce(checksum_failures, 0) AS bad, temp_files, temp_bytes "
              "FROM pg_stat_database WHERE datname = current_database()")
    out = []
    if r["bad"]:
        out.append(finding("checksum_failure", "high", c.db, f"데이터 페이지 손상 {r['bad']}건 발견",
                           "디스크 / 스토리지 이상 가능성. 바로 백업 상태를 확인하고 pg_amcheck 로 범위를 확인", failures=r["bad"]))
    total = r["hit"] + r["read"]
    if total > 1e6 and r["hit"] < total * T["cache_hit"]:
        out.append(finding("cache_hit", "low", c.db, f"공유 버퍼 적중률 {r['hit'] / total * 100:.1f}%",
                           "전체 스캔을 많이 하는 쿼리를 workload 로 먼저 줄이고, 그래도 낮으면 shared_buffers 검토. "
                           "OS 캐시에서 읽은 것도 실패로 세므로 이 수치만으로 나쁘다고 볼 수는 없음", hit_ratio=round(r["hit"] / total, 4)))
    if r["deadlocks"] >= 10:
        out.append(finding("deadlocks", "low", c.db, f"교착 상태 {r['deadlocks']:,}건 (통계 시작 {(c.stats_since or '불명')[:16]})",
                           "로그에서 관련 쿼리를 찾아 같은 순서로 잠그도록 바꿀 것", deadlocks=r["deadlocks"]))
    return out


def heavy_seq_scans(c: Ctx) -> list:
    out = []
    for t in sorted(_tables(c), key=lambda t: -t["seq_tup_read"]):
        per = t["seq_tup_read"] / max(t["seq_scan"], 1)
        if t["seq_scan"] >= T["seq_scan_count"] and per >= T["seq_scan_rows"]:
            out.append(finding("heavy_seq_scan", "medium", t["rel"],
                               f"전체 스캔 {t['seq_scan']:,}번, 한 번에 평균 {_num(per)}행 (인덱스 사용 {t['idx_scan']:,}번)",
                               "필요한 인덱스가 없을 가능성이 큼. workload 로 어떤 쿼리인지 찾을 것", seq_scan=t["seq_scan"],
                               rows_per_scan=round(per), idx_scan=t["idx_scan"]))
    return out[:10]


CHECKS = {"vacuum": (xid_wraparound, vacuum_blockers, vacuum_behind, table_bloat),
          "schema": (fk_without_index, sequence_exhaustion, no_primary_key),
          "config": (unsafe_settings, memory_settings, checkpoint_settings, work_mem, other_settings),
          "activity": (database_stats, replication_slots, connections, lock_waits, heavy_seq_scans)}

CHECK_NAMES = ("autovacuum_off", "cache_hit", "checkpoint", "checksum_failure", "connections", "dead_tuples", "deadlocks",
               "fk_without_index", "heavy_seq_scan", "idle_timeout", "lock_wait", "long_transaction",
               "low_hot_update", "memory_setting", "no_pg_stat_statements", "no_primary_key",
               "pending_restart", "prepared_transaction", "random_page_cost", "replication_slot",
               "sequence_exhaustion", "stale_statistics", "table_bloat", "unsafe_setting", "vacuum_threshold",
               "work_mem", "work_mem_query", "xid_wraparound")


def run(dsn: str, ram: int | None = None, only: list | None = None) -> dict:
    c = Ctx(dsn, ram)
    found, skipped = [], []
    for cat, fns in CHECKS.items():
        if only and cat not in only:
            continue
        for fn in fns:
            try:
                found += [dict({"category": cat}, **f) for f in fn(c) if f["check"] not in rules.disabled]
            except RuntimeError as e:
                m = re.search(r"ERROR:\s*(.+)", str(e))
                skipped.append({"category": cat, "check": fn.__name__, "message": m.group(1) if m else str(e).strip().splitlines()[-1]})
    found.sort(key=lambda f: ORDER[f["severity"]])        # 안정 정렬: 같은 심각도는 점검 순서대로
    return {"database": c.db, "server_version": c.version, "standby": c.standby, "stats_since": c.stats_since,
            "ram_bytes": c.ram, "ram_source": c.ram_source, "summary": {s: sum(f["severity"] == s for f in found) for s in ORDER},
            "findings": found, "skipped": skipped}


def title(f: dict) -> str:
    """대상과 메시지. 메시지가 대상 이름으로 시작하면 한 번만 쓴다."""
    return f["message"] if not f["object"] or f["message"].startswith(f["object"]) else f"{f['object']}: {f['message']}"


MARK = {"high": "[!!]", "medium": "[! ]", "low": "[  ]", "info": "[i ]"}


def format_report(r: dict) -> str:
    s = r["summary"]
    L = [f"=== DB 상태 점검: {r['database']} (PostgreSQL {r['server_version']}) ===",
         f"  심각 {s['high']}, 주의 {s['medium']}, 참고 {s['low']}, 정보 {s['info']} / 통계 시작 {(r['stats_since'] or '불명')[:16]}"]
    if r["ram_bytes"]:
        L.append(f"  서버 메모리 {size(r['ram_bytes'])} ({'--ram 으로 지정' if r['ram_source'] == 'option' else '서버에서 읽음. 컨테이너면 호스트 값일 수 있으니 --ram 으로 지정'})")
    if r["standby"]:
        L.append("  ※ 스탠바이라 VACUUM / 체크포인트 항목은 점검하지 않음. 프라이머리에서 실행할 것")
    if not r["findings"]:
        L.append("  특이사항 없음")
    for cat, name in CATEGORY.items():
        fs = [f for f in r["findings"] if f["category"] == cat]
        if fs:
            L += ["", f"=== {name} ==="]
        for f in fs:
            L += [f"{MARK[f['severity']]} {title(f)}", f"      → {f['suggestion']}"]
            L += [f"        {q}" for q in f["sql"]]
    if r["skipped"]:
        L += ["", "=== 점검하지 못한 것 ==="] + [f"  - {x['check']}: {x['message']}" for x in r["skipped"]]
    L += ["", "※ SQL 은 보여주기만 하고 실행하지 않음. 운영 중에는 영향 범위를 확인하고 적용할 것"]
    return "\n".join(L)
