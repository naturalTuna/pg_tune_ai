#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""
pgplanwise.py  —  규칙 기반 PostgreSQL 쿼리 튜닝 (AI 없음, 표준 라이브러리 + psql 만 사용)

  tune         ★ 전체: 진단 → 테이블 통계 → 인덱스 후보(hypopg) → 실행계획 대안(pg_hint_plan)
                       → 설정 실험(work_mem / jit) → 우선순위 추천
  workload     느린 쿼리 Top N 일괄 진단 (pg_stat_statements) → 여러 쿼리에 도움 되는 인덱스를 묶어서 추천
  snapshot     상위 쿼리의 실행계획을 파일로 저장 (업그레이드 전 구버전에서)
  compare      저장한 계획과 신버전의 계획 비교 → 바뀐 쿼리만 표시
  plan-log     auto_explain 로그의 실제 계획 진단 (DB 접속 없이도 됨)
  effect       추천을 적용하기 전과 후의 실제 실행시간 비교
  rewrite      쿼리 모양의 문제를 찾고, 고친 쿼리의 cost 비교
  script       추천을 적용용 / 되돌리기용 SQL 파일로 (실행하지 않음)
  capture      지금의 통계를 파일로 저장 (cron 용)
  trend        저장한 파일들로 느려진 쿼리 / 새 쿼리 / 커진 테이블 비교
  report       위 명령들의 JSON 을 모아 HTML 리포트 파일 하나로 만들기
  analyze      진단만 (규칙 + 핫스팟 + 후보 목록)
  verify       인덱스 1개를 hypopg 로 검증
  hint         힌트 1개를 pg_hint_plan 으로 실험 (예: --hint "HashJoin(a b)")
  stats        쿼리에 쓰인 테이블 통계 / vacuum 상태
  index-check  DB 전체 인덱스 점검 (미사용 / 중복 / 비대)
  rules        판단 기준과 규칙 보기 / 규칙 파일 확인
  health       DB 전체 상태 점검 (VACUUM / 외래키 / 시퀀스 / 설정 / 복제 슬롯 등)

  예)
    python3 pgplanwise.py tune --dsn "host=... dbname=app user=postgres" --sql "SELECT ..."
    python3 pgplanwise.py tune ... --analyze        # 실제 실행해서 실측 비교 (DML 은 ROLLBACK)
    python3 pgplanwise.py hint ... --hint "IndexScan(o)"
    python3 pgplanwise.py workload --dsn "host=... dbname=app user=postgres" --top 20

  필요 extension (대상 DB):
    hypopg       인덱스 가상 검증   CREATE EXTENSION hypopg;
    pg_hint_plan 실행계획 대안 실험 (LOAD 만, CREATE EXTENSION 불필요, superuser 계정)
