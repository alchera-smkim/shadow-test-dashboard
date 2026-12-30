# Shadow Test 대시보드

통합 앱은 bastion을 통해 운영 MySQL 결과를 로컬 SQLite로 동기화하고 이 대시보드를 갱신한다. CSV 기반 단일 HTML 생성은 로컬 분석이나 이전 데이터 반입용으로 계속 지원한다. 시도별 상세 보기에는 이름, 생년월일, 여권번호, MRZ 등 원문 개인정보가 포함된다.

> CSV 기반 단일 HTML과 서버의 상세 결과 API에는 원문 개인정보가 포함된다. 앱 자체 로그인은 없으므로 테스트 서버는 사내망에서만 접근을 허용한다. 공개 정적 호스팅에는 배포하지 않는다.

## 입력 컬럼

헤더가 없는 CSV는 아래 순서를 사용한다. 같은 이름의 헤더가 있는 CSV도 지원한다.

```text
id, transaction_id, s3_image_url, ekyc_result, attempt_id, customer_id,
requested_operations, shadow_result, error_details, created_at,
ekyc_provider_elapsed_ms, shadow_provider_elapsed_ms
```

마지막에 선택적 `customer_name` 컬럼을 추가할 수 있다. 헤더가 있는 CSV는 `request_path`, `request_options`, `provider_calls`도 지원한다. 신분증 종류는 경로와 요청 옵션으로 구분하며 `document_type`이나 OCR `id_type`은 분류에 사용하지 않는다. 고객사명이 있으면 필터와 비교 표에서 `customer_id - customer_name` 형식으로 표시한다. V11 요청 메타데이터 컬럼이 추가된 Root DB에서는 다음처럼 고객사 테이블을 연결해 추출한다.

```sql
SELECT
    r.id,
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
    r.request_path,
    r.request_options,
    r.provider_calls,
    c.name AS customer_name
FROM ocr_ssa_shadow_results r
LEFT JOIN customers c ON c.id = r.customer_id
WHERE r.created_at >= :from_time
  AND r.created_at < :to_time
ORDER BY r.id;
```

## 생성

```bash
python3 shadow_app/dashboard/generator.py \
  --input /path/to/shadow-results.csv \
  --output shadow_app/dashboard/dist/index.html
```

로컬 확인:

```bash
python3 -m http.server 8080 --directory shadow_app/dashboard/dist
```

브라우저에서 `http://localhost:8080`을 연다. `dist/`를 테스트 서버의 Nginx 또는 기존 정적 파일 서버에 복사해도 된다.

운영 연결 없이 합성 데이터로 새 화면을 확인하려면 프로젝트 루트에서 실행한다. `.env`나 운영 DB/S3를 읽지 않으며 이미지도 합성 SVG다.

```bash
.venv/bin/python -m shadow_app.dashboard.preview --port 8766
```

브라우저에서 `http://127.0.0.1:8766`을 연다. 서버는 로컬 루프백에만 바인딩한다.

## 운영 연결

통합 실행은 프로젝트 루트의 `docker-compose.yml`과 실제 환경에 맞게 준비한 `.env`를 사용한다. 앱 내부 스케줄러가 매일 03:00 KST에 S3의 `shadow/` 이미지를 백업하고, 이어서 운영 DB를 증분 동기화한 뒤 로컬 이미지 연결과 대시보드를 갱신한다. 별도의 시간 단위 DB 동기화 작업은 없다.

SQLite 파일, 이미지 ZIP, 다운로드 인덱스와 로그는 모두 `/data` volume에 저장된다. 집계 기준은 MySQL 세션 시간대(`SOURCE_DB_TIME_ZONE`, 기본 `+09:00`)가 적용된 `created_at`이다. 설정 동기화에는 `ais-kyc` V9의 여섯 문서 컬럼(`idcard`, `driver_license`, `passport`, `passport_overseas`, `alien`, `alien_back`)이 필요하다. 기존 로컬 SQLite에는 이 컬럼을 자동 추가한다.

