#!/usr/bin/env python3
"""
AIS-389 — KYC 얼굴 이미지 백업 복호화 도구

backup_images.py 가 저장한 암호화 원본(.enc, IV(16B) || AES-CBC/PKCS5 암호문)을
복호화한다. 키는 plaintext DB_HEX_SECRET_KEY (ImgCrypto와 동일 규격, hex decode 없이
문자열의 UTF-8 바이트를 그대로 AES 키로 사용).

CLI 로 실행하면 zip/폴더 전체를 복호화해 --out 에 파일로 저장한다(사람이 눈으로
확인할 때 용도). 다른 파이썬 코드(예: 딥페이크 검증 파이프라인)에서 모듈로
import 해서 쓸 수도 있다 — iter_decrypted()/decrypt_one() 은 디스크에 아무것도
쓰지 않고 복호화된 bytes 만 돌려주므로, 파이프라인이 그 자리에서 소비하고 버리면
평문이 로컬에 남지 않는다.

    from decrypt import iter_decrypted, decrypt_one
    for name, data in iter_decrypted(zip_path, hex_key):
        ...
    data = decrypt_one(zip_path, "255/selfie/255_1_10883022262224095.enc", hex_key)

사용 예 (CLI):
    venv\\Scripts\\python decrypt.py C:\\S3_download\\download\\2026-08-06.zip --out C:\\S3_download\\decrypted
"""
import argparse
# argparse: CLI 인자를 정의하고 파싱하는 표준 라이브러리.
# `--out`, `--hex-secret-key` 같은 옵션들을 여기서 다 처리한다 (build_arg_parser 함수 참고).
import fnmatch
# fnmatch: 쉘에서 쓰는 와일드카드 패턴("*.enc" 같은)으로 문자열이 매칭되는지 검사하는 표준 라이브러리.
# 정규표현식(re)보다 훨씬 단순한 문법이라, "확장자만 걸러내기" 같은 간단한 용도엔 이걸 쓴다.
import os
# os: 환경변수를 읽는 os.environ 이 핵심. .env 파일 값도 결국 os.environ 에 집어넣어서 쓴다.
import sys
# sys: 프로그램 종료(sys.exit), 표준에러 출력(sys.stderr), CLI 인자 원본 리스트(sys.argv) 등에 씀.
import zipfile
# zipfile: zip 압축파일을 열고 그 안의 파일 목록을 읽거나 내용을 꺼내는 표준 라이브러리.
from pathlib import Path
# pathlib.Path: 파일 경로를 문자열이 아니라 "객체"로 다루는 최신 방식.
# 예: Path("a") / "b" 는 "a/b" 문자열을 만드는 것과 같은 효과이지만,
#     OS(윈도우 \\ vs 맥/리눅스 /)에 맞게 알아서 구분자를 처리해준다.

try:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import unpad
except ImportError:
    sys.exit("pycryptodome 가 필요합니다. `pip install pycryptodome` 을 먼저 실행하세요.")
# try/except ImportError 패턴:
#   import 는 해당 라이브러리가 설치되어 있지 않으면 ImportError 를 던진다.
#   여기서는 그걸 잡아서(catch) "설치가 안 됐다"는 알아보기 쉬운 한글 메시지로 바꿔서 종료한다.
#
# Crypto.Cipher.AES     — pycryptodome 이 제공하는 AES 암복호화 클래스. AES.new(key, mode, iv) 로
#                         복호화기 객체를 만들고 .decrypt(암호문) 을 호출한다.
# Crypto.Util.Padding.unpad — PKCS5/PKCS7 패딩을 제거하는 함수. AES-CBC는 블록(16바이트) 단위로만
#                         동작해서, 암호화할 때 원본 끝에 패딩(채움 바이트)을 덧붙였는데,
#                         복호화 후엔 그 패딩을 다시 떼어내야 원본 그대로가 나온다.


