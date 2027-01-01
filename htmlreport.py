#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgtune
"""
htmlreport.py  —  JSON 결과를 제출용 HTML 파일 하나로

  - 파일 하나로 끝난다. 글꼴 / 스크립트 / 이미지 등 외부 주소를 쓰지 않으므로 폐쇄망에서 그대로 열린다
  - 브라우저의 인쇄 → PDF 저장으로 그대로 제출할 수 있게 A4 인쇄 모양을 같이 넣는다
  - JSON 에서 온 글자는 전부 이스케이프한다 (쿼리에 HTML 이 들어 있어도 실행되지 않음)
  - DB 에 접속하지 않는다
"""

from __future__ import annotations
import json
import os
from datetime import datetime
from html import escape

import lang
import effect
import health
import index_check
import trend
import upgrade
import workload

ORDER = ("effect", "trend", "workload", "rewrite", "plan-log", "compare", "index-check", "health")
NAME = {"effect": "적용 전후 실제 시간", "workload": "느린 쿼리와 추천 인덱스", "plan-log": "느린 실행 로그 진단",
        "compare": "업그레이드 전후 계획 비교", "index-check": "인덱스 상태 점검",
        "health": "DB 상태 점검", "trend": "기간별 변화", "rewrite": "쿼리 고치기 제안"}
SEV = {"high": ("심각", "bad"), "medium": ("주의", "warn"), "low": ("참고", "mute"), "info": ("정보", "mute")}

CSS = """
:root{--ink:#1c2430;--mute:#5d6878;--line:#d9dee6;--soft:#f4f6f9;--accent:#1f5f8b;--good:#1d7a46;--bad:#b3261e;--warn:#8a5a00}
*{box-sizing:border-box}
body{margin:0;color:var(--ink);background:#fff;font:15px/1.65 "Malgun Gothic","Apple SD Gothic Neo","Noto Sans KR",sans-serif;word-break:keep-all;overflow-wrap:anywhere}
main{max-width:960px;margin:0 auto;padding:40px 24px 64px}
header{border-bottom:3px solid var(--accent);padding-bottom:20px;margin-bottom:28px}
h1{font-size:28px;line-height:1.3;margin:0 0 8px}
h2{font-size:21px;margin:44px 0 12px;padding-bottom:6px;border-bottom:1px solid var(--line)}
h3{font-size:16px;margin:28px 0 8px}
p{margin:8px 0}.meta,.note{color:var(--mute);font-size:13.5px}
.facts{display:flex;flex-wrap:wrap;gap:12px 36px;margin:16px 0;padding:0;list-style:none}
.facts b{display:block;font-size:23px;line-height:1.3;font-variant-numeric:tabular-nums}
.facts span{color:var(--mute);font-size:13px}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;margin:10px 0;font-size:13.5px}
th{text-align:left;background:var(--soft);font-weight:600;white-space:nowrap}
th,td{border-bottom:1px solid var(--line);padding:7px 10px;vertical-align:top}
td.n,th.n{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
code,pre{font-family:Consolas,"D2Coding",Menlo,monospace;font-size:12.5px}
pre{background:var(--soft);border:1px solid var(--line);padding:12px;white-space:pre-wrap;overflow-wrap:anywhere;margin:10px 0}
.good{color:var(--good);font-weight:600}.bad{color:var(--bad);font-weight:600}.warn{color:var(--warn);font-weight:600}.mute{color:var(--mute)}
.q{border-top:1px solid var(--line);padding:12px 0}.q p{margin:4px 0}.q ul{margin:6px 0;padding-left:20px}
footer{margin-top:48px;padding-top:12px;border-top:1px solid var(--line);color:var(--mute);font-size:12.5px}
@media print{@page{size:A4;margin:16mm 14mm}body{font-size:10.5pt}main{max-width:none;padding:0}h2,h3{break-after:avoid}
tr,.q,.facts{break-inside:avoid}.scroll{overflow:visible}table{font-size:9pt}th,td{padding:5px 6px}
*{-webkit-print-color-adjust:exact;print-color-adjust:exact}}
"""


class H(str):
    """이미 HTML 인 문자열. 이것이 아닌 값은 e() 에서 이스케이프된다."""


