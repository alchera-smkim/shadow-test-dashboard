#!/usr/bin/env python3

"""
eKYC image backup script

S3(useb-kyc-files-prd)의 모든 eKYC 이미지 객체를 내려받는다.
객체는 ImgCrypto(AES/CBC/PKCS5, IV 앞 16바이트)로 암호화되어 있고 암호화된 원본 그대로(.enc) 저장한다.
복호화는 별도 도구 decrypt.py 를 사용한다(README.md 참고).
"""

import argparse
import csv
import json
import logging
import os
import re
import shutil
import signal
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
try:
    from dotenv import load_dotenv
except ImportError:
    sys.exit("python-dotenv 가 필요합니다. `python -m pip install -r requirements.txt` 를 먼저 실행하세요.")
try:
    import boto3
    from botocore.exceptions import ClientError
except ImportError:
    sys.exit("boto3 가 필요합니다. `pip install -r requirements.txt` 를 먼저 실행하세요.")


EXPIRED_SENTINEL = "EXPIRED"

# --env-file 옵션 사용 시 경로 지정
def resolve_env_file(script_dir: Path) -> Path:
    pre = argparse.ArgumentParser(add_help=False) 
    pre.add_argument("--env-file")
    known, _ = pre.parse_known_args()
    return Path(known.env_file) if known.env_file else script_dir.parents[1] / ".env"


# object key basename에서 customerId 추출
# basename 포맷: '{customerId}_{userId}_{transactionId}_{nano}.ext'
def parse_customer_id(key: str) -> str:
    basename = key.rsplit("/", 1)[-1]
    head = basename.split("_", 1)[0]

    #구분자가 아예 없는 SHA-256 형태의 구데이터는 아래에서 'unknown' 으로 떨어진다.
    return head if head.isdigit() else "unknown"


# object key basename에서 transactionId 추출
# 일반:  '{customerId}_{userId}_{transactionId}_{nano}.ext'
# shadow: '{customerId}_{transactionId}_{fileId}.bin'
def parse_transaction_id(key: str) -> str:
    basename = key.rsplit("/", 1)[-1]
    parts = basename.split("_")
    if not parts[0].isdigit():
        return "unknown"
    if key.split("/", 1)[0] == "shadow" and len(parts) >= 3:
        return parts[1]
    return parts[2] if len(parts) >= 4 else "unknown"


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


FILE_RESULTS_FLUSH_EVERY = 200    # 이 개수마다 파일 처리 결과 CSV를 flush 한다


class SafeArgumentDefaultsHelpFormatter(argparse.ArgumentDefaultsHelpFormatter):
    SENSITIVE_DESTINATIONS = {"aws_access_key", "aws_secret_key"}

    def _get_help_string(self, action):
        if action.dest in self.SENSITIVE_DESTINATIONS:
            return action.help
        return super()._get_help_string(action)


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
        print(f"  [경고] repair_zip.py 를 찾을 수 없어 {part_path.name} 의 목차를 "
              "되살릴 수 없습니다. backup.py와 같은 폴더에 두세요.", file=sys.stderr)
        return None

    try:
        members, warnings = repair_zip.scan_members(part_path)
        for w in warnings:
            print(f"  [경고] {w}", file=sys.stderr)
        if not members:
            return None
        fixed = Path(str(part_path) + ".fixed")
        written = repair_zip.rebuild(part_path, fixed, members)["written"]
        fixed.replace(part_path)
        return written
    except Exception as e:
        print(f"  [경고] 목차 재구성 실패 — {type(e).__name__}: {e}", file=sys.stderr)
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
                original_base = base[len(prefix) + 1:]
                keys.add(f"{prefix}/{original_base}" if prefix else original_base)
                break
    return keys


def zip_path_for(out: Path, run_tag: str, number: int) -> Path:
    suffix = "" if number == 1 else f"_{number}"
    return out / f"{run_tag}{suffix}.zip"


def next_free_zip_path(out: Path, run_tag: str, occupied: set[Path]) -> Path:
    number = 1
    while zip_path_for(out, run_tag, number) in occupied:
        number += 1
    return zip_path_for(out, run_tag, number)


