# 변경 이력

버전은 `setup.py` 와 `manifest.json` 의 `version`, git 태그 `vX.Y.Z`, 릴리스 파일 `pgplanwise-X.Y.Z.tar.gz` 가 모두 같습니다.
1.6.0 까지의 이름은 pgtune 입니다.

## [1.7.0] - 2027-01-02

- **이름을 pgtune 에서 pgplanwise 로 변경**. 웹의 설정값 계산 도구 PGTune 과 헷갈리지 않게 하기 위한 것으로, 진단 기능은 1.6.0 과 같음
- 실행: `python3 pgplanwise.py <명령>`. 환경변수는 `PGPLANWISE_*`, 로그 폴더는 `pgplanwise_log/`
- **옛 이름도 계속 동작**: `pgtune.py` 로 실행 (이때 로그는 예전처럼 `pgtune_log/`), `PGTUNE_*` 환경변수, 예전에 만든 snapshot / capture 파일
- JSON 변경: snapshot / capture 파일의 `kind` 가 `pgplanwise_snapshot` / `pgplanwise_capture`. 나머지는 같음
- `pip3 install .` 로 설치했으면 `pip3 uninstall pgtune` 후 다시 설치

## [1.6.0] - 2027-01-02

- **영어 지원**: 오류, 안내, `--help` 가 한국어 / 영어 두 가지. 로케일이 UTF-8 이면 한국어, 아니면 영어. `--lang ko|en` 또는 `PGTUNE_LANG` 으로 지정.
  리포트 본문과 로그는 아직 한국어만
- 수정: 로케일이 UTF-8 이 아니면 한글을 출력하다가 `UnicodeEncodeError` 로 죽던 문제. SQL 과 조회 결과의 한글도 깨지지 않음
- 수정: JSON 출력은 로케일과 상관없이 항상 UTF-8
- **Python 3.6 지원**: RHEL / Rocky 8 의 기본 `python3` 로 실행됨 (이전: 3.7 이상). CI 에서 Rocky 8 로 전체 테스트
- DB 접속 실패와 `psql` 이 없는 경우를 SQL 오류와 구분해서 표시
- 문서 정리: README 를 줄이고 `docs/` 에 사용 가이드, 구조, 다른 도구와 비교, 생성형 AI 에 첨부하는 안내서 추가. 문서의 명령과 옵션이 프로그램과 맞는지 테스트로 확인

## [1.5.0] - 2027-01-02

- **`rewrite` 추가**: 쿼리 모양의 문제 10가지를 찾음. 결과가 항상 같은 2가지(날짜 비교, 배열 컬럼)는 고친 쿼리를 만들어 cost 까지 비교
- **`script` 추가**: `workload` 추천을 적용용 / 되돌리기용 SQL 파일로. 인덱스 이름을 정해 두어 정확히 되돌릴 수 있고, 만든 뒤 INVALID 여부를 확인하는 쿼리 포함. 실행은 사람이 함
- **`capture` / `trend` 추가**: 주기적으로 저장한 통계로 두 기간을 비교. 느려진 쿼리, 새 쿼리, 호출 급증, 테이블 증가량
- HTML 리포트에 `trend`, `rewrite` 추가

## [1.4.0] - 2027-01-02

- **PG19 `pg_plan_advice` 지원**: PG19 에서는 `tune` 의 실행계획 실험을 기본 포함된 `pg_plan_advice` 로 함 (`pg_hint_plan` 설치 불필요, 없으면 기존 방식).
  직접 시험: `hint --advice "HASH_JOIN(c)"`
- **업그레이드로 나빠진 계획 되돌리기**: `compare` 가 구버전 계획을 advice 로 옮겨, 신버전(PG19 이상)에서 정말 같은 계획이 되는지 확인한 뒤 보여줌.
  서브쿼리 / 파티션이 섞인 계획은 옮기지 못함
- **규칙 파일**: 판단 기준 43개 변경, 규칙 끄기, 실행계획 규칙 추가를 JSON 파일로. `--rules 파일` 또는 `PGTUNE_RULES`.
  지금 값 보기 / 내보내기 / 확인은 `rules` 명령. 결과 JSON 에 쓴 규칙 파일의 버전과 sha256 이 남음
- JSON 추가: `rules`, `hint_backend`, `compare` 의 `queries[].plan_advice`

## [1.3.0] - 2027-01-02

`workload` 가 B-tree 말고 다른 방법도 찾음 (`plan-log --dsn` 에도 적용, 파티셔닝 제외)

- **BRIN 대안**: 순서대로 쌓이는 큰 테이블의 범위 조회에 B-tree 를 추천할 때, 훨씬 작은 BRIN 으로 되는지 hypopg 로 확인해 함께 표시
- **GIN / GiST / LIKE 인덱스**: `LIKE '%..%'`, `jsonb @>`, 배열, 전문 검색, 범위 타입 조건. 맞는 행이 5% 를 넘으면 제외. hypopg 가 지원하지 않아 "미검증" 으로 표시
- **파티셔닝 검토**: 20GB 이상 테이블에서 기간 조건 조회와 오래된 행 `DELETE` 를 근거로 기준 컬럼과 단위를 제안. 기본키 변경처럼 걸리는 것도 함께 표시
- JSON 추가: `special_indexes`, `partitioning`, `indexes[].brin_alternative`

