"""Telegram Bot API error classifier & exponential backoff calculator."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class ClassifiedError:
    error_class: str        # RATE_LIMIT | TRANSIENT | PERMANENT | CONFIG
    retryable: bool
    delay_seconds: int
    reason: str


def compute_backoff_seconds(attempt: int, *, base_seconds: int = 30, max_seconds: int = 3600) -> int:
    """Deterministic exponential backoff: 30s, 60s, 120s, 240s, ... capped at 3600s."""
    exp = max(0, int(attempt) - 1)
    raw = int(base_seconds) * (2 ** min(exp, 10))
    return max(5, min(int(max_seconds), raw))


def classify_telegram_failure(
    *,
    status_code: Optional[int] = None,
    response_json: Optional[dict[str, Any]] = None,
    error_text: str = "",
    attempt: int = 1,
) -> ClassifiedError:
    """Classify HTTP/network failures into permanent vs retryable categories.

    Rules:
      - 429: RATE_LIMIT (retryable; honor Telegram parameters.retry_after bounded 5..3600s).
      - 400 / 401 / 403 / 404: PERMANENT (do NOT retry-storm bad tokens, blocked bots, or invalid chats).
      - 5xx / timeout / connection reset / None status: TRANSIENT (exponential backoff).
    """
    desc = str(error_text or "").strip()
    if isinstance(response_json, dict) and response_json.get("description"):
        desc = f"{desc}: {response_json['description']}" if desc else str(response_json["description"])
    desc = desc[:260] or "unknown_error"

    if status_code == 429:
        retry_after = 0
        if isinstance(response_json, dict):
            params = response_json.get("parameters")
            if isinstance(params, dict) and params.get("retry_after") is not None:
                try:
                    retry_after = int(params["retry_after"])
                except (TypeError, ValueError):
                    retry_after = 0
        delay = max(5, min(3600, retry_after or compute_backoff_seconds(attempt, base_seconds=60)))
        return ClassifiedError(
            error_class="RATE_LIMIT",
            retryable=True,
            delay_seconds=delay,
            reason=f"HTTP 429 retry_after={delay}s ({desc})",
        )

    if status_code in (400, 401, 403, 404):
        return ClassifiedError(
            error_class="PERMANENT",
            retryable=False,
            delay_seconds=0,
            reason=f"HTTP {status_code} ({desc})",
        )

    if status_code is not None and 500 <= int(status_code) <= 599:
        return ClassifiedError(
            error_class="TRANSIENT",
            retryable=True,
            delay_seconds=compute_backoff_seconds(attempt),
            reason=f"HTTP {status_code} ({desc})",
        )

    # Network exceptions, DNS timeouts, connection resets
    return ClassifiedError(
        error_class="TRANSIENT",
        retryable=True,
        delay_seconds=compute_backoff_seconds(attempt),
        reason=desc,
    )
