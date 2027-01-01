# JSON 출력 형식 (schema_version 1)

모든 명령은 `--format json` 을 지원하고, 결과는 항상 객체 하나입니다. (`snapshot`, `capture`, `script`, `report`, `rules` 는 이 형식을 쓰지 않음)

| 공통 필드 | 내용 |
|---|---|
| `schema_version` | 이 형식의 버전. 필드 추가는 올리지 않음 |
| `command` | `tune`, `workload`, `compare`, `analyze`, `verify`, `hint`, `stats`, `index-check`, `plan-log`, `effect`, `health`, `rewrite`, `trend` |
| `generated_at` | 생성 시각 (ISO 8601, UTC) |
| `rules` | 규칙 파일을 썼으면 `{version, sha256, file}`, 아니면 null |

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
| `hint_available` / `hint_message` | 계획 실험을 할 수 있는지 / 못 하는 이유 |
| `hint_backend` | `pg_hint_plan` 또는 `pg_plan_advice` (PG19 이상). 못 쓰면 null |
| `results` | `{kind, label, target, applied, plan_changed, cost_before, cost_after, ms_before, ms_after, verdict, detail}`. kind: hint / setting |

## stats

| `tables[]` 필드 | 내용 |
|---|---|
| `relation` / `size` | 테이블 / 크기 (사람이 읽는 형태) |
| `live` / `dead` / `mod_since_analyze` / `reltuples` | 행 수 / 죽은 행 / 마지막 ANALYZE 뒤 바뀐 행 / 플래너가 아는 행 수 |
| `last_analyze` / `last_vacuum` | 시각. 없으면 `"없음"` |
| `issues` / `actions` | 문제 / 조치 SQL |

## effect

| 필드 | 내용 |
|---|---|
| `database` / `server_version` / `stats_since` | 대상과 pg_stat_statements 집계 시작 (PG13 은 null) |
| `before_at` | 기준 `workload` JSON 을 만든 시각 |
| `stats_reset_between` | 그 사이 통계가 초기화됐는지. true 면 초기화 뒤의 실행만 비교 |
| `options` | `min_calls` |
| `summary` | `slower`, `faster`, `same`, `no_data` 쿼리 수, `indexes_applied` / `indexes_recommended`, `saved_ms` 적용 뒤 실행 전체의 절약 시간 합 (음수면 더 걸림), `saved_ms_by_indexes` 그중 적용된 추천 인덱스와 관련된 쿼리 |
| `indexes` | `{priority, ddl, index}`. `index` 는 실제로 만들어진 인덱스 이름, 없으면 null |
| `queries` | 아래 |

| `queries[]` 필드 | 내용 |
|---|---|
| `queryid` / `rank` / `query` | 기준 파일의 값 |
| `verdict` | `faster`, `slower`, `same` (차이 20% 이내), `no_data` (적용 뒤 실행이 `min_calls` 미만) |
| `calls_before` / `calls_after` | 기준까지의 누적 / 그 뒤의 호출 수 |
| `mean_ms_before` / `mean_ms_after` / `change_pct` | 평균 시간과 변화율 (%). `no_data` 면 뒤의 두 값은 null |
| `blocks_before` / `blocks_after` | 호출당 읽은 블록 (캐시 포함). 시간만 바뀌고 이 값이 같으면 캐시나 부하 차이일 수 있음 |
| `saved_ms` | (전 평균 - 후 평균) × `calls_after` |
| `indexes_applied` | 이 쿼리와 관련되고 실제로 적용된 추천 번호 |

## plan-log

쿼리와 진단 근거의 실제 값은 `?` 로 가려져 있습니다.

| 필드 | 내용 |
|---|---|
| `files` / `period` | 읽은 파일 이름 / 로그의 처음과 끝 시각 `{from, to}` |
| `database` / `server_version` | `--dsn` 을 줬을 때만. 아니면 null |
| `summary` | `plans` 읽은 계획 수, `queries` 쿼리 종류, `diagnosed`, `total_ms`, `text_format_plans` text 형식이라 못 읽은 수, `broken_plans` 깨진 수, `hypopg` |
| `indexes` | `--dsn` 이 있으면 `workload` 의 `indexes` 와 같고 `queryid` 대신 `query_id`. 없으면 `verified` 가 false 인 후보 |
| `statistics` / `special_indexes` / `skipped` | `workload` 와 같은 뜻 (`query_id` 사용). `skipped` 는 인덱스 검증만 못 한 쿼리 |
| `queries` | `{query_id, rank, query, calls, total_ms, mean_ms, max_ms, analyzed, tables, findings, hotspots}`. 가장 느렸던 실행 기준 |

