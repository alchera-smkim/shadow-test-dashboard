# Shadow Test 통합 대시보드

하나의 Docker 이미지가 운영 DB 결과 동기화, Shadow S3 이미지 백업, 로컬 데이터 저장, 비교 대시보드를 함께 실행한다.

```text
운영 MySQL ──(SSH bastion, SELECT only)──▶ /data/shadow.db
                                                │
S3 shadow/ ──────(암호화 상태로 백업)────▶ ./data/images
기존 백업 ./download ──(읽기 전용)───────────────────┘
                                                │
                                  Shadow dashboard :8765
```

운영 DB 또는 S3 연결이 일시적으로 실패해도 마지막으로 저장된 SQLite 결과와 이미지는 계속 조회할 수 있다. `/data`를 테스트 서버 디렉터리에 bind mount하므로 컨테이너를 다시 만들어도 데이터가 유지된다.

## 실행 계획과 주기

| 작업 | 기본 실행 시점 | 저장 위치 | 실패 시 동작 |
|---|---|---|---|
| 이미지 백업 + 운영 DB 동기화 + 임시 SSA 백필 | 매일 03:00 KST | `/data/shadow.db`, 서버 `./data/images` | 기존 데이터로 계속 서비스하고 다음 실행 때 재시도 |
| 대시보드 | 컨테이너 실행 중 상시 | 임시 조회 스냅샷 | 최근 정상 데이터 표시 |

매일 S3 이미지 백업이 끝나면 운영 DB 결과와 고객사 설정을 같은 작업에서 동기화하고, 로컬 이미지와 결과를 다시 연결해 대시보드를 갱신한다. 별도의 1시간 DB 동기화 작업은 없다. DB 결과는 원본 `id`를 키로 upsert한다. 마지막 성공 `created_at`보다 기본 30분 앞에서 다시 읽으므로 겹친 범위는 중복되지 않고 늦게 반영된 행도 보정한다. 고객사명은 `customers`를 조인하고 `ocr_ssa_shadow_configs`를 읽어 고객사별 여섯 신분증의 OFF/OCR/SSA/OCR+SSA 설정을 표시한다. 주민등록증은 `idcard`, 운전면허증은 `driver_license`를 각각 사용하고 전체 실행이 OFF인 고객사의 선택 칩은 회색으로 표시한다. 문서 값 0은 OCR이며 NULL만 OFF다. 설정 동기화에는 ais-kyc V9 문서 컬럼이 필요하고 기존 SQLite 컬럼은 자동 추가한다. 설정 행이 없는 고객사는 문서별 OFF로 표시된다.

서비스 초기화, 예약 동기화와 `--refresh-once`는 동일한 로컬 DB에 대해 한 번에 하나씩 실행한다. 다른 작업이 진행 중이면 완료될 때까지 기다리고, 수동 동기화는 백업과 DB 동기화가 끝난 뒤 이미지 연결을 갱신한다. SQLite의 이미지 연결 경로는 추가·변경·삭제된 값만 한 트랜잭션으로 반영한다.

신분증 필터·목록·상세는 저장된 요청 경로와 옵션으로 구분한다. `/api/ocr/idcard-driver`의 `request_options`가 JSON 객체이면 `driver_type=true`와 `false` 모두 운전면허증, 키 미포함은 주민등록증이다. 옵션 미수집·잘못된 옵션으로 둘을 구분할 수 없으면 신분증 이름을 빈칸으로 표시하며 별도 필터는 제공하지 않는다. OCR `id_type`, `document_type` 또는 현재 고객사 설정으로 과거 신분증을 추정하지 않는다. 경로가 없는 행은 전체 목록에 —로 남기고 개별 신분증 필터에서 제외한다.

KYC V11의 `request_options`, `provider_calls`도 SQLite에 저장한다. 원격 컬럼이 없는 구버전은 NULL로 읽고 로컬 컬럼은 자동 추가한다. 같은 id/transaction/attempt를 재동기화할 때 미수집 메타데이터가 기존 값을 지우지 않으며 명시적인 `{}`·`[]`는 원본 값을 따른다. 상세 화면은 OCR·SSA 결과 제목 옆에 실제 공급자와 저장된 호출 호스트를 `OCR Trust(ocr-trust-prod-fkr1)`, `USEB(lb1)`처럼 표시한다. 호스트의 `.useb.co.kr` 접미사는 생략하며 주소가 미수집이면 공급자만 표시한다. USEB와 OCR Trust 모두 파란색이며 호출 기록이 없는 과거 데이터에는 공급자 이름을 표시하지 않는다. 별도 호출 내역과 요청 옵션 영역은 표시하지 않는다. eKYC 비교 결과는 추가 SSA가 실행되면 해당 결과이고 아니면 원래 OCR 결과다. 공급자와 주소 모두 그 비교 결과에 해당하는 호출 기록을 따르며, 과거 호출 기록과 실제 접속 IP를 추정하지 않는다.

