"""Immutable, server-side query snapshot of the currently published dashboard results."""

from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import uuid
import weakref
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from typing import Iterable

from .generator import FIELDS

FIELD_KEYS = tuple(field[0] for field in FIELDS)
FIELD_FLAGS = {key: 1 << index for index, key in enumerate(FIELD_KEYS)}
OCR = "operation IN ('OCR', 'OCR_SSA')"
SSA_RESULT = "(operation IN ('SSA', 'OCR_SSA') OR ssa_ekyc IS NOT NULL OR ssa_shadow IS NOT NULL)"
OUTCOMES = {
    "both": "ekyc_state = 'success' AND shadow_state = 'success'",
    "ekyc_only": "ekyc_state = 'success' AND shadow_state = 'failure'",
    "shadow_only": "ekyc_state = 'failure' AND shadow_state = 'success'",
    "both_failure": "ekyc_state = 'failure' AND shadow_state = 'failure'",
}
SSA_FILTERS = {
    "unavailable": "ssa_ekyc IS NULL OR ssa_shadow IS NULL",
    "mismatch": "ssa_ekyc IS NOT ssa_shadow",
    "ekyc_real": "ssa_ekyc = 1 AND ssa_shadow IS NOT 1",
    "shadow_real": "ssa_shadow = 1 AND ssa_ekyc IS NOT 1",
    "both_fake": "ssa_ekyc = 0 AND ssa_shadow = 0",
}


class StaleSnapshot(Exception):
    """The selected list row belongs to a previous published snapshot."""


def natural_key(value: str) -> tuple:
    # The browser's previous list used localeCompare with numeric sorting for IDs.
    return tuple(int(part) if index % 2 else part.casefold()
                 for index, part in enumerate(re.split(r"([0-9]+)", value)))


def compare_ids(left: str, right: str) -> int:
    left_key, right_key = natural_key(left), natural_key(right)
    return (left_key > right_key) - (left_key < right_key)


def field_mask(keys: Iterable[str]) -> int:
    return sum(FIELD_FLAGS.get(key, 0) for key in set(keys))


def verdict(value):
    return int(value) if isinstance(value, bool) else None


def where(conditions: list[str]) -> str:
    return " WHERE " + " AND ".join(conditions) if conditions else ""


@dataclass(frozen=True, slots=True)
class Scope:
    from_day: str
    to_day: str
    customer: str
    document: str

    def conditions(self) -> tuple[list[str], list[str]]:
        filters = (
            ("day >= ?", self.from_day),
            ("day <= ?", self.to_day),
            ("customer = ?", self.customer),
            ("doc = ?", self.document),
        )
        return ([clause for clause, value in filters if value],
                [value for clause, value in filters if value])


@dataclass(frozen=True, slots=True)
class Query:
    scope: Scope
    outcome: str
    ocr: str
    ssa: str
    search: str
    ascending: bool
    page: int
    size: int

    def conditions(self) -> tuple[list[str], list[str]]:
        conditions, args = self.scope.conditions()
        if self.outcome != "all":
            conditions.append(OUTCOMES[self.outcome])
        if self.ocr != "none":
            conditions.append(OCR)
            if self.ocr == "any":
                conditions.append("mismatch_keys_mask != 0")
            else:
                conditions.append(f"(mismatched_mask & {FIELD_FLAGS[self.ocr]}) != 0")
        if self.ssa != "none":
            conditions.append(SSA_RESULT)
            conditions.append(f"({SSA_FILTERS[self.ssa]})")
        if self.search:
            conditions.append("(instr(transaction_search, ?) > 0 OR instr(attempt_search, ?) > 0)")
            args.extend((self.search, self.search))
        return conditions, args


