"""
screener/universes.py
=====================
Resolves market universes strictly from local NSE CSV files maintained by the
separate `screener.nse_universe_sync` module (`data/universes/*.csv`), SQLite
broker NFO master, local cached OHLCV symbols, or custom comma-separated input.

Zero hardcoded index constituent lists.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from config import IST_TZ, config
from core.historical import HistoricalDataManager, historical_data_manager
from core.instruments import InstrumentIndex, instrument_index
from screener.nse_universe_sync import (
    NSE_UNIVERSE_SOURCES,
    NseUniverseSync,
    nse_universe_sync,
)

NIFTYHISTORY_ARCHIVE_URL = "https://niftyhistory.in/api/archive"
NIFTYHISTORY_INDEX_MAP: Dict[str, str] = {
    "Nifty50": "NIFTY_50",
    "Nifty100": "NIFTY_100",
    "Nifty200": "NIFTY_200",
    "Nifty500": "NIFTY_500",
}
_UID_TO_NIFTYHISTORY: Dict[str, str] = {v: k for k, v in NIFTYHISTORY_INDEX_MAP.items()}


# Small convenience starter symbols ONLY when the user runs CUSTOM with empty input
DEFAULT_WATCHLIST: List[str] = [
    "RELIANCE",
    "TCS",
    "INFY",
    "HDFCBANK",
    "ICICIBANK",
    "SBIN",
    "BHARTIARTL",
    "ITC",
    "LT",
    "AXISBANK",
]


def _dedup_symbols(raw: List[str]) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()
    for item in raw:
        sym = str(item or "").strip().upper()
        if sym and sym not in seen:
            seen.add(sym)
            out.append(sym)
    return out


class UniverseResolver:
    """
    Resolves named equity/derivative universes dynamically from NSE CSVs, local DBs,
    and point-in-time historical universe snapshots (preventing survivorship bias).
    """

    def __init__(
        self,
        instr_idx: Optional[InstrumentIndex] = None,
        hist_mgr: Optional[HistoricalDataManager] = None,
        csv_sync: Optional[NseUniverseSync] = None,
        auto_sync_missing: bool = True,
        snapshots_db_path: Optional[Path] = None,
    ) -> None:
        self._instr = instr_idx or instrument_index
        self._hist = hist_mgr or historical_data_manager
        self._csv_sync = csv_sync or nse_universe_sync
        self._auto_sync_missing = bool(auto_sync_missing)
        self._explicit_snapshots_db = snapshots_db_path
        self._lock = threading.RLock()
        self._initialized_paths: set[Path] = set()

    @property
    def csv_sync(self) -> NseUniverseSync:
        return self._csv_sync

    @property
    def snapshots_db_path(self) -> Path:
        return self._explicit_snapshots_db or (config.SQLITE_DIR / "universes.db")

    def _connect_snapshots(self) -> sqlite3.Connection:
        path = self.snapshots_db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        if path not in self._initialized_paths:
            with self._lock:
                if path not in self._initialized_paths:
                    conn.execute("PRAGMA journal_mode=WAL;")
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS universe_snapshots (
                            universe_id TEXT NOT NULL,
                            effective_date TEXT NOT NULL,
                            symbols_json TEXT NOT NULL,
                            delisted_symbols_json TEXT NOT NULL DEFAULT '[]',
                            source TEXT NOT NULL DEFAULT 'manual',
                            notes TEXT NOT NULL DEFAULT '',
                            created_at_ist TEXT NOT NULL,
                            PRIMARY KEY (universe_id, effective_date)
                        );
                        """
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_universe_snap_lookup ON universe_snapshots (universe_id, effective_date DESC);"
                    )
                    conn.commit()
                    self._initialized_paths.add(path)
        return conn

    def save_universe_snapshot(
        self,
        universe_id: str,
        effective_date: str,
        symbols: List[str],
        *,
        delisted_symbols: Optional[List[str]] = None,
        source: str = "manual",
        notes: str = "",
    ) -> Dict[str, Any]:
        """Persist a point-in-time constituent snapshot for survivorship-free historical testing."""
        uid = (universe_id or "").strip().upper()
        if not uid:
            raise ValueError("universe_id is required.")
        eff_date = str(effective_date or "").strip()[:10]
        if len(eff_date) != 10:
            raise ValueError("effective_date must be in YYYY-MM-DD format.")
        datetime.strptime(eff_date, "%Y-%m-%d")
        clean_syms = _dedup_symbols(symbols)
        if not clean_syms:
            raise ValueError("At least one constituent symbol is required for a universe snapshot.")
        clean_delisted = _dedup_symbols(delisted_symbols or [])
        now_ist = datetime.now(tz=IST_TZ).isoformat(timespec="seconds")
        with self._connect_snapshots() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO universe_snapshots
                (universe_id, effective_date, symbols_json, delisted_symbols_json, source, notes, created_at_ist)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid,
                    eff_date,
                    json.dumps(clean_syms),
                    json.dumps(clean_delisted),
                    (source or "manual").strip(),
                    (notes or "").strip(),
                    now_ist,
                ),
            )
            conn.commit()
        return {
            "ok": True,
            "universe_id": uid,
            "effective_date": eff_date,
            "symbols": clean_syms,
            "symbol_count": len(clean_syms),
            "delisted_symbols": clean_delisted,
            "source": (source or "manual").strip(),
            "notes": (notes or "").strip(),
            "created_at_ist": now_ist,
        }

    def list_universe_snapshots(self, universe_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """List stored point-in-time universe snapshots."""
        with self._connect_snapshots() as conn:
            if universe_id:
                rows = conn.execute(
                    """
                    SELECT * FROM universe_snapshots
                    WHERE universe_id = ?
                    ORDER BY effective_date DESC
                    """,
                    (universe_id.strip().upper(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM universe_snapshots
                    ORDER BY universe_id ASC, effective_date DESC
                    """
                ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            syms = json.loads(r["symbols_json"] or "[]")
            delisted = json.loads(r["delisted_symbols_json"] or "[]")
            out.append(
                {
                    "universe_id": str(r["universe_id"]),
                    "effective_date": str(r["effective_date"]),
                    "symbols": syms,
                    "symbol_count": len(syms),
                    "delisted_symbols": delisted,
                    "source": str(r["source"] or "manual"),
                    "notes": str(r["notes"] or ""),
                    "created_at_ist": str(r["created_at_ist"] or ""),
                }
            )
        return out

    def resolve_universe_as_of(
        self,
        universe_id: str,
        as_of_date: str,
        *,
        custom_symbols: Optional[List[str]] = None,
        exchange: str = "NSE",
        timeframe: str = "1day",
    ) -> Dict[str, Any]:
        """
        Resolve universe constituents as of `as_of_date` (YYYY-MM-DD).
        Uses the latest persisted snapshot with `effective_date <= as_of_date`.
        If no point-in-time snapshot exists, falls back to the current constituent list
        and explicitly emits a `survivorship_warning`.
        """
        uid = (universe_id or "CUSTOM").strip().upper()
        as_of = str(as_of_date or "").strip()[:10]
        datetime.strptime(as_of, "%Y-%m-%d")
        extras = _dedup_symbols(custom_symbols or [])

        with self._connect_snapshots() as conn:
            row = conn.execute(
                """
                SELECT * FROM universe_snapshots
                WHERE universe_id = ? AND effective_date <= ?
                ORDER BY effective_date DESC
                LIMIT 1
                """,
                (uid, as_of),
            ).fetchone()

        if row is not None:
            snap_syms = json.loads(row["symbols_json"] or "[]")
            delisted = json.loads(row["delisted_symbols_json"] or "[]")
            syms = _dedup_symbols(snap_syms + extras)
            eff_date = str(row["effective_date"])
            return {
                "universe": uid,
                "label": f"{uid} (as of {eff_date}, {len(syms)})",
                "symbols": syms,
                "as_of_date": as_of,
                "effective_date": eff_date,
                "point_in_time": True,
                "survivorship_warning": None,
                "delisted_symbols": delisted,
                "source_note": f"Point-in-time snapshot ({eff_date}, source={row['source']})",
            }

        fallback = self.resolve(
            universe=uid,
            custom_symbols=custom_symbols,
            exchange=exchange,
            timeframe=timeframe,
        )
        fallback["as_of_date"] = as_of
        fallback["effective_date"] = None
        fallback["point_in_time"] = False
        fallback["delisted_symbols"] = []
        fallback["survivorship_warning"] = (
            f"No historical snapshot found for {uid} on or before {as_of}. "
            "Falling back to current constituent list, which may introduce survivorship bias."
        )
        return fallback

    def get_universe_schedule(
        self,
        universe_id: str,
        from_date: str,
        to_date: str,
    ) -> Dict[str, Any]:
        """
        Return the point-in-time constituent schedule covering `[from_date, to_date]`:
        - Includes the latest snapshot effective on or before `from_date` (baseline)
          plus every rebalance snapshot with `from_date < effective_date <= to_date`.
        - `point_in_time` is True iff a baseline snapshot with `effective_date <= from_date`
          exists in SQLite `universe_snapshots`.
        """
        uid = (universe_id or "CUSTOM").strip().upper()
        f_date = str(from_date or "").strip()[:10]
        t_date = str(to_date or "").strip()[:10]
        datetime.strptime(f_date, "%Y-%m-%d")
        datetime.strptime(t_date, "%Y-%m-%d")

        with self._connect_snapshots() as conn:
            base_row = conn.execute(
                """
                SELECT * FROM universe_snapshots
                WHERE universe_id = ? AND effective_date <= ?
                ORDER BY effective_date DESC
                LIMIT 1
                """,
                (uid, f_date),
            ).fetchone()
            in_range_rows = conn.execute(
                """
                SELECT * FROM universe_snapshots
                WHERE universe_id = ? AND effective_date > ? AND effective_date <= ?
                ORDER BY effective_date ASC
                """,
                (uid, f_date, t_date),
            ).fetchall()

        if base_row is None:
            return {
                "universe_id": uid,
                "from_date": f_date,
                "to_date": t_date,
                "point_in_time": False,
                "snapshots": [],
                "union_symbols": [],
                "rebalance_dates": [],
                "survivorship_warning": (
                    f"No point-in-time constituent snapshot found for {uid} on or before {f_date} (Survivor-Biased)."
                ),
            }

        snapshots: List[Dict[str, Any]] = []
        union_set: List[str] = []
        seen_union: set[str] = set()
        rebalance_dates: List[str] = []

        for idx_r, row in enumerate([base_row, *in_range_rows]):
            syms = _dedup_symbols(json.loads(row["symbols_json"] or "[]"))
            delisted = _dedup_symbols(json.loads(row["delisted_symbols_json"] or "[]"))
            eff_d = str(row["effective_date"])
            if idx_r > 0:
                rebalance_dates.append(eff_d)
            for s in syms:
                if s not in seen_union:
                    seen_union.add(s)
                    union_set.append(s)
            snapshots.append(
                {
                    "effective_date": eff_d,
                    "symbols": syms,
                    "symbol_count": len(syms),
                    "delisted_symbols": delisted,
                    "source": str(row["source"] or "manual"),
                }
            )

        return {
            "universe_id": uid,
            "from_date": f_date,
            "to_date": t_date,
            "point_in_time": True,
            "snapshots": snapshots,
            "union_symbols": union_set,
            "rebalance_dates": rebalance_dates,
            "survivorship_warning": None,
        }

    @staticmethod
    def _parse_symbol_csv_field(raw: Any) -> List[str]:
        if raw is None:
            return []
        if isinstance(raw, list):
            return _dedup_symbols([str(x) for x in raw])
        parts = re.split(r"[,;\n]+", str(raw))
        cleaned: List[str] = []
        for p in parts:
            sym = re.sub(r"\s+", "", p).strip().upper()
            # Ignore placeholders like "-", "NONE", "N/A"
            if sym and sym not in {"-", "NONE", "NA", "N/A", "NIL"}:
                cleaned.append(sym)
        return _dedup_symbols(cleaned)

    def sync_historical_snapshots_from_niftyhistory(
        self,
        *,
        indices: Optional[Sequence[str]] = None,
        current_constituents_override: Optional[Dict[str, List[str]]] = None,
        fetcher: Optional[Callable[[str], Dict[str, Any]]] = None,
        timeout_sec: float = 20.0,
    ) -> Dict[str, Any]:
        """
        Ingest historical NSE index constituent rebalance events from
        `https://niftyhistory.in/api/archive` and reconstruct point-in-time
        snapshots in SQLite `universe_snapshots`.

        - For `NIFTY_500`: the archive starts with the full 1998-01-08 inception
          list, so forward replay reconstructs every rebalance snapshot.
        - For `NIFTY_50`, `NIFTY_100`, `NIFTY_200`: walks backwards from the
          current NSE CSV constituent list (undoing inclusions, restoring
          exclusions) to reconstruct exact historical snapshots.
        """
        if fetcher is not None:
            payload = fetcher(NIFTYHISTORY_ARCHIVE_URL)
        else:
            req = urllib.request.Request(
                NIFTYHISTORY_ARCHIVE_URL,
                headers={"User-Agent": "AlgoDesk-UniverseSync/1.0", "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                payload = json.loads(resp.read().decode("utf-8"))

        events_raw = payload.get("events") if isinstance(payload, dict) else []
        if not isinstance(events_raw, list) or not events_raw:
            raise ValueError("Historical archive response contained no rebalance events.")

        wanted_uids: Optional[set[str]] = None
        if indices:
            wanted_uids = set()
            for idx_name in indices:
                clean = str(idx_name or "").strip()
                if clean in NIFTYHISTORY_INDEX_MAP:
                    wanted_uids.add(NIFTYHISTORY_INDEX_MAP[clean])
                else:
                    wanted_uids.add(clean.upper())

        by_uid: Dict[str, List[Dict[str, Any]]] = {}
        for ev in events_raw:
            if not isinstance(ev, dict):
                continue
            raw_idx = str(ev.get("index") or "").strip()
            uid = NIFTYHISTORY_INDEX_MAP.get(raw_idx) or raw_idx.upper()
            if uid not in _UID_TO_NIFTYHISTORY:
                continue
            if wanted_uids is not None and uid not in wanted_uids:
                continue
            ev_date = str(ev.get("date") or "").strip()[:10]
            if len(ev_date) != 10:
                continue
            try:
                datetime.strptime(ev_date, "%Y-%m-%d")
            except ValueError:
                continue
            by_uid.setdefault(uid, []).append(
                {
                    "date": ev_date,
                    "inclusions": self._parse_symbol_csv_field(ev.get("inclusions")),
                    "exclusions": self._parse_symbol_csv_field(ev.get("exclusions")),
                }
            )

        summary: Dict[str, Any] = {}
        total_snapshots_saved = 0
        overrides = {
            str(k).strip().upper(): _dedup_symbols(v)
            for k, v in (current_constituents_override or {}).items()
        }

        for uid, ev_list in sorted(by_uid.items()):
            # Merge multiple events on the same date if any
            merged_by_date: Dict[str, Dict[str, List[str]]] = {}
            for ev in ev_list:
                d = ev["date"]
                bucket = merged_by_date.setdefault(d, {"inclusions": [], "exclusions": []})
                bucket["inclusions"] = _dedup_symbols(bucket["inclusions"] + ev["inclusions"])
                bucket["exclusions"] = _dedup_symbols(bucket["exclusions"] + ev["exclusions"])

            ordered_dates = sorted(merged_by_date.keys())
            if not ordered_dates:
                continue

            first_ev = merged_by_date[ordered_dates[0]]
            is_inception_forward = (
                len(first_ev["inclusions"]) >= 40 and len(first_ev["exclusions"]) == 0
            )

            reconstructed: List[tuple[str, List[str], List[str], str]] = []
            if is_inception_forward:
                cur_set: List[str] = []
                delisted_seen: List[str] = []
                for d in ordered_dates:
                    ev = merged_by_date[d]
                    excl_set = set(ev["exclusions"])
                    cur_set = [s for s in cur_set if s not in excl_set]
                    cur_set = _dedup_symbols(cur_set + ev["inclusions"])
                    delisted_seen = _dedup_symbols(delisted_seen + ev["exclusions"])
                    if cur_set:
                        reconstructed.append(
                            (
                                d,
                                list(cur_set),
                                list(ev["exclusions"]),
                                f"niftyhistory.in forward replay (+{len(ev['inclusions'])}/-{len(ev['exclusions'])})",
                            )
                        )
            else:
                # Backward reconstruction from current constituent list
                cur_syms = overrides.get(uid)
                if not cur_syms:
                    cur_syms, _ = self._load_nse_csv_universe(uid)
                if not cur_syms:
                    summary[uid] = {
                        "ok": False,
                        "snapshots_saved": 0,
                        "error": f"Current constituent CSV for {uid} is missing; cannot backward-reconstruct.",
                    }
                    continue

                running = _dedup_symbols(cur_syms)
                # Walk newest -> oldest: at event date `d`, `running` is the POST-rebalance membership
                today_iso = datetime.now(tz=IST_TZ).date().isoformat()
                for d in reversed(ordered_dates):
                    ev = merged_by_date[d]
                    if d > today_iso:
                        # Future scheduled rebalance: only save if <= today, undo if already reflected? Skip future dates.
                        continue
                    reconstructed.append(
                        (
                            d,
                            list(running),
                            list(ev["exclusions"]),
                            f"niftyhistory.in backward replay (+{len(ev['inclusions'])}/-{len(ev['exclusions'])})",
                        )
                    )
                    # Undo event `d` to get membership immediately prior to `d`
                    incl_set = set(ev["inclusions"])
                    running = [s for s in running if s not in incl_set]
                    running = _dedup_symbols(running + ev["exclusions"])

                # Also persist pre-first-event baseline snapshot anchored back to index inception
                if running and ordered_dates:
                    first_past = next((d for d in ordered_dates if d <= today_iso), ordered_dates[0])
                    pre_d = min("1998-01-01", (date.fromisoformat(first_past) - timedelta(days=1)).isoformat())
                    reconstructed.append(
                        (
                            pre_d,
                            list(running),
                            [],
                            "niftyhistory.in pre-first-event baseline",
                        )
                    )
                reconstructed.sort(key=lambda item: item[0])

            saved_cnt = 0
            for eff_d, syms_at_d, excl_at_d, note_str in reconstructed:
                if not syms_at_d:
                    continue
                self.save_universe_snapshot(
                    uid,
                    eff_d,
                    syms_at_d,
                    delisted_symbols=excl_at_d,
                    source="niftyhistory.in",
                    notes=note_str,
                )
                saved_cnt += 1
            total_snapshots_saved += saved_cnt
            summary[uid] = {
                "ok": saved_cnt > 0,
                "snapshots_saved": saved_cnt,
                "earliest_date": reconstructed[0][0] if reconstructed else None,
                "latest_date": reconstructed[-1][0] if reconstructed else None,
                "latest_count": len(reconstructed[-1][1]) if reconstructed else 0,
            }

        return {
            "ok": total_snapshots_saved > 0,
            "source": NIFTYHISTORY_ARCHIVE_URL,
            "total_snapshots_saved": total_snapshots_saved,
            "universes": summary,
        }

    def _fno_underlyings_from_sqlite(self) -> List[str]:
        path = self._instr.db_path
        if not path.exists():
            return []
        try:
            with sqlite3.connect(str(path), timeout=5.0) as conn:
                rows = conn.execute(
                    """
                    SELECT DISTINCT UPPER(asset_symbol) AS sym
                    FROM instruments
                    WHERE (UPPER(exchange) IN ('NFO', 'NSE_FO') OR UPPER(segment) = 'NSE_FO')
                      AND asset_symbol IS NOT NULL
                      AND TRIM(asset_symbol) != ''
                      AND UPPER(asset_symbol) NOT IN ('NIFTY', 'BANKNIFTY', 'FINNIFTY', 'MIDCPNIFTY', 'NIFTYNXT50')
                    ORDER BY sym
                    """
                ).fetchall()
                return [str(r[0]).strip().upper() for r in rows if r and r[0]]
        except sqlite3.Error:
            return []

    def _load_nse_csv_universe(self, uid: str) -> tuple[List[str], Dict[str, Any]]:
        syms, info = self._csv_sync.read_universe_csv(uid)
        if not syms and self._auto_sync_missing and uid in NSE_UNIVERSE_SOURCES:
            sync_res = self._csv_sync.sync_universe(uid)
            if sync_res.get("ok"):
                syms, info = self._csv_sync.read_universe_csv(uid)
        return syms, info

    def resolve(
        self,
        universe: str = "CUSTOM",
        *,
        custom_symbols: Optional[List[str]] = None,
        exchange: str = "NSE",
        timeframe: str = "1day",
        as_of_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        uid = (universe or "CUSTOM").strip().upper()
        if as_of_date and uid not in {"CUSTOM", "DEFAULT_WATCHLIST", "CACHED_SQLITE"}:
            return self.resolve_universe_as_of(
                uid,
                as_of_date,
                custom_symbols=custom_symbols,
                exchange=exchange,
                timeframe=timeframe,
            )

        extras = _dedup_symbols(custom_symbols or [])

        if uid == "CUSTOM":
            syms = extras if extras else list(DEFAULT_WATCHLIST)
            return {
                "universe": "CUSTOM",
                "label": "Custom Watchlist" if extras else "Default Watchlist",
                "symbols": syms,
                "source_note": "Comma-separated custom symbols",
            }

        if uid == "DEFAULT_WATCHLIST":
            syms = _dedup_symbols(DEFAULT_WATCHLIST + extras)
            return {
                "universe": "DEFAULT_WATCHLIST",
                "label": f"Default Watchlist ({len(DEFAULT_WATCHLIST)})",
                "symbols": syms,
                "source_note": "Starter flagship watchlist",
            }

        if uid == "NIFTY_FNO":
            sqlite_fno = self._fno_underlyings_from_sqlite()
            if len(sqlite_fno) >= 20:
                syms = _dedup_symbols(sqlite_fno + extras)
                return {
                    "universe": "NIFTY_FNO",
                    "label": f"NIFTY F&O ({len(sqlite_fno)})",
                    "symbols": syms,
                    "source_note": f"Live SQLite NFO master ({len(sqlite_fno)} underlyings)",
                }
            csv_syms, info = self._load_nse_csv_universe("NIFTY_FNO")
            if not csv_syms:
                raise ValueError(
                    "NIFTY F&O CSV (`fo_mktlots.csv`) is not synced locally and SQLite NFO master is empty. "
                    "Click 'Sync NSE CSVs' or run `python3 -m screener.nse_universe_sync --universe NIFTY_FNO`."
                )
            syms = _dedup_symbols(csv_syms + extras)
            return {
                "universe": "NIFTY_FNO",
                "label": f"NIFTY F&O ({len(csv_syms)})",
                "symbols": syms,
                "source_note": f"NSE CSV {info.get('filename', 'fo_mktlots.csv')} (updated {info.get('updated_at_ist') or 'local'})",
            }

        if uid in NSE_UNIVERSE_SOURCES or uid.startswith("CSV_"):
            csv_syms, info = self._load_nse_csv_universe(uid)
            src = NSE_UNIVERSE_SOURCES.get(uid)
            label_base = src.label if src else uid[4:].replace("_", " ").title()
            if not csv_syms:
                fname = src.filename if src else f"{uid[4:].lower()}.csv"
                raise ValueError(
                    f"Universe CSV '{fname}' for {label_base} is not available in `{self._csv_sync.universes_dir}`. "
                    f"Click 'Sync NSE CSVs' or run `python3 -m screener.nse_universe_sync --universe {uid}`."
                )
            syms = _dedup_symbols(csv_syms + extras)
            return {
                "universe": uid,
                "label": f"{label_base} ({len(csv_syms)})",
                "symbols": syms,
                "source_note": f"NSE CSV {info.get('filename', '')} (updated {info.get('updated_at_ist') or 'local'})",
            }

        if uid == "CACHED_SQLITE":
            cached = self._hist.list_cached_symbols(exchange=exchange, timeframe=timeframe)
            syms = _dedup_symbols(cached + extras)
            return {
                "universe": "CACHED_SQLITE",
                "label": f"Local Cached Symbols ({len(cached)})",
                "symbols": syms,
                "source_note": f"Symbols with local Parquet/SQLite OHLCV history ({exchange} {timeframe})",
            }

        raise ValueError(f"Unknown universe '{universe}'.")

    def list_universes(self, exchange: str = "NSE", timeframe: str = "1day") -> List[Dict[str, Any]]:
        sqlite_fno = self._fno_underlyings_from_sqlite()
        cached_count = len(self._hist.list_cached_symbols(exchange=exchange, timeframe=timeframe))

        items: List[Dict[str, Any]] = [
            {
                "id": "DEFAULT_WATCHLIST",
                "label": f"Default Watchlist ({len(DEFAULT_WATCHLIST)})",
                "count": len(DEFAULT_WATCHLIST),
                "synced": True,
                "source": "watchlist",
            }
        ]

        for entry in self._csv_sync.list_status():
            uid = entry["id"]
            if uid == "NIFTY_FNO" and len(sqlite_fno) >= 20:
                items.append(
                    {
                        **entry,
                        "label": f"NIFTY F&O ({len(sqlite_fno)})",
                        "count": len(sqlite_fno),
                        "synced": True,
                        "source": "sqlite_nfo",
                    }
                )
            else:
                items.append({**entry, "source": "nse_csv" if not entry.get("custom_csv") else "custom_csv"})

        items.append(
            {
                "id": "CACHED_SQLITE",
                "label": f"Local Cached ({cached_count})",
                "count": cached_count,
                "synced": True,
                "source": "local_ohlcv",
            }
        )
        items.append(
            {
                "id": "CUSTOM",
                "label": "Custom (Comma-Separated)",
                "count": 0,
                "synced": True,
                "source": "custom",
            }
        )
        return items


from core.container import lazy_singleton as _lazy_singleton

universe_resolver = _lazy_singleton("universe_resolver", UniverseResolver)

__all__ = ["DEFAULT_WATCHLIST", "UniverseResolver", "universe_resolver"]
