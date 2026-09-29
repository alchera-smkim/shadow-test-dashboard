#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate a self-contained Shadow OCR comparison dashboard from a CSV export."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from shadow_app.responses import (
    SSA_CONFIDENCE_KEYS,
    SSA_REAL_KEYS,
    response_code,
    response_data,
    response_message,
    response_state,
)


COLUMNS = (
    "id", "transaction_id", "s3_image_url", "ekyc_result", "attempt_id",
    "customer_id", "requested_operations", "shadow_result", "error_details",
    "created_at", "ekyc_provider_elapsed_ms", "shadow_provider_elapsed_ms",
)
OPTIONAL_COLUMNS = COLUMNS + ("customer_name",)

FIELDS = (
    ("mrz1", "MRZ 1", "mrz1", "mrz1"),
    ("mrz2", "MRZ 2", "mrz2", "mrz2"),
    ("gender", "성별", "gender", "gender"),
    ("user_name", "이름", "userName", "user_name"),
    ("birth_date", "생년월일", "birthDate", "birth_date"),
    ("expiry_date", "만료일", "expiryDate", "expiry_date"),
    ("passport_no", "여권번호", "passportNo", "passport_no"),
    ("nationality", "국적", "nationality", "nationality"),
)


def backup_members_for_s3_key(key: str) -> tuple[str, ...]:
    """Return current and legacy paths produced by images/backup.py."""
    if "/" not in key:
        return ()
    prefix, base = key.split("/", 1)
    if not prefix or not base or "/" in base:
        return ()
    parts = base.split("_")
    if prefix == "shadow" and len(parts) >= 3 and parts[0].isdigit():
        customer_id, transaction_id = parts[0], parts[1]
        current = f"{customer_id}/{transaction_id}/{prefix}_{base}.enc"
        legacy = f"{customer_id}/unknown/{prefix}_{base}.enc"
        return (current, legacy)
    elif len(parts) >= 4 and parts[0].isdigit():
        customer_id, transaction_id = parts[0], parts[2]
    else:
        return ()
    return (f"{customer_id}/{transaction_id}/{prefix}_{base}.enc",)


def backup_member_for_s3_key(key: str) -> str | None:
    members = backup_members_for_s3_key(key)
    return members[0] if members else None


def shadow_image_matches_result(key: str, transaction_id: str, attempt_id: str) -> bool:
    """Verify the Shadow object name belongs to the synchronized result identifiers."""
    if not key.startswith("shadow/"):
        return False
    base = key.split("/", 1)[1]
    parts = base.split("_", 2)
    if len(parts) != 3:
        return False
    image_attempt_id = parts[2].rsplit(".", 1)[0]
    return parts[1] == str(transaction_id) and image_attempt_id == str(attempt_id)


def normalized(value: object) -> str:
    return " ".join(str(value).strip().upper().split())


def has_ocr_value(value: object) -> bool:
    """Treat null, missing, empty, and whitespace-only OCR fields as absent."""
    return value is not None and normalized(value) != ""


