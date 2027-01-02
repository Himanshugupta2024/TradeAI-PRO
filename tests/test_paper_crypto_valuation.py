"""Focused tests for Crypto quote routing, completed-bar reconciliation, FX Decimal math, and honest UNPRICED handling."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import time
from unittest.mock import patch

import pandas as pd
import pytest

from agents.execution.currency import FXRateService
from agents.execution.paper_trading import (
    PaperTradingEngine,
    fetch_crypto_completed_bars,
)
from api.valuation import (
    CRYPTO_MAX_AGE_SEC,
    IST,
    _fetch_single_quote,
    _stale_threshold_seconds,
    resolve_open_trades_valuation,
)


class _OpenTrade:
    def __init__(
        self,
        symbol: str = "DOGEUSDT",
        direction: str = "SHORT",
        entry: float = 0.07123,
        qty: float = 20645.630146,
        sl: float = 0.07431,
        target: float = 0.06402,
    ):
        self.id = 1
        self.symbol = symbol
        self.direction = direction
        self.entry_price = entry
        self.quantity = qty
        self.stop_loss = sl
        self.target = target
        self.entry_time = "2026-12-07T18:59:01.588734+05:30"
        self.signal_type = "SWING"
        self.regime = "TRENDING"
        self.confidence = 72.0
        self.initial_quantity = qty
        self.original_target = target
        self.target_multiplier = 1.0
        self.partial_target = 0.0
        self.partial_taken = False
        self.realized_pnl = 0.0
        self.fx_rate_entry = 85.0


class _EngineStub:
    def __init__(self, trades):
        self.open_trades = list(trades)
        self.trades = []
        self.capital = 500000.0
        self.initial_capital = 500000.0

    def _trade_total_pnl(self, trade):
        return 0.0


class _SvcStub:
    def __init__(self, market_data=None):
        self._market_data = market_data or {}


@pytest.mark.parametrize(
    "symbol,expected_bsym",
    [
        ("DOGEUSDT", "DOGEUSDT"),
        ("BTCUSDT", "BTCUSDT"),
        ("ETHUSDT", "ETHUSDT"),
        ("BTC/USDT", "BTCUSDT"),
        ("SOL-USDT", "SOLUSDT"),
    ],
)
def test_fetch_single_quote_routes_crypto_to_binance_spot_ticker_not_nse(symbol, expected_bsym):
    seen_paths = []

    def _fake_binance(path, **_kwargs):
        seen_paths.append(path)
        return {"symbol": expected_bsym, "price": "0.07050000"}

    def _fail_nse(*_args, **_kwargs):
        raise AssertionError("nse_fetcher must never be called for Crypto symbols")

    with (
        patch("agents.data_ingestion.binance_http.fetch_binance_spot_json", side_effect=_fake_binance),
        patch("agents.market_intelligence.nse_fetcher.fetch_ohlcv", side_effect=_fail_nse),
    ):
        quote = asyncio.run(_fetch_single_quote(symbol))

    assert seen_paths == [f"/api/v3/ticker/price?symbol={expected_bsym}"]
    assert quote["close"] == pytest.approx(0.0705)
    assert quote["source"] == "BINANCE_SPOT_TICKER"
    assert quote["is_stale"] is False


def test_fetch_single_quote_falls_back_to_completed_klines_and_drops_forming_bar():
    now_ms = int(time.time() * 1000)
    bar1_open = now_ms - 2 * 3600 * 1000
    bar1_close = now_ms - 3600 * 1000 - 1
    bar2_open = now_ms - 3600 * 1000
    bar2_close = now_ms - 1000
    forming_open = now_ms
    forming_close = now_ms + 3599 * 1000

    kline_payload = [
        [bar1_open, "0.0700", "0.0710", "0.0695", "0.0702", "1000", bar1_close],
        [bar2_open, "0.0702", "0.0709", "0.0698", "0.0701", "1200", bar2_close],
        [forming_open, "0.0701", "0.9999", "0.0100", "0.5000", "9999", forming_close],
    ]
    seen_paths = []

    def _fake_binance(path, **_kwargs):
        seen_paths.append(path)
        if path.startswith("/api/v3/ticker/price"):
            return None  # simulate ticker failure
        if path.startswith("/api/v3/klines"):
            return kline_payload
        return None

    with (
        patch("agents.data_ingestion.binance_http.fetch_binance_spot_json", side_effect=_fake_binance),
        patch("agents.market_intelligence.nse_fetcher.fetch_ohlcv", side_effect=AssertionError("no NSE")),
    ):
        quote = asyncio.run(_fetch_single_quote("DOGEUSDT"))

    assert seen_paths[0] == "/api/v3/ticker/price?symbol=DOGEUSDT"
    assert seen_paths[1].startswith("/api/v3/klines?symbol=DOGEUSDT&interval=1h&limit=")
    # Must pick bar2 (0.0701), NOT the forming bar (0.5000)
    assert quote["close"] == pytest.approx(0.0701)
    assert quote["high"] == pytest.approx(0.0709)
    assert quote["low"] == pytest.approx(0.0698)
    assert quote["source"] == "BINANCE_SPOT_KLINES"


def test_fetch_crypto_completed_bars_filters_forming_malformed_and_non_crypto():
    now_ms = int(time.time() * 1000)
    good_open = now_ms - 2 * 86400 * 1000
    good_close = now_ms - 86400 * 1000 - 1
    bad_open = now_ms - 3 * 86400 * 1000
    bad_close = now_ms - 2 * 86400 * 1000 - 1
    future_open = now_ms - 3600 * 1000
    future_close = now_ms + 3600 * 1000
    raw = [
        [bad_open, "0.070", "0.065", "0.075", "0.070", "100", bad_close],  # low > high
        [good_open, "0.0710", "0.0745", "0.0705", "0.0730", "2500", good_close],
        [future_open, "0.0730", "0.0800", "0.0720", "0.0790", "3000", future_close],  # forming
    ]

    with patch("agents.data_ingestion.binance_http.fetch_binance_spot_json", return_value=raw):
        bars = fetch_crypto_completed_bars("DOGEUSDT", interval="1d", limit=10)

    assert len(bars) == 1
    assert bars[0]["open"] == pytest.approx(0.071)
    assert bars[0]["high"] == pytest.approx(0.0745)
    assert bars[0]["low"] == pytest.approx(0.0705)
    assert bars[0]["close"] == pytest.approx(0.073)
    assert bars[0]["volume"] == pytest.approx(2500.0)
    assert "+00:00" in bars[0]["timestamp"]

    # Non-crypto never invokes Binance
    with patch("agents.data_ingestion.binance_http.fetch_binance_spot_json", side_effect=AssertionError("no binance")):
        assert fetch_crypto_completed_bars("TCS", interval="1d", limit=10) == []

    # Geo-block / error returns [] honestly
    with patch("agents.data_ingestion.binance_http.fetch_binance_spot_json", return_value=None):
        assert fetch_crypto_completed_bars("DOGEUSDT", interval="1d", limit=10) == []


def test_crypto_valuation_decimal_fx_yahoo_v8_and_24x7_session(monkeypatch):
    import httpx
    import db.runtime_state as rs

    monkeypatch.setattr(rs, "get_runtime_state", lambda *_a, **_kw: {})

    class _FakeYahooResp:
        status_code = 200

        def json(self):
            return {
                "chart": {
                    "result": [
                        {
                            "meta": {"regularMarketPrice": 84.725},
                            "indicators": {"quote": [{"close": [84.71, 84.725]}]},
                        }
                    ]
                }
            }

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: _FakeYahooResp())
    fresh_fx = FXRateService()

    # Check crypto stale threshold even without '/'
    off_hours_ist = datetime(2026, 12, 27, 23, 0, tzinfo=IST)
    assert _stale_threshold_seconds("DOGEUSDT", now=off_hours_ist) == CRYPTO_MAX_AGE_SEC

    with (
        patch(
            "agents.data_ingestion.binance_http.fetch_binance_spot_json",
            return_value={"symbol": "DOGEUSDT", "price": "0.07000"},
        ),
        patch("agents.market_intelligence.nse_fetcher.fetch_ohlcv", side_effect=AssertionError("no NSE")),
        patch("api.valuation.FXRateService.get_instance", return_value=fresh_fx),
    ):
        result = asyncio.run(resolve_open_trades_valuation(_EngineStub([_OpenTrade()]), _SvcStub()))

    tr = result["open_trades"][0]
    assert tr["quote_status"] == "LIVE"
    assert tr["quote_source"] == "BINANCE_SPOT_TICKER"
    assert tr["asset_class"] == "CRYPTO"
    assert tr["quote_currency"] == "USDT"
    assert tr["current_price"] == pytest.approx(0.07)
    assert tr["fx_rate"] == pytest.approx(84.725)
    assert "YAHOO_CHART_V8_DELAYED" in tr["fx_source"]

    # SHORT: (0.07123 - 0.07000) * 20645.630146 = 25.39412507958 USDT
    # * 84.725 = 2151.5172473674155 -> 2151.52 INR (exact ROUND_HALF_UP Decimal)
    expected_native = Decimal("0.00123") * Decimal("20645.630146")
    expected_inr = float((expected_native * Decimal("84.725")).quantize(Decimal("0.01")))
    assert tr["unrealized_pnl"] == expected_inr
    assert tr["priced"] is True
    assert tr["pnl_status"] == "MARKED"
    assert result["summary"]["valuation_status"] == "COMPLETE"
    assert result["summary"]["unpriced_quotes_count"] == 0


def test_crypto_valuation_stays_honestly_unpriced_on_binance_failure(monkeypatch):
    import db.runtime_state as rs

    monkeypatch.setattr(rs, "get_runtime_state", lambda *_a, **_kw: {})
    fx_svc = FXRateService()
    fx_svc.set_test_rate("USDT", "INR", Decimal("85.00"))

    with (
        patch("agents.data_ingestion.binance_http.fetch_binance_spot_json", return_value=None),
        patch("agents.market_intelligence.nse_fetcher.fetch_ohlcv", side_effect=AssertionError("no NSE")),
        patch("api.valuation.FXRateService.get_instance", return_value=fx_svc),
    ):
        result = asyncio.run(resolve_open_trades_valuation(_EngineStub([_OpenTrade()]), _SvcStub()))

    tr = result["open_trades"][0]
    assert tr["quote_status"] == "UNPRICED"
    assert tr["quote_source"] == "ENTRY_FALLBACK"
    assert tr["is_entry_fallback"] is True
    assert tr["priced"] is False
    assert tr["pnl_status"] == "UNPRICED"
    assert tr["unrealized_pnl"] == 0.0
    assert result["summary"]["valuation_status"] == "PARTIAL"
    assert result["summary"]["unpriced_quotes_count"] == 1
    assert result["summary"]["missing_quotes_count"] == 1


def test_btc_usd_is_not_rewritten_to_btcusdt_and_stays_unpriced_if_missing():
    seen_paths = []

    def _fake_binance(path, **_kwargs):
        seen_paths.append(path)
        return None

    with patch("agents.data_ingestion.binance_http.fetch_binance_spot_json", side_effect=_fake_binance):
        quote = asyncio.run(_fetch_single_quote("BTC/USD"))

    assert quote == {}
    assert all("BTCUSDT" not in p for p in seen_paths)
    assert any("BTCUSD" in p for p in seen_paths)


def test_valuation_reuses_slashed_crypto_alias_from_market_data():
    fresh_ts = datetime.now(timezone.utc) - timedelta(minutes=3)
    df = pd.DataFrame([{"timestamp": pd.Timestamp(fresh_ts), "close": 0.0708, "high": 0.0715, "low": 0.0701}])
    fx_svc = FXRateService()
    fx_svc.set_test_rate("USDT", "INR", Decimal("85.00"))

    with (
        patch("api.valuation._fetch_single_quote", side_effect=AssertionError("alias should avoid refetch")),
        patch("api.valuation.FXRateService.get_instance", return_value=fx_svc),
    ):
        result = asyncio.run(
            resolve_open_trades_valuation(_EngineStub([_OpenTrade(symbol="DOGEUSDT")]), _SvcStub({"DOGE/USDT": df}))
        )

    tr = result["open_trades"][0]
    assert tr["quote_status"] == "LIVE"
    assert tr["current_price"] == pytest.approx(0.0708)


def test_reconcile_open_trades_matches_crypto_alias_and_closes_breached_stop(tmp_path, monkeypatch):
    from agents.execution import dynamic_sl_tp as _dsl
    monkeypatch.setattr(_dsl, "_CHART_EDGE_CFG", {"min_sample_for_veto": 30, "buckets": {}})
    engine = PaperTradingEngine(initial_capital=500000.0, log_file=str(tmp_path / "doge_reconcile.json"))
    fx_svc = FXRateService.get_instance()
    fx_svc.set_test_rate("USDT", "INR", Decimal("85.00"))
    try:
        trade = engine.execute(
            symbol="DOGEUSDT",
            direction="SHORT",
            entry=0.07123,
            sl=0.07431,
            tp=0.06402,
            atr=0.002,
            signal_type="SWING",
        )
        assert trade is not None
        trade.entry_time = "2026-12-07T18:59:01.588734+05:30"

        bars = [
            {"timestamp": "2026-12-08T00:00:00+00:00", "open": 0.0715, "high": 0.0730, "low": 0.0705, "close": 0.0725},
            {"timestamp": "2026-12-09T00:00:00+00:00", "open": 0.0750, "high": 0.0760, "low": 0.0740, "close": 0.0755},
        ]
        # Pass bars keyed under slashed alias DOGE/USDT for unslashed DOGEUSDT trade
        closed = engine.reconcile_open_trades({"DOGE/USDT": bars})

        assert len(closed) == 1
        assert closed[0].status == "CLOSED_SL"
        assert closed[0].exit_price == pytest.approx(0.0750)  # gap-aware open fill
        assert closed[0].exit_time == "2026-12-09T00:00:00+00:00"
        assert engine.open_trades == []
    finally:
        fx_svc.clear_test_rates()


def test_non_crypto_routing_preserves_nse_and_forex():
    with patch("api.valuation._fetch_nse_quote", return_value={"close": 3500.0, "source": "NSE_YFINANCE_5M"}) as mock_nse:
        q_nse = asyncio.run(_fetch_single_quote("TCS"))
    mock_nse.assert_called_once_with("TCS")
    assert q_nse["source"] == "NSE_YFINANCE_5M"

    with patch("agents.data_ingestion.forex_fetcher.get_forex_rate", return_value=1.085) as mock_fx:
        q_fx = asyncio.run(_fetch_single_quote("EUR/USD"))
    mock_fx.assert_called_once_with("EUR/USD")
    assert q_fx["source"] == "FOREX_FEED"
    assert q_fx["close"] == pytest.approx(1.085)


def test_service_startup_reconcile_routes_slashless_dogeusdt_to_binance_bars():
    import api.service as svc

    class _RecEngine:
        def __init__(self, trade):
            self.open_trades = [trade]
            self.seen_bars = None

        def reconcile_open_trades(self, bars_by_symbol):
            self.seen_bars = bars_by_symbol
            return []

    sample_bars = [
        {"timestamp": "2026-12-08T00:00:00+00:00", "open": 0.071, "high": 0.072, "low": 0.070, "close": 0.0715, "volume": 100.0}
    ]
    rec_eng = _RecEngine(_OpenTrade(symbol="DOGEUSDT"))

    with (
        patch.object(svc, "_get_engine", return_value=rec_eng),
        patch("agents.execution.paper_trading.fetch_crypto_completed_bars", return_value=sample_bars) as mock_bars,
        patch("agents.market_intelligence.nse_fetcher.fetch_ohlcv", side_effect=AssertionError("no NSE for DOGEUSDT")),
    ):
        asyncio.run(svc._reconcile_open_positions_on_startup())

    assert mock_bars.call_count == 1
    assert mock_bars.call_args.args[:3] == ("DOGEUSDT", "1m", 1000)
    assert mock_bars.call_args.kwargs.get("max_pages") is None
    assert rec_eng.seen_bars == {"DOGEUSDT": sample_bars}

    # Empty crypto bars must skip cleanly (never fall back to NSE or fabricate bars)
    rec_eng_empty = _RecEngine(_OpenTrade(symbol="DOGEUSDT"))
    with (
        patch.object(svc, "_get_engine", return_value=rec_eng_empty),
        patch("agents.execution.paper_trading.fetch_crypto_completed_bars", return_value=[]),
        patch("agents.market_intelligence.nse_fetcher.fetch_ohlcv", side_effect=AssertionError("no NSE on failure")),
    ):
        asyncio.run(svc._reconcile_open_positions_on_startup())
    assert rec_eng_empty.seen_bars is None


def test_service_startup_and_refresh_crypto_routing_handles_mixed_symbols():
    import inspect
    import api.service as svc

    sample_bars = [
        {"timestamp": "2026-12-09T01:00:00+00:00", "open": 0.0705, "high": 0.0712, "low": 0.0699, "close": 0.0702, "volume": 500.0}
    ]

    # Verify refresh-loop priority fetch routes via resolve_instrument_identity + fetch_crypto_completed_bars
    refresh_src = inspect.getsource(svc._refresh_market_data_inner)
    assert 'if asset_class == "CRYPTO":' in refresh_src
    assert 'fetch_crypto_completed_bars, t.symbol, "1h", 2' in refresh_src
    assert 'elif asset_class == "FOREX":' in refresh_src

    # Execute startup reconcile with mixed DOGEUSDT + EUR/USD open positions
    class _MixEngine:
        def __init__(self):
            self.open_trades = [
                _OpenTrade(symbol="DOGEUSDT"),
                _OpenTrade(symbol="EUR/USD"),
            ]
            self.seen_bars = None

        def reconcile_open_trades(self, bars_by_symbol):
            self.seen_bars = bars_by_symbol
            return []

    sample_fx_bars = [
        {"open_ms": 1765242000000, "open": 1.0800, "high": 1.0820, "low": 1.0790, "close": 1.0810}
    ]
    mix_eng = _MixEngine()
    with (
        patch.object(svc, "_get_engine", return_value=mix_eng),
        patch("agents.execution.paper_trading.fetch_crypto_completed_bars", return_value=sample_bars) as mock_bars,
        patch("agents.execution.signal_lifecycle.fetch_market_completed_bars_for_replay", return_value=sample_fx_bars) as mock_fx,
        patch("agents.market_intelligence.nse_fetcher.fetch_ohlcv", side_effect=AssertionError("no NSE for DOGEUSDT/EURUSD")),
    ):
        asyncio.run(svc._reconcile_open_positions_on_startup())

    assert mock_bars.call_count == 1
    assert mock_bars.call_args.args[:3] == ("DOGEUSDT", "1m", 1000)
    assert mock_bars.call_args.kwargs.get("max_pages") is None
    assert mock_fx.call_count == 1
    assert mock_fx.call_args.args[:3] == ("EUR/USD", "1h", "FOREX")
    assert mix_eng.seen_bars["DOGEUSDT"] == sample_bars
    assert len(mix_eng.seen_bars["EUR/USD"]) == 1
    assert mix_eng.seen_bars["EUR/USD"][0]["close"] == 1.0810

