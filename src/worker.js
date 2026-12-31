/**
 * TradeAI PRO — Cloudflare Edge Worker with Reverse Proxy, Explicit SWR Caching & Secure Routing.
 * 
 * Architecture:
 * - Public GET Endpoints: Allowed shared edge caching with explicit RFC 5861 Stale-While-Revalidate (SWR).
 * - Private / User State Endpoints: Strict cache BYPASS, Cache-Control: private, no-store, preserve all headers.
 * - WebSockets (/ws/*): Upgraded and proxied to Render origin backend.
 * - Static Assets: Served directly via Cloudflare ASSETS binding.
 */

const BACKEND_HOST = "trading-api-n1wt.onrender.com";
const BACKEND_ORIGIN = `https://${BACKEND_HOST}`;

// Unified Default Cache Policy (Seconds)
const BROWSER_TTL_SEC = 5;
const EDGE_FRESH_TTL_SEC = 15;
const EDGE_SWR_WINDOW_SEC = 30;
const PHYSICAL_EDGE_TTL_SEC = 600; // 600 seconds (10 minutes) total edge retention

const UNIFIED_CACHE_CONTROL = `public, max-age=${BROWSER_TTL_SEC}, s-maxage=${EDGE_FRESH_TTL_SEC}, stale-while-revalidate=${EDGE_SWR_WINDOW_SEC}`;

const DEFAULT_CACHE_POLICY = {
  tier: "fast",
  browserTtlSec: BROWSER_TTL_SEC,
  freshTtlSec: EDGE_FRESH_TTL_SEC,
  swrWindowSec: EDGE_SWR_WINDOW_SEC,
  physicalTtlSec: PHYSICAL_EDGE_TTL_SEC,
  cacheControl: UNIFIED_CACHE_CONTROL,
};

const INDEX_MOVER_CACHE_POLICY = {
  tier: "index-mover",
  browserTtlSec: 5,
  freshTtlSec: 15,
  swrWindowSec: 15,
  physicalTtlSec: 30,
  cacheControl: "public, max-age=5, s-maxage=15, stale-while-revalidate=15",
};

// Heavy public analytics, intelligence, macro & prediction endpoints (5-23s origin compute).
// 60s fresh edge TTL + 180s SWR + 900s retention shields Box A's 512MB container from multi-tab bursts.
const HEAVY_ANALYTICS_CACHE_POLICY = {
  tier: "heavy-analytics",
  browserTtlSec: 15,
  freshTtlSec: 60,
  swrWindowSec: 180,
  physicalTtlSec: 900,
  cacheControl: "public, max-age=15, s-maxage=60, stale-while-revalidate=180",
};

// Slow-moving news feeds, EOD research, swing scans & reference endpoints.
const NEWS_AND_EOD_CACHE_POLICY = {
  tier: "news-eod",
  browserTtlSec: 30,
  freshTtlSec: 120,
  swrWindowSec: 300,
  physicalTtlSec: 1800,
  cacheControl: "public, max-age=30, s-maxage=120, stale-while-revalidate=300",
};

const MAX_COALESCE_MAP_SIZE = 256;
const REVAL_ERROR_BACKOFF_MS = 15000;
const REVAL_MAX_BACKOFF_MS = 60000;

// Per-isolate burst protection state:
// - inFlightOriginFetches coalesces concurrent cold/expired public GETs for the same key.
// - revalInFlight ensures at most one background SWR revalidation per key at any time.
// - originBackoffUntil pauses background SWR revalidations briefly after origin 429/5xx.
const inFlightOriginFetches = new Map();
const revalInFlight = new Map();
const originBackoffUntil = new Map();

// Security headers applied to every static asset response.
// NOTE: the dashboard ships inline <script> blocks and inline event handlers, so
// 'unsafe-inline' is required until those are extracted. Chart.js is self-hosted
// from /static/vendor to avoid a third-party script origin.
const CONTENT_SECURITY_POLICY = [
  "default-src 'self'",
  "script-src 'self' 'unsafe-inline'",
  "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
  "font-src 'self' https://fonts.gstatic.com data:",
  "img-src 'self' data: blob: https://api.qrserver.com https://*.githubusercontent.com",
  "connect-src 'self' wss://tradeai-pro.tradingpro.workers.dev https://tradeai-pro.tradingpro.workers.dev https://trading-api-n1wt.onrender.com wss://trading-api-n1wt.onrender.com https://api.binance.com https://fapi.binance.com wss://fstream.binance.com https://data-api.binance.vision wss://data-stream.binance.vision https://api.coingecko.com https://api.alternative.me",
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
  "frame-ancestors 'none'",
].join("; ");

const SECURITY_HEADERS = {
  "Content-Security-Policy": CONTENT_SECURITY_POLICY,
  "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
  "Referrer-Policy": "strict-origin-when-cross-origin",
  "Permissions-Policy": "geolocation=(), microphone=(), camera=(), payment=()",
  "Cross-Origin-Opener-Policy": "same-origin",
};

