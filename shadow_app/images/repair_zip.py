#!/usr/bin/env python3

"""
중앙 디렉터리(목차)가 없어 열리지 않는 zip 복구 도구.

backup.py가 zip을 쓰는 도중 프로세스가 죽으면(작업 스케줄러 종료, 재부팅,
Ctrl+C, 예외) 파일 본문은 전부 디스크에 남지만 목차와 EOCD 가 기록되지 않아
"손상된 파일 / File is not a zip file" 로 열리지 않는다.

동작은 두 단계다.
  1) scan_members — 각 멤버의 로컬 헤더(PK\\x03\\x04)를 앞에서부터 순서대로 훑어
     파일명/CRC/크기/본문 위치를 되찾는다. 암호화된 본문에 우연히 같은 4바이트가
     들어있어도 오탐하지 않도록, 검색이 아니라 '앞 멤버의 끝 = 다음 멤버의 시작'
     규칙으로만 전진한다.
  2) rebuild — 되찾은 멤버의 본문을 읽어 CRC 를 검증하고, 통과한 것만 담아
     zip 을 처음부터 새로 쓴다. 목차만 덧붙이는 게 아니라 통째로 다시 만든다.
     그래서 결과물은 "열리는 zip" 이거나 아예 안 만들어지거나 둘 중 하나다.

로컬 헤더에 파일명/CRC/크기가 모두 들어있으므로 대부분 100% 복구된다.
잘린 마지막 멤버와 CRC 가 안 맞는 멤버는 제외하고 보고한다.

사용 예:
    python shadow_app/images/repair_zip.py 2026-08-27.zip                    # -> 2026-08-27.repaired.zip
    python shadow_app/images/repair_zip.py 2026-08-27.zip --out fixed.zip
    python shadow_app/images/repair_zip.py 2026-08-27.zip --list             # 복구 안 하고 내용만 확인
    python shadow_app/images/repair_zip.py 2026-08-27.zip --in-place         # 원본을 복구본으로 교체(.bak 남김)
"""

import argparse
import struct
import sys
import zipfile
import zlib
from pathlib import Path

LFH_SIG = b"PK\x03\x04"     # local file header
CFH_SIG = b"PK\x01\x02"     # central directory header
EOCD_SIG = b"PK\x05\x06"    # end of central directory
LFH_FIXED = 30              # 서명 포함 로컬 헤더 고정부 길이
FLAG_DATA_DESCRIPTOR = 0x08
FLAG_UTF8 = 0x800
ZIP64_MARKER = 0xFFFFFFFF


class Member:
    __slots__ = ("name", "compress_type", "date_time", "crc",
                 "compress_size", "file_size", "data_offset")

    def __init__(self, name, compress_type, date_time, crc,
                 compress_size, file_size, data_offset):
        self.name = name
        self.compress_type = compress_type
        self.date_time = date_time
        self.crc = crc
        self.compress_size = compress_size
        self.file_size = file_size
        self.data_offset = data_offset


