"""Cached declarative YAML loader for TradeAI PRO fees & paper-trading limits.

Uses existing PyYAML dependency (`requirements.txt`). Always falls back cleanly
to empty dicts (allowing callers to keep their built-in defaults) if a file is
missing or malformed so app startup never crashes.
"""
from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

logger = logging.getLogger(__name__)

_CONFIG_DIR = Path(__file__).resolve().parent
DEFAULT_FEES_PATH = _CONFIG_DIR / "fees.yaml"
DEFAULT_PRICE_LIMITS_PATH = _CONFIG_DIR / "price_limits.yaml"


def _load_yaml_dict(path: Path) -> Dict[str, Any]:
    if not path.exists():
        logger.warning("[MarketRules] YAML config missing (%s); using built-in defaults", path.name)
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            logger.warning("[MarketRules] YAML config %s is not a mapping; using defaults", path.name)
            return {}
        return data
    except Exception as exc:
        logger.warning("[MarketRules] Failed to parse %s (%s); using built-in defaults", path.name, exc)
        return {}


@lru_cache(maxsize=4)
def _load_fees_cached(path_str: str) -> Dict[str, Any]:
    return _load_yaml_dict(Path(path_str))


@lru_cache(maxsize=4)
def _load_price_limits_cached(path_str: str) -> Dict[str, Any]:
    return _load_yaml_dict(Path(path_str))


def load_fees_config(path: Optional[Path] = None) -> Dict[str, Any]:
    """Return parsed `config/fees.yaml` mapping (cached by path)."""
    target = Path(path) if path is not None else DEFAULT_FEES_PATH
    return _load_fees_cached(str(target.resolve()))


def load_price_limits_config(path: Optional[Path] = None) -> Dict[str, Any]:
    """Return parsed `config/price_limits.yaml` mapping (cached by path)."""
    target = Path(path) if path is not None else DEFAULT_PRICE_LIMITS_PATH
    return _load_price_limits_cached(str(target.resolve()))


def clear_market_rules_cache() -> None:
    """Clear LRU caches (used by tests after writing temp YAML overrides)."""
    _load_fees_cached.cache_clear()
    _load_price_limits_cached.cache_clear()


def get_nse_equity_profile_dict(profile_name: str, path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    cfg = load_fees_config(path)
    profs = cfg.get("nse_equity_profiles")
    if isinstance(profs, dict) and isinstance(profs.get(profile_name), dict):
        return dict(profs[profile_name])
    return None


def get_contract_spec_dict(
    section: str,
    key: str,
    path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    cfg = load_fees_config(path)
    sec = cfg.get(section)
    if isinstance(sec, dict) and isinstance(sec.get(key), dict):
        return dict(sec[key])
    return None


def get_shadow_divergence_rules(path: Optional[Path] = None) -> Dict[str, Any]:
    cfg = load_price_limits_config(path)
    pl = cfg.get("portfolio_limits") if isinstance(cfg.get("portfolio_limits"), dict) else {}
    sd = cfg.get("shadow_divergence_thresholds") if isinstance(cfg.get("shadow_divergence_thresholds"), dict) else {}
    raw_tfs = sd.get("skip_timeframes")
    skip_tfs = tuple(str(x).lower() for x in raw_tfs) if isinstance(raw_tfs, list) else ("15m",)
    return {
        "max_cost_r": float(pl.get("max_cost_r", 0.20)),
        "slippage_gap_r": float(sd.get("slippage_gap_r", 0.05)),
        "fill_delay_bars": int(sd.get("fill_delay_bars", 2)),
        "skip_timeframes": skip_tfs,
        "schema_version": str(cfg.get("schema_version") or "builtin_defaults"),
    }
