"""
indicators/registry.py
======================
Auto-discovers and hot-reloads drop-in `.py` custom indicator plugins from
`indicators/custom/*.py` (as well as single-file bundles in `screener/screens/`
and `backtest/strategies/`) using file modification timestamps (`mtime_ns`).

Runs automatic load-time contract tests (`indicators.contracts.run_indicator_contracts`)
on every discovered `BaseIndicator` subclass and exposes results in metadata.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import logging
import sys
import threading
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional

import indicators.base as _ind_base_mod
from indicators.contracts import run_indicator_contracts

logger = logging.getLogger(__name__)


class IndicatorRegistry:
    """Thread-safe mtime-aware plugin loader for custom `BaseIndicator` plugins."""

    def __init__(
        self,
        indicators_dir: Optional[Path] = None,
        extra_dirs: Optional[List[Path]] = None,
    ) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        self._primary_dir = indicators_dir or (Path(__file__).resolve().parent / "custom")
        if extra_dirs is not None:
            self._extra_dirs = list(extra_dirs)
        elif indicators_dir is None:
            # Support single-file authoring across all three plugin directories
            self._extra_dirs = [
                repo_root / "screener" / "screens",
                repo_root / "backtest" / "strategies",
            ]
        else:
            self._extra_dirs = []
        self._base_file = Path(__file__).resolve().parent / "base.py"
        self._base_mtime: Optional[int] = self._safe_mtime(self._base_file)
        self._lock = threading.RLock()
        self._mtimes: Dict[Path, int] = {}
        self._indicators: Dict[str, Any] = {}
        self._contracts: Dict[str, Dict[str, Any]] = {}
        self._file_to_ids: Dict[Path, List[str]] = {}
        self._errors: Dict[str, str] = {}

    @staticmethod
    def _safe_mtime(p: Path) -> Optional[int]:
        try:
            return p.stat().st_mtime_ns
        except OSError:
            return None

    def _sync_base_module_locked(self) -> bool:
        global _ind_base_mod
        cur_mtime = self._safe_mtime(self._base_file)
        if cur_mtime is not None and cur_mtime != self._base_mtime:
            try:
                _ind_base_mod = importlib.reload(_ind_base_mod)
                self._base_mtime = cur_mtime
                return True
            except Exception as exc:
                logger.warning("Failed reloading indicators.base: %s", exc)
        return False

    @property
    def indicators_dir(self) -> Path:
        return self._primary_dir

    def _all_scan_dirs(self) -> List[Path]:
        dirs = [self._primary_dir]
        for d in self._extra_dirs:
            if d not in dirs:
                dirs.append(d)
        return dirs

    def refresh_if_changed(self, force: bool = False) -> bool:
        """Scan primary and companion plugin directories and reload changed `.py` files."""
        with self._lock:
            changed = False
            if self._sync_base_module_locked():
                force = True
                changed = True

            current_files: set[Path] = set()
            for scan_dir in self._all_scan_dirs():
                if not scan_dir.exists():
                    continue
                for p in sorted(scan_dir.glob("*.py")):
                    if p.is_file() and not p.name.startswith("_"):
                        current_files.add(p)

            removed_files = set(self._mtimes.keys()) - current_files
            for rf in removed_files:
                changed = True
                for iid in self._file_to_ids.pop(rf, []):
                    self._indicators.pop(iid, None)
                    self._contracts.pop(iid, None)
                self._mtimes.pop(rf, None)
                self._errors.pop(rf.name, None)

            for fpath in sorted(current_files):
                try:
                    mtime = fpath.stat().st_mtime_ns
                except OSError:
                    continue
                if not force and self._mtimes.get(fpath) == mtime:
                    continue
                changed = True
                is_primary = fpath.parent.resolve() == self._primary_dir.resolve()
                self._load_file_locked(fpath, mtime, is_primary=is_primary)

            return changed

    def _load_file_locked(self, fpath: Path, mtime: int, *, is_primary: bool) -> None:
        for old_id in self._file_to_ids.pop(fpath, []):
            self._indicators.pop(old_id, None)
            self._contracts.pop(old_id, None)
        self._errors.pop(fpath.name, None)
        self._mtimes[fpath] = mtime

        # Quick text pre-filter for companion directories so we skip unrelated files cleanly
        if not is_primary:
            try:
                src_text = fpath.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                return
            if "BaseIndicator" not in src_text:
                self._file_to_ids[fpath] = []
                return

        from web.security import is_python_plugin_execution_allowed, validate_python_plugin_ast

        base_cls = getattr(_ind_base_mod, "BaseIndicator")
        mod_name = f"algodesk_indicator_{fpath.stem}_{mtime}"
        try:
            if not is_python_plugin_execution_allowed(fpath):
                raise PermissionError(
                    f"Python indicator plugin execution is disabled in cloud/restricted mode ({fpath.name})."
                )
            src_code = fpath.read_text(encoding="utf-8", errors="ignore")
            ast_violations = validate_python_plugin_ast(src_code, filename=fpath.name)
            if ast_violations:
                raise ValueError(
                    f"Indicator plugin '{fpath.name}' rejected by AST security policy: {'; '.join(ast_violations)}"
                )
            spec = importlib.util.spec_from_file_location(mod_name, str(fpath))
            if spec is None or spec.loader is None:
                raise ImportError(f"Could not create import spec for {fpath.name}")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)

            discovered_ids: List[str] = []
            for _attr, obj in inspect.getmembers(mod):
                if inspect.isclass(obj) and issubclass(obj, base_cls) and obj is not base_cls:
                    if inspect.isabstract(obj):
                        continue
                    inst = obj()
                    iid = str(getattr(inst, "id", "") or fpath.stem).strip().lower()
                    if not iid:
                        continue
                    self._indicators[iid] = inst
                    self._contracts[iid] = run_indicator_contracts(inst)
                    discovered_ids.append(iid)

            self._file_to_ids[fpath] = discovered_ids
            if is_primary and not discovered_ids:
                # Only flag error if primary file didn't define a screen or strategy either
                src_text = fpath.read_text(encoding="utf-8", errors="ignore")
                if "BaseScreen" not in src_text and "BacktestStrategy" not in src_text:
                    self._errors[fpath.name] = "No concrete BaseIndicator subclass found in file."
        except Exception as exc:
            if is_primary:
                self._errors[fpath.name] = f"{exc}\n{traceback.format_exc(limit=3)}"
            logger.warning("Failed loading custom indicator %s: %s", fpath.name, exc)
        finally:
            sys.modules.pop(mod_name, None)

    def get(self, indicator_id: str) -> Any:
        self.refresh_if_changed()
        clean_id = str(indicator_id or "").strip().lower()
        with self._lock:
            if clean_id not in self._indicators:
                avail = ", ".join(sorted(self._indicators.keys())) or "(none)"
                raise ValueError(f"Unknown custom indicator '{indicator_id}'. Available: {avail}")
            return self._indicators[clean_id]

    def get_source_path(self, indicator_id: str) -> Optional[Path]:
        self.refresh_if_changed()
        clean_id = str(indicator_id or "").strip().lower()
        with self._lock:
            for fpath, ids in self._file_to_ids.items():
                if clean_id in ids:
                    return fpath
        return None

    def get_contract_status(self, indicator_id: str) -> Optional[Dict[str, Any]]:
        self.refresh_if_changed()
        clean_id = str(indicator_id or "").strip().lower()
        with self._lock:
            status = self._contracts.get(clean_id)
            return dict(status) if status is not None else None

    def list_indicators(self) -> List[Dict[str, Any]]:
        self.refresh_if_changed()
        with self._lock:
            id_to_file = {
                iid: fpath.name
                for fpath, ids in self._file_to_ids.items()
                for iid in ids
            }
            items: List[Dict[str, Any]] = []
            for iid, ind in self._indicators.items():
                meta = dict(ind.metadata())
                if iid in id_to_file:
                    meta["source_file"] = id_to_file[iid]
                if iid in self._contracts:
                    meta["contract_status"] = dict(self._contracts[iid])
                items.append(meta)
        items.sort(key=lambda x: x["name"].lower())
        return items

    def get_errors(self) -> Dict[str, str]:
        self.refresh_if_changed()
        with self._lock:
            return dict(self._errors)


indicator_registry = IndicatorRegistry()

__all__ = ["IndicatorRegistry", "indicator_registry"]