OCR provider 구분은 JSON 내부 키의 camelCase/snake_case 형태를 추정하지 않고 운영 DB의 `ekyc_result`, `shadow_result` 컬럼을 그대로 따른다. 각 응답의 `data` 또는 `content`에서는 두 표기법을 모두 지원한다. 이름은 값이 있는 `user_name`/`userName`을 우선 사용하고, 없으면 `user_name_eng`/`userNameEng`를 상세 표시와 비교 집계에 사용한다. 필드 일치율의 양쪽 값 존재 건수는 `null`, 누락, 빈 문자열, 공백 문자열을 제외하고 두 결과에 실제 값이 모두 있는 행만 집계한다. 양쪽 provider에 OCR 데이터가 존재하는 요청에서 특정 필드만 한쪽에 있으면 해당 필드를 불일치로 표시한다. 한 provider의 비교 대상 OCR 필드가 모두 비어 있거나 양쪽 모두 해당 필드가 비어 있으면 비교 불가로 처리하고 OCR 필드 불일치에서는 제외한다. 요청 상세의 불일치 필드는 문자 단위 차이를 eKYC와 Shadow 색상으로 나누어 강조하며, 한쪽 값이 비어 있으면 `값 없음`으로 표시한다.

통합 앱의 S3 백업은 `shadow/` 객체를 암호화된 상태로 보관한다. DB 동기화와 이미지 백업 후 앱은 `data/images`와 기존 `download`를 검색한다. Shadow 객체 파일명 속 `transaction_id`, `attempt_id`가 결과 행과 모두 일치할 때 실제 파일 또는 ZIP 멤버 위치를 SQLite의 `local_image_path`에 저장한다. Shadow 이미지가 없으면 같은 고객사와 transaction에 결과가 한 건, 백업된 `id_card` 객체가 한 개일 때 해당 제출 사진을 상세 화면에 표시한다. 대시보드는 SQLite에 저장된 모든 결과를 집계와 목록에 포함한다. 상세 화면은 연결된 이미지를 보여주거나 `이미지 없음`을 표시한다. 이미지는 보기와 다운로드 요청에서 메모리로 복호화한다.

## 테스트 서버 배포

### 1. 설정 파일 준비

```bash
touch .env
mkdir -p data ssh
chmod 700 ssh
```

`.env`에서 다음 값을 실제 환경에 맞게 채운다.

- `SOURCE_DB_*`: bastion에서 접근할 수 있는 운영 MySQL 주소와 읽기 전용 계정
- `SOURCE_SYNC_SINCE`: 처음 가져올 Shadow 결과의 시작 시각
- `BASTION_*`: 테스트 서버가 접속할 bastion 주소, 사용자, SSH 비밀번호
- `AWS_*`: S3 접근 설정. EC2 instance role을 쓰면 access key 두 값은 비운다.
- `DB_HEX_SECRET_KEY`, `STORAGE_GCM_V1_KEY`: 기존 CBC 및 GCM 이미지 복호화 키

`BASTION_PASSWORD`는 Git에서 제외되는 `.env`에만 저장한다. 앱은 `sshpass -e`를 사용해 비밀번호를 명령행 인자에 넣지 않고 SSH 자식 프로세스 환경으로 전달한다.

`ssh/known_hosts`에는 사전에 신뢰 여부를 확인한 bastion host key를 넣는다. 앱은 `StrictHostKeyChecking=yes`로 실행되며 확인되지 않은 호스트에는 연결하지 않는다. `known_hosts`는 컨테이너 `/run/ssh`에 읽기 전용으로 마운트된다.

운영 DB 계정에는 `ocr_ssa_shadow_results`, `customers`, `ocr_ssa_shadow_configs` 세 테이블의 `SELECT` 권한만 부여한다.

```sql
SELECT r.id,
       r.transaction_id,
       r.s3_image_url,
       r.ekyc_result,
       r.attempt_id,
       r.customer_id,
       r.requested_operations,
       r.shadow_result,
       r.error_details,
       r.created_at,
       r.ekyc_provider_elapsed_ms,
       r.shadow_provider_elapsed_ms,
       c.name AS customer_name
FROM ocr_ssa_shadow_results r
LEFT JOIN customers c ON c.id = r.customer_id;
```

### 2. 한 이미지로 빌드하고 실행

```bash
docker compose up -d --build
docker compose logs -f shadow-dashboard
```

