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
from urllib.parse import urlsplit, urlunsplit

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
from shadow_app.contracts import DOCUMENTS, REQUEST_DOCUMENT_LABELS, request_document, request_options, operation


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
    ("id_type", "ID type", "idType", "id_type"),
    ("jumin_no1", "주민번호 앞자리", "juminNo1", "jumin_no1"),
    ("jumin_no2", "주민번호 뒷자리", "juminNo2", "jumin_no2"),
    ("issue_date", "발급일", "issueDate", "issue_date"),
    ("driver_no", "면허번호", "driverNo", "driver_no"),
    ("expiry_date1", "적성검사 시작일", "expiryDate1", "expiry_date1"),
    ("expiry_date2", "적성검사 종료일", "expiryDate2", "expiry_date2"),
    ("serial_no", "일련번호", "serialNo", "serial_no"),
    ("driver_type", "면허 종류", "driverType", "driver_type"),
    ("country", "국가", "country", "country"),
    ("country_code", "국가 코드", "countryCode", "country_code"),
    ("visa", "체류 자격", "visa", "visa"),
    ("issue_no", "외국인등록번호", "issueNo", "issue_no"),
    ("issue_no1", "등록번호 앞자리", "issueNo1", "issue_no1"),
    ("issue_no2", "등록번호 뒷자리", "issueNo2", "issue_no2"),
    ("permission_date", "체류 허가일", "permissionDate", "permission_date"),
)
PASSPORT_FIELDS = tuple(f[0] for f in FIELDS[:9])
FIELD_PROFILES = {
    "idcard": ("user_name", "jumin_no1", "jumin_no2", "issue_date", "id_type"),
    "driver_license": ("user_name", "jumin_no1", "jumin_no2", "issue_date", "driver_no",
                       "expiry_date1", "expiry_date2", "serial_no", "driver_type", "id_type"),
    "passport": PASSPORT_FIELDS,
    "passport_overseas": PASSPORT_FIELDS,
    "alien": ("user_name", "country", "country_code", "visa", "issue_no1", "issue_no2", "issue_date", "id_type"),
    "alien_back": ("serial_no", "permission_date", "expiry_date"),
}
FIELD_PROFILES["idcard_driver"] = FIELD_PROFILES["driver_license"]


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
    if isinstance(value, list):
        return json.dumps([normalized(item) if item is not None else None for item in value], ensure_ascii=False)
    return " ".join(str(value).strip().upper().split())


def has_ocr_value(value: object) -> bool:
    """Treat null, missing, empty, and whitespace-only OCR fields as absent."""
    if isinstance(value, list):
        return bool(value) and all(has_ocr_value(item) for item in value)
    return value is not None and normalized(value) != ""


