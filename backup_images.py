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
# argparse: CLI 인자를 정의하고 파싱하는 표준 라이브러리.
# `--bucket`, `--limit 5` 같은 옵션들을 여기서 다 처리한다 (build_arg_parser 함수 참고).
import csv
# csv: 감사로그(manifest_*.csv)를 쓸 때 쓰는 표준 라이브러리.
# 그냥 문자열을 콤마로 이어붙여 쓸 수도 있지만, csv 모듈을 쓰면 값 안에 콤마/줄바꿈이
# 있어도 알아서 이스케이프 처리해줘서 더 안전하다.
import logging
# logging: print() 대신 로그 레벨(INFO/WARNING/ERROR)과 타임스탬프를 붙여 출력하는 표준 라이브러리.
# 여기서는 APScheduler(상주 모드)가 내부적으로 예외를 조용히 삼키는 걸 방지하려고 설정한다.
import os
# os: 환경변수를 읽는 os.environ 이 핵심. .env 파일 값도 결국 os.environ 에 집어넣어서 쓴다.
import re
# re: 정규표현식(regular expression). 파일명이 'YYYY-MM-DD' 로 시작하는지 검사할 때 씀(RUN_TAG_DATE).
import shutil
# shutil: 파일시스템 고수준 유틸. 여기서는 shutil.rmtree() 로 폴더를 통째로 삭제할 때 씀
# (os.remove 는 파일 하나만 지우고, 폴더 전체를 지우려면 rmtree 가 필요).
import sys
# sys: 프로그램 종료(sys.exit), 표준에러 출력(sys.stderr), CLI 인자 원본 리스트(sys.argv) 등에 씀.
import zipfile
# zipfile: zip 압축파일을 만들고 그 안에 파일을 추가하는 표준 라이브러리.
from datetime import datetime, timedelta, timezone
# datetime 모듈에서 3가지를 가져옴:
#   datetime  — 특정 시점(년월일시분초)을 표현하는 클래스. datetime.now() 로 "지금"을 얻음.
#   timedelta — 시간 간격(예: "30일 전"). datetime 끼리 빼거나 더할 때 씀.
#   timezone  — 시간대(UTC 등)를 표현. tz-aware(시간대 정보 포함) datetime 을 만들 때 씀.
from pathlib import Path
# pathlib.Path: 파일 경로를 문자열이 아니라 "객체"로 다루는 최신 방식.
# 예: Path("a") / "b" 는 "a/b" 문자열을 만드는 것과 같은 효과이지만,
#     OS(윈도우 \\ vs 맥/리눸스 /)에 맞게 알아서 구분자를 처리해준다.

try:
    import boto3
    from botocore.exceptions import ClientError
except ImportError:
    sys.exit("boto3 가 필요합니다. `pip install -r requirements.txt` 를 먼저 실행하세요.")
# try/except ImportError 패턴:
#   import 는 해당 라이브러리가 설치되어 있지 않으면 ImportError 를 던진다.
#   여기서는 그걸 잡아서(catch) "설치가 안 됐다"는 알아보기 쉬운 한글 메시지로 바꿔서 종료한다.
#   이렇게 안 하면 사용자는 "ModuleNotFoundError: No module named 'boto3'" 같은
#   생소한 에러만 보게 된다.
# sys.exit(문자열) 을 하면: 그 문자열을 표준에러(stderr)로 출력하고, 프로세스를 종료코드 1로 끝낸다.
#
# boto3        — AWS 공식 SDK. S3 버킷에 접근(목록 조회 s3.list_objects_v2, 다운로드 s3.get_object)할 때 씀.
# botocore     — boto3 의 내부 구현 라이브러리. ClientError 는 "AWS 쪽에서 에러 응답이 왔을 때"
#                (권한 없음/버킷 없음/객체 없음 등) boto3 가 던지는 예외 타입.


# 기본 대상: 얼굴류만. id_card(신분증 원본)는 목적 초과·용량 커서 제외.
DEFAULT_PREFIXES = ["id_crop", "selfie", "liveness"]
# 모듈 최상위에 있는 변수 = "상수"처럼 취급되는 전역 변수. 파이썬엔 진짜 상수 문법이 없어서
# 관례상 대문자 스네이크케이스(DEFAULT_PREFIXES)로 써서 "이건 안 바꾸는 값"이라는 걸 표시한다.
# 이 리스트는 --prefixes 옵션의 기본값으로 쓰인다(build_arg_parser 참고).
EXPIRED_SENTINEL = "EXPIRED"  # ExpiredValue.VALUE — 만료 처리된 URL 값
# "센티널(sentinel) 값" = 특별한 의미를 표시하기 위해 정해둔 값. 여기서는 S3 키 문자열 안에
# "EXPIRED" 라는 단어가 들어있으면 "이미 만료 처리된 객체"로 판단하고 건너뛴다는 뜻.

