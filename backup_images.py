#!/usr/bin/env python3

"""
KYC 얼굴 이미지 백업 스크립트

S3(useb-kyc-files-prd)의 eKYC 얼굴 이미지(id_crop / selfie / liveness)를 lifecycle 삭제
전에 내려받는다. 객체는 ImgCrypto(AES/CBC/PKCS5, IV 앞 16바이트)로 암호화되어 있는데,
이 배치는 복호화하지 않고 암호화된 원본 그대로(.enc) 저장한다. 복호화가 필요한 개발자는
별도 도구 decrypt.py 를 사용한다 (README.md 참고).

기본은 한 번 실행하고 끝나는 배치이고, --schedule 을 주면 매일 그 시각에 실행하며 상주한다.
상주 모드는 Docker 컨테이너로 띄우는 것을 전제로 한다. 자세한 내용은 README.md 참고.

설정은 스크립트 옆의 .env 에서 자동 로드된다(실제 OS 환경변수가 있으면 그쪽이 우선,
CLI 인자를 주면 그보다도 우선).

사용 예 (Windows, C:\\S3_download\\tool 에서):
    venv\\Scripts\\python backup_images.py                    # .env 의 PREFIXES 전량
    venv\\Scripts\\python backup_images.py --prefixes selfie  # 특정 prefix 만
    venv\\Scripts\\python backup_images.py --limit 5          # 소량 다운로드 테스트
    venv\\Scripts\\python backup_images.py --dry-run          # 다운로드 대상 요약 확인
    venv\\Scripts\\python backup_images.py --schedule 03:00   # 매일 03:00 에 실행하며 상주
"""

import argparse
import csv
import logging
import os
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
try:
    import boto3
    from botocore.exceptions import ClientError
except ImportError:
    sys.exit("boto3 가 필요합니다. `pip install -r requirements.txt` 를 먼저 실행하세요.")


DEFAULT_PREFIXES = ["id_crop", "selfie", "liveness"]

# 저장 대상 고객사 화이트리스트 (2026-08-18 확정)
# 값(회사명)은 참고용 — 필터링은 키(customer_id)로만 한다.
ALLOWED_CUSTOMER_IDS = {
    "331": "네이버_인증(국내IP)",
    "332": "네이버_인증(해외IP)",
    "206": "당근마켓",
    "266": "당근마켓_운영",
    "109": "코스콤_인증사업부",
    "272": "GME",
    "255": "KoreaPaymentService",
}
EXPIRED_SENTINEL = "EXPIRED"


# --env-file 옵션 사용 시 경로 지정
def resolve_env_file(script_dir: Path) -> Path:
    pre = argparse.ArgumentParser(add_help=False) 
    pre.add_argument("--env-file")
    known, _ = pre.parse_known_args()
    return Path(known.env_file) if known.env_file else script_dir / ".env"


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


# object key basename에서 customerId 추출
# basename 포맷: '{customerId}_{userId}_{transactionId}_{nano}.ext'
def parse_customer_id(key: str) -> str:
    basename = key.rsplit("/", 1)[-1]
    head = basename.split("_", 1)[0]

    #구분자가 아예 없는 SHA-256 형태의 구데이터는 아래에서 'unknown' 으로 떨어진다.
    return head if head.isdigit() else "unknown"


# object key basename에서 transactionId 추출
def parse_transaction_id(key: str) -> str:
    basename = key.rsplit("/", 1)[-1]
    parts = basename.split("_")
    return parts[2] if len(parts) >= 4 and parts[0].isdigit() else "unknown"


# --since/--until 값(YYYY-MM-DD 또는 ISO-8601)을 tz-aware(UTC) datetime 으로 변환
def parse_date(value):
    if value is None:
        return None

    v = value.strip()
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


# 폴더 모드 저장 시 경로 세팅
# --no-archive 옵션이 없으면 zip 모드로, 있으면 폴더 모드로 저장한다.
def dest_dir_for(out: Path, cid: str, tid: str) -> Path:
    return out / cid / tid


