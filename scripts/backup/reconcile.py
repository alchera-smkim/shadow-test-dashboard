#!/usr/bin/env python3

"""
다운로드 인덱스(.downloaded_keys.txt)와 실제 zip 내용을 대조한다.

인덱스에 '받았다'고 적혀 있는데 어느 zip 에도 없는 키를 찾아낸다. 그런 키는 배치가
skipped_exists 로 건너뛰기 때문에 영영 다시 받지 않는다 — 조용한 누락이다.
(구버전 backup_images.py 가 zip 을 닫기 전에 인덱스를 기록하던 시절의 잔재)

--fix 를 주면 그 키들을 인덱스에서 빼서 다음 실행이 다시 받게 한다.
인덱스는 손대기 전에 .bak 으로 백업한다.

깨진 zip 도 읽는다(repair_zip.scan_members 사용, 파일은 건드리지 않음).

사용 예:
    python scripts/backup/reconcile.py --out-dir "C:\\...\\images"
    python scripts/backup/reconcile.py --out-dir "C:\\...\\images" --fix
"""

import argparse
import collections
import os
import sys
import zipfile
from datetime import datetime
from pathlib import Path

# zip 멤버명({cid}/{tid}/{prefix}_{base}.enc) 에서 원래 S3 키({prefix}/{base}) 를 역산
def member_to_key(name: str, prefixes) -> str:
    base = name.rsplit("/", 1)[-1]
    if not base.endswith(".enc"):
        return ""
    base = base[:-len(".enc")]
    for prefix in prefixes:
        if base.startswith(prefix + "_"):
            original_base = base[len(prefix) + 1:]
            return f"{prefix}/{original_base}" if prefix else original_base
    return ""


# zip 안의 멤버 이름을 읽는다. 목차가 깨져 있으면 로컬 헤더 스캔으로 대신한다(읽기 전용).
def names_in_zip(path: Path):
    try:
        with zipfile.ZipFile(path) as z:
            return z.namelist(), "정상"
    except zipfile.BadZipFile:
        pass

    try:
        import repair_zip
    except ImportError:
        return [], "깨짐(repair_zip.py 없어 못 읽음)"

    members, _ = repair_zip.scan_members(path)
    return [m.name for m in members], "깨짐(스캔으로 읽음)"


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="인덱스와 zip 내용을 대조해 조용한 누락을 찾는다",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--out-dir", required=True, help="zip 과 .downloaded_keys.txt 가 있는 폴더")
    p.add_argument("--prefixes", default=os.environ.get("PREFIXES", ""),
                   help="쉼표구분 prefix 목록 (미지정이면 인덱스에서 자동 추출)")
    p.add_argument("--fix", action="store_true",
                   help="누락 키를 인덱스에서 제거해 다시 받게 한다 (.bak 백업 후)")
    p.add_argument("--show", type=int, default=10, help="누락 키 예시 출력 개수")
    return p


def main() -> int:
    args = build_arg_parser().parse_args()
    out = Path(args.out_dir)
    if not out.is_dir():
        sys.exit(f"폴더가 아닙니다: {out}")

    prefixes = [p.strip() for p in args.prefixes.split(",") if p.strip()]
    index_path = out / ".downloaded_keys.txt"
    if not index_path.exists():
        sys.exit(f"인덱스가 없습니다: {index_path}")

    index_keys = {ln.strip() for ln in index_path.read_text(encoding="utf-8").splitlines() if ln.strip()}
    if not prefixes:
        prefixes = sorted({key.split("/", 1)[0] if "/" in key else "" for key in index_keys})
    print(f"[index] {index_path.name}: {len(index_keys):,}개 키")

    zip_keys, unreadable = set(), []
    owner = {}          # 키 -> 그 키가 들어있는 zip 목록 (파일 간 중복 확인용)
    zips = sorted(out.glob("*.zip"))
    if not zips:
        print("[warn] 폴더에 zip 이 없습니다.", file=sys.stderr)

    print(f"[zip] {len(zips)}개 파일 확인")
    for z in zips:
        names, state = names_in_zip(z)
        keys = {k for k in (member_to_key(n, prefixes) for n in names) if k}
        zip_keys |= keys
        for k in keys:
            owner.setdefault(k, []).append(z.name)
        if not names and "못 읽음" in state:
            unreadable.append(z.name)
        print(f"    {z.name:<44} {len(keys):>7,}개  [{state}]")

    total_rows = sum(len(v) for v in owner.values())
    dup = {k: v for k, v in owner.items() if len(v) > 1}
    print(f"\n[합계] zip 별 키 수의 단순 합 {total_rows:,}개 / 고유 키 {len(zip_keys):,}개")
    if dup:
        pairs = collections.Counter(" + ".join(sorted(v)) for v in dup.values())
        print(f"  [!] 두 개 이상의 zip 에 같이 들어있는 키 {len(dup):,}개 — 같은 이미지가 중복 저장됨")
        for combo, c in pairs.most_common(5):
            print(f"      {combo}: {c:,}개")
    else:
        print("  중복 없음 — 각 키가 정확히 하나의 zip 에만 있음")

    missing = index_keys - zip_keys
    extra = zip_keys - index_keys

    print(f"\n=== 대조 결과 ===")
    print(f"  인덱스에만 있음 (= 조용한 누락) : {len(missing):,}개")
    print(f"  zip 에만 있음   (= 인덱스 미반영): {len(extra):,}개")

    if unreadable:
        print(f"\n  [warn] 못 읽은 zip 이 있어 결과가 과장될 수 있습니다: {', '.join(unreadable)}",
              file=sys.stderr)

    if missing:
        print(f"\n  누락 키 예시 (최대 {args.show}개):")
        for k in sorted(missing)[:args.show]:
            print(f"    {k}")
        if len(missing) > args.show:
            print(f"    ... 외 {len(missing) - args.show:,}개")

    if not args.fix:
        if missing:
            print("\n  → 이 키들을 다시 받으려면 --fix 를 준다 (인덱스에서 제거, .bak 백업)")
        return 1 if missing else 0

    if not missing:
        print("\n  고칠 것이 없습니다.")
        return 0

    if unreadable:
        sys.exit("\n  못 읽은 zip 이 있어 --fix 를 중단합니다. "
                 "repair_zip.py 를 옆에 두고 다시 실행하세요.")

    backup = index_path.with_suffix(index_path.suffix + f".bak_{datetime.now():%Y%m%d_%H%M%S}")
    backup.write_text(index_path.read_text(encoding="utf-8"), encoding="utf-8")
    kept = sorted(index_keys - missing)
    index_path.write_text("".join(k + "\n" for k in kept), encoding="utf-8")
    print(f"\n  [fix] 인덱스에서 {len(missing):,}개 제거 — 다음 실행이 다시 받습니다")
    print(f"  [fix] 백업: {backup.name}  ({len(index_keys):,} → {len(kept):,}개)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
