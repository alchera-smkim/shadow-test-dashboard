#!/usr/bin/env python3
"""
EKYC-1107 — KYC 얼굴 이미지 백업 (독립 실행 스크립트)

S3(useb-kyc-files-prd)의 eKYC 얼굴 이미지(id_crop / selfie / liveness)를 lifecycle 삭제
전에 내려받는다. 객체는 ImgCrypto(AES/CBC/PKCS5, IV 앞 16바이트)로 암호화되어 있으므로
plaintext DB_HEX_SECRET_KEY 로 복호화하여 저장한다.

기본은 한 번 실행하고 끝나는 배치이고, --schedule 을 주면 매일 그 시각에 실행하며 상주한다.
상주 모드는 Docker 컨테이너로 띄우는 것을 전제로 한다. 자세한 내용은 README.md 참고.
프로젝트 Java 빌드와 무관한 독립 도구이고, DB는 안 쓰고 S3만 사용한다.

설정은 스크립트 옆의 .env 에서 자동 로드된다(실제 OS 환경변수가 있으면 그쪽이 우선,
CLI 인자를 주면 그보다도 우선).

⚠️  개인정보 주의: 복호화된 얼굴 생체정보(민감정보) 평문이 저장된다.
    id_card(신분증 원본, 주민등록번호 포함)는 목적 초과라 기본 대상에서 제외한다.

사용 예 (Windows, C:\\S3_download\\tool 에서):
    venv\\Scripts\\python backup_images.py                    # .env 의 PREFIXES 전량
    venv\\Scripts\\python backup_images.py --prefixes selfie  # 특정 prefix 만
    venv\\Scripts\\python backup_images.py --limit 5          # 소량 테스트
    venv\\Scripts\\python backup_images.py --dry-run          # 대상만 나열(저장 안 함)
    venv\\Scripts\\python backup_images.py --schedule 03:00   # 매일 03:00 에 실행하며 상주
"""
import argparse
import csv
import logging
import os
import re
import shutil
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import boto3
    from botocore.exceptions import ClientError
except ImportError:
    sys.exit("boto3 가 필요합니다. `pip install -r requirements.txt` 를 먼저 실행하세요.")

try:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import unpad
except ImportError:
    sys.exit("pycryptodome 가 필요합니다. `pip install -r requirements.txt` 를 먼저 실행하세요.")


# 기본 대상: 얼굴류만. id_card(신분증 원본)는 목적 초과·용량 커서 제외.
DEFAULT_PREFIXES = ["id_crop", "selfie", "liveness"]
EXPIRED_SENTINEL = "EXPIRED"  # ExpiredValue.VALUE — 만료 처리된 URL 값

# 파기 대상 이름 앞머리: '{YYYY-MM-DD}.zip', '{YYYY-MM-DD}_manifest_*.csv', '{YYYY-MM-DD}/'
RUN_TAG_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


def resolve_env_file(script_dir: Path) -> Path:
    """로드할 env 파일 경로 결정 — 기본은 스크립트 옆의 .env.
    (argparse 기본값을 채우기 전에 호출돼야 해서 sys.argv 를 직접 pre-scan 한다.)
    """
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == "--env-file" and i + 1 < len(argv):
            return Path(argv[i + 1])
        if a.startswith("--env-file="):
            return Path(a.split("=", 1)[1])
    return script_dir / ".env"  # 없어도 load_dotenv 가 조용히 무시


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


def parse_customer_id(key: str) -> str:
    """object key basename '{customerId}_{userId}_{nano}.ext' 에서 customerId 추출."""
    basename = key.rsplit("/", 1)[-1]
    head = basename.split("_", 1)[0]
    return head if head.isdigit() else "unknown"


def parse_date(value):
    """YYYY-MM-DD 또는 ISO-8601 을 tz-aware(UTC) datetime 으로. (Python 3.6 호환)"""
    if value is None:
        return None
    v = value.strip()
    # 3.6 은 datetime.fromisoformat 이 없어 strptime 여러 포맷으로 시도.
    # (3.6 %z 는 '+0900' 형식만 허용 — '+09:00' 이면 콜론 제거)
    tz_fixed = v
    if len(v) >= 6 and v[-3] == ":" and v[-6] in "+-":
        tz_fixed = v[:-3] + v[-2:]
    for candidate in (tz_fixed, v):
        for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(candidate, fmt)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt
            except ValueError:
                continue
    raise ValueError("날짜 형식 인식 불가: %s (예: 2026-07-01 또는 2026-07-01T00:00:00+09:00)" % value)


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


def dest_dir_for(out: Path, cid: str, prefix: str) -> Path:
    """항상 {prefix} 로만 저장(평탄화). cid 는 manifest 기록용으로만 사용."""
    return out / prefix