# 파기 대상 이름 앞머리: '{YYYY-MM-DD}.zip', '{YYYY-MM-DD}_manifest_*.csv', '{YYYY-MM-DD}/'
RUN_TAG_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
# re.compile(패턴) — 정규표현식을 미리 컴파일해서 변수에 저장. 나중에 RUN_TAG_DATE.match(문자열)로
# 재사용하면, 매번 패턴을 새로 해석하지 않아 조금 더 빠르고 코드도 깔끔해진다.
# r"..." — "raw string". 문자열 안의 \ 를 이스케이프 문자로 취급하지 않고 그대로 둔다.
#          정규식엔 \d 같은 표현이 많아서 raw string을 안 쓰면 매번 \\d 로 써야 해서 관례적으로 씀.
# 패턴 뜻: ^ (문자열 맨 앞부터) \d{4} (숫자 4개) - \d{2} (숫자 2개) - \d{2} (숫자 2개)
#          즉 "YYYY-MM-DD" 형식으로 시작하는지 검사. (...) 괄호는 "그룹"이라서 나중에
#          m.group(1) 로 그 매칭된 날짜 부분만 뽑아낼 수 있다.


def resolve_env_file(script_dir: Path) -> Path:
    """로드할 env 파일 경로 결정 — 기본은 스크립트 옆의 .env.
    (argparse 기본값을 채우기 전에 호출돼야 해서 sys.argv 를 직접 pre-scan 한다.)
    """
    # 함수 시그니처의 `script_dir: Path` 와 `-> Path` 는 "타입 힌트(type hint)".
    # 파이썬은 이걸 강제로 검사하지 않지만(주석처럼 사람이 읽기 위한 용도),
    # IDE 가 자동완성/에러표시를 해주는 데 쓰인다. 실제 실행에는 영향 없음.
    argv = sys.argv[1:]
    # sys.argv 는 프로그램 실행 시 넘어온 전체 인자 리스트. sys.argv[0] 은 스크립트 파일명 자신이라
    # [1:] 로 그걸 빼고 "사용자가 실제로 입력한 인자들"만 가져온다.
    # 예: `python backup_images.py --limit 5` 라면 sys.argv == ["backup_images.py", "--limit", "5"]
    #     argv == ["--limit", "5"]
    for i, a in enumerate(argv):
        # enumerate(리스트) — 리스트를 순회하면서 (인덱스, 값) 쌍을 동시에 준다.
        # i = 인덱스(0부터), a = 그 위치의 값.
        if a == "--env-file" and i + 1 < len(argv):
            # "--env-file /path/to/.env" 처럼 옵션과 값이 공백으로 분리된 형태를 처리.
            # i + 1 < len(argv) 는 "다음 인덱스가 리스트 범위 안에 있는지" 안전하게 확인
            # (--env-file 이 맨 마지막 인자라서 값이 없는 경우를 방지).
            return Path(argv[i + 1])
        if a.startswith("--env-file="):
            # "--env-file=/path/to/.env" 처럼 = 로 붙은 형태를 처리.
            # str.startswith(prefix) — 문자열이 그 접두어로 시작하는지 True/False 반환.
            return Path(a.split("=", 1)[1])
            # str.split("=", 1) — "=" 기준으로 딱 1번만 나눔(maxsplit=1).
            # 그래서 "--env-file=/a=b" 처럼 값 안에 = 가 더 있어도 첫 = 에서만 자른다.
            # [1] 은 나눈 결과 리스트의 두 번째 요소(=오른쪽 부분)를 가져옴.
    return script_dir / ".env"  # 없어도 load_dotenv 가 조용히 무시
    # Path 객체 / "문자열" — 경로를 이어붙이는 연산자 오버로딩. os.path.join(script_dir, ".env") 와 동일 효과.


