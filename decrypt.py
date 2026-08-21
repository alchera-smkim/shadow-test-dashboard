#!/usr/bin/env python3
"""
[KYC 얼굴 이미지 백업 복호화 도구]

backup_images.py 가 저장한 암호화 원본(.enc, IV(16B) || AES-CBC/PKCS5 암호문)을
복호화한다. 키는 plaintext DB_HEX_SECRET_KEY (ImgCrypto와 동일 규격, hex decode 없이
문자열의 UTF-8 바이트를 그대로 AES 키로 사용).

- [CLI 로 실행 시]
zip/폴더 전체를 복호화해 --out 경로에 파일로 저장한다.
--out에 줄 수 있는 값은 명령을 실행한 현재 위치(cwd) 기준 상대경로이거나 절대경로다.
사용 예 (CLI):
    venv\\Scripts\\python decrypt.py C:\\S3_download\\download\\2026-08-06.zip --out C:\\S3_download\\decrypted

옵션:
    zip_or_dir       (위치인자, 필수) 복호화할 대상 — .zip 파일 경로, 또는 .enc 파일들이 든 폴더 경로 (둘 다 지원)
    --out            (필수) 복호화된 파일을 저장할 경로 — cwd 기준 상대경로 또는 절대경로(위 설명 참고)
    --hex-secret-key plaintext DB_HEX_SECRET_KEY (Default: .env 의 DB_HEX_SECRET_KEY)
    --pattern        처리할 파일명 패턴 (Default: "*.enc")
    --env-file       로드할 env 파일 경로 (Default: decrypt.py 와 같은 경로에 위치한 .env)

- [모듈로 import 해서 사용 시]
iter_decrypted()/decrypt_one() 은 디스크에 아무것도 쓰지 않고 복호화된 bytes 만 돌려주므로,
파이프라인이 그 자리에서 소비하고 버리면 평문이 로컬에 남지 않는다.
사용 예 (모듈):
    from decrypt import iter_decrypted, decrypt_one
    for name, data in iter_decrypted(zip_path, hex_key):
        ...
    data = decrypt_one(zip_path, "255/1699999999-2233445566/selfie_255_1_1699999999-2233445566_10883022262224095.enc", hex_key)
"""
import argparse
import fnmatch
import os
import sys
import zipfile
from pathlib import Path
try:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import unpad
except ImportError:
    sys.exit("pycryptodome 가 필요합니다. `pip install pycryptodome` 을 먼저 실행하세요.")


# 로드할 env 파일 경로 결정 — 기본은 decrypt.py가 위치한 경로의 .env 파일로 설정
def resolve_env_file(script_dir: Path) -> Path:
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == "--env-file" and i + 1 < len(argv):
            return Path(argv[i + 1])
        if a.startswith("--env-file="):
            return Path(a.split("=", 1)[1])
    return script_dir / ".env"  # 없어도 load_dotenv 가 조용히 무시


# .pycryptodome 의 dotenv 모듈을 쓰지 않고, 의존성 없는 간단한 .env 로더 구현
def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key:
            os.environ.setdefault(key, val)


# ImgCrypto(AbstractHexCrypto) 와 동일한 복호화.
# 저장 형식: IV(16 bytes) || AES-CBC(PKCS5/PKCS7) 암호문
# 키: plaintext DB_HEX_SECRET_KEY 문자열의 UTF-8 바이트 (SecretKeySpec(bytes, "AES"))
def aes_cbc_decrypt(blob: bytes, hex_key: str) -> bytes:
    key = hex_key.encode("utf-8")
    iv, ct = blob[:16], blob[16:]
    return unpad(AES.new(key, AES.MODE_CBC, iv).decrypt(ct), AES.block_size)


# 복호화된 바이트의 매직넘버로 확장자 추정. 모르면 빈 문자열.
def detect_ext(data: bytes) -> str:
    if data[:2] == b"\xff\xd8":
        return ".jpg"
    if data[:4] == b"\x89PNG":
        return ".png"
    if data[:3] == b"GIF":
        return ".gif"
    if data[:4] == b"%PDF":
        return ".pdf"
    if data[:4] == b"PK\x03\x04":
        return ".zip"
    return ""