def e(v) -> str:
    return v if isinstance(v, H) else escape("" if v is None else str(v))


def tag(name: str, body, cls: str = "") -> H:
    return H(f"<{name}{f' class={chr(34)}{cls}{chr(34)}' if cls else ''}>{e(body)}</{name}>")


def join(*parts) -> H:
    return H("\n".join(e(p) for p in parts if p))


def table(head: list, rows: list) -> H:
    """head: 이름. 앞에 # 이 붙으면 숫자 열."""
    num = [h.startswith("#") for h in head]
    th = "".join(tag("th", h.lstrip("#"), "n" if n else "") for h, n in zip(head, num))
    body = "".join("<tr>" + "".join(tag("td", c, "n" if n else "") for c, n in zip(r, num)) + "</tr>" for r in rows)
    return H(f'<div class="scroll"><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>')


def facts(items: list) -> H:
    return H('<ul class="facts">' + "".join(f"<li><b>{e(v)}</b><span>{e(k)}</span></li>" for k, v in items) + "</ul>")


def code(v, width: int = 400) -> H:
    return tag("code", workload._one_line(v or "", width))


def findings(fs: list) -> H:
    if not fs:
        return tag("p", "규칙 기준 특이사항 없음", "note")
    out = []
    for f in fs:
        label, cls = SEV.get(f["severity"], ("정보", "mute"))
        where = f" ({f['relation']})" if f["relation"] else ""
        out.append(H(f"<li>{tag('span', label, cls)} {e(f['message'])}{e(where)}"
                     + ("" if f["rule"] == "seq_scan_inefficient" else f"<br>{tag('span', '조치: ' + f['suggestion'], 'mute')}") + "</li>"))
    return H("<ul>" + "".join(out) + "</ul>")


def sql_block(title: str, lines: list) -> H:
    return join(tag("h3", title), tag("pre", "\n".join(lines))) if lines else H("")


def _ddl(x: dict) -> str:
    return x.get("ddl_concurrently") or x["ddl"]


dur, size = workload._dur, workload._size


# ---------------------------------------------------------------------------
# 명령별 본문
# ---------------------------------------------------------------------------
def special(xs: list | None) -> H:
    if not xs:
        return H("")
    return join(tag("h3", "특수 인덱스 후보"), table(["인덱스", "설명", "관련 쿼리"], [
        [code(x["ddl"]), H(("" if x["verified"] else tag("span", "미검증", "warn") + " ") + e(x["message"])
                           + (f"<br>{tag('span', '필요한 확장: ' + x['extension'], 'mute')}" if x["extension"] else "")),
         ", ".join(f"#{q['rank']}" for q in x["queries"])] for x in xs]),
        tag("p", "미검증은 효과를 미리 계산할 수 없는 종류입니다. 검증 환경에서 만들어 확인한 뒤 적용해야 합니다.", "note"))


