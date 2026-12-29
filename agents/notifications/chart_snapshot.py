"""Zero-dependency TradingView-style candlestick PNG snapshot renderer for Telegram alerts.

Uses only Python stdlib (struct, zlib, math) + NumPy (no Pillow, Matplotlib, or Chromium),
keeping memory footprint < 2 MB inside Render Free 512 MB RAM limits.
Never fabricates candles: if live OHLCV fetch fails, renders an honest levels-only R:R card.
"""
from __future__ import annotations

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

# Built-in crisp 5x7 uppercase/symbol bitmap glyphs (no .ttf dependency on Windows/Linux).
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
    "*": ("00000", "10101", "01110", "11111", "01110", "10101", "00000"),
    ">": ("10000", "01000", "00100", "00010", "00100", "01000", "10000"),
    "<": ("00001", "00010", "00100", "01000", "00100", "00010", "00001"),
    "=": ("00000", "00000", "11111", "00000", "11111", "00000", "00000"),
}

# Colors (Obsidian TradingView dark palette)
_BG = (11, 15, 23)         # #0b0f17
_HEADER_BG = (15, 22, 34)  # #0f1622
_GRID = (28, 37, 54)       # #1c2536
_BORDER = (43, 55, 76)     # #2b374c
_TEXT = (226, 232, 240)    # #e2e8f0
_MUTED = (148, 163, 184)   # #94a3b8
_BULL = (8, 153, 129)      # #089981
_BEAR = (242, 54, 69)      # #f23645
_EMA50 = (239, 68, 68)     # #ef4444
_EMA200 = (59, 130, 246)   # #3b82f6
_ENTRY = (148, 163, 184)   # #94a3b8
_ENTRY_PILL = (51, 65, 85) # #334155
_WARN = (245, 158, 11)     # #f59e0b
_WHITE = (255, 255, 255)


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