def load_dotenv(path: Path) -> None:
    """의존성 없는 간단한 .env 로더. 이미 설정된 실제 환경변수가 우선(setdefault)."""
    # "-> None" 은 이 함수가 값을 반환하지 않고 그냥 부수효과(환경변수 설정)만 한다는 뜻.
    if not path.exists():
        return
        # Path.exists() — 그 경로에 실제 파일/폴더가 있는지 True/False.
        # .env 가 없으면 그냥 조용히 아무것도 안 하고 함수를 끝낸다(early return 패턴).
    for raw in path.read_text(encoding="utf-8").splitlines():
        # Path.read_text(encoding=...) — 파일을 한 번에 통째로 문자열로 읽음.
        # .splitlines() — 그 문자열을 줄바꿈 기준으로 잘라서 리스트로 만듦(줄바꿈 문자는 제거됨).
        line = raw.strip()
        # str.strip() — 문자열 앞뒤의 공백(스페이스, 탭, 줄바꿈 등)을 제거.
        if not line or line.startswith("#") or "=" not in line:
            continue
            # continue — for 루프에서 "이번 반복은 건너뛰고 다음 반복으로" 이동.
            # 조건: 빈 줄(not line), 주석 줄(#으로 시작), 또는 "=" 이 없는(형식이 아닌) 줄은 무시.
        key, val = line.split("=", 1)
        # "AWS_BUCKET_NAME=my-bucket" → key="AWS_BUCKET_NAME", val="my-bucket"
        # 여러 값을 한 번에 변수에 나눠 담는 것을 "튜플 언패킹(unpacking)"이라 한다.
        key, val = key.strip(), val.strip()
        # 다시 한 번 strip — "KEY = value" 처럼 = 주변에 공백이 있어도 제거.
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
            # 값이 "hello" 나 'hello' 처럼 따옴표로 감싸져 있으면 그 따옴표를 벗겨낸다.
            # val[0] = 첫 글자, val[-1] = 마지막 글자(음수 인덱스는 뒤에서부터 센다).
            # val[1:-1] = 슬라이싱. 첫 글자와 마지막 글자를 뺀 나머지(가운데 부분)만 가져옴.
        if key:
            os.environ.setdefault(key, val)
            # os.environ — 현재 프로세스의 환경변수를 딕셔너리처럼 다루는 객체.
            # .setdefault(key, val) — "이 key 가 이미 있으면 손대지 말고, 없으면 val 로 채워라".
            #   즉 실제 OS 환경변수가 이미 있으면 .env 파일 값보다 그걸 우선시하는 로직.


def parse_customer_id(key: str) -> str:
    """object key basename '{customerId}_{userId}_{nano}.ext' 에서 customerId 추출."""
    basename = key.rsplit("/", 1)[-1]
    # str.rsplit("/", 1) — split과 비슷하지만 "뒤에서부터" 딱 1번만 자름.
    # 예: "selfie/1234_abcd.jpg" → ["selfie", "1234_abcd.jpg"], [-1] 로 마지막(파일명)만 가져옴.
    # 이렇게 하면 S3 키에 슬래시가 여러 번 있어도 마지막 "/" 뒤쪽만 정확히 뽑을 수 있다.
    head = basename.split("_", 1)[0]
    # "1234_abcd.jpg" 를 "_" 기준 앞쪽 1번만 잘라서 ["1234", "abcd.jpg"], [0]으로 앞부분("1234")만.
    return head if head.isdigit() else "unknown"
    # 삼항 표현식(조건부 표현식): "A if 조건 else B" — 조건이 참이면 A, 거짓이면 B.
    # str.isdigit() — 문자열이 전부 숫자로만 되어 있으면 True.
    # customerId 로 추정되는 부분이 숫자가 아니면(해시값 등) "unknown" 으로 처리.


