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
    data = decrypt_one(zip_path, "selfie/1234_abcd.jpg.enc", hex_key)

사용 예 (CLI):
    venv\\Scripts\\python decrypt.py C:\\S3_download\\download\\2026-08-06.zip --out C:\\S3_download\\decrypted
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


def resolve_env_file(script_dir: Path) -> Path:
    """로드할 env 파일 경로 결정 — 기본은 스크립트 옆의 .env."""
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == "--env-file" and i + 1 < len(argv):
            return Path(argv[i + 1])
        if a.startswith("--env-file="):
            return Path(a.split("=", 1)[1])
    return script_dir / ".env"


def load_dotenv(path: Path) -> None:
    """의존성 없는 간단한 .env 로더. 이미 설정된 실제 환경변수가 우선(setdefault)."""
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


def aes_cbc_decrypt(blob: bytes, hex_key: str) -> bytes:
    """ImgCrypto(AbstractHexCrypto) 와 동일한 복호화.

    저장 형식: IV(16 bytes) || AES-CBC(PKCS5/PKCS7) 암호문
    키: plaintext DB_HEX_SECRET_KEY 문자열의 UTF-8 바이트 (SecretKeySpec(bytes, "AES"))
    """
    key = hex_key.encode("utf-8")
    iv, ct = blob[:16], blob[16:]
    return unpad(AES.new(key, AES.MODE_CBC, iv).decrypt(ct), AES.block_size)


def detect_ext(data: bytes) -> str:
    """복호화된 바이트의 매직넘버로 확장자 추정. 모르면 빈 문자열."""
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


def decrypt_one(zip_path: Path, member_name: str, hex_key: str) -> bytes:
    """zip 안의 특정 1건만 열어 복호화한 bytes 를 반환.

    zip 전체를 순회하지 않고 해당 멤버만 읽는다 — 특정 customer_id/키 1건만
    필요한 단건 조회(예: 요청 단위 딥페이크 검증)에 사용.
    """
    with zipfile.ZipFile(zip_path) as zf:
        return aes_cbc_decrypt(zf.read(member_name), hex_key)


def iter_decrypted(zip_or_dir, hex_key: str, pattern: str = "*.enc"):
    """zip 또는 --no-archive 폴더를 순회하며 (name, decrypted_bytes) 를 yield.

    디스크에 아무것도 쓰지 않는다 — 호출자가 bytes 를 받아 그 자리에서 원하는
    형태(PIL/cv2/numpy)로 디코딩해 쓰고 버린다. zip/폴더 전체를 배치로 훑어야
    하는 경우(예: 하루치 전체 딥페이크 재검증)에 사용.

    복호화에 실패한 항목(키가 틀렸거나 손상됨)은 건너뛰지 않고
    (name, exception) 튜플로 yield 해 호출자가 실패를 놓치지 않게 한다.
    """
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
    p.add_argument("zip_or_dir", help="복호화할 대상: {날짜}.zip 경로 또는 --no-archive 로 받은 {날짜}/ 폴더 경로")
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
        prefix, base = name.split("/", 1) if "/" in name else ("", name)
        stem = base[:-4] if base.endswith(".enc") else base
        ext = detect_ext(result)
        dest_dir = out / prefix if prefix else out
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
