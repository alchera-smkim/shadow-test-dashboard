# EKYC S3 저장된 셀피 이미지 백업

S3(`useb-kyc-files-prd`)의 eKYC 얼굴 이미지를 lifecycle 삭제 전에 내려받아 암호화된 원본 그대로 저장하는 도구다.
복호화가 필요할 때는 별도 도구 `scripts/decrypt/decrypt.py`를 쓴다(["복호화 도구" 섹션](#복호화-도구-decryptpy) 참고).

## 목차

- [설치 전에: 두 가지 실행 방식 중 선택](#설치-전에-두-가지-실행-방식-중-선택)
- [설치 방법 A — Docker 사용](#설치-방법-a--docker-사용)
- [설치 방법 B — Docker 없이 Windows 작업 스케줄러 사용](#설치-방법-b--docker-없이-windows-작업-스케줄러-사용)
- [필수 설정: PC가 예약 시각에 켜져 있어야 함](#필수-설정-pc가-예약-시각에-켜져-있어야-함)
- [동작 방식](#동작-방식)
- [옵션 레퍼런스](#옵션-레퍼런스)
- [복호화 도구 (decrypt.py)](#복호화-도구-decryptpy)
- [다른 환경으로 옮기기](#다른-환경으로-옮기기)
- [문제 해결](#문제-해결)
- [제한 사항](#제한-사항)

## 설치 전에: 두 가지 실행 방식 중 선택

| | 설치 방법 A: Docker | 설치 방법 B: Windows 작업 스케줄러 |
|---|---|---|
| 조건 | Docker Desktop 설치 가능 | Docker 설치 불가 |
| 실행 방식 | 컨테이너가 상주하며 내부 스케줄러(APScheduler)로 매일 실행 | 스크립트는 그때그때 1회만 실행되고 종료, 스케줄 자체는 Windows가 담당 |
| 로그인 세션 필요 여부 | 필요 (Docker Desktop 특성) | 불필요 (`SYSTEM` 계정으로 등록) |

둘 중 하나만 골라서 아래 해당 섹션을 따라간다. 두 방법은 서로 대체 관계이며 한 PC에 둘 다 설치할
필요는 없다.

---

## 설치 방법 A — Docker 사용

### A-1. 사전 준비물

- Docker Desktop
- S3 접근용 AWS 자격증명(`AWS_ACCESS_KEY` / `AWS_SECRET_KEY`) — 프로덕션 버킷 접근 키

### A-2. 폴더 구성

프로젝트 루트를 작업 디렉터리로 사용한다. 예시는 Windows `C:\S3_download`,
Linux `~/s3-backup`에 저장소를 배치한 경우다. `scripts/backup/`만 복사하지 말고 루트 설정 파일도 함께 배치한다.

```text
S3_image_download/            # 프로젝트 루트
├── scripts/
│   ├── backup/
│   │   ├── backup_images.py  # S3 다운로드 / 예약 실행
│   │   ├── repair_zip.py     # ZIP 목차 복구
│   │   └── reconcile.py      # 다운로드 인덱스와 ZIP 대조
│   ├── decrypt/
│   │   └── decrypt.py        # 독립 실행 가능한 복호화 도구
│   └── window_setup/
│       └── setup_task_scheduler.ps1
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── .dockerignore
├── .gitignore
├── .env                      # 로컬 설정, Git에 포함하지 않음
├── README.md
├── download/                 # 백업 결과, 컨테이너 /out에 연결
│   ├── 2026-09-10.zip         # 첫 번째 암호화 원본 백업
│   ├── 2026-09-10_2.zip       # 같은 날 두 번째 암호화 원본 백업
│   ├── .downloaded_keys.txt # 중복 다운로드 방지 인덱스
│   └── logs/
│       ├── 2026-09-10_backup.log
│       ├── 2026-09-10_file_results.csv
│       ├── 2026-09-10_2_backup.log
│       └── 2026-09-10_2_file_results.csv
└── test_data/                # 로컬 테스트 이미지 및 결과
    ├── original_images/     # 원본 테스트 이미지
    ├── encrypted_images/    # 기존 AES-CBC 테스트 이미지 (.enc)
    ├── new_encrypted_images/ # AES-GCM v1 테스트 이미지 (.enc)
    └── decrypted_images/    # 복호화 결과 이미지
```

`download/`는 Git 및 Docker 빌드에서 제외한다. `test_data/`의 테스트 샘플은 Git으로 관리하며 Docker 빌드에서는 제외한다.
`.idea/`, `venv/`, `__pycache__/` 등 개발 환경 폴더는 위 구조에서 생략했다.

### A-3. `.env` 작성

프로젝트 루트에 `.env` 파일을 새로 만들고 아래 값을 채운다.

```
AWS_BUCKET_NAME=useb-kyc-files-prd
AWS_REGION=ap-northeast-2
AWS_ACCESS_KEY=<프로덕션 버킷 접근 키>
AWS_SECRET_KEY=<시크릿 키>
PREFIXES=
# 빈 값 또는 생략: 전체 prefix 다운로드
CUSTOMER_IDS=
# 빈 값 또는 생략: 전체 고객사. 제한하려면 CUSTOMER_IDS=331,332
```

`.env`의 `OUT_DIR`은 **서버(호스트)의 실제 저장 경로**다. 미설정 또는 빈 값이면
프로젝트 내부 `./download` 폴더를 자동 생성해 사용한다. 상대경로는 프로젝트 루트 기준이다.

```dotenv
OUT_DIR=./download
# 다른 저장 위치를 사용하려면 위 값을 변경한다. 예: OUT_DIR=/data/images
```

컨테이너 내부 저장 경로는 항상 `/out`이다. `docker-compose.yml`의 다음 설정이
호스트의 `OUT_DIR` 폴더를 컨테이너의 `/out`에 연결한다.

```yaml
environment:
  OUT_DIR: /out
volumes:
  - type: bind
    source: ${OUT_DIR:-./download}
    target: /out
```

`source: ${OUT_DIR:-./download}`는 `.env`의 값을 사용하고, 미설정·빈 값이면 `./download`를 사용한다.
따라서 저장 위치를 바꿀 때는 `.env`만 수정하며, **`environment`의 `OUT_DIR: /out`은 변경할 필요가 없다.**
예를 들어 `OUT_DIR=/data/images`이면 컨테이너가 `/out`에 쓴 파일이 서버의 `/data/images`에 저장된다.

`.env` 변경 후 프로젝트 루트에서 다음 명령으로 적용한다.

```bash
docker compose up -d
```

복호화 스크립트도 사용할 경우 같은 프로젝트 루트 `.env`에 키를 추가한다.

```dotenv
DB_HEX_SECRET_KEY=여기에_받은_키값
STORAGE_GCM_V1_KEY=Base64로_인코딩된_32바이트_GCM_키
```

`scripts/decrypt/decrypt.py`가 이 값을 자동으로 읽으므로 `--hex-secret-key`를 매번 지정할 필요가 없다.
백업 스크립트는 이 키를 사용하지 않으며, 키를 설정해도 백업 시 자동 복호화하지 않는다.

### A-4. 빌드

Compose 명령은 모두 프로젝트 루트에서 실행한다. Linux에서는 `cd ~/s3-backup` 후 같은 명령을 사용한다.
이전 `../download`에 백업이 있다면 `.env`의 `OUT_DIR`로 해당 경로를 유지하거나,
백업을 중지하고 인덱스·ZIP·`logs/`를 포함한 저장 폴더 전체를 새 위치로 옮긴 뒤 시작한다.

```powershell
cd C:\S3_download
docker compose build
```

빌드 중 `401 Unauthorized`가 발생하면 만료된 Docker Hub 로그인 자격증명이 원인이다.
`docker logout` 실행 후 다시 빌드한다(공개 이미지이므로 로그인 자체는 필요 없다).

### A-5. S3 접근 테스트 (설치 완료 전 반드시 먼저 실행)

```powershell
docker compose run --rm backup --prefixes id_crop --limit 3 --dry-run
```

- 요약에 처리 건수가 출력되면 접근 확인 완료 — 마운트 경로와 `.env` 주입이 모두 정상 동작한 것이다.
- `AccessDenied` 또는 타임아웃이 발생하면, 버킷이 서버 IP/VPC 단위로 접근이 제한되어 있다는 뜻이다.
  이 경우 로컬 PC가 아니라 서버를 경유하는 구성으로 바꿔야 한다.

### A-6. 상주 실행 시작

```powershell
docker compose up -d          # 상주 시작 (기본 매일 03:00 KST)
docker compose logs -f        # 로그 확인
docker compose down           # 중지
```

`docker compose up -d` 후 필요한 보충 백업을 마치고 `[예약 실행] 매일 03:00 (KST) 실행 대기`가 출력되면 정상이다.

명령에서 서비스명과 컨테이너명이 다르므로 주의한다: `docker compose` 명령에는 서비스명 `backup`을
쓰고(`docker compose run --rm backup ...`), `docker` 명령에는 컨테이너명 `ekyc_s3_download`를
쓴다(`docker logs -f ekyc_s3_download`). 둘 다 `docker-compose.yml`에 정의되어 있다.

### A-7. (선택) 수동 1회 실행

`docker compose run`에 인자를 주면 `docker-compose.yml`의 기본 `command`(`--schedule 03:00 --catch-up`)가
대체되어, 상주하지 않고 1회만 실행 후 종료한다.

```powershell
docker compose run --rm backup --limit 0            # .env 설정대로 무제한, 1회
docker compose run --rm backup --prefixes id_crop   # 특정 prefix 만
docker compose run --rm backup --limit 5            # 소량 테스트
docker compose run --rm backup --dry-run            # 대상만 나열, 다운로드 없음
```

### A-8. (선택) 스케줄 시각 변경

`docker-compose.yml`의 `command`를 수정하고 `docker compose up -d`로 재생성한다.

```yaml
command: ["--schedule", "03:00", "--catch-up"]
```

S3 삭제 경계는 매일 09:00 KST이므로, 그 전에만 실행되면 된다. 03:00 실행 시 6시간의 여유가 있다.

설치 방법 A는 여기까지다. 이어서 [필수 설정](#필수-설정-pc가-예약-시각에-켜져-있어야-함)으로 이동한다.

---

## 설치 방법 B — Docker 없이 Windows 작업 스케줄러 사용

이 방식은 컨테이너를 상주시키지 않는다. 대신 **Windows 작업 스케줄러가 매일 지정 시각에
스크립트를 1회 실행**하고, 스크립트는 그날 할 일을 마치면 종료된다. 스케줄 반복 로직
(`--schedule` 옵션, APScheduler)은 이 방식에서는 사용하지 않는다.

### B-1. 사전 준비물

- Python 3.x
- S3 접근용 AWS 자격증명(`AWS_ACCESS_KEY` / `AWS_SECRET_KEY`)
- 관리자 권한으로 실행 가능한 PowerShell

### B-2. 폴더 구성 및 패키지 설치

```powershell
cd C:\S3_download
python -m venv venv
venv\Scripts\pip install -r requirements.txt
```

> `requirements.txt`에는 `APScheduler`도 포함되어 있지만, 이 설치 방법에서는 실제로 사용하지
> 않는다(`boto3`와 `python-dotenv`가 있으면 동작한다). 그대로 설치해도 무해하므로 별도로 제외할 필요는 없다.

### B-3. `.env` 작성

프로젝트 루트에 작성한다. 백업 스크립트는 실행 위치와 관계없이 이 파일을 기본으로 읽는다.

```
AWS_BUCKET_NAME=useb-kyc-files-prd
AWS_REGION=ap-northeast-2
AWS_ACCESS_KEY=<프로덕션 버킷 접근 키>
AWS_SECRET_KEY=<시크릿 키>
PREFIXES=
# 빈 값 또는 생략: 전체 prefix 다운로드
CUSTOMER_IDS=
# 빈 값 또는 생략: 전체 고객사. 제한하려면 CUSTOMER_IDS=331,332
```

`.env`에 `OUT_DIR=./download`를 설정할 수 있다. 생략하거나 비우면 프로젝트 내부 `download/`를 자동 생성한다.

### B-4. 작업 스케줄러 등록

`scripts/window_setup/setup_task_scheduler.ps1`을 프로젝트 루트에서 **관리자 권한 PowerShell**로 실행한다.
`-ToolDir`은 프로젝트 루트 경로이며, 생략하면 등록 스크립트에서 두 단계 위인 프로젝트 루트를 사용한다.
이미 등록한 작업은 폴더 정리 후 이 명령으로 다시 등록해야 새 경로가 적용된다.

```powershell
.\scripts\window_setup\setup_task_scheduler.ps1
```

`-OutDir`을 생략하면 실행할 때마다 `.env`의 `OUT_DIR`을 읽는다. 이 값도 없으면 프로젝트 내부
`download/`를 사용한다. 등록 시 저장 경로를 고정하려는 경우에만 `-OutDir`을 지정한다:

```powershell
.\scripts\window_setup\setup_task_scheduler.ps1 -ToolDir "C:\S3_download" -OutDir "C:\다른\경로" -Time "03:00"
```

이 스크립트가 등록하는 작업의 동작:

| 설정 | 값 | 의미 |
|---|---|---|
| 실행 명령 | `python scripts/backup/backup_images.py` (명시한 경우에만 `--out {OutDir}` 추가) | 매일 지정 시각에 1회 실행 |
| 실행 계정 | `SYSTEM` | 비밀번호 저장·입력이 필요 없고, **사용자 로그인 여부와 무관하게 실행**된다 |
| `StartWhenAvailable` | 켜짐 | 재부팅 등으로 예약 시각을 놓쳐도 컴퓨터가 켜지는 즉시 자동으로 만회 실행한다 |

### B-5. 설치 확인

```powershell
Start-ScheduledTask -TaskName "eKYC S3 Backup"                         # 지금 바로 1회 테스트 실행
Get-ScheduledTask -TaskName "eKYC S3 Backup" | Get-ScheduledTaskInfo   # 마지막 실행 결과 확인
```

`LastTaskResult`가 `0`이면 정상 종료다.

### B-6. (참고) 작업 삭제

```powershell
Unregister-ScheduledTask -TaskName "eKYC S3 Backup" -Confirm:$false
```

설치 방법 B는 여기까지다. 이어서 [필수 설정](#필수-설정-pc가-예약-시각에-켜져-있어야-함)으로 이동한다.

---

## 필수 설정: PC가 예약 시각에 켜져 있어야 함

설치 방법 A, B 공통으로 적용되는 제약이다. S3는 이미지를 24~48시간 안에 자동 삭제한다.
**PC가 잠들어 있거나 꺼져 있던 날은 그날의 이미지가 영구적으로 손실**된다. 절전 기능을
꺼서 이를 방지한다(관리자 권한 PowerShell).

```powershell
powercfg /change standby-timeout-ac 0     # 절전 안 함 (AC 전원)
powercfg /change standby-timeout-dc 0     # 절전 안 함 (배터리)
powercfg /change hibernate-timeout-ac 0   # 최대 절전 안 함
powercfg /change hibernate-timeout-dc 0
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0   # 노트북 덮개를 닫아도 잠들지 않음
powercfg /setdcvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
powercfg /setactive SCHEME_CURRENT        # 위 설정을 실제로 적용. 이 줄을 빠뜨리면 적용되지 않는다
```

**확인**: `powercfg /query SCHEME_CURRENT SUB_SLEEP` 실행 후 `STANDBYIDLE`의 AC/DC 값이
`0x00000000`이면 정상 적용된 것이다.

**화면 잠금은 켜둬도 무방하다.** 화면 잠금은 로그인된 상태에서 화면만 가리는 것이므로 백그라운드
작업에는 영향이 없다. 이 PC에는 AWS 프로덕션 키가 있으므로 잠금 암호는 반드시 설정한다.

| PC 상태 | 설치 방법 A (Docker) | 설치 방법 B (작업 스케줄러) |
|---|---|---|
| 켜짐 + 화면 잠금 | 정상 | 정상 |
| 절전 | 위 설정으로 절전 자체를 비활성화해야 함 | 위 설정으로 절전 자체를 비활성화해야 함 |
| 재부팅 후 로그인 전 상태 | **실행되지 않음** (아래 참고) | 정상 (`SYSTEM` 계정이라 로그인 불필요) |

### 재부팅된 날의 추가 조치 (설치 방법 A에만 해당)

Docker Desktop은 로그온한 사용자 세션에서만 동작한다. 밤중에 Windows Update 등으로 재부팅되면
로그인 전까지 컨테이너가 시작되지 않는다. Docker Desktop 설정에서 "Start Docker Desktop when you
log in"을 켜두면 로그인 시 `restart: unless-stopped`로 컨테이너가 복구되지만, **그날의 03:00
예약 시각은 이미 지난 뒤**다.

**조치**: 기본 `--catch-up` 설정에서는 로그인 후 컨테이너가 시작되면 놓친 예약을 한 번 보충한다.
보충 실행 로그와 `.last_success.json`을 확인한다. 다운로드할 새 객체가 없으면 ZIP이 생성되지
않아도 성공할 수 있다. S3에서 이미 삭제된 객체는 보충 실행으로 되살릴 수 없다.

> Windows 자동 로그온을 설정하면 이 문제가 근본적으로 사라지지만, **의도적으로 설정하지
> 않는다.** 이 PC에는 AWS 프로덕션 키와 생체정보 평문(복호화 시)이 있어, 자동 로그온은 PC를
> 물리적으로 취득한 사람에게 이 전부를 암호 없이 넘겨주는 것과 같다. 로그인 후 자동 보충 실행을 사용한다. (설치 방법 B는 이 트레이드오프 자체가 필요 없다.)

---

## 동작 방식

### 저장 구조

`download/{YYYY-MM-DD}.zip` — 그 실행에서 새로 받은 파일만 zip 1개로 묶어 저장한다(무압축, JPEG는
이미 압축된 포맷이라 재압축 이득이 없어 STORE 방식 사용). zip 내부 구조는 다음과 같다.

```
{customer_id}/{transaction_id}/{prefix}_{원본파일명}.enc
```

같은 검증 세션(트랜잭션)의 여러 prefix(예: `shadow`/`idcard_crop`/`liveness`)가 한 폴더에 모이도록
트랜잭션 단위로 묶고, 그 안에서는 prefix를 폴더 대신 파일명 접두어로 구분한다.

`customer_id`와 `transaction_id`는 S3 키(`{prefix}/{customerId}_{userId}_{transactionId}_{nano}`)
에서 추출한다. `customer_id`는 DB 스키마 `kyc{id}`의 id와 동일한 값이며, 파일별 처리 결과 CSV의
`customer_id` 열과 일치한다. `transactionId` 필드가 없는 이전 포맷이나, 구분자가 아예 없는
레거시 데이터(SHA-256 해시 형태)는 해당 값이 `unknown`으로 기록된다.

`--no-archive` 옵션을 주면 zip 대신 `download/{날짜}/{customer_id}/{transaction_id}/{prefix}_...`
형태의 개별 파일로 저장한다.

**실행 1회 = zip 1개.** 같은 날 두 번 이상 실행되면(중단 후 재실행 포함) `{날짜}_2.zip`,
`{날짜}_3.zip` 순으로 늘어난다. **한 번 발행된 zip은 다시 열지 않는다** — 완성된 아카이브에
이어붙이는 순간 목차가 새로 쓰이면서 기존 항목이 파일 안에 남은 채 목차에서 빠지는(=보이지
않는) 사고가 나기 때문이다. 받은 게 없는 실행은 빈 zip을 만들지 않는다.

각 실행의 ZIP, 백업 로그, 파일별 처리 결과는 확장자 앞 이름을 동일하게 사용한다. 예를 들어
`2026-09-10_2.zip`과 연결된 파일은 `logs/2026-09-10_2_backup.log`,
`logs/2026-09-10_2_file_results.csv`다. 같은 날짜에 여러 번 실행해도 어느 ZIP의 기록인지
파일 이름만 보고 확인할 수 있다.

받은 파일이 없어 ZIP이 생기지 않은 실행은 `{날짜}[_N]_no_files_{시각}`, ZIP을 만들기 전에
실패한 실행은 `{날짜}[_N]_failed_{시각}`을 로그와 CSV의 공통 이름으로 사용한다.

### 중단과 복구

zip은 목차(central directory)를 **닫는 시점에 한 번에** 기록한다. 쓰는 도중 프로세스가 죽으면
이미지 본문은 디스크에 다 남아있어도 목차가 없어 파일 전체가 "손상됨"으로 열리지 않는다.
배치는 이를 다음 장치로 막는다.

1. **작업 중에는 `{날짜}[_N].zip.part`에 쓰고**, 닫은 뒤에만 같은 이름의 `{날짜}[_N].zip`으로 원자 교체한다.
   즉 **`.zip` 이름을 가진 파일은 항상 열린다.** 쓰다 만 파일이 다운스트림에 노출되지 않는다.
2. **실패해도 그때까지 받은 것은 발행된다.** 예외·`Ctrl+C`·`docker stop`·작업 끝내기(SIGTERM)
   모두 `finally`를 타고 닫은 뒤 발행한다.
3. 전원 차단처럼 `finally`조차 못 도는 경우에만 `.part`가 남는다. **다음 실행이 시작할 때
   그 `.part`의 목차를 재구성해 같은 번호의 독립된 zip으로 발행하고**(`scripts/backup/repair_zip.py` 재사용),
   이번 실행은 다음 번호의 새 아카이브로 시작한다. 예를 들어 `2026-09-10_2.zip.part`를 복구하면
   복구본은 `2026-09-10_2.zip`, 새 실행 결과는 `2026-09-10_3.zip`이 된다.
4. **인덱스는 zip을 닫은 뒤에만 기록한다.** "인덱스에는 받았다고 적혀 있는데 zip은 안 열리는"
   영구 누락이 생기지 않는다. `.part`를 발행할 때 그 안의 키를 인덱스에 반영하므로 같은
   객체를 다시 받지도 않는다.
5. 발행된 오늘자 zip 중 목차가 깨진 게 있으면(구버전이 남긴 것 포함) 실행 시작 시
   **목차만 재구성한다.** 발행본에는 append하지 않으므로 안전하다.
6. 되살리지 못한 아카이브는 절대 건드리지 않고 `{날짜}[_N]_broken_{시각}.zip`으로 보존한 뒤
   **종료코드 1**로 끝낸다. 작업 스케줄러의 "마지막 실행 결과"에 남는다.

`scripts/backup/repair_zip.py`는 선택적 도구가 아니라 **배치가 매 실행 의존하는 파일**이다. `backup_images.py`와
같은 폴더에 반드시 함께 둔다. 없으면 위 3·5번이 동작하지 않는다.

수동 복구가 필요하면:

```
venv\Scripts\python scripts/backup/repair_zip.py download\2026-08-27.zip --list        # 읽기 전용 진단
venv\Scripts\python scripts/backup/repair_zip.py download\2026-08-27.zip --in-place    # 목차 재구성(.bak 남김)
```

### 부가 산출물

| 파일 | 내용 |
|---|---|
| `download/logs/{ZIP이름}_backup.log` | 백업 실행 로그. `[복구]`·`[재시도]`·`[다운로드 실패]`·결과 집계가 남는다. `--no-log`로 생성을 끌 수 있다 |
| `download/logs/{ZIP이름}_file_results.csv` | 파일별 처리 결과. **그 실행에서 실제로 일어난 일만** 남는다 — `downloaded`와 `failed:*`. ZIP을 열지 않고도 확인 가능 |
| `download/.downloaded_keys.txt` | 다운로드 인덱스. 이미 받은 S3 키는 건너뛴다. 삭제 시 전량 재다운로드된다 |
| `download/{날짜}[_N].zip.part` | 작업 중인 임시 아카이브. ZIP·로그·CSV와 같은 실행 번호를 사용한다. 정상 종료하면 사라진다 |
| `download/{날짜}[_N]_broken_{시각}.zip` | 강제 종료된 실행이 남긴 `.part`를 목차 재구성에 실패해 그대로 보존한 것. **대개는 중복본이라 지워도 되지만**, 확인 절차는 아래 참고 |

`--log-dir`를 지정하지 않으면 로그와 CSV는 항상 `download/logs/`에 저장된다. 상대경로를 지정하면
`--out` 경로를 기준으로 해석한다. 구버전이 `download/` 루트에 만든 `*_run_*.log`와
`*_manifest_*.csv`는 다음 실행 때 실제 ZIP 이름을 기준으로 새 이름을 붙여 `logs/`로 자동 이동한다.
ZIP이 없는 구형 실행은 `{날짜}_{시각}_legacy` 이름으로 구분한다.

### `{날짜}[_N]_broken_{시각}.zip`이 생겼다면

**무엇이 되살아나지 못했나** — 앞선 실행이 강제 종료(전원 차단 등)되면서 남긴 `{날짜}[_N].zip.part`다.
다음 실행이 시작할 때 목차를 재구성해 정상 zip으로 발행하려 했는데 그게 실패해서, 건드리지 않고
이름만 바꿔 보존한 것이다. 확장자는 `.zip`이지만 **열리지 않는다.**

실패 원인은 셋 중 하나다.

| 원인 | 조치 |
|---|---|
| `repair_zip.py`가 `scripts/backup/backup_images.py` 옆에 없음 | **가장 흔하다.** 파일을 갖다 놓으면 다음부터는 자동 복구된다 |
| `.part`가 첫 항목부터 알아볼 수 없을 만큼 깨짐 | 디스크 문제를 의심한다 |
| 재구성 도중 예외 (디스크 꽉 참 등) | 실행 로그에서 `[경고]` 줄을 확인한다 |

**데이터가 날아간 건 아니다.** 인덱스는 zip이 발행된 뒤에만 기록하므로, 남아있던 `.part` 안의 키는
인덱스에 없다. 즉 **그 실행이 같은 객체를 S3에서 전부 다시 받는다.** 보통 이 파일은 중복본이다.

**단, S3 lifecycle이 이미 그 객체를 지웠다면** 재다운로드가 실패하고 이 파일이 유일본이 된다.
구분은 같은 실행의 파일별 처리 결과 CSV로 한다.

| 파일별 처리 결과 | 의미 |
|---|---|
| 전부 `downloaded` | 다시 받아졌다 → 이 파일은 중복본. 지워도 된다 |
| `failed:NoSuchKey` 등이 있음 | S3에 이미 없다 → **이 파일이 유일본. 복구 필수** |

복구는 수동이다. 배치는 `_broken_` 파일을 다시 건드리지 않는다(유일본일 수 있는 파일을 말없이
덮어쓰지 않기 위해서다).

```
venv\Scripts\python scripts/backup/repair_zip.py download\2026-08-27_broken_20260827_143237.zip --list
venv\Scripts\python scripts/backup/repair_zip.py download\2026-08-27_broken_20260827_143237.zip --out download\2026-08-27_9.zip
```

복구본 이름을 `{날짜}_9.zip`처럼 바꾸는 이유는, `_broken_` 이름 그대로는 다운스트림이 읽는
`{날짜}[_N].zip` 규칙에 걸리지 않기 때문이다. 배치가 만드는 `_2`, `_3`과 겹치지 않게 큰 번호를 쓴다.

발견 경로는 **종료코드 1**이다. 작업 스케줄러의 "마지막 실행 결과"가 0이 아니면 그날
실행 로그에서 `[복구] !!` 줄을 확인한다.

### 파일별 처리 결과 CSV에 무엇이 남나

`downloaded`와 `failed:*` 행만 남는다. `skipped_customer` 같은 스킵 항목은 **매 실행마다 버킷
전량이 다시 나열되는 셈**이라, 어제와 똑같은 내용이 매일 새 파일로 쌓이고 정작 봐야 할 `failed`
행이 그 안에 묻힌다. 스킵 건수는 실행 로그의 `=== 다운로드 결과 ===` 블록에 집계로 남는다.

객체 5,000개(화이트리스트 대상 4%) 기준 실측:

| | 크기 | 행 수 |
|---|---|---|
| 기본 | 17KB | 200행 (`downloaded` 200) |
| `--full-results` | 457KB | 5,000행 (`downloaded` 200 + `skipped_customer` 4,800) |

감사 목적으로 스킵 상세가 필요하면 `--full-results`를 사용한다. 기존 `--full-manifest`도 호환 옵션으로 동작한다.
`--dry-run`은 대상 나열이 목적이므로 이 설정과 무관하게 `dry_run` 행을 전부 남긴다.

### 고객사 필터

기본은 전체 고객사 다운로드이며, 고객사 ID를 식별할 수 없는 `unknown` 객체도 포함한다.
고객사를 제한하려면 `.env` 또는 OS 환경변수에 `CUSTOMER_IDS=331,332`처럼 쉼표구분 ID를 설정한다.
미지정 또는 빈 값이면 고객사 필터를 적용하지 않는다. OS 환경변수가 `.env`보다 우선한다.
고객사 설정은 환경변수로만 받으며 `--customer-ids` CLI 옵션은 제공하지 않는다.
필터에서 제외된 객체는 `skipped_customer`로 집계되고, `--full-results` 사용 시 CSV에도 기록된다.

### 수집 대상 prefix

`PREFIXES`가 미지정 또는 빈 값이면 S3 최상위 prefix를 자동 조회하여 모두 다운로드한다.
`shadow`, `idcard_crop`, `id_crop`, `selfie`, `liveness`, `id_card` 등 특정 이름으로 제한하지 않으며,
버킷 루트의 객체도 포함한다. 기존 EXPIRED 제외, 기간 필터, 중복 다운로드 방지는 유지된다.

대상을 제한하려면 `.env`에 `PREFIXES=shadow,idcard_crop,liveness`를 설정하거나
`--prefixes shadow,idcard_crop,liveness`를 사용한다. CLI 값이 환경변수보다 우선한다.
기존 `.env`에 제한된 `PREFIXES` 또는 `CUSTOMER_IDS`가 있으면 전체 다운로드를 위해 비우거나 제거한다.
`scripts/backup/reconcile.py`도 prefix 미지정 시 다운로드 인덱스에서 prefix를 자동 추출하여 대조한다.
프로젝트 루트에서 `python scripts/backup/reconcile.py --out-dir download`로 실행한다.

### 다운로드 실패 시 재시도

객체 하나(`get_object`)의 다운로드가 실패하면 같은 실행 안에서 즉시 최대 3회까지 재시도한다
(2초 → 4초 지수 백오프). 다음 예약 실행(다음날 03:00)까지 기다리는 것은 S3 삭제 경계
(09:00 KST)를 이미 넘긴 뒤이므로, 네트워크 순간 끊김이나 S3 측 일시적 오류(5xx) 같은 문제를
그 자리에서 복구하는 것이 목적이다. 재시도로도 실패하면 파일별 처리 결과 CSV에 `failed`로 기록되고,
인덱스에 남지 않으므로 다음 실행 때 다시 시도된다 — 단, 그 전에 S3 lifecycle로 삭제되면
복구할 수 없다.

### 기동 시 놓친 백업 보충 (`--catch-up`)

기본 Compose 명령은 `--schedule 03:00 --catch-up`이다. 앱이 기동하면 가장 최근 예약 시각
이후의 성공 기록을 확인하고, 기록이 없으면 즉시 한 번 실행한 뒤 매일 03:00 예약을 시작한다.
첫 설치, 성공 기록 손상 또는 예약 시각 변경 시에도 한 번 실행한다. 며칠을 놓쳐도 한 번만 보충한다.
이미 S3에서 삭제된 객체는 복구할 수 없다.

예약 및 보충 백업이 성공하면 저장 폴더의 `.last_success.json`에 완료 시각을 원자적으로 기록한다.
Docker에서는 `/out`에 저장되어 컨테이너 재생성 후에도 유지된다. 이미 받은 객체만 있어도 정상
종료하면 성공이다. 수동 1회 실행은 이 기록을 갱신하지 않는다.
실패 시 기존 성공 기록을 유지하며 다음 예약 또는 앱 재기동 때 다시 시도한다.
보충 실행 중에는 예약 스케줄러를 시작하지 않으므로 같은 앱 안에서 백업이 겹치지 않는다.
`--catch-up`은 `--schedule`이 필요하고, `--dry-run` 또는 0이 아닌 `--limit`과 함께 쓸 수 없다.

### 스케줄 동작 (설치 방법 A · APScheduler 내부 동작)

`--schedule HH:MM`을 주면 `BlockingScheduler` + `CronTrigger`로 매일 그 시각에 실행한다.
기준 시각은 프로세스의 로컬 타임존이며, `docker-compose.yml`의 `TZ: Asia/Seoul`로 설정된다.
`TZ`가 누락되면 UTC로 해석되어 `03:00`이 실제로는 12:00 KST에 실행되고, 이는 삭제 경계
09:00 KST를 이미 3시간 넘긴 시점이라 그날 이미지를 받지 못한다. `Dockerfile`이 `tzdata`
패키지를 설치하는 것도 이 문제를 막기 위함이다.

| 설정 | 값 | 이유 |
|---|---|---|
| `max_instances` | 1 | 앞 실행이 끝나지 않았으면 겹쳐 실행하지 않음 |
| `coalesce` | True | 밀린 실행이 여러 건이어도 한 번만 실행 |
| `misfire_grace_time` | 3600 | 최대 1시간까지는 늦더라도 실행 (09:00 경계 이전 범위) |

APScheduler는 상주 모드(`--schedule` 사용 시)에서만 지연 import되므로, 설치 방법 B처럼 1회성
실행에서는 APScheduler 없이도 동작한다.

---

## 옵션 레퍼런스

CLI 인자가 `.env` 값보다 항상 우선한다.

| 옵션 | 설명 |
|---|---|
| `--bucket` | S3 버킷명 (기본: `.env`의 `AWS_BUCKET_NAME`) |
| `--aws-region` | AWS 리전 |
| `--aws-access-key` / `--aws-secret-key` | AWS 자격증명 |
| `--out` | 직접 실행 시 `OUT_DIR`보다 우선. 기본: 프로젝트 내부 `download/`, 상대경로는 프로젝트 루트 기준 |
| `--prefixes` | 대상 prefix (쉼표구분, 미지정 또는 빈 값이면 전체) |
| `--since` / `--until` | S3 LastModified 기간 필터 (`YYYY-MM-DD` 또는 ISO-8601) |
| `--no-archive` | zip으로 묶지 않고 개별 파일로 저장 |
| `--log-dir` | 백업 로그와 파일별 처리 결과 CSV 폴더. 기본: `--out/logs`, 상대경로는 `--out` 기준 |
| `--no-log` | 실행 로그 파일을 만들지 않는다 |
| `--full-results` | 파일별 처리 결과 CSV에 `skipped_*` 행까지 전부 남긴다 (기본: `downloaded`/`failed`만, `--full-manifest`도 호환 지원) |
| `--limit N` | 처리 개수 제한 (테스트용). 0=무제한 |
| `--run-tag` | 이번 실행 결과를 담을 하위 폴더/파일명 (기본: 오늘 날짜) |
| `--dry-run` | 다운로드 없이 대상만 나열 |
| `--catch-up` | 앱 기동 시 놓친 예약을 한 번 보충 (`--schedule` 필수) |
| `--schedule HH:MM` | 매일 그 시각에 실행하며 상주 (설치 방법 A에서만 사용). 미지정 시 1회 실행 후 종료 |
| `--env-file` | 로드할 `.env` 파일 경로 (기본: 프로젝트 루트의 `.env`) |

---

## 복호화 도구 (decrypt.py)

배치 도구는 S3 객체를 복호화하지 않고 암호화된 원본 `.enc` 파일로 저장한다.
`scripts/decrypt/decrypt.py`는 ZIP 파일이나 `.enc` 파일이 든 폴더를 읽어 원본 이미지로 복호화한다.

### 지원하는 암호화 형식

| 저장 형식 | 판별 방법 | 키 |
|---|---|---|
| 기존 AES-CBC | `{aes-gcm-v1}` marker가 없음 | `DB_HEX_SECRET_KEY` 문자열의 UTF-8 바이트 |
| AES-256-GCM v1 | `{aes-gcm-v1}` marker로 시작 | `STORAGE_GCM_V1_KEY`를 Base64 decode한 32바이트 |

GCM 객체는 `{aes-gcm-v1} || nonce(12B) || ciphertext || tag(16B)` 형식이다.
marker는 AAD로도 검증하므로 marker, 암호문 또는 인증 태그가 바뀌면 복호화에 실패한다.
도구는 marker를 확인해 CBC와 GCM 복호화를 자동으로 선택한다.

### 준비 및 키 설정

Python 3와 `pycryptodome`, `python-dotenv`가 필요하다.

```powershell
python -m pip install pycryptodome python-dotenv
```

프로젝트 루트의 `.env`에 사용하는 형식의 키를 설정한다. 기존 객체와 신규 객체가 섞여 있다면
두 키가 모두 필요하다.

```dotenv
DB_HEX_SECRET_KEY=<기존 AES-CBC 평문 키>
STORAGE_GCM_V1_KEY=<Base64로 인코딩된 32바이트 AES-GCM 키>
```

`STORAGE_GCM_V1_KEY`는 CLI로 전달할 수 없으며 `.env` 또는 OS 환경변수에서만 읽는다.
`DB_HEX_SECRET_KEY`는 `.env`/환경변수 또는 `--hex-secret-key`로 전달할 수 있고,
CLI 값이 환경변수보다 우선한다. 키가 포함된 `.env`는 공유하거나 저장소에 커밋하지 않는다.

백업·복호화 스크립트는 `python-dotenv`로 프로젝트 루트의 `.env`를 읽는다.
OS 환경변수를 덮어쓰지 않으며, 키 값의 `${...}` 변수 치환은 하지 않는다.
다른 파일을 사용하려면 `--env-file`로 지정한다.

### CLI 사용법

프로젝트 루트에 고정된 `decrypted/` 폴더는 없다. 복호화 결과는 `--out`으로 지정한 경로에 생성된다.
테스트 자료는 `test_data/encrypted_images/`, 결과는 `test_data/decrypted_images/`를 사용한다.

프로젝트 루트에서 실행한다.

```powershell
python scripts/decrypt/decrypt.py <ZIP 또는 폴더> --out <출력 폴더>
```

예:

```powershell
python scripts/decrypt/decrypt.py C:\받은파일\2026-08-06.zip --out C:\받은파일\decrypted
```

| 인자·옵션 | 필수 여부 | 설명 |
|---|---|---|
| `zip_or_dir` | 필수 | ZIP 파일 또는 `.enc` 파일이 든 폴더 |
| `--out` | 필수 | 복호화 파일을 저장할 폴더. 상대경로는 현재 작업 폴더 기준 |
| `--hex-secret-key` | 조건부 | 기존 CBC 객체의 키. 없으면 `DB_HEX_SECRET_KEY` 사용 |
| `--pattern` | 선택 | 처리할 파일 패턴. 기본값 `*.enc` |
| `--env-file` | 선택 | env 파일 경로. 기본값은 프로젝트 루트의 `.env` |

한 파일의 복호화가 실패해도 배치 처리는 다음 파일로 계속된다. 종료 요약의 `failed`에서
실패 건수를 확인할 수 있으며, 하나 이상 실패하면 종료 코드는 1이다.

```text
=== 요약 ===
  decrypted: 4
  failed: 0
  저장 위치: C:\받은파일\decrypted
```

### Python 모듈로 사용

`decrypt_one_image()`는 ZIP 내부의 한 파일만 읽고,
`iter_decrypted_images()`는 ZIP이나 폴더 전체를 순회한다. 두 함수 모두 복호화된 bytes를
반환하므로 호출자가 바로 처리하면 평문 파일을 디스크에 남기지 않을 수 있다.

```python
import os

from scripts.decrypt.decrypt import decrypt_one_image, iter_decrypted_images

legacy_decrypt_key = os.environ["DB_HEX_SECRET_KEY"]

for name, result in iter_decrypted_images(zip_path, legacy_decrypt_key):
    if isinstance(result, Exception):
        print(f"{name}: {result}")
        continue
    run_deepfake_check(result)

data = decrypt_one_image(
    zip_path,
    "255/1699999999-2233445566/selfie.enc",
    legacy_decrypt_key,
)
```

`decrypt_one_image()`의 예외는 호출자에게 전달된다. `iter_decrypted_images()`는 개별 파일의
`ValueError` 또는 `KeyError`를 잡아 `(파일명, 예외)` 형태로 반환하고 다음 파일을 처리한다.

### 문제 해결

| 증상 | 원인·조치 |
|---|---|
| `pycryptodome 가 필요합니다` | `python -m pip install pycryptodome python-dotenv`을 실행한다. |
| `DB_HEX_SECRET_KEY가 필요합니다` | 기존 CBC 키를 `.env`에 설정하거나 `--hex-secret-key`로 전달한다. |
| `STORAGE_GCM_V1_KEY가 필요합니다` | 신규 GCM 키를 `.env` 또는 OS 환경변수에 설정한다. |
| `Base64 형식` 또는 `32바이트` 오류 | GCM 키가 Base64 문자열이고 decode 결과가 정확히 32바이트인지 확인한다. |
| `MAC check failed` | GCM 키가 다르거나 marker·nonce·암호문·태그가 손상됐다. |
| 결과 위치를 찾을 수 없음 | `--out`에 절대경로를 지정한다. |

복호화 결과에는 얼굴 이미지 등 개인정보 원본이 포함될 수 있다. 사용이 끝나면 승인된 보관·파기
절차에 따라 처리한다.

---

## 다른 환경으로 옮기기

**설치 방법 A (Docker)**: 프로젝트 루트의 배포 파일과 `scripts/backup/` 폴더를 함께 복사하고 두 가지만 맞춘다.
1. `.env`를 그 환경 것으로 새로 작성한다 (키 값은 복사하지 않는다)
2. `.env`의 `OUT_DIR`을 저장 위치로 설정한다 (기본: `./download`)

리눅스 서버에서는 절전·로그온 세션 개념이 없으므로 ["필수 설정" 섹션](#필수-설정-pc가-예약-시각에-켜져-있어야-함)과
"재부팅된 날의 추가 조치" 항목이 모두 해당 없음이 된다. `docker compose up -d` 실행 한 번으로 끝난다.

**설치 방법 B (작업 스케줄러)**: 프로젝트 루트의 설정 파일과 `scripts/backup/`, `scripts/window_setup/` 폴더를 복사하고 [설치 방법 B](#설치-방법-b--docker-없이-windows-작업-스케줄러-사용)를
그 PC에서 처음부터 다시 수행한다(`.env` 새로 작성 포함).

---

## 문제 해결

| 증상 | 원인 | 조치 |
|---|---|---|
| 매일 03:00에 실행됐는데 이미지가 안 받아짐 | `TZ` 환경변수 누락으로 스케줄이 UTC로 해석됨 (`03:00`이 실제로는 12:00 KST에 실행, 삭제 경계 09:00 KST를 이미 넘김) | `docker-compose.yml`에 `TZ: Asia/Seoul` 있는지 확인 (설치 방법 A만 해당) |
| `docker compose build` 시 `401 Unauthorized` | 만료된 Docker Hub 로그인 자격증명 | `docker logout` 후 재시도. 로그인 자체는 필요 없음(공개 이미지) |
| zip이 "손상된 파일"로 안 열림 (파일별 처리 결과에는 `downloaded`로 기록됨) | 목차가 기록되기 전에 프로세스가 죽음. 이미지 본문은 파일 안에 그대로 있다 | `python scripts/backup/repair_zip.py {깨진파일} --in-place`로 목차를 재구성한다. 복구 전에 `.downloaded_keys.txt`를 먼저 백업할 것 |
| `download/`에 `{날짜}[_N].zip.part`가 남아 있음 | 강제 종료(전원 차단 등)로 중단된 실행 | 다음 실행이 같은 번호의 ZIP으로 자동 복구한다. 급하면 `python scripts/backup/repair_zip.py {날짜}[_N].zip.part --out {날짜}[_N].zip` |
| 갑자기 전량 재다운로드가 시작됨 | `download/.downloaded_keys.txt` 인덱스 파일이 삭제됨 | 의도한 것이 아니라면 백업에서 복구. 없으면 재다운로드를 기다리는 수밖에 없음 |
| `>` 로 리다이렉트해 저장한 zip/이미지 등 바이너리 파일이 깨져 있음 (`.ps1` 스크립트 실행 자체와는 무관 — `setup_task_scheduler.ps1`은 반드시 PowerShell로 실행) | PowerShell의 `>` 리다이렉트는 텍스트 인코딩을 거치므로 바이너리 데이터를 깨뜨림 | 바이너리 파일을 다룰 땐 `>` 대신 Git Bash 또는 cmd 사용. PowerShell 자체를 쓰지 말라는 뜻이 아님 |
| Windows 콘솔에서 직접 실행 시 한글/특수문자 깨짐(`UnicodeEncodeError`) | 콘솔 인코딩(cp949)과 로그 인코딩(UTF-8) 불일치 | Docker(설치 방법 A)에서는 발생하지 않음. venv로 직접 실행할 경우 환경변수 `PYTHONIOENCODING=utf-8` 설정 |
| 재부팅된 날 그날 백업이 안 됨 | 설치 방법 A에서 Docker Desktop이 로그인 세션에서만 동작 | ["재부팅된 날의 추가 조치"](#재부팅된-날의-추가-조치-설치-방법-a에만-해당) 참고. 설치 방법 B는 이 문제 자체가 없음 |

## 제한 사항

- **복호화 기능은 배치에 포함되어 있지 않다.** 필요한 개발자가 그때그때 `scripts/decrypt/decrypt.py`를
  개별적으로 실행한다 (["복호화 도구" 섹션](#복호화-도구-decryptpy) 참고). 복호화 키는 공용
  `.env`의 `DB_HEX_SECRET_KEY`와 `STORAGE_GCM_V1_KEY`로 설정할 수 있다.
- **디스크 여유 공간 확인 로직이 없다.** 저장 위치의 여유 공간이 부족해도 다운로드를 계속
  시도한다.
- **로컬 산출물(`download/`)의 보관기간 파기 기능이 없다.** 별도 프로세스에서 처리하기로
  결정되어, 이 도구의 범위 밖으로 명시적으로 제외되었다.