# 발행할 zip 이름을 정한다. 그날 첫 발행이면 {날짜}.zip, 이미 있으면 {날짜}_2.zip, _3 ...
def next_zip_path(out: Path, run_tag: str) -> Path:
    return next_free_zip_path(out, run_tag, set(out.glob(f"{run_tag}*.zip")))


# 이전 실행의 .part가 복구될 자리까지 예약한 뒤 이번 실행의 zip 이름을 정한다.
# 로그/처리 결과 파일이 남아있는 이름도 다시 쓰지 않는다.
def next_run_zip_path(out: Path, log_dir: Path, run_tag: str) -> Path:
    occupied = set(out.glob(f"{run_tag}*.zip"))
    for part_path in sorted(out.glob(f"{run_tag}*.zip.part")):
        recovered_path = Path(str(part_path)[:-len(".part")])
        if recovered_path in occupied:
            recovered_path = next_free_zip_path(out, run_tag, occupied)
        occupied.add(recovered_path)

    candidate = next_free_zip_path(out, run_tag, occupied)
    while ((log_dir / f"{candidate.stem}_backup.log").exists()
           or (log_dir / f"{candidate.stem}_file_results.csv").exists()):
        occupied.add(candidate)
        candidate = next_free_zip_path(out, run_tag, occupied)
    return candidate


def zip_part_path(zip_path: Path) -> Path:
    return Path(str(zip_path) + ".part")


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


# 작업 스케줄러로 돌리면 stdout/stderr 가 어디에도 안 남아서 [복구]/[재시도]/[다운로드 실패]/결과가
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


def backup_log_dir(args, out: Path) -> Path:
    if not args.log_dir:
        return out / "logs"
    log_dir = Path(args.log_dir)
    return log_dir if log_dir.is_absolute() else out / log_dir


LEGACY_BACKUP_LOG_RE = re.compile(
    r"^(?P<run_tag>.+)_run_(?P<timestamp>\d{8}_\d{6})\.log$"
)
LEGACY_FILE_RESULTS_RE = re.compile(
    r"^(?P<run_tag>.+)_manifest_(?P<timestamp>\d{8}_\d{6})\.csv$"
)
LEGACY_ARCHIVE_PATH_RE = re.compile(r"저장 위치:\s+([^\r\n]+?\.zip)(?:\s|$)")


def available_legacy_stem(log_dir: Path, preferred: str, timestamp: str) -> str:
    candidate = preferred
    if not ((log_dir / f"{candidate}_backup.log").exists()
            or (log_dir / f"{candidate}_file_results.csv").exists()):
        return candidate

    candidate = f"{preferred}_legacy_{timestamp}"
    number = 2
    while True:
        if not ((log_dir / f"{candidate}_backup.log").exists()
                or (log_dir / f"{candidate}_file_results.csv").exists()):
            return candidate
        candidate = f"{preferred}_legacy_{timestamp}_{number}"
        number += 1


def legacy_archive_stem(log_path: Path, fallback: str) -> str:
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return fallback

    matches = LEGACY_ARCHIVE_PATH_RE.findall(text)
    if not matches:
        return fallback
    archive_name = Path(matches[-1].replace("\\", "/")).name
    return archive_name[:-len(".zip")] if archive_name.endswith(".zip") else fallback


