"""Read-only interpretation of the KYC Shadow collection contract."""
from __future__ import annotations

import json
from datetime import datetime

from shadow_app.responses import response_data


DOCUMENTS = {
    "idcard": "주민등록증", "driver_license": "운전면허증",
    "passport": "국내여권", "passport_overseas": "해외여권",
    "alien": "외국인등록증 앞면", "alien_back": "외국인등록증 뒷면",
}
REQUEST_DOCUMENT_LABELS = {
    **DOCUMENTS,
    "idcard_driver": "",
}
REQUEST_OPTION_KEYS = (
    "driver_type", "serial_mode", "ssa_mode", "mask_mode", "secret_mode",
    "is_server_masking", "allow_foreign_passport_expiry_date_validation",
)
ID_TYPES = dict(zip(("1", "2", "3", "4", "5"), DOCUMENTS))
OPERATIONS = {"0": "OCR", "1": "SSA", "2": "OCR_SSA",
              "OCR": "OCR", "SSA": "SSA", "OCR_SSA": "OCR_SSA"}


def request_options(value) -> dict | None:
    """Keep missing legacy metadata distinct from a recorded empty option map."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict):
        return None
    options = {key: value[key] for key in REQUEST_OPTION_KEYS if key in value}
    return options if all(isinstance(v, bool) for v in options.values()) else None


def operation(value) -> str:
    # In particular, 0 is a valid OCR selection, not OFF.
    return OPERATIONS.get(str(value).strip().upper(), "UNKNOWN")


def decode(value) -> dict:
    if isinstance(value, dict):
        return value
    try:
        result = json.loads(value)
        return result if isinstance(result, dict) else {}
    except (ValueError, TypeError):
        return {}


def id_type(data) -> str:
    for key in ("id_type", "idType"):
        value = data.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def document(ekyc, shadow) -> tuple[str, str]:
    """Return a classification and its evidence, never a current-config guess."""
    left, right = response_data(decode(ekyc)), response_data(decode(shadow))
    code = id_type(left)
    if code in ID_TYPES:
        return ID_TYPES[code], "eKYC id_type"
    # The back response has no discriminator; keep the inference visible.
    for data in (left, right):
        permission = data.get("permission_date", data.get("permissionDate"))
        expiry = data.get("expiry_date", data.get("expiryDate"))
        if isinstance(permission, list) and isinstance(expiry, list):
            return "alien_back", "뒷면 날짜 배열에서 추정"
    # Shadow's passport code 3 also occurs on overseas passports. Do not infer
    # domestic vs overseas from that provider's discriminator alone.
    code = id_type(right)
    if code in ("1", "2", "5"):
        return ID_TYPES[code], "Shadow id_type에서 추정"
    return "unknown", "응답에서 신분증 종류를 확인할 수 없음"


REQUEST_DOCUMENTS = {
    "/ocr/idcard-driver": "idcard_driver",
    "/ocr/idcard": "idcard", "/ocr/driver-license": "driver_license",
    "/ocr/passport": "passport", "/ocr/passport-overseas": "passport_overseas",
    "/ocr/alien": "alien", "/ocr/alien-back": "alien_back",
}


def request_document(row) -> tuple[str, str]:
    """Classify from recorded request metadata, independently of OCR results."""
    path = str(row.get("request_path") or "").strip().split("?", 1)[0].rstrip("/")
    if path.startswith("/api/"):
        path = path[4:]
    routed = REQUEST_DOCUMENTS.get(path)
    if routed == "idcard_driver":
        options = request_options(row.get("request_options"))
        if options is not None:
            return ("driver_license" if "driver_type" in options else "idcard"), "요청 옵션"
    if routed:
        return routed, "요청 경로"
    return "unknown", "요청 경로 정보 없음 또는 미지원 경로"


def overseas_backfill_allowed(row, purpose: str, legacy_until: str = "") -> bool:
    """Keep one-off passport repair jobs away from newly scoped documents.

    An explicit exclusive cutoff can opt old untyped rows/OCR-only rows into
    historical repair. Force retries never bypass document/operation checks.
    """
    doc, _ = document(row.get("ekyc_result"), row.get("shadow_result"))
    op = operation(row.get("requested_operations"))
    historical = False
    if legacy_until:
        try:
            historical = datetime.fromisoformat(str(row.get("created_at", ""))) < datetime.fromisoformat(legacy_until)
        except (TypeError, ValueError):
            return False
    if doc != "passport_overseas" and not (historical and doc == "unknown"):
        return False
    if purpose == "name":
        return op in ("OCR", "OCR_SSA")
    return op in ("SSA", "OCR_SSA") or (historical and op == "OCR")
