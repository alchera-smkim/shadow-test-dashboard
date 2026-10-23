#!/usr/bin/env python3
"""One-off SSA backfill for images already linked in the local Shadow database.

A normal run calls both providers and writes an audit JSONL file.
Pass ``--apply`` to save each provider result and diagnostic history in SQLite.
No source DB is contacted.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import mimetypes
import os
import random
import sqlite3
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from pathlib import Path
from typing import Any, Mapping, Callable

from dotenv import load_dotenv

from shadow_app.database.store import LocalStore
from shadow_app.contracts import operation, overseas_backfill_allowed
from shadow_app.images.decrypt import decrypt_image
from shadow_app.responses import (
    RESPONSE_WRAPPERS,
    SSA_CONFIDENCE_KEYS,
    SSA_REAL_KEYS,
    response_data,
    response_state,
    set_ssa_fields,
    fill_missing_ocr,
)


ROOT = Path(__file__).resolve().parents[1]
LOG = logging.getLogger("shadow_app.backfill_ssa")


def response_summary(payload: Any) -> dict:
    """Keep response metadata and structure, never the OCR data or credentials."""
    summary = {"json_type": type(payload).__name__, "nodes": []}
    queue = [("$", payload)]
    for _ in range(12):
        if not queue:
            break
        path, value = queue.pop(0)
        if not isinstance(value, dict):
            continue
        node = {"path": path, "keys": [str(k)[:80] for k in list(value)[:80]]}
        node["state"] = response_state(value)
        for key in ("success", "code", "error_code", "errorCode", "message", "extra_code",
                    "extraCode", "extra_message", "extraMessage", "transaction_id",
                    "transactionId", *SSA_REAL_KEYS, *SSA_CONFIDENCE_KEYS):
            item = value.get(key)
            if item is None or isinstance(item, (str, bool, int, float)):
                if key in value:
                    node[key] = item[:500] if isinstance(item, str) else item
        summary["nodes"].append(node)
        for key in RESPONSE_WRAPPERS:
            if isinstance(value.get(key), dict):
                queue.append((f"{path}.{key}", value[key]))
    return summary


def decode_diagnostic_body(raw: bytes) -> tuple[Any, dict]:
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        # Do not retain raw HTML or OCR bodies.
        return None, {"json_type": "invalid", "body_bytes": len(raw)}
    return payload, response_summary(payload)


class ProviderRequestError(RuntimeError):
    def __init__(self, event: dict):
        self.event = event
        super().__init__(
            f"{event['error_type']} (stage={event['stage']}, "
            f"http={event.get('http_status')}, attempts={event['attempt']})"
        )


def env_json(name: str, default: Mapping[str, Any] | None = None) -> dict[str, Any]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return dict(default or {})
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object")
    return value


def endpoint_url(explicit_name: str, base_name: str, path: str) -> str:
    explicit = os.environ.get(explicit_name, "").strip()
    if explicit:
        return explicit
    base = os.environ.get(base_name, "").strip().rstrip("/")
    return f"{base}{path}" if base else ""


def first_present(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def extract_ssa_fields(response: Any) -> tuple[Any, Any]:
    """Extract the two SSA fields from common response wrapper shapes."""
    queue = [response]
    while queue:
        candidate = queue.pop(0)
        if not isinstance(candidate, dict):
            continue
        real = first_present(candidate, SSA_REAL_KEYS)
        confidence = first_present(candidate, SSA_CONFIDENCE_KEYS)
        if real is not None and confidence is not None:
            return real, confidence
        for key in RESPONSE_WRAPPERS:
            nested = candidate.get(key)
            if isinstance(nested, dict):
                queue.append(nested)
    raise ValueError("SSA response has no id_Real/id_confidence pair")


def parse_result(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    if isinstance(value, str) and value.strip():
        parsed = json.loads(value)
        if not isinstance(parsed, dict):
            raise ValueError("result JSON must be an object")
        return parsed
    return {"success": True, "data": {}}


def merge_ssa_fields(original: Any, real: Any, confidence: Any, incoming: dict | None = None) -> str:
    """Preserve the OCR response and replace only normalized SSA values."""
    result = parse_result(original)
    set_ssa_fields(result, real, confidence)
    if incoming is not None:
        fill_missing_ocr(result, incoming)
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def has_ssa_fields(value: Any) -> bool:
    try:
        result = parse_result(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    data = response_data(result)
    return (
        isinstance(data, dict)
        and first_present(data, SSA_REAL_KEYS) is not None
        and first_present(data, SSA_CONFIDENCE_KEYS) is not None
    )


def read_encrypted_locator(locator: str, max_bytes: int) -> bytes:
    """Read ``/file.enc`` or ``/archive.zip :: member`` from local_image_path."""
    container_text, separator, member = locator.partition(" :: ")
    container = Path(container_text)
    if separator:
        with zipfile.ZipFile(container) as archive:
            info = archive.getinfo(member)
            if info.file_size > max_bytes:
                raise ValueError("encrypted image exceeds the configured size limit")
            return archive.read(member)
    if container.stat().st_size > max_bytes:
        raise ValueError("encrypted image exceeds the configured size limit")
    return container.read_bytes()


def render_form(form: Mapping[str, Any], row: Mapping[str, Any]) -> dict[str, str | bool]:
    values = {key: "" if value is None else str(value) for key, value in row.items()}
    rendered: dict[str, str | bool] = {}
    for key, value in form.items():
        if isinstance(value, bool):
            rendered[key] = value
            continue
        text = str(value).format_map(values)
        # Keep existing string-valued boolean option configurations compatible.
        if key in {"ssa_mode", "extract_face", "mask_mode", "secret_mode"}:
            if text.strip().lower() not in {"true", "false"}:
                raise ValueError(f"{key} must be true or false")
            rendered[key] = text.strip().lower() == "true"
        else:
            rendered[key] = text
    return rendered


def encode_multipart(
    file_field: str,
    filename: str,
    image: bytes,
    content_type: str,
    form: Mapping[str, str | bool],
) -> tuple[bytes, str]:
    boundary = f"----ssa-backfill-{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for key, value in form.items():
        # Spring's MultipartBodyBuilder encodes Boolean parts through Jackson.
        is_boolean = isinstance(value, bool)
        part_type = "application/json" if is_boolean else "text/plain; charset=UTF-8"
        payload = json.dumps(value) if is_boolean else value
        chunks.extend([
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="{key}"\r\n'.encode(),
            f"Content-Type: {part_type}\r\n\r\n".encode(),
            payload.encode("utf-8"), b"\r\n",
        ])
    chunks.extend([
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'.encode(),
        f"Content-Type: {content_type}\r\n\r\n".encode(),
        image, b"\r\n", f"--{boundary}--\r\n".encode(),
    ])
    return b"".join(chunks), boundary


def summarize_multipart(request: urllib.request.Request, image: bytes) -> dict:
    """Inspect the serialized request, never log image bytes or arbitrary form values."""
    content_type = request.get_header("Content-type", "")
    body = request.data or b""
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body
    )
    url = urllib.parse.urlsplit(request.full_url)
    parts = []
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        data = part.get_payload(decode=True) or b""
        item = {
            "name": name, "content_type": part.get_content_type(),
            "content_type_explicit": part["Content-Type"] is not None,
            "bytes": len(data), "defects": [type(d).__name__ for d in part.defects],
        }
        filename = part.get_filename()
        if filename is not None:
            item.update(filename=filename, matches_image=data == image)
        else:
            value = data.decode("utf-8", errors="replace")
            flags = {"ssa_mode", "extract_face", "mask_mode", "secret_mode"}
            # Show casing and whitespace for boolean-like flags, redact other data.
            item["value"] = (
                value if name in flags and len(value) <= 32
                and value.strip().lower() in {"true", "false", "1", "0", ""}
                else "[REDACTED]"
            )
        parts.append(item)
    boundary = message.get_boundary()
    return {
        "method": request.get_method(),
        "host": url.hostname, "path": url.path,
        "content_type": content_type, "body_bytes": len(body),
        "is_multipart": message.is_multipart(),
        "closing_boundary_present": bool(
            boundary and body.endswith(f"--{boundary}--\r\n".encode())
        ),
        "defects": [type(d).__name__ for d in message.defects],
        "parts": parts,
        "ssa_mode_present": any(p["name"] == "ssa_mode" for p in parts),
        "extract_face_present": any(p["name"] == "extract_face" for p in parts),
        "image_signature_type": mimetypes.guess_type(image_filename("image", image))[0]
            or "application/octet-stream",
    }


class BearerTokenProvider:
    """Obtain and cache USEB/Quram JWTs from Basic credentials."""

    def __init__(
        self,
        auth_url: str,
        default_basic_auth: str,
        basic_auth_by_customer: Mapping[str, Any],
        timeout_seconds: float,
    ):
        self.auth_url = auth_url
        self.default_basic_auth = default_basic_auth
        self.basic_auth_by_customer = {
            str(key): str(value) for key, value in basic_auth_by_customer.items()
        }
        self.timeout_seconds = timeout_seconds
        self._tokens: dict[str, tuple[str, float]] = {}

    def _basic_auth(self, customer_id: Any) -> str:
        value = self.basic_auth_by_customer.get(str(customer_id), self.default_basic_auth)
        if not value:
            raise ValueError(f"Quram Basic credential is missing for customer {customer_id}")
        return value

    @staticmethod
    def _expires_at(jwt: str) -> float:
        try:
            payload = jwt.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
            return float(claims["exp"])
        except (IndexError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            return time.time() + 3600

    def token(self, customer_id: Any) -> str:
        basic_auth = self._basic_auth(customer_id)
        cached = self._tokens.get(basic_auth)
        if cached and time.time() < cached[1] - 600:
            return cached[0]
        request = urllib.request.Request(
            self.auth_url,
            data=b"",
            headers={"Authorization": f"Basic {basic_auth}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
            payload = json.loads(response.read().decode("utf-8"))
        jwt = payload.get("jwt") if isinstance(payload, dict) else None
        if not isinstance(jwt, str) or not jwt:
            raise ValueError("Quram token response has no jwt")
        self._tokens[basic_auth] = (jwt, self._expires_at(jwt))
        return jwt


@dataclass(frozen=True)
class ProviderSettings:
    name: str
    url: str
    file_field: str
    headers: dict[str, Any]
    form: dict[str, Any]
    timeout_seconds: float
    retries: int
    bearer_token: str
    token_provider: BearerTokenProvider | None

    @classmethod
    def from_env(cls, prefix: str, name: str) -> "ProviderSettings":
        if prefix == "QURAM_SSA":
            base_variable = ("OCR_PASSPORT_OVERSEAS_API_ADDRESS"
                             if os.environ.get("OCR_PASSPORT_OVERSEAS_API_ADDRESS", "").strip()
                             else "USEB_API_ADDRESS")
            url = endpoint_url(f"{prefix}_URL", base_variable, "/ocr/passport-overseas")
            auth_url = endpoint_url(f"{prefix}_AUTH_URL", "USEB_AUTH_API_ADDRESS", "/oauth/token")
            default_basic_auth = (
                os.environ.get(f"{prefix}_BASIC_AUTH", "").strip()
                or os.environ.get("USEB_BASIC_AUTH", "").strip()
            )
        elif prefix == "SHADOW_SSA":
            url = endpoint_url(
                f"{prefix}_URL", "OCR_SSA_SHADOW_API_ADDRESS", "/ocr/passport-overseas"
            )
            auth_url = os.environ.get(f"{prefix}_AUTH_URL", "").strip()
            default_basic_auth = os.environ.get(f"{prefix}_BASIC_AUTH", "").strip()
        else:
            url = os.environ.get(f"{prefix}_URL", "").strip()
            auth_url = os.environ.get(f"{prefix}_AUTH_URL", "").strip()
            default_basic_auth = os.environ.get(f"{prefix}_BASIC_AUTH", "").strip()
        basic_auth_by_customer = env_json(f"{prefix}_BASIC_AUTH_BY_CUSTOMER_JSON")
        timeout_seconds = float(os.environ.get(f"{prefix}_TIMEOUT_SECONDS", "30"))
        return cls(
            name=name,
            url=url,
            file_field=os.environ.get(f"{prefix}_FILE_FIELD", "image").strip() or "image",
            headers=env_json(f"{prefix}_HEADERS_JSON"),
            form=env_json(f"{prefix}_FORM_JSON", {"ssa_mode": "true"}),
            timeout_seconds=timeout_seconds,
            retries=max(0, int(os.environ.get(f"{prefix}_RETRIES", "2"))),
            bearer_token=os.environ.get(f"{prefix}_BEARER_TOKEN", "").strip(),
            token_provider=(
                BearerTokenProvider(
                    auth_url, default_basic_auth, basic_auth_by_customer, timeout_seconds
                )
                if auth_url and (default_basic_auth or basic_auth_by_customer)
                else None
            ),
        )

    def validate(self) -> None:
        if not self.url.startswith(("http://", "https://")):
            raise ValueError(f"{self.name} URL is missing or invalid")
        if self.token_provider is not None and not self.token_provider.auth_url.startswith(("http://", "https://")):
            raise ValueError(f"{self.name} auth URL is invalid")

    missing_fields_error = "missing_ssa_fields"

    def extract_fields(self, payload: Any) -> Any:
        return extract_ssa_fields(payload)

    def success_metadata(self, fields: Any) -> dict:
        return {"ssa": {"id_real": fields[0], "id_confidence": fields[1]}}

    def request(
        self, image: bytes, filename: str, row: Mapping[str, Any],
        on_attempt: Callable[[dict], None] | None = None,
        on_payload: Callable[[dict], None] | None = None,
    ) -> Any:
        for attempt in range(1, self.retries + 2):
            started = time.monotonic()
            event = {
                "attempt": attempt, "stage": "request_build", "status": "failed",
                "http_status": None, "response_received": False,
            }
            retryable = False
            pair = None
            try:
                body, boundary = encode_multipart(
                    self.file_field, filename, image,
                    mimetypes.guess_type(filename)[0] or "application/octet-stream",
                    render_form(self.form, row),
                )
                event["stage"] = "auth"
                headers = {str(k): str(v) for k, v in self.headers.items()}
                headers.setdefault("User-Agent", "shadow-ssa-backfill/1.0")
                if not any(k.lower() == "authorization" for k in headers):
                    token = self.bearer_token
                    if not token and self.token_provider is not None:
                        token = self.token_provider.token(row.get("customer_id"))
                    if token:
                        headers["Authorization"] = f"Bearer {token}"
                event["stage"] = "provider"
                headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
                headers.setdefault("Accept", "application/json")
                request = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
                event["request"] = summarize_multipart(request, image)
                with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                    event["response_received"] = True
                    event["http_status"] = response.status
                    raw = response.read(2 * 1024 * 1024 + 1)
                payload, summary = decode_diagnostic_body(raw)
                event["response"] = summary
                if summary["json_type"] == "invalid":
                    event["error_type"] = "invalid_json"
                elif any(n.get("success") is False or n.get("state") == "failure"
                         for n in summary["nodes"]):
                    event["error_type"] = "provider_rejected"
                else:
                    try:
                        pair = self.extract_fields(payload)
                    except ValueError:
                        event["error_type"] = self.missing_fields_error
                    else:
                        event["status"] = "succeeded"
                        event.update(self.success_metadata(pair))
            except urllib.error.HTTPError as exc:
                event.update(
                    response_received=True, http_status=exc.code, error_type="http_error"
                )
                try:
                    _, event["response"] = decode_diagnostic_body(exc.read(2 * 1024 * 1024 + 1))
                except (OSError, ValueError):
                    event["response"] = {"json_type": "unreadable"}
                finally:
                    exc.close()
                retryable = exc.code in (408, 429) or 500 <= exc.code < 600
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                event["error_type"] = "transport_error"
                event["exception_type"] = type(exc).__name__
                retryable = True
            except Exception as exc:
                event["error_type"] = "client_error"
                event["exception_type"] = type(exc).__name__
            event["elapsed_ms"] = round((time.monotonic() - started) * 1000)
            event["will_retry"] = retryable and attempt <= self.retries
            # Persistence failures must not be retried as HTTP requests.
            if pair is not None and on_payload is not None:
                on_payload(payload)
            if on_attempt is not None:
                on_attempt(event)
            if pair is not None:
                return pair
            if not event["will_retry"]:
                raise ProviderRequestError(event)
            time.sleep(min(2 ** (attempt - 1), 30) + random.random())
        raise AssertionError("unreachable")




def latest_attempt_statuses(connection, row_id=None) -> dict:
    """Read persisted provider outcomes, including databases predating history."""
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ssa_backfill_attempts'"
    ).fetchone():
        return {}
    where = "WHERE row_id=?" if row_id is not None else ""
    rows = connection.execute(
        "SELECT row_id,provider,status FROM ssa_backfill_attempts "
        f"{where} ORDER BY sequence", (str(row_id),) if row_id is not None else (),
    )
    return {(str(row[0]), row[1]): row[2] for row in rows}


def provider_skip_reason(row: Mapping[str, Any], name: str, history: Mapping) -> str | None:
    column = "ekyc_result" if name == "quram" else "shadow_result"
    if has_ssa_fields(row[column]):
        return "skipped_existing"
    previous = history.get((str(row["id"]), name))
    if previous == "failed":
        return "skipped_failed"
    # A failed combined OCR/SSA request is already an SSA failure.
    if previous is None and operation(row.get("requested_operations")) in ("SSA", "OCR_SSA"):
        try:
            if response_state(parse_result(row[column])) == "failure":
                return "skipped_failed"
        except (TypeError, ValueError):
            pass
    return None


def load_candidates(
    path: Path,
    customer_ids: tuple[str, ...],
    since: str,
    until: str,
    limit: int | None,
    force: bool,
    all_configs: bool,
    row_id: str | None = None,
) -> list[dict[str, Any]]:
    filters = ["r.local_image_path IS NOT NULL"]
    parameters: list[Any] = []
    if row_id is not None:
        filters.append("r.id = ?")
        parameters.append(row_id)
    if customer_ids:
        filters.append(f"r.customer_id IN ({','.join('?' for _ in customer_ids)})")
        parameters.extend(customer_ids)
    if since:
        filters.append("r.created_at >= ?")
        parameters.append(since)
    if until:
        filters.append("r.created_at < ?")
        parameters.append(until)
    if not all_configs and not customer_ids and row_id is None:
        filters.append("COALESCE(c.enabled, 0) = 0")
    sql = (
        "SELECT r.id,r.transaction_id,r.attempt_id,r.customer_id,r.created_at,"
        "r.requested_operations,r.ekyc_result,r.shadow_result,r.local_image_path "
        "FROM shadow_results r LEFT JOIN shadow_configs c ON c.customer_id=r.customer_id WHERE "
        + " AND ".join(filters)
        + " ORDER BY r.created_at,r.id"
    )
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        rows = [dict(row) for row in connection.execute(sql, parameters)]
        history = latest_attempt_statuses(connection) if not force else {}
    finally:
        connection.close()
    rows = [row for row in rows if overseas_backfill_allowed(
        row, "ssa", os.environ.get("SHADOW_BACKFILL_LEGACY_UNTIL", ""))]
    candidates = rows if force else [
        row for row in rows
        if any(provider_skip_reason(row, name, history) is None for name in ("quram", "shadow"))
    ]
    return candidates[:limit] if limit is not None else candidates


def update_local_results(
    path: Path,
    row_id: str,
    quram: tuple[Any, Any] | None,
    shadow: tuple[Any, Any] | None,
    event: dict | None = None,
    quram_response: dict | None = None,
    shadow_response: dict | None = None,
) -> None:
    """Save an attempt and any successful provider result in one transaction."""
    store = LocalStore(path)
    connection = store.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        current = connection.execute(
            "SELECT ekyc_result,shadow_result FROM shadow_results WHERE id=?", (row_id,)
        ).fetchone()
        if current is None:
            raise LookupError(f"local row not found: {row_id}")
        now = datetime.now(timezone.utc).isoformat()
        if quram is not None or shadow is not None:
            connection.execute(
                "UPDATE shadow_results SET ekyc_result=?,shadow_result=? WHERE id=?",
                (merge_ssa_fields(current[0], *quram, incoming=quram_response) if quram is not None else current[0],
                 merge_ssa_fields(current[1], *shadow, incoming=shadow_response) if shadow is not None else current[1],
                 row_id),
            )
            # JSON null represents a provider without an override. The original
            # NOT NULL schema and already saved pairs remain compatible.
            connection.execute(
                "INSERT INTO ssa_backfills(id,quram,shadow,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "quram=CASE WHEN excluded.quram='null' THEN ssa_backfills.quram ELSE excluded.quram END,"
                "shadow=CASE WHEN excluded.shadow='null' THEN ssa_backfills.shadow ELSE excluded.shadow END,"
                "updated_at=excluded.updated_at",
                (row_id, json.dumps(quram), json.dumps(shadow), now),
            )
        if event is not None:
            connection.execute(
                "INSERT INTO ssa_backfill_attempts "
                "(run_id,row_id,provider,attempt,status,http_status,detail_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (event["run_id"], row_id, event["provider"], event["attempt"],
                 event["status"], event.get("http_status"),
                 json.dumps(event, ensure_ascii=False), now),
            )
        connection.commit()
    finally:
        connection.close()


def audit_write(stream, **event: Any) -> None:
    event["at"] = datetime.now(timezone.utc).isoformat()
    stream.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
    stream.flush()


def image_filename(row_id: str, image: bytes) -> str:
    if image.startswith(b"\xff\xd8\xff"):
        extension = ".jpg"
    elif image.startswith(b"\x89PNG\r\n\x1a\n"):
        extension = ".png"
    elif image.startswith((b"GIF87a", b"GIF89a")):
        extension = ".gif"
    elif image.startswith(b"RIFF") and image[8:12] == b"WEBP":
        extension = ".webp"
    else:
        extension = ".bin"
    return f"{row_id}{extension}"


def process_providers(
    row: dict, image: bytes, providers: Mapping[str, ProviderSettings],
    local_db: Path, audit, run_id: str, apply: bool, force: bool,
) -> dict[str, str]:
    if not overseas_backfill_allowed(row, "ssa", os.environ.get("SHADOW_BACKFILL_LEGACY_UNTIL", "")):
        return {name: "skipped_scope" for name in providers}
    statuses = {}
    history = {}
    if not force and local_db.is_file():
        with sqlite3.connect(local_db.resolve().as_uri() + "?mode=ro", uri=True) as connection:
            history = latest_attempt_statuses(connection, row["id"])
    for name, provider in providers.items():
        reason = provider_skip_reason(row, name, history) if not force else None
        if reason:
            statuses[name] = reason
            audit_write(audit, run_id=run_id, id=row["id"], provider=name,
                        status=reason)
            continue

        received = {}

        def remember(payload):
            received["payload"] = payload

        def record(event):
            detail = {
                **event, "run_id": run_id, "id": row["id"], "provider": name,
                "customer_id": row["customer_id"],
                "transaction_id": row["transaction_id"], "attempt_id": row["attempt_id"],
                "local_image_path": row["local_image_path"],
            }
            if apply:
                fields = event.get("ssa")
                pair = (fields["id_real"], fields["id_confidence"]) if fields else None
                update_local_results(
                    local_db, str(row["id"]),
                    pair if name == "quram" else None,
                    pair if name == "shadow" else None,
                    event=detail,
                    quram_response=received.get("payload") if name == "quram" and pair else None,
                    shadow_response=received.get("payload") if name == "shadow" and pair else None,
                )
            audit_write(audit, **detail)
            LOG.log(
                logging.INFO if event["status"] == "succeeded" else logging.WARNING,
                "id=%s provider=%s %s", row["id"], name,
                json.dumps(event, ensure_ascii=False),
            )

        try:
            provider.request(image, image_filename(str(row["id"]), image), row, on_attempt=record, on_payload=remember)
            statuses[name] = "succeeded"
        except ProviderRequestError:
            statuses[name] = "failed"
        # Do not interpret persistence errors as provider failures or continue
        # after an unrecorded successful response.
    return statuses


def report_attempts(path: Path, row_id: str) -> None:
    """Read history without API credentials, requests, or database mutations."""
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ssa_backfill_attempts'"
        ).fetchone()
        if not exists:
            print("No diagnostic history yet; rerun this row with the updated script.")
            return
        rows = db.execute(
            "SELECT created_at,detail_json FROM ssa_backfill_attempts "
            "WHERE row_id=? ORDER BY sequence", (row_id,)
        ).fetchall()
        for created_at, detail in rows:
            print(json.dumps({"at": created_at, **json.loads(detail)}, ensure_ascii=False))
        if not rows:
            print("No diagnostic history for this row.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Backfill Quram and Shadow SSA results")
    parser.add_argument("--env-file", default=str(ROOT / ".env"))
    parser.add_argument("--local-db", default="")
    parser.add_argument("--report-id", help="show saved provider history for this row; no API calls")
    parser.add_argument("--id", dest="row_id", help="process only this shadow_results.id")
    parser.add_argument("--customer-id", action="append", default=[])
    parser.add_argument("--since", default="")
    parser.add_argument("--until", default="")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--force", action="store_true", help="explicitly reprocess existing results and previous failures")
    parser.add_argument(
        "--all-configs", action="store_true",
        help="include customers whose current Shadow configuration is enabled",
    )
    parser.add_argument("--apply", action="store_true", help="save successful pairs to local SQLite")
    parser.add_argument("--delay", type=float, default=0.0, help="seconds to wait after each row")
    parser.add_argument("--audit-file", default="")
    parser.add_argument("--max-image-mib", type=int, default=20)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    load_dotenv(args.env_file, override=False, interpolate=False)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")

    data_dir = Path(os.environ.get("APP_DATA_DIR", os.environ.get("DATA_DIR", "./data")))
    local_db = Path(args.local_db or os.environ.get("LOCAL_DB_PATH", data_dir / "shadow.db"))
    if not local_db.is_file():
        raise SystemExit(f"local database not found: {local_db}")
    if args.report_id:
        report_attempts(local_db, args.report_id)
        return 0
    quram = ProviderSettings.from_env("QURAM_SSA", "Quram SSA")
    shadow = ProviderSettings.from_env("SHADOW_SSA", "Shadow SSA")
    quram.validate()
    shadow.validate()
    if args.limit is not None and args.limit < 1:
        raise SystemExit("--limit must be at least 1")

    customer_ids = tuple(
        part.strip() for value in args.customer_id for part in value.split(",") if part.strip()
    )
    rows = load_candidates(
        local_db, customer_ids, args.since, args.until, args.limit, args.force,
        args.all_configs, args.row_id,
    )
    if not rows:
        LOG.info("No candidate rows")
        return 0

    audit_path = Path(args.audit_file) if args.audit_file else data_dir / "logs" / f"ssa_backfill_{datetime.now():%Y%m%d_%H%M%S}.jsonl"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    max_bytes = args.max_image_mib * 1024 * 1024
    completed = failed = 0
    run_id = uuid.uuid4().hex
    with audit_path.open("a", encoding="utf-8") as audit:
        for index, row in enumerate(rows, 1):
            row_id = str(row["id"])
            try:
                encrypted = read_encrypted_locator(str(row["local_image_path"]), max_bytes)
                image = decrypt_image(encrypted, os.environ.get("DB_HEX_SECRET_KEY", ""))
                statuses = process_providers(
                    row, image, {"quram": quram, "shadow": shadow}, local_db,
                    audit, run_id, args.apply, args.force,
                )
                success = all(s != "failed" for s in statuses.values())
                audit_write(
                    audit, run_id=run_id, id=row_id, status="row_summary",
                    providers=statuses, applied=args.apply,
                )
                completed += int(success)
                failed += int(not success)
                LOG.info("[%d/%d] %s %s quram=%s shadow=%s", index, len(rows), row_id,
                         "succeeded" if success else "incomplete",
                         statuses["quram"], statuses["shadow"])
            except Exception as exc:  # keep the batch resumable; failure is in the audit
                failed += 1
                audit_write(audit, id=row_id, status="failed", error=f"{type(exc).__name__}: {exc}")
                LOG.error("[%d/%d] %s failed: %s", index, len(rows), row_id, exc)
            if args.delay > 0 and index < len(rows):
                time.sleep(args.delay)
    LOG.info("Finished: succeeded=%d failed=%d apply=%s audit=%s", completed, failed, args.apply, audit_path)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
