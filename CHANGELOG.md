# 변경 이력

버전은 `setup.py` 와 `manifest.json` 의 `version`, git 태그 `vX.Y.Z`, 릴리스 파일 `pgtune-X.Y.Z.tar.gz` 가 모두 같습니다.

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
