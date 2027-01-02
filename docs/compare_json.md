# compare JSON 형식 (schema_version 1)

`pgplanwise.py compare --format json` 의 표준 출력입니다. 필드 추가는 `schema_version` 을 올리지 않습니다.
`queryid` 는 문자열이고, 시간은 ms, cost 는 플래너 cost 입니다. 쿼리 원문이 들어 있습니다.

| 필드 | 내용 |
|---|---|
| `schema_version` / `command` | 이 형식의 버전 / `"compare"` |
| `rules` | 규칙 파일을 썼으면 `{version, sha256, file}`, 아니면 null |
| `generated_at` | 생성 시각 (ISO 8601, UTC) |
| `before` / `after` | 구버전 / 신버전: `server_version`, `server_version_num`, `database`, `generated_at` |
| `summary` | 상태별 쿼리 수 (아래 상태가 모두 들어 있음) |
| `settings_changed` | 달라진 플래너 설정 `name`, `before`, `after` |
| `tables_differ` | 비교 조건이 다른 테이블만: `table`, `rows_before`, `rows_after`, `analyzed_after`, `missing_indexes` |
| `queries` | 쿼리별 결과. 상태 순, 같은 상태 안에서는 구버전 총 실행시간 순 |

## queries[]

| 필드 | 내용 |
|---|---|
| `queryid` / `rank` / `query` | 구버전 기준 |
| `calls` / `total_ms` / `mean_ms` / `rows` | 구버전 pg_stat_statements 값 |
| `status` | 아래 |
| `cost_before` / `cost_after` | 구할 수 없으면 null |
| `differences` | 계획 차이 (사람이 읽는 문장) |
| `advice` | 확인할 것 (사람이 읽는 문장) |
| `plan_advice` | PG19 이상에서 나빠진 쿼리를 구버전 계획으로 되돌리는 advice `{advice, cost}`. 신버전에서 같은 계획이 되는 것을 확인한 경우만, 아니면 null |
| `message` | 오류 / 비교하지 못한 이유. 없으면 null |

| `status` | 뜻 |
|---|---|
| `error` | 구버전에서는 됐는데 신버전에서 오류 |
| `worse` | 계획이 바뀌고 cost 가 1.2배 초과 |
| `cost_up` | 계획은 같은데 cost 가 2배 이상 — 데이터 / 통계 차이 의심 |
| `changed` | 계획이 바뀌었지만 cost 는 비슷 |
| `better` | 계획이 바뀌고 cost 가 1/1.2 미만, 또는 계획은 같은데 cost 가 절반 이하 |
| `same` | 같음 |
| `not_compared` | 구버전에서 계획을 못 구했거나 신버전 파일에 없음 |

## 스냅샷 파일

`pgplanwise.py snapshot --out` 이 만드는 파일은 compare 입력용입니다. `kind` = `pgplanwise_snapshot` 과 자체 `schema_version` 이 있고,
내용(설정, 테이블 크기와 인덱스, 쿼리별 EXPLAIN 계획)은 pgplanwise 내부 형식이라 다른 도구에서 읽는 용도로는 보장하지 않습니다.
