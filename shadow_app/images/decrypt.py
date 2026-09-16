#!/usr/bin/env python3
"""KYC 이미지 백업의 legacy AES-CBC 및 AES-GCM v1 복호화 도구.
설치, 키 설정 및 사용법은 README.md의 복호화 도구 섹션을 참고한다."""
import argparse
import fnmatch
import os
import sys
import zipfile
import base64
import binascii
from pathlib import Path
try:
    from dotenv import load_dotenv
except ImportError:
    sys.exit("python-dotenv 가 필요합니다. `python -m pip install -r requirements.txt` 를 먼저 실행하세요.")
try:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import unpad
except ImportError:
    sys.exit("pycryptodome 가 필요합니다. `pip install pycryptodome` 을 먼저 실행하세요.")


def decrypt_image(blob: bytes, legacy_decrypt_key: str) -> bytes:
    if blob.startswith(AES_GCM_V1_MARKER):
        storage_gcm_v1_key = os.environ.get("STORAGE_GCM_V1_KEY")
        if not storage_gcm_v1_key:
            raise ValueError("AES-GCM 이미지 복호화에는 .env의 STORAGE_GCM_V1_KEY가 필요합니다.")
        return aes_gcm_decrypt(blob, storage_gcm_v1_key)
    if not legacy_decrypt_key:
        raise ValueError("AES-CBC 이미지 복호화에는 DB_HEX_SECRET_KEY가 필요합니다.")
    return aes_cbc_decrypt(blob, legacy_decrypt_key)


AES_GCM_V1_MARKER = b"{aes-gcm-v1}"
GCM_NONCE_BYTES = 12
GCM_TAG_BYTES = 16

# AES-GCM v1 envelope을 검증하고 복호화한다.
def aes_gcm_decrypt(blob: bytes, encoded_key: str) -> bytes:
    if not blob.startswith(AES_GCM_V1_MARKER):
        raise ValueError("AES-GCM v1 marker가 없습니다.")

    try:
        key = base64.b64decode(encoded_key, validate=True)
    except (ValueError, binascii.Error) as e:
        raise ValueError("STORAGE_GCM_V1_KEY는 Base64 형식이어야 합니다.") \
            from e

    if len(key) != 32:
        raise ValueError("STORAGE_GCM_V1_KEY를 Base64 decode한 결과가 32바이트여야 합니다.")

    payload = blob[len(AES_GCM_V1_MARKER):]

    if len(payload) < GCM_NONCE_BYTES + GCM_TAG_BYTES:
        raise ValueError("AES-GCM 암호문 형식이 올바르지 않습니다.")

    nonce = payload[:GCM_NONCE_BYTES]
    ciphertext = payload[GCM_NONCE_BYTES:-GCM_TAG_BYTES]
    tag = payload[-GCM_TAG_BYTES:]

    cipher = AES.new(key, AES.MODE_GCM, nonce=nonce, mac_len=GCM_TAG_BYTES)

    # Java 저장 포맷과 동일하게 marker를 AAD로 검증한다.
    cipher.update(AES_GCM_V1_MARKER)

    return cipher.decrypt_and_verify(ciphertext, tag)


# 기존 AES-CBC 이미지를 복호화한다.
def aes_cbc_decrypt(blob: bytes, legacy_decrypt_key: str) -> bytes:
    key = legacy_decrypt_key.encode("utf-8")
    iv, ct = blob[:16], blob[16:]
    return unpad(AES.new(key, AES.MODE_CBC, iv).decrypt(ct), AES.block_size)


# 기본 env 파일은 프로젝트 루트의 .env다.
def resolve_env_file(script_dir: Path) -> Path:
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == "--env-file" and i + 1 < len(argv):
            return Path(argv[i + 1])
        if a.startswith("--env-file="):
            return Path(a.split("=", 1)[1])
    return script_dir.parents[1] / ".env"


# 복호화된 바이트의 매직넘버로 확장자를 추정한다.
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


def decrypt_one_image(zip_path: Path, member_name: str, legacy_decrypt_key: str) -> bytes:
    """ZIP 내부 이미지 한 건을 읽어 복호화된 bytes를 반환한다."""
    with zipfile.ZipFile(zip_path) as zf:
        encrypted = zf.read(member_name)
        return decrypt_image(encrypted, legacy_decrypt_key)


def iter_decrypted_images(zip_or_dir, legacy_decrypt_key: str, pattern: str = "*.enc"):
    """ZIP 또는 폴더를 순회하며 파일명과 복호화 결과 또는 예외를 반환한다."""
    zip_or_dir = Path(zip_or_dir)

    if zip_or_dir.is_dir():
        for path in sorted(zip_or_dir.rglob(pattern)):
            enc = path.read_bytes()
            name = str(path.relative_to(zip_or_dir))

            try:
                yield name, decrypt_image(enc, legacy_decrypt_key)
            except (ValueError, KeyError) as e:
                yield name, e
    else:
        with zipfile.ZipFile(zip_or_dir) as zf:
            for name in zf.namelist():
                if not fnmatch.fnmatch(name, pattern):
                    continue

                enc = zf.read(name)

                try:
                    yield name, decrypt_image(enc, legacy_decrypt_key)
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
    p.add_argument("--env-file", default=None, help="로드할 env 파일 경로 (기본: 프로젝트 루트의 .env)")
    return p


def main() -> int:
    env_file = resolve_env_file(Path(__file__).resolve().parent)
    load_dotenv(env_file, override=False, interpolate=False)

    args = build_arg_parser().parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    counts = {"decrypted": 0, "failed": 0}

    for name, result in iter_decrypted_images(args.zip_or_dir, args.hex_secret_key or "", args.pattern):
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