class _Canvas:
    """Fast RGB NumPy framebuffer with alpha blending, lines, dashed lines, and 5x7 bitmap text."""

    def __init__(self, width: int, height: int, bg: Tuple[int, int, int] = _BG) -> None:
        self.w = int(width)
        self.h = int(height)
        self.buf = np.empty((self.h, self.w, 3), dtype=np.uint8)
        self.buf[:, :] = bg

    def fill_rect(
        self,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        color: Tuple[int, int, int],
        alpha: float = 1.0,
    ) -> None:
        ax0 = max(0, min(self.w, int(min(x0, x1))))
        ax1 = max(0, min(self.w, int(max(x0, x1))))
        ay0 = max(0, min(self.h, int(min(y0, y1))))
        ay1 = max(0, min(self.h, int(max(y0, y1))))
        if ax1 <= ax0 or ay1 <= ay0 or alpha <= 0:
            return
        if alpha >= 0.999:
            self.buf[ay0:ay1, ax0:ax1] = color
        else:
            patch = self.buf[ay0:ay1, ax0:ax1].astype(np.float32)
            col = np.array(color, dtype=np.float32)
            self.buf[ay0:ay1, ax0:ax1] = np.clip(patch * (1.0 - alpha) + col * alpha, 0, 255).astype(np.uint8)

    def rect_border(self, x0: int, y0: int, x1: int, y1: int, color: Tuple[int, int, int], alpha: float = 1.0) -> None:
        self.fill_rect(x0, y0, x1, y0 + 1, color, alpha)
        self.fill_rect(x0, y1 - 1, x1, y1, color, alpha)
        self.fill_rect(x0, y0, x0 + 1, y1, color, alpha)
        self.fill_rect(x1 - 1, y0, x1, y1, color, alpha)

    def hline_dashed(
        self,
        x0: int,
        x1: int,
        y: int,
        color: Tuple[int, int, int],
        dash: int = 5,
        gap: int = 4,
        alpha: float = 0.85,
    ) -> None:
        if y < 0 or y >= self.h:
            return
        step = max(2, dash + gap)
        for x in range(int(min(x0, x1)), int(max(x0, x1)), step):
            self.fill_rect(x, y, min(x + dash, int(max(x0, x1))), y + 1, color, alpha)

    def draw_line(
        self,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        color: Tuple[int, int, int],
        thickness: int = 1,
    ) -> None:
        dx = x1 - x0
        dy = y1 - y0
        steps = max(abs(dx), abs(dy), 1)
        xs = np.linspace(x0, x1, steps + 1).astype(np.int32)
        ys = np.linspace(y0, y1, steps + 1).astype(np.int32)
        half = max(0, thickness // 2)
        for off in range(-half, thickness - half):
            px = np.clip(xs, 0, self.w - 1)
            py = np.clip(ys + off, 0, self.h - 1)
            self.buf[py, px] = color

    def text_width(self, s: str, scale: int = 1) -> int:
        if not s:
            return 0
        return len(s) * 6 * scale - scale

    def draw_text(
        self,
        x: int,
        y: int,
        s: str,
        color: Tuple[int, int, int] = _TEXT,
        scale: int = 1,
    ) -> None:
        txt = str(s or "").upper()
        cx = int(x)
        cy = int(y)
        sc = max(1, int(scale))
        for ch in txt:
            glyph = _FONT_5X7.get(ch, _FONT_5X7.get("-", _FONT_5X7[" "]))
            for ry, row in enumerate(glyph):
                py0 = cy + ry * sc
                py1 = py0 + sc
                if py1 <= 0 or py0 >= self.h:
                    continue
                for rx, bit in enumerate(row):
                    if bit == "1":
                        px0 = cx + rx * sc
                        px1 = px0 + sc
                        if px1 > 0 and px0 < self.w:
                            self.buf[max(0, py0):min(self.h, py1), max(0, px0):min(self.w, px1)] = color
            cx += 6 * sc

    def draw_pill(
        self,
        x: int,
        yc: int,
        label: str,
        bg: Tuple[int, int, int],
        fg: Tuple[int, int, int] = _WHITE,
        scale: int = 1,
        pad_x: int = 5,
        pad_y: int = 3,
        max_w: int = 132,
    ) -> None:
        tw = self.text_width(label, scale)
        pw = min(max_w, tw + pad_x * 2)
        ph = 7 * scale + pad_y * 2
        y0 = max(2, min(self.h - ph - 2, int(yc - ph // 2)))
        self.fill_rect(x, y0, x + pw, y0 + ph, bg, 0.96)
        self.draw_text(x + pad_x, y0 + pad_y, label, fg, scale)

    def to_png_bytes(self) -> bytes:
        """Encode RGB uint8 buffer to a standards-compliant PNG using stdlib zlib/struct."""
        raw_rows = np.concatenate(
            [np.zeros((self.h, 1), dtype=np.uint8), self.buf.reshape(self.h, self.w * 3)],
            axis=1,
        ).tobytes()
        compressed = zlib.compress(raw_rows, level=6)

        def _chunk(ctype: bytes, data: bytes) -> bytes:
            crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
            return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

        ihdr = struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")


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


def fetch_candles_for_snapshot(alert: Dict[str, Any], max_bars: int = 80) -> Tuple[List[Dict[str, Any]], str]:
    """Fetch real completed OHLCV bars for a snapshot (zero synthetic fallback)."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return [], "PYTEST_SKIP"
    sym = str(alert.get("symbol") or "").strip().upper()
    mkt = str(alert.get("market") or "CRYPTO").strip().upper()
    tf = str(alert.get("timeframe") or "1h").strip().lower()
    if tf == "1day":
        tf = "1d"
    if not sym:
        return [], "NO_SYMBOL"
    try:
        from scripts.evaluate_signal_edge import _drop_forming_bars, _fetch_binance, _fetch_yahoo_chart

        bars = None
        src = "UNKNOWN"
        if mkt == "CRYPTO" or (mkt == "" and sym.endswith("USDT")):
            b_sym = sym.replace("/", "")
            if not b_sym.endswith("USDT"):
                b_sym = f"{b_sym}USDT"
            b_tf = tf if tf in ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d") else "1h"
            bars = _fetch_binance(b_sym, b_tf, max(max_bars + 160, 220))
            src = "BINANCE_SPOT"
        elif mkt == "FOREX" or "/" in sym:
            c = sym.replace("/", "").replace("_", "")
            yf_sym = f"{c}=X" if len(c) == 6 and not c.endswith("=X") else sym
            yf_tf = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "4h": "60m", "1d": "1d"}.get(tf, "60m")
            rng = "5d" if yf_tf in ("5m", "15m", "30m") else ("60d" if yf_tf != "1d" else "1y")
            bars = _fetch_yahoo_chart(yf_sym, rng, yf_tf, max(max_bars + 160, 220))
            src = "YAHOO_FX"
        elif mkt == "COMMODITY":
            yf_map = {"GOLD": "GC=F", "SILVER": "SI=F", "CRUDEOIL": "CL=F", "BRENT": "BZ=F", "NATURALGAS": "NG=F", "COPPER": "HG=F"}
            yf_tf = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "4h": "60m", "1d": "1d"}.get(tf, "60m")
            rng = "5d" if yf_tf in ("5m", "15m", "30m") else ("60d" if yf_tf != "1d" else "1y")
            bars = _fetch_yahoo_chart(yf_map.get(sym, sym), rng, yf_tf, max(max_bars + 160, 220))
            src = "YAHOO_COMM"
        else:
            yf_sym = sym if sym.endswith(".NS") or sym.startswith("^") else f"{sym}.NS"
            yf_tf = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "1d": "1d"}.get(tf, "60m")
            bars = _fetch_yahoo_chart(yf_sym, "60d" if yf_tf != "1d" else "1y", yf_tf, max(max_bars + 160, 220))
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
            t_raw = ts_list[i] if i < len(ts_list) else None
            out.append({
                "t": t_raw,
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
    width: int = 1000,
    height: int = 560,
    visible_bars: int = 64,
) -> bytes:
    """Render a TradingView-style dark candlestick PNG with shaded R:R box and right-axis pills."""
    cv = _Canvas(width, height, _BG)
    sym = str(alert.get("symbol") or "UNKNOWN").upper()
    tf = str(alert.get("timeframe") or "1h").upper()
    mkt = str(alert.get("market") or "PAPER").upper()
    direction = str(alert.get("direction") or "LONG").upper()
    ev_lbl = str(event_type or alert.get("status") or "PENDING").upper().replace("_", " ")

    entry = float(alert.get("entry") or 0.0)
    sl = float(alert.get("current_sl") if alert.get("current_sl") is not None else (alert.get("original_sl") or 0.0))
    orig_sl = float(alert.get("original_sl") if alert.get("original_sl") is not None else sl)
    tp1 = float(alert.get("tp1") or 0.0)
    tp2 = float(alert.get("tp2") or tp1 or 0.0)
    rr1 = alert.get("rr_tp1")
    rr2 = alert.get("rr_tp2")

    # Layout bounds (ample bottom space so time ticks never collide with footer)
    top_h = 46
    btm_h = 46
    left_m = 14
    right_m = 144
    plot_x0 = left_m
    plot_x1 = width - right_m
    plot_y0 = top_h + 10
    plot_y1 = height - btm_h
    plot_w = max(100, plot_x1 - plot_x0)
    plot_h = max(100, plot_y1 - plot_y0)

    # Header bar
    cv.fill_rect(0, 0, width, top_h, _HEADER_BG)
    cv.fill_rect(0, top_h, width, top_h + 1, _BORDER)
    dir_col = _BULL if direction == "LONG" else _BEAR
    header_txt = f"{sym}  {tf}  {direction}  {mkt}"
    cv.draw_text(14, 10, header_txt, _TEXT, scale=2)
    pill_x = 14 + cv.text_width(header_txt, 2) + 12
    if pill_x < width - 220:
        cv.draw_pill(pill_x, 17, ev_lbl[:22], dir_col if "TP" in ev_lbl else (_BEAR if "SL" in ev_lbl else _ENTRY_PILL), _WHITE, scale=1, pad_x=6, pad_y=4, max_w=200)

    sub_parts = [f"PAPER ONLY"]
    if rr1 is not None:
        sub_parts.append(f"RR1 1:{rr1}")
    if rr2 is not None:
        sub_parts.append(f"RR2 1:{rr2}")
    if source_label:
        sub_parts.append(source_label)
    cv.draw_text(14, 32, " | ".join(sub_parts), _MUTED, scale=1)

    all_bars = [b for b in (candles or []) if isinstance(b, dict) and float(b.get("c") or 0) > 0]
    slice_bars = all_bars[-visible_bars:] if len(all_bars) > visible_bars else all_bars
    has_candles = len(slice_bars) >= 2

    # Compute price domain (include candles + Entry/SL/TP1/TP2 with comfortable padding)
    lvl_vals = [v for v in (entry, sl, orig_sl, tp1, tp2) if v > 0]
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
    hi_p += raw_span * 0.12
    span = max(hi_p - lo_p, 1e-8)

    def py(price: float) -> int:
        return int(round(plot_y0 + ((hi_p - price) / span) * plot_h))

    # Horizontal price grid lines (axis numbers drawn AFTER pill collision check)
    grid_rows: List[Tuple[int, float]] = []
    for k in range(7):
        gy = int(plot_y0 + (plot_h * k) / 6)
        gp = hi_p - (span * k) / 6
        cv.fill_rect(plot_x0, gy, plot_x1, gy + 1, _GRID)
        grid_rows.append((gy, gp))

    # Right axis vertical divider
    cv.fill_rect(plot_x1, plot_y0 - 4, plot_x1 + 1, plot_y1 + 2, _BORDER)
    cv.fill_rect(plot_x0, plot_y1, plot_x1, plot_y1 + 1, _BORDER)

    # Reserve right 24% of plot for projected R:R box just like TradingView!
    box_x0 = plot_x0 + int(plot_w * 0.56)
    box_x1 = plot_x1 - 6
    if has_candles:
        n = len(slice_bars)
        candle_zone_w = max(80, int(plot_w * 0.78))
        slot = candle_zone_w / float(n)
        body_w = max(2, min(11, int(round(slot * 0.62))))
        box_x0 = plot_x0 + int(max(0.0, (n - 10) * slot))
        box_x1 = plot_x1 - 8

        # Shaded TradingView-style Position Box behind candles
        if entry > 0 and sl > 0:
            y_en, y_sl = py(entry), py(sl)
            cv.fill_rect(box_x0, y_en, box_x1, y_sl, _BEAR, alpha=0.22)
            cv.rect_border(box_x0, min(y_en, y_sl), box_x1, max(y_en, y_sl), _BEAR, alpha=0.45)
        if entry > 0 and tp2 > 0:
            y_en, y_tp2 = py(entry), py(tp2)
            cv.fill_rect(box_x0, y_en, box_x1, y_tp2, _BULL, alpha=0.14)
            cv.rect_border(box_x0, min(y_en, y_tp2), box_x1, max(y_en, y_tp2), _BULL, alpha=0.40)
        if entry > 0 and tp1 > 0:
            y_en, y_tp1 = py(entry), py(tp1)
            cv.fill_rect(box_x0, y_en, box_x1, y_tp1, _BULL, alpha=0.16)

        # Candles
        for i, b in enumerate(slice_bars):
            cx = int(round(plot_x0 + (i + 0.5) * slot))
            o_p, h_p, l_p, c_p = float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"])
            col = _BULL if c_p >= o_p else _BEAR
            yh, yl = py(h_p), py(l_p)
            yo, yc_p = py(o_p), py(c_p)
            cv.fill_rect(cx, yh, cx + 1, yl + 1, col)
            half = max(1, body_w // 2)
            cv.fill_rect(cx - half, min(yo, yc_p), cx + half + 1, max(yo, yc_p) + 1, col)

        # EMA 50 & EMA 200 computed over full fetched history
        full_closes = [float(b["c"]) for b in all_bars]
        offset = len(all_bars) - n
        for period, ecol in ((50, _EMA50), (200, _EMA200)):
            es = _ema(full_closes, period)
            pts: List[Tuple[int, int]] = []
            for i in range(n):
                ev = es[offset + i]
                if ev is not None:
                    cx = int(round(plot_x0 + (i + 0.5) * slot))
                    pts.append((cx, py(ev)))
            for j in range(1, len(pts)):
                cv.draw_line(pts[j - 1][0], pts[j - 1][1], pts[j][0], pts[j][1], ecol, thickness=2)

        # Last close dashed line
        last_c = float(slice_bars[-1]["c"])
        last_o = float(slice_bars[-1]["o"])
        last_col = _BULL if last_c >= last_o else _BEAR
        cv.hline_dashed(plot_x0, plot_x1, py(last_c), last_col, dash=2, gap=3, alpha=0.65)
        cv.draw_pill(plot_x1 + 4, py(last_c), _fmt_px(last_c, sym), last_col, _WHITE, scale=1, pad_x=5, pad_y=2)

        # Time ticks along bottom axis (IST)
        for idx in sorted({0, n // 3, (2 * n) // 3, n - 1}):
            t_raw = slice_bars[idx].get("t")
            lbl = ""
            if isinstance(t_raw, datetime):
                dt = t_raw if t_raw.tzinfo else t_raw.replace(tzinfo=timezone.utc)
                lbl = dt.astimezone(_IST).strftime("%d/%m %H:%M" if tf != "1D" else "%d %b")
            elif isinstance(t_raw, (int, float)) and t_raw > 0:
                sec = t_raw / 1000.0 if t_raw > 1e11 else t_raw
                dt = datetime.fromtimestamp(sec, tz=timezone.utc).astimezone(_IST)
                lbl = dt.strftime("%d/%m %H:%M" if tf != "1D" else "%d %b")
            if lbl:
                cx = int(round(plot_x0 + (idx + 0.5) * slot))
                tw = cv.text_width(lbl, 1)
                cv.draw_text(max(plot_x0, min(plot_x1 - tw, cx - tw // 2)), plot_y1 + 8, lbl, _MUTED, scale=1)

        # Last-bar OHLC top-left strip inside plot
        lb = slice_bars[-1]
        chg_pct = ((float(lb["c"]) - float(lb["o"])) / float(lb["o"]) * 100.0) if float(lb["o"]) > 0 else 0.0
        hud = f"O {_fmt_px(float(lb['o']), sym)}  H {_fmt_px(float(lb['h']), sym)}  L {_fmt_px(float(lb['l']), sym)}  C {_fmt_px(float(lb['c']), sym)}  ({chg_pct:+.2f}%)"
        cv.draw_text(plot_x0 + 4, plot_y0 + 2, hud, _BULL if chg_pct >= 0 else _BEAR, scale=1)
    else:
        # Honest fallback: R:R box + level ladder (zero fake candlesticks)
        cv.draw_text(plot_x0 + 18, plot_y0 + 14, "NO LIVE CANDLES - PAPER LEVELS ONLY", _WARN, scale=1)
        box_x0 = plot_x0 + int(plot_w * 0.25)
        box_x1 = plot_x1 - 12
        if entry > 0 and sl > 0:
            y_en, y_sl = py(entry), py(sl)
            cv.fill_rect(box_x0, y_en, box_x1, y_sl, _BEAR, alpha=0.22)
            cv.rect_border(box_x0, min(y_en, y_sl), box_x1, max(y_en, y_sl), _BEAR, alpha=0.55)
        if entry > 0 and tp2 > 0:
            y_en, y_tp2 = py(entry), py(tp2)
            cv.fill_rect(box_x0, y_en, box_x1, y_tp2, _BULL, alpha=0.16)
            cv.rect_border(box_x0, min(y_en, y_tp2), box_x1, max(y_en, y_tp2), _BULL, alpha=0.55)
        if entry > 0 and tp1 > 0:
            cv.fill_rect(box_x0, py(entry), box_x1, py(tp1), _BULL, alpha=0.18)

    # Dashed Entry / SL / TP1 / TP2 levels + non-overlapping right-axis pills
    levels = [
        ("TP2", tp2, _BULL),
        ("TP1", tp1, _BULL),
        ("EN", entry, _ENTRY_PILL),
        ("SL", sl, _BEAR),
    ]
    used_y: List[int] = []
    if has_candles:
        used_y.append(py(float(slice_bars[-1]["c"])))
    for tag, price, pcol in levels:
        if price <= 0:
            continue
        yl = py(price)
        cv.hline_dashed(box_x0 if has_candles else plot_x0, plot_x1, yl, pcol if pcol != _ENTRY_PILL else _ENTRY, dash=6, gap=4, alpha=0.92)
        lbl_in = f"{tag} {_fmt_px(price, sym)}"
        tw_in = cv.text_width(lbl_in, 1)
        lx_in = max(box_x0 + 4, box_x1 - tw_in - 6)
        cv.draw_text(lx_in, max(plot_y0 + 2, yl - 9), lbl_in, _WHITE, scale=1)
        pill_y = yl
        for uy in used_y:
            if abs(pill_y - uy) < 15:
                pill_y = uy + 15 if pill_y >= uy else uy - 15
        pill_y = max(plot_y0 + 8, min(plot_y1 - 8, pill_y))
        used_y.append(pill_y)
        cv.draw_pill(plot_x1 + 4, pill_y, lbl_in, pcol, _WHITE, scale=1, pad_x=4, pad_y=2, max_w=136)

    # Draw axis grid numbers only where no right-axis pill sits
    for gy, gp in grid_rows:
        if all(abs(gy - uy) >= 14 for uy in used_y):
            cv.draw_text(plot_x1 + 8, gy - 3, _fmt_px(gp, sym), _MUTED, scale=1)

    # Subtle separator & watermark footer
    cv.fill_rect(0, height - 24, width, height - 23, _GRID)
    now_ist = datetime.now(_IST).strftime("%d %b %Y %H:%M IST")
    cv.draw_text(14, height - 15, f"TRADEAI PRO  |  {now_ist}  |  PAPER ONLY (NOT FINANCIAL ADVICE)", _MUTED, scale=1)
    return cv.to_png_bytes()