# 구버전이 download 루트에 만든 실행 로그와 manifest를 새 logs 구조로 옮긴다.
# 실행 로그의 최종 저장 위치를 읽으므로 같은 실행의 실제 ZIP 이름을 그대로 사용한다.
def organize_legacy_log_files(out: Path, log_dir: Path) -> None:
    migrated_manifests = set()
    migrated = 0

    for old_log in sorted(out.glob("*_run_*.log")):
        match = LEGACY_BACKUP_LOG_RE.match(old_log.name)
        if not match:
            continue
        run_tag = match.group("run_tag")
        timestamp = match.group("timestamp")
        preferred = legacy_archive_stem(old_log, f"{run_tag}_{timestamp}_legacy")
        target_stem = available_legacy_stem(log_dir, preferred, timestamp)
        old_results = out / f"{run_tag}_manifest_{timestamp}.csv"

        try:
            shutil.move(str(old_log), str(log_dir / f"{target_stem}_backup.log"))
            migrated += 1
            if old_results.exists():
                shutil.move(str(old_results), str(log_dir / f"{target_stem}_file_results.csv"))
                migrated_manifests.add(old_results)
                migrated += 1
        except OSError as e:
            print(f"[로그 정리 경고] {old_log.name}: {e}", file=sys.stderr)

    # --no-log 실행 등으로 실행 로그 없이 남은 구형 manifest도 루트에서는 치운다.
    for old_results in sorted(out.glob("*_manifest_*.csv")):
        if old_results in migrated_manifests or not old_results.exists():
            continue
        match = LEGACY_FILE_RESULTS_RE.match(old_results.name)
        if not match:
            continue
        run_tag = match.group("run_tag")
        timestamp = match.group("timestamp")
        preferred = f"{run_tag}_{timestamp}_legacy"
        target_stem = available_legacy_stem(log_dir, preferred, timestamp)
        try:
            shutil.move(str(old_results), str(log_dir / f"{target_stem}_file_results.csv"))
            migrated += 1
        except OSError as e:
            print(f"[로그 정리 경고] {old_results.name}: {e}", file=sys.stderr)

    if migrated:
        print(f"[로그 정리] 이전 형식 파일 {migrated:,}개를 {log_dir}로 이동했습니다.")


# stdout/stderr 를 백업 실행 로그로도 흘리고, 원복하는 함수를 돌려준다.
def start_backup_log(args, log_dir: Path, artifact_stem: str, out: Path, run_tag: str):
    if args.no_log:
        return None

    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{artifact_stem}_backup.log"

    fh = log_path.open("x", encoding="utf-8")
    sink = _LogSink(fh)
    saved_out, saved_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = _Tee(saved_out, sink), _Tee(saved_err, sink)

    print(f"=== 실행 시작 {datetime.now().isoformat(timespec='seconds')} ===")
    print(f"  저장 폴더: {out}  실행 이름: {run_tag}")
    print(f"  연결 파일: {artifact_stem}")

    def close(final_stem: str):
        print(f"=== 실행 종료 {datetime.now().isoformat(timespec='seconds')} ===")
        sys.stdout, sys.stderr = saved_out, saved_err
        fh.close()
        final_path = log_dir / f"{final_stem}_backup.log"
        if final_path != log_path:
            log_path.replace(final_path)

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
                print(f"  [재시도 {attempt}/{GET_OBJECT_ATTEMPTS}] {key} — {type(e).__name__}: {e}. {wait:.0f}s 후 재시도",
                      file=sys.stderr)
                time.sleep(wait)
    raise last_err


# 1회 실행 = 이 함수 1회 호출. 실행 로그를 열고 본체를 돌린 뒤 반드시 닫는다.
def backup_output_dir(args) -> Path:
    out = Path(args.out or "download")
    return out if out.is_absolute() else Path(__file__).resolve().parents[2] / out


def run_backup(args) -> int:
    out = backup_output_dir(args)
    out.mkdir(parents=True, exist_ok=True)
    run_tag = args.run_tag or datetime.now().strftime("%Y-%m-%d")
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_dir = backup_log_dir(args, out)
    log_dir.mkdir(parents=True, exist_ok=True)
    organize_legacy_log_files(out, log_dir)

    archive_path = None
    if not args.no_archive and not args.dry_run:
        archive_path = next_run_zip_path(out, log_dir, run_tag)
        artifact_stem = archive_path.stem
    else:
        mode = "dry_run" if args.dry_run else "files"
        artifact_stem = f"{run_tag}_{ts}_{mode}"

    artifacts = {"stem": artifact_stem}
    close_log = start_backup_log(args, log_dir, artifact_stem, out, run_tag)
    try:
        return _run_backup(args, out, log_dir, run_tag, ts, archive_path, artifacts)
    except BaseException:
        if artifacts["stem"] == artifact_stem and (archive_path is None or not archive_path.exists()):
            artifacts["stem"] = f"{artifact_stem}_failed_{ts}"
        raise
    finally:
        if close_log is not None:
            close_log(artifacts["stem"])


