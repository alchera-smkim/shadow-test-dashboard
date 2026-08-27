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
import signal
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


# zip 은 목차(central directory)를 close() 시점에 한 번에 쓴다. 그래서 쓰는 도중 프로세스가
# 죽으면 본문 바이트는 다 남아있어도 파일 전체가 "손상됨"으로 열리지 않는다. 이를 막기 위해
#   (1) 작업 중에는 {run_tag}.zip.part 에 쓰고 정상 종료 시에만 {run_tag}.zip 으로 원자 교체
#   (2) 다음 실행이 남아있는 .part 를 발견하면 목차를 재구성(repair_zip)해 이어붙인다
#   (3) 인덱스(.downloaded_keys.txt)는 zip 이 발행된 뒤에만 기록한다
# 세 가지를 조합한다. (3) 덕분에 강제 종료 시 해당 키들은 인덱스에 남지 않아 다음 실행에서
# 다시 받는다 — 열리지 않는 zip 안에 갇힌 채 영영 누락되는 일이 없다.
MANIFEST_FLUSH_EVERY = 200    # 이 개수마다 manifest 를 flush 한다


# 이어붙일 아카이브의 목차를 검사하고, 깨졌으면 재구성한다.
# 정상 상태의 항목 수를 반환한다. 되살리지 못하면 None — 호출부는 절대 append 하면 안 된다.
def salvage_part(part_path: Path):
    try:
        with zipfile.ZipFile(part_path) as z:
            return len(z.namelist())      # 목차가 멀쩡하면 손댈 것 없음
    except zipfile.BadZipFile:
        pass

    try:
        import repair_zip
    except ImportError:
        print(f"  [warn] repair_zip.py 를 찾을 수 없어 {part_path.name} 의 목차를 "
              "되살릴 수 없습니다. backup_images.py 와 같은 폴더에 두세요.", file=sys.stderr)
        return None

    try:
        members, warnings = repair_zip.scan_members(part_path)
        for w in warnings:
            print(f"  [warn] {w}", file=sys.stderr)
        if not members:
            return None
        fixed = Path(str(part_path) + ".fixed")
        written = repair_zip.rebuild(part_path, fixed, members)["written"]
        fixed.replace(part_path)
        return written
    except Exception as e:
        print(f"  [warn] 목차 재구성 실패 — {type(e).__name__}: {e}", file=sys.stderr)
        return None


# zip 멤버명({cid}/{tid}/{prefix}_{base}.enc)에서 원래 S3 키({prefix}/{base})를 역산한다.
# 중단 복구 후 이미 아카이브 안에 있는 객체를 다시 받아 중복으로 넣지 않기 위해 쓴다.
def keys_in_archive(zf, prefixes) -> set:
    keys = set()
    for name in zf.namelist():
        base = name.rsplit("/", 1)[-1]
        if not base.endswith(".enc"):
            continue
        base = base[:-len(".enc")]
        for prefix in prefixes:
            if base.startswith(prefix + "_"):
                keys.add(f"{prefix}/{base[len(prefix) + 1:]}")
                break
    return keys


# 발행할 zip 이름을 정한다. 그날 첫 발행이면 {날짜}.zip, 이미 있으면 {날짜}_2.zip, _3 ...
# 완성된 아카이브는 절대 다시 열지 않는다 — 실행 1회 = zip 1개.
def next_zip_path(out: Path, run_tag: str) -> Path:
    first = out / f"{run_tag}.zip"
    if not first.exists():
        return first
    n = 2
    while (out / f"{run_tag}_{n}.zip").exists():
        n += 1
    return out / f"{run_tag}_{n}.zip"


# docker stop 과 작업 스케줄러의 '작업 끝내기' 는 SIGTERM 을 보낸다. 기본 동작으로 즉시
# 죽으면 finally 가 돌지 않아 목차가 안 써지므로, 예외로 바꿔 정상 종료 경로를 타게 한다.
def install_signal_handlers() -> None:
    def handler(signum, _frame):
        raise SystemExit(f"신호 {signum} 수신 — 아카이브를 마무리하고 종료합니다")
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass          # 메인 스레드가 아니거나 지원하지 않는 플랫폼


