# pgplanwise 사용 가이드

[설치](#설치) · [대상 DB 준비](#대상-db-준비) · [처음 써 보기](#처음-써-보기) · [상황별 사용법](#상황별-사용법) · [결과 읽는 법](#결과-읽는-법) · [명령별 상세](#명령별-상세) · [문제 해결](#문제-해결)

구조는 [architecture.md](architecture.md), 다른 도구와 비교는 [comparison.md](comparison.md).

## 설치

### 필요한 것

| | |
|---|---|
| 실행 서버 | Linux, Python **3.6 이상** (RHEL / Rocky 8, 9 의 기본 `python3` 로 됨), `psql`. DB 서버가 아니어도 됨 (DB 에 접속만 되면 됨) |
| 대상 DB | PostgreSQL 13 ~ 19. 그보다 낮으면 중단, 높으면 경고 후 진행 |
| pip 패키지 | 없음 |

> 1.5.0 이하는 Python 3.7 이상이 필요합니다. Rocky 8 에서 `SyntaxError: future feature annotations is not defined` 가 나오면 예전 버전입니다.

`psql` 은 대상 DB 와 같거나 높은 버전을 권장합니다.

### 받아서 옮기기 (폐쇄망)

1. 인터넷 되는 PC 에서 [Releases](https://github.com/naturalTuna/pgplanwise/releases) 의 `pgplanwise-X.Y.Z.tar.gz` 와 `.sha256` 을 받습니다
2. 두 파일을 서버로 옮깁니다
3. 풀어서 바로 실행합니다

```bash
sha256sum -c pgplanwise-X.Y.Z.tar.gz.sha256
tar -xzf pgplanwise-X.Y.Z.tar.gz && cd pgplanwise-X.Y.Z
python3 pgplanwise.py --version
python3 pgplanwise.py --help
python3 pgplanwise.py workload --help      # 명령별 옵션
```

`pgplanwise` 명령으로 쓰고 싶으면 `pip3 install .` (setuptools 필요). [pg_project](https://github.com/naturalTuna/pg_project) 번들로 설치했으면 `tools/pg_tune/` 에 이미 들어 있습니다.

### 업데이트와 삭제

설치 과정이 따로 없어, 새 버전 폴더를 풀어 쓰고 예전 폴더를 지우면 됩니다. 지우기 전에 아래는 따로 보관하세요.

- `pgplanwise_log/` (실행한 위치에 생김), `snapshot` / `capture` / `workload` JSON, 직접 만든 규칙 파일

대상 DB 에는 남는 것이 없습니다. extension 을 이 도구 때문에 만들었다면 `DROP EXTENSION hypopg;`.

## 대상 DB 준비

먼저 지금 상태를 확인합니다 (조회만).

```sql
SHOW shared_preload_libraries;
SELECT name, default_version, installed_version FROM pg_available_extensions
 WHERE name IN ('pg_stat_statements', 'hypopg', 'pg_hint_plan', 'pgstattuple');
```

| extension | 쓰는 곳 | 없으면 | 준비 |
|---|---|---|---|
| pg_stat_statements | `workload`, `snapshot`, `effect`, `capture`, `rewrite` (`--sql` 없이) | 그 명령을 못 씀 | `shared_preload_libraries` 에 넣고 **재시작**, `CREATE EXTENSION pg_stat_statements;` |
| hypopg | 인덱스 검증 | 인덱스 추천이 "검증 불가" | `CREATE EXTENSION hypopg;` (재시작 필요 없음) |
| pg_hint_plan | 실행계획 대안 (PG18 이하) | 그 단계만 건너뜀 | 설치만. `LOAD` 하므로 superuser 필요 |
| pg_plan_advice | 실행계획 대안 (PG19 이상) | 그 단계만 건너뜀 | contrib 에 포함 |
| pgstattuple | `index-check --exact-bloat` | 그 옵션만 못 씀 | `CREATE EXTENSION pgstattuple;` |

`extension is not available` 이 나오면 서버에 파일이 없는 것입니다. 폐쇄망이면 같은 OS / PG 버전의 패키지나 소스를 반입해 설치하세요.

**전용 계정 (권장, PG14 이상)**

```sql
CREATE ROLE pgplanwise LOGIN PASSWORD '...';
GRANT pg_read_all_data, pg_read_all_stats TO pgplanwise;
```

- `pg_read_all_stats` 가 없으면 다른 계정의 쿼리가 보이지 않습니다
- PG13 은 `pg_read_all_data` 가 없으므로 스키마별로 `USAGE`, `SELECT` 를 주세요
- UPDATE / DELETE 쿼리는 EXPLAIN 만 해도 쓰기 권한이 필요해, 이 계정으로는 건너뜁니다
- 실행계획 실험(pg_hint_plan)은 superuser 로만 됩니다

**접속 정보 (`--dsn`)**: `"host=10.0.0.1 port=5432 dbname=app user=pgplanwise"` 또는 `postgresql://...`. 비밀번호는 `~/.pgpass` 를 권장합니다.
`password=` 로 적어도 `ps` 에는 보이지 않지만 셸 기록에는 남습니다.

## 처음 써 보기

아래는 PostgreSQL 18.7 에 40만 행짜리 `orders` 테이블을 만들어 실제로 실행한 결과입니다.

```bash
D="host=10.0.0.1 dbname=demo user=pgplanwise"
python3 pgplanwise.py workload --dsn "$D" --top 5
```

```
=== 워크로드 진단: demo (PostgreSQL 18.7) ===
  총 실행시간 상위 5개, 호출 10회 이상
  진단 3개 (DB 전체 실행시간의 93%), 건너뜀 0개

=== 추천 인덱스 (우선순위) ===
  1. CREATE INDEX ON public.orders (cust_id);
      추정 절감 330.8ms (진단한 쿼리 총시간의 83.9%), 도움 되는 쿼리 1개
      - #1 호출 30회, cost 6,886 → 80 (98.8%p 감소)
      쓰기 3행 → 추정 부담 0.0ms, 빼고 나면 330.8ms
      예상 크기 최대 약 9 MB, 이 테이블의 기존 인덱스 2개
  2. CREATE INDEX ON public.orders (status, created_at);
      추정 절감 57.9ms (진단한 쿼리 총시간의 14.7%), 도움 되는 쿼리 1개
      기존 public.orders_status_idx 는 이 인덱스로 대체될 수 있음 (생성 후 사용 여부를 보고 판단)
```

추천을 적용하고 다시 비교한 결과 (`effect`):

```
#1 평균 11.2ms → 0.09ms (-99.2%), 호출 30회, 읽은 블록 2,942 → 23  [인덱스 1번]
    select * from orders where cust_id = $1 order by created_at desc limit $2
#2 평균 1.9ms → 0.02ms (-98.8%), 호출 30회, 읽은 블록 2,948 → 5  [인덱스 2번]
```

## 상황별 사용법

### "전체적으로 느려요" : 정기 점검

```bash
python3 pgplanwise.py health      --dsn "$D" --ram 64GB                      # 1. DB 상태부터
python3 pgplanwise.py workload    --dsn "$D" --top 20                        # 2. 느린 쿼리와 인덱스
python3 pgplanwise.py rewrite     --dsn "$D"                                 # 3. 쿼리를 고쳐야 하는 것
python3 pgplanwise.py index-check --dsn "$D" --node "host=10.0.0.2"          # 4. 안 쓰는 인덱스 (HA 면 모든 노드)
```

`health` 를 먼저 하는 이유: 통계가 낡았거나 VACUUM 이 밀려 있으면 인덱스 추천도 부정확합니다. 그것부터 해결하고 `workload` 를 돌리세요.

### "이 쿼리가 느려요" : 한 건

```bash
python3 pgplanwise.py tune --dsn "$D" --sql "SELECT ..."              # 추정만
python3 pgplanwise.py tune --dsn "$D" --sql "SELECT ..." --analyze    # 실제 실행해서 시간까지 비교
```

`$1` 이 있으면 실제 값을 넣어서 주세요. SQL 이 길면 `--sql "$(cat q.sql)"`.

### 추천을 적용하고 효과 확인

```bash
python3 pgplanwise.py workload --dsn "$D" --format json --no-log > before.json   # 1. 적용 직전에
python3 pgplanwise.py script   --in before.json --out apply.sql --index 1        # 2. 1번만 적용하는 파일
less apply.sql                                                               # 3. 직접 검토
psql "$D" -f apply.sql                                                       # 4. 사람이 실행 (권한 있는 계정)
python3 pgplanwise.py effect   --before before.json --dsn "$D"                   # 5. 며칠 뒤 비교
psql "$D" -f apply_rollback.sql                                              # 효과가 없으면 되돌리기
```

`psql -1` 은 쓰지 마세요. `CREATE INDEX CONCURRENTLY` 는 트랜잭션 안에서 실행할 수 없습니다.

### "어제부터 느려졌어요"

미리 `capture` 를 cron 에 걸어 두었으면 `trend` 로 비교합니다. 없으면 `auto_explain` 로그를 `plan-log` 로 봅니다. 둘 다 없으면 지금부터 `capture` 를 걸어 두세요.

### 메이저 업그레이드 전

구버전에서 `snapshot`, 신버전 시험 서버에서 `compare`. [아래](#업그레이드-비교-snapshot--compare).

### DB 에 접속할 수 없을 때

```bash
psql -XqAt -c "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) SELECT ..." > plan.json   # 접속되는 곳에서
python3 pgplanwise.py analyze --plan-file plan.json                                  # 다른 곳에서 진단
python3 pgplanwise.py plan-log --file postgresql-Mon.log                             # 로그만 있을 때
```

### 고객사 제출용 리포트

[제출용 리포트](#제출용-리포트-report).

## 결과 읽는 법

| 표시 | 뜻 |
|---|---|
| `[!!]` / `[! ]` / `[  ]` / `[i ]` | 심각 / 주의 / 참고 / 정보 |
| cost A → B | 플래너가 계산한 비용. **시간이 아님**. 크게 줄면 대개 빨라지지만 비율이 같지는 않음 |
| 추정 절감 | 총 실행시간 × cost 감소율. 우선순위를 정하는 숫자로 볼 것 |
| ✅ 채택됨 | 그 인덱스가 있으면 플래너가 실제로 고름 |
| 미검증 | hypopg 로 확인할 수 없는 종류. 테스트 서버에서 만들어 확인 |
| 건너뜀 | 진단하지 못한 쿼리와 이유 (권한 없음, 없는 테이블 등) |

추천 순서는 인덱스 → 쿼리 수정 → 통계 → 설정 → 힌트입니다. 힌트는 데이터가 바뀌어도 계획을 고정하므로 마지막 수단입니다.

종료 코드: `0` 성공 (추천이 없어도 0), `1` 실패, `2` 옵션이 잘못됨.

# 명령별 상세

공통: `--format json`, 전역 옵션 `--statement-timeout 30s`, `--lock-timeout 5s`, `--rules 파일` 은 **명령 앞에** 적습니다 (`pgplanwise.py --statement-timeout 30s workload ...`). `--lang ko|en` 은 어디에 적어도 됩니다.

## 워크로드 진단 (`workload`)

pg_stat_statements 상위 N개 쿼리를 한 번에 진단합니다. 쿼리는 실행하지 않고 EXPLAIN 만 하며(확장 통계 확인 때만 테이블 일부를 읽음), 추천 SQL 도 출력만 합니다.

```bash
python3 pgplanwise.py workload --dsn "host=10.0.0.1 dbname=app user=pgplanwise" --top 20
python3 pgplanwise.py workload --dsn "..." --sort mean --min-calls 100 --search-path app,public
python3 pgplanwise.py workload --dsn "..." --format json --no-log > result.json
```

| 옵션 | 기본 | 내용 |
|---|---|---|
| `--top N` | 20 | 진단할 쿼리 수 |
| `--sort` | total | `total` 총 실행시간 / `mean` 평균 / `calls` 호출 수 |
| `--min-calls N` | 10 | 이 횟수 이상 호출된 쿼리만 |
| `--db NAME` | 접속한 DB | 진단할 DB. pg_stat_statements 는 `--dsn` 의 DB 에서 읽음 (hypopg 는 진단할 DB 에 필요) |
| `--search-path` | 서버 기본 | 스키마를 생략한 쿼리를 해석할 경로 |
| `--node DSN` | 없음 | HA 의 다른 노드. 여러 번 지정. `--dsn` 과 다른 부분만 적어도 됨 (`--node "host=10.0.0.2"`) |
| `--write-cost-us N` | 10 | 인덱스 1개가 쓰기 1행에 더하는 시간 가정(마이크로초). 0 이면 쓰기 부담 무시 |

**`$1` 이 있는 쿼리** (pg_stat_statements 는 값을 `$1` 로 바꿔 저장합니다)

| 대상 PG | 동작 |
|---|---|
| 16 ~ 19 | `EXPLAIN (GENERIC_PLAN)` 으로 값 입력 없이 진단 |
| 13 ~ 15 | 위 옵션이 없어 `PREPARE` + `plan_cache_mode = force_generic_plan` 으로 같은 일반 계획을 구해 진단 |

**인덱스를 묶는 방법**

1. 쿼리마다 나온 후보를 모으고, 한쪽이 다른 쪽 컬럼을 포함하면 순서를 바꾼 후보도 추가합니다 (`(a, b)` + `(b)` → `(b, a)`).
2. 기존 인덱스와 같거나 그 앞부분인 후보는 뺍니다 (partial / INVALID / 비기본 opclass 인덱스는 기존으로 치지 않음). `$1` 쿼리에서 파티션 하나에만 나온 후보는 부모 테이블 후보로 올립니다.
3. 후보마다 그 테이블을 쓰는 **모든** 진단 쿼리를 hypopg 로 비교합니다. 점수 = Σ(총 실행시간 × cost 감소율).
4. 1등을 고르고, 그것이 있다고 보고 나머지를 다시 계산합니다. 원래 cost 의 5% 이상 더 줄여 주는 쿼리가 없으면 추천하지 않습니다.
   추천한 인덱스의 앞부분인 후보도 따로 추천하지 않습니다 (`(a, b)` 가 있으면 `(a)` 는 생략).
   PG18 은 skip scan 이 있어 더 많은 쿼리가 한 인덱스로 묶입니다 (버전 분기 없이 cost 로 판단).

5. 고른 인덱스(와 지금 쓰이는 기존 인덱스)에 `INCLUDE` 를 붙여 보고, 원래 cost 의 5% 이상 더 줄 때만 붙입니다 (컬럼 4개, 평균 폭 합계 64 bytes 이하).
6. 우선순위 = 절감 시간 - 쓰기 부담. 쓰기 부담이 더 크면 목록 아래로 내리고 ⚠ 를 붙입니다 (빼지는 않음).

**추천하는 인덱스 종류**

| 종류 | 언제 | 예 |
|---|---|---|
| 일반 / 표현식 | `=`, 범위, 정렬, 조인 조건 | `(cust_id, created_at DESC)` |
| partial | `IS NULL`, `IS NOT NULL`, boolean 처럼 값이 고정된 조건이고 맞는 행이 절반 이하 | `(created_at) WHERE done_at IS NULL` |
| INCLUDE | 테이블을 읽지 않아도 되게 할 수 있을 때. VACUUM 이 밀린 테이블은 효과가 작음 | `(kind) INCLUDE (amt)` |
| 드문 값 partial | 값 쏠림이 있는 `=` 조건. 얼마나 자주 그 값으로 조회하는지 몰라 점수 없이 참고로만 표시 | `(st) WHERE st = '<드문 값>'` |

B-tree 로 안 되는 조건은 따로 보여줍니다.

| 종류 | 언제 | 검증 |
|---|---|---|
| BRIN | 추천된 B-tree 의 대안. 시간순으로 쌓이는 256MB 이상 테이블의 범위 조회 | hypopg |
| GIN (`pg_trgm`) | `LIKE '%단어%'`, 정규식 | 미검증 |
| GIN | `jsonb @>` / `?`, 배열 `@>` / `&&`, 전문 검색 `@@` | 미검증 |
| GiST | 범위 타입 `&&` / `@>` | 미검증 |
| B-tree (`text_pattern_ops`) | `LIKE '단어%'` (값이 보이는 `plan-log` 에서만) | hypopg |
| 파티셔닝 | 20GB 이상이고 기간 조건 조회가 대부분이거나 오래된 행을 DELETE 로 지우는 테이블 | 근거 숫자만 표시 |

미검증은 hypopg 가 지원하지 않는 종류입니다. 조건 모양과 맞는 행의 비율(5% 이하)로 고른 것이므로 테스트 환경에서 확인하세요.

드문 값 partial 은 쿼리에 값이 직접 적혀 있거나 값별 계획(custom plan)을 쓸 때만 탑니다. 값을 바인드하는 prepared statement 가 일반 계획으로 굳으면 타지 않습니다.

**기존 인덱스 정리**

진단한 쿼리가 읽는 테이블에서 지워도 될 만한 인덱스를 같이 보여줍니다: 추천 인덱스가 대신함 / 중복 / 사용 기록 없음 / INVALID.
추천 인덱스가 있다고 보고 hypopg 로 그 인덱스를 숨긴 뒤, 진단한 쿼리 중 5% 이상 나빠지는 것이 있으면 목록에서 뺍니다 (hypopg 1.4 이상).
진단하지 않은 쿼리(월말 배치, 건너뛴 쿼리, 다른 노드의 조회)는 알 수 없으므로 `DROP INDEX` 전에 직접 확인하세요.

**쓰기 부담**

- pg_stat_statements 에 남은 INSERT / UPDATE / MERGE / COPY 의 행 수 × `--write-cost-us` 입니다. 절감 시간과 집계 기간이 같습니다.
- UPDATE 는 인덱스 컬럼을 바꾸면 전부, 아니면 HOT 이 아닌 비율만큼만 셉니다.
- 기본값 10us 는 가정입니다. PG18 에서 데이터가 전부 캐시에 있을 때 잰 값은 0.6 ~ 3us 였고, 디스크 I/O 를 감안해 크게 잡았습니다.
- 예상 크기는 hypopg 추정치이며 B-tree 중복 압축이 반영되지 않아 실제보다 클 수 있습니다 (중복이 많은 컬럼에서 추정 11MB, 실제 3.6MB).

**값 쏠림**

일반 계획은 평균적인 값 하나로 계산합니다. 예: `status` 가 B 99%, A 1% 면 50% 로 봅니다.
`컬럼 = $1` 조건의 분포를 `pg_stats` 에서 확인해, 차이가 크면 통계에 있는 흔한 값과 드문 값을 각각 넣어 cost 를 구하고 가중 평균을 점수에 씁니다.

- 비율은 호출당 반환 행 수로 계산합니다. 1,000행짜리 값과 1행짜리 값이 있는데 호출마다 1행이 나왔다면 드문 값만 조회한 것입니다
- 집계나 `LIMIT` 이 있어 행 수로 알 수 없으면 값의 빈도만큼 조회한다고 가정합니다 (어느 쪽인지 리포트에 표시)
- 쿼리에 쏠린 컬럼이 여럿이면 차이가 가장 큰 것 하나만 반영합니다
- 실제 값은 DB 안의 EXPLAIN 에만 쓰고 출력하지 않습니다

**HA 구성 (`--node`)**

`idx_scan` 은 노드마다 따로 셉니다. 스탠바이에서만 쓰는 조회용 인덱스는 프라이머리에서 0 으로 보입니다. 나머지 노드를 모두 알려 주면 합쳐서 판단합니다.

```bash
python3 pgplanwise.py workload --dsn "host=10.0.0.1 dbname=app user=pgplanwise" --node "host=10.0.0.2" --node "host=10.0.0.3"
```

물리 복제 노드만 됩니다. 복제 연결 수보다 적게 지정하면 빠진 노드 수와 함께 경고합니다. 쿼리 목록(pg_stat_statements)은 `--dsn` 노드 것만 봅니다.

**확장 통계 (`CREATE STATISTICS`)**

플래너는 `city = ? AND region = ?` 를 서로 무관하다고 보고 행 수를 훨씬 적게 추정합니다. 추정과 호출당 실제 행 수가 10배 이상 다르면,
테이블을 최대 3만 행만 읽어(`TABLESAMPLE`) 컬럼끼리 정말 얽혀 있는지 확인한 뒤 추천합니다. 파티션 테이블은 제외합니다.

**한계**

- 쏠림은 `=` 조건만 봅니다. 범위 조건의 쏠림은 반영되지 않습니다
- 실제 실행시간이 아니라 cost 비교입니다. 적용 전에 실제 값으로 `tune --analyze` 확인을 권장합니다
- `LIMIT $1` 은 호출마다 반환 행 수가 같을 때만 실제 값으로 바꿔 진단합니다. 아니면 플래너가 전체의 10% 를 읽는다고 가정합니다 (해당 쿼리에 표시)
- PG18 부터 `IN (1,2,3)` 은 목록이 하나로 합쳐져 저장되어 cost 가 실제보다 낮게 나올 수 있습니다 (해당 쿼리에 표시)
- DELETE, VACUUM, WAL 증가와 `WITH` / 트리거 / 함수 안의 쓰기는 부담에 넣지 않습니다. 인덱스 크기는 표시만 합니다
- superuser 로 실행하면 pgplanwise 의 EXPLAIN 은 pg_stat_statements 에 남지 않습니다. 일반 계정이면 진단한 쿼리마다 몇 개씩 남습니다 (반복 실행해도 늘지 않음). PG15 이하에서는 그 안에 값 쏠림 확인에 쓴 실제 값이 포함될 수 있습니다
- UPDATE / DELETE 는 EXPLAIN 만 해도 그 테이블의 쓰기 권한이 필요합니다. 읽기 전용 계정이면 건너뛰고 이유를 표시합니다

JSON 형식은 [docs/workload_json.md](workload_json.md).

## 업그레이드 비교 (`snapshot` / `compare`)

버전을 올리기 전에, 계획이 바뀌거나 오류가 나는 쿼리를 미리 찾습니다. 쿼리는 실행하지 않고 EXPLAIN 만 합니다.

```bash
# 1) 구버전: 상위 100개 쿼리와 계획을 파일로 저장 (pg_stat_statements 필요)
python3 pgplanwise.py snapshot --dsn "host=old dbname=app user=postgres" --out before.json

# 2) 파일을 옮겨서 신버전과 비교 (데이터를 옮기고 ANALYZE 까지 끝낸 뒤)
python3 pgplanwise.py compare --before before.json --dsn "host=new dbname=app user=postgres"
```

신버전 결과도 파일로 남기려면 `snapshot --queries before.json --out after.json` 후 `compare --before before.json --after after.json`.

| 구분 | 뜻 |
|---|---|
| 신버전에서 오류 | 없어진 함수 / 확장, 바뀐 문법 |
| 계획이 바뀌고 나빠짐 | cost 1.2배 초과. 빠진 인덱스 → 통계 → 행 수 차이 순으로 확인할 것을 표시 |
| 계획은 같지만 cost 증가 | 2배 이상. 데이터나 통계가 다른지 의심 |
| 좋아짐 | 예: PG18 skip scan |

- 신버전에 **비슷한 양의 데이터와 통계**가 있어야 합니다. 통계만 옮기면(`pg_dump --statistics-only`) 안 됩니다. 플래너가 실제 파일 크기를 보기 때문에 빈 테이블은 cost 0 이 됩니다
- `$1` 쿼리는 PG13 부터 값 없이 비교합니다 (`PREPARE` + `force_generic_plan`). 특정 값에서만 나빠지는 경우는 알 수 없습니다
- 파일에는 쿼리 원문이 들어 있습니다 (권한 600 으로 저장)
- JSON 형식: [docs/compare_json.md](compare_json.md)

**나빠진 계획 되돌리기 (신버전이 PG19 이상일 때)**

나빠진 쿼리는 구버전 계획을 PG19 의 `pg_plan_advice` 문법으로 옮겨 신버전에서 시험하고, 같은 계획이 되면 그 내용을 보여줍니다.

```
→ 급하면 구버전 계획으로 되돌릴 수 있음 (신버전에서 같은 계획이 되는 것을 확인, cost 4,981):
    SET LOCAL pg_plan_advice.advice = 'JOIN_ORDER(o c) HASH_JOIN(c) SEQ_SCAN(o) ...';
```

- `LOAD` 권한(superuser)이나 `session_preload_libraries = 'pg_plan_advice'` 가 필요합니다
- 쿼리를 고칠 수 없으면 `pg_stash_advice` 로 queryid 에 고정할 수 있습니다
- cost 가 커졌어도 실제로는 빨라졌을 수 있으니 **시간을 먼저 비교**하세요. 데이터가 바뀌어도 계획이 고정되므로 임시 조치로만 쓰세요

## 적용 전후 비교 (`effect`)

추정이 아니라 **운영 중 실제로 걸린 시간**을 비교합니다. 쿼리를 시험 실행하지 않습니다.

```bash
# 1) 인덱스를 만들기 직전
python3 pgplanwise.py workload --dsn "..." --format json --no-log > before.json
# 2) 추천 인덱스를 만들고 평소처럼 운영
# 3) 나중에
python3 pgplanwise.py effect --before before.json --dsn "..."
```

- pg_stat_statements 누적값의 차이로 계산하므로 1) 은 꼭 적용 **직전**에 만드세요
- 시간만 줄고 읽은 블록 수가 그대로면 캐시나 부하 차이일 수 있어 따로 표시합니다
- 메이저 버전이 바뀌면 비교할 수 없습니다 (`snapshot` / `compare` 사용)

## 로그 진단 (`plan-log`)

"가끔만 느린 쿼리" 를 그때의 실제 계획으로 진단합니다. 로그 파일만 있으면 DB 에 접속하지 않아도 됩니다.

```bash
python3 pgplanwise.py plan-log --file postgresql-Mon.log
python3 pgplanwise.py plan-log --file postgresql.csv --dsn "..."     # 인덱스 후보를 hypopg 로 검증
```

서버 설정 예 (새 접속부터 적용, 재시작 불필요)

```
session_preload_libraries = 'auto_explain'
auto_explain.log_min_duration = '1s'
auto_explain.log_format = json        # 필수. text 형식은 읽지 못함
auto_explain.log_analyze = on         # 실제 행 수까지 진단. 모든 쿼리에 측정 부담이 생김
auto_explain.log_timing = off         # 그 부담을 줄임
```

- stderr / csvlog / jsonlog 를 자동으로 구분하고 `.gz` 도 읽습니다. syslog 로 보낸 로그는 지원하지 않습니다
- 로그에는 실제 값이 있지만 출력에서는 `?` 로 가립니다
- PL/pgSQL 함수 안의 쿼리는 변수 이름이 그대로 남아 `--dsn` 검증을 못 할 수 있습니다 (로그 진단은 됨)

## 쿼리 고치기 (`rewrite`)

```bash
python3 pgplanwise.py rewrite --dsn "..."                       # pg_stat_statements 상위 50개
python3 pgplanwise.py rewrite --dsn "..." --sql "SELECT ..."    # 하나만
```

| 찾는 것 | 고친 쿼리 |
|---|---|
| `date(col) = X`, `col::date = X` | 만들어 줌 (`col >= X AND col < X + 1`) |
| `X = ANY(배열 컬럼)` | 만들어 줌 (`배열 컬럼 @> ARRAY[X]`, GIN 인덱스 사용 가능) |
| `NOT IN (서브쿼리)`, `count(*) > 0`, `OFFSET`, `ORDER BY random()`, `UNION`, 조인의 함수, `to_char` 비교, 조인 + `DISTINCT` | 방법만 설명 (결과가 달라질 수 있음) |

고친 쿼리는 컬럼 타입을 확인하고 cost 까지 비교합니다. SQL 을 완전히 해석하는 것이 아니라 모양으로 찾으므로 놓치는 것이 있을 수 있습니다.

## 적용 스크립트 (`script`)

```bash
python3 pgplanwise.py workload --dsn "..." --format json --no-log > before.json
python3 pgplanwise.py script --in before.json --out apply.sql --index 1 --index 2
#  → apply.sql, apply_rollback.sql
```

pgplanwise 는 파일만 만들고 실행하지 않습니다. 인덱스 이름이 `_ptidx` 로 끝나도록 정해져 있어 되돌리기 파일이 정확히 그 인덱스만 지웁니다.
`--with-cleanup` 을 주면 기존 인덱스 삭제도 **주석으로** 넣습니다. 적용한 뒤에는 같은 `before.json` 으로 `effect` 를 실행하면 됩니다.

## 기간별 비교 (`capture` / `trend`)

```bash
# cron: 매일 새벽 한 번
0 6 * * * python3 /opt/pgplanwise/pgplanwise.py capture --dsn "..." --dir /var/lib/pgplanwise/captures
# 최근 3개 파일로 [이전 구간] 과 [최근 구간] 비교
python3 pgplanwise.py trend --dir /var/lib/pgplanwise/captures
```

- "어제부터 느려졌다" 는 말을 들었을 때 어떤 쿼리가 달라졌는지, 읽는 양이 늘었는지 시간만 늘었는지 보여줍니다
- 구간마다 1초 이상 쓴 쿼리만 봅니다. 통계가 초기화된 구간은 그렇다고 알립니다
- 파일에는 쿼리 원문이 들어 있습니다 (권한 600). 오래된 파일은 자동으로 지우지 않습니다

## DB 상태 점검 (`health`)

```bash
python3 pgplanwise.py health --dsn "..." --ram 64GB
python3 pgplanwise.py health --dsn "..." --only vacuum --only schema
```

| 분야 | 점검하는 것 |
|---|---|
| `vacuum` | 트랜잭션 ID 소진, 밀린 autovacuum, 정리를 막는 긴 트랜잭션, 빈 공간(추정), 낡은 통계, 낮은 HOT 비율 |
| `schema` | 인덱스 없는 외래키, 끝나 가는 시퀀스, 기본키 없는 테이블 |
| `config` | `fsync` 등 위험한 설정, 메모리, 체크포인트, `work_mem`, 재시작을 기다리는 설정 |
| `activity` | WAL 을 붙잡은 복제 슬롯, 접속 수, 잠금 대기, 데이터 페이지 손상, 전체 스캔이 많은 테이블 |

- 카탈로그와 통계 뷰만 읽습니다. 테이블 데이터는 읽지 않습니다
- `work_mem` 은 임시 파일을 쓴 쿼리 전체를 보고 정합니다. 64MB 가 넘게 필요한 쿼리는 전체 설정 대신 그 쿼리에만 지정하도록 따로 보여줍니다
- 서버 메모리는 권한(superuser 또는 `pg_read_server_files`)이 있으면 서버에서 읽습니다. 없거나 컨테이너면 `--ram` 으로 지정하세요
- 메모리 권장값은 **전용 DB 서버** 기준의 출발점입니다
- 통계 뷰는 노드마다 따로라서, VACUUM 항목은 프라이머리에서 실행해야 합니다

## 제출용 리포트 (`report`)

```bash
python3 pgplanwise.py index-check --dsn "..." --format json > index.json
python3 pgplanwise.py effect --before before.json --dsn "..." --format json --no-log > effect.json
python3 pgplanwise.py report --in before.json --in effect.json --in index.json \
  --title "○○ 운영 DB 성능 점검" --author "홍길동" --out report.html
```

HTML 파일 하나이고 외부 주소를 쓰지 않습니다. 브라우저에서 인쇄하면 A4 PDF 로 저장됩니다.
`workload` / `plan-log` / `effect` 결과의 쿼리는 값이 가려져 있지만, 쿼리에 값이 직접 남은 경우(유틸리티 문 등)가 없는지 제출 전에 확인하세요.

## 진단 규칙 (15종)

| 규칙 | 감지 | 조치 방향 |
|---|---|---|
| seq_scan_inefficient | 대부분 버리는 전체 스캔 | 인덱스 후보 (= 컬럼 우선) |
| index_then_filter | 인덱스로 찾고 Filter 로 대부분 버림 | 복합 인덱스 |
| sort_for_limit | LIMIT 위해 전체 정렬 | (= 컬럼 + 정렬 컬럼) 인덱스 |
| nested_loop_many_loops | 안쪽을 수천 번 반복 | 조인 키 인덱스 / Hash Join 실험 |
| correlated_subquery | 상관 서브쿼리 반복 실행 | JOIN / EXISTS 재작성 |
| function_on_column | `date(col) = ...` | 범위 조건 재작성 / 표현식 인덱스 |
| implicit_cast_on_column | `col::numeric = ...` (varchar→text 같은 무해한 캐스트는 제외) | 바인드 타입 맞추기 |
| like_leading_wildcard | `LIKE '%...'` | pg_trgm GIN |
| or_condition_seq_scan | OR 때문에 전체 스캔 | 컬럼별 인덱스 / UNION ALL |
| bad_estimate | 추정 vs 실제 10배 이상 | ANALYZE / CREATE STATISTICS / Rows 힌트 실험 |
| sort / hash spill, lossy bitmap | 디스크 스필 | work_mem 실험 |
| high_heap_fetches | Index Only Scan 인데 heap 접근 | VACUUM |
| low_cache_hit | 디스크 read 위주 | shared_buffers / 콜드 캐시 확인 |
| planning_heavy / jit_overhead | 계획 시간 / JIT 과다 | prepared statement / jit off |

## 규칙 파일

판단 기준을 바꾸거나 규칙을 더할 때 프로그램을 다시 설치하지 않아도 됩니다. 폐쇄망에는 이 JSON 파일만 반입하면 됩니다.

```bash
python3 pgplanwise.py rules                       # 기준값과 설명
python3 pgplanwise.py rules --dump > rules.json   # 지금 값을 파일로
python3 pgplanwise.py rules --check rules.json    # 틀린 곳이 없는지, 무엇이 달라지는지
python3 pgplanwise.py --rules rules.json health --dsn "..."
```

```json
{
  "format": 1,
  "version": "2027.01-고객사A",
  "thresholds": {"health.cache_hit": 0.95, "plan.seq_scan_rows": 5000},
  "disabled": ["random_page_cost"],
  "plan_rules": [
    {"id": "big_cte", "severity": "medium", "pg_min": 13,
     "when": [{"field": "Node Type", "op": "==", "value": "CTE Scan"}, {"field": "Plan Rows", "op": ">", "value": 100000}],
     "message": "CTE 결과 {Plan Rows}행을 다시 읽음", "suggestion": "한 번만 쓰는 CTE 면 NOT MATERIALIZED 검토"}
  ]
}
```

- 기본값과 다른 것만 적으면 됩니다. 이름이 틀리면 실행하지 않고 어디가 틀렸는지 알려 줍니다
- `plan_rules` 의 `field` 는 `EXPLAIN (FORMAT JSON)` 의 노드 항목 이름입니다. 조건을 모두 만족하면 보고합니다
- 파일의 내용은 비교에만 쓰고 SQL 로 실행하지 않습니다
- 결과 JSON 에 규칙 파일의 `version` 과 `sha256` 이 남아, 어떤 기준으로 나온 결과인지 알 수 있습니다

## 안전장치 (운영 DB 에서 쓰기 전에 꼭 읽기)

이 도구는 사용자 SQL 을 `psql` 로 EXPLAIN 합니다. 그래서 아래를 강제합니다.

| 위험 | 막는 방법 |
|---|---|
| `SELECT ...; COMMIT; DROP TABLE x` 처럼 뒤에 붙은 문장 실행 | `sqlguard` 문장 분리기(주석/문자열/`$tag$` 인식)로 **한 문장만** 허용, psql 메타명령 `\` 차단 |
| `--analyze` 로 쿼리가 실제 실행되며 데이터 변경 | 항상 트랜잭션 안에서 실행 후 **ROLLBACK**. DML 이 아닌 문장은 **READ ONLY 트랜잭션** → `WITH d AS (DELETE ...) SELECT` 같은 숨은 쓰기는 에러로 차단 |
| `verify` 에 넣은 인덱스 DDL | `CREATE INDEX` 한 문장 형식만 허용 |
| 오래 도는 쿼리 / 락 대기 | `statement_timeout` 5분, `lock_timeout` 5초 기본 (`--statement-timeout` 으로 변경) |
| 비밀번호 노출 | DSN 의 `password=` 는 argv 대신 `PGPASSWORD` 로 전달(ps 에 안 보임), 로그에는 `****` 로 마스킹, 로그 파일 0600 |

남는 한계
- ROLLBACK 해도 **시퀀스 nextval, dblink, 외부 파일 쓰기** 같은 트랜잭션 밖 부작용은 되돌릴 수 없습니다.
  DML 을 `--analyze` 할 땐 이 점을 알고 쓰세요.
- 더 안전하게 쓰려면 **검증 전용 계정**을 권장합니다 (PG14+):
  ```sql
  CREATE ROLE pgplanwise LOGIN PASSWORD '...';
  GRANT pg_read_all_data, pg_read_all_stats TO pgplanwise;
  -- hypopg 함수는 기본적으로 PUBLIC 실행 가능. pg_hint_plan 실험만 superuser 필요
  ```
- 인덱스 추천은 cost(추정) 기준입니다. `tune` / `verify` 는 **쓰기 부하(INSERT/UPDATE 비용)를 반영하지 않습니다** (`workload` 만 추정치로 반영).
- `index-check` 의 `idx_scan` 은 그 노드 통계입니다. 스탠바이가 있으면 `--node` 로 모두 지정하세요.
  빠진 노드가 있으면 리포트에 경고가 붙습니다.

## 로그와 언어

- `tune` / `workload` / `compare` / `effect` / `plan-log` / `health` 는 실행한 위치의 `pgplanwise_log/{명령}_{id}_{날짜}.log` 에 결과를 이어서 기록합니다. `--no-log` 로 끕니다
- DSN 비밀번호는 가리고, 디렉토리 700 / 파일 600 입니다. `tune` 에 넣은 SQL 은 **그대로** 남습니다
- 오류, 안내, `--help` 는 로케일이 UTF-8 이면 한국어, 아니면 영어입니다. `--lang ko|en` 또는 `PGPLANWISE_LANG`
- cron 처럼 `LANG` 이 비어 있는 곳에서는 영어로 나옵니다
- 리포트 본문은 한국어만 있습니다. 서버 콘솔에서 한글이 안 보이면 파일로 저장해 PC 에서 보세요

## 환경변수

| 변수 | 내용 |
|---|---|
| `PGPLANWISE_LANG` | 화면 언어 `ko` / `en` |
| `PGPLANWISE_RULES` | 규칙 파일 경로 |
| `PGPLANWISE_STATEMENT_TIMEOUT` / `PGPLANWISE_LOCK_TIMEOUT` | 시간제한 기본값 (5min / 5s) |
| `PGPASSWORD`, `PGPASSFILE`, `PGSSLMODE` 등 | psql 이 그대로 사용 |

## 문제 해결

| 메시지 / 증상 | 원인과 조치 |
|---|---|
| `SyntaxError: future feature annotations is not defined` | pgtune 1.5.0 이하를 Python 3.6 으로 실행함. 새 버전을 쓰거나 Python 3.7 이상으로 실행 |
| `DB 접속 실패` / `cannot connect to the database` | 아래 psql 원문 확인. `Connection refused` 면 주소 / 포트 / `listen_addresses`, `no pg_hba.conf entry` 면 pg_hba.conf, `password authentication failed` 면 비밀번호 |
| `psql 이 없음` / `psql not found` | PostgreSQL 클라이언트 설치 또는 `PATH` 에 추가 |
| `pg_stat_statements 가 접속한 DB 에 없음` | 접속한 DB 에 `CREATE EXTENSION`. preload 등록과 재시작도 필요 |
| `다른 계정의 쿼리가 보이지 않음` | `GRANT pg_read_all_stats TO 계정;` |
| `hypopg extension 미설치` | 진단할 DB 에 `CREATE EXTENSION hypopg;` |
| `LOAD 'pg_hint_plan' 권한 없음` | superuser 로 실행. 인덱스 추천에는 영향 없음 |
| `relation "..." does not exist` 로 건너뜀 | 스키마를 생략한 쿼리. `--search-path app,public` |
| `canceling statement due to statement timeout` | `--statement-timeout 30min` (명령 앞에) |
| 추천 인덱스가 없음 | 통계가 쌓인 지 얼마 안 됐거나(`--min-calls 1`), 이미 적절하거나, 쿼리를 고쳐야 하는 경우. 쿼리별 진단을 볼 것 |
| 인덱스를 만들었는데 안 씀 | `ANALYZE` 를 했는지, 만든 인덱스가 `INVALID` 가 아닌지(`index-check`), 실제 값으로 `tune --analyze` |
| 한글이 깨짐 | 터미널을 UTF-8 로 (PuTTY: Window > Translation). 안 되면 `--lang en` |

더 모르겠으면 [ai-guide.md](ai-guide.md) 를 생성형 AI 에 첨부하고 물어보세요.
