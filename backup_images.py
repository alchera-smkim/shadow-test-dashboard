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
# csv: 감사로그(manifest_*.csv)를 쓸 때 쓰는 표준 라이브러리.
# 그냥 문자열을 콤마로 이어붙여 쓸 수도 있지만, csv 모듈을 쓰면 값 안에 콤마/줄바꿈이
# 있어도 알아서 이스케이프 처리해줘서 더 안전하다.
import logging
import os
import re
import shutil
import sys
import zipfile
from datetime import datetime, timedelta, timezone
# datetime 모듈에서 3가지를 가져옴:
#   datetime  — 특정 시점(년월일시분초)을 표현하는 클래스. datetime.now() 로 "지금"을 얻음.
#   timedelta — 시간 간격(예: "30일 전"). datetime 끼리 빼거나 더할 때 씀.
#   timezone  — 시간대(UTC 등)를 표현. tz-aware(시간대 정보 포함) datetime 을 만들 때 씀.
from pathlib import Path

try:
    import boto3
    from botocore.exceptions import ClientError
except ImportError:
    sys.exit("boto3 가 필요합니다. `pip install -r requirements.txt` 를 먼저 실행하세요.")


DEFAULT_PREFIXES = ["id_crop", "selfie", "liveness"]

# 저장 대상 고객사 화이트리스트 (customer_id = DB 스키마 kyc{id} 의 id, default_db.customers.id 와 동일).
# 2026-08-18 확정: 이 5개사 이미지만 저장(나머지는 skipped_customer 로 스킵).
# 값(회사명)은 참고용 주석 — 필터링은 키(customer_id)로만 한다.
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
RUN_TAG_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})")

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


def parse_customer_id(key: str) -> str:
    """object key basename '{customerId}_{userId}_{nano}.ext' 에서 customerId 추출.

    customerId 는 고객사 번호이며 DB 스키마명 kyc{id} 의 id 와 같다.
    (예: 'selfie/255_1_10883022262224095' → '255' → kyc255)

    운영 데이터 실측(2026-08, 7개 스키마 1,861건) 기준 98.7% 가 이 형식이라
    manifest 의 customer_id 열로 고객사별 집계가 가능하다. 나머지는 '_' 구분자가
    없는 SHA-256 형태의 구데이터로, 아래에서 'unknown' 으로 떨어진다.
    """
    basename = key.rsplit("/", 1)[-1]
    # str.rsplit("/", 1) — split과 비슷하지만 "뒤에서부터" 딱 1번만 자름.
    # 예: "selfie/1234_abcd.jpg" → ["selfie", "1234_abcd.jpg"], [-1] 로 마지막(파일명)만 가져옴.
    # 이렇게 하면 S3 키에 슬래시가 여러 번 있어도 마지막 "/" 뒤쪽만 정확히 뽑을 수 있다.
    head = basename.split("_", 1)[0]
    # "1234_abcd.jpg" 를 "_" 기준 앞쪽 1번만 잘라서 ["1234", "abcd.jpg"], [0]으로 앞부분("1234")만.
    return head if head.isdigit() else "unknown"
    # 삼항 표현식(조건부 표현식): "A if 조건 else B" — 조건이 참이면 A, 거짓이면 B.
    # str.isdigit() — 문자열이 전부 숫자로만 되어 있으면 True.
    # 숫자가 아니면(= '_' 없는 SHA-256 형태 구데이터) "unknown" 으로 처리.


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


def dest_dir_for(out: Path, cid: str, prefix: str) -> Path:
    """{cid}/{prefix} 로 저장 — 고객사 단위 이관·삭제가 폴더 하나로 되게.

    cid 는 parse_customer_id() 결과(고객사 번호, 못 뽑으면 'unknown').
    zip 모드도 같은 구조를 멤버 경로로 쓴다(run_backup 의 zf.writestr 참고).
    """
    return out / cid / prefix


