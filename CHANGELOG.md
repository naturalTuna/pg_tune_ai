# 변경 이력

버전은 `setup.py` 와 `manifest.json` 의 `version`, git 태그 `vX.Y.Z`, 릴리스 파일 `pgtune-X.Y.Z.tar.gz` 가 모두 같습니다.

## [Unreleased]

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