def purge_expired(out: Path, retention_days: int, dry_run: bool) -> int:
    """보관기간 지난 산출물 파기 (개인정보 최소보관). 반환: 파기한 항목 수.

    기준은 파일 mtime 이 아니라 **이름의 날짜**다 — zip 은 같은 날 재실행 시 append 되어
    mtime 이 갱신되므로 수집일과 어긋난다.

    날짜 이름이 아닌 것은 건드리지 않는다:
      - .downloaded_keys.txt (인덱스) — 지우면 전량 재다운로드가 된다
      - 커스텀 --run-tag 산출물 — 보관기간을 판단할 근거가 없다
    """
    cutoff = (datetime.now() - timedelta(days=retention_days)).date()
    removed = 0
    for p in sorted(out.iterdir()):
        m = RUN_TAG_DATE.match(p.name)
        if not m:
            continue
        try:
            tag_date = datetime.strptime(m.group(1), "%Y-%m-%d").date()
        except ValueError:
            continue
        if tag_date >= cutoff:
            continue

        if dry_run:
            print(f"  [retention] {p.name} — 삭제 대상 (dry-run, 실제로 안 지움)")
            removed += 1
            continue
        try:
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
            print(f"  [retention] {p.name} — 삭제됨")
            removed += 1
        except OSError as e:
            print(f"  [retention] {p.name} — 삭제 실패: {e}", file=sys.stderr)
    return removed