def parse_date(value):
    """YYYY-MM-DD 또는 ISO-8601 을 tz-aware(UTC) datetime 으로. (Python 3.6 호환)"""
    if value is None:
        return None
        # --since/--until 이 안 주어졌으면(None) 그대로 None 반환 — "필터링 안 함"의 의미로 씀.
    v = value.strip()
    # 3.6 은 datetime.fromisoformat 이 없어 strptime 여러 포맷으로 시도.
    # (3.6 %z 는 '+0900' 형식만 허용 — '+09:00' 이면 콜론 제거)
    tz_fixed = v
    if len(v) >= 6 and v[-3] == ":" and v[-6] in "+-":
        tz_fixed = v[:-3] + v[-2:]
        # v[-3], v[-6] — 문자열 끝에서부터 인덱싱해서 "+09:00" 같은 시간대 표기의 콜론 위치를 확인.
        # v[:-3] — 맨 뒤 3글자를 뗀 나머지("...+09"), v[-2:] — 맨 뒤 2글자("00").
        # 둘을 이어붙여 "+09:00" → "+0900" 으로 콜론을 제거(구버전 strptime 이 요구하는 형식).
    for candidate in (tz_fixed, v):
        for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            # 이중 for 루프: 콜론 제거한 버전과 원본 버전, 그리고 3가지 날짜 포맷을 각각 다 시도해본다.
            # %Y=연도4자리 %m=월 %d=일 %H시 %M분 %S초 %z=시간대오프셋 — datetime.strptime 의 형식 기호.
            try:
                dt = datetime.strptime(candidate, fmt)
                # datetime.strptime(문자열, 형식) — 문자열을 그 형식으로 해석해서 datetime 객체로 변환.
                # 형식이 안 맞으면 ValueError 를 던진다.
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                    # dt.tzinfo — 이 datetime 에 시간대 정보가 있는지. 없으면(naive) UTC로 취급하도록
                    # replace() 로 새 값(시간대만 바뀐 복사본)을 만든다. datetime 은 불변(immutable)
                    # 객체라 "수정"이 아니라 "새 객체를 만들어 교체"하는 방식으로 동작한다.
                return dt
                # 성공하면 바로 함수를 끝내고 그 datetime 을 반환.
            except ValueError:
                continue
                # 이 포맷으로 안 맞으면 다음 포맷을 계속 시도.
    raise ValueError("날짜 형식 인식 불가: %s (예: 2026-07-01 또는 2026-07-01T00:00:00+09:00)" % value)
    # 모든 포맷을 다 시도했는데도 실패하면 직접 에러를 발생시켜 호출한 쪽에서 처리하게 함.
    # "%s" % value — printf 스타일의 옛 문자열 포맷팅(f-string 이전 방식). %s 위치에 value 가 들어간다.