## [1.2.0] - 2027-01-02

- **`health` 추가**: 쿼리가 느려지는 바탕을 한 번에 점검. 카탈로그와 통계만 읽음. HTML 리포트에도 들어감
  - VACUUM: 트랜잭션 ID 소진, 밀린 autovacuum, 정리를 막는 트랜잭션, 빈 공간 추정, 낡은 통계, 낮은 HOT 비율
  - 구조: 인덱스 없는 외래키, 끝나 가는 시퀀스(컬럼 타입 한계까지 봄), 기본키 없는 테이블
  - 설정: 위험한 설정, 메모리, 체크포인트, pg_stat_statements 의 임시 파일로 계산한 `work_mem`
  - 운영: WAL 을 붙잡은 복제 슬롯, 접속 수, 잠금 대기, 페이지 손상, 전체 스캔이 많은 테이블

## [1.1.0] - 2027-01-01

- **`effect` 추가**: 추천을 적용하기 전과 후의 **실제 실행시간** 비교. 적용 직전의 `workload` JSON 과 지금의 pg_stat_statements 를 빼서 계산하고, 추천 인덱스가 실제로 만들어졌는지도 확인
- **`plan-log` 추가**: auto_explain 로그(stderr / csvlog / jsonlog, `.gz`)의 실제 계획 진단. DB 접속 없이도 되고, `--dsn` 을 주면 인덱스를 묶어 hypopg 로 검증. 값은 `?` 로 가려서 출력
- **`report` 추가**: `workload` / `effect` / `plan-log` / `compare` / `index-check` 의 JSON 을 모아 제출용 HTML 파일 하나로. 외부 주소를 쓰지 않아 폐쇄망에서 열리고, 인쇄하면 A4 PDF
- `<>`, `NOT LIKE` 로만 쓰인 컬럼을 인덱스 후보의 키에 넣던 문제 수정
- 1ms 보다 짧은 시간을 `0.0ms` 대신 소수점 둘째 자리까지 표시

## [1.0.0] - 2027-01-01

명령, 옵션, 종료 코드, JSON 형식을 고정했습니다. 1.x 동안 지키는 범위는 [docs/compat.md](docs/compat.md).

- `--version` 추가
- 모든 명령의 JSON 이 `schema_version`, `command`, `generated_at` 으로 시작. 문서: [docs/json.md](docs/json.md)

**0.x 에서 바꿔야 하는 것**

| 대상 | 전 | 후 |
|---|---|---|
| `index-check --format json` | 배열 | `{..., "issues": [...]}` |
| `stats --format json` | 배열 | `{..., "tables": [...]}` |
| `tune` 의 `index_failed` | `[["DDL", "이유"]]` | `[{"ddl": ..., "reason": ...}]` |
| `python3 index_check.py`, `python3 verifier.py` 직접 실행 | 됨 | 없어짐. `pgtune.py index-check` / `verify` 사용 |

`workload`, `compare` 의 JSON 은 필드 추가뿐이라 그대로 읽을 수 있습니다.

## [0.9.0] - 2027-01-01

- **HA 전체 노드로 미사용 인덱스 판정**: `workload` / `index-check` 에 `--node` 추가. 스탠바이에서만 쓰는 인덱스를 지우라고 하지 않음.
  확인하지 못한 노드가 있으면 몇 개인지 알리고 경고 유지. 다른 클러스터의 DSN 은 거부
- **값 쏠림을 점수에 반영**: `컬럼 = $1` 의 분포가 크게 치우쳐 있으면 통계의 흔한 값 / 드문 값으로 각각 계산해 가중 평균.
  비율은 호출당 반환 행 수로 계산하고, 알 수 없으면 값의 빈도를 따름. 드문 값만 조회하는 쿼리의 인덱스를 놓치던 문제가 없어짐
- **`CREATE STATISTICS` 추천**: 추정과 실제 행 수가 10배 이상 다르고 표본에서 컬럼 상관이 확인될 때만. `tune --analyze` 에도 적용
- JSON 추가: `statistics`, `queries[].skew[].by_value`, `cleanup.nodes`, `cleanup.nodes_missing`, `cleanup.items[].idx_scan_by_node` (`schema_version` 1 그대로)

## [0.8.0] - 2027-01-01

0.6.0, 0.7.0 은 따로 릴리스하지 않고 이 버전에 합쳤습니다.

- **지원 범위를 PostgreSQL 13 ~ 19 로 확정**: 더 낮은 버전은 이유를 알리고 중단, 더 높은 버전은 경고 후 진행
- `workload`: PG13 ~ 15 에서도 `$1` 쿼리를 값 없이 진단 (`PREPARE` + `force_generic_plan`). 건너뛰기 이유 `generic_plan_unsupported` 는 없어짐
- pgtune 이 실행한 EXPLAIN 이 pg_stat_statements 에 쌓이지 않게 함 (superuser 로 실행할 때. 일반 계정은 쿼리당 몇 개로 고정)

