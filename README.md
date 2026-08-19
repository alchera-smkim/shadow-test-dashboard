# EKYC S3 저장된 셀피 이미지 백업

S3(`useb-kyc-files-prd`)의 eKYC 얼굴 이미지를 lifecycle 삭제 전에 내려받아 **암호화된 원본
그대로** 저장한다. 국가과제 딥페이크 검증 데이터셋 확보용. 앱 소스/배포와 무관한 **독립 도구**이고
DB는 안 쓴다(S3만). 복호화가 필요할 때는 별도 도구 `decrypt.py`를 쓴다(아래 "복호화" 섹션 참고).

> ⚠️ **개인정보**: 로컬에는 암호화 원본(`.enc`)만 쌓이며, 복호화 키(`DB_HEX_SECRET_KEY`)는 배치와
> 분리해서 관리한다. 복호화 시에만 일시적으로 평문 얼굴 생체정보가 생성된다 — 디스크에 남기지 말 것.
> id_card=신분증 원본은 목적 초과·주민번호 포함이라 수집 대상에서 제외.

## 구성

```
[로컬 PC]  C:\S3_download\tool
  docker compose up -d
        │
        ▼
  컨테이너(ekyc_s3_download) — APScheduler 로 매일 03:00 KST 실행
        │  backup_images.py  ──(AWS 키)──>  S3 (useb-kyc-files-prd)
        ▼
  C:\S3_download\download\{날짜}.zip   ← 암호화 원본(.enc)을 날짜별 zip(무압축)으로 보관
```

스케줄은 **컨테이너 안**에 있다(`--schedule 03:00` → APScheduler). OS 작업 스케줄러나
cron 을 쓰지 않으므로, 다른 환경으로 옮겨도 `.env` 와 volume 경로만 맞추면 그대로 돈다.

**zip 이지만 압축은 안 한다(STORE)** — JPEG는 이미 압축본이라 이득이 없고, 묶기만 하면 빠르다.
크기는 원본과 같고 탐색기에서 더블클릭하면 폴더처럼 열린다.

### 폴더 구조

```
C:\S3_download\
├── tool\                     ← 도구 (이 폴더만 다른 환경으로 복사하면 됨)
│   ├── backup_images.py      본체. 1회 실행 배치 + --schedule 상주 모드
│   ├── Dockerfile            python:3.12-slim + requirements
│   ├── docker-compose.yml    실행 방식(스케줄·마운트·TZ) 정의
│   ├── requirements.txt      boto3, pycryptodome, APScheduler
│   ├── .dockerignore         빌드 컨텍스트에서 venv/.env 제외
│   ├── .env                  ★ 실제 키/설정 (커밋·공유 금지)
│   └── README.md             이 문서
└── download\                 ← 데이터 (영구 보관, 컨테이너에 /out 으로 마운트)
    ├── {날짜}.zip            그날 새로 받은 암호화 원본 (무압축 zip, 안에 {고객사}/{prefix}/파일명.enc)
    ├── {날짜}_manifest_*.csv 실행별 감사로그
    └── .downloaded_keys.txt  중복방지 인덱스 (지우면 전량 재다운로드)
```

`backup_images.py` 는 **자기 옆의 `.env`** 를 읽으므로 둘은 항상 같은 폴더에 둔다.

## .env 설정값

```
AWS_BUCKET_NAME=useb-kyc-files-prd
AWS_REGION=ap-northeast-2
AWS_ACCESS_KEY=...            # 프로덕션 버킷 접근 키
AWS_SECRET_KEY=...
PREFIXES=id_crop,selfie,liveness           # 얼굴류만 (id_card=신분증 원본은 수집 안 함)
RETENTION_DAYS=0                           # 보관기간(일). 0=파기 안 함. 아래 "보관기간 파기" 참고
#CUSTOMER_IDS=331,332,206,266,109,272,255  # 저장 대상 고객사 화이트리스트. 없으면 코드 기본값(5개사) 사용
```

**`OUT_DIR` 은 `.env` 에 두지 않는다.** 저장 경로는 `docker-compose.yml` 한 군데서만 정한다
(`environment: OUT_DIR: /out` + `volumes: ../download:/out`). 두 군데 있으면 어느 게 진짜인지
헷갈린다. 어디에도 없으면 스크립트가 바로 죽는다 — 조용히 엉뚱한 폴더에 쌓이는 것보다 낫다.