def parse_json(value: str) -> dict:
    try:
        result = json.loads(value)
        return result if isinstance(result, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def as_text(value: object) -> str:
    return "" if value is None else str(value)


def as_int(value: object) -> int | None:
    try:
        result = int(value)
        return result if result >= 0 else None
    except (TypeError, ValueError):
        return None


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
    http = as_int(result.get("shadow_http_status", result.get("status")))
    if http is not None and 400 <= http <= 599:
        return "failure"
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


def provider_calls(value) -> list[dict]:
    """Expose only call metadata recorded by KYC, never infer historical calls."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    if not isinstance(value, list):
        return []
    calls = []
    for entry in value:
        if not isinstance(entry, dict) or entry.get("phase") not in ("ORIGINAL", "BASELINE_SSA", "SHADOW"):
            continue
        endpoint = None
        try:
            uri = urlsplit(entry.get("endpoint") or "")
            if uri.scheme in ("http", "https") and uri.hostname:
                host = f"[{uri.hostname}]" if ":" in uri.hostname else uri.hostname
                endpoint = urlunsplit((uri.scheme, host + (f":{uri.port}" if uri.port else ""), uri.path, "", ""))
        except (TypeError, ValueError, AttributeError):
            pass
        http = as_int(entry.get("httpStatus", entry.get("http_status")))
        calls.append({
            "phase": entry["phase"], "provider": str(entry.get("provider") or "UNKNOWN")[:100],
            "endpoint": endpoint,
            "invoked": entry.get("invoked") if isinstance(entry.get("invoked"), bool) else None,
            "success": entry.get("success") if isinstance(entry.get("success"), bool) else None,
            "httpStatus": http if http is not None and 100 <= http <= 599 else None,
            "failureType": str(entry.get("failureType", entry.get("failure_type")) or "")[:200],
            "elapsedMs": as_int(entry.get("elapsedMs", entry.get("elapsed_ms"))),
            "skipReason": str(entry.get("skipReason", entry.get("skip_reason")) or "")[:200],
        })
    return calls


def records_from_rows(rows) -> list[dict]:
    records: list[dict] = []
    for source in rows:
        row = {column: as_text(source[column]) for column in COLUMNS}
        row["customer_name"] = as_text(source.get("customer_name", ""))
        ekyc = parse_json(row["ekyc_result"])
        shadow = parse_json(row["shadow_result"])
        ekyc_data = response_data(ekyc)
        shadow_data = response_data(shadow)
        selected_operation = operation(row["requested_operations"])
        options = request_options(source.get("request_options"))
        calls = provider_calls(source.get("provider_calls"))
        reference = next((c for c in calls if c["phase"] == "BASELINE_SSA" and c["invoked"] is True), None)
        if reference is None:
            reference = next((c for c in calls if c["phase"] == "ORIGINAL" and c["invoked"] is True), None)
        shadow_call = next((c for c in calls if c["phase"] == "SHADOW" and c["invoked"] is True), None)
        doc, doc_source = request_document(source)
        field_keys = list(FIELD_PROFILES.get(doc, PASSPORT_FIELDS))
        if doc == "driver_license" and options is not None:
            for key, option in (("driver_type", "driver_type"), ("serial_no", "serial_mode")):
                camel = next(f[2] for f in FIELDS if f[0] == key)
                if options.get(option) is False and not any(
                    has_ocr_value(first_value(data, key, camel)) for data in (ekyc_data, shadow_data)
                ):
                    field_keys.remove(key)
        if doc == "idcard_driver":
            field_keys = list(FIELD_PROFILES["idcard"])
        for key, _label, camel, snake in FIELDS:
            if (doc == "unknown" or (doc == "idcard_driver" and key in FIELD_PROFILES["idcard_driver"])
                    or (doc == "passport" and key in ("jumin_no1", "jumin_no2", "issue_date"))
                    or (doc == "alien" and key == "issue_no")):
                if key not in field_keys and any(has_ocr_value(first_value(data, snake, camel)) for data in (ekyc_data, shadow_data)):
                    field_keys.append(key)
        ocr_selected = selected_operation in ("OCR", "OCR_SSA")
        ssa_selected = selected_operation in ("SSA", "OCR_SSA")

        comparisons = {}
        field_values = {}
        mismatch_fields = []
        extracted_fields = []
        for key, _label, ekyc_key, shadow_key in FIELDS:
            if key not in field_keys:
                continue
            # Key casing has varied by endpoint/version, but provider identity
            # always follows the explicit database column.
            left = first_value(ekyc_data, ekyc_key, shadow_key)
            right = first_value(shadow_data, shadow_key, ekyc_key)
            if key == "user_name":
                left = first_ocr_value(ekyc_data, ekyc_key, shadow_key, "userNameEng", "user_name_eng")
                right = first_ocr_value(shadow_data, shadow_key, ekyc_key, "user_name_eng", "userNameEng")
            elif key == "id_type":
                left = first_ocr_value(ekyc_data, ekyc_key, shadow_key)
                right = first_ocr_value(shadow_data, shadow_key, ekyc_key)
            extracted_fields.append((key, left, right))

        ekyc_has_ocr_data = any(has_ocr_value(left) for _key, left, _right in extracted_fields)
        shadow_has_ocr_data = any(has_ocr_value(right) for _key, _left, right in extracted_fields)
        providers_have_ocr_data = ekyc_has_ocr_data and shadow_has_ocr_data

        for key, left, right in extracted_fields:
            left_present = has_ocr_value(left)
            right_present = has_ocr_value(right)
            comparable = ocr_selected and left_present and right_present
            matched = comparable and normalized(left) == normalized(right)
            mismatched = ocr_selected and providers_have_ocr_data and (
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
        try:
            failure_details = json.loads(row["error_details"])
        except (TypeError, ValueError):
            failure_details = []
        failures = [{"stage": str(e.get("stage", ""))[:100], "type": str(e.get("type", ""))[:100]}
                    for e in failure_details if isinstance(e, dict)] if isinstance(failure_details, list) else []
        stages = {e["stage"] for e in failures}
        ekyc_state = "failure" if stages & {"EKYC_PROVIDER", "EKYC_RESULT_SERIALIZATION"} else state(ekyc)
        shadow_state = "failure" if "SHADOW_PROVIDER" in stages else state(shadow)
        if ekyc_state != "success" or shadow_state != "success":
            mismatch_fields = []
            for comparison in comparisons.values():
                comparison.update(comparable=False, matched=False, mismatched=False)

        s3_key = row["s3_image_url"]
        records.append({
            "id": row["id"],
            "resultSource": "image_backfill" if row["id"].startswith("image-backfill:") else "collected",
            "attempt": row["attempt_id"],
            "transaction": row["transaction_id"],
            "s3Path": s3_key,
            "backupPath": backup_member_for_s3_key(s3_key) or "백업 경로 확인 불가",
            "imageAvailable": bool(s3_key),
            "customer": row["customer_id"] or "미상",
            "customerName": row["customer_name"].strip(),
            "operation": selected_operation,
            "operationRaw": row["requested_operations"] or None,
            "ocrSelected": ocr_selected, "ssaSelected": ssa_selected,
            "document": doc, "documentLabel": REQUEST_DOCUMENT_LABELS.get(doc, "—"),
            "requestPath": as_text(source.get("request_path")).strip().split("?", 1)[0],
            "requestOptions": options, "providerCalls": calls,
            "referencePhase": reference["phase"] if reference else None,
            "ekycProvider": reference["provider"] if reference else None,
            "shadowProvider": shadow_call["provider"] if shadow_call else None,
            "documentSource": doc_source, "fieldKeys": field_keys,
            "failureDetails": failures,
            "created": created,
            "day": day,
            "ekycState": ekyc_state,
            "shadowState": shadow_state,
            "ekycError": response_code(ekyc) or (ekyc.get("content") if isinstance(ekyc.get("content"), dict) else {}).get("code") or ekyc.get("code"),
            "shadowError": response_code(shadow) or (shadow.get("content") if isinstance(shadow.get("content"), dict) else {}).get("code") or shadow.get("code") or shadow.get("shadow_http_status"),
            "ekycMessage": response_message(ekyc) or ekyc.get("detail"),
            "shadowMessage": response_message(shadow) or shadow.get("detail") or shadow.get("title") or shadow.get("shadow_raw_body"),
            "shadowHttp": as_int(shadow.get("shadow_http_status", shadow.get("status"))),
            "shadowRawBody": shadow.get("shadow_raw_body") if isinstance(shadow.get("shadow_raw_body"), str) else None,
            "ekycMs": as_int(row["ekyc_provider_elapsed_ms"]),
            "shadowMs": as_int(row["shadow_provider_elapsed_ms"]),
            "errorCount": error_count,
            "fields": comparisons,
            "values": field_values,
            "mismatches": mismatch_fields,
            "ssaEkyc": first_value(ekyc_data, *SSA_REAL_KEYS),
            "ssaShadow": first_value(shadow_data, *SSA_REAL_KEYS),
            "shadowAutoConfirm": shadow_data.get("auto_confirm")
            if isinstance(shadow_data.get("auto_confirm"), bool) else None,
            "ssaConfidenceEkyc": first_value(ekyc_data, *SSA_CONFIDENCE_KEYS),
            "ssaConfidenceShadow": first_value(shadow_data, *SSA_CONFIDENCE_KEYS),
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
    return (TEMPLATE.replace("__DATA__", payload).replace("__FIELDS__", field_meta)
            .replace("__DOCUMENTS__", json.dumps(REQUEST_DOCUMENT_LABELS, ensure_ascii=False))
            .replace("__CONFIG_DOCUMENTS__", json.dumps(DOCUMENTS, ensure_ascii=False))
            .replace("__FIELD_PROFILES__", json.dumps(FIELD_PROFILES, ensure_ascii=False)))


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
  <meta name="description" content="신분증별 eKYC와 Shadow OCR·SSA 비교 대시보드">
  <title>Shadow Test Report</title>
  <script>try{document.documentElement.dataset.theme=localStorage.getItem('shadow-theme')||'light'}catch(e){document.documentElement.dataset.theme='light'}</script>
  <style>
    :root{--bg:#07111f;--panel:#0d1b2d;--panel2:#102238;--line:#20354c;--text:#eff7ff;--muted:#91a5ba;--cyan:#46d4d9;--blue:#65a7ff;--amber:#ffbd59;--red:#ff727b;--green:#62d394;--r:14px;color-scheme:dark}
    *{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at 85% 0,#123255 0,transparent 28rem),var(--bg);color:var(--text);font-family:Inter,Pretendard,"Noto Sans KR",system-ui,sans-serif;font-size:16px;line-height:1.5}
    .wrap{max-width:1440px;margin:auto;padding:28px 32px 56px}.top{display:flex;justify-content:space-between;gap:24px;align-items:center;margin-bottom:20px}.header-actions{display:flex;align-items:stretch;justify-content:flex-end;gap:8px}.eyebrow{color:var(--cyan);font-size:.75rem;font-weight:800;letter-spacing:.16em;text-transform:uppercase}.title{margin:.35rem 0 0;font-size:clamp(1.8rem,4vw,3.1rem);letter-spacing:-.045em;line-height:1.08}.meta{text-align:right;color:var(--muted);font-size:.78rem;padding-top:6px}.meta strong{display:block;color:var(--text);font-size:.9rem}
    .data-summary{display:flex;align-items:center;gap:7px;padding:7px 10px;border:1px solid var(--line);border-radius:9px;background:rgba(13,27,45,.84);white-space:nowrap}.data-summary strong{font-size:.72rem}.data-summary small{color:var(--muted);font-size:.66rem}.data-summary small::before{content:"·";margin-right:7px;color:#526a82}
    .config-button,.theme-button{display:inline-flex;align-items:center;gap:7px;border:1px solid #315170;background:#122a43;color:#d8e6f3;border-radius:9px;padding:9px 12px;font-size:.74rem;font-weight:700;cursor:pointer;box-shadow:inset 0 1px 0 rgba(255,255,255,.04);transition:border-color .15s,background .15s,transform .15s}.config-button:hover,.theme-button:hover{border-color:#4f789f;background:#173451}.config-button:active,.theme-button:active{transform:translateY(1px);background:#0f2439}.config-button .button-icon,.config-button .button-arrow,.theme-button .button-icon{color:#86a4bf}.config-button .button-icon,.theme-button .button-icon{font-size:.86rem}.config-button .button-arrow{margin-left:2px;font-size:1rem;line-height:1}.config-off{color:var(--muted)}
    .filters{display:grid;grid-template-columns:minmax(320px,1.5fr) minmax(200px,.7fr) minmax(220px,.8fr);gap:14px;align-items:end;background:rgba(13,27,45,.84);border:1px solid var(--line);border-radius:var(--r);padding:16px;margin-bottom:16px;backdrop-filter:blur(12px)}label{display:grid;gap:6px;color:var(--muted);font-size:.76rem;font-weight:700}select,input[type="date"]{width:100%;background:#071522;color:var(--text);border:1px solid #29425c;border-radius:9px;padding:10px 12px;font:inherit}.date-range{display:grid;grid-template-columns:1fr auto 1fr;gap:8px;align-items:center}.date-range span{color:var(--muted);padding-top:20px}.field-error{margin:6px 0 0;color:var(--red);font-size:.72rem;font-weight:700}.field-error[hidden]{display:none}input[type="date"]:invalid{border-color:var(--red);outline-color:var(--red)}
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
    .shadow-auto-confirm{margin-top:12px;padding-top:12px;border-top:1px solid var(--line)}
    .detail-meta .request-error,.request-error{margin-top:12px;padding:12px 0 0;border:0;border-top:1px solid var(--line);border-radius:0;background:transparent;font-size:.8rem;overflow-wrap:anywhere}.request-error small{color:var(--muted)}.request-error p{margin:6px 0 0}
    .case-search{display:flex;align-items:center;gap:8px;width:400px;flex-basis:400px}.case-search>label{flex:none;font-weight:600;white-space:nowrap}.case-search-field{flex:1;min-width:0}.case-search input{background:#091827;border-color:#66829e;cursor:text;box-shadow:inset 0 1px 2px rgba(0,0,0,.12)}.case-search input:hover{border-color:var(--cyan)}.case-search input:focus{border-color:var(--cyan);outline:2px solid var(--cyan);outline-offset:1px}html[data-theme="light"] .case-search input{background:#fff;border-color:#91a8bd}html[data-theme="light"] .case-search input:hover,html[data-theme="light"] .case-search input:focus{border-color:var(--cyan)}@media(max-width:620px){.case-search{flex-basis:100%;width:100%}}
    .ssa-confidence{display:flex;align-items:baseline;flex-wrap:wrap;column-gap:6px;row-gap:3px;min-width:0}.ssa-confidence small{white-space:nowrap}.ssa-confidence strong{font-size:.85rem;font-weight:700;color:var(--text);font-variant-numeric:tabular-nums;overflow-wrap:anywhere}.ssa-verdict{align-items:center}
    .ssa-verdict .status.good{background:rgba(98,211,148,.11)}.ssa-verdict .status.bad{background:rgba(255,114,123,.11)}
  .cases table{min-width:1180px}#configDialog{width:min(1400px,96vw)}.config-table{min-width:1000px}.config-table td,.config-table th{white-space:nowrap}.config-paused{opacity:.65}.preview-banner{margin-bottom:16px;padding:10px 14px;background:var(--panel2);border:1px solid var(--line);border-radius:10px;color:var(--muted);font-size:.8rem}.operation-tag{display:block;font-size:.7rem;color:var(--muted);margin-top:3px}.detail-section-note{padding:14px;border:1px dashed var(--line);border-radius:10px;color:var(--muted);margin:16px 0}.array-value{display:block;white-space:pre-line}.array-value .diff-token{display:inline-block}@media(max-width:1000px){.filters{grid-template-columns:1fr 1fr}.date-filter{grid-column:1/-1}}@media(max-width:620px){.filters{grid-template-columns:1fr}.date-filter{grid-column:auto}}

    .result-heading,.detail-meta small.result-heading{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.provider-name{font-weight:650;white-space:nowrap}.provider-useb,.provider-ocr-trust{color:#b5d1ff}.provider-unknown{color:var(--muted)}html[data-theme="light"] .provider-useb,html[data-theme="light"] .provider-ocr-trust{color:#1d4ed8}
  </style>
</head>
<body><main class="wrap">
  <header class="top"><div><h1 class="title">Shadow Test Report</h1></div><div class="header-actions"><div class="data-summary" aria-label="전체 결과 데이터 현황"><strong id="dataStatus">확인 중</strong><small id="dataStatusTime">최신 시각 확인 중</small></div><button type="button" class="config-button" id="configBtn"><span class="button-icon" aria-hidden="true">⚙</span><span>Shadow Test ON/OFF 설정</span><span class="button-arrow" aria-hidden="true">›</span></button><button type="button" class="theme-button" id="themeToggle" aria-label="화면 모드 전환"><span class="button-icon" id="themeIcon" aria-hidden="true">☀</span><span id="themeLabel">라이트 모드</span></button></div></header>
  <section class="filters" aria-label="대시보드 필터">
    <div class="date-filter"><div class="date-range"><label>시작 날짜<input type="date" id="dateFrom" aria-describedby="dateError"></label><span>–</span><label>종료 날짜<input type="date" id="dateTo" aria-describedby="dateError"></label></div><p class="field-error" id="dateError" role="alert" hidden></p></div><label>고객사<select id="customer"></select></label><label>신분증 종류<select id="documentFilter"><option value="">모든 신분증</option></select></label>
  </section>
  <section class="kpis">
    <article class="card"><div class="label">eKYC · Shadow 모두 성공</div><div class="value cyan" id="bothSuccess">—</div><div class="sub">선택한 조건의 요청 처리 결과 기준</div></article>
    <article class="card"><div class="label">전체 필드 일치</div><div class="value" id="allMatch">—</div><div class="sub" id="allMatchBase">OCR 비교 가능 건 기준</div></article>
    <article class="card"><div class="label">요청 처리 결과 불일치</div><div class="value amber" id="outcomeDiff">—</div><div class="sub">eKYC와 Shadow의 요청 성공 여부가 다른 요청</div></article>
    <article class="card"><div class="label">Shadow 응답시간 (p95)</div><div class="value" id="shadowP95">—</div><div class="sub" id="latencyDelta">eKYC 비교 결과 p95와 비교</div></article>
  </section>
  <section class="grid">
    <article class="panel full"><div class="panel-head"><div><h2>요청 결과 조합</h2><div class="hint">eKYC와 Shadow의 요청 처리 결과 기준</div></div><button type="button" class="section-action" id="fieldStatsBtn">OCR 필드 일치율 보기</button></div><div class="matrix" id="matrix"></div></article>
  </section>
  <section class="panel case-panel"><div class="panel-head"><div class="case-heading"><h2>요청별 결과 비교</h2><label class="case-sort">정렬<select id="caseSort" aria-label="생성 시각 정렬"><option value="desc" selected>최신순</option><option value="asc">오래된순</option></select></label></div></div><div class="case-tools"><div class="panel-controls" aria-label="목록 표시 설정"><label><span>요청 결과</span><select id="outcomeFilter"><option value="all" selected>전체 결과</option><option value="shadow_only">Shadow만 성공</option><option value="ekyc_only">eKYC만 성공</option><option value="both_failure">eKYC · Shadow 모두 실패</option></select></label><label><span>OCR 불일치</span><select id="ocrFieldFilter"><option value="none" selected>전체</option><option value="any">하나 이상 불일치</option><option value="mrz1">MRZ 1</option><option value="mrz2">MRZ 2</option><option value="gender">성별</option><option value="user_name">이름</option><option value="birth_date">생년월일</option><option value="expiry_date">만료일</option><option value="passport_no">여권번호</option><option value="nationality">국적</option><option value="id_type">ID type</option></select></label><label><span>SSA</span><select id="ssaFilter"><option value="none" selected>전체</option><option value="mismatch">판정 불일치 전체</option><option value="ekyc_real">eKYC만 REAL</option><option value="shadow_real">Shadow만 REAL</option><option value="both_fake">둘 다 FAKE</option></select></label></div><div class="case-search" aria-label="요청 ID 검색"><label for="caseIdSearch">요청 ID 검색</label><div class="case-search-field"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4 4"/></svg><input type="search" id="caseIdSearch" aria-label="요청 ID 검색" placeholder="transaction_id / attempt_id 입력" autocomplete="off" spellcheck="false"></div></div></div><div class="cases wide"><table><thead><tr><th>생성 시각</th><th>고객사</th><th>신분증</th><th>요청 성공 여부<br><small>eKYC / Shadow</small></th><th>OCR 불일치 필드</th><th>SSA 판정 결과<br><small>eKYC / Shadow</small></th><th class="right">응답시간 (ms)<br><small>eKYC / Shadow</small></th><th></th></tr></thead><tbody id="cases"></tbody></table><div class="empty" id="empty">선택한 조건에 표시할 요청이 없습니다.</div></div><nav class="case-pagination" aria-label="Shadow 요청 목록 페이지"><div class="case-page-summary"><span id="caseRange" role="status" aria-live="polite"></span><label>페이지당 <select id="casePageSize" aria-label="페이지당 요청 수"><option value="50" selected>50건</option><option value="100">100건</option><option value="200">200건</option></select></label></div><div class="case-page-buttons"><button type="button" class="page-nav" id="caseFirst" aria-label="첫 페이지" title="첫 페이지"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 5v14M17 6l-6 6 6 6"/></svg></button><button type="button" class="page-nav" id="casePrev" aria-label="이전 페이지" title="이전 페이지"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m15 6-6 6 6 6"/></svg></button><span id="casePageInfo"></span><button type="button" class="page-nav" id="caseNext" aria-label="다음 페이지" title="다음 페이지"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m9 6 6 6-6 6"/></svg></button><button type="button" class="page-nav" id="caseLast" aria-label="마지막 페이지" title="마지막 페이지"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M18 5v14M7 6l6 6-6 6"/></svg></button></div></nav></section>
</main>
<dialog id="detailDialog"><div class="dialog-head"><h2 id="detailTitle">요청 상세</h2><button class="close-btn" id="closeDialog" type="button">닫기</button></div><div class="dialog-body" id="detailBody"></div></dialog>
<dialog id="fieldStatsDialog"><div class="dialog-head"><div><h2>OCR 필드 완전 일치율</h2><div class="hint">양쪽 값이 모두 있는 행만 대상 · 대소문자와 공백 정규화 후 한 글자라도 다르면 불일치</div></div><button class="close-btn" id="fieldStatsClose" type="button">닫기</button></div><div class="dialog-body"><div class="table-scroll"><table><thead><tr><th>필드</th><th class="center">양쪽 값 존재 건수</th><th class="center">완전 일치 건수</th><th>완전 일치율</th></tr></thead><tbody id="fields"></tbody></table></div></div></dialog>
<dialog id="configDialog"><div class="dialog-head"><h2>고객사별 Shadow Test 설정</h2><button class="close-btn" id="configClose" type="button">닫기</button></div><div class="dialog-body"><p class="hint">운영 DB에서 동기화한 현재 설정입니다. 현재 설정은 과거 요청의 집계에 적용하지 않습니다.</p><div class="dialog-table"><table class="config-table"><thead><tr><th>고객사</th><th>주민등록증</th><th>운전면허증</th><th>국내여권</th><th>해외여권</th><th>외국인 앞면</th><th>외국인 뒷면</th><th>변경 시각</th></tr></thead><tbody id="configRows"></tbody></table></div></div></dialog>
<script>
const DATA=__DATA__; const FIELD_META=__FIELDS__; const DOCUMENT_META=__DOCUMENTS__; const CONFIG_DOCUMENT_META=__CONFIG_DOCUMENTS__; const FIELD_PROFILES=__FIELD_PROFILES__;
const $=id=>document.getElementById(id); const pct=(n,d)=>d?`${(n/d*100).toFixed(1)}%`:'—';
const esc=v=>String(v??'—').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function characterDiff(leftValue,rightValue){
 const leftText=String(leftValue??''),rightText=String(rightValue??'');
 const left=Array.from(leftText),right=Array.from(rightText);
 const changed=(value,side)=>`<mark class="diff-token diff-${side}">${esc(value)}</mark>`;
 if(!left.length||!right.length)return {ekyc:left.length?changed(left.join(''),'ekyc'):'<span class="diff-empty">값 없음</span>',shadow:right.length?changed(right.join(''),'shadow'):'<span class="diff-empty">값 없음</span>'};
 // Keep an exact contained value together before aligning repeated characters.
 // For 280627 / 20280627, the added prefix is 20, not the middle 02.
 const surroundingDiff=(text,start,length,side)=>{
  const before=text.slice(0,start),same=text.slice(start,start+length),after=text.slice(start+length);
  return (before?changed(before,side):'')+esc(same)+(after?changed(after,side):'');
 };
 const inRight=rightText.indexOf(leftText);
 if(inRight!==-1)return {ekyc:esc(leftText),shadow:surroundingDiff(rightText,inRight,leftText.length,'shadow')};
 const inLeft=leftText.indexOf(rightText);
 if(inLeft!==-1)return {ekyc:surroundingDiff(leftText,inLeft,rightText.length,'ekyc'),shadow:esc(rightText)};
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
const percentile=(a,p)=>{if(!a.length)return null;const b=[...a].sort((x,y)=>x-y);return b[Math.floor((b.length-1)*p)]};
const customerLabel=r=>r.customerName?`${r.customer} - ${r.customerName}`:r.customer;
function updateThemeButton(){const light=document.documentElement.dataset.theme==='light';$('themeIcon').textContent=light?'☾':'☀';$('themeLabel').textContent=light?'다크 모드':'라이트 모드'}
function toggleTheme(){const next=document.documentElement.dataset.theme==='light'?'dark':'light';document.documentElement.dataset.theme=next;try{localStorage.setItem('shadow-theme',next)}catch(e){}updateThemeButton()}
const visibleData=DATA.filter(r=>r.imageAvailable!==false),days=[...new Set(visibleData.map(r=>r.day).filter(d=>d&&d!=='unknown'))].sort();if(days.length){$('dateFrom').min=days[0];$('dateFrom').max=days.at(-1);$('dateTo').min=days[0];$('dateTo').max=days.at(-1);$('dateFrom').value=days[0];$('dateTo').value=days.at(-1)}const customers=[...new Map(visibleData.map(r=>[r.customer,customerLabel(r)])).entries()].sort((a,b)=>a[0].localeCompare(b[0],undefined,{numeric:true}));$('customer').innerHTML='<option value="">전체 고객사</option>'+customers.map(([id,label])=>`<option value="${esc(id)}">${esc(label)}</option>`).join('');
const operationLabel=op=>({OCR:'OCR',SSA:'SSA만',OCR_SSA:'OCR + SSA',UNKNOWN:'작업 미상'}[op]||'작업 미상');
const hasOcr=r=>['OCR','OCR_SSA'].includes(r.operation),hasSsa=r=>['SSA','OCR_SSA'].includes(r.operation);
const rowFields=r=>FIELD_META.filter(f=>r.fieldKeys.includes(f.key));
const timeLabel=v=>typeof v==='number'?`${v.toLocaleString()} ms`:'—';
$('documentFilter').innerHTML='<option value="">모든 신분증</option>'+Object.entries(DOCUMENT_META).filter(([,label])=>label).map(([key,label])=>`<option value="${key}">${label}</option>`).join('');
function refreshOcrFields(){
 const doc=$('documentFilter').value,previous=$('ocrFieldFilter').value;
 const keys=new Set([...(FIELD_PROFILES[doc]||[]),...visibleData.filter(r=>r.document===doc).flatMap(r=>r.fieldKeys)]);
 const fields=FIELD_META.filter(f=>!doc||keys.has(f.key));
 $('ocrFieldFilter').innerHTML='<option value="none">전체</option><option value="any">하나 이상 불일치</option>'+fields.map(f=>`<option value="${f.key}">${esc(f.label)} (${esc(f.key)})</option>`).join('');
 $('ocrFieldFilter').value=['none','any',...fields.map(f=>f.key)].includes(previous)?previous:'none';
}
refreshOcrFields();
function validateDateRange(){const from=$('dateFrom'),to=$('dateTo'),first=days[0]||'',last=days.at(-1)||'';from.min=first;from.max=to.value||last;to.min=from.value||first;to.max=last;let message='';if(days.length&&(!from.value||!to.value))message='시작 날짜와 종료 날짜를 모두 선택해 주세요.';else if(from.value&&to.value&&from.value>to.value)message='시작 날짜는 종료 날짜보다 늦을 수 없습니다.';from.setCustomValidity(message);to.setCustomValidity(message);$('dateError').textContent=message;$('dateError').hidden=!message;return !message}
function filtered(){const from=$('dateFrom').value,to=$('dateTo').value;return visibleData.filter(r=>(!from||r.day>=from)&&(!to||r.day<=to)&&(!$('customer').value||r.customer===$('customer').value)&&(!$('documentFilter').value||r.document===$('documentFilter').value))}
function render(){if(!validateDateRange())return;const cases=filtered(),rows=cases,n=rows.length,both=rows.filter(r=>r.ekycState==='success'&&r.shadowState==='success').length,diff=rows.filter(r=>['success','failure'].includes(r.ekycState)&&['success','failure'].includes(r.shadowState)&&r.ekycState!==r.shadowState).length;
 $('bothSuccess').textContent=pct(both,n);$('outcomeDiff').textContent=diff.toLocaleString();
 const complete=rows.filter(r=>hasOcr(r)&&rowFields(r).length&&rowFields(r).every(f=>r.fields[f.key]?.comparable)),all=complete.filter(r=>rowFields(r).every(f=>r.fields[f.key].matched)).length;
 $('allMatch').textContent=pct(all,complete.length);$('allMatchBase').textContent=`비교 가능 ${complete.length.toLocaleString()}건 / OCR 선택 ${rows.filter(hasOcr).length.toLocaleString()}건`;
 const measured=(p)=>rows.map(r=>r[p]).filter(v=>typeof v==='number'),ep95=percentile(measured('ekycMs'),.95),sp95=percentile(measured('shadowMs'),.95);
 $('shadowP95').textContent=timeLabel(sp95);$('latencyDelta').textContent=sp95!==null&&ep95!==null?`eKYC 비교 결과 대비 ${sp95-ep95>=0?'+':''}${(sp95-ep95).toLocaleString()} ms · 측정 ${measured('shadowMs').length}건`:'측정 데이터 없음';
 renderFields(rows);renderMatrix(rows);renderCases(cases)}
function renderFields(rows){$('fields').innerHTML=FIELD_META.filter(f=>rows.some(r=>hasOcr(r)&&r.fieldKeys.includes(f.key))).map(f=>{const c=rows.filter(r=>hasOcr(r)&&r.fields[f.key]?.comparable),m=c.filter(r=>r.fields[f.key].matched).length,rate=c.length?m/c.length*100:0;return `<tr><td>${f.label}</td><td class="center">${c.length.toLocaleString()}</td><td class="center">${m.toLocaleString()}</td><td><div class="meter" title="${rate.toFixed(1)}%"><span style="width:${rate}%"></span></div><small>${c.length?rate.toFixed(1)+'%':'—'}</small></td></tr>`}).join('')||'<tr><td colspan="4">OCR 비교 대상이 없습니다.</td></tr>'}
function renderMatrix(rows){const cells=[['eKYC · Shadow 모두 성공',r=>r.ekycState==='success'&&r.shadowState==='success'],['eKYC만 성공',r=>r.ekycState==='success'&&r.shadowState==='failure'],['Shadow만 성공',r=>r.ekycState==='failure'&&r.shadowState==='success'],['eKYC · Shadow 모두 실패',r=>r.ekycState==='failure'&&r.shadowState==='failure']];$('matrix').innerHTML=cells.map(([label,matches])=>{const n=rows.filter(matches).length;return `<div><b>${n.toLocaleString()}</b><small>${label}</small></div>`}).join('')}
const ssaLabel=value=>value===true?'REAL':value===false?'FAKE':'—';
const ssaChip=value=>typeof value==='boolean'?`<span class="status ${value?'good':'bad'}">${ssaLabel(value)}</span>`:'—';
const providerState=(r,p)=>p==='quram'?r.ekycState:r.shadowState;
const ssaValue=(r,p)=>p==='quram'?r.ssaEkyc:r.ssaShadow;
const hasSsaResult=r=>hasSsa(r)||['quram','shadow'].some(p=>typeof ssaValue(r,p)==='boolean');
const ssaUnavailable=(r,p)=>hasSsaResult(r)&&typeof ssaValue(r,p)!=='boolean';
const ssaComparable=r=>['quram','shadow'].every(p=>typeof ssaValue(r,p)==='boolean');
const ssaVerdict=(r,p)=>typeof ssaValue(r,p)==='boolean'?ssaValue(r,p):null;
function requestErrors(r,p){
 if(providerState(r,p)!=='failure')return [];
 const stages=p==='quram'?['EKYC_PROVIDER','EKYC_RESULT_SERIALIZATION']:['SHADOW_PROVIDER'];
 const details=(r.failureDetails||[]).filter(e=>stages.includes(e.stage));
 return [{code:p==='quram'?r.ekycError:r.shadowError,message:p==='quram'?r.ekycMessage:r.shadowMessage,http:p==='shadow'?r.shadowHttp:null,raw:p==='shadow'?r.shadowRawBody:null,details,section:r.operation==='SSA'?'ssa':'ocr',title:p==='quram'&&r.referencePhase==='BASELINE_SSA'?'비교용 SSA 요청 실패':r.operation==='SSA'?'SSA 요청 실패':'OCR 요청 실패'}];
}
function requestErrorDetail(r,p,section){
 const errors=requestErrors(r,p).filter(e=>e.section===section);
 const message=section==='ocr'&&providerState(r,p)==='success'?(p==='quram'?r.ekycMessage:r.shadowMessage):'';
 const successMessage=message&&String(message).trim()?`<div class="request-error"><small>응답 메시지</small><p>${esc(message)}</p></div>`:'';
 return successMessage+errors.map(e=>{
  const hasRaw=typeof e.raw==='string'&&e.raw.trim();
  const response=hasRaw?esc(e.raw):[e.code,e.message].filter(v=>v!=null&&String(v).trim()).map(esc).join(' · ');
  const details=e.details.filter(d=>d.type).map(d=>`오류 코드 없음 · ${esc(d.type)}`);
  const body=(response?[response]:details).map(text=>`<p>${text}</p>`).join('')||'<p>오류 코드 없음 · 응답 메시지 없음</p>';
  return `<div class="request-error"><small>${esc(e.title)}</small>${body}</div>`;
 }).join('');
}
const ssaProviderChip=(r,p)=>typeof ssaValue(r,p)==='boolean'?ssaChip(ssaValue(r,p)):hasSsaResult(r)?'<span class="status warn">판정 불가</span>':'<span class="status">'+(r.operation==='UNKNOWN'?'작업 미상':'미선택')+'</span>';
const ssaCell=r=>`${ssaProviderChip(r,'quram')} / ${ssaProviderChip(r,'shadow')}`;
function ssaBackfillDetail(r){
 const cards=[['quram','eKYC',r.ssaEkyc,r.ssaConfidenceEkyc],['shadow','Shadow',r.ssaShadow,r.ssaConfidenceShadow]].map(([p,label,value,confidence])=>{
  const available=typeof value==='boolean';
  return `<article class="ssa-result-card"><header><h3 class="result-heading">${label} ${providerName(p==='quram'?r.ekycProvider:r.shadowProvider)}</h3></header><div class="ssa-verdict">${ssaProviderChip(r,p)}<div class="ssa-confidence"><small>id_confidence(신뢰도)</small><strong>${available?esc(confidence??'—'):'—'}</strong></div></div>${requestErrorDetail(r,p,'ssa')}</article>`;
 }).join('');
 return `<section class="ssa-detail"><h2>SSA 결과</h2><div class="ssa-result-grid">${cards}</div></section>`;
}
const outcomeClass=r=>r.ekycState==='unknown'||r.shadowState==='unknown'?'warn':r.ekycState==='success'&&r.shadowState==='success'?'good':r.ekycState==='failure'&&r.shadowState==='failure'?'warn':'bad';
function caseMatches(r){const outcome=$('outcomeFilter').value,ocr=$('ocrFieldFilter').value,ssa=$('ssaFilter').value;const outcomeMatch=outcome==='all'||(outcome==='shadow_only'&&r.shadowState==='success'&&r.ekycState==='failure')||(outcome==='ekyc_only'&&r.ekycState==='success'&&r.shadowState==='failure')||(outcome==='both_failure'&&r.ekycState==='failure'&&r.shadowState==='failure');const ocrMatch=ocr==='none'||hasOcr(r)&&((ocr==='any'&&r.mismatches.some(k=>FIELD_META.some(f=>f.key===k)))||Boolean(r.fields[ocr]&&r.fields[ocr].mismatched));const ssaMatch=ssa==='none'||(hasSsaResult(r)&&((ssa==='unavailable'&&['quram','shadow'].some(p=>ssaUnavailable(r,p)||typeof (p==='quram'?r.ssaEkyc:r.ssaShadow)!=='boolean'))||(ssa==='mismatch'&&ssaVerdict(r,'quram')!==ssaVerdict(r,'shadow'))||(ssa==='ekyc_real'&&r.ssaEkyc===true&&!ssaUnavailable(r,'quram')&&(r.ssaShadow!==true||ssaUnavailable(r,'shadow')))||(ssa==='shadow_real'&&r.ssaShadow===true&&!ssaUnavailable(r,'shadow')&&(r.ssaEkyc!==true||ssaUnavailable(r,'quram')))||(ssa==='both_fake'&&ssaComparable(r)&&r.ssaEkyc===false&&r.ssaShadow===false)));const query=$('caseIdSearch').value.trim().toLowerCase(),idMatch=!query||[r.transaction,r.attempt].some(id=>String(id??'').toLowerCase().includes(query));return outcomeMatch&&ocrMatch&&ssaMatch&&idMatch}
let casePage=1,casePageCount=1;
$('caseIdSearch').addEventListener('input',()=>{casePage=1;if(validateDateRange())renderCases(filtered())});
function renderCases(rows){const mismatchKeys=r=>r.mismatches.filter(k=>FIELD_META.some(f=>f.key===k)),source=rows.filter(caseMatches),direction=$('caseSort').value==='asc'?1:-1,sorted=[...source].sort((a,b)=>direction*(a.created.localeCompare(b.created)||String(a.id).localeCompare(String(b.id),undefined,{numeric:true}))),pageSize=Number($('casePageSize').value)||50;casePageCount=Math.max(1,Math.ceil(sorted.length/pageSize));casePage=Math.max(1,Math.min(casePage,casePageCount));const start=(casePage-1)*pageSize,cases=sorted.slice(start,start+pageSize);$('cases').innerHTML=cases.map(r=>`<tr><td>${esc(r.created.slice(5,16))}</td><td>${esc(customerLabel(r))}</td><td>${esc(r.documentLabel)}</td><td><span class="status ${outcomeClass(r)}">${esc(r.ekycState)} / ${esc(r.shadowState)}</span></td><td>${(hasOcr(r)?mismatchKeys(r):[]).map(k=>`<span class="pill">${esc(FIELD_META.find(f=>f.key===k).label)}</span>`).join('')||(hasOcr(r)?'—':r.operation==='UNKNOWN'?'작업 미상':'미선택')}</td><td>${ssaCell(r)}</td><td class="right">${r.ekycMs?.toLocaleString()??'—'} / ${r.shadowMs?.toLocaleString()??'—'}</td><td class="right"><button type="button" class="detail-btn" data-detail="${esc(r.id)}">상세 보기</button></td></tr>`).join('');$('caseRange').textContent=sorted.length?`전체 ${sorted.length.toLocaleString()}건 중 ${(start+1).toLocaleString()}–${(start+cases.length).toLocaleString()}건`:'전체 0건';$('casePageInfo').textContent=`${sorted.length?casePage:0} / ${sorted.length?casePageCount:0} 페이지`;['caseFirst','casePrev'].forEach(id=>$(id).disabled=!sorted.length||casePage===1);['caseNext','caseLast'].forEach(id=>$(id).disabled=!sorted.length||casePage===casePageCount);$('cases').scrollTop=0;$('empty').style.display=cases.length?'none':'block';document.querySelectorAll('[data-detail]').forEach(b=>b.addEventListener('click',()=>openDetail(b.dataset.detail)))}
function showConfigs(status){
 const configs=status.configs||[],labels={0:'OCR',1:'SSA',2:'OCR + SSA'};
 $('configRows').innerHTML=configs.length?configs.map(c=>{
  const enabled=Number(c.enabled)===1;
  const cells=Object.keys(CONFIG_DOCUMENT_META).map(key=>{
   const value=c[key],label=value==null?'OFF':labels[value]||'설정 미상';
   return `<td class="${!enabled&&value!=null?'config-paused':''}"><span class="status ${enabled&&value!=null&&labels[value]?'good':''}">${label}</span></td>`;
  }).join('');
  return `<tr><td>${esc(c.customer_id)}${c.customer_name?' - '+esc(c.customer_name):''}</td>${cells}<td>${esc(c.updated_at||'설정 행 없음')}</td></tr>`;
 }).join(''):'<tr><td colspan="8">동기화된 설정이 없습니다.</td></tr>';
}
const compactTime=value=>value?value.slice(5,16):'';
async function refreshSystemStatus(){try{const response=await fetch('/api/status',{cache:'no-store'});if(!response.ok)throw new Error(String(response.status));const status=await response.json();$('dataStatus').textContent=`전체 결과 ${Number(status.records||0).toLocaleString()}건`;$('dataStatusTime').textContent=status.newest_created_at?`최신 ${compactTime(status.newest_created_at)}`:'결과 데이터 없음';showConfigs(status)}catch(error){const newest=DATA.map(r=>r.created).filter(Boolean).sort().at(-1);$('dataStatus').textContent=`전체 결과 ${DATA.length.toLocaleString()}건`;$('dataStatusTime').textContent=newest?`최신 ${compactTime(newest)}`:'결과 데이터 없음';showConfigs({configs:[]})}}
const valueText=v=>Array.isArray(v)?v.map((item,i)=>`<span class="array-value">${i+1}. ${esc(item)}</span>`).join(''):esc(v);
function fieldDiff(left,right){if(!Array.isArray(left)&&!Array.isArray(right))return characterDiff(left,right);const a=Array.isArray(left)?left:[],b=Array.isArray(right)?right:[],parts={ekyc:[],shadow:[]};for(let i=0;i<Math.max(a.length,b.length);i++){const diff=characterDiff(a[i],b[i]);for(const p of ['ekyc','shadow'])parts[p].push(`<span class="array-value">${i+1}. ${diff[p]}</span>`)}return {ekyc:parts.ekyc.join(''),shadow:parts.shadow.join('')}}
function shadowAutoConfirmDetail(r){const value=r.shadowAutoConfirm;const label=typeof value==='boolean'?`auto_confirm=${value}`:'—';return `<section class="shadow-auto-confirm"><small>Shadow 자동 확정 여부</small><span>${label}</span></section>`}
const providerLabel=value=>({USEB:'USEB',OCR_TRUST:'OCR Trust',CUSTOM:'사용자 지정',UNKNOWN:'공급자 미상'}[value]||value||'공급자 미수집');
function providerName(value){
 if(!value)return '';
 const tone={USEB:'provider-useb',OCR_TRUST:'provider-ocr-trust'}[value]||'provider-unknown';
 return `<span class="provider-name ${tone}">${esc(providerLabel(value))}</span>`;
}
function openDetail(id){
 const r=DATA.find(x=>x.id===id);if(!r)return;
 const icon='<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 7.5h7l2 2h9v9.5a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7.5Z"/><path d="M3 7.5V5a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v2.5"/></svg>';
$('detailBody').innerHTML=`<div class="detail-image"><img src="/api/images/${encodeURIComponent(r.id)}" alt="Shadow 요청 이미지"><div class="image-actions"><a class="image-btn" href="/api/images/${encodeURIComponent(r.id)}?download=1">${icon}이미지 다운로드</a></div></div><div class="detail-meta"><div><small>생성 시각</small><code>${esc(r.created)}</code></div><div><small>고객사</small><code>${esc(customerLabel(r))}</code></div><div><small>신분증 종류</small><code>${esc(r.documentLabel)}</code></div><div><small>요청 경로</small><code>${esc(r.requestPath||'—')}</code></div><div><small>분류 기준</small><code>${esc(r.documentSource)}</code></div><div><small>실행 작업</small><code>${operationLabel(r.operation)}</code></div><div><small>attempt_id (요청 시도별 ID)</small><code>${esc(r.attempt)}</code></div><div><small>transaction_id</small><code>${esc(r.transaction)}</code></div></div>${hasOcr(r)?`<section class="ocr-detail"><div class="ocr-heading"><h2>OCR 결과</h2>${r.mismatches.length?'<div class="diff-legend" aria-label="문자 차이 범례"><span><i class="diff-swatch ekyc" aria-hidden="true"></i>eKYC 차이</span><span><i class="diff-swatch shadow" aria-hidden="true"></i>Shadow 차이</span></div>':''}</div><div class="detail-meta"><div><small class="result-heading">eKYC 결과 ${providerName(r.ekycProvider)}</small><code>${esc(r.ekycState)}</code>${requestErrorDetail(r,'quram','ocr')}</div><div><small class="result-heading">Shadow 결과 ${providerName(r.shadowProvider)}</small><code>${esc(r.shadowState)}</code>${requestErrorDetail(r,'shadow','ocr')}${shadowAutoConfirmDetail(r)}</div></div><div class="dialog-table"><table class="detail-fields"><colgroup><col style="width:16%"><col style="width:34%"><col style="width:34%"><col style="width:16%"></colgroup><thead><tr><th>필드</th><th>eKYC</th><th>Shadow</th><th>판정</th></tr></thead><tbody>${rowFields(r).map(f=>{const c=r.fields[f.key],v=r.values[f.key],diff=c.mismatched?fieldDiff(v.ekyc,v.shadow):null;return `<tr class="${c.mismatched?'different':''}"><td>${esc(f.label)}</td><td class="raw">${diff?diff.ekyc:valueText(v.ekyc)}</td><td class="raw">${diff?diff.shadow:valueText(v.shadow)}</td><td>${c.mismatched?'<span class="status bad">불일치</span>':c.matched?'<span class="status good">일치</span>':'<span class="status">비교 불가</span>'}</td></tr>`}).join('')}</tbody></table></div></section>`:`<div class="detail-section-note">${r.operation==='UNKNOWN'?'실행 작업 미상 · OCR 비교에서 제외':'OCR 미선택 · 응답의 OCR 필드는 집계에서 제외'}</div>`}${ssaBackfillDetail(r)}`;
 $('detailDialog').showModal()
}
[['caseFirst',()=>1],['casePrev',()=>casePage-1],['caseNext',()=>casePage+1],['caseLast',()=>casePageCount]].forEach(([id,page])=>$(id).addEventListener('click',()=>{if(validateDateRange()){casePage=page();renderCases(filtered())}}));
['dateFrom','dateTo'].forEach(id=>$(id).addEventListener('change',e=>{if(validateDateRange()){casePage=1;render();}else e.target.reportValidity()}));['customer','outcomeFilter','ocrFieldFilter','ssaFilter','caseSort','casePageSize'].forEach(id=>$(id).addEventListener('change',()=>{casePage=1;render()}));$('documentFilter').addEventListener('change',()=>{refreshOcrFields();casePage=1;render()});$('themeToggle').addEventListener('click',toggleTheme);$('closeDialog').addEventListener('click',()=>$('detailDialog').close());$('detailDialog').addEventListener('click',e=>{if(e.target===$('detailDialog'))$('detailDialog').close()});$('fieldStatsBtn').addEventListener('click',()=>$('fieldStatsDialog').showModal());$('fieldStatsClose').addEventListener('click',()=>$('fieldStatsDialog').close());$('fieldStatsDialog').addEventListener('click',e=>{if(e.target===$('fieldStatsDialog'))$('fieldStatsDialog').close()});$('configBtn').addEventListener('click',()=>$('configDialog').showModal());$('configClose').addEventListener('click',()=>$('configDialog').close());$('configDialog').addEventListener('click',e=>{if(e.target===$('configDialog'))$('configDialog').close()});updateThemeButton();render();refreshSystemStatus();setInterval(refreshSystemStatus,30000);
</script></body></html>'''


if __name__ == "__main__":
    main()
