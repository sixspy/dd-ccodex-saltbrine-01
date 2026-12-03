"""盐田晒卤结晶台 · SQLite 持久层。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

_SCHEMA_VERSION = 4
_THREAD_LOCAL = threading.local()

DEFAULT_DB_ENV = "SALTBRINE_DB"


def resolve_db_path() -> str:
    override = os.environ.get(DEFAULT_DB_ENV)
    if override:
        return override
    root = Path(__file__).resolve().parent.parent
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return str(data_dir / "saltbrine.db")


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


class SaltbrineStore:
    """封装库连接、迁移与通用查询。"""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or resolve_db_path()
        self._lock = threading.RLock()
        self._ensure_schema()

    def connection(self) -> sqlite3.Connection:
        cached_path = getattr(_THREAD_LOCAL, "conn_path", None)
        conn = getattr(_THREAD_LOCAL, "conn", None)
        if conn is None or cached_path != self.db_path:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            _THREAD_LOCAL.conn = _connect(self.db_path)
            _THREAD_LOCAL.conn_path = self.db_path
        return _THREAD_LOCAL.conn

    @contextmanager
    def transaction(self):
        conn = self.connection()
        with self._lock:
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def _ensure_schema(self) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sb_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            row = conn.execute("SELECT value FROM sb_meta WHERE key='schema_version'").fetchone()
            current = int(row["value"]) if row else 0
            if current < _SCHEMA_VERSION:
                self._apply_migrations(conn, current)

    def _apply_migrations(self, conn: sqlite3.Connection, from_ver: int) -> None:
        if from_ver < 1:
            conn.executescript(
                """
                CREATE TABLE sb_operator (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('writer','viewer')),
                    display_name TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE sb_tide_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pond_code TEXT NOT NULL,
                    tide_date TEXT NOT NULL,
                    inflow_cubic REAL NOT NULL,
                    salinity_start REAL NOT NULL,
                    salinity_end REAL NOT NULL,
                    recorder TEXT NOT NULL,
                    note TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE sb_evap_reading (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pool_code TEXT NOT NULL,
                    sampled_at TEXT NOT NULL,
                    brix_value REAL NOT NULL,
                    surface_temp_c REAL NOT NULL,
                    humidity_pct REAL,
                    refract_source TEXT NOT NULL DEFAULT 'manual',
                    operator_name TEXT NOT NULL,
                    tide_ledger_id INTEGER,
                    humidity_source TEXT NOT NULL DEFAULT 'manual',
                    FOREIGN KEY(tide_ledger_id) REFERENCES sb_tide_ledger(id)
                );
                CREATE TABLE sb_brine_seal (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    seal_code TEXT NOT NULL UNIQUE,
                    evap_reading_id INTEGER NOT NULL,
                    sealed_at TEXT NOT NULL,
                    sealed_brix REAL NOT NULL,
                    witness TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'sealed'
                        CHECK(status IN ('sealed','void')),
                    FOREIGN KEY(evap_reading_id) REFERENCES sb_evap_reading(id)
                );
                CREATE TABLE sb_crystal_grade (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cert_code TEXT NOT NULL UNIQUE,
                    brine_seal_id INTEGER NOT NULL,
                    grade_class TEXT NOT NULL,
                    net_ton REAL NOT NULL,
                    moisture_pct REAL NOT NULL,
                    issued_at TEXT NOT NULL,
                    issuer TEXT NOT NULL,
                    qualified INTEGER NOT NULL DEFAULT 0,
                    voided INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY(brine_seal_id) REFERENCES sb_brine_seal(id)
                );
                CREATE TABLE sb_salt_mound (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mound_code TEXT NOT NULL UNIQUE,
                    yard_slot TEXT NOT NULL,
                    grade_cert_id INTEGER NOT NULL,
                    stacked_ton REAL NOT NULL,
                    remain_ton REAL NOT NULL,
                    stacked_at TEXT NOT NULL,
                    stacker TEXT NOT NULL,
                    FOREIGN KEY(grade_cert_id) REFERENCES sb_crystal_grade(id)
                );
                CREATE TABLE sb_shipment (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ship_code TEXT NOT NULL UNIQUE,
                    mound_id INTEGER NOT NULL,
                    grade_cert_id INTEGER NOT NULL,
                    ship_ton REAL NOT NULL,
                    consignee TEXT NOT NULL,
                    shipped_at TEXT NOT NULL,
                    dispatcher TEXT NOT NULL,
                    FOREIGN KEY(mound_id) REFERENCES sb_salt_mound(id),
                    FOREIGN KEY(grade_cert_id) REFERENCES sb_crystal_grade(id)
                );
                CREATE TABLE sb_resource_lock (
                    resource_key TEXT PRIMARY KEY,
                    holder TEXT NOT NULL,
                    acquired_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                CREATE INDEX idx_tide_pond ON sb_tide_ledger(pond_code, tide_date);
                CREATE INDEX idx_evap_pool ON sb_evap_reading(pool_code, sampled_at);
                CREATE INDEX idx_seal_evap ON sb_brine_seal(evap_reading_id);
                CREATE INDEX idx_grade_seal ON sb_crystal_grade(brine_seal_id);
                CREATE INDEX idx_mound_cert ON sb_salt_mound(grade_cert_id);
                CREATE INDEX idx_ship_mound ON sb_shipment(mound_id);
                """
            )
        if from_ver < 3:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(sb_evap_reading)").fetchall()]
            if "humidity_source" not in cols:
                conn.execute(
                    "ALTER TABLE sb_evap_reading ADD COLUMN humidity_source TEXT NOT NULL DEFAULT 'manual'"
                )
        if from_ver < 4:
            # sb_f01：东门结晶廊拓印 + 同窗核对窗口 + 出证闸册（骑缝批号）
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sb_rubbing (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rubbing_code TEXT NOT NULL UNIQUE,
                    seal_id INTEGER,
                    evap_reading_id INTEGER,
                    pool_code TEXT NOT NULL,
                    batch_no TEXT NOT NULL,
                    imprint_state TEXT NOT NULL DEFAULT 'clear'
                        CHECK(imprint_state IN ('clear','blurred','missing')),
                    patrol_at TEXT NOT NULL,
                    patrol_officer TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'recorded'
                        CHECK(status IN ('recorded','verified','rejected')),
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(seal_id) REFERENCES sb_brine_seal(id),
                    FOREIGN KEY(evap_reading_id) REFERENCES sb_evap_reading(id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sb_gate_window (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    window_code TEXT NOT NULL UNIQUE,
                    rubbing_code TEXT NOT NULL,
                    opened_at TEXT NOT NULL,
                    closes_at TEXT,
                    status TEXT NOT NULL DEFAULT 'open'
                        CHECK(status IN ('open','verified','closed','rejected')),
                    checker TEXT NOT NULL DEFAULT '',
                    verified_at TEXT,
                    match_result TEXT NOT NULL DEFAULT 'pending'
                        CHECK(match_result IN ('pending','matched','mismatch')),
                    detail_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sb_gate_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_no TEXT NOT NULL UNIQUE,
                    window_code TEXT NOT NULL,
                    rubbing_code TEXT NOT NULL,
                    seal_id INTEGER,
                    pool_code TEXT NOT NULL DEFAULT '',
                    cross_batch_no TEXT NOT NULL,
                    recorder TEXT NOT NULL DEFAULT '',
                    recorded_at TEXT NOT NULL,
                    FOREIGN KEY(seal_id) REFERENCES sb_brine_seal(id)
                )
                """
            )
            # 证闸争用兜底：同一快照至多一张未作废正式证（跨进程/双会话硬约束）
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS ux_sb_grade_active_seal
                    ON sb_crystal_grade(brine_seal_id) WHERE voided=0
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_rubbing_seal ON sb_rubbing(seal_id)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_gate_window_rubbing ON sb_gate_window(rubbing_code)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_gate_ledger_window ON sb_gate_ledger(window_code)"
            )
        if from_ver < 2:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sb_audit_trail (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL,
                    entity TEXT NOT NULL,
                    entity_id INTEGER,
                    actor TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    logged_at TEXT NOT NULL
                );
                """
            )
        conn.execute(
            "INSERT OR REPLACE INTO sb_meta(key, value) VALUES('schema_version', ?)",
            (str(_SCHEMA_VERSION),),
        )

    def now_iso(self) -> str:
        return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"

    def audit(self, action: str, entity: str, entity_id: Optional[int], actor: str, detail: Dict[str, Any]) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO sb_audit_trail(action, entity, entity_id, actor, detail_json, logged_at)
                VALUES (?,?,?,?,?,?)
                """,
                (action, entity, entity_id, actor, json.dumps(detail, ensure_ascii=False), self.now_iso()),
            )

    def fetch_all(self, sql: str, params: Tuple = ()) -> List[Dict[str, Any]]:
        cur = self.connection().execute(sql, params)
        return [dict(row) for row in cur.fetchall()]

    def fetch_one(self, sql: str, params: Tuple = ()) -> Optional[Dict[str, Any]]:
        row = self.connection().execute(sql, params).fetchone()
        return dict(row) if row else None

    def execute(self, sql: str, params: Tuple = ()) -> int:
        with self.transaction() as conn:
            cur = conn.execute(sql, params)
            return int(cur.lastrowid or 0)

    def load_seed_file(self, seed_path: Path) -> Dict[str, int]:
        if not seed_path.is_file():
            return {"skipped": 1}
        payload = json.loads(seed_path.read_text(encoding="utf-8"))
        counts: Dict[str, int] = {}
        with self.transaction() as conn:
            op_count = self._seed_operators(conn, payload.get("operators", []))
            counts["operators"] = op_count
            tide_count = self._seed_tide(conn, payload.get("tide_ledgers", []))
            counts["tide_ledgers"] = tide_count
            evap_count = self._seed_evap(conn, payload.get("evap_readings", []))
            counts["evap_readings"] = evap_count
            seal_count = self._seed_seal(conn, payload.get("brine_seals", []))
            counts["brine_seals"] = seal_count
            rubbing_count = self._seed_rubbings(conn, payload.get("rubbings", []))
            counts["rubbings"] = rubbing_count
            window_count = self._seed_gate_windows(conn, payload.get("gate_windows", []))
            counts["gate_windows"] = window_count
            ledger_count = self._seed_gate_ledger(conn, payload.get("gate_ledger", []))
            counts["gate_ledger"] = ledger_count
            grade_count = self._seed_grade(conn, payload.get("crystal_grades", []))
            counts["crystal_grades"] = grade_count
            mound_count = self._seed_mound(conn, payload.get("salt_mounds", []))
            counts["salt_mounds"] = mound_count
            ship_count = self._seed_ship(conn, payload.get("shipments", []))
            counts["shipments"] = ship_count
        return counts

    def _seed_operators(self, conn: sqlite3.Connection, rows: Iterable[Dict]) -> int:
        n = 0
        for row in rows:
            exists = conn.execute(
                "SELECT 1 FROM sb_operator WHERE username=?",
                (row["username"],),
            ).fetchone()
            if exists:
                continue
            conn.execute(
                """
                INSERT INTO sb_operator(username, password_hash, role, display_name, active)
                VALUES (?,?,?,?,1)
                """,
                (
                    row["username"],
                    row["password_hash"],
                    row.get("role", "writer"),
                    row.get("display_name", row["username"]),
                ),
            )
            n += 1
        return n

    def _seed_tide(self, conn: sqlite3.Connection, rows: Iterable[Dict]) -> int:
        n = 0
        for row in rows:
            conn.execute(
                """
                INSERT INTO sb_tide_ledger(
                    pond_code, tide_date, inflow_cubic, salinity_start, salinity_end,
                    recorder, note, created_at
                ) VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    row["pond_code"],
                    row["tide_date"],
                    row["inflow_cubic"],
                    row["salinity_start"],
                    row["salinity_end"],
                    row["recorder"],
                    row.get("note", ""),
                    row.get("created_at", self.now_iso()),
                ),
            )
            n += 1
        return n

    def _seed_evap(self, conn: sqlite3.Connection, rows: Iterable[Dict]) -> int:
        n = 0
        for row in rows:
            conn.execute(
                """
                INSERT INTO sb_evap_reading(
                    pool_code, sampled_at, brix_value, surface_temp_c, humidity_pct,
                    refract_source, operator_name, tide_ledger_id, humidity_source
                ) VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    row["pool_code"],
                    row["sampled_at"],
                    row["brix_value"],
                    row["surface_temp_c"],
                    row.get("humidity_pct"),
                    row.get("refract_source", "manual"),
                    row["operator_name"],
                    row.get("tide_ledger_id"),
                    row.get("humidity_source", "manual"),
                ),
            )
            n += 1
        return n

    def _seed_seal(self, conn: sqlite3.Connection, rows: Iterable[Dict]) -> int:
        n = 0
        for row in rows:
            conn.execute(
                """
                INSERT INTO sb_brine_seal(
                    seal_code, evap_reading_id, sealed_at, sealed_brix, witness, status
                ) VALUES (?,?,?,?,?,?)
                """,
                (
                    row["seal_code"],
                    row["evap_reading_id"],
                    row["sealed_at"],
                    row["sealed_brix"],
                    row["witness"],
                    row.get("status", "sealed"),
                ),
            )
            n += 1
        return n

    def _seed_rubbings(self, conn: sqlite3.Connection, rows: Iterable[Dict]) -> int:
        n = 0
        for row in rows:
            conn.execute(
                """
                INSERT INTO sb_rubbing(
                    id, rubbing_code, seal_id, evap_reading_id, pool_code, batch_no,
                    imprint_state, patrol_at, patrol_officer, note, status, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    row.get("id"),
                    row["rubbing_code"],
                    row.get("seal_id"),
                    row.get("evap_reading_id"),
                    row["pool_code"],
                    row["batch_no"],
                    row.get("imprint_state", "clear"),
                    row.get("patrol_at", self.now_iso()),
                    row.get("patrol_officer", ""),
                    row.get("note", ""),
                    row.get("status", "recorded"),
                    row.get("created_at", self.now_iso()),
                ),
            )
            n += 1
        return n

    def _seed_gate_windows(self, conn: sqlite3.Connection, rows: Iterable[Dict]) -> int:
        n = 0
        for row in rows:
            conn.execute(
                """
                INSERT INTO sb_gate_window(
                    id, window_code, rubbing_code, opened_at, closes_at, status,
                    checker, verified_at, match_result, detail_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    row.get("id"),
                    row["window_code"],
                    row["rubbing_code"],
                    row.get("opened_at", self.now_iso()),
                    row.get("closes_at"),
                    row.get("status", "open"),
                    row.get("checker", ""),
                    row.get("verified_at"),
                    row.get("match_result", "pending"),
                    row.get("detail_json", "{}"),
                ),
            )
            n += 1
        return n

    def _seed_gate_ledger(self, conn: sqlite3.Connection, rows: Iterable[Dict]) -> int:
        n = 0
        for row in rows:
            conn.execute(
                """
                INSERT INTO sb_gate_ledger(
                    id, entry_no, window_code, rubbing_code, seal_id, pool_code,
                    cross_batch_no, recorder, recorded_at
                ) VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    row.get("id"),
                    row["entry_no"],
                    row["window_code"],
                    row["rubbing_code"],
                    row.get("seal_id"),
                    row.get("pool_code", ""),
                    row["cross_batch_no"],
                    row.get("recorder", ""),
                    row.get("recorded_at", self.now_iso()),
                ),
            )
            n += 1
        return n

    def _seed_grade(self, conn: sqlite3.Connection, rows: Iterable[Dict]) -> int:
        n = 0
        for row in rows:
            conn.execute(
                """
                INSERT INTO sb_crystal_grade(
                    cert_code, brine_seal_id, grade_class, net_ton, moisture_pct,
                    issued_at, issuer, qualified, voided
                ) VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    row["cert_code"],
                    row["brine_seal_id"],
                    row["grade_class"],
                    row["net_ton"],
                    row["moisture_pct"],
                    row["issued_at"],
                    row["issuer"],
                    1 if row.get("qualified") else 0,
                    1 if row.get("voided") else 0,
                ),
            )
            n += 1
        return n

    def _seed_mound(self, conn: sqlite3.Connection, rows: Iterable[Dict]) -> int:
        n = 0
        for row in rows:
            conn.execute(
                """
                INSERT INTO sb_salt_mound(
                    mound_code, yard_slot, grade_cert_id, stacked_ton, remain_ton,
                    stacked_at, stacker
                ) VALUES (?,?,?,?,?,?,?)
                """,
                (
                    row["mound_code"],
                    row["yard_slot"],
                    row["grade_cert_id"],
                    row["stacked_ton"],
                    row["remain_ton"],
                    row["stacked_at"],
                    row["stacker"],
                ),
            )
            n += 1
        return n

    def _seed_ship(self, conn: sqlite3.Connection, rows: Iterable[Dict]) -> int:
        n = 0
        for row in rows:
            conn.execute(
                """
                INSERT INTO sb_shipment(
                    ship_code, mound_id, grade_cert_id, ship_ton, consignee,
                    shipped_at, dispatcher
                ) VALUES (?,?,?,?,?,?,?)
                """,
                (
                    row["ship_code"],
                    row["mound_id"],
                    row["grade_cert_id"],
                    row["ship_ton"],
                    row["consignee"],
                    row["shipped_at"],
                    row["dispatcher"],
                ),
            )
            n += 1
        return n

    def reset_for_tests(self) -> None:
        conn = getattr(_THREAD_LOCAL, "conn", None)
        if conn is not None:
            conn.close()
        _THREAD_LOCAL.conn = None
        _THREAD_LOCAL.conn_path = None
        if os.path.isfile(self.db_path):
            os.remove(self.db_path)
        self._ensure_schema()


_GLOBAL: Optional[SaltbrineStore] = None


def get_store() -> SaltbrineStore:
    global _GLOBAL
    if _GLOBAL is None:
        _GLOBAL = SaltbrineStore()
    return _GLOBAL


def set_store(store: SaltbrineStore) -> None:
    global _GLOBAL
    _GLOBAL = store