## 현재 화면과 결과 기준

- 고객사 옆 신분증 필터·목록·상세는 저장된 요청 정보로 분류한다. `/api/ocr/idcard-driver`의 `request_options`가 JSON 객체이면 `driver_type=true/false` 모두 운전면허증, 키 미포함은 주민등록증이다. 옵션 NULL·미수집·잘못된 Boolean으로 구분할 수 없으면 신분증 이름을 빈칸으로 표시하며 별도 필터는 제공하지 않는다. 나머지 여권·외국인등록증은 기존 경로로 분류한다. OCR 오인식과 현재 고객사 설정으로 과거 요청을 소급 분류하지 않는다. 경로가 없거나 미지원이면 전체 목록에 `—`로 표시하며 종류 미상 필터는 제공하지 않는다.
- OCR 불일치 필터에는 선택한 신분증의 필드만 `주민번호 앞자리 (jumin_no1)`처럼 표시하고, 모든 신분증 선택 시 전체 필드를 제공한다. 공통 주민등록증/운전면허증 그룹에는 면허 필드를 함께 제공하되 양쪽 응답에 모두 없는 면허 전용 필드는 해당 행의 완전 일치 필수 조건에서 제외한다. 운전면허증에서 `driver_type=false` 또는 `serial_mode=false`이고 해당 추가 필드가 양쪽 모두 없으면 그 필드를 완전 일치 필수 조건에서 제외한다. 한쪽이라도 값이 있으면 비교 대상으로 유지한다. 종류 변경으로 선택한 필드가 제외되면 전체로 초기화한다.
- 고객사 설정 팝업은 여섯 신분증의 OFF/OCR/SSA/OCR+SSA를 표시한다. 주민등록증은 `idcard`, 운전면허증은 `driver_license`를 각각 표시한다. 문서 값 `NULL`은 OFF, `0`은 OCR, `1`은 SSA, `2`는 OCR+SSA다. 전체 `enabled=false`에서도 저장된 선택을 회색 칩으로 보여준다. 현재 설정으로 과거 결과를 추정하지 않으며 팝업은 조회 전용이다.
- 날짜·고객사·신분증 필터는 상단 통계와 목록에 적용한다. 요청 결과·OCR 불일치·SSA 필터와 ID 검색은 목록에만 적용한다. 이미지로 복구한 행도 상단 통계에 포함한다.
- 결과와 SSA 필터는 `shadow_results`에 저장된 값만 사용한다. 별도 백필 테이블의 출처·시도 이력은 표시하지 않는다. 저장된 `id_real`이 불리언이면 원래 OCR 오류와 관계없이 REAL/FAKE와 신뢰도를 표시한다. SSA 대상에 값이 없으면 판정 불가다. 외국인등록증 뒷면은 SSA 미지원이므로 목록·상세의 eKYC/Shadow SSA 판정은 모두 `미지원`, 신뢰도는 `—`로 표시한다. 원래 실행 작업과 OCR 성공·실패 및 결과는 유지한다.
- SSA 필터의 eKYC만 REAL/Shadow만 REAL은 반대쪽이 FAKE 또는 판정 불가인 행을 포함하고 둘 다 REAL은 제외한다. 판정 불일치 전체는 REAL/FAKE/판정 불가 중 양쪽 결과가 다른 행을 포함한다.
- 요청 오류 기록은 성공·실패 표시에 반영하며, OCR+SSA 통합 요청의 오류 코드·메시지는 OCR 영역에 표시한다. 별도 SSA 백필 이력의 메시지는 표시하지 않는다. 요청 실패 영역은 `shadow_raw_body` 원문을 우선 표시한다. JSON 오류 응답은 정의된 오류 코드·detail/message를 표시하고 HTTP 상태는 생략한다. 응답 정보가 없으면 `오류 코드 없음 · 예외 종류`로 표시하며 stage는 생략한다. 두 출처를 동시에 표시하지 않는다. SSA 아래 별도 수집 오류 섹션은 제공하지 않는다.
- SSA 백필 성공 응답의 OCR 필드는 기존 빈 필드만 같은 결과 JSON에 채운다. 같은 transaction/attempt의 재동기화 시 원본에서 누락된 OCR 필드는 로컬 값을 유지한다. 별도 OCR 백필 테이블은 생성하지 않는다.
- V11의 `request_options`, `provider_calls`가 원격 DB에 있으면 함께 동기화하며 없으면 NULL로 읽는다. 로컬 SQLite는 두 TEXT 컬럼을 자동 추가한다. 같은 id/transaction/attempt의 기존 메타데이터는 원본 미수집 시 유지하고, 명시적인 `{}`·`[]`는 원본으로 갱신한다. 기존 동기화 범위 밖 행을 다시 읽어야 할 경우 해당 기간을 재동기화해야 한다.
- 요청 상세는 OCR·SSA 결과 제목 옆에 실제 공급자를 배경·테두리 없는 색상 글씨로 표시한다. USEB와 OCR Trust 모두 파란색이며 라이트·다크 모드에서 같은 공급자 구분을 유지한다. 호출 기록이 없는 과거 데이터에는 공급자 이름을 표시하지 않으며 결과 자체는 유지한다. 공급자를 역할 이름으로 추정하지 않는다. 별도 공급자 호출 카드와 원래 요청 옵션 영역은 표시하지 않는다. 호출 메타데이터는 KYC의 `httpStatus`, `elapsedMs`, `failureType`, `skipReason`과 기존 snake_case 키를 모두 지원하며 endpoint의 인증정보·query·fragment는 브라우저 데이터에서 제외한다.
- `BASELINE_SSA.invoked=true`이면 eKYC 공급자는 해당 호출 기록을, 아니면 기록된 원래 OCR 호출을 따른다. 원래 OCR이 성공해도 비교용 SSA는 실패할 수 있으며 저장된 비교 결과의 오류를 결과 영역에 표시한다. `auto_confirm=false`와 SSA FAKE는 호출 실패로 취급하지 않는다. 호출 기록으로 저장된 OCR 결과를 대체하거나 누락된 원래 응답 본문을 만들어내지 않는다.
- 과거 수집 경로를 확인해 로컬 DB의 `request_path`를 보정한 경우, 같은 id/transaction/attempt의 재동기화에서 원본 경로가 비어 있어도 저장된 경로를 유지한다. 원본에 경로가 있으면 그 값을 우선하며, 다른 요청의 경로를 이어받지는 않는다. 경로가 없는 신규 요청을 해외여권으로 자동 분류하지 않는다.