function harden(response) {
  const headers = new Headers(response.headers);
  for (const [key, value] of Object.entries(SECURITY_HEADERS)) {
    headers.set(key, value);
  }
  if (response.status === 204 || response.status === 304) {
    return new Response(null, {
      status: response.status,
      statusText: response.statusText,
      headers,
    });
  }
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

// Strict Allowlist of Public Market-Data Endpoints eligible for shared edge caching.
// /api/health/live is deliberately absent: caching a liveness probe lets a stale
// "alive" answer mask a dead origin for up to the full SWR window.
const PUBLIC_CACHEABLE_PATHS = new Set([
  "/api/overview/intelligence",
  "/api/dashboard/overview",
  "/api/nse/dashboard",
  "/api/crypto/intelligence",
  "/api/crypto/news",
  "/api/crypto/meme",
  "/api/crypto/prediction",
  "/api/crypto/proxy/binance/24hr",
  "/api/crypto/proxy/binance/klines",
  "/api/morning-scan",
  "/api/market-control/status",
  "/api/signals/all",
  "/api/signals/winrate",
  "/api/signals/leaderboard",
  "/api/market/mood",
  "/api/context/market-mood",
  "/api/context/events",
  "/api/screener/gainers",
  "/api/screener/losers",
  "/api/screener/opportunities",
  "/api/breakouts",
  "/api/swing/shortlist",
  "/api/swing/stats",
  "/api/swing/history",
  "/api/forex/signals",
  "/api/forex/rates",
  "/api/forex/intelligence",
  "/api/forex/sessions",
  "/api/commodity/overview",
  "/api/macro/intelligence",
  "/api/macro/sector-impact",
  "/api/edge/top-setups",
  "/api/edge/macro-heatmap",
  "/api/edge/risk-gauge",
  "/api/fno/overview",
  "/api/regime/all",
  "/api/research/next-day-picks",
  "/api/research/next-day-picks/history",
  "/api/nse/prediction",
  "/api/nse/news",
  "/api/intelligence/news",
  "/api/context/v3",
  "/api/intraday/latest",
  "/api/intraday/stats",
  "/api/analytics/scorecard",
  "/api/analytics/signals",
  "/api/ai/ensemble/status",
  "/api/ensemble/status",
  "/api/models/status",
  "/api/symbols",
  "/api/nlp/summary",
  "/api/sectors",
  "/api/swing-scanner",
  "/api/section-6b/picks",
  "/api/selector/daily",
  "/api/selector/walkforward",
  "/api/orderblock/board",
  "/api/orderblock/xray",
]);

const HEAVY_ANALYTICS_PATHS = new Set([
  "/api/edge/risk-gauge",
  "/api/edge/top-setups",
  "/api/edge/macro-heatmap",
  "/api/selector/walkforward",
  "/api/crypto/intelligence",
  "/api/crypto/prediction",
  "/api/crypto/meme",
  "/api/nse/dashboard",
  "/api/nse/prediction",
  "/api/context/v3",
  "/api/macro/intelligence",
  "/api/macro/sector-impact",
  "/api/forex/intelligence",
  "/api/commodity/overview",
  "/api/fno/overview",
  "/api/regime/all",
  "/api/analytics/scorecard",
  "/api/analytics/signals",
  "/api/sectors",
  "/api/nlp/summary",
]);

const NEWS_AND_EOD_PATHS = new Set([
  "/api/nse/news",
  "/api/crypto/news",
  "/api/intelligence/news",
  "/api/context/events",
  "/api/morning-scan",
  "/api/swing/shortlist",
  "/api/swing/stats",
  "/api/swing/history",
  "/api/swing-scanner",
  "/api/research/next-day-picks",
  "/api/research/next-day-picks/history",
  "/api/section-6b/picks",
  "/api/symbols",
  "/api/ai/ensemble/status",
  "/api/ensemble/status",
  "/api/models/status",
]);

// Health and readiness routes must NEVER be cached by Cloudflare edge.
// Caching them allows origin downtime or cold starts to be masked by stale responses.
function isHealthOrReadinessPath(pathname) {
  return (
    pathname === "/api/health" ||
    pathname.startsWith("/api/health/") ||
    pathname === "/api/ready" ||
    pathname.startsWith("/api/ready/") ||
    pathname === "/api/system/data-health" ||
    pathname === "/api/system/memory" ||
    pathname === "/api/warmup"
  );
}

// User state, paper book, autonomous engine & admin controls must never enter the
// shared edge cache. Caching them publicly leaks state or masks admin changes.
function isPrivateStatePath(pathname) {
  return (
    pathname === "/api/paper" ||
    pathname.startsWith("/api/paper/") ||
    pathname === "/api/stats" ||
    pathname.startsWith("/api/portfolio") ||
    pathname.startsWith("/api/trades") ||
    pathname.startsWith("/api/track-record") ||
    pathname.startsWith("/api/performance") ||
    pathname.startsWith("/api/learning/") ||
    pathname === "/api/tradeflow" ||
    pathname.startsWith("/api/positions") ||
    pathname.startsWith("/api/orders") ||
    pathname.startsWith("/api/journal") ||
    pathname.startsWith("/api/checklist") ||
    pathname.startsWith("/api/paper-alerts") ||
    pathname.startsWith("/api/analytics/quant-validation") ||
    pathname.startsWith("/api/crypto/mtf-setups") ||
    pathname.startsWith("/api/commodity/mtf-setups") ||
    pathname.startsWith("/api/session-radar") ||
    pathname.startsWith("/api/capital") ||
    pathname.startsWith("/api/risk") ||
    pathname === "/api/admin" ||
    pathname.startsWith("/api/admin/") ||
    pathname.startsWith("/api/autonomous/") ||
    pathname.startsWith("/api/retrain") ||
    pathname.startsWith("/api/telegram/") ||
    pathname.startsWith("/api/telemetry/") ||
    pathname === "/api/cron/" ||
    pathname.startsWith("/api/cron/") ||
    pathname === "/api/market-control/focus" ||
    pathname === "/api/market-control/toggle" ||
    pathname === "/api/refresh"
  );
}

export function isPathCacheable(pathname) {
  pathname = String(pathname || "").split("?")[0];
  if (isHealthOrReadinessPath(pathname)) return false;
  if (isPrivateStatePath(pathname)) return false;
  if (PUBLIC_CACHEABLE_PATHS.has(pathname)) return true;
  if (
    pathname.startsWith("/api/market/") ||
    pathname.startsWith("/api/backtest/") ||
    pathname.startsWith("/api/news/") ||
    pathname.startsWith("/api/search/") ||
    pathname.startsWith("/api/swing/symbol/") ||
    pathname.startsWith("/api/swing/history/") ||
    pathname.startsWith("/api/forex/ohlcv/") ||
    pathname.startsWith("/api/forex/signal/") ||
    pathname.startsWith("/api/watchlist/quotes") ||
    pathname.startsWith("/api/prediction/") ||
    pathname.startsWith("/api/index-mover/") ||
    pathname.startsWith("/api/orderblock/chart/") ||
    pathname.startsWith("/api/crypto/derivatives/") ||
    pathname.startsWith("/api/crypto/orderflow/") ||
    pathname.startsWith("/api/edge/score/") ||
    pathname.startsWith("/api/edge/research/") ||
    pathname.startsWith("/api/fno/symbol/") ||
    pathname.startsWith("/api/regime/") ||
    pathname.startsWith("/api/intraday/symbol/") ||
    pathname.startsWith("/api/research/next-day-picks/") ||
    pathname.startsWith("/api/context/")
  ) {
    return true;
  }
  return false;
}

export function getCachePolicy(pathname) {
  if (
    pathname.startsWith("/api/index-mover/") ||
    pathname.startsWith("/api/orderblock/chart/") ||
    pathname.startsWith("/api/crypto/derivatives/") ||
    pathname.startsWith("/api/crypto/orderflow/")
  ) {
    return INDEX_MOVER_CACHE_POLICY;
  }
  if (
    NEWS_AND_EOD_PATHS.has(pathname) ||
    pathname.startsWith("/api/news/") ||
    pathname.startsWith("/api/backtest/") ||
    pathname.startsWith("/api/swing/symbol/") ||
    pathname.startsWith("/api/swing/history/") ||
    pathname.startsWith("/api/research/next-day-picks/")
  ) {
    return NEWS_AND_EOD_CACHE_POLICY;
  }
  if (
    HEAVY_ANALYTICS_PATHS.has(pathname) ||
    pathname.startsWith("/api/prediction/") ||
    pathname.startsWith("/api/edge/score/") ||
    pathname.startsWith("/api/edge/research/") ||
    pathname.startsWith("/api/fno/symbol/") ||
    pathname.startsWith("/api/regime/") ||
    (pathname.startsWith("/api/context/") && pathname !== "/api/context/market-mood")
  ) {
    return HEAVY_ANALYTICS_CACHE_POLICY;
  }
  return DEFAULT_CACHE_POLICY;
}

// Helper to sanitize headers forwarded to Render origin.
// Crucial: Strip cf-* and x-forwarded-* headers because Render's Cloudflare edge
// treats incoming CF-Connecting-IP / CF-Ray from an external caller as spoofing and blocks with HTTP 403 / 429.
function createCleanOriginHeaders(incomingHeaders) {
  const clean = new Headers();
  for (const [key, value] of incomingHeaders.entries()) {
    const k = key.toLowerCase();
    if (
      k.startsWith("cf-") ||
      k.startsWith("x-forwarded-") ||
      k.startsWith("x-real-") ||
      k === "host" ||
      k === "if-none-match" ||
      k === "if-modified-since"
    ) {
      continue;
    }
    clean.set(key, value);
  }
  clean.set("Host", BACKEND_HOST);
  clean.set(
    "User-Agent",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
  );
  return clean;
}

// Helper to attach anti-poisoning cache headers to prevent downstream CDN/browser caching of errors
function applyAntiPoisoningHeaders(headers) {
  headers.set("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0");
  headers.set("Pragma", "no-cache");
}

// Graceful degraded JSON fallback for endpoints during origin stalls / 429 / 503
export function getDegradedFallbackResponse(pathname) {
  const normPath = pathname.replace(/\/+$/, "");
  const headers = new Headers({
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
    "CF-Cache-Status": "DEGRADED-FALLBACK",
    "X-Edge-Proxy": "TradeAI-Cloudflare-Worker",
    "Cache-Control": "public, max-age=0, must-revalidate, stale-while-revalidate=10",
  });

  if (normPath === "/api/autonomous/feed") {
    const nowIso = new Date().toISOString();
    const payload = {
      ok: true,
      feed: [
        {
          id: `standby-${Date.now()}`,
          timestamp: nowIso,
          action: "SYSTEM_STANDBY",
          symbol: "SYSTEM",
          direction: "NEUTRAL",
          price: 0.0,
          qs_score: 0.0,
          ai_confidence: 0.0,
          reason: "Autonomous worker operational. Edge degraded fallback active while origin settles.",
          asset_class: "SYSTEM",
        },
      ],
      count: 1,
      degraded: true,
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath === "/api/macro/intelligence") {
    const nowIso = new Date().toISOString();
    // Honesty contract: when the origin is unreachable we must NOT invent prices.
    // Every quote is null and the payload is explicitly marked degraded, so the
    // dashboard can render "no data" instead of a fabricated $82.50 barrel.
    const payload = {
      status: "degraded",
      macro: {
        timestamp: nowIso,
        brent_crude: { symbol: "BZ=F", name: "Brent Crude Oil", price: null, change_pct: null, unit: "$/bbl", status: "UNKNOWN" },
        wti_crude: { symbol: "CL=F", name: "WTI Crude Oil", price: null, change_pct: null, unit: "$/bbl", status: "UNKNOWN" },
        us_10y_yield: { symbol: "^TNX", name: "US 10-Year Yield", price: null, change_pct: null, unit: "%", status: "UNKNOWN" },
        dxy_dollar_index: { symbol: "DX-Y.NYB", name: "US Dollar Index", price: null, change_pct: null, unit: "pts", status: "UNKNOWN" },
        sp500: { symbol: "^GSPC", name: "S&P 500 (US)", price: null, change_pct: null, unit: "pts", status: "UNKNOWN" },
        nasdaq: { symbol: "^IXIC", name: "Nasdaq Composite", price: null, change_pct: null, unit: "pts", status: "UNKNOWN" },
        gold: { symbol: "GC=F", name: "Gold", price: null, change_pct: null, unit: "$/oz", status: "UNKNOWN" },
        macro_regime: "UNKNOWN",
        macro_cue_summary: "Macro radar unreachable. No quotes rendered while the origin settles.",
        active_sector_alerts: [],
        breaking_news: [],
        feed_source: "DEGRADED_EDGE_FALLBACK",
      },
      degraded: true,
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath === "/api/morning-scan") {
    const payload = {
      scan_time: null,
      count: 0,
      results: [],
      status: "empty",
      message: "No morning scan recorded yet. Edge degraded fallback active.",
      degraded: true,
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath === "/api/market-control/focus") {
    const payload = {
      status: "degraded",
      active_focus: "all",
      nse_enabled: null,
      crypto_enabled: null,
      forex_enabled: null,
      commodity_enabled: null,
      version: null,
      updated_at: new Date().toISOString(),
      updated_by: "edge_fallback",
      audit_log: [],
      degraded: true,
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath === "/api/tradeflow") {
    const payload = {
      status: "degraded",
      fii_net: null,
      dii_net: null,
      retail_net: null,
      fii_buy: null,
      fii_sell: null,
      dii_buy: null,
      dii_sell: null,
      flows: [],
      source: "EDGE_DEGRADED_FALLBACK",
      degraded: true,
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath === "/api/performance") {
    const payload = {
      status: "degraded",
      capital: null,
      total_pnl: null,
      total_return_pct: null,
      win_rate: null,
      total_trades: null,
      sharpe_ratio: null,
      max_drawdown: null,
      profit_factor: null,
      best_trade: null,
      worst_trade: null,
      equity_curve: [],
      wins: [],
      losses: [],
      breakevens: [],
      closed_trades: [],
      monthly: {},
      by_symbol: {},
      exit_reasons: {},
      source: "EDGE_DEGRADED_FALLBACK",
      degraded: true,
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath === "/api/edge/top-setups") {
    const payload = {
      status: "ok",
      count: 0,
      setups: [],
      summary: {
        breadth: "NEUTRAL",
        regime: "OFF_HOURS",
        bullish_count: 0,
        bearish_count: 0,
      },
      source: "EDGE_DEGRADED_FALLBACK",
      degraded: true,
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath === "/api/context/v3") {
    const payload = {
      status: "degraded",
      india_vix: { status: "unavailable", reason: "Edge degraded fallback active" },
      fii_dii_flow: { status: "unavailable", reason: "Edge degraded fallback active" },
      market_breadth: { status: "unavailable", reason: "Edge degraded fallback active" },
      derivatives_oi: { status: "unavailable", reason: "Edge degraded fallback active" },
      real_data: false,
      degraded: true,
      source: "EDGE_DEGRADED_FALLBACK",
      updated_at: new Date().toISOString(),
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath === "/api/analytics/scorecard") {
    const payload = {
      status: "degraded",
      win_rate: null,
      total_trades: 0,
      breakdown: [],
      degraded: true,
      source: "EDGE_DEGRADED_FALLBACK",
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath === "/api/learning/stats") {
    const payload = {
      status: "degraded",
      insights: {},
      stats: {},
      degraded: true,
      source: "EDGE_DEGRADED_FALLBACK",
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath === "/api/signals/all") {
    const payload = {
      status: "degraded",
      signals: [],
      count: 0,
      degraded: true,
      source: "EDGE_DEGRADED_FALLBACK",
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath === "/api/sectors") {
    const payload = {
      status: "degraded",
      sectors: [],
      count: 0,
      degraded: true,
      source: "EDGE_DEGRADED_FALLBACK",
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath === "/api/breakouts") {
    const payload = {
      status: "degraded",
      breakouts: [],
      count: 0,
      degraded: true,
      source: "EDGE_DEGRADED_FALLBACK",
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath === "/api/swing-scanner") {
    const payload = {
      status: "degraded",
      results: [],
      count: 0,
      degraded: true,
      source: "EDGE_DEGRADED_FALLBACK",
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath.startsWith("/api/watchlist/quotes")) {
    const payload = {
      status: "degraded",
      quotes: {},
      degraded: true,
      source: "EDGE_DEGRADED_FALLBACK",
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath.startsWith("/api/index-mover/")) {
    const payload = {
      status: "degraded",
      index: "NIFTY 50",
      index_level: null,
      index_change_pts: 0.0,
      index_pct: 0.0,
      movers: [],
      top_gainers: [],
      top_draggers: [],
      degraded: true,
      source: "EDGE_DEGRADED_FALLBACK",
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  if (normPath === "/api/learning/outcomes") {
    const payload = {
      status: "degraded",
      outcomes: [],
      count: 0,
      degraded: true,
      source: "EDGE_DEGRADED_FALLBACK",
    };
    return new Response(JSON.stringify(payload), { status: 200, headers });
  }

  return null;
}

// Helper to strip anti-cache query parameters (_ts, _, timestamp, t, cb) and canonicalize parameters so edge cache keys are uniform
export function getNormalizedCacheKey(rawUrl) {
  try {
    const u = new URL(rawUrl);
    u.searchParams.delete("_ts");
    u.searchParams.delete("_");
    u.searchParams.delete("timestamp");
    u.searchParams.delete("t");
    u.searchParams.delete("cb");

    // Guardrail 2: Normalize symbols parameter (split, trim, uppercase, dedup, sort)
    if (u.searchParams.has("symbols")) {
      const rawSyms = u.searchParams.get("symbols") || "";
      const sortedSyms = rawSyms
        .split(",")
        .map(s => s.trim().toUpperCase())
        .filter(Boolean)
        .sort();
      const dedupedSyms = [...new Set(sortedSyms)];
      if (dedupedSyms.length > 0) {
        u.searchParams.set("symbols", dedupedSyms.join(","));
      } else {
        u.searchParams.delete("symbols");
      }
    }

    // Sort query parameters for canonical cache key ordering
    u.searchParams.sort();

    return u.toString();
  } catch (_) {
    return rawUrl;
  }
}

/**
 * Honor explicit `cb=` cache-buster bypass ONLY for intended verification/audit
 * harnesses (`audit_full.py` UA="audit", `verify_fixes.py` UA="fixcheck", `TradeAI-*`)
 * or authenticated operator headers so public clients cannot bust edge cache via `?cb=`.
 */
export function shouldHonorCacheBuster(request, url) {
  if (!url || !url.searchParams.has("cb")) return false;
  const cbVal = (url.searchParams.get("cb") || "").trim();
  if (!cbVal) return false;
  const ua = (request.headers.get("User-Agent") || "").trim();
  if (/^(audit|fixcheck|TradeAI-)/i.test(ua)) return true;
  if (
    request.headers.has("X-API-Key") ||
    request.headers.has("X-Admin-Key") ||
    request.headers.has("Authorization")
  ) {
    return true;
  }
  return false;
}

/** Check whether an instant in milliseconds has crossed an NSE session boundary (09:15 open, 15:30 close, or calendar day in IST). */
export function hasCrossedNseSessionBoundary(cachedAtMs, nowMs = Date.now()) {
  const cachedIst = new Date(cachedAtMs + 5.5 * 3600 * 1000);
  const nowIst = new Date(nowMs + 5.5 * 3600 * 1000);
  if (
    cachedIst.getUTCFullYear() !== nowIst.getUTCFullYear() ||
    cachedIst.getUTCMonth() !== nowIst.getUTCMonth() ||
    cachedIst.getUTCDate() !== nowIst.getUTCDate()
  ) {
    return true;
  }
  const cachedMin = cachedIst.getUTCHours() * 60 + cachedIst.getUTCMinutes();
  const nowMin = nowIst.getUTCHours() * 60 + nowIst.getUTCMinutes();
  const closeMin = 15 * 60 + 30; // 15:30 IST
  const openMin = 9 * 60 + 15;   // 09:15 IST
  // Crossed 15:30 close boundary
  if (cachedMin <= closeMin && nowMin > closeMin) return true;
  // Crossed 09:15 open boundary
  if (cachedMin < openMin && nowMin >= openMin) return true;
  return false;
}

// Helper to store response in Cloudflare edge cache using canonical request.url string
async function storeInEdgeCache(cache, urlStr, originResponse, policy = null) {
  if (!originResponse.ok || originResponse.status !== 200) return; // strictly cache only HTTP 200
  if (!cache || typeof cache.put !== "function") return;
  const originCc = (originResponse.headers.get("cache-control") || "").toLowerCase();
  if (originCc.includes("no-store") || originCc.includes("private")) return;
  try {
    const normUrl = getNormalizedCacheKey(urlStr);
    const resolvedPolicy = policy || getCachePolicy(new URL(normUrl).pathname);
    const now = Date.now();
    const cacheHeaders = new Headers(originResponse.headers);
    cacheHeaders.set("X-SWR-Cached-At", String(now));
    const retentionSec = resolvedPolicy.physicalTtlSec;
    // Physical retention for full fresh + SWR window
    cacheHeaders.set("Cache-Control", `public, max-age=${retentionSec}, s-maxage=${retentionSec}`);
    // Delete vary on public JSON so cache matches across all user-agents/headers
    cacheHeaders.delete("vary");
    cacheHeaders.set("Access-Control-Allow-Origin", "*");

    const cachedResponse = new Response(originResponse.body, {
      status: originResponse.status,
      statusText: originResponse.statusText,
      headers: cacheHeaders,
    });
    await cache.put(normUrl, cachedResponse);
  } catch (err) {
    // Non-fatal cache store failure
  }
}

function recordOriginBackoff(cacheKey, originResponse) {
  if (!originResponse) return;
  if (originResponse.status === 429 || originResponse.status >= 500) {
    if (originBackoffUntil.size >= MAX_COALESCE_MAP_SIZE) {
      originBackoffUntil.clear();
    }
    const retryAfterRaw = parseInt(originResponse.headers.get("retry-after") || "0", 10);
    const retryAfterMs = Number.isFinite(retryAfterRaw) && retryAfterRaw > 0
      ? Math.min(REVAL_MAX_BACKOFF_MS, retryAfterRaw * 1000)
      : REVAL_ERROR_BACKOFF_MS;
    originBackoffUntil.set(cacheKey, Date.now() + Math.max(REVAL_ERROR_BACKOFF_MS, retryAfterMs));
  } else if (originResponse.status === 200) {
    originBackoffUntil.delete(cacheKey);
  }
}

/**
 * Coalesce concurrent GET requests to public cacheable endpoints within the same isolate
 * so multi-tab refreshes and overlapping SWR revalidations trigger at most one origin fetch.
 */
async function coalescePublicOriginFetch(coalesceKey, targetUrl, originHeaders, backoffKey = coalesceKey) {
  let shared = inFlightOriginFetches.get(coalesceKey);
  let wasCoalesced = Boolean(shared);
  if (!shared) {
    if (inFlightOriginFetches.size >= MAX_COALESCE_MAP_SIZE) {
      inFlightOriginFetches.clear();
    }
    shared = (async () => {
      const originRes = await fetch(
        new Request(targetUrl, {
          method: "GET",
          headers: originHeaders,
          redirect: "follow",
        })
      );
      recordOriginBackoff(backoffKey, originRes);
      const bodyBuffer = await originRes.arrayBuffer();
      return {
        status: originRes.status,
        statusText: originRes.statusText,
        headersEntries: Array.from(originRes.headers.entries()),
        bodyBuffer,
      };
    })().finally(() => {
      inFlightOriginFetches.delete(coalesceKey);
    });
    inFlightOriginFetches.set(coalesceKey, shared);
  }

  const snapshot = await shared;
  const nullBodyStatus = snapshot.status === 204 || snapshot.status === 205 || snapshot.status === 304;
  const response = new Response(nullBodyStatus ? null : snapshot.bodyBuffer.slice(0), {
    status: snapshot.status,
    statusText: snapshot.statusText,
    headers: new Headers(snapshot.headersEntries),
  });
  return { response, coalesced: wasCoalesced };
}

function cancelBodySafely(response) {
  try {
    if (response && response.body && !response.bodyUsed) {
      const p = response.body.cancel();
      if (p && typeof p.catch === "function") p.catch(() => {});
    }
  } catch (_) {}
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    // 1. Handle WebSocket Upgrade (/ws/*)
    if (url.pathname.startsWith("/ws/")) {
      const upgradeHeader = request.headers.get("Upgrade");
      if (upgradeHeader && upgradeHeader.toLowerCase() === "websocket") {
        const wsUnavailable = (detail, upstreamStatus) => new Response(
          JSON.stringify({
            error: "Origin WebSocket unavailable",
            detail,
            upstream_status: upstreamStatus ?? null,
            degraded: true,
          }),
          {
            status: 503,
            headers: {
              "Content-Type": "application/json",
              "Access-Control-Allow-Origin": "*",
              "Retry-After": "5",
              "Cache-Control": "no-store, no-cache, must-revalidate",
            },
          }
        );
        try {
          const targetWsUrl = new URL(url.pathname + url.search, BACKEND_ORIGIN);
          const originResponse = await fetch(targetWsUrl.toString(), request);
          // A live upgrade is 101 (with .webSocket). Anything else is the origin
          // refusing us — typically a Cloudflare managed challenge / 429 with an
          // HTML body. Returning that to a WebSocket client leaks a challenge page
          // the client cannot use, so collapse it into a retryable JSON 503.
          if (originResponse.status === 101 || originResponse.webSocket) {
            return originResponse;
          }
          cancelBodySafely(originResponse);
          return wsUnavailable(
            `Origin refused upgrade (HTTP ${originResponse.status})`,
            originResponse.status
          );
        } catch (wsErr) {
          return wsUnavailable(String(wsErr), null);
        }
      }
      return new Response("Expected WebSocket Upgrade", { status: 426 });
    }

    // 2. Handle API routes (/api/*)
    if (url.pathname.startsWith("/api/")) {
      const isGet = request.method === "GET";
      const isPublicCacheable = isGet && isPathCacheable(url.pathname);
      const cachePolicy = isPublicCacheable ? getCachePolicy(url.pathname) : DEFAULT_CACHE_POLICY;
      const cache = typeof caches !== "undefined" ? caches.default : null;

      // Check Edge Cache only for approved public GET endpoints
      const isPredictionPath = url.pathname.startsWith("/api/prediction/") || url.pathname === "/api/nse/prediction";
      const forceBypass = isPredictionPath && (url.searchParams.get("force") || "").trim().toLowerCase() === "true";
      const cacheKey = isPublicCacheable ? getNormalizedCacheKey(request.url) : request.url;
      const bypassCacheRead = isPublicCacheable && (shouldHonorCacheBuster(request, url) || forceBypass);
      const canonicalPathUrl = new URL(cacheKey);
      const targetUrl = isPublicCacheable && !bypassCacheRead
        ? new URL(canonicalPathUrl.pathname + canonicalPathUrl.search, BACKEND_ORIGIN)
        : new URL(url.pathname + url.search, BACKEND_ORIGIN);

      if (isPublicCacheable && !bypassCacheRead && cache) {
        const cachedResponse = await cache.match(cacheKey);
        if (cachedResponse) {
          const cachedAt = parseInt(cachedResponse.headers.get("X-SWR-Cached-At") || "0", 10);
          const nowMs = Date.now();
          const ageSec = Math.max(0, Math.floor((nowMs - cachedAt) / 1000));
          const isPredictionPath = url.pathname.startsWith("/api/prediction/") || url.pathname === "/api/nse/prediction";
          const isIndexMoverPath = url.pathname.startsWith("/api/index-mover/");
          const sessionCrossed = (isPredictionPath || isIndexMoverPath) && hasCrossedNseSessionBoundary(cachedAt, nowMs);

          if (!sessionCrossed && ageSec <= cachePolicy.freshTtlSec) {
            // Case A: FRESH HIT (0 - freshTtlSec)
            const res = new Response(cachedResponse.body, cachedResponse);
            res.headers.set("CF-Cache-Status", "HIT");
            res.headers.set("Age", String(ageSec));
            res.headers.set("Cache-Control", cachePolicy.cacheControl);
            res.headers.set("X-Edge-Proxy", "TradeAI-Cloudflare-Worker");
            res.headers.set("X-Edge-Cache-Tier", cachePolicy.tier);
            res.headers.set("Access-Control-Allow-Origin", "*");
            return res;
          } else if (!sessionCrossed && ageSec <= cachePolicy.physicalTtlSec) {
            // Case B: STALE HIT -> True RFC 5861 Stale-While-Revalidate with single-flight revalidation dedup
            const backoffUntil = originBackoffUntil.get(cacheKey) || 0;
            if (!revalInFlight.has(cacheKey) && nowMs >= backoffUntil) {
              if (revalInFlight.size >= MAX_COALESCE_MAP_SIZE) {
                revalInFlight.clear();
              }
              const revalTask = (async () => {
                try {
                  const revalHeaders = createCleanOriginHeaders(request.headers);
                  const { response: revalRes } = await coalescePublicOriginFetch(
                    cacheKey,
                    targetUrl,
                    revalHeaders,
                    cacheKey
                  );
                  if (revalRes.status === 200) {
                    await storeInEdgeCache(cache, cacheKey, revalRes, cachePolicy);
                  } else {
                    cancelBodySafely(revalRes);
                  }
                } catch (revalErr) {
                  // Background fetch failed, stale entry remains until physical expiry
                } finally {
                  revalInFlight.delete(cacheKey);
                }
              })();
              revalInFlight.set(cacheKey, revalTask);
              if (ctx && typeof ctx.waitUntil === "function") {
                ctx.waitUntil(revalTask);
              }
            }

            // Return stale cached data immediately to client (<20ms!)
            const res = new Response(cachedResponse.body, cachedResponse);
            res.headers.set("CF-Cache-Status", "STALE");
            res.headers.set("Age", String(ageSec));
            res.headers.set("Cache-Control", cachePolicy.cacheControl);
            res.headers.set("X-Edge-Proxy", "TradeAI-Cloudflare-Worker");
            res.headers.set("X-Edge-Cache-Tier", cachePolicy.tier);
            res.headers.set("Access-Control-Allow-Origin", "*");
            return res;
          }
          // Case C: expired physical retention or session boundary crossed -> foreground origin fetch
          cancelBodySafely(cachedResponse);
        }
      }

      // Forward request to Render Origin with clean headers
      const originHeaders = createCleanOriginHeaders(request.headers);

      let originResponse;
      let wasCoalesced = false;
      try {
        if (isPublicCacheable) {
          const coalesceKey = bypassCacheRead ? targetUrl.toString() : cacheKey;
          const fetched = await coalescePublicOriginFetch(
            coalesceKey,
            targetUrl,
            originHeaders,
            cacheKey
          );
          originResponse = fetched.response;
          wasCoalesced = fetched.coalesced;
        } else {
          const hasBody = request.method !== "GET" && request.method !== "HEAD" && request.body !== null;
          const originRequest = new Request(targetUrl, {
            method: request.method,
            headers: originHeaders,
            ...(hasBody ? { body: request.body, duplex: "half" } : {}),
            redirect: "follow",
          });
          originResponse = await fetch(originRequest);
        }
      } catch (err) {
        if (isPublicCacheable && !bypassCacheRead && cache) {
          try {
            const stale = await cache.match(cacheKey);
            if (stale) {
              const res = new Response(stale.body, stale);
              res.headers.set("CF-Cache-Status", "STALE-FALLBACK-ERR");
              res.headers.set("X-Edge-Proxy", "TradeAI-Cloudflare-Worker");
              res.headers.set("X-Edge-Cache-Tier", cachePolicy.tier);
              res.headers.set("Access-Control-Allow-Origin", "*");
              res.headers.set("Cache-Control", "public, max-age=0, must-revalidate, stale-while-revalidate=10");
              return res;
            }
          } catch (_) {}
        }
        if (request.method === "GET" || request.method === "HEAD") {
          const fallback = getDegradedFallbackResponse(url.pathname);
          if (fallback) return fallback;
        }

        const errHeaders = new Headers({
          "Content-Type": "application/json",
          "Access-Control-Allow-Origin": "*",
          "X-Edge-Proxy": "TradeAI-Cloudflare-Worker",
        });
        applyAntiPoisoningHeaders(errHeaders);
        return new Response(JSON.stringify({ error: "Backend origin unavailable", detail: String(err) }), {
          status: 502,
          headers: errHeaders,
        });
      }

      // If origin returns 500, 502, 503, 429, or 504, fallback to stale edge cache if available.
      // NOTE: 403 (Section 6A Focus Mode / admin lock) is strictly excluded so administrative locks are honored immediately.
      if (isPublicCacheable && (originResponse.status === 500 || originResponse.status === 502 || originResponse.status === 503 || originResponse.status === 429 || originResponse.status === 504)) {
        if (!bypassCacheRead && cache) {
          try {
            const stale = await cache.match(cacheKey);
            if (stale) {
              cancelBodySafely(originResponse);
              const res = new Response(stale.body, stale);
              res.headers.set("CF-Cache-Status", "STALE-FALLBACK-503");
              res.headers.set("X-Edge-Proxy", "TradeAI-Cloudflare-Worker");
              res.headers.set("X-Edge-Cache-Tier", cachePolicy.tier);
              res.headers.set("Access-Control-Allow-Origin", "*");
              res.headers.set("Cache-Control", "public, max-age=0, must-revalidate, stale-while-revalidate=10");
              return res;
            }
          } catch (_) {}
        }
        const fallback = getDegradedFallbackResponse(url.pathname);
        if (fallback) {
          cancelBodySafely(originResponse);
          return fallback;
        }
      } else if (
        (request.method === "GET" || request.method === "HEAD") &&
        (originResponse.status === 500 || originResponse.status === 502 || originResponse.status === 503 || originResponse.status === 504 || originResponse.status === 429)
      ) {
        const fallback = getDegradedFallbackResponse(url.pathname);
        if (fallback) {
          cancelBodySafely(originResponse);
          return fallback;
        }
      }

      // Public Cacheable: Store in cache and return MISS (or BYPASS) with policy headers,
      // UNLESS origin marked response `no-store` / `private` (e.g. degraded/IPO/insufficient data).
      if (isPublicCacheable && originResponse.status === 200) {
        const originCc = (originResponse.headers.get("cache-control") || "").toLowerCase();
        const originNoCache = originCc.includes("no-store") || originCc.includes("private");

        let bodyText = null;
        let isDegradedBody = false;
        const origCt = (originResponse.headers.get("content-type") || "").toLowerCase();
        if (!originNoCache && isPredictionPath && origCt.includes("application/json")) {
          bodyText = await originResponse.text();
          try {
            const parsed = JSON.parse(bodyText);
            if (
              parsed &&
              (parsed.status === "INSUFFICIENT_DATA" || parsed.status === "ERROR" || parsed.degraded === true || parsed.is_vetoed === true)
            ) {
              isDegradedBody = true;
            }
          } catch (_) {}
        }

        const skipEdgeStore = originNoCache || isDegradedBody;
        const clientHeaders = new Headers(originResponse.headers);
        if (!skipEdgeStore) {
          if (cache) {
            const respForCache = bodyText !== null
              ? new Response(bodyText, { status: originResponse.status, statusText: originResponse.statusText, headers: originResponse.headers })
              : originResponse.clone();
            const storePromise = storeInEdgeCache(cache, cacheKey, respForCache, cachePolicy);
            if (ctx && typeof ctx.waitUntil === "function") {
              ctx.waitUntil(storePromise);
            } else {
              await storePromise;
            }
          }
          clientHeaders.set("CF-Cache-Status", bypassCacheRead ? "BYPASS" : "MISS");
          clientHeaders.set("Cache-Control", cachePolicy.cacheControl);
        } else {
          clientHeaders.set("CF-Cache-Status", "BYPASS");
          clientHeaders.set("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0");
        }

        clientHeaders.set("X-Edge-Proxy", "TradeAI-Cloudflare-Worker");
        clientHeaders.set("X-Edge-Cache-Tier", cachePolicy.tier);
        if (wasCoalesced) {
          clientHeaders.set("X-Edge-Coalesced", "1");
        }
        clientHeaders.set("Access-Control-Allow-Origin", "*");

        return new Response(bodyText !== null ? bodyText : originResponse.body, {
          status: originResponse.status,
          statusText: originResponse.statusText,
          headers: clientHeaders,
        });
      }

      // Ensure API endpoints NEVER return HTML challenge pages to JSON consumers
      const originContentType = (originResponse.headers.get("content-type") || "").toLowerCase();
      if (!originContentType.includes("application/json") && originResponse.status >= 400) {
        cancelBodySafely(originResponse);
        const errorHeaders = new Headers({
          "Content-Type": "application/json",
          "Access-Control-Allow-Origin": "*",
          "X-Edge-Proxy": "TradeAI-Cloudflare-Worker",
        });
        applyAntiPoisoningHeaders(errorHeaders);
        if (originResponse.status === 429) {
          const retryAfter = originResponse.headers.get("retry-after");
          if (retryAfter) {
            errorHeaders.set("Retry-After", retryAfter);
          }
        }
        return new Response(
          JSON.stringify({
            error: originResponse.status === 429 
              ? "Rate limit in effect. Retrying shortly..." 
              : `Origin returned error status ${originResponse.status}`,
            status: originResponse.status
          }),
          {
            status: originResponse.status,
            headers: errorHeaders,
          }
        );
      }

      // Non-public / Private / Mutating endpoints: Explicit BYPASS & Private Caching
      const clientHeaders = new Headers(originResponse.headers);
      const privateState = isPrivateStatePath(url.pathname);
      clientHeaders.set("CF-Cache-Status", "BYPASS");
      clientHeaders.set("X-Edge-Proxy", "TradeAI-Cloudflare-Worker");
      if (privateState) {
        // Never advertise another account's positions to arbitrary origins.
        clientHeaders.delete("Access-Control-Allow-Origin");
      } else {
        clientHeaders.set("Access-Control-Allow-Origin", "*");
      }

      // Anti-poisoning headers on any 4xx/5xx responses to prevent downstream caching
      if (originResponse.status >= 400) {
        applyAntiPoisoningHeaders(clientHeaders);
        if (originResponse.status === 429) {
          const retryAfter = originResponse.headers.get("retry-after");
          if (retryAfter) {
            clientHeaders.set("Retry-After", retryAfter);
          }
        }
      } else if (isHealthOrReadinessPath(url.pathname)) {
        clientHeaders.set("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0");
        clientHeaders.set("Pragma", "no-cache");
      } else if (
        privateState ||
        request.method !== "GET"
      ) {
        clientHeaders.set("Cache-Control", "private, no-cache, no-store, must-revalidate");
        clientHeaders.set("Pragma", "no-cache");
      }

      const passBody = (originResponse.status === 204 || originResponse.status === 205 || originResponse.status === 304)
        ? null
        : originResponse.body;
      return new Response(passBody, {
        status: originResponse.status,
        statusText: originResponse.statusText,
        headers: clientHeaders,
      });
    }

    // 3. Static asset delivery with SPA fallback + security headers
    if (env.ASSETS) {
      const isHtml = (response) =>
        (response.headers.get("content-type") || "").toLowerCase().includes("text/html");
      const looksLikeAsset = (pathname) =>
        pathname.startsWith("/static/") || /\.[a-z0-9]{2,5}$/i.test(pathname);
      const notFound = () =>
        new Response("Not Found", {
          status: 404,
          headers: { "Content-Type": "text/plain; charset=utf-8" },
        });

      let assetResponse = await env.ASSETS.fetch(request);

      // `not_found_handling: single-page-application` turns every missing path
      // into a 200 index.html. For asset-looking requests that is a lie: a
      // missing .css/.js must be a 404, not HTML (browsers reject it anyway).
      if (
        isHtml(assetResponse) &&
        looksLikeAsset(url.pathname) &&
        !url.pathname.endsWith(".html")
      ) {
        let resolved = null;
        if (url.pathname.startsWith("/static/")) {
          const strippedPath = url.pathname.replace(/^\/static/, "");
          const strippedReq = new Request(new URL(strippedPath + url.search, url), request);
          const retryRes = await env.ASSETS.fetch(strippedReq);
          if (retryRes.status === 200 && !isHtml(retryRes)) {
            resolved = retryRes;
          }
        }
        if (!resolved) {
          return harden(notFound());
        }
        assetResponse = resolved;
      }

      // If requested under /static/ and not found, retry without /static/ prefix
      if (assetResponse.status === 404 && url.pathname.startsWith("/static/")) {
        const strippedPath = url.pathname.replace(/^\/static/, "");
        const strippedReq = new Request(new URL(strippedPath + url.search, url), request);
        const retryRes = await env.ASSETS.fetch(strippedReq);
        if (retryRes.status === 200) {
          assetResponse = retryRes;
        }
      }

      // Client-side tab routes (/performance, /portfolio, ...) must deep-link to
      // the dashboard shell instead of returning a blank 404.
      const isGetOrHead = request.method === "GET" || request.method === "HEAD";
      const wantsHtml = (request.headers.get("accept") || "").includes("text/html") || !url.pathname.includes(".");
      const isRedirectLoop = (assetResponse.status === 307 || assetResponse.status === 308) &&
        (assetResponse.headers.get("location") === url.pathname || (assetResponse.headers.get("location") || "").startsWith("/admin"));

      if ((assetResponse.status === 404 || isRedirectLoop) && isGetOrHead && wantsHtml) {
        if (
          url.pathname === "/knowledge-center" ||
          url.pathname === "/knowledge-center/" ||
          url.pathname === "/knowledge-center.html" ||
          url.pathname === "/learn" ||
          url.pathname === "/learn/"
        ) {
          const kcResponse = await env.ASSETS.fetch(
            new Request(new URL("/knowledge-center.html", url), { method: "GET", headers: request.headers })
          );
          if (kcResponse.status === 200) {
            const htmlHeaders = new Headers(kcResponse.headers);
            htmlHeaders.set("Content-Type", "text/html; charset=utf-8");
            htmlHeaders.set("Cache-Control", "public, max-age=0, must-revalidate");
            return harden(
              new Response(request.method === "HEAD" ? null : kcResponse.body, {
                status: 200,
                statusText: "OK",
                headers: htmlHeaders,
              })
            );
          }
        }

        if (
          url.pathname === "/track-record" ||
          url.pathname === "/track-record/" ||
          url.pathname === "/track-record.html"
        ) {
          const trResponse = await env.ASSETS.fetch(
            new Request(new URL("/track-record.html", url), { method: "GET", headers: request.headers })
          );
          if (trResponse.status === 200) {
            const htmlHeaders = new Headers(trResponse.headers);
            htmlHeaders.set("Content-Type", "text/html; charset=utf-8");
            htmlHeaders.set("Cache-Control", "public, max-age=0, must-revalidate");
            return harden(
              new Response(request.method === "HEAD" ? null : trResponse.body, {
                status: 200,
                statusText: "OK",
                headers: htmlHeaders,
              })
            );
          }
        }

        if (url.pathname === "/admin" || url.pathname === "/admin/" || url.pathname === "/admin.html") {
          const adminResponse = await env.ASSETS.fetch(
            new Request(new URL("/admin.html", url), { method: "GET", headers: request.headers })
          );
          if (adminResponse.status === 200) {
            const htmlHeaders = new Headers(adminResponse.headers);
            htmlHeaders.set("Content-Type", "text/html; charset=utf-8");
            htmlHeaders.set("Cache-Control", "private, no-cache, no-store, must-revalidate");
            return harden(
              new Response(request.method === "HEAD" ? null : adminResponse.body, {
                status: 200,
                statusText: "OK",
                headers: htmlHeaders,
              })
            );
          }
        }

        const indexResponse = await env.ASSETS.fetch(
          new Request(new URL("/index.html", url), { method: "GET", headers: request.headers })
        );
        if (indexResponse.status === 200) {
          const htmlHeaders = new Headers(indexResponse.headers);
          htmlHeaders.set("Content-Type", "text/html; charset=utf-8");
          htmlHeaders.set("Cache-Control", "public, max-age=0, must-revalidate");
          return harden(
            new Response(request.method === "HEAD" ? null : indexResponse.body, {
              status: 200,
              statusText: "OK",
              headers: htmlHeaders,
            })
          );
        }
      }

      return harden(assetResponse);
    }

    return harden(
      new Response("Not Found", {
        status: 404,
        headers: { "Content-Type": "text/plain; charset=utf-8" },
      })
    );
  },

  /**
   * Cloudflare Cron Trigger scheduled handler.
   * Runs every 2 minutes (2-min cron) to ping the Render backend health endpoint,
   * keeping the Render free container warm even when GitHub Actions is disabled.
   *
   * It also dispatches the autonomous cycle workflow every 20 minutes during the
   * NSE session. GitHub's own `schedule` cron silently drops runs on low-traffic
   * repositories (on 2026-11-09 it delivered zero runs for a whole session), so
   * the scheduler lives on Cloudflare's edge instead of relying on GitHub.
   */
  async scheduled(event, env, ctx) {
    return handleScheduled(event, env, ctx);
  },
};

const CYCLE_REPO = "Himanshugupta2024/TradeAI-PRO";
const CYCLE_WORKFLOW_FILE = "autonomous_cycle.yml";
const CYCLE_DISPATCH_INTERVAL_MIN = 20;

/** Wall-clock parts in IST (UTC+5:30) for a given instant. */
export function istClock(date = new Date()) {
  const ist = new Date(date.getTime() + 5.5 * 3600 * 1000);
  return {
    weekday: ist.getUTCDay(), // 0=Sun
    minutesOfDay: ist.getUTCHours() * 60 + ist.getUTCMinutes(),
    minuteOfHour: ist.getUTCMinutes(),
  };
}

/**
 * Decide whether this cron tick should dispatch a cycle.
 * Cron fires every 2 minutes; cadence check keeps it to one dispatch per 20 minutes.
 */
export function shouldDispatchCycle(date = new Date(), options = {}) {
  const { weekday, minutesOfDay, minuteOfHour } = istClock(date);
  const offHoursCrypto = Boolean(options && options.offHoursCrypto);
  const inWeekday = weekday >= 1 && weekday <= 5;
  const inNseSession = inWeekday && minutesOfDay >= 9 * 60 + 15 && minutesOfDay <= 15 * 60 + 30;

  if (inNseSession) {
    if (minuteOfHour % CYCLE_DISPATCH_INTERVAL_MIN !== 0) {
      return { dispatch: false, reason: "off_cadence" };
    }
    return { dispatch: true, reason: "session_cadence" };
  }

  if (offHoursCrypto) {
    // Hourly cadence off-hours/weekends triggered cleanly at minute :00 by the */10 cron
    if (minuteOfHour === 0) {
      return { dispatch: true, reason: "offhours_crypto_cadence", universe: "crypto" };
    }
    return { dispatch: false, reason: "off_cadence" };
  }

  if (!inWeekday) return { dispatch: false, reason: "weekend" };
  return { dispatch: false, reason: "outside_session" };
}

async function dispatchAutonomousCycle(env, fetchFn, now, eventCron) {
  if (!env || !env.GH_PAT) return { dispatched: false, reason: "no_token" };
  const offHoursCrypto = Boolean(
    env && String(env.OFFHOURS_CRYPTO_DISPATCH || "").toLowerCase() === "true"
  );
  const decision = shouldDispatchCycle(now, { offHoursCrypto });
  if (!decision.dispatch) return { dispatched: false, reason: decision.reason };

  // Avoid duplicate dispatches on minutes where both crons overlap:
  // - NSE session ticks dispatch ONLY from the */2 market-hours cron.
  // - Off-hours crypto ticks dispatch ONLY from the */10 keep-alive cron.
  if (decision.reason === "session_cadence" && eventCron && eventCron !== '*/2 3-10 * * 1-5') {
    return { dispatched: false, reason: "deduped_cron" };
  }
  if (decision.reason === "offhours_crypto_cadence" && eventCron && eventCron !== '*/10 * * * *') {
    return { dispatched: false, reason: "deduped_cron" };
  }

  if (
    decision.reason === "offhours_crypto_cadence" &&
    env.ML_BACKEND_ORIGIN &&
    shouldPingSidecars(env, now).ping
  ) {
    try {
      await fetchFn(`${env.ML_BACKEND_ORIGIN.replace(/\/+$/, "")}/health/live`, {
        method: "GET",
        headers: {
          "User-Agent": "TradeAI-Cloudflare-Cron-KeepAlive/1.0",
          "Accept": "application/json",
        },
      });
    } catch (_) {}
  }

  try {
    const body = {
      ref: "main",
      inputs: {
        universe: decision.universe === "crypto" ? "crypto" : "dynamic",
        force_scan: "false",
        dry_run: "false",
      },
    };
    const res = await fetchFn(
      `https://api.github.com/repos/${CYCLE_REPO}/actions/workflows/${CYCLE_WORKFLOW_FILE}/dispatches`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${env.GH_PAT}`,
          Accept: "application/vnd.github+json",
          "Content-Type": "application/json",
          "User-Agent": "TradeAI-Cloudflare-Cron-Scheduler/1.0",
        },
        body: JSON.stringify(body),
      }
    );
    const ok = res.status === 201 || res.status === 204;
    if (!ok) console.error(`[cron] cycle dispatch rejected: HTTP ${res.status}`);
    return { dispatched: ok, status: res.status, reason: decision.reason };
  } catch (err) {
    console.error("[cron] cycle dispatch failed:", err);
    return { dispatched: false, reason: "dispatch_error", error: String(err) };
  }
}

// Public origin of this Worker. The cron must warm the edge cache through THIS
// origin, not through BACKEND_ORIGIN: only a request that re-enters the Worker's
// own fetch handler reaches the `caches.default` lookup/store branch. Pinging
// Render directly keeps the container awake but leaves the shared edge cache
// empty, so the first dashboard load after an overnight gap still pays a cold
// origin fetch - which is the window where 429/503 reaches the user.
const DEFAULT_PUBLIC_ORIGIN = "https://tradeai-pro.tradingpro.workers.dev";

// First-paint endpoints. Every entry must be present in PUBLIC_CACHEABLE_PATHS,
// otherwise warmEdgeCache() would bypass the cache it is trying to fill.
export const EDGE_WARM_PATHS = [
  "/api/dashboard/overview",
  "/api/nse/dashboard",
  "/api/signals/all",
  "/api/screener/opportunities",
  "/api/market-control/status",
  "/api/context/v3",
  "/api/macro/intelligence",
  "/api/swing/shortlist",
  "/api/nse/news",
  "/api/edge/top-setups?asset_class=nse&limit=40",
  "/api/research/next-day-picks",
];

// Pre-open warm window in IST minutes-of-day. Outside this range the cache is
// kept warm by real traffic and by the 10-minute physical retention, so warming
// every tick would only add load to a 0.1-CPU free instance.
const EDGE_WARM_WINDOW_START_MIN = 8 * 60 + 30; // 08:30 IST
const EDGE_WARM_WINDOW_END_MIN = 9 * 60 + 45; // 09:45 IST

/**
 * Pre-fill the shared edge cache so the stale-fallback branch stays populated.
 *
 * Calls are awaited one at a time on purpose: eight parallel fetches would land
 * as a burst on a 0.1-CPU Render instance and starve the same health probe this
 * cron exists to protect.
 *
 * Non-fatal by contract - a warm miss only costs the user a cold origin fetch.
 */
export async function warmEdgeCache(fetchFn = fetch, options = {}) {
  const origin = String(options.origin || DEFAULT_PUBLIC_ORIGIN).replace(/\/+$/, "");
  const paths =
    Array.isArray(options.paths) && options.paths.length > 0 ? options.paths : EDGE_WARM_PATHS;
  const warmed = [];

  for (const path of paths) {
    const target = `${origin}${path}`;
    try {
      const res = await fetchFn(target, {
        method: "GET",
        headers: {
          "User-Agent": "TradeAI-Cloudflare-Cron-EdgeWarm/1.0",
          "Accept": "application/json",
        },
      });
      warmed.push({ path, status: res ? res.status : null, ok: Boolean(res && res.ok) });
    } catch (err) {
      warmed.push({ path, status: null, ok: false, error: String(err) });
    }
  }

  const filled = warmed.filter((w) => w.ok).length;
  return { origin, total: warmed.length, filled, warmed };
}

/** Edge-warm policy: env override wins, otherwise the IST pre-open window applies. */
export function shouldWarmEdgeCache(env, now = new Date()) {
  const mode = env && env.EDGE_WARM ? String(env.EDGE_WARM).toLowerCase() : "";
  if (mode === "off" || mode === "false" || mode === "0") return { warm: false, reason: "disabled" };
  if (mode === "always" || mode === "true" || mode === "1") return { warm: true, reason: "forced" };

  const { weekday, minutesOfDay } = istClock(now);
  if (weekday === 0 || weekday === 6) return { warm: false, reason: "weekend" };
  if (minutesOfDay < EDGE_WARM_WINDOW_START_MIN || minutesOfDay >= EDGE_WARM_WINDOW_END_MIN) {
    return { warm: false, reason: "outside_window" };
  }
  return { warm: true, reason: "pre_open_window" };
}

/** Sidecar keep-warm policy: when SIDECAR_MARKET_HOURS_ONLY=true, only wake Box B/C during 08:30-16:30 IST Mon-Fri. */
export function shouldPingSidecars(env, now = new Date()) {
  const gated = env && String(env.SIDECAR_MARKET_HOURS_ONLY || "").toLowerCase() === "true";
  if (!gated) return { ping: true, reason: "always_warm" };

  const { weekday, minutesOfDay } = istClock(now);
  if (weekday === 0 || weekday === 6) return { ping: false, reason: "weekend" };
  if (minutesOfDay < 8 * 60 + 30 || minutesOfDay >= 16 * 60 + 30) {
    return { ping: false, reason: "outside_market_window" };
  }
  return { ping: true, reason: "market_window" };
}

export async function handleScheduled(event, env, ctx, fetchFn = fetch, now = new Date()) {
  // Keep-warm ping. Probe the cheap liveness route, not /api/health: the rich
  // health endpoint walks the DB, model registry and feed state, so a 2-minute
  // cron hammering it burns the free instance's CPU budget for no benefit.
  const healthUrl = `${BACKEND_ORIGIN}/api/health/live`;
  try {
    const t0 = Date.now();
    const res = await fetchFn(healthUrl, {
      method: "GET",
      headers: {
        "User-Agent": "TradeAI-Cloudflare-Cron-KeepAlive/1.0",
        "Accept": "application/json",
      },
    });
    const edgeLatencyMs = Date.now() - t0;

    // Record automated health & latency probe telemetry into DB (Phase 1 zero-cost telemetry)
    if (ctx && typeof ctx.waitUntil === "function") {
      ctx.waitUntil(
        fetchFn(`${BACKEND_ORIGIN}/api/telemetry/probe`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "User-Agent": "TradeAI-Cloudflare-Cron-Telemetry/1.0",
            ...(env && env.CRON_SECRET ? { "X-Cron-Secret": env.CRON_SECRET } : {}),
          },
          body: JSON.stringify({
            box: "edge",
            status: res && res.ok ? "HEALTHY" : "DEGRADED",
            latency_ms: edgeLatencyMs,
            details: {
              cron_trigger: Boolean(event && event.cron),
              http_status: res ? res.status : 0,
            },
          }),
        }).catch((e) => {
          console.warn("[cron] Edge probe telemetry non-fatal:", e);
        })
      );
    }

    const sidecarDecision = shouldPingSidecars(env, now);

    // Keep-warm ping for Box B (ML Sidecar) if configured and within active sidecar window
    if (env && env.ML_BACKEND_ORIGIN && sidecarDecision.ping) {
      try {
        await fetchFn(`${env.ML_BACKEND_ORIGIN.replace(/\/+$/, "")}/health/live`, {
          method: "GET",
          headers: {
            "User-Agent": "TradeAI-Cloudflare-Cron-KeepAlive/1.0",
            "Accept": "application/json",
          },
        });
      } catch (mlErr) {
        console.warn("[cron] ML sidecar ping non-fatal error:", mlErr);
      }
    }

    // Keep-warm ping for Box C (Market Data Feed) if configured and within active sidecar window
    if (env && env.FEED_BACKEND_ORIGIN && sidecarDecision.ping) {
      try {
        await fetchFn(`${env.FEED_BACKEND_ORIGIN.replace(/\/+$/, "")}/health/live`, {
          method: "GET",
          headers: {
            "User-Agent": "TradeAI-Cloudflare-Cron-KeepAlive/1.0",
            "Accept": "application/json",
          },
        });
      } catch (feedErr) {
        console.warn("[cron] Feed service ping non-fatal error:", feedErr);
      }
    }

    // Trigger single-flight live market refresh on Render backend during market hours
    let refresh = null;
    let radarTick = null;
    if (env && env.CRON_SECRET) {
      const cronUrl = `${BACKEND_ORIGIN}/api/cron/refresh`;
      try {
        const refreshHeaders = {
          "User-Agent": "TradeAI-Cloudflare-Cron-Refresh/1.0",
          "Accept": "application/json",
          "X-Cron-Secret": env.CRON_SECRET,
        };
        const rRes = await fetchFn(cronUrl, {
          method: "POST",
          headers: refreshHeaders,
        });
        refresh = { ok: rRes.ok, status: rRes.status };
      } catch (refErr) {
        console.warn(`[cron] Market refresh trigger to ${cronUrl} non-fatal error:`, refErr);
      }

      const radarTickUrl = `${BACKEND_ORIGIN}/api/cron/session-radar-tick`;
      const rtHeaders = {
        "User-Agent": "TradeAI-Cloudflare-Cron-RadarTick/1.0",
        "Accept": "application/json",
        "X-Cron-Secret": env.CRON_SECRET,
      };
      const maxRadarAttempts = 2;
      for (let attempt = 1; attempt <= maxRadarAttempts; attempt++) {
        try {
          const reqOpts = { method: "POST", headers: rtHeaders };
          if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
            reqOpts.signal = AbortSignal.timeout(25000);
          }
          const rtRes = await fetchFn(radarTickUrl, reqOpts);
          radarTick = { ok: rtRes.ok, status: rtRes.status, attempts: attempt };
          if (rtRes.ok || ![502, 503, 504].includes(rtRes.status) || attempt === maxRadarAttempts) {
            break;
          }
          await new Promise((r) => setTimeout(r, 1500));
        } catch (rtErr) {
          radarTick = { ok: false, status: 0, attempts: attempt, error: String(rtErr?.message || rtErr).slice(0, 120) };
          if (attempt === maxRadarAttempts) {
            console.warn(`[cron] Session Radar tick to ${radarTickUrl} non-fatal error:`, rtErr);
          } else {
            await new Promise((r) => setTimeout(r, 1500));
          }
        }
      }

      // Central Telegram outbox retry drain + health/ML/risk monitors + scheduled daily/weekly summaries.
      const notifTickUrl = `${BACKEND_ORIGIN}/api/cron/notifications-tick`;
      try {
        const nOpts = {
          method: "POST",
          headers: {
            "User-Agent": "TradeAI-Cloudflare-Cron-NotifTick/1.0",
            "Accept": "application/json",
            "X-Cron-Secret": env.CRON_SECRET,
          },
        };
        if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
          nOpts.signal = AbortSignal.timeout(20000);
        }
        await fetchFn(notifTickUrl, nOpts);
      } catch (nErr) {
        console.warn(`[cron] Notifications tick to ${notifTickUrl} non-fatal error:`, nErr);
      }
    } else {
      console.error(
        "[cron] CRON_SECRET is not configured in Worker environment secrets (run: npx wrangler secret put CRON_SECRET). Authenticated cron refresh skipped."
      );
    }

    // Pre-fill the shared edge cache. Skipped when the liveness probe is not OK:
    // an origin that is still booting or already rate-limiting must not receive
    // eight extra requests. Non-fatal - the next tick retries.
    let warm = null;
    const warmDecision = shouldWarmEdgeCache(env, now);
    if (warmDecision.warm) {
      if (res && res.ok) {
        const warmResult = await warmEdgeCache(fetchFn, {
          origin: env && env.PUBLIC_ORIGIN ? env.PUBLIC_ORIGIN : undefined,
        });
        warm = { ...warmResult, reason: warmDecision.reason };
      } else {
        warm = { skipped: "unhealthy_origin", reason: warmDecision.reason };
      }
    }

    const cycle = await dispatchAutonomousCycle(env, fetchFn, now, event?.cron);
    return { ok: res.ok, status: res.status, url: healthUrl, refresh, radarTick, warm, cycle };
  } catch (err) {
    console.error(`[cron] Health ping to ${healthUrl} failed:`, err);
    throw err;
  }
}
