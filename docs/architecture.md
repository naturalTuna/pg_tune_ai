# pgplanwise 구조

pgplanwise 가 어떤 순서로 판단하고, 대상 DB 에 무엇을 하는지 설명합니다. 사용법은 [guide.md](guide.md).

## 한 장 요약

```mermaid
flowchart LR
    subgraph IN["입력"]
        Q["SQL 한 건"]
        S["pg_stat_statements"]
        L["auto_explain 로그"]
        F["예전에 저장한 JSON"]
    end
    subgraph P["pgplanwise (Python 표준 라이브러리)"]
        G["sqlguard<br/>한 문장인지 검사"] --> A["analyzer<br/>실행계획 규칙 진단"]
        A --> V["검증<br/>hypopg · pg_hint_plan · pg_plan_advice · SET"]
        V --> R["추천 + 근거 숫자"]
    end
    subgraph OUT["출력"]
        T["화면 / 로그"]
        J["JSON"]
        H["HTML 리포트"]
        X["적용 · 되돌리기 SQL 파일"]
    end
    Q & S & L & F --> G
    R --> T & J
    J --> H & X
    V <-->|"psql, 읽기 + ROLLBACK"| DB[("대상 PostgreSQL 13 ~ 19")]
```

설계 원칙

| 원칙 | 이유 |
|---|---|
| Python 표준 라이브러리 + `psql` 만 사용 | 폐쇄망에 파일만 옮기면 됨 |
| AI 없이 규칙과 숫자로만 판단 | 같은 입력이면 같은 결과. 근거를 설명할 수 있음 |
| 대상 DB 는 읽기만, 추천 SQL 을 실행하지 않음 | 운영 DB 에서 쓰기 위해 |
| 규칙만으로 추천하지 않고 플래너에게 다시 물어봄 | "인덱스를 만들었는데 안 타는" 추천을 거름 |
| 검증하지 못한 것은 "미검증" 이라고 표시 | 근거의 강도를 구분할 수 있게 |

## 처리 순서

### `tune` : 쿼리 한 건

```mermaid
flowchart TB
    A["1. EXPLAIN (FORMAT JSON)"] --> B["2. 규칙 진단<br/>버린 행, 정렬, 반복, 함수 / 캐스트, 추정 오차"]
    B --> C["3. 테이블 통계 / VACUUM 상태"]
    C --> D["4. 인덱스 후보마다 hypopg 로 가상 인덱스를 만들고<br/>다시 EXPLAIN → 플래너가 쓰는지, cost 가 얼마나 주는지"]
    D --> E["5. 실행계획 대안<br/>PG18 이하 pg_hint_plan / PG19 이상 pg_plan_advice"]
    E --> F["6. 설정 실험 (work_mem, jit). --analyze 일 때만"]
    F --> G["7. 우선순위: 인덱스 → 쿼리 수정 → 통계 → 설정 → 힌트(최후 수단)"]
```

`--analyze` 를 주지 않으면 쿼리를 실행하지 않습니다. 주면 실제로 실행해 시간을 재고 항상 ROLLBACK 합니다.

### `workload` : 느린 쿼리 여러 건

```mermaid
flowchart TB
    A["pg_stat_statements 상위 N개"] --> B["쿼리마다 일반 계획(generic plan)<br/>PG16+ EXPLAIN GENERIC_PLAN<br/>PG13~15 PREPARE + force_generic_plan"]
    B --> C["규칙 진단 + 인덱스 후보 수집"]
    C --> D["후보 × 관련된 모든 쿼리를 hypopg 로 비교"]
    D --> E["1등을 고르고, 그것이 있다고 보고 나머지를 다시 계산"]
    E --> F["INCLUDE / partial 시험"]
    F --> G["절감 시간 - 쓰기 부담 = 우선순위"]
    G --> H["대체된 기존 인덱스를 숨겨 보고<br/>나빠지는 쿼리가 없으면 정리 후보"]
```

- 점수 = Σ(쿼리의 총 실행시간 × cost 감소율). 한 번에 오래 걸리는 쿼리보다 자주 도는 쿼리가 위로 올 수 있습니다
- 값이 한쪽으로 쏠린 컬럼은 흔한 값과 드문 값을 각각 넣어 계산하고 가중 평균을 냅니다

## 파일 구성