def dest_dir_for(out: Path, cid: str, prefix: str) -> Path:
    """항상 {prefix} 로만 저장(평탄화). cid 는 manifest 기록용으로만 사용."""
    return out / prefix
    # cid(customer id)는 인자로 받지만 실제로는 안 쓴다 — 함수 시그니처를 유지하며 나중에
    # "고객별 폴더로 나누고 싶을 때" 바꾸기 쉽게 열어둔 형태. 지금은 항상 prefix 폴더 하나로만 감.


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
    # os.environ.get(key) — 딕셔너리의 .get() 처럼, 없으면 에러 대신 None(또는 지정한 기본값)을 반환.
    #   os.environ[key] 로 직접 접근하면 없을 때 KeyError 가 나므로, 안전하게 .get() 을 씀.
    if raw is None or not raw.strip():
        return default
        # 환경변수 자체가 없거나(None), 있어도 빈 문자열/공백만 있으면 기본값을 씀.
    try:
        return int(raw)
    except ValueError:
        sys.exit(f"{name} 는 정수여야 합니다: {raw}")
        # int("abc") 처럼 정수로 못 바꾸는 문자열이면 ValueError → 바로 에러 메시지로 종료.


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="KYC 이미지 S3 백업 스크립트(암호화 원본 그대로 저장)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        # ArgumentParser — argparse 의 핵심 클래스. `--help` 를 쳤을 때 나오는 설명 화면을 이게 관리.
        # formatter_class=ArgumentDefaultsHelpFormatter — --help 출력 시 각 옵션의 기본값도
        #   같이 보여주도록 지정하는 옵션(안 주면 기본값이 안 보임).
    )
    p.add_argument("--bucket", default=os.environ.get("AWS_BUCKET_NAME"), help="S3 버킷명")
    # ArgumentParser.add_argument(이름, ...) — CLI 옵션 하나를 등록.
    #   "--bucket" 처럼 --로 시작하면 선택적 옵션(안 줘도 됨, default 값 사용).
    #   default=os.environ.get(...) — CLI 로 안 주면 환경변수(.env 로드된 값 포함) 값을 기본값으로.
    #   help="..." — --help 화면에 나오는 설명 문구.
    p.add_argument("--aws-region", default=os.environ.get("AWS_REGION"), help="AWS 리전")
    p.add_argument("--aws-access-key", default=os.environ.get("AWS_ACCESS_KEY"),
                   help="AWS access key (미지정 시 기본 자격증명 체인/instance role 사용)")
    p.add_argument("--aws-secret-key", default=os.environ.get("AWS_SECRET_KEY"),
                   help="AWS secret key")
    p.add_argument("--prefixes", default=os.environ.get("PREFIXES", ",".join(DEFAULT_PREFIXES)),
                   help="쉼표구분 prefix 목록")
    # os.environ.get(key, 기본값) — 두 번째 인자는 "그 환경변수가 없을 때 쓸 기본값".
    # ",".join(리스트) — 리스트의 각 요소를 ","로 이어붙여 하나의 문자열로 만듦.
    #   ["id_crop","selfie","liveness"] → "id_crop,selfie,liveness"
    # 기본값을 두지 않는다 — 안 정해졌는데 './out' 같은 데로 조용히 쌓이면
    # 생체정보가 엉뚱한 곳에 저장된 걸 아무도 모른 채 지나간다. main() 에서 없으면 죽인다.
    p.add_argument("--out", default=os.environ.get("OUT_DIR"), help="저장 루트 경로")
    p.add_argument("--since", default=None, help="S3 LastModified 하한 (YYYY-MM-DD 또는 ISO-8601)")
    p.add_argument("--until", default=None, help="S3 LastModified 상한 (YYYY-MM-DD 또는 ISO-8601)")
    p.add_argument("--no-archive", action="store_true",
                   help="zip 으로 묶지 않고 낱개 파일로 저장 (기본은 날짜별 zip)")
    # action="store_true" — 값 없이 "플래그"만 있는 옵션. `--no-archive` 를 쓰면 True, 안 쓰면 False.
    #   (일반 옵션처럼 `--no-archive 값` 형태로 값을 받는 게 아님.)
    p.add_argument("--limit", type=int, default=0, help="처리 개수 제한(테스트용). 0=무제한")
    # type=int — CLI 로 들어온 문자열("5")을 자동으로 int(5)로 변환해줌. 안 주면 항상 문자열로 남음.
    p.add_argument("--run-tag", default=None,
                   help="이번 실행 결과를 담을 하위 폴더명(기본: 오늘 날짜 YYYY-MM-DD)")
    p.add_argument("--dry-run", action="store_true", help="다운로드/저장 없이 대상만 나열")
    p.add_argument("--retention-days", type=int, default=env_int("RETENTION_DAYS", 0),
                   metavar="N",
                   # metavar="N" — --help 화면에서 이 옵션이 받는 값의 표시 이름을
                   #   "--retention-days N" 처럼 보여주기 위한 설정(실제 동작엔 영향 없음).
                   help="실행 후, 이름 날짜가 N일보다 오래된 {날짜}.zip/manifest 를 파기. 0=파기 안 함")
    p.add_argument("--schedule", default=None, metavar="HH:MM",
                   help="매일 이 시각(로컬 타임존)에 실행하며 상주. 미지정 시 한 번 실행하고 종료")
    p.add_argument("--env-file", default=None,
                   help="로드할 env 파일 경로 (기본: 스크립트 옆 .env)")
    return p
    # 참고: 위에서 등록한 옵션들은 나중에 p.parse_args() 를 호출하면 args.bucket, args.limit
    # 처럼 "--" 를 뺀 뒤 "-"를 "_"로 바꾼 이름의 속성(attribute)으로 접근할 수 있게 된다.
    # (예: --aws-access-key → args.aws_access_key)


def parse_schedule(value: str):
    """'HH:MM' → (hour, minute)."""
    parts = value.split(":")
    if len(parts) != 2 or not all(p.strip().isdigit() for p in parts):
        # all(제너레이터) — 안의 조건이 "모든 요소에 대해 참"이면 True.
        # `p.strip().isdigit() for p in parts` 는 제너레이터 표현식(리스트 컴프리헨션과 비슷하지만
        # 리스트를 안 만들고 하나씩 필요할 때 값을 뽑아내는 방식) — 여기선 그냥 "각 조각이 숫자인지"를 다 검사.
        raise ValueError("--schedule 형식은 HH:MM 입니다 (예: 03:00): %s" % value)
        # raise — 예외를 직접 발생시켜 호출자에게 문제를 알림(sys.exit 과 달리 프로그램을 안 끝내고
        # 위쪽 코드가 try/except 로 잡아서 처리할 기회를 준다).
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        # 0 <= hour <= 23 — 파이썬은 이런 "연쇄 비교"가 가능. (0 <= hour) and (hour <= 23) 과 동일.
        raise ValueError("--schedule 시각이 범위를 벗어났습니다: %s" % value)
    return hour, minute
    # 함수가 값 두 개를 콤마로 반환하면, 실제로는 튜플 (hour, minute) 하나를 반환하는 것.
    # 호출하는 쪽에서 `hour, minute = parse_schedule(...)` 처럼 다시 풀어(unpack) 받을 수 있다.


