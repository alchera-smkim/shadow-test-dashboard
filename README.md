# Shadow Test 통합 대시보드

하나의 Docker 이미지가 운영 DB 결과 동기화, Shadow S3 이미지 백업, 로컬 데이터 저장, 비교 대시보드를 함께 실행한다.

```text
운영 MySQL ──(SSH bastion, SELECT only)──▶ /data/shadow.db
                                                │
S3 전체 prefix ──(암호화 상태로 백업)────▶ ./data/images
기존 백업 ./download ──(읽기 전용)───────────────────┘
                                                │
                                  Shadow dashboard :8765
```

운영 DB 또는 S3 연결이 일시적으로 실패해도 마지막으로 저장된 SQLite 결과와 이미지는 계속 조회할 수 있다. `/data`를 테스트 서버 디렉터리에 bind mount하므로 컨테이너를 다시 만들어도 데이터가 유지된다.

## 실행 계획과 주기

| 작업 | 기본 실행 시점 | 저장 위치 | 실패 시 동작 |
|---|---|---|---|
| S3 이미지 백업 + 운영 DB 동기화 | 매일 03:00 KST | `/data/shadow.db`, 서버 `./data/images` | 기존 데이터로 계속 서비스하고 다음 실행 때 재시도 |
| 대시보드 | 컨테이너 실행 중 상시 | 메모리에서 HTML 생성 | 최근 정상 데이터 표시 |

매일 S3 이미지 백업이 끝나면 운영 DB 결과와 고객사 설정을 같은 작업에서 동기화하고, 로컬 이미지와 결과를 다시 연결해 대시보드를 갱신한다. 별도의 1시간 DB 동기화 작업은 없다. DB 결과는 원본 `id`를 키로 upsert한다. 마지막 성공 `created_at`보다 기본 30분 앞에서 다시 읽으므로 겹친 범위는 중복되지 않고 늦게 반영된 행도 보정한다. 고객사명은 동기화할 때 `customers` 테이블을 조인하며 `ocr_ssa_shadow_configs`도 읽어 고객사별 현재 ON/OFF 설정을 표시한다. 설정 행이 없는 고객사는 OFF로 표시된다.

OCR provider 구분은 JSON 내부 키의 camelCase/snake_case 형태를 추정하지 않고 운영 DB의 `ekyc_result`, `shadow_result` 컬럼을 그대로 따른다. 각 응답의 `data`에서는 두 표기법을 모두 지원한다. 필드 일치율의 양쪽 값 존재 건수는 `null`, 누락, 빈 문자열, 공백 문자열을 제외하고 두 결과에 실제 값이 모두 있는 행만 집계한다. 양쪽 provider에 OCR 데이터가 존재하는 요청에서 특정 필드만 한쪽에 있으면 해당 필드를 불일치로 표시한다. 한 provider의 비교 대상 OCR 필드가 모두 비어 있거나 양쪽 모두 해당 필드가 비어 있으면 비교 불가로 처리하고 OCR 필드 불일치에서는 제외한다.

S3 백업은 `PREFIXES`가 비어 있으면 전체 객체를 대상으로 하며 암호화된 객체를 그대로 보관한다. DB 동기화와 이미지 백업 후 앱은 `data/images`와 기존 `download`를 검색한다. Shadow 객체 파일명 속 `transaction_id`, `attempt_id`가 결과 행과 모두 일치할 때 실제 파일 또는 ZIP 멤버 위치를 SQLite의 `local_image_path`에 저장한다. Shadow 이미지가 없으면 transaction에 결과가 한 건뿐이고 같은 transaction의 `id_crop` 객체도 한 개뿐인 경우에만 crop 이미지를 대체 연결한다. attempt를 특정할 수 없는 다중 요청 transaction에는 crop을 연결하지 않는다. 이미지 위치가 있는 결과만 대시보드 집계와 목록에 포함된다. 상세 화면의 이미지 보기와 다운로드 요청에서만 메모리로 복호화하고 평문 파일은 서버 디스크에 쓰지 않는다.

## 테스트 서버 배포

### 1. 설정 파일 준비

```bash
cp .env.example .env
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

`/api/status`의 결과 수와 최신 결과 시각은 로컬 이미지가 연결되어 실제 대시보드에 표시되는 결과를 기준으로 한다. DB 동기화와 S3 백업의 최근 상태도 함께 나온다. 대시보드 화면에는 표시 대상 결과 수와 최신 결과 시각만 간단히 표시한다. 브라우저에서는 `http://테스트서버:8765/`로 접속한다. 앱 자체 로그인은 없으므로 사내망에서만 포트를 허용한다.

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
| `SOURCE_CONFIG_TABLE` | `ocr_ssa_shadow_configs` | 고객사별 Shadow ON/OFF 설정 테이블 |
| `S3_BACKUP_SCHEDULE` | `03:00` | 매일 이미지 백업·DB 동기화 통합 작업 시각 |
| `S3_BACKUP_AT_START` | `false` | 시작 직후 통합 작업도 실행할지 여부 |
| `CUSTOMER_IDS` | 빈 값 | S3 백업 고객사 제한, 쉼표 구분 |
| `DASHBOARD_PORT` | `8765` | 테스트 서버 공개 포트 |

전체 예시는 [.env.example](.env.example)에 있다.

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

새 백업은 서버의 `./data/images`에 저장한다. 기존 `./download`는 컨테이너의 `/legacy-images`에 읽기 전용으로 연결하고, 대시보드는 두 경로를 함께 재귀 검색한다. 과거 버전이 만든 `{customerId}/unknown/...` 경로와 하위 폴더로 옮긴 ZIP, ZIP 내부에 상위 폴더가 한 단계 더 붙은 백업도 함께 찾는다. 이미지 색인은 앱 시작 시 한 번 만들고, 이후에는 매일 03:00 통합 작업 또는 `--refresh-once` 수동 통합 작업에서 이미지 백업·DB 동기화와 함께 갱신한다. 대시보드 조회와 이미지 열기 요청은 백업 폴더를 다시 검색하지 않는다.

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
python3 shadow_app/images/backup.py --out ./data/images
python3 shadow_app/images/backup.py --dry-run --limit 3
```