`query_id` 는 값을 가린 쿼리의 해시라 pg_stat_statements 의 `queryid` 와 다릅니다.

## index-check

| 필드 | 내용 |
|---|---|
| `database` / `server_version` / `stats_since` | 대상과 사용 횟수 집계 시작 (알 수 없으면 `"불명"`) |
| `nodes` / `nodes_missing` | 확인한 노드 `{node, standby, stats_since}` / 확인하지 못한 노드 수 |
| `issues` | `{issue, severity, index_name, table_name, message, evidence, suggestion}` |

`issue`: `unused`, `rarely_used`, `duplicate`, `large_index`, `bloated`, `invalid`

## health

| 필드 | 내용 |
|---|---|
| `database` / `server_version` / `standby` / `stats_since` | 대상. 스탠바이면 VACUUM / 체크포인트 항목은 점검하지 않음 |
| `ram_bytes` / `ram_source` | 서버 메모리와 출처 (`option` `--ram`, `server` 서버에서 읽음). 모르면 null |
| `summary` | 심각도별 개수 `high`, `medium`, `low`, `info` |
| `findings` | `{category, check, severity, object, message, suggestion, sql, evidence}`. 심각도 순 |
| `skipped` | 권한 등으로 점검하지 못한 것 `{category, check, message}` |

`category`: `vacuum`, `schema`, `config`, `activity`. `object` 는 테이블, 설정, pid 등이고 없으면 null. `sql` 은 실행할 문장 배열(없으면 빈 배열).

| `category` | `check` |
|---|---|
| `vacuum` | `xid_wraparound`, `long_transaction`, `prepared_transaction`, `autovacuum_off`, `dead_tuples`, `vacuum_threshold`, `stale_statistics`, `low_hot_update`, `table_bloat` |
| `schema` | `fk_without_index`, `sequence_exhaustion`, `no_primary_key` |
| `config` | `unsafe_setting`, `pending_restart`, `memory_setting`, `checkpoint`, `work_mem`, `work_mem_query`, `no_pg_stat_statements`, `random_page_cost`, `idle_timeout` |
| `activity` | `checksum_failure`, `cache_hit`, `deadlocks`, `replication_slot`, `connections`, `lock_wait`, `heavy_seq_scan` |

## rewrite

| 필드 | 내용 |
|---|---|
| `database` / `server_version` | 대상 |
| `summary` | `queries` 확인한 쿼리, `with_suggestions` 제안이 있는 쿼리 |
| `queries` | `{queryid, rank, query, calls, total_ms, suggestions}`. `--sql` 이면 queryid 와 통계는 null |

`suggestions[]` : `check` 종류, `message`, `suggestion`, `rewritten` 고친 쿼리 (결과가 같은 경우만, 아니면 null), `cost_before` / `cost_after`

`check`: `date_cast`, `any_array_column`, `not_in_subquery`, `count_exists`, `offset_paging`, `order_by_random`, `union_dedup`, `function_on_join`, `to_char_filter`, `distinct_on_join`

## trend

| 필드 | 내용 |
|---|---|
| `database` / `server_version` | 대상 |
| `before` / `after` | 이전 구간 / 최근 구간 `{from, to, total_ms}` |
| `stats_reset_between` | 그 사이 통계가 초기화되거나 밀려난 쿼리가 있는지 |
| `queries` | 달라진 쿼리 (최대 50개, `extra_ms` 큰 순) |
| `growth` | 1MB 이상 커진 테이블 (최대 20개) `{table, bytes, grown_bytes, bytes_per_day, new}`. 인덱스와 TOAST 포함 |
| `total_bytes` / `bytes_per_day` | DB 전체 크기 / 하루 증가량. 기간이 반나절보다 짧으면 null |

`queries[]` : `queryid`, `query`, `kinds` (`slower` 평균 1.5배 초과, `new` 새로 나타남, `more_calls` 시간당 호출 3배 초과), `calls_before` / `calls_after`,
`mean_ms_before` / `mean_ms_after`, `blocks_before` / `blocks_after` (호출당), `total_ms_after`, `extra_ms` 이전과 같은 속도였다면 걸렸을 시간과의 차이