# --schedule 값("HH:MM")을 (hour, minute) 정수 튜플로 변환
def parse_schedule(value: str):
    parts = value.split(":")
    if len(parts) != 2 or not all(p.strip().isdigit() for p in parts):
        raise ValueError("--schedule 형식은 HH:MM 입니다 (예: 03:00): %s" % value)
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("--schedule 시각이 범위를 벗어났습니다: %s" % value)
    return hour, minute


GET_OBJECT_ATTEMPTS = 3       # 1회 다운로드에 대한 최대 시도 횟수(최초 시도 포함)
GET_OBJECT_BACKOFF_SEC = 2.0  # 재시도 사이 대기 시간(초). 시도마다 배로 늘어남(2s, 4s, ...)


# S3 get_object 를 시도하고, 실패하면 같은 실행 안에서 즉시 재시도.
def get_object_bytes(s3, bucket: str, key: str) -> bytes:
    last_err = None
    for attempt in range(1, GET_OBJECT_ATTEMPTS + 1):
        try:
            return s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        except Exception as e:
            last_err = e
            if attempt < GET_OBJECT_ATTEMPTS:
                wait = GET_OBJECT_BACKOFF_SEC * (2 ** (attempt - 1))
                print(f"  [retry {attempt}/{GET_OBJECT_ATTEMPTS}] {key} — {type(e).__name__}: {e}. {wait:.0f}s 후 재시도",
                      file=sys.stderr)
                time.sleep(wait)
    raise last_err


# S3 를 훑어 대상 객체를 내려받는다. 1회 실행 = 이 함수 1회 호출
def run_backup(args) -> int:
    prefixes = [p.strip() for p in args.prefixes.split(",") if p.strip()]
    customer_ids = {c.strip() for c in args.customer_ids.split(",") if c.strip()}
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

    # --no-archive 값을 안주면 archive=True(zip 모드)가 기본으로 세팅됨.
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

    # 전체 실행 공통 다운로드 인덱스(중복 방지)
    index_path = out / ".downloaded_keys.txt"
    done_keys = set()
    if index_path.exists():
        done_keys = {ln.strip() for ln in index_path.read_text(encoding="utf-8").splitlines() if ln.strip()}
    index_fh = None if args.dry_run else index_path.open("a", encoding="utf-8")

    counts = {"downloaded": 0, "skipped_exists": 0, "skipped_filter": 0,
              "skipped_customer": 0, "skipped_expired": 0, "failed": 0}

    # manifest 기록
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
                    # args.limit 이 0이면(무제한) 이 if 는 항상 False(0은 falsy)라 통과.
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

                    cid = parse_customer_id(key)
                    tid = parse_transaction_id(key) 

                    # 고객사 화이트리스트: 대상 5개사가 아니면 저장하지 않음
                    if cid not in customer_ids:
                        counts["skipped_customer"] += 1
                        writer.writerow([prefix, cid, key, size, last_modified, "skipped_customer"])
                        continue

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
                        data = get_object_bytes(s3, args.bucket, key)

                        if archive:
                            zf.writestr(f"{cid}/{tid}/{prefix}_{base}.enc", data)
                        else:
                            dest_dir = dest_dir_for(run_out, cid, tid)
                            dest_dir.mkdir(parents=True, exist_ok=True)
                            (dest_dir / f"{prefix}_{base}.enc").write_bytes(data)
                    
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

    print("\n=== 요약 ===")
    for k, v in counts.items():
        print(f"  {k}: {v}")
    print(f"  저장 위치: {dest_desc}{' (zip, 무압축)' if archive else ''}")
    print(f"  manifest: {manifest_path}")
    return 1 if counts["failed"] else 0


