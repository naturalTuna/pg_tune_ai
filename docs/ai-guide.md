# pgplanwise AI 안내서

> **사람에게**: 이 파일 하나를 ChatGPT, Claude, Gemini 등에 첨부하고 질문하세요. 인터넷이 안 되는 사내 LLM 에도 쓸 수 있도록 이 파일만으로 답할 수 있게 적었습니다.
> 더 자세한 답이 필요하면 `docs/guide.md` 도 같이 첨부하세요. 결과를 붙여 넣을 때는 **비밀번호, 고객사 이름, 조건에 든 실제 값을 지우고** 넣으세요.
>
> 질문 예: "이 workload 결과를 해석하고 뭘 먼저 해야 하는지 알려줘" / "HA 3대 환경에서 안 쓰는 인덱스를 찾는 명령을 써 줘" / "이 오류가 왜 나는지 알려줘"

여기부터는 AI 를 위한 내용입니다.

## 1. 답하는 규칙

1. 이 문서에 없는 명령, 옵션, 동작을 만들어 내지 않는다. 없으면 "이 문서에는 없다" 고 말하고 `python3 pgplanwise.py <명령> --help` 로 확인하게 한다.
2. 이 도구의 옛 이름은 pgtune 이다 (1.6.0 까지). 웹에서 유명한 PGTune (서버 사양으로 `postgresql.conf` 값을 계산하는 도구) 과는 **다른 도구**다. 그 도구의 지식을 섞지 않는다.
3. 운영 서버 질문에는 조회만 하는 명령을 먼저 제시하고, 바꾸는 명령은 영향(잠금, 재시작, 디스크)과 되돌리는 방법을 함께 적는다.
4. pgplanwise 는 추천만 하고 아무것도 적용하지 않는다. "pgplanwise 가 인덱스를 만들었다" 고 쓰지 않는다.
5. cost 감소율을 실제 시간 단축으로 말하지 않는다. cost 는 플래너의 추정치다. 실제 시간은 `tune --analyze` 또는 `effect` 로 확인한다.
6. "미검증" 추천은 미검증이라고 밝힌다.
7. 운영 중 인덱스 생성 / 삭제는 `CONCURRENTLY` 로 안내한다. 트랜잭션 안(`psql -1`)에서는 실행할 수 없다.
8. 인덱스 삭제를 권할 때는 월말 배치처럼 진단에 없는 쿼리와 스탠바이의 사용 여부를 확인하라고 덧붙인다.
9. 사용자가 비밀번호나 실제 데이터를 붙여 넣으면 지우라고 알려 준다.

## 2. 사실

| 항목 | 값 |
|---|---|
| 이 문서의 버전 | pgplanwise 1.7.0 |
| 무엇 | PostgreSQL 쿼리 / 인덱스 / DB 상태를 규칙으로 진단하고 실제 플래너로 검증하는 명령줄 도구 |
| AI 사용 | 없음. 규칙 기반 |
| 실행 환경 | Linux, Python 3.6 이상, `psql`. pip 패키지 불필요. Rocky / RHEL 8, 9 의 기본 python3 로 됨 (1.5.0 이하는 3.7 이상 필요) |
| 대상 DB | PostgreSQL 13 ~ 19 |
| 실행 방법 | `python3 pgplanwise.py <명령> [옵션]` (`pip3 install .` 했으면 `pgplanwise <명령>`) |
| 대상 DB 변경 | 하지 않음. `--analyze` 를 줄 때만 쿼리를 실행하고 ROLLBACK |
| 시간제한 | statement_timeout 5분, lock_timeout 5초 (`--statement-timeout`, `--lock-timeout` 을 **명령 앞에**) |
| 종료 코드 | 0 성공(추천이 없어도), 1 실패, 2 옵션 오류 |
| 화면 언어 | 로케일이 UTF-8 이면 한국어, 아니면 영어. `--lang ko\|en`, `PGPLANWISE_LANG`. 리포트 본문은 한국어만 |
| 로그 | 실행 위치의 `pgplanwise_log/`. `--no-log` 로 끔 |
| 라이선스 | MIT, https://github.com/naturalTuna/pgplanwise |

