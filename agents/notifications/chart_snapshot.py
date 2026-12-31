"""TradingView-style candlestick PNG snapshot renderer (v2) for Telegram alerts.

Primary backend: Pillow (MIT, ~6-10 MB transient RAM, crisp FreeType typography,
alpha-composited Order Blocks, dual-tone R:R boxes, Entry->Live/Exit progress path,
anti-aliased EMA 50/200 curves, collision-resolved right-axis pill stack).
Fallback backend: zero-dep stdlib (struct, zlib) + NumPy bitmap canvas if PIL is absent.

Strict rules:
- Zero Chromium / Playwright / Matplotlib.
- Zero fabricated candles: empty OHLCV renders an honest levels-only R:R ladder PNG.
- Zero lookahead: Order Block zones use completed candles only (last_completed = n - 2).
"""
from __future__ import annotations

import io
import logging
import math
import os
import struct
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

logger = logging.getLogger(__name__)

_IST = timezone(timedelta(hours=5, minutes=30))

# TradingView pitch-dark palette
_BG = (7, 10, 16)            # #070a10
_HEADER_BG = (10, 14, 22)     # #0a0e16
_GRID = (20, 28, 42)          # #141c2a
_BORDER = (38, 48, 66)        # #263042
_TEXT = (226, 232, 240)       # #e2e8f0
_MUTED = (148, 163, 184)      # #94a3b8
_BULL = (8, 153, 129)         # #089981
_BULL_DARK = (6, 95, 79)      # #065f4f
_BEAR = (242, 54, 69)         # #f23645
_BEAR_DARK = (127, 29, 39)    # #7f1d27
_EMA50 = (239, 68, 68)        # #ef4444
_EMA200 = (59, 130, 246)      # #3b82f6
_ENTRY = (148, 163, 184)      # #94a3b8
_ENTRY_PILL = (71, 85, 105)   # #475569
_WARN = (245, 158, 11)        # #f59e0b
_EVENT_DOT = (168, 85, 247)   # #a855f7
_WHITE = (255, 255, 255)

_CLOSED_STATUSES = {"TP2_HIT", "SL_HIT", "LIQUIDATED", "BE_TRAIL_EXIT", "MANUAL_EXIT", "EXPIRED"}