`docker-compose.yml`에는 `shadow-dashboard` 서비스 하나만 있다. 별도 MySQL/PostgreSQL 컨테이너는 필요하지 않다.

### 3. 상태 확인

```bash
curl http://127.0.0.1:8765/healthz
curl http://127.0.0.1:8765/api/status
```

`/api/status`는 로컬 이미지가 연결된 결과 수와 최신 시각, DB 동기화와 S3 백업의 최근 상태를 제공한다. 대시보드 상단은 `/api/dashboard`의 전체 결과 수와 최신 시각을 표시한다. 브라우저에서는 `http://테스트서버:8765/`로 접속한다. 앱 자체 로그인은 없으므로 사내망에서만 포트를 허용한다.

중지와 재시작:

```bash
docker compose restart shadow-dashboard
docker compose down
docker compose up -d
```

`docker compose down`은 bind mount의 `data/`를 삭제하지 않는다.

예약 시각을 기다리지 않고 이미지 백업부터 DB 동기화, 이미지 연결까지 한 번 실행하려면 다음 명령을 사용한다. 별도 프로세스가 SQLite를 갱신하므로 완료 후 실행 중인 대시보드를 재시작해 메모리 데이터를 다시 읽는다.

```bash
docker compose exec shadow-dashboard python -m shadow_app.main --refresh-once
docker compose restart shadow-dashboard
```

## 주요 환경 변수

| 변수 | 기본값 | 설명 |
|---|---:|---|
| `DATA_DIR` | `./data` | 테스트 서버의 영구 저장 경로 |
| `LEGACY_IMAGE_DIR` | `./download` | 대시보드가 함께 조회할 기존 백업 경로(읽기 전용) |
| `SOURCE_SYNC_SINCE` | 없음 | 최초 동기화 시작 시각, 최초 실행에 필수 |
| `SYNC_ENABLED` | `true` | S3 백업 후 운영 DB 동기화 단계 실행 여부 |
| `SYNC_OVERLAP_MINUTES` | `30` | 증분 커서 이전 재조회 범위 |
| `SOURCE_DB_TIME_ZONE` | `+09:00` | MySQL 세션과 대시보드 집계 시간대 |
| `SOURCE_CONFIG_TABLE` | `ocr_ssa_shadow_configs` | 고객사별 전체 실행 및 여섯 문서의 작업 설정 테이블 |
| `S3_BACKUP_SCHEDULE` | `03:00` | 매일 이미지 백업·DB 동기화 통합 작업 시각 |
| `S3_BACKUP_AT_START` | `false` | 시작 직후 통합 작업도 실행할지 여부 |
| `SSA_BACKFILL_ENABLED` | `false` | 통합 작업 뒤 임시 SSA 백필 실행 여부 |
| `SSA_BACKFILL_UNTIL` | 없음 | SSA 백필 마지막 실행일(포함, `YYYY-MM-DD`, 컨테이너 `TZ` 기준) |
| `SHADOW_BACKFILL_LEGACY_UNTIL` | 없음 | 해외 여권 전용이었던 과거 구간의 종료 시각(미포함). 명시한 구간에서만 종류 미상/OCR 과거 SSA 보정 허용 |
| `CUSTOMER_IDS` | 빈 값 | S3 백업 고객사 제한, 쉼표 구분 |
| `DASHBOARD_PORT` | `8765` | 테스트 서버 공개 포트 |

위 환경 변수와 아래 백필 API 설정을 실제 환경에 맞게 `.env`에 지정한다.

## 데이터와 이미지 경로

```text
data/
├── shadow.db
├── shadow.db-wal
├── shadow.db-shm
└── images/
    ├── .downloaded_keys.txt
    ├── 2026-09-14.zip
    └── logs/
```

현재 Shadow 객체 키가 `shadow/{customerId}_{transactionId}_{fileId}`이면 ZIP 내부에는 다음처럼 저장한다.

```text
{customerId}/{transactionId}/shadow_{customerId}_{transactionId}_{fileId}.enc
```

