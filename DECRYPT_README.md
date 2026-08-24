# decrypt.py 사용 가이드

KYC 얼굴 이미지 백업 원본(`.enc`)을 복호화하는 도구입니다. `decrypt.py` 파일 **하나만** 있으면 되고,
다른 프로젝트 파일(`backup_images.py` 등)은 필요 없습니다.

## 1. 준비물

- **Python 3** (Windows면 `python` 또는 `py`, Mac/Linux면 `python3`)
- **pycryptodome** 패키지
- **DB_HEX_SECRET_KEY** 값 — 평문 복호화 키. 담당자에게 전달받는다.
- 복호화할 대상: `.zip` 파일 하나, 또는 `.enc` 파일들이 들어있는 폴더

## 2. 설치

```bash
pip install pycryptodome
```

이거 하나만 설치하면 된다. (다른 requirements.txt는 필요 없음 — 그건 S3 업로드/백업 쪽 도구에만 쓰는 패키지들이 섞여있음.)

## 3. 기본 사용법

```bash
python decrypt.py {복호화할 대상} --out {저장할 경로} --hex-secret-key {키값}
```

**실제 예시**:
```bash
python decrypt.py C:\받은파일\2026-08-06.zip --out C:\받은파일\decrypted --hex-secret-key abcd1234...
```

### `{복호화할 대상}` — 자리만 있고 옵션 이름은 없음

명령에서 `decrypt.py` 바로 뒤에 오는 첫 번째 값이다. `--`로 시작하는 다른 옵션들과 달리
이름을 안 붙이고 경로만 그대로 쓴다.

- `.zip` 파일이면: 그 zip 파일 경로
- zip이 아니라 폴더로 받았으면: 그 폴더 경로 (안에 `.enc` 파일들이 있어야 함)

### `--out` — 결과를 저장할 위치

**주의**: `--out`에 준 경로는 `decrypt.py` 파일이 어디 있는지와 상관없이, **지금 명령을 실행하고
있는 위치(현재 폴더) 기준**으로 해석된다. 예를 들어 `바탕화면`에서 명령을 실행하면서
`--out decrypted`라고만 주면, `바탕화면\decrypted`에 저장된다 — `decrypt.py`가 있는 폴더가 아니다.

**어디에 저장될지 헷갈리면 절대경로로 준다** (예: `--out C:\받은파일\decrypted`).

## 4. 옵션 전체 목록

| 옵션 | 필수 여부 | 설명 |
|---|---|---|
| `{복호화할 대상}` (이름 없음, 맨 앞) | 필수 | `.zip` 파일 경로 또는 `.enc` 파일들이 든 폴더 경로 |
| `--out` | 필수 | 복호화된 파일을 저장할 경로 (위 설명 참고) |
| `--hex-secret-key` | 필수* | 복호화 키(평문). *`.env` 파일로 대신 줄 수도 있음(아래 참고) |
| `--pattern` | 선택 | 처리할 파일명 패턴 (기본값: `*.enc`) |
| `--env-file` | 선택 | 불러올 `.env` 파일 경로 (기본: `decrypt.py`와 같은 폴더의 `.env`) |

## 5. 키를 매번 안 치고 싶으면 — `.env` 파일 사용

`decrypt.py`와 **같은 폴더**에 `.env`라는 이름의 파일을 만들고 아래처럼 한 줄만 적어둔다:

```
DB_HEX_SECRET_KEY=여기에_받은_키값
```

이렇게 해두면 `--hex-secret-key`를 매번 안 줘도 자동으로 이 값을 읽는다. `.env` 파일은
비밀키가 들어있으니 다른 사람과 공유하거나 어딘가에 올리지 않는다.

## 6. 실행 결과 확인

정상적으로 끝나면 이런 요약이 뜬다:

```
=== 요약 ===
  decrypted: 4
  failed: 0
  저장 위치: C:\받은파일\decrypted
```

- `decrypted`: 성공적으로 복호화된 파일 수
- `failed`: 실패한 파일 수 (보통 키가 틀렸을 때 발생)
- `--out`으로 지정한 폴더 안에 원래 있던 폴더 구조 그대로 복호화된 파일들이 생긴다.

## 7. 자주 발생하는 문제

| 증상 | 원인 / 해결 |
|---|---|
| `pycryptodome 가 필요합니다` | `pip install pycryptodome` 안 함 — 위 2번 설치 |
| `--hex-secret-key ... 가 필요합니다` | 키를 안 줬음 — `--hex-secret-key` 옵션으로 직접 주거나 `.env` 설정 |
| `failed` 개수가 0이 아님 | 키 값이 틀렸을 확률이 높음. 담당자에게 키를 다시 확인 |
| 결과 파일이 어디 있는지 못 찾겠음 | `--out`을 상대경로로 줬을 가능성 — 3번 `--out` 설명 참고, 절대경로로 다시 실행 |

## 8. 파이썬 코드에서 모듈로 사용하기 (개발자용)

`decrypt.py`를 CLI가 아니라 다른 파이썬 코드에서 직접 import 해서 쓸 수도 있다. 복호화 결과를
디스크에 다시 쓰지 않고 그 자리에서 바로 소비하려는 경우(예: 딥페이크 검증 파이프라인)에 쓴다.
`iter_decrypted()`(zip/폴더 전체 순회)와 `decrypt_one()`(특정 1건만 조회)을 제공한다.

```python
from decrypt import iter_decrypted, decrypt_one

# 벌크 — zip 전체를 훑어야 할 때
for name, data in iter_decrypted(zip_path, hex_key):
    img = Image.open(io.BytesIO(data))   # 원하는 라이브러리로 직접 디코딩
    run_deepfake_check(img)

# 단건 — 특정 1건만 필요할 때 (zip 전체를 순회하지 않음)
data = decrypt_one(zip_path, "255/1699999999-2233445566/selfie_255_1_1699999999-2233445566_10883022262224095.enc", hex_key)
```

## 9. 주의사항

복호화된 파일은 생체정보(얼굴 이미지)를 포함한 개인정보 원본이다. 확인이 끝나면 로컬에
남겨두지 말고 삭제한다.
