# workload JSON 형식 (schema_version 1)

`pgplanwise.py workload --format json` 의 표준 출력입니다. pgmon 저장소에 쌓거나 Grafana 에서 읽을 때 이 문서를 기준으로 합니다.

- 필드 **추가**는 `schema_version` 을 올리지 않습니다. 모르는 필드는 무시하세요.
- 필드 삭제 / 이름·의미 변경은 `schema_version` 을 올립니다.
- 성공하면 종료 코드 0 (건너뛴 쿼리가 있어도 0), 실패하면 1 이고 stdout 은 비어 있습니다 (이유는 stderr).
- 시간은 ms, cost 는 플래너 cost (단위 없음) 입니다.
- `queryid` 는 **문자열**입니다. 64비트 정수라 JavaScript / Grafana 에서 숫자로 읽으면 끝자리가 바뀝니다.
- 쿼리 원문이 들어 있습니다. 보통 값은 `$1` 로 가려지지만, 저장하는 쪽의 접근 권한을 확인하세요.

## 최상위

| 필드 | 형 | 내용 |
|---|---|---|
| `schema_version` | int | 이 형식의 버전 |
| `command` | string | `"workload"` |
| `rules` | object / null | 규칙 파일을 썼으면 `{version, sha256, file}` |
| `generated_at` | string | 생성 시각 (ISO 8601, UTC) |
| `database` | string | 진단한 DB |
| `server_version` / `server_version_num` | string / int | 예: `"18.7"` / `180007` |
| `stats_since` | string \| null | pg_stat_statements 집계 시작 (PG13 은 null) |
| `options` | object | 실행 옵션 `top`, `sort`, `min_calls`, `search_path`, `write_cost_us` |
| `summary` | object | 아래 |
| `indexes` | array | 추천 인덱스, 우선순위 순 |
| `cleanup` | object | 기존 인덱스 정리 후보 (아래) |
| `statistics` | array | `CREATE STATISTICS` 추천 (아래) |
| `special_indexes` | array | GIN / GiST / LIKE 용 인덱스 후보 (아래) |
| `partitioning` | array | 파티셔닝을 검토할 테이블 (아래) |
| `queries` | array | 진단한 쿼리 |
| `skipped` | array | 건너뛴 쿼리와 이유 |
| `excluded_candidates` | array | 추천에서 뺀 후보 `{ddl, reason, detail}` |
| `limits` | array | 이 결과 전체에 적용되는 한계 `{code, message}` |

## summary

| 필드 | 내용 |
|---|---|
| `queries` / `diagnosed` / `skipped` | 대상 / 진단 / 건너뜀 쿼리 수 (대상 = 진단 + 건너뜀) |
| `db_total_ms` | 이 DB 의 pg_stat_statements 총 실행시간 (보이는 것만) |
| `diagnosed_total_ms` | 그중 진단한 쿼리의 합 |
| `hidden_statements` | 권한이 없어 안 보이는 항목 수. 0 이 아니면 `pg_read_all_stats` 필요 |
| `system_queries_excluded` | 카탈로그 조회 / 상태 확인용이라 뺀 쿼리 수 |
| `hypopg` | 가상 인덱스 검증을 했는지. false 면 `indexes` 는 전부 미검증 후보 |

## indexes[]

| 필드 | 형 | 내용 |
|---|---|---|
| `priority` | int | 1 부터. `estimated_net_ms` 가 큰 순 (미검증이면 관련 쿼리의 총 실행시간 순) |
| `table` / `columns` | string / array | 예: `"app.orders"` / `["cust_id", "created_at DESC"]` |
| `include` | array | INCLUDE 컬럼. 없으면 빈 배열 |
| `predicate` | string \| null | partial 인덱스의 WHERE 조건 |
| `ddl` | string | `CREATE INDEX ...;` |
| `ddl_concurrently` | string \| null | 운영용 DDL. 파티션 부모 테이블은 null |
| `verified` | bool | hypopg 로 플래너가 쓰는 것을 확인했는지 |
| `estimated_saved_ms` | number \| null | Σ(총 실행시간 × cost 감소율). 집계 기간 동안의 합. 미검증이면 null |
| `estimated_saved_pct` | number \| null | 위 값 ÷ `diagnosed_total_ms` × 100 |
| `write_rows` | int | 집계 기간에 이 인덱스를 고쳤어야 할 쓰기 행 수 |
| `estimated_write_ms` | number | `write_rows` × `options.write_cost_us` |
| `estimated_net_ms` | number \| null | `estimated_saved_ms` - `estimated_write_ms`. **음수일 수 있음** (쓰기 부담이 더 큼) |
| `estimated_size_bytes` | int \| null | hypopg 예상 크기. 중복 압축이 반영되지 않아 실제보다 클 수 있음 |
| `existing_index_count` | int | 이 테이블에 이미 있는 인덱스 수 |
| `total_calls` | int | 도움 되는 쿼리들의 호출 수 합 |
| `queries` | array | 도움 되는 쿼리 (아래) |
| `replaces_existing` | array | 이 인덱스로 대체될 수 있는 기존 인덱스 (제약용 제외) |
| `invalid_existing` | array | 같은 키의 INVALID 인덱스 |
| `brin_alternative` | 훨씬 작은 BRIN 으로 대신할 수 있으면 `{ddl, estimated_size_bytes, benefit_kept_pct, correlation}`. `benefit_kept_pct` 는 플래너 추정으로 B-tree 효과의 몇 % 인지, `correlation` 은 저장 순서와 값의 상관. 아니면 null |

