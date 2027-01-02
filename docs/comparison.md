# 다른 도구와 비교

2027-01-02 에 각 도구의 공식 문서를 보고 정리했습니다. 직접 돌려 비교한 것은 [실측](#실측-pg_qualstats-인덱스-추천과-비교) 뿐이고, 나머지는 문서 기준입니다.
다른 도구는 계속 바뀌므로 고르기 전에 각 도구의 최신 문서를 확인하세요.

## 어떤 상황에 무엇을 쓰나

| 상황 | 맞는 도구 |
|---|---|
| 폐쇄망 서버에 파일만 옮겨서 그 자리에서 진단 | **pgplanwise** |
| 추천 근거를 숫자로 설명하고 적용 / 되돌리기 SQL 까지 필요 | **pgplanwise** |
| 업그레이드 전에 계획이 바뀌는 쿼리 찾기 | **pgplanwise** |
| 로그 전체 통계 (오류, 접속, 잠금, 임시 파일) | pgBadger |
| 웹 화면으로 계속 쌓아 보며 분석 | PoWA, pganalyze |
| 인덱스를 자동으로 만들기까지 | Dexter (`--create`) |
| DB 안에서 함수 하나로 인덱스 추천만 | supabase index_advisor |
| 팀이 같이 쓰는 유료 서비스 | pganalyze |

## 기능 비교

O 있음 / △ 일부 / `-` 없거나 문서에서 확인하지 못함

| | pgplanwise | [Dexter](https://github.com/ankane/dexter) | [PoWA](https://powa.readthedocs.io/) | [pganalyze](https://pganalyze.com/) | [index_advisor](https://github.com/supabase/index_advisor) | [pgBadger](https://github.com/darold/pgbadger) |
|---|---|---|---|---|---|---|
| 형태 | 명령줄 | 명령줄 | 서버 확장 + 웹 | 유료 서비스 (자체 설치판 있음) | 서버 확장 (SQL 함수) | 로그 분석기 → HTML |
| 필요한 것 | Python 3.6+, psql | Ruby gem (Docker, Homebrew), hypopg | pg_stat_statements, 수집용 저장소, 웹 | 수집 에이전트 | hypopg | Perl |
| 인덱스 추천 | O | O | O (pg_qualstats 필요, 재시작) | O | O | - |
| 가상 인덱스로 검증 | O | O | O (hypopg) | O (자체 방식) | O | - |
| 여러 쿼리를 묶어서 추천 | O | O | - | O | - (쿼리 한 건) | - |
| 쓰기 부담 반영 | O (추정) | △ (테이블 제외 옵션) | - | - | - | - |
| 기존 인덱스 정리 후보 | O | - | - | O | - | - |
| 실행계획 규칙 진단 | O | - | - | O | - | - |
| 실행계획 대안 실험 (힌트) | O | - | - | - | - | - |
| 쿼리 고치기 제안 | O | - | - | △ | - | - |
| auto_explain 로그 | O (JSON 형식) | - | - | O | - | O |
| 업그레이드 전후 계획 비교 | O | - | - | - | - | - |
| VACUUM / 설정 점검 | O | - | △ | O | - | △ (로그 기준) |
| 계속 수집 + 그래프 | △ (`capture` / `trend`, 그래프 없음) | △ (로그를 계속 읽음) | O | O | - | △ (로그 기준) |
| 적용 SQL 파일 / 되돌리기 | O | △ (직접 생성) | - | - | - | - |
| 추천을 직접 실행 | **하지 않음** | O (`--create`) | - | - | - | - |

## pgplanwise 가 못하는 것

- 실시간 화면과 그래프, 알림 → [pgmon](https://github.com/naturalTuna/pgmon) 이나 PoWA
- 실제 실행된 조건 값의 통계. pg_qualstats 는 값을 직접 모으지만, pgplanwise 는 `pg_stats` 와 반환 행 수로 추정합니다
- GIN / GiST 인덱스의 효과 검증 (hypopg 가 지원하지 않음). "미검증" 으로 표시
- SQL 을 완전히 해석하는 것. `rewrite` 는 모양으로 찾습니다
- 추정 cost 가 실제 시간과 항상 같지는 않습니다. 적용 전 `tune --analyze`, 적용 후 `effect` 로 확인하세요

## 이름이 비슷한 다른 도구

1.6.0 까지의 이름은 pgtune 이었습니다. 웹에서 유명한 **PGTune** (서버 사양을 넣으면 `postgresql.conf` 값을 계산해 주는 도구) 과는 **다른 도구**입니다. 이 도구는 쿼리와 DB 상태를 진단합니다.

## 실측: pg_qualstats 인덱스 추천과 비교
같은 DB(orders 30만 행, customers 2만 행, PostgreSQL 16)에 쿼리 6개. 각 도구가 추천한 인덱스를 **실제로 만들어** 실행시간(ms, 3회 중 최소) 측정.

| 쿼리 | 기준 | pgplanwise | pg_qualstats_index_advisor |
|---|---|---|---|
| Q1 `status = 'A'` (varchar) | 14.11 | 3.76 | 3.68 |
| Q2 `cust_id = ? ORDER BY created_at DESC LIMIT 10` | 13.18 | 0.19 | 0.19 |
| Q3 `"Region" = 3 AND amt > 990` | 14.54 | 0.09 | 0.10 |
| Q4 `JOIN customers ... grade = 'V'` | 25.84 | 3.32 | 3.34 |
| Q5 `date(created_at) = ...` | 15.15 | **0.23** (표현식 인덱스 검증) | 16.69 (추천 없음) |
| Q6 `note LIKE '%abc1%'` | 24.56 | 26.97 (진단: pg_trgm GIN 권고) | 24.46 (최적화 불가로 표시) |

- 일반 B-tree 후보 4개는 두 도구 추천이 같음
- pgplanwise 만: 표현식 인덱스(hypopg 검증), 규칙 진단(함수/LIKE/캐스트 등)과 쿼리 수정 권고, pg_hint_plan / SET 실험
- pg_qualstats 만: **실제 실행된 조건절 값**의 통계를 봄 (pgplanwise `workload` 는 통계의 흔한 값 / 드문 값과 반환 행 수로 추정)
- 둘 다 못 함: trigram GIN 검증 (hypopg 가 GIN 미지원)

쿼리를 하나씩 `tune` 한 결과입니다. `workload` 로는 아직 비교하지 않았습니다. 재현: `bench/setup.sql`, `bench/tune_vs_qualstats.py`