# S3 를 훑어 대상 객체를 내려받는 본체
def _run_backup(args, out: Path, log_dir: Path, run_tag: str, ts: str,
                archive_path: Path | None, artifacts: dict) -> int:
    prefixes = [p.strip() for p in args.prefixes.split(",") if p.strip()]
    customer_ids = {c.strip() for c in os.environ.get("CUSTOMER_IDS", "").split(",") if c.strip()}
    print(f"  수집 항목: {', '.join(prefixes) if prefixes else '전체'}")
    print(f"  대상 고객사 ID: {', '.join(sorted(customer_ids)) if customer_ids else '전체'}")
    print(f"  실행 방식: {'대상 확인만 (다운로드하지 않음)' if args.dry_run else '다운로드'}")
    since = parse_date(args.since)
    until = parse_date(args.until)

    session_kwargs = {}
    if args.aws_region:
        session_kwargs["region_name"] = args.aws_region
    if args.aws_access_key and args.aws_secret_key:
        session_kwargs["aws_access_key_id"] = args.aws_access_key
        session_kwargs["aws_secret_access_key"] = args.aws_secret_key
    s3 = boto3.client("s3", **session_kwargs)

    # 미지정이면 최상위 prefix를 자동 조회한다. 루트 객체도 포함한다.
    if not prefixes:
        discovered = set()
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=args.bucket, Delimiter="/"):
            discovered.update(item["Prefix"][:-1] for item in page.get("CommonPrefixes", []))
            if any(not obj["Key"].endswith("/") for obj in page.get("Contents", [])):
                discovered.add("")
        prefixes = sorted(discovered)

    # --no-archive 값을 안주면 archive=True(zip 모드)가 기본으로 세팅됨.
    archive = not args.no_archive
    zf = None
    part_path = None
    archived_keys = set()
    archive_unrecovered = False       # 되살리지 못한 아카이브가 있었나 (종료코드에 반영)
    file_results_path = log_dir / f"{artifacts['stem']}_file_results.csv"
    if archive:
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
                    print(f"[복구] !! {done_zip.name} 의 목차를 재구성하지 못했습니다 — "
                          f"수동 확인 필요", file=sys.stderr)
                else:
                    with zipfile.ZipFile(done_zip) as z:
                        archived_keys |= keys_in_archive(z, prefixes)
                    print(f"[복구] 깨져 있던 {done_zip.name} 의 목차를 재구성했습니다 ({n:,}개)")

            # 강제 종료된 이전 실행이 .part 를 남겼으면, 이어붙이지 않고 그것부터 발행한다.
            # 완성된 아카이브를 다시 여는 일이 없어야 목차가 덮여 고아가 되는 일이 없다.
            for abandoned_part in sorted(out.glob(f"{run_tag}*.zip.part")):
                n = salvage_part(abandoned_part)
                if n is None:
                    archive_unrecovered = True
                    part_stem = Path(abandoned_part.stem).stem
                    broken = out / f"{part_stem}_broken_{ts}.zip"
                    abandoned_part.replace(broken)
                    print(f"[복구] !! 중단된 실행의 아카이브를 되살리지 못했습니다 — "
                          f"{broken.name} 으로 보존합니다. 수동 복구: "
                          f"python shadow_app/images/repair_zip.py {broken}", file=sys.stderr)
                elif n == 0:
                    abandoned_part.unlink()          # 아무것도 안 받고 죽은 빈 껍데기
                else:
                    # 발행 전에 키를 뽑아둔다. 인덱스에 커밋되지 못한 키들이라
                    # 이걸 놓치면 이번 실행이 같은 객체를 다시 받는다.
                    with zipfile.ZipFile(abandoned_part) as z:
                        archived_keys |= keys_in_archive(z, prefixes)
                    published = Path(str(abandoned_part)[:-len(".part")])
                    if published.exists():
                        published = next_zip_path(out, run_tag)
                    abandoned_part.replace(published)
                    print(f"[복구] 중단된 실행의 {n:,}개 항목을 {published.name} 으로 발행")

            # 이번 실행은 항상 새 아카이브로 시작한다 (append 아님)
            if archive_path is None:
                raise RuntimeError("발행할 ZIP 경로가 정해지지 않았습니다.")
            part_path = zip_part_path(archive_path)
            zf = zipfile.ZipFile(part_path, mode="w",
                                 compression=zipfile.ZIP_STORED, allowZip64=True)
            dest_desc = archive_path
        else:
            dest_desc = "(대상 확인만 수행 — ZIP을 만들지 않음)"
    else:
        run_out = out / run_tag
        run_out.mkdir(parents=True, exist_ok=True)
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
        print(f"[복구] 아카이브에만 있고 인덱스에 없던 키 {len(reconciled):,}개를 인덱스에 반영")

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

    # 파일 처리 결과 기록 — 기본은 '그 실행에서 실제로 일어난 일'만 남긴다(downloaded / failed).
    # skipped_* 는 매 실행마다 버킷 전량이 다시 나열되는 셈이라 파일이 무의미하게 커지고,
    # 정작 봐야 할 failed 행이 묻힌다. 집계는 실행 로그의 '=== 다운로드 결과 ===' 에 남는다.
    # 전량 기록이 필요하면 --full-results 를 준다.
    try:
        with file_results_path.open("x", newline="", encoding="utf-8") as mf:
            writer = csv.writer(mf)
            writer.writerow(["prefix", "customer_id", "key", "size", "last_modified", "status"])

            paginator = s3.get_paginator("list_objects_v2")
            stop = False
            for prefix in prefixes:
                if stop:
                    break
                print(f"[수집 항목] {prefix + '/' if prefix else '(최상위 경로)'} 파일 목록 조회 중...")
                listing = {"Bucket": args.bucket, "Prefix": prefix + "/" if prefix else ""}
                if not prefix:
                    listing["Delimiter"] = "/"
                for page in paginator.paginate(**listing):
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
                            if args.full_results:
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

                        # CUSTOMER_IDS가 설정된 경우에만 고객사 필터 적용
                        if customer_ids and cid not in customer_ids:
                            counts["skipped_customer"] += 1
                            if args.full_results:
                                writer.writerow([prefix, cid, key, size, last_modified, "skipped_customer"])
                            continue

                        # 중복 방지: 이전 실행 포함 이미 받은 키면 skip
                        if key in done_keys:
                            counts["skipped_exists"] += 1
                            if args.full_results:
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

                            if counts["downloaded"] % FILE_RESULTS_FLUSH_EVERY == 0:
                                mf.flush()

                        except ClientError as e:
                            code = e.response.get("Error", {}).get("Code", "")
                            counts["failed"] += 1
                            writer.writerow([prefix, cid, key, size, last_modified, f"failed:{code}"])
                            print(f"  [다운로드 실패] {key} — S3 오류 {code}", file=sys.stderr)

                        except Exception as e:
                            counts["failed"] += 1
                            writer.writerow([prefix, cid, key, size, last_modified, f"failed:{type(e).__name__}"])
                            print(f"  [다운로드 실패] {key} — {type(e).__name__}: {e}", file=sys.stderr)

    finally:
        if zf is not None:
            zf.close()
        # 여기까지 와야 완성본으로 공개된다. 교체는 원자적이라 반쯤 쓰인 zip 이 노출되지 않는다.
        # 실패로 중단됐어도 그때까지 받은 것은 이 시점에 zip 으로 나간다.
        if archive and part_path is not None and part_path.exists():
            if counts["downloaded"]:
                part_path.replace(archive_path)
                dest_desc = archive_path
            else:
                part_path.unlink()      # 받은 게 없으면 빈 zip 을 남기지 않는다
                dest_desc = "(받은 것이 없어 zip 을 만들지 않음)"
                result = "failed" if sys.exc_info()[0] is not None else "no_files"
                final_stem = f"{archive_path.stem}_{result}_{ts}"
                renamed_results = log_dir / f"{final_stem}_file_results.csv"
                file_results_path.replace(renamed_results)
                file_results_path = renamed_results
                artifacts["stem"] = final_stem

        # 인덱스는 반드시 '발행이 끝난 뒤에' 기록한다. 그래야
        #   인덱스에 있는 키 == 열리는 zip 안에 있는 키
        # 라는 불변식이 지켜진다. 발행 전에 커밋하면, 발행되지 못한 아카이브 안의 객체가
        # '이미 받음' 으로 남아 다시 받지 않게 되고 영영 못 여는 파일에 갇힌다.
        commit_keys()

    labels = {
        "downloaded": "다운로드 대상 (미실행)" if args.dry_run else "다운로드 완료",
        "skipped_exists": "이미 다운로드하여 제외",
        "skipped_filter": "지정한 기간 밖이라 제외",
        "skipped_customer": "선택한 고객사가 아니라 제외",
        "skipped_expired": "EXPIRED 표시로 제외",
        "failed": "다운로드 실패",
    }
    print("\n=== 대상 확인 결과 (단위: 파일) ===" if args.dry_run else "\n=== 다운로드 결과 (단위: 파일) ===")
    for k, v in counts.items():
        print(f"  {labels[k]}: {v:,}개")
    archive_note = " (zip, 무압축)" if archive and isinstance(dest_desc, Path) else ""
    print(f"  저장 위치: {dest_desc}{archive_note}")
    print(f"  파일 처리 결과: {file_results_path}")
    return 1 if (counts["failed"] or archive_unrecovered) else 0


