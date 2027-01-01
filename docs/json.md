# JSON 출력 형식 (schema_version 1)

모든 명령은 `--format json` 을 지원하고, 결과는 항상 객체 하나입니다. (`snapshot` 은 파일을 만들 뿐 JSON 출력이 없음)

| 공통 필드 | 내용 |
|---|---|
| `schema_version` | 이 형식의 버전. 필드 추가는 올리지 않음 |
| `command` | `tune`, `workload`, `compare`, `analyze`, `verify`, `hint`, `stats`, `index-check` |
| `generated_at` | 생성 시각 (ISO 8601, UTC) |

`workload` 는 [workload_json.md](workload_json.md), `compare` 는 [compare_json.md](compare_json.md). 나머지는 아래입니다.
시간은 ms, cost 는 플래너 cost 입니다. 쿼리 조건의 실제 값이 `evidence` 등에 들어갈 수 있으니 취급에 주의하세요.

## tune

| 필드 | 내용 |
|---|---|
| `diagnosis` | 아래 analyze 와 같음 |
| `stats` | 아래 stats 의 `tables` 와 같음 |
| `extended_statistics` | `CREATE STATISTICS` 추천 `table`, `columns`, `kind`, `ddl`, `analyze`, `correlation_pct`, `estimated_rows`, `actual_rows`. `--analyze` 일 때만 |
| `index_verified` | 검증한 후보. 아래 verify 와 같음 |
| `recommended_indexes` | 그중 추천하는 DDL (문자열 배열) |
| `index_failed` | 검증하지 못한 후보 `{ddl, reason}` |
| `experiments` | 아래 hint 와 같음 |

## analyze

| 필드 | 내용 |
|---|---|
| `planning_time_ms` / `execution_time_ms` | 실행하지 않았으면 execution_time_ms 는 null |
| `analyzed` | 실제 실행한 계획인지 |
| `settings` | 기본값과 다른 플래너 설정 |
| `relations` | 읽는 테이블 |
| `findings` | 진단 `{rule, severity, node_type, relation, message, evidence, suggestion}`. severity: high / medium / low / info |
| `hotspots` | 시간을 많이 쓴 노드 최대 5개 `{node_type, relation, exclusive_ms, total_ms, rows}` |
| `index_candidates` | 검증 전 후보 `{relation, columns, reason, ddl}` |
| `hint_experiments` | 시험해 볼 힌트 `{hint, target, reason, expect, extra}` |

## verify

| 필드 | 내용 |
|---|---|
| `index_ddl` | 검증한 인덱스 |
| `baseline_cost` / `indexed_cost` / `improvement_pct` | 전 / 후 cost, 감소율 (%) |
| `adopted_by_planner` | 플래너가 이 인덱스를 쓰는지 |
| `scan_before` / `scan_after` | 그 테이블을 읽는 방식 |

## hint

| 필드 | 내용 |
|---|---|
| `hint_available` / `hint_message` | pg_hint_plan 을 쓸 수 있는지 / 못 쓰는 이유 |
| `results` | `{kind, label, target, applied, plan_changed, cost_before, cost_after, ms_before, ms_after, verdict, detail}`. kind: hint / setting |

## stats

| `tables[]` 필드 | 내용 |
|---|---|
| `relation` / `size` | 테이블 / 크기 (사람이 읽는 형태) |
| `live` / `dead` / `mod_since_analyze` / `reltuples` | 행 수 / 죽은 행 / 마지막 ANALYZE 뒤 바뀐 행 / 플래너가 아는 행 수 |
| `last_analyze` / `last_vacuum` | 시각. 없으면 `"없음"` |
| `issues` / `actions` | 문제 / 조치 SQL |

## index-check

| 필드 | 내용 |
|---|---|
| `database` / `server_version` / `stats_since` | 대상과 사용 횟수 집계 시작 (알 수 없으면 `"불명"`) |
| `nodes` / `nodes_missing` | 확인한 노드 `{node, standby, stats_since}` / 확인하지 못한 노드 수 |
| `issues` | `{issue, severity, index_name, table_name, message, evidence, suggestion}` |

`issue`: `unused`, `rarely_used`, `duplicate`, `large_index`, `bloated`, `invalid`