`indexes[].queries[]` : `queryid`, `rank`, `calls`, `cost_before`, `cost_after`, `improvement_pct`, `estimated_saved_ms`

`cost_before` 는 먼저 고른 인덱스가 이미 있다고 본 cost 이고, `improvement_pct` 는 **원래 cost** 대비 이 인덱스가 더 줄인 비율입니다.
그래서 인덱스별 절감 시간을 더해도 이중으로 세지 않습니다.

## cleanup

| 필드 | 내용 |
|---|---|
| `items` | 정리 후보 (아래). 없으면 빈 배열 |
| `stats_since` | 사용 횟수(`idx_scan`) 집계 시작. 알 수 없으면 `"불명"`, 후보가 없으면 null |
| `ha` | 스탠바이가 있거나 스탠바이에서 실행함. `idx_scan` 은 `nodes` 의 합계 |
| `nodes` | 사용 횟수를 확인한 노드 `{node, standby, stats_since}`. `node` 는 `호스트:포트`, `standby` 는 bool |
| `nodes_missing` | 확인하지 못한 노드 수(최소). 0 이 아니면 `unused` 를 믿지 말 것 (`--node` 로 추가) |

| `cleanup.items[]` | 내용 |
|---|---|
| `index` / `table` / `definition` | 이름 / 테이블 / 만든 DDL |
| `reasons` | `replaced` 추천이 대신함, `duplicate` 중복, `unused` 사용 기록 없음, `invalid`. 여러 개일 수 있음 |
| `covered_by` | 대신하는 추천 또는 기존 인덱스. 없으면 null |
| `ddl` | `DROP INDEX CONCURRENTLY ...;` (출력만 함) |
| `size_bytes` / `idx_scan` | 크기 / 사용 횟수 (확인한 노드의 합계) |
| `idx_scan_by_node` | 노드별 사용 횟수 `{"호스트:포트": 횟수}` |
| `write_rows` / `estimated_write_saved_ms` | 지우면 줄어드는 쓰기 행 수 / 추정 시간 |
| `workload_checked` | 숨겨도 **진단한** 쿼리가 나빠지지 않는 것을 확인했는지. 건너뛴 쿼리(`summary.skipped`)는 포함하지 않음 |

## special_indexes[]

| 필드 | 내용 |
|---|---|
| `table` / `column` | 대상 |
| `method` / `operator_class` | `gin`, `gist`, `btree` / 연산자 클래스 (기본이면 null) |
| `ddl` / `ddl_concurrently` | `indexes` 와 같음 |
| `extension` | 먼저 만들어야 하는 확장. 없으면 null |
| `verified` | hypopg 로 확인했는지. GIN / GiST 는 항상 false |
| `matched_rows_pct` | 조건에 맞는 행의 비율 (%) |
| `total_ms` | 관련 쿼리의 총 실행시간 (절감 시간이 아님) |
| `message` / `queries` | 설명 / 관련 쿼리 `{queryid, rank, calls}` |

## partitioning[]

| 필드 | 내용 |
|---|---|
| `table` / `column` | 대상과 기준 컬럼 |
| `size_bytes` / `rows` / `span_days` | 크기 / 행 수 / 값의 기간(일) |
| `period` / `partitions` | 권하는 단위 (`년`, `분기`, `월`, `주`, `일`) / 예상 개수 |
| `queries_using_pct` | 진단한 쿼리 중 이 컬럼으로 거르는 것의 시간 비율 (%) |
| `deleted_rows` / `delete_ms` | 통계 기간에 이 컬럼 조건으로 지운 행 / 걸린 시간 |
| `ddl_template` / `notes` / `queries` | 파티션 절 / 주의할 것 / 관련 쿼리 `{queryid, rank}` |

## statistics[]

추정 행 수와 호출당 실제 행 수가 10배 이상 다르고, 테이블 표본(최대 3만 행)에서 컬럼끼리 얽힌 것이 확인된 경우만 들어갑니다.

