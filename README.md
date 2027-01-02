# pgplanwise — PostgreSQL 쿼리 튜닝 도구 (규칙엔진 + 실제 검증)

느린 쿼리를 **규칙**으로 진단하고, 추천은 **그 DB 의 플래너로 다시 확인**해서 보여주는 명령줄 도구입니다.

- **폐쇄망에서 바로**: Python 3.6+ 표준 라이브러리와 `psql` 만 사용. pip 패키지 없음
- **읽기만**: 추천 SQL 을 실행하지 않습니다. 적용 / 되돌리기 파일을 만들어 드리고 실행은 사람이 합니다
- **AI 없음**: 같은 입력이면 항상 같은 결과이고, 근거가 숫자로 나옵니다
- **PostgreSQL 13 ~ 19** (개발 기준 18)

> 1.6.0 까지의 이름은 **pgtune** 입니다. `pgtune.py` 와 `PGTUNE_*` 환경변수도 계속 동작합니다.

```bash
D="host=10.0.0.1 dbname=app user=pgplanwise"
python3 pgplanwise.py health   --dsn "$D"                        # DB 상태 점검
python3 pgplanwise.py workload --dsn "$D" --top 20               # 느린 쿼리 20개 진단 → 인덱스 추천
python3 pgplanwise.py tune     --dsn "$D" --sql "SELECT ..."     # 쿼리 한 건
```

```
=== 추천 인덱스 (우선순위) ===
  1. CREATE INDEX ON public.orders (cust_id);
      추정 절감 330.8ms (진단한 쿼리 총시간의 83.9%), 도움 되는 쿼리 1개
      - #1 호출 30회, cost 6,886 → 80 (98.8%p 감소)
      쓰기 3행 → 추정 부담 0.0ms, 빼고 나면 330.8ms
```

이 추천을 적용한 뒤 `effect` 로 잰 실제 시간: 평균 11.2ms → 0.09ms (PG 18.7, 40만 행 시험 데이터).

## 문서

| 문서 | 내용 |
|---|---|
| [docs/guide.md](docs/guide.md) | 설치, DB 준비, 상황별 사용법, 명령별 상세, 문제 해결 |
| [docs/architecture.md](docs/architecture.md) | 처리 순서 그림, 파일 구성, 대상 DB 에 하는 일 |
| [docs/comparison.md](docs/comparison.md) | Dexter, PoWA, pganalyze, pgBadger 등과 비교, 실측 |
| [docs/ai-guide.md](docs/ai-guide.md) | **생성형 AI 에 첨부하는 안내서**. 이 파일을 주고 사용법이나 결과 해석을 물어보세요 |
| [docs/json.md](docs/json.md) · [workload](docs/workload_json.md) · [compare](docs/compare_json.md) | JSON 출력 형식 |
| [docs/compat.md](docs/compat.md) | 1.x 에서 바뀌지 않는 것 |
| [CHANGELOG.md](CHANGELOG.md) | 변경 이력 |

## 설치