# Scheduler - 매일 지정 시각에 run_backup 을 호출하며 계속 대기
def run_scheduled(args, hour: int, minute: int) -> int:
    # APScheduler 는 상주 모드에서만 필요하므로 여기서 지연 import 한다
    try:
        from apscheduler.schedulers.blocking import BlockingScheduler
        from apscheduler.triggers.cron import CronTrigger
        
    except ImportError:
        sys.exit("--schedule 에는 APScheduler 가 필요합니다. "
                 "`pip install -r requirements.txt` 를 먼저 실행하세요.")

    # 작업 예외 로그
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    scheduler = BlockingScheduler()
    scheduler.add_job(
        run_backup, CronTrigger(hour=hour, minute=minute), args=[args], id="backup",
        max_instances=1,          
        coalesce=True,            
        misfire_grace_time=3600, 
    )
    tz_name = datetime.now().astimezone().tzname()
    print(f"[schedule] 매일 {hour:02d}:{minute:02d} ({tz_name}) 실행 대기 — Ctrl+C 로 종료", flush=True)

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        print("\n[schedule] 종료")
    return 0


# 아래는 CLI 전용 — build_arg_parser() 는 main() 에서만 씀.
def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="KYC 이미지 S3 백업 스크립트(암호화 원본 그대로 저장)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--bucket", default=os.environ.get("AWS_BUCKET_NAME"), help="S3 버킷명")
    p.add_argument("--aws-region", default=os.environ.get("AWS_REGION"), help="AWS 리전")
    p.add_argument("--aws-access-key", default=os.environ.get("AWS_ACCESS_KEY"), help="AWS access key (미지정 시 기본 자격증명 체인/instance role 사용)")
    p.add_argument("--aws-secret-key", default=os.environ.get("AWS_SECRET_KEY"), help="AWS secret key")
    p.add_argument("--prefixes", default=os.environ.get("PREFIXES", ",".join(DEFAULT_PREFIXES)), help="쉼표구분 prefix 목록")
    p.add_argument("--customer-ids", default=os.environ.get("CUSTOMER_IDS", ",".join(ALLOWED_CUSTOMER_IDS)), help="쉼표구분 저장 대상 customer_id 화이트리스트")
    p.add_argument("--out", default=os.environ.get("OUT_DIR"), help="저장 루트 경로")
    p.add_argument("--since", default=None, help="S3 LastModified 하한 (YYYY-MM-DD 또는 ISO-8601)")
    p.add_argument("--until", default=None, help="S3 LastModified 상한 (YYYY-MM-DD 또는 ISO-8601)")
    p.add_argument("--no-archive", action="store_true", help="zip 으로 묶지 않고 낱개 파일로 저장 (기본은 날짜별 zip)")
    p.add_argument("--limit", type=int, default=0, help="처리 개수 제한(테스트용). 0=무제한")
    p.add_argument("--run-tag", default=None, help="이번 실행 결과를 담을 하위 폴더명(기본: 오늘 날짜 YYYY-MM-DD)")
    p.add_argument("--dry-run", action="store_true", help="다운로드/저장 없이 대상만 나열")
    p.add_argument("--schedule", default=None, metavar="HH:MM", help="매일 이 시각(로컬 타임존)에 실행하며 상주. 미지정 시 한 번 실행하고 종료")
    p.add_argument("--env-file", default=None, help="로드할 env 파일 경로 (기본: 스크립트 옆 .env)")
    return p


def main() -> int:
    env_file = resolve_env_file(Path(__file__).resolve().parent)
    load_dotenv(env_file)

    args = build_arg_parser().parse_args()

    if not args.bucket:
        sys.exit("--bucket (또는 .env 의 AWS_BUCKET_NAME) 이 필요합니다.")
    if not args.out:
        sys.exit("--out (또는 OUT_DIR) 이 필요합니다. Docker 로 돌린다면 "
                 "docker-compose.yml 의 environment 에 OUT_DIR 이 있어야 합니다.")

    schedule_at = parse_schedule(args.schedule) if args.schedule else None
    parse_date(args.since)
    parse_date(args.until)

    if schedule_at is None:
        return run_backup(args)
    
    return run_scheduled(args, *schedule_at)


if __name__ == "__main__":
    raise SystemExit(main())