새 백업은 서버의 `./data/images`에 저장한다. 기존 `./download`는 컨테이너의 `/legacy-images`에 읽기 전용으로 연결하고, 대시보드는 두 경로를 함께 재귀 검색한다. 과거 버전이 만든 `{customerId}/unknown/...` 경로와 하위 폴더로 옮긴 ZIP, ZIP 내부에 상위 폴더가 한 단계 더 붙은 백업도 함께 찾는다. 이미지 색인은 `/data/image-index.sqlite3`에 저장한다. 앱 시작 및 매일 03:00 통합 작업, `--refresh-once` 실행 시 새로 생성되거나 변경된 백업의 색인만 갱신하고 삭제된 파일의 색인은 제거한다. 대시보드 조회와 이미지 열기 요청은 백업 폴더를 다시 검색하지 않는다. 이미지 연결을 완료한 결과는 한 행씩 변환해 임시 SQLite 조회 스냅샷에 목록·통계 인덱스와 압축 상세 결과를 저장한다. 갱신이 완료되면 조회 스냅샷을 교체한다. 브라우저는 가벼운 HTML과 `/api/dashboard`의 조회 조건별 통계 및 50/100/200건 목록을 받고, 상세 보기에서 `/api/dashboard/detail/{id}`로 해당 결과 하나만 조회한다. 기존 날짜·고객사·신분증 필터는 전체 선택 범위의 통계를 계산하고 목록 전용 필터 및 검색은 페이지 건수에 적용한다.

## 장애 확인

DB 동기화가 실패하면 `/api/status`의 `database_sync` 메시지, bastion 주소·비밀번호와 host key, 운영 DB 도달 여부, 세 테이블의 `SELECT` 권한을 확인한다.

이미지가 열리지 않으면 `/api/status`의 `s3_backup` 메시지, `/data/images`의 ZIP, `.downloaded_keys.txt`와 ZIP 내부 파일, S3 lifecycle 삭제 여부, CBC/GCM 복호화 키를 확인한다.

## 개발 및 검증

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile shadow_app/*.py shadow_app/*/*.py
```

CSV로 정적 HTML을 만들거나 기존 CSV 서버를 실행하는 방법은 [대시보드 문서](shadow_app/dashboard/README.md)에 남겨 두었다. S3 백업 도구는 통합 앱에서 one-shot subprocess로 실행하며, 독립 실행도 가능하다.

```bash
python3 shadow_app/images/backup.py --out ./data/images --prefixes shadow
python3 shadow_app/images/backup.py --prefixes shadow --dry-run --limit 3
```

## Shadow 이름 누락 1회성 보정

`shadow_app.backfill_shadow_names`는 **로컬 SQLite**의 `shadow_results.shadow_result`에서 OCR은 성공했지만 `user_name`과 `user_name_eng`가 모두 비어 있는 행만 보정한다. 기존 `success`/`data`와 새 `result`/`content`, camelCase 이름 키도 지원한다. `null`, 누락, 빈 문자열, 공백 문자열은 이름 없음으로 처리한다. 이미 영문 이름이 저장되어 있거나 OCR이 실패·미상인 행은 제외한다. 로컬 이미지 경로가 연결된 행만 대상으로 하며 고객사의 현재 Shadow ON/OFF 설정과 관계없이 처리한다. 해외 여권으로 확인된 OCR/OCR+SSA 행만 대상이며 SSA-only와 다른 신분증은 제외한다. 종류 미상 과거 행은 해외 여권 전용 구간임을 확인하고 `SHADOW_BACKFILL_LEGACY_UNTIL`을 명시했을 때만 대상에 포함한다.

새 코드를 서버에 반영한 뒤 `docker compose up -d --build shadow-dashboard`로 앱을 갱신한다. 아래 기본 실행은 **대상 수와 ID만 출력**하며, API 호출·DB 변경·이미지 복호화를 하지 않는다.

```bash
docker compose exec shadow-dashboard python -m shadow_app.backfill_shadow_names
```

`--apply`를 붙이면 로컬 백업 이미지를 메모리에서 복호화해 **Shadow에만** 다시 요청하고 이름을 SQLite에 저장한다. `SHADOW_SSA_*`의 URL·헤더·인증·파일 필드·폼·시간 제한·재시도 설정을 그대로 재사용하며, `ssa_mode`는 이름 보정에 맞게 항상 `false`로 지정한다. 응답에 SSA 결과가 함께 있어도 이름만 저장한다. 응답은 성공 상태와 값이 있는 이름을 모두 확인해야 저장된다. MySQL·Quram에는 접속하지 않으며 별도 스케줄에도 등록하지 않는다.

```bash
# 원하는 경우 소량 먼저 적용
docker compose exec shadow-dashboard python -m shadow_app.backfill_shadow_names --limit 10 --apply

# 남은 이름 누락 행 전체 적용
docker compose exec shadow-dashboard python -m shadow_app.backfill_shadow_names --apply