def purge_expired(out: Path, retention_days: int, dry_run: bool) -> int:
    """보관기간 지난 산출물 파기 (개인정보 최소보관). 반환: 파기한 항목 수.

    기준은 파일 mtime 이 아니라 **이름의 날짜**다 — zip 은 같은 날 재실행 시 append 되어
    mtime 이 갱신되므로 수집일과 어긋난다.

    날짜 이름이 아닌 것은 건드리지 않는다:
      - .downloaded_keys.txt (인덱스) — 지우면 전량 재다운로드가 된다
      - 커스텀 --run-tag 산출물 — 보관기간을 판단할 근거가 없다
    """
    cutoff = (datetime.now() - timedelta(days=retention_days)).date()
    # datetime.now() — 현재 시각. timedelta(days=N) 을 빼면 "N일 전" 시각이 나온다.
    # .date() — datetime 에서 날짜 부분만(시간 제외) 뽑아냄. cutoff = "이 날짜보다 오래되면 삭제".
    removed = 0
    for p in sorted(out.iterdir()):
        # Path.iterdir() — 그 폴더 바로 아래에 있는 파일/폴더들을 순회하는 이터레이터(제너레이터)로 반환.
        # sorted(...) — 이름 순으로 정렬(그래야 로그 출력 순서가 예측 가능해짐). p 는 각각 Path 객체.
        m = RUN_TAG_DATE.match(p.name)
        # Path.name — 경로의 마지막 요소(파일/폴더 이름만, 상위 경로 제외).
        # 정규식.match(문자열) — 문자열 맨 앞부터 패턴이 매칭되는지 검사, 매칭 객체(Match) 또는 None 반환.
        if not m:
            continue
            # 이름이 YYYY-MM-DD 로 시작 안 하면(=인덱스 파일이나 커스텀 run-tag 등) 건드리지 않고 넘어감.
        try:
            tag_date = datetime.strptime(m.group(1), "%Y-%m-%d").date()
            # m.group(1) — 정규식의 첫 번째 괄호 그룹(즉 "YYYY-MM-DD" 부분 문자열)을 꺼냄.
        except ValueError:
            continue
        if tag_date >= cutoff:
            continue
            # 그 파일의 날짜가 cutoff(기준일)보다 같거나 최신이면 아직 보관기간 안 지남 → 건너뜀.

        if dry_run:
            print(f"  [retention] {p.name} — 삭제 대상 (dry-run, 실제로 안 지움)")
            # f-string — f"...{표현식}..." 안의 중괄호에 변수/표현식 값을 그대로 문자열에 끼워넣는다.
            #   "문자열" + str(변수) 로 이어붙이는 것보다 훨씬 간결해서 최신 파이썬에서 널리 쓰임.
            removed += 1
            continue
        try:
            if p.is_dir():
                shutil.rmtree(p)
                # Path.is_dir() — 이게 폴더인지 확인. 폴더면 shutil.rmtree 로 안의 내용까지 통째로 삭제.
            else:
                p.unlink()
                # Path.unlink() — 파일 하나를 삭제(os.remove 와 같은 효과).
            print(f"  [retention] {p.name} — 삭제됨")
            removed += 1
        except OSError as e:
            print(f"  [retention] {p.name} — 삭제 실패: {e}", file=sys.stderr)
            # OSError — 파일 삭제 중 권한 문제 등으로 실패했을 때의 예외.
            # print(..., file=sys.stderr) — 기본은 표준출력(stdout)에 찍히는데, file= 로 지정하면
            # 표준에러(stderr)로 보낼 수 있다. 에러/경고성 메시지는 stderr로 분리하는 게 관례.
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
    p.add_argument("--retention-days", type=int, default=env_int("RETENTION_DAYS", 0), metavar="N",
                   help="실행 후, 이름 날짜가 N일보다 오래된 {날짜}.zip/manifest 를 파기. 0=파기 안 함")
    p.add_argument("--schedule", default=None, metavar="HH:MM", help="매일 이 시각(로컬 타임존)에 실행하며 상주. 미지정 시 한 번 실행하고 종료")
    p.add_argument("--env-file", default=None, help="로드할 env 파일 경로 (기본: 스크립트 옆 .env)")
    return p