## 백업된 암호화 이미지 보기와 다운로드

`server.py`는 대시보드와 이미지 API를 함께 제공한다. DB 동기화와 이미지 백업 후 `transaction_id`와 `attempt_id`가 파일명과 모두 일치하는 로컬 이미지 위치를 SQLite `shadow_results.local_image_path`에 저장한다. Shadow 이미지가 없으면 같은 고객사와 transaction에 결과가 한 건, 백업된 `id_card` 객체가 한 개일 때 상세 화면에 `신분증 제출 이미지`로 표시한다. 재호출에 쓰는 `local_image_path`는 Shadow 입력 이미지의 위치를 기록한다. 집계와 비교 목록에는 SQLite에 저장된 모든 결과를 표시한다. 파일이 사라지면 다음 재검사에서 연결값을 비우고 상세 화면에 `이미지 없음`을 표시한다. 연결된 사진은 `이미지 다운로드`로 내려받을 수 있다. 서버는 `images/backup.py`가 만든 ZIP 또는 날짜별 폴더에서 암호화 객체를 찾고 메모리에서만 복호화한다.

통합 앱의 새 백업 경로는 `/data/images`이며 Docker bind mount 기준 서버의 `${DATA_DIR:-./data}/images`다. 기존 `${LEGACY_IMAGE_DIR:-./download}`도 읽기 전용으로 함께 재귀 검색한다. 기본 ZIP 안에서는 `customer_id/transaction_id/shadow_{object basename}.enc` 경로를 찾고, 구버전 백업이 만든 `customer_id/unknown/shadow_{object basename}.enc`도 함께 찾는다. 하위 폴더의 ZIP과 ZIP 내부에 별도 상위 폴더가 붙은 경우에는 마지막 `customer_id/transaction_id(or unknown)/file` 경로로 대조한다. `--no-archive`로 저장한 날짜별 폴더도 검색한다. 백업 색인은 `/data/image-index.sqlite3`에 영구 저장하며, 앱 시작 시와 매일 03:00 통합 작업 또는 `--refresh-once` 실행 시 신규·변경 파일만 다시 색인하고 삭제된 파일은 색인에서 제거한다. 대시보드 조회와 이미지 열기 요청은 백업 폴더를 다시 검색하지 않는다. 서버는 모든 결과를 한 행씩 변환해 임시 SQLite 조회 스냅샷을 생성한다. 완성된 스냅샷의 목록·통계용 인덱스를 조회하며, 상세 결과는 압축 저장한다. 초기 HTML에는 전체 결과를 포함하지 않고 `/api/dashboard`가 선택한 범위 전체의 통계 및 50/100/200건씩의 목록을 반환한다. `/api/dashboard/detail/{id}`는 상세 보기로 선택한 결과 한 건을 반환한다. 기존 날짜·고객사·신분증 범위는 통계·목록에 모두 적용되며 목록 전용 필터, 정렬, 요청 ID 검색도 유지된다. 조회 응답은 같은 공개 스냅샷에 속하고, 갱신 전의 목록에서 상세를 요청하면 새 목록 조회가 안내된다. CSV 단일 HTML 생성은 기존과 같이 오프라인 분석에 사용할 수 있다.