| 파일 | 하는 일 |
|---|---|
| `pgplanwise.py` | 명령줄, 화면과 JSON 출력, `tune` 의 추천 정리 |
| `pgexec.py` | `psql` 실행. 비밀번호를 환경변수로 넘기고 시간제한을 걸음 |
| `sqlguard.py` | SQL 을 문장 단위로 나눠 한 문장만 허용, 값 가리기 |
| `analyzer.py` | 실행계획 규칙, 인덱스 후보 만들기 |
| `verifier.py` | hypopg 로 인덱스 검증 |
| `hint_verifier.py`, `advice.py` | 실행계획 대안 실험 (pg_hint_plan / PG19 pg_plan_advice) |
| `stats_check.py`, `extstats.py` | 테이블 통계 점검, `CREATE STATISTICS` 추천 |
| `workload.py`, `advanced.py` | 여러 쿼리 일괄 진단, BRIN / GIN / GiST / 파티셔닝 |
| `index_check.py`, `nodes.py` | 인덱스 점검, HA 노드의 사용 횟수 합산 |
| `health.py` | DB 전체 상태 점검 |
| `upgrade.py` | `snapshot` / `compare` |
| `effect.py`, `trend.py` | 적용 전후 비교, 기간별 비교 |
| `planlog.py` | auto_explain 로그 읽기 |
| `rewrite.py` | 쿼리 모양의 문제 찾기 |
| `applyscript.py`, `htmlreport.py` | 적용 스크립트, HTML 리포트 |
| `rules.py` | 규칙 파일(JSON) 읽기와 검사 |
| `lang.py`, `tunelog.py` | 화면 언어, 로그 파일 |
| `compat.py` | Python 3.6 에 없는 기능 채우기 |

모듈은 내부용입니다. 다른 프로그램에서는 명령줄과 JSON 으로만 연결하세요 ([compat.md](compat.md)).

## 대상 DB 에 하는 일

| 하는 일 | 언제 | 흔적 |
|---|---|---|
| 카탈로그 / 통계 뷰 조회 | 항상 | 없음 |
| `EXPLAIN` | 진단 명령 | 일반 계정이면 `pg_stat_statements` 에 남을 수 있음 |
| hypopg 가상 인덱스 | 인덱스 검증 | 그 세션의 메모리에만 있고 끝나면 사라짐. 디스크와 다른 세션에 영향 없음 |
| `LOAD 'pg_hint_plan'` / `pg_plan_advice` | 계획 실험 | 그 세션만 |
| `SET` (work_mem, jit 등) | 설정 실험 | 그 세션만 |
| 쿼리 실행 | `--analyze` 를 직접 줄 때만 | ROLLBACK. 시퀀스 증가와 외부 호출은 되돌릴 수 없음 |
| 테이블 일부 읽기 (`TABLESAMPLE`, 최대 3만 행) | `workload` 의 확장 통계 확인 | 없음 |
| `CREATE` / `DROP` / `ALTER` | **하지 않음** | |

모든 접속에 `statement_timeout` 5분, `lock_timeout` 5초가 걸립니다.

## 만드는 파일

| 파일 | 만드는 명령 | 내용 |
|---|---|---|
| `./pgplanwise_log/*.log` | 진단 명령 (`--no-log` 로 끔) | 리포트 사본. `tune` 은 입력한 SQL 이 그대로 들어감 |
| snapshot JSON | `snapshot` | 쿼리 원문 + 실행계획 |
| capture JSON | `capture` | 쿼리 원문 + 통계 |
| `*.sql`, `*_rollback.sql` | `script` | 적용 / 되돌리기 SQL |
| HTML | `report` | 리포트 |

전부 권한 600 입니다. 쿼리 원문이 들어 있는 파일은 고객사 밖으로 가지고 나오지 마세요.

## 다른 도구와의 연결

```mermaid
flowchart LR
    M["pgmon<br/>Statement 화면 t"] -->|"pgplanwise.py tune 실행"| T["pgplanwise"]
    T -->|"JSON (docs/*.md)"| G["모니터링 / 리포트"]
    I["pgmover 로 이관"] -->|"이관 뒤 점검"| T
    P["pg_project 번들<br/>tools/pg_tune/"] --- T
```

JSON 형식은 1.x 동안 필드를 없애지 않습니다: [json.md](json.md), [workload_json.md](workload_json.md), [compare_json.md](compare_json.md).