"""zip 안의 특정 1건만 열어 복호화한 bytes 를 반환.

zip 전체를 순회하지 않고 해당 멤버만 읽는다 — 특정 customer_id/키 1건만
필요한 단건 조회(예: 요청 단위 딥페이크 검증)에 사용.
"""
def decrypt_one(zip_path: Path, member_name: str, hex_key: str) -> bytes:
    with zipfile.ZipFile(zip_path) as zf:
        return aes_cbc_decrypt(zf.read(member_name), hex_key)


"""zip 파일 또는 .enc 파일들이 든 폴더를 순회하며 (name, decrypted_bytes) 를 yield.

디스크에 아무것도 쓰지 않는다 — 호출자가 bytes 를 받아 그 자리에서 원하는
형태(PIL/cv2/numpy)로 디코딩해 쓰고 버린다. zip/폴더 전체를 배치로 훑어야
하는 경우(예: 하루치 전체 딥페이크 재검증)에 사용.

복호화에 실패한 항목(키가 틀렸거나 손상됨)은 건너뛰지 않고
(name, exception) 튜플로 yield 해 호출자가 실패를 놓치지 않게 한다.
    """
def iter_decrypted(zip_or_dir, hex_key: str, pattern: str = "*.enc"):
    zip_or_dir = Path(zip_or_dir)
    if zip_or_dir.is_dir():
        for path in sorted(zip_or_dir.rglob(pattern)):
            enc = path.read_bytes()
            name = str(path.relative_to(zip_or_dir))
            try:
                yield name, aes_cbc_decrypt(enc, hex_key)
            except (ValueError, KeyError) as e:
                yield name, e
    else:
        with zipfile.ZipFile(zip_or_dir) as zf:
            for name in zf.namelist():
                if not fnmatch.fnmatch(name, pattern):
                    continue
                enc = zf.read(name)
                try:
                    yield name, aes_cbc_decrypt(enc, hex_key)
                except (ValueError, KeyError) as e:
                    yield name, e


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="KYC 이미지 백업(.enc) 복호화 도구",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("zip_or_dir", help="복호화할 대상: .zip 파일 경로, 또는 .enc 파일들이 든 폴더 경로")
    p.add_argument("--hex-secret-key", default=os.environ.get("DB_HEX_SECRET_KEY"),
                   help="plaintext DB_HEX_SECRET_KEY (또는 .env 의 DB_HEX_SECRET_KEY)")
    p.add_argument("--out", required=True, help="복호화된 파일을 저장할 출력 폴더")
    p.add_argument("--pattern", default="*.enc", help="처리할 파일명 패턴")
    p.add_argument("--env-file", default=None, help="로드할 env 파일 경로 (기본: 스크립트 옆 .env)")
    return p


def main() -> int:
    env_file = resolve_env_file(Path(__file__).resolve().parent)
    load_dotenv(env_file)

    args = build_arg_parser().parse_args()
    if not args.hex_secret_key:
        sys.exit("--hex-secret-key (또는 .env 의 DB_HEX_SECRET_KEY) 가 필요합니다.")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    counts = {"decrypted": 0, "failed": 0}

    for name, result in iter_decrypted(args.zip_or_dir, args.hex_secret_key, args.pattern):
        if isinstance(result, Exception):
            counts["failed"] += 1
            print(f"  [fail] {name} — 복호화 실패: {result}", file=sys.stderr)
            continue
        rel = Path(name)
        stem = rel.name[:-4] if rel.name.endswith(".enc") else rel.name

        ext = detect_ext(result)
        if ext and stem.lower().endswith(ext):
            ext = ""
        dest_dir = out / rel.parent
        dest_dir.mkdir(parents=True, exist_ok=True)

        (dest_dir / f"{stem}{ext}").write_bytes(result)

        counts["decrypted"] += 1

    print("\n=== 요약 ===")
    for k, v in counts.items():
        print(f"  {k}: {v}")
    print(f"  저장 위치: {out}")
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

