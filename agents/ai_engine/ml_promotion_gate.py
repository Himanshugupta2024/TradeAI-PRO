"""
ML Promotion Gate — Fail-Closed Calibration & Economic Edge Check.

Prevents poorly calibrated or coin-flip ML bundles (such as models with
OOS Brier >= 0.24 or LogLoss >= 0.68) from diluting rule-based signals.

Read-only gate: returns `ml_weight = 0.0` (fail closed to classical rules)
whenever a model metadata dictionary fails ANY mandatory check.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

MIN_OOS_SAMPLES = 200
MAX_BRIER_SCORE = 0.2400
MAX_LOG_LOSS = 0.6800
MAX_ECE = 0.0600

DEFAULT_META_PATH = Path("models/model_meta.json")
DEFAULT_CRYPTO_META_PATH = Path("models/crypto/model_meta.json")
FALLBACK_CRYPTO_META_PATH = Path("crypto_models/model_meta.json")


def evaluate_model_promotion_gate(
    meta: Optional[Dict[str, Any]],
    *,
    min_oos_samples: int = MIN_OOS_SAMPLES,
    max_brier: float = MAX_BRIER_SCORE,
    max_log_loss: float = MAX_LOG_LOSS,
    max_ece: float = MAX_ECE,
    require_net_expectancy: bool = False,
    min_brier_skill_score: float = 0.0,
) -> Dict[str, Any]:
    """Evaluate model metadata against hard OOS calibration & sample gates."""
    if not isinstance(meta, dict) or not meta:
        return {
            "approved": False,
            "ml_weight": 0.0,
            "badge": "ML Gated (missing metadata)",
            "reasons": ["model_meta.json missing or unreadable"],
            "metrics": {},
        }

    reasons: List[str] = []
    oos_n = meta.get("oos_sample_count")
    brier = meta.get("brier_score")
    log_loss = meta.get("log_loss")
    ece = meta.get("expected_calibration_error")
    net_exp = meta.get("oos_net_expectancy_r")

    if meta.get("meta_degenerate"):
        reasons.append("meta-learner flagged degenerate")
    if meta.get("calibrator_degenerate"):
        reasons.append("calibrator flagged degenerate")

    if oos_n is None or int(oos_n) < min_oos_samples:
        reasons.append(f"OOS samples {oos_n} < {min_oos_samples}")
    if brier is None or float(brier) >= max_brier:
        reasons.append(f"Brier {brier} >= {max_brier} (baseline coin flip = 0.25)")
    if log_loss is None or float(log_loss) >= max_log_loss:
        reasons.append(f"LogLoss {log_loss} >= {max_log_loss} (baseline random = 0.6931)")
    if ece is None or float(ece) >= max_ece:
        reasons.append(f"ECE {ece} >= {max_ece}")
    bss = meta.get("brier_skill_score")
    if bss is not None and float(bss) <= min_brier_skill_score:
        reasons.append(f"Brier Skill Score {bss} <= {min_brier_skill_score} (must beat constant base rate)")
    if require_net_expectancy and (net_exp is None or float(net_exp) <= 0.0):
        reasons.append(f"OOS net expectancy {net_exp} <= 0")

    approved = len(reasons) == 0
    if approved:
        badge = f"ML Active (OOS Brier {float(brier):.3f}, n={int(oos_n)})"
        ml_weight = 1.0
    else:
        b_txt = f"{float(brier):.3f}" if brier is not None else "n/a"
        badge = f"ML Gated (OOS Brier {b_txt} >= {max_brier:.2f})" if (brier is not None and float(brier) >= max_brier) else "ML Gated (failed OOS gate)"
        ml_weight = 0.0

    return {
        "approved": approved,
        "ml_weight": ml_weight,
        "badge": badge,
        "reasons": reasons,
        "metrics": {
            "oos_sample_count": oos_n,
            "brier_score": brier,
            "log_loss": log_loss,
            "expected_calibration_error": ece,
            "oos_net_expectancy_r": net_exp,
            "trained_at": meta.get("trained_at"),
        },
    }


def load_active_ml_gate(meta_path: Path = DEFAULT_META_PATH) -> Dict[str, Any]:
    """Load `models/model_meta.json` and return fail-closed promotion decision."""
    try:
        if not meta_path.exists():
            return evaluate_model_promotion_gate(None)
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return evaluate_model_promotion_gate(data)
    except Exception as exc:
        logger.warning("[MLGate] Failed reading %s: %s", meta_path, exc)
        return evaluate_model_promotion_gate(None)


def load_active_crypto_ml_gate(meta_path: Optional[Path] = None) -> Dict[str, Any]:
    """Load dedicated Crypto bundle metadata (`models/crypto/model_meta.json` or `crypto_models/model_meta.json`) fail-closed."""
    try:
        candidates = [meta_path] if meta_path is not None else [DEFAULT_CRYPTO_META_PATH, FALLBACK_CRYPTO_META_PATH]
        chosen = next((p for p in candidates if p is not None and p.exists()), candidates[0])
        if chosen is None or not chosen.exists():
            return {
                "approved": False,
                "ml_weight": 0.0,
                "badge": "Crypto ML Not Trained (rules active)",
                "reasons": [f"{chosen} missing — run scripts/train_and_publish.py --asset-type crypto"],
                "metrics": {},
            }
        data = json.loads(chosen.read_text(encoding="utf-8"))
        if str(data.get("asset_type") or "").lower() != "crypto":
            return {
                "approved": False,
                "ml_weight": 0.0,
                "badge": "Crypto ML Gated (wrong asset_type)",
                "reasons": [f"Expected asset_type=crypto, got {data.get('asset_type')}"],
                "metrics": {},
            }
        return evaluate_model_promotion_gate(data)
    except Exception as exc:
        logger.warning("[MLGate] Failed reading Crypto meta %s: %s", meta_path, exc)
        return evaluate_model_promotion_gate(None)