def parse_json(value: str) -> dict:
    try:
        result = json.loads(value)
        return result if isinstance(result, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def as_text(value: object) -> str:
    return "" if value is None else str(value)


def as_int(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def first_value(data: dict, *keys: str) -> object:
    for key in keys:
        if key in data:
            return data[key]
    return None


def first_ocr_value(data: dict, *keys: str) -> object:
    """Select the first populated OCR value, skipping blank aliases."""
    for key in keys:
        value = data.get(key)
        if has_ocr_value(value):
            return value
    return None


def state(result: dict) -> str:
    return response_state(result)


def backfill_summary(events) -> dict:
    """Expose only display fields, not raw diagnostic payloads or request headers."""
    result = {}
    if not isinstance(events, dict):
        return result
    for provider in ("quram", "shadow"):
        event = events.get(provider)
        if not isinstance(event, dict):
            continue
        response = event.get("response", {})
        nodes = response.get("nodes", []) if isinstance(response, dict) else []
        root = next((n for n in nodes if isinstance(n, dict) and n.get("path") == "$"), {})
        metadata = next((n for n in nodes if isinstance(n, dict)
                         and n.get("path") == "$.result" and "code" in n), None)
        code = metadata.get("code") if metadata is not None else root.get("error_code")
        message = metadata.get("message") if metadata is not None else root.get("message")
        result[provider] = {
            "status": event.get("status"), "http": event.get("http_status"),
            "at": event.get("at"), "errorType": event.get("error_type"),
            "code": as_text(code)[:100],
            "message": as_text(message)[:500],
            "transaction": as_text(root.get("transaction_id"))[:200],
        }
    return result


def records_from_rows(rows) -> list[dict]:
    records: list[dict] = []
    for source in rows:
        row = {column: as_text(source[column]) for column in COLUMNS}
        row["customer_name"] = as_text(source.get("customer_name", ""))
        ekyc = parse_json(row["ekyc_result"])
        shadow = parse_json(row["shadow_result"])
        ekyc_data = response_data(ekyc)
        shadow_data = response_data(shadow)

        comparisons = {}
        field_values = {}
        mismatch_fields = []
        extracted_fields = []
        for key, _label, ekyc_key, shadow_key in FIELDS:
            # Key casing has varied by endpoint/version, but provider identity
            # always follows the explicit database column.
            left = first_value(ekyc_data, ekyc_key, shadow_key)
            right = first_value(shadow_data, shadow_key, ekyc_key)
            if key == "user_name":
                left = first_ocr_value(ekyc_data, ekyc_key, shadow_key, "userNameEng", "user_name_eng")
                right = first_ocr_value(shadow_data, shadow_key, ekyc_key, "user_name_eng", "userNameEng")
            extracted_fields.append((key, left, right))

        ekyc_has_ocr_data = any(has_ocr_value(left) for _key, left, _right in extracted_fields)
        shadow_has_ocr_data = any(has_ocr_value(right) for _key, _left, right in extracted_fields)
        providers_have_ocr_data = ekyc_has_ocr_data and shadow_has_ocr_data

        for key, left, right in extracted_fields:
            left_present = has_ocr_value(left)
            right_present = has_ocr_value(right)
            comparable = left_present and right_present
            matched = comparable and normalized(left) == normalized(right)
            mismatched = providers_have_ocr_data and (
                left_present != right_present or (comparable and not matched)
            )
            comparisons[key] = {
                "comparable": comparable,
                "matched": matched,
                "mismatched": mismatched,
            }
            field_values[key] = {"ekyc": left, "shadow": right}
            if mismatched:
                mismatch_fields.append(key)

        created = row["created_at"].strip()
        try:
            day = datetime.fromisoformat(created).date().isoformat()
        except ValueError:
            day = created[:10] or "unknown"

        errors = parse_json(row["error_details"])
        if not errors:
            try:
                parsed_errors = json.loads(row["error_details"])
                error_count = len(parsed_errors) if isinstance(parsed_errors, list) else 0
            except json.JSONDecodeError:
                error_count = 1 if row["error_details"].strip() else 0
        else:
            error_count = len(errors)

        s3_key = row["s3_image_url"]
        records.append({
            "id": row["id"],
            "attempt": row["attempt_id"],
            "transaction": row["transaction_id"],
            "s3Path": s3_key,
            "backupPath": backup_member_for_s3_key(s3_key) or "백업 경로 확인 불가",
            "imageAvailable": bool(s3_key),
            "customer": row["customer_id"] or "미상",
            "customerName": row["customer_name"].strip(),
            "operation": row["requested_operations"] or "미상",
            "created": created,
            "day": day,
            "ekycState": state(ekyc),
            "shadowState": state(shadow),
            "ekycError": response_code(ekyc),
            "shadowError": response_code(shadow),
            "ekycMessage": response_message(ekyc),
            "shadowMessage": response_message(shadow),
            "ekycMs": as_int(row["ekyc_provider_elapsed_ms"]),
            "shadowMs": as_int(row["shadow_provider_elapsed_ms"]),
            "errorCount": error_count,
            "fields": comparisons,
            "values": field_values,
            "mismatches": mismatch_fields,
            "idTypeEkyc": first_ocr_value(ekyc_data, "idType", "id_type"),
            "idTypeShadow": first_ocr_value(shadow_data, "id_type", "idType"),
            "ssaEkyc": first_value(ekyc_data, *SSA_REAL_KEYS),
            "ssaShadow": first_value(shadow_data, *SSA_REAL_KEYS),
            "ssaConfidenceEkyc": first_value(ekyc_data, *SSA_CONFIDENCE_KEYS),
            "ssaConfidenceShadow": first_value(shadow_data, *SSA_CONFIDENCE_KEYS),
            "ssaBackfill": backfill_summary(source.get("ssa_backfill")),
        })
    return records


def read_rows(path: Path) -> list[dict]:
    rows: list[dict] = []
    with path.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.reader(stream)
        header: tuple[str, ...] | None = None
        for line_number, values in enumerate(reader, 1):
            if not values:
                continue
            if values[0].strip().lower() == "id":
                header = tuple(value.strip().lower() for value in values)
                continue
            columns = header or (OPTIONAL_COLUMNS if len(values) == len(OPTIONAL_COLUMNS) else COLUMNS)
            if len(values) != len(columns):
                raise ValueError(
                    f"line {line_number}: expected {len(COLUMNS)} or {len(OPTIONAL_COLUMNS)} columns, "
                    f"got {len(values)}"
                )
            rows.append(dict(zip(columns, values)))
    return records_from_rows(rows)


def render(records: list[dict]) -> str:
    payload = json.dumps(records, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    field_meta = json.dumps(
        [{"key": key, "label": label} for key, label, *_ in FIELDS],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return TEMPLATE.replace("__DATA__", payload).replace("__FIELDS__", field_meta)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="12-column CSV export")
    parser.add_argument("--output", default=Path("shadow_app/dashboard/dist/index.html"), type=Path)
    args = parser.parse_args()
    records = read_rows(args.input)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(render(records), encoding="utf-8")
    print(f"generated {args.output} from {len(records)} rows")


TEMPLATE = r'''<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta name="description" content="eKYC와 Shadow OCR 결과의 일별 비교 대시보드">
  <title>Shadow Test Report</title>
  <script>try{document.documentElement.dataset.theme=localStorage.getItem('shadow-theme')||'light'}catch(e){document.documentElement.dataset.theme='light'}</script>
  <style>
    :root{--bg:#07111f;--panel:#0d1b2d;--panel2:#102238;--line:#20354c;--text:#eff7ff;--muted:#91a5ba;--cyan:#46d4d9;--blue:#65a7ff;--amber:#ffbd59;--red:#ff727b;--green:#62d394;--r:14px;color-scheme:dark}
    *{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at 85% 0,#123255 0,transparent 28rem),var(--bg);color:var(--text);font-family:Inter,Pretendard,"Noto Sans KR",system-ui,sans-serif;font-size:16px;line-height:1.5}
    .wrap{max-width:1440px;margin:auto;padding:28px 32px 56px}.top{display:flex;justify-content:space-between;gap:24px;align-items:center;margin-bottom:20px}.header-actions{display:flex;align-items:stretch;justify-content:flex-end;gap:8px}.eyebrow{color:var(--cyan);font-size:.75rem;font-weight:800;letter-spacing:.16em;text-transform:uppercase}.title{margin:.35rem 0 0;font-size:clamp(1.8rem,4vw,3.1rem);letter-spacing:-.045em;line-height:1.08}.meta{text-align:right;color:var(--muted);font-size:.78rem;padding-top:6px}.meta strong{display:block;color:var(--text);font-size:.9rem}
    .data-summary{display:flex;align-items:center;gap:7px;padding:7px 10px;border:1px solid var(--line);border-radius:9px;background:rgba(13,27,45,.84);white-space:nowrap}.data-summary strong{font-size:.72rem}.data-summary small{color:var(--muted);font-size:.66rem}.data-summary small::before{content:"·";margin-right:7px;color:#526a82}
    .config-button,.theme-button{display:inline-flex;align-items:center;gap:7px;border:1px solid #315170;background:#122a43;color:#d8e6f3;border-radius:9px;padding:9px 12px;font-size:.74rem;font-weight:700;cursor:pointer;box-shadow:inset 0 1px 0 rgba(255,255,255,.04);transition:border-color .15s,background .15s,transform .15s}.config-button:hover,.theme-button:hover{border-color:#4f789f;background:#173451}.config-button:active,.theme-button:active{transform:translateY(1px);background:#0f2439}.config-button .button-icon,.config-button .button-arrow,.theme-button .button-icon{color:#86a4bf}.config-button .button-icon,.theme-button .button-icon{font-size:.86rem}.config-button .button-arrow{margin-left:2px;font-size:1rem;line-height:1}.config-off{color:var(--muted)}
    .filters{display:grid;grid-template-columns:minmax(320px,1.35fr) minmax(220px,.65fr);gap:14px;align-items:end;background:rgba(13,27,45,.84);border:1px solid var(--line);border-radius:var(--r);padding:16px;margin-bottom:16px;backdrop-filter:blur(12px)}label{display:grid;gap:6px;color:var(--muted);font-size:.76rem;font-weight:700}select,input[type="date"]{width:100%;background:#071522;color:var(--text);border:1px solid #29425c;border-radius:9px;padding:10px 12px;font:inherit}.date-range{display:grid;grid-template-columns:1fr auto 1fr;gap:8px;align-items:center}.date-range span{color:var(--muted);padding-top:20px}.field-error{margin:6px 0 0;color:var(--red);font-size:.72rem;font-weight:700}.field-error[hidden]{display:none}input[type="date"]:invalid{border-color:var(--red);outline-color:var(--red)}
    .kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:16px}.card,.panel{background:linear-gradient(145deg,rgba(16,34,56,.96),rgba(10,24,40,.96));border:1px solid var(--line);border-radius:var(--r);box-shadow:0 18px 45px rgba(0,0,0,.16)}.card{padding:17px 18px;min-height:118px}.card .label{color:var(--muted);font-size:.78rem;font-weight:700}.value{font-size:clamp(1.55rem,2.8vw,2.35rem);font-weight:780;letter-spacing:-.04em;margin-top:8px}.sub{font-size:.75rem;color:var(--muted);margin-top:2px}.cyan{color:var(--cyan)}.amber{color:var(--amber)}.red{color:var(--red)}
    .grid{display:grid;grid-template-columns:1.25fr .75fr;gap:16px;margin-bottom:16px}.full{grid-column:1/-1}.panel{padding:20px;min-width:0}.panel h2{font-size:1rem;margin:0 0 4px;letter-spacing:-.01em}.hint{color:var(--muted);font-size:.75rem;margin-bottom:18px}.chart{display:flex;gap:7px;align-items:end;height:180px;border-bottom:1px solid var(--line);padding:0 4px}.bar-wrap{height:100%;display:flex;flex:1;gap:2px;align-items:end;position:relative}.bar{min-height:2px;flex:1;border-radius:4px 4px 0 0;background:var(--blue)}.bar.shadow{background:var(--cyan)}.bar-label{position:absolute;bottom:-25px;left:50%;transform:translateX(-50%);color:var(--muted);font-size:.68rem;white-space:nowrap}.legend{display:flex;gap:18px;margin-top:32px;color:var(--muted);font-size:.75rem}.dot{display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:6px;background:var(--blue)}.dot.s{background:var(--cyan)}
    table{border-collapse:separate;border-spacing:0;width:100%;font-size:.82rem}th{color:var(--muted);text-align:left;font-weight:700;border-bottom:1px solid var(--line);padding:9px 8px}td{border-bottom:1px solid rgba(32,53,76,.7);padding:10px 8px}tbody tr:last-child td{border-bottom:0}.right{text-align:right}.center{text-align:center}.meter{height:7px;background:#071522;border-radius:9px;overflow:hidden;min-width:90px}.meter span{display:block;height:100%;background:linear-gradient(90deg,var(--blue),var(--cyan));border-radius:inherit}.status{display:inline-flex;align-items:center;border:1px solid var(--line);border-radius:999px;padding:3px 8px;font-size:.7rem}.status.good{color:var(--green);border-color:#285d49}.status.bad{color:var(--red);border-color:#61333a}.status.warn{color:var(--amber);border-color:#72582d;background:rgba(255,189,89,.06)}.matrix{display:grid;grid-template-columns:1fr 1fr;gap:10px}.matrix div{background:#091827;border:1px solid var(--line);border-radius:10px;padding:13px}.matrix b{font-size:1.3rem;display:block}.matrix small{color:var(--muted)}.section-action{border:1px solid #315170;background:#122a43;color:var(--text);border-radius:8px;padding:7px 11px;cursor:pointer}.section-action:hover{border-color:var(--cyan);color:var(--cyan)}
    .table-scroll,.dialog-table{overflow:auto;scrollbar-color:#315170 #091827;scrollbar-width:thin}.table-scroll{max-height:300px}.dialog-table{max-height:min(320px,40vh)}.table-scroll thead th,.dialog-table thead th{position:sticky;top:0;z-index:1;background:#102238;box-shadow:0 1px 0 var(--line)}.cases{overflow-x:auto;overflow-y:hidden}.cases table{min-width:1040px;table-layout:fixed}.cases thead{display:table;width:100%;table-layout:fixed}.cases tbody{display:block;max-height:380px;overflow-y:auto;scrollbar-color:#315170 #091827;scrollbar-width:thin}.cases tbody tr{display:table;width:100%;table-layout:fixed}.cases thead th{background:#102238;box-shadow:0 1px 0 var(--line)}.cases thead th,.cases tbody td{text-align:center}.cases .status.good{background:rgba(98,211,148,.11)}.cases .status.bad{background:rgba(255,114,123,.11)}.cases .status.warn{background:rgba(255,189,89,.11)}.detail-fields{table-layout:fixed;min-width:680px}.detail-fields th,.detail-fields td{overflow-wrap:anywhere}.detail-fields th:last-child,.detail-fields td:last-child{text-align:center}.detail-fields .status{background:rgba(145,165,186,.1)}.detail-fields .status.good{background:rgba(98,211,148,.13)}.detail-fields .status.bad{background:rgba(255,114,123,.13)}.ocr-heading{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap;margin-bottom:4px}.ocr-heading h2{margin:0}.diff-legend{display:flex;align-items:center;gap:12px;color:var(--muted);font-size:.7rem}.diff-legend span{display:inline-flex;align-items:center;gap:5px}.diff-swatch{width:12px;height:12px;border-radius:3px;border-bottom:2px solid}.diff-swatch.ekyc{background:rgba(255,114,123,.24);border-color:var(--red)}.diff-swatch.shadow{background:rgba(70,212,217,.22);border-color:var(--cyan)}.diff-token{padding:1px 0;border-radius:3px;color:inherit}.diff-ekyc{background:rgba(255,114,123,.24);border-bottom:2px solid var(--red)}.diff-shadow{background:rgba(70,212,217,.22);border-bottom:2px solid var(--cyan)}.diff-empty{color:var(--muted);font-family:Inter,Pretendard,"Noto Sans KR",system-ui,sans-serif;font-style:italic}.panel-head{display:flex;justify-content:space-between;gap:18px;align-items:center;margin-bottom:14px}.panel-head .hint{margin-bottom:0}.panel-controls{display:flex;align-items:center;justify-content:flex-end;flex-wrap:wrap;gap:6px;padding:5px;background:#091827;border:1px solid var(--line);border-radius:10px}.panel-controls label{display:flex;align-items:center;gap:7px;padding-left:8px;color:var(--muted);font-size:.7rem;white-space:nowrap}.panel-controls label+label{border-left:1px solid var(--line)}.panel-controls select{width:auto;min-width:112px;border:0;background:#102842;padding:7px 28px 7px 10px;font-size:.78rem;font-weight:700}.empty{display:none;color:var(--muted);padding:36px;text-align:center}.foot{margin-top:18px;color:var(--muted);font-size:.75rem;display:flex;justify-content:space-between;gap:24px}.pill{display:inline-block;background:#162a42;border-radius:5px;padding:2px 6px;margin:2px;color:#c6d7e8}.privacy{color:var(--amber)}button{font:inherit}.detail-btn,.close-btn,.image-btn{border:1px solid #315170;background:#122a43;color:var(--text);border-radius:8px;padding:6px 10px;cursor:pointer;text-decoration:none;display:inline-flex;align-items:center;gap:6px}.detail-btn:hover,.close-btn:hover,.image-btn:hover{border-color:var(--cyan)}.image-btn svg{width:15px;height:15px;fill:none;stroke:currentColor;stroke-width:1.8}.image-actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:9px}dialog{width:min(1020px,calc(100vw - 30px));max-height:88vh;padding:0;border:1px solid #315170;border-radius:16px;background:#091827;color:var(--text);box-shadow:0 30px 100px rgba(0,0,0,.6)}dialog::backdrop{background:rgba(2,8,15,.78);backdrop-filter:blur(4px)}.dialog-head{position:sticky;top:0;z-index:2;display:flex;justify-content:space-between;align-items:start;gap:16px;padding:20px 22px;background:#0d1b2d;border-bottom:1px solid var(--line)}.dialog-head h2{margin:0;font-size:1.1rem}.dialog-body{padding:20px 22px}#detailDialog .dialog-head{align-items:center;padding:16px 20px}#detailDialog .dialog-head h2{font-size:1rem;line-height:34px}#detailDialog .dialog-head .close-btn{height:34px;min-width:58px;justify-content:center;padding:0 12px}.detail-meta{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;margin-bottom:20px}.detail-meta div{background:#0d1b2d;border:1px solid var(--line);border-radius:9px;padding:10px}.detail-meta small{display:block;color:var(--muted);margin-bottom:3px}.detail-meta code{word-break:break-all}.detail-image{margin-bottom:16px;padding:12px;border:1px solid var(--line);border-radius:12px;background:#06101c;text-align:center}.detail-image img{display:block;max-width:100%;max-height:52vh;margin:auto;border-radius:8px}.detail-image .image-actions{justify-content:center}.raw{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.76rem;white-space:pre-wrap;word-break:break-all}.different{background:rgba(255,114,123,.08)}.different td:first-child{color:var(--red)}
    html[data-theme="light"]{--bg:#eef3f8;--panel:#fff;--panel2:#f3f7fb;--line:#cbd8e5;--text:#17283a;--muted:#60758a;--cyan:#087f88;--blue:#3478c5;--amber:#a96000;--red:#c43843;--green:#187a4c;color-scheme:light}html[data-theme="light"] body{background:radial-gradient(circle at 85% 0,#d9eaff 0,transparent 28rem),var(--bg)}html[data-theme="light"] .data-summary,html[data-theme="light"] .filters{background:rgba(255,255,255,.9)}html[data-theme="light"] select,html[data-theme="light"] input[type="date"]{background:#fff;color:var(--text);border-color:#b7c8d8}html[data-theme="light"] .card,html[data-theme="light"] .panel{background:linear-gradient(145deg,#fff,#f7fafc);box-shadow:0 12px 32px rgba(45,72,98,.08)}html[data-theme="light"] .matrix div,html[data-theme="light"] .panel-controls{background:#f4f8fb}html[data-theme="light"] .panel-controls select{background:#e8f0f7}html[data-theme="light"] .table-scroll thead th,html[data-theme="light"] .cases thead th,html[data-theme="light"] .dialog-table thead th{background:#edf3f8}html[data-theme="light"] .config-button,html[data-theme="light"] .theme-button,html[data-theme="light"] .detail-btn,html[data-theme="light"] .close-btn,html[data-theme="light"] .image-btn,html[data-theme="light"] .section-action{background:#edf4fa;color:#294761;border-color:#abc0d2}html[data-theme="light"] .config-button:hover,html[data-theme="light"] .theme-button:hover,html[data-theme="light"] .detail-btn:hover,html[data-theme="light"] .close-btn:hover,html[data-theme="light"] .image-btn:hover,html[data-theme="light"] .section-action:hover{background:#e1edf6;border-color:#6d91af}html[data-theme="light"] dialog{background:#fff;box-shadow:0 30px 80px rgba(31,52,73,.25)}html[data-theme="light"] .dialog-head,html[data-theme="light"] .detail-meta div{background:#f3f7fb}html[data-theme="light"] .detail-image{background:#e8eef4}html[data-theme="light"] .meter{background:#dfe8f0}html[data-theme="light"] .pill{background:#e8f0f7;color:#38526b}html[data-theme="light"] td{border-bottom-color:#dce5ed}
    @media(max-width:1000px){.kpis{grid-template-columns:repeat(2,1fr)}.grid{grid-template-columns:1fr}}
    @media(max-width:620px){.wrap{padding:20px 14px 42px}.top{display:block}.header-actions{justify-content:flex-start;flex-wrap:wrap;margin-top:12px}.meta{text-align:left;margin-top:12px}.system-strip{grid-template-columns:1fr}.filters{grid-template-columns:1fr}.kpis{grid-template-columns:1fr 1fr}.card{min-height:100px;padding:14px}.panel{padding:15px}.panel-head{display:block}.panel-controls{margin-top:12px;width:max-content;max-width:100%;flex-wrap:wrap}.panel-controls label+label{border-left:0}.foot{display:block}.wide{overflow-x:auto}.dialog-body{padding:16px}}
    .case-heading{display:flex;align-items:center;justify-content:space-between;gap:20px;width:100%}.case-tools{display:grid;grid-template-columns:auto minmax(260px,340px);justify-content:space-between;align-items:end;gap:20px;padding:0 20px 10px}.case-tools .panel-controls{display:grid;grid-template-columns:180px 160px 180px;gap:12px;width:100%;padding:0;border:0;border-radius:0;background:transparent}.case-tools .panel-controls label{display:grid;gap:4px;padding:0;border:0;font-size:.72rem}.case-tools .panel-controls select{width:100%;min-width:0;height:28px;padding:3px 26px 3px 10px;border:1px solid var(--line);border-radius:8px;background:var(--panel2);font-size:.76rem;font-weight:500}.case-search{display:grid;gap:4px;margin:0;font-size:.8rem}.case-search>label{color:var(--muted);font-size:.72rem}.case-sort{display:flex;align-items:center;gap:8px;white-space:nowrap;font-size:.72rem}.case-sort select{width:100px;height:28px;padding:3px 10px;border-radius:7px;background:var(--panel2);font-size:.78rem;font-weight:500}
    .case-search-field{position:relative;width:100%}.case-search-field svg{position:absolute;left:10px;top:6px;width:16px;height:16px;fill:none;stroke:var(--muted);stroke-width:1.7;pointer-events:none}
    .case-search input{width:100%;height:28px;padding:3px 10px 6px 32px;border:1px solid var(--line);border-radius:8px;background:var(--panel2);color:var(--text);font:inherit;font-size:.76rem}.case-search input::placeholder{color:var(--muted)}
    .case-search input:focus-visible,.page-nav:focus-visible{outline:2px solid var(--cyan);outline-offset:3px}
    .case-panel{padding:0;overflow:hidden}.case-panel .panel-head{padding:12px 20px 8px;margin:0}.case-panel h2{margin:0}html[data-theme="light"] .case-tools .panel-controls{background:transparent}html[data-theme="light"] .case-tools .panel-controls select{background:var(--panel2);border-color:var(--line)}
    .case-panel .cases tbody{scrollbar-color:var(--line) var(--panel2)}.case-panel .cases tbody tr:hover{background:var(--panel2)}
    .case-pagination{display:flex;align-items:center;justify-content:space-between;gap:18px;flex-wrap:wrap;padding:16px 20px;border-top:1px solid var(--line);background:var(--panel2);font-size:.78rem}
    .case-page-summary{display:flex;align-items:center;flex-wrap:wrap;gap:20px}.case-pagination label{display:flex;align-items:center;gap:10px;white-space:nowrap;font-weight:400}
    #caseRange{font-variant-numeric:tabular-nums;color:var(--muted)}#casePageSize{width:82px;padding:7px 10px;border-radius:6px;font-size:.78rem}
    .case-page-buttons{display:flex;align-items:center;gap:4px}.page-nav{display:inline-flex;align-items:center;justify-content:center;width:34px;height:34px;padding:0;border:0;border-radius:6px;background:transparent;color:var(--muted);cursor:pointer}
    .page-nav svg{width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}.page-nav:hover:not(:disabled){background:var(--line);color:var(--text)}.page-nav:disabled{opacity:.3;cursor:not-allowed}
    #casePageInfo{min-width:100px;text-align:center;color:var(--text);font-weight:600;font-variant-numeric:tabular-nums}
    @media(max-width:1000px){.case-tools{grid-template-columns:1fr;gap:16px}}@media(max-width:620px){.case-tools{padding:0 15px 15px}.case-tools .panel-controls{grid-template-columns:1fr;max-width:none;margin:0}.case-panel{padding:0}.case-panel .panel-head{padding:15px}.case-pagination{padding:14px 15px;justify-content:center;gap:12px}.case-page-summary{width:100%;justify-content:space-between;gap:10px}}
    .ssa-detail{margin:22px 0}.ssa-result-grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}.ssa-result-card{border:1px solid var(--line);border-radius:12px;padding:16px;background:var(--panel2)}.ssa-result-card header{display:flex;align-items:center;justify-content:space-between;gap:10px}.ssa-result-card h3{font-size:.9rem;margin:0}.ssa-verdict{display:flex;align-items:center;gap:12px;margin:18px 0}.ssa-verdict small{color:var(--muted)}.ssa-result-card dl{margin:12px 0;font-size:.8rem}.ssa-result-card dt{color:var(--muted);font-size:.72rem;margin-top:12px}.ssa-result-card dd{margin:4px 0;overflow-wrap:anywhere}.ssa-result-card details{border-top:1px solid var(--line);padding-top:12px}.ssa-result-card summary{cursor:pointer;color:var(--muted);font-size:.78rem}@media(max-width:620px){.ssa-result-grid{grid-template-columns:1fr}}
    .case-tools{display:flex;justify-content:flex-start;align-items:center;gap:10px;padding:4px 20px 14px;flex-wrap:wrap}.case-search{width:300px;flex:0 1 300px;margin-left:auto}.case-search input{height:32px;padding:5px 10px 5px 32px}.case-search-field svg{top:8px}
    .case-tools .panel-controls{display:flex;width:auto;gap:8px;flex-wrap:wrap}.case-tools .panel-controls label{display:flex;align-items:center;gap:3px;height:32px;border:1px solid var(--line);border-radius:7px;padding:0 8px;background:var(--panel2)}.case-tools .panel-controls label span{white-space:nowrap;font-weight:500;color:var(--muted)}.case-tools .panel-controls label span::after{content:":"}.case-tools .panel-controls select{width:auto;max-width:180px;height:30px;border:0;padding:3px 2px;background:transparent;border-radius:0}.case-tools .panel-controls label:focus-within{outline:2px solid var(--cyan);outline-offset:2px}
    html[data-theme="light"] .case-tools .panel-controls select{background:transparent;border:0}.table-sort{border:0;background:transparent;color:inherit;font:inherit;font-weight:700;cursor:pointer;padding:4px 8px}.table-sort:hover{color:var(--cyan)}.table-sort:focus-visible{outline:2px solid var(--cyan);outline-offset:2px}
    @media(max-width:620px){.case-tools{padding:0 15px 12px}.case-search{flex-basis:100%;width:100%}}
    .detail-meta .request-error,.request-error{margin-top:12px;padding:12px 0 0;border:0;border-top:1px solid var(--line);border-radius:0;background:transparent;font-size:.8rem;overflow-wrap:anywhere}.request-error small{color:var(--muted)}.request-error p{margin:6px 0 0}
    .case-search{display:flex;align-items:center;gap:8px;width:400px;flex-basis:400px}.case-search>label{flex:none;font-weight:600;white-space:nowrap}.case-search-field{flex:1;min-width:0}.case-search input{background:#091827;border-color:#66829e;cursor:text;box-shadow:inset 0 1px 2px rgba(0,0,0,.12)}.case-search input:hover{border-color:var(--cyan)}.case-search input:focus{border-color:var(--cyan);outline:2px solid var(--cyan);outline-offset:1px}html[data-theme="light"] .case-search input{background:#fff;border-color:#91a8bd}html[data-theme="light"] .case-search input:hover,html[data-theme="light"] .case-search input:focus{border-color:var(--cyan)}@media(max-width:620px){.case-search{flex-basis:100%;width:100%}}
    .ssa-confidence{display:flex;align-items:baseline;flex-wrap:wrap;column-gap:6px;row-gap:3px;min-width:0}.ssa-confidence small{white-space:nowrap}.ssa-confidence strong{font-size:.85rem;font-weight:700;color:var(--text);font-variant-numeric:tabular-nums;overflow-wrap:anywhere}.ssa-verdict{align-items:center}
    .ssa-verdict .status.good{background:rgba(98,211,148,.11)}.ssa-verdict .status.bad{background:rgba(255,114,123,.11)}
  </style>
</head>
<body><main class="wrap">
  <header class="top"><div><h1 class="title">Shadow Test Report</h1></div><div class="header-actions"><div class="data-summary" aria-label="전체 결과 데이터 현황"><strong id="dataStatus">확인 중</strong><small id="dataStatusTime">최신 시각 확인 중</small></div><button type="button" class="config-button" id="configBtn"><span class="button-icon" aria-hidden="true">⚙</span><span>Shadow Test ON/OFF 설정</span><span class="button-arrow" aria-hidden="true">›</span></button><button type="button" class="theme-button" id="themeToggle" aria-label="화면 모드 전환"><span class="button-icon" id="themeIcon" aria-hidden="true">☀</span><span id="themeLabel">라이트 모드</span></button></div></header>
  <section class="filters" aria-label="대시보드 필터">
    <div class="date-filter"><div class="date-range"><label>시작 날짜<input type="date" id="dateFrom" aria-describedby="dateError"></label><span>–</span><label>종료 날짜<input type="date" id="dateTo" aria-describedby="dateError"></label></div><p class="field-error" id="dateError" role="alert" hidden></p></div><label>고객사<select id="customer"></select></label>
  </section>
  <section class="kpis">
    <article class="card"><div class="label">eKYC · Shadow 모두 성공</div><div class="value cyan" id="bothSuccess">—</div><div class="sub">동일 OCR 요청에서 모두 success</div></article>
    <article class="card"><div class="label">전체 필드 일치</div><div class="value" id="allMatch">—</div><div class="sub">8개 OCR 필드 비교 가능 건 기준</div></article>
    <article class="card"><div class="label">요청 처리 결과 불일치</div><div class="value amber" id="outcomeDiff">—</div><div class="sub">eKYC와 Shadow의 요청 성공 여부가 다른 요청</div></article>
    <article class="card"><div class="label">Shadow 응답시간 (p95)</div><div class="value" id="shadowP95">—</div><div class="sub" id="latencyDelta">eKYC Provider p95와 비교</div></article>
  </section>
  <section class="grid">
    <article class="panel full"><div class="panel-head"><div><h2>요청 결과 조합</h2><div class="hint">eKYC와 Shadow의 success 값 기준</div></div><button type="button" class="section-action" id="fieldStatsBtn">OCR 필드 일치율 보기</button></div><div class="matrix" id="matrix"></div></article>
  </section>
  <section class="panel case-panel"><div class="panel-head"><div class="case-heading"><h2>요청별 결과 비교</h2><label class="case-sort">정렬<select id="caseSort" aria-label="생성 시각 정렬"><option value="desc" selected>최신순</option><option value="asc">오래된순</option></select></label></div></div><div class="case-tools"><div class="panel-controls" aria-label="목록 표시 설정"><label><span>요청 결과</span><select id="outcomeFilter"><option value="all" selected>전체 결과</option><option value="shadow_only">Shadow만 성공</option><option value="ekyc_only">eKYC만 성공</option><option value="both_failure">eKYC · Shadow 모두 실패</option></select></label><label><span>OCR 불일치</span><select id="ocrFieldFilter"><option value="none" selected>전체</option><option value="any">하나 이상 불일치</option><option value="mrz1">MRZ 1</option><option value="mrz2">MRZ 2</option><option value="gender">성별</option><option value="user_name">이름</option><option value="birth_date">생년월일</option><option value="expiry_date">만료일</option><option value="passport_no">여권번호</option><option value="nationality">국적</option></select></label><label><span>SSA</span><select id="ssaFilter"><option value="none" selected>전체</option><option value="mismatch">판정 불일치 전체</option><option value="shadow_real">eKYC만 FAKE</option><option value="ekyc_real">Shadow만 FAKE</option><option value="both_fake">둘 다 FAKE</option><option value="unavailable">판정 불가 · 요청 실패</option></select></label></div><div class="case-search" aria-label="요청 ID 검색"><label for="caseIdSearch">요청 ID 검색</label><div class="case-search-field"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4 4"/></svg><input type="search" id="caseIdSearch" aria-label="요청 ID 검색" placeholder="transaction_id / attempt_id 입력" autocomplete="off" spellcheck="false"></div></div></div><div class="cases wide"><table><thead><tr><th>생성 시각</th><th>고객사</th><th>요청 성공 여부<br><small>eKYC / Shadow</small></th><th>OCR 불일치 필드</th><th>SSA 판정 결과<br><small>eKYC / Shadow</small></th><th class="right">응답시간 (ms)<br><small>eKYC / Shadow</small></th><th></th></tr></thead><tbody id="cases"></tbody></table><div class="empty" id="empty">선택한 조건에 표시할 요청이 없습니다.</div></div><nav class="case-pagination" aria-label="OCR 요청 목록 페이지"><div class="case-page-summary"><span id="caseRange" role="status" aria-live="polite"></span><label>페이지당 <select id="casePageSize" aria-label="페이지당 요청 수"><option value="50" selected>50건</option><option value="100">100건</option><option value="200">200건</option></select></label></div><div class="case-page-buttons"><button type="button" class="page-nav" id="caseFirst" aria-label="첫 페이지" title="첫 페이지"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 5v14M17 6l-6 6 6 6"/></svg></button><button type="button" class="page-nav" id="casePrev" aria-label="이전 페이지" title="이전 페이지"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m15 6-6 6 6 6"/></svg></button><span id="casePageInfo"></span><button type="button" class="page-nav" id="caseNext" aria-label="다음 페이지" title="다음 페이지"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m9 6 6 6-6 6"/></svg></button><button type="button" class="page-nav" id="caseLast" aria-label="마지막 페이지" title="마지막 페이지"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M18 5v14M7 6l6 6-6 6"/></svg></button></div></nav></section>
</main>
<dialog id="detailDialog"><div class="dialog-head"><h2 id="detailTitle">요청 상세</h2><button class="close-btn" id="closeDialog" type="button">닫기</button></div><div class="dialog-body" id="detailBody"></div></dialog>
<dialog id="fieldStatsDialog"><div class="dialog-head"><div><h2>OCR 필드 완전 일치율</h2><div class="hint">양쪽 값이 모두 있는 행만 대상 · 대소문자와 공백 정규화 후 한 글자라도 다르면 불일치</div></div><button class="close-btn" id="fieldStatsClose" type="button">닫기</button></div><div class="dialog-body"><div class="table-scroll"><table><thead><tr><th>필드</th><th class="center">양쪽 값 존재 건수</th><th class="center">완전 일치 건수</th><th>완전 일치율</th></tr></thead><tbody id="fields"></tbody></table></div></div></dialog>
<dialog id="configDialog"><div class="dialog-head"><h2>고객사별 Shadow Test 사용 여부</h2><button class="close-btn" id="configClose" type="button">닫기</button></div><div class="dialog-body"><p class="hint">운영 DB에서 동기화한 현재 설정입니다. 설정 행이 없는 고객사는 미사용으로 표시됩니다.</p><div class="dialog-table"><table><thead><tr><th>고객사</th><th>사용 여부</th><th>설정 변경 시각</th></tr></thead><tbody id="configRows"></tbody></table></div></div></dialog>
<script>
const DATA=__DATA__; const FIELD_META=__FIELDS__;
const $=id=>document.getElementById(id); const pct=(n,d)=>d?`${(n/d*100).toFixed(1)}%`:'—';
const esc=v=>String(v??'—').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function characterDiff(leftValue,rightValue){
 const left=Array.from(String(leftValue??'')),right=Array.from(String(rightValue??''));
 const changed=(value,side)=>`<mark class="diff-token diff-${side}">${esc(value)}</mark>`;
 if(!left.length||!right.length)return {ekyc:left.length?changed(left.join(''),'ekyc'):'<span class="diff-empty">값 없음</span>',shadow:right.length?changed(right.join(''),'shadow'):'<span class="diff-empty">값 없음</span>'};
 // OCR fields are short, but cap the quadratic LCS table for malformed payloads.
 if(left.length*right.length>250000)return {ekyc:changed(left.join(''),'ekyc'),shadow:changed(right.join(''),'shadow')};
 const lcs=Array.from({length:left.length+1},()=>new Uint16Array(right.length+1));
 for(let i=left.length-1;i>=0;i--)for(let j=right.length-1;j>=0;j--)lcs[i][j]=left[i]===right[j]?lcs[i+1][j+1]+1:Math.max(lcs[i+1][j],lcs[i][j+1]);
 const parts={ekyc:[],shadow:[]};let i=0,j=0;
 while(i<left.length&&j<right.length){
  if(left[i]===right[j]){parts.ekyc.push([left[i],false]);parts.shadow.push([right[j],false]);i++;j++}
  else if(lcs[i+1][j]>=lcs[i][j+1]){parts.ekyc.push([left[i],true]);i++}
  else{parts.shadow.push([right[j],true]);j++}
 }
 while(i<left.length)parts.ekyc.push([left[i++],true]);
 while(j<right.length)parts.shadow.push([right[j++],true]);
 const render=(items,side)=>{let html='',text='',isChanged=items[0]?.[1]??false;const flush=()=>{if(!text)return;html+=isChanged?changed(text,side):esc(text);text=''};for(const [char,nextChanged] of items){if(nextChanged!==isChanged){flush();isChanged=nextChanged}text+=char}flush();return html};
 return {ekyc:render(parts.ekyc,'ekyc'),shadow:render(parts.shadow,'shadow')};
}
const percentile=(a,p)=>{if(!a.length)return 0;const b=[...a].sort((x,y)=>x-y);return b[Math.floor((b.length-1)*p)]};
const customerLabel=r=>r.customerName?`${r.customer} - ${r.customerName}`:r.customer;
function updateThemeButton(){const light=document.documentElement.dataset.theme==='light';$('themeIcon').textContent=light?'☾':'☀';$('themeLabel').textContent=light?'다크 모드':'라이트 모드'}
function toggleTheme(){const next=document.documentElement.dataset.theme==='light'?'dark':'light';document.documentElement.dataset.theme=next;try{localStorage.setItem('shadow-theme',next)}catch(e){}updateThemeButton()}
const visibleData=DATA.filter(r=>r.imageAvailable!==false),days=[...new Set(visibleData.map(r=>r.day).filter(d=>d&&d!=='unknown'))].sort();if(days.length){$('dateFrom').min=days[0];$('dateFrom').max=days.at(-1);$('dateTo').min=days[0];$('dateTo').max=days.at(-1);$('dateFrom').value=days[0];$('dateTo').value=days.at(-1)}const customers=[...new Map(visibleData.map(r=>[r.customer,customerLabel(r)])).entries()].sort((a,b)=>a[0].localeCompare(b[0],undefined,{numeric:true}));$('customer').innerHTML='<option value="">전체 고객사</option>'+customers.map(([id,label])=>`<option value="${esc(id)}">${esc(label)}</option>`).join('');
function validateDateRange(){const from=$('dateFrom'),to=$('dateTo'),first=days[0]||'',last=days.at(-1)||'';from.min=first;from.max=to.value||last;to.min=from.value||first;to.max=last;let message='';if(days.length&&(!from.value||!to.value))message='시작 날짜와 종료 날짜를 모두 선택해 주세요.';else if(from.value&&to.value&&from.value>to.value)message='시작 날짜는 종료 날짜보다 늦을 수 없습니다.';from.setCustomValidity(message);to.setCustomValidity(message);$('dateError').textContent=message;$('dateError').hidden=!message;return !message}
function filtered(){const from=$('dateFrom').value,to=$('dateTo').value;return visibleData.filter(r=>(!from||r.day>=from)&&(!to||r.day<=to)&&(!$('customer').value||r.customer===$('customer').value))}
function render(){if(!validateDateRange())return;const rows=filtered(),n=rows.length,both=rows.filter(r=>r.ekycState==='success'&&r.shadowState==='success').length,diff=rows.filter(r=>(r.ekycState==='success')!==(r.shadowState==='success')).length;
 $('bothSuccess').textContent=pct(both,n);$('outcomeDiff').textContent=diff.toLocaleString();
 const complete=rows.filter(r=>FIELD_META.every(f=>r.fields[f.key].comparable)), all=complete.filter(r=>FIELD_META.every(f=>r.fields[f.key].matched)).length;$('allMatch').textContent=pct(all,complete.length);
 const ep95=percentile(rows.map(r=>r.ekycMs),.95),sp95=percentile(rows.map(r=>r.shadowMs),.95);$('shadowP95').textContent=sp95?`${sp95.toLocaleString()} ms`:'—';$('latencyDelta').textContent=sp95?`eKYC 대비 ${sp95-ep95>=0?'+':''}${(sp95-ep95).toLocaleString()} ms`:'eKYC Provider p95와 비교';
 renderFields(rows);renderMatrix(rows);renderCases(rows)}
function renderFields(rows){$('fields').innerHTML=FIELD_META.map(f=>{const c=rows.filter(r=>r.fields[f.key].comparable),m=c.filter(r=>r.fields[f.key].matched).length,rate=c.length?m/c.length*100:0;return `<tr><td>${f.label}</td><td class="center">${c.length.toLocaleString()}</td><td class="center">${m.toLocaleString()}</td><td><div class="meter" title="${rate.toFixed(1)}%"><span style="width:${rate}%"></span></div><small>${c.length?rate.toFixed(1)+'%':'—'}</small></td></tr>`}).join('')}
function renderMatrix(rows){const cells=[['eKYC · Shadow 모두 성공',r=>r.ekycState==='success'&&r.shadowState==='success'],['eKYC만 성공',r=>r.ekycState==='success'&&r.shadowState!=='success'],['Shadow만 성공',r=>r.ekycState!=='success'&&r.shadowState==='success'],['eKYC · Shadow 모두 실패',r=>r.ekycState==='failure'&&r.shadowState==='failure']];$('matrix').innerHTML=cells.map(([label,matches])=>{const n=rows.filter(matches).length;return `<div><b>${n.toLocaleString()}</b><small>${label}</small></div>`}).join('')}
const ssaLabel=value=>value===true?'REAL':value===false?'FAKE':'—';
const ssaChip=value=>typeof value==='boolean'?`<span class="status ${value?'good':'bad'}">${ssaLabel(value)}</span>`:'—';
const providerState=(r,p)=>p==='quram'?r.ekycState:r.shadowState;
const ssaUnavailable=(r,p)=>typeof (p==='quram'?r.ssaEkyc:r.ssaShadow)!=='boolean'&&(r.ssaBackfill?.[p]?.status==='failed'||(!r.ssaBackfill?.[p]&&r.operation==='OCR_SSA'&&providerState(r,p)==='failure'));
function requestErrors(r,p){
 const e=r.ssaBackfill?.[p],ocr=providerState(r,p)==='failure',extra=e?.status==='failed';
 const original={code:p==='quram'?r.ekycError:r.shadowError,message:p==='quram'?r.ekycMessage:r.shadowMessage};
 const errors=[];
 if(ocr)errors.push({...original,title:!e&&r.operation==='OCR_SSA'?'OCR·SSA 요청 실패':'OCR 요청 실패'});
 if(extra)errors.push({...e,title:'SSA 추가 요청 실패'});
 return errors;
}
function requestErrorDetail(r,p,section){
 const errors=requestErrors(r,p).filter(e=>(e.title==='SSA 추가 요청 실패'?'ssa':'ocr')===section);
 const event=r.ssaBackfill?.[p];
 const message=section==='ocr'?(providerState(r,p)==='success'?(p==='quram'?r.ekycMessage:r.shadowMessage):''):(event?.status==='succeeded'?event.message:'');
 const successMessage=message&&String(message).trim()?`<div class="request-error"><small>응답 메시지</small><p>${esc(message)}</p></div>`:'';
 return successMessage+errors.map(e=>`<div class="request-error"><small>${esc(e.title)}</small><p>${esc(e.code||'오류 코드 없음')} · ${esc(e.message||'응답 메시지 없음')}</p></div>`).join('');
}
const ssaProviderChip=(r,p)=>ssaUnavailable(r,p)?'<span class="status warn">판정 불가</span>':ssaChip(p==='quram'?r.ssaEkyc:r.ssaShadow);
const ssaCell=r=>`${ssaProviderChip(r,'quram')} / ${ssaProviderChip(r,'shadow')}`;
function ssaBackfillDetail(r){
 const cards=[['quram','eKYC',r.ssaEkyc,r.ssaConfidenceEkyc],['shadow','Shadow',r.ssaShadow,r.ssaConfidenceShadow]].map(([p,label,value,confidence])=>{
  const available=typeof value==='boolean';
  return `<article class="ssa-result-card"><header><h3>${label}</h3></header><div class="ssa-verdict">${ssaProviderChip(r,p)}<div class="ssa-confidence"><small>id_confidence(신뢰도)</small><strong>${available?esc(confidence??'—'):'—'}</strong></div></div>${requestErrorDetail(r,p,'ssa')}</article>`;
 }).join('');
 return `<section class="ssa-detail"><h2>SSA 결과</h2><div class="ssa-result-grid">${cards}</div></section>`;
}
const outcomeClass=r=>r.ekycState==='success'&&r.shadowState==='success'?'good':r.ekycState==='failure'&&r.shadowState==='failure'?'warn':'bad';
function caseMatches(r){const outcome=$('outcomeFilter').value,ocr=$('ocrFieldFilter').value,ssa=$('ssaFilter').value;const outcomeMatch=outcome==='all'||(outcome==='shadow_only'&&r.shadowState==='success'&&r.ekycState!=='success')||(outcome==='ekyc_only'&&r.ekycState==='success'&&r.shadowState!=='success')||(outcome==='both_failure'&&r.ekycState==='failure'&&r.shadowState==='failure');const ocrMatch=ocr==='none'||(ocr==='any'&&r.mismatches.some(k=>FIELD_META.some(f=>f.key===k)))||Boolean(r.fields[ocr]&&r.fields[ocr].mismatched);const ssaMatch=ssa==='none'||(ssa==='unavailable'&&['quram','shadow'].some(p=>ssaUnavailable(r,p)))||(ssa==='mismatch'&&r.ssaEkyc!=null&&r.ssaShadow!=null&&r.ssaEkyc!==r.ssaShadow)||(ssa==='ekyc_real'&&r.ssaEkyc===true&&r.ssaShadow===false)||(ssa==='shadow_real'&&r.ssaEkyc===false&&r.ssaShadow===true)||(ssa==='both_fake'&&r.ssaEkyc===false&&r.ssaShadow===false);const query=$('caseIdSearch').value.trim().toLowerCase(),idMatch=!query||[r.transaction,r.attempt].some(id=>String(id??'').toLowerCase().includes(query));return outcomeMatch&&ocrMatch&&ssaMatch&&idMatch}
let casePage=1,casePageCount=1;
$('caseIdSearch').addEventListener('input',()=>{casePage=1;if(validateDateRange())renderCases(filtered())});
function renderCases(rows){const mismatchKeys=r=>r.mismatches.filter(k=>FIELD_META.some(f=>f.key===k)),source=rows.filter(caseMatches),direction=$('caseSort').value==='asc'?1:-1,sorted=[...source].sort((a,b)=>direction*(a.created.localeCompare(b.created)||String(a.id).localeCompare(String(b.id),undefined,{numeric:true}))),pageSize=Number($('casePageSize').value)||50;casePageCount=Math.max(1,Math.ceil(sorted.length/pageSize));casePage=Math.max(1,Math.min(casePage,casePageCount));const start=(casePage-1)*pageSize,cases=sorted.slice(start,start+pageSize);$('cases').innerHTML=cases.map(r=>`<tr><td>${esc(r.created.slice(5,16))}</td><td>${esc(customerLabel(r))}</td><td><span class="status ${outcomeClass(r)}">${esc(r.ekycState)} / ${esc(r.shadowState)}</span></td><td>${mismatchKeys(r).map(k=>`<span class="pill">${esc(FIELD_META.find(f=>f.key===k).label)}</span>`).join('')||'—'}</td><td>${ssaCell(r)}</td><td class="right">${r.ekycMs.toLocaleString()} / ${r.shadowMs.toLocaleString()}</td><td class="right"><button type="button" class="detail-btn" data-detail="${esc(r.id)}">상세 보기</button></td></tr>`).join('');$('caseRange').textContent=sorted.length?`전체 ${sorted.length.toLocaleString()}건 중 ${(start+1).toLocaleString()}–${(start+cases.length).toLocaleString()}건`:'전체 0건';$('casePageInfo').textContent=`${sorted.length?casePage:0} / ${sorted.length?casePageCount:0} 페이지`;['caseFirst','casePrev'].forEach(id=>$(id).disabled=!sorted.length||casePage===1);['caseNext','caseLast'].forEach(id=>$(id).disabled=!sorted.length||casePage===casePageCount);$('cases').scrollTop=0;$('empty').style.display=cases.length?'none':'block';document.querySelectorAll('[data-detail]').forEach(b=>b.addEventListener('click',()=>openDetail(b.dataset.detail)))}
function showConfigs(status){const configs=status.configs||[];$('configRows').innerHTML=configs.length?configs.map(c=>`<tr><td>${esc(c.customer_id)}${c.customer_name?' - '+esc(c.customer_name):''}</td><td><span class="status ${Number(c.enabled)===1?'good':'config-off'}">${Number(c.enabled)===1?'사용':'미사용'}</span></td><td>${esc(c.updated_at||'설정 행 없음')}</td></tr>`).join(''):'<tr><td colspan="3">동기화된 설정이 없습니다.</td></tr>'}
const compactTime=value=>value?value.slice(5,16):'';
async function refreshSystemStatus(){try{const response=await fetch('/api/status',{cache:'no-store'});if(!response.ok)throw new Error(String(response.status));const status=await response.json();$('dataStatus').textContent=`전체 결과 ${Number(status.records||0).toLocaleString()}건`;$('dataStatusTime').textContent=status.newest_created_at?`최신 ${compactTime(status.newest_created_at)}`:'결과 데이터 없음';showConfigs(status)}catch(error){const newest=DATA.map(r=>r.created).filter(Boolean).sort().at(-1);$('dataStatus').textContent=`전체 결과 ${DATA.length.toLocaleString()}건`;$('dataStatusTime').textContent=newest?`최신 ${compactTime(newest)}`:'결과 데이터 없음';showConfigs({configs:[]})}}
function openDetail(id){
 const r=DATA.find(x=>x.id===id);if(!r)return;
 const icon='<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 7.5h7l2 2h9v9.5a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7.5Z"/><path d="M3 7.5V5a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v2.5"/></svg>',hasSsa=r.ssaEkyc!=null||r.ssaShadow!=null||r.ssaConfidenceEkyc!=null||r.ssaConfidenceShadow!=null;
$('detailBody').innerHTML=`<div class="detail-image"><img src="/api/images/${encodeURIComponent(r.id)}" alt="OCR 요청 이미지"><div class="image-actions"><a class="image-btn" href="/api/images/${encodeURIComponent(r.id)}?download=1">${icon}이미지 다운로드</a></div></div><div class="detail-meta"><div><small>생성 시각</small><code>${esc(r.created)}</code></div><div><small>고객사</small><code>${esc(customerLabel(r))}</code></div><div><small>attempt_id (OCR 요청 시도별 ID)</small><code>${esc(r.attempt)}</code></div><div><small>transaction_id</small><code>${esc(r.transaction)}</code></div></div><section class="ocr-detail"><div class="ocr-heading"><h2>OCR 결과</h2>${r.mismatches.length?'<div class="diff-legend" aria-label="문자 차이 범례"><span><i class="diff-swatch ekyc" aria-hidden="true"></i>eKYC 차이</span><span><i class="diff-swatch shadow" aria-hidden="true"></i>Shadow 차이</span></div>':''}</div><div class="detail-meta"><div><small>eKYC 결과</small><code>${esc(r.ekycState)}</code>${requestErrorDetail(r,'quram','ocr')}</div><div><small>Shadow 결과</small><code>${esc(r.shadowState)}</code>${requestErrorDetail(r,'shadow','ocr')}</div></div><div class="dialog-table"><table class="detail-fields"><colgroup><col style="width:16%"><col style="width:34%"><col style="width:34%"><col style="width:16%"></colgroup><thead><tr><th>필드</th><th>eKYC</th><th>Shadow</th><th>판정</th></tr></thead><tbody>${FIELD_META.map(f=>{const c=r.fields[f.key],v=r.values[f.key],diff=c.mismatched?characterDiff(v.ekyc,v.shadow):null;return `<tr class="${c.mismatched?'different':''}"><td>${esc(f.label)}</td><td class="raw">${diff?diff.ekyc:esc(v.ekyc)}</td><td class="raw">${diff?diff.shadow:esc(v.shadow)}</td><td>${c.mismatched?'<span class="status bad">불일치</span>':c.matched?'<span class="status good">일치</span>':'<span class="status">비교 불가</span>'}</td></tr>`}).join('')}<tr><td>ID type</td><td class="raw">${esc(r.idTypeEkyc??'—')}</td><td class="raw">${esc(r.idTypeShadow??'—')}</td><td>—</td></tr></tbody></table></div></section>${ssaBackfillDetail(r)}`;
 $('detailDialog').showModal()
}
[['caseFirst',()=>1],['casePrev',()=>casePage-1],['caseNext',()=>casePage+1],['caseLast',()=>casePageCount]].forEach(([id,page])=>$(id).addEventListener('click',()=>{if(validateDateRange()){casePage=page();renderCases(filtered())}}));
['dateFrom','dateTo'].forEach(id=>$(id).addEventListener('change',e=>{if(validateDateRange()){casePage=1;render();}else e.target.reportValidity()}));['customer','outcomeFilter','ocrFieldFilter','ssaFilter','caseSort','casePageSize'].forEach(id=>$(id).addEventListener('change',()=>{casePage=1;render()}));$('themeToggle').addEventListener('click',toggleTheme);$('closeDialog').addEventListener('click',()=>$('detailDialog').close());$('detailDialog').addEventListener('click',e=>{if(e.target===$('detailDialog'))$('detailDialog').close()});$('fieldStatsBtn').addEventListener('click',()=>$('fieldStatsDialog').showModal());$('fieldStatsClose').addEventListener('click',()=>$('fieldStatsDialog').close());$('fieldStatsDialog').addEventListener('click',e=>{if(e.target===$('fieldStatsDialog'))$('fieldStatsDialog').close()});$('configBtn').addEventListener('click',()=>$('configDialog').showModal());$('configClose').addEventListener('click',()=>$('configDialog').close());$('configDialog').addEventListener('click',e=>{if(e.target===$('configDialog'))$('configDialog').close()});updateThemeButton();render();refreshSystemStatus();setInterval(refreshSystemStatus,30000);
</script></body></html>'''


if __name__ == "__main__":
    main()