def parse_schedule(value: str):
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

    # --no-archive 를 안 줬으면(False) archive=True(기본 zip 모드).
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
                    if args.limit and counts["downloaded"] >= args.limit:
                        stop = True
                        break
                        # args.limit 이 0이면(무제한) 이 if 는 항상 False(0은 falsy)라 통과.
                        # limit 이 설정돼 있고 이미 그만큼 받았으면 stop 플래그를 세우고 안쪼루프 탈출.
                    key = obj["Key"]
                    last_modified = obj["LastModified"]
                    size = obj["Size"]
                    # obj 는 boto3 가 주는 딕셔너리. ["Key"] 처럼 대괄호로 값 접근(그 키가 없으면 KeyError).

                    if key.endswith("/"):
                        continue
                        # S3 에서 "폴더처럼 보이는 것"은 실제로 끝이 "/"로 끝나는 크기 0인 객체일 수 있어서
                        # 그런 건 실제 이미지 파일이 아니므로 건너뜀.
                    if EXPIRED_SENTINEL in key:
                        counts["skipped_expired"] += 1
                        writer.writerow([prefix, "", key, size, last_modified, "skipped_expired"])
                        continue
                        # "in" 연산자 — 문자열/리스트/집합 등에 특정 값이 포함되어 있는지 검사.
                        # 여기선 키 문자열 안에 "EXPIRED" 라는 단어가 포함돼 있는지 확인.
                    if since and last_modified < since:
                        counts["skipped_filter"] += 1
                        continue
                    if until and last_modified > until:
                        counts["skipped_filter"] += 1
                        continue
                        # since/until 이 None 이 아니고(사용자가 지정했고), 그 날짜 범위 밖이면 건너뜀.
                        # datetime 객체는 <, > 비교가 가능해서 날짜끼리 직접 비교할 수 있다.

                    cid = parse_customer_id(key)   # manifest 기록용 (고객사 번호. 구데이터는 unknown)

                    # 고객사 화이트리스트: 대상 5개사가 아니면 저장하지 않음(unknown 포함)
                    if cid not in customer_ids:
                        counts["skipped_customer"] += 1
                        writer.writerow([prefix, cid, key, size, last_modified, "skipped_customer"])
                        continue

                    # 중복 방지: 이전 실행 포함 이미 받은 키면 skip
                    if key in done_keys:
                        counts["skipped_exists"] += 1
                        writer.writerow([prefix, cid, key, size, last_modified, "skipped_exists"])
                        continue
                        # done_keys 가 set 이라 "key in done_keys" 검사가 아주 빠르다.

                    base = key.rsplit("/", 1)[-1]

                    if args.dry_run:
                        counts["downloaded"] += 1
                        writer.writerow([prefix, cid, key, size, last_modified, "dry_run"])
                        continue
                        # dry-run 모드면 실제로 받지 않고 "받을 대상"이라는 것만 카운트/기록하고 넘어감.

                    try:
                        # 복호화하지 않고 암호화 원본을 .enc 로 저장(decrypt.py 로 나중에 복호화)
                        data = s3.get_object(Bucket=args.bucket, Key=key)["Body"].read()
                        # s3.get_object(...) — 실제로 그 객체(파일)를 S3 에서 다운로드하는 API 호출.
                        # 반환값은 딕셔너리인데 ["Body"] 는 파일 내용을 스트리밍으로 담고 있는 객체.
                        # .read() — 그 스트림을 전부 읽어서 실제 바이트(bytes)로 메모리에 가져옴.
                        if archive:
                            # zip 안에 {고객사}/{prefix}/{파일명} 으로 넣음
                            # (--no-archive 의 폴더 구조와 동일 — dest_dir_for 참고)
                            zf.writestr(f"{cid}/{prefix}/{base}.enc", data)
                            # ZipFile.writestr(zip 안 경로, bytes) — 파일을 디스크에 따로 안 만들고
                            # 바로 zip 안에 그 이름으로 데이터를 써넣는다.
                        else:
                            dest_dir = dest_dir_for(run_out, cid, prefix)
                            dest_dir.mkdir(parents=True, exist_ok=True)
                            (dest_dir / f"{base}.enc").write_bytes(data)
                            # Path.write_bytes(데이터) — bytes 를 그 경로의 파일로 그냥 저장(open+write+close 를 한 번에).
                        done_keys.add(key)
                        # set.add(값) — 집합에 새 값을 추가. 이후 실행에서 이 key 는 done_keys 안에 있게 됨.
                        index_fh.write(key + "\n")
                        index_fh.flush()
                        # 파일 write() 은 기본적으로 버퍼에만 쌓이고 바로 디스크에 안 써질 수 있는데,
                        # flush() 로 즉시 디스크에 반영시킴 — 중간에 프로그램이 죽어도 지금까지
                        # 받은 것까지는 인덱스에 확실히 남도록.
                        counts["downloaded"] += 1
                        writer.writerow([prefix, cid, key, size, last_modified, "downloaded"])
                    except ClientError as e:
                        code = e.response.get("Error", {}).get("Code", "")
                        # e.response — boto3 예외 객체가 들고 있는 원본 AWS 에러 응답(딕셔너리).
                        # .get("Error", {}).get("Code", "") — 중첩 딕셔너리에서 안전하게 값을 꺼내는 패턴.
                        #   ["Error"]["Code"] 처럼 바로 접근하면 그 키가 없을 때 KeyError 가 나므로,
                        #   .get(키, 기본값) 을 체이닝해서 "없으면 빈 딕셔너리/빈 문자열"로 안전하게 처리.
                        counts["failed"] += 1
                        writer.writerow([prefix, cid, key, size, last_modified, f"failed:{code}"])
                        print(f"  [skip] {key} — S3 오류 {code}", file=sys.stderr)
                    except Exception as e:
                        counts["failed"] += 1
                        writer.writerow([prefix, cid, key, size, last_modified, f"failed:{type(e).__name__}"])
                        print(f"  [fail] {key} — {type(e).__name__}: {e}", file=sys.stderr)
                        # ClientError(AWS 관련 에러)는 위에서 먼저 잡고, 그 외 모든 예외(Exception)는
                        # 여기서 한 번 더 잡는다 — except 는 위에서부터 순서대로 매칭을 검사하므로,
                        # 더 구체적인 예외(ClientError)를 먼저 쓰고 포괄적인 예외(Exception)를 나중에 둔다.
                        # type(e).__name__ — 예외 객체의 클래스 이름을 문자열로("ValueError" 등).

    if zf:
        zf.close()
        # zf 가 None 이 아니면(=zip 모드로 실제 파일을 열었으면) 명시적으로 닫아서 디스크에 최종 반영.
        # (with 문을 안 쓰고 위에서 zipfile.ZipFile(...) 을 직접 열었기 때문에 수동으로 닫아줘야 함)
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
        # dict.items() — 딕셔너리를 (키, 값) 쌍으로 순회. k=카운터 이름, v=그 값.
    print(f"  저장 위치: {dest_desc}{' (zip, 무압축)' if archive else ''}")
    # f-string 안에 삼항 표현식을 그대로 넣은 예: archive 가 True면 " (zip, 무압축)" 문자열을,
    # False면 빈 문자열을 그 자리에 끼워넣음.
    print(f"  manifest: {manifest_path}")
    return 1 if counts["failed"] else 0
    # 실패가 하나라도 있으면(0이 아니면 truthy) 종료코드 1(비정상), 없으면 0(정상)을 반환.
    # 이 반환값은 main() 을 거쳐 결국 프로세스의 종료 코드가 된다(셸에서 $? 로 확인 가능한 값).


