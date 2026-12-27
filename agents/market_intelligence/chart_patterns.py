"""Zero-Lookahead Chart Pattern, Candle Rejection, Divergence & MACD Engine (Paper-Only).

All detectors operate strictly on confirmed completed bars — never peek ahead
into future bars or fabricate indicators/win probabilities.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple


def _ema(values: Sequence[float], period: int) -> List[Optional[float]]:
    vals = [float(x) for x in values]
    out: List[Optional[float]] = [None] * len(vals)
    if len(vals) < period or period < 1:
        return out
    ema = sum(vals[:period]) / period
    out[period - 1] = ema
    k = 2.0 / (period + 1)
    for i in range(period, len(vals)):
        ema = vals[i] * k + ema * (1.0 - k)
        out[i] = ema
    return out


def calc_atr(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int = 14) -> float:
    n = min(len(highs), len(lows), len(closes))
    if n < 5:
        return 0.0
    start = max(1, n - period)
    trs = [
        max(float(highs[i]) - float(lows[i]), abs(float(highs[i]) - float(closes[i - 1])), abs(float(lows[i]) - float(closes[i - 1])))
        for i in range(start, n)
    ]
    return (sum(trs) / len(trs)) if trs else 0.0


def calc_rsi_series(closes: Sequence[float], period: int = 14) -> List[Optional[float]]:
    n = len(closes)
    out: List[Optional[float]] = [None] * n
    if n <= period:
        return out
    avg_g = sum(max(0.0, float(closes[i]) - float(closes[i - 1])) for i in range(1, period + 1)) / period
    avg_l = sum(max(0.0, float(closes[i - 1]) - float(closes[i])) for i in range(1, period + 1)) / period
    out[period] = 100.0 if avg_l == 0 else round(100.0 - 100.0 / (1.0 + avg_g / avg_l), 2)
    for i in range(period + 1, n):
        d = float(closes[i]) - float(closes[i - 1])
        avg_g = (avg_g * (period - 1) + (d if d > 0 else 0.0)) / period
        avg_l = (avg_l * (period - 1) + (-d if d < 0 else 0.0)) / period
        out[i] = 100.0 if avg_l == 0 else round(100.0 - 100.0 / (1.0 + avg_g / avg_l), 2)
    return out


def calc_macd(closes: Sequence[float]) -> Dict[str, Any]:
    """Compute MACD(12, 26, 9) and histogram direction/flip state."""
    if len(closes) < 35:
        return {"line": None, "signal": None, "hist": None, "prev_hist": None, "state": "UNAVAILABLE"}
    e12 = _ema(closes, 12)
    e26 = _ema(closes, 26)
    macd_vals = [(a - b) for a, b in zip(e12, e26) if a is not None and b is not None]
    if len(macd_vals) < 12:
        return {"line": None, "signal": None, "hist": None, "prev_hist": None, "state": "UNAVAILABLE"}
    sig_s = _ema(macd_vals, 9)
    pairs = [(m, s) for m, s in zip(macd_vals, sig_s) if s is not None]
    if len(pairs) < 2:
        return {"line": None, "signal": None, "hist": None, "prev_hist": None, "state": "UNAVAILABLE"}
    m_cur, s_cur = pairs[-1]
    m_prev, s_prev = pairs[-2]
    h_cur = m_cur - s_cur
    h_prev = m_prev - s_prev
    if h_prev <= 0 < h_cur:
        state = "HIST_FLIP_UP"
    elif h_prev >= 0 > h_cur:
        state = "HIST_FLIP_DOWN"
    elif h_cur > 0 and h_cur >= h_prev:
        state = "BULLISH_ACCELERATING"
    elif h_cur < 0 and h_cur <= h_prev:
        state = "BEARISH_ACCELERATING"
    elif h_cur > 0:
        state = "BULLISH_FADING"
    elif h_cur < 0:
        state = "BEARISH_FADING"
    else:
        state = "FLAT"
    return {
        "line": round(m_cur, 6),
        "signal": round(s_cur, 6),
        "hist": round(h_cur, 6),
        "prev_hist": round(h_prev, 6),
        "state": state,
    }


def _find_confirmed_pivots(
    highs: Sequence[float],
    lows: Sequence[float],
    *,
    left: int = 2,
    right: int = 2,
    lookback: int = 80,
) -> Tuple[List[Tuple[int, float]], List[Tuple[int, float]]]:
    n = min(len(highs), len(lows))
    if n < left + right + 3:
        return [], []
    start = max(left, n - lookback)
    end = n - right
    p_hi: List[Tuple[int, float]] = []
    p_lo: List[Tuple[int, float]] = []
    for i in range(start, end):
        hi_i = float(highs[i])
        lo_i = float(lows[i])
        if all(hi_i > float(highs[j]) for j in range(i - left, i + right + 1) if j != i):
            p_hi.append((i, hi_i))
        elif all(hi_i >= float(highs[j]) for j in range(i - left, i + right + 1) if j != i) and (not p_hi or i - p_hi[-1][0] >= 3):
            # Allow one clean flat-top peak if separated from prior pivot by >= 3 bars
            if any(hi_i > float(highs[j]) for j in range(i - left, i + right + 1) if j != i):
                p_hi.append((i, hi_i))
        if all(lo_i < float(lows[j]) for j in range(i - left, i + right + 1) if j != i):
            p_lo.append((i, lo_i))
        elif all(lo_i <= float(lows[j]) for j in range(i - left, i + right + 1) if j != i) and (not p_lo or i - p_lo[-1][0] >= 3):
            if any(lo_i < float(lows[j]) for j in range(i - left, i + right + 1) if j != i):
                p_lo.append((i, lo_i))
    return p_hi, p_lo


def analyze_market_structure(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    p_hi: List[Tuple[int, float]],
    p_lo: List[Tuple[int, float]],
) -> Dict[str, Any]:
    """Classify HH/HL vs LH/LL structure + latest confirmed BOS/CHoCH."""
    last_c = float(closes[-1]) if closes else 0.0
    label = "INSUFFICIENT_BARS"
    bos_event = None
    if len(p_hi) >= 2 and len(p_lo) >= 2:
        hh = p_hi[-1][1] > p_hi[-2][1]
        hl = p_lo[-1][1] > p_lo[-2][1]
        lh = p_hi[-1][1] < p_hi[-2][1]
        ll = p_lo[-1][1] < p_lo[-2][1]
        if hh and hl:
            label = "HH_HL_BULLISH"
        elif lh and ll:
            label = "LH_LL_BEARISH"
        elif lh and hl:
            label = "CONTRACTING_COIL"
        else:
            label = "RANGE_BOUND"

        prev_hi = p_hi[-1][1]
        prev_lo = p_lo[-1][1]
        if last_c > prev_hi:
            bos_event = "CHoCH_BULLISH" if label == "LH_LL_BEARISH" else "BOS_BULLISH"
        elif last_c < prev_lo:
            bos_event = "CHoCH_BEARISH" if label == "HH_HL_BULLISH" else "BOS_BEARISH"

    return {
        "structure": label,
        "event": bos_event,
        "last_swing_high": round(p_hi[-1][1], 6) if p_hi else None,
        "last_swing_low": round(p_lo[-1][1], 6) if p_lo else None,
        "pivot_highs_count": len(p_hi),
        "pivot_lows_count": len(p_lo),
    }


def detect_chart_patterns(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    p_hi: List[Tuple[int, float]],
    p_lo: List[Tuple[int, float]],
    atr: float,
) -> List[Dict[str, Any]]:
    """Detect zero-lookahead Double Bottom/Top, Triangles, Flags, and tight Range Boxes."""
    patterns: List[Dict[str, Any]] = []
    n = min(len(highs), len(lows), len(closes))
    if n < 20 or atr <= 0:
        return patterns
    last_c = float(closes[-1])
    tol = max(atr * 0.65, last_c * 0.0005)

    # 1. Double Bottom (search last 4 confirmed swing lows for twin lows separated by >= 5 bars)
    if len(p_lo) >= 2:
        tail_lo = p_lo[-4:]
        found_db = False
        for b in range(len(tail_lo) - 1, 0, -1):
            if found_db:
                break
            i2, l2 = tail_lo[b]
            for a in range(b - 1, -1, -1):
                i1, l1 = tail_lo[a]
                if (i2 - i1) >= 5 and abs(l1 - l2) <= tol:
                    neck = max(float(highs[k]) for k in range(i1, i2 + 1))
                    if (neck - min(l1, l2)) >= atr * 1.1:
                        broke = last_c > neck + atr * 0.15
                        height = neck - min(l1, l2)
                        patterns.append({
                            "pattern": "DOUBLE_BOTTOM",
                            "bias": "BULLISH",
                            "confirmed": broke,
                            "level": round(min(l1, l2), 6),
                            "neckline": round(neck, 6),
                            "target_measured": round(neck + height, 6),
                            "invalidation": round(min(l1, l2) - atr * 0.35, 6),
                            "reference_note": "Bulkowski ref: pullback/throwback to neckline occurs frequently; close + vol >= 1.25x strengthens breakout.",
                            "detail": f"Twin lows {round(l1, 2)}/{round(l2, 2)} (neck {round(neck, 2)}{', breakout' if broke else ', forming'}).",
                        })
                        found_db = True
                        break

    # 2. Double Top (mirror, search last 4 confirmed swing highs)
    if len(p_hi) >= 2:
        tail_hi = p_hi[-4:]
        found_dt = False
        for b in range(len(tail_hi) - 1, 0, -1):
            if found_dt:
                break
            i2, h2 = tail_hi[b]
            for a in range(b - 1, -1, -1):
                i1, h1 = tail_hi[a]
                if (i2 - i1) >= 5 and abs(h1 - h2) <= tol:
                    neck = min(float(lows[k]) for k in range(i1, i2 + 1))
                    if (max(h1, h2) - neck) >= atr * 1.1:
                        broke = last_c < neck - atr * 0.15
                        height = max(h1, h2) - neck
                        patterns.append({
                            "pattern": "DOUBLE_TOP",
                            "bias": "BEARISH",
                            "confirmed": broke,
                            "level": round(max(h1, h2), 6),
                            "neckline": round(neck, 6),
                            "target_measured": round(max(0.000001, neck - height), 6),
                            "invalidation": round(max(h1, h2) + atr * 0.35, 6),
                            "reference_note": "Bulkowski ref: confirm close below neckline with >= 1.25x volume to cut fakeout risk.",
                            "detail": f"Twin highs {round(h1, 2)}/{round(h2, 2)} (neck {round(neck, 2)}{', breakdown' if broke else ', forming'}).",
                        })
                        found_dt = True
                        break

    # 3. Ascending / Descending Triangle
    if len(p_hi) >= 2 and len(p_lo) >= 2:
        h_diff = abs(p_hi[-1][1] - p_hi[-2][1])
        l_diff = abs(p_lo[-1][1] - p_lo[-2][1])
        if h_diff <= tol and p_lo[-1][1] > p_lo[-2][1] + atr * 0.25:
            patterns.append({
                "pattern": "ASCENDING_TRIANGLE",
                "bias": "BULLISH",
                "confirmed": last_c > max(p_hi[-1][1], p_hi[-2][1]),
                "level": round(max(p_hi[-1][1], p_hi[-2][1]), 6),
                "detail": "Flat resistance with higher swing lows (buyers absorbing supply).",
            })
        elif l_diff <= tol and p_hi[-1][1] < p_hi[-2][1] - atr * 0.25:
            patterns.append({
                "pattern": "DESCENDING_TRIANGLE",
                "bias": "BEARISH",
                "confirmed": last_c < min(p_lo[-1][1], p_lo[-2][1]),
                "level": round(min(p_lo[-1][1], p_lo[-2][1]), 6),
                "detail": "Flat support with lower swing highs (sellers pressing floor).",
            })

    # 4. Tight Consolidation / Accumulation Range (high chop/fakeout risk)
    win = min(20, n)
    r_hi = max(float(x) for x in highs[-win:])
    r_lo = min(float(x) for x in lows[-win:])
    span_pct = ((r_hi - r_lo) / last_c * 100.0) if last_c > 0 else 99.0
    if (r_hi - r_lo) <= atr * 3.2:
        patterns.append({
            "pattern": "CONSOLIDATION_RANGE",
            "bias": "NEUTRAL",
            "confirmed": False,
            "level": round(r_lo, 6),
            "neckline": round(r_hi, 6),
            "detail": f"Tight {win}-bar range {round(r_lo, 2)}–{round(r_hi, 2)} ({span_pct:.2f}% span) — fakeout risk.",
        })

    # 5. Bull / Bear Flag (sharp impulse pole followed by tight pause)
    if n >= 24:
        pole_move = float(closes[-9]) - float(closes[-22])
        flag_hi = max(float(x) for x in highs[-8:])
        flag_lo = min(float(x) for x in lows[-8:])
        flag_span = flag_hi - flag_lo
        if pole_move >= atr * 2.8 and flag_span <= abs(pole_move) * 0.45:
            patterns.append({
                "pattern": "BULL_FLAG",
                "bias": "BULLISH",
                "confirmed": last_c > flag_hi,
                "level": round(flag_hi, 6),
                "detail": "Sharp upside impulse followed by tight consolidation flag.",
            })
        elif pole_move <= -atr * 2.8 and flag_span <= abs(pole_move) * 0.45:
            patterns.append({
                "pattern": "BEAR_FLAG",
                "bias": "BEARISH",
                "confirmed": last_c < flag_lo - atr * 0.15,
                "level": round(flag_lo, 6),
                "target_measured": round(max(0.000001, flag_lo - abs(pole_move)), 6),
                "invalidation": round(flag_hi + atr * 0.35, 6),
                "detail": "Sharp downside impulse followed by tight consolidation flag.",
            })

    # 6. Head & Shoulders / Inverse Head & Shoulders (3 confirmed swing pivots)
    if len(p_hi) >= 3:
        (i1, ls), (i2, hd), (i3, rs) = p_hi[-3], p_hi[-2], p_hi[-1]
        if (i3 - i1) >= 8 and hd > ls + atr * 0.4 and hd > rs + atr * 0.4 and abs(ls - rs) <= atr * 1.0:
            nl1 = min(float(lows[k]) for k in range(i1, i2 + 1))
            nl2 = min(float(lows[k]) for k in range(i2, i3 + 1))
            neck = (nl1 + nl2) / 2.0
            if (hd - neck) >= atr * 1.2:
                broke = last_c < neck - atr * 0.15
                patterns.append({
                    "pattern": "HEAD_AND_SHOULDERS",
                    "bias": "BEARISH",
                    "confirmed": broke,
                    "level": round(hd, 6),
                    "neckline": round(neck, 6),
                    "target_measured": round(max(0.000001, neck - (hd - neck)), 6),
                    "invalidation": round(rs + atr * 0.35, 6),
                    "reference_note": "Bulkowski ref: downward neckline break works best with expanded volume and optional retest.",
                    "detail": f"H&S head {round(hd, 2)}, shoulders {round(ls, 2)}/{round(rs, 2)}, neck {round(neck, 2)}.",
                })

    if len(p_lo) >= 3:
        (i1, ls), (i2, hd), (i3, rs) = p_lo[-3], p_lo[-2], p_lo[-1]
        if (i3 - i1) >= 8 and hd < ls - atr * 0.4 and hd < rs - atr * 0.4 and abs(ls - rs) <= atr * 1.0:
            nl1 = max(float(highs[k]) for k in range(i1, i2 + 1))
            nl2 = max(float(highs[k]) for k in range(i2, i3 + 1))
            neck = (nl1 + nl2) / 2.0
            if (neck - hd) >= atr * 1.2:
                broke = last_c > neck + atr * 0.15
                patterns.append({
                    "pattern": "INVERSE_HEAD_AND_SHOULDERS",
                    "bias": "BULLISH",
                    "confirmed": broke,
                    "level": round(hd, 6),
                    "neckline": round(neck, 6),
                    "target_measured": round(neck + (neck - hd), 6),
                    "invalidation": round(rs - atr * 0.35, 6),
                    "reference_note": "Bulkowski ref: high breakout volume reduces throwback failure rate.",
                    "detail": f"Inv H&S head {round(hd, 2)}, shoulders {round(ls, 2)}/{round(rs, 2)}, neck {round(neck, 2)}.",
                })

    # 7. Rising Wedge (bearish exhaustion) & Falling Wedge (bullish reversal)
    if len(p_hi) >= 2 and len(p_lo) >= 2:
        dh = p_hi[-1][1] - p_hi[-2][1]
        dl = p_lo[-1][1] - p_lo[-2][1]
        hi_span = max(1, p_hi[-1][0] - p_hi[-2][0])
        lo_span = max(1, p_lo[-1][0] - p_lo[-2][0])
        sh = dh / hi_span
        sl_s = dl / lo_span
        if sh > 0 and sl_s > 0 and sl_s > sh * 1.2 and (p_hi[-1][1] - p_lo[-1][1]) < (p_hi[-2][1] - p_lo[-2][1]):
            patterns.append({
                "pattern": "RISING_WEDGE",
                "bias": "BEARISH",
                "confirmed": last_c < p_lo[-1][1] - atr * 0.15,
                "level": round(p_lo[-1][1], 6),
                "invalidation": round(p_hi[-1][1] + atr * 0.35, 6),
                "detail": "Converging rising highs/lows (buyers losing momentum into ceiling).",
            })
        elif sh < 0 and sl_s < 0 and abs(sh) > abs(sl_s) * 1.2 and (p_hi[-1][1] - p_lo[-1][1]) < (p_hi[-2][1] - p_lo[-2][1]):
            patterns.append({
                "pattern": "FALLING_WEDGE",
                "bias": "BULLISH",
                "confirmed": last_c > p_hi[-1][1] + atr * 0.15,
                "level": round(p_hi[-1][1], 6),
                "invalidation": round(p_lo[-1][1] - atr * 0.35, 6),
                "detail": "Converging falling highs/lows (selling pressure drying up).",
            })

    # 8. Symmetrical Triangle (converging lower highs & higher lows)
    if len(p_hi) >= 2 and len(p_lo) >= 2:
        dh = p_hi[-1][1] - p_hi[-2][1]
        dl = p_lo[-1][1] - p_lo[-2][1]
        hi_span = max(1, p_hi[-1][0] - p_hi[-2][0])
        lo_span = max(1, p_lo[-1][0] - p_lo[-2][0])
        sh = dh / hi_span
        sl_s = dl / lo_span
        spread_prev = p_hi[-2][1] - p_lo[-2][1]
        spread_cur = p_hi[-1][1] - p_lo[-1][1]
        if sh < 0 and sl_s > 0 and spread_prev > 0 and spread_cur < spread_prev * 0.90:
            u_now = p_hi[-1][1] + sh * ((n - 1) - p_hi[-1][0])
            l_now = p_lo[-1][1] + sl_s * ((n - 1) - p_lo[-1][0])
            if u_now > l_now:
                if last_c > u_now + atr * 0.15:
                    patterns.append({
                        "pattern": "SYMMETRICAL_TRIANGLE",
                        "bias": "BULLISH",
                        "confirmed": True,
                        "level": round(u_now, 6),
                        "target_measured": round(u_now + spread_prev, 6),
                        "invalidation": round(l_now - atr * 0.25, 6),
                        "detail": f"Symmetrical triangle upside close above {round(u_now, 2)}.",
                    })
                elif last_c < l_now - atr * 0.15:
                    patterns.append({
                        "pattern": "SYMMETRICAL_TRIANGLE",
                        "bias": "BEARISH",
                        "confirmed": True,
                        "level": round(l_now, 6),
                        "target_measured": round(max(0.000001, l_now - spread_prev), 6),
                        "invalidation": round(u_now + atr * 0.25, 6),
                        "detail": f"Symmetrical triangle downside close below {round(l_now, 2)}.",
                    })
                else:
                    patterns.append({
                        "pattern": "SYMMETRICAL_TRIANGLE",
                        "bias": "NEUTRAL",
                        "confirmed": False,
                        "level": round(u_now, 6),
                        "neckline": round(l_now, 6),
                        "detail": f"Converging symmetrical coil {round(l_now, 2)}–{round(u_now, 2)} — awaiting directional close.",
                    })

    # 9. Triple Top / Triple Bottom (3 confirmed swing pivots within tol)
    if len(p_hi) >= 3:
        tail_h = p_hi[-5:]
        found_tt = False
        for c_idx in range(len(tail_h) - 1, 1, -1):
            if found_tt:
                break
            i3, h3 = tail_h[c_idx]
            for b_idx in range(c_idx - 1, 0, -1):
                i2, h2 = tail_h[b_idx]
                if (i3 - i2) < 6 or abs(h3 - h2) > tol:
                    continue
                for a_idx in range(b_idx - 1, -1, -1):
                    i1, h1 = tail_h[a_idx]
                    if (i2 - i1) < 6 or abs(h2 - h1) > tol or abs(h3 - h1) > tol:
                        continue
                    neck1 = min(float(lows[k]) for k in range(i1, i2 + 1))
                    neck2 = min(float(lows[k]) for k in range(i2, i3 + 1))
                    neck = min(neck1, neck2)
                    top_px = max(h1, h2, h3)
                    if (min(h1, h2) - neck1) >= atr * 1.1 and (min(h2, h3) - neck2) >= atr * 1.1 and abs(neck1 - neck2) <= atr * 1.5:
                        broke = last_c < neck - atr * 0.15
                        patterns.append({
                            "pattern": "TRIPLE_TOP",
                            "bias": "BEARISH",
                            "confirmed": broke,
                            "level": round(top_px, 6),
                            "neckline": round(neck, 6),
                            "target_measured": round(max(0.000001, neck - (top_px - neck)), 6),
                            "invalidation": round(top_px + atr * 0.35, 6),
                            "detail": f"Triple highs ~{round(top_px, 2)} (neck {round(neck, 2)}{', breakdown' if broke else ', forming'}).",
                        })
                        found_tt = True
                        break
                if found_tt:
                    break

    if len(p_lo) >= 3:
        tail_l = p_lo[-5:]
        found_tb = False
        for c_idx in range(len(tail_l) - 1, 1, -1):
            if found_tb:
                break
            i3, l3 = tail_l[c_idx]
            for b_idx in range(c_idx - 1, 0, -1):
                i2, l2 = tail_l[b_idx]
                if (i3 - i2) < 6 or abs(l3 - l2) > tol:
                    continue
                for a_idx in range(b_idx - 1, -1, -1):
                    i1, l1 = tail_l[a_idx]
                    if (i2 - i1) < 6 or abs(l2 - l1) > tol or abs(l3 - l1) > tol:
                        continue
                    neck1 = max(float(highs[k]) for k in range(i1, i2 + 1))
                    neck2 = max(float(highs[k]) for k in range(i2, i3 + 1))
                    neck = max(neck1, neck2)
                    bot_px = min(l1, l2, l3)
                    if (neck1 - max(l1, l2)) >= atr * 1.1 and (neck2 - max(l2, l3)) >= atr * 1.1 and abs(neck1 - neck2) <= atr * 1.5:
                        broke = last_c > neck + atr * 0.15
                        patterns.append({
                            "pattern": "TRIPLE_BOTTOM",
                            "bias": "BULLISH",
                            "confirmed": broke,
                            "level": round(bot_px, 6),
                            "neckline": round(neck, 6),
                            "target_measured": round(neck + (neck - bot_px), 6),
                            "invalidation": round(bot_px - atr * 0.35, 6),
                            "detail": f"Triple lows ~{round(bot_px, 2)} (neck {round(neck, 2)}{', breakout' if broke else ', forming'}).",
                        })
                        found_tb = True
                        break
                if found_tb:
                    break

    # 10. Bullish / Bearish Rectangle Breakout (prior box + >=2 touches each side)
    if n >= 26:
        b_hi_arr = [float(x) for x in highs[-22:-1]]
        b_lo_arr = [float(x) for x in lows[-22:-1]]
        box_hi = max(b_hi_arr)
        box_lo = min(b_lo_arr)
        box_h = box_hi - box_lo
        if 0.6 * atr <= box_h <= 4.0 * atr:
            t_buf = atr * 0.35
            hi_touches = sum(1 for x in b_hi_arr if x >= box_hi - t_buf)
            lo_touches = sum(1 for x in b_lo_arr if x <= box_lo + t_buf)
            if hi_touches >= 2 and lo_touches >= 2:
                pole_start = float(closes[max(0, n - 35)])
                prior_move = float(closes[-22]) - pole_start
                if last_c > box_hi + atr * 0.15 and prior_move >= -atr * 0.5:
                    patterns.append({
                        "pattern": "BULLISH_RECTANGLE",
                        "bias": "BULLISH",
                        "confirmed": True,
                        "level": round(box_hi, 6),
                        "neckline": round(box_hi, 6),
                        "target_measured": round(box_hi + box_h, 6),
                        "invalidation": round(box_lo - atr * 0.25, 6),
                        "detail": f"Rectangle breakout above {round(box_hi, 2)} ({hi_touches}T/{lo_touches}B touches).",
                    })
                elif last_c < box_lo - atr * 0.15 and prior_move <= atr * 0.5:
                    patterns.append({
                        "pattern": "BEARISH_RECTANGLE",
                        "bias": "BEARISH",
                        "confirmed": True,
                        "level": round(box_lo, 6),
                        "neckline": round(box_lo, 6),
                        "target_measured": round(max(0.000001, box_lo - box_h), 6),
                        "invalidation": round(box_hi + atr * 0.25, 6),
                        "detail": f"Rectangle breakdown below {round(box_lo, 2)} ({hi_touches}T/{lo_touches}B touches).",
                    })

    # 11. Bull / Bear Pennant (sharp pole + converging mini-triangle consolidation)
    if n >= 24:
        pole_mv = float(closes[-9]) - float(closes[-22])
        p_h_seg = [float(x) for x in highs[-8:-1]]
        p_l_seg = [float(x) for x in lows[-8:-1]]
        if len(p_h_seg) >= 6:
            p_hi_a, p_hi_b = max(p_h_seg[:3]), max(p_h_seg[3:])
            p_lo_a, p_lo_b = min(p_l_seg[:3]), min(p_l_seg[3:])
            pen_hi, pen_lo = max(p_h_seg), min(p_l_seg)
            converging = (p_hi_b < p_hi_a) and (p_lo_b > p_lo_a) and ((pen_hi - pen_lo) <= abs(pole_mv) * 0.45)
            if converging and pole_mv >= atr * 2.8:
                patterns.append({
                    "pattern": "BULL_PENNANT",
                    "bias": "BULLISH",
                    "confirmed": last_c > pen_hi + atr * 0.10,
                    "level": round(pen_hi, 6),
                    "target_measured": round(pen_hi + abs(pole_mv), 6),
                    "invalidation": round(pen_lo - atr * 0.25, 6),
                    "detail": "Sharp upside pole into converging mini-triangle pennant.",
                })
            elif converging and pole_mv <= -atr * 2.8:
                patterns.append({
                    "pattern": "BEAR_PENNANT",
                    "bias": "BEARISH",
                    "confirmed": last_c < pen_lo - atr * 0.10,
                    "level": round(pen_lo, 6),
                    "target_measured": round(max(0.000001, pen_lo - abs(pole_mv)), 6),
                    "invalidation": round(pen_hi + atr * 0.25, 6),
                    "detail": "Sharp downside pole into converging mini-triangle pennant.",
                })

    return patterns


def detect_candle_patterns(
    opens: Sequence[float],
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    atr: float,
) -> Tuple[List[Dict[str, Any]], int, int]:
    """Detect latest reversal/rejection candles + count recent support/resistance wick defenses."""
    n = min(len(opens), len(highs), len(lows), len(closes))
    if n < 3 or atr <= 0:
        return [], 0, 0

    out: List[Dict[str, Any]] = []
    o1, h1, l1, c1 = float(opens[-1]), float(highs[-1]), float(lows[-1]), float(closes[-1])
    o0, c0 = float(opens[-2]), float(closes[-2])
    rng1 = h1 - l1
    body1 = abs(c1 - o1)

    if rng1 > 0:
        lo_wick = min(o1, c1) - l1
        hi_wick = h1 - max(o1, c1)
        body_ratio = body1 / rng1
        if lo_wick >= max(body1 * 2.0, rng1 * 0.55) and (c1 - l1) / rng1 >= 0.60:
            e20_s = _ema(closes, 20) if n >= 20 else [None] * n
            is_uptrend = n >= 8 and float(closes[-2]) > float(closes[-7]) and (e20_s[-1] is None or c1 > float(e20_s[-1]))
            if is_uptrend:
                out.append({"pattern": "HANGING_MAN", "bias": "BEARISH", "detail": "Long lower wick after an uptrend — potential buyer exhaustion."})
            else:
                out.append({"pattern": "HAMMER_BULL_REJECTION", "bias": "BULLISH", "detail": "Long lower rejection wick — buyers defending lows."})
        elif hi_wick >= max(body1 * 2.0, rng1 * 0.55) and (h1 - c1) / rng1 >= 0.60:
            out.append({"pattern": "SHOOTING_STAR_BEAR_REJECTION", "bias": "BEARISH", "detail": "Long upper rejection wick — sellers rejecting highs."})
        elif body_ratio <= 0.12:
            out.append({"pattern": "DOJI_INDECISION", "bias": "NEUTRAL", "detail": "Indecision candle — wait for directional close."})
        elif body_ratio <= 0.32 and lo_wick >= rng1 * 0.25 and hi_wick >= rng1 * 0.25:
            out.append({"pattern": "SPINNING_TOP", "bias": "NEUTRAL", "detail": "Small body with balanced wicks — pause/indecision."})

        if c1 > o1 and c0 < o0 and c1 >= o0 and o1 <= c0 and body1 >= abs(c0 - o0):
            out.append({"pattern": "BULLISH_ENGULFING", "bias": "BULLISH", "detail": "Bullish candle engulfed prior bearish body."})
        elif c1 < o1 and c0 > o0 and c1 <= o0 and o1 >= c0 and body1 >= abs(c0 - o0):
            out.append({"pattern": "BEARISH_ENGULFING", "bias": "BEARISH", "detail": "Bearish candle engulfed prior bullish body."})

        # 3-candle Morning Star / Evening Star reversals
        if n >= 4:
            o2, h2, l2, c2 = float(opens[-3]), float(highs[-3]), float(lows[-3]), float(closes[-3])
            b2 = abs(c2 - o2)
            r2 = max(1e-9, h2 - l2)
            b0 = abs(c0 - o0)
            r0 = max(1e-9, float(highs[-2]) - float(lows[-2]))
            if c2 < o2 and b2 >= r2 * 0.5 and b0 <= r0 * 0.35 and c1 > o1 and c1 >= (o2 + c2) / 2.0:
                out.append({"pattern": "MORNING_STAR", "bias": "BULLISH", "detail": "3-candle Morning Star reversal (selling exhausted into buyer reclaim)."})
            elif c2 > o2 and b2 >= r2 * 0.5 and b0 <= r0 * 0.35 and c1 < o1 and c1 <= (o2 + c2) / 2.0:
                out.append({"pattern": "EVENING_STAR", "bias": "BEARISH", "detail": "3-candle Evening Star reversal (buying exhausted into seller breakdown)."})

            # 3-candle Three White Soldiers / Three Black Crows
            r1_m = max(1e-9, h1 - l1)
            up_w2, lo_w2 = h2 - max(o2, c2), min(o2, c2) - l2
            up_w0, lo_w0 = float(highs[-2]) - max(o0, c0), min(o0, c0) - float(lows[-2])
            up_w1, lo_w1 = h1 - max(o1, c1), min(o1, c1) - l1
            if (
                c2 > o2 and c0 > o0 and c1 > o1
                and b2 >= r2 * 0.5 and b0 >= r0 * 0.5 and body1 >= r1_m * 0.5
                and up_w2 <= r2 * 0.30 and up_w0 <= r0 * 0.30 and up_w1 <= r1_m * 0.30
                and c2 < c0 < c1
                and o0 >= o2 and o0 <= c2 + b2 * 0.10
                and o1 >= o0 and o1 <= c0 + b0 * 0.10
            ):
                out.append({"pattern": "THREE_WHITE_SOLDIERS", "bias": "BULLISH", "detail": "3 consecutive strong bullish closes with short upper wicks."})
            elif (
                c2 < o2 and c0 < o0 and c1 < o1
                and b2 >= r2 * 0.5 and b0 >= r0 * 0.5 and body1 >= r1_m * 0.5
                and lo_w2 <= r2 * 0.30 and lo_w0 <= r0 * 0.30 and lo_w1 <= r1_m * 0.30
                and c2 > c0 > c1
                and o0 <= o2 and o0 >= c2 - b2 * 0.10
                and o1 <= o0 and o1 >= c0 - b0 * 0.10
            ):
                out.append({"pattern": "THREE_BLACK_CROWS", "bias": "BEARISH", "detail": "3 consecutive strong bearish closes with short lower wicks."})

    # Count repeated wick defenses in last 14 bars near floor / ceiling
    win = min(14, n)
    w_low = min(float(x) for x in lows[-win:])
    w_high = max(float(x) for x in highs[-win:])
    zone_buf = atr * 0.35
    sup_defenses = 0
    res_rejections = 0
    for k in range(n - win, n):
        ok, hk, lk, ck = float(opens[k]), float(highs[k]), float(lows[k]), float(closes[k])
        rk = hk - lk
        if rk <= 0:
            continue
        if lk <= w_low + zone_buf and (min(ok, ck) - lk) / rk >= 0.35:
            sup_defenses += 1
        if hk >= w_high - zone_buf and (hk - max(ok, ck)) / rk >= 0.35:
            res_rejections += 1

    return out, sup_defenses, res_rejections


def detect_rsi_divergences(
    p_hi: List[Tuple[int, float]],
    p_lo: List[Tuple[int, float]],
    rsi_series: Sequence[Optional[float]],
) -> List[Dict[str, Any]]:
    """Regular bullish/bearish RSI divergence strictly on confirmed pivots."""
    divs: List[Dict[str, Any]] = []
    if len(p_lo) >= 2:
        (i1, l1), (i2, l2) = p_lo[-2], p_lo[-1]
        r1 = rsi_series[i1] if i1 < len(rsi_series) else None
        r2 = rsi_series[i2] if i2 < len(rsi_series) else None
        if r1 is not None and r2 is not None and l2 <= l1 * 1.001 and r2 >= r1 + 3.0:
            divs.append({
                "type": "BULLISH_RSI_DIVERGENCE",
                "bias": "BULLISH",
                "detail": f"Price retested/broke lower low ({round(l2, 2)} vs {round(l1, 2)}) while RSI rose ({r1:.1f} → {r2:.1f}).",
            })
    if len(p_hi) >= 2:
        (i1, h1), (i2, h2) = p_hi[-2], p_hi[-1]
        r1 = rsi_series[i1] if i1 < len(rsi_series) else None
        r2 = rsi_series[i2] if i2 < len(rsi_series) else None
        if r1 is not None and r2 is not None and h2 >= h1 * 0.999 and r2 <= r1 - 3.0:
            divs.append({
                "type": "BEARISH_RSI_DIVERGENCE",
                "bias": "BEARISH",
                "detail": f"Price retested/broke higher high ({round(h2, 2)} vs {round(h1, 2)}) while RSI fell ({r1:.1f} → {r2:.1f}).",
            })
    return divs


def rank_and_cap_patterns(patterns: List[Dict[str, Any]], max_keep: int = 3) -> List[Dict[str, Any]]:
    """Deduplicate overlapping same-direction reversal patterns and keep top `max_keep`."""
    _prio = {
        "HEAD_AND_SHOULDERS": 6,
        "INVERSE_HEAD_AND_SHOULDERS": 6,
        "DOUBLE_TOP": 5,
        "DOUBLE_BOTTOM": 5,
        "BULLISH_RECTANGLE": 5,
        "BEARISH_RECTANGLE": 5,
        "TRIPLE_TOP": 4,
        "TRIPLE_BOTTOM": 4,
        "ASCENDING_TRIANGLE": 4,
        "DESCENDING_TRIANGLE": 4,
        "BULL_FLAG": 4,
        "BEAR_FLAG": 4,
        "BULL_PENNANT": 4,
        "BEAR_PENNANT": 4,
        "SYMMETRICAL_TRIANGLE": 3,
        "FALLING_WEDGE": 3,
        "RISING_WEDGE": 3,
        "CONSOLIDATION_RANGE": 2,
    }
    ordered = sorted(
        patterns,
        key=lambda p: (
            1 if p.get("confirmed") else 0,
            _prio.get(str(p.get("pattern") or ""), 1),
            1 if p.get("target_measured") is not None else 0,
        ),
        reverse=True,
    )
    out: List[Dict[str, Any]] = []
    seen_bull_rev = False
    seen_bear_rev = False
    for p in ordered:
        name = str(p.get("pattern") or "")
        if name in ("DOUBLE_BOTTOM", "TRIPLE_BOTTOM", "INVERSE_HEAD_AND_SHOULDERS"):
            if seen_bull_rev:
                continue
            seen_bull_rev = True
        elif name in ("DOUBLE_TOP", "TRIPLE_TOP", "HEAD_AND_SHOULDERS"):
            if seen_bear_rev:
                continue
            seen_bear_rev = True
        out.append(p)
        if len(out) >= max(1, int(max_keep)):
            break
    return out


def analyze_technical_confluence(
    *,
    opens: Sequence[float],
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    volumes: Sequence[float] = (),
    proposed_direction: str = "",
    htf_closes: Sequence[float] = (),
) -> Dict[str, Any]:
    """Unified zero-lookahead TA, chart-pattern, candlestick, MACD & RSI divergence report."""
    n = min(len(opens), len(highs), len(lows), len(closes))
    if n < 20:
        return {
            "status": "INSUFFICIENT_BARS",
            "bars_used": n,
            "ta_bias": "UNKNOWN",
            "bullish_evidence": [],
            "bearish_evidence": [],
            "conflicts": [],
            "counter_pattern_conflict": False,
            "patterns": [],
            "candle_patterns": [],
            "divergences": [],
            "macd": {"state": "UNAVAILABLE"},
            "rsi14": None,
            "structure": {"structure": "INSUFFICIENT_BARS", "event": None},
            "support_defenses": 0,
            "resistance_rejections": 0,
            "paper_only": True,
        }

    atr = calc_atr(highs, lows, closes, 14)
    rsi_s = calc_rsi_series(closes, 14)
    rsi_now = rsi_s[-1]
    macd = calc_macd(closes)
    p_hi, p_lo = _find_confirmed_pivots(highs, lows, left=2, right=2, lookback=80)
    structure = analyze_market_structure(highs, lows, closes, p_hi, p_lo)
    patterns = detect_chart_patterns(highs, lows, closes, p_hi, p_lo, atr)
    candle_pats, sup_def, res_rej = detect_candle_patterns(opens, highs, lows, closes, atr)
    divs = detect_rsi_divergences(p_hi, p_lo, rsi_s)

    e20 = _ema(closes, 20)[-1]
    e50 = _ema(closes, 50)[-1]
    e200 = _ema(closes, 200)[-1]
    last_c = float(closes[-1])

    vol_ratio = None
    pre_break_contraction = False
    vol_confirmation = "UNAVAILABLE"
    if len(volumes) >= 21:
        prev_vols = [float(x) for x in volumes[-21:-1] if x and float(x) > 0]
        if prev_vols and float(volumes[-1]) > 0:
            med = sorted(prev_vols)[len(prev_vols) // 2]
            vol_ratio = round(float(volumes[-1]) / med, 2) if med > 0 else None
            if len(prev_vols) >= 12:
                early_avg = sum(prev_vols[:6]) / 6.0
                late_avg = sum(prev_vols[-6:]) / 6.0
                pre_break_contraction = late_avg < early_avg * 0.90
            if vol_ratio is not None:
                if vol_ratio >= 1.25:
                    vol_confirmation = "CONFIRMED_EXPANSION"
                elif vol_ratio < 0.80:
                    vol_confirmation = "WEAK_LOW_VOLUME"
                else:
                    vol_confirmation = "NEUTRAL"

    bull_ev: List[str] = []
    bear_ev: List[str] = []
    bull_pts = 0
    bear_pts = 0

    if structure["structure"] == "HH_HL_BULLISH":
        bull_pts += 2; bull_ev.append("Market structure HH/HL (bullish)")
    elif structure["structure"] == "LH_LL_BEARISH":
        bear_pts += 2; bear_ev.append("Market structure LH/LL (bearish)")
    if structure["event"] in ("BOS_BULLISH", "CHoCH_BULLISH"):
        bull_pts += 2; bull_ev.append(f"Structure {structure['event']}")
    elif structure["event"] in ("BOS_BEARISH", "CHoCH_BEARISH"):
        bear_pts += 2; bear_ev.append(f"Structure {structure['event']}")

    if e20 is not None and e50 is not None:
        if e20 > e50 and last_c > e20:
            bull_pts += 1; bull_ev.append("Price above rising EMA20 > EMA50")
        elif e20 < e50 and last_c < e20:
            bear_pts += 1; bear_ev.append("Price below EMA20 < EMA50")
    if e200 is not None:
        if last_c > e200:
            bull_pts += 1; bull_ev.append("Price above EMA200 trend filter")
        else:
            bear_pts += 1; bear_ev.append("Price below EMA200 trend filter")

    for p in patterns:
        if p["bias"] == "BULLISH":
            bull_pts += 2 if p["confirmed"] else 1
            bull_ev.append(f"{p['pattern']}: {p['detail']}")
        elif p["bias"] == "BEARISH":
            bear_pts += 2 if p["confirmed"] else 1
            bear_ev.append(f"{p['pattern']}: {p['detail']}")

    bull_candle_pt = False
    bear_candle_pt = False
    for cp in candle_pats:
        if cp["bias"] == "BULLISH":
            if not bull_candle_pt:
                bull_pts += 1
                bull_candle_pt = True
            bull_ev.append(f"{cp['pattern']}: {cp['detail']}")
        elif cp["bias"] == "BEARISH":
            if not bear_candle_pt:
                bear_pts += 1
                bear_candle_pt = True
            bear_ev.append(f"{cp['pattern']}: {cp['detail']}")

    for dv in divs:
        if dv["bias"] == "BULLISH":
            bull_pts += 2; bull_ev.append(dv["detail"])
        else:
            bear_pts += 2; bear_ev.append(dv["detail"])

    if macd["state"] in ("HIST_FLIP_UP", "BULLISH_ACCELERATING"):
        bull_pts += 1; bull_ev.append(f"MACD {macd['state']}")
    elif macd["state"] in ("HIST_FLIP_DOWN", "BEARISH_ACCELERATING"):
        bear_pts += 1; bear_ev.append(f"MACD {macd['state']}")

    if sup_def >= 3:
        bull_pts += 2; bull_ev.append(f"{sup_def} repeated lower-wick support defenses")
    if res_rej >= 3:
        bear_pts += 2; bear_ev.append(f"{res_rej} repeated upper-wick resistance rejections")

    has_range = any(p["pattern"] == "CONSOLIDATION_RANGE" for p in patterns)
    if has_range and abs(bull_pts - bear_pts) <= 2:
        ta_bias = "NEUTRAL_CHOP"
    elif bull_pts >= bear_pts + 2:
        ta_bias = "BULLISH"
    elif bear_pts >= bull_pts + 2:
        ta_bias = "BEARISH"
    elif bull_pts > 0 and bear_pts > 0:
        ta_bias = "CONFLICTED"
    else:
        ta_bias = "NEUTRAL_CHOP"

    ema50_dist_atr = round((last_c - e50) / atr, 2) if (e50 is not None and atr > 0) else None
    fomo_long_risk = ema50_dist_atr is not None and ema50_dist_atr > 2.5
    fomo_short_risk = ema50_dist_atr is not None and ema50_dist_atr < -2.5
    fomo_extension = {
        "ema50_dist_atr": ema50_dist_atr,
        "threshold_atr": 2.5,
        "fomo_long_risk": fomo_long_risk,
        "fomo_short_risk": fomo_short_risk,
        "state": "EXTENDED_UP" if fomo_long_risk else ("EXTENDED_DOWN" if fomo_short_risk else "NORMAL"),
    }

    dir_u = str(proposed_direction or "").strip().upper()
    conflicts: List[str] = []
    if dir_u in ("SHORT", "SELL"):
        if sup_def >= 3:
            conflicts.append(f"SHORT into {sup_def} lower-wick support defenses.")
        if any(p["pattern"] in ("DOUBLE_BOTTOM", "TRIPLE_BOTTOM", "INVERSE_HEAD_AND_SHOULDERS", "FALLING_WEDGE", "ASCENDING_TRIANGLE", "BULL_FLAG", "BULL_PENNANT", "BULLISH_RECTANGLE") for p in patterns):
            conflicts.append("SHORT opposes bullish chart pattern.")
        if any(d["type"] == "BULLISH_RSI_DIVERGENCE" for d in divs):
            conflicts.append("SHORT opposes bullish RSI divergence.")
        if has_range:
            conflicts.append("Price trapped in tight consolidation range (fakeout risk).")
        if fomo_short_risk:
            conflicts.append(f"FOMO_EXTENDED_ENTRY: price is {ema50_dist_atr:.2f} ATR below EMA50 — avoid chasing.")
        if vol_confirmation == "WEAK_LOW_VOLUME":
            conflicts.append(f"LOW_VOL_FAKEOUT_RISK: volume {vol_ratio:.2f}x below 0.80x median.")
        if ta_bias == "BULLISH":
            conflicts.append(f"Overall TA bias is BULLISH ({bull_pts} vs {bear_pts} points).")
    elif dir_u in ("LONG", "BUY"):
        if res_rej >= 3:
            conflicts.append(f"LONG into {res_rej} upper-wick resistance rejections.")
        if any(p["pattern"] in ("DOUBLE_TOP", "TRIPLE_TOP", "HEAD_AND_SHOULDERS", "RISING_WEDGE", "DESCENDING_TRIANGLE", "BEAR_FLAG", "BEAR_PENNANT", "BEARISH_RECTANGLE") for p in patterns):
            conflicts.append("LONG opposes bearish chart pattern.")
        if any(d["type"] == "BEARISH_RSI_DIVERGENCE" for d in divs):
            conflicts.append("LONG opposes bearish RSI divergence.")
        if has_range:
            conflicts.append("Price trapped in tight consolidation range (fakeout risk).")
        if fomo_long_risk:
            conflicts.append(f"FOMO_EXTENDED_ENTRY: price is +{ema50_dist_atr:.2f} ATR above EMA50 — avoid chasing.")
        if vol_confirmation == "WEAK_LOW_VOLUME":
            conflicts.append(f"LOW_VOL_FAKEOUT_RISK: volume {vol_ratio:.2f}x below 0.80x median.")
        if ta_bias == "BEARISH":
            conflicts.append(f"Overall TA bias is BEARISH ({bear_pts} vs {bull_pts} points).")

    raw_patterns = patterns
    patterns = rank_and_cap_patterns(raw_patterns, max_keep=3)

    htf_bias = "UNKNOWN"
    if len(htf_closes) >= 50:
        he20 = _ema(htf_closes, 20)[-1]
        he50 = _ema(htf_closes, 50)[-1]
        hc = float(htf_closes[-1])
        if he20 is not None and he50 is not None:
            if hc > he20 > he50:
                htf_bias = "BULLISH"
            elif hc < he20 < he50:
                htf_bias = "BEARISH"
            else:
                htf_bias = "SIDEWAYS"
    elif len(htf_closes) >= 20:
        he20 = _ema(htf_closes, 20)[-1]
        hc = float(htf_closes[-1])
        if he20 is not None:
            htf_bias = "BULLISH" if hc > he20 * 1.002 else ("BEARISH" if hc < he20 * 0.998 else "SIDEWAYS")

    mtf_aligned: Optional[bool] = None
    if htf_bias in ("BULLISH", "BEARISH") and dir_u in ("LONG", "BUY", "SHORT", "SELL"):
        mtf_aligned = (dir_u in ("LONG", "BUY") and htf_bias == "BULLISH") or (dir_u in ("SHORT", "SELL") and htf_bias == "BEARISH")

    return {
        "status": "OK",
        "bars_used": n,
        "atr14": round(atr, 6) if math.isfinite(atr) else 0.0,
        "last_close": round(last_c, 6),
        "rsi14": rsi_now,
        "ema20": round(e20, 6) if e20 is not None else None,
        "ema50": round(e50, 6) if e50 is not None else None,
        "ema200": round(e200, 6) if e200 is not None else None,
        "htf_bias": htf_bias,
        "mtf_aligned": mtf_aligned,
        "vol_ratio": vol_ratio,
        "volume_analysis": {
            "vol_ratio": vol_ratio,
            "pre_break_contraction": pre_break_contraction,
            "confirmation": vol_confirmation,
            "reference_note": "Bulkowski ref: downward pre-breakout volume + >= 1.25x breakout expansion lowers fakeout risk.",
        },
        "macd": macd,
        "structure": structure,
        "patterns": patterns,
        "all_patterns_count": len(raw_patterns),
        "candle_patterns": candle_pats,
        "divergences": divs,
        "support_defenses": sup_def,
        "resistance_rejections": res_rej,
        "ta_bias": ta_bias,
        "bull_score": bull_pts,
        "bear_score": bear_pts,
        "bullish_evidence": bull_ev,
        "bearish_evidence": bear_ev,
        "conflicts": conflicts,
        "counter_pattern_conflict": len(conflicts) >= 2 or (dir_u in ("LONG", "SHORT") and ((dir_u == "SHORT" and ta_bias == "BULLISH") or (dir_u == "LONG" and ta_bias == "BEARISH"))),
        "fomo_extension": fomo_extension,
        "disclaimer": "Deterministic TA/pattern heuristics on completed bars; NOT a guaranteed prediction or win probability.",
        "paper_only": True,
    }
