"""
Unified 7-Step Pre-Trade Checklist & NO_TRADE Gatekeeper (Paper-Only).

Implements TradeAI PRO's multi-market pre-trade verification workflow across
Futures/F&O (NSE), Crypto (Spot + keyless perp context), and Forex (paper-only):
  1. Market Sentiment / Regime
  2. Higher Timeframe (HTF) Structure
  3. Liquidity / Order Block / FVG Confirmation
  4. Lower Timeframe (LTF) Entry Trigger & Volume
  5. Risk, Reward, Cost Honesty & Decimal INR Position Sizing
  6. Market-Specific & Account Execution Safety Gate
  7. Journal Readiness (Setup / Habit / Mistake Discipline)

Hard safety contracts:
  - Strictly paper-trading evaluation — never places live broker orders.
  - Base currency INR amounts use Decimal + `quantize_inr`.
  - Enforces min R:R >= 1.5 (Swing/Intraday/Crypto/Forex) or >= 2.0 (COMBINED).
  - Enforces max 5 simultaneous open positions and 3-consecutive-loss daily halt.
  - Never turns unavailable OI or fallback macro RSS into a fake PASS.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_DOWN
from typing import Any, Dict, List, Optional

from agents.execution.currency import quantize_inr, to_decimal

VALID_MARKETS = frozenset({"FUTURES", "NSE", "CRYPTO", "FOREX", "COMMODITY"})
VALID_DIRECTIONS = frozenset({"LONG", "SHORT"})
MAX_OPEN_POSITIONS = 5
MAX_CONSECUTIVE_LOSSES = 3
DEFAULT_MAX_RISK_PCT = Decimal("1.0")  # 1% of equity per trade


def _step(step_no: int, key: str, title: str, status: str, detail: str) -> Dict[str, Any]:
    return {
        "step": step_no,
        "key": key,
        "title": title,
        "status": status,  # "PASS" | "WARN" | "FAIL"
        "detail": detail,
    }


def _to_opt_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def evaluate_pretrade_checklist(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministically evaluate a trade candidate across all 7 gates."""
    market = str(payload.get("market") or "FUTURES").strip().upper()
    if market not in VALID_MARKETS:
        market = "FUTURES"
    symbol = str(payload.get("symbol") or "").strip().upper()
    direction = str(payload.get("direction") or "").strip().upper()
    strategy_mode = str(payload.get("strategy_mode") or "INTRADAY").strip().upper()

    min_rr_req = Decimal("2.0") if strategy_mode == "COMBINED" else Decimal("1.5")

    capital_inr = quantize_inr(payload.get("capital_inr") or 0)
    max_risk_pct = to_decimal(payload.get("max_risk_pct") if payload.get("max_risk_pct") is not None else DEFAULT_MAX_RISK_PCT)
    if max_risk_pct <= Decimal("0") or max_risk_pct > Decimal("5"):
        max_risk_pct = DEFAULT_MAX_RISK_PCT

    entry = _to_opt_float(payload.get("entry_price"))
    stop_loss = _to_opt_float(payload.get("stop_loss"))
    target = _to_opt_float(payload.get("target_price"))
    est_fees_inr = quantize_inr(payload.get("estimated_fees_inr") or 0)
    est_slippage_inr = quantize_inr(payload.get("estimated_slippage_inr") or 0)

    steps: List[Dict[str, Any]] = []
    blockers: List[str] = []
    warnings: List[str] = []

    def _record(step_no: int, key: str, title: str, status: str, detail: str) -> None:
        steps.append(_step(step_no, key, title, status, detail))
        if status == "FAIL":
            blockers.append(f"Step {step_no} ({title}): {detail}")
        elif status == "WARN":
            warnings.append(f"Step {step_no} ({title}): {detail}")

    # ── Step 1: Market Sentiment / Regime ─────────────────────────────────────
    regime = str(payload.get("regime") or "UNKNOWN").strip().upper()
    if regime in ("EVENT_BLACKOUT", "HIGH_RISK_EVENT"):
        _record(1, "sentiment_regime", "Market Sentiment / Regime", "FAIL", f"Regime is {regime}; stand aside.")
    elif regime == "SIDEWAYS":
        _record(1, "sentiment_regime", "Market Sentiment / Regime", "WARN", "Sideways regime — favor strict range extremes or NO_TRADE.")
    elif regime in ("BULLISH", "BEARISH", "RISK_ON", "RISK_OFF", "TRENDING"):
        _record(1, "sentiment_regime", "Market Sentiment / Regime", "PASS", f"Regime reported as {regime}.")
    else:
        _record(1, "sentiment_regime", "Market Sentiment / Regime", "WARN", "Regime not supplied; verify breadth/DXY/BTC mood manually.")

    # ── Step 2: Higher Timeframe Structure (Daily / 4H) ───────────────────────
    htf_trend = str(payload.get("htf_trend") or "UNKNOWN").strip().upper()
    if direction not in VALID_DIRECTIONS:
        _record(2, "htf_structure", "HTF Structure (1D / 4H)", "FAIL", "Direction must be LONG or SHORT.")
    elif htf_trend == "UNKNOWN":
        _record(2, "htf_structure", "HTF Structure (1D / 4H)", "WARN", "HTF trend missing — verify 1D/4H alignment before entry.")
    elif (direction == "LONG" and htf_trend == "BULLISH") or (direction == "SHORT" and htf_trend == "BEARISH"):
        _record(2, "htf_structure", "HTF Structure (1D / 4H)", "PASS", f"{direction} aligns with HTF {htf_trend} trend.")
    elif htf_trend == "SIDEWAYS":
        _record(2, "htf_structure", "HTF Structure (1D / 4H)", "WARN", f"HTF is SIDEWAYS; reduced conviction for {direction}.")
    else:
        _record(2, "htf_structure", "HTF Structure (1D / 4H)", "FAIL", f"Counter-trend entry: {direction} against HTF {htf_trend}.")

    # ── Step 3: Liquidity / Order Block / FVG ─────────────────────────────────
    has_ob = bool(payload.get("has_ob_zone"))
    has_fvg = bool(payload.get("has_fvg"))
    has_sweep = bool(payload.get("has_liquidity_sweep"))
    conf_count = sum(1 for flag in (has_ob, has_fvg, has_sweep) if flag)
    if conf_count >= 2:
        _record(3, "liquidity_ob_fvg", "Liquidity / OB / FVG", "PASS", f"{conf_count}/3 SMC confluences confirmed (OB={has_ob}, FVG={has_fvg}, Sweep={has_sweep}).")
    elif conf_count == 1:
        _record(3, "liquidity_ob_fvg", "Liquidity / OB / FVG", "WARN", f"Only 1/3 SMC confluence present (OB={has_ob}, FVG={has_fvg}, Sweep={has_sweep}).")
    else:
        _record(3, "liquidity_ob_fvg", "Liquidity / OB / FVG", "FAIL", "No Order Block, FVG, or liquidity sweep confirmed.")

    # ── Step 4: LTF Confirmation (15m / 5m BOS/CHoCH + Volume) ────────────────
    ltf_struct = str(payload.get("ltf_structure_event") or "NONE").strip().upper()
    vol_confirmed = bool(payload.get("volume_confirmed"))
    if ltf_struct in ("BOS", "CHOCH") and vol_confirmed:
        _record(4, "ltf_entry_trigger", "LTF Trigger & Volume", "PASS", f"Completed {ltf_struct} confirmed with volume expansion.")
    elif ltf_struct in ("BOS", "CHOCH") or vol_confirmed:
        _record(4, "ltf_entry_trigger", "LTF Trigger & Volume", "WARN", f"Partial trigger (structure={ltf_struct}, volume_confirmed={vol_confirmed}).")
    else:
        _record(4, "ltf_entry_trigger", "LTF Trigger & Volume", "FAIL", "Missing 5m/15m BOS/CHoCH confirmation and volume confirmation.")

    # ── Step 5: Risk, R:R, Costs & Decimal INR Sizing ─────────────────────────
    rr_ratio: Optional[Decimal] = None
    qty: int | float = 0
    max_risk_inr = quantize_inr(Decimal("0"))
    est_total_cost = quantize_inr(est_fees_inr + est_slippage_inr)

    if entry is None or stop_loss is None or target is None or entry <= 0 or stop_loss <= 0 or target <= 0:
        _record(5, "risk_and_costs", "Risk, R:R & Costs", "FAIL", "Entry, Stop Loss, and Target must all be positive numbers.")
    elif direction == "LONG" and not (stop_loss < entry < target):
        _record(5, "risk_and_costs", "Risk, R:R & Costs", "FAIL", "Invalid LONG geometry: requires Stop Loss < Entry < Target.")
    elif direction == "SHORT" and not (target < entry < stop_loss):
        _record(5, "risk_and_costs", "Risk, R:R & Costs", "FAIL", "Invalid SHORT geometry: requires Target < Entry < Stop Loss.")
    else:
        e_dec = to_decimal(entry)
        sl_dec = to_decimal(stop_loss)
        tp_dec = to_decimal(target)
        risk_per_unit = abs(e_dec - sl_dec)
        reward_per_unit = abs(tp_dec - e_dec)
        rr_ratio = (reward_per_unit / risk_per_unit).quantize(Decimal("0.01")) if risk_per_unit > 0 else Decimal("0")

        if capital_inr > Decimal("0") and risk_per_unit > Decimal("0"):
            max_risk_inr = quantize_inr(capital_inr * max_risk_pct / Decimal("100"))
            if market == "CRYPTO":
                raw_qty = (max_risk_inr / risk_per_unit).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
                qty = float(raw_qty)
            else:
                raw_qty = (max_risk_inr / risk_per_unit).to_integral_value(rounding=ROUND_DOWN)
                qty = int(raw_qty)

        net_rr_ratio: Optional[Decimal] = None
        if est_total_cost > Decimal("0") and capital_inr > Decimal("0") and qty > 0:
            qty_dec = to_decimal(qty)
            gross_risk_inr = risk_per_unit * qty_dec
            gross_reward_inr = reward_per_unit * qty_dec
            net_risk = gross_risk_inr + est_total_cost
            net_reward = max(Decimal("0"), gross_reward_inr - est_total_cost)
            if net_risk > Decimal("0"):
                net_rr_ratio = (net_reward / net_risk).quantize(Decimal("0.01"))

        if rr_ratio < min_rr_req:
            _record(
                5,
                "risk_and_costs",
                "Risk, R:R & Costs",
                "FAIL",
                f"R:R {rr_ratio}x is below minimum {min_rr_req}x for {strategy_mode}.",
            )
        elif capital_inr <= Decimal("0"):
            _record(
                5,
                "risk_and_costs",
                "Risk, R:R & Costs",
                "FAIL",
                "Capital ₹ must be > 0 to size paper position safely (fail-closed NO_TRADE).",
            )
        elif qty <= 0:
            min_label = "0.000001 unit" if market == "CRYPTO" else "1 unit"
            _record(
                5,
                "risk_and_costs",
                "Risk, R:R & Costs",
                "FAIL",
                f"Capital ₹{capital_inr} with {max_risk_pct}% risk cap (₹{max_risk_inr}) cannot size {min_label} safely.",
            )
        elif net_rr_ratio is not None and net_rr_ratio < min_rr_req:
            _record(
                5,
                "risk_and_costs",
                "Risk, R:R & Costs",
                "FAIL",
                f"Net R:R {net_rr_ratio}x after est. costs ₹{est_total_cost} is below minimum {min_rr_req}x (gross {rr_ratio}x).",
            )
        else:
            net_note = f", net R:R {net_rr_ratio}x" if net_rr_ratio is not None else ""
            cost_note = f"est. costs ₹{est_total_cost}{net_note}" if est_total_cost > 0 else "costs not entered (GROSS_ONLY estimate)"
            status = "PASS" if est_total_cost > 0 else "WARN"
            _record(
                5,
                "risk_and_costs",
                "Risk, R:R & Costs",
                status,
                f"R:R {rr_ratio}x (>= {min_rr_req}x), suggested qty={qty}, risk cap ₹{max_risk_inr}, {cost_note}.",
            )

    # ── Step 6: Market-Specific & Account Execution Safety Gate ───────────────
    open_positions = int(payload.get("open_positions_count") or 0)
    consec_losses = int(payload.get("consecutive_losses_today") or 0)
    circuit_active = bool(payload.get("circuit_breaker_active"))
    quote_fresh = payload.get("quote_fresh")
    exec_issues: List[str] = []
    exec_warns: List[str] = []

    if not symbol:
        exec_issues.append("Symbol missing.")
    if circuit_active:
        reason = str(payload.get("circuit_breaker_reason") or "drawdown breach").strip()
        exec_issues.append(f"Circuit breaker active ({reason}).")
    if payload.get("risk_state_unavailable"):
        exec_issues.append("PaperTradingEngine risk state unavailable (fail-closed NO_TRADE).")
    if open_positions >= MAX_OPEN_POSITIONS:
        exec_issues.append(f"Max open positions reached ({open_positions}/{MAX_OPEN_POSITIONS}).")
    if consec_losses >= MAX_CONSECUTIVE_LOSSES:
        exec_issues.append(f"Daily halt active ({consec_losses} consecutive losses >= {MAX_CONSECUTIVE_LOSSES}).")
    if payload.get("open_positions") or payload.get("drawdown_pct") is not None:
        from agents.execution.portfolio_risk import evaluate_portfolio_risk

        p_risk = evaluate_portfolio_risk(
            symbol=symbol,
            market=market,
            direction=direction,
            candidate_risk_pct=float(max_risk_pct),
            capital_inr=float(capital_inr),
            open_positions=payload.get("open_positions") or (),
            correlation_matrix=payload.get("correlation_matrix"),
            drawdown_pct=float(payload.get("drawdown_pct") or 0.0),
        )
        exec_issues.extend(p_risk["blockers"])
        exec_warns.extend(p_risk["warnings"])
    if quote_fresh is False:
        exec_issues.append("Quote is stale or timestamp missing.")
    elif quote_fresh is None:
        exec_warns.append("Quote freshness not explicitly verified.")

    _BLOCKING_EVENTS = {"EVENT_BLACKOUT", "NO_NEW_TRADE", "HIGH_RISK_EVENT", "EVENT_RISK_SKIP", "HIGH_RISK"}
    _CLEAR_EVENTS = {"CLEAR", "NORMAL_RISK", "NORMAL", "LOW_RISK"}
    ev_risk_norm = str(payload.get("event_risk") or "UNAVAILABLE").strip().upper()

    if market == "CRYPTO":
        funding_sig = str(payload.get("funding_signal") or "UNAVAILABLE").strip().upper()
        if funding_sig == "LONG_CROWDED_VETO" and direction == "LONG":
            exec_issues.append("Extreme positive funding rate (LONG_CROWDED_VETO) blocks blind LONG.")
        elif funding_sig == "UNAVAILABLE":
            exec_warns.append("Binance Futures funding/OI unavailable; spot-only analysis.")
        if ev_risk_norm in _BLOCKING_EVENTS:
            exec_issues.append(f"High-impact macro/breaking event active ({ev_risk_norm}) — stand aside.")
        elif ev_risk_norm == "REDUCED_RISK":
            exec_warns.append("Elevated macro event risk (REDUCED_RISK) — cut risk size or stand aside.")
        elif ev_risk_norm not in _CLEAR_EVENTS:
            exec_warns.append("Crypto news/event calendar unavailable; verify FOMC/CPI/regulatory headlines.")
    elif market == "FOREX":
        if ev_risk_norm in _BLOCKING_EVENTS:
            exec_issues.append(f"Recent central-bank/CPI event active ({ev_risk_norm}).")
        elif ev_risk_norm == "REDUCED_RISK":
            exec_warns.append("Elevated macro event risk (REDUCED_RISK) — cut risk size.")
        elif ev_risk_norm not in _CLEAR_EVENTS:
            exec_warns.append("Live Forex macro RSS unavailable; verify FOMC/RBI/CPI manually (paper-only).")
    elif market == "COMMODITY":
        oi_mode = str(payload.get("oi_mode") or "PRICE_VOLUME_ONLY").strip().upper()
        if ev_risk_norm in _BLOCKING_EVENTS:
            exec_issues.append(f"High-impact energy/Fed/CPI event active ({ev_risk_norm}).")
        elif ev_risk_norm == "REDUCED_RISK":
            exec_warns.append("Elevated commodity event risk (REDUCED_RISK) — cut risk size.")
        elif ev_risk_norm not in _CLEAR_EVENTS:
            exec_warns.append("Check EIA/OPEC/Fed/CPI schedule manually (COMEX/NYMEX proxy, paper-only).")
        if oi_mode != "LIVE_OI":
            exec_warns.append(f"OI mode is {oi_mode} (MCX live OI offline; no synthetic OI used).")
    else:  # FUTURES / NSE
        ev_risk_nse = str(payload.get("event_risk") or "NORMAL").strip().upper()
        oi_mode = str(payload.get("oi_mode") or "PRICE_VOLUME_ONLY").strip().upper()
        if ev_risk_nse in _BLOCKING_EVENTS:
            exec_issues.append(f"HIGH_RISK corporate/macro event active on symbol ({ev_risk_nse}).")
        elif ev_risk_nse == "REDUCED_RISK":
            exec_warns.append("Elevated corporate/macro event risk (REDUCED_RISK) — cut risk size.")
        if oi_mode != "LIVE_OI":
            exec_warns.append(f"OI mode is {oi_mode} (Box C live OI offline; no synthetic OI used).")

    if exec_issues:
        _record(6, "execution_gate", "Execution & Market Gate", "FAIL", " ".join(exec_issues))
    elif exec_warns:
        _record(6, "execution_gate", "Execution & Market Gate", "WARN", " ".join(exec_warns))
    else:
        _record(6, "execution_gate", "Execution & Market Gate", "PASS", f"{market} execution, risk caps, and freshness checks passed (paper-only).")

    # ── Step 7: Journal Readiness ─────────────────────────────────────────────
    setup_tag = str(payload.get("setup_tag") or "").strip().upper()
    habit_tag = str(payload.get("habit_tag") or "").strip().upper()
    if setup_tag and habit_tag:
        _record(7, "journal_readiness", "Journal & Discipline Plan", "PASS", f"Tagged setup={setup_tag}, habit={habit_tag} (record fees/slippage/mistake post-exit).")
    else:
        _record(7, "journal_readiness", "Journal & Discipline Plan", "WARN", "Add setup_tag and habit_tag before entry so post-trade journal stays measurable.")

    pass_count = sum(1 for s in steps if s["status"] == "PASS")
    warn_count = sum(1 for s in steps if s["status"] == "WARN")
    fail_count = sum(1 for s in steps if s["status"] == "FAIL")
    score_pct = round(((pass_count + 0.5 * warn_count) / len(steps)) * 100.0, 1)

    return {
        "symbol": symbol or "UNKNOWN",
        "market": market,
        "direction": direction or "UNSET",
        "strategy_mode": strategy_mode,
        "decision": "APPROVED_PAPER" if fail_count == 0 else "NO_TRADE",
        "paper_only": True,
        "score_pct": score_pct,
        "pass_count": pass_count,
        "warn_count": warn_count,
        "fail_count": fail_count,
        "blocking_reasons": blockers,
        "warnings": warnings,
        "risk_summary": {
            "capital_inr": float(capital_inr),
            "max_risk_pct": float(max_risk_pct),
            "max_risk_inr": float(max_risk_inr),
            "suggested_qty": qty,
            "risk_reward": float(rr_ratio) if rr_ratio is not None else None,
            "min_rr_required": float(min_rr_req),
            "estimated_total_cost_inr": float(est_total_cost),
        },
        "steps": steps,
    }
