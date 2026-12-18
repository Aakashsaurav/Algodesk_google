"""
core/historical/storage/sqlite_parquet.py
=========================================
Hybrid SQLite + monthly Parquet OHLCV storage engine, catalog ledger, live 1m
bar upserts, snapshot/full record queries, and CSV export.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import sqlite3
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from broker.registry import resolve_default_data_provider
from config import IST_TZ, config
from core.calendar import is_exchange_holiday
from core.historical.adjustments.corporate_actions import (
    _normalize_adjustment_mode,
    default_adjustment_mode,
)
from core.historical.quality.checks import (
    VALID_TIMEFRAMES,
    _normalize_symbol,
    _parse_iso_date,
    normalize_timeframe,
    resample_ohlcv_rows,
    resolve_base_timeframe,
)

logger = logging.getLogger(__name__)

def _parquet_engine() -> Optional[Tuple[Any, Any, Any]]:
    """Return (pandas, pyarrow, pyarrow.parquet) if installed & hybrid mode active."""
    if config.OHLCV_STORAGE_MODE == "sqlite":
        return None
    try:
        import pandas as pd  # type: ignore
        import pyarrow as pa  # type: ignore
        import pyarrow.parquet as pq  # type: ignore

        return pd, pa, pq
    except ImportError:
        return None


class DefaultParquetIO:
    """Default Parquet I/O backed by pandas + pyarrow (Snappy compression)."""

    def available(self) -> bool:
        return _parquet_engine() is not None

    def read_rows(self, path: Path) -> List[Dict[str, Any]]:
        engine = _parquet_engine()
        if engine is None or not path.exists():
            return []
        _pd, _pa, pq = engine
        df = pq.read_table(path).to_pandas()
        if df.empty:
            return []
        return df.to_dict(orient="records")

    def write_rows(self, path: Path, rows: List[Dict[str, Any]]) -> None:
        engine = _parquet_engine()
        if engine is None:
            raise RuntimeError("Parquet engine (pandas/pyarrow) is not available.")
        pd, pa, pq = engine
        path.parent.mkdir(parents=True, exist_ok=True)
        df = pd.DataFrame(rows)
        df = df.drop_duplicates(subset=["ts_ist"], keep="last")
        df = df.sort_values("ts_ist").reset_index(drop=True)
        tmp_file = path.with_suffix(".tmp.parquet")
        table = pa.Table.from_pandas(df, preserve_index=False)
        pq.write_table(table, tmp_file, compression="snappy")
        os.replace(tmp_file, path)


def _month_keys_in_range(start_iso: Optional[str], end_iso: Optional[str]) -> Optional[List[str]]:
    if not start_iso or not end_iso:
        return None
    s_d = date.fromisoformat(start_iso[:10])
    e_d = date.fromisoformat(end_iso[:10])
    keys: List[str] = []
    y, m = s_d.year, s_d.month
    while (y, m) <= (e_d.year, e_d.month):
        keys.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1
    return keys


class HistoricalStorageMixin:
    """SQLite/Parquet storage, catalog management, live 1m bar persistence, and record queries."""

    def __init__(
        self,
        db_path: Optional[Path] = None,
        parquet_dir: Optional[Path] = None,
        parquet_io: Optional[Any] = None,
    ) -> None:
        self._explicit_path = db_path
        self._explicit_parquet_dir = parquet_dir
        self._parquet_io = parquet_io or DefaultParquetIO()
        self._lock = threading.RLock()
        self._initialized_paths: set[Path] = set()
        self._corp_actions_checked: Dict[Tuple[str, str], date] = {}

    @property
    def db_path(self) -> Path:
        return self._explicit_path or config.OHLCV_DB_PATH

    @property
    def parquet_dir(self) -> Path:
        if self._explicit_parquet_dir is not None:
            return self._explicit_parquet_dir
        if self._explicit_path is not None:
            return self._explicit_path.parent / "parquet"
        return config.PARQUET_DIR

    @staticmethod
    def _now_ist() -> datetime:
        import core.historical as _pkg

        return _pkg.datetime.now(tz=IST_TZ)

    @staticmethod
    def _daily_open_minute(exchange: str) -> int:
        clean_exch = (exchange or "NSE").strip().upper()
        return 9 * 60 if clean_exch in {"MCX", "MCX_FO"} else (9 * 60 + 15)

    @staticmethod
    def _daily_settlement_minute(exchange: str) -> int:
        clean_exch = (exchange or "NSE").strip().upper()
        # Allow NSE/BSE ~15 min after 15:30 close for official VWAP EOD close & volume finalization
        return (23 * 60 + 55) if clean_exch in {"MCX", "MCX_FO"} else (15 * 60 + 45)

    @staticmethod
    def _safe_token(value: str, fallback: str = "X") -> str:
        cleaned = "".join(ch if (ch.isalnum() or ch in {"_", "-", "."}) else "_" for ch in (value or "").strip())
        return cleaned or fallback

    def _legacy_parquet_file(self, symbol: str, exchange: str, timeframe: str) -> Path:
        safe_sym = self._safe_token(symbol.upper(), "SYM")
        safe_exch = self._safe_token(exchange.upper(), "NSE")
        safe_tf = self._safe_token(timeframe.lower(), "1day")
        return self.parquet_dir / safe_exch / safe_tf / f"{safe_sym}.parquet"

    def _resolve_instrument_id(
        self,
        symbol: str,
        exchange: str = "NSE",
        *,
        instrument_type: Optional[str] = None,
        instrument_key: Optional[str] = None,
    ) -> str:
        clean_sym = _normalize_symbol(symbol)
        clean_exch = (exchange or "NSE").strip().upper()
        try:
            from core.instruments import instrument_index

            return instrument_index.resolve_canonical_id(
                clean_sym,
                exchange=clean_exch,
                instrument_type=instrument_type,
                instrument_key=instrument_key,
            )
        except Exception:
            return f"{clean_exch}:{clean_sym}"

    def _parquet_file(
        self,
        symbol: str,
        exchange: str,
        timeframe: str,
        *,
        provider: Optional[str] = None,
        adjustment_mode: str = "raw",
        month_key: Optional[str] = None,
    ) -> Path:
        eff_prov = resolve_default_data_provider(provider)
        safe_prov = self._safe_token(eff_prov.lower(), "default")
        safe_adj = _normalize_adjustment_mode(adjustment_mode)
        safe_exch = self._safe_token(exchange.upper(), "NSE")
        safe_tf = self._safe_token(timeframe.lower(), "1day")
        safe_sym = self._safe_token(symbol.upper(), "SYM")
        if safe_tf == "1minute":
            mk = self._safe_token(month_key or "unknown", "unknown")
            return self.parquet_dir / safe_prov / safe_adj / safe_exch / "1minute" / safe_sym / f"{mk}.parquet"
        return self.parquet_dir / safe_prov / safe_adj / safe_exch / safe_tf / f"{safe_sym}.parquet"

    def _parquet_monthly_dir(
        self,
        symbol: str,
        exchange: str,
        *,
        provider: Optional[str] = None,
        adjustment_mode: str = "raw",
    ) -> Path:
        eff_prov = resolve_default_data_provider(provider)
        safe_prov = self._safe_token(eff_prov.lower(), "default")
        safe_adj = _normalize_adjustment_mode(adjustment_mode)
        safe_exch = self._safe_token(exchange.upper(), "NSE")
        safe_sym = self._safe_token(symbol.upper(), "SYM")
        return self.parquet_dir / safe_prov / safe_adj / safe_exch / "1minute" / safe_sym

    def _parquet_available(self) -> bool:
        try:
            return bool(self._parquet_io and self._parquet_io.available())
        except Exception:
            return False

    def storage_info(self) -> Dict[str, Any]:
        avail = self._parquet_available()
        p_dir = self.parquet_dir
        p_files = 0
        if p_dir.exists():
            p_files = sum(1 for _ in p_dir.rglob("*.parquet"))
        return {
            "configured_mode": config.OHLCV_STORAGE_MODE,
            "active_mode": "hybrid_parquet" if avail else "sqlite_fallback",
            "parquet_available": avail,
            "parquet_monthly_1m": True,
            "parquet_dir": str(p_dir),
            "parquet_files": p_files,
            "sqlite_ledger_path": str(self.db_path),
        }

    def _connect(self) -> sqlite3.Connection:
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=15.0)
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

        def _table_exists(name: str) -> bool:
            r = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (name,),
            ).fetchone()
            return r is not None

        def _pk_cols(name: str) -> List[str]:
            rows = conn.execute(f"PRAGMA table_info({name})").fetchall()
            ranked = sorted(
                ((int(r["pk"]), str(r["name"])) for r in rows if int(r["pk"] or 0) > 0),
                key=lambda x: x[0],
            )
            return [name for _, name in ranked]

        if _table_exists("candles") and _pk_cols("candles") != ["instrument_id", "provider", "timeframe", "ts_ist"]:
            conn.execute("DROP TABLE IF EXISTS _candles_legacy;")
            conn.execute("ALTER TABLE candles RENAME TO _candles_legacy;")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS candles (
                instrument_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                exchange TEXT NOT NULL,
                provider TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                ts_ist TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume INTEGER NOT NULL DEFAULT 0,
                oi INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL,
                PRIMARY KEY (instrument_id, provider, timeframe, ts_ist)
            );
            """
        )
        if _table_exists("_candles_legacy"):
            conn.execute(
                """
                INSERT OR REPLACE INTO candles
                (instrument_id, symbol, exchange, provider, timeframe, ts_ist, trade_date,
                 open, high, low, close, volume, oi, source)
                SELECT UPPER(exchange) || ':' || UPPER(symbol),
                       symbol,
                       exchange,
                       LOWER(COALESCE(NULLIF(TRIM(source), ''), 'default')),
                       timeframe,
                       ts_ist,
                       trade_date,
                       open, high, low, close, volume, oi, source
                FROM _candles_legacy;
                """
            )
            conn.execute("DROP TABLE _candles_legacy;")

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_candles_lookup ON candles (symbol, exchange, timeframe, trade_date);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_candles_inst ON candles (instrument_id, provider, timeframe, trade_date);"
        )

        if _table_exists("dataset_catalog") and _pk_cols("dataset_catalog") != ["instrument_id", "provider", "timeframe"]:
            conn.execute("DROP TABLE IF EXISTS _dataset_catalog_legacy;")
            conn.execute("ALTER TABLE dataset_catalog RENAME TO _dataset_catalog_legacy;")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dataset_catalog (
                instrument_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                exchange TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                row_count INTEGER NOT NULL DEFAULT 0,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                provider TEXT NOT NULL,
                storage_backend TEXT NOT NULL DEFAULT 'sqlite',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (instrument_id, provider, timeframe)
            );
            """
        )

        if _table_exists("download_coverage") and _pk_cols("download_coverage") != ["instrument_id", "provider", "timeframe", "covered_date"]:
            conn.execute("DROP TABLE IF EXISTS _download_coverage_legacy;")
            conn.execute("ALTER TABLE download_coverage RENAME TO _download_coverage_legacy;")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS download_coverage (
                instrument_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                exchange TEXT NOT NULL,
                provider TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                covered_date TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (instrument_id, provider, timeframe, covered_date)
            );
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_coverage_lookup ON download_coverage (symbol, exchange, timeframe, provider, covered_date);"
        )

        if _table_exists("_download_coverage_legacy"):
            if _table_exists("_dataset_catalog_legacy"):
                conn.execute(
                    """
                    INSERT OR REPLACE INTO download_coverage
                    (instrument_id, symbol, exchange, provider, timeframe, covered_date, status, updated_at)
                    SELECT UPPER(dc.exchange) || ':' || UPPER(dc.symbol),
                           dc.symbol,
                           dc.exchange,
                           LOWER(COALESCE((
                               SELECT NULLIF(TRIM(c.provider), '')
                               FROM _dataset_catalog_legacy c
                               WHERE c.symbol = dc.symbol AND c.exchange = dc.exchange AND c.timeframe = dc.timeframe
                               LIMIT 1
                           ), 'default')),
                           dc.timeframe,
                           dc.covered_date,
                           dc.status,
                           dc.updated_at
                    FROM _download_coverage_legacy dc;
                    """
                )
            else:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO download_coverage
                    (instrument_id, symbol, exchange, provider, timeframe, covered_date, status, updated_at)
                    SELECT UPPER(exchange) || ':' || UPPER(symbol),
                           symbol, exchange, 'default', timeframe, covered_date, status, updated_at
                    FROM _download_coverage_legacy;
                    """
                )
            conn.execute("DROP TABLE _download_coverage_legacy;")

        if _table_exists("_dataset_catalog_legacy"):
            conn.execute(
                """
                INSERT OR REPLACE INTO dataset_catalog
                (instrument_id, symbol, exchange, timeframe, row_count, start_date, end_date, provider, storage_backend, updated_at)
                SELECT UPPER(exchange) || ':' || UPPER(symbol),
                       symbol,
                       exchange,
                       timeframe,
                       row_count,
                       start_date,
                       end_date,
                       LOWER(COALESCE(NULLIF(TRIM(provider), ''), 'default')),
                       storage_backend,
                       updated_at
                FROM _dataset_catalog_legacy;
                """
            )
            conn.execute("DROP TABLE _dataset_catalog_legacy;")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS asset_data_history (
                instrument_id TEXT NOT NULL DEFAULT '',
                symbol TEXT NOT NULL,
                exchange TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                provider TEXT NOT NULL,
                adjustment_mode TEXT NOT NULL DEFAULT 'raw',
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                missing_dates_json TEXT NOT NULL DEFAULT '[]',
                verified_holidays_json TEXT NOT NULL DEFAULT '[]',
                parquet_months_json TEXT NOT NULL DEFAULT '[]',
                row_count INTEGER NOT NULL DEFAULT 0,
                storage_backend TEXT NOT NULL DEFAULT 'sqlite',
                last_synced_at TEXT NOT NULL,
                PRIMARY KEY (symbol, exchange, timeframe, provider, adjustment_mode)
            );
            """
        )
        adh_cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(asset_data_history)").fetchall()
        }
        if "instrument_id" not in adh_cols:
            conn.execute("ALTER TABLE asset_data_history ADD COLUMN instrument_id TEXT NOT NULL DEFAULT '';")
            conn.execute(
                "UPDATE asset_data_history SET instrument_id = UPPER(exchange) || ':' || UPPER(symbol) WHERE instrument_id = '';"
            )
        if "provider_adjusted" not in adh_cols:
            conn.execute("ALTER TABLE asset_data_history ADD COLUMN provider_adjusted INTEGER NOT NULL DEFAULT 0;")
            conn.execute(
                "UPDATE asset_data_history SET provider_adjusted = 1 "
                "WHERE LOWER(provider) IN ('upstox', 'zerodha', 'yfinance');"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_asset_history_lookup ON asset_data_history (symbol, exchange, timeframe);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_asset_history_inst ON asset_data_history (instrument_id, timeframe, provider);"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS corporate_actions (
                symbol TEXT NOT NULL,
                exchange TEXT NOT NULL,
                ex_date TEXT NOT NULL,
                action_type TEXT NOT NULL,
                ratio REAL NOT NULL DEFAULT 1.0,
                adjustment_factor REAL NOT NULL DEFAULT 1.0,
                dividend_amount REAL NOT NULL DEFAULT 0.0,
                purpose TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'manual',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (symbol, exchange, ex_date, action_type)
            );
            """
        )
        # Backwards-compatible migration for existing SQLite databases
        ca_cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(corporate_actions)").fetchall()
        }
        if "adjustment_factor" not in ca_cols:
            conn.execute("ALTER TABLE corporate_actions ADD COLUMN adjustment_factor REAL NOT NULL DEFAULT 1.0;")
        if "purpose" not in ca_cols:
            conn.execute("ALTER TABLE corporate_actions ADD COLUMN purpose TEXT NOT NULL DEFAULT '';")
        if "metadata_json" not in ca_cols:
            conn.execute("ALTER TABLE corporate_actions ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}';")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS corporate_action_sync_log (
                symbol TEXT NOT NULL,
                exchange TEXT NOT NULL,
                as_of_date TEXT NOT NULL,
                synced_from_date TEXT NOT NULL DEFAULT '',
                last_synced_at TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'nse_mcp',
                actions_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'ok',
                error TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (symbol, exchange)
            );
            """
        )
        ca_sync_cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(corporate_action_sync_log)").fetchall()
        }
        if "synced_from_date" not in ca_sync_cols:
            conn.execute(
                "ALTER TABLE corporate_action_sync_log ADD COLUMN synced_from_date TEXT NOT NULL DEFAULT '';"
            )

        # Reclassify any legacy `1day` rows that were written mid-session before EOD settlement
        # so subsequent runs automatically re-fetch the final settled EOD OHLCV & volume.
        conn.execute(
            """
            UPDATE download_coverage
            SET status = 'intraday_partial'
            WHERE timeframe = '1day'
              AND status = 'data'
              AND substr(updated_at, 1, 10) = covered_date
              AND substr(updated_at, 12, 5) >= '09:00'
              AND substr(updated_at, 12, 5) < (
                  CASE WHEN UPPER(exchange) IN ('MCX', 'MCX_FO') THEN '23:55' ELSE '15:45' END
              );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS candles_adjusted (
                instrument_id TEXT NOT NULL DEFAULT '',
                symbol TEXT NOT NULL,
                exchange TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                provider TEXT NOT NULL,
                adjustment_mode TEXT NOT NULL,
                ts_ist TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume INTEGER NOT NULL DEFAULT 0,
                oi INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL,
                PRIMARY KEY (symbol, exchange, timeframe, provider, adjustment_mode, ts_ist)
            );
            """
        )
        ca_adj_cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(candles_adjusted)").fetchall()
        }
        if "instrument_id" not in ca_adj_cols:
            conn.execute("ALTER TABLE candles_adjusted ADD COLUMN instrument_id TEXT NOT NULL DEFAULT '';")
            conn.execute(
                "UPDATE candles_adjusted SET instrument_id = UPPER(exchange) || ':' || UPPER(symbol) WHERE instrument_id = '';"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_candles_adj_lookup "
            "ON candles_adjusted (symbol, exchange, timeframe, provider, adjustment_mode, trade_date);"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                migration_id TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            );
            """
        )
        self._run_schema_migrations(conn)
        conn.commit()

    def _run_schema_migrations(self, conn: sqlite3.Connection) -> None:
        """Execute one-time idempotent data-repair migrations."""
        mig_id = "heal_double_adjusted_provider_cache_v1"
        row = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE migration_id = ?",
            (mig_id,),
        ).fetchone()
        if row is None:
            healed = self._migrate_heal_double_adjusted_caches(conn)
            if healed > 0:
                logger.warning(
                    "Migration %s purged %d corrupted provider-adjusted OHLCV cache(s) for clean re-sync.",
                    mig_id,
                    healed,
                )
            conn.execute(
                "INSERT OR REPLACE INTO schema_migrations (migration_id, applied_at) VALUES (?, ?)",
                (mig_id, self._now_ist().isoformat(timespec="seconds")),
            )

    def _migrate_heal_double_adjusted_caches(self, conn: sqlite3.Connection) -> int:
        """
        Detect and purge pre-fix double-adjusted (or unadjusted split cliff) caches in
        `candles_adjusted`, Parquet adjusted files, and `asset_data_history` for
        already-adjusted providers (upstox, zerodha, yfinance).
        Leaves clean caches (e.g., smooth 982 -> 973.4 series) and raw `candles` untouched.
        """
        prov_set = ("upstox", "zerodha", "yfinance")
        adj_set = ("split_adjusted", "total_return")
        candidates: Set[Tuple[str, str, str, str, str]] = set()

        for tbl in ("asset_data_history", "candles_adjusted"):
            rows = conn.execute(
                f"""
                SELECT DISTINCT UPPER(symbol) AS sym, UPPER(exchange) AS exch,
                       LOWER(timeframe) AS tf, LOWER(provider) AS prov,
                       LOWER(adjustment_mode) AS adj
                FROM {tbl}
                WHERE LOWER(provider) IN ('upstox', 'zerodha', 'yfinance')
                  AND LOWER(adjustment_mode) IN ('split_adjusted', 'total_return')
                """
            ).fetchall()
            for r in rows:
                candidates.add((str(r["sym"]), str(r["exch"]), str(r["tf"]), str(r["prov"]), str(r["adj"])))

        if not candidates:
            return 0

        ca_rows = conn.execute(
            """
            SELECT UPPER(symbol) AS sym, UPPER(exchange) AS exch, ex_date, ratio
            FROM corporate_actions
            WHERE LOWER(action_type) IN ('split', 'bonus') AND ratio > 1.05
            ORDER BY ex_date ASC
            """
        ).fetchall()
        actions_by_sym: Dict[Tuple[str, str], List[Tuple[str, float]]] = {}
        for r in ca_rows:
            actions_by_sym.setdefault((str(r["sym"]), str(r["exch"])), []).append(
                (str(r["ex_date"])[:10], float(r["ratio"]))
            )

        def _collapse_daily(raw_bar_rows: Iterable[Dict[str, Any]]) -> List[Tuple[str, float, float]]:
            by_d: Dict[str, List[float]] = {}
            for b in raw_bar_rows:
                td = str(b.get("trade_date") or b.get("ts_ist") or "")[:10]
                if not td:
                    continue
                c_val = float(b.get("close", 0.0) or 0.0)
                v_val = float(b.get("volume", 0.0) or 0.0)
                if td not in by_d:
                    by_d[td] = [c_val, v_val]
                else:
                    by_d[td][0] = c_val
                    by_d[td][1] += v_val
            return [(td, vals[0], vals[1]) for td, vals in sorted(by_d.items())]

        def _has_corrupted_jump(
            daily_bars: List[Tuple[str, float, float]],
            sym_actions: List[Tuple[str, float]],
        ) -> bool:
            if len(daily_bars) < 2:
                return False
            # 1) Check each recorded split/bonus ex_date against adjacent bars
            for ex_iso, ratio in sym_actions:
                try:
                    ex_d = date.fromisoformat(ex_iso)
                except ValueError:
                    continue
                for idx in range(1, len(daily_bars)):
                    td, c, v = daily_bars[idx]
                    if td < ex_iso:
                        continue
                    try:
                        bar_d = date.fromisoformat(td)
                    except ValueError:
                        break
                    if (bar_d - ex_d).days > 10:
                        break
                    _, pc, pv = daily_bars[idx - 1]
                    if pc <= 0 or c <= 0:
                        break
                    p_rat = c / pc
                    v_rat = (v / pv) if (pv > 0 and v > 0) else 0.0
                    # Double-adjusted jump UP (e.g. 491 -> 973.4 for 2x bonus)
                    if p_rat >= max(1.35, 0.70 * ratio) and abs(p_rat - ratio) / ratio <= 0.35:
                        return True
                    # Still-unadjusted split cliff DOWN (e.g. 1/ratio)
                    exp_unadj = 1.0 / ratio
                    if p_rat <= min(0.85, 1.35 * exp_unadj) and abs(p_rat - exp_unadj) / exp_unadj <= 0.30:
                        return True
                    # Inverse volume×price signature right on ex_date
                    if v_rat > 0 and 0.55 <= (p_rat * v_rat) <= 1.85:
                        if (p_rat >= 1.30 and v_rat <= 0.75) or (p_rat <= 0.75 and v_rat >= 1.30):
                            return True
                    break

            # 2) Fallback: scan all consecutive bars for extreme inverse volume×price discontinuity
            for idx in range(1, len(daily_bars)):
                _, pc, pv = daily_bars[idx - 1]
                _, c, v = daily_bars[idx]
                if pc <= 0 or c <= 0 or pv <= 0 or v <= 0:
                    continue
                p_rat = c / pc
                v_rat = v / pv
                turnover = p_rat * v_rat
                if 0.60 <= turnover <= 1.70:
                    if (p_rat >= 1.65 and v_rat <= 0.65) or (p_rat <= 0.60 and v_rat >= 1.50):
                        return True
            return False

        purged = 0
        parquet_avail = self._parquet_available()
        for sym, exch, tf, prov, adj in sorted(candidates):
            if prov not in prov_set or adj not in adj_set:
                continue
            sym_actions = actions_by_sym.get((sym, exch), [])
            corrupted = False

            if tf == "1minute":
                # Only scan windows around recorded split/bonus ex_dates to keep 1m migration fast
                for ex_iso, _ in sym_actions:
                    try:
                        ex_d = date.fromisoformat(ex_iso)
                    except ValueError:
                        continue
                    w_start = (ex_d - timedelta(days=10)).isoformat()
                    w_end = (ex_d + timedelta(days=10)).isoformat()
                    sql_rows = conn.execute(
                        """
                        SELECT trade_date, close, volume FROM candles_adjusted
                        WHERE symbol = ? AND exchange = ? AND timeframe = ? AND provider = ? AND adjustment_mode = ?
                          AND trade_date >= ? AND trade_date <= ?
                        ORDER BY ts_ist ASC
                        """,
                        (sym, exch, tf, prov, adj, w_start, w_end),
                    ).fetchall()
                    bar_dicts: List[Dict[str, Any]] = [dict(r) for r in sql_rows]
                    if not bar_dicts and parquet_avail:
                        m_dir = self._parquet_monthly_dir(sym, exch, provider=prov, adjustment_mode=adj)
                        if m_dir.exists():
                            for mk in _month_keys_in_range(w_start, w_end) or []:
                                mf = m_dir / f"{mk}.parquet"
                                if mf.exists():
                                    for r in self._parquet_io.read_rows(mf):
                                        td_s = str(r.get("trade_date") or "")[:10]
                                        if w_start <= td_s <= w_end:
                                            bar_dicts.append(r)
                    if _has_corrupted_jump(_collapse_daily(bar_dicts), sym_actions):
                        corrupted = True
                        break
            else:
                sql_rows = conn.execute(
                    """
                    SELECT trade_date, close, volume FROM candles_adjusted
                    WHERE symbol = ? AND exchange = ? AND timeframe = ? AND provider = ? AND adjustment_mode = ?
                    ORDER BY ts_ist ASC
                    """,
                    (sym, exch, tf, prov, adj),
                ).fetchall()
                bar_dicts = [dict(r) for r in sql_rows]
                if not bar_dicts and parquet_avail:
                    p_file = self._parquet_file(sym, exch, tf, provider=prov, adjustment_mode=adj)
                    if p_file.exists():
                        bar_dicts = self._parquet_io.read_rows(p_file)
                if _has_corrupted_jump(_collapse_daily(bar_dicts), sym_actions):
                    corrupted = True

            if not corrupted:
                continue

            conn.execute(
                "DELETE FROM candles_adjusted WHERE symbol = ? AND exchange = ? AND timeframe = ? AND provider = ? AND adjustment_mode = ?",
                (sym, exch, tf, prov, adj),
            )
            conn.execute(
                "DELETE FROM asset_data_history WHERE symbol = ? AND exchange = ? AND timeframe = ? AND provider = ? AND adjustment_mode = ?",
                (sym, exch, tf, prov, adj),
            )
            has_raw_sql = conn.execute(
                "SELECT 1 FROM candles WHERE symbol = ? AND exchange = ? AND timeframe = ? AND provider = ? LIMIT 1",
                (sym, exch, tf, prov),
            ).fetchone()
            has_other_hist = conn.execute(
                "SELECT 1 FROM asset_data_history WHERE symbol = ? AND exchange = ? AND timeframe = ? AND provider = ? LIMIT 1",
                (sym, exch, tf, prov),
            ).fetchone()
            if has_raw_sql is None and has_other_hist is None:
                conn.execute(
                    "DELETE FROM dataset_catalog WHERE symbol = ? AND exchange = ? AND timeframe = ? AND provider = ?",
                    (sym, exch, tf, prov),
                )

            if self.parquet_dir.exists():
                if tf == "1minute":
                    m_dir = self._parquet_monthly_dir(sym, exch, provider=prov, adjustment_mode=adj)
                    if m_dir.exists():
                        for pf in m_dir.glob("*.parquet"):
                            try:
                                pf.unlink()
                            except OSError:
                                pass
                else:
                    p_file = self._parquet_file(sym, exch, tf, provider=prov, adjustment_mode=adj)
                    if p_file.exists():
                        try:
                            p_file.unlink()
                        except OSError:
                            pass
            purged += 1

        return purged

    def _row_to_history_dict(self, row: sqlite3.Row) -> Dict[str, Any]:
        try:
            missing_dates = json.loads(row["missing_dates_json"] or "[]")
        except Exception:
            missing_dates = []
        try:
            verified_holidays = json.loads(row["verified_holidays_json"] or "[]")
        except Exception:
            verified_holidays = []
        try:
            parquet_months = json.loads(row["parquet_months_json"] or "[]")
        except Exception:
            parquet_months = []
        inst_id = ""
        try:
            inst_id = str(row["instrument_id"] or "")
        except Exception:
            inst_id = ""
        try:
            prov_adj = bool(int(row["provider_adjusted"] or 0))
        except Exception:
            prov_adj = False
        return {
            "instrument_id": inst_id or f"{row['exchange']}:{row['symbol']}",
            "symbol": str(row["symbol"]),
            "exchange": str(row["exchange"]),
            "timeframe": str(row["timeframe"]),
            "provider": str(row["provider"]),
            "adjustment_mode": str(row["adjustment_mode"]),
            "provider_adjusted": prov_adj,
            "start_date": str(row["start_date"]),
            "end_date": str(row["end_date"]),
            "missing_dates": list(missing_dates),
            "verified_holidays": list(verified_holidays),
            "parquet_months": list(parquet_months),
            "row_count": int(row["row_count"] or 0),
            "storage_backend": str(row["storage_backend"] or "sqlite"),
            "last_synced_at": str(row["last_synced_at"] or ""),
        }

    def get_asset_history(
        self,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        *,
        provider: Optional[str] = None,
        adjustment_mode: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Query the SQLite asset_data_history catalog for an individual asset/timeframe."""
        clean_sym = _normalize_symbol(symbol)
        clean_exch = (exchange or "NSE").strip().upper()
        base_tf = resolve_base_timeframe(timeframe)
        clauses = ["symbol = ?", "exchange = ?", "timeframe = ?"]
        params: List[Any] = [clean_sym, clean_exch, base_tf]
        if provider:
            clauses.append("provider = ?")
            params.append(provider.strip().lower())
        if adjustment_mode:
            clauses.append("adjustment_mode = ?")
            params.append(_normalize_adjustment_mode(adjustment_mode))
        where_sql = " AND ".join(clauses)
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT * FROM asset_data_history WHERE {where_sql} ORDER BY last_synced_at DESC LIMIT 1",
                params,
            ).fetchone()
        return self._row_to_history_dict(row) if row is not None else None

    def list_asset_history(
        self,
        *,
        symbol: Optional[str] = None,
        exchange: Optional[str] = None,
        timeframe: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return all rows from the SQLite asset_data_history catalog."""
        clauses: List[str] = []
        params: List[Any] = []
        if symbol:
            clauses.append("symbol = ?")
            params.append(_normalize_symbol(symbol))
        if exchange:
            clauses.append("exchange = ?")
            params.append(exchange.strip().upper())
        if timeframe:
            clauses.append("timeframe = ?")
            params.append(resolve_base_timeframe(timeframe))
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM asset_data_history {where_sql} ORDER BY last_synced_at DESC, symbol ASC",
                params,
            ).fetchall()
        return [self._row_to_history_dict(r) for r in rows]

    def _upsert_asset_history(
        self,
        conn: sqlite3.Connection,
        *,
        symbol: str,
        exchange: str,
        base_tf: str,
        provider: str,
        adjustment_mode: str,
        storage_backend: str,
        now_ist_str: str,
        observed_dates: Set[str],
        checked_start: date,
        checked_end: date,
        instrument_id: Optional[str] = None,
        parquet_months: Optional[List[str]] = None,
        row_count_override: Optional[int] = None,
        provider_adjusted: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Recompute and persist the authoritative SQLite asset_data_history row."""
        inst_id = instrument_id or self._resolve_instrument_id(symbol, exchange)
        existing = conn.execute(
            """
            SELECT * FROM asset_data_history
            WHERE symbol = ? AND exchange = ? AND timeframe = ? AND provider = ? AND adjustment_mode = ?
            """,
            (symbol, exchange, base_tf, provider, adjustment_mode),
        ).fetchone()

        # Gather all dates that actually have data in download_coverage for this instrument & provider
        cov_rows = conn.execute(
            """
            SELECT covered_date, status FROM download_coverage
            WHERE instrument_id = ? AND provider = ? AND timeframe = ?
            """,
            (inst_id, provider, base_tf),
        ).fetchall()
        data_dates: Set[str] = set(observed_dates)
        for r in cov_rows:
            if str(r["status"]) in {"data", "intraday_partial"}:
                data_dates.add(str(r["covered_date"]))

        data_span_candidates: List[str] = list(data_dates)
        if existing is not None:
            if existing["start_date"]:
                data_span_candidates.append(str(existing["start_date"]))
            if existing["end_date"]:
                data_span_candidates.append(str(existing["end_date"]))

        if data_span_candidates:
            span_start_str = min(data_span_candidates)
            span_end_str = max(max(data_span_candidates), checked_end.isoformat())
        else:
            span_start_str = checked_start.isoformat()
            span_end_str = checked_end.isoformat()

        span_start = date.fromisoformat(span_start_str[:10])
        span_end = date.fromisoformat(span_end_str[:10])

        missing_dates: List[str] = []
        verified_holidays: List[str] = []
        cur = span_start
        while cur <= span_end:
            if cur.weekday() < 5:
                d_iso = cur.isoformat()
                if is_exchange_holiday(cur, exchange):
                    verified_holidays.append(d_iso)
                elif d_iso not in data_dates:
                    missing_dates.append(d_iso)
            cur += timedelta(days=1)

        existing_months: Set[str] = set()
        if existing is not None:
            try:
                existing_months.update(json.loads(existing["parquet_months_json"] or "[]"))
            except Exception:
                pass
        if parquet_months:
            existing_months.update(parquet_months)
        sorted_months = sorted(existing_months)

        if row_count_override is not None:
            total_rows = int(row_count_override)
        elif existing is not None:
            total_rows = int(existing["row_count"] or 0)
        else:
            agg = conn.execute(
                "SELECT COUNT(*) AS cnt FROM candles WHERE instrument_id = ? AND provider = ? AND timeframe = ?",
                (inst_id, provider, base_tf),
            ).fetchone()
            total_rows = int(agg["cnt"] or 0) if agg else 0

        if provider_adjusted is not None:
            eff_prov_adj = 1 if provider_adjusted else 0
        elif existing is not None and "provider_adjusted" in existing.keys():
            eff_prov_adj = int(existing["provider_adjusted"] or 0)
        else:
            eff_prov_adj = 0

        conn.execute(
            """
            INSERT OR REPLACE INTO asset_data_history
            (instrument_id, symbol, exchange, timeframe, provider, adjustment_mode, provider_adjusted,
             start_date, end_date, missing_dates_json, verified_holidays_json, parquet_months_json,
             row_count, storage_backend, last_synced_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                inst_id,
                symbol,
                exchange,
                base_tf,
                provider,
                adjustment_mode,
                eff_prov_adj,
                span_start_str,
                span_end_str,
                json.dumps(missing_dates),
                json.dumps(verified_holidays),
                json.dumps(sorted_months),
                total_rows,
                storage_backend,
                now_ist_str,
            ),
        )
        return {
            "instrument_id": inst_id,
            "symbol": symbol,
            "exchange": exchange,
            "timeframe": base_tf,
            "provider": provider,
            "adjustment_mode": adjustment_mode,
            "provider_adjusted": bool(eff_prov_adj),
            "start_date": span_start_str,
            "end_date": span_end_str,
            "missing_dates": missing_dates,
            "verified_holidays": verified_holidays,
            "parquet_months": sorted_months,
            "row_count": total_rows,
            "storage_backend": storage_backend,
            "last_synced_at": now_ist_str,
        }

    def _has_unsettled_intraday_partial(
        self,
        *,
        symbol: str,
        exchange: str,
        base_tf: str,
        start_d: date,
        end_d: date,
        provider: Optional[str] = None,
        instrument_id: Optional[str] = None,
        refresh_today_intraday: bool = False,
    ) -> bool:
        """
        Return True if any cached `1day` row in `[start_d, end_d]` was saved as
        `intraday_partial` during active trading hours and is now eligible for an
        EOD settled refresh (either from a prior day or after today's market settlement).
        """
        if base_tf != "1day":
            return False
        inst_id = instrument_id or self._resolve_instrument_id(symbol, exchange)
        eff_prov = (provider or "").strip().lower()
        with self._connect() as conn:
            if eff_prov:
                rows = conn.execute(
                    """
                    SELECT covered_date FROM download_coverage
                    WHERE (instrument_id = ? OR (symbol = ? AND exchange = ?))
                      AND provider = ?
                      AND timeframe = '1day'
                      AND status = 'intraday_partial'
                      AND covered_date >= ? AND covered_date <= ?
                    """,
                    (inst_id, symbol, exchange, eff_prov, start_d.isoformat(), end_d.isoformat()),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT covered_date FROM download_coverage
                    WHERE (instrument_id = ? OR (symbol = ? AND exchange = ?))
                      AND timeframe = '1day'
                      AND status = 'intraday_partial'
                      AND covered_date >= ? AND covered_date <= ?
                    """,
                    (inst_id, symbol, exchange, start_d.isoformat(), end_d.isoformat()),
                ).fetchall()
        if not rows:
            return False
        now_ist_dt = self._now_ist()
        today_iso = now_ist_dt.date().isoformat()
        cur_min = now_ist_dt.hour * 60 + now_ist_dt.minute
        settle_min = self._daily_settlement_minute(exchange)
        for r in rows:
            cov_d = str(r["covered_date"] or "")
            if cov_d < today_iso:
                return True
            if cov_d == today_iso and (cur_min >= settle_min or refresh_today_intraday):
                return True
        return False

    def _get_covered_dates(
        self,
        symbol: str,
        exchange: str,
        timeframe: str,
        start_d: date,
        end_d: date,
        *,
        provider: Optional[str] = None,
        adjustment_mode: Optional[str] = None,
        instrument_id: Optional[str] = None,
    ) -> Set[date]:
        now_ist_dt = self._now_ist()
        today_ist = now_ist_dt.date()
        cur_min = now_ist_dt.hour * 60 + now_ist_dt.minute
        settle_min = self._daily_settlement_minute(exchange)
        eff_adj = str(adjustment_mode or "raw").strip().lower()
        eff_prov = (provider or "").strip().lower()
        inst_id = instrument_id or self._resolve_instrument_id(symbol, exchange)
        with self._connect() as conn:
            if eff_prov:
                rows = conn.execute(
                    """
                    SELECT covered_date, status FROM download_coverage
                    WHERE (instrument_id = ? OR (symbol = ? AND exchange = ?))
                      AND provider = ?
                      AND timeframe = ?
                      AND covered_date >= ? AND covered_date <= ?
                    """,
                    (inst_id, symbol, exchange, eff_prov, timeframe, start_d.isoformat(), end_d.isoformat()),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT covered_date, status FROM download_coverage
                    WHERE (instrument_id = ? OR (symbol = ? AND exchange = ?))
                      AND timeframe = ?
                      AND covered_date >= ? AND covered_date <= ?
                    """,
                    (inst_id, symbol, exchange, timeframe, start_d.isoformat(), end_d.isoformat()),
                ).fetchall()

        adj_present: Optional[Set[str]] = None
        if eff_adj != "raw":
            adj_base_rows, _ = self._read_raw_base_rows(
                clean_sym=symbol,
                clean_exch=exchange,
                base_tf=timeframe,
                from_iso=start_d.isoformat(),
                to_iso=end_d.isoformat(),
                provider=provider,
                adjustment_mode=eff_adj,
            )
            adj_present = {
                str(r.get("trade_date") or "")
                for r in adj_base_rows
                if r.get("trade_date")
            }

        covered: Set[date] = set()
        settled_partial_dates: Set[str] = set()
        for r in rows:
            try:
                d_val = date.fromisoformat(r["covered_date"])
                status = str(r["status"] or "")
                # Provider outages/missing dates MUST be retried, never treated as permanently covered.
                if status == "provider_missing":
                    continue
                if status == "intraday_partial":
                    if timeframe == "1day" and (d_val < today_ist or (d_val == today_ist and cur_min >= settle_min)):
                        settled_partial_dates.add(r["covered_date"])
                        continue
                if status in {"holiday", "exchange_holiday"}:
                    # Only skip verified exchange holidays (never freeze recent or non-holiday outages)
                    if d_val >= (today_ist - timedelta(days=1)):
                        continue
                    if not is_exchange_holiday(d_val, exchange):
                        continue
                    covered.add(d_val)
                    continue
                if status == "no_history":
                    covered.add(d_val)
                    continue
                if adj_present is not None and r["covered_date"] not in adj_present:
                    continue
                covered.add(d_val)
            except ValueError:
                pass
        if adj_present:
            for d_str in adj_present:
                if d_str in settled_partial_dates:
                    continue
                try:
                    covered.add(date.fromisoformat(d_str))
                except ValueError:
                    pass
        return covered

    # ── Provider Fetchers (single chunk HTTP) ─────────────────────────────


    def _check_history_catalog_covers_range(
        self,
        history: Optional[Dict[str, Any]],
        start_d: date,
        end_d: date,
        exchange: str,
    ) -> bool:
        """
        Return True if the SQLite `asset_data_history` row already guarantees full
        coverage of [start_d, end_d] with zero retryable missing dates inside the span.
        """
        if not history:
            return False
        h_start = str(history.get("start_date") or "")
        h_end = str(history.get("end_date") or "")
        if not h_start or not h_end:
            return False
        if h_start > start_d.isoformat() or h_end < end_d.isoformat():
            return False
        missing_set = set(history.get("missing_dates") or [])
        s_iso = start_d.isoformat()
        e_iso = end_d.isoformat()
        for m_d in missing_set:
            if s_iso <= m_d <= e_iso:
                return False
        return True


    def upsert_live_1m_bars(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        bars: List[Dict[str, Any]],
        provider: Optional[str] = None,
        mark_date_covered: bool = True,
    ) -> int:
        """
        Persist 1-minute OHLCV candles produced by the Nifty 500 login gap-backfill
        or real-time Broker WebSocket tick aggregator directly into the canonical
        monthly Parquet / SQLite store and update `dataset_catalog`, `download_coverage`,
        and `asset_data_history` with ZERO outbound API calls.
        """
        clean_sym = _normalize_symbol(symbol)
        if not clean_sym or not bars:
            return 0
        clean_exch = (exchange or "NSE").strip().upper()
        base_tf = "1minute"
        adj_mode = "raw"
        eff_provider = resolve_default_data_provider(provider)
        inst_id = self._resolve_instrument_id(clean_sym, clean_exch)
        now_ist_str = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")

        normalized: List[Dict[str, Any]] = []
        dates_with_data: Set[str] = set()
        for c in bars:
            ts_str = str(c.get("ts_ist") or "").strip()
            if not ts_str:
                continue
            td = str(c.get("trade_date") or ts_str[:10])[:10]
            dates_with_data.add(td)
            normalized.append(
                {
                    "ts_ist": ts_str,
                    "trade_date": td,
                    "open": float(c["open"]),
                    "high": float(c["high"]),
                    "low": float(c["low"]),
                    "close": float(c["close"]),
                    "volume": int(c.get("volume", 0) or 0),
                    "oi": int(c.get("oi", 0) or 0),
                    "source": eff_provider,
                }
            )
        if not normalized:
            return 0

        use_parquet = self._parquet_available()
        storage_backend = "parquet" if use_parquet else "sqlite"
        parquet_meta: Optional[Tuple[int, str, str]] = None
        touched_months: List[str] = []

        with self._lock, self._connect() as conn:
            if use_parquet:
                by_month: Dict[str, List[Dict[str, Any]]] = {}
                for rec in normalized:
                    mk = rec["trade_date"][:7]
                    by_month.setdefault(mk, []).append(rec)
                for mk, m_rows in sorted(by_month.items()):
                    p_file = self._parquet_file(
                        clean_sym,
                        clean_exch,
                        base_tf,
                        provider=eff_provider,
                        adjustment_mode=adj_mode,
                        month_key=mk,
                    )
                    existing_m = self._parquet_io.read_rows(p_file) if p_file.exists() else []
                    merged_by_ts: Dict[str, Dict[str, Any]] = {str(r["ts_ist"]): r for r in existing_m}
                    for r in m_rows:
                        merged_by_ts[str(r["ts_ist"])] = r
                    ordered_m = [merged_by_ts[k] for k in sorted(merged_by_ts.keys())]
                    self._parquet_io.write_rows(p_file, ordered_m)

                m_dir = self._parquet_monthly_dir(
                    clean_sym,
                    clean_exch,
                    provider=eff_provider,
                    adjustment_mode=adj_mode,
                )
                month_files = sorted(m_dir.glob("*.parquet")) if m_dir.exists() else []
                touched_months = [mf.stem for mf in month_files]
                total_cnt = 0
                first_td: Optional[str] = None
                last_td: Optional[str] = None
                for mf in month_files:
                    m_read = self._parquet_io.read_rows(mf)
                    total_cnt += len(m_read)
                    if m_read:
                        d0 = str(m_read[0]["trade_date"])
                        d1 = str(m_read[-1]["trade_date"])
                        if first_td is None or d0 < first_td:
                            first_td = d0
                        if last_td is None or d1 > last_td:
                            last_td = d1
                if total_cnt > 0 and first_td and last_td:
                    parquet_meta = (total_cnt, first_td, last_td)
            else:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO candles
                    (instrument_id, symbol, exchange, provider, timeframe, ts_ist, trade_date,
                     open, high, low, close, volume, oi, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            inst_id,
                            clean_sym,
                            clean_exch,
                            eff_provider,
                            base_tf,
                            c["ts_ist"],
                            c["trade_date"],
                            c["open"],
                            c["high"],
                            c["low"],
                            c["close"],
                            c["volume"],
                            c["oi"],
                            eff_provider,
                        )
                        for c in normalized
                    ],
                )
                agg_cat = conn.execute(
                    "SELECT COUNT(*) AS cnt, MIN(trade_date) AS s_d, MAX(trade_date) AS e_d "
                    "FROM candles WHERE instrument_id = ? AND provider = ? AND timeframe = ?",
                    (inst_id, eff_provider, base_tf),
                ).fetchone()
                if agg_cat and int(agg_cat["cnt"] or 0) > 0:
                    parquet_meta = (int(agg_cat["cnt"]), str(agg_cat["s_d"]), str(agg_cat["e_d"]))

            if parquet_meta is not None:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO dataset_catalog
                    (instrument_id, symbol, exchange, timeframe, row_count, start_date, end_date, provider, storage_backend, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        inst_id,
                        clean_sym,
                        clean_exch,
                        base_tf,
                        parquet_meta[0],
                        parquet_meta[1],
                        parquet_meta[2],
                        eff_provider,
                        storage_backend,
                        now_ist_str,
                    ),
                )

            if mark_date_covered and dates_with_data:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO download_coverage
                    (instrument_id, symbol, exchange, provider, timeframe, covered_date, status, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (inst_id, clean_sym, clean_exch, eff_provider, base_tf, d_iso, "data", now_ist_str)
                        for d_iso in sorted(dates_with_data)
                    ],
                )

            min_d = date.fromisoformat(min(dates_with_data))
            max_d = date.fromisoformat(max(dates_with_data))
            self._upsert_asset_history(
                conn,
                instrument_id=inst_id,
                symbol=clean_sym,
                exchange=clean_exch,
                base_tf=base_tf,
                provider=eff_provider,
                adjustment_mode=adj_mode,
                storage_backend=storage_backend,
                now_ist_str=now_ist_str,
                observed_dates=dates_with_data,
                checked_start=min_d,
                checked_end=max_d,
                parquet_months=touched_months,
                row_count_override=parquet_meta[0] if parquet_meta is not None else None,
            )
            conn.commit()
        return len(normalized)

    # ── Snapshot & Full Data Inspection (0 API calls) ─────────────────────

    def _read_raw_base_rows(
        self,
        *,
        clean_sym: str,
        clean_exch: str,
        base_tf: str,
        from_iso: Optional[str],
        to_iso: Optional[str],
        provider: Optional[str] = None,
        adjustment_mode: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], str]:
        """Read canonical base rows ('1minute' monthly Parquet or '1day' Parquet or SQLite)."""
        if self._parquet_available():
            # Resolve provider + adjustment_mode from explicit args or latest asset_data_history
            eff_prov = (provider or "").strip().lower()
            eff_adj = _normalize_adjustment_mode(adjustment_mode) if adjustment_mode else ""
            if not eff_prov or not eff_adj:
                hist = self.get_asset_history(clean_sym, clean_exch, base_tf)
                if hist:
                    eff_prov = eff_prov or str(hist.get("provider") or resolve_default_data_provider())
                    eff_adj = eff_adj or str(hist.get("adjustment_mode") or "raw")
                else:
                    eff_prov = eff_prov or resolve_default_data_provider()
                    eff_adj = eff_adj or "raw"

            if base_tf == "1minute":
                m_dir = self._parquet_monthly_dir(
                    clean_sym,
                    clean_exch,
                    provider=eff_prov,
                    adjustment_mode=eff_adj,
                )
                if m_dir.exists():
                    wanted_months = _month_keys_in_range(from_iso, to_iso)
                    month_files = sorted(m_dir.glob("*.parquet"))
                    if wanted_months is not None:
                        wanted_set = set(wanted_months)
                        month_files = [mf for mf in month_files if mf.stem in wanted_set]
                    collected: List[Dict[str, Any]] = []
                    for mf in month_files:
                        for row in self._parquet_io.read_rows(mf):
                            td = str(row.get("trade_date") or "")
                            if from_iso and td < from_iso:
                                continue
                            if to_iso and td > to_iso:
                                continue
                            collected.append(row)
                    if collected:
                        collected.sort(key=lambda r: str(r.get("ts_ist") or ""))
                        return collected, "parquet"
            else:
                p_file = self._parquet_file(
                    clean_sym,
                    clean_exch,
                    base_tf,
                    provider=eff_prov,
                    adjustment_mode=eff_adj,
                )
                if p_file.exists():
                    rows_p = [
                        r
                        for r in self._parquet_io.read_rows(p_file)
                        if (not from_iso or str(r.get("trade_date") or "") >= from_iso)
                        and (not to_iso or str(r.get("trade_date") or "") <= to_iso)
                    ]
                    rows_p.sort(key=lambda r: str(r.get("ts_ist") or ""))
                    return rows_p, "parquet"

            # Legacy single-file parquet fallback
            legacy_p = self._legacy_parquet_file(clean_sym, clean_exch, base_tf)
            if legacy_p.exists():
                rows_leg = [
                    r
                    for r in self._parquet_io.read_rows(legacy_p)
                    if (not from_iso or str(r.get("trade_date") or "") >= from_iso)
                    and (not to_iso or str(r.get("trade_date") or "") <= to_iso)
                ]
                rows_leg.sort(key=lambda r: str(r.get("ts_ist") or ""))
                return rows_leg, "parquet"

        # SQLite fallback: respect adjustment_mode isolation between raw (`candles`)
        # and adjusted (`candles_adjusted`) so switching modes never returns stale raw bars.
        eff_prov_sql = (provider or "").strip().lower()
        eff_adj_sql = _normalize_adjustment_mode(adjustment_mode) if adjustment_mode else ""
        if not eff_adj_sql or not eff_prov_sql:
            hist_sql = self.get_asset_history(clean_sym, clean_exch, base_tf, provider=eff_prov_sql or None)
            if hist_sql:
                eff_adj_sql = eff_adj_sql or str(hist_sql.get("adjustment_mode") or "raw")
                eff_prov_sql = eff_prov_sql or str(hist_sql.get("provider") or "")
            else:
                eff_adj_sql = eff_adj_sql or "raw"

        inst_id = self._resolve_instrument_id(clean_sym, clean_exch)
        if eff_adj_sql != "raw":
            adj_clauses = ["(instrument_id = ? OR (symbol = ? AND exchange = ?))", "timeframe = ?", "adjustment_mode = ?"]
            adj_params: List[Any] = [inst_id, clean_sym, clean_exch, base_tf, eff_adj_sql]
            if eff_prov_sql:
                adj_clauses.append("provider = ?")
                adj_params.append(eff_prov_sql)
            if from_iso:
                adj_clauses.append("trade_date >= ?")
                adj_params.append(from_iso)
            if to_iso:
                adj_clauses.append("trade_date <= ?")
                adj_params.append(to_iso)
            adj_where = " AND ".join(adj_clauses)
            with self._connect() as conn:
                adj_rows = [
                    dict(r)
                    for r in conn.execute(
                        f"SELECT ts_ist, trade_date, open, high, low, close, volume, oi, source "
                        f"FROM candles_adjusted WHERE {adj_where} ORDER BY ts_ist ASC",
                        adj_params,
                    ).fetchall()
                ]
            if adj_rows:
                return adj_rows, "sqlite"
            if adjustment_mode is not None:
                return [], "sqlite"

        clauses = ["(instrument_id = ? OR (symbol = ? AND exchange = ?))", "timeframe = ?"]
        params: List[Any] = [inst_id, clean_sym, clean_exch, base_tf]
        if eff_prov_sql:
            clauses.append("provider = ?")
            params.append(eff_prov_sql)
        if from_iso:
            clauses.append("trade_date >= ?")
            params.append(from_iso)
        if to_iso:
            clauses.append("trade_date <= ?")
            params.append(to_iso)
        where_sql = " AND ".join(clauses)
        with self._connect() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    f"SELECT ts_ist, trade_date, open, high, low, close, volume, oi, source "
                    f"FROM candles WHERE {where_sql} ORDER BY ts_ist ASC",
                    params,
                ).fetchall()
            ]
        return rows, "sqlite"

    def get_records(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        view: str = "snapshot",
        limit: Optional[int] = None,
        offset: int = 0,
        tail: bool = False,
        provider: Optional[str] = None,
        adjustment_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_sym = _normalize_symbol(symbol)
        clean_exch = (exchange or "NSE").strip().upper()
        tf = normalize_timeframe(timeframe)
        base_tf = resolve_base_timeframe(tf)
        mode = "full" if (view or "").strip().lower() == "full" else "snapshot"
        from_iso = _parse_iso_date(from_date).isoformat() if from_date else None
        to_iso = _parse_iso_date(to_date).isoformat() if to_date else None

        # Read canonical base timeframe (1minute or 1day) and strictly filter dates BEFORE resampling
        raw_rows, storage_backend = self._read_raw_base_rows(
            clean_sym=clean_sym,
            clean_exch=clean_exch,
            base_tf=base_tf,
            from_iso=from_iso,
            to_iso=to_iso,
            provider=provider,
            adjustment_mode=adjustment_mode,
        )

        # Fallback: if legacy pre-canonical rows exist stored directly under tf, read them too
        if not raw_rows and tf != base_tf:
            legacy_rows, legacy_backend = self._read_raw_base_rows(
                clean_sym=clean_sym,
                clean_exch=clean_exch,
                base_tf=tf,
                from_iso=from_iso,
                to_iso=to_iso,
                provider=provider,
                adjustment_mode=adjustment_mode,
            )
            if legacy_rows:
                raw_rows = legacy_rows
                storage_backend = legacy_backend
                resampled_rows = raw_rows
            else:
                resampled_rows = []
        else:
            resampled_rows = (
                resample_ohlcv_rows(raw_rows, tf, exchange=clean_exch)
                if tf != base_tf
                else raw_rows
            )

        # C-18 safeguard: daily bars must have at most one bar per trade_date (never accidental intraday bars)
        if tf == "1day" and len(resampled_rows) > 1:
            by_date: Dict[str, Dict[str, Any]] = {}
            for r in resampled_rows:
                dkey = str(r.get("trade_date") or str(r.get("ts_ist") or "")[:10])
                if dkey:
                    by_date[dkey] = r
            if len(by_date) != len(resampled_rows):
                resampled_rows = [by_date[k] for k in sorted(by_date.keys())]

        hist_meta = self.get_asset_history(
            clean_sym,
            clean_exch,
            base_tf,
            provider=provider,
            adjustment_mode=adjustment_mode,
        )
        resolved_adj_mode = (
            _normalize_adjustment_mode(adjustment_mode)
            if adjustment_mode
            else str((hist_meta or {}).get("adjustment_mode") or "raw")
        )

        total_rows = len(resampled_rows)
        if total_rows == 0:
            return {
                "symbol": clean_sym,
                "exchange": clean_exch,
                "timeframe": tf,
                "base_timeframe": base_tf,
                "resampled": tf != base_tf,
                "view_mode": mode,
                "adjustment_mode": resolved_adj_mode,
                "storage_backend": storage_backend,
                "data_source": str((hist_meta or {}).get("provider") or "none"),
                "is_synthetic": False,
                "latest_bar_date": None,
                "total_rows": 0,
                "returned_rows": 0,
                "is_truncated": False,
                "summary": {
                    "start_ts": None,
                    "end_ts": None,
                    "min_low": None,
                    "max_high": None,
                    "latest_close": None,
                    "change_pct": None,
                    "total_volume": 0,
                    "latest_oi": 0,
                },
                "rows": [],
            }

        first_open = float(resampled_rows[0]["open"])
        latest_close = float(resampled_rows[-1]["close"])
        latest_oi = int(resampled_rows[-1].get("oi", 0) or 0)
        min_low = min(float(r["low"]) for r in resampled_rows)
        max_high = max(float(r["high"]) for r in resampled_rows)
        total_vol = sum(int(r.get("volume", 0) or 0) for r in resampled_rows)
        change_pct = (
            round(((latest_close - first_open) / first_open) * 100.0, 2)
            if first_open != 0
            else None
        )

        if mode == "full":
            if limit is not None and limit > 0:
                if tail and int(offset) == 0:
                    rows_out = resampled_rows[-int(limit) :]
                else:
                    start_idx = max(0, int(offset))
                    rows_out = resampled_rows[start_idx : start_idx + int(limit)]
            else:
                rows_out = resampled_rows
        else:
            if total_rows <= 15:
                rows_out = resampled_rows
            else:
                head = resampled_rows[:5]
                tail_rows = resampled_rows[-10:]
                seen_ts = {r["ts_ist"] for r in head}
                rows_out = head + [r for r in tail_rows if r["ts_ist"] not in seen_ts]

        latest_source = str(
            resampled_rows[-1].get("source")
            or (hist_meta or {}).get("provider")
            or storage_backend
            or "local_cache"
        ).strip().lower()
        is_synthetic = any(tok in latest_source for tok in ("synthetic", "sample", "mock", "demo"))
        latest_bar_date = str(resampled_rows[-1].get("trade_date") or str(resampled_rows[-1].get("ts_ist") or "")[:10])

        return {
            "symbol": clean_sym,
            "exchange": clean_exch,
            "timeframe": tf,
            "base_timeframe": base_tf,
            "resampled": tf != base_tf,
            "view_mode": mode,
            "adjustment_mode": resolved_adj_mode,
            "storage_backend": storage_backend,
            "data_source": latest_source,
            "is_synthetic": is_synthetic,
            "latest_bar_date": latest_bar_date,
            "total_rows": total_rows,
            "returned_rows": len(rows_out),
            "is_truncated": len(rows_out) < total_rows,
            "summary": {
                "start_ts": str(resampled_rows[0]["ts_ist"]),
                "end_ts": str(resampled_rows[-1]["ts_ist"]),
                "min_low": round(min_low, 4),
                "max_high": round(max_high, 4),
                "latest_close": round(latest_close, 4),
                "change_pct": change_pct,
                "total_volume": total_vol,
                "latest_oi": latest_oi,
            },
            "rows": rows_out,
        }

    def list_catalog(self) -> List[Dict[str, Any]]:
        """List all locally stored datasets (Parquet + SQLite + asset_data_history) without network calls."""
        merged: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
        with self._connect() as conn:
            sqlite_rows = conn.execute(
                """
                SELECT instrument_id, symbol, exchange, timeframe, provider,
                       COUNT(*) AS row_count,
                       MIN(trade_date) AS start_date,
                       MAX(trade_date) AS end_date
                FROM candles
                GROUP BY instrument_id, provider, symbol, exchange, timeframe
                """
            ).fetchall()
            for r in sqlite_rows:
                item = dict(r)
                item["storage_backend"] = "sqlite"
                merged[(item["symbol"], item["exchange"], item["timeframe"], str(item.get("provider") or ""))] = item

            cat_rows = conn.execute(
                """
                SELECT instrument_id, symbol, exchange, timeframe, row_count, start_date, end_date, provider, storage_backend
                FROM dataset_catalog
                """
            ).fetchall()
            for r in cat_rows:
                item = dict(r)
                merged[(item["symbol"], item["exchange"], item["timeframe"], str(item.get("provider") or ""))] = item

            hist_rows = conn.execute(
                """
                SELECT * FROM asset_data_history ORDER BY last_synced_at ASC
                """
            ).fetchall()
            for r in hist_rows:
                h = self._row_to_history_dict(r)
                key = (h["symbol"], h["exchange"], h["timeframe"], str(h.get("provider") or ""))
                base = merged.get(key) or {
                    "instrument_id": h.get("instrument_id") or f"{h['exchange']}:{h['symbol']}",
                    "symbol": h["symbol"],
                    "exchange": h["exchange"],
                    "timeframe": h["timeframe"],
                    "row_count": h["row_count"],
                    "start_date": h["start_date"],
                    "end_date": h["end_date"],
                    "provider": h["provider"],
                    "storage_backend": h["storage_backend"],
                }
                base["adjustment_mode"] = h["adjustment_mode"]
                base["missing_dates"] = h["missing_dates"]
                base["missing_dates_count"] = len(h["missing_dates"])
                base["verified_holidays"] = h["verified_holidays"]
                base["parquet_months"] = h["parquet_months"]
                base["last_synced_at"] = h["last_synced_at"]
                merged[key] = base

        out = list(merged.values())
        out.sort(key=lambda d: (str(d.get("end_date") or ""), str(d.get("symbol") or "")), reverse=True)
        return out

    def list_cached_symbols(
        self,
        exchange: Optional[str] = None,
        timeframe: Optional[str] = None,
    ) -> List[str]:
        """Return unique cached symbols stored in either Parquet or SQLite."""
        ex_filter = (exchange or "").strip().upper()
        tf_filter = resolve_base_timeframe(timeframe) if timeframe else ""
        syms: Set[str] = set()
        for ds in self.list_catalog():
            if ex_filter and str(ds.get("exchange") or "").upper() != ex_filter:
                continue
            if tf_filter and str(ds.get("timeframe") or "").lower() != tf_filter:
                continue
            sym = str(ds.get("symbol") or "").strip().upper()
            if sym:
                syms.add(sym)
        return sorted(syms)


    def export_csv(
        self,
        *,
        symbol: str,
        exchange: str = "NSE",
        timeframe: str = "1day",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
    ) -> str:
        full_data = self.get_records(
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            from_date=from_date,
            to_date=to_date,
            view="full",
        )
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["ts_ist", "trade_date", "open", "high", "low", "close", "volume", "oi", "source"])
        for r in full_data["rows"]:
            writer.writerow(
                [r["ts_ist"], r["trade_date"], r["open"], r["high"], r["low"], r["close"], r["volume"], r["oi"], r["source"]]
            )
        return buf.getvalue()

