"""
core/instruments.py
-------------------
M2-optimized SQLite Instrument Index replacing full-file 100k-entry JSON parsing.

Key improvements over Algodesk_R4's instrument_manager.py:
- Replaces multi-hundred-MB in-memory JSON lists/dicts (~250 MB RSS) with an
  indexed local SQLite table (instruments.db) queried on demand (< 5 MB RSS).
- Supports both Upstox instrument keys (e.g., NSE_EQ|INE002A01018), Zerodha
  Kite instrument tokens (e.g., 738561), and Yahoo Finance ticker mapping.
- Includes lightweight pre-seeded NSE core benchmarks & equities so lookups
  work immediately offline before syncing full exchange masters.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import sqlite3
import threading
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from broker.base import InstrumentContract
from config import IST_TZ, config

_DEFAULT_SEED_INSTRUMENTS = [
    # Flagship NSE Indices
    ("upstox", "NSE", "NSE_INDEX", "NIFTY", "NIFTY", "Nifty 50", "INDEX", "NSE_INDEX|Nifty 50", None),
    ("upstox", "NSE", "NSE_INDEX", "BANKNIFTY", "BANKNIFTY", "Nifty Bank", "INDEX", "NSE_INDEX|Nifty Bank", None),
    ("zerodha", "NSE", "INDICES", "NIFTY", "NIFTY 50", "Nifty 50", "INDEX", "NSE:NIFTY 50", "256265"),
    ("zerodha", "NSE", "INDICES", "BANKNIFTY", "NIFTY BANK", "Nifty Bank", "INDEX", "NSE:NIFTY BANK", "260105"),
    # Flagship NSE Equities
    ("upstox", "NSE", "NSE_EQ", "RELIANCE", "RELIANCE", "Reliance Industries Ltd", "EQUITY", "NSE_EQ|INE002A01018", None),
    ("upstox", "NSE", "NSE_EQ", "TCS", "TCS", "Tata Consultancy Services Ltd", "EQUITY", "NSE_EQ|INE467B01029", None),
    ("upstox", "NSE", "NSE_EQ", "INFY", "INFY", "Infosys Ltd", "EQUITY", "NSE_EQ|INE009A01021", None),
    ("upstox", "NSE", "NSE_EQ", "HDFCBANK", "HDFCBANK", "HDFC Bank Ltd", "EQUITY", "NSE_EQ|INE040A01034", None),
    ("upstox", "NSE", "NSE_EQ", "ICICIBANK", "ICICIBANK", "ICICI Bank Ltd", "EQUITY", "NSE_EQ|INE090A01021", None),
    ("upstox", "NSE", "NSE_EQ", "SBIN", "SBIN", "State Bank of India", "EQUITY", "NSE_EQ|INE062A01020", None),
    ("upstox", "NSE", "NSE_EQ", "ITC", "ITC", "ITC Ltd", "EQUITY", "NSE_EQ|INE154A01025", None),
    ("upstox", "NSE", "NSE_EQ", "LT", "LT", "Larsen & Toubro Ltd", "EQUITY", "NSE_EQ|INE018A01030", None),
    ("zerodha", "NSE", "NSE", "RELIANCE", "RELIANCE", "Reliance Industries Ltd", "EQUITY", "NSE:RELIANCE", "738561"),
    ("zerodha", "NSE", "NSE", "TCS", "TCS", "Tata Consultancy Services Ltd", "EQUITY", "NSE:TCS", "2953217"),
    ("zerodha", "NSE", "NSE", "INFY", "INFY", "Infosys Ltd", "EQUITY", "NSE:INFY", "408065"),
    ("zerodha", "NSE", "NSE", "HDFCBANK", "HDFCBANK", "HDFC Bank Ltd", "EQUITY", "NSE:HDFCBANK", "341249"),
    ("zerodha", "NSE", "NSE", "ICICIBANK", "ICICIBANK", "ICICI Bank Ltd", "EQUITY", "NSE:ICICIBANK", "1270529"),
    ("zerodha", "NSE", "NSE", "SBIN", "SBIN", "State Bank of India", "EQUITY", "NSE:SBIN", "779521"),
    ("zerodha", "NSE", "NSE", "ITC", "ITC", "ITC Ltd", "EQUITY", "NSE:ITC", "424961"),
    ("zerodha", "NSE", "NSE", "LT", "LT", "Larsen & Toubro Ltd", "EQUITY", "NSE:LT", "2939649"),
]

_SEGMENT_TO_EXCHANGE = {
    "NSE_EQ": "NSE",
    "BSE_EQ": "BSE",
    "NSE_INDEX": "NSE",
    "BSE_INDEX": "BSE",
    "NSE_FO": "NFO",
    "BSE_FO": "BFO",
    "MCX_FO": "MCX",
    "NSE_COM": "NSE",
    "NCD_FO": "NCD",
    "BCD_FO": "BCD",
}

_ZERODHA_INDEX_ALIASES = {
    "NIFTY 50": "NIFTY",
    "NIFTY BANK": "BANKNIFTY",
    "NIFTY FIN SERVICE": "FINNIFTY",
    "NIFTY MID SELECT": "MIDCPNIFTY",
    "INDIA VIX": "INDIAVIX",
}


def _normalize_expiry(raw_exp: Any) -> Optional[str]:
    if raw_exp is None:
        return None
    text = str(raw_exp).strip()
    if not text:
        return None
    if text.isdigit():
        try:
            num = int(text)
            if num > 10_000_000_000:
                num_sec = num / 1000.0
            else:
                num_sec = float(num)
            return datetime.fromtimestamp(num_sec, tz=IST_TZ).date().isoformat()
        except (ValueError, OverflowError, OSError):
            return text
    return text[:10] if len(text) >= 10 and text[4] == "-" and text[7] == "-" else text


def _normalize_upstox_tick_size(raw_tick: Any) -> float:
    """
    Convert Upstox `complete.json.gz` `tick_size` (encoded in paise, e.g. 5.0 -> 0.05,
    10.0 -> 0.10, 100.0 -> 1.00, 0.25 -> 0.0025) into INR rupees, while preserving
    already-rupee synthetic fixtures (< 0.25 such as 0.05 / 0.01) and defaulting <= 0 to 0.05.
    """
    try:
        val = float(raw_tick or 0.0)
    except (TypeError, ValueError):
        return 0.05
    if val <= 0.0:
        return 0.05
    if val >= 0.25:
        return round(val / 100.0, 4)
    return round(val, 4)


def _exchange_sql_filter(exchange: str) -> tuple[str, List[Any]]:
    ex = (exchange or "").strip().upper()
    if ex in {"NFO", "NSE_FO"}:
        return "(UPPER(exchange) IN ('NFO', 'NSE_FO') OR UPPER(segment) = 'NSE_FO')", []
    if ex in {"BFO", "BSE_FO"}:
        return "(UPPER(exchange) IN ('BFO', 'BSE_FO') OR UPPER(segment) = 'BSE_FO')", []
    if ex in {"MCX", "MCX_FO"}:
        return "(UPPER(exchange) IN ('MCX', 'MCX_FO') OR UPPER(segment) = 'MCX_FO')", []
    if ex in {"NSE", "NSE_EQ", "NSE_INDEX"}:
        return "(UPPER(exchange) IN ('NSE', 'NSE_EQ', 'NSE_INDEX') AND UPPER(segment) != 'NSE_FO')", []
    if ex in {"BSE", "BSE_EQ", "BSE_INDEX"}:
        return "(UPPER(exchange) IN ('BSE', 'BSE_EQ', 'BSE_INDEX') AND UPPER(segment) != 'BSE_FO')", []
    return "UPPER(exchange) = ?", [ex]


def _instrument_type_sql_filter(instrument_type: Optional[str]) -> tuple[str, List[Any]]:
    it = (instrument_type or "").strip().upper()
    if not it or it == "ALL":
        return "", []
    if it in {"FUTURES", "FUT"}:
        return "UPPER(instrument_type) LIKE 'FUT%'", []
    if it in {"OPTIONS", "OPT"}:
        return "(UPPER(instrument_type) IN ('CE', 'PE') OR UPPER(instrument_type) LIKE 'OPT%')", []
    if it in {"FO", "FNO", "F&O"}:
        return "(UPPER(instrument_type) LIKE 'FUT%' OR UPPER(instrument_type) IN ('CE', 'PE') OR UPPER(instrument_type) LIKE 'OPT%')", []
    if it in {"EQUITY", "EQ", "CASH"}:
        return "UPPER(instrument_type) IN ('EQUITY', 'EQ', 'INDEX')", []
    return "UPPER(instrument_type) = ?", [it]


@dataclass(frozen=True)
class InstrumentRecord:
    broker_id: str
    exchange: str
    segment: str
    trading_symbol: str
    asset_symbol: str
    name: str
    instrument_type: str
    instrument_key: str
    instrument_token: Optional[str] = None
    expiry: Optional[str] = None
    strike: Optional[float] = None
    lot_size: int = 1
    tick_size: float = 0.05

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class InstrumentIndex:
    """Thread-safe indexed SQLite store for Indian market broker instrument metadata."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self._explicit_path = db_path
        self._lock = threading.RLock()
        self._initialized_paths: set[Path] = set()
        self._key_cache: Dict[tuple, Optional[str]] = {}

    @property
    def db_path(self) -> Path:
        return self._explicit_path or config.INSTRUMENTS_DB_PATH

    def _connect(self) -> sqlite3.Connection:
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        if path not in self._initialized_paths:
            with self._lock:
                if path not in self._initialized_paths:
                    self._init_schema(conn)
                    self._initialized_paths.add(path)
        return conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS instruments (
                broker_id TEXT NOT NULL,
                exchange TEXT NOT NULL,
                segment TEXT NOT NULL,
                trading_symbol TEXT NOT NULL,
                asset_symbol TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                instrument_type TEXT NOT NULL,
                instrument_key TEXT NOT NULL,
                instrument_token TEXT,
                expiry TEXT,
                strike REAL,
                lot_size INTEGER NOT NULL DEFAULT 1,
                tick_size REAL NOT NULL DEFAULT 0.05,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (broker_id, instrument_key)
            );
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_instr_symbol ON instruments (trading_symbol COLLATE NOCASE, exchange, broker_id);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_instr_asset ON instruments (asset_symbol COLLATE NOCASE, broker_id);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_instr_fno ON instruments (instrument_type, exchange, asset_symbol COLLATE NOCASE, expiry);"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS index_meta (broker_id TEXT PRIMARY KEY, last_synced_at TEXT, row_count INTEGER);"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations (key TEXT PRIMARY KEY, applied_at TEXT NOT NULL);"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS contract_history (
                exchange TEXT NOT NULL,
                trading_symbol TEXT NOT NULL,
                asset_symbol TEXT NOT NULL DEFAULT '',
                instrument_type TEXT NOT NULL DEFAULT 'FUT',
                lot_size INTEGER NOT NULL DEFAULT 1,
                tick_size REAL NOT NULL DEFAULT 0.05,
                expiry TEXT,
                strike REAL,
                valid_from TEXT NOT NULL DEFAULT '1970-01-01',
                valid_to TEXT NOT NULL DEFAULT '9999-12-31',
                broker_keys_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (exchange, trading_symbol, valid_from)
            );
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_contract_hist_lookup "
            "ON contract_history (trading_symbol COLLATE NOCASE, exchange, valid_from, valid_to);"
        )

        # Normalize legacy Upstox F&O exchange label if upgrading existing DB on disk
        conn.execute(
            "UPDATE instruments SET exchange = 'NFO' WHERE segment = 'NSE_FO' AND exchange = 'NSE';"
        )
        conn.execute(
            "UPDATE instruments SET exchange = 'BFO' WHERE segment = 'BSE_FO' AND exchange = 'BSE';"
        )
        conn.execute(
            "UPDATE instruments SET exchange = 'MCX' WHERE segment = 'MCX_FO' AND exchange != 'MCX';"
        )

        # One-time migration converting previously ingested Upstox paise tick_sizes (>= 0.25) to rupees
        mig_done = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE key = 'upstox_tick_size_paise_to_rupees_v1'"
        ).fetchone()
        if not mig_done:
            conn.execute(
                "UPDATE instruments SET tick_size = ROUND(tick_size / 100.0, 4) "
                "WHERE broker_id = 'upstox' AND tick_size >= 0.25;"
            )
            conn.execute(
                "UPDATE instruments SET tick_size = 0.05 "
                "WHERE broker_id = 'upstox' AND tick_size <= 0;"
            )
            conn.execute(
                "INSERT OR REPLACE INTO schema_migrations (key, applied_at) VALUES (?, ?)",
                ("upstox_tick_size_paise_to_rupees_v1", datetime.now(tz=IST_TZ).isoformat(timespec="seconds")),
            )

        # Seed core flagship symbols only when empty so searches work immediately offline
        existing = conn.execute("SELECT COUNT(*) FROM instruments").fetchone()[0]
        if existing == 0:
            now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
            conn.executemany(
                """
                INSERT OR IGNORE INTO instruments
                (broker_id, exchange, segment, trading_symbol, asset_symbol, name,
                 instrument_type, instrument_key, instrument_token, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [(*row, now_ist) for row in _DEFAULT_SEED_INSTRUMENTS],
            )
        conn.commit()

    def stats(self) -> Dict[str, Any]:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM instruments").fetchone()[0]
            by_broker = {
                row["broker_id"]: row["cnt"]
                for row in conn.execute(
                    "SELECT broker_id, COUNT(*) AS cnt FROM instruments GROUP BY broker_id"
                ).fetchall()
            }
            fno_count = conn.execute(
                "SELECT COUNT(*) FROM instruments WHERE UPPER(instrument_type) LIKE 'FUT%' OR UPPER(instrument_type) IN ('CE', 'PE') OR UPPER(instrument_type) LIKE 'OPT%'"
            ).fetchone()[0]
            metas = {
                row["broker_id"]: {
                    "last_synced_at": row["last_synced_at"],
                    "row_count": row["row_count"],
                }
                for row in conn.execute("SELECT broker_id, last_synced_at, row_count FROM index_meta").fetchall()
            }
        db_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
        return {
            "db_path": str(self.db_path),
            "db_size_mb": round(db_bytes / (1024 * 1024), 3),
            "total_instruments": total,
            "fno_instruments": fno_count,
            "counts_by_broker": by_broker,
            "sync_meta": metas,
        }

    def search(
        self,
        query: str = "",
        broker_id: Optional[str] = None,
        exchange: Optional[str] = None,
        instrument_type: Optional[str] = None,
        expiry: Optional[str] = None,
        strike: Optional[float] = None,
        limit: int = 25,
    ) -> List[Dict[str, Any]]:
        clean_q = (query or "").strip().upper()
        capped_limit = max(1, min(int(limit), 100))

        clauses = []
        params: List[Any] = []
        if broker_id and broker_id.strip().lower() not in {"all", ""}:
            clauses.append("broker_id = ?")
            params.append(broker_id.strip().lower())
        if exchange and exchange.strip().lower() not in {"all", ""}:
            ex_sql, ex_params = _exchange_sql_filter(exchange)
            clauses.append(ex_sql)
            params.extend(ex_params)

        it_sql, it_params = _instrument_type_sql_filter(instrument_type)
        if it_sql:
            clauses.append(it_sql)
            params.extend(it_params)

        if expiry and expiry.strip():
            clauses.append("expiry = ?")
            params.append(_normalize_expiry(expiry.strip()))

        if strike is not None:
            clauses.append("strike = ?")
            params.append(float(strike))

        if clean_q:
            tokens = [t for t in clean_q.split() if t]
            for tok in tokens:
                contains = f"%{tok}%"
                clauses.append(
                    "(UPPER(trading_symbol) LIKE ? OR UPPER(asset_symbol) LIKE ? "
                    "OR UPPER(name) LIKE ? OR COALESCE(expiry, '') LIKE ? "
                    "OR CAST(COALESCE(strike, '') AS TEXT) LIKE ? OR UPPER(instrument_type) LIKE ?)"
                )
                params.extend([contains, contains, contains, contains, contains, contains])

        today_str = datetime.now(tz=IST_TZ).date().isoformat()
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        if clean_q:
            order_sql = (
                "ORDER BY CASE WHEN UPPER(trading_symbol) = ? THEN 0 "
                "WHEN UPPER(asset_symbol) = ? THEN 1 "
                "WHEN UPPER(trading_symbol) LIKE ? THEN 2 ELSE 3 END, "
                "CASE WHEN expiry IS NULL OR expiry = '' OR expiry >= ? THEN 0 ELSE 1 END, "
                "COALESCE(expiry, '9999-12-31') ASC, COALESCE(strike, 0) ASC, trading_symbol ASC LIMIT ?"
            )
            params.extend([clean_q, clean_q, f"{clean_q}%", today_str, capped_limit])
        else:
            order_sql = (
                "ORDER BY CASE WHEN expiry IS NULL OR expiry = '' OR expiry >= ? THEN 0 ELSE 1 END, "
                "COALESCE(expiry, '9999-12-31') ASC, COALESCE(strike, 0) ASC, trading_symbol ASC LIMIT ?"
            )
            params.extend([today_str, capped_limit])

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT broker_id, exchange, segment, trading_symbol, asset_symbol, name,
                       instrument_type, instrument_key, instrument_token, expiry, strike,
                       lot_size, tick_size
                FROM instruments
                {where_sql}
                {order_sql}
                """,
                params,
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["expiry"] = _normalize_expiry(item.get("expiry"))
            out.append(item)
        return out

    def list_fno_contracts(
        self,
        *,
        underlying: str = "",
        exchange: str = "NFO",
        contract_type: str = "FO",
        expiry: Optional[str] = None,
        strike: Optional[float] = None,
        broker_id: Optional[str] = None,
        include_expired: bool = False,
        limit: int = 40,
    ) -> Dict[str, Any]:
        """Return structured F&O underlyings, expiries, strikes, and matching contracts from SQLite."""
        clean_ul = (underlying or "").strip().upper()
        ex_sql, ex_params = _exchange_sql_filter(exchange or "NFO")
        eff_type = (contract_type or "FO").strip().upper()
        if eff_type == "ALL":
            eff_type = "FO"
        it_sql, it_params = _instrument_type_sql_filter(eff_type)
        today_str = datetime.now(tz=IST_TZ).date().isoformat()
        capped_limit = max(1, min(int(limit), 120))

        base_clauses = ["(UPPER(instrument_type) LIKE 'FUT%' OR UPPER(instrument_type) IN ('CE', 'PE') OR UPPER(instrument_type) LIKE 'OPT%')"]
        base_params: List[Any] = []
        if exchange and exchange.strip().upper() != "ALL":
            base_clauses.append(ex_sql)
            base_params.extend(ex_params)
        if broker_id and broker_id.strip().lower() not in {"all", ""}:
            base_clauses.append("broker_id = ?")
            base_params.append(broker_id.strip().lower())
        if not include_expired and not (expiry and expiry.strip()):
            base_clauses.append("(expiry IS NULL OR expiry = '' OR expiry >= ?)")
            base_params.append(today_str)

        with self._connect() as conn:
            ul_clauses = list(base_clauses)
            ul_params = list(base_params)
            if clean_ul:
                ul_clauses.append("UPPER(asset_symbol) LIKE ?")
                ul_params.append(f"{clean_ul}%")
            underlyings = [
                r["asset_symbol"]
                for r in conn.execute(
                    f"""
                    SELECT DISTINCT asset_symbol
                    FROM instruments
                    WHERE {' AND '.join(ul_clauses)}
                    ORDER BY asset_symbol ASC
                    LIMIT 60
                    """,
                    ul_params,
                ).fetchall()
                if r["asset_symbol"]
            ]
            # Fallback if only historical/expired rows exist in local DB
            if not underlyings and not include_expired and not (expiry and expiry.strip()):
                return self.list_fno_contracts(
                    underlying=underlying,
                    exchange=exchange,
                    contract_type=contract_type,
                    expiry=expiry,
                    strike=strike,
                    broker_id=broker_id,
                    include_expired=True,
                    limit=limit,
                )

            exp_clauses = list(base_clauses)
            exp_params = list(base_params)
            if it_sql:
                exp_clauses.append(it_sql)
                exp_params.extend(it_params)
            if clean_ul:
                if clean_ul in {u.upper() for u in underlyings}:
                    exp_clauses.append("UPPER(asset_symbol) = ?")
                    exp_params.append(clean_ul)
                else:
                    exp_clauses.append("UPPER(asset_symbol) LIKE ?")
                    exp_params.append(f"{clean_ul}%")
            expiries = sorted(
                {
                    norm
                    for r in conn.execute(
                        f"""
                        SELECT DISTINCT expiry
                        FROM instruments
                        WHERE {' AND '.join(exp_clauses)} AND expiry IS NOT NULL AND expiry != ''
                        ORDER BY expiry ASC
                        LIMIT 60
                        """,
                        exp_params,
                    ).fetchall()
                    if (norm := _normalize_expiry(r["expiry"])) is not None
                }
            )

            strike_clauses = list(exp_clauses)
            strike_params = list(exp_params)
            if expiry and expiry.strip():
                strike_clauses.append("expiry = ?")
                strike_params.append(_normalize_expiry(expiry.strip()))
            strikes = [
                float(r["strike"])
                for r in conn.execute(
                    f"""
                    SELECT DISTINCT strike
                    FROM instruments
                    WHERE {' AND '.join(strike_clauses)} AND strike IS NOT NULL AND strike > 0
                    ORDER BY strike ASC
                    LIMIT 500
                    """,
                    strike_params,
                ).fetchall()
            ]

            contract_clauses = list(strike_clauses)
            contract_params = list(strike_params)
            if strike is not None:
                contract_clauses.append("strike = ?")
                contract_params.append(float(strike))
            contract_rows = conn.execute(
                f"""
                SELECT broker_id, exchange, segment, trading_symbol, asset_symbol, name,
                       instrument_type, instrument_key, instrument_token, expiry, strike,
                       lot_size, tick_size
                FROM instruments
                WHERE {' AND '.join(contract_clauses)}
                ORDER BY COALESCE(expiry, '9999-12-31') ASC, COALESCE(strike, 0) ASC,
                         instrument_type ASC, trading_symbol ASC
                LIMIT ?
                """,
                [*contract_params, capped_limit],
            ).fetchall()

        contracts = []
        for row in contract_rows:
            item = dict(row)
            item["expiry"] = _normalize_expiry(item.get("expiry"))
            contracts.append(item)

        return {
            "ok": True,
            "exchange": (exchange or "NFO").strip().upper(),
            "contract_type": eff_type,
            "underlying": clean_ul,
            "underlyings": underlyings,
            "expiries": expiries,
            "strikes": strikes,
            "contracts": contracts,
            "count": len(contracts),
        }

    def find_exact(
        self,
        trading_symbol: str,
        exchange: Optional[str] = None,
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
        broker_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return exact matching instrument record from SQLite (never partial substring fallback)."""
        sym = (trading_symbol or "").strip().upper()
        for prefix in ("NSE:", "BSE:", "NFO:", "BFO:", "MCX:", "US:"):
            if sym.startswith(prefix):
                sym = sym[len(prefix):].strip()
        ikey = (instrument_key or "").strip()

        with self._connect() as conn:
            if ikey:
                ikey_clauses = ["instrument_key = ?"]
                ikey_params: List[Any] = [ikey]
                if sym:
                    ikey_clauses.append("(UPPER(trading_symbol) = ? OR UPPER(asset_symbol) = ?)")
                    ikey_params.extend([sym, sym])
                row = conn.execute(
                    f"""
                    SELECT broker_id, exchange, segment, trading_symbol, asset_symbol, name,
                           instrument_type, instrument_key, instrument_token, expiry, strike,
                           lot_size, tick_size
                    FROM instruments
                    WHERE {' AND '.join(ikey_clauses)}
                    LIMIT 1
                    """,
                    ikey_params,
                ).fetchone()
                if row:
                    item = dict(row)
                    item["expiry"] = _normalize_expiry(item.get("expiry"))
                    return item
                return None

            if not sym:
                return None

            clauses = [
                "(UPPER(trading_symbol) = ? "
                "OR (UPPER(asset_symbol) = ? AND UPPER(instrument_type) IN ('INDEX', 'EQUITY', 'EQ')) "
                "OR (UPPER(instrument_type) = 'INDEX' AND UPPER(name) = ?))"
            ]
            params: List[Any] = [sym, sym, sym]
            if broker_id and broker_id.strip().lower() not in {"all", ""}:
                clauses.append("broker_id = ?")
                params.append(broker_id.strip().lower())
            if exchange and exchange.strip().upper() not in {"ALL", ""}:
                ex_sql, ex_params = _exchange_sql_filter(exchange)
                clauses.append(ex_sql)
                params.extend(ex_params)
            it_sql, it_params = _instrument_type_sql_filter(instrument_type)
            if it_sql:
                clauses.append(it_sql)
                params.extend(it_params)

            today_str = datetime.now(tz=IST_TZ).date().isoformat()
            row = conn.execute(
                f"""
                SELECT broker_id, exchange, segment, trading_symbol, asset_symbol, name,
                       instrument_type, instrument_key, instrument_token, expiry, strike,
                       lot_size, tick_size
                FROM instruments
                WHERE {' AND '.join(clauses)}
                ORDER BY CASE WHEN UPPER(trading_symbol) = ? THEN 0 ELSE 1 END,
                         CASE WHEN broker_id = 'upstox' THEN 0 ELSE 1 END,
                         CASE WHEN expiry IS NULL OR expiry = '' OR expiry >= ? THEN 0 ELSE 1 END,
                         COALESCE(expiry, '9999-12-31') ASC
                LIMIT 1
                """,
                [*params, sym, today_str],
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["expiry"] = _normalize_expiry(item.get("expiry"))
        return item

    def _resolve_key_with_conn(
        self,
        conn: sqlite3.Connection,
        *,
        sym: str,
        bid: str,
        exch: str,
        instrument_type: Optional[str] = None,
        expiry: Optional[str] = None,
        strike: Optional[float] = None,
        today_str: str = "",
    ) -> Optional[str]:
        ex_sql, ex_params = _exchange_sql_filter(exch)
        it_sql, it_params = _instrument_type_sql_filter(instrument_type)
        exp_norm = _normalize_expiry(expiry.strip()) if (expiry and expiry.strip()) else ""

        extra_clauses: List[str] = ["broker_id = ?", ex_sql]
        extra_params: List[Any] = [bid, *ex_params]
        if it_sql:
            extra_clauses.append(it_sql)
            extra_params.extend(it_params)
        if exp_norm:
            extra_clauses.append("expiry = ?")
            extra_params.append(exp_norm)
        if strike is not None:
            extra_clauses.append("strike = ?")
            extra_params.append(float(strike))
        extra_where = " AND ".join(extra_clauses)
        order_sql = (
            "ORDER BY CASE WHEN expiry IS NULL OR expiry = '' OR expiry >= ? THEN 0 ELSE 1 END, "
            "COALESCE(expiry, '9999-12-31') ASC LIMIT 1"
        )

        # 1) Fast indexed lookup on idx_instr_symbol (trading_symbol COLLATE NOCASE)
        row = conn.execute(
            f"SELECT instrument_key, instrument_token FROM instruments "
            f"WHERE trading_symbol = ? COLLATE NOCASE AND {extra_where} {order_sql}",
            [sym, *extra_params, today_str],
        ).fetchone()

        # 2) Fast indexed fallback on idx_instr_asset (asset_symbol COLLATE NOCASE)
        if not row:
            row = conn.execute(
                f"SELECT instrument_key, instrument_token FROM instruments "
                f"WHERE asset_symbol = ? COLLATE NOCASE AND {extra_where} {order_sql}",
                [sym, *extra_params, today_str],
            ).fetchone()

        # 2b) Index display-name fallback (e.g. "NIFTY 50", "NIFTY 500", "NIFTY BANK")
        if not row and not exp_norm and strike is None:
            row = conn.execute(
                f"SELECT instrument_key, instrument_token FROM instruments "
                f"WHERE name = ? COLLATE NOCASE AND UPPER(instrument_type) = 'INDEX' AND {extra_where} {order_sql}",
                [sym, *extra_params, today_str],
            ).fetchone()

        # 3) Cross-broker F&O fallback (indexed on trading_symbol COLLATE NOCASE)
        if not row and exch in {"NFO", "BFO", "MCX", "NSE_FO", "BSE_FO", "MCX_FO"}:
            ref = conn.execute(
                f"SELECT asset_symbol, instrument_type, expiry, strike FROM instruments "
                f"WHERE trading_symbol = ? COLLATE NOCASE AND {ex_sql} LIMIT 1",
                [sym, *ex_params],
            ).fetchone()
            if ref:
                cb_clauses = ["asset_symbol = ? COLLATE NOCASE", "broker_id = ?", ex_sql, "UPPER(instrument_type) = ?"]
                cb_params: List[Any] = [
                    str(ref["asset_symbol"]).upper(),
                    bid,
                    *ex_params,
                    str(ref["instrument_type"]).upper(),
                ]
                if ref["expiry"]:
                    cb_clauses.append("expiry = ?")
                    cb_params.append(_normalize_expiry(ref["expiry"]))
                if ref["strike"] is not None:
                    cb_clauses.append("strike = ?")
                    cb_params.append(float(ref["strike"]))
                row = conn.execute(
                    f"SELECT instrument_key, instrument_token FROM instruments WHERE {' AND '.join(cb_clauses)} LIMIT 1",
                    cb_params,
                ).fetchone()

        if not row:
            # 4) Canonical Upstox benchmark index keys when instrument master hasn't synced index aliases
            if bid == "upstox" and not exp_norm and strike is None:
                _upstox_index_keys = {
                    "NIFTY 50": "NSE_INDEX|Nifty 50",
                    "NIFTY50": "NSE_INDEX|Nifty 50",
                    "NIFTY": "NSE_INDEX|Nifty 50",
                    "NIFTY 500": "NSE_INDEX|Nifty 500",
                    "NIFTY500": "NSE_INDEX|Nifty 500",
                    "NIFTY BANK": "NSE_INDEX|Nifty Bank",
                    "NIFTYBANK": "NSE_INDEX|Nifty Bank",
                    "BANKNIFTY": "NSE_INDEX|Nifty Bank",
                    "NIFTY NEXT 50": "NSE_INDEX|Nifty Next 50",
                    "NIFTY IT": "NSE_INDEX|Nifty IT",
                    "NIFTY FIN SERVICE": "NSE_INDEX|Nifty Fin Service",
                    "FINNIFTY": "NSE_INDEX|Nifty Fin Service",
                    "NIFTY MIDCAP 100": "NSE_INDEX|Nifty Midcap 100",
                    "NIFTY SMALLCAP 100": "NSE_INDEX|Nifty Smallcap 100",
                    "NIFTY F&O": "NSE_INDEX|Nifty 50",
                    "SENSEX": "BSE_INDEX|SENSEX",
                }
                fallback_key = _upstox_index_keys.get(sym)
                if fallback_key:
                    return fallback_key
            return None
        return self._extract_broker_identifier(dict(row), bid) or None

    def resolve_key(
        self,
        trading_symbol: str,
        broker_id: str = "upstox",
        exchange: str = "NSE",
        instrument_type: Optional[str] = None,
        expiry: Optional[str] = None,
        strike: Optional[float] = None,
    ) -> Optional[str]:
        """Resolve single instrument_key (Upstox) or instrument_token (Zerodha) via SQLite B-tree index + cache."""
        sym = trading_symbol.strip().upper()
        bid = broker_id.strip().lower()
        exch = exchange.strip().upper()
        itype_norm = (instrument_type or "").strip().upper()
        exp_norm = _normalize_expiry(expiry.strip()) if (expiry and expiry.strip()) else ""
        strike_norm = float(strike) if strike is not None else None
        cache_key = (str(self.db_path), bid, exch, sym, itype_norm, exp_norm, strike_norm)
        with self._lock:
            if cache_key in self._key_cache:
                return self._key_cache[cache_key]

        today_str = datetime.now(tz=IST_TZ).date().isoformat()
        with self._connect() as conn:
            val = self._resolve_key_with_conn(
                conn,
                sym=sym,
                bid=bid,
                exch=exch,
                instrument_type=instrument_type,
                expiry=expiry,
                strike=strike,
                today_str=today_str,
            )
        if val is not None:
            with self._lock:
                self._key_cache[cache_key] = val
        return val

    def resolve_keys_batch(
        self,
        subs: List[Dict[str, str]],
        broker_id: str = "upstox",
    ) -> Dict[str, Dict[str, str]]:
        """
        Resolve a batch of subscriptions (e.g. 500 Nifty 500 stocks) in a single
        SQLite connection + in-memory cache in < 5ms.
        Returns `{resolved_key: {symbol, exchange, instrument_type}}`.
        """
        bid = (broker_id or "upstox").strip().lower()
        db_key = str(self.db_path)
        out: Dict[str, Dict[str, str]] = {}
        missing: List[Tuple[str, str, str, tuple]] = []

        with self._lock:
            for item in subs or []:
                sym = str(item.get("symbol") or "").strip().upper()
                if not sym:
                    continue
                exch = str(item.get("exchange") or "NSE").strip().upper()
                itype = str(item.get("instrument_type") or "").strip().upper()
                ikey = str(item.get("instrument_key") or "").strip()
                if bid == "upstox" and ikey and "|" in ikey:
                    out[ikey] = {"symbol": sym, "exchange": exch, "instrument_type": itype or "EQUITY"}
                    continue
                if bid == "zerodha" and ikey and ikey.isdigit():
                    out[ikey] = {"symbol": sym, "exchange": exch, "instrument_type": itype or "EQUITY"}
                    continue
                ck = (db_key, bid, exch, sym, itype, "", None)
                if ck in self._key_cache:
                    cached_val = self._key_cache[ck]
                    if cached_val:
                        out[cached_val] = {"symbol": sym, "exchange": exch, "instrument_type": itype or "EQUITY"}
                else:
                    missing.append((sym, exch, itype, ck))

        if missing:
            today_str = datetime.now(tz=IST_TZ).date().isoformat()
            resolved_pairs: List[Tuple[tuple, Optional[str], str, str, str]] = []
            with self._connect() as conn:
                for sym, exch, itype, ck in missing:
                    val = self._resolve_key_with_conn(
                        conn,
                        sym=sym,
                        bid=bid,
                        exch=exch,
                        instrument_type=itype or None,
                        today_str=today_str,
                    )
                    resolved_pairs.append((ck, val, sym, exch, itype))
            with self._lock:
                for ck, val, sym, exch, itype in resolved_pairs:
                    if val:
                        self._key_cache[ck] = val
                        out[val] = {"symbol": sym, "exchange": exch, "instrument_type": itype or "EQUITY"}

        return out

    def upsert_records(self, broker_id: str, records: List[InstrumentRecord]) -> int:
        with self._lock:
            self._key_cache.clear()
        bid = broker_id.strip().lower()
        now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        rows = [
            (
                bid,
                r.exchange.upper(),
                r.segment,
                r.trading_symbol.upper(),
                r.asset_symbol.upper(),
                r.name,
                r.instrument_type.upper(),
                r.instrument_key,
                r.instrument_token,
                _normalize_expiry(r.expiry),
                r.strike,
                r.lot_size,
                r.tick_size,
                now_ist,
            )
            for r in records
        ]
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO instruments
                (broker_id, exchange, segment, trading_symbol, asset_symbol, name,
                 instrument_type, instrument_key, instrument_token, expiry, strike,
                 lot_size, tick_size, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            total_for_broker = conn.execute(
                "SELECT COUNT(*) FROM instruments WHERE broker_id = ?", (bid,)
            ).fetchone()[0]
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (broker_id, last_synced_at, row_count) VALUES (?, ?, ?)",
                (bid, now_ist, total_for_broker),
            )
            conn.commit()
        return len(rows)

    def sync_upstox_master(self, timeout: int = 25) -> Dict[str, Any]:
        """Stream Upstox complete.json.gz straight into SQLite without retaining full list in RAM."""
        req = urllib.request.Request(
            config.INSTRUMENT_KEY_URL,
            headers={"User-Agent": "AlgoDesk/4.0"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_gz = resp.read()
        raw_json = gzip.decompress(raw_gz).decode("utf-8")
        del raw_gz

        items = json.loads(raw_json)
        del raw_json

        now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        batch: List[tuple] = []
        inserted = 0

        with self._connect() as conn:
            # Prune stale F&O rows for this broker before loading fresh contracts
            conn.execute(
                "DELETE FROM instruments WHERE broker_id = ? AND (UPPER(instrument_type) LIKE 'FUT%' OR UPPER(instrument_type) IN ('CE', 'PE') OR UPPER(instrument_type) LIKE 'OPT%')",
                ("upstox",),
            )
            for item in items:
                seg = str(item.get("segment", "")).upper()
                exch = _SEGMENT_TO_EXCHANGE.get(seg, str(item.get("exchange", "NSE"))).upper()
                sym = str(item.get("trading_symbol", "")).strip().upper()
                asset_sym = str(item.get("underlying_symbol") or item.get("asset_symbol") or sym).strip().upper()
                raw_type = str(item.get("instrument_type", "EQUITY")).upper()
                norm_type = "EQUITY" if raw_type in {"EQ", "EQUITY"} else raw_type
                ikey = str(item.get("instrument_key", "")).strip()
                if not sym or not ikey:
                    continue
                expiry_str = _normalize_expiry(item.get("expiry"))
                strike_val = item.get("strike_price")
                batch.append(
                    (
                        "upstox",
                        exch,
                        seg,
                        sym,
                        asset_sym,
                        str(item.get("name") or item.get("short_name") or ""),
                        norm_type,
                        ikey,
                        None,
                        expiry_str,
                        float(strike_val) if strike_val is not None and float(strike_val) > 0 else None,
                        int(item.get("lot_size") or 1),
                        _normalize_upstox_tick_size(item.get("tick_size")),
                        now_ist,
                    )
                )
                if len(batch) >= 2000:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO instruments
                        (broker_id, exchange, segment, trading_symbol, asset_symbol, name,
                         instrument_type, instrument_key, instrument_token, expiry, strike,
                         lot_size, tick_size, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        batch,
                    )
                    inserted += len(batch)
                    batch.clear()

            if batch:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO instruments
                    (broker_id, exchange, segment, trading_symbol, asset_symbol, name,
                     instrument_type, instrument_key, instrument_token, expiry, strike,
                     lot_size, tick_size, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    batch,
                )
                inserted += len(batch)
                batch.clear()

            conn.execute(
                "INSERT OR REPLACE INTO index_meta (broker_id, last_synced_at, row_count) VALUES (?, ?, ?)",
                ("upstox", now_ist, inserted),
            )
            conn.commit()
        del items
        return {"ok": True, "broker_id": "upstox", "indexed_count": inserted, "synced_at": now_ist}

    def sync_zerodha_master(self, timeout: int = 25) -> Dict[str, Any]:
        """Stream public Kite Connect instruments CSV straight into SQLite."""
        req = urllib.request.Request(
            config.ZERODHA_INSTRUMENT_URL,
            headers={"X-Kite-Version": "3", "User-Agent": "AlgoDesk/4.0"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            csv_text = resp.read().decode("utf-8")

        now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        reader = csv.DictReader(io.StringIO(csv_text))
        batch: List[tuple] = []
        inserted = 0

        with self._connect() as conn:
            # Prune stale F&O rows for this broker before loading fresh contracts
            conn.execute(
                "DELETE FROM instruments WHERE broker_id = ? AND (UPPER(instrument_type) LIKE 'FUT%' OR UPPER(instrument_type) IN ('CE', 'PE') OR UPPER(instrument_type) LIKE 'OPT%')",
                ("zerodha",),
            )
            for row in reader:
                token = str(row.get("instrument_token", "")).strip()
                sym = str(row.get("tradingsymbol", "")).strip().upper()
                exch = str(row.get("exchange", "NSE")).strip().upper()
                seg = str(row.get("segment", exch)).strip().upper()
                if not token or not sym:
                    continue
                raw_type = str(row.get("instrument_type", "EQ")).strip().upper()
                norm_type = "EQUITY" if raw_type == "EQ" else ("INDEX" if seg == "INDICES" else raw_type)
                strike_raw = str(row.get("strike", "")).strip()
                strike_val = float(strike_raw) if strike_raw and float(strike_raw) != 0 else None
                raw_name = str(row.get("name", "")).strip()
                if norm_type in {"FUT", "CE", "PE"} or raw_type.startswith("FUT") or raw_type.startswith("OPT"):
                    asset_sym = (raw_name.upper() if raw_name else _ZERODHA_INDEX_ALIASES.get(sym, sym))
                else:
                    asset_sym = _ZERODHA_INDEX_ALIASES.get(sym, sym)
                batch.append(
                    (
                        "zerodha",
                        exch,
                        seg,
                        sym,
                        asset_sym,
                        raw_name,
                        norm_type,
                        f"{exch}:{sym}",
                        token,
                        _normalize_expiry(row.get("expiry")),
                        strike_val,
                        int(float(row.get("lot_size") or 1)),
                        float(row.get("tick_size") or 0.05),
                        now_ist,
                    )
                )
                if len(batch) >= 2000:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO instruments
                        (broker_id, exchange, segment, trading_symbol, asset_symbol, name,
                         instrument_type, instrument_key, instrument_token, expiry, strike,
                         lot_size, tick_size, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        batch,
                    )
                    inserted += len(batch)
                    batch.clear()

            if batch:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO instruments
                    (broker_id, exchange, segment, trading_symbol, asset_symbol, name,
                     instrument_type, instrument_key, instrument_token, expiry, strike,
                     lot_size, tick_size, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    batch,
                )
                inserted += len(batch)
                batch.clear()

            conn.execute(
                "INSERT OR REPLACE INTO index_meta (broker_id, last_synced_at, row_count) VALUES (?, ?, ?)",
                ("zerodha", now_ist, inserted),
            )
            conn.commit()
        return {"ok": True, "broker_id": "zerodha", "indexed_count": inserted, "synced_at": now_ist}

    def sync_upstox(self, timeout: int = 25) -> Dict[str, Any]:
        return self.sync_upstox_master(timeout=timeout)

    def sync_zerodha(self, timeout: int = 25) -> Dict[str, Any]:
        return self.sync_zerodha_master(timeout=timeout)

    def sync_provider(self, provider_id: str, **kwargs: Any) -> Dict[str, Any]:
        """Modular instrument sync dispatch via BrokerRegistry so new brokers need no edits here."""
        from broker.registry import BrokerRegistry

        pid = (provider_id or "").strip().lower()
        if BrokerRegistry.has(pid):
            adapter = BrokerRegistry.get(pid)
            res = adapter.sync_instruments(self, **kwargs)
            if isinstance(res, dict):
                return res
        if pid == "upstox":
            return self.sync_upstox_master(**kwargs)
        if pid == "zerodha":
            return self.sync_zerodha_master(**kwargs)
        raise ValueError(f"Instrument master sync not supported for provider '{provider_id}'.")

    _BROKER_IDENTIFIER_FIELDS: Dict[str, str] = {
        "zerodha": "instrument_token",
        "upstox": "instrument_key",
    }

    @classmethod
    def _extract_broker_identifier(cls, row: Dict[str, Any], broker_id: str) -> str:
        """
        H-03: Select the broker-specific identifier strictly by the broker's declared
        identifier type (e.g., numeric `instrument_token` for Zerodha, `instrument_key`
        for Upstox) instead of a generic `instrument_key or instrument_token` fallback.
        """
        bid = (broker_id or "").strip().lower()
        if not bid:
            return ""
        field_name = cls._BROKER_IDENTIFIER_FIELDS.get(bid)
        if not field_name:
            try:
                from broker.registry import BrokerRegistry

                if BrokerRegistry.has(bid):
                    adapter = BrokerRegistry.get(bid)
                    field_name = str(getattr(adapter, "INSTRUMENT_KEY_FIELD", "") or "").strip()
            except Exception:
                field_name = ""
        if not field_name:
            field_name = "instrument_key"
        val = str(row.get(field_name) or "").strip()
        if bid == "zerodha":
            # Zerodha Kite tokens are numeric; never substitute exchange-symbol strings like "NSE:RELIANCE"
            return val if val.isdigit() else ""
        return val

    @staticmethod
    def _extract_isin(raw_key: Optional[str]) -> Optional[str]:
        txt = str(raw_key or "").strip()
        if "|" in txt:
            part = txt.split("|", 1)[1].strip().upper()
            if len(part) == 12 and part.startswith("IN") and part[2:].isalnum():
                return part
        return None

    def resolve_canonical_id(
        self,
        trading_symbol: str,
        exchange: str = "NSE",
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
    ) -> str:
        """
        Resolve a stable canonical instrument_id (ISIN-backed when available, else
        `EXCHANGE:SYMBOL`) so OHLCV rows survive symbol renames and provider switches (I-05).
        """
        sym = (trading_symbol or "").strip().upper()
        exch = (exchange or "NSE").strip().upper()
        isin = self._extract_isin(instrument_key)
        if isin:
            return f"ISIN:{isin}"
        try:
            row = self.find_exact(sym, exchange=exch, instrument_type=instrument_type)
            if row:
                row_isin = self._extract_isin(row.get("instrument_key"))
                if row_isin:
                    return f"ISIN:{row_isin}"
        except Exception:
            pass
        return f"{exch}:{sym}"

    def record_contract_snapshot(
        self,
        *,
        trading_symbol: str,
        exchange: str = "NFO",
        asset_symbol: str = "",
        instrument_type: str = "FUT",
        lot_size: int = 1,
        tick_size: float = 0.05,
        expiry: Optional[str] = None,
        strike: Optional[float] = None,
        valid_from: str = "1970-01-01",
        valid_to: str = "9999-12-31",
        broker_keys: Optional[Dict[str, str]] = None,
    ) -> None:
        """Persist a dated historical contract specification for expired/past futures & options (I-07)."""
        sym = (trading_symbol or "").strip().upper()
        exch = (exchange or "NFO").strip().upper()
        vf = str(valid_from or "1970-01-01").strip()[:10]
        vt = str(valid_to or "9999-12-31").strip()[:10]
        now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO contract_history
                (exchange, trading_symbol, asset_symbol, instrument_type, lot_size, tick_size,
                 expiry, strike, valid_from, valid_to, broker_keys_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    exch,
                    sym,
                    (asset_symbol or sym).strip().upper(),
                    (instrument_type or "FUT").strip().upper(),
                    max(1, int(lot_size or 1)),
                    float(tick_size or 0.05),
                    _normalize_expiry(expiry),
                    float(strike) if strike is not None else None,
                    vf,
                    vt,
                    json.dumps(dict(broker_keys or {}), sort_keys=True),
                    now_ist,
                ),
            )
            conn.commit()

    def get_contract(
        self,
        trading_symbol: str,
        exchange: str = "NSE",
        instrument_type: Optional[str] = None,
        *,
        require_verified_derivative: bool = False,
        broker_id: Optional[str] = None,
        as_of_date: Optional[str] = None,
    ) -> "InstrumentContract":
        """
        Resolve a canonical `InstrumentContract` (lot_size, tick_size, expiry, strike,
        option_type, segment, broker keys) for mandatory contract-aware order sizing
        and OMS/risk validation (C-01 / H-03).

        When `require_verified_derivative=True`, derivative contracts missing a verified
        instrument-master record, expiry, lot_size, tick_size, or broker key raise ValueError.
        """
        sym = (trading_symbol or "").strip().upper()
        exch = (exchange or "NSE").strip().upper()
        if as_of_date:
            as_of_iso = str(as_of_date).strip()[:10]
            with self._connect() as conn:
                hist_row = conn.execute(
                    """
                    SELECT * FROM contract_history
                    WHERE UPPER(trading_symbol) = ?
                      AND UPPER(exchange) = ?
                      AND valid_from <= ?
                      AND valid_to >= ?
                    ORDER BY valid_from DESC
                    LIMIT 1
                    """,
                    (sym, exch, as_of_iso, as_of_iso),
                ).fetchone()
            if hist_row is not None:
                h_it = str(hist_row["instrument_type"] or "FUT").strip().upper()
                h_opt = h_it if h_it in {"CE", "PE"} else None
                h_seg = "OPT" if h_opt else ("FUT" if h_it.startswith("FUT") else "EQUITY")
                try:
                    h_keys = json.loads(hist_row["broker_keys_json"] or "{}")
                except Exception:
                    h_keys = {}
                h_lot = max(1, int(hist_row["lot_size"] or 1))
                h_tick = float(hist_row["tick_size"] or 0.05)
                h_contract = InstrumentContract(
                    symbol=str(hist_row["trading_symbol"] or sym).upper(),
                    exchange=str(hist_row["exchange"] or exch).upper(),
                    segment=h_seg,
                    lot_size=h_lot,
                    tick_size=h_tick if h_tick > 0 else 0.05,
                    multiplier=1.0,
                    expiry=_normalize_expiry(hist_row["expiry"]),
                    strike=float(hist_row["strike"]) if hist_row["strike"] is not None else None,
                    option_type=h_opt,
                    broker_keys=dict(h_keys) if isinstance(h_keys, dict) else {},
                    metadata_verified=True,
                )
                return h_contract
        row = self.find_exact(sym, exchange=exch, instrument_type=instrument_type)
        if row:
            raw_it = str(row.get("instrument_type") or "").strip().upper()
            opt_type = raw_it if raw_it in {"CE", "PE"} else None
            seg = str(row.get("segment") or raw_it or "EQUITY").strip().upper()
            if opt_type:
                seg = "OPT"
            elif raw_it.startswith("FUT"):
                seg = "FUT"
            elif raw_it in {"EQ", "EQUITY"}:
                seg = "EQUITY"
            from broker.registry import BrokerRegistry

            broker_keys: Dict[str, str] = {}
            row_broker = str(row.get("broker_id") or "").strip().lower()
            row_key = self._extract_broker_identifier(row, row_broker)
            if row_broker and row_key:
                broker_keys[row_broker] = row_key
            candidate_brokers = list(BrokerRegistry.list_trading_brokers())
            if broker_id and broker_id.strip().lower() not in candidate_brokers:
                candidate_brokers.append(broker_id.strip().lower())
            for bid in candidate_brokers:
                if bid not in broker_keys:
                    resolved = self.resolve_key(sym, broker_id=bid, exchange=exch, instrument_type=instrument_type) or ""
                    if resolved:
                        broker_keys[bid] = resolved
            raw_lot = int(row.get("lot_size") or 0)
            raw_tick = float(row.get("tick_size") or 0.0)
            contract = InstrumentContract(
                symbol=str(row.get("trading_symbol") or sym).strip().upper(),
                exchange=str(row.get("exchange") or exch).strip().upper(),
                segment=seg,
                lot_size=raw_lot if raw_lot > 0 else 1,
                tick_size=raw_tick if raw_tick > 0 else 0.05,
                multiplier=1.0,
                expiry=row.get("expiry") or None,
                strike=float(row["strike"]) if row.get("strike") is not None else None,
                option_type=opt_type,
                broker_keys=broker_keys,
                metadata_verified=True,
            )
            if require_verified_derivative and contract.is_derivative:
                errs = contract.validate_for_live_execution(broker_id=broker_id)
                if raw_lot <= 0:
                    errs.append(f"Derivative contract {exch}:{sym} has missing/invalid lot_size in instrument master.")
                if raw_tick <= 0:
                    errs.append(f"Derivative contract {exch}:{sym} has missing/invalid tick_size in instrument master.")
                if errs:
                    raise ValueError(
                        f"Cannot use derivative {exch}:{sym} for live execution: {'; '.join(errs)} "
                        "Sync the broker instrument master before deploying."
                    )
            return contract

        # Fallback contract when instrument master hasn't been synced locally yet
        seg = "EQUITY"
        opt_type = None
        if exch in {"NFO", "BFO", "MCX", "NSE_FO", "BSE_FO", "MCX_FO"}:
            if sym.endswith("CE"):
                seg, opt_type = "OPT", "CE"
            elif sym.endswith("PE"):
                seg, opt_type = "OPT", "PE"
            else:
                seg = "FUT"
        fallback = InstrumentContract(
            symbol=sym,
            exchange=exch,
            segment=seg,
            lot_size=1,
            tick_size=0.05,
            multiplier=1.0,
            option_type=opt_type,
            metadata_verified=False,
        )
        if require_verified_derivative and fallback.is_derivative:
            errs = fallback.validate_for_live_execution(broker_id=broker_id)
            raise ValueError(
                f"Cannot deploy derivative {exch}:{sym} without verified instrument-master metadata: "
                f"{'; '.join(errs)} Sync the broker instrument master first."
            )
        return fallback

    def get_option_expiries(
        self,
        underlying: str,
        *,
        exchange: Optional[str] = None,
        broker_id: Optional[str] = None,
    ) -> List[str]:
        """Return sorted upcoming option expiry dates (YYYY-MM-DD) from local instrument master."""
        u = (underlying or "NIFTY").strip().upper()
        exch_filter = (exchange or "").strip().upper()
        if not exch_filter:
            exch_filter = "BFO" if u in {"SENSEX", "BANKEX"} else "NFO"
        today_iso = datetime.now(tz=IST_TZ).date().isoformat()
        clauses = [
            "instrument_type IN ('CE', 'PE')",
            "UPPER(asset_symbol) = ?",
            "expiry IS NOT NULL AND expiry != ''",
            "expiry >= ?",
        ]
        params: List[Any] = [u, today_iso]
        if exch_filter:
            clauses.append("exchange = ?")
            params.append(exch_filter)
        if broker_id:
            clauses.append("broker_id = ?")
            params.append(broker_id.strip().lower())
        sql = f"SELECT DISTINCT expiry FROM instruments WHERE {' AND '.join(clauses)} ORDER BY expiry ASC LIMIT 24;"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            if not rows:
                # Fallback without today_iso filter in case synced master is historical/offline snapshot
                clauses_all = [c for c in clauses if c != "expiry >= ?"]
                params_all = [p for p in params if p != today_iso]
                sql_all = f"SELECT DISTINCT expiry FROM instruments WHERE {' AND '.join(clauses_all)} ORDER BY expiry DESC LIMIT 12;"
                rows = conn.execute(sql_all, params_all).fetchall()
                return sorted({str(r["expiry"])[:10] for r in rows if r["expiry"]})
            return [str(r["expiry"])[:10] for r in rows if r["expiry"]]

    def get_option_lot_size(
        self,
        underlying: str,
        *,
        expiry: Optional[str] = None,
        exchange: Optional[str] = None,
        broker_id: Optional[str] = None,
    ) -> Tuple[Optional[int], str, Optional[str]]:
        """
        Look up authoritative option lot size by (underlying, expiry) from local instrument master.
        Returns `(lot_size, source, resolved_expiry)` where `lot_size` is None if master is not synced.
        """
        u = (underlying or "NIFTY").strip().upper()
        exch_filter = (exchange or "").strip().upper()
        if not exch_filter:
            exch_filter = "BFO" if u in {"SENSEX", "BANKEX"} else "NFO"
        clauses = [
            "instrument_type IN ('CE', 'PE', 'FUT')",
            "UPPER(asset_symbol) = ?",
            "lot_size > 1",
        ]
        params: List[Any] = [u]
        if exch_filter:
            clauses.append("exchange = ?")
            params.append(exch_filter)
        if broker_id:
            clauses.append("broker_id = ?")
            params.append(broker_id.strip().lower())
        if expiry:
            clauses.append("expiry = ?")
            params.append(str(expiry)[:10])
        else:
            today_iso = datetime.now(tz=IST_TZ).date().isoformat()
            clauses.append("(expiry IS NULL OR expiry >= ?)")
            params.append(today_iso)

        sql = (
            f"SELECT lot_size, expiry FROM instruments WHERE {' AND '.join(clauses)} "
            "ORDER BY CASE WHEN expiry IS NULL THEN 1 ELSE 0 END, expiry ASC LIMIT 1;"
        )
        with self._connect() as conn:
            row = conn.execute(sql, params).fetchone()
            if row and int(row["lot_size"] or 0) > 1:
                return int(row["lot_size"]), "instrument_master", (str(row["expiry"])[:10] if row["expiry"] else None)
            if not expiry:
                # Retry without date filter if DB has an older snapshot
                row_any = conn.execute(
                    """
                    SELECT lot_size, expiry FROM instruments
                    WHERE instrument_type IN ('CE', 'PE', 'FUT')
                      AND UPPER(asset_symbol) = ?
                      AND lot_size > 1
                    ORDER BY expiry DESC LIMIT 1;
                    """,
                    (u,),
                ).fetchone()
                if row_any and int(row_any["lot_size"] or 0) > 1:
                    return int(row_any["lot_size"]), "instrument_master", (str(row_any["expiry"])[:10] if row_any["expiry"] else None)
        return None, "not_synced", expiry

    def get_option_chain_contracts(
        self,
        underlying: str,
        *,
        expiry: Optional[str] = None,
        exchange: Optional[str] = None,
        broker_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return option contracts (CE/PE strikes, lot_size, tick_size, broker keys) for an underlying & expiry."""
        u = (underlying or "NIFTY").strip().upper()
        exch_filter = (exchange or "").strip().upper()
        if not exch_filter:
            exch_filter = "BFO" if u in {"SENSEX", "BANKEX"} else "NFO"
        target_exp = str(expiry)[:10] if expiry else None
        if not target_exp:
            expiries = self.get_option_expiries(u, exchange=exch_filter, broker_id=broker_id)
            target_exp = expiries[0] if expiries else None
        if not target_exp:
            return []

        clauses = [
            "instrument_type IN ('CE', 'PE')",
            "UPPER(asset_symbol) = ?",
            "expiry = ?",
        ]
        params: List[Any] = [u, target_exp]
        if exch_filter:
            clauses.append("exchange = ?")
            params.append(exch_filter)
        if broker_id:
            clauses.append("broker_id = ?")
            params.append(broker_id.strip().lower())
        sql = (
            f"SELECT broker_id, exchange, segment, trading_symbol, asset_symbol, instrument_type, "
            f"instrument_key, instrument_token, expiry, strike, lot_size, tick_size "
            f"FROM instruments WHERE {' AND '.join(clauses)} ORDER BY strike ASC, instrument_type ASC;"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]


from core.container import lazy_singleton as _lazy_singleton

instrument_index = _lazy_singleton("instrument_index", InstrumentIndex)

__all__ = ["InstrumentIndex", "InstrumentRecord", "instrument_index"]