def resolve_env_file(script_dir: Path) -> Path:
    """로드할 env 파일 경로 결정 — 기본은 스크립트 옆의 .env."""
    # 함수 시그니처의 `script_dir: Path` 와 `-> Path` 는 "타입 힌트(type hint)".
    # 파이썬은 이걸 강제로 검사하지 않지만(주석처럼 사람이 읽기 위한 용도),
    # IDE 가 자동완성/에러표시를 해주는 데 쓰인다. 실제 실행에는 영향 없음.
    argv = sys.argv[1:]
    # sys.argv 는 프로그램 실행 시 넘어온 전체 인자 리스트. sys.argv[0] 은 스크립트 파일명 자신이라
    # [1:] 로 그걸 빼고 "사용자가 실제로 입력한 인자들"만 가져온다.
    for i, a in enumerate(argv):
        # enumerate(리스트) — 리스트를 순회하면서 (인덱스, 값) 쌍을 동시에 준다.
        if a == "--env-file" and i + 1 < len(argv):
            # "--env-file /path/to/.env" 처럼 옵션과 값이 공백으로 분리된 형태를 처리.
            # i + 1 < len(argv) 는 "다음 인덱스가 리스트 범위 안에 있는지" 안전하게 확인
            # (--env-file 이 맨 마지막 인자라서 값이 없는 경우를 방지).
            return Path(argv[i + 1])
        if a.startswith("--env-file="):
            # "--env-file=/path/to/.env" 처럼 = 로 붙은 형태를 처리.
            return Path(a.split("=", 1)[1])
            # str.split("=", 1) — "=" 기준으로 딱 1번만 나눔(maxsplit=1). [1] 은 오른쪽 부분.
    return script_dir / ".env"  # 없어도 load_dotenv 가 조용히 무시