class DashboardQueries:
    """A disk-backed temporary index, published once and then queried read-only.

    Full comparison results are compressed separately from the narrow list index.
    Filters and aggregates scan only the index, and detail reads inflate one record.
    SQLite owns the anonymous temporary database and removes it on connection close.
    """

    def __init__(self, records: Iterable[dict]):
        self.generation = uuid.uuid4().hex
        self._lock = threading.Lock()
        self._db = sqlite3.connect("", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._finalizer = weakref.finalize(self, self._db.close)
        self._summary_cache: OrderedDict[Scope, dict] = OrderedDict()
        try:
            self._db.execute("PRAGMA cache_size=-16384")
            self._db.execute("PRAGMA temp_store=FILE")
            self._db.execute("PRAGMA journal_mode=OFF")
            self._db.create_collation("DASHBOARD_ID", compare_ids)
            self.options = self._build(records)
            self._db.execute("PRAGMA query_only=ON")
            # Warm the initial all-date summary before replacing the published snapshot.
            self._summary(self._parse_query({}).scope)
        except BaseException:
            self._finalizer()
            raise

    def close(self):
        with self._lock:
            self._finalizer()

    def _build(self, records: Iterable[dict]) -> dict:
        self._db.executescript("""
            CREATE TABLE cases (
                ordinal INTEGER PRIMARY KEY,
                id TEXT NOT NULL,
                created TEXT NOT NULL,
                day TEXT NOT NULL,
                customer TEXT NOT NULL,
                customer_name TEXT NOT NULL,
                doc TEXT NOT NULL,
                doc_label TEXT NOT NULL,
                operation TEXT NOT NULL,
                ekyc_state TEXT NOT NULL,
                shadow_state TEXT NOT NULL,
                ekyc_ms INTEGER,
                shadow_ms INTEGER,
                ssa_ekyc INTEGER,
                ssa_shadow INTEGER,
                field_mask INTEGER NOT NULL,
                comparable_mask INTEGER NOT NULL,
                matched_mask INTEGER NOT NULL,
                mismatched_mask INTEGER NOT NULL,
                mismatch_keys_mask INTEGER NOT NULL,
                transaction_search TEXT NOT NULL,
                attempt_search TEXT NOT NULL
            );
            CREATE TABLE details (
                ordinal INTEGER PRIMARY KEY,
                payload BLOB NOT NULL
            );
        """)
        days, customers, document_fields = set(), {}, {}
        newest = ""
        count = 0
        with self._db:
            for ordinal, record in enumerate(records, 1):
                day, customer, document = record["day"], record["customer"], record["document"]
                if day and day != "unknown":
                    days.add(day)
                name = record["customerName"]
                customers[customer] = f"{customer} - {name}" if name else customer
                document_fields.setdefault(document, set()).update(record["fieldKeys"])
                newest = max(newest, record["created"])
                comparisons = record["fields"]
                self._db.execute(
                    "INSERT INTO cases VALUES (" + ",".join("?" for _ in range(22)) + ")",
                    (
                        ordinal, record["id"], record["created"], day, customer, name,
                        document, record["documentLabel"], record["operation"],
                        record["ekycState"], record["shadowState"], record["ekycMs"], record["shadowMs"],
                        verdict(record["ssaEkyc"]), verdict(record["ssaShadow"]),
                        field_mask(record["fieldKeys"]),
                        field_mask(key for key, field in comparisons.items() if field["comparable"]),
                        field_mask(key for key, field in comparisons.items() if field["matched"]),
                        field_mask(key for key, field in comparisons.items() if field["mismatched"]),
                        field_mask(record["mismatches"]),
                        str(record["transaction"] or "").lower(), str(record["attempt"] or "").lower(),
                    ),
                )
                payload = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self._db.execute("INSERT INTO details VALUES (?, ?)", (ordinal, zlib.compress(payload, 1)))
                count += 1
        self._db.executescript("""
            CREATE INDEX cases_order ON cases(created, id COLLATE DASHBOARD_ID, ordinal);
            CREATE INDEX cases_day ON cases(day);
            CREATE INDEX cases_customer ON cases(customer, day);
            CREATE INDEX cases_document ON cases(doc, day);
            CREATE INDEX cases_id ON cases(id, ordinal);
        """)
        return {
            "days": sorted(days),
            "customers": [[key, label] for key, label in sorted(customers.items(), key=lambda item: natural_key(item[0]))],
            "document_fields": {doc: [key for key in FIELD_KEYS if key in keys] for doc, keys in document_fields.items()},
            "records": count,
            "newest_created_at": newest or None,
        }

    def _parse_query(self, parameters: dict[str, list[str]]) -> Query:
        def get(key, default=""):
            return parameters.get(key, [default])[0]

        days = self.options["days"]
        scope = Scope(get("from", days[0] if days else ""), get("to", days[-1] if days else ""),
                      get("customer"), get("document"))
        if scope.from_day and scope.to_day and scope.from_day > scope.to_day:
            raise ValueError("시작 날짜는 종료 날짜보다 늦을 수 없습니다.")
        outcome, ocr, ssa = get("outcome", "all"), get("ocr", "none"), get("ssa", "none")
        sort = get("sort", "desc")
        if (outcome not in ("all", "ekyc_only", "shadow_only", "both_failure")
                or ocr not in ("none", "any", *FIELD_KEYS)
                or ssa not in ("none", *SSA_FILTERS)
                or sort not in ("asc", "desc")):
            raise ValueError("유효하지 않은 필터입니다.")
        page, size = int(get("page", "1")), int(get("size", "50"))
        if size not in (50, 100, 200):
            raise ValueError("페이지 크기는 50, 100, 200 중 하나여야 합니다.")
        return Query(scope, outcome, ocr, ssa, get("search").strip().lower(), sort == "asc", max(1, page), size)

    def _percentile(self, column: str, count: int, conditions: list[str], args: list[str]):
        if not count:
            return None
        offset = math.floor((count - 1) * 0.95)
        selected = where([*conditions, f"{column} IS NOT NULL"])
        return self._db.execute(
            f"SELECT {column} FROM cases{selected} ORDER BY {column} LIMIT 1 OFFSET ?",
            (*args, offset),
        ).fetchone()[0]

    def _calculate_summary(self, scope: Scope) -> dict:
        conditions, args = scope.conditions()

        def count_if(condition, alias):
            return f"COUNT(CASE WHEN {condition} THEN 1 END) AS {alias}"

        complete = f"{OCR} AND field_mask != 0 AND (comparable_mask & field_mask) = field_mask"
        expressions = [
            "COUNT(*) AS total",
            *(count_if(condition, name) for name, condition in OUTCOMES.items()),
            count_if(OCR, "ocr_selected"),
            count_if(complete, "complete"),
            count_if(complete + " AND (matched_mask & field_mask) = field_mask", "all_match"),
            "COUNT(ekyc_ms) AS ekyc_measured",
            "COUNT(shadow_ms) AS shadow_measured",
        ]
        for index, key in enumerate(FIELD_KEYS):
            bit = FIELD_FLAGS[key]
            comparable = f"{OCR} AND (comparable_mask & {bit}) != 0"
            expressions.extend((
                count_if(f"{OCR} AND (field_mask & {bit}) != 0", f"shown_{index}"),
                count_if(comparable, f"compared_{index}"),
                count_if(comparable + f" AND (matched_mask & {bit}) != 0", f"matched_{index}"),
            ))
        row = self._db.execute("SELECT " + ", ".join(expressions) + " FROM cases" + where(conditions), args).fetchone()
        matrix = [row[name] for name in OUTCOMES]
        return {
            "total": row["total"],
            "matrix": matrix,
            "outcome_diff": row["ekyc_only"] + row["shadow_only"],
            "ocr_selected": row["ocr_selected"],
            "complete": row["complete"],
            "all_match": row["all_match"],
            "ekyc_p95": self._percentile("ekyc_ms", row["ekyc_measured"], conditions, args),
            "shadow_p95": self._percentile("shadow_ms", row["shadow_measured"], conditions, args),
            "shadow_measured": row["shadow_measured"],
            "fields": [
                {"key": key, "comparable": row[f"compared_{i}"], "matched": row[f"matched_{i}"]}
                for i, key in enumerate(FIELD_KEYS) if row[f"shown_{i}"]
            ],
        }

    def _summary(self, scope: Scope) -> dict:
        if scope not in self._summary_cache:
            self._summary_cache[scope] = self._calculate_summary(scope)
            if len(self._summary_cache) > 32:
                self._summary_cache.popitem(last=False)
        self._summary_cache.move_to_end(scope)
        return self._summary_cache[scope]

    def _page(self, query: Query) -> dict:
        conditions, args = query.conditions()
        selected = where(conditions)
        total = self._db.execute("SELECT COUNT(*) FROM cases" + selected, args).fetchone()[0]
        page_count = max(1, (total + query.size - 1) // query.size)
        page = min(query.page, page_count)
        direction = "ASC" if query.ascending else "DESC"
        cursor = self._db.execute(
            "SELECT id, created, customer, customer_name, doc, doc_label, operation, ekyc_state, shadow_state,"
            " ekyc_ms, shadow_ms, ssa_ekyc, ssa_shadow, mismatch_keys_mask FROM cases INDEXED BY cases_order"
            + selected + f" ORDER BY created {direction}, id COLLATE DASHBOARD_ID {direction}, ordinal ASC LIMIT ? OFFSET ?",
            (*args, query.size, (page - 1) * query.size),
        )
        return {
            "total": total, "page": page, "page_count": page_count, "size": query.size,
            "rows": [
                {
                    "id": row["id"], "created": row["created"], "customer": row["customer"],
                    "customerName": row["customer_name"], "document": row["doc"], "documentLabel": row["doc_label"],
                    "operation": row["operation"], "ekycState": row["ekyc_state"], "shadowState": row["shadow_state"],
                    "ekycMs": row["ekyc_ms"], "shadowMs": row["shadow_ms"],
                    "ssaEkyc": None if row["ssa_ekyc"] is None else bool(row["ssa_ekyc"]),
                    "ssaShadow": None if row["ssa_shadow"] is None else bool(row["ssa_shadow"]),
                    "mismatches": [key for key in FIELD_KEYS if row["mismatch_keys_mask"] & FIELD_FLAGS[key]],
                }
                for row in cursor
            ],
        }

    def query(self, parameters: dict[str, list[str]]) -> dict:
        query = self._parse_query(parameters)
        with self._lock:
            return {
                "generation": self.generation,
                "options": self.options,
                "from": query.scope.from_day, "to": query.scope.to_day,
                "stats": self._summary(query.scope),
                "cases": self._page(query),
            }

    def detail(self, row_id: str, generation: str | None = None) -> bytes | None:
        if generation and generation != self.generation:
            raise StaleSnapshot()
        with self._lock:
            row = self._db.execute("""
                SELECT d.payload FROM cases c JOIN details d ON d.ordinal=c.ordinal
                WHERE c.id=? ORDER BY c.ordinal LIMIT 1
            """, (row_id,)).fetchone()
        return zlib.decompress(row[0]) if row is not None else None
