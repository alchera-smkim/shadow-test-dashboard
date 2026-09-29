"""Synthetic request scenarios for local previews; never written to SQLite."""
import json

from .generator import COLUMNS


def sample_rows():
    def ok(verdict=None):
        data = {"userName": "SAMPLE USER", "passportNo": "SAMPLE000", "nationality": "KOR", "idType": "3",
                "gender": "M", "birthDate": "19900101", "expiryDate": "20300101",
                "mrz1": "SYNTHETIC MRZ LINE ONE", "mrz2": "SYNTHETIC MRZ LINE TWO"}
        if verdict is not None:
            data.update(id_real=verdict, id_confidence=0.988)
        return {"success": True, "message": "OCR processed successfully", "data": data}

    def fail(code="O003", message="Requested ID type is invalid"):
        return {"success": False, "error_code": code, "message": message}

    def audit(response):
        return {"status": "succeeded" if response["success"] else "failed",
                "http_status": 200 if response["success"] else 400,
                "response": {"nodes": [{"path": "$", **response}]}}

    scenarios = [
        ("통합 성공 · 모두 REAL", ok(True), ok(True), None),
        ("통합 성공 · SSA 불일치", ok(True), ok(False), None),
        ("통합 실패 · 공통 오류", fail(), fail(), None),
        ("별도 요청 · 모두 성공", ok(True), ok(True), ok(True)),
        ("OCR 성공 · SSA 추가 요청 실패", ok(), ok(True), fail()),
        ("두 요청 실패 · 동일 오류", fail(), ok(True), fail()),
        ("두 요청 실패 · 서로 다른 오류", fail(), ok(True), fail("O008", "OCR engine processing failed")),
        ("통합 성공 · 모두 FAKE", ok(False), ok(False), None),
        ("통합 성공 · eKYC만 FAKE", ok(False), ok(True), None),
    ]
    rows = []
    for i, (label, ekyc, shadow, extra) in enumerate(scenarios, 1):
        row = {**dict.fromkeys(COLUMNS, ""), "id": str(i),
               "transaction_id": f"sample-{i:02d}", "attempt_id": f"sample-attempt-{i:02d}",
               "customer_id": f"DEMO{i:02d}", "customer_name": f"예시 {i:02d} · {label}",
               "requested_operations": "OCR_SSA" if extra is None else "OCR",
               "s3_image_url": "synthetic-preview.jpg", "created_at": f"2026-09-17 12:{60-i:02d}:00",
               "ekyc_result": json.dumps(ekyc), "shadow_result": json.dumps(shadow)}
        if extra is not None:
            row["ssa_backfill"] = {"quram": audit(extra), "shadow": audit(shadow)}
        rows.append(row)
    return rows