# 작업 스케줄러로 돌리면 stdout/stderr 가 어디에도 안 남아서 [recover]/[retry]/[fail]/요약이
# 전부 사라진다. 그래서 원래 스트림과 로그 파일에 동시에 쓴다(Docker 의 docker logs 도 유지).
class _LogSink:
    def __init__(self, fh):
        self.fh = fh
        self.at_line_start = True

    def write(self, text: str) -> None:
        for chunk in text.splitlines(keepends=True):
            if self.at_line_start and chunk.strip():
                self.fh.write(datetime.now().strftime("%H:%M:%S "))
            self.fh.write(chunk)
            self.at_line_start = chunk.endswith("\n")
        self.fh.flush()       # 강제 종료돼도 직전까지는 남도록 매번 flush


class _Tee:
    def __init__(self, stream, sink: _LogSink):
        self._stream, self._sink = stream, sink

    def write(self, text: str) -> int:
        if self._stream is not None:
            try:
                self._stream.write(text)
            except Exception:
                pass          # 콘솔 없음 / cp949 인코딩 불일치로 배치가 죽지 않게 한다
        self._sink.write(text)
        return len(text)

    def flush(self) -> None:
        try:
            if self._stream is not None:
                self._stream.flush()
        except Exception:
            pass
        self._sink.fh.flush()

    def isatty(self) -> bool:
        return False


# stdout/stderr 를 로그 파일로도 흘리고, 원복하는 함수를 돌려준다.
def start_run_log(args, out: Path, run_tag: str, ts: str):
    if args.no_log:
        return None

    log_dir = Path(args.log_dir) if args.log_dir else out
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{run_tag}_run_{ts}.log"

    fh = log_path.open("a", encoding="utf-8")
    sink = _LogSink(fh)
    saved_out, saved_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = _Tee(saved_out, sink), _Tee(saved_err, sink)

    print(f"=== 실행 시작 {datetime.now().isoformat(timespec='seconds')} ===")
    print(f"  out={out}  prefixes={args.prefixes}  run_tag={run_tag}")

    def close():
        print(f"=== 실행 종료 {datetime.now().isoformat(timespec='seconds')} ===")
        sys.stdout, sys.stderr = saved_out, saved_err
        fh.close()

    return close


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


# 1회 실행 = 이 함수 1회 호출. 실행 로그를 열고 본체를 돌린 뒤 반드시 닫는다.
def run_backup(args) -> int:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    run_tag = args.run_tag or datetime.now().strftime("%Y-%m-%d")
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")

    close_log = start_run_log(args, out, run_tag, ts)
    try:
        return _run_backup(args, out, run_tag, ts)
    finally:
        if close_log is not None:
            close_log()