# 실행 중인 대시보드가 SQLite의 보정 결과를 다시 읽도록 재시작
docker compose restart shadow-dashboard
```

`--id 19`, `--customer-id 123`, `--since "2026-09-23 00:00:00"`, `--until "2026-09-24 00:00:00"`, `--limit 10`으로 범위를 좁힐 수 있다. 시작 시각은 포함하고 종료 시각은 제외한다. `--local-db /path/to/shadow.db`로 다른 SQLite 경로를 지정할 수 있다. 기본 경로는 `LOCAL_DB_PATH` 또는 데이터 디렉터리의 `shadow.db`다. 이미지 복호화 키는 기존 `DB_HEX_SECRET_KEY`/`STORAGE_GCM_V1_KEY`를 사용한다.

저장은 기존 응답의 `data`/`content` 안에서 값이 있는 `user_name`·`user_name_eng`만 추가한다. eKYC 결과, 다른 OCR 필드, SSA, 응답시간, 오류 정보는 유지한다. 보정 이름은 `shadow_name_backfills`에도 같은 트랜잭션으로 저장한다. 이후 원본 동기화에서 같은 요청의 이름이 여전히 비어 있으면 보정값을 복원하고, 원본에 이름이 있으면 그 값을 사용한다. 처리 직전과 저장 직전에 이름과 요청 식별자를 다시 확인하므로 다른 작업이 채운 이름은 덮어쓰지 않는다.

완료 행은 재실행 시 제외되고 실패 행만 다시 대상이 된다. 이미지 읽기·복호화 또는 Shadow 요청 실패는 다음 행으로 넘어가며, 실패가 한 건이라도 있으면 종료 코드 1을 반환한다. DB 저장 오류는 실행을 중단한다. 기본 행 간 대기 시간은 0.2초이며 `--delay`로 변경한다. 실행별 상태·HTTP 상태·오류 종류는 데이터 디렉터리의 `logs/shadow_name_backfill_*.jsonl`에 기록하고, `--audit-file`로 경로를 바꿀 수 있다. 이름·다른 OCR 값·응답 본문·인증 정보는 이 로그에 기록하지 않는다.

## 과거 이미지 SSA 결과 1회성 보정

`shadow_app.backfill_ssa`는 로컬 `shadow.db`에 이미지가 연결된 과거 행을 읽고, 이미지를 메모리에서 복호화한 뒤 Quram SSA와 Shadow SSA를 차례로 호출한다. Quram 응답은 `ekyc_result`, Shadow 응답은 `shadow_result`에 대응한다. 기존 응답 JSON 구조를 유지하고 `id_real`, `id_confidence`를 교체한다. 성공 응답에 OCR 값이 있으면 기존 값이 없는 필드만 같은 결과 JSON에 채운다. camelCase/snake_case 별칭을 함께 확인하며 기존 이름과 OCR 값은 덮어쓰지 않는다. 별도 OCR 백필 테이블은 만들지 않는다. 재동기화 시 같은 transaction/attempt의 원본에서 OCR 필드가 누락되면 현재 로컬 결과의 값을 유지하고, 원본에 값이 있으면 그 값을 따른다. 저장 위치는 기존 `success`/`data` 형식이면 `data`, 새 `result`/`content` 형식이면 `content`다.

2026-09-23 09:57:52.035099 요청 시점부터 확인된 `result`/`content` 응답은 대시보드와 백필 모두 지원한다. 날짜로 분기하지 않고 각 응답 구조를 읽으므로 이전 형식과 새 형식이 섞여 있어도 처리한다. 새 형식은 `result.code="G0001"`을 성공으로, 다른 비어 있지 않은 문자열 코드를 실패로 판정하고 `result.message`를 표시한다. `content.auto_confirm`은 SSA 판정으로 사용하지 않으며 SSA 두 값이 없으면 백필 대상에 남는다.

문서/작업 범위는 해외 여권으로 확인된 SSA/OCR+SSA 행이다. 다른 신분증은 처리하지 않는다. 종류 미상 또는 OCR만 실행했던 과거 행은 해외 여권 전용 구간의 종료 시각을 `SHADOW_BACKFILL_LEGACY_UNTIL`로 명시했을 때만 허용한다. 작업 미상은 제외하며 `--force`와 `--all-configs`도 이 범위 제한을 우회하지 않는다.

이 범위 안에서 기본 대상은 현재 `ocr_ssa_shadow_configs`가 OFF이거나 설정 행이 없는 고객사이며, 양쪽 결과에 SSA 값이 이미 있는 행은 제외된다. `--customer-id`를 명시하면 현재 ON/OFF와 관계없이 지정 고객사를 대상으로 한다. 실제 `ais-kyc` 계약과 동일하게 두 API 모두 `/ocr/passport-overseas`에 `image`, `ssa_mode=true` multipart 필드를 보낸다. Quram/USEB 요청은 `QURAM_SSA_AUTH_URL`에서 Basic credential로 JWT를 발급·캐시하여 Bearer 인증하고, 고객사별 credential이 다르면 `QURAM_SSA_BASIC_AUTH_BY_CUSTOMER_JSON`에 `{"123":"base64-credential"}` 형태로 지정한다. Shadow 요청은 별도 인증 헤더를 사용하지 않는다.

API 주소와 계약은 `.env`의 `QURAM_SSA_*`, `SHADOW_SSA_*`로 재정의할 수 있다. Quram URL을 명시하지 않으면 `OCR_PASSPORT_OVERSEAS_API_ADDRESS`를 `USEB_API_ADDRESS`보다 우선 사용한다. 명시한 `QURAM_SSA_URL`이 최우선이다. 헤더와 추가 form 필드는 JSON 객체로 적으며 form 값에는 `{transaction_id}`, `{attempt_id}`, `{customer_id}` 같은 행 필드를 사용할 수 있다. 응답의 SSA 값은 최상위와 `content`, `data`, `result`, `response`로 감싼 객체(중첩 포함)의 `id_Real`/`id_real`/`idReal` 및 `id_confidence`/`idConfidence` 표기를 지원한다. 완료 여부 검사와 재동기화 시 보정값 복원도 저장된 응답의 `data` 또는 `content`를 따른다.

먼저 적은 범위로 API 응답만 확인한다. 이 실행은 두 외부 API를 실제 호출하지만 DB는 변경하지 않는다. 결과와 오류는 `/data/logs/ssa_backfill_*.jsonl`에 남는다.

```bash
docker compose exec shadow-dashboard \
  python -m shadow_app.backfill_ssa --customer-id 123 --since "2026-09-01 00:00:00" --limit 10