[Releases](https://github.com/naturalTuna/pgplanwise/releases) 에서 `pgplanwise-X.Y.Z.tar.gz` 와 `.sha256` 을 받아 서버로 옮깁니다.

```bash
sha256sum -c pgplanwise-X.Y.Z.tar.gz.sha256
tar -xzf pgplanwise-X.Y.Z.tar.gz && cd pgplanwise-X.Y.Z
python3 pgplanwise.py --help          # 설치 없이 실행
```

- RHEL / Rocky 8 과 9 의 기본 `python3` 로 그대로 실행됩니다
- 대상 DB 에는 `pg_stat_statements` (워크로드 진단) 와 `hypopg` (인덱스 검증) 를 권장합니다 → [준비 방법](docs/guide.md#대상-db-준비)
- [pg_project](https://github.com/naturalTuna/pg_project) 번들에는 `tools/pg_tune/` 에 들어 있습니다

## 명령

| 명령 | 내용 |
|---|---|
| `tune` | ★ 전체: 진단 → 테이블 통계 → 인덱스 후보(hypopg) → 실행계획 대안(pg_hint_plan) → 설정 실험 → 우선순위 추천 |
| `workload` | ★ 느린 쿼리 Top N 일괄 진단 → 여러 쿼리에 도움 되는 인덱스를 묶어 우선순위 추천 ([상세](docs/guide.md#워크로드-진단-workload)) |
| `snapshot` / `compare` | 업그레이드 전후 실행계획 비교 → 바뀐 쿼리와 확인할 것만 표시 ([상세](docs/guide.md#업그레이드-비교-snapshot--compare)) |
| `effect` | 추천을 적용하기 전과 후의 실제 실행시간 비교 ([상세](docs/guide.md#적용-전후-비교-effect)) |
| `plan-log` | auto_explain 로그의 실제 계획 진단 ([상세](docs/guide.md#로그-진단-plan-log)) |
| `report` | 결과 JSON 들을 제출용 HTML 파일 하나로 ([상세](docs/guide.md#제출용-리포트-report)) |
| `analyze` | 진단만 (규칙 + 핫스팟 + 후보 목록). `--plan-file plan.json` 으로 오프라인 진단 가능 |
| `verify` | 인덱스 1개를 hypopg 로 검증 |
| `hint` | 힌트 1개를 pg_hint_plan 으로 실험 (`--hint "HashJoin(o c)"`) |
| `stats` | 쿼리에 쓰인 테이블 통계 / vacuum 상태 |
| `rewrite` | 쿼리 모양의 문제를 찾고, 고친 쿼리의 cost 비교 ([상세](docs/guide.md#쿼리-고치기-rewrite)) |
| `script` | 추천을 적용용 / 되돌리기용 SQL 파일로 ([상세](docs/guide.md#적용-스크립트-script)) |
| `capture` / `trend` | 통계를 주기적으로 저장하고 기간별로 비교 ([상세](docs/guide.md#기간별-비교-capture--trend)) |
| `rules` | 판단 기준과 규칙 보기 / 규칙 파일 확인 ([상세](docs/guide.md#규칙-파일)) |
| `health` | DB 전체 상태 점검: VACUUM, 외래키, 시퀀스, 설정, 복제 슬롯 ([상세](docs/guide.md#db-상태-점검-health)) |
| `index-check` | DB 전체 인덱스 점검 (미사용 / 중복 / INVALID / 큰 인덱스, `--exact-bloat` 실측) |

- 모든 진단 명령은 `--format json` 을 지원합니다
- `--statement-timeout`, `--lock-timeout`, `--rules` 는 명령 **앞에** 적습니다
- 화면 언어는 로케일이 UTF-8 이면 한국어, 아니면 영어 (`--lang ko|en`). 리포트 본문은 한국어만 있습니다

## 운영 DB 에서 안전한가

- 쿼리는 `EXPLAIN` 만 합니다. `--analyze` 를 직접 줄 때만 실행하고 항상 ROLLBACK 합니다 (시퀀스 증가, dblink 같은 것은 되돌릴 수 없음)
- 한 번에 한 문장만 받고, psql 메타명령을 막고, DML 이 아닌 문장은 READ ONLY 트랜잭션에서 실행합니다
- 모든 쿼리에 `statement_timeout` 5분, `lock_timeout` 5초가 걸립니다
- 비밀번호는 `ps` 와 로그에 남지 않습니다. 다만 `tune` 에 넣은 SQL 은 로그에 그대로 남습니다

자세히: [안전장치](docs/guide.md#안전장치-운영-db-에서-쓰기-전에-꼭-읽기)

## 테스트

```bash
python3 -m unittest discover -s tests -v                       # 단위 테스트 (DB 불필요)
PGPLANWISE_TEST_DSN="host=/tmp port=5432 user=postgres dbname=postgres" \
  PGPLANWISE_TEST_STANDBY="host=/tmp port=5433 user=postgres dbname=postgres" \
  python3 -m unittest discover -s tests -v                     # 실제 PG (테스트 서버에서만: pgplanwise_it 스키마, pgplanwise_wl / pgplanwise_up DB 생성 후 삭제, pg_stat_statements 초기화)
```

통합 테스트는 이전 버전에서 재현됐던 사고를 그대로 시나리오로 갖고 있습니다:
CTE DELETE 커밋, DML ANALYZE 롤백, 다중문 실행, 인덱스 DDL 인젝션,
varchar 컬럼 후보 오인('text'), 대소문자 컬럼 누락, 표현식/partial 인덱스 중복 오탐, 완전 중복 미탐, 비밀번호 노출.
GitHub Actions 에서 PostgreSQL 13 ~ 19 + hypopg + pg_stat_statements 로 자동 실행됩니다.

## 릴리스

1. `setup.py`, `manifest.json`, `pgplanwise.py` 의 버전과 `CHANGELOG.md` 의 `## [X.Y.Z] - 날짜` 를 맞춰 PR 로 머지
2. main 에서 태그 push: `git tag vX.Y.Z && git push origin vX.Y.Z`
3. `release` 워크플로가 테스트 후 tarball 과 sha256 을 Release 에 올림

## License

MIT License — Copyright (c) 2026 naturalTuna (https://github.com/naturalTuna/pgplanwise)

저작권 표기와 라이선스 문구(`LICENSE`)를 남기면 누구나 사용·수정·재배포할 수 있습니다.
코드 파일 상단의 `SPDX-License-Identifier: MIT` / `Copyright (c) 2026 naturalTuna` 줄을 지우지 마세요.