# S3 를 훑어 대상 객체를 내려받는 본체
def _run_backup(args, out: Path, run_tag: str, ts: str) -> int:
    prefixes = [p.strip() for p in args.prefixes.split(",") if p.strip()]
    customer_ids = {c.strip() for c in args.customer_ids.split(",") if c.strip()}
    since = parse_date(args.since)
    until = parse_date(args.until)

    session_kwargs = {}
    if args.aws_region:
        session_kwargs["region_name"] = args.aws_region
    if args.aws_access_key and args.aws_secret_key:
        session_kwargs["aws_access_key_id"] = args.aws_access_key
        session_kwargs["aws_secret_access_key"] = args.aws_secret_key
    s3 = boto3.client("s3", **session_kwargs)

    # --no-archive 값을 안주면 archive=True(zip 모드)가 기본으로 세팅됨.
    archive = not args.no_archive
    zf = None
    part_path = None
    archived_keys = set()
    archive_unrecovered = False       # 되살리지 못한 아카이브가 있었나 (종료코드에 반영)
    if archive:
        part_path = out / f"{run_tag}.zip.part"
        manifest_path = out / f"{run_tag}_manifest_{ts}.csv"
        if not args.dry_run:
            # 이미 발행된 오늘자 zip 중 목차가 깨진 게 있으면 여기서 고친다. 발행본에는
            # 절대 append 하지 않으므로 목차만 재구성하면 되고 고아가 될 위험이 없다.
            # (구버전이 남긴 깨진 {날짜}.zip 이 여기서 복구된다)
            for done_zip in sorted(out.glob(f"{run_tag}*.zip")):
                if "_broken_" in done_zip.name:
                    continue
                try:
                    with zipfile.ZipFile(done_zip) as z:
                        archived_keys |= keys_in_archive(z, prefixes)
                    continue                      # 멀쩡하면 그대로 둔다
                except zipfile.BadZipFile:
                    pass
                n = salvage_part(done_zip)
                if n is None:
                    archive_unrecovered = True
                    print(f"[recover] !! {done_zip.name} 의 목차를 재구성하지 못했습니다 — "
                          f"수동 확인 필요", file=sys.stderr)
                else:
                    with zipfile.ZipFile(done_zip) as z:
                        archived_keys |= keys_in_archive(z, prefixes)
                    print(f"[recover] 깨져 있던 {done_zip.name} 의 목차를 재구성했습니다 ({n:,}개)")

            # 강제 종료된 이전 실행이 .part 를 남겼으면, 이어붙이지 않고 그것부터 발행한다.
            # 완성된 아카이브를 다시 여는 일이 없어야 목차가 덮여 고아가 되는 일이 없다.
            if part_path.exists():
                n = salvage_part(part_path)
                if n is None:
                    archive_unrecovered = True
                    broken = out / f"{run_tag}_broken_{ts}.zip"
                    part_path.replace(broken)
                    print(f"[recover] !! 중단된 실행의 아카이브를 되살리지 못했습니다 — "
                          f"{broken.name} 으로 보존합니다. 수동 복구: "
                          f"python repair_zip.py {broken.name}", file=sys.stderr)
                elif n == 0:
                    part_path.unlink()          # 아무것도 안 받고 죽은 빈 껍데기
                else:
                    # 발행 전에 키를 뽑아둔다. 인덱스에 커밋되지 못한 키들이라
                    # 이걸 놓치면 이번 실행이 같은 객체를 다시 받는다.
                    with zipfile.ZipFile(part_path) as z:
                        archived_keys |= keys_in_archive(z, prefixes)
                    published = next_zip_path(out, run_tag)
                    part_path.replace(published)
                    print(f"[recover] 중단된 실행의 {n:,}개 항목을 {published.name} 으로 발행")

            # 이번 실행은 항상 새 아카이브로 시작한다 (append 아님)
            zf = zipfile.ZipFile(part_path, mode="w",
                                 compression=zipfile.ZIP_STORED, allowZip64=True)
        dest_desc = f"{run_tag}.zip (또는 {run_tag}_N.zip)"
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

    # 인덱스에 바로 쓰지 않고 모아뒀다가, zip 을 닫아 목차가 확정된 뒤에만 커밋한다.
    # 이렇게 해야 '인덱스에는 받았다고 적혀 있는데 zip 은 안 열리는' 영구 누락이 안 생긴다.
    pending_keys = []

    # 강제 종료로 인덱스에 커밋되지 못한 채 아카이브에만 남은 키를 여기서 맞춰준다.
    # (중복 저장 방지 + 다음 날 다시 받는 것 방지)
    reconciled = archived_keys - done_keys
    if reconciled:
        done_keys |= reconciled
        pending_keys.extend(sorted(reconciled))
        print(f"[recover] 아카이브에만 있고 인덱스에 없던 키 {len(reconciled):,}개를 인덱스에 반영")

    def commit_keys():
        if args.dry_run or not pending_keys:
            return
        with index_path.open("a", encoding="utf-8") as fh:
            fh.write("".join(k + "\n" for k in pending_keys))
            fh.flush()
            os.fsync(fh.fileno())
        pending_keys.clear()

    counts = {"downloaded": 0, "skipped_exists": 0, "skipped_filter": 0,
              "skipped_customer": 0, "skipped_expired": 0, "failed": 0}

    # manifest 기록 — 기본은 '그 실행에서 실제로 일어난 일'만 남긴다(downloaded / failed).
    # skipped_* 는 매 실행마다 버킷 전량이 다시 나열되는 셈이라 파일이 무의미하게 커지고,
    # 정작 봐야 할 failed 행이 묻힌다. 집계는 실행 로그의 '=== 요약 ===' 에 남는다.
    # 전량 기록이 필요하면 --full-manifest 를 준다.
    try:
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
                            if args.full_manifest:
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
                            if args.full_manifest:
                                writer.writerow([prefix, cid, key, size, last_modified, "skipped_customer"])
                            continue

                        # 중복 방지: 이전 실행 포함 이미 받은 키면 skip
                        if key in done_keys:
                            counts["skipped_exists"] += 1
                            if args.full_manifest:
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
                            pending_keys.append(key)

                            counts["downloaded"] += 1
                            writer.writerow([prefix, cid, key, size, last_modified, "downloaded"])

                            if counts["downloaded"] % MANIFEST_FLUSH_EVERY == 0:
                                mf.flush()

                        except ClientError as e:
                            code = e.response.get("Error", {}).get("Code", "")
                            counts["failed"] += 1
                            writer.writerow([prefix, cid, key, size, last_modified, f"failed:{code}"])
                            print(f"  [skip] {key} — S3 오류 {code}", file=sys.stderr)

                        except Exception as e:
                            counts["failed"] += 1
                            writer.writerow([prefix, cid, key, size, last_modified, f"failed:{type(e).__name__}"])
                            print(f"  [fail] {key} — {type(e).__name__}: {e}", file=sys.stderr)

    finally:
        if zf is not None:
            zf.close()
        # 여기까지 와야 완성본으로 공개된다. 교체는 원자적이라 반쯤 쓰인 zip 이 노출되지 않는다.
        # 실패로 중단됐어도 그때까지 받은 것은 이 시점에 zip 으로 나간다.
        if archive and part_path is not None and part_path.exists():
            if counts["downloaded"]:
                published = next_zip_path(out, run_tag)
                part_path.replace(published)
                dest_desc = published
            else:
                part_path.unlink()      # 받은 게 없으면 빈 zip 을 남기지 않는다
                dest_desc = "(받은 것이 없어 zip 을 만들지 않음)"

        # 인덱스는 반드시 '발행이 끝난 뒤에' 기록한다. 그래야
        #   인덱스에 있는 키 == 열리는 zip 안에 있는 키
        # 라는 불변식이 지켜진다. 발행 전에 커밋하면, 발행되지 못한 아카이브 안의 객체가
        # '이미 받음' 으로 남아 다시 받지 않게 되고 영영 못 여는 파일에 갇힌다.
        commit_keys()

    print("\n=== 요약 ===")
    for k, v in counts.items():
        print(f"  {k}: {v}")
    print(f"  저장 위치: {dest_desc}{' (zip, 무압축)' if archive else ''}")
    print(f"  manifest: {manifest_path}")
    return 1 if (counts["failed"] or archive_unrecovered) else 0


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
    p.add_argument("--full-manifest", action="store_true", help="manifest 에 skipped_* 행까지 전부 남긴다 (기본: downloaded/failed 만)")
    p.add_argument("--log-dir", default=os.environ.get("LOG_DIR"), help="실행 로그를 남길 폴더 (기본: --out 과 같은 곳)")
    p.add_argument("--no-log", action="store_true", help="실행 로그 파일을 만들지 않는다")
    p.add_argument("--env-file", default=None, help="로드할 env 파일 경로 (기본: 스크립트 옆 .env)")
    return p


def main() -> int:
    install_signal_handlers()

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