def env_int(name: str, default: int) -> int:
    """정수 환경변수 읽기 — 값이 이상하면 조용히 넘기지 않고 바로 죽인다."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        sys.exit(f"{name} 는 정수여야 합니다: {raw}")


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="KYC 이미지 S3 백업/복호화 스크립트",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--bucket", default=os.environ.get("AWS_BUCKET_NAME"), help="S3 버킷명")
    p.add_argument("--aws-region", default=os.environ.get("AWS_REGION"), help="AWS 리전")
    p.add_argument("--aws-access-key", default=os.environ.get("AWS_ACCESS_KEY"),
                   help="AWS access key (미지정 시 기본 자격증명 체인/instance role 사용)")
    p.add_argument("--aws-secret-key", default=os.environ.get("AWS_SECRET_KEY"),
                   help="AWS secret key")
    p.add_argument("--hex-secret-key", default=os.environ.get("DB_HEX_SECRET_KEY"),
                   help="plaintext DB_HEX_SECRET_KEY (이미지 복호화 키). --keep-encrypted 시 불필요")
    p.add_argument("--prefixes", default=os.environ.get("PREFIXES", ",".join(DEFAULT_PREFIXES)),
                   help="쉼표구분 prefix 목록")
    # 기본값을 두지 않는다 — 안 정해졌는데 './out' 같은 데로 조용히 쌓이면
    # 생체정보가 엉뚱한 곳에 저장된 걸 아무도 모른 채 지나간다. main() 에서 없으면 죽인다.
    p.add_argument("--out", default=os.environ.get("OUT_DIR"), help="저장 루트 경로")
    p.add_argument("--since", default=None, help="S3 LastModified 하한 (YYYY-MM-DD 또는 ISO-8601)")
    p.add_argument("--until", default=None, help="S3 LastModified 상한 (YYYY-MM-DD 또는 ISO-8601)")
    p.add_argument("--keep-encrypted", action="store_true", help="복호화하지 않고 암호화 원본(.enc) 저장")
    p.add_argument("--no-archive", action="store_true",
                   help="zip 으로 묶지 않고 낱개 파일로 저장 (기본은 날짜별 zip)")
    p.add_argument("--limit", type=int, default=0, help="처리 개수 제한(테스트용). 0=무제한")
    p.add_argument("--run-tag", default=None,
                   help="이번 실행 결과를 담을 하위 폴더명(기본: 오늘 날짜 YYYY-MM-DD)")
    p.add_argument("--dry-run", action="store_true", help="다운로드/저장 없이 대상만 나열")
    p.add_argument("--retention-days", type=int, default=env_int("RETENTION_DAYS", 0),
                   metavar="N",
                   help="실행 후, 이름 날짜가 N일보다 오래된 {날짜}.zip/manifest 를 파기. 0=파기 안 함")
    p.add_argument("--schedule", default=None, metavar="HH:MM",
                   help="매일 이 시각(로컬 타임존)에 실행하며 상주. 미지정 시 한 번 실행하고 종료")
    p.add_argument("--env-file", default=None,
                   help="로드할 env 파일 경로 (기본: 스크립트 옆 .env)")
    return p


def parse_schedule(value: str):
    """'HH:MM' → (hour, minute)."""
    parts = value.split(":")
    if len(parts) != 2 or not all(p.strip().isdigit() for p in parts):
        raise ValueError("--schedule 형식은 HH:MM 입니다 (예: 03:00): %s" % value)
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("--schedule 시각이 범위를 벗어났습니다: %s" % value)
    return hour, minute


def run_backup(args) -> int:
    """S3 를 훑어 대상 객체를 내려받는다. 1회 실행 = 이 함수 1회 호출."""
    prefixes = [p.strip() for p in args.prefixes.split(",") if p.strip()]
    since = parse_date(args.since)
    until = parse_date(args.until)
    out = Path(args.out)

    session_kwargs = {}
    if args.aws_region:
        session_kwargs["region_name"] = args.aws_region
    if args.aws_access_key and args.aws_secret_key:
        session_kwargs["aws_access_key_id"] = args.aws_access_key
        session_kwargs["aws_secret_access_key"] = args.aws_secret_key
    s3 = boto3.client("s3", **session_kwargs)

    out.mkdir(parents=True, exist_ok=True)
    run_tag = args.run_tag or datetime.now().strftime("%Y-%m-%d")
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")

    # 기본은 날짜별 zip 1개로 저장(무압축 store — JPEG는 이미 압축본이라 압축 이득이 없고
    # store 로 묶기만 하면 빠르다).
    archive = not args.no_archive
    zf = None
    if archive:
        zip_path = out / f"{run_tag}.zip"
        manifest_path = out / f"{run_tag}_manifest_{ts}.csv"
        if not args.dry_run:
            # append 모드 — 같은 날 다시 돌리면 기존 zip 에 새 것만 추가
            zf = zipfile.ZipFile(zip_path, mode="a",
                                 compression=zipfile.ZIP_STORED, allowZip64=True)
        dest_desc = zip_path
    else:
        run_out = out / run_tag
        run_out.mkdir(parents=True, exist_ok=True)
        manifest_path = run_out / f"manifest_{ts}.csv"
        dest_desc = run_out

    # 전체 실행 공통 다운로드 인덱스(중복 방지). 이미 받은 키는 건너뛰어,
    # 각 날짜 폴더엔 "그날 새로 받은 것"만 담긴다.
    index_path = out / ".downloaded_keys.txt"
    done_keys = set()
    if index_path.exists():
        done_keys = {ln.strip() for ln in index_path.read_text(encoding="utf-8").splitlines() if ln.strip()}
    index_fh = None if args.dry_run else index_path.open("a", encoding="utf-8")

    counts = {"downloaded": 0, "skipped_exists": 0, "skipped_filter": 0,
              "skipped_expired": 0, "failed": 0}

    with manifest_path.open("w", newline="", encoding="utf-8") as mf:
        writer = csv.writer(mf)
        writer.writerow(["prefix", "customer_id", "key", "size", "last_modified", "status"])

        paginator = s3.get_paginator("list_objects_v2")
        stop = False
        for prefix in prefixes:
            if stop:
                break
            print(f"[prefix] {prefix}/ 나열 중...")
            for page in paginator.paginate(Bucket=args.bucket, Prefix=prefix + "/"):
                if stop:
                    break
                for obj in page.get("Contents", []):
                    if args.limit and counts["downloaded"] >= args.limit:
                        stop = True
                        break
                    key = obj["Key"]
                    last_modified = obj["LastModified"]
                    size = obj["Size"]

                    if key.endswith("/"):
                        continue
                    if EXPIRED_SENTINEL in key:
                        counts["skipped_expired"] += 1
                        writer.writerow([prefix, "", key, size, last_modified, "skipped_expired"])
                        continue
                    if since and last_modified < since:
                        counts["skipped_filter"] += 1
                        continue
                    if until and last_modified > until:
                        counts["skipped_filter"] += 1
                        continue

                    cid = parse_customer_id(key)   # manifest 기록용 (운영 키는 해시라 대부분 unknown)

                    # 중복 방지: 이전 실행 포함 이미 받은 키면 skip
                    if key in done_keys:
                        counts["skipped_exists"] += 1
                        writer.writerow([prefix, cid, key, size, last_modified, "skipped_exists"])
                        continue

                    base = key.rsplit("/", 1)[-1]

                    if args.dry_run:
                        counts["downloaded"] += 1
                        writer.writerow([prefix, cid, key, size, last_modified, "dry_run"])
                        continue

                    try:
                        enc = s3.get_object(Bucket=args.bucket, Key=key)["Body"].read()
                        if args.keep_encrypted:
                            data, ext = enc, ".enc"
                        else:
                            data = aes_cbc_decrypt(enc, args.hex_secret_key)
                            ext = detect_ext(data)
                        if archive:
                            # zip 안에 {prefix}/{파일명} 으로 넣음
                            zf.writestr(f"{prefix}/{base}{ext}", data)
                        else:
                            dest_dir = dest_dir_for(run_out, cid, prefix)
                            dest_dir.mkdir(parents=True, exist_ok=True)
                            (dest_dir / (base + ext)).write_bytes(data)
                        done_keys.add(key)
                        index_fh.write(key + "\n")
                        index_fh.flush()
                        counts["downloaded"] += 1
                        writer.writerow([prefix, cid, key, size, last_modified, "downloaded"])
                    except ClientError as e:
                        code = e.response.get("Error", {}).get("Code", "")
                        counts["failed"] += 1
                        writer.writerow([prefix, cid, key, size, last_modified, f"failed:{code}"])
                        print(f"  [skip] {key} — S3 오류 {code}", file=sys.stderr)
                    except Exception as e:
                        counts["failed"] += 1
                        writer.writerow([prefix, cid, key, size, last_modified, f"failed:{type(e).__name__}"])
                        print(f"  [fail] {key} — {type(e).__name__}: {e}", file=sys.stderr)

    if zf:
        zf.close()
    if index_fh:
        index_fh.close()

    # 다운로드가 실패했더라도 파기는 돈다 — 보관기간은 수집 성공 여부와 무관한 요건이다.
    if args.retention_days > 0:
        print(f"\n=== 보관기간 파기 ({args.retention_days}일 초과분) ===")
        if purge_expired(out, args.retention_days, args.dry_run) == 0:
            print("  대상 없음")

    print("\n=== 요약 ===")
    for k, v in counts.items():
        print(f"  {k}: {v}")
    print(f"  저장 위치: {dest_desc}{' (zip, 무압축)' if archive else ''}")
    print(f"  manifest: {manifest_path}")
    return 1 if counts["failed"] else 0


def run_scheduled(args, hour: int, minute: int) -> int:
    """매일 hour:minute 에 run_backup 을 호출하며 상주한다.

    APScheduler 는 상주 모드에서만 필요하므로 여기서 지연 import 한다
    (일회성 실행은 boto3/pycryptodome 만으로 돌아야 함).
    타임존은 프로세스의 로컬 타임존을 따른다 — Docker 에서는 compose 의 TZ 가 정한다.
    """
    try:
        from apscheduler.schedulers.blocking import BlockingScheduler
        from apscheduler.triggers.cron import CronTrigger
    except ImportError:
        sys.exit("--schedule 에는 APScheduler 가 필요합니다. "
                 "`pip install -r requirements.txt` 를 먼저 실행하세요.")

    # 스케줄러가 삼킨 작업 예외를 로그로 볼 수 있게 한다.
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    scheduler = BlockingScheduler()
    scheduler.add_job(
        run_backup, CronTrigger(hour=hour, minute=minute), args=[args], id="backup",
        max_instances=1,          # 앞 실행이 안 끝났으면 겹쳐 돌리지 않음
        coalesce=True,            # 밀린 실행이 여러 건이어도 한 번만
        misfire_grace_time=3600,  # 최대 1시간까지는 늦게라도 실행 (S3 삭제 경계 09:00 KST 이전)
    )
    tz_name = datetime.now().astimezone().tzname()
    print(f"[schedule] 매일 {hour:02d}:{minute:02d} ({tz_name}) 실행 대기 — Ctrl+C 로 종료",
          flush=True)
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        print("\n[schedule] 종료")
    return 0


def main() -> int:
    # env 파일을 먼저 로드(실제 환경변수 우선). argparse 기본값이 이 값을 참조.
    env_file = resolve_env_file(Path(__file__).resolve().parent)
    load_dotenv(env_file)

    args = build_arg_parser().parse_args()

    if not args.bucket:
        sys.exit("--bucket (또는 .env 의 AWS_BUCKET_NAME) 이 필요합니다.")
    if not args.out:
        sys.exit("--out (또는 OUT_DIR) 이 필요합니다. Docker 로 돌린다면 "
                 "docker-compose.yml 의 environment 에 OUT_DIR 이 있어야 합니다.")
    if not args.keep_encrypted and not args.hex_secret_key:
        sys.exit("--hex-secret-key (또는 .env 의 DB_HEX_SECRET_KEY) 가 필요합니다. "
                 "복호화가 필요 없으면 --keep-encrypted 를 사용하세요.")

    # 상주 모드라도 인자 오류는 스케줄 걸기 전에 바로 터뜨린다.
    schedule_at = parse_schedule(args.schedule) if args.schedule else None
    parse_date(args.since)
    parse_date(args.until)
    if args.retention_days < 0:
        sys.exit(f"--retention-days 는 0 이상이어야 합니다: {args.retention_days}")

    if schedule_at is None:
        return run_backup(args)
    return run_scheduled(args, *schedule_at)


if __name__ == "__main__":
    raise SystemExit(main())