"""

import argparse
import json
import os
import re
import sys
from compat import asdict
from datetime import datetime, timezone

import lang
import advice
import analyzer
import applyscript
import effect
import extstats
import health
import htmlreport
import verifier
import hint_verifier
import stats_check
import index_check
import tunelog
import pgexec
import planlog
import rewrite
import rules
import trend
import upgrade
import workload


VERSION = "1.7.0"          # setup.py, manifest.json 과 같아야 함 (테스트로 확인)
SCHEMA_VERSION = 1         # tune / analyze / verify / hint / stats / index-check 의 JSON. docs/json.md


def _print_json(command: str, body: dict) -> None:
    """모든 명령의 JSON 은 schema_version, command, generated_at 으로 시작한다."""
    head = {"schema_version": SCHEMA_VERSION, "command": command,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "rules": rules.loaded}
    print(json.dumps({**head, **body}, ensure_ascii=False, indent=2, default=str))


# ---------------------------------------------------------------------------
def _base_text(dsn, sql) -> str:
    try:
        return "=== EXPLAIN (기본 플랜) ===\n" + analyzer.get_plan_text(dsn, sql, analyze=False)
    except Exception as e:
        return f"=== EXPLAIN (기본 플랜) ===\n(수집 실패: {e})"


def _verify_indexes(dsn, sql, cands):
    verified, failed = [], []
    for c in cands:
        try:
            verified.append(verifier.verify_candidate(dsn, sql, c["ddl"]))
        except verifier.HypopgMissing as e:
            failed = [(x["ddl"], str(e)) for x in cands[len(verified):]]
            break
        except RuntimeError as e:
            failed.append((c["ddl"], str(e).splitlines()[-1] if str(e) else "오류"))
    return verified, failed


_DDL_RE = re.compile(r"^CREATE INDEX ON\s+(\S+)\s*(?:USING\s+\w+\s*)?\((.*)\)$", re.I | re.S)


def recommended_indexes(verified) -> list:
    """채택된 후보 중 추천할 것만. 개선율 높은 순으로 보면서, 같은 테이블에 같은 선두 키를 가진
    인덱스가 이미 추천됐으면 뺀다 (예: ("Region", amt) 를 추천했으면 ("Region") 단독은 중복)."""
    out, lead = [], set()
    for v in sorted([v for v in verified if v.adopted_by_planner and v.improvement_pct > 5],
                    key=lambda v: (-v.improvement_pct, -len(v.index_ddl))):
        m = _DDL_RE.match(v.index_ddl.strip())
        key = (m.group(1), m.group(2).split(",")[0].strip()) if m else (v.index_ddl, "")
        if key in lead:
            continue
        lead.add(key)
        out.append(v)
    return out


def _summary(res, stats, verified, exps, ext=()) -> list:
    """우선순위 추천: 근본 원인(인덱스/쿼리/통계) → 설정 → 힌트(최후 수단)."""
    recs = []
    for v in recommended_indexes(verified):
        recs.append(("인덱스", f"{v.index_ddl};  (cost {v.improvement_pct:.0f}% 감소, "
                                f"{v.scan_before} → {v.scan_after})"))
    rewrite = {"function_on_column", "implicit_cast_on_column", "like_leading_wildcard",
               "correlated_subquery", "or_condition_seq_scan"}
    for f in res["findings"]:
        if f["rule"] in rewrite:
            recs.append(("쿼리 수정", f"{f['message']} → {f['suggestion']}"))
    seen = set()
    for s in stats:
        for a in s["actions"]:
            if a not in seen:
                seen.add(a)
                recs.append(("통계", f"{a}  ({'; '.join(s['issues'])})"))
    for x in ext:
        recs.append(("통계", f"{x['ddl']}  {x['analyze']}  (추정 {x['estimated_rows']:,}행, 실제 {x['actual_rows']:,.0f}행. "
                            f"표본에서 컬럼 상관 {x['correlation_pct']:.0f}% 확인)"))
    if any(f["rule"] == "bad_estimate" for f in res["findings"]) and not seen and not ext:
        recs.append(("통계", "추정 행수 오차가 큼 — ANALYZE 후에도 같으면 default_statistics_target 을 높이거나 "
                            "조건식을 단순하게 바꿔 볼 것"))
    for r in exps.get("results", []):
        if r.get("kind") == "setting" and str(r.get("verdict", "")).startswith("✅"):
            recs.append(("설정", f"{r['label']}  — {r['verdict']}  (세션 / 해당 쿼리 단위 적용 권장)"))
    for r in exps.get("results", []):
        if r.get("kind") == "hint" and str(r.get("verdict", "")).startswith(("✅", "추정 비용 감소")):
            if exps.get("hint_backend") == "pg_plan_advice":
                recs.append(("계획 고정(최후 수단)", f"{r['label']} — {r['verdict']}. 위의 인덱스/통계 조치로 해결 안 될 때만. "
                                              f"{advice.how_to_apply(r['label'])}"))
                continue
            recs.append(("힌트(최후 수단)",
                         f"/*+ {r['label']} */ — {r['verdict']}. 위의 인덱스/통계 조치로 해결 안 될 때만 "
                         f"쿼리 앞에 주석으로 적용 (pg_hint_plan 이 shared_preload_libraries 에 있어야 함)"))
    return recs


def _tune_report(res, stats, verified, failed, exps, analyze, ext=()) -> str:
    L = [analyzer.format_report(res), "", stats_check.format_report(stats), "",
         "=== 인덱스 후보 검증 (hypopg) ==="]
    if failed:
        for ddl, why in failed:
            L += [f"후보: {ddl}", f"  ⚠ 검증 불가: {why}"]
    if verified:
        L += [verifier.format_result(v) for v in verified]
    elif not failed:
        L.append("  검증할 인덱스 후보 없음")
    L += ["", hint_verifier.format_results(exps, analyze), "", "=== 추천 (우선순위) ==="]
    recs = _summary(res, stats, verified, exps, ext)
    if not recs:
        L.append("  뚜렷한 개선 항목 없음 — 이미 적절한 플랜이거나, 데이터량/하드웨어 문제일 수 있음.")
    for i, (cat, txt) in enumerate(recs, 1):
        L.append(f"  {i}. [{cat}] {txt}")
    if not analyze:
        L += ["", "※ 추정 플랜 기준입니다. 실제 실행 시간으로 비교하려면 --analyze (쿼리가 실제 실행됨)."]
    return "\n".join(L)


# ---------------------------------------------------------------------------
def cmd_tune(a) -> int:
    analyze = a.analyze
    if analyze:
        # 첫 실행은 캐시가 비어 느릴 수 있음 → 1회 예열 후 기준 측정 (실험들과 같은 조건)
        analyzer.explain_json(a.dsn, a.sql, True)
    root = analyzer.explain_json(a.dsn, a.sql, analyze)
    res = analyzer.analyze_plan(root, dsn=a.dsn)
    stats = stats_check.check(a.dsn, res["relations"]) if not a.no_stats else []
    verified, failed = ([], []) if a.no_hypo else _verify_indexes(a.dsn, a.sql, res["index_candidates"])
    exps = hint_verifier.run_all(a.dsn, a.sql, res, root, analyze, use_hint=not a.no_hint)
    ext = extstats.for_actual_plan(a.dsn, root["Plan"]) if analyze and not a.no_stats else []
    report = _tune_report(res, stats, verified, failed, exps, analyze, ext)
    if a.format == "json":
        _print_json("tune", {"diagnosis": res, "stats": stats, "extended_statistics": ext,
                             "index_verified": [asdict(v) for v in verified],
                             "recommended_indexes": [v.index_ddl for v in recommended_indexes(verified)],
                             "index_failed": [{"ddl": d, "reason": why} for d, why in failed], "experiments": exps})
    else:
        print(report)
    if not a.no_log:
        tunelog.write("tune", a.sql, _base_text(a.dsn, a.sql) + "\n\n" + report, dsn=a.dsn, sql=a.sql)
    return 0


def cmd_analyze(a) -> int:
    if a.plan_file:
        root = analyzer.load_plan_file(a.plan_file)
    elif a.dsn and a.sql:
        root = analyzer.explain_json(a.dsn, a.sql, a.analyze)
    else:
        print(lang.t("오류: --plan-file 또는 (--dsn 과 --sql) 이 필요합니다.", "ERROR: --plan-file or both --dsn and --sql are required"), file=sys.stderr)
        return 2
    res = analyzer.analyze_plan(root, dsn=a.dsn)
    if a.format == "json":
        _print_json("analyze", res)
    else:
        print(analyzer.format_report(res))
    return 0


def cmd_verify(a) -> int:
    r = verifier.verify_candidate(a.dsn, a.sql, a.index)
    if a.format == "json":
        _print_json("verify", asdict(r))
    else:
        print("=== 인덱스 후보 검증 (hypopg) ===\n" + verifier.format_result(r))
    return 0


def cmd_hint(a) -> int:
    if a.advice:
        ok, msg = advice.available(a.dsn, workload.server_info(a.dsn)["num"])
        if not ok:
            print(lang.t(f"pg_plan_advice 사용 불가: {msg}", f"pg_plan_advice is not available: {msg}"), file=sys.stderr)
            return 1
        base = analyzer.explain_json(a.dsn, a.sql, a.analyze)
        r = hint_verifier.run_advice(a.dsn, a.sql, a.advice, {"target": "사용자 지정 advice"}, base, a.analyze)
        out = {"hint_available": True, "hint_backend": "pg_plan_advice", "results": [asdict(r)]}
        if a.format == "json":
            _print_json("hint", out)
        else:
            print(hint_verifier.format_results(out, a.analyze))
            print("\n".join(f"      {x}" for x in r.detail["feedback"]))
        return 0
    ok, msg = hint_verifier.hint_available(a.dsn)
    if not ok:
        print(lang.t(f"pg_hint_plan 사용 불가: {msg}", f"pg_hint_plan is not available: {msg}"), file=sys.stderr)
        return 1
    base = analyzer.explain_json(a.dsn, a.sql, a.analyze)
    r = hint_verifier.run_hint(a.dsn, a.sql, {"hint": a.hint, "target": "사용자 지정 힌트",
                                               "expect": a.expect or ""}, base, a.analyze)
    out = {"hint_available": True, "hint_backend": "pg_hint_plan", "results": [asdict(r)]}
    if a.format == "json":
        _print_json("hint", out)
    else:
        print(hint_verifier.format_results(out, a.analyze))
    return 0


def cmd_stats(a) -> int:
    root = analyzer.explain_json(a.dsn, a.sql, False)
    rels = sorted({analyzer.qual_rel(n) for n in analyzer.walk(root["Plan"]) if analyzer.qual_rel(n)})
    st = stats_check.check(a.dsn, rels)
    if a.format == "json":
        _print_json("stats", {"tables": st})
    else:
        print(stats_check.format_report(st))
    return 0


def cmd_index_check(a) -> int:
    r = index_check.report(a.dsn, a.min_scans, a.exact_bloat, a.node)
    if a.format == "json":
        info = workload.server_info(a.dsn)
        _print_json("index-check", {"database": info["db"], "server_version": info["version"], **r})
    else:
        print(index_check.format_report(r["issues"]))
    return 0


def _ram(s: str) -> int:
    try:
        return health.parse_size(s)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e))


def cmd_health(a) -> int:
    r = health.run(a.dsn, a.ram, a.only)
    report = health.format_report(r)
    if a.format == "json":
        _print_json("health", r)
    else:
        print(report)
    if not a.no_log:
        tunelog.write("health", r["database"], report, dsn=a.dsn)
    return 0


def cmd_workload(a) -> int:
    r = workload.run(a.dsn, a.db, a.top, a.sort, a.min_calls, a.search_path, a.write_cost_us, a.node)
    report = workload.format_report(r)
    print(json.dumps(r, ensure_ascii=False, indent=2) if a.format == "json" else report)
    if not a.no_log:
        tunelog.write("workload", f"{r['database']} {a.sort} {a.top}", report, dsn=a.dsn)
    return 0


def cmd_snapshot(a) -> int:
    src = upgrade.load_snapshot(a.queries)["queries"] if a.queries else None
    s = upgrade.snapshot(a.dsn, a.db, a.top, a.sort, a.min_calls, a.search_path, src)
    upgrade.save(a.out, s, a.force)
    bad = sum(1 for q in s["queries"] if q["error"])
    print(lang.t(f"저장: {a.out} (PostgreSQL {s['server_version']}, 쿼리 {len(s['queries'])}개, 계획을 못 구한 것 {bad}개)", f"saved: {a.out} (PostgreSQL {s['server_version']}, {len(s['queries'])} queries, {bad} without a plan)"))
    for q in s["queries"]:
        if q["error"]:
            print(f"  #{q['rank']} {workload._one_line(q['query'], 80)}\n      {q['error']}")
    print(lang.t("쿼리 원문이 들어 있으니 파일 취급에 주의", "the file contains query texts - handle it with care"))
    return 0


def cmd_compare(a) -> int:
    before = upgrade.load_snapshot(a.before)
    if a.after:
        after = upgrade.load_snapshot(a.after)
    else:
        sp = a.search_path if a.search_path is not None else before.get("search_path")
        after = upgrade.snapshot(a.dsn, a.db, search_path=sp, queries=before["queries"])
    r = upgrade.compare(before, after)
    if a.dsn:
        db = after["database"]
        upgrade.restore_plans(workload.db_dsn(a.dsn, db) if db != workload.server_info(a.dsn)["db"] else a.dsn,
                              after["search_path"], before, r)
    report = upgrade.format_report(r, a.all)
    print(json.dumps(r, ensure_ascii=False, indent=2) if a.format == "json" else report)
    if not a.no_log:
        tunelog.write("compare", f"{r['before']['server_version']} {r['after']['server_version']}", report, dsn=a.dsn)
    return 0


def cmd_plan_log(a) -> int:
    r = planlog.run(a.file, a.dsn, a.top, a.min_ms, a.log_db, a.search_path, a.write_cost_us)
    report = planlog.format_report(r)
    if a.format == "json":
        _print_json("plan-log", r)
    else:
        print(report)
    if not a.no_log:
        tunelog.write("plan-log", " ".join(a.file), report, dsn=a.dsn)
    return 0


def cmd_effect(a) -> int:
    r = effect.run(a.before, a.dsn, a.min_calls)
    report = effect.format_report(r)
    if a.format == "json":
        _print_json("effect", r)
    else:
        print(report)
    if not a.no_log:
        tunelog.write("effect", a.before, report, dsn=a.dsn)
    return 0


def cmd_rewrite(a) -> int:
    r = rewrite.run(a.dsn, a.sql, a.db, a.top, a.sort, a.min_calls, a.search_path)
    if a.format == "json":
        _print_json("rewrite", r)
    else:
        print(rewrite.format_report(r))
    return 0


def cmd_script(a) -> int:
    for f in applyscript.write(a.input, a.out, a.index, a.with_cleanup, a.force):
        print(lang.t(f"저장: {f}", f"saved: {f}"))
    return 0


def cmd_capture(a) -> int:
    d = trend.capture(a.dsn, a.db)
    saved = trend.save(d, a.dir)
    print(lang.t(f"저장: {saved} (쿼리 {len(d['queries'])}개, 테이블 {len(d['tables'])}개)", f"saved: {saved} ({len(d['queries'])} queries, {len(d['tables'])} tables)"))
    return 0


def cmd_trend(a) -> int:
    r = trend.compare(*([trend.load(p) for p in a.file] if a.file else trend.pick(a.dir, a.db)))
    if a.format == "json":
        _print_json("trend", r)
    else:
        print(trend.format_report(r))
    return 0


def cmd_rules(a) -> int:
    if a.dump:
        print(json.dumps(rules.dump(), ensure_ascii=False, indent=2))
        return 0
    if a.check:
        rules.load(a.check)
    if rules.loaded:
        print(f"규칙 파일 {rules.loaded['file']} (version {rules.loaded['version'] or '없음'})\nsha256 {rules.loaded['sha256']}\n")
    base = rules.defaults()
    print("=== 기준값 (* 는 규칙 파일이 바꾼 것) ===")
    for k, v in rules.current().items():
        print(f"{'*' if v != base[k] else ' '} {k} = {v}" + (f" (기본 {base[k]})" if v != base[k] else "") + f"   {rules.THRESHOLDS[k][3]}")
    print("\n=== 끌 수 있는 규칙 ===")
    print("  " + ", ".join(sorted(rules.known_rules())))
    if rules.disabled:
        print("  꺼진 규칙: " + ", ".join(sorted(rules.disabled)))
    for r in rules.plan_rules:
        print(f"  추가된 규칙: {r['id']} ({r['severity']}) {r['message']}")
    return 0


def cmd_report(a) -> int:
    htmlreport.write(a.input, a.out, a.title, a.author, a.force)
    print(lang.t(f"저장: {a.out}", f"saved: {a.out}"))
    return 0


def _positive(s: str) -> int:
    n = int(s)
    if n < 1:
        raise argparse.ArgumentTypeError(lang.t("1 이상이어야 함", "must be 1 or greater"))
    return n


def _non_negative(s: str) -> float:
    n = float(s)
    if not 0 <= n < float("inf"):
        raise argparse.ArgumentTypeError(lang.t("0 이상이어야 함", "must be 0 or greater"))
    return n


def build_parser():
    p = argparse.ArgumentParser(prog="pgplanwise", description=lang.t("규칙 기반 PostgreSQL 쿼리 튜닝", "Rule-based PostgreSQL query tuning"))
    p.add_argument("--version", action="version", version=f"pgplanwise {VERSION}")
    p.add_argument("--statement-timeout", help=lang.t("모든 쿼리 statement_timeout (기본 5min, 예: 30s)", "statement_timeout for every query (default 5min, example: 30s)"))
    p.add_argument("--lock-timeout", help=lang.t("lock_timeout (기본 5s)", "lock_timeout (default 5s)"))
    p.add_argument("--rules", help=lang.t("규칙 파일 (기준값 변경, 규칙 끄기 / 추가). 환경변수 PGPLANWISE_RULES 로도 지정", "rules file (change thresholds, disable / add rules). Also set by PGPLANWISE_RULES"))
    p.add_argument("--lang", choices=lang.LANGS,
                   help=lang.t("오류 / 안내 / 도움말 언어 (기본: 로케일이 UTF-8 이면 ko, 아니면 en). PGPLANWISE_LANG 로도 지정",
                               "language of errors and help (default: ko if the locale is UTF-8, otherwise en). Also set by PGPLANWISE_LANG"))
    sub = p.add_subparsers(dest="command")
    sub.required = True         # 인자로는 3.7 부터

    def common(sp, need_sql=True, need_dsn=True):
        sp.add_argument("--dsn", required=need_dsn)
        if need_sql:
            sp.add_argument("--sql", required=True)
        sp.add_argument("--format", choices=["text", "json"], default="text")

    node_help = (lang.t("HA 의 다른 노드 (여러 번 지정). 미사용 인덱스를 모든 노드의 사용 횟수로 판단. "
                 "--dsn 과 다른 부분만 적어도 됨. 예: --node \"host=10.0.0.2\" --node \"host=10.0.0.3\"", "another HA node (repeatable). Unused indexes are judged by usage on all nodes. Only the parts that differ from --dsn are needed. Example: --node \"host=10.0.0.2\" --node \"host=10.0.0.3\""))

    def analyze_opt(sp):
        g = sp.add_mutually_exclusive_group()
        g.add_argument("--analyze", action="store_true", help=lang.t("실제 실행해서 실측 비교 (DML 은 ROLLBACK)", "run the query and compare actual times (DML is rolled back)"))
        g.add_argument("--no-analyze", action="store_false", dest="analyze", help=lang.t("추정 플랜만 (기본)", "estimated plans only (default)"))

    t = sub.add_parser("tune", help=lang.t("전체 튜닝 (진단 + 통계 + hypopg + pg_hint_plan + 설정 실험)", "full tuning of one query (diagnosis, statistics, hypopg, pg_hint_plan, settings)"))
    common(t); analyze_opt(t)
    t.add_argument("--no-hint", action="store_true", help=lang.t("pg_hint_plan 실험 생략", "skip pg_hint_plan experiments"))
    t.add_argument("--no-hypo", action="store_true", help=lang.t("hypopg 인덱스 검증 생략", "skip hypopg index verification"))
    t.add_argument("--no-stats", action="store_true", help=lang.t("테이블 통계 점검 생략", "skip table statistics check"))
    t.add_argument("--no-log", action="store_true")
    t.set_defaults(func=cmd_tune)

    w = sub.add_parser("workload", help=lang.t("느린 쿼리 Top N 일괄 진단 (pg_stat_statements)", "diagnose the top N slow queries (pg_stat_statements)"))
    common(w, need_sql=False)
    w.add_argument("--top", type=_positive, default=20, help=lang.t("진단할 쿼리 수 (기본 20)", "number of queries to diagnose (default 20)"))
    w.add_argument("--sort", choices=list(workload.SORTS), default="total",
                   help=lang.t("정렬 기준: total 총 실행시간(기본) / mean 평균 실행시간 / calls 호출 수", "sort by total time (total, default), mean time (mean) or calls (calls)"))
    w.add_argument("--min-calls", type=_positive, default=10, help=lang.t("이 횟수 이상 호출된 쿼리만 (기본 10)", "only queries called at least this many times (default 10)"))
    w.add_argument("--db", help=lang.t("진단할 DB (기본: 접속한 DB). pg_stat_statements 는 접속한 DB 에서 읽음", "database to diagnose (default: connected one). pg_stat_statements is read from the connected one"))
    w.add_argument("--search-path", help=lang.t("스키마를 생략한 쿼리를 해석할 search_path (예: app,public)", "search_path for queries without schema names (example: app,public)"))
    w.add_argument("--write-cost-us", type=_non_negative, 
                   help=lang.t("인덱스 1개가 쓰기 1행에 더하는 시간 가정, 마이크로초 (기본 10, 0 이면 쓰기 부담 무시)", "assumed write cost per row and index, in microseconds (default 10, 0 ignores write cost)"))
    w.add_argument("--node", action="append", help=node_help)
    w.add_argument("--no-log", action="store_true")
    w.set_defaults(func=cmd_workload)

    sn = sub.add_parser("snapshot", help=lang.t("상위 쿼리의 실행계획을 파일로 저장 (업그레이드 비교용)", "save plans of the top queries to a file (for upgrade comparison)"))
    sn.add_argument("--dsn", required=True)
    sn.add_argument("--out", required=True, help=lang.t("저장할 파일 (권한 600)", "output file (mode 600)"))
    sn.add_argument("--force", action="store_true", help=lang.t("이미 있는 파일을 덮어씀", "overwrite an existing file"))
    sn.add_argument("--queries", help=lang.t("pg_stat_statements 대신 이 스냅샷 파일의 쿼리로 계획을 뜸", "use the queries in this snapshot file instead of pg_stat_statements"))
    sn.add_argument("--top", type=_positive, default=100, help=lang.t("쿼리 수 (기본 100)", "number of queries (default 100)"))
    sn.add_argument("--sort", choices=list(workload.SORTS), default="total")
    sn.add_argument("--min-calls", type=_positive, default=1)
    sn.add_argument("--db", help=lang.t("대상 DB (기본: 접속한 DB)", "target database (default: connected one)"))
    sn.add_argument("--search-path", help=lang.t("스키마를 생략한 쿼리를 해석할 search_path", "search_path for queries without schema names"))
    sn.set_defaults(func=cmd_snapshot)

    cp = sub.add_parser("compare", help=lang.t("업그레이드 전후 실행계획 비교", "compare plans before and after an upgrade"))
    cp.add_argument("--before", required=True, help=lang.t("구버전에서 snapshot 으로 만든 파일", "file created by snapshot on the old version"))
    g = cp.add_mutually_exclusive_group(required=True)
    g.add_argument("--dsn", help=lang.t("신버전 접속 정보 (같은 쿼리의 계획을 바로 떠서 비교)", "connection to the new version (plans are collected and compared directly)"))
    g.add_argument("--after", help=lang.t("신버전에서 snapshot --queries 로 만든 파일", "file created by snapshot --queries on the new version"))
    cp.add_argument("--db", help=lang.t("신버전의 대상 DB (기본: 접속한 DB)", "target database on the new version (default: connected one)"))
    cp.add_argument("--search-path", help=lang.t("기본은 구버전 스냅샷과 같은 값", "default: same as the old snapshot"))
    cp.add_argument("--all", action="store_true", help=lang.t("바뀌지 않은 쿼리도 표시", "also show unchanged queries"))
    cp.add_argument("--format", choices=["text", "json"], default="text")
    cp.add_argument("--no-log", action="store_true")
    cp.set_defaults(func=cmd_compare)

    pl = sub.add_parser("plan-log", help=lang.t("auto_explain 로그의 실제 계획 진단", "diagnose actual plans in auto_explain logs"))
    pl.add_argument("--file", required=True, action="append",
                    help=lang.t("PostgreSQL 로그 (stderr / csvlog / jsonlog, .gz 가능, - 는 표준 입력). 여러 번 지정 가능", "PostgreSQL log (stderr / csvlog / jsonlog, .gz allowed, - for stdin). Repeatable"))
    pl.add_argument("--dsn", help=lang.t("주면 인덱스 후보를 hypopg 로 검증. 없으면 로그만 보고 미검증 후보로 표시", "verify index candidates with hypopg. Without it, candidates are shown as unverified"))
    pl.add_argument("--top", type=_positive, default=20, help=lang.t("총 실행시간 상위 쿼리 수 (기본 20)", "number of queries by total time (default 20)"))
    pl.add_argument("--min-ms", type=_non_negative, default=0, help=lang.t("이보다 빠른 실행은 무시 (기본 0)", "ignore executions faster than this (default 0)"))
    pl.add_argument("--log-db", help=lang.t("이 DB 의 로그만 (csvlog / jsonlog 만 구분 가능)", "only logs of this database (csvlog / jsonlog only)"))
    pl.add_argument("--search-path", help=lang.t("스키마를 생략한 쿼리를 해석할 search_path", "search_path for queries without schema names"))
    pl.add_argument("--write-cost-us", type=_non_negative, help=lang.t("workload 와 같음", "same as workload"))
    pl.add_argument("--format", choices=["text", "json"], default="text")
    pl.add_argument("--no-log", action="store_true")
    pl.set_defaults(func=cmd_plan_log)

    ef = sub.add_parser("effect", help=lang.t("추천 적용 전후의 실제 실행시간 비교", "compare actual times before and after applying recommendations"))
    common(ef, need_sql=False)
    ef.add_argument("--before", required=True, help=lang.t("적용하기 직전에 workload --format json 으로 저장한 파일", "file saved by workload --format json just before applying"))
    ef.add_argument("--min-calls", type=_positive, default=5, help=lang.t("적용 뒤 이 횟수 이상 실행된 쿼리만 판정 (기본 5)", "only judge queries executed at least this many times afterwards (default 5)"))
    ef.add_argument("--no-log", action="store_true")
    ef.set_defaults(func=cmd_effect)

    rp = sub.add_parser("report", help=lang.t("JSON 결과를 HTML 리포트 파일 하나로", "build one HTML report from JSON results"))
    rp.add_argument("--in", dest="input", required=True, action="append",
                    help=lang.t("workload / compare / effect / plan-log / index-check / health / trend / rewrite 의 JSON 파일. 여러 번 지정 가능", "JSON of workload / compare / effect / plan-log / index-check / health / trend / rewrite. Repeatable"))
    rp.add_argument("--out", required=True, help=lang.t("만들 HTML 파일 (권한 600)", "HTML file to create (mode 600)"))
    rp.add_argument("--title", default="PostgreSQL 성능 점검 리포트")
    rp.add_argument("--author", default="", help=lang.t("작성자 (표지에 표시)", "author shown on the cover"))
    rp.add_argument("--force", action="store_true", help=lang.t("이미 있는 파일을 덮어씀", "overwrite an existing file"))
    rp.set_defaults(func=cmd_report)

    rw = sub.add_parser("rewrite", help=lang.t("쿼리 모양의 문제를 찾고 고친 쿼리의 cost 비교", "find problems in how queries are written and compare the cost of fixed queries"))
    common(rw, need_sql=False)
    rw.add_argument("--sql", help=lang.t("이 쿼리 하나만. 생략하면 pg_stat_statements 상위 쿼리", "only this query. Default: top queries of pg_stat_statements"))
    rw.add_argument("--top", type=_positive, default=50, help=lang.t("확인할 쿼리 수 (기본 50)", "number of queries to check (default 50)"))
    rw.add_argument("--sort", choices=list(workload.SORTS), default="total")
    rw.add_argument("--min-calls", type=_positive, default=10)
    rw.add_argument("--db", help=lang.t("대상 DB (기본: 접속한 DB)", "target database (default: connected one)"))
    rw.add_argument("--search-path", help=lang.t("스키마를 생략한 쿼리를 해석할 search_path", "search_path for queries without schema names"))
    rw.set_defaults(func=cmd_rewrite)

    sc = sub.add_parser("script", help=lang.t("추천을 적용용 / 되돌리기용 SQL 파일로", "write recommendations as apply / rollback SQL files"))
    sc.add_argument("--in", dest="input", required=True, help=lang.t("workload --format json 으로 저장한 파일", "file saved by workload --format json"))
    sc.add_argument("--out", required=True, help=lang.t("만들 파일 (예: apply.sql → apply.sql, apply_rollback.sql)", "file to create (example: apply.sql creates apply.sql and apply_rollback.sql)"))
    sc.add_argument("--index", type=_positive, action="append", help=lang.t("이 번호의 추천만 (여러 번 지정 가능)", "only the recommendation with this number (repeatable)"))
    sc.add_argument("--with-cleanup", action="store_true", help=lang.t("기존 인덱스 삭제도 주석으로 넣음", "also include drops of existing indexes, commented out"))
    sc.add_argument("--force", action="store_true", help=lang.t("이미 있는 파일을 덮어씀", "overwrite an existing file"))
    sc.set_defaults(func=cmd_script)

    ca = sub.add_parser("capture", help=lang.t("지금의 통계를 파일로 저장 (trend 용)", "save current statistics to a file (for trend)"))
    ca.add_argument("--dsn", required=True)
    ca.add_argument("--dir", required=True, help=lang.t("저장할 디렉토리 (파일 권한 600)", "output directory (files are mode 600)"))
    ca.add_argument("--db", help=lang.t("대상 DB (기본: 접속한 DB)", "target database (default: connected one)"))
    ca.set_defaults(func=cmd_capture)

    tr = sub.add_parser("trend", help=lang.t("capture 파일들로 기간 비교", "compare periods using capture files"))
    g = tr.add_mutually_exclusive_group(required=True)
    g.add_argument("--dir", help=lang.t("capture 로 저장한 디렉토리 (최근 3개 사용)", "directory of capture files (the latest 3 are used)"))
    g.add_argument("--file", nargs=3, metavar=("A", "B", "C"), help=lang.t("비교할 파일 3개. A~B 구간과 B~C 구간을 비교", "three files. Compares period A-B with period B-C"))
    tr.add_argument("--db", help=lang.t("디렉토리에 여러 DB 가 섞여 있을 때", "when the directory has files of several databases"))
    tr.add_argument("--format", choices=["text", "json"], default="text")
    tr.set_defaults(func=cmd_trend)

    ru = sub.add_parser("rules", help=lang.t("기준값과 규칙 보기 / 규칙 파일 확인", "show thresholds and rules / check a rules file"))
    ru.add_argument("--dump", action="store_true", help=lang.t("지금 쓰는 값을 규칙 파일 형식으로 출력", "print current values in rules file format"))
    ru.add_argument("--check", help=lang.t("규칙 파일이 맞는지 확인하고 달라지는 값 표시", "validate a rules file and show changed values"))
    ru.set_defaults(func=cmd_rules)

    an = sub.add_parser("analyze", help=lang.t("진단만", "diagnosis only"))
    an.add_argument("--dsn"); an.add_argument("--sql"); an.add_argument("--plan-file")
    an.add_argument("--format", choices=["text", "json"], default="text"); analyze_opt(an)
    an.set_defaults(func=cmd_analyze)

    v = sub.add_parser("verify", help=lang.t("인덱스 1개 hypopg 검증", "verify one index with hypopg"))
    common(v); v.add_argument("--index", required=True); v.set_defaults(func=cmd_verify)

    h = sub.add_parser("hint", help=lang.t("힌트 1개 pg_hint_plan 실험", "try one hint with pg_hint_plan"))
    common(h); analyze_opt(h)
    g = h.add_mutually_exclusive_group(required=True)
    g.add_argument("--advice", help=lang.t('PG19 이상의 pg_plan_advice. 예: "HASH_JOIN(c)", "INDEX_SCAN(o o_cid_idx)"', 'pg_plan_advice of PG19 or later. Example: "HASH_JOIN(c)", "INDEX_SCAN(o o_cid_idx)"'))
    g.add_argument("--hint", help=lang.t('예: "HashJoin(o c)", "IndexScan(o)", "Leading(c o)"', 'example: "HashJoin(o c)", "IndexScan(o)", "Leading(c o)"'))
    h.add_argument("--expect", help=lang.t("적용 확인용 노드 타입 (예: \"Hash Join\")", "node type that proves the hint was used (example: \"Hash Join\")"))
    h.set_defaults(func=cmd_hint)

    s = sub.add_parser("stats", help=lang.t("쿼리 테이블 통계 / vacuum 상태", "statistics / vacuum state of the tables in a query"))
    common(s); s.set_defaults(func=cmd_stats)

    c = sub.add_parser("index-check", help=lang.t("DB 전체 인덱스 점검", "check all indexes of the database"))
    common(c, need_sql=False); c.add_argument("--min-scans", type=int, default=50)
    c.add_argument("--exact-bloat", action="store_true", help=lang.t("pgstatindex 로 블로트 실측 (인덱스 전체 읽음)", "measure bloat with pgstatindex (reads whole indexes)"))
    c.add_argument("--node", action="append", help=node_help)
    c.set_defaults(func=cmd_index_check)

    hc = sub.add_parser("health", help=lang.t("DB 전체 상태 점검 (VACUUM / 외래키 / 시퀀스 / 설정 / 복제 슬롯 등)", "check the whole database (VACUUM, foreign keys, sequences, settings, replication slots)"))
    common(hc, need_sql=False)
    hc.add_argument("--ram", type=_ram, help=lang.t("서버 메모리 (예: 64GB). 권한이 있으면 서버에서 읽으므로 생략 가능", "server memory (example: 64GB). Read from the server when permitted"))
    hc.add_argument("--only", action="append", choices=list(health.CHECKS), help=lang.t("이 분야만 점검 (여러 번 지정 가능)", "only this area (repeatable)"))
    hc.add_argument("--no-log", action="store_true")
    hc.set_defaults(func=cmd_health)
    return p


def main() -> int:
    argv = lang.setup(sys.argv[1:])        # 도움말을 만들기 전에 언어부터 정함
    args = build_parser().parse_args(argv)
    pgexec.set_timeouts(args.statement_timeout, args.lock_timeout)
    try:
        path = args.rules or os.environ.get("PGPLANWISE_RULES")
        if path:
            rules.load(path)
        if getattr(args, "dsn", None):
            rules.server_num = workload.server_info(args.dsn)["num"]
            warn = workload.check_version(rules.server_num)
            if warn:
                print(f"⚠ {warn}", file=sys.stderr)
        return args.func(args)
    except Exception as e:
        print(lang.t(f"오류: {e}", f"ERROR: {e}"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
