/* TradeAI PRO — Verified Knowledge Center Data Registry
 * Grounded in repository audit dated 2026-12-28.
 * Strictly paper-trading documentation; zero secrets, zero fake stats.
 */
(function (root) {
  'use strict';

  var META = {
    version: '1.0.0',
    lastVerified: '2026-12-28',
    mode: 'Paper trading only (no live broker integration)',
    regulatoryNotice: 'Educational and research tool. Not SEBI-registered; not investment advice.',
    mlGateThresholds: 'OOS samples >= 200, Brier < 0.24, LogLoss < 0.68, ECE < 0.06, Brier Skill Score > 0'
  };

  /* 12-stage platform pipeline */
  var WORKFLOW_STAGES = [
    {
      id: 'stage-data',
      step: 1,
      title: 'Market data',
      engineType: 'RULE-BASED',
      module: 'agents/data_ingestion/',
      summary: 'Collects OHLCV bars, 24h quotes, RSS news, Fear & Greed, and economic calendar snapshots.',
      why: 'Every signal and chart depends on completed, timestamped candles rather than stale ticks.',
      userSees: 'Live Binance Spot candles (<1s WebSocket) on Crypto; delayed public Yahoo/Twelve Data feeds on NSE, Forex, and Commodities.',
      caveat: 'Public NSE and FX feeds are delayed and may have gaps. Missing order-flow feeds are never filled with fake zeros.'
    },
    {
      id: 'stage-analysis',
      step: 2,
      title: 'Market analysis',
      engineType: 'RULE-BASED',
      module: 'agents/market_intelligence/',
      summary: 'Detects swing highs/lows, support/resistance zones, trendlines, order blocks, and multi-timeframe context.',
      why: 'Raw price alone hides where buyers and sellers previously reacted.',
      userSees: 'OrderBlock board, SwingSpectrum shortlist, Breakout levels, and horizontal RES/SUP lines on charts.',
      caveat: 'Levels are computed from closed bars and can shift as new swings form.'
    },
    {
      id: 'stage-indicators',
      step: 3,
      title: 'Technical indicators',
      engineType: 'RULE-BASED',
      module: 'agents/feature_engine/indicators.py',
      summary: 'Calculates EMA, SMA, RSI, MACD, ATR, VWAP, Bollinger Bands, and relative volume spikes.',
      why: 'Standardized indicators quantify trend slope, volatility, and momentum extension.',
      userSees: 'Chart overlays, oscillator sub-panes (RSI/MACD), and indicator status pills inside the Signal Ticket.',
      caveat: 'Indicators lag price and often correlate with each other; five agreeing indicators are not five independent proofs.'
    },
    {
      id: 'stage-regime',
      step: 4,
      title: 'Market regime detection',
      engineType: 'HEURISTIC',
      module: 'agents/feature_engine/regime_classifier.py',
      summary: 'Labels conditions as Trending, Ranging, Choppy, High Volatility, or Low Volatility.',
      why: 'Breakout setups degrade in choppy tape while mean-reversion fails during strong directional trends.',
      userSees: 'Regime tags on Overview, Signal Ticket, Crypto prediction, and AI Learning 2D matrices.',
      caveat: 'Regime classification is rule/heuristic based and reacts after price behavior shifts.'
    },
    {
      id: 'stage-ai',
      step: 5,
      title: 'AI and signal analysis',
      engineType: 'ML (GATED)',
      module: 'agents/signal_engine/ & agents/ai_engine/',
      summary: 'Combines rule-based technical confluence with ML models only when those models pass out-of-sample calibration gates.',
      why: 'Weak or coin-flip ML models should never dilute transparent rule logic.',
      userSees: 'LONG, SHORT, HOLD, or NO_TRADE direction plus an explicit ML GATED badge when ml_weight = 0.',
      caveat: 'Both NSE (Brier 0.254, meta degenerate) and Crypto (Brier 0.250, BSS -0.0487, calibrator degenerate) ML bundles are currently GATED.'
    },
    {
      id: 'stage-validation',
      step: 6,
      title: 'Signal validation',
      engineType: 'RULE-BASED',
      module: 'agents/execution/direction_guard.py',
      summary: 'Checks direction geometry, disabled 15m timeframe rules, NSE overnight short blocks, cost_R <= 0.20, and fill R:R >= 1.50.',
      why: 'Stops malformed setups, late entries, and fee-heavy trades before they enter paper tracking.',
      userSees: 'NO_TRADE or WAIT pills with explicit block reasons such as TIMEFRAME_15M_DISABLED, OPPOSING_LEVEL_TOO_CLOSE, or COST_R_EXCEEDS_MAX.',
      caveat: 'Quality scores are labeled "not validated" and are disabled from filtering or sizing.'
    },
    {
      id: 'stage-sltp',
      step: 7,
      title: 'Entry, SL and TP planning',
      engineType: 'RULE-BASED',
      module: 'agents/execution/dynamic_sl_tp.py',
      summary: 'Builds hybrid structure + ATR stops, front-run TP1/TP2/TP3 targets, round-trip fee buffers, and breakeven offsets.',
      why: 'Fixed percentage stops ignore volatility; structure-only stops ignore noise spikes.',
      userSees: 'Entry, SL, TP1 (1.5R min), TP2, TP3, round-trip cost bps, and fee-adjusted breakeven offset.',
      caveat: 'Hybrid stops are active across live scanners. Widening SL without lowering quantity increases monetary risk.'
    },
    {
      id: 'stage-sizing',
      step: 8,
      title: 'Position sizing',
      engineType: 'RULE-BASED',
      module: 'agents/execution/position_sizing.py',
      summary: 'Calculates quantity from account equity, risk %, stop distance, contract specs, and INR conversion.',
      why: 'Keeps monetary loss per 1R consistent across tight and wide stops.',
      userSees: 'Quantity, INR risk, notional, isolated margin preview (Crypto 1x-20x), estimated liquidation price, and FX pip units.',
      caveat: 'Liquidation estimates use an approximate 0.5% isolated maintenance margin rate; exchange tiers and funding differ.'
    },
    {
      id: 'stage-paper',
      step: 9,
      title: 'Paper trading',
      engineType: 'RULE-BASED',
      module: 'agents/execution/paper_trading.py & signal_lifecycle.py',
      summary: 'Tracks simulated entries, pending orders, fills with spread/slippage reference profiles, and closed results.',
      why: 'Tests discipline and setup rules without risking real capital.',
      userSees: 'Paper Desk (#portfolio) and the Crypto Paper lifecycle dock with Open, Pending, and Closed filters.',
      caveat: 'Zero broker integration exists. Simulated fills cannot replicate live queue priority, market impact, or partial fills.'
    },
    {
      id: 'stage-mgmt',
      step: 10,
      title: 'Trade management',
      engineType: 'RULE-BASED',
      module: 'agents/execution/trailing_sl.py',
      summary: 'Handles same-candle conservative LIQ-first/SL-first checks, TP1 scale-outs, breakeven moves, trailing stops, and missed-bar replay.',
      why: 'Prevents optimistic backtest/paper bias when one candle hits both SL and TP.',
      userSees: 'Live uPnL, Rem %, event timeline, MAE/MFE, and Gross R plus Net* after-cost R in Paper lifecycle.',
      caveat: 'Legacy manual alerts without recorded cost_be_offset deduct default round-trip bps from config/risk_profiles.json.'
    },
    {
      id: 'stage-perf',
      step: 11,
      title: 'Performance evaluation',
      engineType: 'ANALYTICS',
      module: 'agents/analytics/',
      summary: 'Aggregates canonical Net P&L, equity ledger, drawdowns, Risk X-Ray, Scorecard discipline, and statistical tests.',
      why: 'Separates real net expectancy and execution quality from small-sample luck.',
      userSees: 'Performance, Scorecard, Journal, Backtest Lab, and Public Track Record.',
      caveat: 'Profit Factor is masked until N >= 30 closed trades. Historical backtests stay separated from PAPER_FORWARD trades.'
    },
    {
      id: 'stage-learn',
      step: 12,
      title: 'AI learning',
      engineType: 'ANALYTICS',
      module: 'agents/analytics/feedback_loop.py & drift_monitor.py',
      summary: 'Stores immutable outcomes in 6 isolated market buckets, monitors PSI drift, tracks Champion-Challenger ledgers, and adapts weights only after 30 closed trades.',
      why: 'Market edges drift; isolated buckets stop Forex or NSE results from skewing Crypto weights.',
      userSees: '6-market COLD_START status, ML diagnostic cards, Experience Store split (ACTUAL vs SHADOW), and Weight-Change Audit Log.',
      caveat: 'No online reinforcement learning exists. All 6 markets are currently in COLD_START (weights locked at 1.00x).'
    }
  ];

  /* Verified Feature Inventory Matrix */
  var FEATURE_INVENTORY = [
    { id: 'overview', name: 'Market Dashboard', category: 'Markets', status: 'AVAILABLE', route: '/#overview', module: 'api/routers/market.py', apiHint: '/api/dashboard/overview', lastVerified: '2026-12-28', note: 'Multi-market summary, mood strip, regime snapshot, news context.' },
    { id: 'scanner', name: 'Market Scanner', category: 'Markets', status: 'AVAILABLE', route: '/#market', module: 'api/routers/market.py', apiHint: '/api/screener/*', lastVerified: '2026-12-28', note: 'Gainers, losers, and screener opportunities on public feeds.' },
    { id: 'watchlist', name: 'Priority Watchlist', category: 'Markets', status: 'AVAILABLE', route: '/#watchlist', module: 'agents/market_intelligence/watchlist_analyzer.py', apiHint: '/api/watchlist/quotes', lastVerified: '2026-12-28', note: 'Grouped symbols with EOD/delayed quotes cached in Supabase.' },
    { id: 'crypto', name: 'Crypto Live Terminal', category: 'Markets', status: 'AVAILABLE', route: '/crypto', module: 'dashboard/crypto.html', apiHint: '/api/crypto/*', lastVerified: '2026-12-28', note: 'Binance Spot <1s WebSocket, TradingView-style candles, overlays, true fullscreen, Signal Ticket, Paper lifecycle dock, 1x-20x isolated margin simulator.' },
    { id: 'commodity', name: 'Commodities (Global Proxy)', category: 'Markets', status: 'AVAILABLE', route: '/#commodity', module: 'agents/market_intelligence/commodity_scanner.py', apiHint: '/api/commodity/*', lastVerified: '2026-12-28', note: 'COMEX/NYMEX Gold, Silver, Crude proxies (GC=F, SI=F, CL=F). Delayed public Yahoo data, not live MCX ticks.' },
    { id: 'orderblock', name: 'OrderBlock & SMC Board', category: 'Markets', status: 'AVAILABLE', route: '/#orderblock', module: 'agents/market_intelligence/orderblock_engine.py', apiHint: '/api/orderblock/*', lastVerified: '2026-12-28', note: 'SMC zone board, X-ray view, and chart inspection.' },
    { id: 'indexmover', name: 'Index Movers', category: 'Markets', status: 'AVAILABLE', route: '/#indexmover', module: 'agents/market_intelligence/index_mover.py', apiHint: '/api/index-mover/{index}', lastVerified: '2026-12-28', note: 'Constituent contribution snapshot for NIFTY/BANKNIFTY/SENSEX.' },
    { id: 'forex', name: 'Forex Terminal', category: 'Markets', status: 'PARTIALLY AVAILABLE', route: '/#forex', module: 'agents/market_intelligence/forex_scanner.py', apiHint: '/api/forex/*', lastVerified: '2026-12-28', note: 'Read-only live/delayed rates, 15 pairs, 4H/1D charts, pip calculator work. 10y WF DSR is 0.005-0.026. Paper trades gated by admin/focus mode; zero live broker ever.' },
    { id: 'fno', name: 'F&O Desk', category: 'Markets', status: 'PARTIALLY AVAILABLE', route: '/#fno', module: 'api/routers/market.py', apiHint: '/api/fno/*', lastVerified: '2026-12-28', note: 'Underlying overview and chain endpoints exist. Trustworthy live NSE OI requires broker/static-IP feed; legacy PCR routes were removed.' },
    { id: 'nse-pred', name: 'AI Price Forecast', category: 'AI & Signals', status: 'PARTIALLY AVAILABLE', route: '/#nseprediction', module: 'agents/ai_engine/prediction_engine.py', apiHint: '/api/nse/prediction', lastVerified: '2026-12-28', note: 'Statistical fallback active under Render 512MB lightweight mode. Full ML weights remain GATED until OOS gates pass.' },
    { id: 'top-setups', name: 'Top Setups & EdgeScore', category: 'AI & Signals', status: 'PARTIALLY AVAILABLE', route: '/#edge-top-setups', module: 'agents/macro/edge_score_engine.py', apiHint: '/api/edge/top-setups', lastVerified: '2026-12-28', note: 'Heuristic cross-factor ranking; quality_score is labeled "not validated" and does not gate or size trades.' },
    { id: 'next-day', name: 'Next-Day Research Picks', category: 'AI & Signals', status: 'AVAILABLE', route: '/#next-day-picks', module: 'agents/market_intelligence/next_day_picks.py', apiHint: '/api/research/next-day-picks', lastVerified: '2026-12-28', note: 'Research shortlist with generation and forward resolution history.' },
    { id: 'intraday', name: 'Intraday Scanner', category: 'AI & Signals', status: 'PARTIALLY AVAILABLE', route: '/#intraday', module: 'agents/intraday_engine/', apiHint: '/api/intraday/*', lastVerified: '2026-12-28', note: 'Active on NSE cash session bars; 15m auto-signals are off and Yahoo data is delayed.' },
    { id: 'swing', name: 'SwingSpectrum Scanner', category: 'AI & Signals', status: 'AVAILABLE', route: '/#swing', module: 'agents/market_intelligence/swing_scanner.py', apiHint: '/api/swing/*', lastVerified: '2026-12-28', note: 'Daily/EOD morning-buy/before-close-exit candidates with stage filter counters.' },
    { id: 'breakouts', name: 'Breakouts Scanner', category: 'AI & Signals', status: 'AVAILABLE', route: '/#breakouts', module: 'agents/market_intelligence/breakout_scanner.py', apiHint: '/api/breakouts', lastVerified: '2026-12-28', note: 'Structure and trendline breakout discovery across supported symbols.' },
    { id: 'news-cal', name: 'News & Economic Calendar', category: 'Intelligence', status: 'PARTIALLY AVAILABLE', route: '/#overview', module: 'agents/data_ingestion/context_fetcher.py', apiHint: '/api/intelligence/news', lastVerified: '2026-12-28', note: 'Free RSS (Google News, Crypto RSS), Fear & Greed, and Forex public calendar. Paid APIs remain off by default.' },
    { id: 'sltp', name: 'Dynamic SL/TP & Sizing', category: 'Risk & Paper', status: 'AVAILABLE', route: '/crypto', module: 'agents/execution/dynamic_sl_tp.py', apiHint: '/api/risk/dynamic-sl-tp', lastVerified: '2026-12-28', note: 'Hybrid structure + ATR stops, cost_R <= 0.20 gate, fill R:R >= 1.50 gate, INR sizing, isolated margin liquidation preview.' },
    { id: 'paper-desk', name: 'Paper Trading Desk', category: 'Risk & Paper', status: 'AVAILABLE', route: '/#portfolio', module: 'dashboard/paper_desk.js', apiHint: '/api/paper/desk', lastVerified: '2026-12-28', note: 'Unified multi-market paper execution, native quote + INR ledger, live Crypto @miniTicker WS updates. Writes require X-Admin-Key when configured.' },
    { id: 'trade-flow', name: 'Trade Flow & Session Radar', category: 'Risk & Paper', status: 'BETA', route: '/#tradeflow', module: 'agents/market_intelligence/session_radar.py', apiHint: '/api/session-radar', lastVerified: '2026-12-28', note: 'DST-aware IST session matrix + cached scan snapshot. Scan trigger is admin-gated when key is set.' },
    { id: 'risk-gauge', name: 'Risk Gauge & Macro Heatmap', category: 'Risk & Paper', status: 'PARTIALLY AVAILABLE', route: '/#edge-risk-gauge', module: 'agents/macro/risk_gauge.py', apiHint: '/api/edge/risk-gauge', lastVerified: '2026-12-28', note: 'Heuristic macro context and risk-off indicators; educational context only.' },
    { id: 'perf', name: 'Performance & Reconciliation', category: 'Performance Lab', status: 'AVAILABLE', route: '/#performance', module: 'agents/analytics/performance_calculator.py', apiHint: '/api/performance/reconciliation', lastVerified: '2026-12-28', note: 'Canonical Net P&L, equity ledger, drawdown episodes, and reconciliation discrepancy checks.' },
    { id: 'scorecard', name: 'Scorecard', category: 'Performance Lab', status: 'AVAILABLE', route: '/#scorecard', module: 'agents/analytics/scorecard_engine.py', apiHint: '/api/analytics/scorecard/v2', lastVerified: '2026-12-28', note: 'Separates pre-trade setup quality from post-trade rule discipline; never labels quality as win probability.' },
    { id: 'learning', name: 'AI Learning Engine', category: 'Performance Lab', status: 'BETA', route: '/#learning', module: 'agents/analytics/feedback_loop.py', apiHint: '/api/intelligence/learning-status', lastVerified: '2026-12-28', note: '6 isolated stores, 24/7 Crypto scheduler, PSI drift monitor, Champion-Challenger ledgers, Experience Store. Currently COLD_START (<30 trades/market).' },
    { id: 'journal', name: 'Trading Journal & Shadow Replay', category: 'Performance Lab', status: 'AVAILABLE', route: '/#journal', module: 'agents/analytics/trade_journal.py', apiHint: '/api/journal', lastVerified: '2026-12-28', note: 'Trade notes, mistake tags, paper import, and shadow replay comparing disciplined vs actual decisions.' },
    { id: 'backtest', name: 'Backtest Lab V2 & Risk X-Ray', category: 'Performance Lab', status: 'AVAILABLE', route: '/#backtest', module: 'api/routers/backtest.py', apiHint: '/api/intelligence/backtest/*', lastVerified: '2026-12-28', note: '5 strategy variants, portfolio INR backtest, walk-forward, Monte Carlo, Bootstrap 95% Sharpe CI, VaR/CVaR, correlation hysteresis.' },
    { id: 'track-record', name: 'Public Track Record', category: 'Performance Lab', status: 'AVAILABLE', route: '/track-record', module: 'dashboard/track-record.html', apiHint: '/api/track-record', lastVerified: '2026-12-28', note: 'All closed paper trades including losers, validation box, and 10y Forex walk-forward honesty table.' },
    { id: 'meme', name: 'Crypto Meme Radar', category: 'Experimental', status: 'EXPERIMENTAL', route: '/crypto', module: 'agents/ai_engine/meme_predictor.py', apiHint: '/api/crypto/meme', lastVerified: '2026-12-28', note: 'Heuristic risk education scanner (not ML, not buy recommendations). Cold cache returns warming_up.' },
    { id: 'barrier', name: 'Barrier Outcome Model', category: 'Experimental', status: 'EXPERIMENTAL', route: '/#learning', module: 'agents/ai_engine/outcome_predictor.py', apiHint: 'CLI: train_and_publish.py --target-mode barrier_tp_before_sl', lastVerified: '2026-12-28', note: 'Calibrated TP-before-SL offline trainer exists; not yet promoted to live scoring.' },
    { id: 'admin', name: 'Admin & Market Focus Console', category: 'System', status: 'AVAILABLE', route: '/admin.html', module: 'api/routers/admin.py', apiHint: '/api/admin/*', lastVerified: '2026-12-28', note: 'Protected by X-Admin-Key. Controls NSE Focus Mode, Crypto/Forex switch, kill switch, runtime knobs, and model sync.' },
    { id: 'flag-15m', name: 'Automated 15m Signals', category: 'Safety Gates', status: 'DISABLED', route: '/crypto', module: 'config/risk_profiles.json', apiHint: 'disable_15m_signals = true', lastVerified: '2026-12-28', note: 'Turned off due to noise and high round-trip fee drag. Manual tracking displays a 15m warning.' },
    { id: 'flag-short', name: 'NSE Cash Overnight SHORT', category: 'Safety Gates', status: 'DISABLED', route: '/#orderblock', module: 'config/risk_profiles.json', apiHint: 'nse_cash_no_overnight_short = true', lastVerified: '2026-12-28', note: 'Disabled for cash equities; labeled "futures only" and reported separately.' },
    { id: 'flag-ml', name: 'Live ML Weight Injection', category: 'Safety Gates', status: 'DISABLED', route: '/#learning', module: 'agents/ai_engine/ml_promotion_gate.py', apiHint: 'ml_weight = 0.0 (fail-closed)', lastVerified: '2026-12-28', note: 'NSE and Crypto bundles fail OOS calibration gates; rule-based fallbacks remain active.' },
    { id: 'flag-broker', name: 'Live Broker / Exchange Orders', category: 'Safety Gates', status: 'DISABLED', route: '/legal', module: 'Global safety rule', apiHint: 'Paper-only invariant', lastVerified: '2026-12-28', note: 'Permanently disabled across all markets. Zero real capital execution.' },
    { id: 'plan-rl', name: 'Online Reinforcement Learning', category: 'Roadmap', status: 'PLANNED', route: '/#learning', module: 'Deferred', apiHint: 'Not implemented', lastVerified: '2026-12-28', note: 'Deferred until sample counts (>=30/market) and calibrated barrier models pass gates.' },
    { id: 'plan-oi', name: 'Real-Time NSE L1 / OI Feed', category: 'Roadmap', status: 'PLANNED', route: '/#fno', module: 'feed/shoonya_client.py', apiHint: 'Requires static IP / broker feed', lastVerified: '2026-12-28', note: 'Render shared IPs trigger broker INVALID_IP; Upstox Analytics Token is a zero-static-IP read-only candidate.' },
    { id: 'plan-auth', name: 'Multi-User Cloud Accounts', category: 'Roadmap', status: 'PLANNED', route: '/legal#privacy', module: 'Not implemented', apiHint: 'Single workspace today', lastVerified: '2026-12-28', note: 'No user sign-up exists; preferences stay in browser localStorage.' }
  ];

  /* Feature Guide Categories A-I */
  var FEATURE_GUIDES = [
    {
      id: 'guide-dashboard',
      code: 'A',
      title: 'Market Dashboard',
      status: 'AVAILABLE',
      level: 'Beginner',
      route: '/#overview',
      routeLabel: 'Open Overview',
      what: 'Top-level screen showing multi-market mood, index quotes, watchlist snapshots, news context, and market-focus status.',
      problem: 'Without one overview, traders jump between tabs and miss macro risk-off days or stale data warnings.',
      howItWorks: 'Aggregates cached overview payloads, market regime summaries, RSS news sentiment, and session eligibility flags. On Render Free it relies on Cloudflare edge caching to stay within 512MB RAM.',
      howToAccess: 'Open `/` or select Overview, Market, or Watchlist from the left Command Center sidebar.',
      steps: [
        'Check the top mood and freshness badges before trusting any ticker.',
        'Scan NSE Focus Mode / Crypto & Forex switch state in the sidebar footer.',
        'Open Market Scanner for gainers/losers or Watchlist for your tracked symbols.',
        'Treat every mover as context to inspect, not an automatic entry.'
      ],
      example: 'A coin shows +8% on the 24h scanner while overall breadth is negative and Fear & Greed reads 15 (Extreme Fear). Instead of chasing the spike, inspect structure and wait for a pullback setup.',
      metrics: 'Market mood score (heuristic), 24h change %, volume, breadth across the full USDT universe, data freshness age.',
      limitations: 'NSE index and equity feeds come from public Yahoo endpoints (delayed). A green mover list never guarantees follow-through.',
      related: ['Charts & Technical Analysis', 'AI Intelligence & Market Regime', 'News & Economic Calendar']
    },
    {
      id: 'guide-charts',
      code: 'B',
      title: 'Charts and Technical Analysis',
      status: 'AVAILABLE',
      level: 'Beginner',
      route: '/crypto',
      routeLabel: 'Open Crypto Chart',
      what: 'Canvas-based TradingView-style candlestick workspace with drawing tools, multi-timeframe switching, overlays, bar replay, and true workspace fullscreen.',
      problem: 'Raw numbers hide wick rejections, structure breaks, and nearby support/resistance obstacles.',
      howItWorks: 'Renders OHLCV bars (`opens`, `highs`, `lows`, `closes`, `volumes`) with DPR scaling. Computes EMA, SMA, Bollinger Bands, VWAP, RSI/MACD sub-panes, Volume Profile, swing S/R, trendlines, BOS/CHoCH, FVG, and SMC Order Blocks on the client.',
      howToAccess: 'Open `/crypto` for `<1s` Binance Spot candles, `/#forex` for `1H`/`4H`/`1D` EUR/USD & major FX charts, or `/#orderblock` for SMC chart inspection.',
      steps: [
        'Start on 1D or 4H to confirm trend bias before zooming into 1H.',
        'Toggle Indicators -> Clean 4H if the chart feels crowded.',
        'Read the top legend strip for EMA slope, active Order Blocks, and trendline breaks.',
        'Use the fullscreen button (square icon) to expand the full workspace while keeping the left tool rail and 34px bottom dock strip visible.',
        'Click Reset on the bottom status bar if zoomed-in candles push SL or TP off-screen.'
      ],
      example: 'On BTC/USDT 15m, price wicks to 48,957 and closes at 48,710 while EMA 200 slopes down at 49,147. Reading candle wicks + EMA slope reveals a counter-trend rejection rather than a clean breakout.',
      metrics: 'EMA (50/200 default, configurable), RSI (14), MACD (12,26,9), ATR, VWAP, Bollinger Bands (20,2), Volume spikes, Order Blocks, S/R levels.',
      limitations: 'No indicator predicts future prices on its own. Indicators summarize past candles: EMA lags turns, RSI stays overbought in strong trends, and 15m bars contain high noise.',
      related: ['Market Dashboard', 'Dynamic SL/TP & Position Sizing', 'AI Trading Signals']
    },
    {
      id: 'guide-signals',
      code: 'C',
      title: 'AI Trading Signals',
      status: 'PARTIALLY AVAILABLE',
      level: 'Beginner',
      route: '/crypto',
      routeLabel: 'Open Signal Ticket',
      what: 'Structured LONG, SHORT, HOLD, or NO_TRADE trade proposals combining direction, entry, SL, TP1/TP2/TP3, R:R, and gate status.',
      problem: 'Generic BUY/SELL arrows hide risk distance, nearby resistance, fee drag, and whether an ML model actually passed validation.',
      howItWorks: 'Rule-based scanners generate candidate setups. Direction Guard validates geometry, R:R >= 1.50 (including simulated fill slippage), cost_R <= 0.20, disabled 15m rules, and NSE overnight short blocks. ML predictions apply only when promotion gates pass.',
      howToAccess: 'Inspect the right-rail Signal Ticket on `/crypto`, cards on `/#forex`, `/#swing`, `/#intraday`, or `/#edge-top-setups`.',
      steps: [
        'Read the verdict pill first: LONG, SHORT, WAIT, HOLD, or NO_TRADE.',
        'Check timeframe alignment (4H vs 1H). If HTF conflicts, the ticket displays NO_TRADE.',
        'Verify ML status: if ML GATED appears, probabilities are withheld and only rule logic applies.',
        'Inspect Stop Loss basis, TP1 R:R, Est Cost_R, and any warning badges (e.g., OPPOSING_LEVEL_TOO_CLOSE).',
        'Respect NO_TRADE — skipping low-expectancy or high-cost setups protects capital.'
      ],
      example: 'A BTC/USDT 15m chart displays REF LONG with TP1 R:R 0.91 and TIMEFRAME_15M_DISABLED. Because reward is smaller than risk and 15m is turned off, the right action is NO_TRADE.',
      metrics: 'Direction, Entry, SL, TP1/TP2/TP3, R:R at nominal & fill price, cost_R, quality_score (labeled "not validated"), ML gate state, signal expiration.',
      limitations: 'Confidence scores and quality_score are NOT calibrated win probabilities. Signal generation degrades when upstream feeds are stale or rate-limited.',
      related: ['Dynamic SL/TP & Position Sizing', 'AI Intelligence & Market Regime', 'AI Learning']
    },
    {
      id: 'guide-regime',
      code: 'D',
      title: 'AI Intelligence and Market Regime',
      status: 'PARTIALLY AVAILABLE',
      level: 'Intermediate',
      route: '/#edge-macro-heatmap',
      routeLabel: 'Open Macro Heatmap',
      what: 'Context layer classifying market regimes, higher-timeframe conflicts, news sentiment, economic calendar event risk, and crypto order-flow/derivatives snapshots.',
      problem: 'Using breakout entries inside a choppy sideways range repeatedly hits stop losses.',
      howItWorks: 'Combines trend/volatility classifiers (`regime_classifier.py`), multi-timeframe alignment checks (4H bias vs 1H structure), free RSS headlines (`context_fetcher.py`), public economic calendars (`forex_event_gate.py`), and Binance spot/perp snapshots where reachable.',
      howToAccess: 'View Regime pills on the Signal Ticket, Orderflow & CVD / Market Context tabs in `/crypto`, Macro Heatmap (`/#edge-macro-heatmap`), and Risk Gauge (`/#edge-risk-gauge`).',
      steps: [
        'Identify the active regime: Trending, Ranging, Choppy, High Volatility, or Low Volatility.',
        'Confirm higher-timeframe direction (4H/1D) agrees with your setup timeframe (1H).',
        'Check News and Event Risk tags (CPI, FOMC, NFP, RBI, earnings) to avoid entering right before volatility spikes.',
        'On Crypto, check Funding Rate and CVD only when the feed reports live data; ignore unavailable slots.'
      ],
      example: 'EUR/USD 4H shows TA: BEARISH and HTF: BEARISH with News: NEUTRAL and Cal: NORMAL_RISK. That gives cleaner context than entering during a central-bank rate decision.',
      metrics: 'Regime label, HTF bias, RSS sentiment score (heuristic), event risk flag, funding rate & OI (where live), correlation regime (NORMAL vs FUSED).',
      limitations: 'Sentiment uses keyword/heuristic scoring from free RSS feeds, not institutional NLP feeds. Missing order-flow data is shown as unavailable, never zero.',
      related: ['AI Trading Signals', 'Backtesting', 'AI Learning']
    },
    {
      id: 'guide-sltp',
      code: 'E',
      title: 'Dynamic SL/TP and Position Sizing',
      status: 'AVAILABLE',
      level: 'Beginner',
      route: '/crypto',
      routeLabel: 'Open Sizing Calculator',
      what: 'Hybrid Stop Loss / Take Profit planner paired with fixed-risk position sizing and Crypto isolated-margin liquidation checks.',
      problem: 'Arbitrary stop losses get wicked out by routine volatility, and fixed quantities turn wide stops into oversized rupee losses.',
      howItWorks: 'Combines market structure swing levels with an ATR volatility buffer (min/max ATR bounds from `config/risk_profiles.json`), enforces a round-trip cost floor, projects TP1/TP2/TP3, and computes fill-adjusted R:R. Position sizing solves Qty = (Capital * Risk%) / |Entry - SL| converted to INR.',
      howToAccess: 'Use the Signal Ticket + Paper lifecycle form on `/crypto`, the Forex Pip/Lot/INR-Risk calculator on `/#forex`, or the Paper Desk ticket inside `/#portfolio`.',
      steps: [
        'Set account capital (INR) and risk % per trade (0.5%-1.0% reference range).',
        'Enter Entry, Structure + ATR Stop Loss, and TP1 (verify R:R >= 1.50).',
        'Check Est Cost_R: if fee + slippage exceeds 0.20R (very tight stop), widen to valid structure or skip.',
        'If testing Crypto isolated leverage (1x-20x), confirm Max Safe Leverage and verify liquidation never triggers before SL (`LIQ_BEFORE_SL` blocks tracking).'
      ],
      example: 'Capital INR 1,00,000, Risk 0.5% = INR 500 max risk. If Entry = 50,000 and SL = 49,000 (1,000 distance), risk per unit is 1,000. Widening SL to 48,000 (2,000 distance) halves quantity to keep risk fixed at INR 500.',
      metrics: 'SL distance (% and ATR), TP1/TP2/TP3 R:R, cost_R, round-trip bps, Qty, INR Risk, Notional, Margin, Est. Liquidation Price, Max Safe Leverage.',
      limitations: 'Liquidation previews assume approximate 0.5% isolated MMR; real exchange tiers and 8h funding vary. Tax/TDS rules (India VDA 30%+4% cess, 1% TDS) apply separately on real trades.',
      related: ['Paper Trading', 'Performance Lab', 'Glossary']
    },
    {
      id: 'guide-paper',
      code: 'F',
      title: 'Paper Trading',
      status: 'AVAILABLE',
      level: 'Beginner',
      route: '/#portfolio',
      routeLabel: 'Open Paper Desk',
      what: 'End-to-end simulated order and lifecycle tracker across Crypto, Forex, Commodities, and NSE.',
      problem: 'Testing strategies directly with live capital mixes learning mistakes with financial loss.',
      howItWorks: 'Maintains two complementary views: Paper Desk (`paper_trading.py`, INR-normalized portfolio ledger) and Crypto Signal Lifecycle (`signal_lifecycle.py`, bar-by-bar PENDING -> ACTIVE -> TP1_HIT -> BE/TP2_HIT/SL_HIT/LIQUIDATED). Same-candle overlap resolves conservatively: LIQ-first, then SL-first. Missed-bar replay catches skipped candles after downtime.',
      howToAccess: 'Open `/#portfolio` for the unified Paper Desk, or open the bottom dock "Paper lifecycle" tab on `/crypto`.',
      steps: [
        'Track a valid setup from a signal card or fill the labeled calculator form.',
        'Monitor PENDING setups until price reaches entry; cancel setups whose thesis breaks.',
        'After TP1 hits, verify SL moves to fee-adjusted breakeven and remaining % updates.',
        'Review both Gross R and Net* (after-cost) R once a trade closes.',
        'Use Journal import to tag execution mistakes after each session.'
      ],
      example: 'A closed BTCUSDT LONG 1H trade shows +3.98R gross with a 0.166% tight stop. Deducting the 20 bps default round-trip Crypto cost equals 1.20R cost, leaving +2.78R Net* and triggering HIGH COST >0.2R.',
      metrics: 'Realized/unrealized P&L (native quote + INR), Gross R, Net* R (after cost), Cost_R, Rem %, MAE/MFE, Liq status, TP1/TP2/SL/BE counts.',
      limitations: 'Paper trading is simulation only. Fills do not model order-book depth, queue position, slippage spikes during news, or emotional stress. Write actions require X-Admin-Key when configured.',
      related: ['Dynamic SL/TP & Position Sizing', 'Performance Lab', 'Public Track Record']
    },
    {
      id: 'guide-perf-lab',
      code: 'G',
      title: 'Performance Lab (All 6 Modules)',
      status: 'AVAILABLE',
      level: 'Intermediate',
      route: '/#performance',
      routeLabel: 'Open Performance',
      what: 'Six distinct analysis tools that separate live paper-forward results, execution discipline, historical simulations, and adaptive learning.',
      problem: 'Mixing backtests, manual experiments, and rule-following trades into one win-rate number hides whether a strategy actually works.',
      howItWorks: 'Uses canonical Net P&L (`performance_calculator.py`), equity ledger reconciliation (`equity_ledger.py`), discipline scoring (`scorecard_engine.py`), feedback stores (`feedback_loop.py`), journal shadow replay (`shadow_replay.py`), and walk-forward backtests (`api/routers/backtest.py`).',
      howToAccess: 'Use the Performance Lab section in the left sidebar of `/`.',
      steps: [
        'Performance (`/#performance`): Review canonical Net P&L, equity curve, drawdown episodes, and ledger reconciliation discrepancies.',
        'Scorecard (`/#scorecard`): Compare pre-trade setup quality vs post-trade rule discipline. A lucky winner with broken rules scores low; a disciplined stop-out scores high.',
        'AI Learning (`/#learning`): Inspect the 6-market weight hierarchy, ML diagnostic cards, Champion-Challenger ledgers, drift status, and Experience Store split.',
        'Journal (`/#journal`): Record trade observations, mistake tags, and inspect Shadow Replay comparing disciplined rules vs actual history.',
        'Backtest Lab (`/#backtest`): Run single-symbol or multi-asset INR simulations with costs, Risk X-Ray (VaR/CVaR, correlation regime), and Monte Carlo / Bootstrap checks.',
        'Track Record (`/track-record`): View every closed paper trade including losers, statistical validation box, and the 10-year Forex walk-forward honesty table.'
      ],
      example: 'Before claiming an edge, require at least 30 closed PAPER_FORWARD trades, Net R* > 0 after costs, and separate verification in Backtest Lab out-of-sample windows.',
      metrics: 'Net P&L, equity curve, max drawdown, win rate, Gross vs Net expectancy, Profit Factor (masked <30 trades), discipline score, Sharpe CI.',
      limitations: 'Track Record requires the paper-trading database; if offline or read-only, the page shows an explicit unavailable notice rather than fake numbers.',
      related: ['Paper Trading', 'Backtesting', 'AI Learning']
    },
    {
      id: 'guide-backtest',
      code: 'H',
      title: 'Backtesting and Statistical Validation',
      status: 'AVAILABLE',
      level: 'Intermediate',
      route: '/#backtest',
      routeLabel: 'Open Backtest Lab',
      what: 'Historical strategy simulator with 5 variants, transaction costs, portfolio correlation checks, walk-forward splits, and Monte Carlo / Bootstrap tests.',
      problem: 'Curve-fitted backtests with zero fees produce impressive charts that lose money immediately on unseen bars.',
      howItWorks: 'Simulates `RAW_TL`, `V2_FILTERED`, `V2_OB_CONF`, `V3_DYNAMIC_SLTP`, and `V3_NO_EARLY_CUT` using chronological splits (oldest dev / newest out-of-sample test), conservative execution assumptions, and deterministic Monte Carlo permutation (n=1000, seed=42) plus Bootstrap 95% Sharpe confidence intervals.',
      howToAccess: 'Open Backtest Lab (`/#backtest`) from the sidebar. Public callers get safe rate/bar caps (`<=2000` bars, `<=4` portfolio symbols) to protect Render 512MB RAM.',
      steps: [
        'Choose strategy variant, symbol (or portfolio basket), timeframe (1H/4H/1D), and bar count.',
        'Confirm transaction cost and slippage assumptions are active.',
        'Compare in-sample vs out-of-sample performance and inspect Deflated Sharpe (DSR) / Monte Carlo p-value.',
        'Check Risk X-Ray for top drawdown episodes, risk contributions, VaR/CVaR (95%/99%), and correlation regime (NORMAL vs FUSED).',
        'Run Compare view to inspect delta across two saved runs.'
      ],
      example: 'In TradeAI PRO\'s real 10-year Forex audit (15 pairs, ~2,599 closed daily bars), LEGACY_ATR_1.5X lost -0.085R avg (DSR 0.005). Switching to HYBRID_COST_FILTER cut drawdown from 95.4R to 54.8R (-0.041R avg, DSR 0.026) — still negative, proving honesty matters more than tweaking multipliers.',
      metrics: 'Trades (N), win rate, Avg R (before/after cost), Profit Factor, Max Drawdown, DSR, Monte Carlo p-value, Bootstrap 95% Sharpe CI, VaR/CVaR.',
      limitations: 'Profitable historical simulations never guarantee future returns. Sample sizes below 100 test trades are noisy, and Yahoo historical bars omit historical bid-ask spreads.',
      related: ['Performance Lab', 'AI Learning', 'Glossary']
    },
    {
      id: 'guide-learning',
      code: 'I',
      title: 'AI Learning Engine',
      status: 'BETA',
      level: 'Advanced',
      route: '/#learning',
      routeLabel: 'Open AI Learning',
      what: 'Five-layer adaptive feedback system that tracks trade outcomes per market, monitors model drift, and gates ML promotion.',
      problem: 'Earlier versions shared global weights across markets, ignored Crypto weekends, and failed to consume Crypto learned weights inside predictions.',
      howItWorks: 'Layer 1 records immutable candidates in Experience Store (`actual_paper` vs `shadow_replay`). Layer 2 isolates 6 market weight stores (`ORDERBLOCK`, `FNO`, `CRYPTO`, `FOREX`, `COMMODITY`, `INDEX_MOVERS`) with hierarchical Bayesian shrinkage and 2D regime adaptation. Layer 3 supports offline ML & barrier-model training (`train_and_publish.py`). Layer 4 enforces fail-closed calibration gates (`Brier < 0.24`, `LogLoss < 0.68`, `ECE < 0.06`, `BSS > 0`) and Champion-Challenger ledgers (`kronos`, `nse_ml`, `crypto_ml`, `barrier_outcome`). Layer 5 monitors PSI drift (`drift_monitor.py`).',
      howToAccess: 'Open AI Learning (`/#learning`) under Performance Lab.',
      steps: [
        'Inspect the 6-market hierarchy table: confirm which markets are COLD_START (<30 closed trades) vs active.',
        'Check NSE and Crypto ML Diagnostics cards (Brier, BSS, LogLoss, ECE, DEGENERATE flags).',
        'Review Champion-Challenger ledgers to verify which version is incumbent.',
        'Check DRIFT badge and Experience Store counts (`ACTUAL` vs `SHADOW` kept separate).',
        'Inspect Weight-Change Audit Log to see exact old -> new weight shifts once 30 trades accumulate.'
      ],
      example: 'All 6 markets currently sit in COLD_START (ORDERBLOCK 16/30, CRYPTO 4/30, others 0/30), so weights remain locked at 1.00x. Crypto predictions already wire into `learned_weights_crypto:v1` so adaptation activates automatically once 30 genuine trades close.',
      metrics: 'Total trades per market, learning state (COLD_START/EARLY/ACTIVE), Brier Score, Brier Skill Score, Log Loss, ECE, PSI drift, failure tags.',
      limitations: 'No continuous online reinforcement learning exists (intentionally deferred). Reliability bin SVGs stay blank until the next retrain writes `reliability_bins` to `model_meta.json`.',
      related: ['Performance Lab', 'Backtesting', 'FAQ']
    }
  ];

  /* Step-by-step User Journeys */
  var JOURNEYS = {
    beginner: {
      title: 'Beginner journey',
      subtitle: 'Go from opening the dashboard to reviewing your first closed paper trade.',
      steps: [
        { title: 'Understand the dashboard', objective: 'Read market mood, data freshness, and active market switches.', instructions: 'Open Overview and check the top ticker, mood pill, and sidebar NSE Focus Mode badge.', lookFor: 'Delayed-data tags and whether Crypto/Forex research is enabled.', mistake: 'Assuming a green ticker automatically means it is safe to buy.', route: '/#overview', routeLabel: 'Open Overview' },
        { title: 'Select a market', objective: 'Pick one market matching your session and data quality.', instructions: 'Start with Crypto (`/crypto`) for 24/7 `<1s` live bars or NSE Overview for daily Indian equities.', lookFor: 'Live WebSocket indicator vs delayed Yahoo label.', mistake: 'Switching rapidly between Crypto, Forex, and F&O at the same time.', route: '/crypto', routeLabel: 'Open Crypto' },
        { title: 'Read a chart', objective: 'Identify trend direction, nearest S/R, and candle wicks.', instructions: 'Switch to 4H first, then 1H. Enable EMA, Volume, and S/R only (or press Clean 4H).', lookFor: 'Whether price is above/below EMA 200 and whether wicks reject nearby RES/SUP.', mistake: 'Zooming to 20 bars on 15m and missing macro trend resistance.', route: '/crypto', routeLabel: 'Open Chart' },
        { title: 'Understand a trading signal', objective: 'Decode every field in a Signal Ticket before trusting it.', instructions: 'Read Direction, Entry, SL, TP1/TP2, R:R, ML Gate badge, and HTF alignment.', lookFor: 'Explicit NO_TRADE reasons such as OPPOSING_LEVEL_TOO_CLOSE or TIMEFRAME_15M_DISABLED.', mistake: 'Treating heuristic confidence % as a guaranteed probability of winning.', route: '/crypto', routeLabel: 'Inspect Signal Ticket' },
        { title: 'Learn Stop Loss and Take Profit', objective: 'Keep risk per trade constant regardless of stop width.', instructions: 'Test two different SL distances in the Position Sizing calculator below and watch Quantity adjust.', lookFor: 'R:R >= 1.50 to TP1 and Est Cost_R <= 0.20.', mistake: 'Widening Stop Loss without reducing position size.', route: '#tutorials', routeLabel: 'Open Calculator' },
        { title: 'Create a paper trade', objective: 'Log a valid 1H or 4H paper setup cleanly.', instructions: 'Open Paper lifecycle dock on `/crypto` or Paper Desk (`/#portfolio`) and submit a setup with R:R >= 1.50.', lookFor: 'Clear PENDING status and fee-adjusted Cost_R preview.', mistake: 'Manually tracking disabled 15m setups with ultra-tight stops (<0.5%).', route: '/#portfolio', routeLabel: 'Open Paper Desk' },
        { title: 'Review the trade in Journal', objective: 'Separate good process from lucky outcomes.', instructions: 'Import or record the closed trade in Journal and note whether you followed entry/SL rules.', lookFor: 'Repeat mistakes such as chasing late entries or counter-trend trades.', mistake: 'Only journaling losers and skipping rule-breaking winners.', route: '/#journal', routeLabel: 'Open Journal' },
        { title: 'View Performance', objective: 'Check cumulative results honestly after closing trades.', instructions: 'Open Performance and Public Track Record to inspect Net P&L, drawdown, and sample count.', lookFor: 'Sample warnings (<30 trades) and Gross vs Net* after-cost R.', mistake: 'Judging a strategy from 2 or 3 trades.', route: '/#performance', routeLabel: 'Open Performance' }
      ]
    },
    intermediate: {
      title: 'Intermediate journey',
      subtitle: 'Filter low-quality setups using regime context, structure, sizing, and backtests.',
      steps: [
        { title: 'Use multiple indicators intentionally', objective: 'Combine one trend, one momentum, and one volatility measure.', instructions: 'Pair EMA 50/200 (trend) + RSI or MACD (momentum) + ATR/Volume (volatility & participation).', lookFor: 'Divergence or confirmation, not five identical moving averages.', mistake: 'Stacking 10 correlated indicators and double-counting the same signal.', route: '/crypto', routeLabel: 'Open Chart Indicators' },
        { title: 'Understand market regimes', objective: 'Match strategy type to active market conditions.', instructions: 'Compare regime tags on Signal Ticket and Macro Heatmap before taking a breakout.', lookFor: 'TRENDING vs CHOPPY/RANGING tags and HTF alignment.', mistake: 'Trading breakouts inside a sideways range.', route: '/#edge-macro-heatmap', routeLabel: 'Open Macro Heatmap' },
        { title: 'Identify market structure', objective: 'Use BOS/CHoCH, swing pivots, and Order Blocks to place entries and stops.', instructions: 'Inspect OrderBlock board (`/#orderblock`) and enable OB + BOS overlays on charts.', lookFor: 'Clean invalidation levels behind structure plus ATR buffer.', mistake: 'Entering directly into an opposing resistance zone.', route: '/#orderblock', routeLabel: 'Open OrderBlock Board' },
        { title: 'Evaluate risk/reward after costs', objective: 'Ensure fill slippage and fees do not consume the edge.', instructions: 'Inspect Est Cost_R and fill-adjusted R:R on every ticket and Forex calculator.', lookFor: 'cost_R <= 0.20 and fill R:R >= 1.50.', mistake: 'Ignoring round-trip fees on tight stops.', route: '/#forex', routeLabel: 'Open Forex Calculator' },
        { title: 'Improve position sizing', objective: 'Use INR-normalized risk across USD, FX, and NSE quotes.', instructions: 'Check Margin, Notional, Max Safe Leverage, and Fee/Margin % before submitting.', lookFor: 'Invariant INR risk as leverage changes from 1x to 10x.', mistake: 'Confusing higher leverage with permission to risk more capital.', route: '/crypto', routeLabel: 'Open Leverage Simulator' },
        { title: 'Compare signal quality and discipline', objective: 'Audit setup rules independently from P&L.', instructions: 'Open Scorecard (`/#scorecard`) and inspect pre-trade factors vs post-trade execution.', lookFor: 'Rule violations hidden inside winning trades.', mistake: 'Using unvalidated quality_score as a win-rate proxy.', route: '/#scorecard', routeLabel: 'Open Scorecard' },
        { title: 'Run Backtest Lab V2', objective: 'Test strategy variants against historical costs.', instructions: 'Run RAW_TL vs V2_FILTERED vs V3_DYNAMIC_SLTP on 1H or 4H bars in Backtest Lab.', lookFor: 'Out-of-sample expectancy, profit factor, and drawdown.', mistake: 'Optimizing SL/TP multipliers solely to boost historical win rate.', route: '/#backtest', routeLabel: 'Open Backtest Lab' },
        { title: 'Review statistical results', objective: 'Distinguish signal from random noise.', instructions: 'Read Monte Carlo p-value, Bootstrap 95% Sharpe CI, and Shadow Replay delta R.', lookFor: 'CI spanning zero or p-value > 0.05 means edge is not proven.', mistake: 'Assuming a positive backtest guarantees future returns.', route: '/#backtest', routeLabel: 'Open Validation' }
      ]
    },
    advanced: {
      title: 'Advanced journey',
      subtitle: 'Evaluate multi-market exposure, AI calibration, drift, and out-of-sample robustness.',
      steps: [
        { title: 'Study multiple markets', objective: 'Compare liquidity, volatility, and session windows across asset classes.', instructions: 'Inspect Crypto 24/7, Forex sessions (`/#forex`), Global Commodities (`/#commodity`), and NSE (`/#swing`).', lookFor: 'Which providers are live vs delayed proxies.', mistake: 'Mixing assumptions from Crypto 24/7 into gap-prone NSE equities.', route: '/#tradeflow', routeLabel: 'Open Session Radar' },
        { title: 'Analyze regime-specific performance', objective: 'See where strategies bleed R vs where they hold up.', instructions: 'Inspect 2D regime weight cells and closed-outcome breakdowns in AI Learning.', lookFor: 'Trending breakout expectancy vs choppy false-breakout drag.', mistake: 'Pooling trending and choppy regimes into one global average.', route: '/#learning', routeLabel: 'Open AI Learning' },
        { title: 'Evaluate AI Learning and calibration', objective: 'Audit whether ML bundles beat coin-flip baselines.', instructions: 'Review NSE and Crypto diagnostics (Brier, BSS, LogLoss, ECE, degeneracy flags).', lookFor: 'Brier < 0.24, LogLoss < 0.68, ECE < 0.06, BSS > 0.', mistake: 'Lowering promotion thresholds just to turn ML on.', route: '/#learning', routeLabel: 'Open ML Diagnostics' },
        { title: 'Compare strategy variants cleanly', objective: 'Test one rule change at a time with locked costs.', instructions: 'Use Backtest Lab Compare (`?a=...&b=...`) across identical symbols and date windows.', lookFor: 'Net R delta, trade count stability, and drawdown reduction.', mistake: 'Changing entry, SL, TP, and filters simultaneously.', route: '/#backtest', routeLabel: 'Compare Runs' },
        { title: 'Study MAE and MFE', objective: 'Separate bad entries from stops that are slightly too tight.', instructions: 'Review tagged failure modes (`SL_STOP_TOO_TIGHT` vs `INVALID_SETUP`) in Experience Store.', lookFor: 'Trades stopped out at -1R that later reached MFE > +1R vs instant adverse moves.', mistake: 'Widening stops blindly when entries themselves have negative expectancy.', route: '/#learning', routeLabel: 'Open Experience Store' },
        { title: 'Analyze drawdowns and correlation regimes', objective: 'Spot hidden risk concentration during market sell-offs.', instructions: 'Open Risk X-Ray inside Backtest Lab / Performance to review top 5 drawdown episodes and VaR/CVaR.', lookFor: 'Correlation regime switching from NORMAL to FUSED.', mistake: 'Treating 5 simultaneous Crypto longs as 5 independent bets.', route: '/#performance', routeLabel: 'Open Risk X-Ray' },
        { title: 'Evaluate out-of-sample walk-forward results', objective: 'Check whether edge survives untouched test windows.', instructions: 'Inspect the 10-year Forex WF table on Public Track Record and run chronological splits.', lookFor: 'Consistent expectancy across dev and test periods with N >= 100.', mistake: 'Re-running parameters repeatedly on the same test set until it looks green.', route: '/track-record', routeLabel: 'Open Track Record' },
        { title: 'Review portfolio-level exposure', objective: 'Enforce account-wide guardrails across simultaneous trades.', instructions: 'Verify open position count (max 5), consecutive-loss halt (3 losses/day), daily loss limit, and INR net ledger.', lookFor: 'Total portfolio heat and correlated currency/crypto exposure.', mistake: 'Checking single-trade risk while ignoring total open heat.', route: '/#portfolio', routeLabel: 'Open Portfolio' }
      ]
    }
  };

  /* 10 Practical Tutorials (3 interactive widgets + 7 guided walkthroughs) */
  var TUTORIALS = [
    { id: 'tut-signal', title: '1. How to read a trading signal', kind: 'interactive', widget: 'signal-decoder', summary: 'Switch between three Signal Ticket states to see what each field and block code means.' },
    { id: 'tut-risk', title: '2. How to calculate risk per trade', kind: 'interactive', widget: 'risk-calc', summary: 'Change stop-loss distance and watch position quantity adjust so INR risk stays constant.' },
    { id: 'tut-rr', title: '3. Understanding 1:2 risk/reward and cost_R', kind: 'interactive', widget: 'rr-sim', summary: 'Test whether a setup clears the minimum 1.50 R:R and maximum 0.20 cost_R gates.' },
    { id: 'tut-sltp', title: '4. How to use Dynamic SL/TP', kind: 'guide', steps: ['Find the nearest structural swing high/low.', 'Add an ATR volatility buffer (Crypto min 1.8x ATR, Forex 1.2x ATR) to reduce noise stop-outs.', 'Verify cost_R <= 0.20 so exchange fees do not erode 1R.', 'Place TP1 at least 1.5R away and move SL to fee-adjusted breakeven only after TP1 hits.'], example: 'Example: BTC Entry 50,000, structure low 49,300, ATR 350. Adding 0.35x ATR (122.5) puts hybrid SL at 49,177.5 (822.5 risk). TP1 at 1.5R = 51,233.75.' },
    { id: 'tut-regime', title: '5. How to read market regimes', kind: 'guide', steps: ['Check whether price makes higher highs/lows (Trending) or overlaps inside a box (Ranging/Choppy).', 'Compare 4H trend slope with 1H structure.', 'Avoid breakout chases in Ranging/Choppy regimes and check Event Risk flags before central bank or CPI releases.'], example: 'Example: If BTC trades sideways between 48,000 and 49,500 on 4H with flat EMA 50, expect breakout wicks to fail more often.' },
    { id: 'tut-backtest', title: '6. How to run a backtest', kind: 'guide', steps: ['Open Backtest Lab (`/#backtest`).', 'Pick one symbol (e.g., BTC/USDT or EUR/USD), timeframe (1H/4H/1D), and 1,000+ bars.', 'Run RAW_TL first as baseline, then V2_FILTERED or V3_DYNAMIC_SLTP with costs enabled.', 'Judge by out-of-sample Net R, Max Drawdown, DSR, and Monte Carlo p-value — not win rate alone.'], example: 'Example: A strategy with 60% win rate that averages +0.5R wins and -1.0R losses loses money: 0.60*0.5 - 0.40*1.0 = -0.10R per trade.' },
    { id: 'tut-drawdown', title: '7. How to interpret drawdown', kind: 'guide', steps: ['Measure peak-to-trough percentage decline, not just losing streak count.', 'Separate open (unrealized) drawdown from closed drawdown episodes.', 'Remember recovery asymmetry: a 50% drawdown requires a +100% gain just to break even.'], example: 'Example (illustrative): Dropping INR 1,00,000 -> INR 80,000 is a 20% drawdown; recovering INR 80,000 -> INR 1,00,000 requires +25%.' },
    { id: 'tut-ai-learn', title: '8. How AI Learning works', kind: 'guide', steps: ['Every closed paper trade logs its outcome, market bucket, regime, and MAE/MFE.', 'While trades < 30 per market, weights stay locked at 1.00x (COLD_START).', 'Once >= 30 trades close, hierarchical Bayesian shrinkage adjusts flat and 2D regime weights within bounded caps.', 'ML models remain separate and stay GATED until Brier < 0.24, LogLoss < 0.68, ECE < 0.06, and BSS > 0.'], example: 'Example: Even if Crypto updates weights after 30 trades, Forex and NSE stores remain untouched.' },
    { id: 'tut-perf', title: '9. How to read your Performance', kind: 'guide', steps: ['Start with sample size (N). Treat N < 30 as anecdotal.', 'Compare Gross R vs Net* (after-cost) R to see fee drag.', 'Check expectancy = (Win% * AvgWinR) - (Loss% * AvgLossR).', 'Verify Profit Factor only once N >= 30 and check whether one lucky trade dominates total P&L.'], example: 'Example: +2.98R gross across N=2 drops to +1.64R Net* after subtracting 1.34R estimated cost — showing why tight stops inflate perceived edge.' },
    { id: 'tut-journal', title: '10. How to review mistakes using Journal', kind: 'guide', steps: ['Log every closed trade, including skipped or broken-rule winners.', 'Assign one primary failure tag: invalid setup, tight stop, late entry, high cost_R, or event volatility.', 'Open Shadow Replay to compare your actual curve against trades that obeyed cost_R <= 0.20 and timeframe filters.'], example: 'Example: Tagging 10 consecutive 15m stop-outs reveals a rule-following leak that chart tweaks alone would never fix.' }
  ];

  /* 28 Searchable Glossary Terms */
  var GLOSSARY = [
    { term: 'ATR', def: 'Average True Range measures recent candle range volatility in price units.', use: 'Sets volatility buffers inside hybrid stops, minimum SL floors, and TP caps.', ex: 'If BTC 1H ATR is 350, a 1.8x ATR minimum stop floor equals 630.' },
    { term: 'RSI', def: 'Relative Strength Index (0-100) measures speed of recent gains vs losses.', use: 'Displayed as an optional chart sub-pane and confluence input; never traded blindly at 70/30.', ex: 'RSI > 70 in a strong uptrend can stay elevated while price climbs.' },
    { term: 'MACD', def: 'Moving Average Convergence Divergence compares fast and slow EMAs plus a signal line.', use: 'Available as an optional lower chart pane and hero-signal momentum factor.', ex: 'Histogram crossing above zero flags accelerating upward momentum.' },
    { term: 'EMA', def: 'Exponential Moving Average weights recent closes more heavily than older bars.', use: 'EMA 50 and EMA 200 define dynamic trend bias and slope pills on charts.', ex: 'Price below a falling EMA 200 signals counter-trend risk for longs.' },
    { term: 'VWAP', def: 'Volume-Weighted Average Price tracks the average price weighted by volume over a session.', use: 'Optional chart overlay and intraday fair-value reference.', ex: 'Pullbacks holding near VWAP with volume show responsive buying.' },
    { term: 'OHLCV', def: 'Open, High, Low, Close, and Volume data for one completed or live candle.', use: 'Core input format across all charts, scanners, lifecycle checks, and backtests.', ex: '220 x 1H bars give 220 hourly OHLCV records.' },
    { term: 'Order Block', def: 'Last opposing candle before a strong impulsive displacement that broke structure.', use: 'Mapped automatically on the OrderBlock board and as green/red shaded chart zones.', ex: 'A Bull OB marks a demand zone where buyers previously launched a rally.' },
    { term: 'Market Structure', def: 'Sequence of swing highs and lows showing trend continuation (BOS) or reversal (CHoCH).', use: 'Anchors structure-based stop losses and opposing obstacle warnings.', ex: 'Higher highs + higher lows indicate bullish structure.' },
    { term: 'Liquidity', def: 'Available resting orders and depth around price levels that allow fills without big slippage.', use: 'Referenced in scanner filters and stop-run/equal-highs context.', ex: 'Thin altcoin books slip far more than BTC/USDT spot.' },
    { term: 'Funding Rate', def: 'Periodic payment between perpetual futures longs and shorts to anchor perp price to spot.', use: 'Shown in Crypto derivatives context when live Binance perp data resolves.', ex: 'Extreme positive funding signals crowded longs.' },
    { term: 'Open Interest', def: 'Total number of open futures or options contracts not yet settled.', use: 'Shown where live feeds exist (Crypto perps). Live NSE OI requires a static-IP broker feed.', ex: 'Rising price + rising OI suggests new long buildup.' },
    { term: 'MAE', def: 'Maximum Adverse Excursion is the worst unrealized move against a trade before it closes.', use: 'Tracked in R-units inside signal_lifecycle.py to separate tight stops from invalid entries.', ex: 'A stopped-out trade reaching -1.0R MAE with +1.2R MFE flags a possible tight stop.' },
    { term: 'MFE', def: 'Maximum Favorable Excursion is the best unrealized move in favor of a trade before exit.', use: 'Pairs with MAE to diagnose TP placement and late exits.', ex: 'Trade reached +1.8R MFE before reversing to breakeven.' },
    { term: 'Sharpe Ratio', def: 'Excess return per unit of total return volatility.', use: 'Reported inside Backtest Lab V2 and Bootstrap 95% Sharpe confidence intervals.', ex: 'A Sharpe whose 95% CI spans [-1.2, +0.8] is indistinguishable from zero.' },
    { term: 'Sortino Ratio', def: 'Return per unit of downside volatility only (ignoring upside swings).', use: 'Complementary risk-adjusted metric in backtest and portfolio analytics.', ex: 'Higher Sortino than Sharpe means volatility skewed upward.' },
    { term: 'Profit Factor', def: 'Gross winning R (or INR) divided by gross losing R (or INR).', use: 'Masked when N < 30 closed trades to prevent misleading small-sample spikes.', ex: 'PF = 1.40 means INR 1.40 won per INR 1.00 lost.' },
    { term: 'Expectancy', def: 'Average R (or INR) expected per trade across a large sample.', use: 'Primary comparison metric in TradeAI PRO over win rate alone.', ex: '40% WR * (+2R) - 60% * (-1R) = +0.20R expectancy before costs.' },
    { term: 'Maximum Drawdown', def: 'Largest peak-to-trough drop in equity or cumulative R.', use: 'Calculated separately for closed and open episodes in Risk X-Ray and Performance.', ex: 'Dropping from +10R peak to -5R trough equals a 15R drawdown.' },
    { term: 'Brier Score', def: 'Mean squared error of probability predictions (0 = perfect, 0.25 = coin flip on balanced 50/50).', use: 'Hard ML promotion gate: models must achieve OOS Brier < 0.24.', ex: 'Crypto model Brier 0.250 fails the gate and stays GATED.' },
    { term: 'Log Loss', def: 'Cross-entropy penalty that heavily punishes confident wrong predictions (0.6931 = random 50/50).', use: 'Hard ML promotion gate: models must achieve OOS LogLoss < 0.68.', ex: 'NSE model LogLoss 0.7014 fails the gate.' },
    { term: 'Calibration', def: 'Alignment between predicted probability and observed frequency (70% calls win ~70% of the time).', use: 'Measured by ECE (< 0.06 gate) and reliability diagrams in AI Learning.', ex: 'If 80%-confidence calls only win 45%, the model is miscalibrated.' },
    { term: 'Walk-forward Testing', def: 'Evaluating parameters on rolling future windows unseen during training or tuning.', use: 'Prevents lookahead bias in Backtest Lab and the 10-year Forex WF audit.', ex: 'Train on 2021-2023, evaluate once on untouched 2024.' },
    { term: 'Out-of-sample Testing', def: 'Testing a frozen strategy or model strictly on newer data held out from development.', use: 'Enforces chronological 70/30 splits with purging/embargo where horizons overlap.', ex: 'Backtest metrics labeled OOS reflect unseen test bars.' },
    { term: 'Monte Carlo', def: 'Randomly reshuffling trade order or direction many times to measure luck vs skill.', use: 'Runs deterministic 1,000-trial permutation tests (seed=42) in Backtest Lab.', ex: 'A p-value of 0.96 means random runs matched or beat the strategy 96% of the time.' },
    { term: 'Paper Trading', def: 'Simulated trading using live or delayed market prices with zero real money.', use: 'The ONLY execution mode supported across TradeAI PRO.', ex: 'Paper Desk tracks virtual INR capital and simulated fills.' },
    { term: 'Slippage', def: 'Difference between intended order price and actual fill price.', use: 'Applied in `contract_specs.py` realistic fill checks and round-trip cost_R filters.', ex: 'Slippage turns a nominal 1.50 R:R setup into 1.42 R:R and blocks entry.' },
    { term: 'Leverage', def: 'Using borrowed margin to control a larger notional position than cash posted.', use: 'Read-only FX margin preview and Crypto 1x-20x isolated paper simulator (INR risk stays invariant).', ex: '10x leverage cuts required margin 10x, not stop-loss safety.' },
    { term: 'Liquidation', def: 'Forced closure of a leveraged position when losses erode isolated margin below maintenance margin.', use: 'Approximated in `signal_lifecycle.py` (0.5% MMR). LIQ_BEFORE_SL blocks tracking.', ex: 'Long 50,000 at 20x ISO liquidates near 47,750 — before a 46,000 SL.' }
  ];

  /* 12 FAQ & Troubleshooting Items */
  var FAQS = [
    { cat: 'Signals', q: 'Why am I receiving NO_TRADE?', a: 'TradeAI PRO returns NO_TRADE when a safety or edge gate fails: 15m timeframe disabled (`disable_15m_signals`), opposing S/R too close (`R:R < 1.50`), round-trip cost > 0.20R (`COST_R_EXCEEDS_MAX`), higher-timeframe conflict, or NSE cash overnight short (`futures only`). Skipping bad setups is intended behavior.', link: '/crypto', linkLabel: 'Inspect Signal Ticket' },
    { cat: 'Signals', q: 'Why did Stop Loss hit?', a: 'Stops hit for one of three reasons: the directional thesis was invalid, volatility spiked inside a too-tight stop (check MAE/MFE), or a wick touched the stop before moving back. Crypto wicks and news candles trigger conservative SL-first resolution.', link: '/#learning', linkLabel: 'Check Failure Taxonomy' },
    { cat: 'Signals', q: 'Why is a signal showing a different timeframe?', a: 'Multi-timeframe gates inspect higher timeframes (4H/1D bias) alongside the chart timeframe (1H setup). A 1H chart can display HTF 4H: SIDEWAYS NO_TRADE or clean 4H preset levels when lower-timeframe noise conflicts with macro structure.', link: '/crypto', linkLabel: 'Open Crypto Chart' },
    { cat: 'AI & ML', q: 'What does signal confidence mean?', a: 'Confidence scores on heuristic signals reflect weighted indicator confluence, NOT calibrated win probability. A 75% technical score does not mean 75% of similar trades win. True probabilities are shown only if an ML model passes calibration gates.', link: '/#scorecard', linkLabel: 'Open Scorecard' },
    { cat: 'AI & ML', q: 'Why is AI marked GATED?', a: 'Both NSE (`Brier 0.254, LogLoss 0.7014, meta degenerate`) and Crypto (`Brier 0.250, BSS -0.0487, LogLoss 0.6931, calibrator degenerate`) models failed hard promotion gates (`n>=200`, `Brier<0.24`, `LogLoss<0.68`, `ECE<0.06`, `BSS>0`). The gate fails closed (`ml_weight = 0.0`) so weak ML never degrades rule-based analysis.', link: '/#learning', linkLabel: 'Open AI Learning' },
    { cat: 'Backtesting', q: 'Why is backtest data unavailable?', a: 'Public upstream feeds (Yahoo Finance / Binance mirrors) can rate-limit, geo-block, or timeout. Render Free also caps concurrent backtests (`Semaphore(2)`) and bar count (`<=2000` public) to protect 512MB RAM. Retry with fewer bars or a 1D/4H timeframe.', link: '/#backtest', linkLabel: 'Open Backtest Lab' },
    { cat: 'Backtesting', q: 'Why is historical performance insufficient?', a: 'Fewer than 30 closed paper trades (or <100 out-of-sample backtest trades) cannot separate skill from luck. TradeAI PRO masks Profit Factor below N=30 and marks small samples explicitly.', link: '/track-record', linkLabel: 'Open Track Record' },
    { cat: 'Paper Trading', q: 'Why does the paper trade differ from chart price?', a: 'Realistic fill simulation (`contract_specs.py`) applies reference spread and slippage bps at entry. In addition, chart ticks may display Binance Spot while perpetual/futures wicks, delays, or FX quotes differ across venues.', link: '/#portfolio', linkLabel: 'Open Paper Desk' },
    { cat: 'Data & UI', q: 'Why are some indicators or live panels unavailable?', a: 'Order-flow, OI, or reliability charts require active upstream feeds or updated retrain metadata. For example, live NSE OI requires a static-IP broker feed, and AI Learning reliability SVGs stay blank until the next retrain writes `reliability_bins`.', link: '/#learning', linkLabel: 'Inspect AI Learning' },
    { cat: 'Backtesting', q: 'How do I read Profit Factor?', a: 'Profit Factor = Gross Wins / Gross Losses. Below 1.0 loses money; 1.0 breaks even; above 1.3 across >= 30 net-after-cost trades is meaningful. Always compare Gross PF vs Net PF* after fees.', link: '/#performance', linkLabel: 'Open Performance' },
    { cat: 'Paper Trading', q: 'Does paper trading represent actual fills?', a: 'No. Paper trading is simulation only with zero live broker orders. It approximates spread/slippage and fees, and ignores queue priority, partial fills, liquidity gaps, and real execution psychology.', link: '/legal#disclaimer', linkLabel: 'Read Risk Disclaimer' },
    { cat: 'AI & ML', q: 'Does TradeAI PRO guarantee accurate predictions?', a: 'No. TradeAI PRO is a research and paper-trading workbench, not a SEBI-registered adviser. No model, indicator, or backtest guarantees profits or future accuracy.', link: '/legal', linkLabel: 'Read Legal Terms' }
  ];

  /* Real Verified Product Screenshots (copied from host-verified captures) */
  var SCREENSHOTS = [
    {
      id: 'shot-crypto',
      src: '/static/assets/kc/crypto-terminal.png',
      title: 'Crypto Live Terminal, Signal Ticket & Paper Lifecycle Dock',
      caption: 'Actual local capture of /crypto in dark mode (paper mode, live Binance Spot WS).',
      route: '/crypto',
      annotations: [
        { num: 1, title: 'Top bar & telemetry strip', text: 'Market switcher, BTC dominance, Fear & Greed, mood pill, sync age, and WS live feed status.' },
        { num: 2, title: 'Candlestick canvas & overlays', text: 'EMA 50/200, S/R levels, Order Blocks, trendline break, and REF levels (zoom reset stays available on the status bar).' },
        { num: 3, title: 'Right-rail Signal Ticket', text: 'Shows HTF 4H conflict, OPPOSING_LEVEL_TOO_CLOSE block, unvalidated quality warning, and ML GATED badge.' },
        { num: 4, title: 'Paper lifecycle dock', text: 'Tracks PENDING, SL_HIT, TP2_HIT, Rem % (0% for closed trades), and Gross R (server restart adds Net R* after fees).' }
      ]
    },
    {
      id: 'shot-fs',
      src: '/static/assets/kc/crypto-fullscreen.png',
      title: 'True Workspace Fullscreen Mode',
      caption: 'Actual /crypto fullscreen view keeping left tool rail and 34px bottom dock strip.',
      route: '/crypto',
      annotations: [
        { num: 1, title: 'Left drawing & overlay rail', text: 'Remains visible and scrollable even when bottom dock panels open.' },
        { num: 2, title: 'Edge-to-edge chart canvas', text: 'Fills 100vw x 100dvh via native requestFullscreen() with CSS fixed fallback if blocked.' },
        { num: 3, title: 'Collapsed bottom dock strip', text: 'All 7 workspace tabs stay one click away while maximizing chart height.' }
      ]
    },
    {
      id: 'shot-fx-calc',
      src: '/static/assets/kc/forex-calc.png',
      title: 'Forex Pip / Lot / INR-Risk Calculator & Honesty Banner',
      caption: 'Actual /#forex terminal capture showing delayed Yahoo backup quotes and read-only sizing.',
      route: '/#forex',
      annotations: [
        { num: 1, title: '10y Walk-Forward honesty banner', text: 'Displays FOREX 1D WF: DSR 0.00 directly on screen — no live broker integration ever.' },
        { num: 2, title: 'Risk-invariant sizing', text: 'Units (1,823) and Risk INR (500) stay fixed as read-only leverage changes.' },
        { num: 3, title: 'Delayed quote disclosure', text: 'Each FX/metal tile labels source status and cache TTL honestly.' }
      ]
    },
    {
      id: 'shot-fx-chart',
      src: '/static/assets/kc/forex-chart.png',
      title: 'Forex EUR/USD 4H Chart with Context Strip',
      caption: 'Actual /#forex 4H candlestick capture with TA/HTF, News RSS, and public calendar tags.',
      route: '/#forex',
      annotations: [
        { num: 1, title: 'Completed-bar resampling', text: 'Incomplete 4H bars are dropped to prevent mid-candle repainting.' },
        { num: 2, title: 'TA / HTF / News / Calendar strip', text: 'Shows technical bias, Google News RSS headlines, and public economic calendar risk together.' }
      ]
    },
    {
      id: 'shot-learning',
      src: '/static/assets/kc/ai-learning.png',
      title: 'AI Learning Intelligence & Governance Panel',
      caption: 'Actual /#learning capture showing isolated stores and honest ML diagnostics.',
      route: '/#learning',
      annotations: [
        { num: 1, title: '6 isolated market stores', text: 'Each market tracks trades independently toward its 30-trade COLD_START unlock threshold.' },
        { num: 2, title: 'ML diagnostics (DEGENERATE)', text: 'NSE (Brier 0.254) and Crypto (Brier 0.25, BSS -0.0487) fail closed instead of hiding poor calibration.' },
        { num: 3, title: 'Champion-Challenger & Experience Store', text: 'Tracks kronos, nse_ml, crypto_ml, barrier_outcome and separates ACTUAL vs SHADOW rows.' }
      ]
    },
    {
      id: 'shot-track',
      src: '/static/assets/kc/track-record.png',
      title: 'Public Track Record & 10-Year Forex Walk-Forward Audit',
      caption: 'Actual /track-record capture showing honest offline-DB state plus real 10y WF results.',
      route: '/track-record',
      annotations: [
        { num: 1, title: 'Explicit unavailable banner', text: 'When the paper-trading DB is unreachable, KPIs stay blank instead of showing placeholders.' },
        { num: 2, title: 'Validation honesty box', text: 'Displays Monte Carlo sample requirement, Bootstrap CI, and Shadow Delta R.' },
        { num: 3, title: '10y Forex WF table', text: 'Shows negative Avg R and low DSR across all 4 tested variants without hiding losses.' }
      ]
    }
  ];

  /* 11 Candlestick / Bar Patterns verified in agents/market_intelligence/chart_patterns.py */
  var BAR_PATTERNS = [
    {
      id: 'HAMMER_BULL_REJECTION',
      name: 'Hammer (bull rejection)',
      bars: 1,
      bias: 'BULLISH',
      kind: 'candle',
      svg: 'hammer',
      rule: 'Lower wick >= max(2x body, 55% of range) and close in top 40% of candle, outside an active uptrend.',
      meaning: 'Sellers pushed price lower intrabar, then buyers reclaimed the close near the high.',
      confirm: 'Wait for follow-through close above the hammer high, ideally near support or lower-wick defenses.',
      trap: 'Alone inside a falling knife or below falling EMA200, a single hammer often becomes a brief bounce.'
    },
    {
      id: 'HANGING_MAN',
      name: 'Hanging Man',
      bars: 1,
      bias: 'BEARISH',
      kind: 'candle',
      svg: 'hanging-man',
      rule: 'Same long lower-wick geometry as a hammer, but detected after an uptrend (close[-2] > close[-7] and above EMA20).',
      meaning: 'Early sign that buyers are starting to lose control after an extended climb.',
      confirm: 'Needs a bearish close below the hanging man body/low on the next bar.',
      trap: 'Shorting immediately before confirmation fights an active uptrend.'
    },
    {
      id: 'SHOOTING_STAR_BEAR_REJECTION',
      name: 'Shooting Star (bear rejection)',
      bars: 1,
      bias: 'BEARISH',
      kind: 'candle',
      svg: 'shooting-star',
      rule: 'Upper wick >= max(2x body, 55% of range) and close in bottom 40% of candle.',
      meaning: 'Breakout attempt failed intrabar as sellers rejected higher prices.',
      confirm: 'Strongest at resistance, upper Bollinger band, or after >= 3 prior upper-wick rejections.',
      trap: 'In low-volume range chop, upper wicks sweep stops and reverse sideways.'
    },
    {
      id: 'DOJI_INDECISION',
      name: 'Doji',
      bars: 1,
      bias: 'NEUTRAL',
      kind: 'candle',
      svg: 'doji',
      rule: 'Body <= 12% of the total high-to-low candle range.',
      meaning: 'Open and close finished nearly equal — buyers and sellers reached a standoff.',
      confirm: 'Wait for a directional close above the doji high or below its low.',
      trap: 'Treating every doji as a reversal; inside tight ranges most dojis just signal hesitation.'
    },
    {
      id: 'SPINNING_TOP',
      name: 'Spinning Top',
      bars: 1,
      bias: 'NEUTRAL',
      kind: 'candle',
      svg: 'spinning-top',
      rule: 'Body <= 32% of range with both upper and lower wicks >= 25% of range.',
      meaning: 'Two-sided volatility with no decisive winner at the bar close.',
      confirm: 'Use higher-timeframe trend and the next breakout close to pick bias.',
      trap: 'Entering mid-range after a spinning top increases stop-outs from routine noise.'
    },
    {
      id: 'BULLISH_ENGULFING',
      name: 'Bullish Engulfing',
      bars: 2,
      bias: 'BULLISH',
      kind: 'candle',
      svg: 'bull-engulf',
      rule: 'Prior bar red, current bar green, close >= prior open, open <= prior close, and body >= prior body.',
      meaning: 'Buyers completely reversed the previous bar selling range.',
      confirm: 'Check volume expansion (>= 1.25x median) and clearance to nearest overhead resistance.',
      trap: 'Bullish engulfing straight into major resistance or falling EMA50/200 frequently stalls.'
    },
    {
      id: 'BEARISH_ENGULFING',
      name: 'Bearish Engulfing',
      bars: 2,
      bias: 'BEARISH',
      kind: 'candle',
      svg: 'bear-engulf',
      rule: 'Prior bar green, current bar red, close <= prior open, open >= prior close, and body >= prior body.',
      meaning: 'Sellers erased the entire prior bullish candle body.',
      confirm: 'Confirm space below to nearest support (TP1 R:R >= 1.50).',
      trap: 'Shorting an engulfing bar that closes right on repeated lower-wick support defenses.'
    },
    {
      id: 'MORNING_STAR',
      name: 'Morning Star',
      bars: 3,
      bias: 'BULLISH',
      kind: 'candle',
      svg: 'morning-star',
      rule: 'Large bearish bar (body >= 50% range), small middle bar (<= 35% range), then bullish bar closing >= midpoint of bar 1.',
      meaning: 'Selling pressure faded into indecision, then buyers reclaimed control.',
      confirm: 'Higher conviction near swing lows, bull order blocks, or bullish RSI divergence.',
      trap: 'Weak middle-bar volume or low bar-3 close fails to clear overhead supply.'
    },
    {
      id: 'EVENING_STAR',
      name: 'Evening Star',
      bars: 3,
      bias: 'BEARISH',
      kind: 'candle',
      svg: 'evening-star',
      rule: 'Large bullish bar (body >= 50% range), small middle bar (<= 35% range), then bearish bar closing <= midpoint of bar 1.',
      meaning: 'Buying momentum stalled before sellers broke back into the rally body.',
      confirm: 'Pairs well with resistance rejection or bearish RSI divergence.',
      trap: 'In strong parabolic trends, shallow evening stars often pause briefly and resume up.'
    },
    {
      id: 'THREE_WHITE_SOLDIERS',
      name: 'Three White Soldiers',
      bars: 3,
      bias: 'BULLISH',
      kind: 'candle',
      svg: 'three-soldiers',
      rule: '3 consecutive green bars (body >= 50% range, upper wicks <= 30%), rising closes, each opening within prior body.',
      meaning: 'Sustained buyer pressure across three straight completed bars.',
      confirm: 'Watch EMA50 extension (avoid chasing if > +2.5 ATR extended — FOMO_EXTENDED_ENTRY).',
      trap: 'Buying blindly after the 3rd huge bar enters late with a wide stop distance.'
    },
    {
      id: 'THREE_BLACK_CROWS',
      name: 'Three Black Crows',
      bars: 3,
      bias: 'BEARISH',
      kind: 'candle',
      svg: 'three-crows',
      rule: '3 consecutive red bars (body >= 50% range, lower wicks <= 30%), falling closes, each opening within prior body.',
      meaning: 'Sustained selling pressure with minimal intrabar dip buying.',
      confirm: 'Wait for a controlled pullback or retest if price sits > 2.5 ATR below EMA50.',
      trap: 'Chasing short entries right into multi-touch support after three extended red bars.'
    }
  ];

  /* 18 Structural Chart Patterns verified in agents/market_intelligence/chart_patterns.py */
  var CHART_PATTERNS = [
    { id: 'DOUBLE_BOTTOM', name: 'Double Bottom', group: 'reversal', bias: 'BULLISH', svg: 'double-bottom', confirm: 'Close > neckline + 0.15x ATR (twin lows >= 5 bars apart).', invalidation: 'Below lower twin low - 0.35x ATR.', note: 'Neckline throwbacks occur often; volume >= 1.25x strengthens breakout.' },
    { id: 'DOUBLE_TOP', name: 'Double Top', group: 'reversal', bias: 'BEARISH', svg: 'double-top', confirm: 'Close < neckline - 0.15x ATR (twin highs >= 5 bars apart).', invalidation: 'Above higher twin high + 0.35x ATR.', note: 'Confirm close below neckline with >= 1.25x volume to cut fakeouts.' },
    { id: 'HEAD_AND_SHOULDERS', name: 'Head & Shoulders', group: 'reversal', bias: 'BEARISH', svg: 'hs', confirm: '3 confirmed swing highs with middle head highest; break below neckline.', invalidation: 'Above head/right shoulder + ATR buffer.', note: 'Prioritized at weight 6 inside rank_and_cap_patterns().' },
    { id: 'INVERSE_HEAD_AND_SHOULDERS', name: 'Inverse Head & Shoulders', group: 'reversal', bias: 'BULLISH', svg: 'inv-hs', confirm: '3 confirmed swing lows with middle head lowest; break above neckline.', invalidation: 'Below head/right shoulder - ATR buffer.', note: 'Deduplicated against Double/Triple Bottom so one reversal bias counts once.' },
    { id: 'TRIPLE_TOP', name: 'Triple Top', group: 'reversal', bias: 'BEARISH', svg: 'triple-top', confirm: '3 matched swing highs rejecting the same ceiling; break below trough.', invalidation: 'Above ceiling + ATR buffer.', note: 'Deduplicated with Double Top and H&S.' },
    { id: 'TRIPLE_BOTTOM', name: 'Triple Bottom', group: 'reversal', bias: 'BULLISH', svg: 'triple-bottom', confirm: '3 matched swing lows defending the same floor; break above peak.', invalidation: 'Below floor - ATR buffer.', note: 'Deduplicated with Double Bottom and Inv H&S.' },
    { id: 'RISING_WEDGE', name: 'Rising Wedge', group: 'reversal', bias: 'BEARISH', svg: 'rising-wedge', confirm: 'Higher highs and higher lows converging upward; downside close.', invalidation: 'Above wedge upper trendline + ATR buffer.', note: 'Exhaustion warning when buying thrust narrows.' },
    { id: 'FALLING_WEDGE', name: 'Falling Wedge', group: 'reversal', bias: 'BULLISH', svg: 'falling-wedge', confirm: 'Lower highs and lower lows converging downward; upside close.', invalidation: 'Below wedge lower trendline - ATR buffer.', note: 'Signals fading selling pressure before potential turn.' },
    { id: 'ASCENDING_TRIANGLE', name: 'Ascending Triangle', group: 'continuation', bias: 'BULLISH', svg: 'asc-tri', confirm: 'Flat resistance with higher swing lows; close above flat top.', invalidation: 'Below last higher low - ATR buffer.', note: 'Buyers progressively absorb supply at the ceiling.' },
    { id: 'DESCENDING_TRIANGLE', name: 'Descending Triangle', group: 'continuation', bias: 'BEARISH', svg: 'desc-tri', confirm: 'Flat support with lower swing highs; close below flat floor.', invalidation: 'Above last lower high + ATR buffer.', note: 'Sellers press the same support floor repeatedly.' },
    { id: 'SYMMETRICAL_TRIANGLE', name: 'Symmetrical Triangle', group: 'continuation', bias: 'NEUTRAL', svg: 'sym-tri', confirm: 'Lower highs + higher lows converging; direction decided by breakout close.', invalidation: 'Opposite boundary of the triangle.', note: 'Bias flips BULLISH/BEARISH only after confirmed boundary close.' },
    { id: 'BULL_FLAG', name: 'Bull Flag', group: 'continuation', bias: 'BULLISH', svg: 'bull-flag', confirm: 'Pole move >= +2.8x ATR followed by tight <= 45% pause; close > flag high.', invalidation: 'Below flag low - ATR buffer.', note: 'Trend continuation pattern; fails if pause drags too deep.' },
    { id: 'BEAR_FLAG', name: 'Bear Flag', group: 'continuation', bias: 'BEARISH', svg: 'bear-flag', confirm: 'Pole move <= -2.8x ATR followed by tight <= 45% pause; close < flag low - 0.15x ATR.', invalidation: 'Above flag high + 0.35x ATR.', note: 'Measured target projects full pole length below flag low.' },
    { id: 'BULL_PENNANT', name: 'Bull Pennant', group: 'continuation', bias: 'BULLISH', svg: 'bull-pennant', confirm: 'Pole >= +2.8x ATR into converging mini-triangle; close > pennant high + 0.10x ATR.', invalidation: 'Below pennant low - 0.25x ATR.', note: 'Tighter converging cousin of the Bull Flag.' },
    { id: 'BEAR_PENNANT', name: 'Bear Pennant', group: 'continuation', bias: 'BEARISH', svg: 'bear-pennant', confirm: 'Pole <= -2.8x ATR into converging mini-triangle; close < pennant low - 0.10x ATR.', invalidation: 'Above pennant high + 0.25x ATR.', note: 'Tighter converging cousin of the Bear Flag.' },
    { id: 'BULLISH_RECTANGLE', name: 'Bullish Rectangle', group: 'continuation', bias: 'BULLISH', svg: 'bull-rect', confirm: 'Sideways box (>= 2 touches each side) after uptrend; close above box high.', invalidation: 'Back inside box / below box floor.', note: 'Requires clean close outside resistance, not an intrabar wick.' },
    { id: 'BEARISH_RECTANGLE', name: 'Bearish Rectangle', group: 'continuation', bias: 'BEARISH', svg: 'bear-rect', confirm: 'Sideways box (>= 2 touches each side) after downtrend; close below box low.', invalidation: 'Back inside box / above box ceiling.', note: 'Wait for volume expansion to reduce fakeout risk.' },
    { id: 'CONSOLIDATION_RANGE', name: 'Consolidation Range', group: 'continuation', bias: 'NEUTRAL', svg: 'range-box', confirm: 'Tight multi-bar compression box with no confirmed break yet.', invalidation: 'Range expansion close either side.', note: 'Triggers fakeout warning against directional entries inside the box.' }
  ];

  root.TRADEAI_KC_DATA = {
    meta: META,
    workflowStages: WORKFLOW_STAGES,
    featureInventory: FEATURE_INVENTORY,
    featureGuides: FEATURE_GUIDES,
    journeys: JOURNEYS,
    tutorials: TUTORIALS,
    glossary: GLOSSARY,
    faqs: FAQS,
    screenshots: SCREENSHOTS,
    barPatterns: BAR_PATTERNS,
    chartPatterns: CHART_PATTERNS
  };
})(window);