- **`DB_HEX_SECRET_KEY`**: 배치(`backup_images.py`)에는 더 이상 필요 없다(암호화 원본만 저장하므로
  복호화 키가 배치 환경에 있을 이유가 없음). 복호화가 필요할 때만 `decrypt.py --hex-secret-key ...`
  로 별도 사용한다(아래 "복호화" 섹션 참고). 서버 `.env` 의 값은 부트스트랩 AES256으로 재암호화돼
  있어 그대로 못 쓴다 → **런타임 평문**을 넣어야 함(Secrets Manager 또는 `SECRET_KEY` 로 복호화해 취득).
- **`.env` 에는 비밀만** 둔다. `TZ` 와 스케줄 시각은 `docker-compose.yml` 에 있다.
  이렇게 나눠야 compose/Dockerfile 만 다른 환경으로 복사하고 `.env` 는 그 환경 것으로 새로 쓸 수 있다.

## 세팅 (1회)

Docker Desktop 이 설치돼 있어야 한다.

```powershell
cd C:\S3_download\tool
# .env 편집 (위 설정값)
docker compose build
```

빌드 시 `401 Unauthorized` 가 나면 만료된 Docker Hub 자격증명 때문이다. `docker logout` 후 재시도.
(공개 이미지라 로그인은 필요 없다.)

### ★ S3 접근 테스트 (제일 먼저)

로컬 PC가 프로덕션 버킷에 닿는지 확인 — **이게 안 되면 이 구성 자체가 불가**:

```powershell
docker compose run --rm backup --prefixes selfie --limit 3 --dry-run
```

- **요약에 숫자 뜨면** → 접근 OK. 마운트·`.env` 주입까지 한 번에 검증된 것.
- **AccessDenied / 타임아웃** → 버킷이 서버 IP/VPC 로 제한된 것 → 서버 경유 구성으로 가야 함.

## 실행

```powershell
docker compose up -d          # 상주 시작 (매일 03:00 KST)
docker compose logs -f        # 로그 확인
docker compose down           # 중지
```

`docker compose up -d` 직후 로그에 `[schedule] 매일 03:00 (KST) 실행 대기` 가 찍히면 정상이다.

이름이 둘이라 헷갈리기 쉽다 — `docker compose` 명령에는 **서비스명 `backup`** 을 쓰고
(`docker compose run --rm backup ...`), `docker` 명령에는 **컨테이너명 `ekyc_s3_download`** 를 쓴다
(`docker logs -f ekyc_s3_download`). 둘 다 `docker-compose.yml` 에 정의돼 있다.

### 수동 1회 실행

`docker compose run` 에 인자를 주면 compose 의 `command`(`--schedule 03:00`)가 대체되어
스케줄 없이 한 번만 돌고 끝난다.

```powershell
docker compose run --rm backup                      # .env 의 PREFIXES 전량, 1회
docker compose run --rm backup --prefixes selfie    # 특정 prefix 만
docker compose run --rm backup --limit 5            # 소량 테스트
docker compose run --rm backup --dry-run            # 대상만 나열
```

### 스케줄 시각 변경

`docker-compose.yml` 의 `command` 를 고치고 `docker compose up -d` 로 재생성.

```yaml
command: ["--schedule", "03:00"]
```

S3 삭제 경계가 매일 **09:00 KST**(=00:00 UTC)라 **그 전에** 돌기만 하면 된다. 03:00 이면 6시간 여유.

## 전제: PC 가 03:00 에 깨어 있어야 함

S3 는 이미지를 24~48h 안에 지운다. **PC 가 자거나 꺼져 있던 날은 그날 이미지 영구 손실**이다.
그래서 절전을 끈다(관리자 PowerShell):

```powershell
powercfg /change standby-timeout-ac 0     # 절전 안 함 (AC)
powercfg /change standby-timeout-dc 0     # 절전 안 함 (배터리)
powercfg /change hibernate-timeout-ac 0   # 최대 절전 안 함
powercfg /change hibernate-timeout-dc 0
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0   # 덮개 닫아도 안 잠
powercfg /setdcvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
powercfg /setactive SCHEME_CURRENT        # ← 위 두 줄을 적용시킴. 빠뜨리면 안 먹음
```

확인: `powercfg /query SCHEME_CURRENT SUB_SLEEP` → `STANDBYIDLE` 의 AC/DC 가 `0x00000000` 이면 OK.

