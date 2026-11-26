"""Local SQLite WAL ledger for audits, config backups, calibrations, and spools.

The database lives strictly inside LAB3D_DATA_DIR. Every call opens its own
connection and closes it before returning, so no file handle outlives a call.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .config import ConfigError, Lab3dConfig, _db_inside_data_dir

CALIBRATION_KINDS = ("pid", "input_shaper", "pressure_advance", "flow", "bed_mesh", "clearance")
DEFAULT_DB_NAME = "lab3d.db"
BUSY_TIMEOUT_S = 5.0
DEFAULT_LIST_LIMIT = 100
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_KIND_SQL = ", ".join(f"'{kind}'" for kind in CALIBRATION_KINDS)
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS audits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    printer_id TEXT NOT NULL,
    state TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS config_backups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    printer_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_config_backups_lookup ON config_backups (printer_id, filename, id);
CREATE TABLE IF NOT EXISTS spools (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    spool_code TEXT NOT NULL UNIQUE,
    material TEXT NOT NULL,
    brand TEXT NOT NULL,
    color TEXT NOT NULL,
    initial_grams REAL NOT NULL CHECK (initial_grams >= 0),
    remaining_grams REAL NOT NULL CHECK (remaining_grams >= 0 AND remaining_grams <= initial_grams),
    dry_temp_c REAL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS calibrations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    printer_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ({_KIND_SQL})),
    spool_code TEXT REFERENCES spools (spool_code) ON UPDATE CASCADE,
    payload TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
"""