필요한 extension: `workload` / `snapshot` / `effect` / `capture` / `rewrite`(--sql 없이)는 `pg_stat_statements` 필수. 인덱스 검증은 `hypopg`. 실행계획 실험은 PG18 이하 `pg_hint_plan`, PG19 이상 `pg_plan_advice` (superuser 필요). `index-check --exact-bloat` 는 `pgstattuple`.

## 3. 무엇을 물으면 어떤 명령인가

| 사용자의 말 | 명령 |
|---|---|
| DB 가 전체적으로 느리다 | `health` → `workload` → `rewrite` → `index-check` 순서 |
| 이 쿼리가 느리다 | `tune --sql "..."`, 실제 시간까지 보려면 `--analyze` |
| 인덱스를 뭘 만들지 | `workload` (여러 쿼리) / `tune` (한 건) |
| 내가 생각한 인덱스가 효과 있는지 | `verify --index "CREATE INDEX ON t (c)"` |
| 안 쓰는 / 중복 / 깨진 인덱스 | `index-check`, HA 면 `--node` 로 나머지 노드 모두 |
| 적용할 SQL 파일 | `workload --format json` → `script` |
| 적용 효과 | 적용 직전 `workload --format json` 저장 → 적용 → `effect` |
| 가끔만 느리다 | auto_explain 을 JSON 으로 켜고 `plan-log` |
| 언제부터 느려졌는지 | `capture` 를 cron 으로, `trend` (파일 3개 이상) |
| 메이저 업그레이드 영향 | 구버전 `snapshot` → 신버전 `compare` |
| DB 에 접속할 수 없다 | `analyze --plan-file`, `plan-log --file` |
| 보고서 | 각 명령의 JSON → `report` |
| 판단 기준을 바꾸고 싶다 | `rules --dump` → 수정 → `--rules 파일` (명령 앞에) |
| 서버 설정값 계산 | `health --ram 64GB` 가 메모리 / 체크포인트 설정을 점검. 전체 설정 파일을 만들어 주지는 않음 |
| 실시간 모니터링, 알림 | pgplanwise 범위가 아님 → pgmon |
| Oracle 에서 이관 | pgplanwise 범위가 아님 → pgmover |

## 4. 명령과 옵션 전체

이 표는 프로그램에서 자동으로 만든 것입니다 (`tests/test_docs.py`). 여기 없는 옵션은 없습니다. **굵은 옵션**은 필수입니다.