```

감사 로그를 확인한 뒤 `--apply`로 로컬 SQLite에 저장한다. 이 스크립트는 운영 DB에 접속하지 않으며 DB 계정 설정도 필요 없다. Quram이 실패해도 Shadow는 별도로 호출한다. 한쪽만 성공해도 해당 SSA 결과를 즉시 저장하며, 재실행 시 SSA 값이 있거나 최신 별도 시도 이력이 실패한 provider는 건너뛰고, SSA 값이 없는 쪽만 호출한다. 별도 시도 이력이 없는 기존 `OCR_SSA` 요청의 실패도 제외한다.

```bash
docker compose exec shadow-dashboard \
  python -m shadow_app.backfill_ssa --customer-id 123 --since "2026-09-01 00:00:00" --apply
```

기존 결과나 실패 건을 명시적으로 다시 처리하려면 `--force`, 현재 Shadow ON 고객사까지 포함하려면 `--all-configs`를 사용한다. 완료·실패 provider는 기본 재실행 대상에서 제외한다. 보정 값은 SQLite의 `ssa_backfills`에도 저장하며 이후 운영 DB 동기화에서 같은 행을 다시 읽어도 SSA 보정 값은 유지하고 최신 OCR 필드는 반영한다.

며칠 동안 자동 처리하려면 `.env`에 다음처럼 설정한다. 종료일은 포함되며, 이후에는 백필만 건너뛰고 기존 이미지 백업·DB 동기화는 계속된다.

```dotenv
SSA_BACKFILL_ENABLED=true
SSA_BACKFILL_UNTIL=2026-09-21
```

매일 기존 `S3_BACKUP_SCHEDULE` 시각에 이미지 백업과 운영 DB 동기화를 마친 뒤 이미지 경로를 연결하고, `--all-configs --apply` 백필을 실행한다. 완료·실패 provider는 재요청하지 않고 SSA 결과가 없는 provider만 처리한다. 실행 후 SQLite 결과를 다시 읽어 대시보드를 갱신하므로 컨테이너 재시작은 필요 없다. `S3_BACKUP_ENABLED=false`이면 이 통합 스케줄 자체가 등록되지 않는다.

### SSA 실패 원인과 provider별 결과 확인

`shadow_results`에 저장된 OCR 성공 메시지는 OCR 영역에 표시한다. 별도 SSA 백필 이력의 메시지는 대시보드에 표시하지 않는다.

각 HTTP 시도마다 콘솔과 감사 JSONL에 provider 이름, 응답 수신 여부, HTTP 상태, 인증/추론 단계, 응답의 `success` 또는 `result.code`에 따른 상태, 오류 코드·메시지, provider transaction ID, JSON 키 구조, SSA 값, 소요 시간과 재시도 여부를 기록한다. OCR 데이터 값·이미지·토큰·인증 헤더·응답 원문은 저장하지 않는다. 오류 메시지는 최대 500자로 제한하며 공급자가 개인정보를 메시지에 포함할 수 있으므로 진단 로그도 내부에서 취급한다.

추론 요청 직전 실제 multipart 본문을 다시 파싱한 `request` 진단도 기록한다. 호스트·경로(쿼리와 URL 인증정보 제외), 전체 Content-Type·바이트 수, 종료 boundary 유무·파싱 결함, 각 파트의 이름·MIME·크기를 확인할 수 있다. 파일 파트는 생성된 파일명, 복호화 이미지와의 바이트 일치 여부(`matches_image`), 이미지 시그니처로 추론한 MIME을 남긴다. `ssa_mode`, `extract_face`, `mask_mode`, `secret_mode`의 불리언 형태 값만 실제 전송된 형태로 기록하고 다른 폼 값은 마스킹한다. `ssa_mode_present`와 `extract_face_present`로 누락을 구분한다. 이는 클라이언트가 만든 요청의 검증이며 서버에서의 파싱 성공을 보장하지 않는다. 불리언 옵션은 Java 클라이언트처럼 파트에 `Content-Type: application/json`을 지정하고 소문자 JSON 불리언으로 전송한다. `{"ssa_mode":true}`와 기존 `{"ssa_mode":"true"}` 모두 지원한다. 위 네 옵션의 문자열은 공백·대소문자를 정규화하며 true/false 이외의 값은 호출 전에 거절한다. 일반 문자열 파트는 `text/plain; charset=UTF-8`, 이미지 파트는 파일 MIME을 사용한다. Quram과 Shadow에 공통 적용된다.

`--apply` 실행에서는 SQLite `ssa_backfill_attempts`에 같은 진단 이력을 누적하며, 성공한 SSA 값과 그 시도 이력을 같은 트랜잭션으로 저장한다. `ssa_backfills`의 미성공 provider는 JSON `null`로 두고 기존 보정 값은 유지한다. `shadow_results.error_details`는 원래 운영 결과이므로 백필 실패로 덮어쓰지 않는다.

대시보드 결과·필터는 `shadow_results`만 읽는다. 별도 SSA 시도 이력과 백필 출처는 화면에 포함하지 않는다. OCR 요청 오류와 메시지는 OCR 영역에 표시하며 SSA 값이 있으면 원래 OCR 오류와 관계없이 REAL/FAKE·신뢰도를 표시한다. 값이 없으면 판정 불가다.

SSA 판정 불일치 필터는 REAL/FAKE 차이뿐 아니라 한쪽만 판정 불가인 경우도 포함한다. 양쪽이 같은 판정이거나 둘 다 판정 불가면 제외한다. 백필 이력은 CLI 보고서와 별도 테이블에서 확인한다.

실패한 한 행만 다시 처리하고, 저장된 진단을 조회하려면:

```bash
docker compose exec shadow-dashboard python -m shadow_app.backfill_ssa --id 19 --force --apply
docker compose exec shadow-dashboard python -m shadow_app.backfill_ssa --report-id 19
```

`--report-id`는 외부 요청이나 DB 변경 없이 모든 실행의 해당 행 이력을 출력한다. 이전 버전이 기록하지 않은 HTTP 응답은 복구할 수 없으며, 업데이트 후 재요청한 시점부터 남는다. 일반 실행에서 한쪽이라도 실패하면 `incomplete quram=failed shadow=succeeded`처럼 출력하고 종료 코드 1을 반환한다. HTTP 400·401·403 등은 같은 실행 안에서 재시도하지 않는다. 네트워크 오류·408·429·5xx만 설정된 횟수만큼 재시도한다. HTTP 2xx라도 `success=false`, 새 형식의 실패 코드 또는 SSA 두 값 누락이면 성공으로 저장하지 않는다.

기본 User-Agent는 `shadow-ssa-backfill/1.0`이며 `*_HEADERS_JSON`으로 재정의할 수 있다. 새 코드는 서버에 전달한 뒤 `docker compose up -d --build --force-recreate shadow-dashboard`로 반영해야 한다. 자동 백필은 `SSA_BACKFILL_ENABLED=true`이고 종료일이 유효할 때만 실행된다.

## 10/01 이후 DB 행 누락 이미지 1회성 복구

`shadow_app.backfill_missing_results`는 `data/images`와 `LEGACY_IMAGE_DIR`의 모든 ZIP·`.enc` 파일을 재귀 검색한다. `shadow/{customerId}_{transactionId}_{attemptId}.bin` 이미지에서 요청 식별자를 복원하고, 동일 고객사/transaction/attempt의 원본 결과 행이 없는 요청을 처리한다. 현재 고객사 Shadow ON/OFF는 제한하지 않는다. 이미지 키에 신분증 종류가 없으므로 적용에는 `--document passport_overseas`가 필수다. 실제로 해외 여권만 포함된 고객사/기간 범위를 확인한 뒤 사용한다. crop/face 이미지는 별도 OCR 요청으로 중복 처리하지 않는다.

시작 범위는 **2026-10-01 18:01:00 KST 초과**, 종료 범위(`--until`)는 미포함이다. 요청 원본 시각은 이미지로 복원할 수 없으므로 백업 `*_file_results.csv`·과거 manifest의 `last_modified`(S3 객체 수정 시각)를 `created_at`으로 사용한다. CSV에 시각이 없는 이미지와 식별자를 복원할 수 없는 이미지는 `unresolved_keys`로 출력하고 제외한다. ZIP 날짜나 파일 수정 시각을 요청 시각으로 추정하지 않는다. 미해결 이미지가 있으면 종료 코드 1을 반환하므로 전체 복구 전에 목록을 확인한다.

```bash
# 서버에 새 코드 반영
docker compose up -d --build shadow-dashboard
# 대상 목록만 확인: API 호출 및 DB 쓰기 없음
docker compose exec shadow-dashboard python -m shadow_app.backfill_missing_results
# 해외 여권으로 확인한 고객사/기간으로 좁힌 뒤 OCR+SSA 호출 및 로컬 저장
docker compose exec shadow-dashboard python -m shadow_app.backfill_missing_results \
  --customer-id 123 --until "2026-10-02 00:00:00" --document passport_overseas --apply