| 필드 | 내용 |
|---|---|
| `table` / `columns` | 대상 |
| `kind` | `dependencies` (`=` 조건) / `ndistinct` (`GROUP BY`) |
| `ddl` / `analyze` | 실행할 문장 2개 (출력만 함) |
| `correlation_pct` | 표본에서 확인한 정도 (%). 100 이면 한 컬럼이 다른 컬럼을 완전히 정함 |
| `message` | 사람이 읽는 설명 |
| `queries` | 관련 쿼리 `{queryid, rank, estimated_rows, actual_rows}`. `estimated_rows` 지금 추정, `actual_rows` 호출당 실제 |

## queries[] 와 skipped[] 공통

| 필드 | 내용 |
|---|---|
| `queryid` | pg_stat_statements queryid (문자열) |
| `rank` | 정렬 기준 순위 (진단 / 건너뜀 통합) |
| `query` | 정규화된 원문 |
| `calls` / `total_ms` / `mean_ms` / `rows` | 호출 수 / 총·평균 실행시간 / 행 수 |
| `shared_blks_hit` / `shared_blks_read` / `temp_blks_written` | 블록 수 합계 |

## queries[] 만

| 필드 | 내용 |
|---|---|
| `plan_type` | `generic` ($n 을 둔 일반 계획) / `literal` (값이 없거나 그대로 있는 쿼리) |
| `cost` | 현재 cost. `skew[].by_value` 가 있으면 두 값의 cost 를 비율로 가중 평균한 값 |
| `cost_after` | 추천 인덱스를 **모두** 적용했을 때 cost (hypopg 없으면 null) |
| `tables` | 읽는 테이블 (파티션은 자식 이름) |
| `findings` | 규칙 진단 `{rule, severity, node_type, relation, message, evidence, suggestion}`. severity: high / medium / low / info. `evidence` 내용은 규칙마다 다르며 고정하지 않음 |
| `index_priorities` | 도움 되는 추천 인덱스의 `priority` 목록 |
| `skew` | 값 쏠림 (아래). 없으면 빈 배열 |
| `notes` | 이 쿼리에만 해당하는 주의 `{code, message}` |

`queries[].skew[]` : 일반 계획의 가정과 실제 값 분포가 크게 다른 `컬럼 = $n` 조건. 실제 값은 넣지 않습니다.

| 필드 | 내용 |
|---|---|
| `table` / `column` | 대상 |
| `kind` | `rare` 드문 값이면 인덱스가 유리할 수 있음 (지금 전체 스캔) / `common` 흔한 값이면 추정보다 효과가 작을 수 있음 |
| `assumed_pct` | 일반 계획이 가정한 비율 (%) |
| `rarest_pct` / `commonest_pct` | 통계상 가장 드문 / 흔한 값의 비율 (%) |
| `message` | 사람이 읽는 설명 |
| `by_value` | 통계의 흔한 값 / 드문 값을 넣어 본 결과 (아래). 쿼리마다 쏠림이 가장 큰 컬럼 하나만. 나머지는 null |
| `partial_index` | 드문 값만 담는 인덱스를 확인한 결과 또는 null: `ddl_template` (값 자리는 `<드문 값>`), `cost_before`, `cost_after`, `estimated_size_bytes` |

`queries[].skew[].by_value` : 점수에 반영된 값별 cost. 실제 값은 넣지 않습니다.

| 필드 | 내용 |
|---|---|
| `common_share_pct` | 흔한 값으로 조회하는 비율 (%) |
| `basis` | 그 비율의 근거. `rows` 호출당 반환 행 수로 계산 / `frequency` 알 수 없어 값의 빈도만큼 조회한다고 가정 |
| `common_cost` / `rare_cost` | 흔한 값 / 드문 값일 때 현재 cost |
| `common_cost_after` / `rare_cost_after` | 추천 인덱스를 모두 적용했을 때 (hypopg 없으면 null) |

## skipped[] 만

| 필드 | 내용 |
|---|---|
| `reason` | 아래 코드 |
| `message` | 사람이 읽는 설명 |

## 코드 값

| 위치 | 코드 |
|---|---|
| `skipped[].reason` | `explain_failed`, `guard_rejected` (한 문장이 아니거나 해석 불가) |
| `limits[].code` | `generic_plan`, `estimate_only`, `write_cost` |
| `queries[].notes[].code` | `in_list_squashed`, `limit_param`, `limit_inferred`, `like_param`, `rewritten` |
| `excluded_candidates[].reason` | `existing_index`, `merged`, `no_gain`, `too_many`, `error` |

## 예: 저장한 JSON 을 표로 펼치기

`tune_json(ts timestamptz, doc jsonb)` 에 저장했다고 할 때 추천 인덱스 목록:

```sql
SELECT t.ts, x->>'table' AS tbl, x->>'ddl' AS ddl,
       (x->>'estimated_net_ms')::numeric AS net_ms, (x->>'total_calls')::bigint AS calls
FROM tune_json t, jsonb_array_elements(t.doc->'indexes') x
ORDER BY t.ts DESC, (x->>'priority')::int;
```