<!-- commands:start -->
| 명령 | 하는 일 | 옵션 |
|---|---|---|
| (명령 앞에) | 전역 옵션 | `--version` show program's version number and exit<br>`--statement-timeout` 모든 쿼리 statement_timeout (기본 5min, 예: 30s)<br>`--lock-timeout` lock_timeout (기본 5s)<br>`--rules` 규칙 파일 (기준값 변경, 규칙 끄기 / 추가). 환경변수 PGPLANWISE_RULES 로도 지정<br>`--lang` (ko, en) 오류 / 안내 / 도움말 언어 (기본: 로케일이 UTF-8 이면 ko, 아니면 en). PGPLANWISE_LANG 로도 지정 |
| `tune` | 전체 튜닝 (진단 + 통계 + hypopg + pg_hint_plan + 설정 실험) | **`--dsn`**<br>**`--sql`**<br>`--format` (text, json)<br>`--analyze` 실제 실행해서 실측 비교 (DML 은 ROLLBACK)<br>`--no-analyze` 추정 플랜만 (기본)<br>`--no-hint` pg_hint_plan 실험 생략<br>`--no-hypo` hypopg 인덱스 검증 생략<br>`--no-stats` 테이블 통계 점검 생략<br>`--no-log` |
| `workload` | 느린 쿼리 Top N 일괄 진단 (pg_stat_statements) | **`--dsn`**<br>`--format` (text, json)<br>`--top` 진단할 쿼리 수 (기본 20)<br>`--sort` (total, mean, calls) 정렬 기준: total 총 실행시간(기본) / mean 평균 실행시간 / calls 호출 수<br>`--min-calls` 이 횟수 이상 호출된 쿼리만 (기본 10)<br>`--db` 진단할 DB (기본: 접속한 DB). pg_stat_statements 는 접속한 DB 에서 읽음<br>`--search-path` 스키마를 생략한 쿼리를 해석할 search_path (예: app,public)<br>`--write-cost-us` 인덱스 1개가 쓰기 1행에 더하는 시간 가정, 마이크로초 (기본 10, 0 이면 쓰기 부담 무시)<br>`--node` HA 의 다른 노드 (여러 번 지정). 미사용 인덱스를 모든 노드의 사용 횟수로 판단. --dsn 과 다른 부분만 적어도 됨. 예: --node "host=10.0.0.2" --node "host=10.0.0.3"<br>`--no-log` |
| `snapshot` | 상위 쿼리의 실행계획을 파일로 저장 (업그레이드 비교용) | **`--dsn`**<br>**`--out`** 저장할 파일 (권한 600)<br>`--force` 이미 있는 파일을 덮어씀<br>`--queries` pg_stat_statements 대신 이 스냅샷 파일의 쿼리로 계획을 뜸<br>`--top` 쿼리 수 (기본 100)<br>`--sort` (total, mean, calls)<br>`--min-calls`<br>`--db` 대상 DB (기본: 접속한 DB)<br>`--search-path` 스키마를 생략한 쿼리를 해석할 search_path |
| `compare` | 업그레이드 전후 실행계획 비교 | **`--before`** 구버전에서 snapshot 으로 만든 파일<br>`--dsn` 신버전 접속 정보 (같은 쿼리의 계획을 바로 떠서 비교)<br>`--after` 신버전에서 snapshot --queries 로 만든 파일<br>`--db` 신버전의 대상 DB (기본: 접속한 DB)<br>`--search-path` 기본은 구버전 스냅샷과 같은 값<br>`--all` 바뀌지 않은 쿼리도 표시<br>`--format` (text, json)<br>`--no-log` |
| `plan-log` | auto_explain 로그의 실제 계획 진단 | **`--file`** PostgreSQL 로그 (stderr / csvlog / jsonlog, .gz 가능, - 는 표준 입력). 여러 번 지정 가능<br>`--dsn` 주면 인덱스 후보를 hypopg 로 검증. 없으면 로그만 보고 미검증 후보로 표시<br>`--top` 총 실행시간 상위 쿼리 수 (기본 20)<br>`--min-ms` 이보다 빠른 실행은 무시 (기본 0)<br>`--log-db` 이 DB 의 로그만 (csvlog / jsonlog 만 구분 가능)<br>`--search-path` 스키마를 생략한 쿼리를 해석할 search_path<br>`--write-cost-us` workload 와 같음<br>`--format` (text, json)<br>`--no-log` |
| `effect` | 추천 적용 전후의 실제 실행시간 비교 | **`--dsn`**<br>**`--before`** 적용하기 직전에 workload --format json 으로 저장한 파일<br>`--format` (text, json)<br>`--min-calls` 적용 뒤 이 횟수 이상 실행된 쿼리만 판정 (기본 5)<br>`--no-log` |
| `report` | JSON 결과를 HTML 리포트 파일 하나로 | **`--in`** workload / compare / effect / plan-log / index-check / health / trend / rewrite 의 JSON 파일. 여러 번 지정 가능<br>**`--out`** 만들 HTML 파일 (권한 600)<br>`--title`<br>`--author` 작성자 (표지에 표시)<br>`--force` 이미 있는 파일을 덮어씀 |
| `rewrite` | 쿼리 모양의 문제를 찾고 고친 쿼리의 cost 비교 | **`--dsn`**<br>`--format` (text, json)<br>`--sql` 이 쿼리 하나만. 생략하면 pg_stat_statements 상위 쿼리<br>`--top` 확인할 쿼리 수 (기본 50)<br>`--sort` (total, mean, calls)<br>`--min-calls`<br>`--db` 대상 DB (기본: 접속한 DB)<br>`--search-path` 스키마를 생략한 쿼리를 해석할 search_path |
| `script` | 추천을 적용용 / 되돌리기용 SQL 파일로 | **`--in`** workload --format json 으로 저장한 파일<br>**`--out`** 만들 파일 (예: apply.sql → apply.sql, apply_rollback.sql)<br>`--index` 이 번호의 추천만 (여러 번 지정 가능)<br>`--with-cleanup` 기존 인덱스 삭제도 주석으로 넣음<br>`--force` 이미 있는 파일을 덮어씀 |
| `capture` | 지금의 통계를 파일로 저장 (trend 용) | **`--dsn`**<br>**`--dir`** 저장할 디렉토리 (파일 권한 600)<br>`--db` 대상 DB (기본: 접속한 DB) |
| `trend` | capture 파일들로 기간 비교 | `--dir` capture 로 저장한 디렉토리 (최근 3개 사용)<br>`--file` 비교할 파일 3개. A~B 구간과 B~C 구간을 비교<br>`--db` 디렉토리에 여러 DB 가 섞여 있을 때<br>`--format` (text, json) |
| `rules` | 기준값과 규칙 보기 / 규칙 파일 확인 | `--dump` 지금 쓰는 값을 규칙 파일 형식으로 출력<br>`--check` 규칙 파일이 맞는지 확인하고 달라지는 값 표시 |
| `analyze` | 진단만 | `--dsn`<br>`--sql`<br>`--plan-file`<br>`--format` (text, json)<br>`--analyze` 실제 실행해서 실측 비교 (DML 은 ROLLBACK)<br>`--no-analyze` 추정 플랜만 (기본) |
| `verify` | 인덱스 1개 hypopg 검증 | **`--dsn`**<br>**`--sql`**<br>**`--index`**<br>`--format` (text, json) |
| `hint` | 힌트 1개 pg_hint_plan 실험 | **`--dsn`**<br>**`--sql`**<br>`--format` (text, json)<br>`--analyze` 실제 실행해서 실측 비교 (DML 은 ROLLBACK)<br>`--no-analyze` 추정 플랜만 (기본)<br>`--advice` PG19 이상의 pg_plan_advice. 예: "HASH_JOIN(c)", "INDEX_SCAN(o o_cid_idx)"<br>`--hint` 예: "HashJoin(o c)", "IndexScan(o)", "Leading(c o)"<br>`--expect` 적용 확인용 노드 타입 (예: "Hash Join") |
| `stats` | 쿼리 테이블 통계 / vacuum 상태 | **`--dsn`**<br>**`--sql`**<br>`--format` (text, json) |
| `index-check` | DB 전체 인덱스 점검 | **`--dsn`**<br>`--format` (text, json)<br>`--min-scans`<br>`--exact-bloat` pgstatindex 로 블로트 실측 (인덱스 전체 읽음)<br>`--node` HA 의 다른 노드 (여러 번 지정). 미사용 인덱스를 모든 노드의 사용 횟수로 판단. --dsn 과 다른 부분만 적어도 됨. 예: --node "host=10.0.0.2" --node "host=10.0.0.3" |
| `health` | DB 전체 상태 점검 (VACUUM / 외래키 / 시퀀스 / 설정 / 복제 슬롯 등) | **`--dsn`**<br>`--format` (text, json)<br>`--ram` 서버 메모리 (예: 64GB). 권한이 있으면 서버에서 읽으므로 생략 가능<br>`--only` (vacuum, schema, config, activity) 이 분야만 점검 (여러 번 지정 가능)<br>`--no-log` |
<!-- commands:end -->