def catch_up_needed(args, trigger, now: datetime) -> bool:
    # CronTrigger와 같은 시간대/일광절약시간 규칙으로 최근 예약 시각을 계산한다.
    due = trigger.get_next_fire_time(None, now - timedelta(days=2))
    latest = None
    while due is not None and due <= now:
        latest = due
        due = trigger.get_next_fire_time(due, due + timedelta(microseconds=1))
    if latest is None:
        return False
    state_path = backup_output_dir(args) / ".last_success.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("invalid state")
        completed = datetime.fromisoformat(state["completed_at"])
        if completed.tzinfo is None:
            raise ValueError("timezone missing")
        return state.get("schedule") != args.schedule or not latest <= completed <= now
    except FileNotFoundError:
        return True
    except (OSError, ValueError, KeyError, TypeError):
        logging.warning("성공 기록을 읽을 수 없어 보충 백업을 실행합니다: %s", state_path)
        return True


def run_scheduled_backup(args) -> None:
    if run_backup(args) != 0:
        raise RuntimeError("백업 실패: 성공 기록을 갱신하지 않습니다.")
    if args.dry_run or args.limit:
        return
    out = backup_output_dir(args)
    out.mkdir(parents=True, exist_ok=True)
    state_path = out / ".last_success.json"
    temp_path = out / ".last_success.json.tmp"
    state = {"completed_at": datetime.now(timezone.utc).isoformat(), "schedule": args.schedule}
    with temp_path.open("w", encoding="utf-8") as fh:
        json.dump(state, fh)
        fh.flush()
        os.fsync(fh.fileno())
    temp_path.replace(state_path)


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
    trigger = CronTrigger(hour=hour, minute=minute, timezone=scheduler.timezone)
    if args.catch_up and catch_up_needed(args, trigger, datetime.now(timezone.utc)):
        print("[보충 실행] 놓친 예약 또는 성공 기록 없음 — 지금 한 번 백업합니다.", flush=True)
        try:
            run_scheduled_backup(args)
        except Exception:
            logging.exception("보충 백업 실패. 다음 예약 또는 재기동 시 다시 시도합니다.")
    scheduler.add_job(
        run_scheduled_backup, trigger, args=[args], id="backup",
        max_instances=1,          
        coalesce=True,            
        misfire_grace_time=3600, 
    )
    tz_name = datetime.now().astimezone().tzname()
    print(f"[예약 실행] 매일 {hour:02d}:{minute:02d} ({tz_name}) 실행 대기 — Ctrl+C 로 종료", flush=True)

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        print("\n[예약 실행] 종료")
    return 0