class LedgerError(Exception):
    """Invalid ledger input, path escape, or SQLite failure. Messages carry no secrets."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _dump(payload: Any) -> str:
    try:
        return json.dumps(payload, sort_keys=True, ensure_ascii=True)
    except (TypeError, ValueError):
        raise LedgerError("payload must be JSON serializable") from None


def _grams(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LedgerError(f"{name} must be a number")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise LedgerError(f"{name} must be a finite number >= 0")
    return number


def _text(value: Any, name: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise LedgerError(f"{name} must be non-empty")
    return text


def _limit(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise LedgerError("limit must be a positive integer")
    return value


def _row(row: sqlite3.Row) -> dict:
    data = dict(row)
    if "payload" in data:
        data["payload"] = json.loads(data["payload"])
    return data


class Lab3dLedger:
    """Ephemeral-connection SQLite WAL ledger confined to the data directory."""

    def __init__(self, data_dir: str | os.PathLike, db_path: str | os.PathLike | None = None,
                 now: Callable[[], str] = _utc_now) -> None:
        if not str(data_dir).strip():
            raise LedgerError("data_dir must be non-empty")
        root = Path(os.path.realpath(data_dir))
        target = Path(os.path.realpath(db_path)) if db_path is not None else root / DEFAULT_DB_NAME
        try:
            _db_inside_data_dir(str(root), str(target))
        except ConfigError:
            raise LedgerError("ledger db_path must resolve inside LAB3D_DATA_DIR") from None
        self.data_dir = root
        self.db_path = target
        self._now = now

    @classmethod
    def from_config(cls, config: Lab3dConfig) -> "Lab3dLedger":
        return cls(config.data_dir, config.db_path)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), timeout=BUSY_TIMEOUT_S)
        except (OSError, sqlite3.Error) as exc:
            raise LedgerError(f"cannot open ledger ({type(exc).__name__})") from None
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(_SCHEMA)
            with conn:
                yield conn
        except sqlite3.Error as exc:
            raise LedgerError(f"ledger operation failed: {exc}") from None
        finally:
            conn.close()

    def _rows(self, sql: str, params: tuple) -> list[dict]:
        with self._connect() as conn:
            return [_row(row) for row in conn.execute(sql, params).fetchall()]

    @staticmethod
    def _where(filters: dict[str, Any]) -> tuple[str, tuple]:
        active = [(column, value) for column, value in filters.items() if value is not None]
        if not active:
            return "", ()
        return " WHERE " + " AND ".join(f"{column} = ?" for column, _ in active), tuple(v for _, v in active)

    def init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("SELECT 1")

    def journal_mode(self) -> str:
        with self._connect() as conn:
            return str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()

    def foreign_keys_enabled(self) -> bool:
        with self._connect() as conn:
            return bool(conn.execute("PRAGMA foreign_keys").fetchone()[0])

    def record_audit(self, printer_id: str, state: str, payload: dict | None = None) -> int:
        row = (_text(printer_id, "printer_id"), _text(state, "state"), _dump(payload or {}), self._now())
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO audits (printer_id, state, payload, created_at) VALUES (?, ?, ?, ?)", row)
            return int(cursor.lastrowid)

    def list_audits(self, printer_id: str | None = None, limit: int = DEFAULT_LIST_LIMIT) -> list[dict]:
        where, params = self._where({"printer_id": printer_id})
        return self._rows(f"SELECT * FROM audits{where} ORDER BY id DESC LIMIT ?", params + (_limit(limit),))

    def record_backup(self, printer_id: str, filename: str, sha256: str, path: str, size_bytes: int) -> int:
        if not _SHA256_RE.match(str(sha256)):
            raise LedgerError("sha256 must be 64 lowercase hex characters")
        if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes < 0:
            raise LedgerError("size_bytes must be an integer >= 0")
        row = (_text(printer_id, "printer_id"), _text(filename, "filename"), sha256, _text(path, "path"),
               size_bytes, self._now())
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO config_backups (printer_id, filename, sha256, path, size_bytes, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)", row)
            return int(cursor.lastrowid)

    def latest_backup(self, printer_id: str, filename: str) -> dict | None:
        rows = self._rows("SELECT * FROM config_backups WHERE printer_id = ? AND filename = ? "
                          "ORDER BY id DESC LIMIT 1", (printer_id, filename))
        return rows[0] if rows else None

    def list_backups(self, printer_id: str | None = None, filename: str | None = None,
                     limit: int = DEFAULT_LIST_LIMIT) -> list[dict]:
        where, params = self._where({"printer_id": printer_id, "filename": filename})
        return self._rows(f"SELECT * FROM config_backups{where} ORDER BY id DESC LIMIT ?",
                          params + (_limit(limit),))

    def record_calibration(self, printer_id: str, kind: str, values: dict, spool_code: str | None = None,
                           notes: str = "") -> int:
        if kind not in CALIBRATION_KINDS:
            raise LedgerError(f"calibration kind must be one of {', '.join(CALIBRATION_KINDS)}")
        if not isinstance(values, dict) or not values:
            raise LedgerError("calibration values must be a non-empty mapping")
        row = (_text(printer_id, "printer_id"), kind, spool_code, _dump(values), str(notes), self._now())
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO calibrations (printer_id, kind, spool_code, payload, notes, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)", row)
            return int(cursor.lastrowid)

    def list_calibrations(self, printer_id: str | None = None, kind: str | None = None,
                          limit: int = DEFAULT_LIST_LIMIT) -> list[dict]:
        where, params = self._where({"printer_id": printer_id, "kind": kind})
        return self._rows(f"SELECT * FROM calibrations{where} ORDER BY id DESC LIMIT ?",
                          params + (_limit(limit),))

    def upsert_spool(self, spool_code: str, material: str, brand: str, color: str, initial_grams: float,
                     remaining_grams: float | None = None, dry_temp_c: float | None = None) -> dict:
        code = _text(spool_code, "spool_code")
        initial = _grams(initial_grams, "initial_grams")
        remaining = initial if remaining_grams is None else _grams(remaining_grams, "remaining_grams")
        if remaining > initial:
            raise LedgerError("remaining_grams must not exceed initial_grams")
        dry = None if dry_temp_c is None else _grams(dry_temp_c, "dry_temp_c")
        row = (code, _text(material, "material"), _text(brand, "brand"), _text(color, "color"),
               initial, remaining, dry, self._now())
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO spools (spool_code, material, brand, color, initial_grams, remaining_grams, "
                "dry_temp_c, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (spool_code) DO UPDATE SET "
                "material = excluded.material, brand = excluded.brand, color = excluded.color, "
                "initial_grams = excluded.initial_grams, remaining_grams = excluded.remaining_grams, "
                "dry_temp_c = excluded.dry_temp_c, updated_at = excluded.updated_at", row)
        spool = self.get_spool(code)
        if spool is None:
            raise LedgerError("spool upsert did not persist")
        return spool

    def get_spool(self, spool_code: str) -> dict | None:
        rows = self._rows("SELECT * FROM spools WHERE spool_code = ?", (spool_code,))
        return rows[0] if rows else None

    def consume_spool_grams(self, spool_code: str, grams: float) -> float:
        """Atomically subtract grams; negative input or underflow below 0 raises LedgerError."""
        amount = _grams(grams, "grams")
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE spools SET remaining_grams = remaining_grams - ?, updated_at = ? "
                "WHERE spool_code = ? AND remaining_grams >= ?", (amount, self._now(), spool_code, amount))
            if cursor.rowcount == 0:
                exists = conn.execute("SELECT 1 FROM spools WHERE spool_code = ?", (spool_code,)).fetchone()
                if exists is None:
                    raise LedgerError("unknown spool_code")
                raise LedgerError("consumption would underflow remaining_grams below 0")
            row = conn.execute("SELECT remaining_grams FROM spools WHERE spool_code = ?", (spool_code,)).fetchone()
            return float(row[0])

    def list_spools(self) -> list[dict]:
        return self._rows("SELECT * FROM spools ORDER BY spool_code", ())