def load_dotenv(path: Path) -> None:
    """의존성 없는 간단한 .env 로더. 이미 설정된 실제 환경변수가 우선(setdefault)."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        # Path.read_text() — 파일 전체를 문자열로 한 번에 읽는다. .splitlines() 로 줄 단위로 쪼갬
        # (파일 끝에 개행이 있어도 없어도 마지막에 빈 줄이 안 생기는 게 .split("\n") 과의 차이).
        line = raw.strip()
        # str.strip() — 문자열 앞뒤의 공백/개행 문자를 제거.
        if not line or line.startswith("#") or "=" not in line:
            continue
            # 빈 줄, "#" 로 시작하는 주석 줄, "=" 가 없는 줄(KEY=VALUE 형식이 아님)은 건너뜀.
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
            # 값이 "..." 나 '...' 로 양쪽이 같은 인용부호로 감싸져 있으면 그 껍데기를 벗겨냄.
            # 예: DB_HEX_SECRET_KEY="abc123" → abc123 (따옴표 없이 값만).
        if key:
            os.environ.setdefault(key, val)
            # os.environ.setdefault(key, val) — key 가 이미 환경변수에 있으면 건드리지 않고,
            # 없을 때만 val 로 새로 설정. 그래서 "실제 OS 환경변수가 .env 파일보다 우선"이 성립한다.


def aes_cbc_decrypt(blob: bytes, hex_key: str) -> bytes:
    """ImgCrypto(AbstractHexCrypto) 와 동일한 복호화.

    저장 형식: IV(16 bytes) || AES-CBC(PKCS5/PKCS7) 암호문
    키: plaintext DB_HEX_SECRET_KEY 문자열의 UTF-8 바이트 (SecretKeySpec(bytes, "AES"))
    """
    key = hex_key.encode("utf-8")
    # str.encode("utf-8") — 문자열을 바이트로 변환. AES 는 바이트를 다루는 알고리즘이라
    # 키도 반드시 bytes 여야 한다("hex_key" 라는 이름이지만 실제로는 16진수 문자열이 아니라
    # 그 문자열 자체의 UTF-8 바이트를 그대로 키로 쓴다 — Java 쪽 SecretKeySpec 과 짝을 맞춘 규격).
    iv, ct = blob[:16], blob[16:]
    # bytes 슬라이싱: blob 의 앞 16바이트는 IV(초기화 벡터), 그 뒤 나머지는 실제 암호문(ct).
    # backup_images.py 가 다운로드한 S3 객체를 그대로 저장하기 때문에, 이 blob 은 곧
    # zip 안의 .enc 파일 내용 전체(IV + 암호문)와 같다.
    return unpad(AES.new(key, AES.MODE_CBC, iv).decrypt(ct), AES.block_size)
    # AES.new(key, AES.MODE_CBC, iv) — CBC 모드의 AES 복호화기 객체를 생성.
    #   CBC(Cipher Block Chaining) 모드는 블록마다 이전 블록의 결과를 섞어 암호화하는 방식이라
    #   맨 처음 블록에 섞을 "시작값"이 필요한데, 그게 바로 iv(초기화 벡터)다.
    # .decrypt(ct) — 암호문(ct)을 복호화. 결과는 패딩이 아직 붙어있는 원본 바이트.
    # unpad(결과, AES.block_size) — PKCS5/PKCS7 패딩을 제거해 진짜 원본 바이트만 남김.
    #   AES.block_size 는 16(바이트) — AES 블록 크기가 항상 16바이트라서 패딩 길이 계산에 필요.


def detect_ext(data: bytes) -> str:
    """복호화된 바이트의 매직넘버로 확장자 추정. 모르면 빈 문자열."""
    # "매직넘버(magic number)" = 파일 형식마다 맨 앞 몇 바이트에 정해진 고유 시그니처가 있다는 것.
    # 확장자 없이 바이트만 있을 때 이 시그니처로 원래 파일 형식을 추측할 수 있다.
    if data[:2] == b"\xff\xd8":
        return ".jpg"
        # JPEG 파일은 항상 0xFF 0xD8 로 시작(JPEG 스펙의 SOI, Start Of Image 마커).
    if data[:4] == b"\x89PNG":
        return ".png"
        # PNG 파일은 항상 0x89 'P' 'N' 'G' 로 시작.
    if data[:3] == b"GIF":
        return ".gif"
    if data[:4] == b"%PDF":
        return ".pdf"
    if data[:4] == b"PK\x03\x04":
        return ".zip"
        # zip(및 zip 기반 포맷들)은 "PK" 로 시작 — 원래 만든 사람 Phil Katz 이름의 이니셜.
    return ""


def decrypt_one(zip_path: Path, member_name: str, hex_key: str) -> bytes:
    """zip 안의 특정 1건만 열어 복호화한 bytes 를 반환.

    zip 전체를 순회하지 않고 해당 멤버만 읽는다 — 특정 customer_id/키 1건만
    필요한 단건 조회(예: 요청 단위 딥페이크 검증)에 사용.
    """
    with zipfile.ZipFile(zip_path) as zf:
        # with 문 — 블록이 끝나면(정상 종료든 예외든) zf.close() 를 자동으로 호출해주는 문법.
        # 파일 핸들을 직접 열고 닫는 걸 매번 try/finally 로 쓰는 대신 이렇게 간결하게 처리한다.
        return aes_cbc_decrypt(zf.read(member_name), hex_key)
        # ZipFile.read(이름) — zip 안에서 그 이름의 파일 하나만 압축 해제해 bytes(IV+암호문)로 반환.
        # zip 전체를 메모리에 다 올리지 않고 해당 멤버만 골라 읽을 수 있어서 단건 조회에 적합.
        # 그 bytes 를 곧바로 aes_cbc_decrypt 에 넘겨 복호화된 평문 bytes 를 반환한다.


def iter_decrypted(zip_or_dir, hex_key: str, pattern: str = "*.enc"):
    """zip 또는 --no-archive 폴더를 순회하며 (name, decrypted_bytes) 를 yield.

    디스크에 아무것도 쓰지 않는다 — 호출자가 bytes 를 받아 그 자리에서 원하는
    형태(PIL/cv2/numpy)로 디코딩해 쓰고 버린다. zip/폴더 전체를 배치로 훑어야
    하는 경우(예: 하루치 전체 딥페이크 재검증)에 사용.

    복호화에 실패한 항목(키가 틀렸거나 손상됨)은 건너뛰지 않고
    (name, exception) 튜플로 yield 해 호출자가 실패를 놓치지 않게 한다.
    """
    # 함수 안에 `yield` 가 있으면 이 함수는 "제너레이터(generator)"가 된다.
    # 일반 함수는 호출하면 바로 전체가 실행되고 결과 하나를 return 하지만,
    # 제너레이터는 호출해도 아무 코드도 실행되지 않고, for 문 등으로 하나씩 값을 꺼낼 때마다
    # yield 지점까지만 실행되고 멈춘다(다음 값을 요청하면 그 지점부터 이어서 실행).
    # 그래서 zip 안에 파일이 10만 개여도, 한 번에 다 메모리에 안 올리고 하나씩만 들고 있으면 된다.
    zip_or_dir = Path(zip_or_dir)
    if zip_or_dir.is_dir():
        # Path.is_dir() — 그 경로가 폴더인지 검사(True/False). backup_images.py 가
        # --no-archive 옵션으로 zip 대신 평범한 폴더에 저장했을 수도 있어서 두 경우를 다 처리.
        for path in sorted(zip_or_dir.rglob(pattern)):
            # Path.rglob(패턴) — 그 폴더 아래를 재귀적으로(하위 폴더까지 전부) 뒤져서
            # 패턴(예: "*.enc")에 맞는 파일들을 찾아준다("r" = recursive).
            # sorted() 로 감싸서 실행할 때마다 항상 같은 순서로 처리되게 함(파일시스템이 주는
            # 순서는 OS/디스크에 따라 달라질 수 있어서, 정렬해두면 결과 재현이 쉬워짐).
            enc = path.read_bytes()
            # Path.read_bytes() — 파일 내용을 통째로 bytes 로 읽음(텍스트 디코딩 없이 원본 그대로).
            name = str(path.relative_to(zip_or_dir))
            # Path.relative_to(기준경로) — 절대/긴 경로에서 "기준경로 기준 상대경로"만 뽑아냄.
            # 예: path 가 ".../download/2026-08-06/selfie/abc.enc" 이고 zip_or_dir 가
            #     ".../download/2026-08-06" 이면 결과는 "selfie/abc.enc".
            # zip 파일 안 멤버 이름("selfie/abc.enc")과 형식을 통일해서, 호출자가 zip이든
            # 폴더든 신경 안 쓰고 같은 방식으로 name 을 다루게 하기 위함.
            try:
                yield name, aes_cbc_decrypt(enc, hex_key)
            except (ValueError, KeyError) as e:
                yield name, e
                # 복호화 실패(키가 틀려서 패딩이 안 맞는 경우 등)는 예외를 잡아서
                # 예외 객체 자체를 결과값처럼 yield 한다. 호출자는 isinstance(result, Exception)
                # 으로 성공/실패를 구분할 수 있다 — 실패한 1건 때문에 전체 순회가 멈추지 않게 함.
    else:
        with zipfile.ZipFile(zip_or_dir) as zf:
            for name in zf.namelist():
                # ZipFile.namelist() — zip 안에 들어있는 모든 파일(멤버)의 이름 목록.
                if not fnmatch.fnmatch(name, pattern):
                    continue
                    # fnmatch.fnmatch(문자열, 패턴) — 와일드카드 패턴 매칭. "*.enc" 패턴이면
                    # ".enc" 로 끝나는 이름만 True. 매칭 안 되는 파일(예: 감사로그 CSV)은 건너뜀.
                enc = zf.read(name)
                try:
                    yield name, aes_cbc_decrypt(enc, hex_key)
                except (ValueError, KeyError) as e:
                    yield name, e


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="KYC 이미지 백업(.enc) 복호화 도구",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        # ArgumentDefaultsHelpFormatter — `--help` 출력 시 각 옵션의 기본값을 자동으로 같이 보여줌.
    )
    p.add_argument("zip_or_dir", help="복호화할 대상: {날짜}.zip 경로 또는 --no-archive 로 받은 {날짜}/ 폴더 경로")
    # 이름 앞에 "--" 가 없는 인자 = "위치 인자(positional argument)". 순서대로 반드시 채워야 하는 값.
    p.add_argument("--hex-secret-key", default=os.environ.get("DB_HEX_SECRET_KEY"),
                   help="plaintext DB_HEX_SECRET_KEY (또는 .env 의 DB_HEX_SECRET_KEY)")
    # default=os.environ.get(...) — CLI 로 안 주면 환경변수(.env 로드 후 채워짐)에서 가져오고,
    # 환경변수도 없으면 None. os.environ.get 은 dict.get 처럼 키가 없어도 에러 없이 None 반환.
    p.add_argument("--out", required=True, help="복호화된 파일을 저장할 출력 폴더")
    # required=True — 이 옵션은 CLI 인자에 반드시 포함돼야 하고, 안 주면 argparse 가 알아서
    # 에러 메시지를 출력하고 종료해준다.
    p.add_argument("--pattern", default="*.enc", help="처리할 파일명 패턴")
    p.add_argument("--env-file", default=None, help="로드할 env 파일 경로 (기본: 스크립트 옆 .env)")
    return p


def main() -> int:
    env_file = resolve_env_file(Path(__file__).resolve().parent)
    # __file__ — 현재 실행 중인 이 파이썬 파일의 경로(문자열). Path(__file__).resolve() 는
    # 상대경로일 수도 있는 걸 절대경로로 확정. .parent 는 그 파일이 들어있는 폴더.
    load_dotenv(env_file)

    args = build_arg_parser().parse_args()
    # ArgumentParser.parse_args() — sys.argv 를 실제로 파싱해서, 각 옵션값을 속성으로 가진
    # 객체(Namespace)를 반환. 이후 args.out, args.hex_secret_key 처럼 점(.) 으로 접근한다.
    if not args.hex_secret_key:
        sys.exit("--hex-secret-key (또는 .env 의 DB_HEX_SECRET_KEY) 가 필요합니다.")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    # Path.mkdir(parents=True, exist_ok=True) — 폴더를 생성.
    #   parents=True: 중간에 없는 상위 폴더들도 한꺼번에 다 만듦(예: a/b/c 에서 a, b 가 없어도 됨).
    #   exist_ok=True: 이미 그 폴더가 있어도 에러 안 내고 그냥 넘어감.

    counts = {"decrypted": 0, "failed": 0}
    # 성공/실패 건수를 누적할 딕셔너리. 마지막에 요약 출력할 때 씀.
    for name, result in iter_decrypted(args.zip_or_dir, args.hex_secret_key, args.pattern):
        if isinstance(result, Exception):
            # isinstance(값, 타입) — 그 값이 해당 타입(또는 그 하위타입)인지 검사.
            # iter_decrypted 가 실패 시 예외 객체 자체를 yield 하기로 했으므로, 여기서
            # "이게 성공한 bytes 냐 실패한 Exception 이냐"를 구분하는 지점이다.
            counts["failed"] += 1
            print(f"  [fail] {name} — 복호화 실패: {result}", file=sys.stderr)
            # file=sys.stderr — print 결과를 표준출력(stdout) 대신 표준에러(stderr)로 보냄.
            # 정상 로그와 에러 로그를 스트림 단위로 분리해두면, 쉘에서 `2>` 로 에러만 따로
            # 리다이렉트하거나 걸러볼 수 있어서 편하다.
            continue
        rel = Path(name)
        # 멤버 이름을 Path 로 감싸 "안에 있던 상대경로를 그대로 재현"한다.
        # 깊이를 가정하지 않으므로 구/신 구조를 모두 처리한다:
        #   "255/selfie/abc.enc" (현재)  → rel.parent="255/selfie", rel.name="abc.enc"
        #   "selfie/abc.enc"     (구버전) → rel.parent="selfie",     rel.name="abc.enc"
        #   "abc.enc"            (평탄)   → rel.parent=".",          rel.name="abc.enc"
        stem = rel.name[:-4] if rel.name.endswith(".enc") else rel.name
        # str.endswith(".enc") — 문자열이 ".enc" 로 끝나는지 검사.
        # rel.name[:-4] — 슬라이싱으로 맨 뒤 4글자(".enc")를 잘라냄. 즉 확장자 제거.
        ext = detect_ext(result)
        dest_dir = out / rel.parent
        # rel.parent 가 Path(".") 이면 out / "." == out 이라 슬래시 없는 이름도 그대로 동작한다.
        dest_dir.mkdir(parents=True, exist_ok=True)
        # parents=True — "255/selfie" 처럼 중간 폴더가 여러 단계여도 한 번에 다 만든다.
        (dest_dir / f"{stem}{ext}").write_bytes(result)
        # Path.write_bytes(bytes) — bytes 를 그대로 파일에 쓴다(open(..., "wb").write(...) 와 동일 효과를
        # 한 줄로 처리). 복호화된 원본 이미지가 여기서 실제로 디스크에 저장되는 지점.
        counts["decrypted"] += 1

    print("\n=== 요약 ===")
    for k, v in counts.items():
        # dict.items() — 딕셔너리를 (키, 값) 쌍으로 순회. 여기서는 "decrypted": 3, "failed": 1 같은 걸
        # "  decrypted: 3" 형태로 한 줄씩 출력.
        print(f"  {k}: {v}")
    print(f"  저장 위치: {out}")
    return 1 if counts["failed"] else 0
    # 실패가 하나라도 있으면(counts["failed"] 가 0보다 크면 truthy) 종료코드 1(비정상),
    # 전부 성공했으면(0은 falsy) 종료코드 0(정상)을 반환. 쉘 스크립트에서 `$?` 로 성공 여부 판단 가능.


if __name__ == "__main__":
    # 이 파일이 "직접 실행"될 때만(다른 파일에서 import 될 때는 아님) True가 되는 파이썬의 관용구.
    # decrypt.py 를 CLI로 실행하면 이 블록이 돌지만, 다른 코드가
    # `from decrypt import iter_decrypted` 로 가져다 쓸 때는 이 블록이 실행되지 않는다.
    raise SystemExit(main())
    # main() 의 반환값(0 또는 1)을 그대로 프로세스 종료코드로 사용.
    # sys.exit(main()) 과 동일한 효과이며, raise 문 형태로 쓴 것뿐.
