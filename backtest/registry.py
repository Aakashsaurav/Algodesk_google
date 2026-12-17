"""
backtest/registry.py
====================
Auto-discovers and hot-reloads drop-in `.py` strategy files from
`backtest/strategies/*.py` using file modification timestamps (`mtime_ns`).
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
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Type

import backtest.base as _backtest_base_mod

if TYPE_CHECKING:
    from backtest.base import BacktestStrategy

logger = logging.getLogger(__name__)


class StrategyRegistry:
    """Thread-safe mtime-aware loader for `backtest/strategies/*.py` (and single-file bundles)."""

    def __init__(
        self,
        strategies_dir: Optional[Path] = None,
        extra_dirs: Optional[List[Path]] = None,
    ) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        self._dir = strategies_dir or (Path(__file__).resolve().parent / "strategies")
        if extra_dirs is not None:
            self._extra_dirs = list(extra_dirs)
        elif strategies_dir is None:
            self._extra_dirs = [
                repo_root / "indicators" / "custom",
                repo_root / "screener" / "screens",
            ]
        else:
            self._extra_dirs = []
        self._base_file = Path(__file__).resolve().parent / "base.py"
        self._base_mtime: Optional[int] = self._safe_mtime(self._base_file)
        self._lock = threading.RLock()
        self._mtimes: Dict[Path, int] = {}
        self._classes: Dict[str, Type[Any]] = {}
        self._prototypes: Dict[str, Any] = {}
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
        global _backtest_base_mod
        cur_mtime = self._safe_mtime(self._base_file)
        if cur_mtime is not None and cur_mtime != self._base_mtime:
            try:
                _backtest_base_mod = importlib.reload(_backtest_base_mod)
                self._base_mtime = cur_mtime
                return True
            except Exception as exc:
                logger.warning("Failed reloading backtest.base: %s", exc)
        return False

    @property
    def strategies_dir(self) -> Path:
        return self._dir

    def _all_scan_dirs(self) -> List[Path]:
        dirs = [self._dir]
        for d in self._extra_dirs:
            if d not in dirs:
                dirs.append(d)
        return dirs

    def refresh_if_changed(self, force: bool = False) -> bool:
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

            if not current_files and not self._dir.exists():
                self._classes.clear()
                self._prototypes.clear()
                self._contracts.clear()
                self._mtimes.clear()
                self._file_to_ids.clear()
                return False

            for rf in set(self._mtimes.keys()) - current_files:
                changed = True
                for sid in self._file_to_ids.pop(rf, []):
                    self._classes.pop(sid, None)
                    self._prototypes.pop(sid, None)
                    self._contracts.pop(sid, None)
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
                is_primary = fpath.parent.resolve() == self._dir.resolve()
                self._load_file_locked(fpath, mtime, is_primary=is_primary)

            return changed

    def _load_file_locked(self, fpath: Path, mtime: int, *, is_primary: bool = True) -> None:
        for old_id in self._file_to_ids.pop(fpath, []):
            self._classes.pop(old_id, None)
            self._prototypes.pop(old_id, None)
            self._contracts.pop(old_id, None)
        self._errors.pop(fpath.name, None)
        self._mtimes[fpath] = mtime

        if not is_primary:
            try:
                src_text = fpath.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                return
            if "BacktestStrategy" not in src_text:
                self._file_to_ids[fpath] = []
                return

        from indicators.contracts import run_strategy_contracts
        from web.security import is_python_plugin_execution_allowed, validate_python_plugin_ast

        base_cls = getattr(_backtest_base_mod, "BacktestStrategy")
        mod_name = f"algodesk_strategy_{fpath.stem}_{mtime}"
        try:
            if not is_python_plugin_execution_allowed(fpath):
                raise PermissionError(
                    f"Python strategy plugin execution is disabled in cloud/restricted mode ({fpath.name}); use the Rule DSL."
                )
            src_code = fpath.read_text(encoding="utf-8", errors="ignore")
            ast_violations = validate_python_plugin_ast(src_code, filename=fpath.name)
            if ast_violations:
                raise ValueError(
                    f"Strategy plugin '{fpath.name}' rejected by AST security policy: {'; '.join(ast_violations)}"
                )
            spec = importlib.util.spec_from_file_location(mod_name, str(fpath))
            if spec is None or spec.loader is None:
                raise ImportError(f"Could not load strategy spec for {fpath.name}")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)

            discovered_ids: List[str] = []
            for _attr, obj in inspect.getmembers(mod):
                if inspect.isclass(obj) and issubclass(obj, base_cls) and obj is not base_cls:
                    if inspect.isabstract(obj):
                        continue
                    inst = obj()
                    sid = str(getattr(inst, "id", "") or fpath.stem).strip().lower()
                    if not sid:
                        continue
                    self._classes[sid] = obj
                    self._prototypes[sid] = inst
                    self._contracts[sid] = run_strategy_contracts(obj)
                    discovered_ids.append(sid)

            self._file_to_ids[fpath] = discovered_ids
            if is_primary and not discovered_ids:
                src_text = fpath.read_text(encoding="utf-8", errors="ignore")
                if "BaseIndicator" not in src_text and "BaseScreen" not in src_text:
                    self._errors[fpath.name] = "No concrete BacktestStrategy subclass found in file."
        except Exception as exc:
            if is_primary:
                self._errors[fpath.name] = f"{exc}\n{traceback.format_exc(limit=3)}"
            logger.warning("Failed loading strategy %s: %s", fpath.name, exc)
        finally:
            sys.modules.pop(mod_name, None)

    def create(self, strategy_id: str) -> BacktestStrategy:
        self.refresh_if_changed()
        clean_id = (strategy_id or "ema_crossover").strip().lower()
        with self._lock:
            cls = self._classes.get(clean_id)
            if cls is None:
                avail = ", ".join(sorted(self._classes.keys()))
                raise ValueError(f"Unknown strategy '{strategy_id}'. Supported: {avail}")
            return cls()

    def get_source_path(self, strategy_id: str) -> Optional[Path]:
        self.refresh_if_changed()
        clean_id = (strategy_id or "ema_crossover").strip().lower()
        with self._lock:
            for fpath, ids in self._file_to_ids.items():
                if clean_id in ids:
                    return fpath
        return None

    def get_contract_status(self, strategy_id: str) -> Optional[Dict[str, Any]]:
        self.refresh_if_changed()
        clean_id = (strategy_id or "ema_crossover").strip().lower()
        with self._lock:
            status = self._contracts.get(clean_id)
            return dict(status) if status is not None else None

    def list_strategies(self) -> List[Dict[str, Any]]:
        self.refresh_if_changed()
        with self._lock:
            id_to_file = {
                sid: fpath.name
                for fpath, ids in self._file_to_ids.items()
                for sid in ids
            }
            items = []
            for sid, proto in self._prototypes.items():
                meta = dict(proto.metadata())
                if sid in id_to_file:
                    meta["source_file"] = id_to_file[sid]
                if sid in self._contracts:
                    meta["contract_status"] = dict(self._contracts[sid])
                items.append(meta)
        items.sort(key=lambda x: x["name"].lower())
        return items

    def list_strategy_labels(self) -> Dict[str, str]:
        self.refresh_if_changed()
        with self._lock:
            return {sid: proto.name for sid, proto in self._prototypes.items()}

    def get_errors(self) -> Dict[str, str]:
        self.refresh_if_changed()
        with self._lock:
            return dict(self._errors)


from core.container import lazy_singleton as _lazy_singleton

strategy_registry = _lazy_singleton("strategy_registry", StrategyRegistry)

__all__ = ["StrategyRegistry", "strategy_registry"]