`compare` 는 `--dsn` 과 `--after` 중 하나, `hint` 는 `--hint` 와 `--advice` 중 하나, `trend` 는 `--dir` 와 `--file` 중 하나, `analyze` 는 `--plan-file` 또는 `--dsn` + `--sql` 이 필요하다.

## 5. 그대로 쓰는 절차

```bash
D="host=10.0.0.1 port=5432 dbname=app user=pgplanwise"

# 점검
python3 pgplanwise.py health --dsn "$D" --ram 64GB
python3 pgplanwise.py workload --dsn "$D" --top 20

# 적용과 확인
python3 pgplanwise.py workload --dsn "$D" --format json --no-log > before.json
python3 pgplanwise.py script --in before.json --out apply.sql --index 1 --index 2
psql "$D" -f apply.sql                    # 사람이 검토한 뒤, 권한 있는 계정으로
python3 pgplanwise.py effect --before before.json --dsn "$D"
psql "$D" -f apply_rollback.sql           # 되돌릴 때

# 업그레이드 비교
python3 pgplanwise.py snapshot --dsn "host=old dbname=app user=postgres" --out before.json
python3 pgplanwise.py compare --before before.json --dsn "host=new dbname=app user=postgres"

# 제출용
python3 pgplanwise.py report --in before.json --title "운영 DB 점검" --author "이름" --out report.html
```

