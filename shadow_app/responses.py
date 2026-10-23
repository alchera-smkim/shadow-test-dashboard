"""Shared handling for legacy success/data and result/content responses."""

from __future__ import annotations

from typing import Any


SSA_REAL_KEYS = ("id_Real", "id_real", "idReal")
SSA_CONFIDENCE_KEYS = ("id_confidence", "idConfidence")
RESPONSE_WRAPPERS = ("content", "data", "result", "response")
SUCCESS_CODE = "G0001"
NAME_KEYS = {
    "user_name": ("user_name", "userName"),
    "user_name_eng": ("user_name_eng", "userNameEng"),
}


def response_data_key(response: dict) -> str:
    metadata = response.get("result")
    if "content" in response or (isinstance(metadata, dict) and "code" in metadata):
        return "content"
    return "data"


def response_data(response: dict) -> dict:
    data = response.get(response_data_key(response))
    return data if isinstance(data, dict) else {}


def response_state(response: dict) -> str:
    metadata = response.get("result")
    if isinstance(metadata, dict):
        code = metadata.get("code")
        if isinstance(code, str) and code.strip():
            return "success" if code == SUCCESS_CODE else "failure"
    success = response.get("success")
    if success is True:
        return "success"
    if success is False:
        return "failure"
    return "unknown"


def response_code(response: dict) -> Any:
    metadata = response.get("result")
    if isinstance(metadata, dict) and "code" in metadata:
        return metadata["code"]
    return response.get("error_code")


def response_message(response: dict) -> Any:
    metadata = response.get("result")
    if isinstance(metadata, dict) and "code" in metadata:
        return metadata.get("message")
    return response.get("message")


def response_names(response: dict) -> dict[str, str]:
    """Return populated name strings using canonical keys, preserving their text."""
    data = response_data(response)
    names = {}
    for canonical, aliases in NAME_KEYS.items():
        for key in aliases:
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                names[canonical] = value
                break
    return names


def fill_missing_names(response: dict, names: dict[str, str]) -> bool:
    """Fill a successful response only when both name alternatives are absent."""
    if response_state(response) != "success" or response_names(response):
        return False
    populated = {key: value for key, value in names.items()
                 if key in NAME_KEYS and isinstance(value, str) and value.strip()}
    if not populated:
        return False
    data = dict(response_data(response))
    data.update(populated)
    response[response_data_key(response)] = data
    return True


def set_ssa_fields(response: dict, real: Any, confidence: Any) -> None:
    """Replace SSA fields in the original envelope without changing OCR fields."""
    data = dict(response_data(response))
    for key in (*SSA_REAL_KEYS, *SSA_CONFIDENCE_KEYS):
        data.pop(key, None)
    data["id_real"] = real
    data["id_confidence"] = confidence
    response[response_data_key(response)] = data


# Only recognized OCR fields are merged; transport metadata stays untouched.
OCR_KEYS = (
    ("mrz1",), ("mrz2",), ("gender",), ("user_name", "userName"),
    ("user_name_eng", "userNameEng"), ("birth_date", "birthDate"),
    ("expiry_date", "expiryDate"), ("passport_no", "passportNo"),
    ("nationality",), ("id_type", "idType"),
    ("jumin_no1", "juminNo1"), ("jumin_no2", "juminNo2"),
    ("issue_date", "issueDate"), ("driver_no", "driverNo"),
    ("expiry_date1", "expiryDate1"), ("expiry_date2", "expiryDate2"),
    ("serial_no", "serialNo"), ("driver_type", "driverType"),
    ("country",), ("country_code", "countryCode"), ("visa",),
    ("issue_no", "issueNo"), ("issue_no1", "issueNo1"),
    ("issue_no2", "issueNo2"), ("permission_date", "permissionDate"),
)


def populated_ocr(value: Any) -> bool:
    return value is not None and (not isinstance(value, str) or bool(value.strip())) and value != []


def fill_missing_ocr(response: dict, incoming: dict) -> list[str]:
    """Fill absent OCR aliases without replacing populated values or metadata."""
    source = response_data(incoming)
    target = dict(response_data(response))
    changed = []
    for aliases in OCR_KEYS:
        if any(populated_ocr(target.get(k)) for k in aliases):
            continue
        key = next((k for k in aliases if populated_ocr(source.get(k))), None)
        if key is None:
            continue
        target_key = next((k for k in aliases if k in target), key)
        target[target_key] = source[key]
        changed.append(target_key)
    if changed:
        response[response_data_key(response)] = target
    return changed