docker compose restart shadow-dashboard
```

`--image-dir /data/images --image-dir /legacy-images`로 경로를 명시할 수 있다. `--since`, `--until`, 반복 가능한 `--customer-id`, `--limit`, `--local-db`, `--delay`도 지원한다. eKYC는 기존 `QURAM_SSA_*` 인증/URL, Shadow는 `SHADOW_SSA_*`를 사용하고 두 요청 모두 `ssa_mode=true`로 OCR+SSA를 호출한다. 이 스크립트는 HTTP 자동 재시도를 끄고 provider별 한 번만 호출한다. 성공 응답 전체를 각각 `ekyc_result`/`shadow_result`에 저장하며 한쪽 실패여도 다른 쪽을 처리한다. 평문 이미지는 메모리에서만 복호화한다. 운영 MySQL에는 접속하지 않는다.

복구 행 ID는 `image-backfill:<S3 키 SHA256>`이며 원본 DB ID가 아니다. 저장된 OCR_SSA는 복구 호출의 작업이며 원래 작업을 나타내지 않는다. 대시보드에서는 이미지 복구 출처를 표시하고 원본 지표에서 제외한다. `image_result_backfill_calls`에 호출 전 `started`, 완료 후 `succeeded`/`failed`를 저장한다. 재실행 시 기존 호출은 모두 건너뛰고 아직 호출하지 않은 provider만 처리한다. 중단 후 `started`가 남으면 실제 전송 여부를 확정할 수 없으므로 자동 재호출하지 않는다. 실패·중단 이력 또는 미해결 이미지가 있으면 종료 코드 1이다. 이미지 읽기·복호화 실패는 호출 이력을 만들지 않아 이미지 보정 후 재실행할 수 있다. 향후 원본 DB에 같은 요청이 뒤늦게 생기면 원본 ID와 복구 ID가 다르므로 별도 중복 정리가 필요하다.

## 합성 데이터 로컬 미리보기

```bash
.venv/bin/python -m shadow_app.dashboard.preview --port 8766
```

`http://127.0.0.1:8766`에서 여섯 신분증과 구분 불가 신분증의 빈칸 표시, OCR/SSA/동시 선택, 공급자 표시·오류·종류 미상·백필 사례를 확인한다. `.env`, 운영 DB, S3, 외부 OCR API를 사용하지 않는다. 상세한 집계 기준은 [대시보드 README](shadow_app/dashboard/README.md)를 따른다.


### 특정 행 Shadow OCR 재요청

`shadow_app.backfill_shadow_ocr`는 명시한 SQLite 행의 연결 이미지로 Shadow를 재요청한다. 기본 실행은 대상 확인만 한다. `--apply`는 먼저 SQLite 백업 파일을 만들고, 성공 응답에 여권 OCR 필드가 있을 때만 기존 `shadow_result`의 빈 OCR 필드를 채운다. SSA·이름·eKYC 결과는 유지하며 복구된 행의 `SHADOW_PROVIDER` 오류만 제거하고 응답시간을 갱신한다. 요청 중 결과나 요청 식별자가 바뀌면 저장하지 않는다. 별도 테이블은 생성하지 않는다.

```bash
docker compose exec shadow-dashboard python -m shadow_app.backfill_shadow_ocr --row-id 2037
# 검토 후 실제 적용
docker compose exec shadow-dashboard python -m shadow_app.backfill_shadow_ocr --row-id 2037 --apply
```