**화면 잠금은 그대로 둬도 된다.** 잠금 = 로그인된 상태에서 화면만 가린 것이라 컨테이너는 계속 돈다.
이 PC 엔 AWS 프로덕션 키와 생체정보 평문이 있으므로 잠금 암호는 반드시 유지할 것.

| PC 상태 | 컨테이너 |
|---|---|
| 켜짐 + 잠금 (암호 있음) | ✅ 정상 |
| 절전 | ❌ → 위 설정으로 절전 자체를 없앰 |
| **재부팅 후 로그인 화면** | ❌ **안 돎** (아래 참고) |

### 재부팅된 날만 수동으로

**Docker Desktop 은 로그온한 사용자 세션에서만 돈다.** 밤중에 Windows Update 등으로 재부팅되면
로그인 전까지 컨테이너가 안 뜬다. Docker Desktop 설정에서 "Start Docker Desktop when you log in"
을 켜두면 로그인 시 `restart: unless-stopped` 로 알아서 복구되지만, **그날 03:00 은 이미 지난 뒤**다.

→ **`download\` 에 오늘 날짜 zip 이 있는지 보고, 없으면 수동 1회 실행.**
09:00 KST 전이면 그날 것도 건진다. Windows 업데이트는 대개 매월 둘째 화요일(한국은 수요일 새벽) 즈음.

> Windows 자동 로그온을 걸면 이 갭이 사라지지만, **걸지 말 것.** 이 노트북엔 AWS 프로덕션 키·
> 복호화 키·생체정보 평문이 있어서, 자동 로그온은 물리적으로 노트북을 얻은 사람에게 그 전부를
> 암호 없이 내주는 것과 같다. 월 1회 수동 실행이 훨씬 싸다.

## 동작

- **저장: `download/{YYYY-MM-DD}.zip`** — 그날 **새로 받은 것만**, zip 1개로 묶어 저장.
  zip 안 구조는 `{고객사}/{prefix}/{S3키}.enc` (암호화 원본, 복호화 전엔 열 수 없음).
  고객사 번호는 S3 키(`{prefix}/{customerId}_{userId}_{nano}`)에서 뽑는다 — DB 스키마
  `kyc{id}` 의 id 와 같은 값이며, manifest 의 `customer_id` 열과 일치한다.
  `_` 구분자가 없는 구데이터(SHA-256 형태)는 `unknown/` 으로 모인다.
  - **고객사 화이트리스트**: 아래 "고객사 = 저장 대상 필터" 참고 — 목록에 없는 고객사(및 `unknown`)는
    `skipped_customer` 로 스킵되고 저장되지 않는다.
  - 같은 날 다시 실행하면 그날 zip 에 **새 것만 추가**(append).
  - 낱개 파일로 받고 싶으면 `--no-archive` → `download/{날짜}/{고객사}/{prefix}/...`
- `download/{날짜}_manifest_{시각}.csv` — 실행별 감사로그(zip 밖이라 열지 않고 확인 가능).
- `download/.downloaded_keys.txt` — 다운로드 인덱스. 이미 받은 S3 키는 스킵(중복 방지).
  **지우면 전량 재다운로드** (디스크 주의).
- 중단해도 안전: 재실행하면 인덱스 기준으로 **이어받음**.

### 스케줄 동작 (APScheduler)

`--schedule HH:MM` 을 주면 `BlockingScheduler` + `CronTrigger` 로 매일 그 시각에 실행한다.
시각 기준은 프로세스의 로컬 타임존 = compose 의 `TZ: Asia/Seoul`. (**`TZ` 가 빠지면 UTC 로 해석되어
`03:00` 이 03:00 UTC = 12:00 KST 가 된다. S3 삭제 경계 09:00 KST 를 3시간 넘긴 시점이라
그날 이미지를 못 받는다.** Dockerfile 이 `tzdata` 를 까는 이유도 이것.)

| 설정 | 값 | 이유 |
|---|---|---|
| `max_instances` | 1 | 앞 실행이 안 끝났으면 겹쳐 안 돌림 |
| `coalesce` | True | 밀린 실행이 여러 건이어도 한 번만 |
| `misfire_grace_time` | 3600 | 1시간까지는 늦게라도 실행 (09:00 경계 이전) |

APScheduler 는 상주 모드에서만 지연 import 되므로, **1회 실행은 APScheduler 없이도 돈다.**

## prefix = 다운로드 대상 필터

S3 엔 폴더가 없고 키 이름이 `id_card/xxx.jpg`, `selfie/xxx.jpg` 식이다.
`--prefixes id_card` = "`id_card/` 로 시작하는 객체만 목록 뽑아 받아라".

| prefix | 내용 | 수집 |
|---|---|---|
| `id_card` | 신분증 전면·원본·후면 (주민번호 포함) | ❌ **제외** — 목적 초과·용량 큼 |
| `id_crop` | 신분증에서 잘라낸 얼굴 | ✅ |
| `selfie` | 실시간 셀피 | ✅ |
| `liveness` | liveness 4프레임 zip | ✅ |

## 고객사 = 저장 대상 필터

2026-08-18 확정: 아래 5개 고객사(`customer_id`) 이미지만 저장한다. 목록에 없는 고객사(및
customerId 를 못 뽑은 `unknown`)는 `skipped_customer` 로 스킵 — S3 에서 내려받지 않고
manifest 에만 기록한다. 매핑은 `prod.default_db.customers` 테이블 조회로 확인한 값이다.

| 고객사 | customer_id | DB `customers.name` |
|---|---|---|
| 네이버 | 331, 332 | 네이버_인증(국내IP), 네이버_인증(해외IP) |
| 당근마켓 | 206, 266 | 당근마켓, 당근마켓_운영 |
| 코스콤 | 109 | 코스콤_인증사업부 |
| GME | 272 | GME |
| koreapaymentservice | 255 | KoreaPaymentService |

기본값은 코드(`backup_images.py` 의 `ALLOWED_CUSTOMER_IDS`)에 있다. 바꿔야 하면 코드를 고치거나,
`.env` 에 `CUSTOMER_IDS=331,332,206,266,109,272,255` 처럼 쉼표구분 목록을 주거나(둘 다 없으면
코드 기본값을 씀), `--customer-ids` CLI 옵션으로 1회성으로 덮어쓸 수 있다.

## 옵션 (CLI 가 .env 보다 우선)

| 옵션 | 설명 |
|------|------|
| `--schedule HH:MM` | 매일 그 시각에 실행하며 상주. 미지정 시 1회 실행 후 종료 |
| `--retention-days N` | 실행 후 N일 초과분 파기. **0=파기 안 함(기본)** |
| `--prefixes` | 대상 prefix |
| `--customer-ids` | 저장 대상 customer_id 화이트리스트(쉼표구분) |
| `--limit N` | 처리 개수 제한(테스트용) |
| `--run-tag` | 저장 이름(기본 오늘 날짜) |
| `--since / --until` | S3 LastModified 기간 필터 |
| `--no-archive` | zip 으로 안 묶고 낱개 파일로 저장 |
| `--dry-run` | 대상만 나열 |
| `--env-file` | 로드할 env 파일 경로 (기본: 스크립트 옆 `.env`) |

## 복호화 (decrypt.py 사용법)

배치는 복호화하지 않고 암호화 원본만 저장한다. **복호화는 필요한 개발자가 그때그때 별도로
`decrypt.py`를 실행**해서 한다 — 로컬에 평문을 상시 보관하지 않기 위함이다.

암호화 방식: S3 객체 = `IV(16바이트) || AES-CBC(PKCS5) 암호문`, 키 = plaintext `DB_HEX_SECRET_KEY`
의 UTF-8 바이트(ImgCrypto와 동일 규격).

```python
from Crypto.Cipher import AES; from Crypto.Util.Padding import unpad
def dec(blob, key): return unpad(AES.new(key.encode(), AES.MODE_CBC, blob[:16]).decrypt(blob[16:]), 16)
```

### CLI로 zip/폴더 전체 복호화

```powershell
# zip 전체 복호화
venv\Scripts\python decrypt.py C:\S3_download\download\2026-08-06.zip --out C:\S3_download\decrypted --hex-secret-key <평문키>