def run_scheduled(args, hour: int, minute: int) -> int:
    """매일 hour:minute 에 run_backup 을 호출하며 상주한다.

    APScheduler 는 상주 모드에서만 필요하므로 여기서 지연 import 한다
    (일회성 실행은 boto3 만으로 돌아야 함).
    타임존은 프로세스의 로컬 타임존을 따른다 — Docker 에서는 compose 의 TZ 가 정한다.
    """
    try:
        from apscheduler.schedulers.blocking import BlockingScheduler
        from apscheduler.triggers.cron import CronTrigger
        # "지연 import(lazy import)" — 보통 import 는 파일 맨 위에 다 몰아 쓰는데, 여기선
        # 함수 안에서 필요한 시점에만 import 한다. 이렇게 하면 --schedule 을 안 쓰는 일반
        # 1회 실행에서는 APScheduler 가 설치 안 되어 있어도 이 함수 자체가 호출되지 않으니 문제없음.
    except ImportError:
        sys.exit("--schedule 에는 APScheduler 가 필요합니다. "
                 "`pip install -r requirements.txt` 를 먼저 실행하세요.")

    # 스케줄러가 삼킨 작업 예외를 로그로 볼 수 있게 한다.
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # logging.basicConfig — 파이썬 표준 logging 의 기본 설정을 한 번에 지정.
    #   level=logging.INFO — INFO 레벨 이상(INFO, WARNING, ERROR 등)의 로그만 출력.
    #   format="..." — 로그 한 줄의 형식. %(asctime)s=시각, %(levelname)s=레벨, %(name)s=로거이름,
    #     %(message)s=실제 메시지. APScheduler 내부에서 예외가 나면 이 설정을 통해 콘솔에 보임.

    scheduler = BlockingScheduler()
    # BlockingScheduler — 이 객체의 .start() 를 호출하면 그 자리에서 계속 대기하며(블로킹)
    # 스케줄된 시각마다 등록된 작업을 실행. 별도 스레드로 백그라운드 실행되는 버전도 있지만,
    # 이 스크립트는 "이 프로세스가 곧 스케줄러"라서 블로킹 버전을 씀.
    scheduler.add_job(
        run_backup, CronTrigger(hour=hour, minute=minute), args=[args], id="backup",
        # add_job(함수, 트리거, args=[함수에 넘길 인자들], id="식별자", ...)
        # CronTrigger(hour=3, minute=0) — "매일 3시 0분"을 뜻하는 크론(cron) 스타일 트리거.
        # args=[args] — run_backup(args) 를 호출할 때 넘길 인자를 리스트로 지정
        #   (여기 args 는 이 함수의 매개변수 args, 즉 argparse 로 파싱된 CLI 옵션들을 그대로 재사용).
        max_instances=1,          # 앞 실행이 안 끝났으면 겹쳐 돌리지 않음
        coalesce=True,            # 밀린 실행이 여러 건이어도 한 번만
        misfire_grace_time=3600,  # 최대 1시간까지는 늦게라도 실행 (S3 삭제 경계 09:00 KST 이전)
    )
    tz_name = datetime.now().astimezone().tzname()
    # .astimezone() — naive(시간대 없는) datetime 을 시스템의 로컬 시간대를 붙인 것으로 변환.
    # .tzname() — 그 시간대의 이름(예: "KST")을 문자열로 가져옴. 로그에 표시할 용도로만 씀.
    print(f"[schedule] 매일 {hour:02d}:{minute:02d} ({tz_name}) 실행 대기 — Ctrl+C 로 종료",
          flush=True)
    # f-string 안의 {hour:02d} — 포맷 스펙. "02d" 는 "정수를 최소 2자리로, 부족하면 0으로 채워서"
    #   출력하라는 뜻(3 → "03"). 시각 표시를 항상 두 자리로 맞추기 위함.
    # flush=True — print 는 기본적으로 출력 버퍼링이 될 수 있는데, 즉시 화면/로그에 나오도록 강제.
    try:
        scheduler.start()
        # 이 줄에서 프로그램이 "멈춰서" 계속 대기 상태가 된다(블로킹). Ctrl+C 를 누르거나
        # 컨테이너가 종료 신호를 받을 때까지 여기서 계속 머문다.
    except (KeyboardInterrupt, SystemExit):
        print("\n[schedule] 종료")
        # except 뒤에 괄호로 여러 예외 타입을 묶으면 "이 중 아무거나 발생하면 잡아라"는 뜻.
        # KeyboardInterrupt — Ctrl+C 눌렀을 때 발생하는 예외.
        # SystemExit — sys.exit() 이나 프로세스 종료 신호로 발생하는 예외.
    return 0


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
    
    if args.retention_days < 0:
        sys.exit(f"--retention-days 는 0 이상이어야 합니다: {args.retention_days}")

    if schedule_at is None:
        return run_backup(args)
    
    return run_scheduled(args, *schedule_at)


if __name__ == "__main__":
    raise SystemExit(main())