# CLI 옵션 정의 및 파싱
def build_arg_parser() -> argparse.ArgumentParser:
    argParser = argparse.ArgumentParser(
        description="eKYC S3 Image backup",
        formatter_class=SafeArgumentDefaultsHelpFormatter,
    )
    argParser.add_argument("--bucket", default=os.environ.get("AWS_BUCKET_NAME"), help="S3 버킷명")
    argParser.add_argument("--aws-region", default=os.environ.get("AWS_REGION"), help="AWS 리전")
    argParser.add_argument("--aws-access-key", default=os.environ.get("AWS_ACCESS_KEY"), help="AWS access key (미지정 시 기본 자격증명 체인/instance role 사용)")
    argParser.add_argument("--aws-secret-key", default=os.environ.get("AWS_SECRET_KEY"), help="AWS secret key")
    argParser.add_argument("--prefixes", default=os.environ.get("PREFIXES", "").strip() or "shadow",
                           help="쉼표 구분 prefix 목록 (기본: shadow, --prefixes ''를 지정하면 전체)")
    argParser.add_argument("--out", default=os.environ.get("OUT_DIR") or "download", help="저장 경로 (상대경로는 프로젝트 루트 기준, 기본: download)")
    argParser.add_argument("--since", default=None, help="S3 LastModified 하한 (YYYY-MM-DD 또는 ISO-8601)")
    argParser.add_argument("--until", default=None, help="S3 LastModified 상한 (YYYY-MM-DD 또는 ISO-8601)")
    argParser.add_argument("--no-archive", action="store_true", help="zip 으로 묶지 않고 낱개 파일로 저장 (기본은 날짜별 zip)")
    argParser.add_argument("--limit", type=int, default=0, help="처리 개수 제한(테스트용). 0=무제한")
    argParser.add_argument("--run-tag", default=None, help="이번 실행 결과를 담을 하위 폴더명(기본: 오늘 날짜 YYYY-MM-DD)")
    argParser.add_argument("--dry-run", action="store_true", help="다운로드/저장 없이 대상만 나열")
    argParser.add_argument("--schedule", default=None, metavar="HH:MM", help="매일 이 시각(로컬 타임존)에 실행하며 상주. 미지정 시 한 번 실행하고 종료")
    argParser.add_argument("--catch-up", action="store_true", help="기동 시 놓친 예약을 한 번 보충 (--schedule 필수)")
    argParser.add_argument("--full-results", "--full-manifest", dest="full_results", action="store_true",
                           help="파일 처리 결과 CSV에 skipped_* 행까지 전부 남긴다 (기본: downloaded/failed 만)")
    argParser.add_argument("--log-dir", default=os.environ.get("LOG_DIR"),
                           help="백업 로그와 파일 처리 결과 CSV 폴더 (기본: --out/logs, 상대경로는 --out 기준)")
    argParser.add_argument("--no-log", action="store_true", help="실행 로그 파일을 만들지 않는다")
    argParser.add_argument("--env-file", default=None, help="로드할 env 파일 경로 (기본: 프로젝트 루트 .env)")
    return argParser


def main() -> int:
    install_signal_handlers()

    env_file = resolve_env_file(Path(__file__).resolve().parent)
    load_dotenv(env_file, override=False, interpolate=False)

    parser = build_arg_parser()
    args = parser.parse_args()
    if args.catch_up and (not args.schedule or args.dry_run or args.limit):
        parser.error("--catch-up은 --schedule과 함께 사용하며 --dry-run 또는 0이 아닌 --limit과 함께 사용할 수 없습니다.")

    if not args.bucket:
        sys.exit("--bucket (또는 .env 의 AWS_BUCKET_NAME) 이 필요합니다.")

    schedule_at = parse_schedule(args.schedule) if args.schedule else None
    parse_date(args.since)
    parse_date(args.until)

    if schedule_at is None:
        return run_backup(args)
    
    return run_scheduled(args, *schedule_at)


if __name__ == "__main__":
    raise SystemExit(main())