### 업그레이드 비교 (개발 버전 0.7.0)

- **업그레이드 비교 추가**: `snapshot` 으로 구버전의 상위 쿼리 계획을 파일로 저장하고, `compare` 로 신버전의 계획과 비교
  - 신버전에서 오류가 나는 쿼리, 계획이 바뀐 쿼리(나빠짐 / 좋아짐)를 구버전 실행시간 순으로 표시
  - 이관에서 빠진 인덱스, 행 수 차이, 통계 없음, 달라진 플래너 설정을 먼저 표시
  - 두 서버가 서로 접속할 수 없어도 됨. `$1` 쿼리도 PG13 부터 비교 가능
  - JSON 형식: `docs/compare_json.md`

### 인덱스 종류와 정리 (개발 버전 0.6.0)

- `workload` 가 추천하는 인덱스 종류 추가 (모두 hypopg 로 비교해서 나을 때만)
  - **partial**: `deleted_at IS NULL`, `active` 처럼 값이 고정된 조건. 맞는 행이 절반 이하일 때
  - **INCLUDE**: 테이블을 읽지 않아도 되게 하는 컬럼 추가. 기존 인덱스에 붙이는 것도 비교
  - 드문 값만 담는 partial: 값 쏠림이 있는 쿼리에 참고로 표시 (점수 미포함, 실제 값은 출력하지 않음)
- `workload` 에 **기존 인덱스 정리 후보** 추가: 추천이 대신하는 것 / 중복 / 미사용 / INVALID. 숨겨 봤을 때 진단한 쿼리가 나빠지면 제외
- `LIMIT $1` 쿼리: 호출마다 반환 행 수가 같으면 그 값을 LIMIT 으로 넣어 진단 (플래너의 "전체의 10%" 가정 때문에 추천이 틀리던 문제)
- JSON 추가: `cleanup`, `indexes[].include`, `indexes[].predicate`, `queries[].skew[].partial_index` (`schema_version` 1 그대로)
- `index-check`: 파티션 부모 인덱스에 붙은 자식 인덱스를 미사용 / 중복으로 보고하던 문제 수정 (따로 지울 수 없음)

## [0.5.0] - 2027-01-01

0.4.0 은 따로 릴리스하지 않고 이 버전에 합쳤습니다.

- **`workload` 명령 추가**: pg_stat_statements 상위 N개 쿼리를 한 번에 진단하고, 여러 쿼리에 도움 되는 인덱스를 묶어 우선순위로 추천
  - `$1` 이 있는 쿼리도 값 입력 없이 진단 (`EXPLAIN (GENERIC_PLAN)`, PG16+). PG15 이하는 건너뛰고 이유 표시
  - 기존 인덱스와 겹치는 추천은 제외, 대체될 수 있는 기존 인덱스는 따로 표시
  - JSON 출력 형식 문서화: `docs/workload_json.md` (`schema_version` 1)
  - 값 쏠림 표시: `컬럼 = $1` 조건의 값 분포(`pg_stats`)가 일반 계획의 가정과 크게 다르면 비율과 함께 표시 (실제 값은 출력하지 않음)
  - 쓰기 부담: 같은 집계 기간의 쓰기 행 수로 부담을 추정해 우선순위에서 뺌 (`--write-cost-us`, 기본 10)
  - 예상 인덱스 크기와 테이블의 기존 인덱스 수 표시
- `tune` / `analyze`: 이미 인덱스를 타는 쿼리의 `sort_for_limit` 후보에 = 조건 컬럼이 빠지던 문제 수정 (`(created_at)` → `(cust_id, created_at)`)
- DSN 에 `options=` 가 있으면 모든 명령에서 `statement_timeout` / `lock_timeout` 기본값이 적용되지 않던 문제 수정
- 부르는 곳이 없는 코드 삭제: `ai` 명령용 SQL / 설정 검사(`readonly_query`, `guc_setting`), `get_plan_from_db`, `hypopg_available` (명령 동작은 그대로)

## [0.3.1] - 2026-12-31

- PostgreSQL 19 를 테스트 대상에 추가 (코드 변경 없음)
- `manifest.json` 추가: 지원 PG 범위(13~19)와 필요한 extension → pg_project 의 `pg_download.sh` 가 읽음

## [0.3.0] - 2026-12-31

첫 릴리스입니다. pg_project 에 손으로 복사해 두던 `pg_tune/` 을 이 릴리스 파일로 대체합니다. `tune` 등 규칙 기반 명령의 동작은 그 사본과 같습니다.

- 규칙엔진 진단 15종, hypopg 인덱스 검증(표현식 인덱스 포함), pg_hint_plan / 설정 실험, `index-check`
- 사용자 SQL 의 다중 문장 실행 차단, `--analyze` 는 항상 ROLLBACK
- PG 13~18 CI, 릴리스 tarball + sha256 생성 스크립트 추가
- 레포 이름을 `pg_tune_ai` 에서 `pgtune` 으로 변경
- **제거**: `ai` 명령(로컬 LLM 제안)과 관련 코드