점검 전용 계정: `CREATE ROLE pgplanwise LOGIN PASSWORD '...'; GRANT pg_read_all_data, pg_read_all_stats TO pgplanwise;` (PG14 이상)

## 6. 결과 해석

- `[!!]` 심각, `[! ]` 주의, `[  ]` 참고, `[i ]` 정보. JSON 의 `severity` 는 high / medium / low / info
- "추정 절감" = 총 실행시간 × cost 감소율. 우선순위용 숫자
- "쓰기 부담" = 쓰기 행 수 × 가정 시간(기본 10us). ⚠ 가 붙으면 쓰기 부담이 절감보다 큼
- "LIMIT 값이 $n" 표시: 플래너가 전체의 10% 를 읽는다고 가정한 결과라 실제와 다를 수 있음. 실제 값으로 `tune`
- 추천 순서: 인덱스 → 쿼리 수정 → 통계 → 설정 → 힌트. 힌트는 마지막 수단
- `dead 100%` 나 "ANALYZE 없음" 이 보이면 VACUUM / ANALYZE 를 먼저 하고 다시 진단
- `effect` 에서 시간만 줄고 읽은 블록 수가 그대로면 캐시나 부하 차이일 수 있음

주요 규칙: `seq_scan_inefficient` 대부분 버리는 전체 스캔 / `index_then_filter` 인덱스 뒤에 많이 버림 / `sort_for_limit` LIMIT 때문에 전체 정렬 / `nested_loop_many_loops` 안쪽 반복 / `correlated_subquery` 상관 서브쿼리 / `function_on_column` 컬럼에 함수 / `implicit_cast_on_column` 컬럼 형변환 / `like_leading_wildcard` `LIKE '%..'` / `or_condition_seq_scan` OR / `bad_estimate` 행 수 추정 10배 오차 / `sort_spill_to_disk`, `hash_spill_to_disk` work_mem 부족 / `high_heap_fetches` VACUUM 필요 / `jit_overhead` JIT 과다

## 7. 자주 나는 오류

| 오류 (한국어 / 영어) | 조치 |
|---|---|
| `SyntaxError: future feature annotations is not defined` | pgtune 1.5.0 이하를 Python 3.6 으로 실행한 것. 새 버전을 쓰거나 Python 3.7 이상으로 실행 |
| DB 접속 실패 / cannot connect to the database | 아래 psql 원문을 보고 주소, 포트, pg_hba.conf, 비밀번호 확인 |
| psql 이 없음 / psql not found | 클라이언트 설치 또는 PATH |
| pg_stat_statements 가 접속한 DB 에 없음 / is not installed in the connected database | preload 등록 → 재시작 → `CREATE EXTENSION` |
| 다른 계정의 쿼리가 보이지 않음 / queries of other roles are not visible | `GRANT pg_read_all_stats TO 계정` |
| hypopg extension 미설치 / hypopg is not installed | `CREATE EXTENSION hypopg` |
| LOAD 'pg_hint_plan' 권한 없음 / no permission to LOAD | superuser 로 실행. 인덱스 추천에는 영향 없음 |
| unrecognized arguments: --statement-timeout | 전역 옵션은 명령 **앞에** |
| 적용할 추천이 없음 / no recommendation to apply | `workload` 결과에 추천 인덱스가 없음 |
| 메이저 버전이 다름 / major version differs | `effect` 대신 `snapshot` / `compare` |
| CREATE INDEX CONCURRENTLY cannot run inside a transaction block | `psql -1` 을 빼고 실행 |

## 8. 하지 못하는 것 (할 수 있다고 답하지 말 것)

- 추천 자동 적용, 실시간 화면, 그래프, 알림
- PostgreSQL 12 이하, 다른 DBMS, Windows 에서의 동작 (확인하지 않음)
- GIN / GiST 인덱스의 효과 검증, 범위 조건의 값 쏠림 반영
- text 형식 auto_explain 로그, syslog 로 보낸 로그
- DELETE / VACUUM / WAL 증가를 포함한 정확한 쓰기 비용 계산

## 9. JSON 을 다룰 때

모든 JSON 은 `schema_version`, `command`, `generated_at`, `rules` 로 시작한다. 시간은 ms. 형식 전체는 `docs/json.md`, `docs/workload_json.md`, `docs/compare_json.md`. 모르는 필드는 무시한다. 1.x 동안 필드를 없애지 않는다.
