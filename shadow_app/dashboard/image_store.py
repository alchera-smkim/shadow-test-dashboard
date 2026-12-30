"""Disk-backed index of encrypted images in ZIP and loose-file backups."""

from __future__ import annotations

import errno
import os
import re
import sqlite3
import sys
import tempfile
import threading
import weakref
import zipfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from shadow_app.dashboard.generator import backup_member_for_s3_key, backup_members_for_s3_key


MAX_ENCRYPTED_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class BackupLocation:
    container: Path
    member: str | None = None


class BackupImageStore:
    """Find backup objects using a persistent, incrementally refreshed SQLite index."""

    def __init__(
        self,
        backup_dir: Path,
        allowed_keys: set[str],
        additional_dirs: tuple[Path, ...] = (),
        *,
        index_path: Path | None = None,
    ):
        self.backup_dir = backup_dir.resolve()
        self.backup_dirs = tuple(dict.fromkeys(
            path.resolve() for path in (backup_dir, *additional_dirs)
        ))
        self.index_path = (index_path or self.backup_dir / ".shadow-image-index.sqlite3").resolve()
        self._temporary_index_dir = None
        self.allowed_keys = set(allowed_keys)
        self._lock = threading.RLock()
        self._roots = tuple(map(str, self.backup_dirs))
        self._root_filter = ",".join("?" for _ in self._roots)
        self._root_order = "CASE root " + " ".join(
            f"WHEN ? THEN {index}" for index in range(len(self._roots))
        ) + " END"

        try:
            self._initialize_index()
        except (OSError, sqlite3.OperationalError) as error:
            # A standalone dashboard may point to a read-only backup directory.
            # The integrated app always supplies its persistent, writable index path.
            if index_path is not None or not self._index_access_error(error):
                raise
            self._temporary_index_dir = tempfile.TemporaryDirectory(prefix="shadow-image-index-")
            self.index_path = Path(self._temporary_index_dir.name) / "image-index.sqlite3"
            self._initialize_index()

        self._reader = self._connect()
        self._close_reader = weakref.finalize(self, self._reader.close)
        try:
            self.refresh(force=True)
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _index_access_error(error: OSError | sqlite3.OperationalError) -> bool:
        if isinstance(error, OSError):
            return error.errno in (errno.EACCES, errno.EPERM, errno.EROFS)
        return (getattr(error, "sqlite_errorcode", 0) & 0xff) in (
            sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_PERM,
        )

    def _initialize_index(self) -> None:
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(self.index_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)

        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS backup_files (
                    id INTEGER PRIMARY KEY,
                    root TEXT NOT NULL,
                    path TEXT NOT NULL,
                    kind INTEGER NOT NULL,
                    position INTEGER NOT NULL,
                    fingerprint TEXT NOT NULL,
                    UNIQUE(root, path)
                );
                CREATE TABLE IF NOT EXISTS backup_members (
                    file_id INTEGER NOT NULL REFERENCES backup_files(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL,
                    member TEXT,
                    match_path TEXT,
                    crop_customer TEXT,
                    crop_transaction TEXT,
                    crop_object TEXT,
                    PRIMARY KEY(file_id, position)
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS idx_backup_match
                    ON backup_members(match_path);
                CREATE INDEX IF NOT EXISTS idx_backup_crop
                    ON backup_members(crop_customer, crop_transaction, crop_object);
            """)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.index_path, timeout=30, check_same_thread=False)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def close(self) -> None:
        with self._lock:
            self._close_reader()
            if self._temporary_index_dir is not None:
                self._temporary_index_dir.cleanup()
                self._temporary_index_dir = None

    @staticmethod
    def backup_member_for(key: str) -> str | None:
        return backup_member_for_s3_key(key)

    def display_path(self, key: str) -> str:
        location = self.location_for(key)
        return self.location_path(location) if location is not None else self.missing_path(key)

    def missing_path(self, key: str) -> str:
        member = self.backup_member_for(key)
        if member is None:
            return "백업 경로 확인 불가"
        return f"{self.backup_dir}/{{백업 ZIP 또는 날짜 폴더}}/{member} (현재 미발견)"

    def matched_path(self, key: str) -> str | None:
        location = self.location_for(key)
        return self.location_path(location) if location is not None else None

    @staticmethod
    def location_path(location: BackupLocation) -> str:
        if location.member is None:
            return str(location.container)
        return f"{location.container} :: {location.member}"

    @staticmethod
    def crop_identity(member: str) -> tuple[str, str, str] | None:
        """Return customer, transaction and object name for an id_crop backup member."""
        base = member.replace("\\", "/").rsplit("/", 1)[-1]
        if not base.startswith("id_crop_") or not base.endswith(".enc"):
            return None
        object_base = base[len("id_crop_"):-len(".enc")]
        parts = object_base.split("_")
        if len(parts) < 4 or not parts[0].isdigit():
            return None
        return parts[0], parts[2], base

    @staticmethod
    def _location(row: sqlite3.Row | None) -> BackupLocation | None:
        return BackupLocation(Path(row["path"]), row["member"]) if row is not None else None

    def find_location(self, key: str) -> BackupLocation | None:
        """Look up a backup independently of the currently displayed result keys."""
        members = backup_members_for_s3_key(key)
        if not members:
            return None
        placeholders = ",".join("?" for _ in members)
        with self._lock:
            found = self._reader.execute(f"""
                SELECT f.path, m.member
                FROM backup_members m JOIN backup_files f ON f.id=m.file_id
                WHERE m.match_path IN ({placeholders}) AND f.root IN ({self._root_filter})
                ORDER BY {self._root_order}, f.kind, f.position, m.position
                LIMIT 1
            """, (*members, *self._roots, *self._roots)).fetchone()
        return self._location(found)

    def location_for(self, key: str) -> BackupLocation | None:
        with self._lock:
            return self.find_location(key) if key in self.allowed_keys else None

    def unique_crop_location(self, customer_id: str, transaction_id: str) -> BackupLocation | None:
        """Return a crop only when there is one distinct crop object for the transaction."""
        with self._lock:
            found = self._reader.execute(f"""
                WITH candidates AS (
                    SELECT f.path, f.root, f.kind, f.position AS file_position,
                           m.member, m.position AS member_position, m.crop_object
                    FROM backup_members m JOIN backup_files f ON f.id=m.file_id
                    WHERE m.crop_customer=? AND m.crop_transaction=?
                      AND f.root IN ({self._root_filter})
                )
                SELECT path, member FROM candidates
                WHERE (SELECT COUNT(DISTINCT crop_object) FROM candidates)=1
                ORDER BY {self._root_order}, kind, file_position, member_position
                LIMIT 1
            """, (str(customer_id), str(transaction_id), *self._roots, *self._roots)).fetchone()
        return self._location(found)

    def unique_id_card_location(self, customer_id: str, transaction_id: str) -> BackupLocation | None:
        """Return the only distinct submitted ID image in this transaction's backup directory."""
        if not customer_id.isdigit() or not transaction_id or any(char in transaction_id for char in "/\\*?[]"):
            return None
        path_prefix = f"{customer_id}/{transaction_id}/id_card_{customer_id}_"
        # The suffix starts with a numeric user ID, so all candidates are below this bound.
        upper_bound = path_prefix + "\uffff"
        filename_pattern = re.compile(
            rf"id_card_{customer_id}_[0-9]+_{re.escape(transaction_id)}_[0-9]+(?:\.[^.]+)?\.enc"
        )
        location = None
        object_name = None
        with self._lock:
            # Start with the indexed member range, including when no backup matches the transaction.
            candidates = self._reader.execute(f"""
                SELECT f.path, m.member, m.match_path
                FROM backup_members m CROSS JOIN backup_files f
                WHERE m.match_path>=? AND m.match_path<? AND f.id=m.file_id
                  AND f.root IN ({self._root_filter})
                ORDER BY {self._root_order}, f.kind, f.position, m.position
            """, (path_prefix, upper_bound, *self._roots, *self._roots))
            for candidate in candidates:
                name = candidate["match_path"].rsplit("/", 1)[-1]
                if not filename_pattern.fullmatch(name):
                    continue
                if object_name is None:
                    object_name = name
                    location = self._location(candidate)
                elif name != object_name:
                    return None
        return location

    @staticmethod
    def _fingerprint(path: Path) -> str:
        stat = path.stat()
        return f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"

    @classmethod
    def _archive_members(cls, file_id: int, archive: zipfile.ZipFile):
        for position, info in enumerate(archive.infolist()):
            normalized = info.filename.replace("\\", "/").strip("/")
            parts = normalized.split("/")
            crop = cls.crop_identity(normalized)
            # Repacked ZIPs can have extra wrapper directories.
            match_path = "/".join(parts[-3:]) if len(parts) >= 3 and normalized.endswith(".enc") else None
            if match_path is not None or crop is not None:
                yield (file_id, position, info.filename, match_path, *(crop or (None, None, None)))

    def _index_file(
        self, db: sqlite3.Connection, root: Path, path: Path, position: int, loose_member: str | None = None,
    ) -> bool:
        try:
            fingerprint = self._fingerprint(path)
        except FileNotFoundError:
            return False

        indexed = db.execute(
            "SELECT id, position, fingerprint FROM backup_files WHERE root=? AND path=?",
            (str(root), str(path)),
        ).fetchone()

        if indexed is not None and indexed["fingerprint"] == fingerprint:
            file_id = indexed["id"]
            if indexed["position"] != position:
                db.execute("UPDATE backup_files SET position=? WHERE id=?", (position, file_id))
            db.execute("INSERT OR IGNORE INTO seen_files VALUES (?)", (file_id,))
            return False

        if indexed is None:
            file_id = db.execute(
                "INSERT INTO backup_files(root,path,kind,position,fingerprint) VALUES (?,?,?,?,?)",
                (str(root), str(path), 0 if loose_member is None else 1, position, fingerprint),
            ).lastrowid
        else:
            file_id = indexed["id"]
            db.execute("DELETE FROM backup_members WHERE file_id=?", (file_id,))
            db.execute("UPDATE backup_files SET position=?, fingerprint=? WHERE id=?",
                       (position, fingerprint, file_id))

        insert = """INSERT INTO backup_members(file_id,position,member,match_path,
                     crop_customer,crop_transaction,crop_object) VALUES (?,?,?,?,?,?,?)"""
        try:
            if loose_member is None:
                with zipfile.ZipFile(path) as archive:
                    db.executemany(insert, self._archive_members(file_id, archive))
            else:
                crop = self.crop_identity(loose_member)
                db.execute(insert, (file_id, 0, None, loose_member, *(crop or (None, None, None))))

            if self._fingerprint(path) != fingerprint:
                raise RuntimeError(f"backup changed while indexing: {path}")
        except (FileNotFoundError, zipfile.BadZipFile):
            print(f"backup index skipped unreadable file: {path.name}", file=sys.stderr)
            db.execute("DELETE FROM backup_files WHERE id=?", (file_id,))
            return False

        db.execute("INSERT OR IGNORE INTO seen_files VALUES (?)", (file_id,))
        return True

    def refresh(self, force: bool = False) -> None:
        if not force:
            return

        scanned = updated = 0
        # A refresh publishes atomically. WAL lets image requests read the previous
        # complete index while changed archives are being indexed.
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA temp_store=FILE")
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TEMP TABLE seen_files (id INTEGER PRIMARY KEY)")
            for root in self.backup_dirs:
                if root.is_dir():
                    position = 0
                    for archive in sorted(root.rglob("*.zip"), reverse=True):
                        updated += self._index_file(db, root, archive, position)
                        position += 1
                    scanned += position
                    position = 0
                    for encrypted_file in root.rglob("*.enc"):
                        try:
                            relative = encrypted_file.resolve().relative_to(root)
                        except ValueError:
                            continue
                        if len(relative.parts) < 3:
                            continue
                        member = "/".join(relative.parts[-3:])
                        updated += self._index_file(db, root, encrypted_file, position, member)
                        position += 1
                    scanned += position
                db.execute("""
                    DELETE FROM backup_files WHERE root=? AND NOT EXISTS (
                        SELECT 1 FROM seen_files WHERE id=backup_files.id
                    )
                """, (str(root),))

        print(f"backup image index: {updated}/{scanned} files reindexed in "
              f"{', '.join(self._roots)}", file=sys.stderr)

    def update_allowed_keys(self, allowed_keys: set[str], *, refresh: bool = True) -> None:
        with self._lock:
            changed = allowed_keys != self.allowed_keys
            self.allowed_keys = set(allowed_keys)
        if changed and refresh:
            self.refresh(force=True)

    def read(self, key: str) -> bytes | None:
        location = self.location_for(key)
        return self.read_location(location) if location is not None else None

    def read_location(self, location: BackupLocation) -> bytes:
        if location.member is None:
            if location.container.stat().st_size > MAX_ENCRYPTED_BYTES:
                raise ValueError("암호화 이미지가 허용 크기를 초과했습니다.")
            return location.container.read_bytes()
        with zipfile.ZipFile(location.container) as zf:
            info = zf.getinfo(location.member)
            if info.file_size > MAX_ENCRYPTED_BYTES:
                raise ValueError("암호화 이미지가 허용 크기를 초과했습니다.")
            return zf.read(location.member)

    def contains(self, key: str) -> bool:
        return self.location_for(key) is not None