def run_backup(args) -> int:
    """S3 를 훑어 대상 객체를 내려받는다. 1회 실행 = 이 함수 1회 호출."""
    prefixes = [p.strip() for p in args.prefixes.split(",") if p.strip()]
    # 리스트 컴프리헨션: [식 for 변수 in 대상 if 조건] — 대상을 순회하며 조건을 만족하는 것만
    # 식으로 변환해서 새 리스트를 만든다. 여기선 "id_crop, selfie" 를 콤마로 나누고
    # 앞뒤 공백 제거 후, 빈 문자열은 걸러낸 리스트를 만듦.
    since = parse_date(args.since)
    until = parse_date(args.until)
    out = Path(args.out)
    # args.out 은 문자열(CLI 인자)인데, Path() 로 감싸서 이후 / 연산자로 경로를 이어붙일 수 있게 함.

    session_kwargs = {}
    if args.aws_region:
        session_kwargs["region_name"] = args.aws_region
    if args.aws_access_key and args.aws_secret_key:
        session_kwargs["aws_access_key_id"] = args.aws_access_key
        session_kwargs["aws_secret_access_key"] = args.aws_secret_key
    s3 = boto3.client("s3", **session_kwargs)
    # session_kwargs 는 딕셔너리. **session_kwargs — 딕셔너리를 "키워드 인자로 펼쳐서" 넘기는 문법.
    #   예: session_kwargs={"region_name": "ap-northeast-2"} 라면
    #       boto3.client("s3", **session_kwargs) 는 boto3.client("s3", region_name="ap-northeast-2") 와 동일.
    #   이렇게 하는 이유: region/access-key 가 없을 수도 있어서, 있는 것만 조건부로 담아 넘기기 위함
    #   (없는 인자를 굳이 None 으로 넘기면 boto3 가 오히려 오작동할 수 있음).
    # boto3.client("s3", ...) — S3 서비스에 접근할 수 있는 클라이언트 객체 생성.

    out.mkdir(parents=True, exist_ok=True)
    # Path.mkdir(parents=True, exist_ok=True) — 폴더 생성.
    #   parents=True: 중간 경로 폴더가 없어도 한꺼번에 다 만듦(mkdir -p 와 같은 효과).
    #   exist_ok=True: 이미 폴더가 있어도 에러 안 내고 그냥 통과.
    run_tag = args.run_tag or datetime.now().strftime("%Y-%m-%d")
    # "A or B" — A가 falsy(None, 빈 문자열 등)면 B를 쓰는 흔한 파이썬 패턴("기본값 대체" 용도).
    # datetime.now().strftime(포맷) — strftime 은 strptime 의 반대: datetime 객체를 지정한
    #   형식의 문자열로 바꿔줌. "%Y-%m-%d" → "2026-08-07" 같은 문자열.
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")

    # 기본은 날짜별 zip 1개로 저장(무압축 store — JPEG는 이미 압축본이라 압축 이득이 없고
    # store 로 묶기만 하면 빠르다).
    archive = not args.no_archive
    # not — 불리언 값을 반대로 뒤집음. --no-archive 를 안 줬으면(False) archive=True(기본 zip 모드).
    zf = None
    if archive:
        zip_path = out / f"{run_tag}.zip"
        manifest_path = out / f"{run_tag}_manifest_{ts}.csv"
        if not args.dry_run:
            # append 모드 — 같은 날 다시 돌리면 기존 zip 에 새 것만 추가
            zf = zipfile.ZipFile(zip_path, mode="a",
                                 compression=zipfile.ZIP_STORED, allowZip64=True)
            # zipfile.ZipFile(경로, mode="a", ...) — zip 파일을 열거나(없으면 새로 만듦) 조작하는 객체.
            #   mode="a" (append) — 기존 zip 파일이 있으면 그 뒤에 이어서 추가, 없으면 새로 생성.
            #   compression=zipfile.ZIP_STORED — 무압축으로 저장(그냥 파일들을 묶기만 함, 압축 안 함).
            #     (반대는 ZIP_DEFLATED 로, 실제 압축을 하지만 이미 압축된 JPEG엔 효과가 없어서 안 씀)
            #   allowZip64=True — zip 파일 크기가 4GB 를 넘어갈 수도 있는 대용량을 지원하는 옵션.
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
        # 셋(set) 컴프리헨션: {식 for 변수 in 대상 if 조건} — 리스트 컴프리헨션과 문법은 같은데
        #   결과가 리스트가 아니라 "집합(set)"이 된다. set 은 "in" 검사(존재 여부 확인)가
        #   리스트보다 훨씬 빨라서(내부적으로 해시테이블 사용), 중복 체크용 자료구조로 적합.
    index_fh = None if args.dry_run else index_path.open("a", encoding="utf-8")
    # 삼항 표현식으로 "dry-run 이면 파일을 안 열고(None), 아니면 append 모드로 연다"를 한 줄로 표현.
    # Path.open("a", encoding="utf-8") — 파일을 이어쓰기(append) 모드로 열어서 파일 핸들(fh) 반환.

    counts = {"downloaded": 0, "skipped_exists": 0, "skipped_filter": 0,
              "skipped_expired": 0, "failed": 0}
    # 딕셔너리 리터럴로 카운터 초기화. 나중에 counts["downloaded"] += 1 처럼 값을 늘려가며 집계.

    with manifest_path.open("w", newline="", encoding="utf-8") as mf:
        # with ... as ... : — "컨텍스트 매니저" 문법. 이 블록이 끝나면(정상 종료든 예외든)
        #   자동으로 파일을 닫아준다(mf.close() 를 직접 안 호출해도 됨) — 리소스 누수 방지.
        # mode="w" — 새로 쓰기(기존 내용 있으면 덮어씀). newline="" — csv 모듈 사용 시 권장되는 설정
        #   (OS 마다 다른 줄바꿈 문자 처리를 csv 모듈에 맡기기 위함, 안 하면 윈도우에서 빈 줄이 겹쳐 생김).
        writer = csv.writer(mf)
        # csv.writer(파일객체) — 이 파일에 CSV 형식으로 쓸 수 있는 writer 객체 생성.
        writer.writerow(["prefix", "customer_id", "key", "size", "last_modified", "status"])
        # writer.writerow(리스트) — 리스트의 각 요소를 콤마로 구분해 한 줄로 씀(첫 줄 = 헤더).

        paginator = s3.get_paginator("list_objects_v2")
        # S3 는 한 번의 API 호출로 최대 1000개까지만 객체 목록을 준다. 객체가 그보다 많으면
        # "다음 페이지"를 또 요청해야 하는데, paginator 가 이 반복 요청을 자동으로 처리해주는 도구.
        stop = False
        for prefix in prefixes:
            if stop:
                break
                # break — for/while 루프를 통째로 빠져나감(continue 는 이번 회차만 건너뛰지만
                # break 는 루프 자체를 끝냄). --limit 도달 시 모든 중첩 루프를 멈추기 위한 플래그.
            print(f"[prefix] {prefix}/ 나열 중...")
            for page in paginator.paginate(Bucket=args.bucket, Prefix=prefix + "/"):
                # paginator.paginate(...) — 이터레이터를 반환. for 로 순회할 때마다 다음 페이지를
                # 자동으로 S3 에 요청해서 가져와준다(사용자는 페이지네이션을 신경 안 써도 됨).
                # Prefix=prefix + "/" — S3 는 폴더 개념이 없고, "selfie/" 로 시작하는 키만
                # 필터링해서 달라고 요청하는 것(그래서 prefix 뒤에 "/" 를 붙여줌).
                if stop:
                    break
                for obj in page.get("Contents", []):
                    # page 는 딕셔너리 형태의 응답. "Contents" 키에 그 페이지의 객체 목록이 들어있는데,
                    # 혹시 그 페이지에 객체가 하나도 없으면 "Contents" 키 자체가 없을 수도 있어서
                    # dict.get("Contents", []) 로 "없으면 빈 리스트"를 기본값으로 안전하게 처리.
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

                    cid = parse_customer_id(key)   # manifest 기록용 (운영 키는 해시라 대부분 unknown)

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
                            # zip 안에 {prefix}/{파일명} 으로 넣음
                            zf.writestr(f"{prefix}/{base}.enc", data)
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
    # env 파일을 먼저 로드(실제 환경변수 우선). argparse 기본값이 이 값을 참조.
    env_file = resolve_env_file(Path(__file__).resolve().parent)
    # __file__ — 현재 실행 중인 이 스크립트 파일의 경로(파이썬이 자동으로 채워주는 특수 변수).
    # Path(__file__).resolve() — 상대경로일 수도 있는 걸 절대경로로 확정.
    # .parent — 그 파일이 들어있는 "폴더" 경로(파일명을 뗀 상위 디렉토리).
    load_dotenv(env_file)
    # 이 시점에 .env 내용이 os.environ 에 다 채워짐 — 그래서 아래 build_arg_parser() 가
    # os.environ.get(...) 으로 그 값들을 기본값으로 쓸 수 있는 것.

    args = build_arg_parser().parse_args()
    # build_arg_parser() 로 ArgumentParser 객체를 만들고, 바로 .parse_args() 를 호출해서
    # 실제 sys.argv 를 파싱한 결과(Namespace 객체, args.bucket 처럼 속성으로 접근)를 받음.
    # 인자 없이 parse_args() 를 호출하면 내부적으로 sys.argv 를 자동으로 읽는다.

    if not args.bucket:
        sys.exit("--bucket (또는 .env 의 AWS_BUCKET_NAME) 이 필요합니다.")
    if not args.out:
        sys.exit("--out (또는 OUT_DIR) 이 필요합니다. Docker 로 돌린다면 "
                 "docker-compose.yml 의 environment 에 OUT_DIR 이 있어야 합니다.")
    # 필수값이 끝내 없으면(CLI로도 안 주고 환경변수에도 없으면) 바로 종료 —
    # "조용히 이상한 기본값으로 진행"하는 걸 막기 위한 명시적 방어 코드.

    # 상주 모드라도 인자 오류는 스케줄 걸기 전에 바로 터뜨린다.
    schedule_at = parse_schedule(args.schedule) if args.schedule else None
    # 이 줄도 삼항 표현식: --schedule 이 주어졌으면 그 값을 (hour, minute) 튜플로 변환하고,
    # 안 주어졌으면(None) None 그대로 둠.
    parse_date(args.since)
    parse_date(args.until)
    # 반환값을 따로 저장하지 않고 그냥 호출만 함 — "형식이 잘못되면 여기서 바로 예외가 터지게"
    # 하려는 목적(사전 검증). 실제 값은 run_backup() 안에서 다시 parse_date 로 계산해서 씀.
    if args.retention_days < 0:
        sys.exit(f"--retention-days 는 0 이상이어야 합니다: {args.retention_days}")

    if schedule_at is None:
        return run_backup(args)
        # --schedule 이 없으면: 딱 한 번 run_backup 을 실행하고 그 결과(종료코드)를 그대로 반환.
    return run_scheduled(args, *schedule_at)
    # --schedule 이 있으면: run_scheduled 를 호출해서 상주 모드로 들어감.
    # *schedule_at — 튜플을 "펼쳐서(unpack)" 각각 별개의 위치 인자로 넘기는 문법.
    #   schedule_at == (3, 0) 이라면, run_scheduled(args, *schedule_at) 는
    #   run_scheduled(args, 3, 0) 과 완전히 동일하게 호출된다.


if __name__ == "__main__":
    raise SystemExit(main())
    # "__name__ == '__main__'" — 이 파일이 (다른 모듈에서 import 된 게 아니라)
    #   직접 실행됐을 때만 참이 되는 파이썬의 관용적 패턴.
    #   즉 `python backup_images.py` 로 직접 실행할 때만 main() 이 호출되고,
    #   혹시 나중에 이 파일을 다른 스크립트에서 `import backup_images` 로 가져다 쓰더라도
    #   main() 이 자동으로 실행되지 않도록 막아준다.
    # raise SystemExit(main()) — main() 의 반환값(정수, 0=성공/1=실패)을 그대로
    #   프로세스의 종료 코드로 넘긴다. SystemExit(0)이면 정상 종료, SystemExit(1)이면
    #   셸에서 "이 명령이 실패했다"고 인식할 수 있는 종료 코드가 된다.