# Minimal 5x7 fallback glyphs for the NumPy-only fallback path (if Pillow is unavailable)
_FONT_5X7: Dict[str, Tuple[str, ...]] = {
    " ": ("00000", "00000", "00000", "00000", "00000", "00000", "00000"),
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00110", "01000", "10000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("00110", "01000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00010", "01100"),
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11100", "10010", "10001", "10001", "10001", "10010", "11100"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01110"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "J": ("00111", "00010", "00010", "00010", "10010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    ".": ("00000", "00000", "00000", "00000", "00000", "01100", "01100"),
    ",": ("00000", "00000", "00000", "00000", "00110", "00100", "01000"),
    ":": ("00000", "01100", "01100", "00000", "01100", "01100", "00000"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    "+": ("00000", "00100", "00100", "11111", "00100", "00100", "00000"),
    "/": ("00001", "00010", "00010", "00100", "01000", "01000", "10000"),
    "%": ("11001", "11010", "00010", "00100", "01000", "01011", "10011"),
    "(": ("00010", "00100", "01000", "01000", "01000", "00100", "00010"),
    ")": ("01000", "00100", "00010", "00010", "00010", "00100", "01000"),
    "|": ("00100", "00100", "00100", "00100", "00100", "00100", "00100"),
    "_": ("00000", "00000", "00000", "00000", "00000", "00000", "11111"),
    "#": ("01010", "01010", "11111", "01010", "11111", "01010", "01010"),
    "=": ("00000", "00000", "11111", "00000", "11111", "00000", "00000"),
}


def _tf_seconds(tf: str) -> int:
    s = str(tf or "1h").strip().lower()
    return {
        "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
        "1h": 3600, "2h": 7200, "4h": 14400, "1d": 86400, "1day": 86400,
    }.get(s, 3600)


def _fmt_px(val: float, symbol: str = "") -> str:
    if not math.isfinite(val):
        return "-"
    sym_u = str(symbol or "").upper()
    if ("/" in sym_u or sym_u.endswith("_USD")) and "JPY" not in sym_u and abs(val) < 20:
        return f"{val:.5f}"
    an = abs(val)
    if 0 < an < 0.001:
        return f"{val:.8f}"
    if an < 0.1:
        return f"{val:.5f}"
    if an < 10:
        return f"{val:.4f}"
    return f"{val:,.2f}"


def _parse_ts_sec(ts_raw: Any) -> Optional[float]:
    if ts_raw is None:
        return None
    if isinstance(ts_raw, datetime):
        dt = ts_raw if ts_raw.tzinfo else ts_raw.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(ts_raw, (int, float)) and ts_raw > 0:
        return float(ts_raw) / 1000.0 if ts_raw > 1e11 else float(ts_raw)
    if isinstance(ts_raw, str) and ts_raw.strip():
        try:
            dt = datetime.fromisoformat(ts_raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _ema(values: Sequence[float], period: int) -> List[Optional[float]]:
    if len(values) < period:
        return [None] * len(values)
    k = 2.0 / (period + 1.0)
    out: List[Optional[float]] = [None] * (period - 1)
    sma = float(sum(values[:period])) / float(period)
    out.append(sma)
    prev = sma
    for v in values[period:]:
        prev = v * k + prev * (1.0 - k)
        out.append(prev)
    return out


def _calc_atr14(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float]) -> float:
    n = len(closes)
    if n < 2:
        return 0.0
    trs: List[float] = []
    start = max(1, n - 14)
    for i in range(start, n):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    return float(sum(trs)) / float(len(trs)) if trs else 0.0


def detect_order_block_zones(candles: Sequence[Dict[str, Any]], lookback: int = 55) -> List[Dict[str, Any]]:
    """Zero-lookahead completed-bar SMC Order Block detector (port of breakout_overlay.js:1265).

    Uses completed bars only (`last_completed = n - 2`); mutating forming bar `n - 1` never
    changes detected zones. Returns up to 2 unmitigated zones (`BULL_OB` and/or `BEAR_OB`).
    """
    n = len(candles)
    if n < 12:
        return []
    o = [float(b["o"]) for b in candles]
    h = [float(b["h"]) for b in candles]
    l = [float(b["l"]) for b in candles]
    c = [float(b["c"]) for b in candles]
    last_completed = n - 2
    start_idx = max(4, last_completed - max(10, int(lookback)))
    atr = _calc_atr14(h[: last_completed + 1], l[: last_completed + 1], c[: last_completed + 1])
    if atr <= 0:
        atr = abs(c[last_completed]) * 0.005

    zones: List[Dict[str, Any]] = []
    has_bull = False
    has_bear = False
    for i in range(last_completed - 2, start_idx - 1, -1):
        disp_move = abs(c[i + 2] - o[i + 1])
        if disp_move < atr * 1.15:
            continue
        # Bullish OB: bearish candle followed by strong bullish break above prior 4-bar high
        if not has_bull and c[i] < o[i] and c[i + 2] > max(h[max(0, i - 4) : i]):
            invalidated = any(px < l[i] for px in l[i + 2 : last_completed + 1])
            if not invalidated:
                zones.append({"kind": "BULL_OB", "low": l[i], "high": max(o[i], c[i]), "start_ix": i})
                has_bull = True
        # Bearish OB: bullish candle followed by strong bearish break below prior 4-bar low
        elif not has_bear and c[i] > o[i] and c[i + 2] < min(l[max(0, i - 4) : i]):
            invalidated = any(px > h[i] for px in h[i + 2 : last_completed + 1])
            if not invalidated:
                zones.append({"kind": "BEAR_OB", "low": min(o[i], c[i]), "high": h[i], "start_ix": i})
                has_bear = True
        if has_bull and has_bear:
            break
    return zones[:2]


def _resolve_entry_anchor(slice_bars: Sequence[Dict[str, Any]], alert: Dict[str, Any]) -> Tuple[int, bool]:
    """Return (bar_index, out_of_window). Never silently anchors stale trades onto recent bars."""
    n = len(slice_bars)
    if n < 4:
        return 0, False
    # Prefer ENTRY_TRIGGERED event timestamp, else created_at
    anchor_sec: Optional[float] = None
    for ev in reversed(list(alert.get("events") or [])):
        if str((ev or {}).get("type") or "").upper() == "ENTRY_TRIGGERED":
            anchor_sec = _parse_ts_sec(ev.get("timestamp"))
            if anchor_sec:
                break
    if anchor_sec is None:
        anchor_sec = _parse_ts_sec(alert.get("created_at"))
    if anchor_sec is None:
        return max(0, n - 10), False
    bar_secs = [_parse_ts_sec(b.get("t")) for b in slice_bars]
    valid = [(i, ts) for i, ts in enumerate(bar_secs) if ts is not None]
    if not valid:
        return max(0, n - 10), False
    if anchor_sec < valid[0][1]:
        return 0, True
    best_i = min(valid, key=lambda pair: abs(pair[1] - anchor_sec))[0]
    return max(0, min(n - 2, best_i)), False


def _resolve_entry_index(slice_bars: Sequence[Dict[str, Any]], alert: Dict[str, Any]) -> int:
    idx, _ = _resolve_entry_anchor(slice_bars, alert)
    return idx


def _resolve_exit_ts_sec(alert: Dict[str, Any]) -> Optional[float]:
    if str(alert.get("status") or "").upper() not in _CLOSED_STATUSES:
        return None
    for ev in reversed(list(alert.get("events") or [])):
        if str((ev or {}).get("type") or "").upper() in _CLOSED_STATUSES:
            sec = _parse_ts_sec(ev.get("timestamp"))
            if sec is not None:
                return sec
    return _parse_ts_sec(alert.get("updated_at"))


def _resolve_countdown_str(last_bar_ts: Any, tf: str, status: str) -> str:
    if str(status or "").upper() in _CLOSED_STATUSES:
        return ""
    tfs = str(tf or "").lower()
    if tfs in ("1d", "1day"):
        return ""
    sec = _parse_ts_sec(last_bar_ts)
    if sec is None:
        return ""
    dur = _tf_seconds(tfs)
    rem = int(max(0.0, (sec + dur) - datetime.now(timezone.utc).timestamp()))
    if rem <= 0 or rem > dur:
        return ""
    mins, secs = divmod(rem, 60)
    if mins >= 60:
        hrs, mins = divmod(mins, 60)
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _format_axis_time(ts_raw: Any, tf: str) -> str:
    sec = _parse_ts_sec(ts_raw)
    if sec is None:
        return ""
    dt = datetime.fromtimestamp(sec, tz=timezone.utc).astimezone(_IST)
    if str(tf or "").lower() in ("1d", "1day"):
        return dt.strftime("%d %b")
    return dt.strftime("%I:%M %p").lstrip("0")


def _load_pil_fonts() -> Optional[Dict[str, Any]]:
    """Load crisp sans-serif FreeType fonts (prefers DejaVu/Liberation/Segoe/Arial, falls back to Pillow default)."""
    from PIL import ImageFont

    candidates = (
        "DejaVuSans.ttf",
        "DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arial.ttf",
    )
    bold_candidates = (
        "DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "C:/Windows/Fonts/segoeuib.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    )
    reg_path = next((p for p in candidates if os.path.exists(p)), None)
    bold_path = next((p for p in bold_candidates if os.path.exists(p)), reg_path)

    def _mk(path: Optional[str], size: int):
        if path:
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
        return ImageFont.load_default(size=size)

    return {
        "xs": _mk(reg_path, 11),
        "sm": _mk(reg_path, 12),
        "sm_b": _mk(bold_path, 12),
        "md": _mk(reg_path, 14),
        "md_b": _mk(bold_path, 15),
        "lg_b": _mk(bold_path, 18),
    }


def _draw_dashed_line_pil(
    draw: Any,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    color: Tuple[int, int, int, int],
    *,
    width: int = 1,
    dash: float = 6.0,
    gap: float = 4.0,
) -> None:
    dx, dy = x1 - x0, y1 - y0
    dist = math.hypot(dx, dy)
    if dist < 1:
        return
    ux, uy = dx / dist, dy / dist
    pos = 0.0
    while pos < dist:
        end = min(dist, pos + dash)
        draw.line(
            [(x0 + ux * pos, y0 + uy * pos), (x0 + ux * end, y0 + uy * end)],
            fill=color,
            width=width,
        )
        pos += dash + gap


def _resolve_pill_positions(items: List[Dict[str, Any]], y_min: int, y_max: int, min_gap: int = 21) -> List[Dict[str, Any]]:
    """Priority-aware non-overlapping vertical slot resolver for right-axis price pills."""
    # Sort high-priority items first when anchoring, then spread cleanly in visual order
    placed: List[Dict[str, Any]] = []
    for it in sorted(items, key=lambda d: (d.get("priority", 5), d["y_raw"])):
        target = max(y_min, min(y_max, int(round(it["y_raw"]))))
        placed.append({**it, "y": target})
    # Sort top-to-bottom and push down overlaps
    placed.sort(key=lambda d: (d["y"], d.get("priority", 5)))
    for i in range(1, len(placed)):
        need = int(placed[i]["h"] / 2 + placed[i - 1]["h"] / 2 + 2)
        gap = max(min_gap, need)
        if placed[i]["y"] < placed[i - 1]["y"] + gap:
            placed[i]["y"] = placed[i - 1]["y"] + gap
    # If overflowed bottom, push back up from y_max
    if placed and placed[-1]["y"] > y_max:
        placed[-1]["y"] = y_max
        for i in range(len(placed) - 2, -1, -1):
            gap = max(min_gap, int(placed[i]["h"] / 2 + placed[i + 1]["h"] / 2 + 2))
            if placed[i]["y"] > placed[i + 1]["y"] - gap:
                placed[i]["y"] = max(y_min, placed[i + 1]["y"] - gap)
    return placed


def _has_distinct_tp2(tp1: float, tp2: float) -> bool:
    if tp2 <= 0:
        return False
    if tp1 <= 0:
        return True
    return abs(tp2 - tp1) > max(1e-9, abs(tp1) * 1e-6)


def _render_with_pillow(
    alert: Dict[str, Any],
    all_bars: List[Dict[str, Any]],
    slice_bars: List[Dict[str, Any]],
    *,
    event_type: Optional[str],
    source_label: str,
    focus_price: Optional[float],
    width: int,
    height: int,
) -> bytes:
    from PIL import Image, ImageDraw

    fonts = _load_pil_fonts()
    assert fonts is not None

    sym = str(alert.get("symbol") or "UNKNOWN").upper()
    tf = str(alert.get("timeframe") or "1h").upper()
    mkt = str(alert.get("market") or "PAPER").upper()
    direction = str(alert.get("direction") or "LONG").upper()
    status = str(alert.get("status") or event_type or "PENDING").upper()
    ev_lbl = str(event_type or status).upper().replace("_", " ")

    entry = float(alert.get("entry") or 0.0)
    sl = float(alert.get("current_sl") if alert.get("current_sl") is not None else (alert.get("original_sl") or 0.0))
    orig_sl = float(alert.get("original_sl") if alert.get("original_sl") is not None else sl)
    tp1 = float(alert.get("tp1") or 0.0)
    tp2_raw = float(alert.get("tp2") or 0.0)
    show_tp2 = _has_distinct_tp2(tp1, tp2_raw)
    tp2 = tp2_raw if show_tp2 else 0.0
    reward_top = tp2 if show_tp2 else tp1
    rr1 = alert.get("rr_tp1")
    rr2 = alert.get("rr_tp2")

    has_candles = len(slice_bars) >= 2
    img = Image.new("RGBA", (width, height), (*_BG, 255))
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    draw = ImageDraw.Draw(img)

    # Clean layout margins (extra right gutter for TradingView price-pill stack)
    top_h = 34
    btm_h = 44
    left_m = 18
    right_m = 126
    plot_x0 = left_m
    plot_x1 = width - right_m
    plot_y0 = top_h + 12
    plot_y1 = height - btm_h
    plot_w = plot_x1 - plot_x0
    plot_h = plot_y1 - plot_y0

    # Minimal TradingView top strip
    draw.rectangle([0, 0, width, top_h], fill=(*_HEADER_BG, 255))
    draw.line([(0, top_h), (width, top_h)], fill=(*_GRID, 255), width=1)
    now_ist_top = datetime.now(_IST).strftime("%b %d, %Y %H:%M IST")
    top_meta = f"TradeAI PRO  ·  {now_ist_top}  ·  PAPER ONLY"
    if source_label:
        top_meta += f"  ·  {source_label}"
    draw.text((left_m, 10), top_meta, font=fonts["xs"], fill=(*_MUTED, 255))

    # Active Order Blocks (strict completed-bar, zero lookahead)
    ob_zones = detect_order_block_zones(all_bars, lookback=55) if len(all_bars) >= 12 else []

    # Price domain
    lvl_vals = [v for v in (entry, sl, orig_sl, tp1, tp2, focus_price or 0.0) if v and v > 0]
    if has_candles:
        lows = [float(b["l"]) for b in slice_bars]
        highs = [float(b["h"]) for b in slice_bars]
        lo_p = min(min(lows), min(lvl_vals)) if lvl_vals else min(lows)
        hi_p = max(max(highs), max(lvl_vals)) if lvl_vals else max(highs)
    elif lvl_vals:
        lo_p, hi_p = min(lvl_vals), max(lvl_vals)
    else:
        lo_p, hi_p = 0.0, 1.0
    raw_span = max(hi_p - lo_p, max(hi_p * 0.002, 1e-8))
    lo_p -= raw_span * 0.12
    hi_p += raw_span * 0.17
    span = max(hi_p - lo_p, 1e-8)

    def py(price: float) -> float:
        return plot_y0 + ((hi_p - price) / span) * plot_h

    # Faint horizontal gridlines (grid text drawn AFTER pills so zero overlap!)
    grid_rows: List[Tuple[float, float]] = []
    for k in range(8):
        gy = plot_y0 + (plot_h * k) / 7.0
        gp = hi_p - (span * k) / 7.0
        draw.line([(plot_x0, gy), (plot_x1, gy)], fill=(*_GRID, 255), width=1)
        grid_rows.append((gy, gp))

    draw.line([(plot_x1, plot_y0 - 4), (plot_x1, plot_y1)], fill=(*_BORDER, 255), width=1)
    draw.line([(plot_x0, plot_y1), (plot_x1, plot_y1)], fill=(*_BORDER, 255), width=1)

    pills: List[Dict[str, Any]] = []
    ema50_last: Optional[float] = None
    ema200_last: Optional[float] = None

    if has_candles:
        n = len(slice_bars)
        offset = len(all_bars) - n
        candle_zone_w = int(plot_w * 0.72)
        slot = candle_zone_w / float(n)
        body_w = max(3, min(11, int(round(slot * 0.62))))

        def bar_cx(idx: int) -> float:
            return plot_x0 + (idx + 0.5) * slot

        # 1. Order Block zones extended right past active R:R box (TradingView green/red band!)
        for z in ob_zones:
            vis_start = max(0, int(z["start_ix"]) - offset)
            zx0 = bar_cx(vis_start)
            zx1 = plot_x1 - int(plot_w * 0.08)
            zy_hi = py(float(z["high"]))
            zy_lo = py(float(z["low"]))
            if zy_lo < plot_y0 or zy_hi > plot_y1:
                continue
            zcol = _BULL if z["kind"] == "BULL_OB" else _BEAR
            od.rectangle([zx0, max(plot_y0, zy_hi), zx1, min(plot_y1, zy_lo)], fill=(*zcol, 34), outline=(*zcol, 175), width=1)
            tag_lbl = "BULL OB" if z["kind"] == "BULL_OB" else "BEAR OB"
            ttw = od.textlength(tag_lbl, font=fonts["xs"])
            tx_ob = max(zx0 + 5, zx1 - ttw - 6)
            od.text((tx_ob, max(plot_y0 + 2, zy_hi + 2)), tag_lbl, font=fonts["xs"], fill=(*zcol, 225))

        # 2. TradingView-style dual-tone R:R Position Box anchored at actual entry bar
        en_ix, anchor_out_of_window = _resolve_entry_anchor(slice_bars, alert)
        box_x0 = bar_cx(en_ix)
        box_x1 = min(plot_x1 - 16, max(box_x0 + 170, bar_cx(n - 1) + slot * 7))

        if not anchor_out_of_window:
            if entry > 0 and sl > 0:
                y_en, y_sl = py(entry), py(sl)
                od.rectangle([box_x0, min(y_en, y_sl), box_x1, max(y_en, y_sl)], fill=(*_BEAR, 46), outline=(*_BEAR, 130), width=1)
            if entry > 0 and reward_top > 0:
                y_en, y_tp2 = py(entry), py(reward_top)
                od.rectangle([box_x0, min(y_en, y_tp2), box_x1, max(y_en, y_tp2)], fill=(*_BULL, 28), outline=(*_BULL, 120), width=1)
            if entry > 0 and tp1 > 0:
                y_en, y_tp1 = py(entry), py(tp1)
                od.rectangle([box_x0, min(y_en, y_tp1), box_x1, max(y_en, y_tp1)], fill=(*_BULL, 42))

            # 3. Inner filled progress box + diagonal dotted Entry->Current/Exit path!
            last_close = float(slice_bars[-1]["c"])
            target_px = float(focus_price) if (focus_price is not None and focus_price > 0) else last_close
            target_cx = bar_cx(n - 1)
            if entry > 0 and target_px > 0 and en_ix < n - 1:
                fav = (target_px >= entry) if direction == "LONG" else (target_px <= entry)
                pcol = _BULL if fav else _BEAR
                od.rectangle(
                    [box_x0, min(py(entry), py(target_px)), target_cx, max(py(entry), py(target_px))],
                    fill=(*pcol, 48),
                )
                _draw_dashed_line_pil(od, box_x0, py(entry), target_cx, py(target_px), (*_MUTED, 220), width=1, dash=5, gap=4)
        else:
            last_close = float(slice_bars[-1]["c"])
            od.text(
                (plot_x0 + 4, plot_y0 + 20),
                "Historical entry older than snapshot window — see levels on right axis",
                font=fonts["xs"],
                fill=(*_WARN, 235),
            )

        # 4. EMA 50 (coral-red) & EMA 200 (royal-blue) smooth lines
        full_closes = [float(b["c"]) for b in all_bars]
        for period, ecol, slot_name in ((50, _EMA50, "ema50"), (200, _EMA200, "ema200")):
            es = _ema(full_closes, period)
            pts: List[Tuple[float, float]] = []
            for i in range(n):
                ev = es[offset + i]
                if ev is not None:
                    pts.append((bar_cx(i), py(ev)))
            if len(pts) >= 2:
                od.line(pts, fill=(*ecol, 240), width=2, joint="curve")
            last_ev = es[-1] if es else None
            if last_ev is not None:
                if slot_name == "ema50":
                    ema50_last = last_ev
                else:
                    ema200_last = last_ev

        # Composite translucent zones + EMAs cleanly behind/around candles
        img = Image.alpha_composite(img, overlay)
        draw = ImageDraw.Draw(img)

        # 5. Crisp Candles on top
        for i, b in enumerate(slice_bars):
            cx = bar_cx(i)
            o_p, h_p, l_p, c_p = float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"])
            col = _BULL if c_p >= o_p else _BEAR
            yh, yl = py(h_p), py(l_p)
            yo, yc = py(o_p), py(c_p)
            draw.line([(cx, yh), (cx, yl)], fill=(*col, 255), width=1)
            half = body_w / 2.0
            top_b = min(yo, yc)
            bot_b = max(top_b + 1.5, max(yo, yc))
            draw.rectangle([cx - half, top_b, cx + half, bot_b], fill=(*col, 255))

        # 6. Last close dotted line + countdown pill
        last_o = float(slice_bars[-1]["o"])
        last_col = _BULL if last_close >= last_o else _BEAR
        _draw_dashed_line_pil(draw, plot_x0, py(last_close), plot_x1, py(last_close), (*last_col, 190), width=1, dash=2, gap=3)
        cd = _resolve_countdown_str(slice_bars[-1].get("t"), tf, status)
        live_lbl = f"{_fmt_px(last_close, sym)}"
        pills.append({
            "y_raw": py(last_close),
            "label": live_lbl,
            "sub": cd,
            "bg": last_col,
            "fg": _WHITE,
            "priority": 1,
            "h": 30 if cd else 19,
        })

        # 7. Bottom time ticks (12h AM/PM IST)
        tick_idxs = sorted({int(round(i * (n - 1) / 5.0)) for i in range(6)})
        for idx in tick_idxs:
            lbl = _format_axis_time(slice_bars[idx].get("t"), tf)
            if not lbl:
                continue
            cx = bar_cx(idx)
            tw = draw.textlength(lbl, font=fonts["xs"])
            tx = max(plot_x0, min(plot_x1 - tw, cx - tw / 2.0))
            draw.text((tx, plot_y1 + 7), lbl, font=fonts["xs"], fill=(*_MUTED, 255))

        # Optional honest event marker dot ONLY when real event risk flag is active on alert
        if bool(alert.get("event_risk_active")) or str(alert.get("news_impact") or "").upper() in ("HIGH", "CRITICAL"):
            ex_c = bar_cx(n - 1)
            draw.ellipse([ex_c - 6, plot_y1 - 6, ex_c + 6, plot_y1 + 6], fill=(*_EVENT_DOT, 255), outline=(*_BG, 255), width=2)

        # Floating TradingView-style OHLC legend (top-left of plot, no heavy box)
        lb = slice_bars[-1]
        chg_pct = ((float(lb["c"]) - float(lb["o"])) / float(lb["o"]) * 100.0) if float(lb["o"]) > 0 else 0.0
        chg_col = _BULL if chg_pct >= 0 else _BEAR
        legend_title = f"{sym} · {tf} · {mkt} · {direction}"
        draw.text((plot_x0 + 4, plot_y0 - 4), legend_title, font=fonts["md_b"], fill=(*_TEXT, 255))
        ltw = draw.textlength(legend_title, font=fonts["md_b"])
        ohlc_txt = f"  O {_fmt_px(float(lb['o']), sym)}  H {_fmt_px(float(lb['h']), sym)}  L {_fmt_px(float(lb['l']), sym)}  C {_fmt_px(float(lb['c']), sym)}  ({chg_pct:+.2f}%)"
        draw.text((plot_x0 + 8 + ltw, plot_y0 - 3), ohlc_txt, font=fonts["sm"], fill=(*chg_col, 255))
        # Status pill next to legend if fits
        badge_x = plot_x0 + 18 + ltw + draw.textlength(ohlc_txt, font=fonts["sm"])
        if badge_x + 120 < plot_x1:
            btw = draw.textlength(ev_lbl, font=fonts["xs"]) + 12
            bcol = _BULL if "TP" in ev_lbl else (_BEAR if "SL" in ev_lbl else _ENTRY_PILL)
            draw.rounded_rectangle([badge_x, plot_y0 - 4, badge_x + btw, plot_y0 + 14], radius=4, fill=(*bcol, 255))
            draw.text((badge_x + 6, plot_y0 - 1), ev_lbl, font=fonts["xs"], fill=(*_WHITE, 255))

        if ema50_last is not None and plot_y0 <= py(ema50_last) <= plot_y1:
            pills.append({"y_raw": py(ema50_last), "label": _fmt_px(ema50_last, sym), "sub": "", "bg": _EMA50, "fg": _WHITE, "priority": 4, "h": 18})
        if ema200_last is not None and plot_y0 <= py(ema200_last) <= plot_y1:
            pills.append({"y_raw": py(ema200_last), "label": _fmt_px(ema200_last, sym), "sub": "", "bg": _EMA200, "fg": _WHITE, "priority": 4, "h": 18})
    else:
        # Honest levels-only fallback (no fake candles!)
        box_x0 = plot_x0 + plot_w * 0.24
        box_x1 = plot_x1 - 24
        if entry > 0 and sl > 0:
            od.rectangle([box_x0, min(py(entry), py(sl)), box_x1, max(py(entry), py(sl))], fill=(*_BEAR, 50), outline=(*_BEAR, 150), width=1)
        if entry > 0 and reward_top > 0:
            od.rectangle([box_x0, min(py(entry), py(reward_top)), box_x1, max(py(entry), py(reward_top))], fill=(*_BULL, 34), outline=(*_BULL, 140), width=1)
        if entry > 0 and tp1 > 0:
            od.rectangle([box_x0, min(py(entry), py(tp1)), box_x1, max(py(entry), py(tp1))], fill=(*_BULL, 46))
        img = Image.alpha_composite(img, overlay)
        draw = ImageDraw.Draw(img)
        draw.text((plot_x0 + 12, plot_y0 - 2), f"{sym} · {tf} · {mkt} · {direction}  ({ev_lbl})", font=fonts["md_b"], fill=(*_TEXT, 255))
        draw.text((plot_x0 + 12, plot_y0 + 22), "NO LIVE CANDLES — PAPER LEVELS ONLY", font=fonts["sm_b"], fill=(*_WARN, 255))

    # Dashed Entry / SL / TP1 / TP2 horizontal lines + subtle box-edge tags
    lvl_specs = [
        ("TP2", tp2, _BULL, 3, f"1:{rr2}" if rr2 is not None else ""),
        ("TP1", tp1, _BULL, 2, f"1:{rr1}" if rr1 is not None else ""),
        ("EN", entry, _ENTRY_PILL, 2, ""),
        ("SL", sl, _BEAR, 2, ""),
    ]
    for tag, price, pcol, prio, rr_note in lvl_specs:
        if price <= 0:
            continue
        yl = py(price)
        _draw_dashed_line_pil(draw, box_x0, yl, plot_x1, yl, (*(pcol if pcol != _ENTRY_PILL else _ENTRY), 215), width=1, dash=6, gap=4)
        in_lbl = f"{tag} {_fmt_px(price, sym)}" + (f" ({rr_note})" if rr_note else "")
        itw = draw.textlength(in_lbl, font=fonts["xs"])
        draw.text((max(box_x0 + 4, box_x1 - itw - 6), max(plot_y0 + 14, yl - 15)), in_lbl, font=fonts["xs"], fill=(*_WHITE, 235))
        pills.append({"y_raw": yl, "label": f"{_fmt_px(price, sym)}", "sub": "", "tag": tag, "bg": pcol, "fg": _WHITE, "priority": prio, "h": 18})

    # Resolve right-axis pill collisions cleanly
    resolved = _resolve_pill_positions(pills, plot_y0 + 10, plot_y1 - 10, min_gap=20)
    # Draw subtle axis grid ticks ONLY where no pill sits
    for gy, gp in grid_rows:
        if all(abs(gy - p["y"]) >= (p["h"] / 2 + 8) for p in resolved):
            draw.text((plot_x1 + 8, gy - 6), _fmt_px(gp, sym), font=fonts["xs"], fill=(*_MUTED, 255))

    for p in resolved:
        ph = p["h"]
        y0 = int(round(p["y"] - ph / 2))
        y1 = y0 + ph
        draw.rounded_rectangle([plot_x1 + 3, y0, width - 6, y1], radius=3, fill=(*p["bg"], 255))
        txt = f"{p['tag']} {p['label']}" if p.get("tag") else p["label"]
        if p.get("sub"):
            draw.text((plot_x1 + 8, y0 + 2), txt, font=fonts["xs"], fill=(*p["fg"], 255))
            draw.text((plot_x1 + 8, y0 + 15), p["sub"], font=fonts["xs"], fill=(241, 245, 249, 235))
        else:
            draw.text((plot_x1 + 8, y0 + 3), txt, font=fonts["xs"], fill=(*p["fg"], 255))

    # Subtle bottom-left watermark footer
    draw.line([(0, height - 24), (width, height - 24)], fill=(*_GRID, 255), width=1)
    wm_parts = ["TradeAI PRO", "Paper Only (Not Financial Advice)"]
    if rr1 is not None:
        wm_parts.insert(1, f"R:R 1:{rr1}")
    draw.text((left_m, height - 18), "  ·  ".join(wm_parts), font=fonts["xs"], fill=(*_MUTED, 255))

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


class _NumpyCanvas:
    """Zero-dependency fallback PNG canvas (used only if Pillow is unavailable)."""

    def __init__(self, width: int, height: int, bg: Tuple[int, int, int] = _BG) -> None:
        self.w = int(width)
        self.h = int(height)
        self.buf = np.empty((self.h, self.w, 3), dtype=np.uint8)
        self.buf[:, :] = bg

    def fill_rect(self, x0: int, y0: int, x1: int, y1: int, color: Tuple[int, int, int], alpha: float = 1.0) -> None:
        ax0, ax1 = max(0, min(self.w, int(min(x0, x1)))), max(0, min(self.w, int(max(x0, x1))))
        ay0, ay1 = max(0, min(self.h, int(min(y0, y1)))), max(0, min(self.h, int(max(y0, y1))))
        if ax1 <= ax0 or ay1 <= ay0 or alpha <= 0:
            return
        if alpha >= 0.999:
            self.buf[ay0:ay1, ax0:ax1] = color
        else:
            patch = self.buf[ay0:ay1, ax0:ax1].astype(np.float32)
            self.buf[ay0:ay1, ax0:ax1] = np.clip(patch * (1.0 - alpha) + np.array(color, dtype=np.float32) * alpha, 0, 255).astype(np.uint8)

    def draw_text(self, x: int, y: int, s: str, color: Tuple[int, int, int] = _TEXT, scale: int = 1) -> None:
        cx, cy, sc = int(x), int(y), max(1, int(scale))
        for ch in str(s or "").upper():
            glyph = _FONT_5X7.get(ch, _FONT_5X7[" "])
            for ry, row in enumerate(glyph):
                for rx, bit in enumerate(row):
                    if bit == "1":
                        self.fill_rect(cx + rx * sc, cy + ry * sc, cx + (rx + 1) * sc, cy + (ry + 1) * sc, color)
            cx += 6 * sc

    def to_png_bytes(self) -> bytes:
        raw_rows = np.concatenate([np.zeros((self.h, 1), dtype=np.uint8), self.buf.reshape(self.h, self.w * 3)], axis=1).tobytes()
        comp = zlib.compress(raw_rows, level=6)

        def _chunk(ctype: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

        return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0)) + _chunk(b"IDAT", comp) + _chunk(b"IEND", b"")


def _render_with_numpy_fallback(
    alert: Dict[str, Any],
    slice_bars: List[Dict[str, Any]],
    *,
    event_type: Optional[str],
    width: int,
    height: int,
) -> bytes:
    cv = _NumpyCanvas(width, height, _BG)
    sym = str(alert.get("symbol") or "UNKNOWN").upper()
    tf = str(alert.get("timeframe") or "1h").upper()
    direction = str(alert.get("direction") or "LONG").upper()
    entry = float(alert.get("entry") or 0.0)
    sl = float(alert.get("current_sl") if alert.get("current_sl") is not None else (alert.get("original_sl") or 0.0))
    tp1 = float(alert.get("tp1") or 0.0)
    tp2_raw = float(alert.get("tp2") or 0.0)
    tp2 = tp2_raw if _has_distinct_tp2(tp1, tp2_raw) else 0.0
    reward_top = tp2 if tp2 > 0 else tp1
    cv.draw_text(18, 16, f"{sym} {tf} {direction} {str(event_type or alert.get('status') or '')}", _TEXT, scale=2)
    lvls = [v for v in (entry, sl, tp1, tp2) if v > 0]
    if slice_bars:
        lo_p = min(min(float(b["l"]) for b in slice_bars), min(lvls) if lvls else 0.0)
        hi_p = max(max(float(b["h"]) for b in slice_bars), max(lvls) if lvls else 1.0)
    else:
        lo_p, hi_p = (min(lvls), max(lvls)) if lvls else (0.0, 1.0)
    span = max(hi_p - lo_p, 1e-8)
    y0, y1 = 64, height - 54
    py = lambda p: int(round(y0 + ((hi_p - p) / span) * (y1 - y0)))
    bx0, bx1 = int(width * 0.58), width - 150
    if entry > 0 and sl > 0:
        cv.fill_rect(bx0, py(entry), bx1, py(sl), _BEAR, 0.25)
    if entry > 0 and reward_top > 0:
        cv.fill_rect(bx0, py(entry), bx1, py(reward_top), _BULL, 0.18)
    if slice_bars:
        slot = (width - 170) * 0.72 / max(1, len(slice_bars))
        for i, b in enumerate(slice_bars):
            cx = int(18 + (i + 0.5) * slot)
            col = _BULL if float(b["c"]) >= float(b["o"]) else _BEAR
            cv.fill_rect(cx, py(float(b["h"])), cx + 1, py(float(b["l"])) + 1, col)
            cv.fill_rect(cx - 2, py(max(float(b["o"]), float(b["c"]))), cx + 3, py(min(float(b["o"]), float(b["c"]))) + 1, col)
    else:
        cv.draw_text(18, 70, "NO LIVE CANDLES - PAPER LEVELS ONLY", _WARN, scale=1)
    for tag, px, col in (("EN", entry, _ENTRY_PILL), ("SL", sl, _BEAR), ("TP1", tp1, _BULL), ("TP2", tp2, _BULL)):
        if px > 0:
            cv.fill_rect(bx1 + 6, py(px) - 7, width - 10, py(px) + 7, col)
            cv.draw_text(bx1 + 10, py(px) - 3, f"{tag} {_fmt_px(px, sym)}", _WHITE, scale=1)
    cv.draw_text(18, height - 18, "TRADEAI PRO  |  PAPER ONLY (NOT FINANCIAL ADVICE)", _MUTED, scale=1)
    return cv.to_png_bytes()


def fetch_candles_for_snapshot(alert: Dict[str, Any], max_bars: int = 80) -> Tuple[List[Dict[str, Any]], str]:
    """Fetch real completed OHLCV bars (220+ for EMA 50/200 & OB zones; zero synthetic fallback)."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return [], "PYTEST_SKIP"
    sym = str(alert.get("symbol") or "").strip().upper()
    mkt = str(alert.get("market") or "CRYPTO").strip().upper()
    tf = str(alert.get("timeframe") or "1h").strip().lower()
    if tf == "1day":
        tf = "1d"
    if not sym:
        return [], "NO_SYMBOL"
    fetch_lim = max(max_bars + 200, 272)
    try:
        from scripts.evaluate_signal_edge import _drop_forming_bars, _fetch_binance, _fetch_yahoo_chart

        bars = None
        src = "UNKNOWN"
        if mkt == "CRYPTO" or (mkt == "" and sym.endswith("USDT")):
            b_sym = sym.replace("/", "")
            if not b_sym.endswith("USDT"):
                b_sym = f"{b_sym}USDT"
            b_tf = tf if tf in ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d") else "1h"
            exit_sec = _resolve_exit_ts_sec(alert)
            end_ms = int((exit_sec + 10 * _tf_seconds(b_tf)) * 1000) if exit_sec else None
            bars = _fetch_binance(b_sym, b_tf, fetch_lim, end_time_ms=end_ms)
            src = "BINANCE_SPOT"
        elif mkt == "FOREX" or "/" in sym:
            c = sym.replace("/", "").replace("_", "")
            yf_sym = f"{c}=X" if len(c) == 6 and not c.endswith("=X") else sym
            yf_tf = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "4h": "60m", "1d": "1d"}.get(tf, "60m")
            rng = "5d" if yf_tf in ("5m", "15m", "30m") else ("60d" if yf_tf != "1d" else "1y")
            bars = _fetch_yahoo_chart(yf_sym, rng, yf_tf, fetch_lim)
            src = "YAHOO_FX"
        elif mkt == "COMMODITY":
            yf_map = {"GOLD": "GC=F", "SILVER": "SI=F", "CRUDEOIL": "CL=F", "BRENT": "BZ=F", "NATURALGAS": "NG=F", "COPPER": "HG=F"}
            yf_tf = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "4h": "60m", "1d": "1d"}.get(tf, "60m")
            rng = "5d" if yf_tf in ("5m", "15m", "30m") else ("60d" if yf_tf != "1d" else "1y")
            bars = _fetch_yahoo_chart(yf_map.get(sym, sym), rng, yf_tf, fetch_lim)
            src = "YAHOO_COMM"
        else:
            yf_sym = sym if sym.endswith(".NS") or sym.startswith("^") else f"{sym}.NS"
            yf_tf = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "1d": "1d"}.get(tf, "60m")
            bars = _fetch_yahoo_chart(yf_sym, "60d" if yf_tf != "1d" else "1y", yf_tf, fetch_lim)
            src = "YAHOO_NSE"

        if not bars or not bars.get("c"):
            return [], "DATA_UNAVAILABLE"
        bars, _ = _drop_forming_bars(bars, tf)
        n = len(bars.get("c") or [])
        if n < 2:
            return [], "DATA_UNAVAILABLE"
        out: List[Dict[str, Any]] = []
        ts_list = bars.get("t") or []
        for i in range(n):
            out.append({
                "t": ts_list[i] if i < len(ts_list) else None,
                "o": float(bars["o"][i]),
                "h": float(bars["h"][i]),
                "l": float(bars["l"][i]),
                "c": float(bars["c"][i]),
                "v": float(bars["v"][i]) if bars.get("v") and i < len(bars["v"]) else 0.0,
            })
        return out, src
    except Exception as exc:
        logger.debug("[ChartSnapshot] OHLCV fetch failed for %s: %s", sym, exc)
        return [], "DATA_UNAVAILABLE"


def render_trade_snapshot_png(
    alert: Dict[str, Any],
    candles: Optional[Sequence[Dict[str, Any]]] = None,
    *,
    event_type: Optional[str] = None,
    source_label: str = "",
    focus_price: Optional[float] = None,
    width: int = 1280,
    height: int = 720,
    visible_bars: int = 72,
    use_pillow: bool = True,
) -> bytes:
    """Render a TradingView-style v2 PNG snapshot (Pillow primary, pure-NumPy fallback)."""
    all_bars = [b for b in (candles or []) if isinstance(b, dict) and float(b.get("c") or 0) > 0]
    slice_bars = all_bars[-visible_bars:] if len(all_bars) > visible_bars else all_bars
    if use_pillow:
        try:
            import PIL  # noqa: F401

            return _render_with_pillow(
                alert,
                all_bars,
                slice_bars,
                event_type=event_type,
                source_label=source_label,
                focus_price=focus_price,
                width=width,
                height=height,
            )
        except Exception as exc:
            logger.debug("[ChartSnapshot] Pillow render unavailable, falling back to NumPy: %s", exc)
    return _render_with_numpy_fallback(alert, slice_bars, event_type=event_type, width=width, height=height)