# 또는 .env 의 DB_HEX_SECRET_KEY 사용
venv\Scripts\python decrypt.py C:\S3_download\download\2026-08-06.zip --out C:\S3_download\decrypted
```

의존성은 `pycryptodome`만 필요(`pip install pycryptodome`). `--no-archive`로 받은 `{날짜}/` 폴더를
줘도 동일하게 동작한다. `--out` 아래에는 zip/폴더 안의 구조가 그대로 재현된다
(`{고객사}/{prefix}/파일명`). 고객사 폴더 도입 이전에 받은 옛 zip(`{prefix}/파일명.enc`)도
그대로 복호화된다.

검증: `--out` 폴더의 파일을 이미지 뷰어로 열어본다. 안 열리면 **평문 키가 아닌 것**.

### 다른 파이썬 코드에서 모듈로 사용 (예: 딥페이크 검증 파이프라인)

복호화 결과를 디스크에 다시 쓰지 않고 그 자리에서 소비하려면 `decrypt.py`를 모듈로 import 한다.
`iter_decrypted()`(zip/폴더 전체 순회)와 `decrypt_one()`(특정 1건만 조회)을 제공한다.

```python
from decrypt import iter_decrypted, decrypt_one

# 벌크 — zip 전체를 훑어야 할 때
for name, data in iter_decrypted(zip_path, hex_key):
    img = Image.open(io.BytesIO(data))   # 원하는 라이브러리로 직접 디코딩
    run_deepfake_check(img)

