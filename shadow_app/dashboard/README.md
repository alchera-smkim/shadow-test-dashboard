# Shadow Test 대시보드

통합 앱은 bastion을 통해 운영 MySQL 결과를 로컬 SQLite로 동기화하고 이 대시보드를 갱신한다. CSV 기반 단일 HTML 생성은 로컬 분석이나 이전 데이터 반입용으로 계속 지원한다. 시도별 상세 보기에는 이름, 생년월일, 여권번호, MRZ 등 원문 개인정보가 포함된다.

> 생성된 HTML 파일 자체에 개인정보가 들어 있다. 앱 자체 로그인은 없으므로 테스트 서버는 사내망에서만 접근을 허용한다. 공개 정적 호스팅에는 배포하지 않는다.

## 입력 컬럼

헤더가 없는 CSV는 아래 순서를 사용한다. 같은 이름의 헤더가 있는 CSV도 지원한다.

```text
id, transaction_id, s3_image_url, ekyc_result, attempt_id, customer_id,
requested_operations, shadow_result, error_details, created_at,
ekyc_provider_elapsed_ms, shadow_provider_elapsed_ms
```

마지막에 선택적 `customer_name` 컬럼을 추가할 수 있다. 값이 있으면 필터와 비교 표에서 `customer_id - customer_name` 형식으로 표시한다. 원격 Root DB 추출 시 다음처럼 고객사 테이블을 연결한다.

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

## 운영 연결

통합 실행은 프로젝트 루트의 `docker-compose.yml`과 `.env.example`을 사용한다. 앱 내부 스케줄러가 매일 03:00 KST에 S3 이미지를 백업하고, 이어서 운영 DB를 증분 동기화한 뒤 로컬 이미지 연결과 대시보드를 갱신한다. 별도의 시간 단위 DB 동기화 작업은 없다. `PREFIXES`가 비어 있으면 전체 S3 객체를 백업한다.

SQLite 파일, 이미지 ZIP, 다운로드 인덱스와 로그는 모두 `/data` volume에 저장된다. 집계 기준은 MySQL 세션 시간대(`SOURCE_DB_TIME_ZONE`, 기본 `+09:00`)가 적용된 `created_at`이다.

## 백업된 암호화 이미지 보기와 다운로드

`server.py`는 대시보드와 이미지 API를 함께 제공한다. DB 동기화와 이미지 백업 후 `transaction_id`와 `attempt_id`가 파일명과 모두 일치하는 로컬 이미지 위치를 SQLite `shadow_results.local_image_path`에 저장한다. Shadow 이미지가 없을 때는 transaction의 결과와 `id_crop`이 각각 하나인 경우에만 crop을 대체 연결하며, attempt를 특정할 수 없는 다중 요청 transaction은 제외한다. 이미지 위치가 있는 결과만 집계와 비교 목록에 표시하며, 상세 보기를 열면 복호화한 이미지가 바로 나온다. 파일이 사라지면 다음 재검사에서 연결값을 비우고 해당 결과를 제외한다. `이미지 다운로드`는 같은 복호화 결과를 파일로 내려받는다. 서버는 `images/backup.py`가 만든 ZIP 또는 날짜별 폴더에서 암호화 객체를 찾고 메모리에서만 복호화한다. 복호화 파일은 디스크에 저장하지 않는다.

통합 앱의 새 백업 경로는 `/data/images`이며 Docker bind mount 기준 서버의 `${DATA_DIR:-./data}/images`다. 기존 `${LEGACY_IMAGE_DIR:-./download}`도 읽기 전용으로 함께 재귀 검색한다. 기본 ZIP 안에서는 `customer_id/transaction_id/shadow_{object basename}.enc` 경로를 찾고, 구버전 백업이 만든 `customer_id/unknown/shadow_{object basename}.enc`도 함께 찾는다. 하위 폴더의 ZIP과 ZIP 내부에 별도 상위 폴더가 붙은 경우에는 마지막 `customer_id/transaction_id(or unknown)/file` 경로로 대조한다. `--no-archive`로 저장한 날짜별 폴더도 검색한다. 백업 색인은 앱 시작 시 한 번 만들고, 이후에는 매일 03:00 통합 작업 또는 `--refresh-once` 수동 통합 작업에서 이미지 백업·DB 동기화와 함께 갱신한다. 대시보드 조회와 이미지 열기 요청은 백업 폴더를 다시 검색하지 않는다.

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
- 요청 상세의 불일치 필드는 원문을 문자 단위로 비교해 eKYC 쪽 차이와 Shadow 쪽 차이를 각각 강조한다. 한쪽 원문이 비어 있으면 `값 없음`으로 표시하며, 이 강조는 정규화 기반 판정과 집계에 영향을 주지 않는다.
- eKYC와 Shadow 구분은 JSON 키 표기법이 아니라 각각의 DB 결과 컬럼을 따른다. 각 컬럼 안에서는 camelCase와 snake_case 키를 모두 읽는다.
- 이름은 값이 있는 `user_name`/`userName`을 우선 사용하고, 없으면 `user_name_eng`/`userNameEng`를 사용한다. `null`, 누락, 빈 문자열, 공백 문자열은 건너뛴다. 선택한 이름을 상세 표시, 불일치 필터, 필드 일치율 집계에 동일하게 사용하며 둘 다 비어 있으면 값 없음으로 처리한다.
- 요청 상세의 OCR 결과 표 마지막 행에는 `ID type`을 표시한다. `id_type`/`idType`의 원본 코드를 provider별로 보여주고, 값이 없으면 `—`로 표시한다. 유형은 표시 전용으로 판정 칸은 `—`이며, 요청별 비교 목록·불일치 필터·기존 8개 OCR 필드 일치율에는 포함하지 않는다.
- 기존 `success`/`data`와 2026-09-23 09:57:52.035099 요청 시점부터 확인된 `result`/`content` 형식을 함께 지원한다. 날짜가 아닌 각 응답의 구조로 구분하며 새 형식의 OCR·SSA 값은 `content`, 코드·메시지는 `result`에서 읽는다. `G0001`은 성공, 다른 비어 있지 않은 문자열 코드는 실패, 성공 여부를 확인할 수 없는 응답은 미상이다. `auto_confirm`을 SSA 값으로 대신 사용하지 않는다.
- 응답시간은 provider 호출 경계의 저장값이다.
- `OCR_SSA`와 `OCR`은 필터로 구분한다.