# ZIP64 extra field(헤더 id 0x0001)에서 실제 크기를 꺼낸다.
# 4GB 초과 멤버는 로컬 헤더 크기 칸이 0xFFFFFFFF 로 채워지고 실제 값은 여기 들어간다.
def _zip64_sizes(extra: bytes, file_size: int, compress_size: int):
    pos = 0
    while pos + 4 <= len(extra):
        hid, hsize = struct.unpack("<HH", extra[pos:pos + 4])
        body = extra[pos + 4:pos + 4 + hsize]
        if hid == 0x0001:
            vals = list(struct.unpack("<%dQ" % (len(body) // 8), body[:len(body) // 8 * 8]))
            if file_size == ZIP64_MARKER and vals:
                file_size = vals.pop(0)
            if compress_size == ZIP64_MARKER and vals:
                compress_size = vals.pop(0)
            break
        pos += 4 + hsize
    return file_size, compress_size


def _dos_to_date_time(dt: int, tm: int):
    try:
        return ((dt >> 9) + 1980, (dt >> 5) & 0xF, dt & 0x1F,
                tm >> 11, (tm >> 5) & 0x3F, (tm & 0x1F) * 2)
    except Exception:
        return (1980, 1, 1, 0, 0, 0)


# 파일 앞에서부터 로컬 헤더를 순서대로 따라가며 멤버 목록을 만든다.
# 암호화된 이미지 본문에 우연히 PK\x03\x04 가 들어있어도 오탐하지 않도록
# find() 로 훑지 않고 '이전 멤버의 끝 = 다음 멤버의 시작' 규칙으로만 전진한다.
def scan_members(path: Path):
    size = path.stat().st_size
    members, warnings = [], []

    with path.open("rb") as fp:
        offset = 0
        while offset + LFH_FIXED <= size:
            fp.seek(offset)
            head = fp.read(LFH_FIXED)
            sig = head[:4]

            if sig == CFH_SIG or sig == EOCD_SIG:
                break  # 정상적으로 닫힌 구간까지 도달
            if sig != LFH_SIG:
                warnings.append(f"offset {offset}: 로컬 헤더가 아님(0x{sig.hex()}) — 여기서 스캔 중단")
                break

            (_ver, flags, comp, tm, dt, crc,
             csize, usize, nlen, elen) = struct.unpack("<HHHHHIIIHH", head[4:LFH_FIXED])

            raw_name = fp.read(nlen)
            extra = fp.read(elen)
            if len(raw_name) != nlen or len(extra) != elen:
                warnings.append(f"offset {offset}: 헤더가 잘림 — 여기서 스캔 중단")
                break

            if flags & FLAG_DATA_DESCRIPTOR:
                warnings.append(f"offset {offset}: data descriptor 사용 항목이라 크기를 알 수 없음 — 스캔 중단")
                break

            if usize == ZIP64_MARKER or csize == ZIP64_MARKER:
                usize, csize = _zip64_sizes(extra, usize, csize)

            data_offset = offset + LFH_FIXED + nlen + elen
            if data_offset + csize > size:
                warnings.append(
                    f"{raw_name.decode('utf-8', 'replace')}: 본문이 잘림"
                    f"({size - data_offset}/{csize} bytes) — 마지막 항목 제외")
                break

            name = raw_name.decode("utf-8" if flags & FLAG_UTF8 else "cp437", "replace")
            members.append(Member(name, comp, _dos_to_date_time(dt, tm),
                                  crc, csize, usize, data_offset))
            offset = data_offset + csize

    return members, warnings


def _read_body(fp, m: Member) -> bytes:
    fp.seek(m.data_offset)
    raw = fp.read(m.compress_size)
    if m.compress_type == zipfile.ZIP_STORED:
        return raw
    if m.compress_type == zipfile.ZIP_DEFLATED:
        return zlib.decompress(raw, -15)
    raise ValueError(f"지원하지 않는 압축 방식: {m.compress_type}")


# 스캔한 멤버를 새 zip 으로 다시 써서 정상적인 목차를 갖게 한다.
def rebuild(src: Path, dst: Path, members) -> dict:
    stats = {"written": 0, "crc_failed": 0, "unreadable": 0, "duplicate": 0}

    # append 모드로 같은 이름을 덮어쓴 이력이 있으면 같은 name 이 여러 번 나온다. 마지막 것만 남긴다.
    latest = {}
    for m in members:
        if m.name in latest:
            stats["duplicate"] += 1
        latest[m.name] = m

    with src.open("rb") as fp, zipfile.ZipFile(
            dst, mode="w", compression=zipfile.ZIP_STORED, allowZip64=True) as out:
        for name, m in latest.items():
            try:
                data = _read_body(fp, m)
            except Exception as e:
                stats["unreadable"] += 1
                print(f"  [skip] {name} — 읽기 실패 {type(e).__name__}: {e}", file=sys.stderr)
                continue

            if zlib.crc32(data) & 0xFFFFFFFF != m.crc:
                stats["crc_failed"] += 1
                print(f"  [skip] {name} — CRC 불일치(내용 손상)", file=sys.stderr)
                continue

            info = zipfile.ZipInfo(name, date_time=m.date_time)
            info.compress_type = zipfile.ZIP_STORED
            info.external_attr = 0o600 << 16
            out.writestr(info, data)
            stats["written"] += 1

    return stats


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="목차가 없어 열리지 않는 zip 을 복구한다",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("zip_path", help="복구할 zip 경로")
    p.add_argument("--out", default=None, help="복구본 경로 (기본: {원본}.repaired.zip)")
    p.add_argument("--in-place", action="store_true",
                   help="복구 후 원본을 교체한다. 원본은 {원본}.bak 으로 남는다")
    p.add_argument("--list", action="store_true", help="복구하지 않고 내용만 출력")
    p.add_argument("--verify", action="store_true", help="목차가 멀쩡해도 전체 내용 CRC 까지 검증 (큰 파일은 느림)")
    return p


def main() -> int:
    args = build_arg_parser().parse_args()
    src = Path(args.zip_path)
    if not src.exists():
        sys.exit(f"파일이 없습니다: {src}")

    # 1) 목차를 읽을 수 있나. 중앙 디렉터리만 읽으므로 파일이 커도 즉시 끝난다.
    names = None
    try:
        with zipfile.ZipFile(src) as z:
            names = z.namelist()
    except zipfile.BadZipFile:
        pass

    if names is not None:
        print(f"[ok] 목차 정상 — 항목 {len(names):,}개 ({src.stat().st_size:,} bytes)")
        if args.verify:
            # 전체 멤버를 읽어 CRC 를 맞춰본다. 큰 파일에서는 오래 걸리므로 기본값이 아니다.
            print("[verify] 내용 CRC 검증 중 — 파일이 크면 시간이 걸립니다...")
            with zipfile.ZipFile(src) as z:
                bad = z.testzip()
            if bad is not None:
                print(f"[verify] 내용이 깨진 항목 발견: {bad} — 재구성으로 진행합니다")
                names = None
            else:
                print("[verify] 통과 — 모든 항목의 내용이 온전합니다")
        if names is not None:
            if args.list:
                for nm in names[:20]:
                    print(f"  {nm}")
                if len(names) > 20:
                    print(f"  ... 외 {len(names) - 20:,}개")
            print("복구가 필요 없습니다."
                  + ("" if args.verify else " (내용까지 확인하려면 --verify)"))
            return 0
    else:
        print("[!] 목차(EOCD)를 읽을 수 없습니다 — 중단된 실행으로 보고 스캔합니다.")

    # 2) 로컬 헤더를 훑어 살릴 수 있는 멤버를 찾는다
    print(f"[scan] {src} ({src.stat().st_size:,} bytes)")
    members, warnings = scan_members(src)
    for w in warnings:
        print(f"  [warn] {w}", file=sys.stderr)

    if not members:
        sys.exit("복구할 수 있는 항목을 찾지 못했습니다.")

    total = sum(m.file_size for m in members)
    print(f"[scan] 항목 {len(members):,}개, 원본 합계 {total:,} bytes")

    if args.list:
        for m in members[:20]:
            print(f"  {m.name}  {m.file_size:,} bytes")
        if len(members) > 20:
            print(f"  ... 외 {len(members) - 20:,}개")
        return 0

    dst = Path(args.out) if args.out else src.with_suffix(src.suffix + ".repaired.zip")
    if args.in_place and args.out:
        sys.exit("--in-place 와 --out 은 같이 쓸 수 없습니다.")

    print(f"[write] {dst}")
    stats = rebuild(src, dst, members)

    with zipfile.ZipFile(dst) as z:  # 복구본 자체 검증
        bad = z.testzip()
    if bad:
        sys.exit(f"복구본 검증 실패: {bad}")

    if args.in_place:
        backup = src.with_suffix(src.suffix + ".bak")
        src.replace(backup)
        dst.replace(src)
        print(f"[done] 원본 교체 완료. 원본 백업: {backup}")
        dst = src

    print("\n=== 요약 ===")
    for k, v in stats.items():
        print(f"  {k}: {v:,}")
    print(f"  복구본: {dst} ({dst.stat().st_size:,} bytes) — 검증 통과")
    return 1 if (stats["crc_failed"] or stats["unreadable"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