# 단건 — 특정 1건만 필요할 때 (zip 전체를 순회하지 않음)
data = decrypt_one(zip_path, "255/selfie/255_1_10883022262224095.enc", hex_key)
```

## 다른 환경으로 옮기기

`tool/` 폴더를 복사하고 두 가지만 맞추면 된다.

1. `.env` 를 그 환경 것으로 새로 작성 (키는 복사하지 말 것)
2. `docker-compose.yml` 의 volume 경로를 그 환경의 저장 위치로 수정

리눅스 서버라면 절전·로그온 세션 개념이 없으므로 위의 "전제"와 "재부팅된 날" 항목이 전부 무의미해진다.
`docker compose up -d` 하나로 끝.

## 보관기간 파기 (개인정보 최소보관)

`--retention-days N` (또는 `.env` 의 `RETENTION_DAYS`) 을 주면 **매 실행 끝에** `OUT_DIR` 에서
N일 초과된 산출물을 지운다. **기본값 0 = 파기 안 함** — 데이터를 지우는 기능이라 opt-in 이다.

```yaml
# docker-compose.yml — 30일 보관
command: ["--schedule", "03:00", "--retention-days", "30"]
```

- **기준은 파일 mtime 이 아니라 이름의 날짜**(`{YYYY-MM-DD}.zip`). zip 은 같은 날 재실행 시
  append 되어 mtime 이 갱신되므로 수집일과 어긋난다.
- 대상: `{날짜}.zip`, `{날짜}_manifest_*.csv`, `{날짜}/`(--no-archive 산출물).
- **안 지우는 것**: `.downloaded_keys.txt`(지우면 전량 재다운로드), 커스텀 `--run-tag` 산출물
  (보관기간을 판단할 근거가 없음).
- `--dry-run` 과 함께 주면 삭제 대상만 나열하고 실제로 안 지운다. **먼저 이걸로 확인할 것.**
- 다운로드가 실패한 실행에서도 파기는 돈다 — 보관기간은 수집 성공 여부와 무관한 요건이다.

```powershell
docker compose run --rm backup --retention-days 30 --dry-run   # 뭐가 지워질지만 확인
```

## 알려진 갭

- **복호화는 배치에 포함되어 있지 않다.** 필요한 개발자가 그때그때 `decrypt.py`를 개별적으로
  실행한다(위 "복호화" 섹션 참고). 배치 환경에는 `DB_HEX_SECRET_KEY`를 두지 않는다.
- **디스크 여유 안전장치가 없다.** 예전 `run_backup.sh` 의 `MIN_FREE_GB`(여유 부족 시 백업 건너뜀)
  에 해당. 현재 없음.
- **Windows 콘솔에서 직접 실행하면 출력이 깨질 수 있다.** 로그에 한글·`—` 가 있어 cp949 콘솔에서
  `UnicodeEncodeError` 가 난다. Docker(UTF-8)에선 무관. venv 로 직접 돌릴 땐
  `PYTHONIOENCODING=utf-8` 을 주면 된다.

## 흔한 함정

- **`TZ` 누락** → 스케줄이 UTC 로 해석됨. `03:00` 이 12:00 KST 가 되어 삭제 경계 09:00 KST 를 넘김 → 그날 이미지 손실.
- **Docker Hub 401** → 만료된 자격증명. `docker logout` 후 재시도(로그인 불필요).
- **인덱스 삭제** → `download/.downloaded_keys.txt` 지우면 전량 재다운로드.
- **PowerShell `>`** → 바이너리 리다이렉트 시 파일 깨짐. Git Bash/cmd 사용.