def sec_workload(r: dict) -> H:
    s, o = r["summary"], r["options"]
    L = [tag("p", f"{r['database']} (PostgreSQL {r['server_version']}), {workload.SORT_LABEL[o['sort']]} 상위 {o['top']}개, "
                  f"통계 시작 {(r['stats_since'] or '불명')[:16]}", "meta"),
         facts([("진단한 쿼리", f"{s['diagnosed']}개"), ("그 쿼리들의 총 실행시간", dur(s["diagnosed_total_ms"])),
                ("추천 인덱스", f"{len(r['indexes'])}개"), ("정리 후보 인덱스", f"{len(r['cleanup']['items'])}개")])]
    L.append(tag("h3", "추천 인덱스"))
    if r["indexes"]:
        ok = r["indexes"][0]["verified"]
        L.append(table(["순위", "테이블", "인덱스", "#관련 쿼리", "#추정 절감", "#예상 크기"], [
            [x["priority"], x["table"], code(x["ddl"].split(" ON ", 1)[1].split(" ", 1)[1].rstrip(";")
                                              if x["ddl"].split(" ON ", 1)[1].startswith(x["table"]) else x["ddl"]),
             f"{len(x['queries'])}개", f"{dur(x['estimated_saved_ms'])} ({x['estimated_saved_pct']}%)" if ok else "미검증",
             size(x["estimated_size_bytes"]) if x["estimated_size_bytes"] is not None else "-"] for x in r["indexes"]]))
        bad = [x["priority"] for x in r["indexes"] if x["estimated_net_ms"] is not None and x["estimated_net_ms"] <= 0]
        if bad:
            L.append(tag("p", f"{', '.join(map(str, bad))}번은 쓰기 부담이 조회 절감보다 커서 적용 전 검토가 필요합니다.", "warn"))
        L.append(tag("p", "절감 시간은 통계 기간의 총 실행시간에 플래너 비용 감소율을 곱한 추정치입니다."
                     if ok else "hypopg 가 없어 효과를 검증하지 못한 후보입니다.", "note"))
        L.append(sql_block("적용 SQL", [_ddl(x) for x in r["indexes"]]))
    else:
        L.append(tag("p", "추천할 인덱스가 없습니다."))
    for x in r["indexes"]:
        b = x.get("brin_alternative")
        if b:
            L.append(tag("p", H(f"{x['priority']}번은 훨씬 작은 BRIN 으로도 됩니다"
                                f" ({e(size(b['estimated_size_bytes'])) if b['estimated_size_bytes'] else '크기 알 수 없음'}): {code(b['ddl'])}"), "note"))
    L.append(special(r.get("special_indexes")))
    if r.get("partitioning"):
        L.append(tag("h3", "파티셔닝 검토"))
        L.append(table(["테이블", "기준", "#크기", "#조건에 쓰는 비율", "#지운 행"], [
            [x["table"], f"{x['column']} ({x['period']} 단위 약 {x['partitions']}개)", size(x["size_bytes"]),
             f"{x['queries_using_pct']:.0f}%", f"{x['deleted_rows']:,}"] for x in r["partitioning"]]))
        for x in r["partitioning"]:
            L.append(H("<ul>" + "".join(tag("li", n) for n in x["notes"]) + "</ul>"))
    if r.get("statistics"):
        L.append(tag("h3", "확장 통계 추천"))
        L.append(table(["테이블", "컬럼", "#추정 행 수", "#실제 행 수"], [
            [x["table"], ", ".join(x["columns"]), f"{x['queries'][0]['estimated_rows']:,}", f"{x['queries'][0]['actual_rows']:,.0f}"]
            for x in r["statistics"]]))
        L.append(tag("pre", "\n".join(f"{x['ddl']}\n{x['analyze']}" for x in r["statistics"])))
    c = r["cleanup"]
    if c["items"]:
        L.append(tag("h3", "정리 후보 인덱스"))
        L.append(table(["인덱스", "이유", "#크기", "#사용 횟수"], [
            [x["index"], ", ".join(workload.CLEANUP_LABEL[k] for k in x["reasons"]), size(x["size_bytes"]), f"{x['idx_scan']:,}"]
            for x in c["items"]]))
        if c.get("nodes_missing"):
            L.append(tag("p", f"HA 노드 {c['nodes_missing']}개 이상의 사용 횟수를 확인하지 못했습니다. 확인 전에는 삭제하면 안 됩니다.", "bad"))
        elif c["ha"]:
            L.append(tag("p", f"HA 노드 {len(c['nodes'])}개의 사용 횟수를 합친 값입니다.", "note"))
        L.append(tag("p", "진단한 쿼리 기준입니다. 월말 배치처럼 목록에 없는 쿼리가 쓰는지 확인한 뒤 삭제해야 합니다.", "note"))
    L.append(tag("h3", "쿼리별 진단"))
    for q in r["queries"]:
        after = (f", 추천 적용 시 비용 {q['cost']:,.0f} → {q['cost_after']:,.0f}" if q["index_priorities"] and q["cost_after"] is not None else "")
        L.append(H('<div class="q">' + join(
            tag("p", H(f"<b>#{q['rank']}</b> 총 {e(dur(q['total_ms']))}, 호출 {q['calls']:,}회, 평균 {e(dur(q['mean_ms']))}{e(after)}")),
            tag("p", code(q["query"])), findings(q["findings"])) + "</div>"))
    if r["skipped"]:
        L.append(tag("h3", "진단하지 못한 쿼리"))
        L.append(table(["순위", "쿼리", "이유"], [[f"#{q['rank']}", code(q["query"], 160), q["message"]] for q in r["skipped"]]))
    return join(*L)