`.env`에 다음 값을 설정한다.

```dotenv
SHADOW_BACKUP_DIR=/data/images
SHADOW_LEGACY_BACKUP_DIRS=/legacy-images
DB_HEX_SECRET_KEY=legacy_AES_CBC_key
STORAGE_GCM_V1_KEY=Base64_AES_GCM_key
```

```bash
python3 shadow_app/dashboard/server.py \
  --input /path/to/shadow-results.csv \
  --backup-dir /home/ec2-user/s3_image_download/download/ \
  --host 0.0.0.0 \
  --port 8765
```

앱 자체 인증은 없으며 사내망에서 바로 접속하는 구성을 전제로 한다. 외부 노출이 필요하면 HTTPS reverse proxy와 별도 접근 제어를 앞단에 둔다.

## 지표 해석

- 필드 일치율은 두 provider의 값이 같은 비율이며 정답 대비 정확도가 아니다.
- 양쪽 값 존재 건수는 두 응답에 해당 필드의 실제 값이 모두 있는 OCR 요청 수다. `null`, 키 없음, 빈 문자열, 공백 문자열은 값 없음으로 제외한다.
- 양쪽 provider에 OCR 데이터가 존재하는 요청에서 특정 필드만 한쪽에 있으면 해당 필드를 불일치로 표시한다. 한 provider의 비교 대상 OCR 필드가 모두 비어 있거나 양쪽 모두 해당 필드가 비어 있으면 비교 불가로 처리하고 OCR 필드 불일치에서는 제외한다.
- 완전 일치는 정규화한 필드 문자열 전체가 같은 경우다. 한 글자라도 다르면 불일치로 센다. 글자 단위 유사도는 현재 계산하지 않는다.
- 문자열은 대소문자, 앞뒤 공백, 연속 공백만 정규화한다.
- 요청 상세의 불일치 필드는 원문을 문자 단위로 비교해 eKYC 쪽 차이와 Shadow 쪽 차이를 각각 강조한다. 한쪽 원문 전체가 다른 원문에 연속으로 포함되면 해당 구간을 우선 맞추고 앞뒤의 추가 문자만 강조한다. 예를 들어 `280627`과 `20280627`은 Shadow 앞의 `20`만 강조한다. 한쪽 원문이 비어 있으면 `값 없음`으로 표시하며, 이 강조는 정규화 기반 판정과 집계에 영향을 주지 않는다.
- eKYC와 Shadow 구분은 JSON 키 표기법이 아니라 각각의 DB 결과 컬럼을 따른다. 각 컬럼 안에서는 camelCase와 snake_case 키를 모두 읽는다.
- 이름은 값이 있는 `user_name`/`userName`을 우선 사용하고, 없으면 `user_name_eng`/`userNameEng`를 사용한다. `null`, 누락, 빈 문자열, 공백 문자열은 건너뛴다. 선택한 이름을 상세 표시, 불일치 필터, 필드 일치율 집계에 동일하게 사용하며 둘 다 비어 있으면 값 없음으로 처리한다.
- `ID type`도 OCR 비교 대상에 포함한다. 값이 있는 `id_type`/`idType`의 원본 코드를 사용하며, 요청별 불일치 목록·필터·필드 일치율·상세 판정에 동일하게 반영한다. 숫자 `3`과 문자열 `"3"`은 일치로 처리하고, 값이 없는 경우에는 다른 OCR 필드와 같은 비교 불가·한쪽 누락 규칙을 적용한다. 전체 필드 일치율은 신분증별 비교 필드가 모두 양쪽에 존재하는 OCR 선택 요청을 기준으로 집계한다. 종류 미상은 전체 필드 일치율에서 제외한다. 주민등록증은 이름·주민번호·발급일·종류, 운전면허증은 면허 관련 필드, 여권은 기존 9개 필드, 외국인 앞면은 이름·국적·체류 자격·등록번호·발급일·종류, 뒷면은 일련번호·체류 허가일·만료일을 비교한다. 국내 여권의 주민번호·발급일 등 선택 필드는 실제 값이 있을 때 추가한다. 날짜나 provider의 ID 코드를 임의로 변환하지 않아 원문 차이는 불일치로 유지한다. 배열은 순서와 항목별 값을 비교하고 상세에서도 항목별 차이를 표시한다. 빈 배열과 null 항목은 완전 비교 대상에서 제외한다.
- 기존 `success`/`data`와 2026-09-23 09:57:52.035099 요청 시점부터 확인된 `result`/`content` 형식을 함께 지원한다. 날짜가 아닌 각 응답의 구조로 구분하며 새 형식의 OCR·SSA 값은 `content`, 코드·메시지는 `result`에서 읽는다. `G0001`은 성공, 다른 비어 있지 않은 문자열 코드는 실패, 성공 여부를 확인할 수 없는 응답은 미상이다. `auto_confirm`을 SSA 값으로 대신 사용하지 않는다.
- `error_details`의 EKYC_PROVIDER/EKYC_RESULT_SERIALIZATION/SHADOW_PROVIDER 오류는 해당 provider의 실패로 반영하고 실패 응답의 필드는 비교하지 않는다. IMAGE_UPLOAD 오류만으로 provider 결과를 실패 처리하지 않는다. 결과 미상은 성공·실패와 별도로 표시한다.
- 응답시간은 provider 호출 경계의 전체 저장값이다. 누락·음수는 측정값 없음으로, 0은 유효한 측정값으로 처리한다. 기존 p95 지표를 유지하고 누락값은 계산에서 제외한다. p95는 저장된 eKYC 비교 결과와 Shadow 결과의 응답시간을 비교한다. 원래 OCR과 추가 SSA의 개별 시간이나 요청 옵션은 상세 화면에 표시하지 않으며, 기록 미수집 행을 포함한 동일 작업량 비교를 보장하지 않는다.
- `image-backfill:` 결과는 이미지 복구 재요청으로 표시한다. 원래 요청의 작업/시각을 확인할 수 없으므로 원본 지표에서 제외하며 목록과 상세에서만 비교한다.
- 수집돼 이미지가 연결된 행만 보인다. 설정 OFF·표본 추출·큐 거절로 기록되지 않은 요청의 전체 트래픽 대비 실행률은 계산하지 않는다.