def sec_planlog(r: dict) -> H:
    s, p = r["summary"], r["period"]
    L = [tag("p", f"{', '.join(r['files'])}" + (f", {p['from']} ~ {p['to']}" if p["from"] else ""), "meta"),
         facts([("기록된 실행", f"{s['plans']:,}건"), ("쿼리 종류", f"{s['queries']}종"), ("합계 시간", dur(s["total_ms"]))])]
    if r["indexes"]:
        L.append(tag("h3", "추천 인덱스"))
        L.append(table(["순위", "인덱스", "관련 쿼리", "#추정 절감"], [
            [x["priority"], code(x["ddl"]), ", ".join(f"#{q['rank']}" for q in x["queries"]),
             f"{x['estimated_saved_pct']}%" if x["verified"] else "미검증"] for x in r["indexes"]]))
    L.append(special(r.get("special_indexes")))
    L.append(tag("h3", "쿼리별 진단"))
    for q in r["queries"]:
        L.append(H('<div class="q">' + join(
            tag("p", H(f"<b>#{q['rank']}</b> 기록 {q['calls']:,}회, 평균 {e(dur(q['mean_ms']))}, 최대 {e(dur(q['max_ms']))}")),
            tag("p", code(q["query"])), findings(q["findings"])) + "</div>"))
    L.append(tag("p", "설정한 시간보다 오래 걸린 실행만 기록되므로 실제 호출 수는 더 많습니다.", "note"))
    return join(*L)


def sec_effect(r: dict) -> H:
    s = r["summary"]
    total = s["saved_ms_by_indexes"] if s["indexes_applied"] else s["saved_ms"]
    L = [tag("p", f"{r['database']} (PostgreSQL {r['server_version']}), 기준 {workload.local_time(r['before_at'])}", "meta"),
         facts([("빨라진 쿼리", f"{s['faster']}개"), ("느려진 쿼리", f"{s['slower']}개"),
                ("적용된 추천 인덱스", f"{s['indexes_applied']}/{s['indexes_recommended']}개"),
                (("추천 인덱스로 " if s["indexes_applied"] else "적용 뒤 ") + ("줄어든" if total >= 0 else "늘어난") + " 시간", dur(abs(total)))])]
    rows = []
    for q in r["queries"]:
        if q["verdict"] == "no_data":
            continue
        cls = {"faster": "good", "slower": "bad"}.get(q["verdict"], "mute")
        rows.append([f"#{q['rank']}", code(q["query"], 160), dur(q["mean_ms_before"]), dur(q["mean_ms_after"]),
                     tag("span", f"{effect.VERDICT[q['verdict']]}" + (f" {effect.pct(q['change_pct'])}" if q["change_pct"] is not None else ""), cls),
                     H(f"{q['blocks_before']:,.0f} → {q['blocks_after']:,.0f}" + ("<br>" + tag("span", "캐시 영향 가능", "mute") if effect.only_cache(q) else ""))])
    L.append(table(["순위", "쿼리", "#적용 전 평균", "#적용 후 평균", "#변화", "#읽은 블록"], rows) if rows
             else tag("p", "비교할 만큼 실행된 쿼리가 없습니다."))
    if s["no_data"]:
        L.append(tag("p", f"적용 뒤 실행이 적어 판정하지 않은 쿼리 {s['no_data']}개는 뺐습니다.", "note"))
    L.append(tag("p", "쿼리를 시험 실행한 것이 아니라 운영 중 실제로 걸린 시간입니다. 부하와 캐시 상태의 영향이 포함됩니다.", "note"))
    return join(*L)


def sec_compare(r: dict) -> H:
    a, b = r["before"], r["after"]
    L = [tag("p", f"PostgreSQL {a['server_version']} → {b['server_version']} ({a['database']} / {b['database']})", "meta"),
         facts([(upgrade.STATUS[k], f"{r['summary'][k]}개") for k in upgrade.ORDER if r["summary"][k]])]
    for t in r["tables_differ"]:
        for i in t["missing_indexes"]:
            L.append(tag("p", f"신버전에 없는 인덱스: {i}", "bad"))
        if not t["analyzed_after"]:
            L.append(tag("p", f"{t['table']} 은 신버전에 통계가 없습니다. ANALYZE 가 필요합니다.", "warn"))
    for q in r["queries"]:
        if q["status"] in ("same", "not_compared"):
            continue
        cls = {"error": "bad", "worse": "bad", "cost_up": "warn", "better": "good"}.get(q["status"], "mute")
        cost = f", 비용 {q['cost_before']:,.0f} → {q['cost_after']:,.0f}" if q["cost_after"] is not None else ""
        notes = q["differences"] + ([q["message"]] if q["message"] else []) + [f"조치: {x}" for x in q["advice"]] \
            + ([f"구버전 계획으로 되돌리는 advice (신버전에서 같은 계획이 되는 것을 확인): {q['plan_advice']['advice']}"] if q.get("plan_advice") else [])
        L.append(H('<div class="q">' + join(
            tag("p", H(f"<b>#{q['rank']}</b> {tag('span', upgrade.STATUS[q['status']], cls)}{e(cost)}")), tag("p", code(q["query"])),
            H("<ul>" + "".join(tag("li", n) for n in notes) + "</ul>") if notes else "") + "</div>"))
    return join(*L)


def sec_index(r: dict) -> H:
    L = [tag("p", f"{r['database']} (PostgreSQL {r['server_version']}), 사용 통계 시작 {r['stats_since']}", "meta")]
    if r["nodes_missing"]:
        L.append(tag("p", f"HA 노드 {r['nodes_missing']}개 이상의 사용 횟수를 확인하지 못했습니다. 확인 전에는 삭제하면 안 됩니다.", "bad"))
    L.append(table(["구분", "인덱스", "내용"], [
        [tag("span", index_check.LABEL.get(i["issue"], i["issue"]), SEV.get(i["severity"], ("", "mute"))[1]),
         f"{i['table_name']}.{i['index_name']}", i["message"]] for i in r["issues"]])
        if r["issues"] else tag("p", "특이사항이 없습니다."))
    return join(*L)


def sec_health(r: dict) -> H:
    s = r["summary"]
    L = [tag("p", f"{r['database']} (PostgreSQL {r['server_version']})" + (", 스탠바이" if r["standby"] else "")
             + (f", 서버 메모리 {health.size(r['ram_bytes'])}" if r["ram_bytes"] else ""), "meta"),
         facts([("심각", f"{s['high']}건"), ("주의", f"{s['medium']}건"), ("참고", f"{s['low'] + s['info']}건")])]
    if not r["findings"]:
        L.append(tag("p", "특이사항이 없습니다."))
    for cat, name in health.CATEGORY.items():
        fs = [f for f in r["findings"] if f["category"] == cat]
        if not fs:
            continue
        L.append(tag("h3", name))
        for f in fs:
            label, cls = SEV[f["severity"]]
            L.append(H('<div class="q">' + join(
                tag("p", H(f"{tag('span', label, cls)} {e(health.title(f))}")),
                tag("p", "조치: " + f["suggestion"], "note"), tag("pre", "\n".join(f["sql"])) if f["sql"] else "") + "</div>"))
    return join(*L)


def sec_trend(r: dict) -> H:
    lt, a, b = workload.local_time, r["before"], r["after"]
    L = [tag("p", f"{r['database']} (PostgreSQL {r['server_version']}), 이전 {lt(a['from'])} ~ {lt(a['to'])}, 최근 {lt(b['from'])} ~ {lt(b['to'])}", "meta"),
         facts([("느려진 쿼리", f"{sum('slower' in q['kinds'] for q in r['queries'])}개"), ("새 쿼리", f"{sum('new' in q['kinds'] for q in r['queries'])}개"),
                ("호출 급증", f"{sum('more_calls' in q['kinds'] for q in r['queries'])}개")])]
    if r["queries"]:
        L.append(table(["구분", "쿼리", "#평균 시간", "#호출", "#늘어난 시간"], [
            [", ".join(trend.KINDS[k] for k in q["kinds"]), code(q["query"], 160),
             (f"{dur(q['mean_ms_before'])} → " if q["mean_ms_before"] is not None else "") + dur(q["mean_ms_after"]),
             f"{q['calls_before']:,} → {q['calls_after']:,}", ("-" if q["extra_ms"] < 0 else "") + dur(abs(q["extra_ms"]))] for q in r["queries"]]))
    else:
        L.append(tag("p", "눈에 띄게 달라진 쿼리가 없습니다."))
    if r["growth"]:
        L.append(tag("h3", "커진 테이블"))
        L.append(table(["테이블", "#크기", "#늘어난 크기", "#하루 평균"], [
            [g["table"], size(g["bytes"]), size(g["grown_bytes"]), size(g["bytes_per_day"]) if g["bytes_per_day"] is not None else "-"] for g in r["growth"]]))
    return join(*L)


def sec_rewrite(r: dict) -> H:
    L = [tag("p", f"{r['database']} (PostgreSQL {r['server_version']}), 쿼리 {r['summary']['queries']}개 확인", "meta")]
    for q in r["queries"]:
        items = []
        for s in q["suggestions"]:
            new = (f"<br>{code(s['rewritten'], 1000)}<br>{tag('span', 'cost %s → %s' % (format(s['cost_before'], ',.0f'), format(s['cost_after'], ',.0f')), 'mute')}"
                   if s["rewritten"] else "")
            items.append(H(f"<li>{e(s['message'])}<br>{tag('span', '조치: ' + s['suggestion'], 'mute')}{new}</li>"))
        L.append(H('<div class="q">' + join(tag("p", code(q["query"], 1000)), H("<ul>" + "".join(items) + "</ul>")) + "</div>"))
    if not r["queries"]:
        L.append(tag("p", "고칠 만한 쿼리를 찾지 못했습니다."))
    return join(*L)


SECTION = {"workload": sec_workload, "plan-log": sec_planlog, "effect": sec_effect, "compare": sec_compare, "index-check": sec_index, "health": sec_health,
           "trend": sec_trend, "rewrite": sec_rewrite}


def load(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        try:
            d = json.load(f)
        except ValueError:
            raise ValueError(lang.t(f"{path}: JSON 이 아님 (--format json --no-log > 파일 로 저장한 결과가 필요)", f"{path}: not JSON (save results with: --format json --no-log > file)"))
    cmd = d.get("command") if isinstance(d, dict) else None
    if cmd not in SECTION:
        raise ValueError(lang.t(f"{path}: 리포트로 만들 수 없는 파일 (가능: {', '.join(ORDER)} 의 JSON)", f"{path}: cannot be used for a report (supported: JSON of {', '.join(ORDER)})"))
    if d.get("schema_version") != 1:
        raise ValueError(lang.t(f"{path}: 형식 버전 {d.get('schema_version')} 은 지원하지 않음", f"{path}: unsupported format version {d.get('schema_version')}"))
    return d


def render(docs: list, title: str, author: str = "") -> str:
    docs = sorted(docs, key=lambda d: ORDER.index(d["command"]))
    by = f"{author} · " if author else ""
    many = {c for c in ORDER if sum(d["command"] == c for d in docs) > 1}
    body = []
    for d in docs:
        db = d.get("database") or ", ".join(d.get("files", []))
        name = NAME[d["command"]] + (f": {db}" if d["command"] in many and db else "")
        body.append(H(f"<section>{tag('h2', name)}\n{SECTION[d['command']](d)}</section>"))
    return ("<!DOCTYPE html>\n<html lang=\"ko\">\n<head>\n<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            f"<title>{e(title)}</title>\n<style>{CSS}</style>\n</head>\n<body>\n<main>\n"
            f"<header>{tag('h1', title)}{tag('p', by + datetime.now().strftime('%Y-%m-%d'), 'meta')}</header>\n"
            + join(*body) + "\n<footer>pgtune 으로 만든 리포트입니다. pgtune 은 추천만 하고 SQL 을 실행하지 않습니다. 적용 전 검증 환경에서 확인하시기 바랍니다.</footer>"
            "\n</main>\n</body>\n</html>\n")


def write(paths: list, out: str, title: str, author: str = "", force: bool = False) -> None:
    text = render([load(p) for p in paths], title, author)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if force else os.O_EXCL)
    try:
        fd = os.open(out, flags, 0o600)
    except FileExistsError:
        raise RuntimeError(lang.t(f"{out} 가 이미 있음 — 다른 이름을 쓰거나 --force", f"{out} already exists - use another name or --force"))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
