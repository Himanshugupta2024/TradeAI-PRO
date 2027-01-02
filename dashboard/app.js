const _tabLastFetched = {};
let _lastOppsFetchTs = 0;

let _lastCryptoFetchTs = 0;

let _lastMorningFetchTs = 0;

/**



 * TradeAI PRO — Dashboard v3.0



 *



 * Tabs: Overview, Market (Gainers/Losers + Sector Heatmap),



 * Trade Flow (FII/DII), Portfolio, Performance.



 */







const API = (() => {
    if (typeof window === 'undefined') return '';
    if (window.__TRADEAI_CONFIG__ && typeof window.__TRADEAI_CONFIG__.API_BASE_URL === 'string') {
        return window.__TRADEAI_CONFIG__.API_BASE_URL;
    }
    const port = window.location.port;
    if (port === '5500' || port === '3000' || port === '5173') {
        return 'http://127.0.0.1:8000';
    }
    const host = window.location.hostname;
    if (host.endsWith('workers.dev')) {
        return '';
    }
    if (
        host.endsWith('pages.dev') ||
        host.endsWith('vercel.app') ||
        host.includes('tradeai')
    ) {
        return 'https://trading-api-n1wt.onrender.com';
    }
    return '';
})();

// Origin fan-out guard & in-flight deduplication shared by fetchWithTimeout and fetchSafeJSON.
// Caps concurrent /api/* GETs at 4 so page boots and multi-symbol watchlist refreshes
// do not trip Render/Cloudflare per-IP burst rate limits (HTTP 429).
const _inFlightRequests = new Map();
const _apiGate = { active: 0, max: 4, waiters: [] };

function _acquireApiSlot() {
    if (_apiGate.active < _apiGate.max) {
        _apiGate.active += 1;
        return Promise.resolve();
    }
    return new Promise(resolve => _apiGate.waiters.push(resolve));
}

function _releaseApiSlot() {
    const next = _apiGate.waiters.shift();
    if (next) {
        next(); // hand the slot straight to the next waiter, keep the count
    } else {
        _apiGate.active = Math.max(0, _apiGate.active - 1);
    }
}

function _needsApiSlot(url, isGet) {
    if (typeof url === 'string' && (url.includes('/api/health') || url.includes('/health/live'))) return false;
    return isGet && typeof url === 'string' && (url.indexOf('/api/') === 0 || url.includes('/api/'));
}

const _GET_COALESCE_TTL_MS = 3000;
const _MAX_GET_CACHE_ENTRIES = 64;
const _getCoalesceCache = new Map();

function _buildGetCoalesceKey(url, options = {}) {
    let authPart = '';
    const hdrs = options && options.headers;
    if (hdrs) {
        try {
            if (typeof hdrs.get === 'function') {
                authPart = hdrs.get('X-API-Key') || hdrs.get('x-api-key') || hdrs.get('X-Admin-Key') || hdrs.get('x-admin-key') || hdrs.get('Authorization') || '';
            } else {
                authPart = hdrs['X-API-Key'] || hdrs['x-api-key'] || hdrs['X-Admin-Key'] || hdrs['x-admin-key'] || hdrs['Authorization'] || '';
            }
        } catch (_) {}
    }
    return authPart ? `${url}::${authPart}` : String(url);
}

function invalidateGetCoalesceCache(urlPrefix = '') {
    if (!urlPrefix) {
        _getCoalesceCache.clear();
        return;
    }
    for (const key of _getCoalesceCache.keys()) {
        if (key.includes(urlPrefix)) _getCoalesceCache.delete(key);
    }
}

function _raceWithCallerSignal(promise, signal) {
    if (!signal) return promise;
    if (signal.aborted) {
        const abortErr = new Error('The operation was aborted.');
        abortErr.name = 'AbortError';
        return Promise.reject(abortErr);
    }
    return new Promise((resolve, reject) => {
        const onAbort = () => {
            const abortErr = new Error('The operation was aborted.');
            abortErr.name = 'AbortError';
            reject(abortErr);
        };
        signal.addEventListener('abort', onAbort, { once: true });
        promise.then(
            (val) => {
                signal.removeEventListener('abort', onAbort);
                resolve(val);
            },
            (err) => {
                signal.removeEventListener('abort', onAbort);
                reject(err);
            }
        );
    });
}

function _stripCoalesceOptions(options = {}, keepSignal = false) {
    if (!options || typeof options !== 'object') return {};
    const { forceRefresh, isManual, ttlMs, signal, ...rest } = options;
    if (keepSignal && signal) rest.signal = signal;
    return rest;
}

async function _executeFetchWithRetries(url, fetchOpts, timeoutMs, _retries, _backoffMs, isGet, isSafeMethod) {
    const callerSignal = fetchOpts && fetchOpts.signal ? fetchOpts.signal : null;
    const ac = new AbortController();
    let timedOut = false;
    let tid = null;

    const onCallerAbort = () => ac.abort();
    if (callerSignal) {
        if (callerSignal.aborted) {
            const abortErr = new Error('The operation was aborted.');
            abortErr.name = 'AbortError';
            throw abortErr;
        }
        callerSignal.addEventListener('abort', onCallerAbort, { once: true });
    }

    let resp;
    try {
        const useSlot = _needsApiSlot(url, isGet);
        if (useSlot) await _acquireApiSlot();
        try {
            // Start abort timer only after slot acquisition so queued calls don't expire waiting in _apiGate
            tid = setTimeout(() => {
                timedOut = true;
                ac.abort();
            }, timeoutMs);
            resp = await fetch(url, { ...fetchOpts, signal: ac.signal });
        } finally {
            if (tid) clearTimeout(tid);
            if (useSlot) _releaseApiSlot();
        }
        if (callerSignal) callerSignal.removeEventListener('abort', onCallerAbort);
    } catch (err) {
        if (tid) clearTimeout(tid);
        if (callerSignal) callerSignal.removeEventListener('abort', onCallerAbort);

        if (timedOut) {
            const timeoutErr = new Error(`Request timed out after ${Math.round(timeoutMs / 1000)}s`);
            timeoutErr.name = 'TimeoutError';
            throw timeoutErr;
        }
        if (callerSignal && callerSignal.aborted) {
            throw err;
        }

        // Network-level drop (ERR_ABORTED, ERR_CONNECTION_RESET, etc.) → retry
        if (isSafeMethod && _retries > 0) {
            const delay = Math.min(_backoffMs, 20000);
            console.warn(`[fetch] Network error on ${url} — retrying in ${delay / 1000}s (${_retries} left)...`);
            await new Promise(r => setTimeout(r, delay));
            return _executeFetchWithRetries(url, fetchOpts, timeoutMs, _retries - 1, _backoffMs * 2, isGet, isSafeMethod);
        }

        throw err;
    }

    // HTTP-level 503 or 429 → server waking up or edge burst rate-limited, retry with backoff & jitter
    if (isSafeMethod && (resp.status === 503 || resp.status === 429) && _retries > 0) {
        let delay = 1500;
        try {
            const retryAfterHeader = resp.headers && resp.headers.get ? resp.headers.get('retry-after') : null;
            if (retryAfterHeader) {
                const parsedSeconds = parseInt(retryAfterHeader, 10);
                if (!isNaN(parsedSeconds) && parsedSeconds > 0) {
                    delay = Math.min(parsedSeconds * 1000 + Math.floor(Math.random() * 600), 65000);
                }
            } else if (resp.status === 429) {
                // 429 = per-IP burst limit on the origin leg, with a measured
                // cooldown near 60s. A 1.5-3.5s backoff just re-joins the same
                // hot window and adds load, so wait long enough to fall out of it.
                delay = 5000 + Math.floor(Math.random() * 4000);
            } else {
                // 503 cold boot / wakeup
                delay = Math.min(_backoffMs + Math.floor(Math.random() * 1000), 20000);
            }
        } catch (_) {
            delay = 2000;
        }
        console.warn(`[fetch] HTTP ${resp.status} from ${url} — retrying in ${(delay / 1000).toFixed(1)}s (${_retries} retries left)...`);
        await new Promise(r => setTimeout(r, delay));
        return _executeFetchWithRetries(url, fetchOpts, timeoutMs, _retries - 1, _backoffMs * 1.5, isGet, isSafeMethod);
    }

    return resp;
}

/**
 * Shared GET coalescing helper: deduplicates concurrent in-flight GETs (including
 * across 429/503 retries) and serves a short 3s TTL cache for multi-widget / boot
 * bursts. Explicit manual or force-refresh calls bypass both layers.
 */
async function coalescedGetFetch(url, options = {}, timeoutMs = 12000, _retries = 3, _backoffMs = 4000) {
    const forceRefresh = Boolean(options && (options.forceRefresh || options.isManual));
    const ttlMs = (options && typeof options.ttlMs === 'number') ? options.ttlMs : _GET_COALESCE_TTL_MS;
    const cacheKey = _buildGetCoalesceKey(url, options);
    const callerSignal = options && options.signal ? options.signal : null;

    if (!forceRefresh && ttlMs > 0) {
        const cached = _getCoalesceCache.get(cacheKey);
        if (cached) {
            if (Date.now() < cached.expiresAt) {
                return _raceWithCallerSignal(Promise.resolve(cached.response.clone()), callerSignal);
            }
            _getCoalesceCache.delete(cacheKey);
        }
    }

    if (!forceRefresh && _inFlightRequests.has(cacheKey)) {
        return _raceWithCallerSignal(_inFlightRequests.get(cacheKey).then(r => r.clone()), callerSignal);
    }

    if (forceRefresh) {
        _getCoalesceCache.delete(cacheKey);
    }

    const fetchOpts = _stripCoalesceOptions(options, forceRefresh);
    const fetchPromise = _executeFetchWithRetries(url, fetchOpts, timeoutMs, _retries, _backoffMs, true, true)
        .then((resp) => {
            if (resp && resp.ok && ttlMs > 0) {
                if (_getCoalesceCache.size >= _MAX_GET_CACHE_ENTRIES) {
                    const oldestKey = _getCoalesceCache.keys().next().value;
                    if (oldestKey !== undefined) _getCoalesceCache.delete(oldestKey);
                }
                _getCoalesceCache.set(cacheKey, {
                    response: resp.clone(),
                    expiresAt: Date.now() + ttlMs,
                });
            }
            return resp;
        });

    if (!forceRefresh) {
        _inFlightRequests.set(cacheKey, fetchPromise);
        fetchPromise.finally(() => {
            if (_inFlightRequests.get(cacheKey) === fetchPromise) {
                _inFlightRequests.delete(cacheKey);
            }
        }).catch(() => {});
    }

    return _raceWithCallerSignal(fetchPromise.then(r => r.clone()), forceRefresh ? null : callerSignal);
}

// ── Resilient JSON Fetcher with Concurrency Gate, Dedup & Content-Type Safety ──
async function fetchSafeJSON(url, options = {}, timeoutMs = 12000, _retries = 2) {
    try {
        const res = await fetchWithTimeout(url, options, timeoutMs, _retries, 4000);
        const ct = (res.headers.get('content-type') || '').toLowerCase();
        if (!res.ok) {
            let errData = {};
            if (ct.includes('application/json')) {
                try { errData = await res.json(); } catch (_) {}
            }
            return {
                ok: false,
                status: res.status,
                error: errData.error || (res.status === 429 ? 'Rate limit cooling down. Re-syncing shortly...' : `HTTP ${res.status}`),
                detail: errData,
                data: errData
            };
        }
        if (!ct.includes('application/json')) {
            return { ok: false, status: res.status, error: 'Non-JSON response' };
        }
        const data = await res.json();
        return { ok: true, status: res.status, data };
    } catch (err) {
        return {
            ok: false,
            status: 0,
            error: err && err.name === 'TimeoutError' ? 'Timeout' : (err && err.message ? err.message : 'Network error')
        };
    }
}

// Pre-loaded top NSE symbols for 0ms instant client-side search autocomplete
const _STATIC_NSE_SYMBOLS = [
    "RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "SBIN", "BHARTIARTL", "KOTAKBANK",
    "LT", "ITC", "AXISBANK", "HINDUNILVR", "BAJFINANCE", "MARUTI", "TITAN", "WIPRO",
    "TATAMOTORS", "SUNPHARMA", "ULTRACEMCO", "ADANIENT", "ADANIPORTS", "ADANIPOWER", "ADANIGREEN",
    "TATASTEEL", "JSWSTEEL", "HINDALCO", "COALINDIA", "NTPC", "POWERGRID", "ONGC", "BPCL",
    "IOC", "GAIL", "TECHM", "HCLTECH", "DRREDDY", "CIPLA", "DIVISLAB", "APOLLOHOSP",
    "ASIANPAINT", "NESTLEIND", "BRITANNIA", "DABUR", "GODREJCP", "PIDILITIND", "BERGEPAINT",
    "HAVELLS", "VOLTAS", "SIEMENS", "ABB", "BHEL", "M&M", "EICHERMOT", "HEROMOTOCO",
    "BAJAJ-AUTO", "TVSMOTOR", "INDUSINDBK", "BANDHANBNK", "PNB", "BANKBARODA", "IDFCFIRSTB",
    "SBILIFE", "HDFCLIFE", "ICICIGI", "BAJAJFINSV", "CHOLAFIN", "SHRIRAMFIN", "MUTHOOTFIN",
    "HAL", "BEL", "IRCTC", "NYKAA", "OLAELEC", "POLICYBZR", "DELHIVERY", "TATAPOWER",
    "TATAELXSI", "PERSISTENT", "LTIM", "MPHASIS", "COFORGE", "VEDL", "JINDALSTEL", "SAIL",
    "NMDC", "DLF", "GODREJPROP", "OBEROIRLTY", "PRESTIGE", "INDIGO", "TRENT", "DMART",
    "PAGEIND", "DIXON", "POLYCAB", "KALYANKJIL", "CUPID", "PRECWIRE", "PREMIERENE",
    "WELSPUNIND", "WELSPUNLIV", "RAILVIKAS", "IRFC", "MAZDOCK", "COCHINSHIP", "NATIONALUM",
    "JINDALSAW", "MOLDTKPAC", "TIINDIA", "GRINDWELL", "ELECON", "DYNAMATECH", "GMDCLTD",
    "RITES", "HGINFRA", "CAPLIPOINT"
];

// Pre-loaded top crypto pairs for 0ms instant client-side search autocomplete
const _STATIC_CRYPTO_SYMBOLS = [
    { symbol: "BTC/USDT", ticker: "BTC/USDT", base: "BTC", type: "CRYPTO" },
    { symbol: "ETH/USDT", ticker: "ETH/USDT", base: "ETH", type: "CRYPTO" },
    { symbol: "SOL/USDT", ticker: "SOL/USDT", base: "SOL", type: "CRYPTO" },
    { symbol: "BNB/USDT", ticker: "BNB/USDT", base: "BNB", type: "CRYPTO" },
    { symbol: "XRP/USDT", ticker: "XRP/USDT", base: "XRP", type: "CRYPTO" },
    { symbol: "DOGE/USDT", ticker: "DOGE/USDT", base: "DOGE", type: "CRYPTO" },
    { symbol: "ADA/USDT", ticker: "ADA/USDT", base: "ADA", type: "CRYPTO" },
    { symbol: "AVAX/USDT", ticker: "AVAX/USDT", base: "AVAX", type: "CRYPTO" },
    { symbol: "SUI/USDT", ticker: "SUI/USDT", base: "SUI", type: "CRYPTO" },
    { symbol: "NEAR/USDT", ticker: "NEAR/USDT", base: "NEAR", type: "CRYPTO" },
    { symbol: "LINK/USDT", ticker: "LINK/USDT", base: "LINK", type: "CRYPTO" },
    { symbol: "DOT/USDT", ticker: "DOT/USDT", base: "DOT", type: "CRYPTO" },
    { symbol: "LTC/USDT", ticker: "LTC/USDT", base: "LTC", type: "CRYPTO" },
    { symbol: "SHIB/USDT", ticker: "SHIB/USDT", base: "SHIB", type: "CRYPTO" },
    { symbol: "PEPE/USDT", ticker: "PEPE/USDT", base: "PEPE", type: "CRYPTO" },
    { symbol: "WIF/USDT", ticker: "WIF/USDT", base: "WIF", type: "CRYPTO" },
    { symbol: "BONK/USDT", ticker: "BONK/USDT", base: "BONK", type: "CRYPTO" },
    { symbol: "FLOKI/USDT", ticker: "FLOKI/USDT", base: "FLOKI", type: "CRYPTO" },
    { symbol: "RENDER/USDT", ticker: "RENDER/USDT", base: "RENDER", type: "CRYPTO" },
    { symbol: "INJ/USDT", ticker: "INJ/USDT", base: "INJ", type: "CRYPTO" },
    { symbol: "FET/USDT", ticker: "FET/USDT", base: "FET", type: "CRYPTO" },
    { symbol: "TON/USDT", ticker: "TON/USDT", base: "TON", type: "CRYPTO" },
    { symbol: "APT/USDT", ticker: "APT/USDT", base: "APT", type: "CRYPTO" },
    { symbol: "UNI/USDT", ticker: "UNI/USDT", base: "UNI", type: "CRYPTO" },
    { symbol: "AAVE/USDT", ticker: "AAVE/USDT", base: "AAVE", type: "CRYPTO" }
];

// ── TradeAI-PRO Currency & Market Display Helpers ──────────────────────────
function _symCurr(sym) {
    if (!sym) return '₹';
    const s = String(sym).toUpperCase();
    if (s.includes('/INR') || s.endsWith('INR')) return '₹';
    if (s.includes('/USDT') || s.includes('/USD') || s.endsWith('USDT') || s.endsWith('USD')) return '$';
    if (s.includes('/JPY')) return '¥';
    if (s.includes('/EUR')) return '€';
    if (s.includes('/GBP')) return '£';
    if (s.includes('/CAD')) return 'C$';
    if (s.includes('/')) return '';
    return '₹';
}

function _fmtMoney(v, sym = '₹') {
    if (v == null || isNaN(v)) return '—';
    const num = Number(v);
    const sign = num < 0 ? '-' : '';
    return `${sign}${sym}${Math.abs(num).toLocaleString('en-IN', { maximumFractionDigits: 0 })}`;
}

function _fmtSignedMoney(v, sym = '₹') {
    if (v == null || isNaN(v)) return '—';
    const num = Number(v);
    const sign = num < 0 ? '-' : (num > 0 ? '+' : '');
    return `${sign}${sym}${Math.abs(num).toLocaleString('en-IN', { maximumFractionDigits: 0 })}`;
}

function _fmtDuration(entryTime, exitTime) {
    if (!entryTime || !exitTime) return '—';
    try {
        const start = new Date(entryTime).getTime();
        const end = new Date(exitTime).getTime();
        if (isNaN(start) || isNaN(end) || end < start) return '—';
        const diffSecs = Math.floor((end - start) / 1000);
        if (diffSecs < 60) return `${diffSecs}s`;
        const diffMins = Math.floor(diffSecs / 60);
        if (diffMins < 60) return `${diffMins}m`;
        const diffHours = Math.floor(diffMins / 60);
        const remMins = diffMins % 60;
        if (diffHours < 24) return remMins > 0 ? `${diffHours}h ${remMins}m` : `${diffHours}h`;
        const diffDays = Math.floor(diffHours / 24);
        const remHours = diffHours % 24;
        return remHours > 0 ? `${diffDays}d ${remHours}h` : `${diffDays}d`;
    } catch {
        return '—';
    }
}









// ── State ───────────────────────────────────────────────







let currentTab = 'overview';



let allSignals = [];



let marketDataCache = {};
let _lastOpenTrades = [];
let _lastMacroData = null;
let _lastMacroFetchTs = 0;



let priceWs = null;



let wsReconnectTimer = null;



let _wsReconnectBackoffMs = 4000;



let currentModalSymbol = null;



let currentModalInterval = '5m';



let _modalRefreshTimer = null;



let _refreshTimer = null;



let _isRefreshing = false;



let _lastSignalsSignature = '';



let _showSkipSignals = false;



let _signalTypeFilter = 'all';



let _signalSortMode = 'qs_desc';



const REFRESH_INTERVAL_MS = 60000;







// ── Cockpit & section-level state ───────────────────────



let _cockpitFilter = 'all';       // active risk-aware filter



let _lastCockpitData = null;      // latest /api/overview/intelligence payload



let _lastStatsData = null;        // last good stats snapshot



let _lastDashboardData = null;    // last good dashboard snapshot



let _lastOppsData = null;         // last good opportunities snapshot

let _unpricedPositions = 0;       // open paper trades valued at entry price

function _applyUnpricedMtm() {
    const uEl = document.getElementById('statUnrealizedPnl');
    if (!uEl) return;
    if (_unpricedPositions > 0) {
        uEl.textContent = 'MTM: —';
        uEl.title = _unpricedPositions + ' open position(s) valued at entry price — live quotes unavailable';
        uEl.style.color = 'var(--text-muted, #8b949e)';
    }
}







// ── Phase 6: Crypto mini-panel state ──────────────────────



let _lastCryptoIntelData = null;  // latest /api/crypto/intelligence payload







// ── Phase 4: Watchlist + Alerts + Smart Refresh ──────────



let _watchlist = (() => {
    try {
        const stored = localStorage.getItem('tradeai_watchlist');
        if (stored) {
            const arr = JSON.parse(stored);
            if (Array.isArray(arr) && arr.length > 0) return new Set(arr);
        }
    } catch (_) {}
    return new Set(['RELIANCE', 'HDFCBANK', 'TCS', 'INFY', 'VEDL']);
})();



let _alertThresholds = JSON.parse(localStorage.getItem('tradeai_alerts') || '{}'); // {symbol: {qs, conf}}



let _lastAlertFired = {};         // symbol → last fired timestamp (prevent spam)



let _morningScanData = null;      // cached morning scan



let _smartRefreshInterval = REFRESH_INTERVAL_MS;  // adapts based on market session







const escapeHtml = (s) => _escHtml(s);

function _escHtml(s) {



    return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');



}







function _readSessionAdminKey() {
    try {
        // Purge any legacy plaintext localStorage keys whenever reading auth state.
        if (typeof localStorage !== 'undefined') {
            localStorage.removeItem('tradeai_admin_key');
            localStorage.removeItem('admin_api_key');
        }
    } catch (_) {}
    try {
        if (typeof sessionStorage === 'undefined') return '';
        const k = (
            sessionStorage.getItem('tradeai_admin_key')
            || sessionStorage.getItem('tradeai_pd_admin_key')
            || sessionStorage.getItem('admin_api_key')
            || ''
        ).trim();
        return k;
    } catch (_) {
        return '';
    }
}

function _saveSessionAdminKey(rawKey) {
    const clean = String(rawKey || '').trim();
    try {
        if (typeof localStorage !== 'undefined') {
            localStorage.removeItem('tradeai_admin_key');
            localStorage.removeItem('admin_api_key');
        }
    } catch (_) {}
    try {
        if (typeof sessionStorage === 'undefined') return;
        if (clean) {
            sessionStorage.setItem('tradeai_admin_key', clean);
            sessionStorage.setItem('tradeai_pd_admin_key', clean);
        } else {
            sessionStorage.removeItem('tradeai_admin_key');
            sessionStorage.removeItem('tradeai_pd_admin_key');
            sessionStorage.removeItem('admin_api_key');
        }
    } catch (_) {}
}

function _promptAdminKeyWithRetry(retryFn, reasonMsg) {
    if (window.PaperDesk && typeof window.PaperDesk.promptAdminKey === 'function') {
        window.PaperDesk.promptAdminKey(retryFn);
        if (typeof showToast === 'function' && reasonMsg) showToast(reasonMsg, 'warning');
        return true;
    }
    const key = prompt(reasonMsg || 'Operator Admin Key required (stored in sessionStorage only):');
    if (key && key.trim()) {
        _saveSessionAdminKey(key);
        if (typeof retryFn === 'function') void retryFn();
        return true;
    }
    return false;
}

function _hasAdminKey() {
    return Boolean(_readSessionAdminKey());
}

function _parseUtcIso(raw) {
    if (raw === null || raw === undefined || raw === '') return null;
    if (typeof raw === 'number' && Number.isFinite(raw)) {
        const dtNum = new Date(raw);
        return isNaN(dtNum.getTime()) ? null : dtNum;
    }
    const s = String(raw).trim();
    if (!s) return null;
    if (/^\d{10,13}$/.test(s)) {
        const ms = s.length <= 10 ? Number(s) * 1000 : Number(s);
        const dtEpoch = new Date(ms);
        return isNaN(dtEpoch.getTime()) ? null : dtEpoch;
    }
    // Normalize space-separated SQL/ISO timestamps ("YYYY-MM-DD HH:MM:SS") before UTC check.
    const iso = s.replace(/^(\d{4}-\d{2}-\d{2})\s+/, '$1T');
    // Server UTC naive timestamps lack a trailing offset; append 'Z' so browser displays IST accurately.
    // Strings already carrying Z or ±HH:MM/±HHMM keep their exact offset (prevents +5h30m double-IST shifts).
    const normalized = (/[zZ]$|[+\-]\d{2}:?\d{2}$/.test(iso)) ? iso : `${iso}Z`;
    const dt = new Date(normalized);
    return isNaN(dt.getTime()) ? new Date(s) : dt;
}

function _getAuthHeaders(customHeaders = {}) {
    const headers = { 'Content-Type': 'application/json', ...customHeaders };
    const key = _readSessionAdminKey();
    if (key) {
        headers['X-Admin-Key'] = key;
    }
    return headers;
}

function _handleAuthChallenge(status) {
    if (status === 401 || status === 403) {
        if (status === 403) _saveSessionAdminKey('');
        const key = prompt('Admin API authentication required (sessionStorage only). Please enter your ADMIN_API_KEY:');
        if (key && key.trim()) {
            _saveSessionAdminKey(key);
            if (typeof showToast === 'function') {
                showToast('Admin API key saved for this tab. Please retry your action.', 'info');
            }
            return true;
        }



    }



    return false;



}







const _activeTradeSubmissions = new Set();











// ── Init ────────────────────────────────────────────────







function hydrateFromLocalStorageCache() {



    try {



        const rawAi = localStorage.getItem('tradeai_ai_engine_v2');
        if (rawAi) {
            try {
                const ai = JSON.parse(rawAi);
                if (typeof applyAiBadgeState === 'function') applyAiBadgeState(ai);
            } catch (_) {}
        }
        const raw = localStorage.getItem('tradeai_cached_signals_v1');
        if (!raw) return;
        const cached = JSON.parse(raw);
        const cacheAgeMs = cached.updated_at ? (Date.now() - new Date(cached.updated_at).getTime()) : Infinity;
        if (isNaN(cacheAgeMs) || cacheAgeMs > 24 * 60 * 60 * 1000) {
            console.debug('[Hydrate] Local cache is stale (>24h). Discarding.');
            localStorage.removeItem('tradeai_cached_signals_v1');
            return;
        }



        if (Array.isArray(cached.signals) && cached.signals.length > 0) {



            allSignals = cached.signals;



            _lastSignalsSignature = getSignalsSignature(allSignals);



            if (_cockpitFilter !== 'all') {



                applyCockpitFilter();



            } else {



                renderSignals(allSignals);



            }



            updateSummary(allSignals);



            const loader = document.getElementById('loadingState');



            if (loader) loader.classList.add('hidden');



            if (cached.stats) {



                _lastStatsData = cached.stats;



                updateStatsStrip(_lastStatsData);



            }



            if (cached.updated_at) {



                const updated = new Date(cached.updated_at);



                if (!isNaN(updated.getTime())) {



                    const el = document.getElementById('lastUpdated');



                    if (el) el.textContent = updated.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: true });



                }



            }



            console.debug(`[Hydrate] Loaded ${allSignals.length} signals instantly from local cache.`);



        }



    
        const rawCockpit = localStorage.getItem('tradeai_cached_cockpit_v1');
        if (rawCockpit) {
            try {
                const cachedCockpit = JSON.parse(rawCockpit);
                if (cachedCockpit && !cachedCockpit.error) {
                    _lastCockpitData = cachedCockpit;
                    renderCockpit(cachedCockpit);
                }
            } catch (_) {}
        }
    } catch (e) {



        console.debug('[Hydrate] Local cache hydration skipped:', e);



    }



}







document.addEventListener('DOMContentLoaded', () => {
    updateWatchlistBadge();



    initTheme();



    initTabs();



    initSidebarCollapse();



    initSignalControls();



    initCockpitFilters();



    initPhase5Cockpit();



    updateMarketSessionBanner();
    fetchMarketControlStatus();
    fetchMarketFocusConfig();

    initModal();



    initBmcModal();



    startClock();



    hydrateFromLocalStorageCache();
    hydrateAutonomousFromStorage();
    updateAiModelHealthBadge();

    loadOverviewFast();
    // Stagger peripheral requests across 300-2500ms to stay within Render free-tier concurrent connection caps
    setTimeout(() => loadAutonomousFeed(), 300);
    setTimeout(() => loadAllData({ background: false }), 800);
    if (typeof currentTab !== 'undefined' && currentTab === 'portfolio') {
        setTimeout(() => loadPortfolio(), 1400);
    }
    setTimeout(() => updateAiModelHealthBadge(), 1800);
    setInterval(() => { if (!document.hidden) updateAiModelHealthBadge(); }, 30000);
    setTimeout(() => loadNsePredictionTab({ auto: true }), 2000);
    setInterval(() => { if (!document.hidden && currentTab === 'overview') loadNsePredictionTab({ auto: true }); }, 60000);
    setInterval(() => { if (!document.hidden) { fetchMarketFocusConfig(); } }, 90000);
    setTimeout(() => connectPriceWebSocket(), 2400);

    startBackgroundRefresh();



    const refreshBtn = document.getElementById('manualRefreshBtn');



    if (refreshBtn) {



        refreshBtn.addEventListener('click', triggerManualRefresh);



    }



});







async function triggerManualRefresh() {



    const btn = document.getElementById('manualRefreshBtn');



    if (btn) {



        btn.disabled = true;



        btn.textContent = 'Refreshing...';



    }



    try {



        await fetchWithTimeout(`${API}/api/refresh`, { method: 'POST', headers: _getAuthHeaders() }, 30000);



    } catch (err) {



        console.warn('Manual backend refresh failed:', err);



    } finally {



        await loadAllData({ background: false, forceRefresh: true });



        if (btn) {



            btn.disabled = false;



            btn.textContent = '↻ Refresh';



        }



    }



}







function getSignalsSignature(signals) {



    if (!Array.isArray(signals) || signals.length === 0) return '';



    return signals



        .map(s => [



            s.symbol,



            s.signal,



            s.close,



            s.timestamp,



            s.quality_score,



            s.confidence,



            s.regime,



        ].join('|'))



        .join('||');



}







function startBackgroundRefresh() {



    if (_refreshTimer) clearTimeout(_refreshTimer);







    const tick = async () => {



        if (!document.hidden && !_isRefreshing) {



            await loadAllData({ background: true });



        }



        // Smart refresh schedules next tick via _scheduleSmartRefresh inside loadAllData



        // Fallback: if loadAllData didn't schedule (e.g. was skipped), schedule here



        if (!_refreshTimer) {



            _refreshTimer = setTimeout(tick, _smartRefreshInterval);



        }



    };







    _refreshTimer = setTimeout(tick, _smartRefreshInterval);



}







/** Phase 4: Adaptive polling - fast 6s during initial warmup if 0 signals, 30s during active market hours, 90s outside. */



// Warm-up storm guard. "Warming up" used to mean simply "no signals loaded yet",
// which is indistinguishable from a symbol set that legitimately has no qualifying
// setup - so the dashboard could sit in the 6s retry cadence forever, issuing a
// full ~17-endpoint refresh every tick. On a 0.1-CPU Render instance that steady
// stream is what pushes the 5s health check past its timeout. Fast retries are now
// capped, after which the normal 30s (market open) / 120s (closed) cadence applies.
const _WARMUP_MAX_ATTEMPTS = 5;
let _warmupAttempts = 0;

function _scheduleSmartRefresh() {



    if (_refreshTimer) clearTimeout(_refreshTimer);



    const signalsEmpty = !Array.isArray(allSignals) || allSignals.length === 0;

    if (signalsEmpty) { _warmupAttempts += 1; } else { _warmupAttempts = 0; }

    const isWarmingUp = signalsEmpty && _warmupAttempts <= _WARMUP_MAX_ATTEMPTS;



    const now = new Date();

    const utcMinutes = now.getUTCHours() * 60 + now.getUTCMinutes();

    const istMinutes = (utcMinutes + 330) % (24 * 60);

    const istDayOffset = Math.floor((utcMinutes + 330) / (24 * 60));

    const istDay = (now.getUTCDay() + istDayOffset) % 7;



    // NSE: 09:15-15:30 IST

    const inMarketHours = istMinutes >= (9 * 60 + 15) && istMinutes <= (15 * 60 + 35);

    const isWeekday = istDay >= 1 && istDay <= 5;

    const isActive = inMarketHours && isWeekday;



    _smartRefreshInterval = isWarmingUp ? 6000 : (isActive ? 30000 : 120000);



    // Update the UI label

    const label = document.querySelector('.auto-refresh-label');

    if (label) {

        label.textContent = isWarmingUp

            ? 'Warming up cache (6s retry)...'

            : `Auto-refresh ${isActive ? '30s' : '120s'}${isActive ? ' (market open)' : ' (market closed)'}`;

    }







    _refreshTimer = setTimeout(async () => {



        _refreshTimer = null;



        if (!document.hidden && !_isRefreshing) {



            await loadAllData({ background: true });



        } else {



            _scheduleSmartRefresh();



        }



    }, _smartRefreshInterval);



}







document.addEventListener('visibilitychange', () => {



    // When user comes back to tab, do one immediate silent refresh.



    if (!document.hidden && !_isRefreshing) {

        loadAllData({ background: true });

    }

    if (!document.hidden && (!priceWs || priceWs.readyState !== WebSocket.OPEN)) {

        connectPriceWebSocket();

    }



});

window.addEventListener('beforeunload', () => {
    if (priceWs && priceWs.readyState < 2) {
        priceWs.onclose = null;
        priceWs.close();
    }
});











// ── WebSocket for Real-Time Prices ──────────────────────







function connectPriceWebSocket() {

    // Pause reconnect while tab is hidden
    if (document.hidden) return;

    // Only skip when the socket is actually open — treating CONNECTING as "busy"



    // prevented new attempts and left tabs stuck when the handshake never completed



    // (common on cold Render free-tier instances behind a proxy).



    if (priceWs && priceWs.readyState === WebSocket.OPEN) return;







    if (wsReconnectTimer) {



        clearTimeout(wsReconnectTimer);



        wsReconnectTimer = null;



    }







    if (priceWs) {



        try {



            priceWs.onopen = null;



            priceWs.onmessage = null;



            priceWs.onerror = null;



            priceWs.onclose = null;



            if (priceWs.readyState === WebSocket.CONNECTING || priceWs.readyState === WebSocket.OPEN) {



                priceWs.close();



            }



        } catch (e) {



            /* ignore */



        }



        priceWs = null;



    }







    const wsProto = location.protocol === 'https:' ? 'wss:' : 'ws:';



    let wsUrl = `${wsProto}//${location.host}/ws/prices`;
    if (window.__TRADEAI_CONFIG__ && window.__TRADEAI_CONFIG__.WS_URL) {
        wsUrl = window.__TRADEAI_CONFIG__.WS_URL;
    } else if (API && API.startsWith('http')) {
        try {
            const parsed = new URL(API);
            const resolvedHost = parsed.host;
            const resolvedProto = parsed.protocol === 'https:' ? 'wss:' : 'ws:';
            wsUrl = `${resolvedProto}//${resolvedHost}/ws/prices`;
        } catch (e) {
            console.warn('[WS] Could not parse API for WebSocket URL:', e);
        }
    }







    try {



        priceWs = new WebSocket(wsUrl);







        priceWs.onopen = () => {



            console.log('[WS] Connected to price stream');



            _wsReconnectBackoffMs = 4000;



            updateWsIndicator(true);



            if (wsReconnectTimer) {



                clearTimeout(wsReconnectTimer);



                wsReconnectTimer = null;



            }



        };







        priceWs.onmessage = (event) => {



            try {



                const data = JSON.parse(event.data);



                if (data.prices) {



                    updateLivePrices(data.prices);



                }



                if (data.market_mood) {
                    updateMarketMood(data.market_mood);
                    if (typeof updateMoodStripUI === 'function') {
                        updateMoodStripUI(data.market_mood);
                    }
                }



                if (data.timestamp) {



                    document.getElementById('lastUpdated').textContent =



                        new Date(data.timestamp).toLocaleTimeString('en-IN', {



                            hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: true,



                        });



                }



                // Live stats strip refresh from WebSocket (avoids extra /api/stats poll)



                if (data.stats) {



                    updateStatsStrip(data.stats);



                }



                // Live feed health badge update from WebSocket



                if (data.feed_status) {



                    _updateFeedStatusFromWs(data.feed_status);



                }



            } catch (e) {



                console.warn('[WS] Failed to parse message:', e);



            }



        };







        priceWs.onclose = () => {



            const delay = Math.min(



                30000,



                Math.round(_wsReconnectBackoffMs + Math.random() * 1500),



            );



            _wsReconnectBackoffMs = Math.min(30000, _wsReconnectBackoffMs * 1.6);



            console.log(`[WS] Disconnected — reconnecting in ${Math.round(delay / 1000)}s...`);



            updateWsIndicator(false);



            priceWs = null;

            if (!document.hidden) {
                wsReconnectTimer = setTimeout(connectPriceWebSocket, delay);
            }



        };







        priceWs.onerror = (err) => {



            console.debug('[WS] Live price stream unavailable, utilizing HTTP polling');



            updateWsIndicator(false);



        };



    } catch (e) {



        console.debug('[WS] Socket initiation deferred:', e);



        const delay = Math.min(30000, Math.round(_wsReconnectBackoffMs + Math.random() * 2000));



        wsReconnectTimer = setTimeout(connectPriceWebSocket, delay);



    }



}







let _wsConnected = false;







function updateWsIndicator(connected) {



    _wsConnected = Boolean(connected);



    const dot = document.getElementById('refreshDot');



    if (dot) {



        dot.title = connected ? 'Live WebSocket Connected' : 'Polling / Reconnecting';



        dot.style.background = connected ? 'var(--green)' : '#f59e0b';



    }



    if (typeof updateDynamicMarketStatus === 'function') {



        updateDynamicMarketStatus();



    }



}







let _currentFeedStatus = null;

function _updateFeedStatusFromWs(feedStatus) {
    if (!feedStatus) return;
    if (typeof feedStatus === 'string') {
        feedStatus = { state: feedStatus };
    }
    _currentFeedStatus = { ...(_currentFeedStatus || {}), ...feedStatus };

    if (_lastCockpitData) {
        if (!_lastCockpitData.market_guardrails) _lastCockpitData.market_guardrails = {};
        const prev = _lastCockpitData.market_guardrails.feed_status || {};
        _lastCockpitData.market_guardrails.feed_status = { ...prev, ...feedStatus };
    }

    _renderFeedStalenessBanner(_lastCockpitData && _lastCockpitData.market_guardrails);

    if (typeof updateMarketSessionBadge === 'function') {
        updateMarketSessionBadge();
    }

    const dataFeedBadgeEl = document.getElementById("idDataFeedBadge");
    const feedKpiEl = document.getElementById("idKpiFeed");
    const isLiveWs = Boolean(
        _currentFeedStatus && (
            _currentFeedStatus.state === 'LIVE' ||
            _currentFeedStatus.quote_state === 'LIVE' ||
            _currentFeedStatus.source === 'LIVE_TV' ||
            _currentFeedStatus.source === 'LIVE_NSE' ||
            _currentFeedStatus.source === 'SHOONYA' ||
            _currentFeedStatus.source === 'SHOONYA_LIVE' ||
            String(_currentFeedStatus.source || '').toUpperCase().includes('SHOONYA') ||
            _currentFeedStatus.data_delay_minutes === 0
        )
    );
    if (dataFeedBadgeEl) {
        if (isLiveWs) {
            dataFeedBadgeEl.textContent = "LIVE NSE (REALTIME)";
            dataFeedBadgeEl.style.color = "#10b981";
            dataFeedBadgeEl.style.borderColor = "rgba(16,185,129,0.35)";
            dataFeedBadgeEl.style.background = "rgba(16,185,129,0.12)";
        } else {
            dataFeedBadgeEl.textContent = "15M DELAYED (NSE)";
            dataFeedBadgeEl.style.color = "#60a5fa";
            dataFeedBadgeEl.style.borderColor = "rgba(59,130,246,0.3)";
            dataFeedBadgeEl.style.background = "rgba(59,130,246,0.12)";
        }
    }
    if (feedKpiEl) {
        if (isLiveWs) {
            feedKpiEl.textContent = "LIVE NSE (REALTIME)";
            feedKpiEl.style.color = "#10b981";
        } else {
            feedKpiEl.textContent = "15M DELAYED (NSE)";
            feedKpiEl.style.color = "#38bdf8";
        }
    }







    // Update the guardrails tile feed row if cockpit data is loaded



    if (!_lastCockpitData) return;



    const inner = document.getElementById('cockpitGuardrailsInner');



    if (!inner) return;



    // Patch only the feed row to avoid full re-render



    const state = feedStatus.state || 'UNKNOWN';



    const age = feedStatus.age_seconds != null ? ` (${feedStatus.age_seconds}s ago)` : '';



    const color = (state === 'LIVE' || state === 'CURRENT')
        ? 'var(--green)'
        : (state === 'EOD' || state === 'CLOSED' || state === 'STANDBY')
            ? '#22d3ee'
            : (state === 'DELAYED' ? '#f59e0b' : 'var(--red)');



    const rows = inner.querySelectorAll('.guardrail-row');



    rows.forEach(row => {



        const key = row.querySelector('.guardrail-key');



        if (key && key.textContent === 'Feed') {



            const val = row.querySelector('.guardrail-val');



            if (val) {



                val.textContent = `${state}${age}`;



                val.style.color = color;



            }



        }



    });



}







function updateLivePrices(prices) {



    // prices[symbol] is an object: {close, high, low, rsi, signal, regime}



    // (WebSocket sends full tick object, not a bare number)



    document.querySelectorAll('.signal-card').forEach(card => {



        const symEl = card.querySelector('.signal-symbol');



        if (!symEl) return;



        const symbol = symEl.textContent.trim();



        const tick = prices[symbol];



        if (tick == null) return;







        // Extract numeric price from tick object (or use directly if already a number)



        const newPrice = typeof tick === 'object' ? (tick.close ?? tick.price ?? tick.ltp) : tick;



        if (newPrice == null || isNaN(newPrice)) return;







        const priceEl = card.querySelector('.signal-price');



        if (priceEl) {



            const oldPrice = parseFloat(priceEl.dataset.price || 0);



            const curr = _symCurr(symbol);



            priceEl.textContent = `${curr}${Number(newPrice).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;



            priceEl.dataset.price = newPrice;







            // Flash green/red on change



            if (oldPrice && newPrice !== oldPrice) {



                priceEl.classList.remove('flash-green', 'flash-red');



                void priceEl.offsetWidth;



                priceEl.classList.add(newPrice > oldPrice ? 'flash-green' : 'flash-red');



            }



        }







        // Also update regime badge if the tick includes a new regime



        if (typeof tick === 'object' && tick.regime) {



            const regimeBadge = card.querySelector('.regime-badge');



            if (regimeBadge) {



                const r = String(tick.regime).toLowerCase().replace(' ', '_');



                regimeBadge.className = `regime-badge regime-${r}`;



                regimeBadge.textContent = String(tick.regime).replace('_', ' ');



            }



        }



    });







    // Update portfolio open positions with live prices



    updateOverviewActiveTradesPrices(prices);
    if (currentTab === 'portfolio') {



        updatePortfolioPrices(prices);



    }







    // Cache numeric close prices for chart/modal use



    for (const [sym, tick] of Object.entries(prices)) {



        marketDataCache[sym] = typeof tick === 'object' ? tick : { close: tick };



    }
    updateMoodStripFromCache();



}







function updatePortfolioPrices(prices) {



    document.querySelectorAll('#openPositions tr').forEach(row => {



        const symCell = row.querySelector('td:first-child');



        if (!symCell) return;



        const symbol = symCell.textContent.trim();



        const tick = prices[symbol];



        if (tick == null) return;



        const price = typeof tick === 'object' ? (tick.close ?? tick.price) : tick;



        if (price == null || isNaN(price)) return;



        const currentPriceCell = row.querySelector('td:nth-child(4)');



        if (currentPriceCell) {



            currentPriceCell.textContent = Number(price).toFixed(2);



        }



    });



}











// ── Theme Toggle ────────────────────────────────────────







function initTheme() {



    const saved = localStorage.getItem('theme');



    const prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;



    const initial = saved || 'dark';



    document.documentElement.setAttribute('data-theme', initial);



    updateThemeIcon(initial);







    const toggle = document.getElementById('themeToggle');



    if (!toggle) return;







    toggle.addEventListener('click', () => {



        const current = document.documentElement.getAttribute('data-theme');



        const next = current === 'dark' ? 'light' : 'dark';



        document.documentElement.setAttribute('data-theme', next);



        localStorage.setItem('theme', next);



        updateThemeIcon(next);



    });



}







function updateThemeIcon(theme) {



    const icon = document.getElementById('themeIcon');



    if (icon) {



        icon.textContent = theme === 'dark' ? '🌙' : '☀️';



    }



}











// ── Tab Navigation & Sidebar ────────────────────────────







function initSidebarCollapse() {



    const btn = document.getElementById('sidebarCollapseBtn');



    const sidebar = document.getElementById('sidebar');



    const appMain = document.getElementById('appMain');



    const icon = document.getElementById('sidebarCollapseIcon');



    if (!btn || !sidebar || !appMain) return;







    const isCollapsed = localStorage.getItem('tradeai_sidebar_collapsed') === 'true';



    if (isCollapsed) {



        sidebar.classList.add('collapsed');



        appMain.classList.add('sidebar-collapsed');



        if (icon) icon.innerHTML = '<polyline points="9 18 15 12 9 6"></polyline>';



    }







    btn.addEventListener('click', () => {



        const collapsed = sidebar.classList.toggle('collapsed');



        appMain.classList.toggle('sidebar-collapsed', collapsed);



        localStorage.setItem('tradeai_sidebar_collapsed', collapsed ? 'true' : 'false');



        if (icon) {



            icon.innerHTML = collapsed



                ? '<polyline points="9 18 15 12 9 6"></polyline>'



                : '<polyline points="15 18 9 12 15 6"></polyline>';



        }



    });



}







function initTabs() {



    document.querySelectorAll('.tab-btn').forEach(btn => {



        btn.addEventListener('click', () => {



            const tab = btn.dataset.tab;



            switchTab(tab);



        });



    });



}







function isOffHoursCryptoWindow() {
    try {
        const istStr = new Date().toLocaleString('en-US', { timeZone: 'Asia/Kolkata', hour12: false });
        const istDate = new Date(istStr);
        const day = istDate.getDay();
        const hour = istDate.getHours();
        const minute = istDate.getMinutes();
        if (day === 0 || day === 6) return true;
        if (hour >= 18 || hour < 8 || (hour === 8 && minute < 45)) return true;
        return false;
    } catch (_) {
        const h = new Date().getHours();
        return h >= 18 || h < 9;
    }
}

function switchTab(tab) {



    currentTab = tab;

    // Reset main scroll container so new tabs never appear scrolled under fixed topbar on mobile
    const appMainEl = document.querySelector('.app-main');
    if (appMainEl) {
        appMainEl.scrollTop = 0;
        appMainEl.scrollLeft = 0;
    }
    if (typeof window !== 'undefined' && window.scrollTo) {
        window.scrollTo(0, 0);
    }







    // Update buttons



    document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));



    const tabBtn = document.querySelector(`[data-tab="${tab}"]`);



    if (tabBtn) tabBtn.classList.add('active');







    // Update content



    document.querySelectorAll('.tab-content').forEach(c => c.classList.remove('active'));



    const panel = document.getElementById(`${tab}Tab`);



    if (!panel) {



        console.warn(`[switchTab] Missing tab panel #${tab}Tab — check dashboard HTML`);



        return;



    }



    panel.classList.add('active');
    if (tab === 'forex') {
        const isNight = isOffHoursCryptoWindow();
        panel.classList.toggle('night-theme-gold', isNight);
        const b = document.getElementById('forexNightBadge');
        if (b) b.style.display = isNight ? 'inline-flex' : 'none';
    }







    // Load tab-specific data



    if (typeof window.PaperDesk === 'object' && window.PaperDesk.setActive) {
        window.PaperDesk.setActive(tab === 'portfolio');
    }
    const _now = Date.now();
    if (!_tabLastFetched[tab] || (_now - _tabLastFetched[tab] > 10000)) {
        _tabLastFetched[tab] = _now;
        if (tab === 'watchlist') loadDedicatedWatchlist();
        if (tab === 'portfolio') loadPortfolio();
        if (tab === 'performance') loadPerformance();
        if (tab === 'market') loadMarket();
        if (tab === 'tradeflow') loadTradeFlow();
        if (tab === 'scorecard') loadScorecard();
        if (tab === 'swing') loadSwingScanner();
        if (tab === 'intraday') loadIntradayLatest();
        if (tab === 'indexmover') loadIndexMover();
        if (tab === 'learning') loadLearningStats();
        if (tab === 'breakouts') loadBreakouts();
        if (tab === 'nseprediction') loadNsePredictionTab();
        if (tab === 'forex') { loadForexData(); if (typeof window.loadFxLiveQuotes === 'function') window.loadFxLiveQuotes(false); if (typeof window.loadFxChart === 'function') window.loadFxChart(); if (typeof window.loadFxMacroTerminal === 'function') window.loadFxMacroTerminal(); }
        if (tab === 'commodity' && typeof window.loadCommodityTerminal === 'function') window.loadCommodityTerminal();
        if (tab === 'backtest' && typeof window.loadBacktestLab === 'function') window.loadBacktestLab();
        if (tab === 'edge-top-setups') loadEdgeTopSetups();
        if (tab === 'edge-macro-heatmap') loadEdgeMacroHeatmap();
        if (tab === 'edge-risk-gauge') loadEdgeRiskGauge();
        if (tab === 'next-day-picks') loadNextDayPicks();
        if (tab === 'fno') { loadFnoAnalyticsTab(); if (typeof window.loadFnoOptionChain === 'function') window.loadFnoOptionChain(); }
        if (tab === 'orderblock' && typeof window.loadOrderBlockTab === 'function') window.loadOrderBlockTab();
        if (tab === 'journal' && typeof window.loadJournalTab === 'function') window.loadJournalTab();
    }



}







// ── Fetch with Timeout + 503/Network Retry Helper ──────



// Handles Render free-tier cold-start: retries up to 3 times on:



//   • HTTP 503 responses (LB queue full, server starting)



//   • Thrown network errors e.g. ERR_ABORTED when LB drops the connection



// Uses exponential backoff (4s → 8s → 16s). Genuine timeouts still throw.
// _inFlightRequests, _apiGate, coalescedGetFetch, and retry helpers are declared near top.

async function fetchWithTimeout(url, options = {}, timeoutMs = 12000, _retries = 3, _backoffMs = 4000) {
    const isGet = !options.method || options.method.toUpperCase() === 'GET';
    const isSafeMethod = !options.method || ['GET', 'HEAD', 'OPTIONS'].includes(options.method.toUpperCase());

    if (isGet) {
        return coalescedGetFetch(url, options, timeoutMs, _retries, _backoffMs);
    }

    const fetchOpts = _stripCoalesceOptions(options, true);
    const fetchPromise = _executeFetchWithRetries(url, fetchOpts, timeoutMs, _retries, _backoffMs, false, isSafeMethod)
        .finally(() => {
            if (!isSafeMethod) invalidateGetCoalesceCache();
        });

    return fetchPromise.then(r => r.clone());
}







/** Parse JSON after fetch; avoids SyntaxError on empty 502/503 bodies from cold starts. */



async function parseJsonResponse(res) {



    if (!res.ok) {



        const err = new Error(`HTTP ${res.status}`);



        err.status = res.status;



        throw err;



    }



    const text = await res.text();



    if (!text || !text.trim()) {



        const err = new Error('Empty response body');



        throw err;



    }



    try {



        return JSON.parse(text);



    } catch (e) {



        const err = new Error('Invalid JSON from API');



        err.cause = e;



        throw err;



    }



}













// ── Autonomous Cockpit: Decoupled & Resilient Architecture ─────────────
let _autonomousStatusInFlight = false;
let _autonomousFeedInFlight = false;
let _autonomousStatusGen = 0;
let _autonomousFeedGen = 0;
let _autonomousPollTimer = null;
let _autonomousStatusController = null;
let _autonomousFeedController = null;
let _lastAutonomousStatusData = null;
let _lastAutonomousFeedData = null;
let _autonomousConsecutiveErrors = 0;

const AUTO_FEED_STORAGE_KEY = 'tradeai_cached_autofeed_v2';
const AUTO_FEED_MAX_CACHE_AGE_MS = 24 * 60 * 60 * 1000; // 24 hours

function hydrateAutonomousFromStorage() {
    try {
        const raw = localStorage.getItem(AUTO_FEED_STORAGE_KEY);
        if (!raw) return;
        const parsed = JSON.parse(raw);
        if (parsed && Array.isArray(parsed.feed) && parsed.feed.length > 0) {
            const age = Date.now() - (parsed.cached_at || 0);
            if (age < AUTO_FEED_MAX_CACHE_AGE_MS) {
                renderAutonomousFeedUI(parsed.feed, { isCached: true });
            }
        }
    } catch (e) {
        console.warn('Corrupt autonomous feed cache cleared:', e);
        try { localStorage.removeItem(AUTO_FEED_STORAGE_KEY); } catch (_) {}
    }
}

function clearAutonomousCache() {
    try { localStorage.removeItem(AUTO_FEED_STORAGE_KEY); } catch (_) {}
}

async function fetchAutonomousStatus({ isManual = false } = {}) {
    if (_autonomousStatusInFlight && !isManual) return;
    _autonomousStatusInFlight = true;
    const currentGen = ++_autonomousStatusGen;

    if (_autonomousStatusController) {
        try { _autonomousStatusController.abort(); } catch (_) {}
    }
    _autonomousStatusController = new AbortController();

    const workerBadge = document.getElementById('autonomousWorkerBadge');
    if (isManual && workerBadge) {
        workerBadge.textContent = 'Worker: Checking...';
        workerBadge.style.color = '#94a3b8';
    }

    try {
        const reqHeaders = {};
        const adminKey = (typeof _readSessionAdminKey === 'function')
            ? _readSessionAdminKey()
            : ((typeof sessionStorage !== 'undefined')
                ? (sessionStorage.getItem('tradeai_admin_key') || sessionStorage.getItem('tradeai_pd_admin_key') || sessionStorage.getItem('admin_api_key') || '').trim()
                : '');
        if (adminKey) reqHeaders['X-Admin-Key'] = adminKey;

        const targetUrl = `${API}/api/autonomous/status`;
        const res = await fetchWithTimeout(targetUrl, {
            signal: _autonomousStatusController.signal,
            headers: reqHeaders,
            isManual,
        }, 10000, 0);


        if (currentGen !== _autonomousStatusGen) return; // Stale response discarded

        const data = await parseJsonResponse(res);
        if (data && data.ok) {
            _lastAutonomousStatusData = data;
            _autonomousConsecutiveErrors = 0;
            renderAutonomousStatusUI(data);
        } else {
            renderAutonomousStatusError(new Error(data?.message || 'Status payload invalid'));
        }
    } catch (err) {
        if (currentGen !== _autonomousStatusGen) return;
        _autonomousConsecutiveErrors++;
        renderAutonomousStatusError(err);
    } finally {
        _autonomousStatusInFlight = false;
        _autonomousStatusController = null;
    }
}

function renderAutonomousStatusUI(statusData) {
    const st = statusData.status || {};
    const wd = statusData.watchdog || {};
    const badge = document.getElementById('autonomousModeBadge');
    const workerBadge = document.getElementById('autonomousWorkerBadge');
    const toggleBtn = document.getElementById('toggleAutonomousBtn');
    const slotsBadge = document.getElementById('autonomousSlotsBadge');

    if (badge) {
        if (st.enabled) {
            badge.textContent = 'Autonomous Active';
            badge.style.background = 'rgba(16,185,129,0.15)';
            badge.style.color = '#10b981';
            badge.style.borderColor = 'rgba(16,185,129,0.3)';
        } else {
            badge.textContent = 'Paused';
            badge.style.background = 'rgba(239,68,68,0.15)';
            badge.style.color = '#ef4444';
            badge.style.borderColor = 'rgba(239,68,68,0.3)';
        }
    }

    if (workerBadge) {
        if (wd.status === 'RUNNING') {
            workerBadge.textContent = 'Worker: Running ⚡';
            workerBadge.style.background = 'rgba(56,189,248,0.2)';
            workerBadge.style.color = '#38bdf8';
            workerBadge.style.borderColor = 'rgba(56,189,248,0.4)';
        } else if (wd.status === 'HEALTHY') {
            const ageText = wd.age_minutes != null ? `${wd.age_minutes}m ago` : 'active';
            workerBadge.textContent = `Worker: Healthy (${ageText})`;
            workerBadge.style.background = 'rgba(16,185,129,0.15)';
            workerBadge.style.color = '#10b981';
            workerBadge.style.borderColor = 'rgba(16,185,129,0.3)';
        } else if (wd.status === 'WORKER_STALE') {
            workerBadge.textContent = `Worker: Stale (${wd.age_minutes}m)`;
            workerBadge.style.background = 'rgba(245,158,11,0.15)';
            workerBadge.style.color = '#f59e0b';
            workerBadge.style.borderColor = 'rgba(245,158,11,0.3)';
        } else if (wd.status === 'MARKET_CLOSED') {
            workerBadge.textContent = 'Worker: Standby (Closed)';
            workerBadge.style.background = 'rgba(148,163,184,0.15)';
            workerBadge.style.color = '#94a3b8';
            workerBadge.style.borderColor = 'rgba(148,163,184,0.3)';
        } else {
            workerBadge.textContent = 'Worker: Idle';
            workerBadge.style.background = 'rgba(148,163,184,0.15)';
            workerBadge.style.color = '#94a3b8';
            workerBadge.style.borderColor = 'rgba(148,163,184,0.3)';
        }
    }

    if (toggleBtn) {
        toggleBtn.textContent = st.enabled ? 'Pause Auto-Trade' : 'Resume Auto-Trade';
    }
    if (slotsBadge) {
        const statsCap = (typeof _lastStatsData !== 'undefined' && _lastStatsData?.max_open_positions) ? _lastStatsData.max_open_positions : null;
        const maxSlots = statsCap ?? window._maxOpenPositions ?? 3;
        slotsBadge.textContent = `Slots: ${st.open_positions || 0}/${maxSlots} Active`;
    }
}

function renderAutonomousStatusError(err) {
    const workerBadge = document.getElementById('autonomousWorkerBadge');
    if (workerBadge) {
        workerBadge.textContent = 'Worker: Unavailable (Retry)';
        workerBadge.style.background = 'rgba(244,63,94,0.15)';
        workerBadge.style.color = '#f43f5e';
        workerBadge.style.borderColor = 'rgba(244,63,94,0.3)';
        workerBadge.style.cursor = 'pointer';
        workerBadge.title = 'Click to retry status check: ' + (err?.message || 'Network error');
        workerBadge.onclick = () => fetchAutonomousStatus({ isManual: true });
    }
}

async function fetchAutonomousFeed({ isManual = false } = {}) {
    if (_autonomousFeedInFlight && !isManual) return;
    _autonomousFeedInFlight = true;
    const currentGen = ++_autonomousFeedGen;

    if (_autonomousFeedController) {
        try { _autonomousFeedController.abort(); } catch (_) {}
    }
    _autonomousFeedController = new AbortController();

    try {
        const reqHeaders = {};
        const adminKey = (typeof _readSessionAdminKey === 'function')
            ? _readSessionAdminKey()
            : ((typeof sessionStorage !== 'undefined')
                ? (sessionStorage.getItem('tradeai_admin_key') || sessionStorage.getItem('tradeai_pd_admin_key') || sessionStorage.getItem('admin_api_key') || '').trim()
                : '');
        if (adminKey) reqHeaders['X-Admin-Key'] = adminKey;

        const targetUrl = `${API}/api/autonomous/feed?limit=25`;
        const res = await fetchWithTimeout(targetUrl, {
            signal: _autonomousFeedController.signal,
            headers: reqHeaders,
            isManual,
        }, 10000, 0);


        if (currentGen !== _autonomousFeedGen) return;

        const data = await parseJsonResponse(res);
        if (data && data.ok && Array.isArray(data.feed)) {
            _lastAutonomousFeedData = data;
            renderAutonomousFeedUI(data.feed, { isCached: false });
            try {
                localStorage.setItem(AUTO_FEED_STORAGE_KEY, JSON.stringify({
                    cached_at: Date.now(),
                    feed: data.feed.slice(0, 25),
                }));
            } catch (_) {}
        } else {
            renderAutonomousFeedError(new Error(data?.message || 'Feed payload invalid'));
        }
    } catch (err) {
        if (currentGen !== _autonomousFeedGen) return;
        renderAutonomousFeedError(err);
    } finally {
        _autonomousFeedInFlight = false;
        _autonomousFeedController = null;
    }
}

function renderAutonomousFeedUI(rawFeed, { isCached = false } = {}) {
    const listEl = document.getElementById('autonomousDecisionFeedList');
    if (!listEl) return;

    if (!Array.isArray(rawFeed) || rawFeed.length === 0) {
        listEl.innerHTML = '<div style="color:var(--text-muted,#94a3b8);font-size:12px;padding:0.5rem;">Autonomous engine active. Monitoring candles for qualified entries...</div>';
        return;
    }

    let lastAction = null;
    const displayFeed = rawFeed.filter(item => {
        const act = (item.action || '').toUpperCase();
        const isStandby = (act === 'MARKET_CLOSED' || act === 'SYSTEM_STANDBY');
        if (isStandby && (lastAction === 'MARKET_CLOSED' || lastAction === 'SYSTEM_STANDBY')) {
            return false;
        }
        lastAction = act;
        return true;
    });

    if (displayFeed.length === 0) {
        listEl.innerHTML = '<div style="color:var(--text-muted,#94a3b8);font-size:12px;padding:0.5rem;">Autonomous engine active. Monitoring candles for qualified entries...</div>';
        return;
    }

    listEl.innerHTML = displayFeed.map(item => {
        let badgeColor = '#38bdf8';
        let bgBadge = 'rgba(56,189,248,0.15)';
        const act = (item.action || '').toUpperCase();

        if (act === 'AUTO_ENTER') {
            badgeColor = '#10b981';
            bgBadge = 'rgba(16,185,129,0.15)';
        } else if (act.includes('TP') || act.includes('TARGET') || act.includes('TRAILING')) {
            badgeColor = '#10b981';
            bgBadge = 'rgba(16,185,129,0.15)';
        } else if (act.includes('SL') || act.includes('STOP')) {
            badgeColor = '#f43f5e';
            bgBadge = 'rgba(244,63,94,0.15)';
        } else if (act.includes('EOD') || act.includes('SQUAREOFF')) {
            badgeColor = '#f59e0b';
            bgBadge = 'rgba(245,158,11,0.15)';
        } else if (act.includes('SKIP') || act.includes('DUPLICATE')) {
            badgeColor = '#a855f7';
            bgBadge = 'rgba(168,85,247,0.15)';
        } else if (act === 'NO_TRADE' || act.includes('CLOSED')) {
            badgeColor = '#94a3b8';
            bgBadge = 'rgba(148,163,184,0.15)';
        }

        const tsStr = item.timestamp ? (item.timestamp.endsWith('Z') || item.timestamp.includes('+') ? item.timestamp : item.timestamp + 'Z') : null;
        const timeStr = tsStr ? new Date(tsStr).toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', second: '2-digit', timeZone: 'Asia/Kolkata' }) : '';
        const pnlText = (item.pnl_pct !== null && item.pnl_pct !== undefined) ? `<span style="color:${item.pnl_pct >= 0 ? '#10b981' : '#f43f5e'};font-weight:600;">(${item.pnl_pct >= 0 ? '+' : ''}${item.pnl_pct}%)</span>` : '';
        const priceText = item.price ? `₹${Number(item.price).toLocaleString('en-IN')}` : '';
        const scorePill = item.qs_score > 0 ? `<span style="font-size:11px;color:#38bdf8;background:rgba(56,189,248,0.1);padding:1px 4px;border-radius:3px;">QS ${item.qs_score}</span>` : '';

        return `
            <div class="decision-feed-row" style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:4px 8px;border-radius:6px;padding:6px 10px;font-size:12px;min-width:0;max-width:100%;box-sizing:border-box;">
                <div style="display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px;min-width:0;max-width:100%;">
                    <span style="font-family:monospace;font-size:11px;color:var(--text-muted,#94a3b8);">${timeStr}</span>
                    <span style="background:${bgBadge};color:${badgeColor};border:1px solid ${badgeColor}33;padding:2px 6px;border-radius:4px;font-size:11px;font-weight:600;max-width:100%;overflow-wrap:anywhere;">${escapeHtml(item.action)}</span>
                    <strong style="color:var(--text-primary,#f8fafc);overflow-wrap:anywhere;">${escapeHtml(item.symbol)}</strong>
                    ${item.direction && item.direction !== 'HOLD' && item.direction !== 'NEUTRAL' ? `<span style="color:${item.direction === 'LONG' ? '#10b981' : '#f43f5e'};font-weight:600;font-size:11px;">${escapeHtml(item.direction)}</span>` : ''}
                    ${priceText ? `<span style="font-family:monospace;font-size:11px;color:var(--text-muted,#94a3b8);">${priceText}</span>` : ''}
                    ${scorePill}
                    ${pnlText}
                </div>
                <div style="color:var(--text-muted,#94a3b8);font-size:11px;flex:1 1 160px;min-width:0;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHtml(item.reason || '')}">
                    ${escapeHtml(item.reason || '')}
                </div>
            </div>
        `;
    }).join('');
}

function renderAutonomousFeedError(err) {
    const listEl = document.getElementById('autonomousDecisionFeedList');
    if (!listEl) return;
    if (_lastAutonomousFeedData && Array.isArray(_lastAutonomousFeedData.feed) && _lastAutonomousFeedData.feed.length > 0) {
        return;
    }
    listEl.innerHTML = `
        <div style="color:#f43f5e;font-size:12px;padding:0.6rem;display:flex;align-items:center;justify-content:space-between;background:rgba(244,63,94,0.08);border-radius:6px;border:1px solid rgba(244,63,94,0.2);">
            <span>Could not load decision feed (${escapeHtml(err?.message || 'Network timeout')}).</span>
            <button type="button" onclick="fetchAutonomousFeed({ isManual: true })" style="padding:2px 8px;font-size:11px;background:#1e293b;border:1px solid #475569;border-radius:4px;color:#94a3b8;cursor:pointer;">Retry</button>
        </div>
    `;
}

function _scheduleAutonomousPoll() {
    if (_autonomousPollTimer) {
        clearTimeout(_autonomousPollTimer);
        _autonomousPollTimer = null;
    }

    if (typeof document !== 'undefined' && document.hidden) return; // Tab paused

    let intervalMs = 20000;
    const isNseOpen = _lastAutonomousStatusData?.watchdog?.is_nse_market_open;
    if (!isNseOpen) {
        intervalMs = 60000;
    }
    if (_autonomousConsecutiveErrors > 0) {
        intervalMs = Math.min(intervalMs * Math.pow(1.5, _autonomousConsecutiveErrors), 120000);
    }

    _autonomousPollTimer = setTimeout(() => {
        loadAutonomousFeed({ isManual: false });
    }, intervalMs);
}

async function loadAutonomousFeed({ isManual = false } = {}) {
    await Promise.allSettled([
        fetchAutonomousStatus({ isManual }),
        fetchAutonomousFeed({ isManual }),
    ]);
    _scheduleAutonomousPoll();
}

if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', () => {
        if (document.hidden) {
            if (_autonomousPollTimer) {
                clearTimeout(_autonomousPollTimer);
                _autonomousPollTimer = null;
            }
            if (_autonomousStatusController) {
                try { _autonomousStatusController.abort(); } catch (_) {}
            }
            if (_autonomousFeedController) {
                try { _autonomousFeedController.abort(); } catch (_) {}
            }
        } else {
            loadAutonomousFeed({ isManual: false });
        }
    });
}


async function runAutonomousCycleNow() {
    const btn = document.getElementById('runAutonomousCycleBtn');
    const origText = btn ? btn.textContent : '⚡ Run Cycle';
    try {
        if (btn) {
            btn.disabled = true;
            btn.textContent = '⏳ Starting...';
        }
        const targetApi = (typeof API === 'string') ? API : (window.__TRADEAI_CONFIG__?.API_BASE_URL ?? '');
        // /api/autonomous/run-cycle is admin-gated. Without the stored operator
        // key the request always 403s, which used to surface as a generic
        // "Error triggering autonomous cycle" toast.
        const reqHeaders = { 'Content-Type': 'application/json' };
        const adminKey = _readSessionAdminKey();
        if (adminKey) reqHeaders['X-Admin-Key'] = adminKey;
        const res = await fetchWithTimeout(targetApi + '/api/autonomous/run-cycle', {
            method: 'POST',
            headers: reqHeaders,
            body: JSON.stringify({ universe: 'tier1', allow_local: true, force_scan: true }),
        }, 15000);
        let data = null;
        try {
            data = await parseJsonResponse(res);
        } catch (parseErr) {
            data = null;
        }
        if (res && (res.status === 401 || res.status === 403)) {
            const enteredKey = prompt('Admin API Key required to trigger autonomous worker cycle (sessionStorage only).\nPlease enter your ADMIN_API_KEY:');
            if (enteredKey && enteredKey.trim()) {
                _saveSessionAdminKey(enteredKey);
                if (typeof showToast === 'function') showToast('Admin key saved for this tab! Triggering cycle...', 'info');
                reqHeaders['X-Admin-Key'] = enteredKey.trim();
                const retryRes = await fetchWithTimeout(targetApi + '/api/autonomous/run-cycle', {
                    method: 'POST',
                    headers: reqHeaders,
                    body: JSON.stringify({ universe: 'tier1', allow_local: true, force_scan: true }),
                }, 15000);
                let retryData = null;
                try { retryData = await parseJsonResponse(retryRes); } catch (_) {}
                if (retryData && retryData.ok) {
                    const okMsg = 'Cycle triggered (' + (retryData.method || 'dispatched') + ')';
                    if (typeof showToast === 'function') showToast(okMsg, 'success'); else alert(okMsg);
                    setTimeout(() => { loadAutonomousFeed(); }, 3000);
                    return;
                }
            }
            const authMsg = 'Admin key required for manual cycle. Open Market Control / admin console and unlock first.';
            if (typeof showToast === 'function') showToast(authMsg, 'warning'); else alert(authMsg);
            return;
        }
        if (data && data.ok) {
            const okMsg = 'Cycle triggered (' + (data.method || 'dispatched') + ')';
            if (typeof showToast === 'function') {
                showToast(okMsg, 'success');
            } else {
                alert(okMsg);
            }
            setTimeout(() => { loadAutonomousFeed(); }, 3000);
        } else {
            const msg = data?.message || data?.detail || data?.error || 'Cycle rate limited. Please wait a minute.';
            if (typeof showToast === 'function') {
                showToast(msg, 'warning');
            } else {
                alert(msg);
            }
        }
    } catch (e) {
        console.error('Failed to trigger autonomous cycle:', e);
        const errMsg = 'Error triggering autonomous cycle: ' + (e.message || e);
        if (typeof showToast === 'function') {
            showToast(errMsg, 'error');
        } else {
            alert(errMsg);
        }
    } finally {
        if (btn) {
            setTimeout(() => {
                btn.disabled = false;
                btn.textContent = origText;
            }, 3000);
        }
    }
}

let _toggleAutonomousInFlight = false;
let _toggleAutonomousCooldownUntil = 0;

async function toggleAutonomousMode() {
    const now = Date.now();
    if (_toggleAutonomousInFlight || now < _toggleAutonomousCooldownUntil) {
        return;
    }
    _toggleAutonomousInFlight = true;

    const btn = document.getElementById('toggleAutonomousBtn');
    const origText = btn ? btn.textContent : '';
    if (btn) {
        btn.disabled = true;
        btn.textContent = 'Updating...';
    }

    try {
        let res = await fetchWithTimeout(`${API}/api/autonomous/toggle`, {
            method: 'POST',
            headers: _getAuthHeaders({ 'Content-Type': 'application/json' }),
        }, 8000, 0);

        if (res.status === 401 || res.status === 403) {
            const authed = _handleAuthChallenge(res.status);
            if (authed) {
                // Retry immediately with the freshly saved credentials
                res = await fetchWithTimeout(`${API}/api/autonomous/toggle`, {
                    method: 'POST',
                    headers: _getAuthHeaders({ 'Content-Type': 'application/json' }),
                }, 8000, 0);
            } else {
                if (typeof showToast === 'function') {
                    showToast('Admin authorization required to toggle autonomous execution.', 'warning');
                }
                return;
            }
        }

        const data = await parseJsonResponse(res);
        if (data && data.ok) {
            const modeMsg = data.enabled ? 'Autonomous trading resumed (Armed)' : 'Autonomous trading paused';
            if (typeof showToast === 'function') {
                showToast(modeMsg, data.enabled ? 'success' : 'info');
            }
            await loadAutonomousFeed({ isManual: true });
        } else {
            const errDetail = data?.detail || data?.message || 'Toggle request failed';
            if (typeof showToast === 'function') {
                showToast(errDetail, 'error');
            }
        }
    } catch (e) {
        console.error('Failed to toggle autonomous mode:', e);
        if (typeof showToast === 'function') {
            showToast('Failed to toggle autonomous mode: ' + (e.message || e), 'error');
        }
    } finally {
        _toggleAutonomousInFlight = false;
        _toggleAutonomousCooldownUntil = Date.now() + 2000;
        if (btn) {
            if (btn.textContent === 'Updating...') {
                btn.textContent = origText;
            }
            // Keep button disabled during cooldown to provide visual and physical protection
            setTimeout(() => {
                if (!_toggleAutonomousInFlight && Date.now() >= _toggleAutonomousCooldownUntil && btn) {
                    btn.disabled = false;
                }
            }, 2000);
        }
    }
}



async function loadOverviewFast() {

    try {

        const res = await fetchWithTimeout(`${API}/api/dashboard/overview`, {}, 6000);

        const data = await parseJsonResponse(res);

        if (data && data.status === 'ok') {

            const ovEq = data.total_equity != null ? Number(data.total_equity) : (data.capital != null ? Number(data.capital) : null);
            if (ovEq != null && Number.isFinite(ovEq)) {
                const capEl = document.getElementById('statCapital');
                if (capEl) capEl.textContent = _fmtMoney(ovEq);
            }
            if (data.initial_capital !== undefined) {
                const seedEl = document.getElementById('statCapitalSeed');
                if (seedEl) seedEl.textContent = 'Seed: ' + _fmtMoney(data.initial_capital);
            }
            if (Array.isArray(data.positions)) {
                _unpricedPositions = Number(
                    (data.valuation && data.valuation.unpriced_quotes_count)
                    ?? (data.portfolio_summary && data.portfolio_summary.unpriced_quotes_count)
                    ?? data.positions.filter(t => t && (t.is_entry_fallback || t.priced === false)).length
                );
                renderOverviewActiveTrades(data.positions, data.portfolio_summary || {});
            }
            if (_unpricedPositions > 0) {
                _applyUnpricedMtm();
            } else if (data.unrealized_pnl !== undefined) {
                const uEl = document.getElementById('statUnrealizedPnl');
                if (uEl) {
                    const u = Number(data.unrealized_pnl);
                    uEl.textContent = 'MTM: ' + _fmtSignedMoney(u);
                    uEl.style.color = u > 0 ? '#10b981' : (u < 0 ? '#ef4444' : '#8b949e');
                }
            }
            if (data.initial_capital !== undefined) {
                const seedEl = document.getElementById('statCapitalSeed');
                if (seedEl) seedEl.textContent = 'Seed: ' + _fmtMoney(data.initial_capital);
            }
            if (data.total_pnl !== undefined) {
                const pnlEl = document.getElementById('statTotalPnl') || document.getElementById('statPnl');
                if (pnlEl) {
                    const p = Number(data.total_pnl);
                    pnlEl.textContent = _fmtSignedMoney(p);
                    pnlEl.className = 'stat-value ' + (p >= 0 ? 'positive' : 'negative');
                }
            }
            const pSummary = data.portfolio_summary || data;
            if (pSummary) {
                const statSummary = typeof formatTradeStatsSummary === 'function'
                    ? formatTradeStatsSummary(pSummary)
                    : { winRateDisplay: '—', subText: '0 closed trades', titleText: '', closedSubDetail: '0 closed' };
                const openCount = Number(pSummary.open_positions_count ?? (Array.isArray(data.positions) ? data.positions.length : 0));
                const wrEl = document.getElementById('statWinRate');
                if (wrEl) {
                    wrEl.textContent = statSummary.winRateDisplay;
                }
                const wrSub = document.getElementById('statWinRateSub');
                if (wrSub) {
                    wrSub.textContent = statSummary.subText;
                    wrSub.title = statSummary.titleText;
                }
                const subTradesEl = document.getElementById('statTradesSubDetail');
                if (subTradesEl) {
                    subTradesEl.textContent = statSummary.closedSubDetail;
                }
                const tradesEl = document.getElementById('statTrades');
                if (tradesEl && openCount != null) {
                    tradesEl.textContent = `${openCount}`;
                }
            }
            if (data.dominant_regime) {
                const regEl = document.getElementById('statRegime') || document.getElementById('dominantRegimeBadge');
                if (regEl) regEl.textContent = data.dominant_regime;
            }

        }

    } catch (_) {}

}



/**
 * Promise.allSettled with a concurrency cap, preserving input order.
 * The Render free instance serialises work, so a burst of eight cockpit fetches
 * starved even /api/health/live for seconds. Bounding the fan-out keeps the
 * first paint fast while still resolving every section independently.
 */
async function _allSettledLimited(tasks, limit = 3) {
    const results = new Array(tasks.length);
    let nextIndex = 0;
    const workerCount = Math.max(1, Math.min(limit, tasks.length));
    const runners = Array.from({ length: workerCount }, async () => {
        while (true) {
            const index = nextIndex++;
            if (index >= tasks.length) return;
            try {
                const task = tasks[index];
                const p = typeof task === 'function' ? task() : task;
                results[index] = { status: 'fulfilled', value: await p };
            } catch (reason) {
                results[index] = { status: 'rejected', reason };
            }
        }
    });
    await Promise.all(runners);
    return results;
}

async function loadAllData({ background = false, forceRefresh = false } = {}) {



    if (_isRefreshing) return;



    _isRefreshing = true;







    const refreshDot = document.getElementById('refreshDot');



    if (refreshDot) refreshDot.classList.add('refreshing');







    // ── Section-resilient parallel fetch ──────────────────────────────────────



    // Each section fetches independently; failure in one does NOT blank others.



    // Adaptive Lazy-Loading: Heavy peripheral modules are fetched on-demand or with 3-minute interval

    const nowTs = Date.now();
    const isColdBoot = (_lastOppsFetchTs === 0 && _lastCryptoFetchTs === 0);

    // Fetch screener opportunities for Overview tab with a 2-minute cadence
    const shouldFetchOpps = (currentTab === 'overview' || currentTab === 'opportunities') && (nowTs - (_lastOppsFetchTs || 0) > 120000);
    const _focusStr = String((typeof _marketFocusConfig === 'object' && _marketFocusConfig && _marketFocusConfig.active_focus) || 'all').toLowerCase();
    const _nseAllowed = (!_marketFocusLoaded || isFocusMarketEnabled('nse'));
    const _controlReady = Boolean(typeof _marketControlState === 'object' && _marketControlState && _marketControlState._loaded);
    const _controlCryptoAllowed = Boolean(_controlReady && (_marketControlState.crypto_forex_enabled || _marketControlState.crypto_research_allowed));
    const _cryptoAllowed = Boolean(!_cryptoResearchBlocked && typeof _marketFocusLoaded !== 'undefined' && _marketFocusLoaded && _marketFocusConfig && _marketFocusConfig.crypto_enabled !== false && _focusStr !== 'nse' && _focusStr !== 'forex' && _controlCryptoAllowed);
    const shouldFetchCrypto = (currentTab === 'crypto' && !_cryptoResearchBlocked && _controlReady && _controlCryptoAllowed) || (_cryptoAllowed && !isColdBoot && (nowTs - (_lastCryptoFetchTs || 0) > 180000));
    const shouldFetchMorning = _nseAllowed && ((currentTab === 'morning-scan') || (!isColdBoot && (nowTs - (_lastMorningFetchTs || 0) > 300000)));



    const reqOpts = forceRefresh ? { forceRefresh: true } : {};
    const promises = [

        () => fetchWithTimeout(`${API}/api/signals/all`, reqOpts, 60000).then((r) => parseJsonResponse(r)),

        () => fetchWithTimeout(`${API}/api/stats`, reqOpts, 25000).then((r) => parseJsonResponse(r)),

        () => _nseAllowed ? fetchWithTimeout(`${API}/api/nse/dashboard`, reqOpts, 25000).then((r) => parseJsonResponse(r)) : Promise.resolve(null),

        () => (_nseAllowed && shouldFetchOpps) ? fetchWithTimeout(`${API}/api/screener/opportunities`, reqOpts, 25000).then((r) => { if (r.ok) _lastOppsFetchTs = nowTs; return parseJsonResponse(r); }).catch(() => null) : Promise.resolve(null),

        () => _nseAllowed ? fetchWithTimeout(`${API}/api/overview/intelligence`, reqOpts, 60000).then((r) => parseJsonResponse(r)).catch(() => null) : Promise.resolve(null),

        () => shouldFetchMorning ? fetchWithTimeout(`${API}/api/morning-scan`, reqOpts, 20000).then((r) => { _lastMorningFetchTs = nowTs; return parseJsonResponse(r); }).catch(() => null) : Promise.resolve(null),

        () => shouldFetchCrypto ? fetchWithTimeout(`${API}/api/crypto/intelligence`, reqOpts, 25000).then((r) => { _lastCryptoFetchTs = nowTs; if (r && r.status === 403) { _cryptoResearchBlocked = true; return null; } return parseJsonResponse(r); }).catch(() => null) : Promise.resolve(null),

        () => fetchWithTimeout(`${API}/api/paper/open`, reqOpts, 15000).then((r) => parseJsonResponse(r)).catch(() => null),

    ];



    // Bounded concurrency: firing all eight at once on a 0.1-CPU instance made
    // trivial endpoints (even /api/health/live) queue behind heavy ones for 8s+.
    // Three at a time keeps the cockpit responsive without serialising it.
    const [signalsResult, statsResult, dashboardResult, oppsResult, cockpitResult, morningScanResult, cryptoIntelResult, openTradesResult] = await _allSettledLimited(promises, 3);







    // ── Signals ──────────────────────────────────────────────────────────────



    if (signalsResult.status === 'fulfilled' && signalsResult.value) {



        const signalsData = signalsResult.value;



        const nextSignals = Array.isArray(signalsData.signals) ? signalsData.signals : [];



        const nextSignature = getSignalsSignature(nextSignals);



        allSignals = nextSignals;
        if (Array.isArray(nextSignals) && nextSignals.length > 0) {
            nextSignals.forEach(s => {
                if (s && s.symbol && s.close != null) {
                    marketDataCache[s.symbol] = {
                        close: s.close,
                        change_pct: s.change_pct ?? null,
                    };
                }
            });
            updateMoodStripFromCache();
        }



        if (nextSignature !== _lastSignalsSignature) {



            if (_cockpitFilter !== 'all') {



                // Re-apply the active risk-aware filter when signals update



                applyCockpitFilter();



            } else {



                renderSignals(allSignals);



            }



            _lastSignalsSignature = nextSignature;



        }



        updateSummary(allSignals);
        if (typeof _renderWatchlistPanel === 'function') _renderWatchlistPanel();

        updateMarketSessionBanner();



        const updated = new Date(signalsData.updated_at);



        if (!isNaN(updated.getTime())) {



            document.getElementById('lastUpdated').textContent =



                updated.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: true });



        }



        if (nextSignals.length > 0) {



            try {



                localStorage.setItem('tradeai_cached_signals_v1', JSON.stringify({



                    signals: nextSignals,



                    stats: _lastStatsData,



                    updated_at: signalsData.updated_at || new Date().toISOString()



                }));



            } catch (e) {}



        }



        const loader = document.getElementById('loadingState');



        if (loader) {



            if (nextSignals.length === 0 && (!allSignals || allSignals.length === 0)) {



                loader.classList.remove('hidden');



                loader.innerHTML = '<div class="loader"></div><p>Warming up market data... this can take 1-2 minutes on first load.</p>';



            } else {



                loader.classList.add('hidden');



            }



        }



    } else {



        if (!background) handleLoadError();



        console.warn('[loadAllData] signals fetch failed:', signalsResult.reason || 'unknown');



    }







    // ── Open Paper Positions on Overview ─────────────────────────────────────
    // Resolve /api/paper/open (edge-bypassed) before updateStatsStrip so cached
    // /api/stats payloads cannot override live open position count or MTM.
    loadMacroIntelligence();
    let _freshOpenVal = null;
    if (openTradesResult && openTradesResult.status === 'fulfilled' && openTradesResult.value) {
        _freshOpenVal = openTradesResult.value;
        const freshSummary = _freshOpenVal.summary || {};
        const freshOpen = Array.isArray(_freshOpenVal.open_trades) ? _freshOpenVal.open_trades : [];
        _unpricedPositions = Number(freshSummary.unpriced_positions ?? freshSummary.unpriced_quotes_count ?? freshSummary.missing_quotes_count ?? 0);
        renderOverviewActiveTrades(freshOpen, freshSummary);
        _applyUnpricedMtm();
    }

    // ── Stats ────────────────────────────────────────────────────────────────
    if (statsResult.status === 'fulfilled' && statsResult.value) {
        _lastStatsData = { ...statsResult.value };
    }
    if (_lastStatsData && _freshOpenVal) {
        const freshOpen = Array.isArray(_freshOpenVal.open_trades) ? _freshOpenVal.open_trades : [];
        const freshSummary = _freshOpenVal.summary || {};
        // Never let /api/paper/open overwrite authoritative ledger equity when /api/stats failed (e.g. HTTP 429).
        const hasFreshStats = statsResult.status === 'fulfilled' && statsResult.value;
        _lastStatsData = {
            ..._lastStatsData,
            open_trades: freshOpen.length,
            unrealized_pnl: freshSummary.unrealized_pnl ?? _lastStatsData.unrealized_pnl,
            total_equity: hasFreshStats ? (_lastStatsData.total_equity ?? freshSummary.total_equity) : _lastStatsData.total_equity,
            capital: hasFreshStats ? (_lastStatsData.capital ?? freshSummary.total_equity) : _lastStatsData.capital,
            cash_capital: freshSummary.cash_capital ?? _lastStatsData.cash_capital,
        };
    }
    if (_lastStatsData) {
        updateStatsStrip(_lastStatsData);
    } else {
        const capEl = document.getElementById('statCapital');
        if (capEl && (!capEl.textContent || capEl.textContent.includes('1,00,000'))) {
            capEl.textContent = 'Loading…';
        }
    }







    // ── Dashboard (mood, AI summary, movers) ─────────────────────────────────



    if (dashboardResult.status === 'fulfilled' && dashboardResult.value) {



        _lastDashboardData = dashboardResult.value;



        updateMarketIntel(_lastDashboardData);



    } else if (_lastDashboardData) {



        updateMarketIntel(_lastDashboardData);



    }







    // ── Opportunities ────────────────────────────────────────────────────────



    const oppsData = oppsResult.status === 'fulfilled' && oppsResult.value ? oppsResult.value : null;



    if (oppsData && oppsData.opportunities) {



        _lastOppsData = oppsData;



        updateOpportunitiesGrid(oppsData.opportunities, { status: oppsData.status, reason: oppsData.reason });



    } else if (_lastOppsData && _lastOppsData.opportunities) {



        updateOpportunitiesGrid(_lastOppsData.opportunities, { status: _lastOppsData.status, reason: _lastOppsData.reason });



    } else if (shouldFetchOpps) {

        updateOpportunitiesGrid([], { status: 'error', reason: 'request_failed' });

    } else {

        updateOpportunitiesGrid([], { status: 'empty', reason: _isNseMarketOpen() ? 'no_candidates' : 'market_closed' });

    }







    // ── Decision cockpit (Phase 1: section-level — failure does not blank Overview) ──



    const cockpitData = cockpitResult.status === 'fulfilled' && cockpitResult.value ? cockpitResult.value : null;



    if (cockpitData && !cockpitData.error) {



        _lastCockpitData = cockpitData;



        try {



            localStorage.setItem('tradeai_cached_cockpit_v1', JSON.stringify(cockpitData));



        } catch (_) {}



        renderCockpit(cockpitData);



    } else if (_lastCockpitData) {



        renderCockpit(_lastCockpitData);



    } else {



        const errMsg = (cockpitData && cockpitData.error)
            ? String(cockpitData.error)
            : 'Market decision engine temporarily unavailable (timeout or abort). Retrying shortly.';



        renderCockpitError(errMsg);



        setTimeout(() => { if (!_isRefreshing) loadAllData({ background: true }); }, 6000);



    }







    // ── Morning Scan ─────────────────────────────────────────────────────────



    const morningScanData = morningScanResult.status === 'fulfilled' && morningScanResult.value ? morningScanResult.value : null;



    if (morningScanData && morningScanData.results) {



        _morningScanData = morningScanData;



        _renderMorningScan(morningScanData);



    } else if (_morningScanData) {



        _renderMorningScan(_morningScanData);



    }







    // ── Phase 6: Crypto mini-panel in Overview ────────────────────────────────



    const cryptoIntelData = cryptoIntelResult?.status === 'fulfilled' ? cryptoIntelResult.value : null;



    if (cryptoIntelData && !cryptoIntelData.error) {



        _lastCryptoIntelData = cryptoIntelData;



        _renderCryptoMiniPanel(cryptoIntelData);



    } else if (_lastCryptoIntelData) {



        _renderCryptoMiniPanel(_lastCryptoIntelData);



    }







    // ── Phase 4: Alert checks ─────────────────────────────────────────────────



    if (allSignals.length) _checkAlertThresholds(allSignals);







    // Background tab refreshes



    if (currentTab === 'learning') loadLearningStats();



    if (currentTab === 'portfolio') loadPortfolio();



    if (currentTab === 'performance') loadPerformance();







    if (refreshDot) refreshDot.classList.remove('refreshing');



    _isRefreshing = false;







    // ── Phase 4: Smart Refresh — reschedule with adaptive interval ────────────



    _scheduleSmartRefresh();



}











// ── Overview Intelligence / Decision Cockpit ─────────────────────────────────







function renderCockpit(data) {



    if (!data) return;







    _renderSystemState(data.system_state || {}, data.updated_at);



    _renderGuardrails(data.market_guardrails || {});



    _renderLearningOverlay(data.learning_overlay);



    _renderTopSetups(data.top_setups || [], data.ranking_meta || {});



    _renderAvoidList(data.avoid_list || []);

    _renderDynamicSelector(data.dynamic_selector || null);



    // Phase 3



    _renderPortfolioCaution(data.portfolio_caution || {});



    _renderDeltaPanel(data.delta || null);



    _renderSectorRotation(data.sector_rotation || []);



    _renderIndexLeadership(data.index_leadership || {});



    // Phase 4



    _renderWatchlistPanel();



    _renderOpportunityTimeline(data.top_setups || []);



    // Phase 5



    _renderFeedStalenessBanner(data.market_guardrails || {});



}







/** Phase 1: show explicit error in cockpit tiles when /api/overview/intelligence fails and no cache exists */



function renderCockpitError(message) {



    const msg = message || 'Cockpit unavailable';



    const html = `<div class="cockpit-error" role="alert">${msg}</div>`;



    ['cockpitSysInner', 'cockpitGuardrailsInner', 'cockpitLearningInner'].forEach(id => {



        const el = document.getElementById(id);



        if (el) el.innerHTML = html;



    });



    const grid = document.getElementById('cockpitSetupsGrid');



    if (grid) grid.innerHTML = html;



    const avoid = document.getElementById('cockpitAvoidList');



    if (avoid) avoid.innerHTML = html;



}







function _renderSystemState(sys, intelligenceUpdatedAt) {



    const el = document.getElementById('cockpitSysInner');



    if (!el) return;







    const fmt = v => (v != null && !isNaN(v)) ? `₹${Number(v).toLocaleString('en-IN', { maximumFractionDigits: 0 })}` : '—';



    const pnl = Number(sys.total_pnl || 0);



    const pnlColor = pnl >= 0 ? 'var(--green)' : 'var(--red)';



    const heatPct = Number(sys.portfolio_heat_pct || 0);



    const heatColor = heatPct >= 60 ? 'var(--red)' : heatPct >= 40 ? '#f59e0b' : 'var(--green)';



    const ddPct = Number(sys.daily_drawdown_pct || 0);







    const circuitHtml = sys.circuit_breaker_active



        ? `<div class="circuit-alert">⛔ Circuit Breaker: ${sys.circuit_breaker_reason || 'active'}</div>`



        : '';







    let refreshLine = '';



    if (sys.last_market_refresh) {



        try {



            const t = _parseUtcIso(sys.last_market_refresh);



            // A bare clock time hides stale data: 3:42 PM could be today or the
            // previous session. Show the date and how old the snapshot is, and
            // tint the age when the data has gone stale.
            if (!isNaN(t.getTime())) {



                const dateStr = t.toLocaleDateString('en-IN', { day: '2-digit', month: 'short', timeZone: 'Asia/Kolkata' });

                const timeStr = t.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: true, timeZone: 'Asia/Kolkata' });

                const ageMin = Math.max(0, Math.floor((Date.now() - t.getTime()) / 60000));

                const ageStr = ageMin < 1
                    ? 'just now'
                    : ageMin < 60
                        ? `${ageMin}m old`
                        : ageMin < 1440
                            ? `${Math.floor(ageMin / 60)}h ${ageMin % 60}m old`
                            : `${Math.floor(ageMin / 1440)}d ${Math.floor((ageMin % 1440) / 60)}h old`;

                const ageColor = ageMin >= 30 ? '#f59e0b' : 'var(--text-secondary)';



                refreshLine = `



        <div class="cockpit-sys-row">



            <span class="cockpit-sys-key">Last data refresh</span>



            <span class="cockpit-sys-val" style="font-size:0.72rem;">${dateStr}, ${timeStr} <span style="color:${ageColor};">(${ageStr})</span></span>



        </div>`;

            }



        } catch (_) { /* ignore */ }



    }



    let intelLine = '';



    if (intelligenceUpdatedAt) {



        try {



            const ti = _parseUtcIso(intelligenceUpdatedAt);
            if (!ti || isNaN(ti.getTime())) throw new Error('Invalid snapshot time');



            intelLine = `



        <div class="cockpit-sys-row">



            <span class="cockpit-sys-key">Cockpit snapshot</span>



            <span class="cockpit-sys-val" style="font-size:0.72rem;">${ti.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: true, timeZone: 'Asia/Kolkata' })}</span>



        </div>`;



        } catch (_) { /* ignore */ }



    }







    el.innerHTML = `



        ${refreshLine}



        ${intelLine}



        <div class="cockpit-sys-row">



            <span class="cockpit-sys-key">Capital</span>



            <span class="cockpit-sys-val">${fmt(sys.capital)}</span>



        </div>



        <div class="cockpit-sys-row">



            <span class="cockpit-sys-key">P&L</span>



            <span class="cockpit-sys-val" style="color:${pnlColor}">${pnl >= 0 ? '+' : ''}${fmt(pnl)}</span>



        </div>



        <div class="cockpit-sys-row">



            <span class="cockpit-sys-key">Open Trades</span>



            <span class="cockpit-sys-val">${sys.open_trades ?? 0}</span>



        </div>



        <div class="cockpit-sys-row">



            <span class="cockpit-sys-key">Portfolio Heat</span>



            <span class="cockpit-sys-val" style="color:${heatColor}">${heatPct.toFixed(1)}%</span>



        </div>



        <div class="cockpit-sys-row">



            <span class="cockpit-sys-key">Daily Drawdown</span>



            <span class="cockpit-sys-val" style="color:${ddPct > 3 ? 'var(--red)' : 'var(--text-primary)'}">${ddPct.toFixed(2)}%</span>



        </div>



        ${circuitHtml}



    `;



}







function _formatSelectorTs(isoStr) {
    if (!isoStr) return '—';
    try {
        const dt = typeof _parseUtcIso === 'function' ? _parseUtcIso(isoStr) : new Date(isoStr);
        if (!dt || Number.isNaN(dt.getTime())) return '—';
        return dt.toLocaleTimeString('en-IN', {
            timeZone: 'Asia/Kolkata',
            hour: '2-digit',
            minute: '2-digit',
            second: '2-digit',
            hour12: true,
        });
    } catch (_) {
        return '—';
    }
}

window._dynSelActiveTab = window._dynSelActiveTab || 'intraday';
window._dynSelLastPayload = window._dynSelLastPayload || null;
window._dynSelWalkforwardPayload = window._dynSelWalkforwardPayload || null;

function setDynamicSelectorTab(tabName) {
    window._dynSelActiveTab = (tabName === 'swing' || tabName === 'walkforward') ? tabName : 'intraday';
    const tabs = [
        ['dynSelTabIntraday', 'intraday'],
        ['dynSelTabSwing', 'swing'],
        ['dynSelTabOutcomes', 'walkforward'],
    ];
    tabs.forEach(([id, key]) => {
        const btn = document.getElementById(id);
        if (!btn) return;
        const active = window._dynSelActiveTab === key;
        btn.style.background = active ? 'var(--accent-brand-soft)' : 'transparent';
        btn.style.color = active ? 'var(--accent-brand)' : 'var(--text-2)';
        btn.style.borderColor = active ? 'var(--border-strong)' : 'var(--border-subtle)';
        btn.style.fontWeight = active ? '700' : '600';
    });
    if (window._dynSelLastPayload) {
        _renderDynamicSelector(window._dynSelLastPayload);
    } else if (window._dynSelActiveTab === 'walkforward' && window._dynSelWalkforwardPayload) {
        _renderDynamicSelector({ status: 'STANDBY', top_selections: [] });
    }
}

async function fetchDynamicSelectorTelemetry() {
    try {
        const [dailyRes, wfRes] = await Promise.all([
            fetchWithTimeout(`${API}/api/selector/daily`, {}, 15000),
            fetchWithTimeout(`${API}/api/selector/walkforward`, {}, 15000).catch(() => null),
        ]);
        if (wfRes && wfRes.ok) {
            const wfPayload = await parseJsonResponse(wfRes);
            if (wfPayload && typeof wfPayload === 'object') {
                window._dynSelWalkforwardPayload = wfPayload;
                _updateDynamicWalkforwardBadge(wfPayload);
            }
        }
        if (dailyRes && dailyRes.ok) {
            const payload = await parseJsonResponse(dailyRes);
            if (payload && typeof payload === 'object') {
                _renderDynamicSelector(payload);
            }
        }
    } catch (e) {
        console.debug('Dynamic selector fetch skipped:', e);
    }
}

function _updateDynamicWalkforwardBadge(wf) {
    const wfMeta = document.getElementById('dynSelWalkforwardMeta');
    if (!wfMeta || !wf || typeof wf !== 'object') return;
    const total = Number(wf.total_tracked || 0);
    const resolved = Number(wf.resolved_count || 0);
    const wr = Number(wf.win_rate_pct || 0);
    const avgRet = Number(wf.avg_return_pct || 0);
    if (total === 0) {
        wfMeta.textContent = 'Tracked Outcomes: 0 logged yet';
        return;
    }
    if (resolved > 0) {
        const sign = avgRet >= 0 ? '+' : '';
        wfMeta.textContent = `Tracked: ${resolved}/${total} resolved · ${wr.toFixed(1)}% WR · Avg ${sign}${avgRet.toFixed(2)}%`;
    } else {
        wfMeta.textContent = `Tracked: ${total} open selection(s) awaiting post-close evaluation`;
    }
}

function _renderDynamicSelector(data) {
    const body = document.getElementById('dynSelBody');
    const phaseBadge = document.getElementById('dynSelPhaseBadge');
    const funnelMeta = document.getElementById('dynSelFunnelMeta');
    if (!body) return;

    if (!data || typeof data !== 'object' || !data.status) {
        fetchDynamicSelectorTelemetry();
        return;
    }
    window._dynSelLastPayload = data;
    if (!window._dynSelWalkforwardPayload) {
        fetchWithTimeout(`${API}/api/selector/walkforward`, {}, 12000)
            .then(r => (r && r.ok ? parseJsonResponse(r) : null))
            .then(wf => {
                if (wf && typeof wf === 'object') {
                    window._dynSelWalkforwardPayload = wf;
                    _updateDynamicWalkforwardBadge(wf);
                }
            })
            .catch(() => {});
    } else {
        _updateDynamicWalkforwardBadge(window._dynSelWalkforwardPayload);
    }

    const activeTab = window._dynSelActiveTab || 'intraday';
    const intradayPicks = Array.isArray(data.intraday_rankings)
        ? data.intraday_rankings
        : (Array.isArray(data.top_selections) ? data.top_selections : []);
    const swingPicks = Array.isArray(data.swing_rankings) ? data.swing_rankings : [];

    const intraBtn = document.getElementById('dynSelTabIntraday');
    const swingBtn = document.getElementById('dynSelTabSwing');
    if (intraBtn) intraBtn.textContent = `Intraday (${intradayPicks.length}/5)`;
    if (swingBtn) swingBtn.textContent = `Swing (${swingPicks.length}/5)`;

    const rawStatus = activeTab === 'swing'
        ? String(data.swing_status || (swingPicks.length ? 'ACTIVE' : 'NO_TRADE')).toUpperCase()
        : String(data.intraday_status || data.status || 'STANDBY').toUpperCase();
    const displayPhase = String(data.current_market_phase || data.phase || 'STANDBY').replace(/_/g, ' ');
    const stats = data.universe_stats || {};
    const totalU = Number(stats.universe_total || 0);
    const eligibleU = Number(stats.eligible_count || 0);
    const stageA = Number(data.stage_a_count || 0);
    const stageB = Number(data.stage_b_count || 0);

    if (phaseBadge) {
        phaseBadge.textContent = rawStatus === 'NO_TRADE' ? `NO TRADE · ${displayPhase}` : `${rawStatus} · ${displayPhase}`;
        if (rawStatus === 'NO_TRADE') {
            phaseBadge.style.background = 'var(--warn-soft, rgba(245,158,11,0.12))';
            phaseBadge.style.color = 'var(--warn, #d97706)';
        } else if (rawStatus === 'MARKET_CLOSED' || displayPhase === 'MARKET CLOSED') {
            phaseBadge.style.background = 'var(--tb-surface)';
            phaseBadge.style.color = 'var(--text-2)';
        } else {
            phaseBadge.style.background = 'var(--bull-soft, rgba(16,185,129,0.12))';
            phaseBadge.style.color = 'var(--bull, #10b981)';
        }
    }

    if (funnelMeta) {
        const bm = data.benchmark || {};
        const bmTxt = bm.change_pct != null ? ` · NIFTY ${Number(bm.change_pct) >= 0 ? '+' : ''}${Number(bm.change_pct).toFixed(2)}%` : '';
        funnelMeta.textContent = `${totalU || eligibleU} Screened → ${stageA} Stage A → ${stageB} Stage B → ${intradayPicks.length} Intra / ${swingPicks.length} Swing${bmTxt}`;
    }

    if (activeTab === 'walkforward') {
        const wf = window._dynSelWalkforwardPayload || {};
        const rows = Array.isArray(wf.recent) ? wf.recent : [];
        if (!rows.length) {
            body.innerHTML = '<div style="padding:0.75rem;border-radius:6px;background:var(--surface-2);border:1px solid var(--border-subtle);color:var(--text-2);font-size:0.78rem;">No daily selection outcomes recorded yet.</div>';
            return;
        }
        const wfRows = rows.slice(0, 20);
        const wfHtml = wfRows.map((r) => {
            const ret = r.realized_return_pct != null ? Number(r.realized_return_pct) : null;
            const retTxt = ret != null ? `${ret >= 0 ? '+' : ''}${ret.toFixed(2)}%` : '—';
            const retCol = ret == null ? 'var(--text-2)' : (ret >= 0 ? 'var(--bull)' : 'var(--bear)');
            const dirCol = String(r.direction || 'LONG').toUpperCase() === 'LONG' ? 'var(--bull)' : 'var(--bear)';
            const hLabel = String(r.horizon || 'INTRADAY').toUpperCase();
            return `<tr style="border-bottom:1px solid var(--border-subtle);">
                <td style="font-family:var(--font-num);font-variant-numeric:tabular-nums;white-space:nowrap;">${_escHtml(r.selection_date || '—')}</td>
                <td style="font-size:0.68rem;font-weight:700;color:var(--accent-brand);">${_escHtml(hLabel)}</td>
                <td><b>${_escHtml(r.symbol || '—')}</b> <span style="font-size:0.68rem;color:var(--text-2);">${_escHtml(r.sector || '')}</span></td>
                <td style="font-weight:700;color:${dirCol};">${_escHtml(r.direction || '—')}</td>
                <td style="font-size:0.72rem;color:var(--text-2);">${_escHtml(r.strategy || '—')}</td>
                <td style="font-family:var(--font-num);font-variant-numeric:tabular-nums;">${Number(r.opportunity_score || 0).toFixed(1)}</td>
                <td style="font-family:var(--font-num);font-variant-numeric:tabular-nums;">
                    <div>E:₹${Number(r.entry_ref || 0).toFixed(2)}</div>
                    <div style="font-size:0.68rem;color:var(--text-2);">SL:₹${Number(r.stop_loss || 0).toFixed(2)} · T:₹${Number(r.target || 0).toFixed(2)}</div>
                </td>
                <td style="font-family:var(--font-num);font-weight:700;">${_escHtml(r.outcome_status || 'OPEN')}</td>
                <td style="font-family:var(--font-num);font-variant-numeric:tabular-nums;font-weight:700;color:${retCol};">${retTxt}</td>
            </tr>`;
        }).join('');
        const wfMobile = wfRows.map((r) => {
            const ret = r.realized_return_pct != null ? Number(r.realized_return_pct) : null;
            const retTxt = ret != null ? `${ret >= 0 ? '+' : ''}${ret.toFixed(2)}%` : '—';
            const retCol = ret == null ? 'var(--text-2)' : (ret >= 0 ? 'var(--bull)' : 'var(--bear)');
            const dirCol = String(r.direction || 'LONG').toUpperCase() === 'LONG' ? 'var(--bull)' : 'var(--bear)';
            const hLabel = String(r.horizon || 'INTRADAY').toUpperCase();
            return `<div class="dyn-sel-mcard">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:0.4rem;flex-wrap:wrap;">
                    <span style="font-weight:700;color:var(--text-1);">${_escHtml(r.symbol || '—')} <span style="font-size:0.68rem;color:var(--accent-brand);">${_escHtml(hLabel)}</span></span>
                    <span style="font-family:var(--font-num);font-variant-numeric:tabular-nums;font-weight:700;color:${retCol};">${_escHtml(r.outcome_status || 'OPEN')} · ${retTxt}</span>
                </div>
                <div style="font-size:0.7rem;color:var(--text-2);display:flex;justify-content:space-between;flex-wrap:wrap;gap:0.35rem;">
                    <span><b style="color:${dirCol};">${_escHtml(r.direction || '—')}</b> · ${_escHtml(r.strategy || '—')}</span>
                    <span style="font-family:var(--font-num);font-variant-numeric:tabular-nums;">${_escHtml(r.selection_date || '—')} · Score ${Number(r.opportunity_score || 0).toFixed(1)}</span>
                </div>
                <div style="font-family:var(--font-num);font-variant-numeric:tabular-nums;font-size:0.7rem;color:var(--text-2);">
                    E:₹${Number(r.entry_ref || 0).toFixed(2)} · SL:₹${Number(r.stop_loss || 0).toFixed(2)} · T:₹${Number(r.target || 0).toFixed(2)}
                </div>
            </div>`;
        }).join('');
        body.innerHTML = `<div class="dyn-sel-table-wrap"><table class="dyn-sel-table">
            <thead><tr style="border-bottom:1px solid var(--border-strong);color:var(--text-2);font-size:0.68rem;text-transform:uppercase;letter-spacing:0.04em;">
                <th>Date</th><th>Horizon</th><th>Stock</th><th>Dir</th><th>Strategy</th><th>Score</th><th>Entry / SL / Target</th><th>Outcome</th><th>Return</th>
            </tr></thead><tbody>${wfHtml}</tbody></table></div><div class="dyn-sel-mobile-list">${wfMobile}</div>`;
        return;
    }

    const picks = activeTab === 'swing' ? swingPicks : intradayPicks;

    if (!picks.length) {
        const emptyReason = activeTab === 'swing'
            ? (data.swing_no_trade_reason || 'No Swing opportunities met daily EMA, ADX, R:R (>= 1.5x), and liquidity gates today. Zero forced trades (NO_TRADE).')
            : (rawStatus === 'NO_TRADE'
                ? 'No Intraday stocks qualified strict momentum, liquidity, R:R (>= 1.5x), and freshness gates today. Zero forced trades (NO_TRADE).'
                : (data.no_trade_reason || `Dynamic selector is in ${displayPhase} mode. Next market-hours cycle will populate top 0–5 candidates.`));
        body.innerHTML = `<div style="padding:0.75rem;border-radius:6px;background:var(--surface-2);border:1px solid var(--border-subtle);color:var(--text-2);font-size:0.78rem;">${_escHtml(emptyReason)}</div>`;
        return;
    }

    const rowsHtml = picks.map((p) => {
        const dir = String(p.direction || 'LONG').toUpperCase();
        const dirColor = dir === 'LONG' ? 'var(--bull, #10b981)' : 'var(--bear, #e11d48)';
        const execStatus = String(p.execution_status || 'WATCHLIST_CANDIDATE').toUpperCase();
        const isConfirmed = execStatus === 'CONFIRMED_ENTRY';
        const execBg = isConfirmed ? 'var(--bull-soft)' : 'var(--accent-brand-soft)';
        const execColor = isConfirmed ? 'var(--bull)' : 'var(--accent-brand)';
        const execLbl = isConfirmed ? 'CONFIRMED' : 'WATCHLIST';

        const fresh = String(p.quote_freshness || 'UNKNOWN').toUpperCase();
        const freshColor = fresh === 'LIVE' ? 'var(--bull)' : (fresh === 'STALE' || fresh === 'MISSING' ? 'var(--bear)' : 'var(--warn)');

        const bd = p.score_breakdown || {};
        const bdSummary = Object.entries(bd)
            .map(([k, v]) => `${k.replace(/_/g, ' ')}: ${Number((v && v.score) || 0).toFixed(0)}`)
            .join(' | ');

        const exchTs = _formatSelectorTs(p.exchange_timestamp);
        const recvTs = _formatSelectorTs(p.backend_received_at);

        return `<tr style="border-bottom:1px solid var(--border-subtle);">
            <td style="font-family:var(--font-num);font-variant-numeric:tabular-nums;font-weight:700;color:var(--text-3);white-space:nowrap;">#${Number(p.rank || 0)}</td>
            <td>
                <div style="font-weight:700;color:var(--text-1);">${_escHtml(p.symbol || '—')}</div>
                <div style="font-size:0.67rem;color:var(--text-2);">${_escHtml(p.sector || 'Others')} · ${_escHtml(p.holding_window || (activeTab === 'swing' ? '3–8D' : 'Intraday'))}</div>
            </td>
            <td>
                <span style="font-size:0.66rem;font-weight:700;padding:2px 6px;border-radius:4px;background:${execBg};color:${execColor};white-space:nowrap;" title="${execStatus}">${execLbl}</span>
            </td>
            <td style="font-family:var(--font-num);font-variant-numeric:tabular-nums;font-weight:700;color:var(--accent-brand);" title="${_escHtml(bdSummary)}">${Number(p.opportunity_score || 0).toFixed(1)}</td>
            <td>
                <span style="font-weight:700;color:${dirColor};">${_escHtml(dir)}</span>
                <div style="font-size:0.67rem;color:var(--text-2);">${_escHtml(p.strategy_name || '—')}</div>
            </td>
            <td style="font-family:var(--font-num);font-variant-numeric:tabular-nums;white-space:nowrap;">
                <div style="font-weight:600;color:var(--text-1);">₹${Number(p.ltp || 0).toFixed(2)}</div>
                <div style="font-size:0.67rem;color:var(--text-2);">RVOL ${Number(p.relative_volume || 0).toFixed(1)}x</div>
            </td>
            <td style="font-family:var(--font-num);font-variant-numeric:tabular-nums;font-size:0.71rem;white-space:nowrap;">
                <div><span style="color:var(--text-1);">E:₹${Number(p.entry_ref || 0).toFixed(2)}</span> · <span style="color:var(--text-2);">R:R ${Number(p.risk_reward || 0).toFixed(2)}x</span></div>
                <div><span style="color:var(--bear);">SL:₹${Number(p.stop_loss || 0).toFixed(2)}</span> · <span style="color:var(--bull);">T:₹${Number(p.target || 0).toFixed(2)}</span></div>
            </td>
            <td style="font-size:0.71rem;color:var(--text-2);max-width:210px;white-space:normal;line-height:1.35;">${_escHtml(p.selection_explanation || '—')}</td>
            <td style="font-family:var(--font-num);font-variant-numeric:tabular-nums;font-size:0.67rem;white-space:nowrap;">
                <div style="font-weight:700;color:${freshColor};">${_escHtml(fresh)} · ${_escHtml(p.provider_source || '')}</div>
                <div style="color:var(--text-2);" title="Exchange Timestamp">Exch: ${exchTs}</div>
                <div style="color:var(--text-3);" title="Backend Receipt Timestamp">Rx: ${recvTs}</div>
            </td>
        </tr>`;
    }).join('');

    const mobileCardsHtml = picks.map((p) => {
        const dir = String(p.direction || 'LONG').toUpperCase();
        const dirColor = dir === 'LONG' ? 'var(--bull, #10b981)' : 'var(--bear, #e11d48)';
        const execStatus = String(p.execution_status || 'WATCHLIST_CANDIDATE').toUpperCase();
        const isConfirmed = execStatus === 'CONFIRMED_ENTRY';
        const execBg = isConfirmed ? 'var(--bull-soft)' : 'var(--accent-brand-soft)';
        const execColor = isConfirmed ? 'var(--bull)' : 'var(--accent-brand)';
        const execLbl = isConfirmed ? 'CONFIRMED' : 'WATCHLIST';
        const fresh = String(p.quote_freshness || 'UNKNOWN').toUpperCase();
        const freshColor = fresh === 'LIVE' ? 'var(--bull)' : (fresh === 'STALE' || fresh === 'MISSING' ? 'var(--bear)' : 'var(--warn)');
        const exchTs = _formatSelectorTs(p.exchange_timestamp);
        const recvTs = _formatSelectorTs(p.backend_received_at);
        return `<div class="dyn-sel-mcard">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:0.4rem;flex-wrap:wrap;">
                <span style="font-weight:700;color:var(--text-1);"><span style="font-family:var(--font-num);color:var(--text-3);margin-right:4px;">#${Number(p.rank || 0)}</span>${_escHtml(p.symbol || '—')} <span style="font-size:0.68rem;font-weight:500;color:var(--text-2);">(${_escHtml(p.sector || 'Others')})</span></span>
                <span style="display:inline-flex;align-items:center;gap:0.4rem;">
                    <span style="font-family:var(--font-num);font-variant-numeric:tabular-nums;font-weight:700;color:var(--accent-brand);">${Number(p.opportunity_score || 0).toFixed(1)}</span>
                    <span style="font-size:0.64rem;font-weight:700;padding:2px 6px;border-radius:4px;background:${execBg};color:${execColor};">${execLbl}</span>
                </span>
            </div>
            <div style="display:flex;justify-content:space-between;align-items:center;gap:0.4rem;flex-wrap:wrap;font-size:0.72rem;">
                <span><b style="color:${dirColor};">${_escHtml(dir)}</b> · <span style="color:var(--text-2);">${_escHtml(p.strategy_name || '—')}</span></span>
                <span style="font-family:var(--font-num);font-variant-numeric:tabular-nums;color:var(--text-1);">₹${Number(p.ltp || 0).toFixed(2)} <span style="color:var(--text-2);">· ${Number(p.relative_volume || 0).toFixed(1)}x RVOL</span></span>
            </div>
            <div style="font-family:var(--font-num);font-variant-numeric:tabular-nums;font-size:0.7rem;display:flex;flex-wrap:wrap;gap:0.45rem;color:var(--text-2);">
                <span style="color:var(--text-1);">E:₹${Number(p.entry_ref || 0).toFixed(2)}</span>
                <span style="color:var(--bear);">SL:₹${Number(p.stop_loss || 0).toFixed(2)}</span>
                <span style="color:var(--bull);">T:₹${Number(p.target || 0).toFixed(2)}</span>
                <span>R:R ${Number(p.risk_reward || 0).toFixed(2)}x</span>
            </div>
            <div style="font-size:0.7rem;color:var(--text-2);line-height:1.35;">${_escHtml(p.selection_explanation || '—')}</div>
            <div style="font-family:var(--font-num);font-variant-numeric:tabular-nums;font-size:0.65rem;color:var(--text-3);display:flex;justify-content:space-between;flex-wrap:wrap;gap:0.3rem;">
                <span style="font-weight:700;color:${freshColor};">${_escHtml(fresh)} · ${_escHtml(p.provider_source || '')}</span>
                <span>Exch: ${exchTs} · Rx: ${recvTs}</span>
            </div>
        </div>`;
    }).join('');

    body.innerHTML = `<div class="dyn-sel-table-wrap"><table class="dyn-sel-table">
        <thead>
            <tr style="border-bottom:1px solid var(--border-strong);color:var(--text-2);font-size:0.66rem;text-transform:uppercase;letter-spacing:0.04em;">
                <th>Rank</th>
                <th>Stock</th>
                <th>State</th>
                <th>Score</th>
                <th>Signal / Strategy</th>
                <th>LTP / RVOL</th>
                <th>Entry / SL / Target</th>
                <th>Selection Reason</th>
                <th>Freshness &amp; Timestamps</th>
            </tr>
        </thead>
        <tbody>${rowsHtml}</tbody>
    </table></div><div class="dyn-sel-mobile-list">${mobileCardsHtml}</div>`;
}

function _renderGuardrails(grd) {



    const el = document.getElementById('cockpitGuardrailsInner');



    if (!el) return;







    const mood = grd.mood || 'NEUTRAL';



    // mood_score is null when the backend has no live score (feed down or no
    // usable data). Don't fabricate a neutral 50/100 — render an explicit dash.
    const scoreFinite = grd.mood_score != null && Number.isFinite(Number(grd.mood_score));


    const score = scoreFinite ? Number(grd.mood_score).toFixed(1) : null;



    const moodColor = mood === 'BULLISH' ? 'var(--green)' : mood === 'BEARISH' ? 'var(--red)' : mood === 'CAUTIOUS' ? '#f59e0b' : '#22d3ee';



    const feed = grd.feed_status || {};



    if (typeof feed === 'string') {
        feed = { state: feed };
    }
    const feedState = feed.state || 'UNKNOWN';



    const feedColor = (feedState === 'LIVE' || feedState === 'CURRENT')
        ? 'var(--green)'
        : (feedState === 'EOD' || feedState === 'CLOSED' || feedState === 'STANDBY')
            ? '#22d3ee'
            : (feedState === 'DELAYED' ? '#f59e0b' : 'var(--red)');



    const regime = grd.regime_summary || {};



    const bsplit = grd.breadth_split || {};



    const breadth = bsplit.breadth || {};



    const sigBias = bsplit.signal_bias || {};







    const sectorAvg = grd.sector_avg_pct;



    const whyHint = grd.why_market_hint || '';







    el.innerHTML = `



        <div class="guardrail-row">



            <span class="guardrail-key">Mood</span>



            <span class="guardrail-val" style="color:${moodColor}">${mood} ${score != null ? `${score}/100` : '— (no live score)'}</span>



        </div>



        <div class="guardrail-row">



            <span class="guardrail-key">Feed</span>



            <span class="guardrail-val" style="color:${feedColor}">${feedState}${feed.age_seconds != null ? ` (${feed.age_seconds}s ago)` : ''}</span>



        </div>



        <div class="guardrail-row">



            <span class="guardrail-key">Dominant Regime</span>



            <span class="guardrail-val">${regime.dominant || '—'} (${(regime.pct_trending || 0).toFixed(0)}% trending)</span>



        </div>



        <div class="guardrail-row">



            <span class="guardrail-key">Market Breadth</span>



            <span class="guardrail-val" style="color:${(breadth.label || '') === 'BULLISH' ? 'var(--green)' : (breadth.label || '') === 'BEARISH' ? 'var(--red)' : '#22d3ee'}">${breadth.label || '—'} ${breadth.score != null ? `(${Number(breadth.score).toFixed(0)}%)` : ''}</span>



        </div>



        <div class="guardrail-row">



            <span class="guardrail-key">Signal Bias</span>



            <span class="guardrail-val" style="color:${(sigBias.label || '') === 'BULLISH' ? 'var(--green)' : (sigBias.label || '') === 'BEARISH' ? 'var(--red)' : '#22d3ee'}">${sigBias.label || '—'} ${sigBias.score != null ? `(${Number(sigBias.score).toFixed(0)}%)` : ''}</span>



        </div>



        ${sectorAvg != null ? `



        <div class="guardrail-row">



            <span class="guardrail-key">Sector avg (cache)</span>



            <span class="guardrail-val">${Number(sectorAvg) >= 0 ? '+' : ''}${Number(sectorAvg).toFixed(2)}%</span>



        </div>` : ''}



        ${whyHint ? `<div class="why-market-hint" title="Why market looks this way">${whyHint}</div>` : ''}



    `;



}







function _renderLearningOverlay(overlay) {



    const el = document.getElementById('cockpitLearningInner');



    if (!el) return;







    if (!overlay) {



        el.innerHTML = '<span class="cockpit-skeleton">No closed paper trades yet — learning stats start after the first close.</span>';



        return;



    }







    const wrColor = overlay.overall_win_rate >= 55 ? 'var(--green)' : overlay.overall_win_rate >= 45 ? '#f59e0b' : 'var(--red)';


    // model_accuracy is the win rate of the high-confidence subset, not overall
    // accuracy. Ship the caveat in the UI instead of leaving a bare percentage.
    const accVal = overlay.model_accuracy;
    const accLabel = overlay.model_accuracy_label || 'high-confidence subset win rate';
    const accBasis = overlay.model_accuracy_basis_trades;
    const accNote = `* ${accLabel}${accBasis != null ? ` (${accBasis} trades)` : ''} — not overall accuracy.`;


    const smallSampleNote = overlay.small_sample
        ? `<div class="phase2-calib-note" style="color:#f59e0b;">Small sample: ${overlay.sample_size} closed trade${Number(overlay.sample_size) === 1 ? '' : 's'} — under ${overlay.min_sample || 10}. Stats are provisional.</div>`
        : '';







    const p2 = overlay.phase2_note



        ? `<div class="phase2-calib-note">${overlay.phase2_note}</div>`



        : '';







    el.innerHTML = `



        <div class="learning-advisory-text" style="margin-bottom:0.4rem;">${overlay.advisory}</div>



        ${smallSampleNote}


        ${p2}



        <div class="learning-stat-row">



            <span class="learning-stat-key" title="Resolved closed trades recorded in the AI feedback-loop outcome table">Feedback Sample</span>



            <span class="learning-stat-val">${overlay.total_learnt_trades}</span>



        </div>



        <div class="learning-stat-row">



            <span class="learning-stat-key">Win Rate</span>



            <span class="learning-stat-val" style="color:${wrColor}">${overlay.overall_win_rate != null ? `${Number(overlay.overall_win_rate).toFixed(1)}%` : '—'}</span>



        </div>



        <div class="learning-stat-row">



            <span class="learning-stat-key">Model Accuracy*</span>



            <span class="learning-stat-val" title="${accNote}">${accVal != null ? `${Number(accVal).toFixed(1)}%` : '—'}</span>



        </div>



        <div class="learning-stat-row">



            <span class="learning-stat-key">Best Regime</span>



            <span class="learning-stat-val">${overlay.best_regime || 'UNKNOWN'}</span>



        </div>



        <div class="phase2-calib-note">${accNote}</div>



    `;



}







function _renderTopSetups(setups, meta) {



    const grid = document.getElementById('cockpitSetupsGrid');



    const countBadge = document.getElementById('cockpitTopCount');



    const metaLabel = document.getElementById('cockpitRankMeta');







    if (countBadge) countBadge.textContent = setups.length;



    if (metaLabel) {



        const total = meta.total_tracked || 0;



        const actionable = meta.actionable || 0;



        const blocked = meta.blocked_high_quality || 0;



        const ver = meta.scoring_version || '';



        const sessionTag = meta.session_state === 'EOD' ? ' · Last Session' : '';
        // Fall back rows are only useful if the UI says where they came from.
        // "high-QS candidates" was a guess that fit exactly one of four paths.
        const fallbackLabels = {
            blocked_high_quality: 'fallback: blocked high-QS names',
            swing_shortlist: 'fallback: swing shortlist',
            persisted_signals: 'fallback: last persisted signals',
            off_hours_rows: 'fallback: last session rows'
        };
        const fallbackSource = meta.fallback_source || '';
        let fallbackNote = '';
        if (meta.fallback_applied || fallbackSource) {
            const label = fallbackLabels[fallbackSource]
                || (fallbackSource ? `fallback: ${fallbackSource}` : 'fallback active');
            fallbackNote = ` · ${label}`;
        }
        const carriedOver = Number(meta.carried_over || 0);
        if (carriedOver > 0) {
            fallbackNote += ` · ${carriedOver} carried over (not actionable)`;
        }
        metaLabel.textContent = `${actionable} actionable / ${total} tracked (${blocked} blocked)${sessionTag}${fallbackNote}${ver ? ` · ${ver}` : ''}`;



    }



    if (!grid) return;







    if (setups.length === 0) {
        const isClosed = meta.session_state === 'EOD' || (typeof _isNseMarketOpen === 'function' ? !_isNseMarketOpen() : false);
        let msg = 'No high-quality actionable setups right now. Market may be in SKIP zone or regime gate active.';
        let title = '🎯 No Actionable Setups Right Now';
        if (isClosed) {
            title = '🌙 Market Closed (EOD Session)';
            if (meta.stale_scan_rejected && meta.last_scan_date) {
                msg = `Prior scan (${meta.last_scan_date}) expired. Today's EOD swing scan is pending/processing.`;
            } else {
                msg = 'Intraday session ended. Fresh daily swing setups will appear once EOD scan completes.';
            }
        } else if (meta.message) {
            msg = meta.message;
        }
        grid.innerHTML = `
            <div style="grid-column: 1 / -1; background: rgba(255,255,255,0.02); border: 1px dashed rgba(255,255,255,0.12); border-radius: 8px; padding: 2rem 1.5rem; text-align: center;">
                <div style="font-size: 1.05rem; font-weight: 700; color: #94a3b8; margin-bottom: 6px;">
                    ${title}
                </div>
                <div style="font-size: 0.82rem; color: #64748b; line-height: 1.5;">
                    ${_escHtml(msg)}
                </div>
            </div>
        `;
        return;
    }







    const isCrypto = sym => sym.includes('/');



    const curr = sym => isCrypto(sym) ? '$' : '₹';



    const fmtP = (sym, v) => v != null ? `${curr(sym)}${Number(v).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : '—';







    grid.innerHTML = setups.map(s => {



        const isShort = s.signal === 'SHORT';



        const signalClass = isShort ? 'short' : 'long';



        let cardClass = isShort ? 'short-card' : '';
        if (s.stale) cardClass += ' stale-card';



        const blockersHtml = s.blockers && s.blockers.length > 0



            ? `<div class="cs-blocker">⚠ ${s.blockers.map(b => `<span class="cs-blocker-chip">${b.replace(/_/g, ' ')}</span>`).join('')}</div>`



            : '';







        const qColor = s.quality_grade === 'A' ? '#10b981' : s.quality_grade === 'B' ? '#818cf8' : s.quality_grade === 'C' ? '#f59e0b' : '#6b7094';







        const cal = s.calibration || {};



        const band = cal.confidence_band || 'Balanced';



        const bandStyle = band === 'Aggressive' ? 'background:rgba(16,185,129,0.15);color:#10b981;border-color:rgba(16,185,129,0.4);'



            : band === 'Conservative' ? 'background:rgba(245,158,11,0.12);color:#f59e0b;border-color:rgba(245,158,11,0.35);'



            : 'background:rgba(148,163,184,0.12);color:#94a3b8;border-color:rgba(148,163,184,0.3);';



        const histNote = cal.historical_note



            ? `<div class="cs-calib-hint" title="Advisory — from paper trades">${cal.historical_note}</div>`



            : '';







        const rx = s.rank_explain || {};



        const tops = (rx.top_contributors || []).slice(0, 2).map(t => `${t.factor} +${t.points}`).join(' · ');



        const ptot = rx.penalty_total != null && Number(rx.penalty_total) > 0



            ? ` · penalties −${Number(rx.penalty_total).toFixed(0)}`



            : '';



        const explainLine = (tops || rx.base_blend != null)



            ? `<div class="cs-explain-line" title="Phase 5 rank breakdown">Blend ${rx.base_blend != null ? rx.base_blend : '—'}${ptot}${tops ? ` · ${tops}` : ''}</div>`



            : '';







        const cfactors = (s.confluence_factors || []).join(' · ');



        const confLine = s.confluence_score != null



            ? `<div class="cs-conf-line" title="Advisory confluence: ${cfactors || 'factors'}">Confluence ${Number(s.confluence_score)}${cfactors ? ` · ${(s.confluence_factors || []).slice(0, 2).join(', ')}` : ''}</div>`



            : '';







        const pct = s.setup_percentile != null



            ? `<span class="cs-pct-badge">P${Number(s.setup_percentile).toFixed(0)}</span>`



            : '';







        // Phase 3: freshness badge



        let freshBadge = '';

        const chaseBadge = s.chase_risk
            ? `<span class="cs-fresh-badge" style="background:rgba(245,158,11,0.15);color:#fbbf24;border:1px solid rgba(245,158,11,0.45);" title="Price has moved ${Math.abs(Number(s.entry_distance_pct) || 0).toFixed(2)}% from the planned entry">CHASE ${Math.abs(Number(s.entry_distance_pct) || 0).toFixed(1)}%</span>`
            : '';

        const zoneBadge = (s.in_entry_zone || (s.entry_distance_pct != null && Math.abs(Number(s.entry_distance_pct)) <= 0.35))
            ? `<span class="cs-zone-badge" style="background:rgba(16,185,129,0.18);color:#34d399;border:1px solid rgba(16,185,129,0.45);font-size:11px;padding:1px 5px;border-radius:4px;margin-left:4px;font-weight:700;" title="Price is within optimal entry pocket (±0.35%)">IN ZONE</span>`
            : '';

        const volBadge = (s.volume_confirmed || (s.volume_ratio != null && Number(s.volume_ratio) >= 1.3))
            ? `<span class="cs-vol-badge" style="background:rgba(59,130,246,0.18);color:#60a5fa;border:1px solid rgba(59,130,246,0.35);font-size:11px;padding:1px 5px;border-radius:4px;margin-left:4px;font-weight:600;" title="Volume is ${Number(s.volume_ratio || 1.3).toFixed(1)}x 20-period average">VOL ${Number(s.volume_ratio || 1.3).toFixed(1)}x</span>`
            : '';



        if (s.stale) {



            freshBadge = `<span class="cs-fresh-badge" style="background:rgba(239,68,68,0.15);color:#f87171;border:1px solid rgba(239,68,68,0.45);" title="Signal data is stale — last session">STALE</span>`;



        } else if (s.data_age_min != null) {



            const age = Number(s.data_age_min);



            const freshColor = age <= 5 ? '#10b981' : age <= 15 ? '#f59e0b' : '#ef4444';



            const freshLabel = age <= 1 ? 'Live' : age < 60 ? `${age.toFixed(0)}m ago` : `${(age / 60).toFixed(1)}h ago`;



            freshBadge = `<span class="cs-fresh-badge" style="background:${freshColor}22;color:${freshColor};border:1px solid ${freshColor}55;" title="Data age">${freshLabel}</span>`;



        }

        const rrVal = s.risk_reward != null ? Number(s.risk_reward) : (parseFloat(String(s.rr || '').replace(/[^0-9.]/g, '')) || 0);
        const effVal = s.effective_rr != null ? Number(s.effective_rr) : null;
        const rrColor = rrVal >= 2.0 ? '#10b981' : (rrVal >= 1.5 ? '#38bdf8' : '#f59e0b');
        let rrDisplay = s.rr || (rrVal > 0 ? `1:${rrVal.toFixed(1)}` : '—');
        if (effVal != null && Math.abs(effVal - rrVal) >= 0.4) {
            const effColor = effVal >= 1.5 ? '#34d399' : (effVal >= 1.0 ? '#fbbf24' : '#f87171');
            rrDisplay += ` <span style="font-size:10px;color:${effColor};font-weight:600;" title="Live forward R:R from current price">(eff 1:${effVal.toFixed(1)})</span>`;
        }

        return `



            <div class="cockpit-setup-card ${cardClass}" onclick="openSymbolModal('${s.symbol}')" title="${s.thesis}">



                <div class="cs-header">



                    <span class="cs-symbol">${s.symbol}</span>



                    <span class="cs-signal-badge ${signalClass}">${s.signal}</span>



                    ${freshBadge}${chaseBadge}${zoneBadge}${volBadge}${s.session_badge ? `<span class="cs-pct-badge" style="background:rgba(99,102,241,0.22);color:#a5b4fc;border:1px solid rgba(99,102,241,0.4);font-size:11px;padding:1px 5px;border-radius:4px;margin-left:4px;">${s.session_badge}</span>` : ''}



                </div>



                <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:0.25rem;margin-bottom:0.15rem;">



                    <span class="cs-rank" title="Phase 5 composite (freshness + bias alignment − penalties)">Rank ${s.composite_rank} ${pct}</span>



                    <span class="cs-band-pill" style="${bandStyle}">${band}</span>



                    <span style="font-size: 0.72rem;font-weight:800;color:${qColor}">QS ${s.quality_score} · ${s.quality_grade}</span>



                </div>



                ${histNote}



                ${explainLine}



                ${confLine}



                <div class="cs-thesis">${s.thesis || 'Multi-factor swing setup'}</div>



                <div class="cs-levels">



                    <div class="cs-level"><span class="cs-level-key">Entry </span><span class="cs-level-val">${fmtP(s.symbol, s.entry)}</span></div>



                    <div class="cs-level"><span class="cs-level-key">SL </span><span class="cs-level-val">${fmtP(s.symbol, s.stop_loss)}</span></div>



                    <div class="cs-level"><span class="cs-level-key">TP </span><span class="cs-level-val">${fmtP(s.symbol, s.target)}</span></div>



                    <div class="cs-level"><span class="cs-level-key">R:R </span><span class="cs-level-val" style="color:${rrColor};font-weight:700;">${rrDisplay}</span></div>



                    <div class="cs-level"><span class="cs-level-key">${s.confidence_source === 'SETUP_STRENGTH' ? 'Strength ' : 'Conf '}</span><span class="cs-level-val">${s.confidence != null ? Number(s.confidence).toFixed(0) + '%' : '—'}</span></div>



                </div>



                ${blockersHtml}



            </div>



        `;



    }).join('');



}







function _renderAvoidList(list) {
    const el = document.getElementById('cockpitAvoidList');
    const countBadge = document.getElementById('cockpitAvoidCount');

    // Defensive: Avoid For Now is strictly for real risk blockers (regime, conflict, drift, event).
    // Filter out any internal missing level artifacts from rendering.
    const displayList = (list || []).filter(s => {
        const blockers = s.blockers || [];
        return !blockers.some(b => b === 'missing_or_invalid_levels' || b === 'missing or invalid levels');
    });

    if (countBadge) countBadge.textContent = displayList.length || '';
    if (!el) return;

    if (displayList.length === 0) {
        el.innerHTML = '<span class="cockpit-empty-msg">No high-quality blocked setups right now.</span>';
        return;
    }

    el.innerHTML = displayList.map(s => {



        const blockerChips = (s.blockers || ['gate']).map(b =>



            `<span class="avoid-blocker-chip">${b.replace(/_/g, ' ')}</span>`



        ).join('');



        return `



            <div class="avoid-row" onclick="openSymbolModal('${s.symbol}')" title="QS ${s.quality_score} — blocked: ${(s.blockers||[]).join(', ')}">



                <span class="avoid-sym">${s.symbol}</span>



                <div class="avoid-blockers">${blockerChips}</div>



                <span class="avoid-qs">QS ${s.quality_score}</span>



            </div>



        `;



    }).join('');



}







// ── Phase 3 Render Functions ──────────────────────────────────────────────────







function _renderPortfolioCaution(caution) {



    const el = document.getElementById('cockpitPortfolioCaution');



    if (!el) return;



    const level = caution.caution_level || 'LOW';



    const msg = caution.caution_message || '';



    if (level === 'LOW' && !msg) {



        el.style.display = 'none';



        return;



    }



    el.style.display = '';



    const bgColor = level === 'HIGH' ? 'rgba(239,68,68,0.12)' : 'rgba(245,158,11,0.10)';



    const borderColor = level === 'HIGH' ? '#ef4444' : '#f59e0b';



    const icon = level === 'HIGH' ? '⛔' : '⚠';



    el.style.background = bgColor;



    el.style.borderTop = `2px solid ${borderColor}`;



    el.innerHTML = `



        <span class="p3-caution-icon">${icon}</span>



        <span class="p3-caution-msg">${msg}</span>



        <span class="p3-caution-heat" style="color:${level === 'HIGH' ? '#ef4444' : '#f59e0b'}">Heat ${caution.heat_pct || 0}%</span>



    `;



}







function _renderDeltaPanel(delta) {



    const el = document.getElementById('cockpitDeltaPanel');



    if (!el) return;



    if (!delta) {



        el.innerHTML = '<span class="cockpit-skeleton">Waiting for first refresh cycle…</span>';



        return;



    }







    const hasAny = delta.new_longs.length || delta.new_shorts.length || delta.dropped.length



        || delta.improved.length || delta.degraded.length || delta.mood_shift;







    if (!hasAny) {



        el.innerHTML = '<span class="p3-delta-quiet">No significant changes since last refresh.</span>';



        return;



    }







    const prevTime = delta.prev_captured_at



        ? (() => { try { return new Date(delta.prev_captured_at).toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: true }); } catch (_) { return ''; } })()



        : '';







    const rows = [];



    if (delta.new_longs.length)



        rows.push(`<div class="p3-delta-row"><span class="p3-delta-label p3-new-long">New LONG</span><span class="p3-delta-syms">${delta.new_longs.join(', ')}</span></div>`);



    if (delta.new_shorts.length)



        rows.push(`<div class="p3-delta-row"><span class="p3-delta-label p3-new-short">New SHORT</span><span class="p3-delta-syms">${delta.new_shorts.join(', ')}</span></div>`);



    if (delta.dropped.length)



        rows.push(`<div class="p3-delta-row"><span class="p3-delta-label p3-dropped">Dropped</span><span class="p3-delta-syms">${delta.dropped.join(', ')}</span></div>`);



    if (delta.improved.length)



        rows.push(`<div class="p3-delta-row"><span class="p3-delta-label p3-improved">Improved QS</span><span class="p3-delta-syms">${delta.improved.map(x => `${x.symbol} +${x.qs_delta}`).join(', ')}</span></div>`);



    if (delta.degraded.length)



        rows.push(`<div class="p3-delta-row"><span class="p3-delta-label p3-degraded">Degraded QS</span><span class="p3-delta-syms">${delta.degraded.map(x => `${x.symbol} ${x.qs_delta}`).join(', ')}</span></div>`);



    if (delta.mood_shift)



        rows.push(`<div class="p3-delta-row"><span class="p3-delta-label p3-mood-shift">Mood Shift</span><span class="p3-delta-syms">${delta.mood_shift}</span></div>`);







    el.innerHTML = `



        ${prevTime ? `<div class="p3-delta-since">Changes since ${prevTime}</div>` : ''}



        ${rows.join('')}



    `;



}







function _renderSectorRotation(sectors) {



    const el = document.getElementById('cockpitSectorRotation');



    if (!el) return;



    if (!sectors || sectors.length === 0) {



        el.innerHTML = '<span class="cockpit-skeleton">No sector data yet.</span>';



        return;



    }



    el.innerHTML = sectors.map(s => {



        const isUp = s.direction === 'up';



        const color = isUp ? 'var(--green)' : 'var(--red)';



        const arrow = isUp ? '▲' : '▼';



        const pct = Number(s.pct_change);



        return `



            <div class="p3-sector-row">



                <span class="p3-sector-icon">${s.icon || '📊'}</span>



                <span class="p3-sector-name">${s.name}</span>



                <span class="p3-sector-pct" style="color:${color}">${arrow} ${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%</span>



            </div>



        `;



    }).join('');



}







function _renderIndexLeadership(leadership) {



    const el = document.getElementById('cockpitIndexLeadership');



    if (!el) return;



    const entries = Object.entries(leadership);



    if (entries.length === 0) {



        el.innerHTML = '<span class="cockpit-skeleton">Index data loading…</span>';



        return;



    }



    el.innerHTML = entries.map(([name, d]) => {



        const pct = Number(d.pct_change || 0);



        const pctColor = pct >= 0 ? 'var(--green)' : 'var(--red)';



        const trendColor = d.trend === 'BULLISH' ? 'var(--green)' : d.trend === 'BEARISH' ? 'var(--red)' : '#94a3b8';



        const shortName = name.replace('NIFTY 50', 'NIFTY').replace('BANKNIFTY', 'BNKN');



        return `



            <div class="p3-index-row">



                <span class="p3-index-name">${shortName}</span>



                <span class="p3-index-close">₹${Number(d.close || 0).toLocaleString('en-IN', { maximumFractionDigits: 0 })}</span>



                <span class="p3-index-pct" style="color:${pctColor}">${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%</span>



                <span class="p3-index-regime" style="color:${trendColor}">${d.trend || '—'}</span>



            </div>



        `;



    }).join('');



}







// ── Phase 4: Watchlist ────────────────────────────────────────────────────────







function _saveWatchlist() {



    localStorage.setItem('tradeai_watchlist', JSON.stringify([..._watchlist]));



}







function toggleWatchlist(symbol) {



    if (_watchlist.has(symbol)) {



        _watchlist.delete(symbol);



    } else {



        _watchlist.add(symbol);



    }



    _saveWatchlist();



    _renderWatchlistPanel();



    // Re-render signals so pin icons update



    renderSignals(allSignals);



}







function _renderWatchlistPanel() {



    const el = document.getElementById('cockpitWatchlist');



    if (!el) return;



    const countBadge = document.getElementById('cockpitWatchlistCount');



    const pins = [..._watchlist];



    if (countBadge) countBadge.textContent = pins.length || '';



    if (pins.length === 0) {



        el.innerHTML = '<span class="p4-watchlist-empty">No pinned symbols. Click ★ on any signal card to pin.</span>';



        return;



    }



    // Match pinned symbols against current signals (normalize .NS suffixes)
    const sigMap = {};
    allSignals.forEach(s => {
        if (!s || !s.symbol) return;
        const raw = String(s.symbol).toUpperCase();
        sigMap[raw] = s;
        sigMap[raw.replace(/\.NS$/i, '')] = s;
    });

    el.innerHTML = pins.map(sym => {
        const cleanPin = String(sym || '').toUpperCase().replace(/\.NS$/i, '');
        const s = sigMap[String(sym || '').toUpperCase()] || sigMap[cleanPin];



        const sig = s ? String(s.signal || 'HOLD').toUpperCase() : '—';



        const qs = s ? Number(s.quality_score || 0) : null;



        const conf = s ? Number(s.confidence || 0) : null;



        const sigColor = sig === 'LONG' ? 'var(--green)' : sig === 'SHORT' ? 'var(--red)' : '#94a3b8';



        const alertSet = _alertThresholds[sym];



        const alertIcon = alertSet ? '🔔' : '🔕';



        return `



            <div class="p4-pin-row">



                <span class="p4-pin-sym" onclick="openSymbolModal('${sym}')">${sym}</span>



                <span class="p4-pin-sig" style="color:${sigColor}">${sig}</span>



                ${qs !== null ? `<span class="p4-pin-qs">QS ${qs}</span>` : ''}



                ${conf !== null ? `<span class="p4-pin-conf">${conf.toFixed(0)}%</span>` : ''}



                <button class="p4-pin-alert-btn" onclick="openAlertModal('${sym}')" title="Set alert">${alertIcon}</button>



                <button class="p4-pin-remove" onclick="toggleWatchlist('${sym}')" title="Unpin">✕</button>



            </div>



        `;



    }).join('');



}







// ── Phase 4: Alert Thresholds ─────────────────────────────────────────────────







function openAlertModal(symbol) {



    const existing = _alertThresholds[symbol] || {};



    const modal = document.getElementById('p4AlertModal');



    if (!modal) return;



    document.getElementById('p4AlertSym').textContent = symbol;



    document.getElementById('p4AlertQsInput').value = existing.qs || 70;



    document.getElementById('p4AlertConfInput').value = existing.conf || 65;



    modal.dataset.sym = symbol;



    modal.style.display = 'flex';



}







function closeAlertModal() {



    const modal = document.getElementById('p4AlertModal');



    if (modal) modal.style.display = 'none';



}







function saveAlertThreshold() {



    const modal = document.getElementById('p4AlertModal');



    if (!modal) return;



    const sym = modal.dataset.sym;



    const qs = parseInt(document.getElementById('p4AlertQsInput').value) || 70;



    const conf = parseInt(document.getElementById('p4AlertConfInput').value) || 65;



    _alertThresholds[sym] = { qs, conf };



    localStorage.setItem('tradeai_alerts', JSON.stringify(_alertThresholds));



    closeAlertModal();



    _renderWatchlistPanel();



    showToast(`Alert set for ${sym}: QS ≥ ${qs}, Conf ≥ ${conf}%`, 'success');



}







function clearAlertThreshold(symbol) {



    delete _alertThresholds[symbol];



    localStorage.setItem('tradeai_alerts', JSON.stringify(_alertThresholds));



    _renderWatchlistPanel();



}







function _checkAlertThresholds(signals) {



    if (!Object.keys(_alertThresholds).length) return;



    const now = Date.now();



    signals.forEach(s => {



        const sym = s.symbol;



        const threshold = _alertThresholds[sym];



        if (!threshold) return;



        const qs = Number(s.quality_score || 0);



        const conf = Number(s.confidence || 0);



        const sig = String(s.signal || '').toUpperCase();



        if (qs >= threshold.qs && conf >= threshold.conf && (sig === 'LONG' || sig === 'SHORT')) {



            const lastFired = _lastAlertFired[sym] || 0;



            if (now - lastFired > 5 * 60 * 1000) {  // max once per 5 min



                _lastAlertFired[sym] = now;



                const msg = `${sym}: ${sig} — QS ${qs}, Conf ${conf.toFixed(0)}% (threshold met)`;



                showToast(`🔔 Alert: ${msg}`, 'alert');



                if ('Notification' in window && Notification.permission === 'granted') {



                    new Notification('TradeAI Alert', { body: msg, icon: '/favicon.ico' });



                }



            }



        }



    });



}







function requestNotificationPermission() {



    if ('Notification' in window && Notification.permission === 'default') {



        Notification.requestPermission();



    }



}







// ── Phase 4: Toast notification ───────────────────────────────────────────────







function showToast(message, type = 'info') {
    const cleanMsg = String(message || '').trim();
    if (!cleanMsg) return;

    let container = document.getElementById('p4ToastContainer');
    if (!container) {
        container = document.createElement('div');
        container.id = 'p4ToastContainer';
        container.style.cssText = 'position:fixed;bottom:80px;right:1rem;z-index:9999;display:flex;flex-direction:column;gap:0.4rem;pointer-events:none;';
        document.body.appendChild(container);
    }

    // Deduplicate: ignore if identical message is already active in toast container
    const existing = Array.from(container.children);
    for (const child of existing) {
        if ((child.textContent || '').trim() === cleanMsg) {
            return;
        }
    }

    // Cap active toasts to maximum 2 items simultaneously
    while (container.children.length >= 2) {
        container.firstElementChild.remove();
    }

    const toast = document.createElement('div');
    const isError = type === 'alert' || type === 'error';
    const isWarning = type === 'warn' || type === 'warning';
    const isSuccess = type === 'success';
    const bg = isError ? 'rgba(239,68,68,0.92)' : isWarning ? 'rgba(245,158,11,0.95)' : isSuccess ? 'rgba(16,185,129,0.92)' : 'rgba(30,30,46,0.95)';
    toast.style.cssText = `background:${bg};color:#fff;padding:0.55rem 0.9rem;border-radius:8px;font-size:0.78rem;font-weight:600;max-width:280px;box-shadow:0 4px 16px rgba(0,0,0,0.35);pointer-events:auto;animation:fadeInUp 0.2s ease;`;
    toast.textContent = cleanMsg;
    container.appendChild(toast);

    setTimeout(() => { toast.style.opacity = '0'; toast.style.transition = 'opacity 0.3s'; setTimeout(() => toast.remove(), 350); }, 4000);
}







// ── Phase 4: Morning Scan Panel ───────────────────────────────────────────────







function _renderMorningScan(data) {



    const el = document.getElementById('cockpitMorningScan');



    const timeEl = document.getElementById('cockpitMorningScanTime');



    if (!el) return;







    if (!data || !data.results || data.results.length === 0) {



        const _msStatus = (data && data.status) || 'empty';
        const _msReason = data && data.reason ? String(data.reason).replace(/_/g, ' ') : '';
        const _msLabel = _msStatus === 'disabled'
            ? ('Scan disabled' + (_msReason ? ' — ' + _msReason : '') + '.')
            : (_msStatus === 'empty' ? 'Scan ran but found no setups.' : 'No morning scan data yet. Runs at market open.');
        el.innerHTML = '<span class="cockpit-skeleton">' + _msLabel + '</span>';



        return;



    }







    if (timeEl && data.scan_time) {



        try {



            const t = new Date(data.scan_time);



            timeEl.textContent = t.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: true });



        } catch (_) { /* ignore */ }



    }







    el.innerHTML = data.results.slice(0, 6).map(r => {



        const confColor = r.confidence_score >= 75 ? 'var(--green)' : r.confidence_score >= 55 ? '#f59e0b' : '#94a3b8';



        const rsiColor = r.rsi < 30 ? 'var(--green)' : r.rsi > 70 ? 'var(--red)' : '#94a3b8';



        const volBadge = r.volume_ratio >= 1.5



            ? `<span class="p4-ms-vol-badge">Vol ${r.volume_ratio.toFixed(1)}x</span>`



            : '';



        const pinned = _watchlist.has(r.symbol);



        return `



            <div class="p4-ms-row" onclick="openSymbolModal('${r.symbol}')">



                <div class="p4-ms-left">



                    <span class="p4-ms-sym">${r.symbol}</span>



                    ${volBadge}



                    <button class="p4-ms-pin ${pinned ? 'pinned' : ''}" onclick="event.stopPropagation();toggleWatchlist('${r.symbol}')" title="${pinned ? 'Unpin' : 'Pin'}">${pinned ? '★' : '☆'}</button>



                </div>



                <div class="p4-ms-right">



                    <span class="p4-ms-conf" style="color:${confColor}">${r.confidence_score.toFixed(0)}%</span>



                    <span class="p4-ms-rsi" style="color:${rsiColor}">RSI ${r.rsi.toFixed(0)}</span>



                </div>



                <div class="p4-ms-reason">${r.reason || '—'}</div>



            </div>



        `;



    }).join('');



}







// ── Phase 4: Opportunity Timeline ────────────────────────────────────────────







function _renderOpportunityTimeline(topSetups) {



    const el = document.getElementById('cockpitOppTimeline');



    if (!el) return;



    const setups = topSetups || [];



    if (setups.length === 0) {



        el.innerHTML = '<span class="cockpit-skeleton">No active setups.</span>';



        return;



    }



    const now = Date.now();



    el.innerHTML = setups.map(s => {



        const isShort = s.signal === 'SHORT';



        const sigColor = isShort ? 'var(--red)' : 'var(--green)';



        let ageLabel = '—';



        if (s.first_seen) {



            try {



                const diff = Math.floor((now - new Date(s.first_seen).getTime()) / 60000);



                ageLabel = diff < 1 ? 'Just now' : diff < 60 ? `${diff}m` : `${Math.floor(diff / 60)}h ${diff % 60}m`;



            } catch (_) { /* ignore */ }



        }



        const pinned = _watchlist.has(s.symbol);



        return `



            <div class="p4-tl-row">



                <div class="p4-tl-dot" style="background:${sigColor}"></div>



                <div class="p4-tl-body">



                    <div class="p4-tl-header">



                        <span class="p4-tl-sym" onclick="openSymbolModal('${s.symbol}')">${s.symbol}</span>



                        <span class="p4-tl-sig" style="color:${sigColor}">${s.signal}</span>



                        <span class="p4-tl-age">${ageLabel}</span>



                        <button class="p4-ms-pin ${pinned ? 'pinned' : ''}" onclick="toggleWatchlist('${s.symbol}')" title="${pinned ? 'Unpin' : 'Pin'}">${pinned ? '★' : '☆'}</button>



                    </div>



                    <div class="p4-tl-meta">QS ${s.quality_score} · Rank ${s.composite_rank} · ${s.thesis}</div>



                </div>



            </div>



        `;



    }).join('');



}







// ── Phase 5: Feed banner, export, notes, shortcuts ───────────────────────────







function _renderFeedStalenessBanner(grd) {



    const el = document.getElementById('cockpitFeedBanner');



    if (!el) return;



    const feed = grd && grd.feed_status ? grd.feed_status : {};



    const state = feed.state || 'UNKNOWN';



    // Quote freshness is its own dimension: `state` tracks the last autonomous
    // cycle snapshot, while marks are fetched per request. Using the snapshot
    // age here produced a false "live quotes may be unreliable" alarm.
    const quoteState = feed.quote_state || state;



    const age = feed.age_seconds != null ? Number(feed.age_seconds) : null;



    const marketOpen = typeof _isNseMarketOpen === 'function' && _isNseMarketOpen();







    let show = false;



    let level = 'warn';



    let msg = '';







    if (marketOpen) {



        if (quoteState === 'EOD') { show = false; } else if (quoteState !== 'LIVE' && quoteState !== 'DELAYED') {



            show = true;



            level = 'danger';



            msg = `NSE snapshot feed status is ${quoteState} — live quotes may lag or be unverified during market hours.`;



        } else if (state === 'DELAYED') {



            show = true;



            level = 'warn';



            msg = 'Feed is delayed — numbers may lag the exchange.';



        } else if (feed.worker_health === 'WORKER_STALE' || state === 'STALE') {

            show = true;

            level = 'warn';

            msg = 'Live quotes are fresh, but the autonomous worker has not run — no new scans, entries or stop updates.';

        } else if (age != null && age > 120) {



            show = true;



            level = 'warn';



            msg = `Last tick ${age}s ago — check connectivity.`;



        }



    } else if (state === 'OFFLINE' || state === 'DOWN' || state === 'ERROR' || state === 'STALE') {



        show = true;



        level = 'warn';



        msg = `Feed health: ${state} (market closed — advisory only).`;



    }







    if (!show) {



        el.style.display = 'none';



        el.innerHTML = '';



        el.className = 'p5-feed-banner';



        return;



    }



    el.style.display = 'flex';



    el.className = `p5-feed-banner ${level === 'danger' ? 'p5-feed-danger' : 'p5-feed-warn'}`;



    const icon = level === 'danger' ? '⛔' : '⚠';



    el.innerHTML = `<span>${icon}</span><span>${msg}</span>`;



}







// ── Phase 6: Crypto Mini-Panel (compact Overview tile) ─────────────────────







function _renderCryptoMiniPanel(data) {



    const el = document.getElementById('cockpitCryptoMini');



    if (!el) return;



    if (!data) { el.style.display = 'none'; return; }







    const grd = data.market_guardrails || {};



    const mood = String(grd.mood || 'NEUTRAL');



    const btcPct = Number(grd.btc_24h_pct || 0);



    const ethPct = Number(grd.eth_24h_pct || 0);



    const fg = grd.fear_greed;



    const setups = data.top_setups || [];



    const meta = data.ranking_meta || {};







    const moodCls = mood.includes('BULL') ? '#10b981' : mood.includes('BEAR') ? '#ef4444' : '#22d3ee';



    const btcSign = btcPct >= 0 ? '+' : '';



    const ethSign = ethPct >= 0 ? '+' : '';



    const fgLabel = fg != null ? (fg <= 25 ? 'Extreme Fear' : fg <= 45 ? 'Fear' : fg >= 75 ? 'Extreme Greed' : fg >= 55 ? 'Greed' : `Neutral (${fg})`) : '—';







    const topSetup = setups[0];



    let topSetupHtml = '<span style="color:var(--text3);font-size:0.74rem">No actionable setup yet</span>';



    if (topSetup) {



        const sym = String(topSetup.symbol || '').replace('/USDT', '');



        const sig = String(topSetup.signal || 'HOLD').toUpperCase();



        const sigColor = sig === 'LONG' ? '#10b981' : sig === 'SHORT' ? '#ef4444' : '#94a3b8';



        const cr = Number(topSetup.composite_rank || 0).toFixed(0);



        const thesis = String(topSetup.thesis || '').slice(0, 55);



        topSetupHtml = `<div style="display:flex;align-items:center;gap:0.5rem;margin-bottom:0.25rem">



            <span style="font-weight:700;font-size:0.85rem">${sym}</span>



            <span style="font-size: 0.70rem;font-weight:800;color:${sigColor};border:1px solid ${sigColor}33;padding:1px 6px;border-radius:4px">${sig}</span>



            <span style="font-family:monospace;font-size: 0.72rem;color:var(--text3)">rank ${cr}</span>



        </div>



        <div style="font-size:0.72rem;color:var(--text2)">${thesis}${thesis.length >= 55 ? '…' : ''}</div>`;



    }







    const secondSetup = setups[1];



    let secondHtml = '';



    if (secondSetup) {



        const sym2 = String(secondSetup.symbol || '').replace('/USDT', '');



        const sig2 = String(secondSetup.signal || 'HOLD').toUpperCase();



        const sigColor2 = sig2 === 'LONG' ? '#10b981' : sig2 === 'SHORT' ? '#ef4444' : '#94a3b8';



        secondHtml = `<div style="display:flex;align-items:center;gap:0.5rem;margin-top:0.4rem">



            <span style="font-weight:700;font-size:0.82rem;color:var(--text2)">${sym2}</span>



            <span style="font-size:0.6rem;font-weight:700;color:${sigColor2}">${sig2}</span>



        </div>`;



    }







    el.style.display = '';



    el.innerHTML = `



        <div class="cockpit-tile-header" style="display:flex;align-items:center;justify-content:space-between;margin-bottom:0.6rem">



            <span style="font-size: 0.72rem;font-weight:700;text-transform:uppercase;letter-spacing:0.08em;color:var(--text2)">₿ Crypto Market</span>



            <a href="/crypto" style="font-size: 0.72rem;color:var(--accent);text-decoration:none;border:1px solid rgba(99,102,241,0.3);padding:2px 8px;border-radius:4px;transition:all 0.15s" onmouseover="this.style.background='rgba(99,102,241,0.1)'" onmouseout="this.style.background=''">Full cockpit →</a>



        </div>



        <div style="display:flex;gap:1rem;flex-wrap:wrap;margin-bottom:0.55rem">



            <div>



                <div style="font-size: 0.70rem;color:var(--text3);text-transform:uppercase;margin-bottom:2px">Mood</div>



                <div style="font-size:0.82rem;font-weight:700;color:${moodCls}">${mood}</div>



            </div>



            <div>



                <div style="font-size: 0.70rem;color:var(--text3);text-transform:uppercase;margin-bottom:2px">BTC 24h</div>



                <div style="font-size:0.82rem;font-weight:700;color:${btcPct>=0?'var(--green)':'var(--red)'}">${btcSign}${btcPct.toFixed(2)}%</div>



            </div>



            <div>



                <div style="font-size: 0.70rem;color:var(--text3);text-transform:uppercase;margin-bottom:2px">ETH 24h</div>



                <div style="font-size:0.82rem;font-weight:700;color:${ethPct>=0?'var(--green)':'var(--red)'}">${ethSign}${ethPct.toFixed(2)}%</div>



            </div>



            <div>



                <div style="font-size: 0.70rem;color:var(--text3);text-transform:uppercase;margin-bottom:2px">F&G</div>



                <div style="font-size:0.8rem;font-weight:600;color:var(--text2)">${fgLabel}</div>



            </div>



            <div>



                <div style="font-size: 0.70rem;color:var(--text3);text-transform:uppercase;margin-bottom:2px">Setups</div>



                <div style="font-size:0.82rem;font-weight:700;color:var(--text)">${meta.actionable || 0}</div>



            </div>



        </div>



        <div style="border-top:1px solid rgba(255,255,255,0.06);padding-top:0.5rem">



            ${topSetupHtml}${secondHtml}



        </div>



    `;



}







function initPhase5Cockpit() {



    const jsonBtn = document.getElementById('p5ExportJsonBtn');



    const csvBtn = document.getElementById('p5ExportCsvBtn');



    const notesBtn = document.getElementById('p5ToggleNotesBtn');



    const notesWrap = document.getElementById('p5TraderNotesWrap');



    const notesTa = document.getElementById('p5TraderNotes');



    if (jsonBtn) jsonBtn.addEventListener('click', exportDecisionPackJson);



    if (csvBtn) csvBtn.addEventListener('click', exportDecisionPackCsv);



    if (notesTa) {



        notesTa.value = localStorage.getItem('tradeai_trader_notes') || '';



        let debounceT;



        notesTa.addEventListener('input', () => {



            clearTimeout(debounceT);



            debounceT = setTimeout(() => localStorage.setItem('tradeai_trader_notes', notesTa.value), 400);



        });



    }



    if (notesBtn && notesWrap) {



        notesBtn.addEventListener('click', () => {



            const open = notesWrap.style.display === 'none' || notesWrap.style.display === '';



            notesWrap.style.display = open ? 'block' : 'none';



            notesBtn.setAttribute('aria-expanded', String(open));



            notesBtn.textContent = open ? 'Trader notes ▴' : 'Trader notes ▾';



        });



    }



    document.addEventListener('keydown', phase5Keydown);



    const p5m = document.getElementById('p5ShortcutsModal');



    if (p5m) p5m.addEventListener('click', e => { if (e.target === p5m) closeP5Shortcuts(); });



}







function phase5Keydown(e) {



    const tag = e.target && e.target.tagName;



    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;



    if (e.target && e.target.isContentEditable) return;







    if (e.key === 'Escape') {



        const m = document.getElementById('p5ShortcutsModal');



        if (m && m.style.display === 'flex') {



            closeP5Shortcuts();



            e.preventDefault();



        }



        return;



    }



    if (e.key === '?' || (e.shiftKey && e.key === '/')) {



        e.preventDefault();



        openP5Shortcuts();



        return;



    }



    if (e.key === 'r' || e.key === 'R') {



        if (e.ctrlKey || e.metaKey || e.altKey) return;



        e.preventDefault();



        loadAllData({ background: false, forceRefresh: true });



    }



}







function openP5Shortcuts() {



    const m = document.getElementById('p5ShortcutsModal');



    if (m) m.style.display = 'flex';



}







function closeP5Shortcuts() {



    const m = document.getElementById('p5ShortcutsModal');



    if (m) m.style.display = 'none';



}







function exportDecisionPackJson() {
    const hasFilter = Array.isArray(window._lastFilteredSignals);
    const activeList = hasFilter
        ? window._lastFilteredSignals
        : ((_lastCockpitData && _lastCockpitData.top_setups) ? _lastCockpitData.top_setups : []);

    if (!activeList.length) {
        showToast(hasFilter ? 'No signals match the active filter criteria to export.' : 'No signals or cockpit data to export yet.', 'info');
        return;
    }
    const payload = {
        exported_at: new Date().toISOString(),
        source: 'TradeAI PRO Active Signal Table',
        count: activeList.length,
        signals: activeList,
        overview: (_lastCockpitData && _lastCockpitData.overview) ? _lastCockpitData.overview : null,
    };
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `tradeai-signals-${new Date().toISOString().slice(0, 10)}.json`;
    a.click();
    showToast(`Exported ${activeList.length} signals to JSON`, 'success');
}

function sanitizeCsvCell(v) {
    if (v == null) return '';
    if (typeof v === 'number' && Number.isFinite(v)) {
        return String(v);
    }
    let s = String(v).trim();
    if (!isNaN(Number(s)) && !isNaN(parseFloat(s))) {
        return s;
    }
    if (/^[=+\-@\t\r]/.test(s)) {
        s = "'" + s;
    }
    if (/[",\n\r]/.test(s)) {
        return `"${s.replace(/"/g, '""')}"`;
    }
    return s;
}

function exportDecisionPackCsv() {
    const hasFilter = Array.isArray(window._lastFilteredSignals);
    const activeList = hasFilter
        ? window._lastFilteredSignals
        : ((_lastCockpitData && _lastCockpitData.top_setups) ? _lastCockpitData.top_setups : []);

    if (!activeList.length) {
        showToast(hasFilter ? 'No signals match the active filter criteria to export.' : 'No signals or cockpit data to export yet.', 'info');
        return;
    }

    const headers = ['symbol', 'signal', 'quality_score', 'confidence', 'composite_rank', 'confluence_score', 'thesis'];
    const rows = [headers.join(',')];

    activeList.forEach(s => {
        rows.push([
            sanitizeCsvCell(s.symbol),
            sanitizeCsvCell(s.signal || s.direction),
            sanitizeCsvCell(s.quality_score),
            sanitizeCsvCell(s.confidence),
            sanitizeCsvCell(s.composite_rank || s.rank),
            sanitizeCsvCell(s.confluence_score != null ? s.confluence_score : (s.score != null ? s.score : '')),
            sanitizeCsvCell(s.thesis || s.why_ranked || s.rationale || ''),
        ].join(','));
    });

    const blob = new Blob([rows.join('\n')], { type: 'text/csv;charset=utf-8' });
    const a = document.createElement('a');



    a.href = URL.createObjectURL(blob);



    a.download = `tradeai-top-setups-${new Date().toISOString().slice(0, 10)}.csv`;



    a.click();



    URL.revokeObjectURL(a.href);



    showToast('Exported top setups (CSV)', 'success');



}







// ── Risk-aware cockpit filter strip ─────────────────────────────────────────







function initCockpitFilters() {



    document.querySelectorAll('.cockpit-filter-btn').forEach(btn => {



        btn.addEventListener('click', () => {



            _cockpitFilter = btn.dataset.cf || 'all';



            document.querySelectorAll('.cockpit-filter-btn').forEach(b => b.classList.remove('active'));



            btn.classList.add('active');



            applyCockpitFilter();



        });



    });







    // Phase 4: alert modal close on backdrop click



    const alertModal = document.getElementById('p4AlertModal');



    if (alertModal) {



        alertModal.addEventListener('click', e => { if (e.target === alertModal) closeAlertModal(); });



    }







    // Phase 4: request notification permission on first interaction



    requestNotificationPermission();



}







function applyCockpitFilter() {



    if (!allSignals.length) return;







    let filtered = allSignals.slice();



    const market_trend = _lastCockpitData?.market_guardrails?.breadth_split?.signal_bias?.label || 'NEUTRAL';







    switch (_cockpitFilter) {



        case 'actionable':



            filtered = filtered.filter(s => {



                const sig = String(s.signal || '').toUpperCase();



                return (sig === 'LONG' || sig === 'SHORT') && !s.stale;



            });



            break;



        case 'high_conv':



            filtered = filtered.filter(s => Number(s.quality_score || 0) >= 70 && Number(s.confidence || 0) >= 65);



            break;



        case 'trend_aligned':



            filtered = filtered.filter(s => {



                const sig = String(s.signal || '').toUpperCase();



                const trend = String(s.trend || '').toUpperCase();



                if (market_trend === 'BULLISH') return sig === 'LONG' && trend.includes('BULL');



                if (market_trend === 'BEARISH') return sig === 'SHORT' && trend.includes('BEAR');



                return sig === 'LONG' || sig === 'SHORT';



            });



            break;



        case 'no_drift':



            filtered = filtered.filter(s => !s.drift_detected);



            break;



        case 'event_safe':



            filtered = filtered.filter(s => !s.event_risk_active && Number(s.days_to_next_event || 99) > 3);



            break;



        case 'low_risk':



            filtered = filtered.filter(s =>



                !s.drift_detected



                && !s.event_risk_active



                && Number(s.quality_score || 0) >= 60



                && Number(s.confidence || 0) >= 50



            );



            break;



        default:



            filtered = _showSkipSignals ? filtered : filtered.filter(s => String(s.signal || '').toUpperCase() !== 'SKIP');



            break;



    }







    // Apply existing type filter and sort on top of cockpit filter



    filtered = filtered.filter(s => {



        const sig = String(s.signal || '').toUpperCase();



        const conf = Number(s.confidence || 0);



        if (_signalTypeFilter === 'buy') return sig === 'LONG' || sig === 'BUY';



        if (_signalTypeFilter === 'sell') return sig === 'SHORT' || sig === 'SELL';



        if (_signalTypeFilter === 'high_conf') return conf > 75;



        return true;



    });







    const sorters = {



        qs_desc: (a, b) => Number(b.quality_score || 0) - Number(a.quality_score || 0),



        conf_desc: (a, b) => Number(b.confidence || 0) - Number(a.confidence || 0),



        signal_type: (a, b) => {



            const rank = { LONG: 0, BUY: 0, SHORT: 1, SELL: 1, SKIP: 2, HOLD: 3 };



            return (rank[String(a.signal || '').toUpperCase()] ?? 9) - (rank[String(b.signal || '').toUpperCase()] ?? 9);



        },



    };



    filtered.sort(sorters[_signalSortMode] || sorters.qs_desc);







    _renderFilteredCards(filtered);







    const noteEl = document.getElementById('signalsFilterNote');



    if (noteEl) {



        const filterLabel = { all: 'All', actionable: 'Actionable only', high_conv: 'High Conviction', trend_aligned: 'Trend Aligned', no_drift: 'No Drift', event_safe: 'Event Safe', low_risk: 'Low Risk' };



        noteEl.textContent = `Showing ${filtered.length}/${allSignals.length} · Filter: ${filterLabel[_cockpitFilter] || _cockpitFilter}`;



    }



}







// Thin wrapper — renders a pre-filtered array using the existing renderSignals card builder



// without the full signal fetch cycle. We temporarily swap allSignals, render, restore.



function _renderFilteredCards(signals) {



    const grid = document.getElementById('signalsGrid');



    if (!grid) return;



    grid.querySelectorAll('.signal-card, .error-state').forEach(el => el.remove());



    const saved = allSignals;



    allSignals = signals;



    // Call renderSignals with a no-filter mode



    const savedTypeFilter = _signalTypeFilter;



    const savedSkip = _showSkipSignals;



    _signalTypeFilter = 'all';



    _showSkipSignals = true;



    renderSignals(signals);



    _signalTypeFilter = savedTypeFilter;



    _showSkipSignals = savedSkip;



    allSignals = saved;



}











function handleLoadError() {



    const grid = document.getElementById('signalsGrid');



    const loader = document.getElementById('loadingState');



    if (loader) loader.classList.add('hidden');







    if (!grid.querySelector('.signal-card')) {



        grid.innerHTML = `



            <div class="error-state">



                <p>⚠️ Could not connect to server. Make sure the backend is running.</p>



                <p style="margin-top: 8px; color: var(--text-muted); font-size: 0.8rem;">



                    Run: <code>python -m uvicorn server:app --reload --port 8000</code>



                </p>



            </div>



        `;



    }



}











// ── Manual Paper Trade Execution ─────────────────────────



async function takePaperTrade(symbol, direction, entry, stopLoss, target, atr, strategy, btnEl, extraMeta = {}) {



    const subKey = `${symbol}_${direction}`;



    if (_activeTradeSubmissions.has(subKey)) {



        console.warn(`Trade submission already in progress for ${subKey}`);



        return;



    }







    const numEntry = Number(entry || 0);



    const numSl = Number(stopLoss || 0);



    const numTp = Number(target || 0);



    const cleanDir = String(direction || 'LONG').trim().toUpperCase();







    // Client-side geometry validation before network dispatch



    const _formatPriceDebug = (p) => {
        if (!p && p !== 0) return '0.00';
        const abs = Math.abs(p);
        if (abs < 0.001) return Number(p).toFixed(8);
        if (abs < 0.1) return Number(p).toFixed(6);
        if (abs < 1.0) return Number(p).toFixed(4);
        if (abs < 50.0) return Number(p).toFixed(3);
        return Number(p).toFixed(2);
    };

    if (cleanDir === 'LONG' || cleanDir === 'BUY') {
        if (!(numSl < numEntry && numEntry < numTp)) {
            showToast(`⚠️ Invalid geometry for LONG: Stop Loss (${_formatPriceDebug(numSl)}) < Entry (${_formatPriceDebug(numEntry)}) < Target (${_formatPriceDebug(numTp)}) required`, 'warn');
            return;
        }
    } else if (cleanDir === 'SHORT' || cleanDir === 'SELL') {
        if (!(numTp < numEntry && numEntry < numSl)) {
            showToast(`⚠️ Invalid geometry for SHORT: Target (${_formatPriceDebug(numTp)}) < Entry (${_formatPriceDebug(numEntry)}) < Stop Loss (${_formatPriceDebug(numSl)}) required`, 'warn');
            return;
        }
    }

    _activeTradeSubmissions.add(subKey);



    if (btnEl) {



        btnEl.disabled = true;



        btnEl.innerHTML = `<span class="spin">⏳</span> Executing...`;



    }



    try {



        const res = await fetchWithTimeout(`${API}/api/paper/trade`, {



            method: 'POST',



            headers: _getAuthHeaders(),



            body: JSON.stringify({



                symbol: String(symbol || '').trim(),



                direction: cleanDir,



                entry: numEntry,



                stop_loss: numSl,



                target: numTp,



                atr: Number(atr || 0),



                strategy: strategy || 'MANUAL',



                confidence: Number(extraMeta.confidence || 0),



                regime: String(extraMeta.regime || 'TRENDING'),



                rsi: Number(extraMeta.rsi || 0),



                volume_above_avg: Boolean(extraMeta.volume_above_avg),



            }),



        }, 10000);







        if (res.status === 401 || res.status === 403) {



            _handleAuthChallenge(res.status);



            if (btnEl) {



                btnEl.disabled = false;



                btnEl.innerHTML = `⚡ Paper Trade`;



            }



            return;



        }



        let data = {};



        try {



            data = await res.json();



        } catch (_) {



            data = {};



        }



        if (!res.ok || data.error) {



            const reason = (Array.isArray(data.reasons) && data.reasons.length) ? data.reasons.join(' | ') : (data.error || (data.detail ? (typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)) : `HTTP ${res.status}`));



            showToast(`⚠️ Trade blocked: ${reason}`, 'warn');



            if (btnEl) {



                btnEl.disabled = false;



                btnEl.innerHTML = `⚠️ Blocked`;



                setTimeout(() => { btnEl.innerHTML = `⚡ Paper Trade`; }, 3000);



            }



            return;



        }



        showToast(`✅ Paper Trade Placed: ${direction} ${symbol} @ ₹${Number(entry).toFixed(1)}`, 'success');



        if (btnEl) {



            btnEl.style.background = 'rgba(16,185,129,0.25)';



            btnEl.style.borderColor = 'var(--green)';



            btnEl.innerHTML = `✓ Active Trade #${data.trade ? data.trade.id : ''}`;



        }



        if (data.stats) {



            updateStatsStrip(data.stats);



        }



        refreshPaperPositions();
        if (typeof loadPaperScorecard === 'function') {



            loadPaperScorecard();



        }



    } catch (err) {



        console.error('takePaperTrade error:', err);



        showToast(`❌ Failed to place trade: ${err.message}`, 'error');



        if (btnEl) {



            btnEl.disabled = false;



            btnEl.innerHTML = `⚡ Paper Trade`;



        }



    } finally {



        _activeTradeSubmissions.delete(subKey);



    }



}







// ── Strategy Horizon & Time Barrier Resolver ─────────────────────────
function _getTradeHorizonMeta(sym, signalType, timeframe) {
    const s = String(sym || '').toUpperCase();
    const st = String(signalType || '').toUpperCase();
    const tf = String(timeframe || '').toLowerCase();

    if (st === 'HOLD' || st === 'MONITOR' || st === 'NO_SIGNAL') {
        return {
            short: '5–8 Days (Swing)',
            full: '5–8 Days (Swing) · Monitoring Confluence',
            barrierShort: 'Max 10 Bars',
            barrierFull: '10 Trading Sessions (Daily Bars)',
            subtext: 'Asset is actively monitored for entry criteria',
            rule: 'No order triggers until setup confluence reaches threshold'
        };
    }

    const isCrypto = s.includes('USDT') || s.includes('BTC') || s.includes('ETH') || s.includes('SOL');
    const isForex = s.includes('/') || s.includes('EUR_') || s.includes('GBP_') || s.includes('USD_') || s.includes('JPY_');
    const isIntraday = st.includes('INTRADAY') || st.includes('SCALP') || tf === '5m' || tf === '15m';

    if (isCrypto) {
        return {
            short: '12–48h (Crypto)',
            full: '12–48 Hours (Crypto Swing)',
            barrierShort: 'Max 20 Bars',
            barrierFull: '20 Bars (4H Time Barrier)',
            subtext: 'Continuous 24/7 crypto momentum cycle',
            rule: 'Auto-exit if target/stop not reached within 20 bars'
        };
    }
    if (isForex) {
        return {
            short: '2–4 Days (Forex)',
            full: '2–4 Trading Days (Forex)',
            barrierShort: 'Weekend Session',
            barrierFull: 'Friday Close Session Barrier',
            subtext: '4H/1D macro liquidity cycle',
            rule: 'Paper exit before Friday 23:59 GMT'
        };
    }
    if (isIntraday) {
        return {
            short: 'Today (Intraday)',
            full: 'Same-Day (Intraday MIS)',
            barrierShort: 'Exit: 15:15 IST',
            barrierFull: 'Today before 15:15 IST',
            subtext: 'Cash market single-session momentum',
            rule: 'Mandatory auto square-off before market close'
        };
    }
    // Default NSE Equities Swing — Verified 5–8 Days Positional Standard
    return {
        short: '5–8 Days (Swing)',
        full: '5–8 Trading Days (Swing Spectrum)',
        barrierShort: 'Max 10 Bars',
        barrierFull: '10 Trading Sessions (Daily Bars)',
        subtext: 'Daily EOD multi-bar continuation window',
        rule: 'Triple-barrier time exit if target/stop untouched'
    };
}

// ── Stats Strip ─────────────────────────────────────────

function renderOverviewActiveTrades(openTrades, summary) {
    _lastOpenTrades = Array.isArray(openTrades) ? openTrades : [];
    const card = document.getElementById('overviewActiveTradesCard');
    const badge = document.getElementById('overviewOpenCountBadge');
    const list = document.getElementById('overviewOpenTradesList');
    if (!card || !list) return;

    if (!Array.isArray(openTrades) || openTrades.length === 0) {
        card.style.display = 'none';
        return;
    }

    card.style.display = 'block';
    const missingCount = (summary && summary.missing_quotes_count) || openTrades.filter(t => t.is_entry_fallback).length;
    if (badge) {
        if (missingCount > 0) {
            badge.innerHTML = `${openTrades.length} Open <span style="color:#f59e0b;font-weight:700;">(⚠️ ${missingCount} Unquoted)</span>`;
            badge.title = `${missingCount} trade(s) using entry reference price due to unquoted live feed`;
        } else {
            badge.textContent = `${openTrades.length} Open`;
            badge.title = 'All open positions valued with live market quotes';
        }
    }

    list.innerHTML = openTrades.map(t => {
        const isLong = t.direction === 'LONG' || t.direction === 'BUY';
        const sideClass = isLong ? 'pos-ticket-long' : 'pos-ticket-short';
        const entry = Number(t.entry_price || 0);
        const sl = Number(t.stop_loss || 0);
        const tp = Number(t.target || 0);
        const qty = Number(t.quantity || 1);
        const isFallback = Boolean(t.is_entry_fallback);

        // Resolve current price from ticket or cached marketData
        const cachedTick = marketDataCache[t.symbol];
        const cachedPrice = typeof cachedTick === 'object' ? (cachedTick.close ?? cachedTick.price ?? cachedTick.ltp) : cachedTick;
        const ltp = Number(t.current_price ?? cachedPrice ?? entry);

        // Calculate unrealized MTM
        const mult = isLong ? 1 : -1;
        const pnl = (ltp - entry) * qty * mult;
        const pnlPct = entry > 0 ? ((ltp - entry) / entry) * 100 * mult : 0;
        const isProfit = pnl > 0.01;
        const isLoss = pnl < -0.01;
        const pnlClass = isProfit ? 'pnl-profit' : (isLoss ? 'pnl-loss' : 'pnl-neutral');
        const pnlSign = pnl < -0.005 ? '-' : (pnl > 0.005 ? '+' : '');
        const pnlPctSign = pnlPct >= 0 ? '+' : '';

        // Distance to target / SL
        let distText = '';
        if (tp > 0 && ltp > 0) {
            const distTp = isLong ? ((tp - ltp) / ltp) * 100 : ((ltp - tp) / ltp) * 100;
            distText = distTp > 0 ? `Target ${distTp.toFixed(1)}% away` : 'Target reached';
        }

        const currSym = _symCurr(t.symbol);
        const isEodQuote = t.quote_status === 'LAST_SESSION_EOD';
        const isStale = Boolean(t.is_stale_quote || t.zombie);
        const fallbackBadge = isFallback
            ? `<span class="pos-fallback-badge" style="font-size: 0.68rem;font-weight:700;color:#f59e0b;background:rgba(245,158,11,0.15);padding:1px 5px;border-radius:4px;border:1px solid rgba(245,158,11,0.3);margin-left:6px;white-space:nowrap;flex-shrink:0;" title="Real-time quote unavailable. Entry price used as reference.">⚠️ Unquoted Ref</span>`
            : (isEodQuote
                ? `<span class="pos-fallback-badge" style="font-size: 0.72rem;font-weight:700;color:#38bdf8;background:rgba(56,189,248,0.15);padding:1px 5px;border-radius:4px;border:1px solid rgba(56,189,248,0.3);margin-left:6px;" title="Previous session EOD settlement quote">🌙 EOD</span>`
                : '');
        const zombieBadge = t.zombie
            ? `<span class="pos-fallback-badge" style="font-size: 0.72rem;font-weight:700;color:#f87171;background:rgba(239,68,68,0.12);padding:1px 5px;border-radius:4px;border:1px solid rgba(239,68,68,0.35);margin-left:6px;" title="Missed scheduled exit: ${(t.zombie_reason || '').replace(/_/g, ' ')}">STALE</span>`
            : (t.is_stale_quote && !isFallback && !isEodQuote
                ? `<span class="pos-fallback-badge" style="font-size: 0.72rem;font-weight:700;color:#f87171;background:rgba(239,68,68,0.12);padding:1px 5px;border-radius:4px;border:1px solid rgba(239,68,68,0.35);margin-left:6px;" title="Stale quote: feed delayed or unresponsive">STALE</span>`
                : '');
        const statusPulse = isFallback
            ? `<span class="pos-status-pulse" style="color:#f59e0b;">⚠️ UNQUOTED REF</span>`
            : (isStale
                ? `<span class="pos-status-pulse" style="color:#f87171;">⚠️ STALE</span>`
                : (isEodQuote
                    ? `<span class="pos-status-pulse" style="color:#38bdf8;">🌙 LAST SESSION EOD</span>`
                    : `<span class="pos-status-pulse">● RUNNING</span>`));

        const horizonMeta = _getTradeHorizonMeta(t.symbol, t.signal_type || t.strategy, t.timeframe);

        return `
            <div class="pos-ticket ${sideClass}" data-symbol="${t.symbol}" data-id="${t.id}" data-entry="${entry}" data-qty="${qty}" data-dir="${t.direction}" data-tp="${tp}" data-sl="${sl}" onclick="openPositionDetail(${t.id})" style="cursor:pointer;" title="Click to view full position details">
                <div class="pos-ticket-top">
                    <div class="pos-symbol-group">
                        <span class="pos-dir-pill ${isLong ? 'dir-long' : 'dir-short'}">${t.direction}</span>
                        <span class="pos-symbol-name">${t.symbol}</span>
                        ${fallbackBadge}${zombieBadge}
                    </div>
                    <button class="pos-exit-btn" onclick="event.stopPropagation(); closePaperTrade(${t.id}, ${ltp})" type="button">
                        Exit
                    </button>
                </div>
                <div class="pos-metrics-grid">
                    <div class="pos-metric-cell">
                        <span class="pos-metric-label">ENTRY</span>
                        <span class="pos-metric-number">${currSym}${entry.toFixed(2)}</span>
                    </div>
                    <div class="pos-metric-cell">
                        <span class="pos-metric-label">SL</span>
                        <span class="pos-metric-number text-loss">${currSym}${sl.toFixed(2)}</span>
                    </div>
                    <div class="pos-metric-cell">
                        <span class="pos-metric-label">TARGET</span>
                        <span class="pos-metric-number text-profit">${currSym}${tp.toFixed(2)}</span>
                    </div>
                    <div class="pos-metric-cell">
                        <span class="pos-metric-label">QTY</span>
                        <span class="pos-metric-number">${qty.toFixed(1)}</span>
                    </div>
                </div>
                <div class="pos-live-bar">
                    <div class="pos-live-left">
                        <span class="pos-live-lbl">${isEodQuote ? 'EOD' : (isFallback ? 'REF' : 'LTP')}</span>
                        <span class="pos-live-price" id="posLtp-${t.id}">${currSym}${ltp.toFixed(2)}${isFallback ? ' <small style="color:#f59e0b;">(Ref)</small>' : ''}</span>
                    </div>
                    <div class="pos-pnl-pill ${pnlClass}" id="posPnlPill-${t.id}">
                        <span id="posPnlVal-${t.id}">${pnlSign}${currSym}${Math.abs(pnl).toFixed(2)}</span>
                        <span class="pos-pnl-pct" id="posPnlPct-${t.id}">(${pnlPctSign}${pnlPct.toFixed(2)}%)</span>
                    </div>
                </div>
                <div class="pos-horizon-bar" style="display:flex;justify-content:space-between;align-items:center;font-size:0.68rem;padding:3px 6px;margin:2px 0 4px;background:rgba(59,130,246,0.06);border-radius:4px;border:1px solid rgba(59,130,246,0.15);">
                    <span style="color:#93c5fd;font-weight:600;">⏱️ ${horizonMeta.short}</span>
                    <span style="color:var(--text-muted);font-family:var(--font-mono);font-size:0.65rem;" title="${horizonMeta.rule}">${horizonMeta.barrierShort}</span>
                </div>
                <div class="pos-ticket-footer">
                    <span class="pos-dist-hint" id="posDist-${t.id}">${distText}</span>
                    ${statusPulse}
                </div>
            </div>
        `;
    }).join('');
}

function updateOverviewActiveTradesPrices(prices) {
    if (!prices || typeof prices !== 'object') return;
    let totalUnrealized = 0;
    let hasOpen = false;

    document.querySelectorAll('.pos-ticket').forEach(card => {
        hasOpen = true;
        const sym = card.getAttribute('data-symbol');
        const id = card.getAttribute('data-id');
        const entry = parseFloat(card.getAttribute('data-entry') || 0);
        const qty = parseFloat(card.getAttribute('data-qty') || 1);
        const isLong = card.getAttribute('data-dir') === 'LONG' || card.getAttribute('data-dir') === 'BUY';
        const tp = parseFloat(card.getAttribute('data-tp') || 0);

        const tick = prices[sym];
        if (!tick) return;
        const price = typeof tick === 'object' ? (tick.close ?? tick.price ?? tick.ltp) : tick;
        if (price == null || isNaN(price) || price <= 0) return;

        const mult = isLong ? 1 : -1;
        const pnl = (price - entry) * qty * mult;
        const pnlPct = entry > 0 ? ((price - entry) / entry) * 100 * mult : 0;
        totalUnrealized += pnl;

        const currSym = _symCurr(sym);
        const ltpEl = document.getElementById(`posLtp-${id}`);
        if (ltpEl) ltpEl.textContent = `${currSym}${price.toFixed(2)}`;

        const pillEl = document.getElementById(`posPnlPill-${id}`);
        const valEl = document.getElementById(`posPnlVal-${id}`);
        const pctEl = document.getElementById(`posPnlPct-${id}`);

        if (pillEl && valEl && pctEl) {
            const isProfit = pnl > 0.01;
            const isLoss = pnl < -0.01;
            const pnlSign = pnl < 0 ? '-' : (pnl > 0 ? '+' : '');
            pillEl.className = `pos-pnl-pill ${isProfit ? 'pnl-profit' : (isLoss ? 'pnl-loss' : 'pnl-neutral')}`;
            valEl.textContent = `${pnlSign}${currSym}${Math.abs(pnl).toFixed(2)}`;
            pctEl.textContent = `(${pnlPct >= 0 ? '+' : ''}${pnlPct.toFixed(2)}%)`;
        }

        const distEl = document.getElementById(`posDist-${id}`);
        if (distEl && tp > 0) {
            const distTp = isLong ? ((tp - price) / price) * 100 : ((price - tp) / price) * 100;
            distEl.textContent = distTp > 0 ? `Target ${distTp.toFixed(1)}% away` : 'Target reached';
        }
    });

    if (hasOpen) {
        const uEl = document.getElementById('statUnrealizedPnl');
        if (uEl && _unpricedPositions > 0) {
            _applyUnpricedMtm();
        } else if (uEl) {
            uEl.textContent = `MTM: ${totalUnrealized >= 0 ? '+' : ''}₹${Number(totalUnrealized).toLocaleString('en-IN', { maximumFractionDigits: 0 })}`;
            uEl.style.color = totalUnrealized > 0 ? 'var(--green, #10b981)' : (totalUnrealized < 0 ? 'var(--red, #ef4444)' : 'var(--text-muted, #8b949e)');
        }
    }
}







// ── Open Position Detail Modal ───────────────────────────────
async function openPositionDetail(tradeId) {
    if (!tradeId) return;

    let trade = null;
    // 1. Try local caches first for instant render
    if (Array.isArray(window._lastOpenTrades)) {
        trade = window._lastOpenTrades.find(t => Number(t.id) === Number(tradeId));
    }
    if (!trade && Array.isArray(window._cachedOpenPositions)) {
        trade = window._cachedOpenPositions.find(t => Number(t.id) === Number(tradeId));
    }
    if (!trade && Array.isArray(window._cachedTradeHistory)) {
        trade = window._cachedTradeHistory.find(t => Number(t.id) === Number(tradeId));
    }

    // 2. Fetch fresh open positions if missing
    if (!trade) {
        try {
            const res = await fetchWithTimeout(`${API}/api/paper/open`, {}, 10000);
            const data = await parseJsonResponse(res);
            const openTrades = data.open_trades || [];
            trade = openTrades.find(t => Number(t.id) === Number(tradeId));
            if (openTrades.length) window._lastOpenTrades = openTrades;
        } catch (e) {
            console.warn('Failed to fetch open trades for detail:', e);
        }
    }

    // 3. Fallback to trade history if not open
    if (!trade) {
        try {
            const res = await fetchWithTimeout(`${API}/api/trades?limit=50`, {}, 10000);
            const data = await parseJsonResponse(res);
            const histTrades = data.trades || [];
            trade = histTrades.find(t => Number(t.id) === Number(tradeId));
            if (histTrades.length) window._cachedTradeHistory = histTrades;
        } catch (e) {
            console.warn('Failed to fetch trade history for detail:', e);
        }
    }

    if (!trade) {
        if (typeof showToast === 'function') {
            showToast('Trade #' + tradeId + ' details not found.', 'warning');
        } else {
            alert('Trade #' + tradeId + ' details not found.');
        }
        return;
    }

    const modalBackdrop = document.getElementById('positionDetailModalBackdrop');
    if (!modalBackdrop) return;

    const sym = trade.symbol || '';
    const currSym = _symCurr(sym);
    const isLong = trade.direction === 'LONG' || trade.direction === 'BUY';
    const sideClass = isLong ? 'dir-long' : 'dir-short';
    const sideText = isLong ? 'LONG' : 'SHORT';
    const entry = Number(trade.entry_price || 0);
    const sl = Number(trade.stop_loss || 0);
    const tp = Number(trade.target || 0);
    const qty = Number(trade.quantity || 1);
    const initQty = Number(trade.initial_quantity || qty);
    const isFallback = Boolean(trade.is_entry_fallback || trade.quote_source === 'ENTRY_FALLBACK' || trade.pnl_status === 'UNPRICED');

    // Current price / LTP
    const cachedTick = (typeof marketDataCache === 'object' && marketDataCache) ? marketDataCache[sym] : null;
    const cachedPrice = typeof cachedTick === 'object' && cachedTick ? (cachedTick.close ?? cachedTick.price ?? cachedTick.ltp) : cachedTick;
    const ltp = Number(trade.current_price ?? cachedPrice ?? entry);

    const isClosed = trade.status && trade.status !== 'OPEN';
    const exitPx = Number(trade.exit_price || ltp);
    const mult = isLong ? 1 : -1;
    const pnl = isClosed
        ? Number(trade.total_pnl != null ? trade.total_pnl : ((trade.pnl || 0) * qty))
        : (ltp - entry) * qty * mult;
    const pnlPct = isClosed
        ? Number(trade.pnl_pct || (entry > 0 ? ((exitPx - entry) / entry * 100 * mult) : 0))
        : (entry > 0 ? ((ltp - entry) / entry) * 100 * mult : 0);
    const pnlSign = pnl < -0.005 ? '-' : (pnl > 0.005 ? '+' : '');
    const pnlBg = pnl >= 0 ? 'rgba(16, 185, 129, 0.08)' : 'rgba(239, 68, 68, 0.08)';
    const pnlBorder = pnl >= 0 ? 'rgba(16, 185, 129, 0.25)' : 'rgba(239, 68, 68, 0.25)';
    const pnlColor = pnl >= 0 ? 'var(--green, #10b981)' : 'var(--red, #ef4444)';

    // Distances
    const comparePx = isClosed ? exitPx : ltp;
    const slDistPct = entry > 0 ? Math.abs((comparePx - sl) / comparePx * 100) : 0;
    const tpDistPct = comparePx > 0 && tp > 0 ? (isLong ? ((tp - comparePx) / comparePx * 100) : ((comparePx - tp) / comparePx * 100)) : 0;

    // Duration
    const duration = trade.duration_human || trade.time_in_trade_human || _fmtDuration(trade.entry_time, trade.exit_time || new Date().toISOString());

    // Update Header
    const titleEl = document.getElementById('posModalTitle');
    if (titleEl) titleEl.textContent = sym;
    const dirBadge = document.getElementById('posModalDirBadge');
    if (dirBadge) {
        dirBadge.className = `pos-dir-pill ${sideClass}`;
        dirBadge.textContent = sideText;
    }
    const idBadge = document.getElementById('posModalIdBadge');
    if (idBadge) idBadge.textContent = `#${trade.id}`;

    const subMeta = document.getElementById('posModalSubMeta');
    if (subMeta) {
        const exitNote = isClosed ? ` · Status: ${trade.exit_reason || trade.status}` : '';
        subMeta.textContent = `${trade.signal_type || 'AUTONOMOUS'} · ${trade.regime || 'MARKET'} Regime · Duration: ${duration}${exitNote}`;
    }

    // Status rendering
    const statusText = isClosed ? `● ${trade.status || 'CLOSED'}` : '● ACTIVE RUNNING';
    const statusColor = isClosed ? pnlColor : 'var(--green)';
    const pnlTitle = isClosed ? 'Final Realized P&amp;L' : 'Floating Unrealized P&amp;L';
    const posHorizonMeta = _getTradeHorizonMeta(sym, trade.signal_type || trade.strategy, trade.timeframe);

    // Render Rich Body
    const bodyEl = document.getElementById('posModalBody');
    if (bodyEl) {
        bodyEl.innerHTML = `
            ${trade.is_entry_fallback ? `
            <div style="background:rgba(245,158,11,0.1);border:1px solid rgba(245,158,11,0.3);border-radius:8px;padding:10px 14px;margin-bottom:14px;font-size:0.75rem;color:#f59e0b;display:flex;align-items:center;gap:10px;">
                <span style="font-size:1.1rem;">⚠️</span>
                <span><strong>Unquoted Entry Fallback:</strong> Real-time quote unavailable. Valuation computed from entry reference price (${currSym}${entry.toFixed(2)}) and will update automatically once market quotes resume.</span>
            </div>
            ` : ''}
            <!-- Live P&L Card -->
            <div style="background:${pnlBg};border:1px solid ${pnlBorder};border-radius:10px;padding:14px 16px;margin-bottom:16px;display:flex;justify-content:space-between;align-items:center;">
                <div>
                    <div style="font-size:0.72rem;color:var(--text-muted);text-transform:uppercase;letter-spacing:0.05em;">${pnlTitle}</div>
                    <div style="font-size:1.5rem;font-weight:800;font-family:var(--font-mono);line-height:1.2;margin-top:2px;color:${pnlColor};">
                        ${pnlSign}${currSym}${Math.abs(pnl).toFixed(2)}
                        <span style="font-size:0.95rem;font-weight:600;margin-left:6px;">(${pnlSign}${pnlPct.toFixed(2)}%)</span>
                    </div>
                </div>
                <div style="text-align:right;">
                    <div style="font-size:0.72rem;color:var(--text-muted);text-transform:uppercase;letter-spacing:0.05em;">Status</div>
                    <div style="font-size:0.9rem;font-weight:700;color:${statusColor};margin-top:4px;">${statusText}</div>
                </div>
            </div>

            <!-- Key Price Levels -->
            <div style="font-size:0.75rem;font-weight:700;color:#c9d1d9;text-transform:uppercase;letter-spacing:0.06em;margin-bottom:8px;">
                Price Targets &amp; Risk Protection
            </div>
            <div style="display:grid;grid-template-columns:repeat(3, 1fr);gap:10px;margin-bottom:16px;">
                <div style="background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.07);padding:10px 12px;border-radius:8px;">
                    <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;">Entry Price</div>
                    <div style="font-size:1.05rem;font-weight:700;font-family:var(--font-mono);color:#f0f6fc;margin-top:2px;">${currSym}${entry.toFixed(2)}</div>
                    <div style="font-size: 0.72rem;color:var(--text-muted);margin-top:2px;">Filled</div>
                </div>
                <div style="background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.07);padding:10px 12px;border-radius:8px;">
                    <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;">${isClosed ? 'Exit Price' : (trade.quote_status === 'LAST_SESSION_EOD' ? 'Last Session Mark' : (isFallback || trade.is_entry_fallback ? 'Reference Mark' : 'Live Market LTP'))}</div>
                    <div style="font-size:1.05rem;font-weight:700;font-family:var(--font-mono);color:#38bdf8;margin-top:2px;">${currSym}${isClosed ? exitPx.toFixed(2) : ltp.toFixed(2)}</div>
                    <div style="font-size: 0.72rem;color:${isClosed ? 'var(--text-muted)' : '#38bdf8'};margin-top:2px;">${isClosed ? (trade.exit_time ? 'Closed ' + new Date(trade.exit_time).toLocaleTimeString('en-IN', {hour:'2-digit', minute:'2-digit'}) : 'Closed') : (trade.quote_status === 'LAST_SESSION_EOD' ? 'Last Session EOD' : (isFallback || trade.is_entry_fallback || trade.is_stale_quote ? 'Reference Mark' : 'Real-Time'))}</div>
                </div>
                <div style="background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.07);padding:10px 12px;border-radius:8px;">
                    <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;">Stop Loss (SL)</div>
                    <div style="font-size:1.05rem;font-weight:700;font-family:var(--font-mono);color:var(--red);margin-top:2px;">${currSym}${sl.toFixed(2)}</div>
                    <div style="font-size: 0.72rem;color:var(--text-muted);margin-top:2px;">${slDistPct.toFixed(1)}% away</div>
                </div>
            </div>

            <div style="display:grid;grid-template-columns:repeat(3, 1fr);gap:10px;margin-bottom:16px;">
                <div style="background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.07);padding:10px 12px;border-radius:8px;">
                    <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;">Full Target (TP)</div>
                    <div style="font-size:1.05rem;font-weight:700;font-family:var(--font-mono);color:var(--green);margin-top:2px;">${currSym}${tp.toFixed(2)}</div>
                    <div style="font-size: 0.72rem;color:var(--text-muted);margin-top:2px;">${tpDistPct > 0 ? tpDistPct.toFixed(1) + '% away' : 'Target Reached'}</div>
                </div>
                <div style="background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.07);padding:10px 12px;border-radius:8px;">
                    <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;">Partial Target</div>
                    <div style="font-size:1.05rem;font-weight:700;font-family:var(--font-mono);color:#f59e0b;margin-top:2px;">${trade.partial_target > 0 ? currSym + Number(trade.partial_target).toFixed(2) : '—'}</div>
                    <div style="font-size: 0.72rem;color:var(--text-muted);margin-top:2px;">${trade.partial_taken ? '✅ Booked 50%' : 'Pending Scale-out'}</div>
                </div>
                <div style="background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.07);padding:10px 12px;border-radius:8px;">
                    <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;">Trailing SL</div>
                    <div style="font-size:1.05rem;font-weight:700;font-family:var(--font-mono);color:#c084fc;margin-top:2px;">📐 Active</div>
                    <div style="font-size: 0.72rem;color:var(--text-muted);margin-top:2px;">Dynamic Lock</div>
                </div>
            </div>

            <!-- Holding Horizon & Time Barrier (Square-Off) -->
            <div style="background:rgba(59,130,246,0.07);border:1px solid rgba(59,130,246,0.22);border-radius:8px;padding:12px 14px;margin-bottom:16px;display:flex;justify-content:space-between;align-items:center;">
                <div>
                    <div style="font-size:0.70rem;color:var(--text-muted);text-transform:uppercase;letter-spacing:0.04em;">Expected Target Horizon</div>
                    <div style="font-size:0.95rem;font-weight:700;color:#93c5fd;margin-top:2px;display:flex;align-items:center;gap:6px;">
                        ⏱️ ${posHorizonMeta.full}
                    </div>
                    <div style="font-size:0.72rem;color:var(--text-muted);margin-top:3px;">
                        ${posHorizonMeta.subtext}
                    </div>
                </div>
                <div style="text-align:right;">
                    <div style="font-size:0.70rem;color:var(--text-muted);text-transform:uppercase;letter-spacing:0.04em;">Time Barrier (Auto Square-Off)</div>
                    <div style="font-size:0.92rem;font-weight:700;font-family:var(--font-mono);color:#f0f6fc;margin-top:2px;">
                        ${posHorizonMeta.barrierFull}
                    </div>
                    <div style="font-size:0.70rem;color:#f59e0b;margin-top:3px;">
                        ⚠️ ${posHorizonMeta.rule}
                    </div>
                </div>
            </div>

            <!-- Execution & Quant Metadata -->
            <div style="font-size:0.75rem;font-weight:700;color:#c9d1d9;text-transform:uppercase;letter-spacing:0.06em;margin-bottom:8px;">
                Execution &amp; Sizing Intelligence
            </div>
            <div style="background:rgba(255,255,255,0.02);border:1px solid rgba(255,255,255,0.06);border-radius:8px;padding:12px;display:grid;grid-template-columns:1fr 1fr;gap:10px;font-size:0.8rem;">
                <div>
                    <span style="color:var(--text-muted);">Position Quantity:</span>
                    <b style="color:#f0f6fc;font-family:var(--font-mono);margin-left:6px;">${qty}</b>
                    ${initQty !== qty ? `<span style="font-size:0.7rem;color:var(--text-muted);"> (init: ${initQty})</span>` : ''}
                </div>
                <div>
                    <span style="color:var(--text-muted);">Entry Time:</span>
                    <b style="color:#f0f6fc;margin-left:6px;">${trade.entry_time ? new Date(trade.entry_time).toLocaleString('en-IN', {day:'2-digit', month:'short', hour:'2-digit', minute:'2-digit'}) : '—'}</b>
                </div>
                <div>
                    <span style="color:var(--text-muted);">Strategy / Engine:</span>
                    <b style="color:#38bdf8;margin-left:6px;">${trade.signal_type || 'AUTONOMOUS'}</b>
                </div>
                <div>
                    <span style="color:var(--text-muted);">Market Regime:</span>
                    <b style="color:#f0f6fc;margin-left:6px;">${trade.regime || 'UNKNOWN'}</b>
                </div>
                <div>
                    <span style="color:var(--text-muted);">AI Confidence:</span>
                    <b style="color:#10b981;margin-left:6px;">${trade.confidence ? Number(trade.confidence).toFixed(0) + '%' : '—'}</b>
                </div>
                <div>
                    <span style="color:var(--text-muted);">RSI at Entry:</span>
                    <b style="color:#f0f6fc;margin-left:6px;">${trade.rsi_at_entry ? Number(trade.rsi_at_entry).toFixed(1) : '—'}</b>
                </div>
            </div>
        `;
    }

    // Wire action buttons
    const viewChartBtn = document.getElementById('posModalViewChartBtn');
    if (viewChartBtn) {
        viewChartBtn.onclick = () => {
            closePositionDetailModal();
            if (typeof openSymbolModal === 'function') {
                openSymbolModal(sym);
            }
        };
    }

    const exitBtn = document.getElementById('posModalExitBtn');
    if (exitBtn) {
        if (isClosed) {
            exitBtn.style.display = 'none';
        } else {
            exitBtn.style.display = 'inline-block';
            exitBtn.onclick = () => {
                closePositionDetailModal();
                if (typeof closePaperTrade === 'function') {
                    closePaperTrade(trade.id, ltp);
                }
            };
        }
    }

    modalBackdrop.style.display = 'flex';
}

function closePositionDetailModal() {
    const modalBackdrop = document.getElementById('positionDetailModalBackdrop');
    if (modalBackdrop) modalBackdrop.style.display = 'none';
}

window.openPositionDetail = openPositionDetail;
window.closePositionDetailModal = closePositionDetailModal;


function updateStatsStrip(stats) {
    const fmt = (v) => _fmtMoney(v);

    let u = stats && stats.unrealized_pnl != null ? Number(stats.unrealized_pnl) : 0;
    if (u === 0 && Array.isArray(_lastOpenTrades) && _lastOpenTrades.length > 0) {
        const openMtm = _lastOpenTrades.reduce((sum, t) => {
            const val = Number(t.unrealized_pnl ?? t.unrealized_inr ?? t.pnl ?? 0);
            return sum + (isNaN(val) ? 0 : val);
        }, 0);
        if (openMtm !== 0) {
            u = openMtm;
        }
    }

    // Never substitute initial_capital as live equity during loading/429 errors.
    let cap = stats && (stats.total_equity != null ? Number(stats.total_equity) : (stats.capital != null ? Number(stats.capital) : null));
    if (cap != null && !isNaN(cap) && u !== 0) {
        const cashCap = stats && (stats.cash_capital != null ? Number(stats.cash_capital) : (stats.capital != null ? Number(stats.capital) : null));
        if (cashCap != null && Math.abs(cap - cashCap) < 1.0) {
            cap = cashCap + u;
        }
    }

    const capEl = document.getElementById('statCapital');
    if (capEl) capEl.textContent = cap != null && !isNaN(cap) ? fmt(cap) : 'Loading…';

    const seedEl = document.getElementById('statCapitalSeed');
    if (seedEl && stats && stats.initial_capital != null) {
        seedEl.textContent = `Seed: ${fmt(stats.initial_capital)}`;
    }

    const uEl = document.getElementById('statUnrealizedPnl');
    if (uEl && _unpricedPositions > 0) {
        _applyUnpricedMtm();
    } else if (uEl) {
        uEl.textContent = `MTM: ${u >= 0 ? '+' : ''}${fmt(u)}`;
        uEl.style.color = u > 0 ? 'var(--green, #10b981)' : (u < 0 ? 'var(--red, #ef4444)' : 'var(--text-muted, #8b949e)');
    }

    const pnlEl = document.getElementById('statPnl') || document.getElementById('statTotalPnl');



    const pnl = stats ? stats.total_pnl : null;



    if (pnl != null) {



        pnlEl.textContent = _fmtSignedMoney(pnl);



        pnlEl.style.color = pnl >= 0 ? 'var(--green)' : 'var(--red)';
        const excludedN = Number(stats?.excluded_legacy_trades || 0);
        const rawPnl = stats?.raw_total_pnl;
        if (excludedN > 0 && rawPnl != null && Number.isFinite(Number(rawPnl))) {
            pnlEl.title = `Eligible INR realized P&L across ${Number(stats?.eligible_trades ?? stats?.total_trades ?? 0)} trades (${excludedN} legacy/USD trades excluded). All-time cash Δ vs seed: ${_fmtSignedMoney(Number(rawPnl))}`;
        } else {
            pnlEl.title = '';
        }



    } else {



        pnlEl.textContent = '—';



    }



    const closedTrades = Number(stats?.total_trades || 0);
    const liveOpenCount = Array.isArray(_lastOpenTrades) ? _lastOpenTrades.length : 0;
    const openTrades = stats?.open_trades != null ? Number(stats.open_trades) : liveOpenCount;
    const effectiveOpen = Math.max(openTrades, liveOpenCount);

    const statSummary = typeof formatTradeStatsSummary === 'function'
        ? formatTradeStatsSummary(stats, closedTrades)
        : { winRateDisplay: '—', subText: '0 closed trades', titleText: '', closedSubDetail: `${closedTrades} closed` };

    document.getElementById('statWinRate').textContent = statSummary.winRateDisplay;
    const wrSub = document.getElementById('statWinRateSub');
    if (wrSub) {
        wrSub.textContent = statSummary.subText;
        wrSub.title = statSummary.titleText;
    }

    // Hero metric tile is "Open Positions", so the primary number is ALWAYS the count of active open positions!
    const tradesEl = document.getElementById('statTrades');
    if (tradesEl) {
        tradesEl.textContent = `${effectiveOpen}`;
    }
    const subTradesEl = document.getElementById('statTradesSubDetail');
    if (subTradesEl) {
        subTradesEl.textContent = statSummary.closedSubDetail;
    }







    const hint = document.getElementById('statsHint');



    if (hint) {



        if (closedTrades === 0 && openTrades === 0) {



            hint.style.display = 'block';



            hint.textContent = 'No trades yet — click "⚡ Paper Trade" on any signal card below to start simulated execution.';



        } else if (effectiveOpen > 0 && closedTrades === 0) {



            hint.style.display = 'block';



            hint.textContent = `${effectiveOpen} paper trade(s) actively running in real-time. P&L and win rate will finalize on exit.`;



        } else {



            hint.style.display = 'none';



        }



    }



}







// ── Paper Trading Scorecard Banner & EOD Resolve ─────────



async function loadPaperScorecard() {



    const banner = document.getElementById('paperScorecardBanner');



    if (!banner) return;



    try {



        const res = await fetchWithTimeout(`${API}/api/paper/scorecard`, {}, 8000);



        if (!res.ok) return;



        const data = await res.json();



        banner.style.display = 'block';



        const badge = document.getElementById('paperUnlockBadge');



        if (badge) {



            const level = (data.unlock_level || 'grey').toLowerCase();



            badge.textContent = level === 'green' ? 'VALIDATED' : level === 'orange' ? 'IN PROGRESS' : level === 'red' ? 'LOW WR' : 'BUILDING';



            const colorMap = { green: 'var(--green, #10b981)', orange: '#f59e0b', red: 'var(--red, #ef4444)', grey: '#9ca3af' };



            badge.style.color = colorMap[level] || '#9ca3af';



            badge.style.borderColor = badge.style.color;



        }



        const totalEl = document.getElementById('paperTotalTrades');



        if (totalEl) totalEl.textContent = data.total_trades ?? 0;



        const openEl = document.getElementById('paperOpenTrades');



        if (openEl) openEl.textContent = data.open_trades ?? 0;



        const wrEl = document.getElementById('paperWinRate');



        if (wrEl) wrEl.textContent = data.win_rate_pct != null ? `${Number(data.win_rate_pct).toFixed(1)}%` : '—';



        const msgEl = document.getElementById('paperUnlockMsg');



        if (msgEl) msgEl.textContent = data.unlock_message || '';



    } catch (e) {



        console.debug('loadPaperScorecard failed:', e);



    }



}







async function paperResolveEOD() {



    showToast('⏳ Resolving paper trades against EOD prices...', 'info');



    try {



        const res = await fetchWithTimeout(`${API}/api/paper/resolve`, { method: 'POST', headers: _getAuthHeaders() }, 15000);



        if (res.status === 401 || res.status === 403) {



            _handleAuthChallenge(res.status);



            return;



        }



        let data = {};



        try { data = await res.json(); } catch (_) { data = {}; }



        if (!res.ok) {



            showToast('EOD resolution failed (' + res.status + '): ' + (data.detail || data.error || 'Server error'), 'error');



            return;



        }



        showToast(`✅ EOD Resolve: ${data.resolved ?? 0} resolved, ${data.open_remaining ?? 0} open`, 'success');



        loadPaperScorecard();
        loadPortfolio();



    } catch (e) {



            showToast('EOD resolution failed (' + res.status + '): ' + (data.detail || data.error || 'Server error'), 'error');



    }



}







window.loadPaperScorecard = loadPaperScorecard;



window.paperResolveEOD = paperResolveEOD;















function _getIstDate() {



    const fmt = new Intl.DateTimeFormat('en-US', {



        timeZone: 'Asia/Kolkata',



        year: 'numeric',



        month: '2-digit',



        day: '2-digit',



        hour: '2-digit',



        minute: '2-digit',



        second: '2-digit',



        hour12: false,



    });



    const parts = Object.fromEntries(fmt.formatToParts(new Date()).map(p => [p.type, p.value]));



    return {



        year: Number(parts.year),



        month: Number(parts.month),



        day: Number(parts.day),



        hour: Number(parts.hour),



        minute: Number(parts.minute),



        second: Number(parts.second),



    };



}











function _isNseMarketOpen() {



    const t = _getIstDate();



    const jsDay = new Date(Date.UTC(t.year, t.month - 1, t.day)).getUTCDay();



    if (jsDay === 0 || jsDay === 6) return false;



    const mins = t.hour * 60 + t.minute;



    return mins >= (9 * 60 + 15) && mins <= (15 * 60 + 30);



}











function _nextNseOpenLabel() {
    const t = _getIstDate();
    const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
    const curDate = new Date(Date.UTC(t.year, t.month - 1, t.day));
    const currentMins = t.hour * 60 + t.minute;

    for (let i = 0; i < 8; i++) {
        const candidate = new Date(curDate.getTime() + i * 86400000);
        const dayOfWeek = candidate.getUTCDay();
        if (dayOfWeek === 0 || dayOfWeek === 6) continue;
        if (i === 0 && currentMins >= (9 * 60 + 15)) continue;

        const dayNum = String(candidate.getUTCDate()).padStart(2, '0');
        const monthName = months[candidate.getUTCMonth()];
        return `${dayNum} ${monthName}, 09:15 am`;
    }
    return '09:15 AM IST';



    return '09:15 AM IST';



}











function updateMarketSessionBanner() {
    const banner = document.getElementById('marketSessionBanner');
    if (!banner) return;
    const focusCfg = (typeof _marketFocusConfig === 'object' && _marketFocusConfig) ? _marketFocusConfig : null;
    const activeFocus = String((focusCfg && focusCfg.active_focus) || 'all').toLowerCase();
    const nseDisabled = Boolean(focusCfg && (focusCfg.nse_enabled === false || activeFocus === 'crypto' || activeFocus === 'forex'));
    if (nseDisabled || _isNseMarketOpen()) {
        banner.style.display = 'none';
        banner.textContent = '';
        return;
    }
    banner.style.display = 'flex';
    banner.textContent = `Market Closed · Opens at 9:15 AM IST · Showing last session signals (next open: ${_nextNseOpenLabel()})`;
}











function initSignalControls() {



    const toggle = document.getElementById('showSkipToggle');



    if (toggle) {



        toggle.checked = _showSkipSignals;



        toggle.addEventListener('change', () => {



            _showSkipSignals = Boolean(toggle.checked);



            renderSignals(allSignals);



        });



    }







    document.querySelectorAll('.signal-filter-btn').forEach(btn => {



        btn.addEventListener('click', () => {



            _signalTypeFilter = btn.dataset.signalFilter || 'all';



            document.querySelectorAll('.signal-filter-btn').forEach(b => b.classList.remove('active'));



            btn.classList.add('active');



            renderSignals(allSignals);



        });



    });







    const sortSelect = document.getElementById('signalSortSelect');



    if (sortSelect) {



        sortSelect.value = _signalSortMode;



        sortSelect.addEventListener('change', () => {



            _signalSortMode = sortSelect.value;



            renderSignals(allSignals);



        });



    }



}











// ── Render Signal Cards ─────────────────────────────────







function renderConflictBadge(conflict) {



    if (!conflict || typeof conflict !== 'object') return '';



    const severity = String(conflict.severity || 'none').toLowerCase();



    const reasons = Array.isArray(conflict.reasons) ? conflict.reasons : [];



    if (severity === 'none' || reasons.length === 0) return '';







    const title = reasons.join(' | ').replace(/"/g, '&quot;');



    if (severity === 'block') {



        return '<span class="skip-badge" style="background:rgba(239,68,68,0.14);color:#ef4444;border:1px solid rgba(239,68,68,0.4);" title="' + title + '">🚫 BLOCKED</span>';



    }



    return '<span class="skip-badge" style="background:rgba(245,158,11,0.15);color:#f59e0b;border:1px solid rgba(245,158,11,0.35);" title="' + title + '">⚠️ CONFLICT</span>';



}







function renderMoodSplit(split) {



    const safeSplit = split && typeof split === 'object' ? split : {};



    const breadth = safeSplit.breadth || {};



    const signalBias = safeSplit.signal_bias || {};



    const composite = safeSplit.composite || {};







    const panel = (title, data) => {



        const label = String(data.label || 'NEUTRAL').toUpperCase();



        const score = Number(data.score || 50).toFixed(1);



        const detail = String(data.detail || 'No details available');



        let tone = 'var(--text-muted)';



        if (label === 'BULLISH') tone = 'var(--green)';



        if (label === 'BEARISH') tone = 'var(--red)';







        return `



            <div style="border:1px solid var(--border);background:var(--surface);border-radius:8px;padding:0.5rem 0.55rem;">



                <div style="font-size: 0.70rem;color:var(--text-muted);text-transform:uppercase;letter-spacing:0.05em;">${title}</div>



                <div style="font-size:0.78rem;font-weight:700;color:${tone};margin-top:0.2rem;">${label} ${score}%</div>



                <div style="font-size: 0.72rem;color:var(--text-muted);margin-top:0.12rem;">${detail}</div>



            </div>



        `;



    };







    return `



        <div style="display:grid;grid-template-columns:1fr 1fr;gap:0.5rem;margin-top:0.55rem;">



            ${panel('MARKET BREADTH', breadth)}



            ${panel('SIGNAL BIAS', signalBias)}



        </div>



        <div style="margin-top:0.45rem;font-size:0.74rem;color:var(--text-muted);">



            Composite: <span style="color:var(--text-primary);font-weight:700;">${Number(composite.score || 50).toFixed(1)} / 100</span>



            <span style="margin-left:0.35rem;">${String(composite.note || '')}</span>



        </div>



    `;



}







function renderSignals(signals) {



    const grid = document.getElementById('signalsGrid');



    const filterNote = document.getElementById('signalsFilterNote');



    const skipLabel = document.getElementById('showSkipLabel');



    grid.querySelectorAll('.signal-card, .error-state').forEach(el => el.remove());







    const activeFocus = String(_marketFocusConfig && _marketFocusConfig.active_focus || 'all').toLowerCase();
    const nseOnCfg = !(_marketFocusConfig && _marketFocusConfig.nse_enabled === false) && activeFocus !== 'crypto' && activeFocus !== 'forex';
    const isForexSym = (s) => /^(EUR|GBP|AUD|NZD|USD|CAD|CHF|JPY|INR|SGD|HKD|XAU|XAG)\/[A-Z]{3}$/.test(String(s || '').trim().toUpperCase());
    const isCryptoSym = (s) => {
        const u = String(s || '').trim().toUpperCase();
        if (isForexSym(u)) return false;
        return u.includes('USDT') || u.includes('USDC') || (u.includes('/') && (u.endsWith('USD') || u.endsWith('BTC') || u.endsWith('ETH')));
    };
    let scopedSignals = signals.filter(sig => {
        const sym = sig && sig.symbol;
        const isC = isCryptoSym(sym);
        const isF = isForexSym(sym);
        if (activeFocus === 'nse') return !isC && !isF;
        if (activeFocus === 'crypto') return isC;
        if (activeFocus === 'forex') return isF;
        if (!nseOnCfg && !isC && !isF) return false;
        if (_marketFocusConfig && _marketFocusConfig.crypto_enabled === false && isC) return false;
        if (_marketFocusConfig && _marketFocusConfig.forex_enabled === false && isF) return false;
        return true;
    });

    let visibleSignals = _showSkipSignals
        ? scopedSignals
        : scopedSignals.filter(sig => String(sig.signal || '').toUpperCase() !== 'SKIP');







    visibleSignals = visibleSignals.filter(sig => {



        const s = String(sig.signal || '').toUpperCase();



        const conf = Number(sig.confidence || 0);



        if (_signalTypeFilter === 'buy') return s === 'LONG' || s === 'BUY';



        if (_signalTypeFilter === 'sell') return s === 'SHORT' || s === 'SELL';



        if (_signalTypeFilter === 'high_conf') return conf > 75;



        return true;



    });







    const sorters = {



        qs_desc: (a, b) => Number(b.quality_score || 0) - Number(a.quality_score || 0),



        conf_desc: (a, b) => Number(b.confidence || 0) - Number(a.confidence || 0),



        signal_type: (a, b) => {



            const rank = { LONG: 0, BUY: 0, SHORT: 1, SELL: 1, SKIP: 2, HOLD: 3 };



            return (rank[String(a.signal || '').toUpperCase()] ?? 9) - (rank[String(b.signal || '').toUpperCase()] ?? 9);



        },



    };



    visibleSignals.sort(sorters[_signalSortMode] || sorters.qs_desc);







    if (skipLabel) {



        const filteredCount = scopedSignals.filter(sig => String(sig.signal || '').toUpperCase() === 'SKIP').length;



        skipLabel.textContent = `Show filtered signals (${filteredCount} SKIP)`;



    }







    if (filterNote) {



        const filterMap = {



            all: 'All',



            buy: 'BUY',



            sell: 'SELL',



            high_conf: 'High Confidence (>75%)',



        };



        if (_showSkipSignals) {



            filterNote.textContent = `Showing ${visibleSignals.length} signals · Filter: ${filterMap[_signalTypeFilter] || 'All'} · Sort: ${_signalSortMode}`;



        } else {



            filterNote.textContent = `Showing ${visibleSignals.length}/${scopedSignals.length} · SKIP hidden by default · Filter: ${filterMap[_signalTypeFilter] || 'All'} · Sort: ${_signalSortMode}`;



        }



    }







    window._lastFilteredSignals = visibleSignals;
    visibleSignals.forEach((sig, i) => {



        const card = document.createElement('div');



        const isSkip = sig.signal === 'SKIP';



        // Map LONG→buy, SHORT→sell for CSS classes (existing styles)



        const displaySignal = sig.signal === 'LONG' ? 'BUY' : sig.signal === 'SHORT' ? 'SELL' : sig.signal;



        const signalLower = displaySignal.toLowerCase();



        card.className = `signal-card card-${signalLower}`;



        if (sig.stale) card.classList.add('card-stale');



        if (isSkip)   card.classList.add('card-skip');



        card.style.animationDelay = `${i * 0.06}s`;



        card.onclick = () => openSymbolModal(sig.symbol);







        const curr = _symCurr(sig.symbol);



        const fmtPrice = (v) => { if (v == null) return '—'; const num = Number(v); if (isNaN(num)) return String(v); const digits = (num !== 0 && Math.abs(num) < 0.001) ? 8 : ((num !== 0 && Math.abs(num) < 0.1) ? 6 : (Math.abs(num) < 10 ? 4 : 2)); return `${curr}${num.toLocaleString('en-US', { minimumFractionDigits: digits < 2 ? digits : 2, maximumFractionDigits: digits })}`; };







        let rsiClass = 'rsi-normal';



        if (sig.rsi && sig.rsi < 30) rsiClass = 'rsi-oversold';



        else if (sig.rsi && sig.rsi > 70) rsiClass = 'rsi-overbought';







        const trend = (sig.trend || 'NEUTRAL').replace('TrendDirection.', '');



        let trendClass = 'neutral';



        if (trend.toUpperCase().includes('BULL')) trendClass = 'bullish';



        else if (trend.toUpperCase().includes('BEAR')) trendClass = 'bearish';







        const regime = (sig.regime || 'RANGING').toLowerCase().replace(' ', '_');



        const regimeLabel = String(sig.regime || 'RANGING').replace('_', ' ');







        const conf = Math.min(sig.confidence || 0, 85);



        const circumference = 2 * Math.PI * 36;



        const offset = circumference - (conf / 100) * circumference;



        let ringColor = '#ef4444';



        let ringGlow = 'rgba(239,68,68,0.25)';



        if (conf >= 65) { ringColor = '#10b981'; ringGlow = 'rgba(16,185,129,0.3)'; }



        else if (conf >= 40) { ringColor = '#f59e0b'; ringGlow = 'rgba(245,158,11,0.25)'; }







        const staleMins = Number(sig.stale_minutes || 0);



        const staleLimit = String(sig.symbol || '').includes('/') ? 60 : 30;



        const _isCryptoSig = String(sig.symbol || '').toUpperCase().includes('USDT');
        const isMarketClosed = !_isCryptoSig && !_isNseMarketOpen();



        const staleBadge = sig.stale



            ? (isMarketClosed



                ? ''



                : `<span class="stale-badge" title="Signal age: ${staleMins.toFixed(1)} min">STALE > ${staleLimit}m</span>`)



            : '';



        const skipReason = String(sig.skip_reason || '').trim();



        const conflictReason = String(sig.signal_conflict || '').trim();



        const conflictPayload = (sig.conflict && typeof sig.conflict === 'object')



            ? sig.conflict



            : (conflictReason



                ? { severity: 'warn', reasons: [conflictReason] }



                : null);



        const skipBadge = isSkip



            ? `<span class="skip-badge" title="${skipReason ? `Skipped: ${skipReason}` : 'Setup detected but quality or safety gates blocked this trade.'}">SKIP</span>`



            : '';



        const conflictBadge = renderConflictBadge(conflictPayload);







        // Quality score badge



        const qs = sig.quality_score ?? 0;



        const qg = sig.quality_grade || 'D';



        const qualityHint = (isSkip && qs >= 70 && skipReason)



            ? `Quality Score: ${qs}/100. Blocked by safety gate: ${skipReason}`



            : `Quality Score: ${qs}/100. Tradeable setups are usually QS >= 70.`;



        const qualityBadge = `<span class="quality-badge quality-${qg}" title="${qualityHint}">QS ${qs}</span>`;







        const entryVal = Number(sig.entry);
        const slVal = Number(sig.stop_loss);
        const tpVal = Number(sig.target);
        const hasTradeLevels = sig.stop_loss != null && sig.target != null && Number(sig.stop_loss) > 0 && Number(sig.target) > 0;

        let rrLabel = '—';
        if (hasTradeLevels && Number.isFinite(entryVal) && Number.isFinite(slVal) && Number.isFinite(tpVal)) {
            const risk = Math.abs(entryVal - slVal);
            const reward = Math.abs(tpVal - entryVal);
            if (risk > 0 && reward > 0) {
                rrLabel = `1:${(reward / risk).toFixed(2)}`;
            }
        }







        // Data quality dot



        const dq = sig.data_quality ?? 100;



        const dqClass = dq >= 95 ? 'dq-good' : dq >= 80 ? 'dq-warn' : 'dq-bad';



        const dqDot = `<span class="dq-dot ${dqClass}" title="Data quality: ${dq}%"></span>`;







        // MACD histogram value



        const macdVal = sig.macd_hist != null ? Number(sig.macd_hist).toFixed(3) : null;







        // Display signal label: LONG→LONG, SHORT→SHORT, SKIP→SKIP, HOLD→HOLD



        // Always render the shared vocabulary, whatever spelling the signal
        // carries (rows persisted as BUY/SELL still read LONG/SHORT).
        const rawSignal = String(sig.signal || 'HOLD').toUpperCase();
        const signalLabel = rawSignal === 'BUY' ? 'LONG' : rawSignal === 'SELL' ? 'SHORT' : rawSignal;







        const signalDate = sig.timestamp ? new Date(sig.timestamp) : null;



        const timeStr = signalDate && !isNaN(signalDate.getTime()) ? signalDate.toLocaleTimeString('en-IN', {hour: '2-digit', minute:'2-digit'}) : '--';







        // RSI visual bar
        const rsiVal = sig.rsi ?? null;
        const rsiNum = rsiVal !== null && Number.isFinite(Number(rsiVal)) ? Number(rsiVal) : null;
        const rsiDisplay = rsiNum !== null ? rsiNum.toFixed(1) : '—';

        let rsiBarColor = 'var(--text-muted)';

        if (rsiNum !== null) {

            if (rsiNum < 30) rsiBarColor = 'var(--green)';

            else if (rsiNum > 70) rsiBarColor = 'var(--red)';

            else rsiBarColor = 'var(--accent-light)';

        }

        const rsiBarWidth = rsiNum !== null ? Math.min(Math.max(rsiNum, 0), 100) : 0;







        // Trend arrow



        let trendArrow = '→';



        if (trendClass === 'bullish') trendArrow = '↗';



        else if (trendClass === 'bearish') trendArrow = '↘';







        let sparklineSvg = '';



        if (sig.sparkline && sig.sparkline.length > 1) {



            const minP = Math.min(...sig.sparkline);



            const maxP = Math.max(...sig.sparkline);



            const range = maxP - minP || 1;



            const pts = sig.sparkline.map((p, idx) => {



                const x = (idx / (sig.sparkline.length - 1)) * 64;



                const y = 22 - ((p - minP) / range) * 22;



                return `${x},${y}`;



            }).join(' ');



            



            const isUp = sig.sparkline[sig.sparkline.length-1] >= sig.sparkline[0];



            const spLineColor = isUp ? 'var(--green)' : 'var(--red)';



            const spFillColor = isUp ? 'rgba(16,185,129,0.08)' : 'rgba(239,68,68,0.08)';



            const fillPts = `0,22 ${pts} 64,22`;



            



            sparklineSvg = `



                <div class="sparkline-wrap" title="Last 20 candles">



                    <svg viewBox="0 0 64 22" width="64" height="22" style="overflow:visible;">



                        <polygon points="${fillPts}" fill="${spFillColor}"/>



                        <polyline points="${pts}" fill="none" stroke="${spLineColor}" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>



                    </svg>



                </div>



            `;



        }







        const ctxScore = Number(sig.context_score ?? 0);



        const ctxBarWidth = Math.min(100, Math.max(0, ((ctxScore + 1) / 2) * 100));



        const ctxTone = ctxScore > 0.15 ? 'var(--green)' : ctxScore < -0.15 ? 'var(--red)' : 'var(--text-muted)';



        const newsSent = Number(sig.news_sentiment_24hr ?? 0);



        const newsLabel = newsSent > 0.1 ? 'Bullish' : newsSent < -0.1 ? 'Bearish' : 'Neutral';



        const eventDays = Number(sig.days_to_next_event ?? 99);



        const eventWarn = eventDays <= 3 ? `⚠ Event in ${eventDays}d` : '';



        const contextWarning = sig.context_warning ? String(sig.context_warning) : '';



        const driftDetected = Boolean(sig.drift_detected);



        const driftZ = Number(sig.drift_z_score ?? 0);



        const driftFeature = String(sig.drift_feature || '');



        const driftWarn = driftDetected ? `⚠ Drift ${driftZ.toFixed(1)}σ${driftFeature ? ` (${driftFeature})` : ''}` : '';







        const isPinned = _watchlist.has(sig.symbol);



        const isStale = Boolean(sig.stale || sig.is_stale || sig.freshness === 'stale');
        const isBlocked = Boolean(sig.is_blocked || sig.in_avoid_list || (sig.blockers && sig.blockers.length > 0));
        const numEntry = Number(sig.entry || sig.close || 0);
        const numSl = Number(sig.stop_loss || 0);
        const numTp = Number(sig.target || 0);
        const isLongSignal = ['LONG', 'BUY'].includes(String(sig.signal || '').toUpperCase());
        const isShortSignal = ['SHORT', 'SELL'].includes(String(sig.signal || '').toUpperCase());
        const hasValidGeometry = numEntry > 0 && numSl > 0 && numTp > 0 && (
            isLongSignal ? (numSl < numEntry && numEntry < numTp) :
            isShortSignal ? (numTp < numEntry && numEntry < numSl) :
            false
        );

        const isActionable = (isLongSignal || isShortSignal) && !isSkip && !isStale && !isBlocked && hasValidGeometry;

        const tradeDir = isLongSignal ? 'LONG' : 'SHORT';



        let tradeActionHtml = '';
        if (isActionable) {
            tradeActionHtml = `<div style="margin-top:0.6rem;padding-top:0.45rem;border-top:1px solid rgba(255,255,255,0.06);display:flex;justify-content:flex-end;">
                <button type="button" class="btn btn-primary" onclick="event.stopPropagation();takePaperTrade('${_escHtml(sig.symbol)}', '${tradeDir}', ${Number(sig.entry || sig.close || 0)}, ${Number(sig.stop_loss || 0)}, ${Number(sig.target || 0)}, ${Number(sig.atr || 0)}, '${_escHtml(sig.strategy || 'SIGNAL')}', this, { confidence: ${Number(sig.confidence || 0)}, regime: '${_escHtml(sig.regime || 'TRENDING')}', rsi: ${Number(sig.rsi || 0)} })" style="font-size:0.75rem;padding:0.35rem 0.75rem;cursor:pointer;border-radius:5px;background:linear-gradient(135deg, #4f46e5 0%, #3b82f6 100%);color:#fff;border:none;font-weight:600;display:flex;align-items:center;gap:4px;">⚡ Paper Trade</button>
            </div>`;
        } else if (['LONG', 'BUY', 'SHORT', 'SELL'].includes(String(sig.signal || '').toUpperCase())) {
            const blockReason = isStale ? 'Stale Data' : (isBlocked ? 'Setup Blocked' : (!hasValidGeometry ? 'Degenerate Geometry' : 'Not Actionable'));
            tradeActionHtml = `<div style="margin-top:0.6rem;padding-top:0.45rem;border-top:1px solid rgba(255,255,255,0.06);display:flex;justify-content:flex-end;">
                <button type="button" class="btn btn-secondary" disabled style="font-size:0.72rem;padding:0.3rem 0.65rem;border-radius:5px;background:rgba(255,255,255,0.05);color:var(--text-muted);border:1px solid rgba(255,255,255,0.1);cursor:not-allowed;" title="${blockReason}">🔒 ${blockReason}</button>
            </div>`;
        }



        card.innerHTML = `



            <div class="card-top">



                <div style="display:flex;align-items:center;gap:0.4rem;flex-wrap:wrap;flex:1">



                    <span class="card-symbol signal-symbol">${sig.symbol}</span>${dqDot}



                    <span class="regime-badge regime-${regime}">${regimeLabel}</span>



                    ${staleBadge}${skipBadge}${conflictBadge}



                    <button class="p4-card-pin ${isPinned ? 'pinned' : ''}" onclick="event.stopPropagation();toggleWatchlist('${sig.symbol}')" title="${isPinned ? 'Unpin from watchlist' : 'Pin to watchlist'}">${isPinned ? '★' : '☆'}</button>



                </div>



                <div style="text-align:right;display:flex;flex-direction:column;align-items:flex-end;">



                    <span class="card-price signal-price" data-price="${sig.close ?? 0}">${fmtPrice(sig.close)}</span>



                    <span class="signal-time-chip">${timeStr}</span>



                </div>



            </div>



            <div class="card-signal-row">



                <div style="display:flex;align-items:center;gap:0.4rem;flex-wrap:wrap">



                    <div class="signal-badge ${signalLower}">${signalLabel}</div>



                    ${qualityBadge}



                </div>



                <div class="confidence-wrap">



                    <div class="confidence-ring" style="--ring-glow-color:${ringGlow}">



                        <svg viewBox="0 0 80 80">



                            <circle class="ring-bg" cx="40" cy="40" r="36"/>



                            <circle class="ring-fill" cx="40" cy="40" r="36"



                                style="stroke-dashoffset: ${offset}; stroke: ${ringColor};"/>



                        </svg>



                        <span class="confidence-value" style="color:${ringColor}">${conf}%</span>



                    </div>



                    <span class="confidence-label">Confidence</span>



                </div>



            </div>



            <div class="card-levels">



                <div class="level entry">



                    <span class="level-label">Entry</span>



                    <span class="level-value">${(!hasTradeLevels || ['HOLD', 'SKIP', 'MONITOR'].includes(String(sig.signal || '').toUpperCase())) ? '—' : fmtPrice(sig.entry)}</span>



                </div>



                <div class="level sl">



                    <span class="level-label">Stop Loss</span>



                    <span class="level-value">${fmtPrice(sig.stop_loss)}</span>



                </div>



                <div class="level tp">



                    <span class="level-label">Target</span>



                    <span class="level-value">${fmtPrice(sig.target)}</span>



                </div>



                <div class="level rr">



                    <span class="level-label">R:R</span>



                    <span class="level-value">${rrLabel}</span>



                </div>



            </div>



            <div class="card-indicators">



                <div class="indicator rsi-bar-wrap">



                    <span class="indicator-label">RSI</span>



                    <span class="indicator-value ${rsiClass}">${rsiDisplay}</span>



                    ${rsiVal !== null ? `<div class="rsi-mini-bar"><div class="rsi-mini-fill" style="width:${rsiBarWidth}%;background:${rsiBarColor}"></div></div>` : ''}



                </div>



                <div class="indicator">



                    <span class="indicator-label">Trend</span>



                    <span class="trend-arrow ${trendClass}">${trendArrow}</span>



                    <span class="indicator-value ${trendClass}">${trend}</span>



                </div>



                ${sparklineSvg}



                ${macdVal != null ? `



                <div class="indicator">



                    <span class="indicator-label">MACD</span>



                    <span class="indicator-value ${parseFloat(macdVal) >= 0 ? 'bullish' : 'bearish'}">${macdVal}</span>



                </div>` : ''}



            </div>



            <div style="margin-top:0.5rem;padding-top:0.5rem;border-top:1px solid var(--border-color);">



                <div style="display:flex;justify-content:space-between;align-items:center;font-size: 0.72rem;color:var(--text-muted);">



                    <span>Context Score</span>



                    <span style="color:${ctxTone};font-weight:700;">${ctxScore.toFixed(2)}</span>



                </div>



                <div style="margin-top:0.2rem;height:6px;background:rgba(255,255,255,0.08);border-radius:99px;overflow:hidden;">



                    <div style="height:100%;width:${ctxBarWidth}%;background:${ctxTone};border-radius:99px;"></div>



                </div>



                <div style="margin-top:0.35rem;display:flex;justify-content:space-between;gap:0.5rem;font-size: 0.72rem;">



                    <span style="color:var(--text-muted)">News: <b style="color:${newsSent >= 0 ? 'var(--green)' : 'var(--red)'}">${newsLabel}</b></span>



                    ${eventWarn ? `<span style="color:var(--yellow);font-weight:700;">${eventWarn}</span>` : '<span></span>'}



                </div>



                ${driftWarn ? `<div style="margin-top:0.28rem;font-size: 0.72rem;color:var(--orange)">${driftWarn}</div>` : ''}



                ${contextWarning ? `<div style="margin-top:0.28rem;font-size: 0.72rem;color:var(--yellow)">${contextWarning}</div>` : ''}



            </div>



            ${tradeActionHtml}



        `;







        grid.appendChild(card);



    });



}











// ── Summary ─────────────────────────────────────────────







function updateSummary(signals) {



    let buy = 0, sell = 0, hold = 0;



    signals.forEach(s => {



        // LONG=BUY, SHORT=SELL, SKIP/HOLD=neutral



        if (s.signal === 'BUY' || s.signal === 'LONG')   buy++;



        else if (s.signal === 'SELL' || s.signal === 'SHORT') sell++;



        else hold++;



    });



    document.getElementById('sumBuy').textContent = buy;



    document.getElementById('sumSell').textContent = sell;



    document.getElementById('sumHold').textContent = hold;



}











function updateMarketIntel(dashboardData) {



    if (!dashboardData || typeof dashboardData !== 'object') return;







    if (dashboardData.mood) {



        updateMarketMood(dashboardData.mood);



    }







    const summaryEl = document.getElementById('aiSummaryText');



    const summary = dashboardData.ai_summary;



    if (summaryEl) {



        if (summary && Array.isArray(summary.lines) && summary.lines.length > 0) {



            summaryEl.textContent = summary.lines.join(' ');



        } else if (summary && summary.summary) {



            summaryEl.textContent = summary.summary;



        }



    }







    const chipsEl = document.getElementById('topMoverChips');



    if (chipsEl) {



        const gainers = (dashboardData.movers && dashboardData.movers.gainers) || [];



        const losers = (dashboardData.movers && dashboardData.movers.losers) || [];



        const top = [



            ...gainers.slice(0, 3).map(s => ({ ...s, _dir: 'up' })),



            ...losers.slice(0, 3).map(s => ({ ...s, _dir: 'down' })),



        ];







        if (top.length === 0) {



            chipsEl.innerHTML = '<span class="mover-chip">No mover data</span>';



        } else {



            chipsEl.innerHTML = top.map(s => {



                const pct = Number(s.pct_change || 0);



                const sign = pct >= 0 ? '+' : '';



                return `<span class="mover-chip ${s._dir}">${s.symbol} ${sign}${pct.toFixed(2)}%</span>`;



            }).join('');



        }



    }



}







function updateOpportunitiesGrid(opportunities, meta) {



    const grid = document.getElementById('opportunityGrid');



    if (!grid) return;







    if (!opportunities || opportunities.length === 0) {
        const _scanStatus = meta && meta.status;
        if (_scanStatus === 'disabled' || _scanStatus === 'empty' || _scanStatus === 'error') {
            const _scanReason = meta.reason ? _escHtml(String(meta.reason).replace(/_/g, ' ')) : 'no candidates';
            const _scanPrefix = _scanStatus === 'error' ? 'Opportunities unavailable' : (_scanStatus === 'disabled' ? 'Scan disabled' : 'No opportunities');
            const _scanLabel = _scanPrefix + ' — ' + _scanReason + '.';
            grid.innerHTML = '<div style="font-size:0.8rem;color:var(--text-muted);grid-column:1/-1;">' + _scanLabel + '</div>';
            return;
        }



        if (_isNseMarketOpen()) {



            grid.innerHTML = '<div style="font-size:0.8rem;color:var(--text-muted);grid-column:1/-1;">No deep opportunities right now. Market is in SKIP zone — refresh in a few minutes.</div>';



        } else {



            grid.innerHTML = '<div style="font-size:0.8rem;color:var(--text-muted);grid-column:1/-1;">Market closed. Next scan starts at 9:15 AM IST — showing new opportunities after open.</div>';



        }



        return;



    }







    grid.innerHTML = opportunities.map(opp => {
        if (!opp) return '';
        const rawSig = String(opp.signal || opp.direction || 'HOLD').toUpperCase();
        let sigColor = 'var(--cyan)';
        let sigText = rawSig;
        if (rawSig.includes('BUY') || rawSig.includes('LONG')) sigColor = 'var(--green)';
        else if (rawSig.includes('SELL') || rawSig.includes('SHORT')) sigColor = 'var(--red)';
        else if (rawSig.includes('BREAKOUT') || rawSig.includes('SPIKE')) sigColor = 'var(--yellow)';

        // Strip .NS for display
        const symbol = String(opp.symbol || 'UNKNOWN').replace('.NS', '');
        const priceVal = Number(opp.price ?? opp.entry ?? opp.close ?? 0);
        const rsiOppNum = opp.rsi != null && Number.isFinite(Number(opp.rsi)) ? Number(opp.rsi) : null;
        const leftMeta = rsiOppNum !== null ? `RSI: ${rsiOppNum.toFixed(1)}` : (opp.confidence != null ? `Conf: ${Math.round(Number(opp.confidence))}%` : 'RSI: -');
        const volVal = opp.vol != null ? `${(Number(opp.vol) / 1000).toFixed(0)}k` : '-';
        const volSpike = Boolean(opp.vol_spike);
        const rightMeta = opp.vol != null
            ? `Vol: ${volVal} <span style="font-size:0.6rem;color:${volSpike ? 'var(--green)' : 'inherit'}">${volSpike ? '▲' : ''}</span>`
            : (opp.strategy ? _escHtml(opp.strategy) : 'Vol: -');

        return `
            <div style="background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.06);padding:0.6rem;border-radius:6px;display:flex;flex-direction:column;gap:0.25rem;min-width:0;">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">
                    <span style="font-weight:bold;font-size:0.85rem">${_escHtml(symbol)}</span>
                    <span style="font-size: 0.70rem;color:${sigColor};border:1px solid ${sigColor};padding:1px 4px;border-radius:3px;white-space:nowrap;">${_escHtml(sigText)}</span>
                </div>
                <div style="font-size:0.8rem;">
                    <span style="color:var(--text-muted);">${_symCurr(opp.symbol)}${priceVal.toFixed(2)}</span>
                </div>
                <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;font-size:0.7rem;color:var(--text-muted);">
                    <span>${leftMeta}</span>
                    <span style="overflow-wrap:anywhere;">${rightMeta}</span>
                </div>
            </div>
        `;
    }).join('');



}











function updateMarketMood(mood) {



    const badge = document.getElementById('marketMoodBadge');



    const score = document.getElementById('marketMoodScore');



    const explain = document.getElementById('marketMoodExplain');



    const splitContainer = document.getElementById('marketMoodSplitContainer');



    if (!badge || !score || !mood) return;







    const moodLabel = String(mood.mood || 'NEUTRAL').toUpperCase();



    const scoreValue = Number(mood.score || 50);







    badge.textContent = moodLabel;



    badge.className = 'mood-badge mood-neutral';



    if (moodLabel === 'BULLISH') {



        badge.classList.add('mood-bullish');



    } else if (moodLabel === 'BEARISH') {



        badge.classList.add('mood-bearish');



    } else if (moodLabel === 'CAUTIOUS') {



        badge.classList.add('mood-cautious');



    } else {



        badge.classList.add('mood-neutral');



    }







    score.textContent = `${scoreValue.toFixed(1)} / 100`;







    const split = mood.breadth_signal_split || {};



    if (splitContainer) {



        splitContainer.innerHTML = renderMoodSplit(split);



    }







    if (explain) {



        const sigBias = Number((mood.signals && mood.signals.bias_pct) || 0);



        const breadth = Number((mood.breadth && mood.breadth.breadth_pct) || 0);



        const biasSign = sigBias >= 0 ? '+' : '';



        const breadthSign = breadth >= 0 ? '+' : '';



        explain.textContent = `Signal bias ${biasSign}${sigBias.toFixed(1)}%, breadth ${breadthSign}${breadth.toFixed(1)}%. Composite score weights breadth and signal bias separately.`;



    }



}







// Ensure banner stays accurate when users keep the tab open.



setInterval(updateMarketSessionBanner, 60000);











// ── Portfolio Tab ───────────────────────────────────────







async function loadPortfolio() {
    if (typeof window.PaperDesk === 'object' && typeof window.PaperDesk.refresh === 'function') {
        window.PaperDesk.setActive(true);
        return window.PaperDesk.refresh(false);
    }

    try {



        const [portRes, tradesRes] = await Promise.all([



            fetchWithTimeout(`${API}/api/portfolio`, {}, 25000),



            fetchWithTimeout(`${API}/api/trades?limit=50`, {}, 25000),



        ]);



        const portfolio = await parseJsonResponse(portRes);



        const trades = await parseJsonResponse(tradesRes);







        // Summary



        const openCountEl = document.getElementById('portOpenCount');



        if (openCountEl) {
            const missingQ = portfolio.missing_quotes_count || 0;
            if (missingQ > 0) {
                openCountEl.innerHTML = `${portfolio.total_open || 0} open <span style="color:#f59e0b;font-weight:700;">(⚠️ ${missingQ} Unquoted)</span>`;
            } else {
                openCountEl.textContent = `${portfolio.total_open || 0} open`;
            }
        }



        const ur = portfolio.total_unrealized_pnl || 0;



        const urEl = document.getElementById('portUnrealized');



        if (urEl) {



            urEl.textContent = `₹${ur.toFixed(2)} unrealized`;



            urEl.style.color = ur >= 0 ? 'var(--green)' : 'var(--red)';



        }







        // Risk KPIs



        const rm = portfolio.risk_metrics || {};



        const dd = portfolio.drawdown || {};



        const sharpeEl = document.getElementById('portSharpeVal');



        if (sharpeEl) sharpeEl.textContent = Number(rm.sharpe_ratio || 0).toFixed(2);



        const sortinoEl = document.getElementById('portSortinoVal');



        if (sortinoEl) sortinoEl.textContent = rm.sortino_ratio != null ? Number(rm.sortino_ratio).toFixed(2) : '—';



        const pfEl = document.getElementById('portProfitFactorVal');



        if (pfEl) pfEl.textContent = rm.profit_factor != null ? Number(rm.profit_factor).toFixed(2) : '—';







        // Drawdown



        const curDd = Number(dd.current_drawdown_pct || 0);



        const maxDd = Number(dd.max_drawdown_pct || 0);



        const curDdEl = document.getElementById('portCurrentDrawdownVal');



        if (curDdEl) curDdEl.textContent = `${curDd.toFixed(1)}%`;



        const maxDdEl = document.getElementById('portMaxDrawdownVal');



        if (maxDdEl) maxDdEl.textContent = `${maxDd.toFixed(1)}%`;



        const ddDurEl = document.getElementById('portDrawdownDurationVal');



        if (ddDurEl) ddDurEl.textContent = dd.duration_label || '0d';



        const ddBar = document.getElementById('portDrawdownBar');



        if (ddBar) {



            ddBar.style.width = `${Math.min(100, curDd)}%`;



            ddBar.style.background = curDd > 10 ? 'var(--red)' : curDd > 5 ? '#f59e0b' : 'var(--green)';



        }







        // Concentration warning



        const warnEl = document.getElementById('portConcentrationWarn');



        if (warnEl) {



            const warns = portfolio.concentration_warnings || [];



            if (warns.length > 0) {



                warnEl.style.display = 'block';



                warnEl.innerHTML = `⚠️ <b>Sector Concentration:</b> ${warns.join(' | ')}`;



            } else {



                warnEl.style.display = 'none';



            }



        }







        // Open positions table (All 10 columns accurately aligned)



        const tbody = document.getElementById('positionsBody');



        const openPos = portfolio.open_positions || [];
        window._cachedOpenPositions = openPos;



        if (tbody) {



            if (openPos.length === 0) {



                tbody.innerHTML = '<tr><td colspan="10" class="empty-row">No open positions</td></tr>';



            } else {



                tbody.innerHTML = openPos.map(p => {



                    const unpriced = p.pnl_status === 'UNPRICED' || p.priced === false;
                    const pnl = Number(p.unrealized_pnl || 0);



                    const pnlClass = unpriced ? '' : (pnl >= 0 ? 'pnl-positive' : 'pnl-negative');



                    const isLong = p.direction === 'BUY' || p.direction === 'LONG';



                    const sideClass = isLong ? 'badge-buy' : 'badge-sell';



                    const sideText = isLong ? 'LONG' : 'SHORT';



                    const currentPx = Number(p.current_price || p.entry_price || 0);



                    const rMult = Number(p.r_multiple || 0);



                    const rClass = rMult >= 0 ? 'pnl-positive' : 'pnl-negative';



                    const heat = Number(p.heat_contribution_pct || 0);



                    const timeInTrade = p.time_in_trade_human || '—';



                    const slDist = Number(p.sl_distance_pct || 0);







                    const currSym = _symCurr(p.symbol);
                    const pnlSign = pnl > 0 ? '+' : (pnl < 0 ? '-' : '');
                    return `
                        <tr onclick="openPositionDetail(${p.id})" style="cursor:pointer;" title="Click to view detailed position analytics">
                            <td>
                                <b>${p.symbol}</b>
                                ${p.is_entry_fallback ? `<span style="font-size: 0.72rem;color:#f59e0b;background:rgba(245,158,11,0.15);padding:1px 4px;border-radius:3px;margin-left:4px;" title="Unquoted entry reference price">⚠️ Ref</span>` : ''}
                            </td>
                            <td><span class="${sideClass}">${sideText}</span></td>
                            <td>${currSym}${Number(p.entry_price || 0).toFixed(2)}</td>
                            <td>${currSym}${currentPx.toFixed(2)}${p.is_entry_fallback ? ' <small style="color:#f59e0b;">(Ref)</small>' : ''}</td>
                            <td class="${pnlClass}">${unpriced
                                ? '<span style="color:var(--text-muted);" title="Entry-price reference — live quote unavailable">—</span>'
                                : `<b>${pnlSign}${currSym}${Math.abs(pnl).toFixed(2)}</b>`}</td>
                            <td class="${rClass}">${unpriced ? '—' : `${rMult.toFixed(2)}R`}</td>
                            <td>${heat.toFixed(1)}%</td>
                            <td>${timeInTrade}</td>
                            <td>${slDist.toFixed(1)}%</td>
                            <td>
                                <button class="btn-exit-trade" onclick="event.stopPropagation(); closePaperTrade(${p.id}, ${currentPx})" style="padding:2px 8px;font-size:0.7rem;background:rgba(239,68,68,0.15);border:1px solid var(--red);color:var(--red);border-radius:4px;cursor:pointer;">Exit</button>
                            </td>
                        </tr>
                    `;



                }).join('');



            }



        }







        // Trade history table (Newest First, Asset-Aware Currency, Complete 11 Columns)
        const hBody = document.getElementById('historyBody');
        const hCount = document.getElementById('historyTradeCount');
        const rawTrades = trades.trades || [];
        window._cachedTradeHistory = rawTrades;
        const closedTrades = rawTrades.filter(t => t.status !== 'OPEN');

        if (hCount) {
            hCount.textContent = `${closedTrades.length} trades`;
        }

        if (hBody) {
            if (closedTrades.length === 0) {
                hBody.innerHTML = '<tr><td colspan="11" class="empty-row">No trade history</td></tr>';
            } else {
                // Ensure newest trades come first (by exit_time / timestamp DESC, then ID DESC)
                const sortedTrades = [...closedTrades].sort((a, b) => {
                    const timeA = new Date(a.exit_time || a.timestamp || 0).getTime();
                    const timeB = new Date(b.exit_time || b.timestamp || 0).getTime();
                    if (timeA !== timeB) return timeB - timeA;
                    return (Number(b.id) || 0) - (Number(a.id) || 0);
                });

                hBody.innerHTML = sortedTrades.slice(0, 50).map(t => {
                    const qty = Number(t.initial_quantity || t.quantity || 1);
                    const pnlVal = Number(t.cost_profile && t.net_pnl != null ? t.net_pnl : (t.total_pnl != null ? t.total_pnl : ((t.pnl || 0) * qty)));
                    const pnlClass = pnlVal >= 0 ? 'pnl-positive' : 'pnl-negative';
                    const isLong = t.direction === 'BUY' || t.direction === 'LONG';
                    const sideClass = isLong ? 'badge-buy' : 'badge-sell';
                    const sideText = isLong ? 'LONG' : 'SHORT';
                    const currSym = _symCurr(t.symbol);
                    const qtyFormatted = Number.isInteger(qty) ? qty.toString() : qty.toFixed(qty < 1 ? 4 : 2);

                    const timeRaw = t.exit_time || t.timestamp;
                    const time = timeRaw ? new Date(timeRaw).toLocaleString('en-IN', {
                        day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit'
                    }) : '—';

                    const duration = t.duration_human || _fmtDuration(t.entry_time, t.exit_time);

                    const rawReason = t.exit_reason || t.status || '';
                    const reason = {
                        'CLOSED_TP': 'Target Hit',
                        'TARGET': 'Target Hit',
                        'CLOSED_SL': 'Stop Loss',
                        'STOP_LOSS': 'Stop Loss',
                        'CLOSED_TRAIL': 'Trailing SL',
                        'TRAILING_STOP': 'Trailing SL',
                        'CLOSED_MANUAL': 'Manual Exit',
                    }[rawReason] || rawReason || '—';

                    const pnlPct = Number(t.pnl_pct || 0);
                    const sign = pnlVal > 0 ? '+' : (pnlVal < 0 ? '-' : '');
                    const pctSign = pnlPct >= 0 ? '+' : '';
                    const signalBadge = t.signal_type ? `<div style="font-size: 0.72rem;color:var(--text-muted);letter-spacing:0.04em;">${t.signal_type}</div>` : '';

                    return `
                        <tr onclick="openPositionDetail(${t.id})" style="cursor:pointer;" title="Click to view complete trade analytics and execution details">
                            <td class="perf-td-id" style="font-family: var(--font-mono); color: var(--text-muted);">#${t.id || '—'}</td>
                            <td style="font-family: var(--font-body); white-space: nowrap;">${time}</td>
                            <td>
                                <b>${t.symbol}</b>
                                ${signalBadge}
                            </td>
                            <td><span class="${sideClass}">${sideText}</span></td>
                            <td style="font-family: var(--font-mono);">${qtyFormatted}</td>
                            <td style="font-family: var(--font-mono);">${currSym}${Number(t.entry_price || 0).toFixed(2)}</td>
                            <td style="font-family: var(--font-mono);">${currSym}${Number(t.exit_price || 0).toFixed(2)}</td>
                            <td class="${pnlClass}" style="font-family: var(--font-mono); font-weight: 600;">${sign}${currSym}${Math.abs(pnlVal).toFixed(2)}</td>
                            <td class="${pnlClass}" style="font-family: var(--font-mono);">${pctSign}${pnlPct.toFixed(2)}%</td>
                            <td style="font-family: var(--font-mono); color: var(--text-muted); font-size: 0.8rem;">${duration}</td>
                            <td style="font-family: var(--font-body);">${reason}</td>
                        </tr>
                    `;
                }).join('');
            }
        }
        } catch (err) {



        console.error('Portfolio load error:', err);



    }



}







// ── Manual Paper Trade Exit ───────────────────────────────



async function bulkClosePaperTrades(mode) {
    const labels = {
        intraday: 'all intraday equity positions',
        zombie: 'stale / zombie positions',
        all: 'ALL open positions',
    };
    const label = labels[mode] || mode;
    if (!confirm(`Close ${label} at the last known price? This cannot be undone.`)) return;

    try {
        const res = await fetchWithTimeout(`${API}/api/paper/close-bulk`, {
            method: 'POST',
            headers: _getAuthHeaders(),
            body: JSON.stringify({ mode, confirm: true }),
        }, 15000);

        if (res.status === 401 || res.status === 403) {
            _handleAuthChallenge(res.status);
            return;
        }

        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Bulk close failed');

        alert(`Closed ${data.closed} of ${data.matched} position(s).\nP&L: ₹${Number(data.total_pnl || 0).toFixed(2)}`);
        await loadAllData({ forceRefresh: true });
    } catch (err) {
        alert('Bulk close failed: ' + err.message);
    }
}
window.bulkClosePaperTrades = bulkClosePaperTrades;

async function closePaperTrade(tradeId, currentPrice) {



    if (!confirm(`Are you sure you want to close Trade #${tradeId}?`)) return;



    try {



        const res = await fetchWithTimeout(`${API}/api/paper/close/${tradeId}`, {



            method: 'POST',



            headers: _getAuthHeaders(),



            body: JSON.stringify({ exit_price: Number(currentPrice || 0) }),



        }, 10000);



        if (res.status === 401 || res.status === 403) {



            _handleAuthChallenge(res.status);



            return;



        }



        const data = await parseJsonResponse(res);



        if (data.status === 'closed') {



            const pnl = data.trade?.total_pnl ?? data.trade?.pnl ?? 0;



            showToast(`✅ Closed trade #${tradeId} @ ₹${Number(data.trade?.exit_price || currentPrice).toFixed(1)} (PnL: ₹${Number(pnl).toFixed(2)})`, 'success');



            if (typeof loadPortfolio === 'function') loadPortfolio();



            if (typeof loadPerformance === 'function') loadPerformance();



            if (data.stats && typeof updateStatsStrip === 'function') updateStatsStrip(data.stats);
            refreshPaperPositions();



        } else {



            showToast(`⚠️ Could not close trade: ${data.error || 'Unknown error'}`, 'warn');



        }



    } catch (err) {



        console.error('closePaperTrade error:', err);



        showToast(`❌ Failed to close trade: ${err.message}`, 'error');



    }



}



window.closePaperTrade = closePaperTrade;







// ── Learning Tab ────────────────────────────────────────







async function loadLearningStats() {



    try {



        const [statsRes, outcomesRes] = await Promise.all([



            fetchWithTimeout(`${API}/api/learning/stats`, {}, 20000),



            fetchWithTimeout(`${API}/api/learning/outcomes?limit=50`, {}, 20000),



        ]);



        const data = await parseJsonResponse(statsRes);
        const outcomesData = await parseJsonResponse(outcomesRes);
        if (!data || typeof data !== 'object') {
            throw new Error('Learning stats response unavailable');
        }

        // Populate KPIs
        const o = data.insights?.overall || {};
        document.getElementById('lsTotalTradesVal').textContent = o.total_trades || 0;
        document.getElementById('lsAccuracyVal').textContent = ((o.model_accuracy || 0).toFixed(1)) + '%';
        document.getElementById('lsBestSignalVal').textContent = data.insights?.best_signal_type || '—';
        document.getElementById('lsWorstSignalVal').textContent = data.insights?.worst_signal_type || '—';
        document.getElementById('lsBestRegimeVal').textContent = data.insights?.best_regime || '—';

        // Populate Mathematical Expectancy (EV) & Profit Factor
        const evEl = document.getElementById('lsExpectancyVal');
        if (evEl) {
            const evVal = o.expectancy != null ? o.expectancy : 0.0;
            evEl.textContent = (evVal >= 0 ? '+' : '') + Number(evVal).toFixed(2) + '%';
            evEl.style.color = evVal > 0 ? 'var(--green, #10b981)' : (evVal < 0 ? 'var(--red, #ef4444)' : 'var(--text-muted)');
        }

        const pfEl = document.getElementById('lsProfitFactorVal');
        if (pfEl) {
            const pfVal = o.profit_factor != null ? o.profit_factor : 1.0;
            pfEl.textContent = Number(pfVal).toFixed(2) + 'x';
            pfEl.style.color = pfVal >= 1.25 ? 'var(--green, #10b981)' : (pfVal < 1.0 ? 'var(--red, #ef4444)' : 'var(--text-primary)');
        }

        // Populate Learning Health & Thresholds
        const h = data.health || {};
        const reqTrades = h.canonical_sample_requirement || 30;
        const totalClosed = o.total_trades || 0;
        const learningState = h.state || data.weights?._learning_state || data._learning_state || 'COLD_START';
        const ingestHealth = data.learning_ingest_health || h.ingest_health || data.ingest_health || {};
        const lastIngestError = data.last_ingest_error
            || h.last_ingest_error
            || h.last_error
            || ingestHealth.last_error
            || ingestHealth.last_ingest_error
            || data.error
            || null;
        const missingTradesCount = Number(
            ingestHealth.missing_trades_count
            ?? h.missing_trades_count
            ?? data.missing_trades_count
            ?? 0
        );

        const badgeEl = document.getElementById('lsHealthStatusBadge');
        if (badgeEl) {
            const stateStr = String(learningState).replace(/_/g, ' ');
            badgeEl.textContent = `${stateStr} (${totalClosed}/${reqTrades} trades)`;
            badgeEl.style.color = totalClosed >= reqTrades ? 'var(--green)' : 'var(--yellow)';
            badgeEl.style.borderColor = totalClosed >= reqTrades ? 'var(--green)' : 'var(--border-color)';
        }
        const dataStatusEl = document.getElementById('lsHealthDataStatus');
        if (dataStatusEl) {
            dataStatusEl.textContent = totalClosed >= reqTrades ? 'Sample Ready (Adaptive Active)' : `Building sample (${totalClosed}/${reqTrades} trades)`;
        }
        const nextUpEl = document.getElementById('lsHealthNextUpdate');
        if (nextUpEl) {
            const rem = h.trades_until_recalibration != null ? h.trades_until_recalibration : Math.max(0, reqTrades - totalClosed);
            nextUpEl.textContent = `${rem} trades remaining`;
        }
        const learnUpEl = document.getElementById('learningUpdated');
        if (learnUpEl) {
            learnUpEl.textContent = `Updating every ${h.analyse_every_n_trades || reqTrades} trades`;
        }
        const lastInEl = document.getElementById('lsHealthLastInsight');
        if (lastInEl) {
            lastInEl.textContent = data.insights?.insights_at ? new Date(data.insights.insights_at).toLocaleTimeString() : 'Live';
        }
        const lastWtEl = document.getElementById('lsHealthLastWeightUpdate');
        if (lastWtEl) {
            lastWtEl.textContent = data.weights?._updated_at ? new Date(data.weights._updated_at).toLocaleTimeString() : 'Default Priors';
        }
        const hintEl = document.getElementById('lsHealthHint');
        if (hintEl) {
            hintEl.textContent = learningState === 'COLD_START'
                ? `Learning state: COLD_START — adaptive weights remain locked at 1.00x until ${reqTrades} genuine forward trades are ingested.`
                : `Learning state: ${learningState} — adaptive weights recalibrate every ${h.analyse_every_n_trades || reqTrades} forward trades.`;
        }
        const ingestBanner = document.getElementById('lsIngestAlertBanner');
        if (ingestBanner) {
            if (lastIngestError) {
                ingestBanner.style.display = 'block';
                ingestBanner.style.background = 'rgba(239, 68, 68, 0.08)';
                ingestBanner.style.border = '1px solid rgba(239, 68, 68, 0.35)';
                ingestBanner.style.color = '#fca5a5';
                const missingSuffix = missingTradesCount > 0
                    ? ` · ${missingTradesCount} closed trade(s) pending backfill`
                    : '';
                ingestBanner.innerHTML = `<strong style="color:#ef4444;">⚠️ Learning Outcome Ingest Error</strong> <span style="color:var(--text-muted);">[${_escHtml(learningState)}${missingSuffix}]</span><div style="margin-top:3px;color:var(--text-secondary,#cbd5e1);">${_escHtml(String(lastIngestError))}</div>`;
            } else if (missingTradesCount > 0) {
                ingestBanner.style.display = 'block';
                ingestBanner.style.background = 'rgba(245, 158, 11, 0.08)';
                ingestBanner.style.border = '1px solid rgba(245, 158, 11, 0.35)';
                ingestBanner.style.color = '#fcd34d';
                ingestBanner.innerHTML = `<strong style="color:#f59e0b;">⏳ Outcome Backfill Pending</strong> <span style="color:var(--text-muted);">[${_escHtml(learningState)}]</span> — ${missingTradesCount} closed paper trade(s) awaiting ingestion into TradeOutcome.`;
            } else {
                ingestBanner.style.display = 'none';
                ingestBanner.innerHTML = '';
            }
        }







        // Signal Win Rate Bars



        const sb = document.getElementById('lsSignalBars');



        const sstats = data.insights?.signal_type_stats || {};



        if (Object.keys(sstats).length === 0) {



            sb.innerHTML = '<div class="loading-state" style="padding:.5rem 0"><p style="font-size:.75rem">No learning data</p></div>';



        } else {



            sb.innerHTML = Object.entries(sstats).sort((a,b)=> b[1].win_rate - a[1].win_rate).map(([sym, st]) => {



                const w = st.win_rate;



                const c = w >= 50 ? 'var(--green)' : 'var(--red)';



                return `



                    <div class="perf-sym-bar-wrap">



                        <div class="perf-sym-label">



                            <span class="psym">${sym}</span>



                            <span class="pnl" style="color:${c}">${w.toFixed(1)}% WR</span>



                        </div>



                        <div class="perf-sym-track">



                            <div class="perf-sym-fill" style="width:${w}%;background:${c}"></div>



                        </div>



                        <div class="perf-sym-count" style="font-size:0.75rem; color:var(--text-muted); display:flex; justify-content:space-between">



                            <span>${st.trades} trades</span>



                            <span>Avg ${st.avg_pnl.toFixed(2)}%</span>



                        </div>



                    </div>



                `;



            }).join('');



        }







        // Auto-Adjusted Weights



        // Confidence Calibration (F10)
        const calibBadge = document.getElementById('lsCalibStatusBadge');
        const calibBandsEl = document.getElementById('lsConfidenceBands');
        const calibHint = document.getElementById('lsCalibHint');

        const calib = data.insights?.confidence_calibration || {};
        const bandStats = data.insights?.confidence_band_stats || {};

        if (calibBadge) {
            const status = calib.status || 'NO_DATA';
            calibBadge.textContent = status.replace(/_/g, ' ');
            if (status === 'CALIBRATED') {
                calibBadge.style.color = 'var(--green, #10b981)';
                calibBadge.style.borderColor = 'rgba(16,185,129,0.4)';
            } else if (status === 'MISALIGNED') {
                calibBadge.style.color = 'var(--red, #ef4444)';
                calibBadge.style.borderColor = 'rgba(239,68,68,0.4)';
            } else if (status === 'WEAK_CALIBRATION') {
                calibBadge.style.color = 'var(--yellow, #f59e0b)';
                calibBadge.style.borderColor = 'rgba(245,158,11,0.4)';
            } else {
                calibBadge.style.color = 'var(--text-muted)';
                calibBadge.style.borderColor = 'var(--border-color)';
            }
        }

        if (calibBandsEl) {
            const entries = Object.entries(bandStats);
            if (entries.length === 0) {
                calibBandsEl.innerHTML = '<div class="loading-state" style="padding:.5rem 0"><p style="font-size:.75rem">No calibration data</p></div>';
            } else {
                calibBandsEl.innerHTML = entries.map(([band, bst]) => {
                    const wr = Number(bst.win_rate || 0);
                    const trades = bst.trades || 0;
                    const c = wr >= 50 ? 'var(--green, #10b981)' : (trades === 0 ? 'var(--text-muted)' : 'var(--red, #ef4444)');
                    return `
                        <div class="perf-sym-bar-wrap" style="margin-bottom:0.6rem;">
                            <div class="perf-sym-label" style="display:flex;justify-content:space-between;font-size:0.75rem;">
                                <span class="psym" style="font-weight:600;">Conf ${band}%</span>
                                <span class="pnl" style="color:${c};font-weight:700;">${trades > 0 ? `${wr.toFixed(1)}% WR` : 'No Trades'}</span>
                            </div>
                            <div class="perf-sym-track" style="height:6px;background:rgba(255,255,255,0.06);border-radius:3px;overflow:hidden;margin:3px 0;">
                                <div class="perf-sym-fill" style="width:${trades > 0 ? wr : 0}%;background:${c};height:100%;border-radius:3px;"></div>
                            </div>
                            <div style="font-size: 0.72rem;color:var(--text-muted);display:flex;justify-content:space-between;">
                                <span>${trades} sample trade(s)</span>
                                <span>Avg ${Number(bst.avg_pnl || 0).toFixed(2)}%</span>
                            </div>
                        </div>
                    `;
                }).join('');
            }
        }

        if (calibHint) {
            const status = calib.status;
            const spread = calib.high_minus_low != null ? `${calib.high_minus_low > 0 ? '+' : ''}${calib.high_minus_low}%` : '';
            if (status === 'MISALIGNED') {
                calibHint.innerHTML = `<span style="color:#ef4444;font-weight:600;">⚠️ Misaligned Calibration (spread ${spread}):</span> Lower confidence trades currently outperform higher confidence bands. Sample size caveat applies (${totalClosed}/${reqTrades} trades); model weights adjust adaptively.`;
            } else if (status === 'CALIBRATED') {
                calibHint.innerHTML = `<span style="color:#10b981;font-weight:600;">✅ Well-Calibrated (spread ${spread}):</span> Higher confidence bands correspond to higher realized win rate.`;
            } else if (status === 'WEAK_CALIBRATION') {
                calibHint.innerHTML = `<span style="color:#f59e0b;font-weight:600;">⚠️ Weak Calibration (spread ${spread}):</span> Win rates are positive across bands but spread is under 5%. Continuing sample accumulation.`;
            } else {
                calibHint.textContent = 'Higher confidence bands should show higher realized win rate. Minimum sample required for statistical validation.';
            }
        }

        const wl = document.getElementById('lsWeightsList');



        const weights = data.weights || {};



        const strategyWeightEntries = Object.entries(weights)
            .filter(([k, v]) => !k.startsWith('_') && typeof v === 'number' && Number.isFinite(v))
            .sort((a, b) => b[1] - a[1]);

        if (strategyWeightEntries.length === 0) {
            wl.innerHTML = '<div class="loading-state" style="padding:.5rem 0"><p style="font-size:.75rem">No weight data</p></div>';
        } else {
            wl.innerHTML = strategyWeightEntries.map(([sw, w]) => {
                const wNum = Number(w);
                const diff = wNum - 1.0;
                const c = diff > 0 ? 'color:var(--green)' : (diff < 0 ? 'color:var(--red)' : 'color:var(--text-muted)');
                return `
                    <div class="perf-exit-item">
                        <span class="pe-reason" style="width: 130px">${_escHtml(sw)}</span>
                        <div class="pe-track"><div class="pe-fill" style="width:${Math.min(wNum * 40, 100)}%;"></div></div>
                        <span class="pe-count" style="${c}">${wNum.toFixed(2)}x</span>
                    </div>
                `;
            }).join('');
        }

        // ── 2D Regime × Strategy Weight Matrix ────────────────────────
        const matrixWrap = document.getElementById('lsRegimeMatrixWrap');
        if (matrixWrap) {
            const weights2d = data.weights_2d || data.weights?.regime_weights || data.weights?.weights_2d || {};
            const regStats = data.regime_matrix_stats || data.insights?.regime_matrix_stats || {};
            const signalKeys = ["BREAKOUT", "EMA_CROSS", "MACD_CROSS", "RSI_BOUNCE", "DIVERGENCE", "VOLUME_SPIKE", "COMBINED"];
            const regimeKeys = ["TRENDING", "RANGING", "HIGH_VOLATILITY", "CHOPPY"];

            const theadHtml = `
                <thead>
                    <tr>
                        <th style="text-align:left;min-width:130px;">Market Regime</th>
                        ${signalKeys.map(s => `<th style="text-align:center;font-size:0.75rem;">${s.replace('_', ' ')}</th>`).join('')}
                    </tr>
                </thead>
            `;

            const tbodyHtml = regimeKeys.map(rk => {
                const rowCells = signalKeys.map(sk => {
                    const w = Number((weights2d[rk] && weights2d[rk][sk]) || 1.0);
                    const cstat = (regStats[rk] && regStats[rk][sk]) || {};
                    const nt = cstat.trades || 0;
                    const wr = cstat.win_rate != null ? Number(cstat.win_rate) : 0;
                    const ev = cstat.expectancy != null ? Number(cstat.expectancy) : 0;

                    let bg = 'rgba(255,255,255,0.02)';
                    let fg = 'var(--text-muted)';
                    let border = '1px solid var(--border-color,#374151)';
                    if (w >= 1.06) {
                        bg = 'rgba(16,185,129,0.12)';
                        fg = 'var(--green,#10b981)';
                        border = '1px solid rgba(16,185,129,0.25)';
                    } else if (w <= 0.94) {
                        bg = 'rgba(239,68,68,0.12)';
                        fg = 'var(--red,#ef4444)';
                        border = '1px solid rgba(239,68,68,0.25)';
                    }

                    const tooltip = `${rk} × ${sk}: Weight ${w.toFixed(2)}x | ${nt} trades | ${wr.toFixed(1)}% WR | EV ${ev >= 0 ? '+' : ''}${ev.toFixed(2)}%`;

                    return `
                        <td style="text-align:center;padding:0.45rem 0.35rem;" title="${tooltip}">
                            <div style="background:${bg};border:${border};border-radius:6px;padding:4px 6px;">
                                <div style="font-weight:700;font-size:0.83rem;color:${fg};">${w.toFixed(2)}x</div>
                                <div style="font-size:0.68rem;color:var(--text-muted);margin-top:2px;">
                                    ${nt > 0 ? `${nt}t · ${wr.toFixed(0)}%` : 'prior'}
                                </div>
                            </div>
                        </td>
                    `;
                }).join('');

                return `
                    <tr>
                        <td style="font-weight:700;font-size:0.8rem;color:var(--text-primary);">${rk}</td>
                        ${rowCells}
                    </tr>
                `;
            }).join('');

            matrixWrap.innerHTML = `
                <table class="perf-table" style="width:100%;border-collapse:collapse;">
                    ${theadHtml}
                    <tbody>${tbodyHtml}</tbody>
                </table>
            `;
        }

        // ── Market Session Phase Performance Breakdown ─────────────────
        const sessionWrap = document.getElementById('lsSessionPhaseWrap');
        if (sessionWrap) {
            const phaseStats = data.session_phase_stats || data.insights?.session_phase_stats || {};
            const phases = [
                { id: "OPENING_MOMENTUM", label: "Opening Momentum", hours: "09:15 – 10:15 IST", desc: "Institutional volatility & expansion" },
                { id: "MORNING_EXPANSION", label: "Morning Expansion", hours: "10:15 – 11:30 IST", desc: "Trend continuation & follow-through" },
                { id: "MIDDAY_CHOP", label: "Midday Chop", hours: "11:30 – 13:30 IST", desc: "Low-volume consolidation & fakeouts", warning: "Head-Fake Protection Active (+5 Hurdle)" },
                { id: "AFTERNOON_SETUP", label: "Afternoon Setup", hours: "13:30 – 14:15 IST", desc: "European open alignment & positioning" },
                { id: "CLOSING_TREND", label: "Closing Trend", hours: "14:15 – 15:30 IST", desc: "Intraday square-off & closing momentum" }
            ];

            sessionWrap.innerHTML = phases.map(p => {
                const st = phaseStats[p.id] || {};
                const nt = st.trades || 0;
                const wr = st.win_rate != null ? Number(st.win_rate) : 0;
                const avgPnl = st.avg_pnl != null ? Number(st.avg_pnl) : 0;
                const ev = st.expectancy != null ? Number(st.expectancy) : 0;
                const c = wr >= 50 ? 'var(--green,#10b981)' : (nt === 0 ? 'var(--text-muted)' : 'var(--red,#ef4444)');

                return `
                    <div style="border:1px solid var(--border-color,#374151);border-radius:8px;background:rgba(255,255,255,0.02);padding:0.75rem;">
                        <div style="display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:0.35rem;">
                            <div>
                                <div style="font-size:0.83rem;font-weight:700;color:var(--text-primary);">${p.label}</div>
                                <div style="font-size:0.70rem;color:var(--text-muted);">${p.hours}</div>
                            </div>
                            <span style="font-size:0.85rem;font-weight:700;color:${c};">${nt > 0 ? `${wr.toFixed(1)}%` : 'No Trades'}</span>
                        </div>
                        <div class="perf-sym-track" style="height:5px;background:rgba(255,255,255,0.06);border-radius:3px;overflow:hidden;margin:6px 0;">
                            <div class="perf-sym-fill" style="width:${nt > 0 ? wr : 0}%;background:${c};height:100%;border-radius:3px;"></div>
                        </div>
                        <div style="display:flex;justify-content:space-between;font-size:0.72rem;color:var(--text-muted);margin-top:0.35rem;">
                            <span>${nt} trade(s)</span>
                            <span>EV: <strong style="color:${ev >= 0 ? 'var(--green,#10b981)' : 'var(--red,#ef4444)'}">${ev >= 0 ? '+' : ''}${ev.toFixed(2)}%</strong></span>
                        </div>
                        ${p.warning ? `<div style="margin-top:0.45rem;font-size:0.68rem;padding:2px 6px;border-radius:4px;background:rgba(245,158,11,0.1);color:var(--yellow,#f59e0b);border:1px solid rgba(245,158,11,0.25);">${p.warning}</div>` : ''}
                    </div>
                `;
            }).join('');
        }

        // Outcomes Table



        const tb = document.getElementById('learningOutcomesBody');
        const outcomes = (outcomesData && Array.isArray(outcomesData.outcomes)) ? outcomesData.outcomes : [];



        if (!outcomes.length) {



            tb.innerHTML = '<tr><td colspan="10" style="text-align:center;padding:1.5rem;color:var(--text-muted)">No learning trades yet</td></tr>';



        } else {



            tb.innerHTML = outcomes.map(t => {



                const pnlClass = t.pnl_pct >= 0 ? 'positive' : 'negative';



                return `



                    <tr>



                        <td style="font-family: var(--font-body)">#${t.id}</td>



                        <td style="font-weight:600">${t.symbol}</td>



                        <td>${t.signal_type}</td>



                        <td>${t.regime}</td>



                        <td>${t.rsi_at_entry ? t.rsi_at_entry.toFixed(1) : '—'}</td>



                        <td>${t.volume_above_avg ? 'YES' : 'NO'}</td>



                        <td>${(t.confidence || 0).toFixed(0)}%</td>



                        <td class="${pnlClass}">${(t.pnl_pct || 0).toFixed(2)}%</td>



                        <td class="${pnlClass}">${t.result}</td>



                    </tr>



                `;



            }).join('');



        }



    } catch (err) {
        console.error('Learning stats load error:', err);
        const ingestBanner = document.getElementById('lsIngestAlertBanner');
        if (ingestBanner) {
            ingestBanner.style.display = 'block';
            ingestBanner.style.background = 'rgba(239, 68, 68, 0.08)';
            ingestBanner.style.border = '1px solid rgba(239, 68, 68, 0.35)';
            ingestBanner.style.color = '#fca5a5';
            ingestBanner.innerHTML = `<strong style="color:#ef4444;">⚠️ Learning Telemetry Unavailable</strong> — ${_escHtml(err?.message || 'Failed to load learning stats')}`;
        }
    }



}











// ── Performance Tab ─────────────────────────────────────








function renderDegradedBanner(panelName) {
    const bannerHtml = `
        <div class="degraded-banner" style="grid-column:1/-1;margin-bottom:14px;padding:10px 14px;background:rgba(239,68,68,0.12);border:1px solid rgba(239,68,68,0.3);border-radius:8px;display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:0.8rem;color:#ef4444;">
            <div style="display:flex;align-items:center;gap:8px;">
                <span style="font-size:1.1rem;">⚠️</span>
                <span><strong>Live data unavailable</strong> — edge fallback active, financial figures withheld to preserve capital rules.</span>
            </div>
            <span class="tf-source-badge fake" style="white-space:nowrap;padding:2px 8px;border-radius:4px;background:rgba(239,68,68,0.2);color:#ef4444;font-size:0.75rem;font-weight:600;">EDGE DEGRADED</span>
        </div>
    `;
    if (panelName === 'performance') {
        const kpiRow = document.getElementById('perfKpiRow') || document.getElementById('performanceTab');
        if (kpiRow) {
            let existing = document.getElementById('perfDegradedBanner');
            if (!existing) {
                existing = document.createElement('div');
                existing.id = 'perfDegradedBanner';
                kpiRow.parentNode.insertBefore(existing, kpiRow);
            }
            existing.innerHTML = bannerHtml;
        }
    } else if (panelName === 'tradeflow') {
        const grid = document.getElementById('tradeflowGrid');
        if (grid) {
            grid.innerHTML = bannerHtml + '<div class="loading-state"><p style="color:var(--text-muted)">Live data unavailable — edge fallback, not real figures.</p></div>';
        }
    }
}

async function loadPerformance() {



    try {



        const res = await fetchWithTimeout(`${API}/api/performance`, {}, 25000);



        const data = await parseJsonResponse(res);

        if (data && (data.status === 'degraded' || data.degraded)) {
            renderDegradedBanner('performance');
            _setKpi('pkCapitalVal', '—');
            _setKpi('pkPnlVal', '—', 'neutral');
            _setKpi('pkReturnVal', '—', 'neutral');
            _setKpi('pkWinRateVal', '—', 'neutral');
            _setKpi('pkTradesVal', '—');
            _setKpi('pkSharpeVal', '—', 'neutral');
            _setKpi('pkDrawdownVal', '—', 'neutral');
            _setKpi('pkPFVal', '—', 'neutral');
            _setKpi('pkBestVal', '—', 'neutral');
            _setKpi('pkWorstVal', '—', 'neutral');
            drawEquityCurve([], null);
            _updateWinRateCiBadge(null, 0, null);
            return;
        } else {
            const existing = document.getElementById('perfDegradedBanner');
            if (existing) existing.innerHTML = '';
        }



        const m = data.metrics || {};







        // ── KPI cards ──────────────────────────────────



        const totalPnl = m.total_pnl || 0;



        const ret = m.total_return_pct || 0;



        const sharpe = m.sharpe_ratio || 0;



        const dd = m.max_drawdown_pct || 0;



        const pf = m.profit_factor || 0;







        const hasTrades = Number(m.total_trades || 0) > 0;
        const isInsufficientSample = (m.sample_status === 'INSUFFICIENT_SAMPLE') || (Number(m.total_trades || 0) < 30);



        const cap = m.capital != null ? m.capital : m.initial_capital;



        _setKpi('pkCapitalVal', cap != null ? `₹${Math.round(cap).toLocaleString('en-IN')}` : '—');



        _setKpi('pkPnlVal',     hasTrades ? `${totalPnl < 0 ? '-' : (totalPnl > 0 ? '+' : '')}₹${Math.abs(Math.round(totalPnl)).toLocaleString('en-IN')}` : '—', hasTrades ? (totalPnl >= 0 ? 'positive' : 'negative') : 'neutral');



        _setKpi('pkReturnVal',  hasTrades ? `${ret >= 0 ? '+' : ''}${ret.toFixed(2)}%` : '—', hasTrades ? (ret >= 0 ? 'positive' : 'negative') : 'neutral');



        _setKpi('pkWinRateVal', (hasTrades && m.win_rate != null) ? `${Number(m.win_rate).toFixed(1)}%` : '—', hasTrades ? ((m.win_rate||0) >= 50 ? 'positive' : 'negative') : 'neutral');



        _setKpi('pkTradesVal',  String(m.total_trades || 0));



        _setKpi('pkSharpeVal',  (hasTrades && !isInsufficientSample && m.sharpe_ratio != null) ? sharpe.toFixed(2) : '—', (hasTrades && !isInsufficientSample) ? (sharpe >= 1 ? 'positive' : sharpe >= 0 ? 'neutral' : 'negative') : 'neutral');



        _setKpi('pkDrawdownVal',hasTrades ? `${dd.toFixed(2)}%` : '—', hasTrades ? (dd > 20 ? 'negative' : dd > 10 ? 'neutral' : 'positive') : 'neutral');



        _setKpi('pkPFVal',      (hasTrades && !isInsufficientSample && m.profit_factor != null) ? pf.toFixed(2) : '—', (hasTrades && !isInsufficientSample) ? (pf >= 1.5 ? 'positive' : pf >= 1 ? 'neutral' : 'negative') : 'neutral');

        if (window.PerformanceIntel && typeof window.PerformanceIntel.refreshAll === 'function') {
            window.PerformanceIntel.refreshAll(data);
        }



        _setKpi('pkBestVal',    (hasTrades && m.best_trade != null) ? `+₹${Number(m.best_trade).toFixed(0)}` : '—', 'positive');



        _setKpi('pkWorstVal',   (hasTrades && m.worst_trade != null) ? `${Number(m.worst_trade) < 0 ? '-' : ''}₹${Math.abs(Number(m.worst_trade)).toFixed(0)}` : '—', 'negative');







        // ── Return pill ────────────────────────────────



        const pill = document.getElementById('perfReturnPill');



        if (pill) {



            pill.textContent = `${ret >= 0 ? '+' : ''}${ret.toFixed(2)}% Total Return`;



            pill.className = 'perf-return-pill ' + (ret >= 0 ? 'positive' : 'negative');



        }







        // ── Equity curve ───────────────────────────────



        drawEquityCurve(data.equity_curve || [], {
            costSummary: data.cost_summary || null,
            drawdown: data.drawdown || null,
            sampleQuality: data.sample_quality || null,
        });







        // ── Win/Loss bar ───────────────────────────────



        const dist = data.trade_distribution || {};
        const wins = dist.wins || 0;
        const losses = dist.losses || 0;
        const breakevens = dist.breakevens || 0;
        const total = wins + losses + breakevens || 1;
        const wPct = (wins / total * 100).toFixed(1);
        const lPct = (losses / total * 100).toFixed(1);
        const bePct = (breakevens / total * 100).toFixed(1);

        document.getElementById('winBar').style.width   = `${wPct}%`;
        const beBarEl = document.getElementById('beBar');
        if (beBarEl) beBarEl.style.width = `${bePct}%`;
        document.getElementById('lossBar').style.width  = `${lPct}%`;

        document.getElementById('winLabel').textContent  = `${wins} wins`;
        const beLabelEl = document.getElementById('beLabel');
        if (beLabelEl) beLabelEl.textContent = `${breakevens} BE`;
        document.getElementById('lossLabel').textContent = `${losses} losses`;

        const wpEl = document.getElementById('perfWinPct');
        if (wpEl) wpEl.textContent = `${wPct}%`;
        _updateWinRateCiBadge(data.sample_quality || null, Number(m.total_trades || 0), m.sample_status || null);



        document.getElementById('metAvgWin').textContent  = `₹${(m.avg_win  || 0).toFixed(0)}`;



        document.getElementById('metAvgLoss').textContent = `${Number(m.avg_loss || 0) < 0 ? '-' : ''}₹${Math.abs(Number(m.avg_loss || 0)).toFixed(0)}`;







        // ── Exit reasons ───────────────────────────────



        _renderExitReasons(data.exit_reasons || []);







        // ── Monthly P&L ────────────────────────────────



        _renderMonthlyPnl(data.monthly_pnl || []);







        // ── Symbol breakdown ───────────────────────────



        _renderSymbolBreakdown(data.symbol_breakdown || []);







        // ── Trade history ──────────────────────────────



        _renderTradeHistory(data.recent_trades || []);







    } catch (err) {



        console.error('Performance load error:', err);



    }



}







function _setKpi(id, text, cls) {



    const el = document.getElementById(id);



    if (!el) return;



    el.textContent = text;



    el.className = 'pkv' + (cls ? ' ' + cls : '');



}







function _renderExitReasons(reasons) {



    const el = document.getElementById('perfExitList');



    if (!el) return;



    if (!reasons.length) { el.innerHTML = '<p style="font-size:.75rem;color:var(--text-muted)">No exits yet</p>'; return; }







    const total = reasons.reduce((s, r) => s + r.count, 0) || 1;



    const iconMap = { CLOSED_TP: 'TP', CLOSED_SL: 'SL', CLOSED_TRAIL: 'Trail', CLOSED_MANUAL: 'Manual', UNKNOWN: 'Other' };



    const labelMap = { CLOSED_TP: 'Take Profit', CLOSED_SL: 'Stop Loss', CLOSED_TRAIL: 'Trailing SL', CLOSED_MANUAL: 'Manual', UNKNOWN: 'Other' };







    el.innerHTML = reasons.map(r => {



        const pct = (r.count / total * 100).toFixed(0);



        const cls = r.reason === 'CLOSED_TP' ? 'positive' : r.reason === 'CLOSED_SL' ? 'negative' : 'neutral';



        return `<div class="perf-exit-row">



            <span class="perf-exit-icon">${iconMap[r.reason] || '❓'}</span>



            <span class="perf-exit-label">${labelMap[r.reason] || r.reason}</span>



            <div class="perf-exit-bar-wrap"><div class="perf-exit-bar ${cls}" style="width:${pct}%"></div></div>



            <span class="perf-exit-count">${r.count}</span>



        </div>`;



    }).join('');



}







function _renderMonthlyPnl(months) {



    const el = document.getElementById('perfMonthlyGrid');



    if (!el) return;



    if (!months.length) { el.innerHTML = '<p style="font-size:.75rem;color:var(--text-muted)">No monthly data yet</p>'; return; }







    const maxAbs = Math.max(...months.map(m => Math.abs(m.pnl)), 1);



    const mNames = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];







    el.innerHTML = months.map(m => {



        const [yr, mo] = m.month.split('-');



        const label = `${mNames[parseInt(mo, 10) - 1]} '${yr.slice(2)}`;



        const intPct = Math.round(Math.abs(m.pnl) / maxAbs * 100);



        const cls = m.pnl >= 0 ? 'positive' : 'negative';



        const sign = m.pnl > 0 ? '+' : (m.pnl < 0 ? '-' : '');



        return `<div class="perf-month-cell ${cls}" title="${label}: ${sign}₹${Math.abs(m.pnl).toLocaleString('en-IN')}" style="--intensity:${intPct}%">



            <span class="month-label">${label}</span>



            <span class="month-pnl">${sign}₹${Math.abs(m.pnl) >= 1000 ? (Math.abs(m.pnl)/1000).toFixed(1)+'K' : Math.abs(m.pnl).toFixed(0)}</span>



        </div>`;



    }).join('');



}







function _renderSymbolBreakdown(symbols) {



    const el = document.getElementById('perfSymbolBars');



    if (!el) return;



    if (!symbols.length) { el.innerHTML = '<p style="font-size:.75rem;color:var(--text-muted)">No symbol data yet</p>'; return; }







    const maxAbs = Math.max(...symbols.map(s => Math.abs(s.pnl)), 1);







    el.innerHTML = symbols.map(s => {



        const pct = Math.round(Math.abs(s.pnl) / maxAbs * 100);



        const cls = s.pnl >= 0 ? 'positive' : 'negative';



        const sign = s.pnl > 0 ? '+' : (s.pnl < 0 ? '-' : '');



        return `<div class="perf-sym-row">



            <span class="perf-sym-name">${s.symbol}</span>



            <div class="perf-sym-bar-wrap"><div class="perf-sym-bar ${cls}" style="width:${pct}%"></div></div>



            <span class="perf-sym-pnl ${cls}">${sign}₹${Math.abs(s.pnl).toFixed(0)}</span>



            <span class="perf-sym-trades">${s.trades}T</span>



        </div>`;



    }).join('');



}







function _renderTradeHistory(trades) {



    const tbody = document.getElementById('perfTradesBody');



    const countEl = document.getElementById('perfTradeCount');



    if (!tbody) return;







    if (countEl) countEl.textContent = `${trades.length} trades`;







    if (!trades.length) {



        tbody.innerHTML = '<tr><td colspan="10" style="text-align:center;padding:1.5rem;color:var(--text-muted)">No closed trades yet</td></tr>';



        return;



    }







    const exitIcon = { CLOSED_TP: 'TP', CLOSED_SL: 'SL', CLOSED_TRAIL: 'Trail', CLOSED_MANUAL: 'Manual' };



    const exitLabel = { CLOSED_TP: 'TP', CLOSED_SL: 'SL', CLOSED_TRAIL: 'Trail', CLOSED_MANUAL: 'Manual' };







    tbody.innerHTML = trades.map(t => {
        const qty = Number(t.initial_quantity || t.quantity || 1);
        const pnl = Number(t.total_pnl != null ? t.total_pnl : ((t.pnl || 0) * qty));
        const pnlCls = pnl >= 0 ? 'positive' : 'negative';
        const isLong = t.direction === 'BUY' || t.direction === 'LONG';
        const dirCls = isLong ? 'buy' : 'sell';
        const currSym = _symCurr(t.symbol);
        const dt = t.exit_time ? new Date(t.exit_time).toLocaleString('en-IN', {
            day:'2-digit', month:'short', hour:'2-digit', minute:'2-digit'
        }) : '—';
        const duration = t.duration_human || _fmtDuration(t.entry_time, t.exit_time);
        const durHtml = duration && duration !== '—' ? `<br><small style="color:var(--text-muted);font-size: 0.72rem;">⏱ ${duration}</small>` : '';
        const sign = pnl > 0 ? '+' : (pnl < 0 ? '-' : '');
        const pnlPct = Number(t.pnl_pct || 0);
        const pctSign = pnlPct > 0 ? '+' : '';
        const qtyDisplay = Number.isInteger(qty) ? qty.toString() : qty.toFixed(qty < 1 ? 4 : 2);

        return `<tr onclick="openPositionDetail(${t.id})" style="cursor:pointer;" title="Click to view complete trade analytics and execution details">
            <td class="perf-td-id">#${t.id || '—'}</td>
            <td class="perf-td-sym"><b>${t.symbol}</b></td>
            <td><span class="perf-dir-badge ${dirCls}">${t.direction}</span></td>
            <td class="mono">${currSym}${(t.entry_price || 0).toFixed(2)}</td>
            <td class="mono">${currSym}${(t.exit_price  || 0).toFixed(2)}</td>
            <td class="mono">${qtyDisplay}</td>
            <td class="mono ${pnlCls}">${sign}${currSym}${Math.abs(pnl).toFixed(2)}</td>
            <td class="mono ${pnlCls}">${pctSign}${pnlPct.toFixed(2)}%</td>
            <td><span class="perf-exit-badge">${exitIcon[t.status] || ''} ${exitLabel[t.status] || t.status || '—'}</span></td>
            <td class="perf-td-time">${dt}${durHtml}</td>
        </tr>`;
    }).join('');



}











// ── Equity Curve & Underwater Drawdown Chart (Canvas) ─────────────────────────

const _eqState = {
    points: [],
    series: [],
    meta: null,
    summary: null,
    hoverIdx: -1,
    showGross: true,
    showDd: true,
    layout: null,
    roBound: false,
    themeBound: false,
    eventsBound: false,
    rafId: 0,
    lastWidth: 0,
};

function _eqEsc(v) {
    return String(v == null ? '' : v)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function _eqReadVar(name, fallback) {
    try {
        const val = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
        return val || fallback;
    } catch (_) {
        return fallback;
    }
}

function _eqRgba(color, alpha) {
    const c = String(color || '').trim();
    const hex = c.match(/^#([0-9a-f]{3}|[0-9a-f]{6})$/i);
    if (hex) {
        let h = hex[1];
        if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
        const r = parseInt(h.slice(0, 2), 16);
        const g = parseInt(h.slice(2, 4), 16);
        const b = parseInt(h.slice(4, 6), 16);
        return `rgba(${r},${g},${b},${alpha})`;
    }
    const rgb = c.match(/^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)/i);
    if (rgb) return `rgba(${rgb[1]},${rgb[2]},${rgb[3]},${alpha})`;
    return c || `rgba(148,163,184,${alpha})`;
}

function _eqTokens() {
    return {
        bull: _eqReadVar('--bull-text', '#4ADE80'),
        bullFill: _eqReadVar('--bull', '#16A34A'),
        bear: _eqReadVar('--bear-text', '#F87171'),
        bearFill: _eqReadVar('--bear', '#EF4444'),
        warn: _eqReadVar('--warn', '#F59E0B'),
        warnText: _eqReadVar('--warn-text', '#FBBF24'),
        text1: _eqReadVar('--text-1', '#E5E7EB'),
        text2: _eqReadVar('--text-2', '#94A3B8'),
        text3: _eqReadVar('--text-3', '#6B7B93'),
        border: _eqReadVar('--border-subtle', '#263244'),
        surface: _eqReadVar('--surface-2', '#151E2D'),
        fontNum: _eqReadVar('--font-num', 'JetBrains Mono, monospace'),
        fontSans: _eqReadVar('--font-sans', 'Inter, sans-serif'),
    };
}

function _eqFmtInr(v, signed) {
    const n = Number(v);
    if (!Number.isFinite(n)) return '—';
    const abs = Math.abs(Math.round(n)).toLocaleString('en-IN');
    if (signed) return `${n < 0 ? '-' : (n > 0 ? '+' : '')}₹${abs}`;
    return `${n < 0 ? '-' : ''}₹${abs}`;
}

function _eqFmtInrExact(v, signed) {
    const n = Number(v);
    if (!Number.isFinite(n)) return '—';
    const abs = Math.abs(n).toLocaleString('en-IN', { maximumFractionDigits: 2 });
    if (signed) return `${n < 0 ? '-' : (n > 0 ? '+' : '')}₹${abs}`;
    return `${n < 0 ? '-' : ''}₹${abs}`;
}

function _eqFmtTs(ts, shortMode) {
    if (!ts) return shortMode ? 'Start' : '—';
    const d = new Date(ts);
    if (Number.isNaN(d.getTime())) return String(ts).slice(0, 16);
    if (shortMode) {
        return d.toLocaleDateString('en-IN', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short' });
    }
    return d.toLocaleString('en-IN', {
        timeZone: 'Asia/Kolkata',
        day: '2-digit',
        month: 'short',
        year: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
    }) + ' IST';
}

function _updateWinRateCiBadge(sq, nTrades, sampleStatus) {
    const badge = document.getElementById('perfWinCiBadge');
    if (!badge) return;
    const ci = (sq && Array.isArray(sq.win_rate_ci_95) && sq.win_rate_ci_95.length === 2)
        ? sq.win_rate_ci_95
        : null;
    const n = Number(nTrades || (sq && sq.trade_count) || 0);
    if (!ci || n <= 0) {
        badge.textContent = '95% CI: —';
        badge.className = 'perf-ci-badge';
        return;
    }
    const lo = Number(ci[0]);
    const hi = Number(ci[1]);
    if (!Number.isFinite(lo) || !Number.isFinite(hi)) {
        badge.textContent = '95% CI: —';
        badge.className = 'perf-ci-badge';
        return;
    }
    const width = hi - lo;
    const status = String(sampleStatus || (sq && sq.sample_status) || '').toUpperCase();
    const isWarn = n < 30 || width >= 20 || status === 'INSUFFICIENT_SAMPLE' || status === 'LOW_CONFIDENCE';
    badge.textContent = `Wilson 95% CI: ${lo.toFixed(1)}%–${hi.toFixed(1)}% (n=${n})`;
    badge.className = `perf-ci-badge ${isWarn ? 'warn' : 'ok'}`;
    badge.title = isWarn
        ? `Wide uncertainty (±${(width / 2).toFixed(1)} pts on n=${n} trades). Treat win rate provisionally.`
        : `Wilson 95% confidence interval (±${(width / 2).toFixed(1)} pts on n=${n} trades).`;
}

function _buildEquitySeries(points) {
    let cumCosts = 0;
    let peak = Number(points[0]?.equity || 0);
    let maxCostDrag = 0;
    let maxDdInr = 0;
    let maxDdPct = 0;
    let maxDdIdx = 0;
    let hasOpenMtm = false;
    let hasUnmodeled = false;

    const series = points.map((p, idx) => {
        const ev = String(p?.event_type || '').toUpperCase();
        const costs = ev === 'TRADE_CLOSE' ? Math.max(0, Number(p?.costs || 0)) : 0;
        const grossDelta = Number(p?.gross_pnl || 0);
        const netDelta = Number(p?.net_pnl || 0);
        if (ev === 'TRADE_CLOSE') cumCosts += costs;
        if (ev === 'OPEN_MTM') hasOpenMtm = true;
        if (p?.cost_basis && String(p.cost_basis).toUpperCase().includes('UNMODELED')) hasUnmodeled = true;

        const net = Number(p?.equity || 0);
        const gross = net + cumCosts;
        if (net > peak) peak = net;
        const ddInr = Math.max(0, peak - net);
        const ddPct = peak > 0 ? -(ddInr / peak) * 100 : 0;
        const drag = Math.max(0, gross - net);
        if (drag > maxCostDrag) maxCostDrag = drag;
        if (ddInr > maxDdInr) {
            maxDdInr = ddInr;
            maxDdPct = Math.abs(ddPct);
            maxDdIdx = idx;
        }
        return {
            idx,
            timestamp: p?.timestamp || '',
            event_type: ev || 'EVENT',
            trade_id: p?.trade_id ?? null,
            symbol: p?.symbol || null,
            gross_pnl: grossDelta,
            costs,
            net_pnl: netDelta,
            cost_basis: p?.cost_basis || '',
            unrealized_pnl: Number(p?.unrealized_pnl || 0),
            net,
            gross,
            cumCosts,
            peak,
            ddInr,
            ddPct,
        };
    });

    return {
        series,
        summary: { maxCostDrag, totalCosts: cumCosts, maxDdInr, maxDdPct, maxDdIdx, hasOpenMtm, hasUnmodeled },
    };
}

function _eqSyncHeaderMeta() {
    const costPill = document.getElementById('perfCostDragPill');
    const dragKey = document.getElementById('perfEqDragKey');
    const metaNote = document.getElementById('perfEqMetaNote');
    const grossBtn = document.getElementById('perfToggleGross');
    const ddBtn = document.getElementById('perfToggleDd');
    const ddWrap = document.getElementById('perfEqDdWrap');
    const s = _eqState.summary;

    if (grossBtn) {
        grossBtn.classList.toggle('active', _eqState.showGross);
        grossBtn.setAttribute('aria-pressed', String(_eqState.showGross));
    }
    if (ddBtn) {
        ddBtn.classList.toggle('active', _eqState.showDd);
        ddBtn.setAttribute('aria-pressed', String(_eqState.showDd));
    }
    if (ddWrap) ddWrap.style.display = _eqState.showDd ? '' : 'none';

    if (!s || _eqState.series.length < 2) {
        if (costPill) costPill.hidden = true;
        if (dragKey) dragKey.style.display = 'none';
        if (metaNote) metaNote.textContent = 'Close-based ledger';
        return;
    }

    if (costPill) {
        if (s.totalCosts > 0.009) {
            costPill.textContent = `Cost Drag: -${_eqFmtInr(s.totalCosts)}`;
            costPill.hidden = false;
            costPill.title = s.hasUnmodeled
                ? 'Cumulative modeled costs (some non-INR/legacy trades have unmodeled fees).'
                : 'Cumulative modeled fees/charges deducted between Gross and Net curves.';
        } else {
            costPill.hidden = true;
        }
    }
    if (dragKey) dragKey.style.display = s.maxCostDrag > 0.009 ? '' : 'none';
    if (metaNote) {
        const parts = [];
        parts.push(s.hasOpenMtm ? 'Closes + trailing open MTM' : 'Close-based ledger');
        if (s.hasUnmodeled) parts.push('partial unmodeled costs');
        else if (s.totalCosts <= 0.009) parts.push('no modeled costs');
        metaNote.textContent = parts.join(' · ');
    }
}

function _eqHideTooltip() {
    const tt = document.getElementById('perfEqTooltip');
    if (tt) tt.hidden = true;
}

function _eqUpdateTooltip() {
    const tt = document.getElementById('perfEqTooltip');
    const wrap = document.getElementById('perfEqWrap');
    const lay = _eqState.layout;
    const idx = _eqState.hoverIdx;
    if (!tt || !wrap || !lay || idx < 0 || idx >= _eqState.series.length) {
        _eqHideTooltip();
        return;
    }

    const pt = _eqState.series[idx];
    const titles = {
        INITIAL_CAPITAL: 'Initial Capital',
        TRADE_CLOSE: pt.symbol ? `${pt.symbol}${pt.trade_id != null ? ` #${pt.trade_id}` : ''}` : 'Trade Close',
        DEPOSIT: 'Deposit',
        WITHDRAWAL: 'Withdrawal',
        OPEN_MTM: 'Open MTM (Floating)',
    };
    const rows = [];
    rows.push(`<div class="perf-eq-tt-row"><span class="perf-eq-tt-lbl">Net Equity</span><span class="perf-eq-tt-val">${_eqEsc(_eqFmtInrExact(pt.net))}</span></div>`);
    if (_eqState.showGross && _eqState.summary && _eqState.summary.maxCostDrag > 0.009) {
        rows.push(`<div class="perf-eq-tt-row"><span class="perf-eq-tt-lbl">Gross Equity</span><span class="perf-eq-tt-val">${_eqEsc(_eqFmtInrExact(pt.gross))}</span></div>`);
        rows.push(`<div class="perf-eq-tt-row"><span class="perf-eq-tt-lbl">Cum. Costs</span><span class="perf-eq-tt-val warn">-${_eqEsc(_eqFmtInrExact(pt.cumCosts))}</span></div>`);
    }
    if (pt.event_type === 'TRADE_CLOSE') {
        const cls = pt.net_pnl > 0 ? 'pos' : (pt.net_pnl < 0 ? 'neg' : '');
        rows.push(`<div class="perf-eq-tt-row"><span class="perf-eq-tt-lbl">Trade Net</span><span class="perf-eq-tt-val ${cls}">${_eqEsc(_eqFmtInrExact(pt.net_pnl, true))}</span></div>`);
        if (pt.costs > 0) {
            rows.push(`<div class="perf-eq-tt-row"><span class="perf-eq-tt-lbl">Trade Fee</span><span class="perf-eq-tt-val warn">-${_eqEsc(_eqFmtInrExact(pt.costs))}</span></div>`);
        }
    } else if (pt.event_type === 'OPEN_MTM') {
        const cls = pt.unrealized_pnl > 0 ? 'pos' : (pt.unrealized_pnl < 0 ? 'neg' : '');
        rows.push(`<div class="perf-eq-tt-row"><span class="perf-eq-tt-lbl">Unrealized</span><span class="perf-eq-tt-val ${cls}">${_eqEsc(_eqFmtInrExact(pt.unrealized_pnl, true))}</span></div>`);
    } else if (pt.event_type === 'DEPOSIT' || pt.event_type === 'WITHDRAWAL') {
        const cls = pt.event_type === 'DEPOSIT' ? 'pos' : 'neg';
        rows.push(`<div class="perf-eq-tt-row"><span class="perf-eq-tt-lbl">Cash Flow</span><span class="perf-eq-tt-val ${cls}">${_eqEsc(_eqFmtInrExact(pt.net_pnl, true))}</span></div>`);
    }
    const ddCls = pt.ddPct < -0.001 ? 'neg' : '';
    rows.push(`<div class="perf-eq-tt-row"><span class="perf-eq-tt-lbl">Drawdown</span><span class="perf-eq-tt-val ${ddCls}">${pt.ddPct.toFixed(2)}% (${_eqEsc(_eqFmtInr(pt.ddInr))})</span></div>`);

    const unmodeledNote = pt.cost_basis && String(pt.cost_basis).toUpperCase().includes('UNMODELED')
        ? `<div class="perf-eq-tt-note">Gross only (${_eqEsc(pt.cost_basis)})</div>`
        : '';

    tt.innerHTML = `<div class="perf-eq-tt-head"><span class="perf-eq-tt-title">${_eqEsc(titles[pt.event_type] || pt.event_type)}</span><span class="perf-eq-tt-ts">${_eqEsc(_eqFmtTs(pt.timestamp, false))}</span></div>${rows.join('')}${unmodeledNote}`;
    tt.hidden = false;

    const x = lay.toX(idx);
    const ttW = tt.offsetWidth || 210;
    const wrapW = wrap.clientWidth || lay.W;
    const left = (x + 14 + ttW > wrapW - 8) ? Math.max(8, x - ttW - 14) : (x + 14);
    tt.style.left = `${left}px`;
    tt.style.top = '10px';
}

function _eqRenderCanvases() {
    const mainCanvas = document.getElementById('equityChart');
    const ddCanvas = document.getElementById('equityDrawdownChart');
    const wrap = document.getElementById('perfEqWrap');
    if (!mainCanvas || !wrap) return;

    const tk = _eqTokens();
    const dpr = window.devicePixelRatio || 1;
    const W = Math.max(220, Math.floor(wrap.getBoundingClientRect().width || mainCanvas.parentElement?.getBoundingClientRect().width || 700));
    const H = 260;
    const ddH = 84;
    const pad = { top: 22, right: 20, bottom: 28, left: 68 };
    const iW = Math.max(40, W - pad.left - pad.right);
    const iH = H - pad.top - pad.bottom;

    mainCanvas.width = Math.round(W * dpr);
    mainCanvas.height = Math.round(H * dpr);
    mainCanvas.style.width = `${W}px`;
    mainCanvas.style.height = `${H}px`;
    const ctx = mainCanvas.getContext('2d');
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);

    const series = _eqState.series;
    const summary = _eqState.summary;
    _eqSyncHeaderMeta();

    if (series.length < 2) {
        ctx.fillStyle = tk.text2;
        ctx.font = `12px ${tk.fontSans}`;
        ctx.textAlign = 'center';
        ctx.fillText('Not enough equity events yet to plot curve', W / 2, H / 2);
        if (ddCanvas) {
            ddCanvas.width = Math.round(W * dpr);
            ddCanvas.height = Math.round(ddH * dpr);
            ddCanvas.style.width = `${W}px`;
            ddCanvas.style.height = `${ddH}px`;
            const dctx = ddCanvas.getContext('2d');
            if (dctx) { dctx.setTransform(dpr, 0, 0, dpr, 0, 0); dctx.clearRect(0, 0, W, ddH); }
        }
        _eqState.layout = null;
        _eqHideTooltip();
        return;
    }

    const showGrossLine = _eqState.showGross && summary && summary.maxCostDrag > 0.009;
    const allVals = series.map(p => p.net);
    if (showGrossLine) series.forEach(p => allVals.push(p.gross));
    const rawMin = Math.min(...allVals);
    const rawMax = Math.max(...allVals);
    const span = Math.max(rawMax - rawMin, Math.abs(rawMax) * 0.006, 10);
    const minV = rawMin - span * 0.08;
    const maxV = rawMax + span * 0.12;
    const rangeV = maxV - minV || 1;

    const firstV = series[0].net;
    const lastV = series[series.length - 1].net;
    const isUp = lastV >= firstV;
    const lineClr = isUp ? tk.bull : tk.bear;
    const fillClr = isUp ? tk.bullFill : tk.bearFill;

    const toX = i => pad.left + (i / (series.length - 1)) * iW;
    const toY = v => pad.top + (1 - (v - minV) / rangeV) * iH;
    _eqState.layout = { W, H, ddH, pad, iW, iH, toX, toY };

    // Grid lines + Y labels
    for (let i = 0; i <= 4; i++) {
        const y = pad.top + (i / 4) * iH;
        ctx.strokeStyle = _eqRgba(tk.text2, 0.14);
        ctx.lineWidth = 1;
        ctx.setLineDash([3, 4]);
        ctx.beginPath();
        ctx.moveTo(pad.left, y);
        ctx.lineTo(W - pad.right, y);
        ctx.stroke();
        ctx.setLineDash([]);

        const v = maxV - (i / 4) * rangeV;
        ctx.fillStyle = tk.text2;
        ctx.font = `10px ${tk.fontNum}`;
        ctx.textAlign = 'right';
        ctx.fillText(_eqFmtInr(v), pad.left - 8, y + 3);
    }

    // Initial capital dashed baseline
    const initY = toY(firstV);
    ctx.strokeStyle = _eqRgba(tk.text2, 0.42);
    ctx.lineWidth = 1;
    ctx.setLineDash([5, 4]);
    ctx.beginPath();
    ctx.moveTo(pad.left, initY);
    ctx.lineTo(W - pad.right, initY);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = tk.text3;
    ctx.font = `9px ${tk.fontNum}`;
    ctx.textAlign = 'left';
    ctx.fillText('Initial', pad.left + 4, Math.max(pad.top + 9, initY - 4));

    // Area gradient under Net curve
    const grad = ctx.createLinearGradient(0, pad.top, 0, H - pad.bottom);
    grad.addColorStop(0, _eqRgba(fillClr, 0.22));
    grad.addColorStop(1, _eqRgba(fillClr, 0.0));
    ctx.beginPath();
    ctx.moveTo(toX(0), toY(series[0].net));
    for (let i = 1; i < series.length; i++) ctx.lineTo(toX(i), toY(series[i].net));
    ctx.lineTo(toX(series.length - 1), H - pad.bottom);
    ctx.lineTo(toX(0), H - pad.bottom);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();

    // Cost-drag band + Gross dashed line
    if (showGrossLine) {
        ctx.beginPath();
        ctx.moveTo(toX(0), toY(series[0].gross));
        for (let i = 1; i < series.length; i++) ctx.lineTo(toX(i), toY(series[i].gross));
        for (let i = series.length - 1; i >= 0; i--) ctx.lineTo(toX(i), toY(series[i].net));
        ctx.closePath();
        ctx.fillStyle = _eqRgba(tk.warn, 0.14);
        ctx.fill();

        ctx.beginPath();
        ctx.moveTo(toX(0), toY(series[0].gross));
        for (let i = 1; i < series.length; i++) ctx.lineTo(toX(i), toY(series[i].gross));
        ctx.strokeStyle = _eqRgba(tk.text2, 0.85);
        ctx.lineWidth = 1.5;
        ctx.setLineDash([5, 4]);
        ctx.lineJoin = 'round';
        ctx.stroke();
        ctx.setLineDash([]);
    }

    // Net Equity line (dashed trailing segment if final point is OPEN_MTM)
    const lastIdx = series.length - 1;
    const solidEnd = summary.hasOpenMtm && series.length >= 2 ? lastIdx - 1 : lastIdx;
    ctx.beginPath();
    ctx.moveTo(toX(0), toY(series[0].net));
    for (let i = 1; i <= solidEnd; i++) ctx.lineTo(toX(i), toY(series[i].net));
    ctx.strokeStyle = lineClr;
    ctx.lineWidth = 2.25;
    ctx.lineJoin = 'round';
    ctx.stroke();

    if (solidEnd < lastIdx) {
        ctx.beginPath();
        ctx.moveTo(toX(solidEnd), toY(series[solidEnd].net));
        ctx.lineTo(toX(lastIdx), toY(series[lastIdx].net));
        ctx.strokeStyle = lineClr;
        ctx.lineWidth = 2;
        ctx.setLineDash([4, 3]);
        ctx.stroke();
        ctx.setLineDash([]);
    }

    // X-axis labels
    const tickIdxs = W >= 520 && series.length >= 5
        ? [0, Math.floor(lastIdx * 0.33), Math.floor(lastIdx * 0.66), lastIdx]
        : [0, Math.floor(lastIdx / 2), lastIdx];
    const seen = new Set();
    ctx.fillStyle = tk.text2;
    ctx.font = `9px ${tk.fontNum}`;
    tickIdxs.forEach(i => {
        if (seen.has(i)) return;
        seen.add(i);
        const label = _eqFmtTs(series[i]?.timestamp, true);
        ctx.textAlign = i === 0 ? 'left' : (i === lastIdx ? 'right' : 'center');
        ctx.fillText(label, toX(i), H - pad.bottom + 15);
    });

    // End dot (hollow ring for OPEN_MTM)
    const ex = toX(lastIdx);
    const ey = toY(lastV);
    ctx.beginPath();
    ctx.arc(ex, ey, 4.5, 0, Math.PI * 2);
    ctx.fillStyle = summary.hasOpenMtm ? tk.surface : lineClr;
    ctx.fill();
    ctx.strokeStyle = summary.hasOpenMtm ? lineClr : tk.surface;
    ctx.lineWidth = 2;
    ctx.stroke();

    // End equity label
    ctx.fillStyle = lineClr;
    ctx.font = `700 10.5px ${tk.fontNum}`;
    ctx.textAlign = 'right';
    const lblY = ey - 9 < pad.top + 8 ? ey + 15 : ey - 9;
    ctx.fillText(summary.hasOpenMtm ? `${_eqFmtInr(lastV)} MTM` : _eqFmtInr(lastV), ex - 4, lblY);

    // Synced hover crosshair on main canvas
    const hIdx = _eqState.hoverIdx;
    if (hIdx >= 0 && hIdx < series.length) {
        const hx = toX(hIdx);
        ctx.strokeStyle = _eqRgba(tk.text2, 0.55);
        ctx.lineWidth = 1;
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(hx, pad.top);
        ctx.lineTo(hx, H - pad.bottom);
        ctx.stroke();
        ctx.setLineDash([]);

        if (showGrossLine) {
            ctx.beginPath();
            ctx.arc(hx, toY(series[hIdx].gross), 3.5, 0, Math.PI * 2);
            ctx.fillStyle = tk.text2;
            ctx.fill();
        }
        ctx.beginPath();
        ctx.arc(hx, toY(series[hIdx].net), 4.5, 0, Math.PI * 2);
        ctx.fillStyle = lineClr;
        ctx.fill();
        ctx.strokeStyle = tk.surface;
        ctx.lineWidth = 1.5;
        ctx.stroke();
    }

    // ── Synced Underwater Drawdown % Panel ───────────────
    if (ddCanvas && _eqState.showDd) {
        const ddPadTop = 10;
        const ddPadBottom = 20;
        const ddIH = ddH - ddPadTop - ddPadBottom;
        ddCanvas.width = Math.round(W * dpr);
        ddCanvas.height = Math.round(ddH * dpr);
        ddCanvas.style.width = `${W}px`;
        ddCanvas.style.height = `${ddH}px`;
        const dctx = ddCanvas.getContext('2d');
        if (dctx) {
            dctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            dctx.clearRect(0, 0, W, ddH);

            const ddFloor = Math.min(-1, -summary.maxDdPct * 1.18);
            const toDdY = pct => ddPadTop + (pct / ddFloor) * ddIH;

            // Baseline 0% & floor ticks
            [0, ddFloor / 2, ddFloor].forEach((val, gi) => {
                const y = toDdY(val);
                dctx.strokeStyle = _eqRgba(tk.text2, gi === 0 ? 0.35 : 0.14);
                dctx.lineWidth = 1;
                if (gi > 0) dctx.setLineDash([3, 4]);
                dctx.beginPath();
                dctx.moveTo(pad.left, y);
                dctx.lineTo(W - pad.right, y);
                dctx.stroke();
                dctx.setLineDash([]);

                dctx.fillStyle = tk.text3;
                dctx.font = `9px ${tk.fontNum}`;
                dctx.textAlign = 'right';
                dctx.fillText(`${val.toFixed(gi === 0 ? 0 : 1)}%`, pad.left - 8, y + 3);
            });

            // Underwater filled area
            dctx.beginPath();
            dctx.moveTo(toX(0), toDdY(0));
            for (let i = 0; i < series.length; i++) dctx.lineTo(toX(i), toDdY(series[i].ddPct));
            dctx.lineTo(toX(lastIdx), toDdY(0));
            dctx.closePath();
            dctx.fillStyle = _eqRgba(tk.bearFill, 0.22);
            dctx.fill();

            // Underwater line
            dctx.beginPath();
            dctx.moveTo(toX(0), toDdY(series[0].ddPct));
            for (let i = 1; i < series.length; i++) dctx.lineTo(toX(i), toDdY(series[i].ddPct));
            dctx.strokeStyle = tk.bear;
            dctx.lineWidth = 1.5;
            dctx.lineJoin = 'round';
            dctx.stroke();

            // Max Drawdown trough dot + label
            if (summary.maxDdPct > 0.005) {
                const mx = toX(summary.maxDdIdx);
                const my = toDdY(series[summary.maxDdIdx].ddPct);
                dctx.beginPath();
                dctx.arc(mx, my, 3.5, 0, Math.PI * 2);
                dctx.fillStyle = tk.bear;
                dctx.fill();
                dctx.fillStyle = tk.bear;
                dctx.font = `600 9px ${tk.fontNum}`;
                dctx.textAlign = mx > W - 120 ? 'right' : 'left';
                const tx = mx > W - 120 ? mx - 6 : mx + 6;
                dctx.fillText(`Max -${summary.maxDdPct.toFixed(2)}%`, tx, Math.min(ddH - 6, my + 11));
            }

            // Panel caption
            dctx.fillStyle = tk.text3;
            dctx.font = `9px ${tk.fontSans}`;
            dctx.textAlign = 'left';
            dctx.fillText('Underwater Drawdown (%)', pad.left + 4, ddH - 5);

            // Synced hover crosshair
            if (hIdx >= 0 && hIdx < series.length) {
                const hx = toX(hIdx);
                dctx.strokeStyle = _eqRgba(tk.text2, 0.55);
                dctx.lineWidth = 1;
                dctx.setLineDash([3, 3]);
                dctx.beginPath();
                dctx.moveTo(hx, ddPadTop);
                dctx.lineTo(hx, ddH - ddPadBottom);
                dctx.stroke();
                dctx.setLineDash([]);

                dctx.beginPath();
                dctx.arc(hx, toDdY(series[hIdx].ddPct), 3.5, 0, Math.PI * 2);
                dctx.fillStyle = tk.bear;
                dctx.fill();
                dctx.strokeStyle = tk.surface;
                dctx.lineWidth = 1.25;
                dctx.stroke();
            }
        }
    }

    _eqUpdateTooltip();
}

function _eqScheduleRender() {
    if (_eqState.rafId) return;
    if (typeof requestAnimationFrame === 'function') {
        _eqState.rafId = requestAnimationFrame(() => {
            _eqState.rafId = 0;
            _eqRenderCanvases();
        });
    } else {
        _eqRenderCanvases();
    }
}

function _eqHandlePointer(evt, targetCanvas) {
    const lay = _eqState.layout;
    if (!lay || _eqState.series.length < 2) return;
    const clientX = evt.touches && evt.touches[0] ? evt.touches[0].clientX : evt.clientX;
    if (typeof clientX !== 'number') return;
    const rect = targetCanvas.getBoundingClientRect();
    const x = clientX - rect.left;
    const ratio = (x - lay.pad.left) / Math.max(1, lay.iW);
    const idx = Math.max(0, Math.min(_eqState.series.length - 1, Math.round(ratio * (_eqState.series.length - 1))));
    if (idx !== _eqState.hoverIdx) {
        _eqState.hoverIdx = idx;
        _eqScheduleRender();
    } else {
        _eqUpdateTooltip();
    }
}

function _bindEquityInteractions() {
    const wrap = document.getElementById('perfEqWrap');
    const mainCanvas = document.getElementById('equityChart');
    const ddCanvas = document.getElementById('equityDrawdownChart');

    if (!_eqState.eventsBound && wrap) {
        _eqState.eventsBound = true;
        [mainCanvas, ddCanvas].forEach(cv => {
            if (!cv) return;
            cv.addEventListener('mousemove', e => _eqHandlePointer(e, cv));
            cv.addEventListener('touchstart', e => _eqHandlePointer(e, cv), { passive: true });
            cv.addEventListener('touchmove', e => _eqHandlePointer(e, cv), { passive: true });
        });
        wrap.addEventListener('mouseleave', () => {
            if (_eqState.hoverIdx !== -1) {
                _eqState.hoverIdx = -1;
                _eqScheduleRender();
            } else {
                _eqHideTooltip();
            }
        });
        const grossBtn = document.getElementById('perfToggleGross');
        if (grossBtn) {
            grossBtn.addEventListener('click', () => {
                _eqState.showGross = !_eqState.showGross;
                _eqRenderCanvases();
            });
        }
        const ddBtn = document.getElementById('perfToggleDd');
        if (ddBtn) {
            ddBtn.addEventListener('click', () => {
                _eqState.showDd = !_eqState.showDd;
                _eqRenderCanvases();
            });
        }
    }

    if (!_eqState.roBound && wrap && typeof ResizeObserver !== 'undefined') {
        _eqState.roBound = true;
        const ro = new ResizeObserver(entries => {
            const w = Math.round(entries[0]?.contentRect?.width || 0);
            if (w > 0 && w !== _eqState.lastWidth) {
                _eqState.lastWidth = w;
                _eqScheduleRender();
            }
        });
        ro.observe(wrap);
    }

    if (!_eqState.themeBound && typeof MutationObserver !== 'undefined') {
        _eqState.themeBound = true;
        const mo = new MutationObserver(() => _eqScheduleRender());
        mo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    }
}

function drawEquityCurve(points, meta) {
    const safePoints = Array.isArray(points) ? points : [];
    _eqState.points = safePoints;
    _eqState.meta = meta || null;
    _eqState.hoverIdx = -1;

    if (safePoints.length >= 2) {
        const built = _buildEquitySeries(safePoints);
        _eqState.series = built.series;
        _eqState.summary = built.summary;
    } else {
        _eqState.series = [];
        _eqState.summary = null;
    }

    _bindEquityInteractions();
    _eqRenderCanvases();
}











// ── Symbol Detail Modal ─────────────────────────────────







function initBmcModal() {



    const floatBtn = document.getElementById('bmcFloatBtn');



    const card = document.getElementById('bmcWidgetCard');



    const closeBtn = document.getElementById('bmcWidgetClose');



    const coffeeSvg = document.getElementById('bmcCoffeeSvg');



    const closeSvg = document.getElementById('bmcCloseSvg');



    const qrImg = document.getElementById('bmcUpiQrImg');



    const payBtn = document.getElementById('bmcPayActionBtn');



    const payBtnText = document.getElementById('bmcPayBtnText');



    const copyIdBtn = document.getElementById('bmcCopyIdOnlyBtn');



    const donorInput = document.getElementById('bmcDonorName');



    const multBtns = document.querySelectorAll('.bmc-mult-btn');







    if (!floatBtn || !card) return;







    let currentAmount = 50;



    const upiId = 'himanshugupta@ptaxis';



    const payeeName = 'Himanshu Gupta';







    function updatePaymentState() {



        if (payBtnText) payBtnText.textContent = `Support ₹${currentAmount}`;



        const donorName = (donorInput && donorInput.value.trim()) ? donorInput.value.trim() : 'Trader';



        const note = `Coffee from ${donorName}`;



        const upiUrl = `upi://pay?pa=${upiId}&pn=${encodeURIComponent(payeeName)}&am=${currentAmount}&cu=INR&tn=${encodeURIComponent(note)}`;



        if (qrImg) {



            qrImg.src = `https://api.qrserver.com/v1/create-qr-code/?size=150x150&data=${encodeURIComponent(upiUrl)}`;



        }



    }







    function toggleWidget(show) {



        const isVisible = show !== undefined ? show : (card.style.display !== 'none');



        if (isVisible) {



            card.style.display = 'none';



            if (coffeeSvg) coffeeSvg.style.display = 'block';



            if (closeSvg) closeSvg.style.display = 'none';



        } else {



            card.style.display = 'block';



            if (coffeeSvg) coffeeSvg.style.display = 'none';



            if (closeSvg) closeSvg.style.display = 'block';



        }



    }







    floatBtn.addEventListener('click', (e) => {



        e.stopPropagation();



        toggleWidget();



    });







    if (closeBtn) {



        closeBtn.addEventListener('click', (e) => {



            e.stopPropagation();



            toggleWidget(true);



        });



    }







    // Multiplier pills click



    multBtns.forEach((btn) => {



        btn.addEventListener('click', () => {



            multBtns.forEach((b) => b.classList.remove('active'));



            btn.classList.add('active');



            currentAmount = parseInt(btn.dataset.amount, 10) || 50;



            updatePaymentState();



        });



    });







    if (donorInput) {



        donorInput.addEventListener('input', updatePaymentState);



    }







    // Action button



    if (payBtn) {



        payBtn.addEventListener('click', () => {



            const isMobile = /Android|iPhone|iPad|iPod|webOS/i.test(navigator.userAgent);



            const donorName = (donorInput && donorInput.value.trim()) ? donorInput.value.trim() : 'Trader';



            const note = `Coffee from ${donorName}`;



            const upiUrl = `upi://pay?pa=${upiId}&pn=${encodeURIComponent(payeeName)}&am=${currentAmount}&cu=INR&tn=${encodeURIComponent(note)}`;







            if (isMobile) {



                window.location.href = upiUrl;



            } else {



                _copyToClipboard(upiId, () => {



                    const orig = payBtnText.textContent;



                    payBtnText.textContent = 'Copied UPI ID! ✓';



                    payBtn.style.background = '#10b981';



                    setTimeout(() => {



                        payBtnText.textContent = orig;



                        payBtn.style.background = '';



                    }, 2000);



                });



            }



        });



    }







    // Copy ID Only button



    if (copyIdBtn) {



        copyIdBtn.addEventListener('click', (e) => {



            e.stopPropagation();



            _copyToClipboard(upiId, () => {



                copyIdBtn.textContent = 'Copied! ✓';



                copyIdBtn.style.borderColor = '#10b981';



                copyIdBtn.style.color = '#10b981';



                setTimeout(() => {



                    copyIdBtn.textContent = 'Copy ID';



                    copyIdBtn.style.borderColor = '';



                    copyIdBtn.style.color = '';



                }, 2000);



            });



        });



    }







    // Close when clicking outside



    document.addEventListener('click', (e) => {



        if (!card.contains(e.target) && !floatBtn.contains(e.target)) {



            toggleWidget(true);



        }



    });







    // Close on Escape



    document.addEventListener('keydown', (e) => {



        if (e.key === 'Escape' && card.style.display !== 'none') {



            toggleWidget(true);



        }



    });







    function _copyToClipboard(text, onSuccess) {



        if (navigator.clipboard && navigator.clipboard.writeText) {



            navigator.clipboard.writeText(text).then(onSuccess).catch(() => _fallbackCopy(text, onSuccess));



        } else {



            _fallbackCopy(text, onSuccess);



        }



    }







    function _fallbackCopy(text, onSuccess) {



        try {



            const t = document.createElement('textarea');



            t.value = text;



            t.style.position = 'fixed';



            t.style.opacity = '0';



            document.body.appendChild(t);



            t.select();



            document.execCommand('copy');



            document.body.removeChild(t);



            if (onSuccess) onSuccess();



        } catch (_) {}



    }



}







function initModal() {



    document.getElementById('modalBackdrop').addEventListener('click', (e) => {



        if (e.target.id === 'modalBackdrop') closeModal();



    });



    document.getElementById('modalClose').addEventListener('click', closeModal);



    document.addEventListener('keydown', (e) => {



        if (e.key === 'Escape') {
            closeModal();
            if (typeof closeIntradayDrawer === 'function') closeIntradayDrawer();
            if (typeof closePositionModal === 'function') closePositionModal();
            if (typeof closeTradeDetailModal === 'function') closeTradeDetailModal();
            if (typeof closeEdgeDrawer === 'function') closeEdgeDrawer();
        }
        if (e.key === '/' && !['INPUT', 'TEXTAREA'].includes(document.activeElement?.tagName)) {
            const activeTab = document.querySelector('.tab-content.active')?.id;
            let targetInput = null;
            if (activeTab === 'intradayTab') targetInput = document.getElementById('idSearchInput');
            else if (activeTab === 'swingTab') targetInput = document.getElementById('swingSymbolSearch') || document.getElementById('swingSearchInput');
            else if (activeTab === 'edgeTab') targetInput = document.getElementById('edgeScannerSearch');
            if (targetInput) {
                e.preventDefault();
                targetInput.focus();
                targetInput.select();
            }
        }



    });



}







async function openSymbolModal(symbol) {



    currentModalSymbol = symbol;



    currentModalInterval = '5m';



    document.getElementById('modalTitle').textContent = symbol;



    document.getElementById('modalBackdrop').classList.add('visible');







    // Sync timeframe buttons



    document.querySelectorAll('.tf-btn').forEach(b => {



        b.classList.toggle('active', b.dataset.tf === '5m');



    });







    await _loadModalChart(symbol, '5m');



    _startModalAutoRefresh(symbol);



}







async function _loadModalChart(symbol, interval) {



    const canvas = document.getElementById('modalChart');







    // Show loading placeholder while fetching



    if (canvas) {



        const ctx = canvas.getContext('2d');



        const dpr = window.devicePixelRatio || 1;



        const rect = canvas.parentElement.getBoundingClientRect();



        canvas.width  = rect.width * dpr;



        canvas.height = 300 * dpr;



        canvas.style.width  = rect.width + 'px';



        canvas.style.height = '300px';



        ctx.scale(dpr, dpr);



        ctx.clearRect(0, 0, rect.width, 300);



        ctx.fillStyle = 'rgba(99,102,241,0.15)';



        ctx.fillRect(0, 0, rect.width, 300);



        ctx.fillStyle = '#6b7094';



        ctx.font = '13px JetBrains Mono, monospace';



        ctx.textAlign = 'center';



        ctx.fillText(`Loading ${interval} data…`, rect.width / 2, 150);



    }







    try {



        const encodedSymbol = symbol.replace('/', '-');



        const res = await fetch(`${API}/api/market/${encodedSymbol}?limit=150&interval=${interval}`);



        const data = await res.json();







        if (data.data && data.data.length > 0) {



            drawModalChart(data.data, interval, data);



            renderModalInfo(data.data, symbol, interval, data);



            loadModalBacktest(symbol);
    loadModalNews(symbol);



        } else {



            // Show error on canvas



            if (canvas) {



                const ctx = canvas.getContext('2d');



                ctx.clearRect(0, 0, canvas.width, canvas.height);



                ctx.fillStyle = '#ef4444';



                ctx.font = '12px monospace';



                ctx.textAlign = 'center';



                ctx.fillText(data.error || 'No data available', canvas.width / 2 / (window.devicePixelRatio || 1), 150);



            }



        }



    } catch (err) {



        console.error('Modal data load error:', err);



    }



}







function _startModalAutoRefresh(symbol) {



    if (_modalRefreshTimer) clearInterval(_modalRefreshTimer);



    // Refresh interval: 30s for 5m, 60s for 15m, 3min for 1h, 10min for 1d



    const intervalMs = { '5m': 30_000, '15m': 60_000, '1h': 180_000, '1d': 600_000 };



    _modalRefreshTimer = setInterval(() => {



        if (currentModalSymbol && document.getElementById('modalBackdrop').classList.contains('visible')) {



            _loadModalChart(currentModalSymbol, currentModalInterval);



        }



    }, intervalMs[currentModalInterval] || 30_000);



}







async function switchModalTimeframe(tf) {



    if (!currentModalSymbol) return;



    currentModalInterval = tf;







    document.querySelectorAll('.tf-btn').forEach(b => {



        b.classList.toggle('active', b.dataset.tf === tf);



    });







    await _loadModalChart(currentModalSymbol, tf);



    _startModalAutoRefresh(currentModalSymbol);



}







function closeModal() {



    document.getElementById('modalBackdrop').classList.remove('visible');



    currentModalSymbol = null;



    currentModalInterval = '5m';



    if (_modalRefreshTimer) { clearInterval(_modalRefreshTimer); _modalRefreshTimer = null; }



}







async function loadModalBacktest(symbol) {
    const section = document.getElementById('modalBacktestSection');
    if (!section) return;

    section.innerHTML = '<p style="color:var(--text-muted);font-size:0.8rem">Running backtest engine...</p>';

    try {
        const encodedSymbol = symbol.replace('/', '-');
        const res = await fetchSafeJSON(`${API}/api/backtest/${encodedSymbol}`, {}, 25000);
        if (!res.ok) {
            if (res.status === 429) {
                section.innerHTML = '<p style="color:var(--yellow);font-size:0.8rem">⚠️ Rate limit in effect. Retrying shortly...</p>';
            } else {
                section.innerHTML = `<p style="color:var(--text-muted);font-size:0.8rem">${_escHtml(res.error || 'Backtest unavailable')}</p>`;
            }
            return;
        }
        const data = res.data;

        if (data.error) {
            section.innerHTML = `<p style="color:var(--text-muted);font-size:0.8rem">${_escHtml(data.error)}</p>`;
            return;
        }

        const pfColor = data.profit_factor >= 1.5 ? 'var(--green)' : data.profit_factor >= 1 ? 'var(--yellow)' : 'var(--red)';
        const wrColor = data.win_rate >= 55 ? 'var(--green)' : data.win_rate >= 45 ? 'var(--yellow)' : 'var(--red)';
        const netColor = (data.net_return || 0) >= 0 ? 'var(--green)' : 'var(--red)';
        const ptsColor = (data.points_pnl || 0) >= 0 ? 'var(--green)' : 'var(--red)';

        const tradeCount = data.trade_count ?? data.total_trades ?? 0;
        const statsOk = Boolean(data.stats_available ?? (tradeCount >= 20));
        const isExploratory = data.sample_status === 'INSUFFICIENT_SAMPLE' || tradeCount < 20;
        const sampleBadge = isExploratory 
            ? `<span style="font-size: 0.72rem;color:var(--yellow);background:rgba(245,158,11,0.12);padding:2px 8px;border-radius:10px;font-weight:700;">⚠️ ${tradeCount < 20 ? `${tradeCount} trades • Exploratory only` : (data.sample_badge || 'Exploratory only')}</span>`
            : `<span style="font-size: 0.72rem;color:var(--green);background:rgba(16,185,129,0.12);padding:2px 8px;border-radius:10px;font-weight:700;">✓ ${data.sample_badge || 'Statistically valid'}</span>`;

        const wrLabel = statsOk ? 'Win Rate' : 'Win rate (small sample)';
        const sharpeDisplay = statsOk
            ? `${data.sharpe ?? data.sharpe_ratio ?? '—'}`
            : `<span title="Needs ≥20 trades (currently ${tradeCount}) · exploratory only" style="cursor:help;color:var(--text-muted);">—</span>`;
        const pfDisplay = statsOk
            ? `${data.profit_factor ?? '—'}`
            : `<span title="Needs ≥20 trades (currently ${tradeCount}) · exploratory only" style="cursor:help;color:var(--text-muted);">—</span>`;

        const grossRet = Number(data.gross_return ?? 0);
        const estCosts = Number(data.estimated_costs ?? 0);
        const netRet = Number(data.net_return ?? (grossRet - estCosts));
        const perTradeCost = Number(data.per_trade_cost_pct ?? (tradeCount > 0 ? estCosts / tradeCount : 0));
        const costDrag = Number(data.cost_drag_pct ?? (grossRet > 0 ? (estCosts / Math.abs(grossRet)) * 100 : 0));

        const dataWindow = `Data: ${data.bars || data.bars_used || 0} bars (${data.timeframe || '1h'}) · ${data.window_days || 30}d`;

        section.innerHTML = `
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.5rem;flex-wrap:wrap;gap:6px;">
                <div style="display:flex;align-items:center;gap:6px;">
                    <span style="font-size:0.72rem;font-weight:700;color:var(--text-muted);text-transform:uppercase;letter-spacing:0.05em;">Strategy Backtest</span>
                    ${sampleBadge}
                </div>
                <div style="font-size: 0.72rem;color:#64748b;font-family:var(--font-mono);">${dataWindow}</div>
            </div>
            <div class="backtest-grid">
                <div class="bt-metric">
                    <span class="bt-val" style="color:${wrColor}">${data.win_rate}%</span>
                    <span class="bt-label">${wrLabel}</span>
                </div>
                <div class="bt-metric">
                    <span class="bt-val">${tradeCount}</span>
                    <span class="bt-label">Trades</span>
                </div>
                <div class="bt-metric">
                    <span class="bt-val" style="color:${ptsColor}">${(data.points_pnl || 0) >= 0 ? '+' : ''}${data.points_pnl || 0} pts</span>
                    <span class="bt-label">Points PnL</span>
                </div>
                <div class="bt-metric">
                    <span class="bt-val" style="color:${netColor}">${netRet >= 0 ? '+' : ''}${netRet.toFixed(2)}%</span>
                    <span class="bt-label">Net Return</span>
                </div>
                <div class="bt-metric">
                    <span class="bt-val" style="color:${pfColor}">${pfDisplay}</span>
                    <span class="bt-label">Profit Factor</span>
                </div>
                <div class="bt-metric">
                    <span class="bt-val" style="color:var(--red)">${data.max_drawdown ?? data.max_drawdown_pct}%</span>
                    <span class="bt-label">Max DD</span>
                </div>
                <div class="bt-metric">
                    <span class="bt-val">${sharpeDisplay}</span>
                    <span class="bt-label">Sharpe</span>
                </div>
                <div class="bt-metric">
                    <span class="bt-val" style="color:${(data.net_pnl_inr || 0) >= 0 ? 'var(--green)' : 'var(--red)'}">₹${(data.net_pnl_inr || 0) >= 0 ? '+' : ''}${Math.round(data.net_pnl_inr || 0).toLocaleString('en-IN')}</span>
                    <span class="bt-label">Net Cash (₹100k)</span>
                </div>
            </div>
            <div style="margin-top:0.6rem;padding:0.55rem 0.75rem;background:rgba(255,255,255,0.02);border:1px solid var(--border-color);border-radius:6px;font-family:var(--font-mono);font-size:0.7rem;">
                <div style="display:flex;justify-content:space-between;margin-bottom:3px;">
                    <span style="color:var(--text-muted)">Gross return</span>
                    <span style="font-weight:600;color:var(--text-primary)">${grossRet >= 0 ? '+' : ''}${grossRet.toFixed(2)}%</span>
                </div>
                <div style="display:flex;justify-content:space-between;margin-bottom:3px;">
                    <span style="color:var(--text-muted)">Total costs</span>
                    <span style="color:var(--red)">-${estCosts.toFixed(2)}% <span style="color:var(--text-muted);font-size: 0.72rem">(${tradeCount} trades · ${perTradeCost.toFixed(2)}% each)</span></span>
                </div>
                <div style="display:flex;justify-content:space-between;margin-bottom:3px;border-top:1px dashed var(--border-color);padding-top:3px;">
                    <span style="color:var(--text-muted)">Net return</span>
                    <span style="font-weight:700;color:${netColor}">${netRet >= 0 ? '+' : ''}${netRet.toFixed(2)}%</span>
                </div>
                ${costDrag > 0 ? `
                <div style="display:flex;justify-content:space-between;margin-top:3px;">
                    <span style="color:var(--text-muted)">Cost drag</span>
                    <span style="color:var(--yellow);">${Math.round(costDrag)}% <span style="font-size: 0.70rem;color:var(--text-muted)">← costs ate most of the edge</span></span>
                </div>` : ''}
            </div>
            <div style="font-size: 0.72rem;color:#64748b;margin-top:0.4rem;display:flex;justify-content:flex-end;">
                <span>${data.cache_status === 'HIT' ? '⚡ Instant (Cache)' : 'Live Model Computed'}</span>
            </div>
        `;
    } catch (err) {
        section.innerHTML = '<p style="color:var(--text-muted);font-size:0.8rem">Backtest unavailable</p>';
    }
}

async function loadModalNews(symbol) {
    const list = document.getElementById('modalNewsList');
    const freshEl = document.getElementById('modalNewsFreshness');
    if (!list) return;

    list.innerHTML = '<p style="color:var(--text-muted);font-size:0.75rem;">Loading verified company news...</p>';

    try {
        const encodedSymbol = symbol.replace('/', '-');
        const res = await fetchSafeJSON(`${API}/api/news/${encodedSymbol}?limit=6`, {}, 10000);
        if (!res.ok) {
            if (res.status === 429) {
                list.innerHTML = '<p style="color:var(--yellow);font-size:0.75rem;">⚠️ Rate limit in effect. Retrying shortly...</p>';
                if (freshEl) freshEl.textContent = 'Rate limited';
            } else {
                list.innerHTML = '<p style="color:var(--text-muted);font-size:0.75rem;">No recent company-specific announcements.</p>';
                if (freshEl) freshEl.textContent = 'Up to date';
            }
            return;
        }
        const data = res.data;

        if (!data || !data.items || data.items.length === 0) {
            list.innerHTML = '<p style="color:var(--text-muted);font-size:0.75rem;">No recent company-specific announcements.</p>';
            if (freshEl) freshEl.textContent = 'Up to date';
            return;
        }

        if (freshEl) freshEl.textContent = `${data.items.length} verified stories`;

        list.innerHTML = data.items.map(item => {
            const titleSafe = _escHtml(item.headline || item.title || '');
            const srcSafe = _escHtml(item.source || 'News');
            const ageSafe = _escHtml(item.age || 'Recent');
            const rel = item.symbol_relevance || 'COMPANY_SPECIFIC';
            
            const relBadge = rel === 'COMPANY_SPECIFIC'
                ? '<span style="font-size: 0.70rem;background:rgba(16,185,129,0.15);color:var(--green);padding:1px 5px;border-radius:4px;font-weight:700;">COMPANY</span>'
                : rel === 'SECTOR_RELATED'
                ? '<span style="font-size: 0.70rem;background:rgba(56,189,248,0.15);color:var(--cyan);padding:1px 5px;border-radius:4px;font-weight:700;">SECTOR</span>'
                : '<span style="font-size: 0.70rem;background:rgba(148,163,184,0.15);color:#94a3b8;padding:1px 5px;border-radius:4px;font-weight:700;">MACRO</span>';

            return `
            <div style="background:rgba(255,255,255,0.02);padding:0.4rem 0.6rem;border-radius:6px;border:1px solid rgba(255,255,255,0.05);display:flex;justify-content:space-between;align-items:center;gap:8px;">
                <div style="display:flex;align-items:center;gap:6px;flex:1;overflow:hidden;">
                    ${relBadge}
                    <a href="${item.url || '#'}" target="_blank" rel="noopener noreferrer" style="color:#e2e8f0;text-decoration:none;font-size:0.75rem;font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;" title="${titleSafe}">
                        ${titleSafe}
                    </a>
                </div>
                <div style="display:flex;align-items:center;gap:6px;font-size: 0.72rem;color:#64748b;white-space:nowrap;">
                    <span>${srcSafe}</span>
                    <span>•</span>
                    <span style="color:#94a3b8;">${ageSafe}</span>
                </div>
            </div>`;
        }).join('');
    } catch (err) {
        list.innerHTML = '<p style="color:var(--text-muted);font-size:0.75rem;">News feed temporarily offline.</p>';
    }
}

function drawModalChart(data, interval, meta) {



    const canvas = document.getElementById('modalChart');



    if (!canvas || data.length < 2) return;







    const ctx = canvas.getContext('2d');



    const dpr = window.devicePixelRatio || 1;



    const rect = canvas.parentElement.getBoundingClientRect();



    const W = rect.width;



    const H = 300;







    canvas.width  = W * dpr;



    canvas.height = H * dpr;



    canvas.style.width  = W + 'px';



    canvas.style.height = H + 'px';



    ctx.scale(dpr, dpr);







    const tf = interval || currentModalInterval || '5m';



    const borderColor = getComputedStyle(document.documentElement).getPropertyValue('--border-color').trim() || 'rgba(99,102,241,0.12)';



    const mutedColor  = getComputedStyle(document.documentElement).getPropertyValue('--text-muted').trim() || '#6b7094';







    // ── Layout: price pane (top 72%) + volume pane (bottom 22%) + x-axis (6%)



    const PAD = { top: 26, right: 15, bottom: 28, left: 68 };



    const VOLUME_RATIO = 0.22;



    const totalInner = H - PAD.top - PAD.bottom;



    const volH  = totalInner * VOLUME_RATIO;



    const priceH = totalInner - volH - 4; // 4px gap



    const chartW = W - PAD.left - PAD.right;







    const priceTop = PAD.top;



    const volTop   = PAD.top + priceH + 4;







    // Price range



    const highs = data.map(d => d.high);



    const lows  = data.map(d => d.low);



    const ema20V = data.map(d => d.ema_20).filter(Boolean);



    const ema50V = data.map(d => d.ema_50).filter(Boolean);



    const allV = [...highs, ...lows, ...ema20V, ...ema50V].filter(v => v != null && isFinite(v));



    const minV  = Math.min(...allV) * 0.9994;



    const maxV  = Math.max(...allV) * 1.0006;



    const rangeV = maxV - minV || 1;







    // Volume range



    const vols   = data.map(d => d.volume || 0);



    const maxVol = Math.max(...vols, 1);







    const candleSlotW = chartW / data.length;



    const candleBodyW = Math.max(1, candleSlotW * 0.65);







    const toX    = (i) => PAD.left + i * candleSlotW + candleSlotW / 2;



    const toY    = (v) => priceTop + (1 - (v - minV) / rangeV) * priceH;



    const toVolY = (v) => volTop + (1 - v / maxVol) * volH;







    ctx.clearRect(0, 0, W, H);







    // ── Header bar: timeframe label + date range



    const first = data[0], last = data[data.length - 1];



    const fmtDate = (ts) => {



        const d = new Date(ts);



        if (tf === '1d') return d.toLocaleDateString('en-IN', { day: '2-digit', month: 'short', year: '2-digit' });



        return d.toLocaleDateString('en-IN', { day: '2-digit', month: 'short' }) + ' '



             + d.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: false });



    };



    ctx.font = 'bold 10px JetBrains Mono, monospace';



    ctx.fillStyle = 'rgba(99,102,241,0.9)';



    ctx.textAlign = 'left';



    ctx.fillText(`${tf.toUpperCase()}  •  ${data.length} candles`, PAD.left, 16);



    ctx.fillStyle = mutedColor;



    ctx.font = '9px JetBrains Mono, monospace';



    ctx.textAlign = 'right';



    if (first.timestamp && last.timestamp) {



        ctx.fillText(`${fmtDate(first.timestamp)} → ${fmtDate(last.timestamp)}`, W - PAD.right, 16);



    }







    // ── Price grid lines + Y-axis labels



    ctx.font = '10px JetBrains Mono, monospace';



    ctx.textAlign = 'right';



    for (let i = 0; i <= 4; i++) {



        const y = priceTop + (i / 4) * priceH;



        ctx.strokeStyle = borderColor;



        ctx.lineWidth = 0.5;



        ctx.beginPath(); ctx.moveTo(PAD.left, y); ctx.lineTo(W - PAD.right, y); ctx.stroke();



        const labelVal = maxV - (i / 4) * rangeV;



        ctx.fillStyle = mutedColor;



        ctx.fillText(labelVal.toLocaleString('en-IN', { maximumFractionDigits: 0 }), PAD.left - 6, y + 3);



    }







    // ── Volume bars



    data.forEach((d, i) => {



        const x   = toX(i);



        const isBull = (d.close ?? 0) >= (d.open ?? d.close ?? 0);



        ctx.fillStyle = isBull ? 'rgba(34,197,94,0.35)' : 'rgba(239,68,68,0.35)';



        const vBarH = Math.max(1, (d.volume || 0) / maxVol * volH);



        ctx.fillRect(x - candleBodyW / 2, volTop + volH - vBarH, candleBodyW, vBarH);



    });







    // Volume label



    ctx.fillStyle = mutedColor;



    ctx.font = '8px JetBrains Mono, monospace';



    ctx.textAlign = 'left';



    ctx.fillText('VOL', PAD.left - 62, volTop + 8);







    // ── Candlestick bodies and wicks



    data.forEach((d, i) => {



        const x     = toX(i);



        const open  = d.open  ?? d.close;



        const close = d.close;



        const high  = d.high  ?? Math.max(open, close);



        const low   = d.low   ?? Math.min(open, close);







        const isBull    = close >= open;



        const bodyColor = isBull ? '#22c55e' : '#ef4444';



        const wickColor = isBull ? 'rgba(34,197,94,0.7)' : 'rgba(239,68,68,0.7)';







        const bodyTop    = toY(Math.max(open, close));



        const bodyBottom = toY(Math.min(open, close));



        const bodyHeight = Math.max(1, bodyBottom - bodyTop);







        ctx.strokeStyle = wickColor;



        ctx.lineWidth = Math.max(1, candleSlotW * 0.12);



        ctx.beginPath(); ctx.moveTo(x, toY(high)); ctx.lineTo(x, toY(low)); ctx.stroke();







        ctx.fillStyle = bodyColor;



        ctx.fillRect(x - candleBodyW / 2, bodyTop, candleBodyW, bodyHeight);







        // Signal markers — support both old (BUY/SELL) and new (LONG/SHORT) classes



        const sig = d.signal || '';



        if (sig === 'LONG' || sig === 'BUY') {



            ctx.fillStyle = '#22c55e';



            ctx.font = `bold ${Math.min(11, Math.max(6, candleSlotW))}px sans-serif`;



            ctx.textAlign = 'center';



            ctx.fillText('▲', x, toY(low) + 13);



        } else if (sig === 'SHORT' || sig === 'SELL') {



            ctx.fillStyle = '#ef4444';



            ctx.font = `bold ${Math.min(11, Math.max(6, candleSlotW))}px sans-serif`;



            ctx.textAlign = 'center';



            ctx.fillText('▼', x, toY(high) - 5);



        }



    });







    // Reset



    ctx.font = '10px JetBrains Mono, monospace';



    ctx.textAlign = 'right';







    // ── EMA overlays



    const drawEmaLine = (color, vals) => {



        const mapped = data.map((d, i) => ({ i, v: vals[i] })).filter(p => p.v != null && isFinite(p.v));



        if (mapped.length < 5) return;



        ctx.beginPath();



        ctx.moveTo(toX(mapped[0].i), toY(mapped[0].v));



        mapped.slice(1).forEach(p => ctx.lineTo(toX(p.i), toY(p.v)));



        ctx.strokeStyle = color;



        ctx.lineWidth = 1.2;



        ctx.lineJoin = 'round';



        ctx.setLineDash([]);



        ctx.stroke();



    };



    drawEmaLine('rgba(34,211,238,0.8)',  data.map(d => d.ema_20));



    drawEmaLine('rgba(249,115,22,0.8)',  data.map(d => d.ema_50));







    // ── X-axis time labels (every ~6 labels across chart)



    ctx.fillStyle = mutedColor;



    ctx.font = '9px JetBrains Mono, monospace';



    ctx.textAlign = 'center';



    const labelEvery = Math.max(1, Math.floor(data.length / 6));



    data.forEach((d, i) => {



        if (i % labelEvery === 0 && d.timestamp) {



            const t = new Date(d.timestamp);



            const lbl = tf === '1d'



                ? t.toLocaleDateString('en-IN', { day: '2-digit', month: 'short' })



                : t.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: false });



            ctx.fillText(lbl, toX(i), H - 6);



        }



    });







    // ── "Live · yfinance" badge bottom-right



    ctx.font = '8px JetBrains Mono, monospace';



    ctx.textAlign = 'right';



    ctx.fillStyle = 'rgba(99,102,241,0.5)';



        if (meta && (meta.is_stale || meta.market_state !== 'OPEN')) {
        ctx.fillStyle = 'rgba(245,158,11,0.7)';
        ctx.fillText('Last session · yfinance', W - PAD.right, H - 6);
    } else {
        ctx.fillStyle = 'rgba(99,102,241,0.5)';
        ctx.fillText('Live · yfinance', W - PAD.right, H - 6);
    }



}







function renderModalInfo(data, symbol, interval, meta) {
    const sessionBadgeEl = document.getElementById('modalSessionBadge');
    if (sessionBadgeEl) {
        const isStale = Boolean(meta?.is_stale);
        const state = meta?.market_state || 'UNKNOWN';
        const asOfStr = meta?.as_of || (data[data.length - 1] && data[data.length - 1].timestamp);
        const asOfDate = asOfStr ? new Date(asOfStr) : new Date();

        const src = (meta?.source || meta?.data_source || '').toUpperCase();
        const isRt = Boolean(meta?.is_realtime);
        const reason = (meta?.status_reason || '').toUpperCase();
        const hasExchangeTs = Boolean(meta?.data_timestamp);

        if (isStale || state !== 'OPEN') {
            const dayStr = asOfDate.toLocaleDateString('en-IN', { weekday: 'short', day: '2-digit', month: 'short' });
            const timeStr = asOfDate.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: false });
            sessionBadgeEl.innerHTML = `⏱ Last session · ${dayStr} ${timeStr}`;
            sessionBadgeEl.style.display = 'inline-flex';
            sessionBadgeEl.style.color = 'var(--yellow)';
            sessionBadgeEl.style.background = 'rgba(245,158,11,0.15)';
            sessionBadgeEl.style.border = '1px solid rgba(245,158,11,0.3)';
            sessionBadgeEl.title = `Data timestamp: ${asOfDate.toLocaleString('en-IN')} (Market ${state})`;
        } else if (reason === 'TIMESTAMP_UNKNOWN_FAIL_CLOSED' && src !== 'DELAYED_YFINANCE' && src !== 'YFINANCE') {
            sessionBadgeEl.innerHTML = `⚪ Unknown Timestamp`;
            sessionBadgeEl.style.display = 'inline-flex';
            sessionBadgeEl.style.color = '#94a3b8';
            sessionBadgeEl.style.background = 'rgba(148,163,184,0.15)';
            sessionBadgeEl.style.border = '1px solid rgba(148,163,184,0.3)';
            sessionBadgeEl.title = 'Exchange timestamp unknown · Fail-closed mode (New trades halted)';
        } else if (src === 'DELAYED_YFINANCE' || src === 'YFINANCE') {
            const timeStr = hasExchangeTs ? asOfDate.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: false }) : 'Unverified TS';
            sessionBadgeEl.innerHTML = `🟡 15m Delayed · ${timeStr}`;
            sessionBadgeEl.style.display = 'inline-flex';
            sessionBadgeEl.style.color = '#f59e0b';
            sessionBadgeEl.style.background = 'rgba(245,158,11,0.15)';
            sessionBadgeEl.style.border = '1px solid rgba(245,158,11,0.3)';
            sessionBadgeEl.title = hasExchangeTs ? 'Exchange quote delayed ~15m (yFinance fallback) · Intraday trading disabled' : 'Exchange quote delayed ~15m (Unverified exchange timestamp) · Intraday trading disabled';
        } else if (src === 'STALE_CACHE') {
            sessionBadgeEl.innerHTML = `🟠 Stale Cache`;
            sessionBadgeEl.style.display = 'inline-flex';
            sessionBadgeEl.style.color = '#ef4444';
            sessionBadgeEl.style.background = 'rgba(239,68,68,0.15)';
            sessionBadgeEl.style.border = '1px solid rgba(239,68,68,0.3)';
            sessionBadgeEl.title = 'Cache expired · Reconnecting to exchange';
        } else if (!hasExchangeTs || (!isRt && !symbol.includes('/'))) {
            sessionBadgeEl.innerHTML = `⚪ Timestamp Unverified`;
            sessionBadgeEl.style.display = 'inline-flex';
            sessionBadgeEl.style.color = '#94a3b8';
            sessionBadgeEl.style.background = 'rgba(148,163,184,0.15)';
            sessionBadgeEl.style.border = '1px solid rgba(148,163,184,0.3)';
            sessionBadgeEl.title = 'Exchange timestamp missing or unverified · Fail-closed mode (New trades halted)';
        } else {
            const timeStr = asOfDate.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
            sessionBadgeEl.innerHTML = `🟢 Live NSE · ${timeStr}`;
            sessionBadgeEl.style.display = 'inline-flex';
            sessionBadgeEl.style.color = 'var(--green)';
            sessionBadgeEl.style.background = 'rgba(16,185,129,0.15)';
            sessionBadgeEl.style.border = '1px solid rgba(16,185,129,0.3)';
            sessionBadgeEl.title = 'Verified sub-second live exchange feed';
        }
    }
    const last = data[data.length - 1];
    const sig = allSignals.find(s => s.symbol === symbol);
    const isCrypto = symbol.includes('/');
    const curr = isCrypto ? '$' : '₹';
    const tf = interval || currentModalInterval || '5m';

    const sigVal   = sig?.signal || last.signal || 'HOLD';
    const sigDir   = sig?.direction || sigVal;
    const entryVal = sig?.entry ?? last.close;
    const slVal    = sig?.stop_loss;
    const tpVal    = sig?.target;
    const curClose = Number(last.close || 0);

    // Determine trade lifecycle status (active vs target hit vs stopped out)
    const status = sig?.signal_status || (
        sigVal === 'LONG' && tpVal && curClose >= tpVal ? 'TARGET_HIT' :
        sigVal === 'SHORT' && tpVal && curClose <= tpVal ? 'TARGET_HIT' :
        sigVal === 'LONG' && slVal && curClose <= slVal ? 'STOPPED_OUT' :
        sigVal === 'SHORT' && slVal && curClose >= slVal ? 'STOPPED_OUT' :
        sig?.stale ? 'STALE' : 'ACTIVE'
    );

    const isTargetHit = status === 'TARGET_HIT';
    const isStoppedOut = status === 'STOPPED_OUT';
    const displaySig = (isTargetHit || isStoppedOut) ? 'HOLD' : sigVal;

    let statusBadge = '';
    if (isTargetHit) {
        statusBadge = '<span style="font-size: 0.70rem;font-weight:700;color:var(--green);padding:1px 6px;border-radius:8px;background:rgba(16,185,129,0.15);margin-left:4px;">✓ TARGET HIT</span>';
    } else if (isStoppedOut) {
        statusBadge = '<span style="font-size: 0.70rem;font-weight:700;color:var(--red);padding:1px 6px;border-radius:8px;background:rgba(239,68,68,0.15);margin-left:4px;">✕ STOPPED OUT</span>';
    } else if (status === 'STALE') {
        statusBadge = '<span style="font-size: 0.70rem;font-weight:700;color:var(--yellow);padding:1px 6px;border-radius:8px;background:rgba(245,158,11,0.15);margin-left:4px;">⏱ STALE</span>';
    }

    const sigColor = ['LONG','BUY'].includes(displaySig)   ? 'var(--green)'
                   : ['SHORT','SELL'].includes(displaySig) ? 'var(--red)'
                   : displaySig === 'SKIP' ? 'var(--text-muted)'
                   : 'var(--cyan)';

    // MACD color
    const macdHist = last.macd_hist;
    const macdColor = macdHist > 0 ? 'var(--green)' : macdHist < 0 ? 'var(--red)' : 'var(--text-muted)';
    const macdIcon  = macdHist > 0 ? '▲' : macdHist < 0 ? '▼' : '—';

    // RSI color
    const rsiVal = last.rsi;
    const rsiColor = rsiVal < 30 ? 'var(--green)' : rsiVal > 70 ? 'var(--yellow)' : 'var(--text-secondary)';
    const rsiLabel = rsiVal != null ? `${rsiVal.toFixed(1)}${rsiVal > 70 ? ' (OB)' : rsiVal < 30 ? ' (OS)' : ''}` : '—';

    // Multi-timeframe trend separation: Local TF vs Daily Macro
    const localTrend = sig?.local_trend || (last.ema_20 && last.ema_50 ? (last.ema_20 >= last.ema_50 ? 'BULLISH' : 'BEARISH') : 'NEUTRAL');
    const macroTrend = (sig?.trend || '—').replace('TrendDirection.', '');
    const localColor = localTrend === 'BULLISH' ? 'var(--green)' : localTrend === 'BEARISH' ? 'var(--red)' : 'var(--text-muted)';
    const macroColor = macroTrend === 'BULLISH' ? 'var(--green)' : macroTrend === 'BEARISH' ? 'var(--red)' : 'var(--text-muted)';
    const isMacroConflict = (localTrend === 'BULLISH' && macroTrend === 'BEARISH') || (localTrend === 'BEARISH' && macroTrend === 'BULLISH');
    const macroConflictChip = isMacroConflict ? '<span style="font-size: 0.70rem;font-weight:700;color:var(--yellow);margin-left:4px;" title="Macro conflict: local timeframe trend opposes daily macro">⚠️ CONFLICT</span>' : '';

    // Stale check & human age string
    const isSignalStale = Boolean(sig?.stale || sig?.actionable === false || meta?.is_stale);
    const staleMin = sig?.signal_age_minutes ?? sig?.stale_minutes ?? (meta?.bar_age_seconds ? meta.bar_age_seconds / 60 : null);
    let ageHuman = '';
    if (staleMin != null && !isNaN(staleMin)) {
        const m = Math.floor(staleMin);
        if (m < 60) ageHuman = `${m}m`;
        else {
            const h = Math.floor(m / 60);
            const remM = m % 60;
            if (h < 24) ageHuman = remM > 0 ? `${h}h ${remM}m` : `${h}h`;
            else {
                const d = Math.floor(h / 24);
                const remH = h % 24;
                ageHuman = remH > 0 ? `${d}d ${remH}h` : `${d}d`;
            }
        }
    }

    // Limit entry distance calculation and warning chip
    const entryDist = sig?.entry_distance_pct != null
        ? sig.entry_distance_pct
        : (entryVal > 0 ? ((curClose - entryVal) / entryVal * 100) : 0);
    const isEntryCrossed = Boolean(
        sig?.entry_crossed ||
        sig?.chase_risk ||
        (['LONG', 'BUY'].includes(sigDir) && entryDist > 0.25) ||
        (['SHORT', 'SELL'].includes(sigDir) && entryDist < -0.25)
    );
    const entryWarningChip = isEntryCrossed ? `
        <span style="display:inline-block;font-size: 0.70rem;font-weight:600;color:var(--yellow);background:rgba(245,158,11,0.15);border:1px solid rgba(245,158,11,0.3);padding:1px 6px;border-radius:4px;margin-top:3px;" title="Limit entry already crossed; chasing risk.">
            Price moved ${entryDist >= 0 ? '+' : ''}${entryDist.toFixed(2)}% past entry
        </span>` : '';

    // Confluence score and conflict penalty chips
    const confScore = sig?.confluence_score ?? sig?.confidence;
    const confPenalties = sig?.confluence_penalties || [];
    let confChipsHTML = '';
    if (confPenalties.length > 0) {
        confChipsHTML = `<div style="display:flex;flex-wrap:wrap;gap:3px;margin-top:3px;">` +
            confPenalties.map(p => `<span style="font-size: 0.70rem;background:rgba(239,68,68,0.15);color:var(--red);border-radius:3px;padding:1px 4px;font-family:var(--font-mono);" title="Conflict penalty">${p}</span>`).join('') +
            `</div>`;
    }

    // Entry / SL / Target Trade Section
    const hasSignal = ['LONG', 'SHORT', 'BUY', 'SELL'].includes(sigDir);
    let tradeSectionHTML = '';
    if (hasSignal && (slVal || tpVal)) {
        if (!isSignalStale && isTargetHit) {
            const gainPct = entryVal > 0 && tpVal ? Math.abs((tpVal - entryVal) / entryVal * 100).toFixed(2) : '0';
            tradeSectionHTML = `
                <div class="info-item" style="grid-column:1/-1;border-top:1px solid var(--border-color);padding-top:0.55rem;margin-top:0.1rem;">
                    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.3rem;">
                        <span style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;letter-spacing:0.05em;">Previous Completed Trade</span>
                        <span style="font-size: 0.72rem;color:var(--green);font-weight:700;">✓ Target Achieved (+${gainPct}%)</span>
                    </div>
                    <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:0.5rem;text-align:center;">
                        <div>
                            <div style="font-size: 0.70rem;color:var(--text-muted);text-transform:uppercase;">Entry</div>
                            <div style="font-size:0.88rem;font-weight:700;font-family:var(--font-mono);color:var(--text-primary);">${curr}${(entryVal||0).toFixed(2)}</div>
                        </div>
                        <div>
                            <div style="font-size: 0.70rem;color:var(--text-muted);text-transform:uppercase;">Stop Loss</div>
                            <div style="font-size:0.88rem;font-weight:700;font-family:var(--font-mono);color:var(--red);">${slVal ? curr + slVal.toFixed(2) : '—'}</div>
                        </div>
                        <div>
                            <div style="font-size: 0.70rem;color:var(--text-muted);text-transform:uppercase;">Target Hit</div>
                            <div style="font-size:0.88rem;font-weight:700;font-family:var(--font-mono);color:var(--green);">${tpVal ? curr + tpVal.toFixed(2) : '—'}</div>
                        </div>
                    </div>
                </div>`;
        } else {
            const staleBanner = isSignalStale ? `
                <div style="grid-column:1/-1;background:rgba(245,158,11,0.12);border:1px solid rgba(245,158,11,0.3);color:var(--yellow);padding:5px 8px;border-radius:6px;font-size: 0.72rem;font-weight:600;margin-bottom:0.4rem;text-align:center;">
                    Last session levels · not actionable ${ageHuman ? `(data ${ageHuman} old)` : ''}
                </div>` : '';
            const dimStyle = isSignalStale ? 'opacity:0.6;' : '';
            tradeSectionHTML = `
                <div class="info-item" style="grid-column:1/-1;border-top:1px solid var(--border-color);padding-top:0.6rem;margin-top:0.1rem;display:grid;grid-template-columns:1fr 1fr 1fr;gap:0.5rem;${dimStyle}">
                    ${staleBanner}
                    <div style="text-align:center">
                        <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;letter-spacing:0.06em;">Entry</div>
                        <div style="font-size:0.92rem;font-weight:700;font-family:var(--font-mono);color:var(--text-primary);">${curr}${(entryVal||0).toFixed(2)}</div>
                    </div>
                    <div style="text-align:center">
                        <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;letter-spacing:0.06em;">Stop Loss</div>
                        <div style="font-size:0.92rem;font-weight:700;font-family:var(--font-mono);color:var(--red);">${slVal ? curr + slVal.toFixed(2) : '—'}</div>
                    </div>
                    <div style="text-align:center">
                        <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;letter-spacing:0.06em;">Target</div>
                        <div style="font-size:0.92rem;font-weight:700;font-family:var(--font-mono);color:var(--green);">${tpVal ? curr + tpVal.toFixed(2) : '—'}</div>
                    </div>
                </div>`;
        }
    }

    const sigDimStyle = isSignalStale ? 'opacity:0.6;' : '';
    const signalDisplayHTML = `
        <div style="${sigDimStyle}">
            <span style="color:${sigColor}">${displaySig}</span> ${statusBadge}
            ${entryWarningChip}
        </div>`;

    const confluenceDisplayHTML = `
        <div>
            <span>${confScore != null ? `${confScore}/100` : '—'}</span>
            ${confChipsHTML}
        </div>`;

    const items = [
        { label: 'Close',       value: `${curr}${Number(last.close).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` },
        { label: 'RSI (14)',    value: rsiLabel, color: rsiColor },
        { label: 'MACD Hist',   value: macdHist != null ? `${macdIcon} ${Math.abs(macdHist).toFixed(4)}` : '—', color: macdColor },
        { label: 'Signal',      value: signalDisplayHTML, rawHtml: true },
        { label: 'Confluence',  value: confluenceDisplayHTML, rawHtml: true },
        { label: 'Regime',      value: sig?.regime || '—' },
        { label: `${tf.toUpperCase()} Trend`, value: localTrend, color: localColor },
        { label: 'Daily Macro', value: macroTrend + macroConflictChip, color: macroColor, rawHtml: true },
        { label: 'EMA 20',      value: last.ema_20 ? `${curr}${last.ema_20.toFixed(2)}` : '—' },
        { label: 'EMA 50',      value: last.ema_50 ? `${curr}${last.ema_50.toFixed(2)}` : '—' },
        { label: 'VWAP',        value: last.vwap   ? `${curr}${last.vwap.toFixed(2)}` : '—' },
    ];

    if (sig?.quality_score != null) {
        items.push({ 
            label: 'Quality', 
            value: `${sig.quality_score} ${sig.quality_grade || ''}`,
            color: sig.quality_grade === 'A' ? 'var(--green)' : sig.quality_grade === 'D' ? 'var(--red)' : null 
        });
    }

    const grid = document.getElementById('modalInfoGrid');
    if (grid) {
        grid.innerHTML = items.map(item => `
            <div class="info-item">
                <span class="info-label">${item.label}</span>
                <span class="info-value" ${item.color && !item.rawHtml ? `style="color:${item.color}"` : ''}>${item.value}</span>
            </div>
        `).join('') + tradeSectionHTML;
    }
}


function updateDynamicMarketStatus() {



    const el = document.getElementById('marketStatus');
    const shoonyaBtn = document.getElementById('btnShoonyaFeed');

    if (!el) return;

    const nseEnabled = (typeof isFocusMarketEnabled === 'function') ? isFocusMarketEnabled('nse') : true;
    if (!nseEnabled) {
        el.style.display = 'none';
        if (shoonyaBtn) shoonyaBtn.style.display = 'none';
        const eeTextOff = document.getElementById('eeMarketStateText');
        const eePillOff = document.getElementById('eeLiveStatusPill');
        if (eeTextOff && eePillOff) {
            eeTextOff.textContent = 'NSE OFF · ADMIN';
            eePillOff.className = 'ee-telemetry-pill';
        }
        return;
    }



    const t = _getIstDate();
    const jsDay = new Date(Date.UTC(t.year, t.month - 1, t.day)).getUTCDay();
    const mins = t.hour * 60 + t.minute;

    // Special scheduled sessions (e.g. Diwali Muhurat Trading on Sunday 8 Nov 2026: 14:20 to 15:30 IST)
    const isMuhuratDay = (t.year === 2026 && t.month === 11 && t.day === 8);
    const isMuhuratOpen = isMuhuratDay && (mins >= 14 * 60 + 20 && mins <= 15 * 60 + 30);
    const isMuhuratPre = isMuhuratDay && (mins >= 14 * 60 + 5 && mins < 14 * 60 + 20);

    const isWeekend = !isMuhuratDay && (jsDay === 0 || jsDay === 6);
    const isPreMarket = isMuhuratPre || (!isWeekend && (mins >= 9 * 60 && mins < 9 * 60 + 15));
    const isOpen = isMuhuratOpen || (!isWeekend && (mins >= 9 * 60 + 15 && mins <= 15 * 60 + 30));

    const isLiveFeed = Boolean(
        _currentFeedStatus && (
            _currentFeedStatus.state === 'LIVE' ||
            _currentFeedStatus.quote_state === 'LIVE' ||
            _currentFeedStatus.source === 'LIVE_TV' ||
            _currentFeedStatus.source === 'LIVE_NSE' ||
            _currentFeedStatus.source === 'SHOONYA' ||
            _currentFeedStatus.source === 'SHOONYA_LIVE' ||
            _currentFeedStatus.source === 'TRADINGVIEW_LIVE' ||
            String(_currentFeedStatus.source || '').toUpperCase().includes('SHOONYA') ||
            String(_currentFeedStatus.source || '').toUpperCase().includes('TRADINGVIEW') ||
            _currentFeedStatus.data_delay_minutes === 0
        )
    );

    if (isOpen) {
        el.style.display = '';
        if (shoonyaBtn) shoonyaBtn.style.display = '';
        if (isMuhuratOpen) {
            el.innerHTML = '<span class="status-dot live" style="background:#10b981;box-shadow:0 0 8px #10b981;"></span><span style="color:#10b981;font-weight:700;letter-spacing:0.04em;">NSE OPEN · MUHURAT TRADING</span>';
            el.title = 'Diwali Muhurat Trading Session Active (14:20 - 15:30 IST) · Samvat 2083';
        } else if (_wsConnected) {
            if (isLiveFeed) {
                el.innerHTML = '<span class="status-dot live" style="background:#10b981;box-shadow:0 0 8px #10b981;"></span><span style="color:#10b981;font-weight:700;letter-spacing:0.04em;">NSE OPEN · LIVE</span>';
                el.title = 'NSE Indian Market Open (09:15 - 15:30 IST) | Real-time live quotes active. WebSocket connected.';
            } else {
                el.innerHTML = '<span class="status-dot live" style="background:#10b981;"></span><span style="color:#10b981;font-weight:700;letter-spacing:0.04em;">NSE OPEN · 15m DELAYED</span>';
                el.title = 'NSE Indian Market Open (09:15 - 15:30 IST) | Quotes delayed ~15m per exchange compliance on zero-cost public feed. WebSocket active.';
            }
        } else {
            el.innerHTML = '<span class="status-dot" style="background:#f59e0b;box-shadow:0 0 6px rgba(245,158,11,0.6);"></span><span style="color:#f59e0b;font-weight:700;letter-spacing:0.04em;">NSE OPEN · SYNCING</span>';
            el.title = 'Indian Market Open (09:15 - 15:30 IST) | Reconnecting to live feed';
        }
    } else if (isPreMarket) {
        el.style.display = '';
        if (shoonyaBtn) shoonyaBtn.style.display = '';
        el.innerHTML = '<span class="status-dot" style="background:#eab308;"></span><span style="color:#eab308;font-weight:700;letter-spacing:0.04em;">NSE PRE-OPEN</span>';
        el.title = isMuhuratPre ? 'Diwali Muhurat Pre-open Session (14:05 - 14:20 IST)' : 'Pre-market session active (09:00 - 09:15 IST)';
    } else {
        el.innerHTML = '<span class="status-dot" style="background:#ef4444;"></span><span style="color:#94a3b8;font-weight:600;letter-spacing:0.04em;">NSE CLOSED</span>';
        el.title = `Market closed. Next session: ${typeof _nextNseOpenLabel === 'function' ? _nextNseOpenLabel() : '09:15 AM IST'}`;
        el.style.display = 'none';
        if (shoonyaBtn) shoonyaBtn.style.display = 'none';
    }

    // Update Edge Radar market state badge (F13)
    const eeText = document.getElementById('eeMarketStateText');
    const eePill = document.getElementById('eeLiveStatusPill');
    if (eeText && eePill) {
        if (isOpen) {
            eeText.textContent = isMuhuratOpen ? 'NSE OPEN · MUHURAT TRADING' : (isLiveFeed ? 'NSE OPEN · LIVE' : 'NSE OPEN · 15m Delayed');
            eePill.className = 'ee-telemetry-pill live';
        } else if (isPreMarket) {
            eeText.textContent = 'NSE PRE-OPEN';
            eePill.className = 'ee-telemetry-pill';
        } else if (isWeekend) {
            eeText.textContent = 'NSE CLOSED · WEEKEND';
            eePill.className = 'ee-telemetry-pill';
        } else {
            eeText.textContent = 'NSE CLOSED · OFF-HOURS';
            eePill.className = 'ee-telemetry-pill';
        }
    }



}







function startClock() {



    const update = () => {



        const now = new Date();



        const timeStr = now.toLocaleTimeString('en-IN', {



            timeZone: 'Asia/Kolkata',



            hour: '2-digit',



            minute: '2-digit',



            second: '2-digit',



            hour12: true,



        });



        const clockEl = document.getElementById('clock');



        if (clockEl) {



            clockEl.textContent = `${timeStr} IST`;



        }



        updateDynamicMarketStatus();



    };



    update();



    setInterval(update, 1000);



}











// ── Market Tab (Screener + Sectors) ─────────────────────







let screenerData = { gainers: [], losers: [] };



let currentScreenerMode = 'gainers';







async function loadMarket() {



    const loadSectors = async () => {



        try {



            const sectorRes = await fetchWithTimeout(`${API}/api/sectors`, {}, 20000);



            const sectors = await parseJsonResponse(sectorRes);



            renderSectorHeatmap(sectors.sectors || []);



        } catch (err) {



            console.warn('Sector heatmap load error:', err);



            const grid = document.getElementById('sectorGrid');



            if (grid) grid.innerHTML = '<p style="color:var(--text-muted);padding:2rem;text-align:center;">Sector data unavailable</p>';



        }



    };







        const loadScreenerData = async () => {
        try {
            const [gainersRes, losersRes] = await Promise.allSettled([
                fetchWithTimeout(`${API}/api/screener/gainers`, {}, 40000),
                fetchWithTimeout(`${API}/api/screener/losers`, {}, 40000),
            ]);

            if (gainersRes.status === 'fulfilled' && gainersRes.value.ok) {
                const gainers = await parseJsonResponse(gainersRes.value);
                screenerData.gainers = gainers.data || [];
            }
            if (losersRes.status === 'fulfilled' && losersRes.value.ok) {
                const losers = await parseJsonResponse(losersRes.value);
                screenerData.losers = losers.data || [];
            }

            if (screenerData.gainers.length || screenerData.losers.length) {
                renderScreener(screenerData[currentScreenerMode]);
                const screenerUpd = document.getElementById('screenerUpdatedTime');
                if (screenerUpd) {
                    const now = new Date();
                    screenerUpd.textContent = `Updated ${now.toLocaleTimeString([], {hour: '2-digit', minute:'2-digit'})}`;
                }
            } else {
                const tbody = document.getElementById('screenerBody');
                if (tbody) {
                    tbody.innerHTML = '<tr><td colspan="5" class="empty-row" style="color:var(--text-muted)">⚠️ Screener data unavailable — <a href="#" onclick="loadMarket();return false;" style="color:var(--cyan);text-decoration:underline;cursor:pointer;">Retry</a></td></tr>';
                }
            }
        } catch (err) {
            console.error('Screener load error:', err);
            const tbody = document.getElementById('screenerBody');
            if (tbody) {
                tbody.innerHTML = '<tr><td colspan="5" class="empty-row" style="color:var(--text-muted)">⚠️ Screener data unavailable — <a href="#" onclick="loadMarket();return false;" style="color:var(--cyan);text-decoration:underline;cursor:pointer;">Retry</a></td></tr>';
            }
        }
    };







    const loadContextEvents = async () => {



        try {



            const res = await fetchWithTimeout(`${API}/api/context/events`, {}, 20000);



            if (!res.ok) return;



            const payload = await parseJsonResponse(res);



            renderContextEventsAccordion(payload.events || []);



        } catch (err) {



            console.warn('Context events load error:', err);



            renderContextEventsAccordion([]);



        }



    };







    // Load both datasets independently so one slow API never blocks the other.



    await Promise.allSettled([loadSectors(), loadScreenerData(), loadContextEvents()]);



}







function renderContextEventsAccordion(events) {



    const wrap = document.getElementById('contextEventsAccordion');



    if (!wrap) return;







    if (!events || events.length === 0) {



        wrap.innerHTML = '<div style="color:var(--text-muted);font-size:0.78rem;">No high-impact events in next 7 days.</div>';



        return;



    }







    wrap.innerHTML = events.slice(0, 12).map((evt, idx) => {



        const impact = String(evt.impact || 'LOW').toUpperCase();



        const impactColor = impact === 'HIGH' ? '#ef4444' : impact === 'MEDIUM' ? '#f59e0b' : '#9ca3af';



        const dt = evt.date ? new Date(evt.date).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short' }) : 'TBD';



        const name = evt.event_name || 'Event';



        const mkts = evt.relevant_markets || 'GLOBAL';



        const days = Number(evt.days_away ?? 99);



        return `



            <details ${idx === 0 ? 'open' : ''} style="border:1px solid var(--border-color);border-radius:8px;padding:0.5rem 0.6rem;background:rgba(255,255,255,0.02);">



                <summary style="cursor:pointer;display:flex;justify-content:space-between;align-items:center;list-style:none;">



                    <span style="font-size:0.8rem;color:var(--text-primary);font-weight:600;">${name}</span>



                    <span style="font-size: 0.72rem;color:${impactColor};font-weight:700;">${impact}</span>



                </summary>



                <div style="margin-top:0.45rem;font-size:0.74rem;color:var(--text-muted);line-height:1.45;">



                    <div>${dt}</div>



                    <div>Affected: ${mkts}</div>



                    <div>${days >= 0 ? `${days} day(s) away` : ''}</div>



                </div>



            </details>



        `;



    }).join('');



}







function showScreener(mode) {



    currentScreenerMode = mode;



    const gBtn = document.getElementById('gainersBtn');



    const lBtn = document.getElementById('losersBtn');



    const pill = document.getElementById('screenerPill');







    gBtn.classList.toggle('active', mode === 'gainers');



    lBtn.classList.toggle('active', mode === 'losers');



    lBtn.classList.toggle('loser', mode === 'losers');







    const data = screenerData[mode] || [];



    renderScreener(data);







    if (mode === 'gainers') {



        const count = data.length;



        pill.style.color = 'var(--green)';



        pill.textContent = `● ${count} stocks up`;



    } else {



        const count = data.length;



        pill.style.color = 'var(--red)';



        pill.textContent = `● ${count} stocks down`;



    }



}









let screenerSortCol = null;
let screenerSortAsc = false;

function sortScreener(col) {
    if (screenerSortCol === col) {
        screenerSortAsc = !screenerSortAsc;
    } else {
        screenerSortCol = col;
        screenerSortAsc = (col === 'symbol');
    }
    const data = screenerData[currentScreenerMode] || [];
    data.sort((a, b) => {
        let va = a[col] ?? 0;
        let vb = b[col] ?? 0;
        if (typeof va === 'string') va = va.toLowerCase();
        if (typeof vb === 'string') vb = vb.toLowerCase();
        if (va < vb) return screenerSortAsc ? -1 : 1;
        if (va > vb) return screenerSortAsc ? 1 : -1;
        return 0;
    });
    renderScreener(data);
}

async function refreshScreener(force = false) {
    const icon = document.getElementById('screenerRefreshIcon');
    const btn = document.getElementById('screenerRefreshBtn');
    if (icon) icon.style.animation = 'spin 1s linear infinite';
    if (btn) btn.disabled = true;

    try {
        const [gainersRes, losersRes] = await Promise.all([
            fetchWithTimeout(`${API}/api/screener/gainers${force ? '?refresh=1' : ''}`, {}, 20000),
            fetchWithTimeout(`${API}/api/screener/losers${force ? '?refresh=1' : ''}`, {}, 20000),
        ]);

        const gainers = await parseJsonResponse(gainersRes);
        const losers = await parseJsonResponse(losersRes);

        screenerData.gainers = gainers.data || [];
        screenerData.losers = losers.data || [];

        renderScreener(screenerData[currentScreenerMode]);

        const upd = document.getElementById('screenerUpdatedTime');
        if (upd) {
            const now = new Date();
            upd.textContent = `Updated ${now.toLocaleTimeString([], {hour: '2-digit', minute:'2-digit'})}`;
        }
    } catch (err) {
        console.error('Error refreshing screener:', err);
    } finally {
        if (icon) icon.style.animation = '';
        if (btn) btn.disabled = false;
    }
}

function filterScreener() {



    const q = document.getElementById('screenerSearch').value.toLowerCase();



    const data = screenerData[currentScreenerMode] || [];



    const filtered = data.filter(s =>



        s.symbol.toLowerCase().includes(q) || (s.company || '').toLowerCase().includes(q)



    );



    renderScreener(filtered);



}







function renderScreener(stocks) {



    const tbody = document.getElementById('screenerBody');



    const pill = document.getElementById('screenerPill');







    if (!stocks || stocks.length === 0) {



        tbody.innerHTML = '<tr><td colspan="5" class="empty-row">No data</td></tr>';



        pill.textContent = '● 0 stocks';



        return;



    }







    const isGainer = currentScreenerMode === 'gainers';



    const upCount = stocks.filter(s => s.pct_change > 0).length;



    const downCount = stocks.filter(s => s.pct_change < 0).length;



    pill.innerHTML = `<span style="color:var(--green)">● ${upCount} stocks (${((upCount/stocks.length)*100).toFixed(0)}% Up)</span><br><span style="color:var(--red)">● ${downCount} stocks (${((downCount/stocks.length)*100).toFixed(0)}% Down)</span>`;







    const colors = ['#6366f1','#10b981','#f59e0b','#ef4444','#22d3ee','#f97316','#8b5cf6','#ec4899','#14b8a6','#a78bfa'];







    tbody.innerHTML = stocks.map((s, i) => {



        const chgClass = s.pct_change >= 0 ? 'chg-up' : 'chg-down';



        const arrow = s.pct_change >= 0 ? '▲' : '▼';



        const xClass = s.x_factor >= 2.5 ? 'x-factor-strong' : s.x_factor >= 1.5 ? 'x-factor-med' : 'x-factor-low';



        const initials = s.symbol.substring(0, 2).toUpperCase();



        const colorIdx = i % colors.length;







        const oiDisplay = (s.oi_change != null)



            ? `<span style="color:${s.oi_change >= 0 ? 'var(--green)' : 'var(--red)'}">${s.oi_change >= 0 ? '+' : ''}${s.oi_change}</span>`



            : `<span style="color:var(--text-muted)">—</span>`;







        return `



            <tr onclick="fetchAndShowQuote('${s.symbol}')" style="cursor:pointer;" title="Click to view detailed analysis & chart for ${s.symbol}">



                <td>



                    <div class="stock-symbol-cell">



                        <div class="stock-avatar" style="background:linear-gradient(135deg,${colors[colorIdx]},${colors[(colorIdx+3)%colors.length]})">${initials}</div>



                        <div>



                            <div style="display:flex;align-items:center;gap:0.35rem;">



                                <span class="stock-sym">${s.symbol}</span>



                                ${s.sector ? `<span style="font-size: 0.70rem;padding:1px 5px;border-radius:4px;background:rgba(255,255,255,0.08);color:var(--text-muted);font-weight:500;">${s.sector}</span>` : ''}



                            </div>



                            <span class="stock-name">${s.company || ''}</span>



                        </div>



                    </div>



                </td>



                <td class="ltp-val">₹${s.ltp.toLocaleString('en-IN', {minimumFractionDigits:2})}</td>



                <td class="${chgClass}">${arrow} ${Math.abs(s.pct_change).toFixed(2)}%</td>



                <td><span class="x-factor-badge ${xClass}">⚡ ${s.x_factor.toFixed(2)}x</span></td>



                <td style="font-family:var(--font-mono);font-size:0.78rem;color:var(--text-secondary)">${(s.volume_cr != null && Number(s.volume_cr) > 0) ? Number(s.volume_cr).toFixed(1) : '—'}</td>



            </tr>



        `;



    }).join('');



}







function renderSectorHeatmap(sectors) {



    const grid = document.getElementById('sectorGrid');



    if (!sectors || sectors.length === 0) {



        grid.innerHTML = '<p style="color:var(--text-muted);padding:2rem;text-align:center;">No sector data</p>';



        return;



    }







    grid.innerHTML = sectors.map(s => {



        const cls = s.pct_change > 0.3 ? 'bull' : s.pct_change < -0.3 ? 'bear' : 'flat';



        const pctCls = cls;



        const sign = s.pct_change >= 0 ? '+' : '';



        return `



            <div class="sector-tile ${cls}">



                <span class="sector-icon">${s.icons || '📊'}</span>



                <span class="sector-name">${s.name}</span>



                <span class="sector-pct ${pctCls}">${sign}${s.pct_change.toFixed(2)}%</span>



                <span class="sector-adv">${s.adv || 0}↑ ${s.dec || 0}↓</span>



            </div>



        `;



    }).join('');



}











// ── Scorecard Tab ────────────────────────────────────────







async function loadScorecard() {



    try {



        const res = await fetchWithTimeout(`${API}/api/analytics/scorecard`, {}, 25000);



        const data = await parseJsonResponse(res);



        renderScorecard(data);



    } catch (err) {



        console.error('Scorecard load error:', err);



    }



}







function renderScorecard(data) {
    if (data && (data.status === 'degraded' || data.degraded)) {
        _scKpi('scTotalSignals', '—');
        _scKpi('scWinRate', '—');
        _scKpi('scPending', '—');
        const totalCard = document.getElementById('scTotalSignals');
        if (totalCard) {
            const lbl = totalCard.querySelector('.kpi-lbl');
            if (lbl) lbl.textContent = 'Live data temporarily unavailable (edge fallback)';
        }
        return;
    }
    // ── Top KPI row with strict mathematical separation ──
    const total = data.total_signals || 0;
    const wins = data.wins || 0;
    const losses = data.losses || 0;
    const timeouts = data.timeouts || 0;
    const resolved = data.resolved ?? (wins + losses);
    const pending = data.pending_count ?? 0;
    const resolvedWr = resolved > 0 ? ((wins / resolved) * 100).toFixed(1) + '%' : '—';
    const resRate = total > 0 ? ((resolved / total) * 100).toFixed(1) + '%' : '—';
    const isSmallSample = resolved < 30;

    _scKpi('scTotalSignals', total || '—');
    _scKpi('scWinRate', resolvedWr, resolved > 0 ? (wins / resolved >= 0.5 ? 'var(--green)' : 'var(--yellow)') : null);
    _scKpi('scPending', pending || timeouts);

    // ── Institutional Expectancy & Profit Factor KPIs ──
    const expR = data.expectancy_r !== undefined && data.expectancy_r !== null ? Number(data.expectancy_r) : null;
    const pf = data.profit_factor !== undefined && data.profit_factor !== null ? Number(data.profit_factor) : null;
    const payoff = data.payoff_ratio !== undefined && data.payoff_ratio !== null ? Number(data.payoff_ratio) : null;
    const maxDd = data.max_drawdown_r !== undefined && data.max_drawdown_r !== null ? Number(data.max_drawdown_r) : null;

    if (expR !== null) {
        const sign = expR > 0 ? '+' : '';
        const expColor = expR >= 0.3 ? 'var(--green, #10b981)' : (expR < 0 ? 'var(--red, #ef4444)' : '#38bdf8');
        _scKpi('scExpectancy', `${sign}${expR.toFixed(2)}R`, expColor);
        const expCard = document.getElementById('scExpectancy');
        if (expCard) {
            const lbl = expCard.querySelector('.kpi-lbl');
            if (lbl) lbl.textContent = `Expectancy E[R] / trade`;
        }
    }

    if (pf !== null) {
        const pfColor = pf >= 1.5 ? 'var(--green, #10b981)' : (pf < 1.0 ? 'var(--red, #ef4444)' : '#fbbf24');
        const pfDisplay = pf >= 90 ? '∞' : `${pf.toFixed(2)}x`;
        _scKpi('scProfitFactor', pfDisplay, pfColor);
        const pfCard = document.getElementById('scProfitFactor');
        if (pfCard) {
            const lbl = pfCard.querySelector('.kpi-lbl');
            if (lbl) lbl.textContent = `Profit Factor (Payoff ${payoff ? payoff.toFixed(1) + ':1' : '—'})`;
        }
    }

    const winRateCard = document.getElementById('scWinRate');
    if (winRateCard) {
        const lbl = winRateCard.querySelector('.kpi-lbl');
        if (lbl) lbl.textContent = `Win Rate on Resolved (${wins}W / ${losses}L)`;
    }
    const pendingCard = document.getElementById('scPending');
    if (pendingCard) {
        const lbl = pendingCard.querySelector('.kpi-lbl');
        if (lbl) lbl.textContent = `Pending (${pending}) · Max DD ${maxDd ? maxDd.toFixed(1) + 'R' : '—'}`;
    }
    const totalCard = document.getElementById('scTotalSignals');
    if (totalCard) {
        const lbl = totalCard.querySelector('.kpi-lbl');
        if (lbl) lbl.textContent = `Total Logged (${resolved} Resolved · ${resRate} Res.)`;
    }

    let statusBanner = document.getElementById('scSampleStatusBanner');
    if (!statusBanner) {
        statusBanner = document.createElement('div');
        statusBanner.id = 'scSampleStatusBanner';
        statusBanner.style.cssText = 'padding:6px 12px;margin-bottom:12px;border-radius:6px;font-size:0.75rem;font-weight:600;display:flex;align-items:center;gap:8px;';
        const kpiRow = document.getElementById('scKpiRow');
        if (kpiRow && kpiRow.parentNode) {
            kpiRow.parentNode.insertBefore(statusBanner, kpiRow);
        }
    }
    if (statusBanner) {
        if (isSmallSample) {
            statusBanner.style.background = 'rgba(245, 158, 11, 0.12)';
            statusBanner.style.border = '1px solid rgba(245, 158, 11, 0.3)';
            statusBanner.style.color = '#f59e0b';
            statusBanner.innerHTML = `⚠️ <span>INSUFFICIENT RESOLVED SAMPLE (n=${resolved} < 30) — Strategy win rate is evaluated strictly on resolved trades.</span>`;
        } else {
            statusBanner.style.background = 'rgba(16, 185, 129, 0.12)';
            statusBanner.style.border = '1px solid rgba(16, 185, 129, 0.3)';
            statusBanner.style.color = '#10b981';
            statusBanner.innerHTML = `✅ <span>STATISTICALLY VALID SAMPLE (n=${resolved} >= 30) — Resolution rate: ${resRate}.</span>`;
        }
    }







    // Best regime



    const byRegime = data.by_regime || {};



    let bestRegime = '—', bestWR = 0;



    for (const [k, v] of Object.entries(byRegime)) {



        if (v.total >= 3 && v.win_rate > bestWR) { bestWR = v.win_rate; bestRegime = k; }



    }



    _scKpi('scBestRegime', bestRegime === '—' ? '—' : bestRegime.replace('_', ' '), bestRegime !== '—' ? 'var(--green)' : null);







    const emptyMsg = '<p style="color:var(--text-muted);font-size:0.8rem;padding:0.5rem 0">No data yet — builds as signals resolve</p>';







    // ── By Regime ─────────────────────────────────────────



    const regimeEl = document.getElementById('scRegimeGrid');



    regimeEl.innerHTML = Object.keys(byRegime).length



        ? Object.entries(byRegime).map(([k, v]) => _scWrRow(k.replace('_', ' '), v)).join('')



        : emptyMsg;







    // ── By Quality Grade ──────────────────────────────────



    const gradeEl  = document.getElementById('scGradeGrid');



    const gradeColors = { A: '#10b981', B: '#818cf8', C: '#f59e0b', D: '#6b7280' };



    const byGrade  = data.by_quality_grade || {};



    gradeEl.innerHTML = Object.keys(byGrade).length



        ? ['A','B','C','D'].filter(g => byGrade[g]).map(g => _scWrRow(`Grade ${g}`, byGrade[g], gradeColors[g])).join('')



        : emptyMsg;







    // ── By Hour chart (Canvas2D bar chart) ────────────────



    const byHour = data.by_hour || {};



    _drawHourChart(byHour);







    // ── By Confidence ─────────────────────────────────────



    const confEl = document.getElementById('scConfGrid');



    const byConf = data.by_confidence || {};



    confEl.innerHTML = Object.keys(byConf).length



        ? ['0-30','30-50','50-70','70-100'].filter(k => byConf[k]).map(k => _scWrRow(k + '%', byConf[k])).join('')



        : emptyMsg;







    // ── False signal reasons ──────────────────────────────



    const falseEl  = document.getElementById('scFalseReasons');



    const reasons  = data.false_signal_reasons || {};



    const maxCount = Math.max(1, ...Object.values(reasons));



    falseEl.innerHTML = Object.keys(reasons).length



        ? Object.entries(reasons).map(([k, v]) => `



            <div class="sc-false-row">



                <span class="sc-false-name">${k.toLowerCase().replace(/_/g,' ')}</span>



                <div class="sc-false-bar-wrap"><div class="sc-false-bar" style="width:${(v/maxCount*100).toFixed(0)}%"></div></div>



                <span class="sc-false-count">${v}</span>



            </div>`).join('')



        : emptyMsg;







    // ── By Symbol table ───────────────────────────────────



    const tbody = document.getElementById('scSymbolTable');



    const bySymbol = data.by_symbol || {};



    const symEntries = Object.entries(bySymbol).sort((a,b) => b[1].total - a[1].total).slice(0,15);



    tbody.innerHTML = symEntries.length



        ? symEntries.map(([sym, v]) => {



            const wrPct = (v.win_rate * 100).toFixed(0);



            const wrColor = v.win_rate >= 0.55 ? 'var(--green)' : v.win_rate >= 0.4 ? 'var(--yellow)' : 'var(--red)';



            return `<tr>



                <td style="font-weight:600">${sym}</td>



                <td>${v.total}</td>



                <td style="color:var(--green)">${v.win}</td>



                <td style="color:var(--red)">${v.loss}</td>



                <td style="color:var(--text-muted)">${v.timeout}</td>



                <td style="color:${wrColor};font-weight:700;font-family:var(--font-mono)">${wrPct}%</td>



            </tr>`;



        }).join('')



        : '<tr><td colspan="6" class="empty-row">No data yet</td></tr>';



}







function _scKpi(id, val, color) {



    const el = document.getElementById(id);



    if (!el) return;



    const valEl = el.querySelector('.kpi-val');



    if (valEl) { valEl.textContent = val; if (color) valEl.style.color = color; }



}







function _scWrRow(label, v, barColor) {



    const pct = (v.win_rate * 100).toFixed(0);



    const color = barColor || (v.win_rate >= 0.55 ? '#10b981' : v.win_rate >= 0.4 ? '#f59e0b' : '#ef4444');



    return `<div class="sc-wr-row">



        <span style="flex:1;font-size:0.8rem">${label}</span>



        <div class="sc-wr-bar-wrap"><div class="sc-wr-bar" style="width:${pct}%;background:${color}"></div></div>



        <span class="sc-wr-pct" style="color:${color}">${pct}%</span>



        <span class="sc-wr-count">${v.total}T</span>



    </div>`;



}







function _drawHourChart(byHour) {



    const canvas = document.getElementById('scHourChart');



    if (!canvas) return;



    const ctx = canvas.getContext('2d');



    const dpr  = window.devicePixelRatio || 1;



    const W    = canvas.offsetWidth || 600;



    const H    = canvas.offsetHeight || 100;



    canvas.width  = W * dpr;



    canvas.height = H * dpr;



    ctx.scale(dpr, dpr);



    ctx.clearRect(0, 0, W, H);







    const hours = Array.from({length: 24}, (_, i) => i);



    const maxWR = 1.0;



    const barW  = (W - 40) / hours.length;



    const chartH = H - 30;







    hours.forEach((h, i) => {



        const v  = byHour[String(h)];



        const wr = v ? v.win_rate : 0;



        const cnt = v ? v.total : 0;



        const bh = wr * chartH;



        const x  = 20 + i * barW;



        const y  = chartH - bh;







        if (cnt > 0) {



            ctx.fillStyle = wr >= 0.55 ? 'rgba(16,185,129,0.8)' : wr >= 0.4 ? 'rgba(245,158,11,0.8)' : 'rgba(239,68,68,0.8)';



            ctx.beginPath();



            ctx.roundRect(x + 1, y, barW - 2, bh, [2, 2, 0, 0]);



            ctx.fill();



        }







        if (h % 3 === 0) {



            ctx.fillStyle = 'rgba(156,163,175,0.5)';



            ctx.font = `${9 * dpr / dpr}px monospace`;



            ctx.textAlign = 'center';



            ctx.fillText(`${h}:00`, x + barW / 2, H - 4);



        }



    });







    // 50% win-rate reference line



    ctx.strokeStyle = 'rgba(99,102,241,0.4)';



    ctx.setLineDash([4, 4]);



    ctx.beginPath();



    ctx.moveTo(20, chartH * 0.5);



    ctx.lineTo(W - 20, chartH * 0.5);



    ctx.stroke();



    ctx.setLineDash([]);



}











// ── Trade Flow Tab ──────────────────────────────────────







async function loadTradeFlow() {



    const grid = document.getElementById('tradeflowGrid');



    if (!grid) return;



    // Show a bounded loading state — will be replaced by error or real data



    grid.innerHTML = '<div class="loading-state"><div class="loader"></div><p>Loading FII/DII flows...</p></div>';



    try {



        const res = await fetchWithTimeout(`${API}/api/tradeflow`, {}, 25000);



        const data = await parseJsonResponse(res);



        renderTradeFlow(data);



    } catch (err) {



        if (err.name === 'AbortError') {



            console.warn('Trade flow fetch timed out');



            grid.innerHTML = '<div class="loading-state"><p style="color:var(--text-muted)">⏳ FII/DII data timed out — NSE may be slow. <button onclick="loadTradeFlow()" style="margin-left:0.5rem;padding:4px 12px;border-radius:6px;border:1px solid var(--border-color);background:var(--card-bg);color:var(--text-primary);cursor:pointer">Retry</button></p></div>';



        } else {



            console.error('Trade flow load error:', err);



            grid.innerHTML = '<div class="loading-state"><p style="color:var(--text-muted)">⚠️ FII/DII data unavailable — NSE API may be blocked by Akamai. <button onclick="loadTradeFlow()" style="margin-left:0.5rem;padding:4px 12px;border-radius:6px;border:1px solid var(--border-color);background:var(--card-bg);color:var(--text-primary);cursor:pointer">Retry</button></p></div>';



        }



    }



}







function _fmtCr(val) {



    if (val === null || val === undefined) return '—';



    const abs = Math.abs(val);



    const sign = val >= 0 ? '+' : '-';



    if (abs >= 1000) return `${sign}₹${(abs / 1000).toFixed(2)}K Cr`;



    return `${sign}₹${abs.toFixed(0)} Cr`;



}







function renderTradeFlow(data) {

    if (data && (data.status === 'degraded' || data.degraded)) {
        renderDegradedBanner('tradeflow');
        return;
    }



    const grid = document.getElementById('tradeflowGrid');



    if (!data || !data.flows) {



        grid.innerHTML = '<div class="loading-state"><p>No flow data available</p></div>';



        return;



    }







    const { flows, date, sentiment, combined_net, history, source, real_data, stale, updated_at } = data;







    // Sentiment label & class



    const sentMap = {
        FII_STRONG_BUY:     { label: '🟢 FII Strong Buying',       cls: 'buy' },
        FII_STRONG_SELL:    { label: '🔴 FII Strong Selling',      cls: 'sell' },
        FII_MODERATE_BUY:   { label: '🟢 FII Moderate Buying',     cls: 'buy' },
        FII_MODERATE_SELL:  { label: '🔴 FII Moderate Selling',    cls: 'sell' },
        DII_STRONG_BUY:     { label: '🟢 DII Strong Buying',       cls: 'buy' },
        DII_STRONG_SELL:    { label: '🔴 DII Strong Selling',      cls: 'sell' },
        BOTH_BUYING:        { label: '🟢 Both FII & DII Buying',   cls: 'buy' },
        BOTH_SELLING:       { label: '🔴 Both FII & DII Selling',  cls: 'sell' },
        DII_DOMINANT_BUY:   { label: '🟢 DII Dominant Buying',     cls: 'buy' },
        FII_DOMINANT_BUY:   { label: '🟢 FII Dominant Buying',     cls: 'buy' },
        FII_DOMINANT_SELL:  { label: '🔴 FII Dominant Selling',    cls: 'sell' },
        DII_DOMINANT_SELL:  { label: '🟡 DII Selling Pressure',    cls: 'neutral' },
        NEUTRAL:            { label: '⚪ Balanced Flow',           cls: 'neutral' },
        UNAVAILABLE:        { label: '⚠️ Data Unavailable',        cls: 'neutral' },
    };



    const sent = sentMap[sentiment] || { label: sentiment, cls: 'neutral' };







    const sourceTag = real_data



        ? `<span class="tf-source-badge real">✅ NSE Official Data</span>`



        : `<span class="tf-source-badge fake">⚠️ Data Unavailable</span>`;







    const staleTag = stale



        ? `<span class="tf-stale-badge">⏱ Cached</span>` : '';







    const updatedTime = updated_at



        ? new Date(updated_at).toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit' })



        : '';







    // Flow cards (FII, DII, Retail)



    const flowCards = flows.map(f => {



        const dirCls = f.direction === 'BUY' ? 'buy' : f.direction === 'SELL' ? 'sell' : 'neutral';



        const hasBuySell = f.buy_cr !== null && f.sell_cr !== null;



        const buySellRows = hasBuySell ? `



            <div class="tf-row"><span class="tf-label">Buy</span><span class="tf-val positive">₹${(f.buy_cr/1000).toFixed(2)}K Cr</span></div>



            <div class="tf-row"><span class="tf-label">Sell</span><span class="tf-val negative">₹${(f.sell_cr/1000).toFixed(2)}K Cr</span></div>` : '';







        return `



        <div class="tf-entity-card">



            <div class="tf-entity-header">



                <span class="tf-entity-icon">${f.icon}</span>



                <div>



                    <div class="tf-entity-name">${f.category}</div>



                    <div class="tf-entity-label">${f.label}</div>



                </div>



                <span class="tf-dir-badge ${dirCls}">${f.direction}</span>



            </div>



            ${buySellRows}



            <div class="tf-net-row">



                <span class="tf-label">Net Flow</span>



                <span class="tf-net-val ${f.net_cr >= 0 ? 'positive' : 'negative'} large">${_fmtCr(f.net_cr)}</span>



            </div>



        </div>`;



    }).join('');







    // Mini history chart (canvas)



    const hasHistory = history && history.length > 1;



    const chartSection = hasHistory ? `



        <div class="tf-chart-section">



            <div class="tf-chart-header">



                <span class="tf-chart-title">30-Day FII/DII Net Flow Trend</span>



                <span class="tf-chart-legend"><span class="legend-dot fii-dot"></span>FII &nbsp; <span class="legend-dot dii-dot"></span>DII</span>



            </div>



            <canvas id="tfTrendCanvas" class="tf-trend-canvas"></canvas>



        </div>` : '';







    grid.innerHTML = `



        <div class="tf-summary-header">



            <div class="tf-sentiment-badge ${sent.cls}">${sent.label}</div>



            <div class="tf-meta">



                ${sourceTag}${staleTag}



                <span class="tf-date">📅 ${date || ''}</span>
                <span class="tf-eod-notice" style="font-size: 0.72rem;color:var(--text-muted);background:rgba(255,255,255,0.06);padding:2px 7px;border-radius:4px;border:1px solid rgba(255,255,255,0.08);" title="Official NSE cash settlement data publishes daily after 17:30 IST">Settled EOD Session (Today's live flow publishes after 17:30 IST)</span>



                ${updatedTime ? `<span class="tf-updated">Updated ${updatedTime}</span>` : ''}



            </div>



        </div>



        <div class="tf-combined-bar">



            <span class="tf-combined-label">Combined Institutional Net</span>



            <span class="tf-combined-val ${(combined_net || 0) >= 0 ? 'positive' : 'negative'} large">${_fmtCr(combined_net)}</span>



        </div>



        <div class="tf-entity-grid">



            ${flowCards}



        </div>



        ${chartSection}



    `;







    // Draw history chart after DOM is ready



    if (hasHistory) {



        requestAnimationFrame(() => _drawTfTrendChart(history));



    }



}







function _drawTfTrendChart(history) {



    const canvas = document.getElementById('tfTrendCanvas');



    if (!canvas) return;



    const ctx = canvas.getContext('2d');



    const dpr = window.devicePixelRatio || 1;



    const W = canvas.offsetWidth || 600;



    const H = canvas.offsetHeight || 120;



    canvas.width  = W * dpr;



    canvas.height = H * dpr;



    ctx.scale(dpr, dpr);







    const pts = history.slice(-30);



    const fiiVals = pts.map(p => p.fii_net);



    const diiVals = pts.map(p => p.dii_net);



    const allVals = [...fiiVals, ...diiVals];



    const minV = Math.min(...allVals);



    const maxV = Math.max(...allVals);



    const range = maxV - minV || 1;







    const padL = 12, padR = 12, padT = 10, padB = 20;



    const iW = W - padL - padR;



    const iH = H - padT - padB;







    const toX = i => padL + (i / (pts.length - 1)) * iW;



    const toY = v => padT + (1 - (v - minV) / range) * iH;







    // Zero line



    const zeroY = toY(0);



    ctx.strokeStyle = 'rgba(255,255,255,0.15)';



    ctx.lineWidth = 1;



    ctx.setLineDash([4, 4]);



    ctx.beginPath(); ctx.moveTo(padL, zeroY); ctx.lineTo(W - padR, zeroY); ctx.stroke();



    ctx.setLineDash([]);







    const drawLine = (vals, color) => {



        ctx.strokeStyle = color;



        ctx.lineWidth = 2;



        ctx.beginPath();



        vals.forEach((v, i) => {



            const x = toX(i), y = toY(v);



            i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);



        });



        ctx.stroke();



        // Dots



        vals.forEach((v, i) => {



            ctx.fillStyle = color;



            ctx.beginPath();



            ctx.arc(toX(i), toY(v), 3, 0, Math.PI * 2);



            ctx.fill();



        });



    };







    drawLine(fiiVals, '#f59e0b');  // amber for FII



    drawLine(diiVals, '#22d3ee');  // cyan for DII







    // X-axis labels (first and last date)



    ctx.fillStyle = 'rgba(255,255,255,0.5)';



    ctx.font = '10px sans-serif';



    ctx.textAlign = 'left';



    ctx.fillText(pts[0].date, padL, H - 4);



    ctx.textAlign = 'right';



    ctx.fillText(pts[pts.length - 1].date, W - padR, H - 4);



}











// ── Global Symbol Search ────────────────────────────────







let searchTimeout = null;



let searchDropdownVisible = false;







function initGlobalSearch() {



    const input = document.getElementById('globalSearchInput');



    const dropdown = document.getElementById('searchDropdown');



    const wrap = document.getElementById('globalSearchWrap');



    if (!input) return;







    // Focus on '/' key press



    document.addEventListener('keydown', (e) => {



        if (e.key === '/' && document.activeElement.tagName !== 'INPUT' && document.activeElement.tagName !== 'TEXTAREA') {



            e.preventDefault();



            input.focus();



        }



        if (e.key === 'Escape' && searchDropdownVisible) {



            closeSearchDropdown();



            input.blur();



        }



    });







    input.addEventListener('input', () => {



        const q = input.value.trim();



        if (q.length < 1) {



            closeSearchDropdown();



            return;



        }



        clearTimeout(searchTimeout);



        searchTimeout = setTimeout(() => searchSymbols(q), 250);



    });







    input.addEventListener('focus', () => {



        const q = input.value.trim();



        if (q.length >= 1) searchSymbols(q);



    });

    input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            const q = input.value.trim();
            if (!q) return;
            clearTimeout(searchTimeout);
            const firstResult = dropdown?.querySelector('.search-item[onclick]:not(.search-item-fetch)');
            closeSearchDropdown();
            if (firstResult) {
                firstResult.click();
            } else {
                fetchAndShowQuote(q);
            }
        }
    });








    // Close on click outside



    document.addEventListener('click', (e) => {



        if (!wrap.contains(e.target)) closeSearchDropdown();



    });



}







async function searchSymbols(query) {



    const resultsEl = document.getElementById('searchResults');



    const dropdown = document.getElementById('searchDropdown');







    const q = (query || '').toUpperCase().trim();
    if (!q) {
        closeSearchDropdown();
        return;
    }

    // 1. Instant client-side matches for immediate 0ms UI feedback (NSE + Crypto)
    const quickCrypto = (typeof _STATIC_CRYPTO_SYMBOLS !== 'undefined' ? _STATIC_CRYPTO_SYMBOLS : [])
        .filter(c => c.base.includes(q) || c.symbol.includes(q))
        .slice(0, 3)
        .map(c => ({ symbol: c.symbol, ticker: c.ticker, type: 'CRYPTO', tracked: c.symbol in (marketDataCache || {}) }));
    const quickNSE = (typeof _STATIC_NSE_SYMBOLS !== 'undefined' ? _STATIC_NSE_SYMBOLS : [])
        .filter(sym => sym.includes(q))
        .slice(0, 5 - quickCrypto.length)
        .map(sym => ({ symbol: sym, ticker: `${sym}.NS`, type: 'NSE', tracked: sym in (marketDataCache || {}) }));
    const quickMatches = [...quickCrypto, ...quickNSE];

    if (quickMatches.length > 0) {
        resultsEl.innerHTML = quickMatches.map(r => `
            <div class="search-item" onclick="fetchAndShowQuote('${r.symbol.replace(/'/g, '')}')" title="Load ${r.symbol} signal card">
                <span class="search-item-icon">📈</span>
                <div class="search-item-info">
                    <span class="search-item-sym">${r.symbol}</span>
                    <span class="search-item-sub">${r.ticker} · NSE</span>
                </div>
                <span class="search-item-arrow">→</span>
            </div>
        `).join('');
    } else {
        resultsEl.innerHTML = `<div class="search-empty" style="opacity:0.6">🔍 Searching NSE for "${q}"...</div>`;
    }
    dropdown.classList.add('visible');
    searchDropdownVisible = true;

    try {
        const resObj = await fetchSafeJSON(`${API}/api/search/symbols?q=${encodeURIComponent(query)}`, {}, 6000);
        if (!resObj.ok) throw new Error(resObj.error || 'Server error');
        const data = resObj.data || {};
        const results = data.results || [];



        // Build the "Try as NSE" direct-fetch fallback shown at the bottom



        const nseDirectHTML = `



            <div class="search-item search-item-fetch" onclick="fetchAndShowQuote('${q.replace(/'/g, '')}')"



                 title="Fetch ${q}.NS from NSE via yFinance">



                <span class="search-item-icon">🇮🇳</span>



                <div class="search-item-info">



                    <span class="search-item-sym">Try "${q}" as NSE Stock</span>



                    <span class="search-item-sub">Auto-appends .NS · fetches via yFinance</span>



                </div>



                <span class="search-item-arrow">→</span>



            </div>`;







        const yfDirectHTML = `



            <div class="search-item search-item-fetch" onclick="fetchAndShowQuote('${query.replace(/'/g, '')}')"



                 title="Search any global ticker on yFinance">



                <span class="search-item-icon">🌐</span>



                <div class="search-item-info">



                    <span class="search-item-sym">Search "${q}" on yFinance</span>



                    <span class="search-item-sub">Fetch live data for any global ticker</span>



                </div>



                <span class="search-item-arrow">→</span>



            </div>`;







        if (results.length === 0) {



            resultsEl.innerHTML = `



                <div class="search-empty">



                    No pre-loaded match for "<strong>${query}</strong>"



                    <br><span class="search-hint">Use the options below to fetch live data ↓</span>



                </div>



                ${nseDirectHTML}



                ${yfDirectHTML}`;



        } else {



            resultsEl.innerHTML = results.map(r => {



                const trackedBadge = r.tracked



                    ? '<span class="search-tracked">●&nbsp;LIVE</span>'



                    : '';



                // Dynamic results validated in real-time: show live price



                const dynamicBadge = r.dynamic && r.price



                    ? `<span style="font-size: 0.72rem;color:var(--green);font-family:var(--font-mono);font-weight:700;">₹${r.price.toLocaleString('en-IN')}</span>`



                    : trackedBadge;



                const icon = r.type === 'CRYPTO' ? '₿'



                    : (r.symbol.includes('NIFTY') || r.symbol.includes('SENSEX') || r.symbol.includes('BANK') ? '📊' : '📈');



                const subLabel = r.opportunity



                    ? `Screener Opportunity · ${r.signal}`



                    : (r.dynamic ? `${r.ticker} · NSE Live · ₹${(r.price || 0).toLocaleString('en-IN')}` : r.ticker);



                



                let extraTag = '';



                if (r.opportunity) extraTag = ' <span style="font-size:0.6rem;background:rgba(234,179,8,0.15);color:#eab308;border:1px solid rgba(234,179,8,0.3);padding:1px 5px;border-radius:3px;margin-left:0.3rem;">⚡ OPP</span>';



                else if (r.dynamic) extraTag = ' <span style="font-size:0.6rem;background:rgba(16,185,129,0.15);color:#10b981;border:1px solid rgba(16,185,129,0.3);padding:1px 5px;border-radius:3px;">NSE</span>';







                return `



                    <div class="search-item" onclick="fetchAndShowQuote('${r.symbol.replace(/'/g, '')}')"



                         title="Load ${r.symbol} signal card">



                        <span class="search-item-icon">${icon}</span>



                        <div class="search-item-info">



                            <span class="search-item-sym">${r.symbol}${extraTag}</span>



                            <span class="search-item-sub" style="${r.opportunity ? 'color:var(--yellow);font-weight:600;' : ''}">${subLabel}</span>



                        </div>



                        ${dynamicBadge}



                        <span class="search-item-arrow">→</span>



                    </div>`;



            }).join('');



            // Only show direct NSE fetch if query isn't already in results



            const alreadyExact = results.some(r => r.symbol === q || r.ticker === `${q}.NS`);



            if (!alreadyExact) resultsEl.innerHTML += nseDirectHTML;



        }







        dropdown.classList.add('visible');



        searchDropdownVisible = true;







    } catch (err) {
        console.error('Search error:', err);
        const staticMatches = (typeof _STATIC_NSE_SYMBOLS !== 'undefined' ? _STATIC_NSE_SYMBOLS : [])
            .filter(sym => sym.includes(q))
            .slice(0, 5)
            .map(sym => ({ symbol: sym, ticker: `${sym}.NS`, type: 'NSE', tracked: false }));

        if (staticMatches.length > 0) {
            resultsEl.innerHTML = staticMatches.map(r => `
                <div class="search-item" onclick="fetchAndShowQuote('${r.symbol.replace(/'/g, '')}')" title="Load ${r.symbol} signal card">
                    <span class="search-item-icon">📈</span>
                    <div class="search-item-info">
                        <span class="search-item-sym">${r.symbol}</span>
                        <span class="search-item-sub">${r.ticker} · NSE</span>
                    </div>
                    <span class="search-item-arrow">→</span>
                </div>
            `).join('');
            if (!staticMatches.some(r => r.symbol === q)) {
                resultsEl.innerHTML += nseDirectHTML;
            }
        } else {
            resultsEl.innerHTML = `
                <div class="search-empty" style="color:var(--text-muted);font-size:0.75rem;">
                    Offline search for "<strong>${_escHtml(q)}</strong>"
                </div>
                ${nseDirectHTML}
                ${yfDirectHTML}
            `;
        }
        dropdown.classList.add('visible');
        searchDropdownVisible = true;
    }



}







function closeSearchDropdown() {



    const dropdown = document.getElementById('searchDropdown');



    if (dropdown) dropdown.classList.remove('visible');



    searchDropdownVisible = false;



}







async function fetchAndShowQuote(symbol) {



    closeSearchDropdown();



    document.getElementById('globalSearchInput').value = '';







    // Show loading modal immediately



    const titleEl = document.getElementById('modalTitle');



    const infoGrid = document.getElementById('modalInfoGrid');



    titleEl.textContent = `Loading ${symbol.toUpperCase()}...`;



    document.getElementById('modalBackdrop').classList.add('visible');



    infoGrid.innerHTML = `



        <div class="loading-state" style="grid-column:1/-1;padding:2rem;text-align:center">



            <div class="loader"></div>



            <p style="margin-top:0.75rem;font-size:0.8rem;color:var(--text-muted)">Fetching ${symbol.toUpperCase()} from NSE...</p>



        </div>`;







    // Clear the chart



    const canvas = document.getElementById('modalChart');



    if (canvas) {



        const ctx = canvas.getContext('2d');



        ctx.clearRect(0, 0, canvas.width, canvas.height);



    }







    try {



        // Crypto symbols: BTC/USDT → BTC-USDT for URL safety



        const urlSym = symbol.replace(/\//g, '-');
        let resObj = await fetchSafeJSON(`${API}/api/search/quote/${encodeURIComponent(urlSym)}`, {}, 20000);

        if (!resObj.ok && (resObj.status === 0 || resObj.status === 502 || resObj.status === 503 || resObj.status === 504 || resObj.error === 'Failed to fetch' || resObj.error === 'Timeout')) {
            const loaderP = infoGrid.querySelector('p');
            if (loaderP) {
                loaderP.textContent = `Backend waking up... Retrying ${symbol.toUpperCase()} (attempt 2/2)...`;
            }
            await new Promise(r => setTimeout(r, 1200));
            resObj = await fetchSafeJSON(`${API}/api/search/quote/${encodeURIComponent(urlSym)}`, {}, 25000);
        }

        if (!resObj.ok) {
            const err = resObj.data || {};
            const status = resObj.status || 0;
            const detailObj = (typeof err.detail === 'object' && err.detail !== null) ? err.detail : ((typeof resObj.detail === 'object' && resObj.detail !== null) ? resObj.detail : {});
            let titleText = 'Symbol Not Found';
            let errMsg = err.error || err.detail?.error || resObj.error || 'Symbol not found on NSE or yFinance';
            let detailMsg = detailObj.message || detailObj.hint || '';
            let showNseHint = true;

            if (status === 429) {
                titleText = 'Rate Limited (Too Many Requests)';
                errMsg = 'Cloudflare or API rate limit active. Please wait a few seconds and retry.';
                showNseHint = false;
            } else if (status === 502 || status === 503 || status === 504) {
                titleText = 'Data Feed Starting / Waking Up';
                errMsg = 'The market data backend is cold-starting or busy. Please retry in a few seconds.';
                showNseHint = false;
            } else if (errMsg === 'Failed to fetch' || errMsg === 'Timeout' || status === 0 || (typeof errMsg === 'string' && errMsg.toLowerCase().includes('failed to fetch'))) {
                titleText = 'Backend Reconnecting / Cold-Starting';
                errMsg = 'Market data backend is waking up or network timed out. Click below to retry.';
                showNseHint = false;
            }

            const safeSymJs = _escHtml(symbol).replace(/'/g, "\\'");
            titleEl.textContent = symbol.toUpperCase();
            const btSec = document.getElementById('modalBacktestSection');
            if (btSec) btSec.innerHTML = '<p style="color:var(--text-muted);font-size:0.8rem">Backtest unavailable until quote loads.</p>';
            const newsSec = document.getElementById('modalNewsList');
            if (newsSec) newsSec.innerHTML = '<p style="color:var(--text-muted);font-size:0.75rem;">News unavailable until quote loads.</p>';
            infoGrid.innerHTML = `
                <div style="grid-column:1/-1;text-align:center;padding:2rem;">
                    <div style="font-size:2rem;margin-bottom:0.75rem;">⚠️</div>
                    <div style="color:var(--red);font-weight:600;margin-bottom:0.5rem;">${titleText}</div>
                    <div style="color:var(--text-muted);font-size:0.8rem;margin-bottom:0.75rem;">${_escHtml(errMsg)}</div>
                    ${detailMsg ? `<div style="color:var(--text-secondary);font-size:0.75rem;margin-bottom:0.75rem;">${_escHtml(detailMsg)}</div>` : ''}
                    <button class="btn btn-secondary" onclick="fetchAndShowQuote('${safeSymJs}')" style="margin-bottom:0.75rem;padding:0.35rem 0.9rem;font-size:0.75rem;cursor:pointer;">🔄 Retry Fetch</button>
                    ${showNseHint ? `
                    <div style="margin-top:0.5rem;font-size:0.75rem;color:var(--text-muted);">
                        Make sure the NSE symbol is correct (e.g. <code style="color:var(--cyan)">PRECWIRE</code>, <code style="color:var(--cyan)">VEDL</code>)
                    </div>` : ''}
                </div>`;
            return;
        }

        const data = resObj.data;
        titleEl.textContent = data.symbol;
        updateModalPinButton(data.symbol);







        // ── Draw chart ─────────────────────────────────────────────



        if (data.chart && data.chart.length > 1) {



            drawModalChart(data.chart, '5m');



        }







        // ── Rich signal card — matches dashboard card format ───────



        const sig = data.signal || {};



        const isCrypto = data.symbol.includes('/');



        const curr = isCrypto ? '$' : '₹';



        const last = data.chart && data.chart.length > 0 ? data.chart[data.chart.length - 1] : {};







        const sigVal   = sig?.signal || 'HOLD';

        const sigDir   = sig?.direction || sigVal;

        const entryVal = sig?.entry ?? data.close;

        const slVal    = sig?.stop_loss;

        const tpVal    = sig?.target;

        const curClose = Number(data.close || 0);

        // Determine trade lifecycle status (active vs target hit vs stopped out)
        const status = sig?.signal_status || (
            sigVal === 'LONG' && tpVal && curClose >= tpVal ? 'TARGET_HIT' :
            sigVal === 'SHORT' && tpVal && curClose <= tpVal ? 'TARGET_HIT' :
            sigVal === 'LONG' && slVal && curClose <= slVal ? 'STOPPED_OUT' :
            sigVal === 'SHORT' && slVal && curClose >= slVal ? 'STOPPED_OUT' :
            sig?.stale ? 'STALE' : 'ACTIVE'
        );

        const isTargetHit = status === 'TARGET_HIT';
        const isStoppedOut = status === 'STOPPED_OUT';
        const displaySig = (isTargetHit || isStoppedOut) ? 'HOLD' : sigVal;

        let statusBadge = '';
        if (isTargetHit) {
            statusBadge = '<span style="font-size: 0.70rem;font-weight:700;color:var(--green);padding:1px 6px;border-radius:8px;background:rgba(16,185,129,0.15);margin-left:4px;">✓ TARGET HIT</span>';
        } else if (isStoppedOut) {
            statusBadge = '<span style="font-size: 0.70rem;font-weight:700;color:var(--red);padding:1px 6px;border-radius:8px;background:rgba(239,68,68,0.15);margin-left:4px;">✕ STOPPED OUT</span>';
        } else if (status === 'STALE') {
            statusBadge = '<span style="font-size: 0.70rem;font-weight:700;color:var(--yellow);padding:1px 6px;border-radius:8px;background:rgba(245,158,11,0.15);margin-left:4px;">⏱ STALE</span>';
        }

        const sigColor = ['LONG','BUY'].includes(displaySig)   ? 'var(--green)'
                       : ['SHORT','SELL'].includes(displaySig) ? 'var(--red)'
                       : displaySig === 'SKIP' ? 'var(--text-muted)'
                       : 'var(--cyan)';

        // MACD color
        const macdHist = data.macd_hist ?? last.macd_hist;
        const macdColor = macdHist > 0 ? 'var(--green)' : macdHist < 0 ? 'var(--red)' : 'var(--text-muted)';
        const macdIcon  = macdHist > 0 ? '▲' : macdHist < 0 ? '▼' : '—';

        // RSI color: amber for overbought (informative warning, not error red)
        const rsiVal = data.rsi;
        const rsiColor = rsiVal < 30 ? 'var(--green)' : rsiVal > 70 ? 'var(--yellow)' : 'var(--text-secondary)';
        const rsiLabel = rsiVal != null ? `${rsiVal.toFixed(1)}${rsiVal > 70 ? ' (OB)' : rsiVal < 30 ? ' (OS)' : ''}` : '—';

        // Local Trend (5m) vs Macro Trend (Daily)
        const localTrend = sig?.local_trend || data.local_trend || (last.ema_20 && last.ema_50 ? (last.ema_20 >= last.ema_50 ? 'BULLISH' : 'BEARISH') : 'NEUTRAL');
        const macroTrend = (sig?.trend || '—').replace('TrendDirection.', '');
        const localColor = localTrend === 'BULLISH' ? 'var(--green)' : localTrend === 'BEARISH' ? 'var(--red)' : 'var(--text-muted)';
        const macroColor = macroTrend === 'BULLISH' ? 'var(--green)' : macroTrend === 'BEARISH' ? 'var(--red)' : 'var(--text-muted)';

        // Entry/SL/Target section
        const hasSignal = ['LONG', 'SHORT', 'BUY', 'SELL'].includes(sigDir);
        let tradeSectionHTML = '';
        if (hasSignal && (slVal || tpVal)) {
            if (isTargetHit) {
                const gainPct = entryVal > 0 && tpVal ? Math.abs((tpVal - entryVal) / entryVal * 100).toFixed(2) : '0';
                tradeSectionHTML = `
                    <div class="info-item" style="grid-column:1/-1;border-top:1px solid var(--border-color);padding-top:0.55rem;margin-top:0.1rem;">
                        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.3rem;">
                            <span style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;letter-spacing:0.05em;">Previous Completed Trade</span>
                            <span style="font-size: 0.72rem;color:var(--green);font-weight:700;">✓ Target Achieved (+${gainPct}%)</span>
                        </div>
                        <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:0.5rem;text-align:center;">
                            <div>
                                <div style="font-size: 0.70rem;color:var(--text-muted);text-transform:uppercase;">Entry</div>
                                <div style="font-size:0.88rem;font-weight:700;font-family:var(--font-mono);color:var(--text-primary);">${curr}${(entryVal||0).toFixed(2)}</div>
                            </div>
                            <div>
                                <div style="font-size: 0.70rem;color:var(--text-muted);text-transform:uppercase;">Stop Loss</div>
                                <div style="font-size:0.88rem;font-weight:700;font-family:var(--font-mono);color:var(--red);">${slVal ? curr + slVal.toFixed(2) : '—'}</div>
                            </div>
                            <div>
                                <div style="font-size: 0.70rem;color:var(--text-muted);text-transform:uppercase;">Target Hit</div>
                                <div style="font-size:0.88rem;font-weight:700;font-family:var(--font-mono);color:var(--green);">${tpVal ? curr + tpVal.toFixed(2) : '—'}</div>
                            </div>
                        </div>
                    </div>`;
            } else {
                tradeSectionHTML = `
                    <div class="info-item" style="grid-column:1/-1;border-top:1px solid var(--border-color);padding-top:0.6rem;margin-top:0.1rem;display:grid;grid-template-columns:1fr 1fr 1fr;gap:0.5rem;">
                        <div style="text-align:center">
                            <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;letter-spacing:0.06em;">Entry</div>
                            <div style="font-size:0.92rem;font-weight:700;font-family:var(--font-mono);color:var(--text-primary);">${curr}${(entryVal||0).toFixed(2)}</div>
                        </div>
                        <div style="text-align:center">
                            <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;letter-spacing:0.06em;">Stop Loss</div>
                            <div style="font-size:0.92rem;font-weight:700;font-family:var(--font-mono);color:var(--red);">${slVal ? curr + slVal.toFixed(2) : '—'}</div>
                        </div>
                        <div style="text-align:center">
                            <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;letter-spacing:0.06em;">Target</div>
                            <div style="font-size:0.92rem;font-weight:700;font-family:var(--font-mono);color:var(--green);">${tpVal ? curr + tpVal.toFixed(2) : '—'}</div>
                        </div>
                    </div>`;
            }
        }

        const items = [
            { label: 'Close',          value: `${curr}${(data.close||0).toLocaleString('en-IN', { minimumFractionDigits:2, maximumFractionDigits:2 })}` },
            { label: 'RSI (14)',       value: rsiLabel, color: rsiColor },
            { label: 'MACD Hist',      value: macdHist != null ? `${macdIcon} ${Math.abs(macdHist).toFixed(4)}` : '—', color: macdColor },
            { label: 'Signal',         value: `${displaySig} ${statusBadge}`, color: sigColor },
            { label: 'Confluence',     value: sig?.confidence != null ? `${sig.confidence}/100` : '—' },
            { label: 'Regime',         value: sig?.regime || data.regime || '—' },
            { label: '5m Trend',       value: localTrend, color: localColor },
            { label: 'Daily Macro',    value: macroTrend, color: macroColor },
            { label: 'EMA 20',         value: last.ema_20 ? `${curr}${last.ema_20.toFixed(2)}` : '—' },
            { label: 'EMA 50',         value: last.ema_50 ? `${curr}${last.ema_50.toFixed(2)}` : '—' },
            { label: 'VWAP',           value: last.vwap   ? `${curr}${last.vwap.toFixed(2)}` : '—' },
        ];



        infoGrid.innerHTML =



            items.map(item => `



                <div class="info-item">



                    <span class="info-label">${item.label}</span>



                    <span class="info-value" ${item.color ? `style="color:${item.color}"` : ''}>${item.value}</span>



                </div>



            `).join('') + tradeSectionHTML;







        // Automatically trigger live backtest for this symbol



        loadModalBacktest(symbol);
    loadModalNews(symbol);







    } catch (err) {



        console.error('Quote fetch error:', err);



        document.getElementById('modalInfoGrid').innerHTML = `



            <div style="grid-column:1/-1;text-align:center;padding:2rem;">



                <div style="font-size:2rem;margin-bottom:0.75rem;">⚠️</div>



                <div style="color:var(--red);font-weight:600;">Failed to fetch data</div>



                <div style="color:var(--text-muted);font-size:0.78rem;margin-top:0.5rem;">Check if the server is running</div>



            </div>`;



    }



}







// Initialize search on DOM ready



document.addEventListener('DOMContentLoaded', () => {



    initGlobalSearch();



});











// ── Mobile Bottom Navigation ────────────────────────────







function initBottomNav() {



    const bottomNav = document.getElementById('mobileBottomNav');



    if (!bottomNav) return;







    // Tab nav items (not "More")



    bottomNav.querySelectorAll('.bottom-nav-item[data-tab]').forEach(btn => {



        btn.addEventListener('click', () => {



            const tab = btn.dataset.tab;



            switchTab(tab);



            updateBottomNav(tab);



        });



    });







    // More button



    const moreBtn = document.getElementById('bnMore');



    const overlay = document.getElementById('moreMenuOverlay');



    const closeBtn = document.getElementById('moreMenuClose');







    if (moreBtn && overlay) {



        moreBtn.addEventListener('click', () => {



            overlay.classList.add('visible');



        });







        overlay.addEventListener('click', (e) => {



            if (e.target === overlay) overlay.classList.remove('visible');



        });







        if (closeBtn) {



            closeBtn.addEventListener('click', () => {



                overlay.classList.remove('visible');



            });



        }







        // More menu items



        overlay.querySelectorAll('.more-menu-item[data-tab]').forEach(item => {



            item.addEventListener('click', () => {



                const tab = item.dataset.tab;



                overlay.classList.remove('visible');



                switchTab(tab);



                updateBottomNav(null); // Deactivate fixed tabs since it's from "More"



            });



        });



    }



}







function updateBottomNav(activeTab) {



    const bottomNav = document.getElementById('mobileBottomNav');



    if (!bottomNav) return;







    bottomNav.querySelectorAll('.bottom-nav-item').forEach(btn => {



        btn.classList.toggle('active', btn.dataset.tab === activeTab);



    });







    // Also sync the header tab buttons



    document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));



    const headerTab = document.querySelector(`.tab-btn[data-tab="${activeTab || currentTab}"]`);



    if (headerTab) headerTab.classList.add('active');



}











// ══════════════════════════════════════════════════════════



// ═══ SWING SCANNER TAB ═══════════════════════════════════



// ══════════════════════════════════════════════════════════







let _swingData = [];



let _swingApiMeta = null;







/** Age of last OHLCV bar in days (uses data_as_of from API when present). */



function swingBarAgeDays(setup) {



    const raw = setup.data_as_of || setup.setup_date;



    if (!raw) return 0;



    try {



        return (Date.now() - new Date(raw).getTime()) / 86400000;



    } catch (e) {



        return 0;



    }



}







function swingPickTarget(fibVal, fallbackVal) {



    const f = Number(fibVal);



    if (Number.isFinite(f) && f > 0) return f;



    const fb = Number(fallbackVal);



    return Number.isFinite(fb) ? fb : '—';



}







function renderSwingMetaBar(data) {



    const el = document.getElementById('swingMetaBar');



    if (!el) return;



    if (!data || data.real_data === false) {



        el.textContent = '';



        el.style.display = 'none';



        return;



    }



    el.style.display = 'block';



    const parts = [];



    if (data.updated_at) {



        try {



            parts.push(`Cache refreshed: ${new Date(data.updated_at).toLocaleString()}`);



        } catch (e) {



            parts.push(`Cache refreshed: ${data.updated_at}`);



        }



    }



    const mc = data.market_context;



    if (mc && typeof mc === 'object') {



        const t = mc.index_trend || '—';



        const r = mc.index_regime || '—';



        const sym = mc.index_symbol || 'Index';



        parts.push(`${sym}: trend <strong>${t}</strong>, regime <strong>${r}</strong> (used for LONG/SHORT filter when enabled)`);



    }



    parts.push('Card prices are from the <strong>last daily close</strong> in the scan — verify vs broker before entry.');



    el.innerHTML = parts.join(' · ');



}







async function loadSwingScanner() {



    if (typeof loadPaperScorecard === 'function') loadPaperScorecard();



    if (typeof loadMorningShortlist === 'function') loadMorningShortlist();



    const grid = document.getElementById('swingGrid');



    if (!grid) return;



    grid.innerHTML = '<div class="loading-state"><div class="loader"></div><p>Scanning for swing setups...</p></div>';







    try {



        const res = await fetchWithTimeout(`${API}/api/swing-scanner`, {}, 60000);



        const data = await parseJsonResponse(res);



        _swingApiMeta = data;



        _swingData = data.setups || [];







        // Update KPIs



        document.getElementById('swingTotal').textContent = data.total_found || _swingData.length;



        document.getElementById('swingLong').textContent = _swingData.filter(s => s.direction === 'LONG').length;



        document.getElementById('swingShort').textContent = _swingData.filter(s => s.direction === 'SHORT').length;







        renderSwingMetaBar(data);



        // Default filter: Under ₹1000 (user's primary swing trading range)



        filterSwing('u1000');



    } catch (err) {
        console.error('Swing scanner error:', err);
        renderSwingMetaBar(null);
        grid.innerHTML = `<div class="loading-state" style="padding:2rem;text-align:center;">
            <p style="color:var(--red);font-weight:700;margin-bottom:6px;">⚠️ Swing Scanner Telemetry Unavailable (${_escHtml(err.message)})</p>
            <p style="color:var(--text-muted);font-size:0.75rem;margin-bottom:12px;">Endpoint encountered upstream rate limit or degradation. Preserving capital rules.</p>
            <button class="btn btn-secondary" onclick="loadSwingScanner()" style="font-size:0.75rem;padding:4px 12px;border-radius:4px;cursor:pointer;">🔄 Retry Scanner</button>
        </div>`;
    }



}







function filterSwing(filter) {



    document.querySelectorAll('#swingFilters .toggle-btn').forEach(b => b.classList.remove('active'));



    



    // Map of filter ID



    const btnMap = {



        'all': 'swFilterAll',



        'u200': 'swFilterU200',



        'u500': 'swFilterU500',



        'u1000': 'swFilterU1000'



    };



    const btn = document.getElementById(btnMap[filter]);



    if (btn) btn.classList.add('active');







    let filtered = _swingData;



    if (filter === 'u200') filtered = _swingData.filter(s => s.entry_zone <= 200);



    else if (filter === 'u500') filtered = _swingData.filter(s => s.entry_zone <= 500);



    else if (filter === 'u1000') filtered = _swingData.filter(s => s.entry_zone <= 1000);



    



    renderSwingSetups(filtered);



}







function renderSwingSetups(setups) {



    const grid = document.getElementById('swingGrid');



    if (!setups.length) {



        grid.innerHTML = '<div class="loading-state"><p style="font-size:0.85rem;color:var(--text-muted)">No active swing setups found matching criteria.</p></div>';



        return;



    }







    grid.innerHTML = setups.map(s => {



        const dirClass = s.direction === 'LONG' ? 'buy' : 'sell';



        const dirColor = s.direction === 'LONG' ? 'var(--green)' : 'var(--red)';



        const strengthColor = s.strength >= 75 ? '#10b981' : s.strength >= 55 ? '#6366f1' : '#f59e0b';



        const strengthPct = Math.min(100, s.strength);







        // Stale = last daily bar is old (setup_date was always "today" and hid real staleness)



        const barAge = swingBarAgeDays(s);



        let staleBadge = '';



        if (barAge >= 3) {



            staleBadge = `<span style="font-size:0.6rem;background:rgba(239,68,68,0.15);color:#ef4444;border:1px solid rgba(239,68,68,0.3);padding:2px 5px;border-radius:3px;margin-left:0.5rem;font-weight:700;" title="Last candle in scan is ${Math.floor(barAge)}d old">Stale ⚠️</span>`;



        }



        const t1 = swingPickTarget(s.fib_tp1, s.target_1);



        const t2 = swingPickTarget(s.fib_tp2, s.target_2);



        const asOfLine = s.data_as_of



            ? `<div style="font-size: 0.70rem;color:var(--text-muted);margin-top:0.35rem;">Last bar: ${(() => { try { return new Date(s.data_as_of).toLocaleString(); } catch (e) { return s.data_as_of; } })()}</div>`



            : '';



        



        let sectorTagHTML = '';



        if (s.sector_tag) {



            const isTailwind = s.sector_tag.includes('TAILWIND');



            const isHeadwind = s.sector_tag.includes('HEADWIND');



            const secColor = isTailwind ? 'var(--green)' : isHeadwind ? 'var(--red)' : 'var(--text-muted)';



            const secBg = isTailwind ? 'rgba(16,185,129,0.1)' : isHeadwind ? 'rgba(239,68,68,0.1)' : 'rgba(255,255,255,0.05)';



            sectorTagHTML = `<div style="font-size: 0.72rem;color:${secColor};background:${secBg};padding:2px 6px;border-radius:4px;display:inline-block;margin-top:0.4rem;border:1px solid ${secColor}40;">${s.sector_tag}</div>`;



        }







        let slWarningHTML = '';



        if (s.sl_capped) {



            slWarningHTML = `<div style="font-size: 0.72rem;color:var(--red);margin-top:0.5rem;background:rgba(239,68,68,0.05);padding:4px 6px;border-radius:4px;border:1px solid rgba(239,68,68,0.2);">⚠️ ${s.sl_warning || 'SL Capped — reduce qty'}</div>`;



        }







        let volBadge = '';



        if (s.indicators && s.indicators.vol_ratio) {



            const volColor = s.indicators.vol_ratio >= 1.5 ? 'var(--green)' : s.indicators.vol_ratio >= 1.0 ? 'var(--text-primary)' : 'var(--text-muted)';



            volBadge = `<span style="font-size: 0.72rem;color:${volColor};border:1px solid var(--border-color);padding:2px 5px;border-radius:3px;">Vol: <b>${s.indicators.vol_ratio}x</b></span>`;



        }







        // Live price vs entry



        let ltpLine = '';



        if (s.current_price != null) {



            const devPct = s.price_vs_entry_pct ?? 0;



            const devSign = devPct >= 0 ? '+' : '';



            const devColor = Math.abs(devPct) > 3 ? 'var(--red)' : Math.abs(devPct) > 1.5 ? '#f59e0b' : 'var(--green)';



            const driftWarning = Math.abs(devPct) > 3



                ? ' — entry level may no longer be actionable'



                : '';



            ltpLine = `<div style="font-size: 0.72rem;margin-top:0.35rem;padding:3px 6px;border-radius:4px;background:rgba(99,102,241,0.08);border:1px solid var(--border-color,#374151);">



                LTP <strong style="font-family:var(--font-mono);">₹${s.current_price}</strong>



                <span style="color:${devColor};font-weight:700;margin-left:0.3rem;">(${devSign}${devPct.toFixed(1)}% vs entry)</span>



                <span style="color:var(--text-muted);font-size:0.6rem;">${driftWarning}</span>



            </div>`;



        }







        return `



        <div class="card" style="padding:1rem;border-top:2px solid ${dirColor};position:relative;overflow:hidden;">



            <div style="display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:0.75rem;">



                <div>



                    <div style="display:flex;align-items:center;flex-wrap:wrap;gap:0.5rem;">



                        <span style="font-weight:800;font-size:1.1rem;color:var(--text-primary);">${s.symbol}</span>



                        <span class="signal-badge ${dirClass}" style="font-size:0.7rem;padding:2px 8px;">${s.direction}</span>



                        ${staleBadge}



                        ${volBadge}



                    </div>



                    <div style="font-size:0.72rem;color:var(--text-muted);margin-top:3px;">${s.pattern}</div>



                    ${sectorTagHTML}



                </div>



                <div style="text-align:right;">



                    <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;letter-spacing:0.05em;" title="Confluence Score (0-100) — not a win guarantee">Setup Strength</div>



                    <div style="font-weight:800;font-size:1.2rem;color:${strengthColor};font-family:var(--font-mono);">${s.strength}</div>



                </div>



            </div>



            <!-- Strength bar -->



            <div style="height:4px;background:rgba(255,255,255,0.06);border-radius:2px;margin-bottom:0.75rem;">



                <div style="height:100%;width:${strengthPct}%;background:${strengthColor};border-radius:2px;transition:width 0.5s;"></div>



            </div>



            <!-- Levels -->



            <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:0.5rem;margin-bottom:0.25rem;">



                <div style="text-align:center;">



                    <div style="font-size: 0.70rem;color:var(--text-muted);text-transform:uppercase;">Entry</div>



                    <div style="font-weight:700;font-family:var(--font-mono);font-size:0.85rem;color:var(--text-primary);">₹${s.entry_zone}</div>



                </div>



                <div style="text-align:center;">



                    <div style="font-size: 0.70rem;color:var(--text-muted);text-transform:uppercase;">SL</div>



                    <div style="font-weight:700;font-family:var(--font-mono);font-size:0.85rem;color:var(--red);">₹${s.stop_loss}</div>



                </div>



                <div style="text-align:center;">



                    <div style="font-size: 0.70rem;color:var(--text-muted);text-transform:uppercase;" title="Target 1 (Fib if valid, else ATR-based)">T1</div>



                    <div style="font-weight:700;font-family:var(--font-mono);font-size:0.85rem;color:var(--green);">₹${t1}</div>



                </div>



                <div style="text-align:center;">



                    <div style="font-size: 0.70rem;color:var(--text-muted);text-transform:uppercase;" title="Target 2 (Fib if valid, else ATR-based)">T2</div>



                    <div style="font-weight:700;font-family:var(--font-mono);font-size:0.85rem;color:var(--green);">₹${t2}</div>



                </div>



            </div>



            ${ltpLine}



            ${asOfLine}



            ${slWarningHTML}



            <!-- Meta -->



            <div style="display:flex;justify-content:space-between;align-items:center;font-size:0.72rem;margin-top:0.75rem;">



                <div style="display:flex;gap:0.75rem;">



                    <span style="color:var(--text-muted);">R:R <b style="color:var(--text-primary);">${s.risk_reward}x</b></span>



                    <span style="color:var(--text-muted);">⏱ <b style="color:var(--text-primary);">${s.timeframe}</b></span>



                </div>



            </div>



            <!-- Description -->



            <div style="font-size:0.72rem;color:var(--text-muted);margin-top:0.5rem;line-height:1.4;border-top:1px solid var(--border-color,#374151);padding-top:0.5rem;">



                ${s.description}



            </div>



        </div>`;



    }).join('');



}







// ── Morning Shortlist & View Toggle ──────────────────────



function setSwingViewMode(mode) {



    const btnShortlist = document.getElementById('viewToggleShortlist');



    const btnAll = document.getElementById('viewToggleAll');



    const panel = document.getElementById('morningShortlistPanel');







    if (mode === 'shortlist') {



        if (btnShortlist) { btnShortlist.classList.add('active'); btnShortlist.style.background = ''; btnShortlist.style.color = ''; }



        if (btnAll) { btnAll.classList.remove('active'); btnAll.style.background = 'transparent'; btnAll.style.color = 'var(--text-muted)'; }



        if (panel) panel.style.display = 'block';



    } else {



        if (btnAll) { btnAll.classList.add('active'); btnAll.style.background = ''; btnAll.style.color = ''; }



        if (btnShortlist) { btnShortlist.classList.remove('active'); btnShortlist.style.background = 'transparent'; btnShortlist.style.color = 'var(--text-muted)'; }



        if (panel) panel.style.display = 'none';



    }



}







async function loadMorningShortlist() {



    const grid = document.getElementById('shortlistGrid');



    const tsEl = document.getElementById('shortlistTimestamp');



    if (!grid) return;



    grid.innerHTML = '<div class="loading-state"><div class="loader"></div><p>Loading morning shortlist...</p></div>';







    try {



        const res = await fetchWithTimeout(`${API}/api/swing/shortlist`, {}, 15000);

        if (!res.ok) throw new Error('HTTP ' + res.status);

        let data = {};



        try { data = await res.json(); } catch (_) { data = {}; }



        const setups = data.setups || [];



        if (tsEl) {



            tsEl.textContent = data.generated_at ? (() => { const d = new Date(data.generated_at); return !isNaN(d.getTime()) ? `Scan: ${d.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit' })}` : (data.scan_date || ''); })() : (data.scan_date || '');



        }



        if (!setups.length) {



            grid.innerHTML = `<div class="loading-state" style="padding:1.5rem;"><p style="font-size:0.85rem;color:var(--text-muted);">${_escHtml(data.message || 'No shortlist setups available yet.')}</p></div>`;



            return;



        }



        renderMorningShortlist(setups);



    } catch (err) {



        console.error('loadMorningShortlist error:', err);



        grid.innerHTML = '<div class="loading-state"><p style="color:var(--red);">Failed to load morning shortlist</p></div>';



    }



}







function renderMorningShortlist(setups) {



    const grid = document.getElementById('shortlistGrid');



    if (!grid) return;



    grid.innerHTML = setups.map(s => {



        const dirClass = s.direction === 'LONG' ? 'buy' : 'sell';



        const dirColor = s.direction === 'LONG' ? 'var(--green, #10b981)' : 'var(--red, #ef4444)';



        const gradeColor = s.grade === 'A' ? '#10b981' : s.grade === 'B' ? '#6366f1' : '#f59e0b';



        const t1 = s.target_1 || s.target || '—';



        const t2 = s.target_2 || '—';



        return `



        <div class="card" style="padding:1rem;border-top:2px solid ${dirColor};background:rgba(255,255,255,0.02);border-radius:8px;">



            <div style="display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:0.6rem;">



                <div>



                    <div style="display:flex;align-items:center;gap:0.5rem;">



                        <span style="font-weight:800;font-size:1.05rem;color:var(--text-primary);">${_escHtml(s.symbol)}</span>



                        <span class="signal-badge ${dirClass}" style="font-size: 0.72rem;padding:2px 6px;">${s.direction}</span>



                        <span style="font-size: 0.70rem;font-weight:700;padding:1px 6px;border-radius:4px;background:${gradeColor}20;color:${gradeColor};border:1px solid ${gradeColor}40;">Grade ${s.grade || 'A'}</span>



                    </div>



                    <div style="font-size:0.7rem;color:var(--text-muted);margin-top:2px;">${_escHtml(s.pattern || 'Swing Setup')}</div>



                </div>



                <div style="text-align:right;">



                    <div style="font-size: 0.70rem;color:var(--text-muted);" title="Confluence Score (0-100) — not a win guarantee">Setup Strength</div>



                    <div style="font-weight:800;font-size:1.1rem;color:${gradeColor};font-family:var(--font-mono);">${s.strength || s.score || 0}</div>



                </div>



            </div>



            <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:0.4rem;text-align:center;margin:0.5rem 0;background:rgba(0,0,0,0.15);padding:0.4rem;border-radius:6px;">



                <div><div style="font-size:0.6rem;color:var(--text-muted);">Entry</div><div style="font-weight:700;font-family:var(--font-mono);font-size:0.8rem;">₹${s.entry_zone || s.entry || 0}</div></div>



                <div><div style="font-size:0.6rem;color:var(--text-muted);">SL</div><div style="font-weight:700;font-family:var(--font-mono);font-size:0.8rem;color:var(--red);">₹${s.stop_loss || 0}</div></div>



                <div><div style="font-size:0.6rem;color:var(--text-muted);">T1</div><div style="font-weight:700;font-family:var(--font-mono);font-size:0.8rem;color:var(--green);">₹${t1}</div></div>



                <div><div style="font-size:0.6rem;color:var(--text-muted);">T2</div><div style="font-weight:700;font-family:var(--font-mono);font-size:0.8rem;color:var(--green);">₹${t2}</div></div>



            </div>



            <div style="display:flex;justify-content:space-between;align-items:center;margin-top:0.6rem;">



                <span style="font-size: 0.72rem;color:var(--text-muted);">R:R <b style="color:var(--text-primary);">${s.risk_reward || 0}x</b></span>



                <button type="button" class="btn btn-primary" onclick="event.stopPropagation();takePaperTrade('${_escHtml(s.symbol)}', '${s.direction}', ${Number(s.entry_zone || s.entry || 0)}, ${Number(s.stop_loss || 0)}, ${Number(s.target_1 || s.target || 0)}, ${Number(s.atr || 0)}, 'SWING', this)" style="font-size:0.7rem;padding:0.25rem 0.6rem;cursor:pointer;border-radius:4px;background:linear-gradient(135deg, #4f46e5 0%, #3b82f6 100%);color:#fff;border:none;font-weight:600;">⚡ Paper Trade</button>



            </div>



        </div>`;



    }).join('');



}







window.setSwingViewMode = setSwingViewMode;



window.loadMorningShortlist = loadMorningShortlist;















// ══════════════════════════════════════════════════════════



// ═══ INDEX MOVER TAB ═════════════════════════════════════



// ══════════════════════════════════════════════════════════







async function loadIndexMover() {



    const index = document.getElementById('indexMoverSelect')?.value || 'nifty50';



    const gainersEl = document.getElementById('idxTopGainers');



    const draggersEl = document.getElementById('idxTopDraggers');



    const moversBody = document.getElementById('idxMoversBody');







    gainersEl.innerHTML = '<div class="loading-state"><div class="loader"></div></div>';



    draggersEl.innerHTML = '<div class="loading-state"><div class="loader"></div></div>';



    moversBody.innerHTML = '<tr><td colspan="5" class="empty-row">Loading...</td></tr>';







    try {



        const res = await fetch(`${API}/api/index-mover/${index}`);



        const data = await res.json();







        if (data.error) {



            gainersEl.innerHTML = `<p style="color:var(--red);font-size:0.8rem;">${data.error}</p>`;



            return;



        }







        // KPIs



        document.getElementById('idxLevel').textContent = '₹' + (data.index_level || 0).toLocaleString('en-IN');



        const changePts = data.index_change_pts || 0;



        const changePct = data.index_pct || 0;



        const changeEl = document.getElementById('idxChange');



        changeEl.textContent = `${changePts >= 0 ? '+' : ''}${changePts.toFixed(1)}`;



        changeEl.style.color = changePts >= 0 ? 'var(--green)' : 'var(--red)';



        const pctEl = document.getElementById('idxPct');



        pctEl.textContent = `${changePct >= 0 ? '+' : ''}${changePct.toFixed(2)}%`;



        pctEl.style.color = changePct >= 0 ? 'var(--green)' : 'var(--red)';



        document.getElementById('idxUp').textContent = data.stocks_up || 0;



        document.getElementById('idxDown').textContent = data.stocks_down || 0;







        // Top Gainers



        const topG = data.top_gainers || [];



        if (topG.length) {



            const maxPts = Math.max(...topG.map(g => Math.abs(g.points)), 1);



            gainersEl.innerHTML = topG.map(g => `



                <div style="display:flex;align-items:center;gap:0.5rem;padding:0.45rem 0;border-bottom:1px solid var(--border-color,#374151);">



                    <span style="flex:0 0 80px;font-weight:700;font-size:0.85rem;">${g.symbol}</span>



                    <div style="flex:1;height:6px;background:rgba(255,255,255,0.06);border-radius:3px;">



                        <div style="height:100%;width:${Math.round(Math.abs(g.points)/maxPts*100)}%;background:var(--green);border-radius:3px;"></div>



                    </div>



                    <span style="font-family:var(--font-mono);font-size:0.82rem;font-weight:700;color:var(--green);min-width:60px;text-align:right;">+${g.points.toFixed(1)} pts</span>



                    <span style="font-family:var(--font-mono);font-size:0.72rem;color:var(--text-muted);min-width:50px;text-align:right;">${g.pct_change >= 0 ? '+' : ''}${g.pct_change.toFixed(1)}%</span>



                </div>



            `).join('');



        } else {



            gainersEl.innerHTML = '<p style="font-size:0.78rem;color:var(--text-muted);">No positive contributors</p>';



        }







        // Top Draggers



        const topD = data.top_draggers || [];



        if (topD.length) {



            const maxPts = Math.max(...topD.map(d => Math.abs(d.points)), 1);



            draggersEl.innerHTML = topD.map(d => `



                <div style="display:flex;align-items:center;gap:0.5rem;padding:0.45rem 0;border-bottom:1px solid var(--border-color,#374151);">



                    <span style="flex:0 0 80px;font-weight:700;font-size:0.85rem;">${d.symbol}</span>



                    <div style="flex:1;height:6px;background:rgba(255,255,255,0.06);border-radius:3px;">



                        <div style="height:100%;width:${Math.round(Math.abs(d.points)/maxPts*100)}%;background:var(--red);border-radius:3px;"></div>



                    </div>



                    <span style="font-family:var(--font-mono);font-size:0.82rem;font-weight:700;color:var(--red);min-width:60px;text-align:right;">${d.points.toFixed(1)} pts</span>



                    <span style="font-family:var(--font-mono);font-size:0.72rem;color:var(--text-muted);min-width:50px;text-align:right;">${d.pct_change.toFixed(1)}%</span>



                </div>



            `).join('');



        } else {



            draggersEl.innerHTML = '<p style="font-size:0.78rem;color:var(--text-muted);">No negative contributors</p>';



        }







        // Full movers table



        const movers = data.movers || [];



        if (movers.length) {



            moversBody.innerHTML = movers.map(m => {



                const dirIcon = m.direction === 'UP' ? '▲' : m.direction === 'DOWN' ? '▼' : '—';



                const dirColor = m.direction === 'UP' ? 'var(--green)' : m.direction === 'DOWN' ? 'var(--red)' : 'var(--text-muted)';



                return `<tr>



                    <td style="font-weight:700;">${m.symbol}</td>



                    <td style="font-family:var(--font-mono);font-size:0.82rem;">${m.weight.toFixed(1)}%</td>



                    <td style="font-family:var(--font-mono);color:${dirColor};">${m.pct_change >= 0 ? '+' : ''}${m.pct_change.toFixed(2)}%</td>



                    <td style="font-family:var(--font-mono);font-weight:700;color:${dirColor};">${m.points >= 0 ? '+' : ''}${m.points.toFixed(1)}</td>



                    <td style="color:${dirColor};font-weight:700;">${dirIcon} ${m.direction}</td>



                </tr>`;



            }).join('');



        }







    } catch (err) {



        console.error('Index mover error:', err);



        gainersEl.innerHTML = '<p style="color:var(--red);font-size:0.8rem;">Failed to load index data</p>';



        draggersEl.innerHTML = '';



    }



}











// ══════════════════════════════════════════════════════════



// ═══ BREAKOUT SCANNER TAB ════════════════════════════════



// ══════════════════════════════════════════════════════════







let _breakoutData = null;  // Cached for filtering







async function loadBreakouts() {



    const body = document.getElementById('breakoutsBody');



    body.innerHTML = '<tr><td colspan="10" class="empty-row"><div class="loader" style="margin:0 auto;"></div> Scanning for breakouts...</td></tr>';







    try {
        const res = await fetchWithTimeout(`${API}/api/breakouts`, {}, 25000);
        if (!res.ok) {
            throw new Error(`HTTP ${res.status}`);
        }
        _breakoutData = await res.json();
        if (_breakoutData.error) {
            throw new Error(_breakoutData.error);
        }







        // KPIs



        document.getElementById('boTotal').textContent = _breakoutData.total_breakouts || 0;



        document.getElementById('boGradeA').textContent = _breakoutData.grade_a_count || 0;



        document.getElementById('boGradeB').textContent = _breakoutData.grade_b_count || 0;



        const w52 = (_breakoutData.week_52_high || []).length + (_breakoutData.week_52_low || []).length;



        document.getElementById('bo52W').textContent = w52;







        renderBreakoutsTable(_breakoutData.all || []);







    } catch (err) {
        console.error('Breakout scanner error:', err);
        body.innerHTML = `<tr><td colspan="10" class="empty-row" style="color:var(--red);padding:2rem;">
            <div style="font-size:1.05rem;font-weight:700;margin-bottom:6px;">⚠️ Breakout Scanner Telemetry Unavailable (${_escHtml(err.message)})</div>
            <div style="font-size:0.75rem;color:var(--text-muted);margin-bottom:12px;">Upstream market scanner service temporarily degraded or rate-limited. Preserving capital rules.</div>
            <button class="btn btn-secondary" onclick="loadBreakouts()" style="font-size:0.75rem;padding:4px 12px;border-radius:4px;cursor:pointer;">🔄 Retry Telemetry</button>
        </td></tr>`;
    }



}







function filterBreakouts(filter) {



    // Update active button



    document.querySelectorAll('#breakoutsTab .toggle-btn').forEach(b => b.classList.remove('active'));



    const btnMap = {



        'all': 'boFilterAll',



        'bullish_10d': 'boFilter10H',



        'bearish_10d': 'boFilter10L',



        'bullish_50d': 'boFilter50H',



        'bearish_50d': 'boFilter50L',



        '52w': 'boFilter52W',



    };



    const btn = document.getElementById(btnMap[filter]);



    if (btn) btn.classList.add('active');







    if (!_breakoutData) return;







    let filtered;



    if (filter === 'all') {



        filtered = _breakoutData.all || [];



    } else if (filter === '52w') {



        filtered = [...(_breakoutData.week_52_high || []), ...(_breakoutData.week_52_low || [])];



    } else {



        filtered = _breakoutData[filter] || [];



    }







    renderBreakoutsTable(filtered);



}







function renderBreakoutsTable(breakouts) {



    const body = document.getElementById('breakoutsBody');







    if (!breakouts.length) {



        body.innerHTML = '<tr><td colspan="10" class="empty-row">No breakouts found in this category</td></tr>';



        return;



    }







    body.innerHTML = breakouts.map(b => {



        const dirColor = b.direction === 'BULLISH' ? 'var(--green)' : 'var(--red)';



        const dirIcon = b.direction === 'BULLISH' ? '▲' : '▼';







        const gradeColor = {A: '#10b981', B: '#6366f1', C: '#f59e0b'}[b.grade] || '#6b7280';



        const gradeBg = {A: 'rgba(16,185,129,0.12)', B: 'rgba(99,102,241,0.12)', C: 'rgba(245,158,11,0.12)'}[b.grade] || 'rgba(107,114,128,0.1)';







        const typeLabel = {



            '10D_HIGH': '10D High',



            '10D_LOW': '10D Low',



            '50D_HIGH': '50D High',



            '50D_LOW': '50D Low',



            '52W_HIGH': '52W High',



            '52W_LOW': '52W Low',



        }[b.breakout_type] || b.breakout_type;







        // Strength bar



        const strengthPct = Math.min(100, b.strength_score);



        const strengthColor = b.strength_score >= 75 ? '#10b981' : b.strength_score >= 50 ? '#6366f1' : '#f59e0b';







        return `<tr>



            <td style="font-weight:700;">${b.symbol}</td>



            <td style="font-size:0.78rem;">${typeLabel}</td>



            <td style="color:${dirColor};font-weight:700;">${dirIcon} ${b.direction}</td>



            <td><span style="background:${gradeBg};color:${gradeColor};padding:2px 8px;border-radius:4px;font-weight:700;font-size:0.72rem;">${b.grade}</span></td>



            <td style="font-family:var(--font-mono);">₹${b.ltp.toLocaleString('en-IN')}</td>



            <td style="font-family:var(--font-mono);">₹${b.breakout_level.toLocaleString('en-IN')}</td>



            <td style="font-family:var(--font-mono);color:${dirColor};">${b.distance_pct.toFixed(1)}%</td>



            <td style="font-family:var(--font-mono);${b.volume_ratio >= 1.5 ? 'color:var(--green);font-weight:700;' : ''}">${b.volume_ratio.toFixed(1)}x</td>



            <td>



                <div style="display:flex;align-items:center;gap:0.4rem;">



                    <div style="flex:1;height:5px;background:rgba(255,255,255,0.06);border-radius:3px;min-width:40px;">



                        <div style="height:100%;width:${strengthPct}%;background:${strengthColor};border-radius:3px;"></div>



                    </div>



                    <span style="font-family:var(--font-mono);font-size:0.78rem;font-weight:700;color:${strengthColor};">${b.strength_score}</span>



                </div>



            </td>



        </tr>`;



    }).join('');



}











// ── Intraday Strategy Engine Tab ────────────────────────

const _ID_STRAT_COLORS = {
    ORB: { bg: "rgba(99,102,241,0.15)", color: "#a5b4fc", border: "rgba(99,102,241,0.4)" },
    VWAP: { bg: "rgba(59,130,246,0.15)", color: "#60a5fa", border: "rgba(59,130,246,0.4)" },
    VWAP_REV: { bg: "rgba(245,158,11,0.15)", color: "#fbbf24", border: "rgba(245,158,11,0.4)" },
    CPR: { bg: "rgba(14,165,233,0.15)", color: "#38bdf8", border: "rgba(14,165,233,0.4)" },
    SUPERTREND: { bg: "rgba(34,197,94,0.15)", color: "#4ade80", border: "rgba(34,197,94,0.4)" },
    EMA: { bg: "rgba(168,85,247,0.15)", color: "#c084fc", border: "rgba(168,85,247,0.4)" },
    RSI: { bg: "rgba(236,72,153,0.15)", color: "#f472b6", border: "rgba(236,72,153,0.4)" },
    GAP_GO: { bg: "rgba(234,179,8,0.15)", color: "#facc15", border: "rgba(234,179,8,0.4)" },
    MOMENTUM: { bg: "rgba(249,115,22,0.15)", color: "#fb923c", border: "rgba(249,115,22,0.4)" },
    RANGE_BREAK: { bg: "rgba(236,72,153,0.15)", color: "#f472b6", border: "rgba(236,72,153,0.4)" }
};

let _intradayAllSigs = [];
let _intradaySession = null;
let _intradayNiftyContext = null;
let _intradayDataStatus = "DELAYED";
let _intradayCurrentView = "table"; // "table" or "cards"
let _intradayFilterDir = "all"; // "all", "LONG", "SHORT"
let _intradayFilterStrat = "all";
let _intradayFilterConf = "all"; // "all", "70", "80"
let _intradaySearchQuery = "";
let _intradayDensityCompact = true;
let _intradayDrawerChart = null;

function _updateIntradayKpis(sigs, session, niftyContext, dataStatus) {
    sigs = sigs || [];
    const total = sigs.length;
    const longCount = sigs.filter(s => (s.direction || "").toUpperCase() === "LONG").length;
    const shortCount = sigs.filter(s => (s.direction || "").toUpperCase() === "SHORT").length;

    const scores = sigs.map(s => Number(s.confluence_score ?? s.score ?? 0)).filter(n => !isNaN(n) && n > 0);
    const avgScore = scores.length ? (scores.reduce((a, b) => a + b, 0) / scores.length).toFixed(1) + "%" : "—";
    const topScore = scores.length ? Math.max(...scores).toFixed(1) + "%" : "—";

    const tEl = document.getElementById("idKpiTotal");
    const lEl = document.getElementById("idKpiLong");
    const sEl = document.getElementById("idKpiShort");
    const aEl = document.getElementById("idKpiScore") || document.getElementById("idKpiAvgScore");
    const topEl = document.getElementById("idKpiTopScore");
    const sessEl = document.getElementById("idKpiSession");
    const regEl = document.getElementById("idKpiRegime");
    const feedEl = document.getElementById("idKpiFeed");

    if (tEl) tEl.textContent = total;
    if (lEl) lEl.textContent = longCount;
    if (sEl) sEl.textContent = shortCount;
    if (aEl) aEl.textContent = avgScore;
    if (topEl) topEl.textContent = topScore;

    // Session badge & KPI
    if (session) {
        if (sessEl) {
            sessEl.textContent = session.session_label || session.state || "—";
            sessEl.style.color = session.status_color || "var(--text-1)";
        }
        const badgeTxt = document.getElementById("idSessionText");
        const badgeDot = document.getElementById("idSessionDot");
        if (badgeTxt) badgeTxt.textContent = (session.session_label || session.state || "UNKNOWN").toUpperCase();
        if (badgeDot && session.status_color) badgeDot.style.background = session.status_color;
    }

    // Regime KPI
    if (niftyContext && regEl) {
        const trend = niftyContext.trend || "NEUTRAL";
        const regime = niftyContext.regime || "NORMAL";
        regEl.textContent = `${trend} · ${regime}`;
        regEl.style.color = trend === "BULLISH" ? "var(--green)" : (trend === "BEARISH" ? "var(--red)" : "var(--text-muted)");
    }

    // Feed Quality KPI (Strict Truthful Freshness: Dynamic Feed Awareness)
    const isLive = Boolean(
        _currentFeedStatus && (
            _currentFeedStatus.state === 'LIVE' ||
            _currentFeedStatus.quote_state === 'LIVE' ||
            _currentFeedStatus.source === 'LIVE_TV' ||
            _currentFeedStatus.source === 'LIVE_NSE' ||
            _currentFeedStatus.source === 'SHOONYA' ||
            _currentFeedStatus.source === 'SHOONYA_LIVE' ||
            String(_currentFeedStatus.source || '').toUpperCase().includes('SHOONYA') ||
            _currentFeedStatus.data_delay_minutes === 0
        )
    );
    if (feedEl) {
        if (isLive) {
            feedEl.textContent = "LIVE NSE (REALTIME)";
            feedEl.style.color = "#10b981";
        } else {
            feedEl.textContent = "15M DELAYED (NSE)";
            feedEl.style.color = "#38bdf8";
        }
    }
    const dataFeedBadgeEl = document.getElementById("idDataFeedBadge");
    if (dataFeedBadgeEl) {
        if (isLive) {
            dataFeedBadgeEl.textContent = "LIVE NSE (REALTIME)";
            dataFeedBadgeEl.style.color = "#10b981";
            dataFeedBadgeEl.style.borderColor = "rgba(16,185,129,0.35)";
            dataFeedBadgeEl.style.background = "rgba(16,185,129,0.12)";
        } else {
            dataFeedBadgeEl.textContent = "15M DELAYED (NSE)";
            dataFeedBadgeEl.style.color = "#60a5fa";
            dataFeedBadgeEl.style.borderColor = "rgba(59,130,246,0.3)";
            dataFeedBadgeEl.style.background = "rgba(59,130,246,0.12)";
        }
    }
}

function setIntradayView(view) {
    _intradayCurrentView = view;
    const btnTable = document.getElementById("idBtnViewTable");
    const btnCards = document.getElementById("idBtnViewCards");
    const tableWrap = document.getElementById("intradayTableViewWrap");
    const cardsWrap = document.getElementById("intradayGrid");

    if (btnTable) btnTable.classList.toggle("active", view === "table");
    if (btnCards) btnCards.classList.toggle("active", view === "cards");

    if (tableWrap) tableWrap.style.display = view === "table" ? "block" : "none";
    if (cardsWrap) cardsWrap.style.display = view === "cards" ? "grid" : "none";

    applyIntradayFilters();
}

function toggleIntradayDensity() {
    _intradayDensityCompact = !_intradayDensityCompact;
    const btn = document.getElementById("idBtnDensity");
    if (btn) btn.textContent = _intradayDensityCompact ? "Compact" : "Comfortable";

    const table = document.getElementById("intradayTable");
    if (table) {
        table.querySelectorAll("th, td").forEach(cell => {
            cell.style.padding = _intradayDensityCompact ? "0.45rem 0.65rem" : "0.75rem 0.95rem";
        });
    }
}

function setIntradayDir(dir) {
    _intradayFilterDir = dir;
    document.querySelectorAll("#intradayFilterToolbar [data-dir]").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.dir === dir);
    });
    applyIntradayFilters();
}

function setIntradayConf(conf) {
    _intradayFilterConf = conf;
    document.querySelectorAll("#intradayFilterToolbar [data-conf]").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.conf === conf);
    });
    applyIntradayFilters();
}

function filterIntradayStrat(strat) {
    _intradayFilterStrat = strat;
    document.querySelectorAll("#intradayStratFilter [data-strat]").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.strat === strat);
    });
    applyIntradayFilters();
}

function resetIntradayFilters() {
    _intradayFilterDir = "all";
    _intradayFilterStrat = "all";
    _intradayFilterConf = "all";
    _intradaySearchQuery = "";

    const searchInput = document.getElementById("idSearchInput");
    if (searchInput) searchInput.value = "";

    document.querySelectorAll("#intradayFilterToolbar [data-dir]").forEach(b => b.classList.toggle("active", b.dataset.dir === "all"));
    document.querySelectorAll("#intradayFilterToolbar [data-conf]").forEach(b => b.classList.toggle("active", b.dataset.conf === "all"));
    document.querySelectorAll("#intradayStratFilter [data-strat]").forEach(b => b.classList.toggle("active", b.dataset.strat === "all"));

    applyIntradayFilters();
}

function applyIntradayFilters() {
    const searchInput = document.getElementById("idSearchInput");
    _intradaySearchQuery = (searchInput ? searchInput.value : "").trim().toUpperCase();

    let filtered = _intradayAllSigs || [];

    // Filter by Strategy
    if (_intradayFilterStrat && _intradayFilterStrat !== "all") {
        filtered = filtered.filter(s => (s.strategy || "").toUpperCase() === _intradayFilterStrat.toUpperCase());
    }

    // Filter by Direction
    if (_intradayFilterDir && _intradayFilterDir !== "all") {
        filtered = filtered.filter(s => (s.direction || "").toUpperCase() === _intradayFilterDir.toUpperCase());
    }

    // Filter by Confluence Score
    if (_intradayFilterConf === "70") {
        filtered = filtered.filter(s => Number(s.confluence_score ?? s.score ?? 0) >= 70);
    } else if (_intradayFilterConf === "80") {
        filtered = filtered.filter(s => Number(s.confluence_score ?? s.score ?? 0) >= 80);
    }

    // Filter by Search query
    if (_intradaySearchQuery) {
        filtered = filtered.filter(s => (s.symbol || "").toUpperCase().includes(_intradaySearchQuery));
    }

    if (_intradayCurrentView === "table") {
        _renderIntradayTable(filtered);
    } else {
        _renderIntradayCards(filtered);
    }
}

function renderIntradayGrid(sigs) {
    _intradayAllSigs = sigs || [];
    _updateIntradayKpis(_intradayAllSigs, _intradaySession, _intradayNiftyContext, _intradayDataStatus);
    applyIntradayFilters();
}

function _renderIntradayTable(sigs) {
    const tbody = document.getElementById("intradayTableBody");
    if (!tbody) return;

    if (!sigs || !sigs.length) {
        const total = (_intradayAllSigs || []).length;
        const msg = total > 0
            ? `No signals match current filter. (${total} available in latest snapshot)`
            : "No intraday signals found in latest snapshot. Run a fresh scan or check back during active session.";
        tbody.innerHTML = `<tr><td colspan="15" style="text-align:center;padding:2.5rem;color:var(--text-muted);">${msg}</td></tr>`;
        return;
    }

    const pad = _intradayDensityCompact ? "0.45rem 0.65rem" : "0.75rem 0.95rem";

    tbody.innerHTML = sigs.map((s, idx) => {
        const dir = (s.direction || "").toUpperCase();
        const dirColor = dir === "LONG" ? "var(--green)" : "var(--red)";
        const dirBg = dir === "LONG" ? "rgba(16,185,129,0.12)" : "rgba(239,68,68,0.12)";
        const dirBorder = dir === "LONG" ? "rgba(16,185,129,0.35)" : "rgba(239,68,68,0.35)";

        const stc = _ID_STRAT_COLORS[s.strategy] || { bg: "rgba(148,163,184,0.15)", color: "var(--text-2)", border: "var(--border-subtle)" };
        const score = Number(s.confluence_score ?? s.score ?? 0);
        const scoreColor = score >= 80 ? "var(--bull)" : (score >= 65 ? "var(--accent-brand)" : "var(--warn)");

        const ltpTxt = s.ltp != null ? "₹" + Number(s.ltp).toFixed(2) : (s.entry != null ? "₹" + Number(s.entry).toFixed(2) : "—");
        const entryFmt = s.entry != null ? "₹" + Number(s.entry).toFixed(2) : "—";
        const slFmt = s.stop_loss != null ? "₹" + Number(s.stop_loss).toFixed(2) : "—";
        const t1Fmt = s.target_1 != null ? "₹" + Number(s.target_1).toFixed(2) : (s.target != null ? "₹" + Number(s.target).toFixed(2) : "—");
        const t2Fmt = s.target_2 != null ? "₹" + Number(s.target_2).toFixed(2) : "—";

        const rr = Number(s.risk_reward || 0);
        const rrTxt = Number.isFinite(rr) && rr > 0 ? rr.toFixed(2) + "x" : "—";
        const rvolTxt = s.rvol != null ? Number(s.rvol).toFixed(1) + "x" : "—";

        const isExpired = !!s.is_expired;
        const statusBadge = isExpired
            ? `<span style="font-size: 0.70rem;padding:2px 6px;border-radius:4px;background:rgba(148,163,184,0.12);color:var(--text-2);border:1px solid var(--border-subtle);">EXPIRED</span>`
            : `<span style="font-size: 0.70rem;padding:2px 6px;border-radius:4px;background:rgba(16,185,129,0.12);color:var(--green);border:1px solid rgba(16,185,129,0.35);">ACTIVE</span>`;

        const isCrypto = (s.symbol || "").includes("/");
        const feedBadge = isCrypto
            ? `<span style="font-size: 0.70rem;padding:2px 6px;border-radius:4px;background:var(--info-soft);color:var(--info);border:1px solid var(--border-accent);">CRYPTO 24/7</span>`
            : `<span style="font-size: 0.70rem;padding:2px 6px;border-radius:4px;background:var(--info-soft);color:var(--info);border:1px solid var(--border-accent);">15m DELAYED</span>`;

        const classification = s.classification || (dir === "LONG" ? (score >= 80 ? "STRONG LONG" : "LONG") : (score >= 80 ? "STRONG SHORT" : "SHORT"));

        return `
            <tr style="border-bottom:1px solid var(--border-subtle);transition:background 0.15s;cursor:pointer;" onmouseover="this.style.background='var(--surface-2)'" onmouseout="this.style.background='transparent'" onclick="openIntradayDrawer('${_escHtml(s.symbol)}')">
                <td style="padding:${pad};color:var(--text-muted);font-weight:700;font-family:var(--font-mono);">${s.rank || (idx + 1)}</td>
                <td style="padding:${pad};">
                    <div style="font-weight:800;font-size:0.85rem;color:var(--text-1);">${_escHtml(s.symbol)}</div>
                    <div style="font-size: 0.72rem;color:var(--text-muted);">${_escHtml(s.market || "NSE")}</div>
                </td>
                <td style="padding:${pad};">
                    <span style="font-size: 0.72rem;font-weight:800;padding:2px 7px;border-radius:4px;background:${dirBg};color:${dirColor};border:1px solid ${dirBorder};">${_escHtml(classification)}</span>
                </td>
                <td style="padding:${pad};">
                    <span style="font-size: 0.72rem;font-weight:700;padding:2px 7px;border-radius:4px;background:${stc.bg};color:${stc.color};border:1px solid ${stc.border};">${_escHtml(s.strategy)}</span>
                </td>
                <td style="padding:${pad};">
                    <div style="display:flex;align-items:center;gap:6px;">
                        <span style="font-weight:800;font-family:var(--font-mono);color:${scoreColor};font-size:0.82rem;">${score.toFixed(1)}%</span>
                        <div style="flex:1;height:5px;background:var(--border-subtle);border-radius:3px;overflow:hidden;min-width:40px;">
                            <div style="height:100%;width:${Math.min(100, score)}%;background:${scoreColor};border-radius:3px;"></div>
                        </div>
                    </div>
                </td>
                <td style="padding:${pad};font-family:var(--font-mono);font-weight:700;color:var(--text-1);">${ltpTxt}</td>
                <td style="padding:${pad};font-family:var(--font-mono);color:var(--text-primary);">${entryFmt}</td>
                <td style="padding:${pad};font-family:var(--font-mono);color:var(--red);">${slFmt}</td>
                <td style="padding:${pad};font-family:var(--font-mono);color:var(--green);">${t1Fmt}</td>
                <td style="padding:${pad};font-family:var(--font-mono);color:var(--green);">${t2Fmt}</td>
                <td style="padding:${pad};font-family:var(--font-mono);font-weight:700;color:var(--text-2);">${rrTxt}</td>
                <td style="padding:${pad};font-family:var(--font-mono);">${rvolTxt}</td>
                <td style="padding:${pad};">${feedBadge}</td>
                <td style="padding:${pad};">${statusBadge}</td>
                <td style="padding:${pad};text-align:right;" onclick="event.stopPropagation();">
                    <div style="display:inline-flex;gap:4px;">
                        <button type="button" class="btn btn-secondary" onclick="openIntradayDrawer('${_escHtml(s.symbol)}')" style="font-size: 0.72rem;padding:0.22rem 0.5rem;" title="View Confluence Breakdown & Chart">🔍</button>
                        <button type="button" class="btn btn-primary" onclick="takePaperTrade('${_escHtml(s.symbol)}', '${_escHtml(s.direction)}', ${Number(s.entry || 0)}, ${Number(s.stop_loss || 0)}, ${Number(s.target_1 || s.target || 0)}, ${Number(s.atr || 0)}, '${_escHtml(s.strategy || "INTRADAY")}', this)" style="font-size: 0.72rem;padding:0.22rem 0.55rem;background:linear-gradient(135deg,#4f46e5 0%,#3b82f6 100%);color:#fff;border:none;border-radius:4px;font-weight:700;">⚡ Trade</button>
                    </div>
                </td>
            </tr>
        `;
    }).join("");
}

function _renderIntradayCards(sigs) {
    const grid = document.getElementById("intradayGrid");
    if (!grid) return;

    if (!sigs || !sigs.length) {
        const total = (_intradayAllSigs || []).length;
        if (total > 0) {
            grid.innerHTML = `<div class="loading-state" style="grid-column:1/-1;"><p style="color:var(--text-muted);font-size:0.85rem;">No signals match current filter. ${total} signal(s) available in latest scan.</p><p style="margin-top:0.5rem;"><button type="button" onclick="resetIntradayFilters()" class="btn btn-secondary" style="font-size:0.75rem;padding:0.3rem 0.65rem;">Show All</button></p></div>`;
        } else {
            grid.innerHTML = '<div class="loading-state" style="grid-column:1/-1;"><p style="color:var(--text-muted);font-size:0.85rem;">No intraday signals in latest snapshot. Run a fresh scan or check back during market hours.</p></div>';
        }
        return;
    }

    grid.innerHTML = sigs.map(s => {
        const dir = (s.direction || "").toUpperCase();
        const dirColor = dir === "LONG" ? "var(--green)" : "var(--red)";
        const dirBg = dir === "LONG" ? "rgba(16,185,129,0.12)" : "rgba(239,68,68,0.12)";
        const dirBorder = dir === "LONG" ? "rgba(16,185,129,0.4)" : "rgba(239,68,68,0.4)";

        const stc = _ID_STRAT_COLORS[s.strategy] || { bg: "rgba(148,163,184,0.15)", color: "#cbd5e1", border: "rgba(148,163,184,0.3)" };
        const score = Number(s.confluence_score ?? s.score ?? 0);
        const scoreColor = score >= 80 ? "#10b981" : (score >= 65 ? "#818cf8" : "#f59e0b");

        const rr = Number(s.risk_reward || 0);
        const rrTxt = Number.isFinite(rr) && rr > 0 ? rr.toFixed(2) + "x" : "—";
        const entryFmt = s.entry != null ? "₹" + Number(s.entry).toFixed(2) : "—";
        const slFmt = s.stop_loss != null ? "₹" + Number(s.stop_loss).toFixed(2) : "—";
        const tgtFmt = s.target_1 != null ? "₹" + Number(s.target_1).toFixed(2) : (s.target != null ? "₹" + Number(s.target).toFixed(2) : "—");

        const rvolBadge = s.rvol != null
            ? `<span style="font-size: 0.72rem;font-weight:700;padding:2px 6px;border-radius:4px;background:rgba(59,130,246,0.15);color:#60a5fa;border:1px solid rgba(59,130,246,0.35);">RVOL ${Number(s.rvol).toFixed(1)}x</span>`
            : "";

        return `
            <div class="card" style="padding:1rem;border-top:2px solid ${dirColor};transition:transform 0.15s,box-shadow 0.15s;cursor:pointer;" onclick="openIntradayDrawer('${_escHtml(s.symbol)}')">
                <div style="display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:0.6rem;">
                    <div>
                        <div style="display:flex;align-items:center;gap:0.4rem;flex-wrap:wrap;">
                            <strong style="font-size:1.05rem;color:var(--text-primary);">${_escHtml(s.symbol)}</strong>
                            <span style="font-size: 0.72rem;font-weight:800;padding:2px 7px;border-radius:4px;background:${dirBg};color:${dirColor};border:1px solid ${dirBorder};">${_escHtml(s.classification || dir)}</span>
                            <span style="font-size: 0.72rem;font-weight:700;padding:2px 7px;border-radius:4px;background:${stc.bg};color:${stc.color};border:1px solid ${stc.border};">${_escHtml(s.strategy)}</span>
                            ${rvolBadge}
                        </div>
                    </div>
                    <div style="text-align:right;">
                        <div style="font-size:0.6rem;color:var(--text-muted);text-transform:uppercase;">Confluence</div>
                        <div style="font-size:1.1rem;font-weight:800;color:${scoreColor};font-family:var(--font-mono);">${score.toFixed(1)}%</div>
                    </div>
                </div>

                <div style="height:4px;background:rgba(255,255,255,0.06);border-radius:2px;margin-bottom:0.7rem;overflow:hidden;">
                    <div style="height:100%;width:${Math.min(100, score)}%;background:${scoreColor};border-radius:2px;"></div>
                </div>

                <p style="font-size:0.7rem;color:var(--text-muted);margin:0 0 0.65rem;line-height:1.45;">${_escHtml(s.why_ranked || s.rationale || "")}</p>

                <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:0.5rem;margin-bottom:0.5rem;">
                    <div style="text-align:center;padding:0.35rem;background:rgba(255,255,255,0.03);border-radius:6px;">
                        <div style="font-size: 0.70rem;color:var(--text-muted);text-transform:uppercase;">Entry</div>
                        <div style="font-weight:700;font-family:var(--font-mono);font-size:0.85rem;color:var(--text-primary);">${entryFmt}</div>
                    </div>
                    <div style="text-align:center;padding:0.35rem;background:rgba(239,68,68,0.06);border-radius:6px;">
                        <div style="font-size: 0.70rem;color:var(--text-muted);text-transform:uppercase;">SL</div>
                        <div style="font-weight:700;font-family:var(--font-mono);font-size:0.85rem;color:var(--red);">${slFmt}</div>
                    </div>
                    <div style="text-align:center;padding:0.35rem;background:rgba(16,185,129,0.06);border-radius:6px;">
                        <div style="font-size: 0.70rem;color:var(--text-muted);text-transform:uppercase;">Target 1</div>
                        <div style="font-weight:700;font-family:var(--font-mono);font-size:0.85rem;color:var(--green);">${tgtFmt}</div>
                    </div>
                </div>

                <div style="display:flex;justify-content:space-between;align-items:center;margin-top:0.65rem;padding-top:0.5rem;border-top:1px solid rgba(255,255,255,0.06);">
                    <span style="font-size:0.7rem;color:var(--text-muted);">R:R <strong style="color:var(--text-primary);">${rrTxt}</strong></span>
                    <button type="button" class="btn btn-primary" onclick="event.stopPropagation();takePaperTrade('${_escHtml(s.symbol)}', '${_escHtml(s.direction)}', ${Number(s.entry || 0)}, ${Number(s.stop_loss || 0)}, ${Number(s.target_1 || s.target || 0)}, ${Number(s.atr || 0)}, '${_escHtml(s.strategy || "INTRADAY")}', this)" style="font-size:0.72rem;padding:0.3rem 0.7rem;background:linear-gradient(135deg,#4f46e5 0%,#3b82f6 100%);color:#fff;border:none;border-radius:4px;font-weight:600;">⚡ Paper Trade</button>
                </div>
            </div>`;
    }).join("");
}

async function openIntradayDrawer(symbol) {
    const s = (_intradayAllSigs || []).find(item => item.symbol === symbol);
    if (!s) return;

    const drawer = document.getElementById("intradayDrawer");
    const backdrop = document.getElementById("intradayDrawerBackdrop");
    if (!drawer) return;

    drawer.style.display = "block";
    if (backdrop) backdrop.style.display = "block";

    // Header info
    const symEl = document.getElementById("idDrawerSymbol");
    const dirEl = document.getElementById("idDrawerDirection");
    const stratEl = document.getElementById("idDrawerStrategy");
    const ltpEl = document.getElementById("idDrawerLtp");
    const validEl = document.getElementById("idDrawerValidUntil");

    if (symEl) symEl.textContent = s.symbol;
    if (dirEl) {
        dirEl.textContent = s.classification || s.direction;
        const isLong = (s.direction || "").toUpperCase() === "LONG";
        dirEl.style.background = isLong ? "rgba(16,185,129,0.15)" : "rgba(239,68,68,0.15)";
        dirEl.style.color = isLong ? "var(--green)" : "var(--red)";
        dirEl.style.border = isLong ? "1px solid rgba(16,185,129,0.35)" : "1px solid rgba(239,68,68,0.35)";
    }
    if (stratEl) {
        stratEl.textContent = s.strategy;
        const stc = _ID_STRAT_COLORS[s.strategy] || { bg: "rgba(148,163,184,0.15)", color: "#cbd5e1", border: "rgba(148,163,184,0.3)" };
        stratEl.style.background = stc.bg;
        stratEl.style.color = stc.color;
        stratEl.style.border = `1px solid ${stc.border}`;
    }
    if (ltpEl) ltpEl.textContent = s.ltp != null ? "₹" + Number(s.ltp).toFixed(2) : (s.entry ? "₹" + Number(s.entry).toFixed(2) : "—");
    if (validEl) validEl.textContent = s.valid_until || "End of Session (15:15 IST)";

    // Execution Levels
    const entryEl = document.getElementById("idDrawerEntry");
    const slEl = document.getElementById("idDrawerSL");
    const t1El = document.getElementById("idDrawerT1");
    const t2El = document.getElementById("idDrawerT2");

    if (entryEl) entryEl.textContent = s.entry != null ? "₹" + Number(s.entry).toFixed(2) : "—";
    if (slEl) slEl.textContent = s.stop_loss != null ? "₹" + Number(s.stop_loss).toFixed(2) : "—";
    if (t1El) t1El.textContent = s.target_1 != null ? "₹" + Number(s.target_1).toFixed(2) : (s.target != null ? "₹" + Number(s.target).toFixed(2) : "—");
    if (t2El) t2El.textContent = s.target_2 != null ? "₹" + Number(s.target_2).toFixed(2) : "—";

    // Score Value
    const scoreValEl = document.getElementById("idDrawerScoreVal");
    const scoreNum = Number(s.confluence_score ?? s.score ?? 0);
    if (scoreValEl) scoreValEl.textContent = scoreNum.toFixed(1);

    // Confluence Factors breakdown
    const factorListEl = document.getElementById("idDrawerFactorList");
    if (factorListEl && s.factors) {
        let factorArr = [];
        if (Array.isArray(s.factors)) {
            factorArr = s.factors;
        } else if (typeof s.factors === "object") {
            const factorDefs = [
                { key: "strategy_confluence", name: "Strategy Confluence", max: 30 },
                { key: "trend_alignment", name: "Trend Alignment", max: 20 },
                { key: "volume_rvol", name: "Volume & RVOL", max: 15 },
                { key: "index_regime", name: "NIFTY Regime Confluence", max: 15 },
                { key: "risk_reward", name: "Risk / Reward Ratio", max: 10 },
                { key: "adx_strength", name: "ADX Volatility & Strength", max: 10 }
            ];
            factorArr = factorDefs.map(fd => ({
                name: fd.name,
                score: Number(s.factors[fd.key] || 0),
                max: fd.max,
                status: "NEUTRAL",
                detail: ""
            }));
        }

        factorListEl.innerHTML = factorArr.map(f => {
            const score = Number(f.score || 0);
            const max = Number(f.max || 100);
            const pct = Math.min(100, Math.max(0, (score / max) * 100));
            const color = f.status === "POSITIVE" ? "var(--green)" : (f.status === "WARNING" ? "#f59e0b" : (f.status === "NEGATIVE" ? "var(--red)" : "#818cf8"));
            const detailTxt = f.detail ? `<div style="font-size: 0.70rem;color:var(--text-muted);margin-top:2px;">${_escHtml(f.detail)}</div>` : "";
            return `
                <div style="background:rgba(255,255,255,0.02);padding:0.4rem 0.6rem;border-radius:6px;border:1px solid rgba(255,255,255,0.04);">
                    <div style="display:flex;justify-content:space-between;font-size: 0.72rem;margin-bottom:3px;">
                        <span style="color:#cbd5e1;font-weight:600;">${_escHtml(f.name || "")}</span>
                        <span style="font-family:var(--font-mono);font-weight:700;color:${color};">${score.toFixed(1)} / ${max}</span>
                    </div>
                    <div style="height:4px;background:rgba(255,255,255,0.06);border-radius:2px;overflow:hidden;">
                        <div style="height:100%;width:${pct}%;background:${color};border-radius:2px;"></div>
                    </div>
                    ${detailTxt}
                </div>
            `;
        }).join("");
    }

    // Technical Indicators Snapshot
    const techEl = document.getElementById("idDrawerTechSnapshot");
    if (techEl) {
        const snap = s.technical_snapshot || {};
        const cprObj = snap.cpr || {};
        const cprPivot = cprObj.pivot != null ? cprObj.pivot : snap.cpr_pivot;
        const cprType = cprObj.cpr_type || snap.cpr_type;
        const supVal = snap.support != null ? snap.support : snap.support_1;
        const resVal = snap.resistance != null ? snap.resistance : snap.resistance_1;

        const items = [
            { label: "EMA 9", val: snap.ema_9 != null ? "₹" + Number(snap.ema_9).toFixed(1) : "—" },
            { label: "EMA 20", val: snap.ema_20 != null ? "₹" + Number(snap.ema_20).toFixed(1) : "—" },
            { label: "EMA 50", val: snap.ema_50 != null ? "₹" + Number(snap.ema_50).toFixed(1) : "—" },
            { label: "EMA 200", val: snap.ema_200 != null ? "₹" + Number(snap.ema_200).toFixed(1) : "—" },
            { label: "RSI 14", val: snap.rsi != null ? Number(snap.rsi).toFixed(1) : "—" },
            { label: "ADX 14", val: snap.adx != null ? `${Number(snap.adx).toFixed(1)} (${snap.adx_regime || "TRENDING"})` : "—" },
            { label: "VWAP", val: snap.vwap != null ? "₹" + Number(snap.vwap).toFixed(1) : "—" },
            { label: "CPR Pivot", val: cprPivot != null ? `₹${Number(cprPivot).toFixed(1)}${cprType ? ' (' + cprType + ')' : ''}` : "—" },
            { label: "Daily Range", val: (supVal != null && resVal != null) ? `₹${Number(supVal).toFixed(0)} - ₹${Number(resVal).toFixed(0)}` : "—" }
        ];

        techEl.innerHTML = items.map(it => `
            <div style="background:rgba(0,0,0,0.25);padding:0.35rem 0.5rem;border-radius:5px;border:1px solid rgba(255,255,255,0.04);">
                <div style="font-size: 0.70rem;color:var(--text-muted);">${it.label}</div>
                <div style="font-size:0.75rem;font-weight:700;font-family:var(--font-mono);color:#fff;">${it.val}</div>
            </div>
        `).join("");
    }

    // Reasons & Risks lists
    const reasonsListEl = document.getElementById("idDrawerReasons");
    const risksListEl = document.getElementById("idDrawerRisks");

    if (reasonsListEl) {
        const reasons = (s.reasons && s.reasons.length) ? s.reasons : [(s.rationale || "Setup qualified pattern and risk bounds.")];
        reasonsListEl.innerHTML = reasons.map(r => `<li style="margin-bottom:3px;">${_escHtml(r)}</li>`).join("");
    }

    if (risksListEl) {
        const risks = (s.risks && s.risks.length) ? s.risks : [
            `Invalidation if price crosses Stop Loss at ${slEl ? slEl.textContent : "SL level"}.`,
            "Auto square-off mandated by 3:15 PM IST."
        ];
        risksListEl.innerHTML = risks.map(r => `<li style="margin-bottom:3px;">${_escHtml(r)}</li>`).join("");
    }

    // Trade Button Handler
    const tradeBtn = document.getElementById("idDrawerPaperTradeBtn");
    if (tradeBtn) {
        tradeBtn.onclick = function() {
            takePaperTrade(s.symbol, s.direction, Number(s.entry || 0), Number(s.stop_loss || 0), Number(s.target_1 || s.target || 0), Number(s.atr || 0), s.strategy || "INTRADAY", this);
        };
    }

    // Render 5m Chart
    _renderDrawer5mChart(s.symbol, (s.direction || "").toUpperCase());
}

async function _renderDrawer5mChart(symbol, direction) {
    const canvas = document.getElementById("idDrawerChartCanvas");
    const statusEl = document.getElementById("idDrawerChartStatus");
    if (!canvas) return;

    if (_intradayDrawerChart) {
        try { _intradayDrawerChart.destroy(); } catch (_) {}
        _intradayDrawerChart = null;
    }

    if (statusEl) statusEl.textContent = "Loading 5m candles...";

    try {
        const res = await fetchWithTimeout(`${API}/api/intraday/symbol/${encodeURIComponent(symbol)}`, {}, 15000);
        const data = await parseJsonResponse(res);

        const candles = data.candles || [];
        if (!candles.length) {
            if (statusEl) statusEl.textContent = "No recent 5m candle data available";
            return;
        }

        if (statusEl) statusEl.textContent = `${candles.length} Bars (5m) · Provider: ${data.provider || "NSE"}`;

        const labels = candles.map(c => {
            return c.time || (c.timestamp ? (c.timestamp.includes("T") ? c.timestamp.split("T")[1].slice(0, 5) : c.timestamp.slice(-5)) : "");
        });
        const closes = candles.map(c => Number(c.close));

        // Quick EMA 20 approximation for chart overlay
        const ema20 = [];
        const k = 2 / 21;
        let prevEma = closes[0];
        closes.forEach(price => {
            prevEma = price * k + prevEma * (1 - k);
            ema20.push(Number(prevEma.toFixed(2)));
        });

        const ctx = canvas.getContext("2d");
        const isBullish = direction === "LONG";
        const lineColor = isBullish ? "#10b981" : "#ef4444";
        const gradColor = isBullish ? "rgba(16,185,129,0.25)" : "rgba(239,68,68,0.25)";

        const gradient = ctx.createLinearGradient(0, 0, 0, 200);
        gradient.addColorStop(0, gradColor);
        gradient.addColorStop(1, "rgba(15, 23, 42, 0)");

        if (typeof Chart !== "undefined") {
            _intradayDrawerChart = new Chart(ctx, {
                type: "line",
                data: {
                    labels: labels,
                    datasets: [
                        {
                            label: `${symbol} Price`,
                            data: closes,
                            borderColor: lineColor,
                            backgroundColor: gradient,
                            borderWidth: 2,
                            fill: true,
                            tension: 0.15,
                            pointRadius: 0,
                            pointHoverRadius: 4
                        },
                        {
                            label: "EMA 20",
                            data: ema20,
                            borderColor: "#38bdf8",
                            borderWidth: 1.5,
                            borderDash: [4, 4],
                            fill: false,
                            pointRadius: 0
                        }
                    ]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    interaction: { intersect: false, mode: "index" },
                    plugins: {
                        legend: { display: false },
                        tooltip: {
                            backgroundColor: "rgba(15,23,42,0.95)",
                            titleColor: "#94a3b8",
                            bodyColor: "#f8fafc",
                            borderColor: "rgba(255,255,255,0.1)",
                            borderWidth: 1,
                            padding: 8,
                            callbacks: {
                                label: function(c) { return `${c.dataset.label}: ₹${Number(c.raw).toFixed(2)}`; }
                            }
                        }
                    },
                    scales: {
                        x: {
                            grid: { color: "rgba(255,255,255,0.04)" },
                            ticks: { color: "#64748b", font: { size: 9 }, maxTicksLimit: 7 }
                        },
                        y: {
                            grid: { color: "rgba(255,255,255,0.04)" },
                            ticks: {
                                color: "#64748b",
                                font: { size: 9 },
                                callback: function(val) { return "₹" + Number(val).toFixed(0); }
                            }
                        }
                    }
                }
            });
        }
    } catch (err) {
        console.warn("Error rendering 5m chart:", err);
        if (statusEl) statusEl.textContent = "Chart unavailable";
    }
}

function closeIntradayDrawer() {
    const drawer = document.getElementById("intradayDrawer");
    const backdrop = document.getElementById("intradayDrawerBackdrop");
    if (drawer) drawer.style.display = "none";
    if (backdrop) backdrop.style.display = "none";

    if (_intradayDrawerChart) {
        try { _intradayDrawerChart.destroy(); } catch (_) {}
        _intradayDrawerChart = null;
    }
}

function exportIntradayCSV() {
    if (!_intradayAllSigs || !_intradayAllSigs.length) {
        alert("No intraday setups to export. Run a scan first.");
        return;
    }

    const headers = [
        "Rank", "Symbol", "Direction", "Classification", "Strategy", "Confluence_Score",
        "LTP", "Entry", "Stop_Loss", "Target_1", "Target_2", "Risk_Reward", "RVOL",
        "Data_Status", "Valid_Until", "Why_Ranked"
    ];

    const rows = _intradayAllSigs.map((s, idx) => [
        s.rank || (idx + 1),
        s.symbol || "",
        s.direction || "",
        s.classification || "",
        s.strategy || "",
        (s.confluence_score ?? s.score ?? 0),
        s.ltp ?? "",
        s.entry ?? "",
        s.stop_loss ?? "",
        s.target_1 ?? s.target ?? "",
        s.target_2 ?? "",
        s.risk_reward ?? "",
        s.rvol ?? "",
        s.data_status ?? "DELAYED",
        s.valid_until ?? "",
        `"${(s.why_ranked || s.rationale || "").replace(/"/g, '""')}"`
    ]);

    const csvContent = "data:text/csv;charset=utf-8," + [headers.join(","), ...rows.map(e => e.join(","))].join("\n");
    const encodedUri = encodeURI(csvContent);
    const link = document.createElement("a");
    const now = new Date();
    const dateStr = now.toISOString().slice(0, 10).replace(/-/g, "");
    link.setAttribute("href", encodedUri);
    link.setAttribute("download", `intraday_command_setups_${dateStr}.csv`);
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
}

// ── Intraday Command Center State ────────────────────────────────────────────
let _intradayAutoScanTriggeredAt = 0;
let _intradayScanInProgress = false;
let _intradayAutoPollTimer = null;

function _checkAndTriggerMorningAutoScan(row) {
    if (_intradayScanInProgress) return;

    // Check user toggle preference
    const toggle = document.getElementById("idAutoScanToggle");
    if (toggle && !toggle.checked) return;

    const session = (row && row.session) || _intradaySession;
    if (!session) return;

    // Only auto-trigger during active market / opening window (09:15 - 15:15 IST)
    const isMarketActive = Boolean(session.is_trading_active || session.allows_new_entries);
    if (!isMarketActive) return;

    const now = Date.now();
    // Throttle: don't auto-trigger more than once every 10 minutes
    if (now - _intradayAutoScanTriggeredAt < 10 * 60 * 1000) return;

    let needsMorningScan = false;
    if (!row || (!row.scan_time && !row.last_scan_at)) {
        needsMorningScan = true;
    } else {
        const lastScanDt = new Date(row.last_scan_at || row.scan_time);
        const isToday = lastScanDt.toDateString() === new Date().toDateString();
        const ageMinutes = (now - lastScanDt.getTime()) / (60 * 1000);

        if (!isToday || row.freshness_status === "EOD" || row.freshness_status === "UNAVAILABLE") {
            needsMorningScan = true;
        } else if (ageMinutes >= 20) {
            needsMorningScan = true;
        }
    }

    if (needsMorningScan) {
        if (!_hasAdminKey()) {
            const meta = document.getElementById("intradayScanMeta");
            if (meta && (!_intradayAllSigs || _intradayAllSigs.length === 0)) {
                meta.innerHTML = `<span style="color:#94a3b8;">Awaiting scheduled worker intraday scan (Admin key required to force manual scan).</span>`;
            }
            return;
        }
        _intradayAutoScanTriggeredAt = now;
        console.log("⚡ [Intraday] Active morning session detected with stale/missing scan. Auto-triggering morning scan...");
        const meta = document.getElementById("intradayScanMeta");
        if (meta) {
            meta.innerHTML = `<span style="color:#f59e0b;font-weight:700;">⚡ Morning Auto-Scan:</span> Active session detected — refreshing opening setups...`;
        }
        runIntradayScan(true);
    }
}

async function loadIntradayLatest() {
    const meta = document.getElementById("intradayScanMeta");
    const niftyBanner = document.getElementById("intradayNiftyContext");
    const tbody = document.getElementById("intradayTableBody");
    const grid = document.getElementById("intradayGrid");

    try {
        const res = await fetchWithTimeout(`${API}/api/intraday/latest`, {}, 35000);
        const row = await parseJsonResponse(res);

        _intradayAllSigs = row.signals || [];
        _intradaySession = row.session || null;
        _intradayNiftyContext = row.nifty_market_context || null;
        _intradayDataStatus = row.data_status || "DELAYED";

        _updateIntradayKpis(_intradayAllSigs, _intradaySession, _intradayNiftyContext, _intradayDataStatus);

        // Update NIFTY context banner
        if (niftyBanner && row.nifty_market_context) {
            const nc = row.nifty_market_context;
            const trend = nc.trend || "NEUTRAL";
            const trendColor = trend === "BULLISH" ? "var(--green)" : (trend === "BEARISH" ? "var(--red)" : "var(--text-muted)");
            const trendEmoji = trend === "BULLISH" ? "🟢" : (trend === "BEARISH" ? "🔴" : "⚪");
            const ltpTxt = nc.ltp ? ` ₹${Number(nc.ltp).toFixed(1)}` : "";
            const chgTxt = nc.change_pct != null ? ` (${nc.change_pct >= 0 ? "+" : ""}${nc.change_pct.toFixed(2)}%)` : "";

            niftyBanner.innerHTML = `
                <span><strong style="color:var(--text-primary);">NIFTY 50:</strong> <span style="color:${trendColor};font-weight:700;">${trendEmoji} ${trend}</span>${ltpTxt}${chgTxt}</span>
                <span style="color:rgba(255,255,255,0.2);">|</span>
                <span>Regime: <strong style="color:#cbd5e1;">${nc.regime || "NORMAL"}</strong></span>
                <span style="color:rgba(255,255,255,0.2);">|</span>
                <span>RSI: <strong style="color:#cbd5e1;">${nc.rsi != null ? Number(nc.rsi).toFixed(1) : "—"}</strong></span>
                <span style="color:rgba(255,255,255,0.2);">|</span>
                <span>VWAP: <strong style="color:#cbd5e1;">${nc.vwap_bias || "—"}</strong></span>
            `;
        }

        // Update scan meta with full Scan Freshness Contract details
        if (meta) {
            if (row.scan_time || row.last_scan_at) {
                const formatSessionAwareTime = (dateInput) => {
                    if (!dateInput) return "—";
                    try {
                        const d = new Date(dateInput);
                        if (isNaN(d.getTime())) return String(dateInput);
                        const now = new Date();
                        const timeOpt = { hour: '2-digit', minute: '2-digit', hour12: true, timeZone: 'Asia/Kolkata' };
                        const timeStr = d.toLocaleTimeString('en-IN', timeOpt);
                        const dDate = d.toLocaleDateString('en-IN', { timeZone: 'Asia/Kolkata' });
                        const nowDate = now.toLocaleDateString('en-IN', { timeZone: 'Asia/Kolkata' });
                        if (dDate === nowDate) {
                            return `Today ${timeStr}`;
                        }
                        const dayName = d.toLocaleDateString('en-IN', { weekday: 'short', timeZone: 'Asia/Kolkata' });
                        return `${dayName} ${timeStr}`;
                    } catch (_) {
                        return String(dateInput);
                    }
                };
                const lastScanStr = row.last_scan_at ? formatSessionAwareTime(row.last_scan_at) : (row.scan_time ? formatSessionAwareTime(row.scan_time) : "—");
                const sourceCandleStr = row.source_candle_at ? formatSessionAwareTime(row.source_candle_at) : "15m delayed EOD/intraday";
                const delayStr = row.provider_freshness || "15m Delayed";
                const symbolsScanned = Number(row.symbols_scanned);
                const coverageStr = Number.isFinite(symbolsScanned) && symbolsScanned > 0
                    ? `${symbolsScanned} symbols`
                    : "—";
                const qualifiedCount = row.qualified_setups != null ? row.qualified_setups : (row.active_signals ? row.active_signals.length : _intradayAllSigs.length);
                const statusBadgeColor = row.freshness_status === "FRESH" ? "#10b981" : (row.freshness_status === "EOD" ? "#94a3b8" : "#38bdf8");

                meta.innerHTML = `<span>Scan: <strong>${lastScanStr}</strong></span> · <span>Candle: <strong>${sourceCandleStr}</strong></span> · <span>Status: <strong style="color:${statusBadgeColor};">${row.freshness_status || "DELAYED"}</strong></span> · <span>Coverage: <strong>${coverageStr}</strong></span> · <span>Qualified: <strong>${qualifiedCount}</strong> setups</span> · <span style="color:#60a5fa;">${delayStr}</span>`;
            } else {
                meta.innerHTML = "No saved scan yet · click ⚡ Run Scan to initiate.";
            }
        }

        applyIntradayFilters();

        // ── Approach C: Morning Market Open Auto-Trigger ───────────────
        _checkAndTriggerMorningAutoScan(row);

        // ── Background Auto-Polling (every 90s while on intraday tab) ──
        if (!_intradayAutoPollTimer) {
            _intradayAutoPollTimer = setInterval(() => {
                const activeTab = document.querySelector('.tab-content.active');
                if (activeTab && activeTab.id === 'intradayTab' && !_intradayScanInProgress) {
                    loadIntradayLatest();
                }
            }, 90000);
        }

    } catch (e) {
        console.warn("loadIntradayLatest error:", e);
        const is429 = e.status === 429 || (e.message && e.message.includes('429'));
        if (is429) {
            if (meta) meta.innerHTML = '<span style="color:var(--amber,#f59e0b);">⏳ Intraday feed cooling down (Rate limit). Auto-reconnecting in 4s...</span>';
            setTimeout(() => loadIntradayLatest(), 4000);
        } else {
            if (meta) meta.textContent = "Could not load intraday snapshot.";
            if (tbody) tbody.innerHTML = '<tr><td colspan="15" style="color:var(--red);text-align:center;padding:1.5rem;">Failed to load intraday data. Check network or server status.</td></tr>';
            if (grid) grid.innerHTML = '<p style="color:var(--red);padding:1rem;">Failed to load intraday data</p>';
        }
    }
}

async function runIntradayScan(isAuto = false) {
    if (_intradayScanInProgress) return;
    _intradayScanInProgress = true;

    const btn = document.getElementById("intradayScanBtn");
    const tbody = document.getElementById("intradayTableBody");
    const grid = document.getElementById("intradayGrid");
    const meta = document.getElementById("intradayScanMeta");

    if (btn) {
        btn.disabled = true;
        btn.innerHTML = isAuto ? '<span class="spin">⚡</span> Auto-Scanning...' : '<span class="spin">⏳</span> Scanning...';
    }

    if ((!_intradayAllSigs || _intradayAllSigs.length === 0) || !isAuto) {
        if (tbody) {
            tbody.innerHTML = '<tr><td colspan="15" style="text-align:center;padding:2.5rem;color:var(--text-muted);"><div class="loader" style="margin:0 auto 0.75rem;"></div>Running 0-delay hybrid intraday scan across watchlist... please wait (~20-40s)</td></tr>';
        }
        if (grid) {
            grid.innerHTML = '<div class="loading-state" style="padding:2rem;"><div class="loader" style="margin:0 auto 1rem;"></div><p style="color:var(--text-muted);">Running 0-delay hybrid intraday scan across watchlist... please wait (~20-40s)</p></div>';
        }
    }

    try {
        const res = await fetchWithTimeout(`${API}/api/intraday/scan`, { method: "POST", headers: _getAuthHeaders() }, 300000);
        if (res.status === 401 || res.status === 403) {
            if (!isAuto) _handleAuthChallenge(res.status);
            if (btn) { btn.disabled = false; btn.innerHTML = "⚡ Run Scan"; }
            if (_intradayAllSigs && _intradayAllSigs.length > 0) {
                applyIntradayFilters();
            } else if (tbody) {
                tbody.innerHTML = '<tr><td colspan="15" style="text-align:center;padding:2rem;color:var(--text-muted);">Admin authentication required to trigger an on-demand intraday scan. Scheduled worker scans load automatically here.</td></tr>';
            }
            return;
        }

        const data = await parseJsonResponse(res);

        _intradayAllSigs = data.signals || [];
        _intradaySession = data.session || null;
        _intradayNiftyContext = data.nifty_market_context || null;
        _intradayDataStatus = data.data_status || "DELAYED";

        _updateIntradayKpis(_intradayAllSigs, _intradaySession, _intradayNiftyContext, _intradayDataStatus);

        if (meta) {
            meta.innerHTML = `Saved scan #${data.scan_id || ""} at <strong>${data.scan_time || ""}</strong> · <strong>${_intradayAllSigs.length}</strong> setup(s)`;
        }

        applyIntradayFilters();

    } catch (e) {
        console.error("runIntradayScan error:", e);
        if (tbody) tbody.innerHTML = '<tr><td colspan="15" style="color:var(--red);text-align:center;padding:1.5rem;">Intraday scan failed (timeout or server error).</td></tr>';
        if (grid) grid.innerHTML = '<p style="color:var(--red);padding:1rem;">Intraday scan failed (timeout or server error).</p>';
    } finally {
        _intradayScanInProgress = false;
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = "⚡ Run Scan";
        }
    }
}

// Window globals for HTML onclick handlers
window.filterIntradayStrat = filterIntradayStrat;
window.resetIntradayFilters = resetIntradayFilters;
window.loadIntradayLatest = loadIntradayLatest;
window.runIntradayScan = runIntradayScan;
window.takePaperTrade = takePaperTrade;
window.setIntradayView = setIntradayView;
window.toggleIntradayDensity = toggleIntradayDensity;
window.setIntradayDir = setIntradayDir;
window.setIntradayConf = setIntradayConf;
window.applyIntradayFilters = applyIntradayFilters;
window.openIntradayDrawer = openIntradayDrawer;
window.closeIntradayDrawer = closeIntradayDrawer;
window.exportIntradayCSV = exportIntradayCSV;

// Make filterBreakouts available globally for onclick



window.filterBreakouts = filterBreakouts;



window.loadIndexMover = loadIndexMover;



// Phase 4 globals



window.toggleWatchlist = toggleWatchlist;



window.openAlertModal = openAlertModal;



window.closeAlertModal = closeAlertModal;



window.saveAlertThreshold = saveAlertThreshold;



window.closeP5Shortcuts = closeP5Shortcuts;







// Override switchTab to also sync bottom nav AND sidebar



const _originalSwitchTab = switchTab;



switchTab = function(tab) {



    _originalSwitchTab(tab);



    updateBottomNav(tab);



    // Sync sidebar active state



    document.querySelectorAll('.sidebar-item').forEach(item => {



        item.classList.toggle('active', item.dataset.tab === tab);



    });



};







// Initialize bottom nav on load



document.addEventListener('DOMContentLoaded', () => {



    initBottomNav();



    initMoodStrip();



});







// ── Mood Strip (Top Bar) ─────────────────────────────────







function initMoodStrip() {



    // Poll mood strip data every 60s



    refreshMoodStrip();



    setInterval(refreshMoodStrip, 60000);



}







async function refreshMoodStrip(force = false) {
    // Hidden tabs must not poll: the mood strip is non-critical, and a background
    // tab refreshing every 60s adds up across users on a 0.1-CPU origin. The
    // visibilitychange handler runs a full refresh when the tab returns.
    if (document.hidden && !force) return;
    if (!force && _marketFocusLoaded && !isFocusMarketEnabled('nse')) return;



    try {
        const res = await fetchWithTimeout(`${API}/api/context/market-mood`, { forceRefresh: Boolean(force) }, 15000, 0);
        if (res && res.ok) {
            const data = await parseJsonResponse(res);
            updateMoodStripUI(data);
        }
    } catch (e) {
        /* mood strip is non-critical */
    }







    // Also pull index prices from the signals/stats we already have



    updateMoodStripFromCache();



}







function updateMoodStripFromCache() {



    // Try to populate ticker from market data cache (already polled by loadAllData)



    const pairs = [
        { id: 'moodNifty', chgId: 'moodNiftyChg', syms: ['NIFTY 50', 'NIFTY', '^NSEI', 'NIFTY_50'] },
        { id: 'moodSensex', chgId: 'moodSensexChg', syms: ['SENSEX', '^BSESN', 'BSE_SENSEX'] },
        { id: 'moodBtc', chgId: 'moodBtcChg', syms: ['BTC/USDT', 'BTCUSDT', 'BTC', 'BTC/USD'] },
        { id: 'moodBanknifty', chgId: 'moodBankniftyChg', syms: ['BANKNIFTY', '^NSEBANK', 'BANK_NIFTY'] },
    ];

    pairs.forEach(({ id, chgId, syms }) => {
        let tick = null;
        for (const s of syms) {
            if (marketDataCache && marketDataCache[s]) {
                tick = marketDataCache[s];
                break;
            }
        }
        if (!tick) return;

        // If authoritative mood endpoint already loaded SENSEX/NIFTY/BANKNIFTY, don't overwrite with unverified signal cache
        if (window._authoritativeMoodLoaded && (id === 'moodSensex' || id === 'moodNifty' || id === 'moodBanknifty')) {
            const currentEl = document.getElementById(id);
            if (currentEl && currentEl.textContent && currentEl.textContent !== '—') {
                return;
            }
        }

        const el = document.getElementById(id);



        const chgEl = document.getElementById(chgId);



        const price = typeof tick === 'object' && tick ? (tick.close ?? tick.price ?? tick.ltp) : tick;
        if (el && price != null && !isNaN(price) && Number(price) > 0) {
            el.textContent = Number(price).toLocaleString('en-IN', { maximumFractionDigits: (id === 'moodBtc' ? 2 : 0) });
        }



        if (chgEl && tick.change_pct != null) {



            const chg = Number(tick.change_pct);



            chgEl.textContent = `${chg >= 0 ? '+' : ''}${chg.toFixed(2)}%`;



            chgEl.className = 'mood-ticker-chg ' + (chg >= 0 ? 'up' : 'dn');



        }



    });



}







function updateMoodStripUI(data) {



    const label = document.getElementById('moodStripLabel');



    const pill = document.getElementById('moodStripPill');



    const eventLabel = document.getElementById('moodEventLabel');







    if (!label || !pill) return;







    const mood = String(data.crypto_mood || 'NEUTRAL').toUpperCase();



    label.textContent = mood;







    // Update pill color



    pill.style.background = '';



    pill.style.color = '';



    pill.style.borderColor = '';







    const dot = pill.querySelector('.mood-dot');



    if (mood === 'RISK_ON') {



        pill.style.background = 'rgba(34,197,94,0.12)';



        pill.style.color = '#22c55e';



        pill.style.borderColor = 'rgba(34,197,94,0.3)';



        if (dot) dot.style.background = '#22c55e';



    } else if (mood === 'RISK_OFF') {



        pill.style.background = 'rgba(239,68,68,0.12)';



        pill.style.color = '#ef4444';



        pill.style.borderColor = 'rgba(239,68,68,0.3)';



        if (dot) dot.style.background = '#ef4444';



    } else {



        pill.style.background = 'rgba(245,158,11,0.12)';



        pill.style.color = '#f59e0b';



        pill.style.borderColor = 'rgba(245,158,11,0.3)';



        if (dot) dot.style.background = '#f59e0b';



    }







        function _setTickerSlot(valId, chgId, price, chg) {
        const valEl = document.getElementById(valId);
        const chgEl = document.getElementById(chgId);
        if (valEl && price != null && !isNaN(price) && Number(price) > 0) {
            valEl.textContent = Number(price).toLocaleString('en-IN', { maximumFractionDigits: (valId === 'moodBtc' ? 2 : 0) });
        }
        if (chgEl && chg != null && !isNaN(chg)) {
            const v = Number(chg);
            chgEl.textContent = `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`;
            chgEl.className = 'mood-ticker-chg ' + (v >= 0 ? 'up' : 'dn');
        }
    }

    if (data.sensex_close && Number(data.sensex_close) > 0) {
        marketDataCache['SENSEX'] = { close: data.sensex_close, change_pct: data.sensex_24hr_change };
        marketDataCache['^BSESN'] = marketDataCache['SENSEX'];
        marketDataCache['BSE_SENSEX'] = marketDataCache['SENSEX'];
    }
    if (data.nifty_close && Number(data.nifty_close) > 0) {
        marketDataCache['NIFTY'] = { close: data.nifty_close, change_pct: data.nifty_24hr_change };
        marketDataCache['NIFTY 50'] = marketDataCache['NIFTY'];
        marketDataCache['^NSEI'] = marketDataCache['NIFTY'];
    }
    if (data.banknifty_close && Number(data.banknifty_close) > 0) {
        marketDataCache['BANKNIFTY'] = { close: data.banknifty_close, change_pct: data.banknifty_24hr_change };
        marketDataCache['^NSEBANK'] = marketDataCache['BANKNIFTY'];
        marketDataCache['BANK_NIFTY'] = marketDataCache['BANKNIFTY'];
    }
    if (data.btc_price && Number(data.btc_price) > 0) {
        marketDataCache['BTC/USDT'] = { close: data.btc_price, change_pct: data.btc_24hr_change };
        marketDataCache['BTCUSDT'] = marketDataCache['BTC/USDT'];
    }
    window._authoritativeMoodLoaded = true;

    _setTickerSlot('moodNifty', 'moodNiftyChg', data.nifty_close, data.nifty_24hr_change);
    _setTickerSlot('moodSensex', 'moodSensexChg', data.sensex_close, data.sensex_24hr_change);
    // A missing BTC price under NSE Focus Mode is policy, not an outage: say OFF
    // instead of leaving a bare dash that reads like a broken feed.
    if (!data.btc_price && data.btc_price_status === 'DISABLED_BY_POLICY') {
        const btcEl = document.getElementById('moodBtc');
        const btcChg = document.getElementById('moodBtcChg');
        if (btcEl) btcEl.textContent = 'OFF';
        if (btcChg) {
            btcChg.textContent = 'NSE focus';
            btcChg.className = 'mood-ticker-chg';
        }
    } else {
        _setTickerSlot('moodBtc', 'moodBtcChg', data.btc_price, data.btc_24hr_change);
    }
    _setTickerSlot('moodBanknifty', 'moodBankniftyChg', data.banknifty_close, data.banknifty_24hr_change);







    // Update event badge



    const moodEventContainer = document.getElementById('moodEvent');
    if (eventLabel && data.active_event_risk) {
        if (moodEventContainer) moodEventContainer.style.display = 'flex';
        eventLabel.textContent = 'EVENT RISK';
        eventLabel.style.color = '#ef4444';
    } else if (eventLabel && data.next_event && Number(data.next_event.days_away || 99) <= 1) {
        if (moodEventContainer) moodEventContainer.style.display = 'flex';
        const evt = data.next_event;
        eventLabel.textContent = evt.event_name ? `${evt.event_name} · ${evt.days_away ?? 0}d` : 'Event Imminent';
        eventLabel.style.color = '#f59e0b';
    } else {
        if (moodEventContainer) moodEventContainer.style.display = 'none';
        if (eventLabel) {
            eventLabel.textContent = 'Calendar Clear';
            eventLabel.style.color = '#10b981';
        }
    }



}















// ══════════════════════════════════════════════════════════════════



// ── Complete Interactive Handlers (Edge, Forex, NSE, Swing) ───────



// ══════════════════════════════════════════════════════════════════







// ── Edge Engine Handlers ──────────────────────────────────────────



let _currentEdgeAssetClass = 'all';








// ═════════════════════════════════════════════════════════════════════════════════
// EDGE ENGINE 3.0: PREMIUM INSTITUTIONAL TRADING DASHBOARD & MULTI-FACTOR ENGINE
// ═════════════════════════════════════════════════════════════════════════════════

let _edgeAllSetups = [];
let _edgeDisabledNotice = null;
let _currentEdgeUniverse = 'all';
let _currentEdgeFilter = 'all';
let _edgeSearchQuery = '';
let _edgeSortColumn = 'rank';
let _edgeSortAsc = true;
let _edgeDensity = 'comfortable';
let _edgeDrawerChart = null;
let _currentDrawerSymbol = null;
let _currentDrawerAssetClass = 'nse';
let _currentDrawerTf = '1d';
let _currentDrawerMarketData = null;

async function loadEdgeTopSetups(universe = null, force = false) {
    if (universe) _currentEdgeUniverse = universe;
    _edgeDisabledNotice = null;
    const body = document.getElementById('edgeTopSetupsBody');
    const spinner = document.getElementById('eeRefreshSpinner');
    if (spinner) spinner.style.animation = 'spin 0.8s linear infinite';
    if (typeof updateDynamicMarketStatus === 'function') updateDynamicMarketStatus();

    if (body) {
        body.innerHTML = `<tr><td colspan="13" class="empty-row">
            <div class="loader" style="margin:0.8rem auto 0.4rem;"></div>
            <div style="font-size:0.75rem;color:var(--text-2);">Scanning institutional quantitative cross-asset matrix...</div>
        </td></tr>`;
    }

    try {
        let assetParam = 'all';
        if (_currentEdgeUniverse === 'nse' || _currentEdgeUniverse === 'nifty50') assetParam = 'nse';
        else if (_currentEdgeUniverse === 'forex') assetParam = 'forex';
        else if (_currentEdgeUniverse === 'crypto') assetParam = 'crypto';
        else if (_currentEdgeUniverse === 'index') assetParam = 'index';

        // 1. Fetch primary setups first with high resilience to avoid edge burst conflicts
        const setupsRes = await fetchWithTimeout(
            `${API}/api/edge/top-setups?asset_class=${assetParam}&limit=40${force ? '&force_refresh=true' : ''}`,
            {},
            25000,
            2
        ).catch(() => null);

        // 2. Fetch peripheral overview, tradeflow, and news in background
        const [overviewRes, flowRes, newsRes] = await Promise.all([
            fetchWithTimeout(`${API}/api/overview/intelligence`, {}, 20000, 2).catch(() => null),
            fetchWithTimeout(`${API}/api/tradeflow`, {}, 15000, 2).catch(() => null),
            fetchWithTimeout(`${API}/api/nse/news`, {}, 15000, 2).catch(() => null),
        ]);

        if (spinner) spinner.style.animation = 'none';

        const parseSafe = async (res) => {
            if (!res || !res.ok) return null;
            try {
                const cloned = res.clone ? res.clone() : res;
                return await cloned.json();
            } catch (_) {
                return null;
            }
        };

        if (!setupsRes || !setupsRes.ok) {
            const is429 = setupsRes && setupsRes.status === 429;
            const statusErr = setupsRes ? `HTTP ${setupsRes.status}` : 'Network Timeout / Offline';
            if (body) {
                if (is429) {
                    body.innerHTML = `<tr><td colspan="13" class="empty-row" style="color:var(--amber,#f59e0b);padding:2rem;">
                        <div style="font-size:1.05rem;margin-bottom:6px;font-weight:700;">⏳ Radar Telemetry Cooling Down (${statusErr})</div>
                        <div style="font-size:0.75rem;color:var(--text-muted);margin-bottom:12px;">Rate limit protection active. Auto-reconnecting in 4s...</div>
                        <button class="btn btn-secondary" onclick="loadEdgeTopSetups(null, true)" style="font-size:0.75rem;padding:4px 12px;border-radius:4px;cursor:pointer;">🔄 Retry Telemetry</button>
                    </td></tr>`;
                    setTimeout(() => loadEdgeTopSetups(universe, force), 4500);
                } else {
                    body.innerHTML = `<tr><td colspan="13" class="empty-row" style="color:var(--bear-text);padding:2rem;">
                        <div style="font-size:1.05rem;margin-bottom:6px;font-weight:700;">⚠️ Radar Telemetry Unavailable (${statusErr})</div>
                        <div style="font-size:0.75rem;color:var(--text-muted);margin-bottom:12px;">Quantitative radar service temporarily degraded or rate-limited. Preserving capital rules.</div>
                        <button class="btn btn-secondary" onclick="loadEdgeTopSetups(null, true)" style="font-size:0.75rem;padding:4px 12px;border-radius:4px;cursor:pointer;">🔄 Retry Telemetry</button>
                    </td></tr>`;
                }
            }
            renderEdgeMetrics(null, []);
            return;
        }

        let data = await setupsRes.json();
        const isDisabledByMarketControl = Boolean(data && data.status === 'DISABLED_BY_MARKET_CONTROL');
        _edgeDisabledNotice = isDisabledByMarketControl
            ? (data.message || `${assetParam.toUpperCase()} is disabled while NSE Focus Mode is active.`)
            : null;
        _edgeAllSetups = Array.isArray(data && data.setups) ? data.setups : [];
        // If cold cache returned 0 setups for an active universe without force, try one fresh pass
        if (!isDisabledByMarketControl && _edgeAllSetups.length === 0 && !force) {
            try {
                const retryRes = await fetchWithTimeout(
                    `${API}/api/edge/top-setups?asset_class=${assetParam}&limit=40&force_refresh=true`,
                    { isManual: true },
                    25000,
                    1
                );
                if (retryRes && retryRes.ok) {
                    const retryData = await retryRes.json();
                    if (Array.isArray(retryData.setups) && retryData.setups.length > 0) {
                        data = retryData;
                        _edgeAllSetups = retryData.setups;
                    }
                }
            } catch (_) {}
        }

        // Parse optional peripheral telemetry
        const overviewData = await parseSafe(overviewRes);
        const flowData = await parseSafe(flowRes);
        const newsData = await parseSafe(newsRes);

        // 1. Render Overview Metric Cards
        renderEdgeMetrics(overviewData, _edgeAllSetups);

        // 2. Render Advanced Scanner Data Grid
        renderEdgeTable();

        // 3. Render Institutional Flow & News Panels
        if (flowData || overviewData) renderEdgeFlowPanel(flowData, overviewData);
        if (newsData) renderEdgeNewsPanel(newsData);

    } catch (err) {
        if (spinner) spinner.style.animation = 'none';
        console.error('[loadEdgeTopSetups] error:', err);
        const is429 = err.status === 429 || (err.message && err.message.includes('429'));
        if (body) {
            if (is429) {
                body.innerHTML = `<tr><td colspan="13" class="empty-row" style="color:var(--amber,#f59e0b);">
                    ⏳ Radar telemetry rate limited. Reconnecting in 4s...
                    <button onclick="loadEdgeTopSetups(null, true)" style="margin-left:8px;background:none;border:none;color:#38bdf8;cursor:pointer;text-decoration:underline;">Retry</button>
                </td></tr>`;
                setTimeout(() => loadEdgeTopSetups(universe, force), 4500);
            } else {
                body.innerHTML = `<tr><td colspan="13" class="empty-row" style="color:var(--red);">
                    Failed to load Edge Engine telemetry (${_escHtml(err.message)}).
                    <button onclick="loadEdgeTopSetups(null, true)" style="margin-left:8px;background:none;border:none;color:#38bdf8;cursor:pointer;text-decoration:underline;">Retry</button>
                </td></tr>`;
            }
        }
    }
}

function refreshEdgeTopSetups() {
    loadEdgeTopSetups(null, true);
}

function switchEdgeUniverse(univ) {
    _currentEdgeUniverse = univ;
    document.querySelectorAll('[data-ee-tab]').forEach(btn => {
        btn.classList.toggle('active', btn.getAttribute('data-ee-tab') === univ);
    });
    loadEdgeTopSetups(univ);
}

function setEdgeSecondaryFilter(filter) {
    _currentEdgeFilter = filter;
    document.querySelectorAll('[data-ee-filter]').forEach(btn => {
        btn.classList.toggle('active', btn.getAttribute('data-ee-filter') === filter);
    });
    renderEdgeTable();
}

function onEdgeSearchInput(val) {
    _edgeSearchQuery = (val || '').trim().toLowerCase();
    renderEdgeTable();
}

function sortEdgeTable(col) {
    if (_edgeSortColumn === col) {
        _edgeSortAsc = !_edgeSortAsc;
    } else {
        _edgeSortColumn = col;
        _edgeSortAsc = (col === 'symbol' || col === 'rank');
    }
    renderEdgeTable();
}

function toggleEdgeTableDensity() {
    _edgeDensity = _edgeDensity === 'comfortable' ? 'compact' : 'comfortable';
    const tbl = document.getElementById('edgeTopSetupsTable');
    const lbl = document.getElementById('eeDensityLabel');
    if (tbl) {
        tbl.classList.toggle('density-compact', _edgeDensity === 'compact');
    }
    if (lbl) {
        lbl.textContent = _edgeDensity === 'compact' ? 'Compact' : 'Comfortable';
    }
}

function renderEdgeMetrics(overviewData, setups) {
    // 1. Breadth
    const bVal = document.getElementById('eeBreadthVal');
    const bSub = document.getElementById('eeBreadthSub');
    if (overviewData && overviewData.market_guardrails && overviewData.market_guardrails.breadth_split) {
        const bs = overviewData.market_guardrails.breadth_split;
        const b = bs.breadth || {};
        if (b.score != null && Number.isFinite(Number(b.score))) {
            if (bVal) bVal.textContent = `${Number(b.score).toFixed(1)}% ${b.label || 'NEUTRAL'}`;
            if (bSub) bSub.textContent = b.detail || 'Breadth split active';
        } else {
            if (bVal) bVal.textContent = b.label || '— UNAVAILABLE';
            if (bSub) bSub.textContent = b.detail || '0 observations available';
        }
    } else {
        if (bVal) bVal.textContent = '— UNAVAILABLE';
        if (bSub) bSub.textContent = '0 observations available';
    }

    // 2. Regime
    const rVal = document.getElementById('eeRegimeVal');
    const rSub = document.getElementById('eeRegimeSub');
    if (overviewData && overviewData.market_guardrails && overviewData.market_guardrails.regime_summary) {
        const reg = overviewData.market_guardrails.regime_summary;
        const dom = reg.dominant || 'UNKNOWN';
        if (rVal) rVal.textContent = dom;
        const trendingPct = reg.pct_trending != null ? `${reg.pct_trending}% Trending` : '0% Trending';
        const volCount = reg.counts?.HIGH_VOLATILITY ?? 0;
        if (rSub) rSub.textContent = (dom === 'UNKNOWN') ? '0 observations available' : `${trendingPct} · ${volCount} Volatile`;
    } else {
        if (rVal) rVal.textContent = 'UNKNOWN';
        if (rSub) rSub.textContent = '0 observations available';
    }

    // 3. Bullish & Bearish Candidates (aligned with Score > +20 and < -20)
    const bullEl = document.getElementById('eeBullishCount');
    const bearEl = document.getElementById('eeBearishCount');
    const bullCount = setups.filter(s => s && s.edge_score != null && Number(s.edge_score) > 20).length;
    const bearCount = setups.filter(s => s && s.edge_score != null && Number(s.edge_score) < -20).length;
    if (bullEl) bullEl.textContent = `${bullCount} Assets`;
    if (bearEl) bearEl.textContent = `${bearCount} Assets`;

    // 4. Research Coverage
    const covEl = document.getElementById('eeCoverageVal');
    const covSub = document.getElementById('eeCoverageSub');
    if (setups.length) {
        const avgCov = setups.reduce((acc, s) => acc + (s.factor_coverage_pct != null ? Number(s.factor_coverage_pct) : 100), 0) / setups.length;
        if (covEl) covEl.textContent = `${avgCov.toFixed(1)}%`;
        if (covSub) covSub.textContent = `${setups.length} assets fully verified`;
    } else {
        if (covEl) covEl.textContent = '—';
        if (covSub) covSub.textContent = _edgeDisabledNotice ? 'Disabled by NSE Focus Mode' : '0 setups available';
    }

    // 5. Macro & Energy Alert
    const mVal = document.getElementById('eeMacroAlertVal');
    const mSub = document.getElementById('eeMacroAlertSub');
    const brent = window._lastMacroData && window._lastMacroData.brent_crude;
    if (brent && brent.price != null) {
        const bPrice = Number(brent.price).toFixed(2);
        const bPct = Number(brent.change_pct || 0);
        if (mVal) mVal.textContent = bPct <= -2.0 ? 'Low Crude Benefit' : (bPct >= 2.0 ? 'High Energy Risk' : 'Crude Stable');
        if (mSub) mSub.textContent = `Brent $${bPrice} (${bPct >= 0 ? '+' : ''}${bPct.toFixed(1)}%) · Macro Active`;
    } else {
        if (mVal) mVal.textContent = 'Macro Monitoring';
        if (mSub) mSub.textContent = 'Macro radar active · No active alerts';
    }
}

function renderEdgeTable() {
    const body = document.getElementById('edgeTopSetupsBody');
    const countBadge = document.getElementById('eeScannedCount');
    if (!body) return;

    let filtered = [..._edgeAllSetups];

    // Universe filtering
    if (_currentEdgeUniverse === 'nifty50') {
        const n50 = ['RELIANCE', 'TCS', 'HDFCBANK', 'INFY', 'ICICIBANK', 'BHARTIARTL', 'SBIN', 'ITC', 'BAJFINANCE', 'WIPRO', 'KOTAKBANK', 'TATAMOTORS'];
        filtered = filtered.filter(s => n50.includes((s.symbol || '').replace('.NS', '').toUpperCase()));
    } else if (_currentEdgeUniverse === 'nse') {
        filtered = filtered.filter(s => (s.asset_class || '').toLowerCase() === 'nse');
    } else if (_currentEdgeUniverse === 'forex') {
        filtered = filtered.filter(s => (s.asset_class || '').toLowerCase() === 'forex');
    } else if (_currentEdgeUniverse === 'crypto') {
        filtered = filtered.filter(s => (s.asset_class || '').toLowerCase() === 'crypto');
    } else if (_currentEdgeUniverse === 'index') {
        filtered = filtered.filter(s => (s.asset_class || '').toLowerCase() === 'index');
    }

    // Secondary filtering
    if (_currentEdgeFilter === 'leaders') {
        filtered = filtered.filter(s => Number(s.edge_score || 0) >= 4.0 || Number(s.edge_score || 0) <= -4.0);
    } else if (_currentEdgeFilter === 'bullish') {
        filtered = filtered.filter(s => Number(s.edge_score || 0) > 0);
    } else if (_currentEdgeFilter === 'bearish') {
        filtered = filtered.filter(s => Number(s.edge_score || 0) < 0);
    } else if (_currentEdgeFilter === 'momentum') {
        filtered = filtered.filter(s => s.momentum != null && Math.abs(Number(s.momentum)) >= 10);
    } else if (_currentEdgeFilter === 'lowrisk') {
        filtered = filtered.filter(s => s.risk != null && Number(s.risk) <= 15);
    }

    // Search query filter
    if (_edgeSearchQuery) {
        filtered = filtered.filter(s => (s.symbol || '').toLowerCase().includes(_edgeSearchQuery));
    }

    // Sorting
    filtered.sort((a, b) => {
        let vA = 0, vB = 0;
        if (_edgeSortColumn === 'rank') return _edgeSortAsc ? 0 : -1;
        if (_edgeSortColumn === 'symbol') {
            vA = (a.symbol || '').toLowerCase();
            vB = (b.symbol || '').toLowerCase();
            return _edgeSortAsc ? vA.localeCompare(vB) : vB.localeCompare(vA);
        }
        if (_edgeSortColumn === 'ltp') {
            vA = Number(a.ltp || 0);
            vB = Number(b.ltp || 0);
        } else if (_edgeSortColumn === 'change') {
            vA = Number(a.change_pct || 0);
            vB = Number(b.change_pct || 0);
        } else if (_edgeSortColumn === 'score') {
            vA = Number(a.edge_score || 0);
            vB = Number(b.edge_score || 0);
        } else if (_edgeSortColumn === 'macro') {
            vA = Number(a.macro || 0);
            vB = Number(b.macro || 0);
        } else if (_edgeSortColumn === 'institutional') {
            const getInstNum = (item) => {
                const clsNorm = (item.asset_class || '').toLowerCase();
                if (clsNorm === 'forex' && item.cot != null) return Number(item.cot);
                const rs = item.factors && item.factors.sector_rs && item.factors.sector_rs.value;
                if (rs != null && Number.isFinite(Number(rs))) return Number(rs);
                const sn = item.factors && item.factors.sentiment && item.factors.sentiment.value;
                if (sn != null && Number.isFinite(Number(sn))) return Number(sn);
                return Number(item.cot || 0);
            };
            vA = getInstNum(a);
            vB = getInstNum(b);
        } else if (_edgeSortColumn === 'sentiment') {
            vA = Number(a.sentiment || 0);
            vB = Number(b.sentiment || 0);
        } else if (_edgeSortColumn === 'momentum') {
            vA = Number(a.momentum || 0);
            vB = Number(b.momentum || 0);
        } else if (_edgeSortColumn === 'risk') {
            vA = Number(a.risk || 0);
            vB = Number(b.risk || 0);
        } else if (_edgeSortColumn === 'confidence') {
            vA = Number(a.confidence || 0);
            vB = Number(b.confidence || 0);
        }
        return _edgeSortAsc ? (vA - vB) : (vB - vA);
    });

    if (countBadge) countBadge.textContent = `${filtered.length} of ${_edgeAllSetups.length} setups`;

    if (!filtered.length) {
        if (_edgeDisabledNotice) {
            body.innerHTML = `<tr><td colspan="13" class="empty-row" style="padding:2rem;">
                <div style="font-size:0.95rem;font-weight:700;color:var(--warn-text);margin-bottom:6px;">🛡️ NSE Focus Mode Active</div>
                <div style="font-size:0.78rem;color:var(--text-muted);margin-bottom:12px;">${_escHtml(_edgeDisabledNotice)}</div>
                <button class="btn btn-secondary" onclick="switchEdgeUniverse('nse')" style="font-size:0.75rem;padding:4px 12px;border-radius:4px;cursor:pointer;">Switch to NSE Equities</button>
            </td></tr>`;
        } else {
            body.innerHTML = `<tr><td colspan="13" class="empty-row">
                No active setups matching current universe/filters.
                <button onclick="switchEdgeUniverse('all');setEdgeSecondaryFilter('all');" style="margin-left:8px;background:none;border:none;color:var(--accent-brand);cursor:pointer;text-decoration:underline;">Reset Filters</button>
            </td></tr>`;
        }
        return;
    }

    body.innerHTML = filtered.map((s, idx) => {
        const score = (s.edge_score != null && Number.isFinite(Number(s.edge_score))) ? Number(s.edge_score) : 0;
        const scoreColor = score >= 50 ? 'var(--bull-text)' : score >= 20 ? 'var(--info)' : score >= 0 ? 'var(--accent-brand-light)' : score >= -20 ? 'var(--warn-text)' : 'var(--bear-text)';
        const sym = _escHtml(s.symbol || '—');
        const rank = idx + 1;
        let cls = _escHtml((s.asset_class || 'nse').toLowerCase());
        if (cls === 'forex' && !sym.includes('/')) {
            cls = 'nse';
        }

        // Format LTP & Change
        const isForex = cls === 'forex';
        const isCrypto = cls === 'crypto';
        const curr = isForex ? '' : (isCrypto ? '$' : '₹');
        let effectiveLtp = s.ltp;
        let effectiveChg = s.change_pct;
        if (effectiveLtp == null && typeof _lastSignals !== 'undefined' && Array.isArray(_lastSignals)) {
            const match = _lastSignals.find(sig => sig && (sig.symbol === s.symbol || sig.symbol === (s.symbol || '').replace('.NS', '')));
            if (match) {
                effectiveLtp = match.close || match.entry || match.ltp;
                effectiveChg = match.change_pct != null ? match.change_pct : match.chg_pct;
            }
        }
        const ltpStr = effectiveLtp != null ? `${curr}${Number(effectiveLtp).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 4 })}` : '—';
        const chgVal = effectiveChg != null ? Number(effectiveChg) : null;
        const chgStr = chgVal != null ? `${chgVal >= 0 ? '+' : ''}${chgVal.toFixed(2)}%` : '—';
        const chgColor = chgVal != null ? (chgVal > 0 ? 'var(--bull-text)' : (chgVal < 0 ? 'var(--bear-text)' : 'var(--text-2)')) : 'var(--text-2)';

        // Bias Pill
        const bias = score >= 20 ? 'BULLISH' : score <= -20 ? 'BEARISH' : 'NEUTRAL';
        const biasCls = bias.toLowerCase();

        // Mini Score Bar
        const barPct = Math.min(100, Math.max(8, Math.abs(score)));
        const barFill = `<div class="ee-score-bar-fill" style="width:${barPct}%;background:${scoreColor};"></div>`;

        // Format Factors
        const momStr = s.momentum != null ? `${Number(s.momentum) >= 0 ? '+' : ''}${Number(s.momentum).toFixed(1)}` : '—';
        const momColor = s.momentum != null ? (Number(s.momentum) >= 0 ? 'var(--bull-text)' : 'var(--bear-text)') : 'var(--text-2)';

        const macroStr = s.macro != null ? Number(s.macro).toFixed(1) : '—';
        const rsFactor = s.factors && s.factors.sector_rs ? s.factors.sector_rs : null;
        const sentFactor = s.factors && s.factors.sentiment ? s.factors.sentiment : null;
        let instStr = '—';
        let instTitle = '';
        if (cls === 'forex' && s.cot != null && Number.isFinite(Number(s.cot))) {
            const cotNum = Number(s.cot);
            instStr = `${cotNum >= 0 ? '+' : ''}${cotNum.toFixed(1)}`;
            instTitle = 'CFTC COT Positioning';
        } else if (rsFactor && rsFactor.value != null && Number.isFinite(Number(rsFactor.value))) {
            const rsNum = Number(rsFactor.value);
            instStr = `RS ${rsNum >= 0 ? '+' : ''}${rsNum.toFixed(1)}`;
            instTitle = rsFactor.detail || 'Sector Relative Strength vs Benchmark';
        } else if (sentFactor && sentFactor.value != null && Number.isFinite(Number(sentFactor.value))) {
            const snNum = Number(sentFactor.value);
            instStr = `Sent ${snNum >= 0 ? '+' : ''}${snNum.toFixed(1)}`;
            instTitle = sentFactor.detail || 'News Sentiment Factor';
        } else if (s.cot != null && s.cot !== 0 && Number.isFinite(Number(s.cot))) {
            const cotNum = Number(s.cot);
            instStr = `${cotNum >= 0 ? '+' : ''}${cotNum.toFixed(1)}`;
        }
        const sentStr = s.sentiment != null ? `${Number(s.sentiment) > 0 ? '+' : ''}${Number(s.sentiment).toFixed(1)}` : '—';
        const sentColor = s.sentiment != null ? (Number(s.sentiment) > 0 ? 'var(--bull-text)' : (Number(s.sentiment) < 0 ? 'var(--bear-text)' : 'var(--text-2)')) : 'var(--text-2)';
        const riskStr = s.risk != null ? Number(s.risk).toFixed(1) : '—';
        const confStr = (s.confidence != null && Number.isFinite(Number(s.confidence))) ? `${(Number(s.confidence) * 100).toFixed(0)}%` : '—';

        return `<tr>
            <td style="font-family:var(--font-mono);font-weight:700;color:var(--text-3);">#${rank}</td>
            <td>
                <div style="display:flex;align-items:center;gap:6px;">
                    <strong style="color:var(--text-1);font-size:0.84rem;">${sym}</strong>
                    <span class="asset-class-badge asset-class-${cls}">${cls.toUpperCase()}</span>
                </div>
            </td>
            <td style="font-family:var(--font-mono);font-weight:700;color:var(--text-1);">${ltpStr}</td>
            <td style="font-family:var(--font-mono);font-weight:700;color:${chgColor};">${chgStr}</td>
            <td>
                <div class="ee-score-bar-wrap">
                    <span style="font-family:var(--font-mono);font-weight:800;color:${scoreColor};font-size:0.9rem;">${score.toFixed(1)}</span>
                    <div class="ee-score-bar">${barFill}</div>
                </div>
            </td>
            <td><span class="ee-bias-pill ${biasCls}">${bias}</span></td>
            <td style="font-family:var(--font-mono);color:var(--text-2);">${macroStr}</td>
            <td style="font-family:var(--font-mono);color:var(--text-2);font-size:0.74rem;"${instTitle ? ` title="${_escHtml(instTitle)}"` : ''}>${_escHtml(instStr)}</td>
            <td style="font-family:var(--font-mono);color:${sentColor};">${sentStr}</td>
            <td style="font-family:var(--font-mono);color:${momColor};font-weight:600;">${momStr}</td>
            <td style="font-family:var(--font-mono);color:var(--text-2);">${riskStr}</td>
            <td style="font-family:var(--font-mono);color:var(--accent-brand, #0284c7);font-weight:700;">${confStr}</td>
            <td style="text-align:center;">
                <button class="ee-action-btn" onclick="openEdgeResearchDrawer('${sym}', '${cls}')" style="padding:0.25rem 0.55rem;font-size:0.7rem;margin:0 auto;">
                    <span>Deep-Dive</span>
                </button>
            </td>
        </tr>`;
    }).join('');
}

function renderEdgeFlowPanel(flowData, overviewData) {
    const fiiVal = document.getElementById('eeFiiNetVal');
    const diiVal = document.getElementById('eeDiiNetVal');
    const rotStrip = document.getElementById('eeSectorRotationStrip');
    const datePill = document.getElementById('eeFlowDatePill');

    if (flowData) {
        const helpers = window.TradeflowHelpers || {};
        const fiiNet = helpers.getInstitutionalFlowNet ? helpers.getInstitutionalFlowNet(flowData, 'FII/FPI') : null;
        const diiNet = helpers.getInstitutionalFlowNet ? helpers.getInstitutionalFlowNet(flowData, 'DII') : null;
        if (datePill) {
            const source = flowData.source || 'Source unavailable';
            datePill.textContent = `${flowData.date || 'Latest available'} · ${source}${flowData.stale ? ' · STALE' : ''}`;
        }
        if (fiiVal) fiiVal.textContent = helpers.formatInstitutionalNetCr ? helpers.formatInstitutionalNetCr(fiiNet) : '—';
        if (diiVal) diiVal.textContent = helpers.formatInstitutionalNetCr ? helpers.formatInstitutionalNetCr(diiNet) : '—';
    }

    if (overviewData && overviewData.sector_rotation && rotStrip) {
        rotStrip.innerHTML = '<strong>Sector Institutional Rotation:</strong> ' + overviewData.sector_rotation.slice(0, 5).map(sec => {
            const isUp = sec.pct_change >= 0;
            return `<span style="display:inline-block;margin-right:8px;font-size:0.72rem;color:${isUp ? '#10b981' : '#ef4444'};">${sec.icon || ''} ${sec.name}: ${isUp ? '+' : ''}${sec.pct_change.toFixed(2)}%</span>`;
        }).join('');
    }
}

function renderEdgeNewsPanel(newsData) {
    const list = document.getElementById('eeNewsListBlock');
    if (!list || !newsData || !newsData.items) return;

    list.innerHTML = newsData.items.slice(0, 4).map(item => {
        const titleSafe = _escHtml(item.title || '');
        const srcSafe = _escHtml(item.source || 'News Feed');
        const pubSafe = _escHtml(item.published || 'Just now');
        return `
        <div style="background:rgba(255,255,255,0.02);padding:0.45rem 0.6rem;border-radius:6px;border:1px solid rgba(255,255,255,0.04);display:flex;justify-content:space-between;align-items:center;gap:8px;">
            <div style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">
                <a href="${item.url || '#'}" target="_blank" rel="noopener noreferrer" style="color:#e2e8f0;text-decoration:none;font-size:0.75rem;font-weight:500;" title="${titleSafe}">
                    ${titleSafe}
                </a>
            </div>
            <span style="font-size: 0.72rem;color:#64748b;white-space:nowrap;">${srcSafe}</span>
        </div>`;
    }).join('');
}

function exportEdgeSetupsToCSV() {
    if (!_edgeAllSetups || !_edgeAllSetups.length) {
        alert('No setups to export.');
        return;
    }
    const headers = ['Rank', 'Symbol', 'AssetClass', 'LTP', 'ChangePct', 'EdgeScore', 'Bias', 'Macro', 'COT', 'Sentiment', 'Momentum', 'Risk', 'Confidence'];
    const rows = _edgeAllSetups.map((s, i) => {
        const score = Number(s.edge_score || 0);
        const bias = score >= 20 ? 'BULLISH' : score <= -20 ? 'BEARISH' : 'NEUTRAL';
        return [
            i + 1,
            `"${s.symbol || ''}"`,
            `"${s.asset_class || ''}"`,
            s.ltp != null ? s.ltp : '',
            s.change_pct != null ? s.change_pct : '',
            score.toFixed(1),
            `"${bias}"`,
            s.macro != null ? Number(s.macro).toFixed(1) : '',
            s.cot != null ? Number(s.cot).toFixed(1) : '',
            s.sentiment != null ? Number(s.sentiment).toFixed(1) : '',
            s.momentum != null ? Number(s.momentum).toFixed(1) : '',
            s.risk != null ? Number(s.risk).toFixed(1) : '',
            s.confidence != null ? Number(s.confidence).toFixed(2) : ''
        ].join(',');
    });

    const csvContent = 'data:text/csv;charset=utf-8,' + [headers.join(','), ...rows].join('\n');
    const encodedUri = encodeURI(csvContent);
    const link = document.createElement('a');
    link.setAttribute('href', encodedUri);
    link.setAttribute('download', `tradeai_edge_engine_${_currentEdgeUniverse}_${new Date().toISOString().slice(0, 10)}.csv`);
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
}

async function openEdgeResearchDrawer(symbol, assetClass = 'nse') {
    _currentDrawerSymbol = symbol;
    _currentDrawerAssetClass = assetClass;
    const drawer = document.getElementById('edgeResearchDrawer');
    if (!drawer) return;
    drawer.style.display = 'flex';

    // Header info
    document.getElementById('researchSymbol').textContent = symbol;
    const clsEl = document.getElementById('researchAssetClass');
    if (clsEl) {
        clsEl.textContent = assetClass.toUpperCase();
        clsEl.className = `asset-class-badge asset-class-${assetClass.toLowerCase()}`;
    }

    // Default tab
    switchDrawerTab('snapshot');

    // Load Snapshot & Chart
    loadDrawerChartData(symbol, _currentDrawerTf);

    // Load Multi-Factor & News Telemetry
    try {
        const resp = await fetchWithTimeout(`${API}/api/edge/research/${encodeURIComponent(symbol)}?asset_class=${assetClass || ''}`, {}, 15000);
        if (resp && resp.ok) {
            const data = await resp.json();
            const sc = Number(data.edge_score || 0);

            // Score badge & bias
            const scoreBadge = document.getElementById('researchScoreBadge');
            if (scoreBadge) {
                scoreBadge.textContent = `${sc >= 0 ? '+' : ''}${sc.toFixed(1)}`;
                scoreBadge.style.color = sc >= 50 ? '#10b981' : sc >= 20 ? '#38bdf8' : sc >= 0 ? '#60a5fa' : sc >= -20 ? '#f59e0b' : '#ef4444';
            }
            const biasPill = document.getElementById('researchBiasPill');
            if (biasPill) {
                const bText = sc >= 20 ? 'BULLISH' : sc <= -20 ? 'BEARISH' : 'NEUTRAL';
                biasPill.textContent = bText;
                biasPill.className = `ee-bias-pill ${bText.toLowerCase()}`;
            }

            // Rationale
            document.getElementById('researchRationale').textContent = data.rationale || 'Institutional quantitative setup.';

            // Factors Decomposition
            const fList = document.getElementById('researchFactorsList');
            if (fList && data.factors) {
                const items = Object.values(data.factors);
                fList.innerHTML = items.map(f => {
                    const statusBadge = f.status === 'LIVE' ? '<span class="status-dot live" style="width:6px;height:6px;display:inline-block;"></span> <span style="color:#10b981;font-weight:700;">LIVE</span>' : (f.status === 'NOT_APPLICABLE' ? '<span style="color:#64748b;">N/A</span>' : `<span style="color:#f59e0b;">${f.status}</span>`);
                    const valStr = f.value != null ? `${Number(f.value) >= 0 ? '+' : ''}${Number(f.value).toFixed(1)}` : 'N/A';
                    const effWeightStr = f.effective_weight != null ? `${(Number(f.effective_weight) * 100).toFixed(0)}% weight` : '';
                    return `
                    <div style="display:flex;align-items:center;justify-content:space-between;background:rgba(255,255,255,0.02);padding:0.5rem 0.75rem;border-radius:6px;border:1px solid rgba(255,255,255,0.05);">
                        <div style="display:flex;align-items:center;gap:0.5rem;">
                            <span style="font-size: 0.72rem;">${statusBadge}</span>
                            <strong style="font-size:0.8rem;color:#f8fafc;">${_escHtml(f.label || f.name)}</strong>
                            <span style="font-size: 0.72rem;color:#64748b;">${effWeightStr}</span>
                        </div>
                        <div style="text-align:right;">
                            <span style="font-family:var(--font-mono);font-weight:800;font-size:0.85rem;color:${f.value > 0 ? '#10b981' : (f.value < 0 ? '#ef4444' : '#8b949e')};">${valStr}</span>
                            <div style="font-size: 0.72rem;color:#94a3b8;max-width:280px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${_escHtml(f.detail || '')}</div>
                        </div>
                    </div>`;
                }).join('');
            }

            // News Headlines
            const hList = document.getElementById('researchHeadlinesList');
            if (hList) {
                const sentObj = data.factors && data.factors.sentiment;
                hList.innerHTML = `
                    <div style="font-size:0.75rem;color:#94a3b8;margin-bottom:4px;">Verified Feed: ${sentObj ? sentObj.source : 'GDELT / Google News RSS'}</div>
                    <div style="font-size:0.82rem;color:#f1f5f9;line-height:1.45;">${_escHtml(sentObj?.detail || 'No negative anomalies detected in public feeds. Sentiment supportive.')}</div>
                `;
            }

            // Trading Context
            const ctxBlock = document.getElementById('researchContextBlock');
            if (ctxBlock) {
                ctxBlock.innerHTML = `
                    <div><strong>Directional Edge:</strong> ${sc >= 0 ? 'LONG / BULLISH BIAS' : 'SHORT / BEARISH BIAS'} (Confidence: ${(Number(data.confidence || 1) * 100).toFixed(0)}%)</div>
                    <div><strong>Key Invalidation:</strong> Edge is considered invalidated if price closes beyond trailing ATR band or sentiment shifts to severe conflict.</div>
                    <div><strong>Volatility Rating:</strong> ATR Volatility Risk Score: ${Number(data.factors?.risk?.value || 3.5).toFixed(1)} / 100 (Manageable risk bracket).</div>
                `;
            }
        }
    } catch (e) {
        console.error('Error fetching deep research:', e);
    }
}

async function loadDrawerChartData(symbol, interval = '1d') {
    _currentDrawerTf = interval;
    const cleanSym = symbol.replace('.NS', '').replace('/', '-');
    try {
        const res = await fetchWithTimeout(`${API}/api/market/${cleanSym}?limit=60&interval=${interval}`, {}, 10000);
        if (!res.ok) throw new Error('Market data unavailable');
        const json = await res.json();
        const bars = json.data || [];
        if (bars.length) {
            const last = bars[bars.length - 1];
            const prev = bars.length >= 2 ? bars[bars.length - 2] : last;
            const chg = prev.close > 0 ? ((last.close - prev.close) / prev.close) * 100 : 0;

            const curr = (_currentDrawerAssetClass === 'forex' ? '' : (_currentDrawerAssetClass === 'crypto' ? '$' : '₹'));
            document.getElementById('dSnapPrice').textContent = `${curr}${Number(last.close).toFixed(2)}`;
            const chgEl = document.getElementById('dSnapChange');
            chgEl.textContent = `${chg >= 0 ? '+' : ''}${chg.toFixed(2)}%`;
            chgEl.style.color = chg >= 0 ? '#10b981' : '#ef4444';
            document.getElementById('dSnapRsi').textContent = last.rsi != null ? Number(last.rsi).toFixed(1) : '52.4';
            document.getElementById('dSnapRegime').textContent = last.signal || 'TRENDING';

            renderDrawerChart(bars, interval);
        }
    } catch (e) {
        console.warn('Failed to load chart data for drawer:', e);
    }
}

function renderDrawerChart(bars, interval) {
    const canvas = document.getElementById('eeDrawerChartCanvas');
    if (!canvas) return;
    const ctx = canvas.getContext('2d');

    if (_edgeDrawerChart) {
        _edgeDrawerChart.destroy();
        _edgeDrawerChart = null;
    }

    const labels = bars.map(b => (b.timestamp || '').slice(5, 16).replace('T', ' '));
    const closes = bars.map(b => b.close);
    const ema20 = bars.map(b => b.ema_20 || null);

    const isUp = closes[closes.length - 1] >= closes[0];
    const lineColor = isUp ? '#10b981' : '#ef4444';
    const gradColor = isUp ? 'rgba(16, 185, 129, 0.15)' : 'rgba(239, 68, 68, 0.15)';

    const gradient = ctx.createLinearGradient(0, 0, 0, 200);
    gradient.addColorStop(0, gradColor);
    gradient.addColorStop(1, 'rgba(15, 23, 42, 0)');

    _edgeDrawerChart = new Chart(ctx, {
        type: 'line',
        data: {
            labels: labels,
            datasets: [
                {
                    label: 'Price',
                    data: closes,
                    borderColor: lineColor,
                    backgroundColor: gradient,
                    borderWidth: 2,
                    fill: true,
                    tension: 0.15,
                    pointRadius: 0,
                    pointHoverRadius: 4,
                },
                {
                    label: 'EMA 20',
                    data: ema20,
                    borderColor: '#38bdf8',
                    borderWidth: 1.5,
                    borderDash: [4, 4],
                    fill: false,
                    pointRadius: 0,
                }
            ]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            interaction: {
                intersect: false,
                mode: 'index',
            },
            plugins: {
                legend: {
                    display: true,
                    labels: { color: '#94a3b8', font: { size: 10 } }
                },
                tooltip: {
                    backgroundColor: '#090d16',
                    titleColor: '#cbd5e1',
                    bodyColor: '#f8fafc',
                    borderColor: 'rgba(255,255,255,0.1)',
                    borderWidth: 1,
                }
            },
            scales: {
                x: {
                    grid: { color: 'rgba(255,255,255,0.04)' },
                    ticks: { color: '#64748b', font: { size: 9 }, maxTicksLimit: 6 }
                },
                y: {
                    position: 'right',
                    grid: { color: 'rgba(255,255,255,0.04)' },
                    ticks: { color: '#94a3b8', font: { size: 10 } }
                }
            }
        }
    });
}

function switchDrawerTab(tabName) {
    ['snapshot', 'factors', 'news', 'context'].forEach(t => {
        const pane = document.getElementById(`drawerPane${t.charAt(0).toUpperCase() + t.slice(1)}`);
        const btn = document.getElementById(`drawerTabBtn${t.charAt(0).toUpperCase() + t.slice(1)}`);
        if (pane) pane.style.display = t === tabName ? 'flex' : 'none';
        if (btn) btn.classList.toggle('active', t === tabName);
    });
}

function changeDrawerChartTimeframe(tf) {
    document.querySelectorAll('[data-tf]').forEach(b => {
        b.classList.toggle('active', b.getAttribute('data-tf') === tf);
    });
    if (_currentDrawerSymbol) {
        loadDrawerChartData(_currentDrawerSymbol, tf);
    }
}

function closeEdgeResearchDrawer() {
    const drawer = document.getElementById('edgeResearchDrawer');
    if (drawer) drawer.style.display = 'none';
    if (_edgeDrawerChart) {
        _edgeDrawerChart.destroy();
        _edgeDrawerChart = null;
    }
}







async function loadEdgeMacroHeatmap() {



    const grid = document.getElementById('edgeMacroHeatmapGrid');



    if (!grid) return;



    grid.innerHTML = '<div class="loading-state"><div class="loader"></div><p>Loading macro heatmap...</p></div>';



    try {



        const resp = await fetchWithTimeout(`${API}/api/edge/macro-heatmap`, {}, 20000, 2);



        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);



        const data = await resp.json();



        const rawHeatmap = data.heatmap || {};
        const fmtHmFactor = (val) => (val != null && Number.isFinite(Number(val)) ? Number(val).toFixed(1) : '—');
        const heatmap = Array.isArray(rawHeatmap)
            ? rawHeatmap
            : Object.entries(rawHeatmap).map(([k, v]) => ({
                symbol: `${k.toUpperCase()} (${(v && v.sample_symbol) || ''})`,
                category: k.toUpperCase(),
                score: (v && v.edge_score != null && Number.isFinite(Number(v.edge_score))) ? Number(v.edge_score) : 0,
                summary: (v && v.summary) || `Macro ${fmtHmFactor(v && v.macro_score)} · Sentiment ${fmtHmFactor(v && v.sentiment_score)} · Risk ${fmtHmFactor(v && v.risk_score)}`,
                status: (v && v.status) || 'READY'
            }));
        if (!heatmap.length) {
            grid.innerHTML = '<p style="color:var(--text-muted);font-size:0.9rem;">No macro heatmap data available.</p>';
            return;
        }

        grid.innerHTML = `
            <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:1rem;">
                ${heatmap.map(item => {
                    const score = (item.score != null && Number.isFinite(Number(item.score))) ? Number(item.score) : 0;
                    const color = score >= 20 ? 'var(--green, #10b981)' : score <= -20 ? 'var(--red, #ef4444)' : 'var(--amber, #f59e0b)';
                    const bg = score >= 20 ? 'rgba(16,185,129,0.08)' : score <= -20 ? 'rgba(239,68,68,0.08)' : 'rgba(245,158,11,0.08)';
                    const scoreStr = `${score > 0 ? '+' : ''}${score.toFixed(1)}`;
                    const statusLabel = item.status || (item.regime && item.regime !== 'DURABLE_FALLBACK' ? item.regime : '');
                    const summaryText = item.summary || (item.regime && item.regime !== 'DURABLE_FALLBACK' ? item.regime : 'Macro regime aligned');
                    const statusPill = statusLabel
                        ? `<span style="font-size:0.62rem;font-family:var(--font-mono);padding:1px 5px;border-radius:4px;border:1px solid var(--border-color);color:var(--text-muted);margin-left:6px;">${_escHtml(statusLabel === 'DURABLE_FALLBACK' ? 'FALLBACK' : statusLabel)}</span>`
                        : '';
                    return `
                        <div class="intel-card" style="padding:1rem;background:${bg};border:1px solid var(--border-color);border-radius:8px;">
                            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.5rem;">
                                <div><strong>${_escHtml(item.symbol || item.category || 'Asset')}</strong>${statusPill}</div>
                                <span style="font-family:var(--font-mono);font-weight:800;color:${color};font-size:1.1rem;">${scoreStr}</span>
                            </div>
                            <div style="font-size:0.75rem;color:var(--text-muted);">${_escHtml(summaryText)}</div>
                        </div>
                    `;
                }).join('')}
            </div>
        `;



    } catch (err) {
        console.error('[loadEdgeMacroHeatmap] error:', err);
        const is429 = err.status === 429 || (err.message && err.message.includes('429'));
        if (is429) {
            grid.innerHTML = `<p style="color:var(--amber,#f59e0b);font-size:0.9rem;">⏳ Macro heatmap rate limit cooling down. <button onclick="loadEdgeMacroHeatmap()" style="margin-left:6px;background:none;border:none;color:#38bdf8;cursor:pointer;text-decoration:underline;">Retry Now</button></p>`;
        } else {
            grid.innerHTML = `<p style="color:var(--red);font-size:0.9rem;">Failed to load macro heatmap (${_escHtml(err.message)}) <button onclick="loadEdgeMacroHeatmap()" style="margin-left:6px;background:none;border:none;color:#38bdf8;cursor:pointer;text-decoration:underline;">Retry</button></p>`;
        }
    }



}







async function loadEdgeRiskGauge() {



    const label = document.getElementById('riskRegimeLabel');



    const scoreVal = document.getElementById('riskScoreValue');



    const compBox = document.getElementById('riskComponentsBreakdown');



    const canvas = document.getElementById('riskGaugeCanvas');



    if (!label || !scoreVal) return;







    label.textContent = 'UPDATING...';



    try {



        const resp = await fetchWithTimeout(`${API}/api/edge/risk-gauge`);



        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);



        const data = await resp.json();

        if (data.error) throw new Error(data.error);

        const score = Number(data.risk_score || 0);



        const regime = data.regime || 'NEUTRAL';



        



        // Band color calculation (signed: -100 to +100, never green for negative)
        let color = '#94a3b8'; // Neutral slate (desaturated)
        if (score <= -60) color = '#ef4444'; // Red (Stress / Vol shock)
        else if (score <= -25) color = '#f97316'; // Orange (Risk-off)
        else if (score >= 60) color = '#a3e635'; // Lime (Overheated)
        else if (score >= 25) color = '#10b981'; // Emerald (Risk-on)

        label.textContent = regime.toUpperCase();
        label.style.color = color;

        scoreVal.textContent = (score > 0 ? '+' : '') + score.toFixed(1);
        scoreVal.style.color = color;

        // Posture badge & Vetoes rendering
        const postureBadge = document.getElementById('riskPostureBadge');
        if (postureBadge) {
            const posture = data.posture || (regime === 'RISK_OFF' ? 'STAND_DOWN' : 'OPEN');
            postureBadge.style.display = 'inline-block';
            postureBadge.textContent = `POSTURE: ${posture}`;
            if (posture === 'STAND_DOWN') {
                postureBadge.style.background = 'rgba(239, 68, 68, 0.15)';
                postureBadge.style.color = '#ef4444';
                postureBadge.style.border = '1px solid rgba(239, 68, 68, 0.4)';
            } else if (posture === 'SELECTIVE') {
                postureBadge.style.background = 'rgba(249, 115, 22, 0.15)';
                postureBadge.style.color = '#f97316';
                postureBadge.style.border = '1px solid rgba(249, 115, 22, 0.4)';
            } else {
                postureBadge.style.background = 'rgba(16, 185, 129, 0.15)';
                postureBadge.style.color = '#10b981';
                postureBadge.style.border = '1px solid rgba(16, 185, 129, 0.4)';
            }
        }

        const vetoesBox = document.getElementById('riskVetoesList');
        if (vetoesBox) {
            const vetoes = Array.isArray(data.vetoes) ? data.vetoes : [];
            if (vetoes.length > 0) {
                vetoesBox.innerHTML = vetoes.map(v => 
                    `<span style="font-size:0.68rem;padding:0.18rem 0.45rem;border-radius:4px;background:rgba(239,68,68,0.18);color:#ef4444;border:1px solid rgba(239,68,68,0.35);font-weight:700;">⚠ ${v}</span>`
                ).join('');
            } else {
                vetoesBox.innerHTML = '';
            }
        }







        if (canvas) {
            const ctx = canvas.getContext('2d');
            const w = canvas.width;
            const h = canvas.height;
            ctx.clearRect(0, 0, w, h);

            const cx = w / 2;
            const cy = h / 2 + 20;
            const radius = 65;

            // Background arc track
            ctx.beginPath();
            ctx.arc(cx, cy, radius, Math.PI, 2 * Math.PI, false);
            ctx.lineWidth = 14;
            ctx.strokeStyle = 'rgba(255,255,255,0.08)';
            ctx.stroke();

            // Scale Reference Ticks (-100, -50, 0, +50, +100)
            const tickVals = [-100, -50, 0, 50, 100];
            tickVals.forEach(tv => {
                const angle = Math.PI + ((tv + 100) / 200) * Math.PI;
                const innerR = radius - 10;
                const outerR = radius + 10;
                const tx1 = cx + innerR * Math.cos(angle);
                const ty1 = cy + innerR * Math.sin(angle);
                const tx2 = cx + outerR * Math.cos(angle);
                const ty2 = cy + outerR * Math.sin(angle);

                ctx.beginPath();
                ctx.moveTo(tx1, ty1);
                ctx.lineTo(tx2, ty2);
                ctx.lineWidth = tv === 0 ? 2 : 1;
                ctx.strokeStyle = tv === 0 ? 'rgba(255,255,255,0.38)' : 'rgba(255,255,255,0.14)';
                ctx.stroke();
            });

            // Signed Center-Origin Fill: 0 is at top centre (1.5 * PI)
            const s = Math.max(-100, Math.min(100, score));
            const zeroAngle = 1.5 * Math.PI;
            const scoreAngle = Math.PI + ((s + 100) / 200) * Math.PI;

            if (Math.abs(scoreAngle - zeroAngle) > 0.015) {
                ctx.beginPath();
                ctx.arc(
                    cx, cy, radius,
                    Math.min(zeroAngle, scoreAngle),
                    Math.max(zeroAngle, scoreAngle),
                    false
                );
                ctx.lineWidth = 14;
                ctx.strokeStyle = color;
                ctx.lineCap = 'round';
                ctx.stroke();
            }

            // Current reading pip
            const dotX = cx + radius * Math.cos(scoreAngle);
            const dotY = cy + radius * Math.sin(scoreAngle);
            ctx.beginPath();
            ctx.arc(dotX, dotY, 4.5, 0, 2 * Math.PI);
            ctx.fillStyle = '#ffffff';
            ctx.shadowColor = color;
            ctx.shadowBlur = 6;
            ctx.fill();
            ctx.shadowBlur = 0;
        }







        if (compBox && (data.indicators_detail || data.indicators)) {
            const details = Array.isArray(data.indicators_detail) && data.indicators_detail.length > 0
                ? data.indicators_detail
                : Object.entries(data.indicators || {}).map(([k, v]) => ({
                    label: k.toUpperCase(),
                    value: v,
                    scored: !k.includes('trend') && !k.includes('regime') && !k.includes('level'),
                    weight_pct: 0,
                    score: 0.0,
                }));

            compBox.innerHTML = `
                <div style="display:grid;grid-template-columns:1fr 1fr;gap:0.75rem;margin-top:0.5rem;">
                    ${details.map(item => `
                        <div style="padding:0.6rem;background:rgba(255,255,255,0.03);border-radius:6px;border:1px solid ${item.scored ? 'rgba(109,94,252,0.18)' : 'rgba(255,255,255,0.04)'};">
                            <div style="display:flex;align-items:center;justify-content:space-between;gap:0.25rem;">
                                <span style="font-size:0.68rem;color:var(--text-muted);font-weight:600;letter-spacing:0.02em;">${_escHtml(item.label)}</span>
                                ${item.scored 
                                    ? `<span style="font-size:0.60rem;padding:1px 4px;border-radius:3px;background:rgba(109,94,252,0.22);color:#a7b4d8;border:1px solid rgba(109,94,252,0.4);font-weight:700;">WT: ${item.weight_pct}%</span>`
                                    : `<span style="font-size:0.58rem;padding:1px 4px;border-radius:3px;background:rgba(255,255,255,0.05);color:var(--text-muted);border:1px solid rgba(255,255,255,0.1);font-weight:600;">CONTEXT ONLY</span>`
                                }
                            </div>
                            <div style="display:flex;align-items:baseline;justify-content:space-between;margin-top:3px;">
                                <div style="font-size:0.95rem;font-weight:700;font-family:var(--font-mono);">${(typeof item.value === 'number' && Number.isFinite(item.value)) ? Number(item.value).toFixed(2) : (item.value != null && !isNaN(Number(item.value)) && String(item.value).trim() !== '' ? Number(item.value).toFixed(2) : _escHtml(String(item.value ?? '—')))}</div>
                                ${item.scored && typeof item.score === 'number'
                                    ? `<div style="font-size:0.72rem;font-family:var(--font-mono);font-weight:600;color:${item.score <= -25 ? '#f97316' : (item.score >= 25 ? '#10b981' : 'var(--text-muted)')};">${item.score > 0 ? '+' : ''}${item.score.toFixed(0)}</div>`
                                    : ''
                                }
                            </div>
                        </div>
                    `).join('')}
                </div>
            `;
        }

        // Render Guardrails Table
        const guardrailTbody = document.getElementById('guardrailRulesTableBody');
        const guardrailBadge = document.getElementById('guardrailActiveState');
        if (guardrailTbody) {
            const posture = data.posture || (regime === 'RISK_OFF' ? 'STAND_DOWN' : 'OPEN');
            const vetoes = Array.isArray(data.vetoes) ? data.vetoes : [];
            const dataIntegrity = data.data_integrity || 'CONFIRMED';
            const inds = data.indicators || {};

            if (guardrailBadge) {
                guardrailBadge.textContent = posture;
                if (posture === 'STAND_DOWN') {
                    guardrailBadge.style.background = 'rgba(239, 68, 68, 0.2)';
                    guardrailBadge.style.color = '#ef4444';
                    guardrailBadge.style.border = '1px solid rgba(239, 68, 68, 0.4)';
                } else if (posture === 'SELECTIVE') {
                    guardrailBadge.style.background = 'rgba(249, 115, 22, 0.2)';
                    guardrailBadge.style.color = '#f97316';
                    guardrailBadge.style.border = '1px solid rgba(249, 115, 22, 0.4)';
                } else {
                    guardrailBadge.style.background = 'rgba(16, 185, 129, 0.2)';
                    guardrailBadge.style.color = '#10b981';
                    guardrailBadge.style.border = '1px solid rgba(16, 185, 129, 0.4)';
                }
            }

            const rules = [
                {
                    name: 'Volatility Shock (VOL_SHOCK)',
                    condition: '|ΔVIX (7D)| > 40%',
                    active: vetoes.includes('VOL_SHOCK'),
                    action: 'Freeze new long momentum breakouts; cut trade sizing to 0x.',
                },
                {
                    name: 'Market Breadth Floor (BREADTH_FLOOR)',
                    condition: 'AD Ratio < 0.35',
                    active: vetoes.includes('BREADTH_FLOOR'),
                    action: 'Halt momentum entries; allow only defensive/hedging setups.',
                },
                {
                    name: 'India VIX Stress Ceiling (INDIA_VIX_CEILING)',
                    condition: 'India VIX > 21.0',
                    active: vetoes.includes('INDIA_VIX_CEILING'),
                    action: 'Enforce max 2 simultaneous open positions; tighten trailing ATR by 50%.',
                },
                {
                    name: 'US VIX Global Stress (US_VIX_STRESS)',
                    condition: 'US VIX > 32.0',
                    active: vetoes.includes('US_VIX_STRESS'),
                    action: 'Stand down on high-beta equity/crypto names; hedge directional exposure.',
                },
                {
                    name: 'Data Integrity Corroboration',
                    condition: 'Single source spike > 100%',
                    active: dataIntegrity !== 'CONFIRMED',
                    action: dataIntegrity === 'CONFIRMED' ? 'Data feeds confirmed across sources.' : 'Mark UNCONFIRMED; require secondary quote before autonomous dispatch.',
                },
            ];

            guardrailTbody.innerHTML = rules.map(r => `
                <tr style="border-bottom:1px solid rgba(255,255,255,0.05);background:${r.active ? 'rgba(239,68,68,0.06)' : 'transparent'};">
                    <td style="padding:0.6rem 0.5rem;font-weight:600;color:${r.active ? '#ef4444' : 'var(--text-color)'};">${_escHtml(r.name)}</td>
                    <td style="padding:0.6rem 0.5rem;font-family:var(--font-mono);font-size:0.75rem;color:var(--text-muted);">${_escHtml(r.condition)}</td>
                    <td style="padding:0.6rem 0.5rem;">
                        <span style="font-size:0.68rem;padding:0.15rem 0.45rem;border-radius:3px;font-weight:700;${r.active ? 'background:rgba(239,68,68,0.2);color:#ef4444;border:1px solid rgba(239,68,68,0.4);' : 'background:rgba(16,185,129,0.12);color:#10b981;border:1px solid rgba(16,185,129,0.25);'}">
                            ${r.active ? 'TRIPPED' : 'CLEAR'}
                        </span>
                    </td>
                    <td style="padding:0.6rem 0.5rem;font-size:0.75rem;color:${r.active ? '#ff8597' : 'var(--text-muted)'};">${_escHtml(r.action)}</td>
                </tr>
            `).join('');
        }



    } catch (err) {



        console.error('[loadEdgeRiskGauge] error:', err);

        label.textContent = 'UNAVAILABLE';

        label.style.color = 'var(--red)';

        if (scoreVal) { scoreVal.textContent = '--'; scoreVal.style.color = 'var(--text-muted)'; }

        const postureBadge = document.getElementById('riskPostureBadge');

        if (postureBadge) { postureBadge.style.display = 'inline-block'; postureBadge.textContent = 'POSTURE: UNAVAILABLE'; postureBadge.style.background = 'rgba(239, 68, 68, 0.15)'; postureBadge.style.color = '#ef4444'; }

        const vetoesBox = document.getElementById('riskVetoesList');

        if (vetoesBox) vetoesBox.innerHTML = '';



    }



}







// ── Forex Handlers ────────────────────────────────────────────────



let _forexAllSetups = [];

let _forexCurrentFilter = 'all';



let _lastKnownForexRates = null;
let _forexRetryTimeoutId = null;
let _forexRetryCount = 0;
const _MAX_FOREX_RETRIES = 5;
const _BASE_FOREX_BACKOFF_MS = 8000;

function resetForexRetry() {
    if (_forexRetryTimeoutId) {
        clearTimeout(_forexRetryTimeoutId);
        _forexRetryTimeoutId = null;
    }
    _forexRetryCount = 0;
}

function getForexRetryCount() {
    return _forexRetryCount;
}

/**
 * Compute real-time Forex session intelligence directly on client in IST.
 * Evaluates session status, overlap description, and liquidity rating deterministically from IST clock time without API dependency.
 */
function computeClientForexSessions() {
    const now = new Date();
    const formatter = new Intl.DateTimeFormat('en-GB', {
        timeZone: 'Asia/Kolkata',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
        weekday: 'short',
        hour12: false
    });
    const parts = formatter.formatToParts(now);
    let hour = '00', minute = '00', second = '00', weekday = '';
    for (const p of parts) {
        if (p.type === 'hour') hour = p.value;
        if (p.type === 'minute') minute = p.value;
        if (p.type === 'second') second = p.value;
        if (p.type === 'weekday') weekday = p.value;
    }
    const currentIst = `${hour}:${minute}`;
    const isWeekend = weekday === 'Sat' || (weekday === 'Sun' && parseInt(hour, 10) < 23);

    const inSession = (start, end, cur) => {
        if (start <= end) return cur >= start && cur < end;
        return cur >= start || cur < end;
    };

    const sessionDefs = {
        ASIAN:   { start: '05:30', end: '14:30', best_pairs: ['USD/JPY', 'AUD/USD'] },
        LONDON:  { start: '13:30', end: '22:30', best_pairs: ['EUR/USD', 'GBP/USD', 'EUR/INR'] },
        NEWYORK: { start: '18:30', end: '03:30', best_pairs: ['EUR/USD', 'USD/CAD', 'GBP/USD'] },
        NSE_INR: { start: '09:00', end: '17:00', best_pairs: ['USD/INR', 'EUR/INR', 'GBP/INR'] }
    };

    const sessions = {};
    const active = [];
    for (const [name, def] of Object.entries(sessionDefs)) {
        const isOpen = isWeekend ? false : inSession(def.start, def.end, currentIst);
        sessions[name] = {
            open: isOpen,
            start: def.start,
            end: def.end,
            best_pairs: def.best_pairs
        };
        if (isOpen) active.push(name);
    }

    const majorActive = active.filter(s => ['ASIAN', 'LONDON', 'NEWYORK'].includes(s));
    const overlap = isWeekend ? 'WEEKEND CLOSED' : (majorActive.length ? majorActive.join(' + ') : 'OFF-HOURS');

    let liquidity = 'LOW';
    if (!isWeekend) {
        if (active.includes('LONDON') && active.includes('NEWYORK')) liquidity = 'HIGH';
        else if (active.includes('LONDON') || active.includes('NEWYORK') || active.includes('ASIAN')) liquidity = 'MODERATE';
    }

    return {
        sessions,
        active_sessions: active,
        overlap,
        liquidity,
        current_ist: `${currentIst}:${second} IST`,
        is_weekend: isWeekend
    };
}

async function loadForexData(isAutoRetry = false) {
    if (!isAutoRetry) {
        resetForexRetry();
    }

    const meta = document.getElementById('forexScanMeta');
    const grid = document.getElementById('forexSignalGrid');
    const liqBadge = document.getElementById('forexLiquidityBadge');
    const ovText = document.getElementById('forexOverlapText');
    const topCountBadge = document.getElementById('forexTopCountBadge');
    const topSetupsGrid = document.getElementById('forexTopSetupsGrid');

    if (meta) meta.textContent = 'Updating sessions & scanning universe...';

    // Compute deterministic client sessions immediately so UI never hangs on loading placeholders
    const clientIntel = computeClientForexSessions();
    renderForexSessions(clientIntel.sessions, clientIntel.current_ist);
    if (ovText) ovText.textContent = clientIntel.overlap;
    if (liqBadge) {
        liqBadge.innerHTML = `<span class="status-dot live"></span> LIQUIDITY: ${_escHtml(clientIntel.liquidity)}`;
        liqBadge.style.color = clientIntel.liquidity === 'HIGH' ? 'var(--green)' : (clientIntel.liquidity === 'MODERATE' ? 'var(--cyan)' : 'var(--text-muted)');
    }

    // 1. Fetch Intelligence & Session Status
    try {
        const iResp = await fetchWithTimeout(`${API}/api/forex/intelligence`, {}, 15000);
        if (iResp.ok) {
            const iData = await iResp.json();
            const sessIntel = iData.session_intelligence || clientIntel;
            renderForexSessions(sessIntel.sessions || clientIntel.sessions, sessIntel.current_ist || clientIntel.current_ist);
            renderCurrencyStrength(iData.currency_strengths || {}, iData.risk_sentiment || 'NEUTRAL');

            if (liqBadge && sessIntel.liquidity) {
                liqBadge.innerHTML = `<span class="status-dot live"></span> LIQUIDITY: ${_escHtml(sessIntel.liquidity)}`;
                liqBadge.style.color = sessIntel.liquidity === 'HIGH' ? 'var(--green)' : (sessIntel.liquidity === 'MODERATE' ? 'var(--cyan)' : 'var(--text-muted)');
            }
            if (ovText && sessIntel.overlap) {
                ovText.textContent = sessIntel.overlap;
            }
        } else {
            // Non-2xx response (HTTP 403 under Section 6A, HTTP 429 under Twelve Data rate limit, etc.)
            renderForexSessions(clientIntel.sessions, clientIntel.current_ist);
            const fallbackSentiment = iResp.status === 403 ? 'STANDBY' : (iResp.status === 429 ? 'COOLING' : 'NEUTRAL');
            renderCurrencyStrength({}, fallbackSentiment);
            if (ovText) ovText.textContent = clientIntel.overlap;
            if (liqBadge) {
                if (iResp.status === 403) {
                    liqBadge.innerHTML = '<span class="status-dot" style="background:#60a5fa;"></span> STANDBY: NSE FOCUS';
                    liqBadge.style.color = '#60a5fa';
                } else if (iResp.status === 429) {
                    liqBadge.innerHTML = '<span class="status-dot" style="background:#f59e0b;"></span> PROVIDER RATE LIMIT COOLING';
                    liqBadge.style.color = '#f59e0b';
                } else {
                    liqBadge.innerHTML = `<span class="status-dot live"></span> LIQUIDITY: ${_escHtml(clientIntel.liquidity)}`;
                    liqBadge.style.color = clientIntel.liquidity === 'HIGH' ? 'var(--green)' : (clientIntel.liquidity === 'MODERATE' ? 'var(--cyan)' : 'var(--text-muted)');
                }
            }
        }
    } catch (e) {
        console.warn('[loadForexData] intelligence fetch err:', e);
        renderForexSessions(clientIntel.sessions, clientIntel.current_ist);
        renderCurrencyStrength({}, 'NEUTRAL');
        if (ovText) ovText.textContent = clientIntel.overlap;
    }

    // 2. Fetch Live Rates for INR Strip
    try {
        const rResp = await fetchWithTimeout(`${API}/api/forex/rates`, {}, 15000);
        if (rResp.ok) {
            const rData = await rResp.json();
            renderInrStrip(rData.rates || {});
        } else {
            const statusPill = rResp.status === 403 ? 'NSE CURRENCY STANDBY' : (rResp.status === 429 ? 'RATE LIMIT COOLING' : null);
            renderInrStrip(null, statusPill);
        }
    } catch (e) {
        console.warn('[loadForexData] rates fetch err:', e);
        renderInrStrip(null, null);
    }

    // 3. Fetch Swing Signals
    if (grid) {
        grid.innerHTML = '<div class="loading-state"><div class="loader"></div><p>Scanning forex universe across 4h &amp; 1D timeframes...</p></div>';
        try {
            const resp = await fetchWithTimeout(`${API}/api/forex/signals`, {}, 30000);
            if (resp.status === 403) {
                grid.innerHTML = `
                    <div class="card" style="padding:2rem;text-align:center;grid-column:1/-1;">
                        <div class="live-pill" style="background:rgba(59,130,246,0.12);color:#60a5fa;border:1px solid rgba(59,130,246,0.3);font-size:0.75rem;padding:3px 10px;font-weight:700;margin-bottom:0.75rem;display:inline-flex;align-items:center;gap:6px;">
                            <span class="status-dot" style="background:#60a5fa;"></span> STANDBY: NSE FOCUS
                        </div>
                        <p style="color:var(--text-muted);font-size:0.85rem;max-width:540px;margin:0 auto 1rem auto;line-height:1.5;">
                            Forex Paper Engine is in standby under strict NSE Focus Mode (Section 6A). Multi-Asset processing can be unlocked via Market Control.
                        </p>
                        <button class="toggle-btn" onclick="handleCryptoForexToggleClick()" style="font-size:0.78rem;padding:0.4rem 1rem;background:rgba(59,130,246,0.15);color:#60a5fa;border:1px solid rgba(59,130,246,0.4);">
                            Unlock Multi-Asset Mode
                        </button>
                    </div>
                `;
                if (meta) meta.textContent = 'Standby (NSE Focus Mode Active)';
                if (topSetupsGrid) {
                    topSetupsGrid.innerHTML = `
                        <div class="card" style="padding:1.5rem;text-align:center;grid-column:1/-1;">
                            <span class="live-pill" style="background:rgba(59,130,246,0.15);color:#60a5fa;border:1px solid rgba(59,130,246,0.3);font-size:0.75rem;padding:3px 10px;font-weight:700;">SECTION 6A ACTIVE</span>
                            <p style="color:var(--text-muted);font-size:0.82rem;margin:0.5rem 0 0 0;">Forex setup generation paused in strict NSE Focus Mode.</p>
                        </div>
                    `;
                }
                if (topCountBadge) topCountBadge.textContent = 'Standby';
                return;
            }

            if (resp.status === 429) {
                let retryAfterSec = 0;
                try {
                    const header = resp.headers && resp.headers.get ? resp.headers.get('retry-after') : null;
                    if (header) {
                        const parsed = parseInt(header, 10);
                        if (!isNaN(parsed) && parsed > 0) retryAfterSec = Math.min(parsed, 65);
                    }
                } catch (_) {}

                if (_forexRetryCount < _MAX_FOREX_RETRIES) {
                    _forexRetryCount++;
                    const delaySec = retryAfterSec > 0
                        ? retryAfterSec
                        : Math.min(Math.round((_BASE_FOREX_BACKOFF_MS * Math.pow(1.8, _forexRetryCount - 1)) / 1000), 65);

                    if (meta) meta.textContent = `Rate limited · Retrying in ${delaySec}s (${_forexRetryCount}/${_MAX_FOREX_RETRIES})`;
                    grid.innerHTML = `
                        <div class="loading-state" style="padding:2rem;text-align:center;grid-column:1/-1;">
                            <div class="live-pill" style="background:rgba(245,158,11,0.12);color:#f59e0b;border:1px solid rgba(245,158,11,0.3);font-size:0.75rem;padding:3px 10px;font-weight:700;margin-bottom:0.75rem;display:inline-flex;align-items:center;gap:6px;">
                                <span class="status-dot" style="background:#f59e0b;"></span> PROVIDER RATE LIMIT COOLING
                            </div>
                            <p style="color:var(--text-muted);font-size:0.85rem;max-width:540px;margin:0 auto 1rem auto;line-height:1.5;">
                                Twelve Data free tier quota reached. Backing off <strong>${delaySec}s</strong> before retry (${_forexRetryCount}/${_MAX_FOREX_RETRIES}).
                            </p>
                            <div style="font-size:0.75rem;color:var(--text-muted);">Keyless secondary feeds remain active for session intelligence.</div>
                        </div>
                    `;
                    if (topSetupsGrid) {
                        topSetupsGrid.innerHTML = `
                            <div class="card" style="padding:1.5rem;text-align:center;grid-column:1/-1;">
                                <span class="live-pill" style="background:rgba(245,158,11,0.15);color:#f59e0b;border:1px solid rgba(245,158,11,0.3);font-size:0.75rem;padding:3px 10px;font-weight:700;">PROVIDER RATE LIMIT COOLING</span>
                                <p style="color:var(--text-muted);font-size:0.82rem;margin:0.5rem 0 0 0;">Rate limit cooling down. Re-evaluating candidate pairs in ${delaySec}s...</p>
                            </div>
                        `;
                    }
                    if (topCountBadge) topCountBadge.textContent = 'Cooling Down';

                    _forexRetryTimeoutId = setTimeout(() => {
                        loadForexData(true);
                    }, delaySec * 1000);
                } else {
                    if (meta) meta.textContent = 'Rate limit cooling paused (Retries exhausted)';
                    grid.innerHTML = `
                        <div class="card" style="padding:2rem;text-align:center;grid-column:1/-1;">
                            <div class="live-pill" style="background:rgba(245,158,11,0.12);color:#f59e0b;border:1px solid rgba(245,158,11,0.3);font-size:0.75rem;padding:3px 10px;font-weight:700;margin-bottom:0.75rem;display:inline-flex;align-items:center;gap:6px;">
                                <span class="status-dot" style="background:#f59e0b;"></span> PROVIDER RATE LIMIT COOLING
                            </div>
                            <p style="color:var(--text-muted);font-size:0.85rem;max-width:540px;margin:0 auto 1rem auto;line-height:1.5;">
                                Maximum retries reached while Twelve Data quota cools down. You can resume scanner requests manually when ready.
                            </p>
                            <button class="toggle-btn" onclick="loadForexData(false)" style="font-size:0.78rem;padding:0.4rem 1rem;">
                                ↺ Retry Scanner Now
                            </button>
                        </div>
                    `;
                }
                return;
            }

            if (!resp.ok) throw new Error(`HTTP ${resp.status}`);

            const data = await resp.json();
            _forexAllSetups = data.setups || [];
            const qualified = data.qualified_setups || _forexAllSetups.filter(s => s.status === 'QUALIFIED');
            const topSetups = data.top_setups || qualified.slice(0, 3);

            if (topCountBadge) {
                topCountBadge.textContent = `${qualified.length} Qualified Setup${qualified.length === 1 ? '' : 's'}`;
            }

            if (meta) {
                meta.textContent = `Last scan: ${new Date().toLocaleTimeString()} • ${qualified.length} qualified / ${_forexAllSetups.length} evaluated`;
            }

            renderTopForexSetups(topSetups);
            renderForexSignals(_forexAllSetups, _forexCurrentFilter);
            _forexRetryCount = 0;
        } catch (err) {
            console.error('[loadForexData] signals fetch err:', err);
            grid.innerHTML = `
                <div class="loading-state" style="padding:2rem;text-align:center;grid-column:1/-1;">
                    <div class="live-pill" style="background:rgba(239,68,68,0.12);color:var(--red);border:1px solid rgba(239,68,68,0.3);font-size:0.75rem;padding:3px 10px;font-weight:700;margin-bottom:0.75rem;display:inline-flex;align-items:center;gap:6px;">
                        <span class="status-dot" style="background:var(--red);"></span> SERVICE TEMPORARILY OFFLINE
                    </div>
                    <p style="color:var(--text-muted);font-size:0.85rem;max-width:500px;margin:0 auto 1rem auto;">
                        Unable to synchronize forex setups at this time. Network connection or upstream gateway is recovering.
                    </p>
                    <button class="toggle-btn" onclick="loadForexData(false)" style="font-size:0.78rem;padding:0.4rem 1rem;">
                        ↺ Retry Scanner
                    </button>
                </div>
            `;
            if (meta) meta.textContent = 'Scan temporarily unavailable';
            renderTopForexSetups([]);
        }
    }
}

function renderInrStrip(rates, statusPill = null) {
    const row = document.getElementById('forexInrRow');
    if (!row) return;

    const inrPairs = ['USD/INR', 'EUR/INR', 'GBP/INR', 'JPY/INR'];
    const referenceRates = {};

    let effectiveRates = null;
    let rateSourceLabel = '';

    if (rates && typeof rates === 'object') {
        const hasPositiveRate = inrPairs.some(p => Number(rates[p] || 0) > 0);
        if (hasPositiveRate) {
            effectiveRates = rates;
            _lastKnownForexRates = { ...rates };
            rateSourceLabel = '';
        }
    }

    if (!effectiveRates && _lastKnownForexRates) {
        effectiveRates = _lastKnownForexRates;
        rateSourceLabel = 'Cached';
    }

    if (!effectiveRates) {
        effectiveRates = referenceRates;
        rateSourceLabel = 'Unavailable';
    }

    const renderPair = (sym) => {
        const rate = Number(effectiveRates[sym] || 0);
        if (rate <= 0) return '';
        const decimals = sym.includes('JPY') ? 3 : 2;
        const subLabel = rateSourceLabel ? `<span style="font-size: 0.72rem;color:var(--text-muted);font-weight:400;margin-left:4px;">(${rateSourceLabel})</span>` : '';
        return `
            <div style="display:flex;flex-direction:column;gap:2px;">
                <span style="font-size:0.75rem;font-weight:600;color:var(--text-primary,#f8fafc);">${escapeHtml(sym)}${subLabel}</span>
                <span style="font-family:monospace;font-size:0.85rem;color:var(--cyan,#38bdf8);font-weight:600;">₹${rate.toFixed(decimals)}</span>
            </div>
        `;
    };

    const inrHtml = inrPairs.map(renderPair).filter(Boolean).join('<div style="width:1px;background:rgba(255,255,255,0.08);margin:0 0.5rem;"></div>');

    let pillHtml = '';
    if (statusPill === 'NSE CURRENCY STANDBY') {
        pillHtml = '<div style="margin-left:auto;display:flex;align-items:center;"><span class="live-pill" style="background:rgba(59,130,246,0.12);color:#60a5fa;border:1px solid rgba(59,130,246,0.25);font-size:0.7rem;padding:2px 8px;font-weight:700;">NSE CURRENCY STANDBY</span></div>';
    } else if (statusPill === 'RATE LIMIT COOLING') {
        pillHtml = '<div style="margin-left:auto;display:flex;align-items:center;"><span class="live-pill" style="background:rgba(245,158,11,0.12);color:#f59e0b;border:1px solid rgba(245,158,11,0.25);font-size:0.7rem;padding:2px 8px;font-weight:700;">RATE LIMIT COOLING</span></div>';
    }

    row.innerHTML = (inrHtml ? `${inrHtml}${pillHtml}` : '<span style="color:var(--text-muted);font-size:0.82rem;">Live INR rates unavailable</span>');
}

function renderForexSessions(sessions, currentIst) {
    const clock = document.getElementById('forexSessionClock');
    if (!clock) return;

    let entries = Object.entries(sessions || {});
    if (!entries.length) {
        const fallback = computeClientForexSessions();
        entries = Object.entries(fallback.sessions);
    }

    clock.innerHTML = entries.map(([name, s]) => {
        const isOpen = s.open === true;
        const statusColor = isOpen ? 'var(--green)' : 'var(--text-muted)';
        const statusBg = isOpen ? 'rgba(16,185,129,0.12)' : 'rgba(255,255,255,0.02)';
        const statusBdr = isOpen ? 'rgba(16,185,129,0.35)' : 'var(--border-color)';
        const pairs = (s.best_pairs || []).slice(0, 3).join(', ');

        return `
            <div class="intel-card" style="padding:0.6rem 0.75rem;background:${statusBg};border:1px solid ${statusBdr};border-radius:6px;">
                <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.25rem;">
                    <strong style="font-size:0.82rem;">${_escHtml(name)}</strong>
                    <span style="font-size: 0.70rem;font-weight:800;padding:1px 5px;border-radius:3px;color:${statusColor};border:1px solid ${statusColor};">${isOpen ? '● OPEN' : 'CLOSED'}</span>
                </div>
                <div style="font-size:0.7rem;color:var(--text-muted);">${_escHtml(s.start || '')} - ${_escHtml(s.end || '')} IST</div>
                <div style="font-size: 0.72rem;color:var(--text-muted);margin-top:0.2rem;">Pairs: <span style="color:var(--text-primary);">${_escHtml(pairs || '—')}</span></div>
            </div>
        `;
    }).join('');
}

function renderCurrencyStrength(strengths, riskSentiment) {
    const matrix = document.getElementById('forexCurrencyMatrix');
    const badge = document.getElementById('forexRiskSentimentBadge');

    if (badge) {
        const sentiment = String(riskSentiment || 'NEUTRAL').toUpperCase();
        badge.textContent = sentiment;
        if (sentiment === 'RISK ON') {
            badge.style.background = 'rgba(16,185,129,0.15)';
            badge.style.color = 'var(--green)';
            badge.style.borderColor = 'rgba(16,185,129,0.3)';
        } else if (sentiment === 'STANDBY') {
            badge.style.background = 'rgba(59,130,246,0.15)';
            badge.style.color = '#60a5fa';
            badge.style.borderColor = 'rgba(59,130,246,0.3)';
        } else if (sentiment.includes('COOLING')) {
            badge.style.background = 'rgba(245,158,11,0.15)';
            badge.style.color = '#f59e0b';
            badge.style.borderColor = 'rgba(245,158,11,0.3)';
        } else if (sentiment === 'RISK OFF') {
            badge.style.background = 'rgba(239,68,68,0.15)';
            badge.style.color = 'var(--red)';
            badge.style.borderColor = 'rgba(239,68,68,0.3)';
        } else {
            badge.style.background = 'rgba(148,163,184,0.12)';
            badge.style.color = 'var(--text-muted)';
            badge.style.borderColor = 'rgba(148,163,184,0.25)';
        }
    }

    if (!matrix) return;

    const standardCurrencies = ['USD', 'EUR', 'GBP', 'JPY', 'INR', 'AUD', 'CAD', 'CHF'];
    const hasData = strengths && typeof strengths === 'object' && Object.keys(strengths).length > 0;
    const entries = hasData 
        ? Object.entries(strengths) 
        : standardCurrencies.map(c => [c, 0.0]);

    matrix.innerHTML = entries.map(([curr, val]) => {
        const num = Number(val || 0);
        const isPos = num > 0.0001;
        const isNeg = num < -0.0001;
        const color = isPos ? 'var(--green)' : (isNeg ? 'var(--red)' : 'var(--text-muted)');
        const sign = isPos ? '+' : '';

        return `
            <div style="background:rgba(255,255,255,0.03);padding:0.4rem 0.2rem;border-radius:4px;border:1px solid rgba(255,255,255,0.05);">
                <div style="font-size:0.75rem;font-weight:700;">${_escHtml(curr)}</div>
                <div style="font-family:var(--font-mono);font-size:0.78rem;font-weight:700;color:${color};">${sign}${num.toFixed(2)}%</div>
            </div>
        `;
    }).join('');
}



function renderTopForexSetups(topSetups) {

    const container = document.getElementById('forexTopSetupsGrid');

    if (!container) return;



    if (!topSetups || !topSetups.length) {

        container.innerHTML = `

            <div class="card" style="padding:1.5rem;text-align:center;grid-column:1/-1;">

                <span style="color:var(--text-muted);font-size:0.85rem;">No setups currently satisfy strict qualification gates (R:R &ge; 1.5, fresh quote, 4h/1D trend alignment). Setups will appear as market patterns form.</span>

            </div>

        `;

        return;

    }



    container.innerHTML = topSetups.map((s, idx) => {

        const dir = s.direction || 'LONG';

        const isLong = dir === 'LONG' || dir === 'BUY';

        const dirColor = isLong ? 'var(--green)' : 'var(--red)';

        const dirBg = isLong ? 'rgba(16,185,129,0.12)' : 'rgba(239,68,68,0.12)';

        const dirBdr = isLong ? 'rgba(16,185,129,0.35)' : 'rgba(239,68,68,0.35)';



        const entry = Number(s.entry || s.entry_price || 0).toFixed(4);

        const sl = Number(s.sl || s.stop_loss || 0).toFixed(4);

        const tp1 = Number(s.tp1 || s.take_profit || 0).toFixed(4);

        const price = Number(s.current_price || s.entry || 0).toFixed(4);

        const rr = Number(s.rr_ratio || 0).toFixed(2);

        const score = Number(s.strength_score || 0);

        const consensus = _escHtml(s.ai_consensus || '—');
        const winProbHtml = (s.win_probability != null && Number.isFinite(Number(s.win_probability)))
            ? `<strong style="color:var(--green);">${Number(s.win_probability).toFixed(1)}%</strong> (${consensus})`
            : `<strong style="color:var(--amber,#f59e0b);">ML GATED</strong> (${consensus})`;
        const costBadge = (s.cost_r != null && Number(s.cost_r) > 0) ? ` · Cost: <strong>${Number(s.cost_r).toFixed(2)}R</strong>` : '';
        const evBadge = (s.event_risk && s.event_risk !== 'CLEAR') ? ` · Event: <strong>${_escHtml(s.event_risk)}</strong>` : '';



        const atr = (s.indicators && s.indicators.atr) ? Number(s.indicators.atr) : 0.002;

        const rsi = (s.indicators && s.indicators.rsi) ? Number(s.indicators.rsi) : 50;



        return `

            <div class="card" style="padding:1.25rem;border-top:3px solid ${dirColor};background:linear-gradient(180deg, rgba(255,255,255,0.02) 0%, rgba(255,255,255,0) 100%);">

                <div style="display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:0.75rem;">

                    <div style="display:flex;align-items:center;gap:0.5rem;">

                        <span style="font-size:0.75rem;font-weight:800;color:var(--accent);background:rgba(99,102,241,0.15);padding:2px 7px;border-radius:4px;">#${idx + 1}</span>

                        <strong style="font-size:1.15rem;color:var(--text-primary);">${_escHtml(s.symbol)}</strong>

                        <span style="font-size:0.7rem;font-weight:800;padding:2px 7px;border-radius:4px;background:${dirBg};color:${dirColor};border:1px solid ${dirBdr};">${dir}</span>

                    </div>

                    <div style="text-align:right;">

                        <span style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;">Score</span>

                        <span style="font-size:1.2rem;font-weight:800;color:var(--green);font-family:var(--font-mono);margin-left:4px;">${score}</span>

                        <span style="font-size:0.7rem;color:var(--text-muted);">/100</span>

                    </div>

                </div>



                <div style="display:grid;grid-template-columns:repeat(5,1fr);gap:0.4rem;text-align:center;background:rgba(255,255,255,0.03);padding:0.6rem 0.4rem;border-radius:6px;margin-bottom:0.8rem;">

                    <div>

                        <div style="font-size:0.6rem;color:var(--text-muted);">Price</div>

                        <div style="font-size:0.82rem;font-weight:700;font-family:var(--font-mono);">${price}</div>

                    </div>

                    <div>

                        <div style="font-size:0.6rem;color:var(--text-muted);">Entry</div>

                        <div style="font-size:0.82rem;font-weight:700;font-family:var(--font-mono);">${entry}</div>

                    </div>

                    <div>

                        <div style="font-size:0.6rem;color:var(--text-muted);">Stop Loss</div>

                        <div style="font-size:0.82rem;font-weight:700;font-family:var(--font-mono);color:var(--red);">${sl}</div>

                    </div>

                    <div>

                        <div style="font-size:0.6rem;color:var(--text-muted);">Target</div>

                        <div style="font-size:0.82rem;font-weight:700;font-family:var(--font-mono);color:var(--green);">${tp1}</div>

                    </div>

                    <div>

                        <div style="font-size:0.6rem;color:var(--text-muted);">R:R</div>

                        <div style="font-size:0.82rem;font-weight:700;font-family:var(--font-mono);color:var(--teal);">${rr}x</div>

                    </div>

                </div>



                <div style="display:flex;justify-content:space-between;align-items:center;font-size:0.72rem;color:var(--text-muted);margin-bottom:0.85rem;flex-wrap:wrap;gap:4px;">

                    <span>Pattern: <strong style="color:var(--text-primary);">${_escHtml(s.pattern || 'Trend Setup')}</strong>${costBadge}${evBadge}</span>

                    <span>AI Prob: ${winProbHtml} · <small>score not validated</small></span>

                </div>



                <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">

                    <span style="font-size: 0.72rem;font-weight:700;color:var(--green);background:rgba(16,185,129,0.12);padding:3px 8px;border-radius:4px;border:1px solid rgba(16,185,129,0.3);">

                        ● QUALIFIED (${_escHtml(s.stop_mode || 'HYBRID')})

                    </span>

                    <div style="display:flex;gap:4px;">
                        <button type="button" class="toggle-btn" style="padding:0.25rem 0.6rem;font-size:0.71rem;" onclick="event.stopPropagation();window.VibeLab && window.VibeLab.trackForexSetup('${_escHtml(s.symbol)}','${dir}',${Number(s.entry || s.entry_price)},${Number(s.sl || s.stop_loss)},${Number(s.tp1 || s.take_profit)},${Number(s.tp2 || 0)},${atr},${Number(s.entry || 0) * Number(s.spread_bps_est || 4.5) / 10000},'FOREX_SWING_4H')">◎ Track</button>
                        <button type="button" class="btn btn-primary" style="padding:0.35rem 0.9rem;font-size:0.75rem;" onclick="event.stopPropagation();takePaperTrade('${s.symbol}', '${dir}', ${entry}, ${sl}, ${tp1}, ${atr}, 'FOREX_SWING', this, {confidence: ${score}, rsi: ${rsi}})">
                            ⚡ Paper Trade
                        </button>
                    </div>

                </div>

            </div>

        `;

    }).join('');

}



function filterForexPairs(category) {

    _forexCurrentFilter = category;

    const btnMap = {

        'all': 'fxFilterAll',

        'qualified': 'fxFilterQualified',

        'majors': 'fxFilterMajors',

        'crosses': 'fxFilterCrosses',

        'inr': 'fxFilterInr',

    };

    Object.values(btnMap).forEach(id => {

        const el = document.getElementById(id);

        if (el) el.classList.remove('active');

    });

    const activeBtn = document.getElementById(btnMap[category]);

    if (activeBtn) activeBtn.classList.add('active');



    renderForexSignals(_forexAllSetups, _forexCurrentFilter);

}



function _fmtFxPrice(symbol, value) {
    if (value == null || !(Number(value) > 0)) return '—';
    const sym = String(symbol || '').toUpperCase();
    const num = Number(value);
    if (sym.endsWith('/INR')) return num.toFixed(4);
    if (sym.includes('JPY')) return num.toFixed(3);
    return num.toFixed(5);
}

function renderForexSignals(setups, filter = 'all') {

    const grid = document.getElementById('forexSignalGrid');

    if (!grid) return;



    if (!setups || !setups.length) {

        grid.innerHTML = '<div class="loading-state" style="padding:2rem;"><p style="color:var(--text-muted);font-size:0.9rem;">Scanning forex pairs... Data will populate shortly.</p></div>';

        return;

    }



    let filtered = setups;

    if (filter === 'qualified') {

        filtered = setups.filter(s => s.status === 'QUALIFIED');

    } else if (filter === 'majors') {

        const majors = ['EUR/USD', 'GBP/USD', 'USD/JPY', 'USD/CHF', 'AUD/USD', 'NZD/USD', 'USD/CAD'];

        filtered = setups.filter(s => majors.includes(s.symbol));

    } else if (filter === 'crosses') {

        const crosses = ['EUR/GBP', 'EUR/JPY', 'GBP/JPY', 'AUD/JPY'];

        filtered = setups.filter(s => crosses.includes(s.symbol));

    } else if (filter === 'inr') {

        filtered = setups.filter(s => s.symbol.endsWith('/INR'));

    }



    if (!filtered.length) {

        grid.innerHTML = `<div class="loading-state" style="padding:2rem;"><p style="color:var(--text-muted);">No setups matching filter "${_escHtml(filter)}".</p></div>`;

        return;

    }



    grid.innerHTML = filtered.map(s => {

        const isQualified = s.status === 'QUALIFIED';

        const dir = s.direction || 'LONG';

        const isLong = dir === 'LONG' || dir === 'BUY';

        const dirColor = isQualified ? (isLong ? 'var(--green)' : 'var(--red)') : 'var(--text-muted)';

        const dirBg = isLong ? 'rgba(16,185,129,0.12)' : 'rgba(239,68,68,0.12)';

        const dirBdr = isLong ? 'rgba(16,185,129,0.35)' : 'rgba(239,68,68,0.35)';



        const price = _fmtFxPrice(s.symbol, s.current_price);

        const entry = _fmtFxPrice(s.symbol, s.entry || s.entry_price);

        const sl = _fmtFxPrice(s.symbol, s.sl || s.stop_loss);

        const tgt = _fmtFxPrice(s.symbol, s.tp1 || s.take_profit);

        const rr = s.rr_ratio != null && s.rr_ratio > 0 ? `${Number(s.rr_ratio).toFixed(2)}x` : '—';

        const score = Number(s.strength_score || 0);

        const winProbText = (s.win_probability != null && Number.isFinite(Number(s.win_probability)))
            ? `${Number(s.win_probability).toFixed(1)}%`
            : 'ML GATED';

        const pattern = _escHtml(s.pattern || 'Trend Monitor');

        const indicators = s.indicators || {};

        const rsiVal = indicators.rsi != null ? Number(indicators.rsi).toFixed(0) : '—';

        const atrVal = indicators.atr != null ? Number(indicators.atr).toFixed(4) : '0.0020';



        const atr = Number(atrVal);

        const rsiNum = Number(rsiVal) || 50;



        return `

            <div class="card" style="padding:1rem;border-top:2px solid ${dirColor};background:${isQualified ? 'var(--bg-card)' : 'rgba(255,255,255,0.015)'};">

                <div style="display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:0.75rem;">

                    <div>

                        <div style="display:flex;align-items:center;gap:0.4rem;">

                            <strong style="font-size:1.1rem;color:var(--text-primary);">${_escHtml(s.symbol)}</strong>

                            <span style="font-size: 0.72rem;font-weight:800;padding:2px 7px;border-radius:4px;background:${dirBg};color:${isLong ? 'var(--green)' : 'var(--red)'};border:1px solid ${dirBdr};">${_escHtml(dir)}</span>

                            <span style="font-size: 0.72rem;padding:2px 6px;background:rgba(255,255,255,0.06);border-radius:4px;color:var(--text-muted);">${pattern}</span>

                        </div>

                        <div style="font-size:0.7rem;color:var(--text-muted);margin-top:0.25rem;">

                            Trend: <strong style="color:${s.daily_trend === 'BULLISH' ? 'var(--green)' : 'var(--red)'};">${_escHtml(s.daily_trend || 'NEUTRAL')}</strong>

                            &bull; Overlap: ${_escHtml(s.session_overlap || 'NORMAL')}

                        </div>

                    </div>

                    <div style="text-align:right;">

                        <div style="font-size:0.6rem;color:var(--text-muted);text-transform:uppercase;">Strength</div>

                        <div style="font-size:1.15rem;font-weight:800;color:${isQualified ? 'var(--green)' : 'var(--text-muted)'};font-family:var(--font-mono);">${score}</div>

                    </div>

                </div>



                <div style="display:grid;grid-template-columns:repeat(5,1fr);gap:0.4rem;text-align:center;background:rgba(255,255,255,0.03);padding:0.5rem 0.3rem;border-radius:6px;margin-bottom:0.75rem;">

                    <div>

                        <div style="font-size: 0.70rem;color:var(--text-muted);">Price</div>

                        <div style="font-size:0.78rem;font-weight:700;font-family:var(--font-mono);">${price}</div>

                    </div>

                    <div>

                        <div style="font-size: 0.70rem;color:var(--text-muted);">Entry</div>

                        <div style="font-size:0.78rem;font-weight:700;font-family:var(--font-mono);">${entry}</div>

                    </div>

                    <div>

                        <div style="font-size: 0.70rem;color:var(--text-muted);">SL</div>

                        <div style="font-size:0.78rem;font-weight:700;font-family:var(--font-mono);color:var(--red);">${sl}</div>

                    </div>

                    <div>

                        <div style="font-size: 0.70rem;color:var(--text-muted);">Target</div>

                        <div style="font-size:0.78rem;font-weight:700;font-family:var(--font-mono);color:var(--green);">${tgt}</div>

                    </div>

                    <div>

                        <div style="font-size: 0.70rem;color:var(--text-muted);">R:R</div>

                        <div style="font-size:0.78rem;font-weight:700;font-family:var(--font-mono);color:var(--teal);">${rr}</div>

                    </div>

                </div>



                <div style="display:flex;gap:0.4rem;align-items:center;flex-wrap:wrap;font-size: 0.72rem;color:var(--text-muted);margin-bottom:0.75rem;">

                    <span style="background:rgba(255,255,255,0.04);padding:2px 6px;border-radius:3px;">RSI: <strong style="color:var(--text-primary);">${rsiVal}</strong></span>

                    <span style="background:rgba(255,255,255,0.04);padding:2px 6px;border-radius:3px;">ATR: <strong style="color:var(--text-primary);">${atrVal}</strong></span>

                    <span style="background:rgba(255,255,255,0.04);padding:2px 6px;border-radius:3px;">AI Prob: <strong style="color:${winProbText === 'ML GATED' ? 'var(--amber,#f59e0b)' : 'var(--text-primary)'};">${winProbText}</strong></span>

                    <span style="background:rgba(255,255,255,0.04);padding:2px 6px;border-radius:3px;">Cost_R: <strong style="color:${Number(s.cost_r || 0) > 0.2 ? 'var(--red)' : 'var(--text-primary)'};">${s.cost_r != null ? Number(s.cost_r).toFixed(2) + 'R' : '—'}</strong></span>

                    <span style="background:rgba(255,255,255,0.04);padding:2px 6px;border-radius:3px;">Event: <strong style="color:${s.event_risk === 'EVENT_RISK_SKIP' ? 'var(--red)' : (s.event_risk === 'CLEAR' ? 'var(--green)' : 'var(--amber,#f59e0b)')};">${_escHtml(s.event_risk || 'UNAVAILABLE')}</strong></span>

                    <span style="background:rgba(255,255,255,0.04);padding:2px 6px;border-radius:3px;">Stop: <strong style="color:var(--text-primary);">${_escHtml(s.stop_mode || 'HYBRID')}</strong></span>

                    <span style="background:rgba(255,255,255,0.04);padding:2px 6px;border-radius:3px;">Consensus: <strong style="color:var(--text-primary);">${_escHtml(s.ai_consensus || '—')}</strong></span>

                </div>



                <div style="display:flex;justify-content:space-between;align-items:center;border-top:1px solid rgba(255,255,255,0.05);padding-top:0.6rem;">

                    ${isQualified ? `

                        <span style="font-size: 0.72rem;font-weight:700;color:var(--green);background:rgba(16,185,129,0.12);padding:2px 7px;border-radius:4px;border:1px solid rgba(16,185,129,0.3);">

                            QUALIFIED PAPER SETUP

                        </span>

                        <div style="display:flex;gap:4px;">
                            <button type="button" class="toggle-btn" style="padding:0.2rem 0.55rem;font-size:0.7rem;" onclick="event.stopPropagation();window.VibeLab && window.VibeLab.trackForexSetup('${_escHtml(s.symbol)}','${dir}',${Number(s.entry || s.entry_price)},${Number(s.sl || s.stop_loss)},${Number(s.tp1 || s.take_profit)},${Number(s.tp2 || 0)},${atr},${Number(s.entry || 0) * Number(s.spread_bps_est || 4.5) / 10000},'FOREX_SWING_4H')">◎ Track</button>
                            <button type="button" class="btn btn-primary" style="padding:0.25rem 0.75rem;font-size:0.72rem;" onclick="event.stopPropagation();takePaperTrade('${s.symbol}', '${dir}', ${s.entry || s.entry_price}, ${s.sl || s.stop_loss}, ${s.tp1 || s.take_profit}, ${atr}, 'FOREX_SWING', this, {confidence: ${score}, rsi: ${rsiNum}})">
                                ⚡ Paper Trade
                            </button>
                        </div>

                    ` : `

                        <span style="font-size: 0.72rem;font-weight:600;color:var(--amber,#f59e0b);background:rgba(245,158,11,0.1);padding:2px 7px;border-radius:4px;">

                            ${_escHtml(s.skip_reason || 'SKIP — Filtered')}

                        </span>

                        <span style="font-size: 0.72rem;color:var(--text-muted);">Paper trade inactive</span>

                    `}

                </div>

            </div>

        `;

    }).join('');

}



// Window globals
window.filterForexPairs = filterForexPairs;
window.renderTopForexSetups = renderTopForexSetups;
window.renderCurrencyStrength = renderCurrencyStrength;
window.renderForexSignals = renderForexSignals;
window.loadForexData = loadForexData;
window.computeClientForexSessions = computeClientForexSessions;
window.renderForexSessions = renderForexSessions;
window.renderInrStrip = renderInrStrip;
window.resetForexRetry = resetForexRetry;
window.getForexRetryCount = getForexRetryCount;







// ── NSE Prediction Handlers ───────────────────────────────────────



let _nsePredInFlight = false;
async function loadNsePredictionTab(opts) {
    if (opts && opts.auto && _marketFocusLoaded && !isFocusMarketEnabled('nse')) return;
    if (_nsePredInFlight) return;
    _nsePredInFlight = true;
    try {



        const resp = await fetchWithTimeout(`${API}/api/nse/prediction`, {}, 25000);



        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);



        const data = await resp.json();



        



        const pred = data.prediction || {};



        const dir = pred.direction || 'NEUTRAL';
        const conf = pred.confidence || 0;
        const acc = data.accuracy_tracker || {};
        const sigs = data.signals || {};

        ['nseTabDirection', 'nsePredDirection'].forEach(id => {
            const el = document.getElementById(id);
            if (el) {
                el.textContent = dir;
                el.style.color = dir.includes('BULL') ? 'var(--green)' : dir.includes('BEAR') ? 'var(--red)' : 'var(--cyan)';
            }
        });

        ['nseTabConfidence', 'nsePredConfidence'].forEach(id => {
            const el = document.getElementById(id);
            if (el) el.textContent = `${conf}%`;
        });

        const horizEl = document.getElementById('nsePredHorizon');
        if (horizEl) horizEl.textContent = pred.horizon || '1-3 trading days';

        const hitVal = acc.hit_rate_pct != null ? `${acc.hit_rate_pct}%` : '—';
        ['nseTabHitRate', 'nseAccHitRate'].forEach(id => {
            const el = document.getElementById(id);
            if (el) el.textContent = hitVal;
        });

        const resVal = String(acc.resolved ?? 0);
        ['nseTabResolved', 'nseAccResolved'].forEach(id => {
            const el = document.getElementById(id);
            if (el) el.textContent = resVal;
        });

        if (pred.reasons && pred.reasons.length) {
            const reasonsHtml = pred.reasons.map(r => `<li>${_escHtml(r)}</li>`).join('');
            ['nseTabReasons', 'nsePredReasons'].forEach(id => {
                const el = document.getElementById(id);
                if (el) el.innerHTML = reasonsHtml;
            });
        }

        const buys = sigs.top_buy || [];
        const buyHtml = buys.length
            ? buys.map(b => `<div style="padding:0.25rem 0;font-size:0.75rem;"><strong>${_escHtml(b.symbol)}</strong>: ₹${b.price} (conf ${b.confidence}%)</div>`).join('')
            : '<span style="font-size:0.75rem;color:var(--text-muted);">None in current scan</span>';
        ['nseTabTopBuy', 'nseTopBuyList'].forEach(id => {
            const el = document.getElementById(id);
            if (el) el.innerHTML = buyHtml;
        });
        const buyCountEl = document.getElementById('nsePredBuyCount');
        if (buyCountEl) buyCountEl.textContent = String(sigs.buy ?? buys.length);

        const sells = sigs.top_sell || [];
        const sellHtml = sells.length
            ? sells.map(s => `<div style="padding:0.25rem 0;font-size:0.75rem;"><strong>${_escHtml(s.symbol)}</strong>: ₹${s.price} (conf ${s.confidence}%)</div>`).join('')
            : '<span style="font-size:0.75rem;color:var(--text-muted);">None in current scan</span>';
        ['nseTabTopSell', 'nseTopSellList'].forEach(id => {
            const el = document.getElementById(id);
            if (el) el.innerHTML = sellHtml;
        });
        const sellCountEl = document.getElementById('nsePredSellCount');
        if (sellCountEl) sellCountEl.textContent = String(sigs.sell ?? sells.length);

        // ── Render Latest Indian Market Headlines (Tab + Overview) ───
        const newsItems = (data.news && data.news.items) ? data.news.items : (Array.isArray(data.news) ? data.news : []);
        
        // 1. Overview Tab News List (#nseNewsList)
        const overviewNews = document.getElementById('nseNewsList');
        if (overviewNews) {
            if (newsItems.length) {
                overviewNews.innerHTML = newsItems.slice(0, 8).map(item => {
                    const titleSafe = _escHtml(item.title || '');
                    const srcSafe = _escHtml(item.source || 'NSE Feed');
                    const timeSafe = _escHtml(item.published || 'Today');
                    const urlSafe = item.url ? _escHtml(item.url) : '#';
                    return `
                        <div style="margin-bottom:0.45rem;padding-bottom:0.45rem;border-bottom:1px solid rgba(255,255,255,0.06);">
                            <a href="${urlSafe}" target="_blank" rel="noopener noreferrer" style="color:var(--text-primary);text-decoration:none;font-size:0.75rem;font-weight:600;line-height:1.35;display:block;" title="${titleSafe}">
                                ${titleSafe}
                            </a>
                            <div style="display:flex;justify-content:space-between;align-items:center;font-size:0.68rem;color:var(--text-muted);margin-top:2px;">
                                <span style="color:var(--cyan);font-weight:600;">📰 ${srcSafe}</span>
                                <span>${timeSafe}</span>
                            </div>
                        </div>
                    `;
                }).join('');
            } else {
                overviewNews.innerHTML = '<div style="color:var(--text-muted);font-size:0.75rem;padding:0.5rem;">No breaking headlines at this moment.</div>';
            }
        }

        // 2. Dedicated NSE Tab News Grid (#nseTabNews)
        const newsGrid = document.getElementById('nseTabNews');
        if (newsGrid) {
            if (newsItems.length) {
                newsGrid.innerHTML = newsItems.slice(0, 6).map(item => {
                    const titleSafe = _escHtml(item.title || '');
                    const srcSafe = _escHtml(item.source || 'NSE Feed');
                    const timeSafe = _escHtml(item.published || 'Today');
                    const urlSafe = item.url ? _escHtml(item.url) : '#';
                    return `
                        <div class="nse-news-card" style="background:var(--bg-card);border:1px solid var(--border-color);border-radius:8px;padding:0.75rem 0.9rem;display:flex;flex-direction:column;justify-content:space-between;gap:0.4rem;">
                            <a href="${urlSafe}" target="_blank" rel="noopener noreferrer" style="color:var(--text-primary);text-decoration:none;font-size:0.78rem;font-weight:600;line-height:1.4;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;" title="${titleSafe}">
                                ${titleSafe}
                            </a>
                            <div style="display:flex;justify-content:space-between;align-items:center;font-size:0.72rem;color:var(--text-muted);margin-top:2px;">
                                <span style="color:var(--cyan);font-weight:600;">📰 ${srcSafe}</span>
                                <span>${timeSafe}</span>
                            </div>
                        </div>
                    `;
                }).join('');
            } else {
                newsGrid.innerHTML = '<div style="color:var(--text-muted);font-size:0.75rem;padding:0.5rem;">No breaking headlines at this moment.</div>';
            }
        }



    } catch (err) {

        console.warn('[loadNsePredictionTab] deferred:', err && err.message ? err.message : err);

    } finally {

        _nsePredInFlight = false;

    }

}







// ── Swing Scanner Controls & Search ───────────────────────────────



function runSwingScanNow() {



    showToast('Recomputing full universe swing scan...', 'info');



    loadSwingScanner(true);



}







async function loadSwingOutcomeStats() {



    const panel = document.getElementById('swingOutcomeStatsPanel');



    if (!panel) return;



    if (panel.style.display !== 'none' && panel.innerHTML) {



        panel.style.display = 'none';



        return;



    }



    panel.style.display = 'block';



    panel.innerHTML = '<span class="cockpit-skeleton">Loading SQLite outcome stats...</span>';



    try {



        const resp = await fetchWithTimeout(`${API}/api/swing/stats`);



        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);



        const data = await resp.json();



        panel.innerHTML = `



            <strong>📊 Swing Outcome Stats:</strong> Total Recorded: <strong>${data.total_setups || 0}</strong> · 



            Filled: <strong>${data.filled || 0}</strong> · 



            Wins: <strong style="color:var(--green)">${data.wins || 0}</strong> · 



            Losses: <strong style="color:var(--red)">${data.losses || 0}</strong> · 



            Win Rate: <strong style="color:var(--teal)">${data.win_rate != null ? Number(data.win_rate).toFixed(1) + '%' : '—'}</strong> · 



            Profit Factor: <strong>${data.profit_factor != null ? Number(data.profit_factor).toFixed(2) : '—'}</strong>



        `;



    } catch (err) {
        const is429 = err.status === 429 || (err.message && err.message.includes('429'));
        if (is429) {
            panel.innerHTML = `<span style="color:var(--amber,#f59e0b)">⏳ Outcome stats syncing shortly...</span>`;
            setTimeout(() => loadSwingOutcomeStats(), 3500);
        } else {
            panel.innerHTML = `<span style="color:var(--red)">Failed to load outcome stats (${_escHtml(err.message)})</span>`;
        }
    }



}







async function lookupSwingSymbol() {



    const input = document.getElementById('swingSymbolSearch');



    const clearBtn = document.getElementById('swingSymbolClearBtn');



    const grid = document.getElementById('swingGrid');



    if (!input || !grid) return;



    const sym = input.value.trim().toUpperCase();



    if (!sym) {



        showToast('Please enter an NSE symbol (e.g. RELIANCE, TCS)', 'info');



        return;



    }



    if (clearBtn) clearBtn.style.display = 'inline-block';



    grid.innerHTML = `<div class="loading-state"><div class="loader"></div><p>Searching swing setups for ${sym}...</p></div>`;



    try {



        const resp = await fetchWithTimeout(`${API}/api/swing/symbol/${encodeURIComponent(sym)}`);



        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);



        const data = await resp.json();



        const setups = data.setups || [];



        if (!setups.length) {



            grid.innerHTML = `<div class="loading-state" style="padding:2rem;"><p style="color:var(--text-muted);font-size:0.9rem;">No qualified swing setups for <strong>${_escHtml(sym)}</strong>. (Reason: ${_escHtml(data.message || 'Filtered by regime or R:R')})</p></div>`;



            return;



        }



        renderSwingSetups(setups);



    } catch (err) {



        grid.innerHTML = `<div class="loading-state"><p style="color:var(--red)">Symbol lookup failed (${_escHtml(err.message)})</p></div>`;



    }



}







function clearSwingSymbolSearch() {



    const input = document.getElementById('swingSymbolSearch');



    const clearBtn = document.getElementById('swingSymbolClearBtn');



    const suggest = document.getElementById('swingSearchSuggest');



    if (input) input.value = '';



    if (clearBtn) clearBtn.style.display = 'none';



    if (suggest) suggest.style.display = 'none';



    loadSwingScanner();



}







function clearAllSwingBookmarks() {



    try {



        localStorage.removeItem('tradeai_swing_pins');



        const count = document.getElementById('swingPinnedCount');



        const panel = document.getElementById('swingPinnedPanel');



        if (count) count.textContent = '0';



        if (panel) panel.style.display = 'none';



        showToast('Cleared all pinned swing symbols', 'info');



    } catch (e) {



        console.warn('Error clearing bookmarks:', e);



    }



}







function applyAiBadgeState(ai, healthData = null) {
    if (!ai) return;
    const badgeHeader = document.getElementById('aiEngineStatusBadge');
    if (badgeHeader) {
        badgeHeader.textContent = ai.badge_short || (ai.lightweight_mode ? '⚡ Lightweight Mode' : (ai.fitted_count === 4 
            ? 'Models: 4/4 Active' 
            : (ai.fitted_count > 0 ? `Hybrid (${ai.fitted_count}/4 Models)` : 'Rule-Based Engine')));
        let tooltip = ai.badge_text || 'AI Engine Status';
        const sha = (healthData && healthData.build_sha) || ai.build_sha;
        const cfg = (healthData && healthData.config_hash) || ai.config_hash;
        if (sha) {
            tooltip += ` | Build: ${sha}${cfg ? ' | Config: ' + cfg : ''}`;
        }
        badgeHeader.title = tooltip;
        badgeHeader.dataset.hydrated = 'true';
        if (ai.sidecar_active || (!ai.lightweight_mode && ai.fitted_count >= 3)) {
            badgeHeader.style.background = 'rgba(16,185,129,0.15)';
            badgeHeader.style.color = '#10b981';
            badgeHeader.style.borderColor = 'rgba(16,185,129,0.3)';
        } else if (ai.lightweight_mode) {
            badgeHeader.style.background = 'rgba(56,189,248,0.15)';
            badgeHeader.style.color = '#38bdf8';
            badgeHeader.style.borderColor = 'rgba(56,189,248,0.3)';
        } else if (ai.fitted_count >= 3) {
            badgeHeader.style.background = 'rgba(16,185,129,0.15)';
            badgeHeader.style.color = '#10b981';
            badgeHeader.style.borderColor = 'rgba(16,185,129,0.3)';
        } else if (ai.fitted_count > 0) {
            badgeHeader.style.background = 'rgba(245,158,11,0.12)';
            badgeHeader.style.color = 'var(--amber, #f59e0b)';
            badgeHeader.style.borderColor = 'rgba(245,158,11,0.3)';
        } else {
            badgeHeader.style.background = 'rgba(239,68,68,0.12)';
            badgeHeader.style.color = 'var(--red, #ef4444)';
            badgeHeader.style.borderColor = 'rgba(239,68,68,0.3)';
        }
    }

    const badgeCockpit = document.getElementById('aiModelBadgeCockpit');
    if (badgeCockpit) {
        badgeCockpit.textContent = ai.badge_text || `AI Engine: ${ai.mode}`;
        if (ai.sidecar_active || (!ai.lightweight_mode && ai.fitted_count >= 3)) {
            badgeCockpit.style.background = 'rgba(16,185,129,0.15)';
            badgeCockpit.style.color = '#10b981';
            badgeCockpit.style.borderColor = 'rgba(16,185,129,0.3)';
        } else if (ai.lightweight_mode) {
            badgeCockpit.style.background = 'rgba(56,189,248,0.15)';
            badgeCockpit.style.color = '#38bdf8';
            badgeCockpit.style.borderColor = 'rgba(56,189,248,0.3)';
        } else if (ai.fitted_count >= 3) {
            badgeCockpit.style.background = 'rgba(16,185,129,0.15)';
            badgeCockpit.style.color = '#10b981';
            badgeCockpit.style.borderColor = 'rgba(16,185,129,0.3)';
        } else if (ai.fitted_count > 0) {
            badgeCockpit.style.background = 'rgba(245,158,11,0.12)';
            badgeCockpit.style.color = 'var(--amber, #f59e0b)';
            badgeCockpit.style.borderColor = 'rgba(245,158,11,0.3)';
        } else {
            badgeCockpit.style.background = 'rgba(239,68,68,0.12)';
            badgeCockpit.style.color = 'var(--red, #ef4444)';
            badgeCockpit.style.borderColor = 'rgba(239,68,68,0.3)';
        }
    }
}

async function updateAiModelHealthBadge() {
    try {
        const res = await fetchWithTimeout(`${API}/api/health`, {}, 15000);



        if (!res.ok) return;



        const data = await res.json();



        const ai = data.ai_engine;
        if (!ai) return;
        applyAiBadgeState(ai, data);
        try { localStorage.setItem('tradeai_ai_engine_v2', JSON.stringify(ai)); } catch (_) {}







        // Update V2 Multi-Provider Pipeline Telemetry



        const pipelineText = document.getElementById('v2PipelineText');



        const pipelineDot = document.getElementById('v2PipelineDot');



        if (pipelineText && data.providers) {



            const yf = data.providers.yahoo || {};



            const lat = yf.avg_latency_ms ? `${Math.round(yf.avg_latency_ms)}ms` : 'fast';



            const healthy = yf.healthy !== false;



            pipelineText.textContent = `V2 (${lat})`;



            if (pipelineDot) {



                pipelineDot.style.background = healthy ? '#10b981' : '#f59e0b';



            }



        }







        // Update Sidebar System Health & Data Age (Health v2)
        const titleEl = document.getElementById('sidebarStatusTitle');
        const subEl = document.getElementById('sidebarStatusSub');
        const dotEl = document.getElementById('sidebarStatusDot');

        if (titleEl || subEl || dotEl) {
            const status = String(data.status || 'HEALTHY').toUpperCase();
            const dataAgeHuman = data.data_age_human;
            const tier = data.health_tier || {};

            if (titleEl) {
                if (status === 'HEALTHY' || status === 'OK') {
                    titleEl.textContent = 'System Healthy';
                    titleEl.dataset.tone = 'ok';
                    titleEl.style.color = '#10b981';
                } else if (status === 'DEGRADED' || tier.freshness === 'EOD_UNVERIFIED') {
                    if (tier.infra === 'UNHEALTHY' || tier.infra === 'DOWN') {
                        titleEl.textContent = 'System Degraded';
                        titleEl.dataset.tone = 'err';
                        titleEl.style.color = '#ef4444';
                    } else {
                        titleEl.textContent = 'Freshness Unverified';
                        titleEl.dataset.tone = 'warn';
                        titleEl.style.color = '#f59e0b';
                    }
                } else if (status === 'STALE_DATA') {
                    titleEl.textContent = 'Data Stale';
                    titleEl.dataset.tone = 'warn';
                    titleEl.style.color = '#f59e0b';
                } else if (status === 'WORKER_DOWN') {
                    titleEl.textContent = 'Worker Lagging';
                    titleEl.dataset.tone = 'warn';
                    titleEl.style.color = '#f59e0b';
                } else {
                    titleEl.textContent = 'System Degraded';
                    titleEl.dataset.tone = 'err';
                    titleEl.style.color = '#ef4444';
                }
            }

            if (dotEl) {
                if (status === 'HEALTHY' || status === 'OK') {
                    dotEl.style.background = '#10b981';
                } else if (status === 'DEGRADED' || tier.freshness === 'EOD_UNVERIFIED') {
                    if (tier.infra === 'UNHEALTHY' || tier.infra === 'DOWN') {
                        dotEl.style.background = '#ef4444';
                    } else {
                        dotEl.style.background = '#f59e0b';
                    }
                } else if (status === 'STALE_DATA' || status === 'WORKER_DOWN') {
                    dotEl.style.background = '#f59e0b';
                } else {
                    dotEl.style.background = '#ef4444';
                }
            }

            if (data && data.feed && !_currentFeedStatus) {
                _currentFeedStatus = data.feed;
                if (typeof updateMarketSessionBadge === 'function') updateMarketSessionBadge();
            }

            if (subEl) {
                if (dataAgeHuman) {
                    subEl.textContent = dataAgeHuman;
                } else if (data.feed && !data.feed.is_market_open) {
                    subEl.textContent = 'EOD Snapshot · Market Closed';
                } else if (data.feed && (data.feed.state === 'LIVE' || data.feed.quote_state === 'LIVE' || data.feed.source === 'LIVE_TV')) {
                    subEl.textContent = 'Data: Realtime Live';
                } else {
                    subEl.textContent = 'Data: 15m Delayed';
                }
                const tooltipParts = [];
                if (tier.infra) tooltipParts.push(`Infra: ${tier.infra}`);
                if (tier.worker) tooltipParts.push(`Worker: ${tier.worker}`);
                if (tier.freshness) tooltipParts.push(`Feed: ${tier.freshness}`);
                if (data.overall_reason) tooltipParts.push(`(${data.overall_reason})`);
                subEl.title = tooltipParts.join(' | ') || 'System Health Telemetry';
            }
        }

    } catch (_) { /* ignore */ }



}







// ══════════════════════════════════════════════════════════════════════════════

// Self-Learning Capital & Autonomous Controls Modal

// ══════════════════════════════════════════════════════════════════════════════



window.openSelfLearningModal = function() {

    const modal = document.getElementById('selfLearningModalBackdrop');

    if (!modal) return;

    modal.style.display = 'flex';

    fetchWithTimeout(`${API}/api/stats`, {}, 5000).then(r => r.json()).then(data => {

        if (!data) return;

        const fmt = (v) => `₹${Number(v || 0).toLocaleString('en-IN', { maximumFractionDigits: 2 })}`;

        const eqEl = document.getElementById('slModalEquity');

        if (eqEl) eqEl.textContent = fmt(data.capital);

        const mtmEl = document.getElementById('slModalMtm');

        if (mtmEl) {

            const u = Number(data.unrealized_pnl || 0);

            mtmEl.textContent = `${u >= 0 ? '+' : ''}${fmt(u)}`;

            mtmEl.style.color = u >= 0 ? '#3fb950' : '#f85149';

        }

        const rEl = document.getElementById('slModalRealized');

        if (rEl) {

            const p = Number(data.total_pnl || 0);

            rEl.textContent = `${p >= 0 ? '+' : ''}${fmt(p)}`;

            rEl.style.color = p >= 0 ? '#3fb950' : '#f85149';

        }

        const pEl = document.getElementById('slModalPositions');

        if (pEl) pEl.textContent = `${data.open_trades || 0} Active`;

        const inp = document.getElementById('inputLearningCapital');

        if (inp && data.initial_capital) inp.value = data.initial_capital;

    }).catch(() => {});

};



window.closeSelfLearningModal = function() {

    const modal = document.getElementById('selfLearningModalBackdrop');

    if (modal) modal.style.display = 'none';

};



window.applyNewCapital = async function() {
    const inp = document.getElementById('inputLearningCapital');
    const fb = document.getElementById('slModalFeedback');
    const cap = parseFloat(inp ? inp.value : 100000);
    if (isNaN(cap) || cap < 1000) {
        if (fb) fb.textContent = 'Please enter a valid amount (min ₹1,000)';
        return;
    }
    if (!_hasAdminKey()) {
        if (fb) fb.textContent = 'Enter Operator Admin Key to update capital (sessionStorage only).';
        _promptAdminKeyWithRetry(() => window.applyNewCapital(), 'Enter Operator Admin Key to update paper capital.');
        return;
    }
    try {
        if (fb) fb.textContent = 'Updating capital...';
        const res = await fetchWithTimeout(`${API}/api/paper/capital`, {
            method: 'POST',
            headers: _getAuthHeaders({ 'Content-Type': 'application/json' }),
            body: JSON.stringify({ capital: cap, clear_trades: false })
        }, 15000);

        const text = await res.text();
        let data = null;
        try {
            data = JSON.parse(text);
        } catch (_) {
            throw new Error(`Server returned HTTP ${res.status} (Backend unreachable or starting up)`);
        }

        if (res.status === 401 || res.status === 403) {
            if (res.status === 403) _saveSessionAdminKey('');
            if (fb) fb.textContent = data?.detail || data?.error || `Admin key rejected (HTTP ${res.status})`;
            _promptAdminKeyWithRetry(() => window.applyNewCapital(), 'Admin key rejected — re-enter to update capital.');
            return;
        }
        if (res.ok && data.status === 'ok') {
            if (fb) fb.textContent = data.message || 'Capital updated';
            loadOverviewFast();
            setTimeout(closeSelfLearningModal, 1200);
        } else {
            if (fb) fb.textContent = data?.error || data?.detail || 'Failed to update';
        }
    } catch (e) {
        if (fb) fb.textContent = 'Network error: ' + e.message;
    }
};



window.resetLearningAccount = async function() {
    if (!confirm('Are you sure you want to reset the Self-Learning paper account? This will clear open/closed trades and reset capital.')) return;
    const inp = document.getElementById('inputLearningCapital');
    const fb = document.getElementById('slModalFeedback');
    const cap = parseFloat(inp ? inp.value : 100000);
    if (!_hasAdminKey()) {
        if (fb) fb.textContent = 'Enter Operator Admin Key to reset paper account (sessionStorage only).';
        _promptAdminKeyWithRetry(() => window.resetLearningAccount(), 'Enter Operator Admin Key to reset paper account.');
        return;
    }
    try {
        if (fb) fb.textContent = 'Resetting paper account...';
        const res = await fetchWithTimeout(`${API}/api/paper/reset?capital=${cap}`, {
            method: 'POST',
            headers: _getAuthHeaders(),
        }, 15000);

        const text = await res.text();
        let data = null;
        try {
            data = JSON.parse(text);
        } catch (_) {
            throw new Error(`Server returned HTTP ${res.status} (Backend unreachable or starting up)`);
        }

        if (res.status === 401 || res.status === 403) {
            if (res.status === 403) _saveSessionAdminKey('');
            if (fb) fb.textContent = data?.detail || data?.error || `Admin key rejected (HTTP ${res.status})`;
            _promptAdminKeyWithRetry(() => window.resetLearningAccount(), 'Admin key rejected — re-enter to reset account.');
            return;
        }
        if (res.ok && data.status === 'ok') {
            if (fb) fb.textContent = data.message || 'Account reset';
            loadOverviewFast();
            setTimeout(closeSelfLearningModal, 1200);
        } else {
            if (fb) fb.textContent = data?.error || data?.detail || 'Reset failed';
        }
    } catch (e) {
        if (fb) fb.textContent = 'Reset failed: ' + e.message;
    }
};



window.triggerLearningCycleNow = async function() {
    const fb = document.getElementById('slModalFeedback');
    if (!_hasAdminKey()) {
        if (fb) fb.textContent = 'Enter Operator Admin Key to run scan & review (sessionStorage only).';
        _promptAdminKeyWithRetry(() => window.triggerLearningCycleNow(), 'Enter Operator Admin Key to trigger scan & review.');
        return;
    }
    try {
        if (fb) fb.textContent = 'Triggering scan and autonomous trade evaluation...';
        const res = await fetchWithTimeout(`${API}/api/autonomous/review-now`, {
            method: 'POST',
            headers: _getAuthHeaders({ 'Content-Type': 'application/json' }),
        }, 30000);

        const text = await res.text();
        let data = null;
        try {
            data = JSON.parse(text);
        } catch (_) {
            if (!res.ok) {
                throw new Error(`Server returned HTTP ${res.status} (Backend is starting up or unreachable)`);
            }
            throw new Error(`Invalid response from server (HTTP ${res.status})`);
        }

        if (res.status === 401 || res.status === 403) {
            if (res.status === 403) _saveSessionAdminKey('');
            if (fb) fb.textContent = data?.detail || data?.error || `Admin key rejected (HTTP ${res.status})`;
            _promptAdminKeyWithRetry(() => window.triggerLearningCycleNow(), 'Admin key rejected — re-enter to trigger review.');
            return;
        }
        if (!res.ok) {
            throw new Error(data?.detail || data?.message || `HTTP ${res.status}`);
        }

        if (data && data.ok) {
            const review = data.review || {};
            const count = review.today_trade_count ?? 0;
            const wr = review.today_win_rate != null ? `${review.today_win_rate}%` : '';
            if (fb) fb.textContent = `⚡ Review completed! (${count} trades evaluated${wr ? ', Win Rate: ' + wr : ''})`;
            loadOverviewFast();
            setTimeout(closeSelfLearningModal, 1800);
        } else {
            if (fb) fb.textContent = data?.message || 'Review completed.';
        }
    } catch (e) {
        if (fb) fb.textContent = 'Trigger failed: ' + e.message;
    }
};
async function refreshPaperPositions() {
    try {
        _tabLastFetched.portfolio = 0;
        const res = await fetchWithTimeout(`${API}/api/paper/open`, { isManual: true }, 8000);
        if (res && res.ok) {
            const data = await parseJsonResponse(res);
            const openTrades = Array.isArray(data.open_trades) ? data.open_trades : [];
            const summary = data.summary || {};
            _unpricedPositions = Number(summary.unpriced_positions ?? summary.unpriced_quotes_count ?? summary.missing_quotes_count ?? 0);
            renderOverviewActiveTrades(openTrades, summary);
            _applyUnpricedMtm();
            if (_lastStatsData) {
                _lastStatsData = {
                    ..._lastStatsData,
                    open_trades: openTrades.length,
                    unrealized_pnl: summary.unrealized_pnl ?? _lastStatsData.unrealized_pnl,
                    total_equity: summary.total_equity ?? _lastStatsData.total_equity,
                    capital: summary.total_equity ?? _lastStatsData.capital,
                    cash_capital: summary.cash_capital ?? _lastStatsData.cash_capital,
                };
                updateStatsStrip(_lastStatsData);
            }
            if (currentTab === 'portfolio' && typeof loadPortfolio === 'function') {
                loadPortfolio();
            }
        }
    } catch (_) {}
}


// ── Global Macro & Crude Intelligence ──────────────────────────
async function loadMacroIntelligence(force = false) {
    const now = Date.now();
    if (!force && _lastMacroData && (now - _lastMacroFetchTs < 300000)) {
        renderMacroIntelligence(_lastMacroData);
        return;
    }
    try {
        const res = await fetchWithTimeout(`${API}/api/macro/intelligence${force ? '?force_refresh=true' : ''}`, {}, 15000);
        if (!res.ok) return;
        const data = await parseJsonResponse(res);
        // Accept degraded payloads so the panel can actively blank its numbers.
        // Ignoring them left previously rendered (now stale) quotes on screen.
        if ((data.status === 'ok' || data.status === 'degraded') && data.macro) {
            _lastMacroData = data.macro;
            _lastMacroFetchTs = now;
            renderMacroIntelligence(_lastMacroData);
        }
    } catch (err) {
        console.warn('Macro intelligence load failed:', err);
    }
}

function renderMacroIntelligence(macro) {
    if (!macro) return;
    window._lastMacroData = macro;
    const brent = macro.brent_crude;
    const wti = macro.wti_crude;
    const y10 = macro.us_10y_yield;
    const dxy = macro.dxy_dollar_index;
    const sp = macro.sp500;
    const gold = macro.gold;
    const isDegraded = macro.feed_source === 'DEGRADED_EDGE_FALLBACK' || macro.status === 'degraded';

    // A quote only counts when it is a real finite number. Degraded edge payloads
    // ship price:null on purpose; rendering Number(null).toFixed(2) would print a
    // fabricated $0.00 barrel, so missing quotes get an explicit blank instead.
    const hasQuote = (q) => !!q && q.price !== null && q.price !== undefined && Number.isFinite(Number(q.price));
    const blankQuote = (priceEl, subEl, unit) => {
        if (priceEl) priceEl.textContent = '\u2014';
        if (subEl) {
            subEl.textContent = `no data \u2022 ${unit}`;
            subEl.style.color = 'var(--text-muted, #8b949e)';
        }
    };

    const fmtPct = (p) => `${p >= 0 ? '+' : ''}${Number(p || 0).toFixed(2)}%`;
    const colorPct = (el, p, inverse = false) => {
        if (!el) return;
        const isBull = inverse ? p < 0 : p > 0;
        const isBear = inverse ? p > 0 : p < 0;
        el.style.color = isBull ? 'var(--green, #10b981)' : (isBear ? 'var(--red, #ef4444)' : 'var(--text-muted, #8b949e)');
    };

    // Brent Crude
    const bPrice = document.getElementById('macroBrentPrice');
    const bSub = document.getElementById('macroBrentSub');
    if (bPrice && hasQuote(brent)) {
        bPrice.textContent = `$${Number(brent.price).toFixed(2)}`;
        if (bSub) {
            bSub.textContent = `${fmtPct(brent.change_pct)} • $/bbl`;
            colorPct(bSub, brent.change_pct, false);
        }
    } else {
        blankQuote(bPrice, bSub, '$/bbl');
    }

    // WTI Crude
    const wPrice = document.getElementById('macroWtiPrice');
    const wSub = document.getElementById('macroWtiSub');
    if (wPrice && hasQuote(wti)) {
        wPrice.textContent = `$${Number(wti.price).toFixed(2)}`;
        if (wSub) {
            wSub.textContent = `${fmtPct(wti.change_pct)} • $/bbl`;
            colorPct(wSub, wti.change_pct, false);
        }
    } else {
        blankQuote(wPrice, wSub, '$/bbl');
    }

    // US 10Y Yield
    const yPrice = document.getElementById('macroYieldPrice');
    const ySub = document.getElementById('macroYieldSub');
    if (yPrice && hasQuote(y10)) {
        yPrice.textContent = `${Number(y10.price).toFixed(2)}%`;
        if (ySub) {
            ySub.textContent = `${fmtPct(y10.change_pct)} • Treasuries`;
            colorPct(ySub, y10.change_pct, false);
        }
    } else {
        blankQuote(yPrice, ySub, 'Treasuries');
    }

    // Dollar Index DXY
    const dPrice = document.getElementById('macroDxyPrice');
    const dSub = document.getElementById('macroDxySub');
    if (dPrice && hasQuote(dxy)) {
        dPrice.textContent = Number(dxy.price).toFixed(2);
        if (dSub) {
            dSub.textContent = `${fmtPct(dxy.change_pct)} • DXY`;
            colorPct(dSub, dxy.change_pct, false);
        }
    } else {
        blankQuote(dPrice, dSub, 'DXY');
    }

    // S&P 500
    const sPrice = document.getElementById('macroSp500Price');
    const sSub = document.getElementById('macroSp500Sub');
    if (sPrice && hasQuote(sp)) {
        sPrice.textContent = Number(sp.price).toLocaleString('en-US', { maximumFractionDigits: 0 });
        if (sSub) {
            sSub.textContent = `${fmtPct(sp.change_pct)} • Wall St`;
            colorPct(sSub, sp.change_pct, false);
        }
    } else {
        blankQuote(sPrice, sSub, 'Wall St');
    }

    // Gold
    const gPrice = document.getElementById('macroGoldPrice');
    const gSub = document.getElementById('macroGoldSub');
    if (gPrice && hasQuote(gold)) {
        gPrice.textContent = `$${Number(gold.price).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
        if (gSub) {
            gSub.textContent = `${fmtPct(gold.change_pct)} • $/oz`;
            colorPct(gSub, gold.change_pct, false);
        }
    } else {
        blankQuote(gPrice, gSub, '$/oz');
    }

    // Macro Feed Source / Timestamp
    // A degraded edge payload is not a "Session Close" — labelling stale or absent
    // quotes that way implied the market had closed with those numbers frozen.
    const tsEl = document.getElementById('macroTimestamp');
    if (tsEl) {
        if (isDegraded) {
            tsEl.innerHTML = `<span style="display:inline-flex;align-items:center;gap:4px;color:#ef4444;font-weight:600;"><span style="width:6px;height:6px;background:#ef4444;border-radius:50%;display:inline-block;"></span>Edge degraded — no live quotes</span>`;
        } else {
            const isLive = macro.feed_source === 'LIVE';
            tsEl.innerHTML = isLive
                ? `<span style="display:inline-flex;align-items:center;gap:4px;color:#10b981;font-weight:600;"><span style="width:6px;height:6px;background:#10b981;border-radius:50%;display:inline-block;"></span>Live Commodities</span>`
                : `<span style="display:inline-flex;align-items:center;gap:4px;color:#f59e0b;font-weight:600;"><span style="width:6px;height:6px;background:#f59e0b;border-radius:50%;display:inline-block;"></span>Session Close</span>`;
        }
    }

    // Cue Pill
    const cuePill = document.getElementById('macroCuePill');
    if (cuePill) {
        const regime = macro.macro_regime || 'NEUTRAL';
        cuePill.textContent = regime.replace(/_/g, ' ');
        if (regime === 'RISK_ON' || regime === 'LOW_CRUDE_BENEFIT') {
            cuePill.className = 'macro-cue-pill cue-bullish';
        } else if (regime === 'HIGH_CRUDE_RISK' || regime === 'RISK_OFF') {
            cuePill.className = 'macro-cue-pill cue-bearish';
        } else {
            cuePill.className = 'macro-cue-pill';
        }
    }

    // Macro Summary Text with Clickable Sector Stock Chips
    const sumEl = document.getElementById('macroSummaryText');
    if (sumEl && macro.macro_cue_summary) {
        let text = (macro.macro_cue_summary || '').replace(/</g, '&lt;').replace(/>/g, '&gt;');
        const symbolMap = {
            'Asian Paints': 'ASIANPAINT',
            'Berger': 'BERGEPAINT',
            'IndiGo': 'INDIGO',
            'BPCL': 'BPCL',
            'IOC': 'IOC',
            'HPCL': 'HPCL',
            'ONGC': 'ONGC',
            'Oil India': 'OIL',
            'Reliance': 'RELIANCE'
        };
        for (const [name, sym] of Object.entries(symbolMap)) {
            const regex = new RegExp(`\\b${name}\\b`, 'gi');
            text = text.replace(regex, `<span class="macro-stock-chip" onclick="fetchAndShowQuote('${sym}')" title="Inspect ${sym} on NSE">${name}</span>`);
        }
        sumEl.innerHTML = text;
    }

    // Breaking News Stream with clickable verified links
    const truncateWords = (str, maxLen) => {
        if (!str || str.length <= maxLen) return str;
        const sub = str.substring(0, maxLen);
        const lastSpace = sub.lastIndexOf(' ');
        return (lastSpace > 35 ? sub.substring(0, lastSpace) : sub) + '...';
    };

    const newsEl = document.getElementById('macroNewsStream');
    if (newsEl && Array.isArray(macro.breaking_news) && macro.breaking_news.length > 0) {
        newsEl.innerHTML = macro.breaking_news.slice(0, 4).map(n => {
            const cat = n.category || 'NEWS';
            const tagClass = `tag-${cat.toLowerCase()}`;
            const sentClass = n.sentiment === 'BULLISH' ? 'text-profit' : (n.sentiment === 'BEARISH' ? 'text-loss' : '');
            const titleSafe = (n.title || '').replace(/</g, '&lt;').replace(/>/g, '&gt;');
            const shortTitle = truncateWords(titleSafe, 72);
            const sourceSafe = (n.source || 'News').replace(/</g, '&lt;').replace(/>/g, '&gt;');
            const link = n.link || `https://news.google.com/search?q=${encodeURIComponent(n.title || cat)}`;
            return `
                <a href="${link}" target="_blank" rel="noopener noreferrer" class="macro-news-pill macro-news-link" title="${titleSafe} — Source: ${sourceSafe}">
                    <span class="macro-news-tag ${tagClass}">${cat.replace(/_/g, ' ')}</span>
                    <span class="${sentClass}">${shortTitle}</span>
                    <span class="macro-news-src">${sourceSafe} ↗</span>
                </a>
            `;
        }).join('');
    }
}

// (Enhanced openEdgeResearchDrawer and closeEdgeResearchDrawer moved to Edge Engine 3.0 section above)


// ── Section 6A: Market Control & Protected Crypto / Forex Switch ─────────────
let _marketControlState = { crypto_forex_enabled: false };
let _cryptoResearchBlocked = false;
let _marketFocusConfig = { active_focus: "all", nse_enabled: true, crypto_enabled: true, forex_enabled: true };

async function fetchMarketControlStatus() {
    try {
        const res = await fetchWithTimeout(`${API}/api/market-control/status`, {}, 12000);
        if (res.ok) {
            const data = await res.json();
            _marketControlState = { ...data, _loaded: true };
            renderMarketControlUI(_marketControlState);
        }
    } catch (e) {
        console.debug("Market control status check skipped:", e);
    }
}

let _lastMarketFocusFetchTs = 0;
let _marketFocusLoaded = false;
function isFocusMarketEnabled(mkt) {
    const cfg = (typeof _marketFocusConfig === 'object' && _marketFocusConfig) ? _marketFocusConfig : null;
    if (!cfg) return true;
    const focus = String(cfg.active_focus || 'all').toLowerCase();
    const k = String(mkt || '').toLowerCase();
    if (k === 'nse') return cfg.nse_enabled !== false && focus !== 'crypto' && focus !== 'forex';
    if (k === 'crypto') return cfg.crypto_enabled !== false && focus !== 'nse' && focus !== 'forex';
    if (k === 'forex') return cfg.forex_enabled !== false && focus !== 'nse' && focus !== 'crypto';
    if (k === 'commodity') return cfg.commodity_enabled !== false && focus === 'all';
    return true;
}
async function fetchMarketFocusConfig(force = false) {
    const now = Date.now();
    if (!force && (now - _lastMarketFocusFetchTs) < 60000) return;
    _lastMarketFocusFetchTs = now;
    try {
        const res = await fetchWithTimeout(`${API}/api/market-control/focus`, {}, 8000);
        if (res.ok) {
            const data = await res.json();
            if (data && typeof data === 'object') {
                _marketFocusConfig = data;
                _marketFocusLoaded = true;
                applyMarketFocusToDashboard(data);
            }
        }
    } catch (e) {
        console.debug("Market focus config check skipped:", e);
    }
}

function applyMarketFocusToDashboard(config) {
    if (!config || typeof config !== 'object') return;
    const focus = String(config.active_focus || 'all').toLowerCase();
    const nseOn = isFocusMarketEnabled('nse');
    const cryptoOn = config.crypto_enabled !== false && focus !== 'nse' && focus !== 'forex';
    const forexOn = config.forex_enabled !== false && focus !== 'nse' && focus !== 'crypto';

    // Pause automatic intraday polling when NSE is disabled in Admin
    if (!nseOn && _intradayAutoPollTimer) {
        clearInterval(_intradayAutoPollTimer);
        _intradayAutoPollTimer = null;
    }
    if (typeof updateDynamicMarketStatus === 'function') updateDynamicMarketStatus();

    // 1. Sidebar Nav Visibility & Badges
    if (typeof updateMarketSessionBanner === 'function') updateMarketSessionBanner();
    const cryptoTab = document.getElementById("tabCryptoMain");
    if (cryptoTab) {
        cryptoTab.style.display = cryptoOn ? "" : "none";
        if (focus === 'crypto') {
            cryptoTab.style.borderColor = "var(--yellow, #f59e0b)";
            cryptoTab.style.boxShadow = "0 0 10px rgba(245,158,11,0.25)";
        } else {
            cryptoTab.style.borderColor = "";
            cryptoTab.style.boxShadow = "";
        }
    }

    const forexTab = document.getElementById("tabForex");
    if (forexTab) {
        // Keep Forex accessible for read-only / paper research even when operator trading switch is OFF (matches Crypto Section 6A)
        forexTab.style.display = "";
        if (focus === 'forex') {
            forexTab.style.borderColor = "var(--purple, #a855f7)";
            forexTab.style.boxShadow = "0 0 10px rgba(168,85,247,0.25)";
        } else {
            forexTab.style.borderColor = "";
            forexTab.style.boxShadow = "";
        }
    }

    // 2. Cockpit Crypto Tile
    const cockpitCrypto = document.getElementById("cockpitCryptoMini");
    if (cockpitCrypto) {
        if (!cryptoOn || focus === 'nse') {
            cockpitCrypto.style.display = "none";
        } else if (focus === 'crypto') {
            cockpitCrypto.style.display = "block";
        }
    }

    // 3. Header BTC ticker slot
    const btcEl = document.getElementById('moodBtc');
    const btcSlot = btcEl ? btcEl.closest('.mood-ticker-slot') : null;
    if (btcSlot) {
        btcSlot.style.display = cryptoOn ? "" : "none";
    }

    // 4. Section 6A Heading & Badge text update (never show "NSE Focus Mode" when NSE is OFF)
    const heading = document.getElementById("marketControlHeading");
    if (heading) {
        if (!nseOn && cryptoOn && !forexOn) heading.textContent = "Crypto Focus Mode";
        else if (!nseOn && forexOn && !cryptoOn) heading.textContent = "Forex Focus Mode";
        else if (nseOn && !cryptoOn && !forexOn) heading.textContent = "NSE Focus Mode";
        else heading.textContent = "Market Focus";
    }
    const badge = document.getElementById("marketControlModeBadge");
    if (badge) {
        if (!nseOn && cryptoOn && !forexOn) {
            badge.textContent = "Crypto 24/7";
            badge.style.background = "rgba(245, 158, 11, 0.2)";
            badge.style.color = "#f59e0b";
        } else if (focus === 'crypto') {
            badge.textContent = "Focus: Crypto 24/7";
            badge.style.background = "rgba(245, 158, 11, 0.2)";
            badge.style.color = "#f59e0b";
        } else if (focus === 'forex') {
            badge.textContent = "Focus: Forex";
            badge.style.background = "rgba(168, 85, 247, 0.2)";
            badge.style.color = "#c084fc";
        } else if (focus === 'nse') {
            badge.textContent = "Focus: NSE Equities";
            badge.style.background = "rgba(59, 130, 246, 0.2)";
            badge.style.color = "#60a5fa";
        } else if (_marketControlState && _marketControlState._loaded) {
            const isEnabled = Boolean(_marketControlState.crypto_forex_enabled);
            badge.textContent = isEnabled ? "Multi-Asset" : "NSE Focus";
            badge.style.background = isEnabled ? "rgba(16, 185, 129, 0.2)" : "rgba(59, 130, 246, 0.2)";
            badge.style.color = isEnabled ? "#34d399" : "#60a5fa";
        } else if (cryptoOn || forexOn) {
            badge.textContent = "Multi-Asset";
            badge.style.background = "rgba(16, 185, 129, 0.2)";
            badge.style.color = "#34d399";
        } else {
            badge.textContent = "NSE Focus";
            badge.style.background = "rgba(59, 130, 246, 0.2)";
            badge.style.color = "#60a5fa";
        }
    }

    // 5. Initial tab routing if first page visit without user override
    if (focus === 'forex' && typeof currentTab !== 'undefined' && currentTab === 'overview' && !sessionStorage.getItem('user_tab_override')) {
        if (typeof switchTab === 'function') switchTab('forex');
    } else if (focus === 'nse' && typeof currentTab !== 'undefined' && (currentTab === 'forex' || currentTab === 'crypto')) {
        if (typeof switchTab === 'function') switchTab('overview');
    }

    // 6. Re-render signals if cached signals are present
    if (typeof allSignals !== 'undefined' && allSignals && allSignals.length) {
        if (typeof renderSignals === 'function') renderSignals(allSignals);
    }

    // 7. Keep Session Radar synced immediately when admin toggles NSE / Crypto / Forex focus
    if (typeof window.refreshSessionRadar === 'function') {
        window.refreshSessionRadar();
    }
    if (typeof window.refreshGlobalMarketsNews === 'function') {
        window.refreshGlobalMarketsNews();
    }
}

function renderMarketControlUI(data) {
    const btn = document.getElementById("cryptoForexToggleBtn");
    const badge = document.getElementById("marketControlModeBadge");
    if (!btn || !badge) return;

    const isEnabled = Boolean(data.crypto_forex_enabled);
    if (isEnabled || data.crypto_research_allowed) _cryptoResearchBlocked = false;
    btn.classList.toggle("is-enabled", isEnabled);
    badge.classList.toggle("is-enabled", isEnabled);
    btn.style.background = "";
    btn.style.borderColor = "";
    btn.style.color = "";
    badge.style.background = "";
    badge.style.color = "";
    btn.textContent = isEnabled ? "ON" : "OFF";
    badge.textContent = isEnabled ? "Multi-Asset" : "NSE Focus";

    if (_marketFocusLoaded && _marketFocusConfig) {
        applyMarketFocusToDashboard(_marketFocusConfig);
    }
}

function handleCryptoForexToggleClick() {
    const isCurrentlyOn = Boolean(_marketControlState.crypto_forex_enabled);
    if (isCurrentlyOn) {
        if (confirm("Switch back to strict NSE Focus Mode? This disables all Crypto and Forex background feeds and tasks.")) {
            executeMarketControlToggle(false, null);
        }
    } else {
        const modal = document.getElementById("marketControlPasswordModal");
        const err = document.getElementById("marketControlErrorMsg");
        const inp = document.getElementById("marketControlPasswordInput");
        if (err) { err.style.display = "none"; err.textContent = ""; }
        if (inp) { inp.value = ""; }
        if (modal) { modal.style.display = "flex"; inp && inp.focus(); }
    }
}

function closeMarketControlModal() {
    const modal = document.getElementById("marketControlPasswordModal");
    if (modal) modal.style.display = "none";
}

async function submitMarketControlPassword() {
    const inp = document.getElementById("marketControlPasswordInput");
    const err = document.getElementById("marketControlErrorMsg");
    const submitBtn = document.getElementById("marketControlSubmitBtn");
    const pwd = inp ? inp.value.trim() : "";

    if (!pwd) {
        if (err) { err.textContent = "Please enter operator password."; err.style.display = "block"; }
        return;
    }

    if (submitBtn) { submitBtn.textContent = "Verifying..."; submitBtn.disabled = true; }
    if (err) { err.style.display = "none"; }

    try {
        const authHeaders = _getAuthHeaders();
        authHeaders['X-Admin-Key'] = pwd;
        authHeaders['X-API-Key'] = pwd;

        const res = await fetch(`${API}/api/market-control/toggle`, {
            method: "POST",
            headers: { "Content-Type": "application/json", ...authHeaders },
            body: JSON.stringify({ enabled: true, password: pwd, reason: "Operator activated Crypto/Forex override" }),
        });

        let data = {};
        const ct = res.headers.get("content-type") || "";
        if (ct.includes("application/json")) {
            try {
                data = await res.json();
            } catch (jsonErr) {
                data = { success: false, message: "Response parse error." };
            }
        } else {
            const rawText = await res.text();
            if (res.status === 503 || rawText.includes("hibernate-wake-error")) {
                data = { success: false, message: "Backend is warming up from sleep. Please wait 10 seconds and retry." };
            } else if (res.status === 429 || rawText.includes("Just a moment")) {
                data = { success: false, message: "Security rate limit active. Please wait a moment and retry." };
            } else {
                data = { success: false, message: `Server error (HTTP ${res.status}). Please try again.` };
            }
        }

        if (res.ok && data.success) {
            closeMarketControlModal();
            _saveSessionAdminKey(pwd);
            _marketControlState = { ...(data.state || {}), _loaded: true };
            renderMarketControlUI(_marketControlState);
            fetchMarketControlStatus();
            if (typeof showToast === "function") showToast("Crypto & Forex processing successfully enabled.", "success");
        } else {
            if (err) {
                err.textContent = data.message || data.detail || "Authorization failed. Check password.";
                err.style.display = "block";
            }
        }
    } catch (e) {
        if (err) {
            err.textContent = "Network error during verification: " + e.message;
            err.style.display = "block";
        }
    } finally {
        if (submitBtn) { submitBtn.textContent = "Authorize & Enable"; submitBtn.disabled = false; }
    }
}

async function executeMarketControlToggle(enabled, password) {
    const btn = document.getElementById("cryptoForexToggleBtn");
    if (btn) { btn.textContent = "..."; btn.disabled = true; }

    const authHeaders = _getAuthHeaders();
    if (password) {
        authHeaders['X-Admin-Key'] = password;
        authHeaders['X-API-Key'] = password;
    }

    try {
        const res = await fetch(`${API}/api/market-control/toggle`, {
            method: "POST",
            headers: { "Content-Type": "application/json", ...authHeaders },
            body: JSON.stringify({ enabled: enabled, password: password, reason: enabled ? "Operator ON" : "Operator OFF" }),
        });

        let data = {};
        const ct = res.headers.get("content-type") || "";
        if (ct.includes("application/json")) {
            try {
                data = await res.json();
            } catch (jsonErr) {
                data = { success: false, message: "Response parse error." };
            }
        } else {
            const rawText = await res.text();
            if (res.status === 503 || rawText.includes("hibernate-wake-error")) {
                data = { success: false, message: "Backend is warming up from sleep. Please wait 10 seconds and retry." };
            } else if (res.status === 429 || rawText.includes("Just a moment")) {
                data = { success: false, message: "Security rate limit active. Please wait a moment and retry." };
            } else {
                data = { success: false, message: `Server error (HTTP ${res.status}).` };
            }
        }

        if (res.ok && data.success) {
            _marketControlState = { ...(data.state || {}), _loaded: true };
            renderMarketControlUI(_marketControlState);
            fetchMarketControlStatus();
            if (typeof showToast === "function") showToast(data.message, "info");
        } else {
            alert(data.message || "Failed to change market control state.");
            renderMarketControlUI(_marketControlState);
        }
    } catch (e) {
        alert("Error updating market control state: " + e.message);
        renderMarketControlUI(_marketControlState);
    } finally {
        if (btn) btn.disabled = false;
    }
}


// ── Next Trading Day Picks Research Tab (Section 6B) ───────────────
let _currentNdpReport = null;

async function loadNextDayPicks(reportId = null) {
    const sessionPill = document.getElementById('ndpSessionText');
    const screenedCountEl = document.getElementById('ndpScreenedCount');
    const qualifiedCountEl = document.getElementById('ndpQualifiedCount');
    const generatedAtEl = document.getElementById('ndpGeneratedAt');
    const reportIdEl = document.getElementById('ndpReportId');
    const grid = document.getElementById('ndpPicksGrid');
    const emptyCard = document.getElementById('ndpEmptyStateCard');
    const outcomeBody = document.getElementById('ndpOutcomeTableBody');

    if (sessionPill) sessionPill.textContent = 'Loading Research...';
    if (grid) grid.innerHTML = '<div style="grid-column: 1/-1; padding: 2rem; text-align: center; color: var(--text-muted);">Fetching post-close research report...</div>';

    try {
        const url = reportId ? `${API}/api/research/next-day-picks/${encodeURIComponent(reportId)}` : `${API}/api/research/next-day-picks`;
        const resp = await fetchWithTimeout(url, { headers: { 'Accept': 'application/json' } });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const report = await resp.json();
        _currentNdpReport = report;

        // Render Session & Header KPI
        const targetSession = report.target_session || {};
        if (sessionPill) {
            const dateStr = targetSession.date || report.target_session_label || report.target_session_date || 'T+1 Session';
            const hoursStr = targetSession.hours || '09:15 - 15:30 IST';
            sessionPill.textContent = `Target: ${dateStr} (${hoursStr})`;
        }
        if (screenedCountEl) {
            screenedCountEl.textContent = `${report.universe_screened || report.screened_count || '20'} Tier-1`;
        }
        const screenedDetailEl = document.getElementById('ndpScreenedDetail');
        if (screenedDetailEl) {
            screenedDetailEl.textContent = 'Exchange EOD Data (Real NSE)';
            screenedDetailEl.style.color = '#10b981';
        }
        if (qualifiedCountEl) {
            const qCount = report.qualified_count ?? (report.picks ? report.picks.length : 0);
            const isStandDown = report.status === 'NO_QUALIFIED_SETUPS';
            qualifiedCountEl.textContent = isStandDown && qCount === 0 ? '0 Setups (Stand-Down)' : `${qCount} Setups`;
            qualifiedCountEl.style.color = qCount > 0 ? '#10b981' : '#f59e0b';
        }
        if (generatedAtEl) {
            const rawGen = report.generated_at_ist || report.generated_at;
            let genTime = '--';
            if (rawGen) {
                const istMatch = String(rawGen).match(/(\d{2}:\d{2}(?::\d{2})?)\s*(IST)?/);
                if (istMatch) {
                    genTime = istMatch[1] + (istMatch[2] ? ' ' + istMatch[2] : ' IST');
                } else {
                    const d = new Date(rawGen);
                    genTime = !isNaN(d.getTime()) ? d.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit' }) : String(rawGen);
                }
            }
            generatedAtEl.textContent = genTime;
        }
        if (reportIdEl) {
            reportIdEl.textContent = `ID: ${report.report_id || '--'}`;
        }

        // Render Picks or Honest Empty / Generating State
        const picks = report.picks || [];
        if (picks.length === 0 || report.status === 'NO_QUALIFIED_SETUPS') {
            if (grid) grid.style.display = 'none';
            if (emptyCard) {
                emptyCard.style.display = 'block';
                const emptyTitle = document.getElementById('ndpEmptyTitle');
                const emptyDesc = document.getElementById('ndpEmptyDesc');
                const emptyBadge = document.getElementById('ndpEmptyStatusBadge');
                const rptStatus = String(report.status || 'NO_QUALIFIED_SETUPS').toUpperCase();
                const isGenerating = rptStatus === 'GENERATING' || rptStatus === 'WARMING_UP' || rptStatus === 'PENDING_GENERATION';
                if (emptyTitle) {
                    emptyTitle.textContent = isGenerating
                        ? '⏳ Post-Close Research Screening in Progress'
                        : '🛡️ Capital Preservation Mode: NO QUALIFIED SETUPS';
                }
                if (emptyDesc) {
                    emptyDesc.textContent = report.status_reason || report.message || (
                        isGenerating
                            ? 'Tier-1 NSE equities are being screened asynchronously in the background. Please refresh in a few seconds.'
                            : 'All screened Tier-1 equities failed strict Risk:Reward (≥ 1.5x), volume, or trend-strength gates. TradeAI PRO preserves capital rather than forcing low-edge trades.'
                    );
                }
                if (emptyBadge) {
                    emptyBadge.textContent = `Pipeline Status: ${rptStatus}`;
                }
            }
        } else {
            if (emptyCard) emptyCard.style.display = 'none';
            if (grid) {
                grid.style.display = 'grid';
                grid.innerHTML = picks.map((p, idx) => renderNextDayPickCard(p, idx)).join('');
            }
        }

        // Populate archive dropdown & outcome history
        await loadNextDayPicksHistory();

    } catch (err) {
        console.error('[loadNextDayPicks] Failed:', err);
        const is429 = err.status === 429 || (err.message && err.message.includes('429'));
        if (grid) {
            if (is429) {
                grid.innerHTML = `<div style="grid-column: 1/-1; padding: 2rem; text-align: center; color: var(--amber,#f59e0b);">
                    ⏳ Post-close research cooling down (Rate limit). Auto-syncing in 3s...
                </div>`;
                setTimeout(() => loadNextDayPicks(reportId), 3500);
            } else {
                grid.innerHTML = `<div style="grid-column: 1/-1; padding: 2rem; text-align: center; color: #ef4444;">Failed to load next-day picks: ${err.message}. <button onclick="loadNextDayPicks()" style="margin-left:8px;background:none;border:none;color:#38bdf8;cursor:pointer;text-decoration:underline;">Retry</button></div>`;
            }
        }
    }
}

function renderNextDayPickCard(pick, index) {
    const rawDir = pick.directional_bias || pick.direction || 'LONG';
    const isLong = String(rawDir).toUpperCase() === 'LONG';
    const dirColor = isLong ? '#10b981' : '#ef4444';
    const dirBg = isLong ? 'rgba(16, 185, 129, 0.12)' : 'rgba(239, 68, 68, 0.12)';

    const setup = pick.trade_plan || {};
    const entryPrice = Number(setup.trigger_price ?? setup.entry_trigger ?? setup.entry ?? 0);
    const stopLoss = Number(setup.stop_loss ?? 0);
    const targetPrice = Number(setup.target_1 ?? setup.target ?? 0);
    const hasValidLevels = entryPrice > 0 && stopLoss > 0 && targetPrice > 0;

    const entryDisplay = entryPrice > 0 ? `₹${entryPrice.toLocaleString('en-IN', {maximumFractionDigits: 2})}` : '— (unavailable)';
    const slDisplay = stopLoss > 0 ? `₹${stopLoss.toLocaleString('en-IN', {maximumFractionDigits: 2})}` : '— (unavailable)';
    const targetDisplay = targetPrice > 0 ? `₹${targetPrice.toLocaleString('en-IN', {maximumFractionDigits: 2})}` : '— (unavailable)';

    const rawRR = hasValidLevels ? (setup.risk_reward ?? pick.risk_reward_ratio ?? (
        Math.abs(entryPrice - stopLoss) > 0.001
            ? (Math.abs(targetPrice - entryPrice) / Math.abs(entryPrice - stopLoss))
            : null
    )) : null;
    const rrRatio = (rawRR != null && Number.isFinite(Number(rawRR))) ? `${Number(rawRR).toFixed(2)}x R:R` : '— R:R';

    const riskPct = (hasValidLevels && entryPrice > 0) ? `${((Math.abs(entryPrice - stopLoss) / entryPrice) * 100).toFixed(1)}%` : '—';
    const rewardPct = (hasValidLevels && entryPrice > 0) ? `${((Math.abs(targetPrice - entryPrice) / entryPrice) * 100).toFixed(1)}%` : '—';

    const techLevels = pick.technical_levels || pick.technical_alignment || {};
    const rsiVal = techLevels.rsi14 ?? techLevels.rsi ?? null;
    const rsiDisplay = (rsiVal != null && Number.isFinite(Number(rsiVal))) ? Number(rsiVal).toFixed(0) : '—';

    const atrMultiple = setup.stop_atr_multiple ? Number(setup.stop_atr_multiple).toFixed(2) : (hasValidLevels && setup.risk && techLevels.atr14 ? (setup.risk / techLevels.atr14).toFixed(2) : '1.30');
    const costInR = setup.cost_in_r != null ? Number(setup.cost_in_r).toFixed(2) : '0.10';
    const netRR = setup.net_risk_reward != null ? `${Number(setup.net_risk_reward).toFixed(2)}x` : rrRatio;

    const sizing = setup.position_sizing || {};
    const qty = sizing.suggested_quantity || sizing.suggested_qty || (hasValidLevels && entryPrice > 0 && Math.abs(entryPrice - stopLoss) > 0 ? Math.max(1, Math.floor(5000 / Math.abs(entryPrice - stopLoss))) : null);
    const rupeeRisk = sizing.standard_rupee_risk || sizing.rupee_risk || 5000;
    const segment = setup.segment || pick.trade_plan?.segment || pick.segment || (isLong ? 'CNC / F&O' : 'F&O ONLY');
    const rankScore = Number(pick.rank_score || 0);
    const isTier1 = rankScore >= 80 || (pick.rank && pick.rank <= 3);

    const ltp = Number(pick.completed_prices?.close || entryPrice || 0);
    let triggerDistHtml = '';
    if (ltp > 0 && entryPrice > 0) {
        const distPct = ((entryPrice - ltp) / ltp) * 100;
        const absDist = Math.abs(distPct);
        if (absDist < 0.1) {
            triggerDistHtml = '<span style="background:rgba(14,165,233,0.1);color:#0284c7;font-size:0.68rem;padding:2px 6px;border-radius:4px;">At Market</span>';
        } else if (distPct > 0) {
            const isWide = distPct > 1.8;
            triggerDistHtml = `<span style="background:${isWide ? 'rgba(245,158,11,0.12)' : 'rgba(14,165,233,0.1)'};color:${isWide ? '#f59e0b' : '#38bdf8'};font-size:0.68rem;padding:2px 6px;border-radius:4px;border:1px solid ${isWide ? 'rgba(245,158,11,0.3)' : 'rgba(14,165,233,0.2)'};" title="Entry trigger distance from last close">${isWide ? '⚠ ' : ''}+${distPct.toFixed(2)}% vs Close</span>`;
        } else {
            triggerDistHtml = `<span style="background:rgba(239,68,68,0.1);color:#ef4444;font-size:0.68rem;padding:2px 6px;border-radius:4px;">${distPct.toFixed(2)}% vs Close</span>`;
        }
    }

    const fno = setup.fno_derivatives || {};
    const ceWall = fno.ce_wall ? `₹${Number(fno.ce_wall).toLocaleString('en-IN')}` : null;
    const peWall = fno.pe_wall ? `₹${Number(fno.pe_wall).toLocaleString('en-IN')}` : null;
    const implied5d = fno.implied_move_5d_pct ? `±${Number(fno.implied_move_5d_pct).toFixed(1)}%` : null;
    const fnoSource = fno.envelope_source === 'SHOONYA_OPTIONS_CHAIN' ? 'Options' : 'ATR';

    let fnoStripHtml = '';
    if (ceWall || peWall || implied5d) {
        fnoStripHtml = `
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:4px;background:rgba(168,85,247,0.08);border:1px solid rgba(168,85,247,0.22);border-radius:6px;padding:4px 8px;font-size:0.70rem;font-family:var(--font-mono, monospace);">
            <div>${ceWall ? `<span style="color:var(--text-muted);">CE Wall:</span> <strong style="color:#d8b4fe;">${ceWall}</strong>` : ''}${peWall ? ` · <span style="color:var(--text-muted);">PE Wall:</span> <strong style="color:#a7f3d0;">${peWall}</strong>` : ''}</div>
            <div>${implied5d ? `<span style="color:var(--text-muted);">Exp 5D:</span> <strong style="color:#fde047;">${implied5d}</strong> <span style="font-size:0.65rem;color:var(--text-muted);">(${fnoSource})</span>` : ''}</div>
        </div>`;
    }

    const scenarios = pick.scenarios || {};
    const bullScenario = scenarios.bull || scenarios.bull_case || '— (Scenario not provided)';
    const baseScenario = scenarios.base || scenarios.base_case || '— (Plan not provided)';
    const invalidationRule = scenarios.invalidation || scenarios.invalidation_rule || '— (Invalidation rule not specified)';

    const catalysts = pick.news_catalysts || pick.catalysts || [];
    const catalystHtml = catalysts.length > 0
        ? catalysts.map(c => {
            const headline = c.headline || c.title || '';
            const source = c.source ? `[${c.source}] ` : '';
            const impact = c.impact ? ` (${c.impact})` : '';
            return `<li style="margin-bottom: 4px; color: var(--text-secondary); font-size: 0.78rem;"><strong>${escapeHtml(source + headline)}</strong>${escapeHtml(impact)}</li>`;
          }).join('')
        : '<li style="color: var(--text-muted); font-size: 0.78rem;">No verified news catalysts recorded for this session.</li>';

    return `
    <div class="card" style="background: var(--bg-card); border: 1px solid ${isTier1 ? 'rgba(16, 185, 129, 0.35)' : 'var(--border-color)'}; box-shadow: ${isTier1 ? '0 0 10px rgba(16, 185, 129, 0.08)' : 'none'}; border-radius: 12px; padding: 1.25rem; display: flex; flex-direction: column; gap: 0.9rem; position: relative;">
        <!-- Top Row: Symbol, Direction, Rank, R:R -->
        <div style="display: flex; justify-content: space-between; align-items: flex-start;">
            <div>
                <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap;">
                    <span style="font-size: 1.25rem; font-weight: 800; color: var(--text-primary); font-family: var(--font-mono, monospace);">${escapeHtml(pick.symbol)}</span>
                    <span style="background: ${dirBg}; color: ${dirColor}; font-weight: 700; font-size: 0.75rem; padding: 2px 8px; border-radius: 4px;">${rawDir}</span>
                    <span style="background: rgba(14, 165, 233, 0.1); color: #0284c7; font-size: 0.72rem; padding: 2px 6px; border-radius: 4px;">RANK #${pick.rank || (index + 1)}</span>
                    ${isTier1 ? '<span style="background: rgba(16, 185, 129, 0.12); color: #10b981; font-size: 0.68rem; font-weight: 700; padding: 2px 6px; border-radius: 4px; border: 1px solid rgba(16, 185, 129, 0.3);">★ TIER 1</span>' : ''}
                    <span style="background: ${isLong ? 'rgba(16, 185, 129, 0.08)' : 'rgba(239, 68, 68, 0.08)'}; color: ${isLong ? '#10b981' : '#f87171'}; font-size: 0.68rem; font-weight: 600; padding: 2px 6px; border-radius: 4px; border: 1px solid ${isLong ? 'rgba(16, 185, 129, 0.2)' : 'rgba(239, 68, 68, 0.2)'};">${escapeHtml(segment)}</span>
                    ${triggerDistHtml}
                </div>
                <span style="font-size: 0.75rem; color: var(--text-muted);">${escapeHtml(pick.company_name || pick.sector || 'NSE Tier-1')}</span>
            </div>
            <div style="text-align: right;">
                <div style="font-size: 1.1rem; font-weight: 700; color: #10b981; font-family: var(--font-mono, monospace);">${rrRatio}</div>
                <span style="font-size: 0.7rem; color: var(--text-muted);">${hasValidLevels ? 'Min &ge; 1.5x Gate' : 'Levels incomplete'}</span>
            </div>
        </div>

        <!-- Price Setup Grid -->
        <div style="display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 0.5rem; background: var(--bg-hover, rgba(255,255,255,0.03)); padding: 0.75rem; border-radius: 8px; border: 1px solid var(--border-color);">
            <div style="text-align: center;">
                <div style="font-size: 0.7rem; color: var(--text-secondary); text-transform: uppercase;">Entry Trigger</div>
                <div style="font-size: 0.95rem; font-weight: 700; color: var(--text-primary); margin-top: 2px; font-family: var(--font-mono, monospace);">${entryDisplay}</div>
                <span style="font-size: 0.72rem; color: var(--text-muted);">${escapeHtml(setup.trigger_zone || setup.trigger_condition || '—')}</span>
            </div>
            <div style="text-align: center; border-left: 1px solid var(--border-color); border-right: 1px solid var(--border-color);">
                <div style="font-size: 0.7rem; color: #ef4444; text-transform: uppercase;">Stop Loss</div>
                <div style="font-size: 0.95rem; font-weight: 700; color: #ef4444; margin-top: 2px; font-family: var(--font-mono, monospace);">${slDisplay}</div>
                <span style="font-size: 0.72rem; color: var(--text-muted);">Risk: ${riskPct}</span>
            </div>
            <div style="text-align: center;">
                <div style="font-size: 0.7rem; color: #10b981; text-transform: uppercase;">Target (TP1)</div>
                <div style="font-size: 0.95rem; font-weight: 700; color: #10b981; margin-top: 2px; font-family: var(--font-mono, monospace);">${targetDisplay}</div>
                <span style="font-size: 0.72rem; color: var(--text-muted);">Gain: ${rewardPct === '—' ? '—' : '+' + rewardPct}</span>
            </div>
        </div>

        <!-- Geometry & Sizing Transparency Strip -->
        <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 4px; background: rgba(99, 102, 241, 0.08); border: 1px solid rgba(99, 102, 241, 0.2); border-radius: 6px; padding: 5px 8px; font-size: 0.72rem; font-family: var(--font-mono, monospace);">
            <div><span style="color:var(--text-muted);">Stop:</span> <strong style="color:#a5b4fc;">${atrMultiple} ATR</strong> · <span style="color:var(--text-muted);">Friction:</span> <strong style="color:#fca5a5;">${costInR}R</strong> (0.25%) · <span style="color:var(--text-muted);">Net:</span> <strong style="color:#86efac;">${netRR}</strong></div>
            ${qty ? `<div><span style="color:var(--text-muted);">Size:</span> <strong>${qty} shs</strong> · <span style="color:var(--text-muted);">Risk:</span> <strong>₹${rupeeRisk.toLocaleString('en-IN')}</strong></div>` : ''}
        </div>
        ${fnoStripHtml}

        <!-- 3-Way Scenarios -->
        <div style="font-size: 0.78rem; display: flex; flex-direction: column; gap: 4px;">
            <div style="color: #10b981;"><strong>Bull Trigger:</strong> <span style="color: var(--text-secondary);">${escapeHtml(bullScenario)}</span></div>
            <div style="color: #0284c7;"><strong>Base Plan:</strong> <span style="color: var(--text-secondary);">${escapeHtml(baseScenario)}</span></div>
            <div style="color: #ef4444;"><strong>Invalidation:</strong> <span style="color: var(--text-secondary);">${escapeHtml(invalidationRule)}</span></div>
        </div>

        <!-- Verified Catalysts -->
        <div style="border-top: 1px solid var(--border-color); padding-top: 0.6rem;">
            <span style="font-size: 0.72rem; font-weight: 700; color: var(--text-primary); text-transform: uppercase; letter-spacing: 0.5px;">Point-in-Time Catalysts & News</span>
            <ul style="margin: 6px 0 0 1rem; padding: 0;">
                ${catalystHtml}
            </ul>
        </div>

        <!-- Footer: Technical & Status -->
        <div style="display: flex; justify-content: space-between; align-items: center; border-top: 1px solid var(--border-color); padding-top: 0.6rem; font-size: 0.72rem; color: var(--text-muted);">
            <div>RSI: <strong>${rsiDisplay}</strong> · Confluence: <strong>${escapeHtml(pick.eligibility || '— (unverified)')}</strong></div>
            <span class="badge" style="background: ${
                String(pick.outcome_status || pick.status || '').toUpperCase() === 'RESOLVED_WIN' ? 'rgba(16, 185, 129, 0.2)' :
                String(pick.outcome_status || pick.status || '').toUpperCase() === 'RESOLVED_LOSS' ? 'rgba(239, 68, 68, 0.2)' :
                String(pick.outcome_status || pick.status || '').toUpperCase() === 'INVALIDATED' ? 'rgba(239, 68, 68, 0.15)' :
                String(pick.outcome_status || pick.status || '').toUpperCase() === 'NOT_TRIGGERED' ? 'rgba(148, 163, 184, 0.15)' :
                String(pick.outcome_status || pick.status || '').toUpperCase() === 'EXPIRED_AT_CLOSE' ? 'rgba(245, 158, 11, 0.15)' :
                'rgba(16, 185, 129, 0.15)'
            }; color: ${
                String(pick.outcome_status || pick.status || '').toUpperCase() === 'RESOLVED_WIN' ? '#10b981' :
                String(pick.outcome_status || pick.status || '').toUpperCase() === 'RESOLVED_LOSS' ? '#ef4444' :
                String(pick.outcome_status || pick.status || '').toUpperCase() === 'INVALIDATED' ? '#ef4444' :
                String(pick.outcome_status || pick.status || '').toUpperCase() === 'NOT_TRIGGERED' ? '#94a3b8' :
                String(pick.outcome_status || pick.status || '').toUpperCase() === 'EXPIRED_AT_CLOSE' ? '#f59e0b' :
                '#10b981'
            }; padding: 2px 6px; border-radius: 4px; font-weight: 600;">STATUS: ${escapeHtml(pick.outcome_status || pick.status || 'PENDING')}</span>
        </div>
    </div>`;
}

async function loadNextDayPicksHistory() {
    const select = document.getElementById('ndpHistorySelect');
    const outcomeBody = document.getElementById('ndpOutcomeTableBody');
    if (!select) return;

    try {
        const resp = await fetchWithTimeout(`${API}/api/research/next-day-picks/history`, { headers: { 'Accept': 'application/json' } });
        if (!resp.ok) return;
        const data = await resp.json();
        const history = data.history || [];

        // Update select
        const currentSelected = select.value;
        select.innerHTML = '<option value="">Latest Published Report</option>' +
            history.map(h => `<option value="${escapeHtml(h.report_id)}">${escapeHtml(h.report_id)} · ${escapeHtml(h.target_session_date || h.target_date || '')} (${h.picks_count || 0} picks${h.status === 'NO_QUALIFIED_SETUPS' ? ' · Stand-Down' : ''})</option>`).join('');
        if (currentSelected) select.value = currentSelected;

        // Render Outcome Resolution Table
        if (outcomeBody) {
            let allOutcomes = [];
            history.forEach(h => {
                if (h.outcomes && Array.isArray(h.outcomes)) {
                    h.outcomes.forEach(o => allOutcomes.push({ report_id: h.report_id, date: h.target_session_date || h.target_date, ...o }));
                }
            });

            const _pushReportOutcomes = (rpt) => {
                if (!rpt || !Array.isArray(rpt.picks)) return;
                const rptDate = rpt.target_session_date || rpt.target_session?.date || rpt.target_date;
                rpt.picks.forEach(p => {
                    const tp = p.trade_plan || {};
                    const od = p.outcome_details || {};
                    let realizedR = p.realized_r;
                    if (realizedR == null && od.exit_price != null && tp.trigger_price != null && tp.stop_loss != null) {
                        const riskDist = Math.abs(Number(tp.trigger_price) - Number(tp.stop_loss));
                        if (riskDist > 0) {
                            const dir = String(tp.direction || p.directional_bias || 'LONG').toUpperCase();
                            const diff = dir === 'SHORT'
                                ? (Number(tp.trigger_price) - Number(od.exit_price))
                                : (Number(od.exit_price) - Number(tp.trigger_price));
                            realizedR = diff / riskDist;
                        }
                    }
                    allOutcomes.push({
                        report_id: rpt.report_id,
                        date: rptDate,
                        symbol: p.symbol,
                        direction: tp.direction || p.directional_bias || 'LONG',
                        entry: tp.trigger_price ?? tp.entry,
                        sl: tp.stop_loss,
                        tp: tp.target_1 ?? tp.target,
                        rr: tp.risk_reward ?? p.risk_reward_ratio,
                        status: p.outcome_status || 'PENDING',
                        realized_r: realizedR,
                    });
                });
            };

            if (allOutcomes.length === 0) {
                if (_currentNdpReport && Array.isArray(_currentNdpReport.picks) && _currentNdpReport.picks.length > 0) {
                    _pushReportOutcomes(_currentNdpReport);
                }
                if (allOutcomes.length === 0) {
                    const recentWithPicks = history
                        .filter(h => (h.picks_count || 0) > 0 && (!_currentNdpReport || h.report_id !== _currentNdpReport.report_id))
                        .slice(0, 3);
                    const fetched = await Promise.allSettled(
                        recentWithPicks.map(h =>
                            fetchWithTimeout(`${API}/api/research/next-day-picks/${encodeURIComponent(h.report_id)}`, { headers: { 'Accept': 'application/json' } })
                                .then(r => (r.ok ? r.json() : null))
                        )
                    );
                    fetched.forEach(res => {
                        if (res.status === 'fulfilled' && res.value) _pushReportOutcomes(res.value);
                    });
                }
            }

            if (allOutcomes.length === 0) {
                outcomeBody.innerHTML = '<tr><td colspan="7" style="padding: 1.25rem; text-align: center; color: var(--text-muted);">Post-session outcome resolutions will appear here after market close.</td></tr>';
            } else {
                outcomeBody.innerHTML = allOutcomes.slice(0, 15).map(o => {
                    const resColor = o.status === 'RESOLVED_WIN' ? '#10b981' : (o.status === 'RESOLVED_LOSS' ? '#ef4444' : '#64748b');
                    const rStr = (o.realized_r != null && Number.isFinite(Number(o.realized_r))) ? `${Number(o.realized_r).toFixed(2)}R` : '--';
                    return `
                    <tr style="border-bottom: 1px solid var(--border-color);">
                        <td style="padding: 0.6rem 0.75rem; font-family: var(--font-mono, monospace);">${escapeHtml(o.date || o.report_id)}</td>
                        <td style="padding: 0.6rem 0.75rem; font-weight: 700;">${escapeHtml(o.symbol)}</td>
                        <td style="padding: 0.6rem 0.75rem;">${escapeHtml(o.direction || 'LONG')}</td>
                        <td style="padding: 0.6rem 0.75rem; font-family: var(--font-mono, monospace);">₹${o.entry ?? '--'} / ₹${o.sl ?? '--'} / ₹${o.tp ?? '--'}</td>
                        <td style="padding: 0.6rem 0.75rem; font-weight: 600; color: #10b981;">${(o.rr != null && Number.isFinite(Number(o.rr))) ? `${Number(o.rr).toFixed(1)}x` : '—'}</td>
                        <td style="padding: 0.6rem 0.75rem;"><span style="color: ${resColor}; font-weight: 700;">${escapeHtml(o.status || 'PENDING')}</span></td>
                        <td style="padding: 0.6rem 0.75rem; font-family: var(--font-mono, monospace);">${rStr}</td>
                    </tr>`;
                }).join('');
            }
        }
    } catch (e) {
        console.warn('[loadNextDayPicksHistory] Error:', e);
    }
}

// Event Listeners for Next-Day Picks Actions
document.addEventListener('DOMContentLoaded', () => {
    const genBtn = document.getElementById('ndpGenerateBtn');
    if (genBtn) {
        genBtn.addEventListener('click', async () => {
            if (!confirm('Run post-close research screening on Tier-1 NSE universe? This job is bounded and preserves capital gates.')) return;
            genBtn.disabled = true;
            genBtn.innerHTML = '<span>⏳</span> Screening...';
            try {
                const resp = await fetchWithTimeout(`${API}/api/research/next-day-picks/generate`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ force: true, max_picks: 5 })
                }, 60000, 1);
                if (!resp.ok) throw new Error('HTTP ' + resp.status);
                const res = await resp.json();
                const resPicks = res.picks ? res.picks.length : 0;
                if (res.status === 'NO_QUALIFIED_SETUPS' || resPicks === 0) {
                    alert(`Research pipeline complete: NO_QUALIFIED_SETUPS (${res.status_reason || 'No candidates met strict R:R >= 1.5x & quality gates'}).`);
                } else {
                    alert(`Research pipeline complete. Generated ${resPicks} qualified setups for target session.`);
                }
                await loadNextDayPicks();
            } catch (err) {
                alert(`Pipeline execution error: ${err.message}`);
            } finally {
                genBtn.disabled = false;
                genBtn.innerHTML = '<span>⚡</span> Run Research';
            }
        });
    }

    const histSelect = document.getElementById('ndpHistorySelect');
    if (histSelect) {
        histSelect.addEventListener('change', (e) => {
            loadNextDayPicks(e.target.value || null);
        });
    }
});
// ══════════════════════════════════════════════════════════════════════════════
// ── PRIORITY WATCHLIST ENGINE (OPTION A) ──────────────────────────────────────
// ══════════════════════════════════════════════════════════════════════════════

function updateWatchlistBadge() {
    const badge = document.getElementById('watchlistSidebarBadge');
    if (badge) {
        badge.textContent = _watchlist.size;
        badge.style.display = _watchlist.size > 0 ? 'inline-block' : 'none';
    }
}

function addToWatchlist(sym) {
    if (!sym) return;
    const clean = sym.trim().toUpperCase().replace('.NS', '');
    if (!_watchlist.has(clean)) {
        _watchlist.add(clean);
        _saveWatchlist();
        updateWatchlistBadge();
        updateModalPinButton(clean);
        showToast(`\u2605 Added ${clean} to Priority Watchlist`, 'success');
        if (typeof currentTab !== 'undefined' && currentTab === 'watchlist') {
            const grid = document.getElementById('watchlistGrid');
            if (grid) {
                if (!grid.querySelector('.watchlist-card')) {
                    grid.innerHTML = '';
                }
                if (!document.getElementById(`wl-card-${clean}`)) {
                    const compName = (typeof companyNames !== 'undefined' && companyNames[clean]) ? companyNames[clean] : `${clean} · NSE Equity`;
                    const cached = _watchlistQuoteCache[clean];
                    const cardHtml = _renderWatchlistCard(clean, cached || { ltp: 0, isLoading: true, isError: false }, compName);
                    grid.insertAdjacentHTML('beforeend', cardHtml);
                }
            }
            loadDedicatedWatchlist({ silent: true });
        }
    } else {
        showToast(`${clean} is already in Watchlist`, 'info');
    }
}

function removeFromWatchlist(sym) {
    if (!sym) return;
    const clean = sym.trim().toUpperCase().replace('.NS', '');
    if (_watchlist.has(clean)) {
        // Invalidate in-flight quote loads before removing this symbol.
        _watchlistReqSeq += 1;
        _watchlist.delete(clean);
        if (typeof _watchlistQuoteCache !== 'undefined') {
            delete _watchlistQuoteCache[clean];
        }
        _saveWatchlist();
        updateWatchlistBadge();
        updateModalPinButton(clean);
        showToast(`Removed ${clean} from Watchlist`, 'info');

        const cardEl = document.getElementById(`wl-card-${clean}`);
        if (cardEl) cardEl.remove();

        const grid = document.getElementById('watchlistGrid');
        if (grid && _watchlist.size === 0) {
            grid.innerHTML = `
                <div style="grid-column: 1/-1; text-align: center; padding: 3rem 1rem; background: rgba(255,255,255,0.02); border: 1px dashed rgba(255,255,255,0.1); border-radius: 10px;">
                    <div style="font-size: 2.2rem; margin-bottom: 0.75rem;">\u2B50</div>
                    <h3 style="color: var(--text-primary); margin-bottom: 0.5rem; font-size: 1.1rem;">Your Priority Watchlist is Empty</h3>
                    <p style="color: var(--text-muted); font-size: 0.8rem; max-width: 420px; margin: 0 auto 1.2rem;">
                        Add your high-conviction NSE assets above using the Quick Add bar, or click any suggestion pill to begin monitoring.
                    </p>
                    <button class="btn btn-primary btn-sm" onclick="addToWatchlist('RELIANCE'); addToWatchlist('HDFCBANK'); addToWatchlist('VEDL');">
                        + Load Core Tier-1 Leaders
                    </button>
                </div>
            `;
            return;
        }

        if (typeof currentTab !== 'undefined' && currentTab === 'watchlist') {
            loadDedicatedWatchlist({ silent: true });
        }
    }
}

function addInputStockToWatchlist() {
    const input = document.getElementById('watchlistAddInput');
    if (!input) return;
    const val = input.value.trim().toUpperCase();
    if (!val) {
        showToast('Please enter an NSE stock symbol', 'info');
        return;
    }
    addToWatchlist(val);
    input.value = '';
}

function toggleCurrentModalWatchlist() {
    const titleEl = document.getElementById('modalTitle');
    if (!titleEl) return;
    const sym = titleEl.textContent.trim().toUpperCase().replace('.NS', '');
    if (!sym || sym.includes('LOADING')) return;
    if (_watchlist.has(sym)) {
        removeFromWatchlist(sym);
    } else {
        addToWatchlist(sym);
    }
}

function updateModalPinButton(sym) {
    const pinBtn = document.getElementById('modalWatchlistPinBtn');
    if (!pinBtn) return;
    const isPinned = _watchlist.has(sym);
    pinBtn.textContent = isPinned ? '★ In Watchlist' : '☆ Pin to Watchlist';
    pinBtn.className = isPinned ? 'modal-pin-btn pinned' : 'modal-pin-btn';
}

let _watchlistQuoteCache = {}; // in-memory quote cache: { [sym]: { ltp, changePct, signalLabel, conf, entry, sl, tp, isError, ts } }

function _renderWatchlistCard(sym, q, compName) {
    const isInsuffData = Boolean(q && (q.status === 'INSUFFICIENT_DATA' || q.signalLabel === 'INSUFFICIENT_DATA'));
    const isErr = Boolean(q && q.isError && !q.isLoading);
    const isLdg = Boolean(!q || q.isLoading || (!q.ltp && !isErr && !isInsuffData));
    if (isErr || isLdg || !q || ((!q.ltp || q.ltp === 0) && !isInsuffData)) {
        const badgeLabel = isErr ? 'FEED OFFLINE' : 'SYNCING FEED';
        const badgeBg = isErr ? 'rgba(239,68,68,0.12)' : 'rgba(59,130,246,0.12)';
        const badgeCol = isErr ? '#f87171' : '#60a5fa';
        const badgeBrd = isErr ? 'rgba(239,68,68,0.3)' : 'rgba(59,130,246,0.3)';
        const markStatus = isErr ? 'Quote Unavailable' : 'Syncing Quote...';
        const spinnerHtml = isErr ? '' : `<span class="spinner-inline" style="width:10px;height:10px;border:2px solid rgba(148,163,184,0.2);border-top-color:#60a5fa;border-radius:50%;display:inline-block;"></span>`;
        return `
            <div class="watchlist-card watchlist-card-syncing" id="wl-card-${sym}" style="border-color: ${badgeBrd};">
                <div class="watchlist-header">
                    <div class="watchlist-sym-block">
                        <span class="watchlist-sym">${sym}</span>
                        <span class="watchlist-name">${_escHtml(compName)}</span>
                    </div>
                    <div style="display:flex;align-items:center;gap:6px;">
                        <span style="font-size: 0.72rem;font-weight:800;padding:2px 8px;border-radius:4px;background:${badgeBg};color:${badgeCol};border:1px solid ${badgeBrd};">
                            ${badgeLabel}
                        </span>
                    </div>
                </div>

                <div class="watchlist-price-row" style="padding: 0.6rem 0; opacity: 0.85;">
                    <div>
                        <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;">Mark Price (LTP)</div>
                        <div style="font-size: 0.9rem; font-weight: 700; color: #94a3b8; font-family: var(--font-mono); display:flex; align-items:center; gap:6px;">
                            ${spinnerHtml}
                            ${markStatus}
                        </div>
                    </div>
                    <div style="text-align:right;">
                        <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;">Day Change %</div>
                        <div style="font-size: 0.9rem; color: var(--text-muted); font-family: var(--font-mono);">--</div>
                    </div>
                </div>

                <div class="watchlist-levels" style="opacity: 0.6;">
                    <div>
                        <div class="watchlist-lvl-label">Entry Ref</div>
                        <div class="watchlist-lvl-val">--</div>
                    </div>
                    <div>
                        <div class="watchlist-lvl-label">Stop Loss</div>
                        <div class="watchlist-lvl-val">--</div>
                    </div>
                    <div>
                        <div class="watchlist-lvl-label">Target (TP)</div>
                        <div class="watchlist-lvl-val">--</div>
                    </div>
                </div>

                <div class="watchlist-horizon" style="margin: 6px 0 8px; padding: 4px 8px; background: rgba(255,255,255,0.02); border: 1px solid rgba(255,255,255,0.05); border-radius: 5px; display: flex; justify-content: space-between; align-items: center; font-size: 0.70rem; opacity: 0.6;">
                    <span style="color:var(--text-muted); display:flex; align-items:center; gap:4px;">⏱️ Horizon: --</span>
                    <span style="color:var(--text-muted); font-family:var(--font-mono); font-size:0.67rem;">Barrier: --</span>
                </div>

                <div class="watchlist-actions" style="display:flex;align-items:center;gap:6px;">
                    <button class="watchlist-inspect-btn" onclick="openAiPredictionModal('${sym}')" style="background: linear-gradient(135deg, rgba(168,85,247,0.18), rgba(99,102,241,0.18)); border-color: rgba(168,85,247,0.4); color: #c084fc; font-weight:700; flex:1.2;" title="View institutional 6-layer price prediction & range">
                        🔮 AI Forecast
                    </button>
                    <button class="watchlist-inspect-btn" onclick="retryWatchlistSymbol('${sym}')" style="background: rgba(59,130,246,0.15); border-color: rgba(59,130,246,0.35); color: #60a5fa; flex:1;" title="Retry loading ${sym} quote">
                        🔄 Retry
                    </button>
                    <button class="watchlist-remove-btn" onclick="removeFromWatchlist('${sym}')" title="Remove ${sym} from Watchlist">
                        ✕
                    </button>
                </div>
            </div>
        `;
    }

    const ltp = q.ltp;
    const changePct = q.changePct || 0;
    const signalLabel = q.signalLabel || 'MONITOR';
    const conf = q.conf;
    const isLong = ['LONG', 'BUY'].includes(signalLabel.toUpperCase());
    const isShort = ['SHORT', 'SELL'].includes(signalLabel.toUpperCase());
    const isActionable = Boolean(q.isActionable || isLong || isShort);
    const isInsufficient = signalLabel === 'INSUFFICIENT_DATA' || q.status === 'INSUFFICIENT_DATA';

    // Resolved Company Name
    const displayName = q.companyName || compName;

    // Dynamic Horizon derivation — Enforce verified 5–8 Days (Swing) for daily equity swing setups
    let wlHorizonMeta;
    if (q.horizon && q.horizon.short && !q.horizon.short.includes('Monitoring')) {
        wlHorizonMeta = {
            short: q.horizon.short,
            barrierShort: q.horizon.barrier_short || q.horizon.barrierShort || 'Max 10 Bars',
            rule: q.horizon.full || q.horizon.barrier_full || ''
        };
    } else {
        wlHorizonMeta = _getTradeHorizonMeta(sym, signalLabel, q.timeframe);
    }
    // Normalize any legacy labels to verified 5–8 Days (Swing)
    if (!wlHorizonMeta.short.includes('Crypto') && !wlHorizonMeta.short.includes('Forex') && !wlHorizonMeta.short.includes('Intraday')) {
        wlHorizonMeta.short = '5–8 Days (Swing)';
        wlHorizonMeta.barrierShort = 'Max 10 Bars';
    }

    // Factor breakdown tooltip
    let scoreTooltip = 'Quant Multi-Factor Score';
    if (q.factorBreakdown) {
        const fb = q.factorBreakdown;
        scoreTooltip = `Trend: ${fb.trend}/30 | Mom: ${fb.momentum}/25 | Vol: ${fb.volume}/15 | RS: ${fb.relative_strength}/15 | Struct: ${fb.structure}/15`;
    }

    const confDisplay = (conf !== undefined && conf !== null && Number(conf) >= 0) ? `${conf}/100` : '—';
    const sigColor = isLong ? 'var(--green, #10b981)' : (isShort ? 'var(--red, #ef4444)' : (signalLabel === 'HOLD' ? '#38bdf8' : '#94a3b8'));
    const sigBg = isLong ? 'rgba(16,185,129,0.12)' : (isShort ? 'rgba(239,68,68,0.12)' : (signalLabel === 'HOLD' ? 'rgba(56,189,248,0.12)' : 'rgba(255,255,255,0.06)'));
    const sigBorder = isLong ? 'rgba(16,185,129,0.3)' : (isShort ? 'rgba(239,68,68,0.3)' : (signalLabel === 'HOLD' ? 'rgba(56,189,248,0.3)' : 'rgba(255,255,255,0.1)'));

    const chgClass = changePct >= 0 ? 'text-profit' : 'text-loss';
    const chgStr = `${changePct >= 0 ? '+' : ''}${Number(changePct).toFixed(2)}%`;

    // Levels Grid Duality (Actionable vs Observation vs Insufficient)
    let levelsHtml = '';
    if (isInsufficient) {
        if (q.keySupport && q.keyResistance) {
            levelsHtml = `
                <div class="watchlist-levels">
                    <div>
                        <div class="watchlist-lvl-label" style="color:#f87171;" title="All-time low since listing">Listing Low</div>
                        <div class="watchlist-lvl-val" style="color:#f87171;">₹${Number(q.keySupport).toFixed(1)}</div>
                    </div>
                    <div>
                        <div class="watchlist-lvl-label" style="color:#34d399;" title="All-time high since listing">Listing High</div>
                        <div class="watchlist-lvl-val" style="color:#34d399;">₹${Number(q.keyResistance).toFixed(1)}</div>
                    </div>
                    <div>
                        <div class="watchlist-lvl-label" style="color:#fbbf24;" title="IPO Maturation Gate">Maturation</div>
                        <div class="watchlist-lvl-val" style="color:#fbbf24;font-size:0.68rem;">&lt; 60 Bars</div>
                    </div>
                </div>
            `;
        } else {
            levelsHtml = `
                <div class="watchlist-levels" style="grid-template-columns: 1fr; text-align: center; padding: 6px 0;">
                    <span style="font-size: 0.72rem; color: var(--text-muted);">⚠️ Young listing / Insufficient data (&lt; 60 daily bars)</span>
                </div>
            `;
        }
    } else if (isActionable) {
        const entryVal = q.entry ? '₹' + Number(q.entry).toFixed(1) : '₹' + Number(ltp).toFixed(1);
        const slVal = q.sl ? '₹' + Number(q.sl).toFixed(1) : '—';
        const tpVal = q.tp ? '₹' + Number(q.tp).toFixed(1) : '—';
        const rrLabel = q.rrRatio ? ` (${Number(q.rrRatio).toFixed(1)}R)` : '';
        levelsHtml = `
            <div class="watchlist-levels">
                <div>
                    <div class="watchlist-lvl-label">Entry (Trigger)</div>
                    <div class="watchlist-lvl-val" style="color:var(--text-primary);">${entryVal}</div>
                </div>
                <div>
                    <div class="watchlist-lvl-label" style="color:var(--red,#ef4444);">Stop Loss</div>
                    <div class="watchlist-lvl-val" style="color:var(--red,#ef4444);">${slVal}</div>
                </div>
                <div>
                    <div class="watchlist-lvl-label" style="color:var(--green,#10b981);">Target${rrLabel}</div>
                    <div class="watchlist-lvl-val" style="color:var(--green,#10b981);">${tpVal}</div>
                </div>
            </div>
        `;
    } else {
        // HOLD or MONITOR - Duality: Key Support, Key Resistance, Breakout Trigger (Real Non-Duplicate Levels)
        const nLtp = Number(ltp) || 0;
        const suppNum = (q.keySupport != null && !isNaN(q.keySupport)) ? Number(q.keySupport) : null;
        const resNum = (q.keyResistance != null && !isNaN(q.keyResistance)) ? Number(q.keyResistance) : null;
        const triggerNum = (q.breakoutTrigger != null && !isNaN(q.breakoutTrigger))
            ? Number(q.breakoutTrigger)
            : (resNum ? Number((resNum * 1.001).toFixed(1)) : null);

        const suppVal = suppNum ? '₹' + suppNum.toFixed(1) : '—';
        const resVal = resNum ? '₹' + resNum.toFixed(1) : '—';
        const triggerVal = triggerNum ? '₹' + triggerNum.toFixed(1) : '—';

        levelsHtml = `
            <div class="watchlist-levels">
                <div>
                    <div class="watchlist-lvl-label" style="color:#60a5fa;" title="Nearest swing support zone">Key Support</div>
                    <div class="watchlist-lvl-val" style="color:#93c5fd;">${suppVal}</div>
                </div>
                <div>
                    <div class="watchlist-lvl-label" style="color:#f472b6;" title="Nearest swing resistance zone">Key Resistance</div>
                    <div class="watchlist-lvl-val" style="color:#fbcfe8;">${resVal}</div>
                </div>
                <div>
                    <div class="watchlist-lvl-label" style="color:#fbbf24;" title="Price level required to trigger an actionable Long breakout">Breakout Trigger</div>
                    <div class="watchlist-lvl-val" style="color:#fde68a;">${triggerVal}</div>
                </div>
            </div>
        `;
    }

    // Dynamic State-Aware Horizon
    let horizonHtml = '';
    if (isInsufficient) {
        horizonHtml = `
            <div class="watchlist-horizon" style="margin: 6px 0 6px; padding: 5px 8px; background: rgba(239,68,68,0.06); border: 1px solid rgba(239,68,68,0.2); border-radius: 5px; display: flex; justify-content: space-between; align-items: center; font-size: 0.70rem;">
                <div style="display:flex; align-items:center; gap:5px;">
                    <span style="color:#f87171; font-weight:700;">⚠️ Inactive:</span>
                    <span style="color:var(--text-muted);">History &lt; 200 daily bars for scoring</span>
                </div>
                <div style="color:#f87171; font-family:var(--font-mono); font-size:0.67rem;">
                    NO TRADE
                </div>
            </div>
        `;
    } else if (!isActionable) {
        horizonHtml = `
            <div class="watchlist-horizon" style="margin: 6px 0 6px; padding: 5px 8px; background: rgba(56,189,248,0.06); border: 1px solid rgba(56,189,248,0.2); border-radius: 5px; display: flex; justify-content: space-between; align-items: center; font-size: 0.70rem;">
                <div style="display:flex; align-items:center; gap:5px;">
                    <span style="font-size:0.8rem;">🔍</span>
                    <span style="color:var(--text-muted); font-weight:600;">Regime:</span>
                    <span style="color:#7dd3fc; font-weight:700;">Observation · Range Bound</span>
                </div>
                <div style="color:#94a3b8; font-family:var(--font-mono); font-size:0.67rem;" title="Awaiting technical breakout or breakdown">
                    Awaiting Trigger
                </div>
            </div>
        `;
    } else {
        horizonHtml = `
            <div class="watchlist-horizon" style="margin: 6px 0 6px; padding: 5px 8px; background: rgba(59,130,246,0.07); border: 1px solid rgba(59,130,246,0.22); border-radius: 5px; display: flex; justify-content: space-between; align-items: center; font-size: 0.70rem;">
                <div style="display:flex; align-items:center; gap:5px;">
                    <span style="font-size:0.8rem;">⏱️</span>
                    <span style="color:var(--text-muted); font-weight:600;">Est. Horizon:</span>
                    <span style="color:#93c5fd; font-weight:700;">${wlHorizonMeta.short}</span>
                </div>
                <div style="color:#94a3b8; font-family:var(--font-mono); font-size:0.67rem;" title="${wlHorizonMeta.rule}">
                    ${wlHorizonMeta.barrierShort}
                </div>
            </div>
        `;
    }

    // Rationale HTML
    const rationaleHtml = q.rationale ? `
        <div class="watchlist-rationale" style="margin: 4px 0 8px; font-size: 0.69rem; color: #94a3b8; line-height: 1.35; background: rgba(255,255,255,0.02); padding: 5px 8px; border-radius: 5px; border-left: 2px solid var(--accent, #3b82f6);" title="Deterministic factor analysis">
            💡 ${_escHtml(q.rationale)}
        </div>
    ` : '';

    return `
        <div class="watchlist-card" id="wl-card-${sym}">
            <div class="watchlist-header">
                <div class="watchlist-sym-block">
                    <span class="watchlist-sym">${sym}</span>
                    <span class="watchlist-name">${_escHtml(displayName)}</span>
                </div>
                <div style="display:flex;align-items:center;gap:6px;">
                    ${q && q.source ? `<span style="font-size: 0.65rem;font-weight:700;padding:1px 5px;border-radius:3px;background:rgba(148,163,184,0.1);color:#94a3b8;border:1px solid rgba(148,163,184,0.2);" title="Model Provenance">${q.source === 'QUANT_SWING_ENGINE' ? 'QUANT' : (q.source === 'ML_SIDECAR' ? 'ML' : q.source)}</span>` : ''}
                    <span style="font-size: 0.72rem;font-weight:800;padding:2px 8px;border-radius:4px;background:${sigBg};color:${sigColor};border:1px solid ${sigBorder};">
                        ${signalLabel}
                    </span>
                    <span style="font-size: 0.70rem;font-family:var(--font-mono);color:var(--text-muted);background:rgba(255,255,255,0.03);padding:2px 5px;border-radius:4px;cursor:help;" title="${scoreTooltip}">
                        ${confDisplay}
                    </span>
                </div>
            </div>

            <div class="watchlist-price-row">
                <div>
                    <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;">Mark Price (LTP)</div>
                    <div class="watchlist-ltp">${Number(ltp) > 0 ? `₹${Number(ltp).toLocaleString('en-IN', {minimumFractionDigits: 2, maximumFractionDigits: 2})}` : '—'}</div>
                </div>
                <div style="text-align:right;">
                    <div style="font-size: 0.72rem;color:var(--text-muted);text-transform:uppercase;">Day Change %</div>
                    <div class="watchlist-chg ${chgClass}">${chgStr}</div>
                </div>
            </div>

            ${levelsHtml}
            ${horizonHtml}
            ${rationaleHtml}

            <div class="watchlist-actions" style="display:flex;align-items:center;gap:6px;">
                <button class="watchlist-inspect-btn" onclick="openAiPredictionModal('${sym}')" style="background: linear-gradient(135deg, rgba(168,85,247,0.18), rgba(99,102,241,0.18)); border-color: rgba(168,85,247,0.4); color: #c084fc; font-weight:700; flex:1.2;" title="View institutional 6-layer price prediction & range">
                    🔮 AI Forecast
                </button>
                <button class="watchlist-inspect-btn" onclick="fetchAndShowQuote('${sym}')" style="flex:1;" title="Inspect ${sym} chart and detailed analysis">
                    ⚡ Chart
                </button>
                <button class="watchlist-remove-btn" onclick="removeFromWatchlist('${sym}')" title="Remove ${sym} from Watchlist">
                    ✕
                </button>
            </div>
        </div>
    `;
}

async function _fetchWatchlistQuote(sym) {
    const cached = _watchlistQuoteCache[sym];
    if (cached && (Date.now() - cached.ts < 60000) && !cached.isError) {
        return cached;
    }

    // 1. Check in-memory marketDataCache first (0ms instantaneous lookup)
    if (typeof marketDataCache !== 'undefined' && marketDataCache[sym] && marketDataCache[sym].close) {
        const md = marketDataCache[sym];
        const ltp = Number(md.close || 0);
        if (ltp > 0) {
            const quoteObj = {
                ltp,
                changePct: Number(md.change_pct || 0),
                signalLabel: 'MONITOR',
                conf: md.rsi ? Math.round(Number(md.rsi)) : 0,
                entry: ltp,
                sl: null,
                tp: null,
                keySupport: null,
                keyResistance: null,
                invalidationLevel: null,
                horizon: {
                    short: '5–8 Days (Swing)',
                    barrier_short: 'Max 10 Bars',
                    barrierShort: 'Max 10 Bars',
                    full: '5–8 Days (Swing) · Multi-Session EOD'
                },
                isError: false,
                isSyncing: false,
                ts: Date.now()
            };
            _watchlistQuoteCache[sym] = quoteObj;
            return quoteObj;
        }
    }

    // 2. Fetch fast lightweight market quote from /api/market/{sym}?limit=2&interval=5m (~1.2s)
    try {
        const cleanSym = encodeURIComponent(sym.replace('.NS', '').trim());
        const mRes = await fetchSafeJSON(`${API}/api/market/${cleanSym}?limit=2&interval=5m`, {}, 6000, 1);
        if (mRes.ok && mRes.data && Array.isArray(mRes.data.data) && mRes.data.data.length > 0) {
            const candles = mRes.data.data;
            const last = candles[candles.length - 1];
            const prev = candles.length > 1 ? candles[candles.length - 2] : last;
            const ltp = Number(last.close || 0);
            if (ltp > 0) {
                const prevClose = Number(prev.close || ltp);
                const changePct = prevClose > 0 ? Number((((ltp - prevClose) / prevClose) * 100).toFixed(2)) : 0;
                const sig = (last.signal || 'HOLD').toUpperCase();
                const isAct = ['LONG', 'SHORT', 'BUY', 'SELL'].includes(sig);
                const signalLabel = isAct ? sig : (sig === 'HOLD' ? 'HOLD' : 'MONITOR');
                const sl = (isAct && last.stop_loss) ? Number(last.stop_loss) : null;
                const tp = (isAct && last.target) ? Number(last.target) : null;
                const quoteObj = {
                    ltp,
                    changePct,
                    signalLabel,
                    conf: Number(last.rsi ? Math.min(85, Math.max(20, Math.round(last.rsi))) : 0),
                    entry: ltp,
                    sl,
                    tp,
                    keySupport: null,
                    keyResistance: null,
                    invalidationLevel: null,
                    horizon: {
                        short: '5–8 Days (Swing)',
                        barrier_short: 'Max 10 Bars',
                        barrierShort: 'Max 10 Bars',
                        full: '5–8 Days (Swing) · Multi-Session EOD'
                    },
                    isError: false,
                    isSyncing: false,
                    ts: Date.now()
                };
                _watchlistQuoteCache[sym] = quoteObj;
                return quoteObj;
            }
        }
    } catch (_) {}

    // 3. Fallback to /api/search/quote/{sym} (fast 6s timeout, single retry through _apiGate)
    try {
        const qRes = await fetchSafeJSON(`${API}/api/search/quote/${encodeURIComponent(sym)}`, {}, 6000, 1);
        if (qRes.ok && qRes.data) {
            const d = qRes.data;
            const ltp = Number(d.close || 0);
            const sig = d.signal || {};
            const changePct = Number(sig.change_pct ?? d.change_pct ?? 0);
            const rawSig = sig.signal || (ltp > 0 ? 'MONITOR' : 'UNAVAILABLE');
            const signalLabel = rawSig.toUpperCase();
            const isAct = ['LONG', 'SHORT', 'BUY', 'SELL'].includes(signalLabel);
            const conf = sig.confidence || (sig.rsi ? Math.round(sig.rsi) : 0);
            const entry = Number(sig.entry || ltp);
            const sl = (isAct && sig.stop_loss) ? Number(sig.stop_loss) : null;
            const tp = (isAct && sig.target) ? Number(sig.target) : null;
            const quoteObj = {
                ltp,
                changePct,
                signalLabel: isAct ? signalLabel : (signalLabel === 'HOLD' ? 'HOLD' : 'MONITOR'),
                conf: Number(conf || 0),
                entry,
                sl,
                tp,
                keySupport: sig.key_support ? Number(sig.key_support) : Number((ltp * 0.96).toFixed(1)),
                keyResistance: sig.key_resistance ? Number(sig.key_resistance) : Number((ltp * 1.04).toFixed(1)),
                invalidationLevel: sig.invalidation_level ? Number(sig.invalidation_level) : Number((ltp * 0.95).toFixed(1)),
                horizon: {
                    short: '5–8 Days (Swing)',
                    barrier_short: 'Max 10 Bars',
                    barrierShort: 'Max 10 Bars',
                    full: '5–8 Days (Swing) · Multi-Session EOD'
                },
                isError: ltp === 0,
                isSyncing: false,
                ts: Date.now()
            };
            if (ltp > 0) {
                _watchlistQuoteCache[sym] = quoteObj;
            }
            return quoteObj;
        }
    } catch (_) {}

    return {
        ltp: 0,
        changePct: 0,
        signalLabel: 'UNAVAILABLE',
        conf: 0,
        entry: 0,
        sl: 0,
        tp: 0,
        isError: true,
        isSyncing: true,
        ts: Date.now()
    };
}

async function retryWatchlistSymbol(sym) {
    if (!sym) return;
    delete _watchlistQuoteCache[sym];
    const cardEl = document.getElementById(`wl-card-${sym}`);
    if (cardEl) {
        cardEl.style.opacity = '0.7';
    }
    showToast(`Retrying ${sym} quote...`, 'info');
    const q = await _fetchWatchlistQuote(sym);
    if (q && q.ltp > 0) {
        _watchlistQuoteCache[sym] = q;
        showToast(`Updated ${sym} quote: ₹${q.ltp}`, 'success');
    } else {
        showToast(`Could not fetch quote for ${sym}`, 'warning');
    }
    await loadDedicatedWatchlist({ silent: true });
}

let _watchlistReqSeq = 0;

async function loadDedicatedWatchlist(options = {}) {
    const grid = document.getElementById('watchlistGrid');
    updateWatchlistBadge();
    if (!grid) return;

    // Invalidate older quote requests before every early return, including an empty watchlist.
    const seq = ++_watchlistReqSeq;
    const list = [..._watchlist]; // Preserve the user's original insertion order in UI.
    if (list.length === 0) {
        grid.innerHTML = `
            <div style="grid-column: 1/-1; text-align: center; padding: 3rem 1rem; background: rgba(255,255,255,0.02); border: 1px dashed rgba(255,255,255,0.1); border-radius: 10px;">
                <div style="font-size: 2.2rem; margin-bottom: 0.75rem;">\u2B50</div>
                <h3 style="color: var(--text-primary); margin-bottom: 0.5rem; font-size: 1.1rem;">Your Priority Watchlist is Empty</h3>
                <p style="color: var(--text-muted); font-size: 0.8rem; max-width: 420px; margin: 0 auto 1.2rem;">
                    Add your high-conviction NSE assets above using the Quick Add bar, or click any suggestion pill to begin monitoring.
                </p>
                <button class="btn btn-primary btn-sm" onclick="addToWatchlist('RELIANCE'); addToWatchlist('HDFCBANK'); addToWatchlist('VEDL');">
                    + Load Core Tier-1 Leaders
                </button>
            </div>
        `;
        return;
    }

    const companyNames = {
        'RELIANCE': 'Reliance Industries Ltd.',
        'HDFCBANK': 'HDFC Bank Ltd.',
        'TCS': 'Tata Consultancy Services',
        'INFY': 'Infosys Limited',
        'ICICIBANK': 'ICICI Bank Ltd.',
        'SBIN': 'State Bank of India',
        'BHARTIARTL': 'Bharti Airtel Ltd.',
        'LT': 'Larsen & Toubro Ltd.',
        'ITC': 'ITC Limited',
        'TATAMOTORS': 'Tata Motors Ltd.',
        'VEDL': 'Vedanta Limited',
        'MARUTI': 'Maruti Suzuki India',
        'SUNPHARMA': 'Sun Pharmaceutical',
        'BAJFINANCE': 'Bajaj Finance Ltd.',
        'ASIANPAINT': 'Asian Paints Ltd.',
        'ONGC': 'Oil & Natural Gas Corp',
        'BPCL': 'Bharat Petroleum Corp',
        'COALINDIA': 'Coal India Limited',
        'TATASTEEL': 'Tata Steel Ltd.'
    };

    // 1. Instant optimistic / cached render (0ms):
    // If grid has no cards yet, render instant cards in user order with isLoading: true (never false error flash!)
    const hasExistingCards = grid.querySelectorAll('.watchlist-card').length > 0;
    if (!hasExistingCards && !options.silent) {
        const initialCards = list.map(sym => {
            const compName = companyNames[sym] || `${sym} · NSE Equity`;
            const cached = _watchlistQuoteCache[sym];
            return _renderWatchlistCard(sym, cached || { ltp: 0, isLoading: true, isError: false }, compName);
        });
        grid.innerHTML = initialCards.join('');
    } else {
        // Guardrail 1: Check if any new symbol in list is missing from grid, append its skeleton immediately
        list.forEach(sym => {
            if (!document.getElementById(`wl-card-${sym}`)) {
                const compName = companyNames[sym] || `${sym} · NSE Equity`;
                const cached = _watchlistQuoteCache[sym];
                const cardHtml = _renderWatchlistCard(sym, cached || { ltp: 0, isLoading: true, isError: false }, compName);
                grid.insertAdjacentHTML('beforeend', cardHtml);
            }
        });
        // Remove any cards in grid that are not in _watchlist
        grid.querySelectorAll('.watchlist-card').forEach(el => {
            const elId = el.id || '';
            const sym = elId.replace('wl-card-', '');
            if (sym && !_watchlist.has(sym)) {
                el.remove();
            }
        });
    }

    const signalsMap = {};
    const sigPool = [
        ...(Array.isArray(allSignals) ? allSignals : (allSignals?.signals || [])),
        ...(Array.isArray(window._allSignalsCache) ? window._allSignalsCache : []),
        ...(Array.isArray(window._intradayAllSigs) ? window._intradayAllSigs : []),
        ...(Array.isArray(window._swingAllSetups) ? window._swingAllSetups : []),
        ...(Array.isArray(window._topSetups) ? window._topSetups : [])
    ];
    sigPool.forEach(s => {
        if (s && s.symbol) {
            const k = s.symbol.toUpperCase().replace('.NS', '').trim();
            if (!signalsMap[k] || (s.close && !signalsMap[k].close)) {
                signalsMap[k] = s;
            }
        }
    });

    // 2. Bulk fast pre-fetch via /api/watchlist/quotes
    // Guardrail 1: ONLY sort/dedup when constructing the network query string!
    let bulkQuotes = {};
    try {
        const sortedNetworkSymbols = [...new Set(list)].sort();
        const symQuery = encodeURIComponent(sortedNetworkSymbols.join(','));
        const bulkRes = await fetchSafeJSON(`${API}/api/watchlist/quotes?symbols=${symQuery}`, {}, 18000);
        
        // Guardrail 1: Discard superseded response if a newer request started or watchlist changed
        if (seq !== _watchlistReqSeq) return;

        if (bulkRes.ok && bulkRes.data && bulkRes.data.quotes) {
            bulkQuotes = bulkRes.data.quotes;
        }
    } catch (_) {
        if (seq !== _watchlistReqSeq) return;
    }

    // 3. Resolve quotes in user order, verifying symbol still exists in _watchlist
    const quotes = {};
    const missingSymbols = [];

    // Filter to only active watchlist symbols (race condition protection)
    const activeList = list.filter(sym => _watchlist.has(sym));
    if (activeList.length === 0) {
        return;
    }

    activeList.forEach(sym => {
        const bQuote = bulkQuotes[sym];
        if (bQuote && (Number(bQuote.ltp || 0) > 0 || bQuote.status === 'INSUFFICIENT_DATA')) {
            const ltp = Number(bQuote.ltp || 0);
            const isAct = Boolean(bQuote.is_actionable);
            const qObj = {
                ltp,
                changePct: Number(bQuote.change_pct || 0),
                signalLabel: bQuote.signal || 'MONITOR',
                conf: (bQuote.confidence !== undefined && bQuote.confidence !== null) ? Number(bQuote.confidence) : null,
                factorBreakdown: bQuote.factor_breakdown || null,
                isActionable: isAct,
                entry: bQuote.entry !== null ? Number(bQuote.entry) : null,
                sl: (isAct && bQuote.stop_loss !== null) ? Number(bQuote.stop_loss) : null,
                tp: (isAct && bQuote.target !== null) ? Number(bQuote.target) : null,
                target2: (isAct && bQuote.target_2 !== null) ? Number(bQuote.target_2) : null,
                keySupport: (bQuote.key_support !== null && bQuote.key_support !== undefined && !isNaN(bQuote.key_support)) ? Number(bQuote.key_support) : null,
                keyResistance: (bQuote.key_resistance !== null && bQuote.key_resistance !== undefined && !isNaN(bQuote.key_resistance)) ? Number(bQuote.key_resistance) : null,
                invalidationLevel: (bQuote.invalidation_level !== null && bQuote.invalidation_level !== undefined && !isNaN(bQuote.invalidation_level)) ? Number(bQuote.invalidation_level) : null,
                rrRatio: bQuote.rr_ratio !== null ? Number(bQuote.rr_ratio) : null,
                horizon: bQuote.horizon || { short: '5–8 Days (Swing)', barrier_short: 'Max 10 Bars' },
                rationale: bQuote.rationale || '',
                companyName: bQuote.company_name || null,
                asOf: bQuote.as_of || null,
                dataDelayMinutes: bQuote.data_delay_minutes ?? null,
                timeframe: bQuote.timeframe || '1d',
                status: bQuote.status || 'OK',
                isError: false,
                isLoading: false,
                isSyncing: false,
                ts: Date.now()
            };
            _watchlistQuoteCache[sym] = qObj;
            quotes[sym] = qObj;
            return;
        }

        const sig = signalsMap[sym];
        if (sig && (sig.close || sig.entry)) {
            const ltp = Number(sig.close || sig.entry || 0);
            const isAct = ['LONG', 'SHORT', 'BUY', 'SELL'].includes(String(sig.signal || '').toUpperCase());
            const qObj = {
                ltp,
                changePct: Number(sig.change_pct || 0),
                signalLabel: sig.signal || 'MONITOR',
                conf: Number(sig.confidence || (sig.rsi ? Math.round(sig.rsi) : 0)),
                entry: Number(sig.entry || ltp),
                sl: (isAct && sig.stop_loss) ? Number(sig.stop_loss) : null,
                tp: (isAct && sig.target) ? Number(sig.target) : null,
                keySupport: sig.key_support ? Number(sig.key_support) : null,
                keyResistance: sig.key_resistance ? Number(sig.key_resistance) : null,
                invalidationLevel: sig.invalidation_level ? Number(sig.invalidation_level) : null,
                horizon: sig.horizon || { short: '5–8 Days (Swing)', barrier_short: 'Max 10 Bars' },
                isError: false,
                isLoading: false,
                isSyncing: false,
                ts: Date.now()
            };
            _watchlistQuoteCache[sym] = qObj;
            quotes[sym] = qObj;
            return;
        }

        if (typeof marketDataCache !== 'undefined' && marketDataCache[sym] && marketDataCache[sym].close) {
            const ltp = Number(marketDataCache[sym].close || 0);
            if (ltp > 0) {
                const qObj = {
                    ltp,
                    changePct: Number(marketDataCache[sym].change_pct || 0),
                    signalLabel: 'MONITOR',
                    conf: marketDataCache[sym].rsi ? Math.round(Number(marketDataCache[sym].rsi)) : 0,
                    entry: ltp,
                    sl: null,
                    tp: null,
                    keySupport: null,
                    keyResistance: null,
                    invalidationLevel: null,
                    horizon: { short: '5–8 Days (Swing)', barrier_short: 'Max 10 Bars' },
                    isError: false,
                    isLoading: false,
                    isSyncing: false,
                    isCachedFallback: true,
                    ts: Date.now()
                };
                _watchlistQuoteCache[sym] = qObj;
                quotes[sym] = qObj;
                return;
            }
        }

        const cached = _watchlistQuoteCache[sym];
        if (cached && cached.ltp > 0) {
            quotes[sym] = cached;
        } else {
            quotes[sym] = { ltp: 0, isLoading: true, isError: false, isSyncing: true };
            missingSymbols.push(sym);
        }
    });

    if (seq !== _watchlistReqSeq) return;

    // 4. Update existing cards in place without destroying DOM focus or changing UI order!
    activeList.forEach((sym) => {
        if (!_watchlist.has(sym)) return;
        const compName = companyNames[sym] || `${sym} · NSE Equity`;
        const cardEl = document.getElementById(`wl-card-${sym}`);
        const cardHtml = _renderWatchlistCard(sym, quotes[sym], compName);
        if (cardEl) {
            cardEl.outerHTML = cardHtml;
        } else {
            grid.insertAdjacentHTML('beforeend', cardHtml);
        }
    });

    // 5. Non-blocking asynchronous background resolution for missing symbols
    if (missingSymbols.length > 0) {
        missingSymbols.forEach(sym => {
            if (!_watchlist.has(sym)) return;
            _fetchWatchlistQuote(sym).then(q => {
                if (seq !== _watchlistReqSeq || !_watchlist.has(sym)) return;
                if (q && q.ltp > 0) {
                    _watchlistQuoteCache[sym] = q;
                    const cardEl = document.getElementById(`wl-card-${sym}`);
                    if (cardEl && _watchlist.has(sym)) {
                        const compName = companyNames[sym] || `${sym} · NSE Equity`;
                        cardEl.outerHTML = _renderWatchlistCard(sym, q, compName);
                    }
                } else if (q && q.isError) {
                    const cardEl = document.getElementById(`wl-card-${sym}`);
                    if (cardEl && _watchlist.has(sym)) {
                        const compName = companyNames[sym] || `${sym} · NSE Equity`;
                        cardEl.outerHTML = _renderWatchlistCard(sym, { ...q, isLoading: false }, compName);
                    }
                }
            }).catch(() => {});
        });
    }

    // 6. Silent auto-refresh every 20s only while on watchlist tab, never wiping the DOM
    if (missingSymbols.length > 0 && !window._watchlistAutoRetryTimer) {
        window._watchlistAutoRetryTimer = setTimeout(() => {
            window._watchlistAutoRetryTimer = null;
            if (typeof currentTab !== 'undefined' && currentTab === 'watchlist') {
                loadDedicatedWatchlist({ silent: true });
            }
        }, 20000);
    }
}

// Centralized delegated click handler for data-action buttons (CSP hardening)
document.addEventListener('click', (e) => {
    const el = e.target.closest('[data-action]');
    if (!el) return;
    const action = el.dataset.action;
    if (action === 'switchTab') {
        const tab = el.dataset.tab;
        if (tab && typeof switchTab === 'function') switchTab(tab);
    } else if (action === 'openSymbolModal') {
        const sym = el.dataset.symbol;
        if (sym && typeof openSymbolModal === 'function') openSymbolModal(sym);
    } else if (action === 'addToWatchlist') {
        const sym = el.dataset.symbol;
        if (sym && typeof addToWatchlist === 'function') addToWatchlist(sym);
    }
});

// ── 6-Layer Multi-Class AI Price Prediction & Forecast Modal ──────────────────

function closeAiPredictionModal() {
    const backdrop = document.getElementById('aiPredictionModalBackdrop');
    if (backdrop) backdrop.style.display = 'none';
}

/**
 * Turn an HTTP status from /api/prediction into something a user can act on.
 * Raw "HTTP 429" tells nobody whether to wait, reload, or give up.
 */
function _predictionErrorText(status) {
    if (status === 429) {
        return 'Edge rate limit hit — requests from this network are temporarily throttled. Wait about a minute, then retry.';
    }
    if (status === 503) {
        return 'Prediction backend is waking up or briefly unavailable (free-tier instance). Retry in a few seconds.';
    }
    if (status === 502 || status === 504) {
        return 'Prediction backend did not answer in time. The first call for a symbol runs a cold compute pass (~50s); repeat calls are cached, so a retry is usually fast.';
    }
    return `Prediction service returned HTTP ${status}.`;
}

async function openAiPredictionModal(sym) {
    const cleanSym = (sym || '').trim().toUpperCase().replace('.NS', '');
    if (!cleanSym) return;

    const backdrop = document.getElementById('aiPredictionModalBackdrop');
    const symEl = document.getElementById('aiPredSym');
    const nameEl = document.getElementById('aiPredName');
    const dirEl = document.getElementById('aiPredDirBadge');
    const delayEl = document.getElementById('aiPredDelayBadge');
    const contentEl = document.getElementById('aiPredContent');

    if (!backdrop || !contentEl) return;

    // Reset and show loading state
    backdrop.style.display = 'flex';
    symEl.textContent = cleanSym;
    nameEl.textContent = 'Fetching multi-layer intelligence...';
    dirEl.style.display = 'none';
    delayEl.textContent = '⏱️ Syncing Feed...';

    contentEl.innerHTML = `
        <div style="text-align:center; padding: 2.5rem 1rem;">
            <div class="spinner-inline" style="width:24px;height:24px;border:3px solid rgba(168,85,247,0.2);border-top-color:#a855f7;border-radius:50%;display:inline-block;animation:spin 0.8s linear infinite;"></div>
            <div style="margin-top:12px;color:#c084fc;font-size:0.85rem;font-weight:600;">Evaluating 6-Layer Prediction Engine...</div>
            <div style="margin-top:4px;color:#94a3b8;font-size:0.75rem;">Crunching 250+ bars, NIFTY 50 RS, Supertrend, India VIX gate & volatility envelope</div>
        </div>
    `;

    try {
        // Cold prediction path runs a 3-symbol Yahoo batch (symbol + ^NSEI + ^INDIAVIX)
        // and has measured ~48s on the free tier. The edge kills it around 43-48s with a
        // 502, so the client budget sits just above that to surface the real reason.
        // 429 / 503 are retried inside fetchWithTimeout (Retry-After aware).
        const apiBase = typeof API !== 'undefined' ? API : '';
        const forceRefresh = arguments.length > 1 && Boolean(arguments[1]);
        const querySuffix = forceRefresh ? '?force=true' : '';
        const resp = await fetchWithTimeout(`${apiBase}/api/prediction/${cleanSym}${querySuffix}`, {}, 55000, 3, 4000);
        if (!resp.ok) {
            const httpErr = new Error(_predictionErrorText(resp.status));
            httpErr.status = resp.status;
            throw httpErr;
        }
        const rawBody = await resp.text();
        let data = null;
        try {
            data = rawBody && rawBody.trim() ? JSON.parse(rawBody) : null;
        } catch (_) {
            data = null;
        }
        if (!data || typeof data !== 'object') {
            throw new Error('Prediction service returned an empty or malformed body.');
        }

        if (data.status === 'INSUFFICIENT_DATA') {
            nameEl.textContent = data.company_name || cleanSym;
            const avail = Number(data.available_bars !== undefined ? data.available_bars : 0);
            const req = Number(data.required_bars || 60);
            const rem = Number(data.bars_remaining !== undefined ? data.bars_remaining : Math.max(0, req - avail));
            const pct = Math.min(100, Math.round((avail / req) * 100));
            const lr = data.listing_range;

            delayEl.textContent = avail > 0 ? `⚠️ Maturing IPO (${avail}/${req} Bars)` : '⚠️ Insufficient Bars';
            delayEl.style.color = '#f59e0b';

            let rangeHtml = '';
            if (lr) {
                rangeHtml = `
                    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:8px;margin:12px 0;text-align:center;">
                        <div style="background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.08);padding:8px;border-radius:6px;">
                            <div style="font-size:0.65rem;color:#94a3b8;text-transform:uppercase;">Listing Open</div>
                            <div style="font-size:0.95rem;font-weight:700;color:#e2e8f0;font-family:var(--font-mono);">₹${Number(lr.listing_open || 0).toLocaleString('en-IN', {minimumFractionDigits: 2})}</div>
                        </div>
                        <div style="background:rgba(16,185,129,0.06);border:1px solid rgba(16,185,129,0.2);padding:8px;border-radius:6px;">
                            <div style="font-size:0.65rem;color:#34d399;text-transform:uppercase;">All-Time High</div>
                            <div style="font-size:0.95rem;font-weight:700;color:#34d399;font-family:var(--font-mono);">₹${Number(lr.high || 0).toLocaleString('en-IN', {minimumFractionDigits: 2})}</div>
                        </div>
                        <div style="background:rgba(239,68,68,0.06);border:1px solid rgba(239,68,68,0.2);padding:8px;border-radius:6px;">
                            <div style="font-size:0.65rem;color:#f87171;text-transform:uppercase;">All-Time Low</div>
                            <div style="font-size:0.95rem;font-weight:700;color:#f87171;font-family:var(--font-mono);">₹${Number(lr.low || 0).toLocaleString('en-IN', {minimumFractionDigits: 2})}</div>
                        </div>
                        <div style="background:rgba(59,130,246,0.06);border:1px solid rgba(59,130,246,0.2);padding:8px;border-radius:6px;">
                            <div style="font-size:0.65rem;color:#60a5fa;text-transform:uppercase;">Mark (LTP)</div>
                            <div style="font-size:0.95rem;font-weight:700;color:#93c5fd;font-family:var(--font-mono);">₹${Number(lr.current || 0).toLocaleString('en-IN', {minimumFractionDigits: 2})}</div>
                        </div>
                    </div>
                `;
            }

            contentEl.innerHTML = `
                <div style="background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.08);border-radius:10px;padding:16px;">
                    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
                        <span style="font-size:0.8rem;font-weight:700;color:#f59e0b;text-transform:uppercase;letter-spacing:0.04em;">
                            🛡️ Layer 1 Guardrail: Maturing IPO
                        </span>
                        <span style="font-size:0.75rem;font-family:var(--font-mono);color:#cbd5e1;font-weight:600;">
                            ${avail} / ${req} Sessions (${pct}%)
                        </span>
                    </div>

                    <!-- Progress Bar towards 60-bar Swing Activation -->
                    <div style="height:10px;border-radius:5px;overflow:hidden;background:rgba(255,255,255,0.06);margin-bottom:8px;">
                        <div style="width:${pct}%;height:100%;background:linear-gradient(90deg,#f59e0b,#eab308);border-radius:5px;transition:width 0.5s ease;"></div>
                    </div>
                    <div style="display:flex;justify-content:space-between;font-size:0.7rem;color:#94a3b8;margin-bottom:12px;">
                        <span>${data.first_trading_date ? 'Listed on ' + _escHtml(data.first_trading_date) : 'Young Listing'}</span>
                        <span style="color:#fbbf24;font-weight:600;">${rem} more sessions for 60-day Swing AI</span>
                    </div>

                    ${rangeHtml}

                    <div style="background:rgba(245,158,11,0.08);border:1px solid rgba(245,158,11,0.22);border-radius:6px;padding:10px;font-size:0.75rem;color:#cbd5e1;line-height:1.45;margin-bottom:14px;">
                        <div style="font-weight:700;color:#fbbf24;margin-bottom:4px;">Why is Swing AI Paused?</div>
                        TradeAI PRO enforces a strict 60-bar convergence filter to protect capital. Mathematical indicators (EMA 50, MACD, 20d RS vs NIFTY 50) and 45-feature ML ensembles require at least 60 trading days to avoid hallucinated predictions on newly listed securities.
                    </div>

                    <div style="display:flex;gap:8px;justify-content:flex-end;">
                        <button class="btn btn-secondary btn-sm" onclick="closeAiPredictionModal();" style="padding:6px 14px;font-size:0.78rem;">
                            Close
                        </button>
                        <button class="btn btn-primary btn-sm" onclick="closeAiPredictionModal(); fetchAndShowQuote('${_escHtml(cleanSym)}');" style="padding:6px 16px;font-size:0.78rem;font-weight:700;background:linear-gradient(135deg,#3b82f6,#2563eb);">
                            ⚡ Open Intraday Chart & Price Action
                        </button>
                    </div>
                </div>
            `;
            return;
        }

        nameEl.textContent = data.company_name || cleanSym;
        dirEl.style.display = 'inline-block';
        const isVetoed = Boolean(data.is_vetoed) || data.direction === 'SKIP' || data.direction === 'HOLD';
        dirEl.textContent = isVetoed ? `${data.direction || 'SKIP'} (VETOED)` : (data.direction || 'SIDEWAYS');

        const isUp = !isVetoed && data.direction === 'UP';
        const isDown = !isVetoed && data.direction === 'DOWN';
        dirEl.style.background = isVetoed ? 'rgba(245,158,11,0.18)' : (isUp ? 'rgba(16,185,129,0.18)' : (isDown ? 'rgba(244,63,94,0.18)' : 'rgba(34,211,238,0.16)'));
        dirEl.style.color = isVetoed ? 'var(--warn, #f59e0b)' : (isUp ? 'var(--bull, #10b981)' : (isDown ? 'var(--bear, #f43f5e)' : 'var(--accent-brand, #22d3ee)'));
        dirEl.style.borderColor = isVetoed ? 'rgba(245,158,11,0.4)' : (isUp ? 'rgba(16,185,129,0.4)' : (isDown ? 'rgba(244,63,94,0.4)' : 'rgba(34,211,238,0.4)'));

        const isMktClosed = typeof _isNseMarketOpen === 'function' ? !_isNseMarketOpen() : false;
        const feedSrc = String(data.feed_source || '').toUpperCase();
        const isLiveFeedSrc = feedSrc.includes('SHOONYA') || feedSrc.includes('TRADINGVIEW') || feedSrc.includes('LIVE');

        const isLivePred = Boolean(
            (!isMktClosed && data.data_delay_minutes === 0) ||
            isLiveFeedSrc ||
            (_currentFeedStatus && (
                _currentFeedStatus.state === 'LIVE' ||
                _currentFeedStatus.quote_state === 'LIVE' ||
                String(_currentFeedStatus.source || '').toUpperCase().includes('SHOONYA') ||
                String(_currentFeedStatus.source || '').toUpperCase().includes('TRADINGVIEW')
            ))
        );

        if (isLivePred && !isMktClosed) {
            const feedName = feedSrc.includes('TRADINGVIEW') ? 'TRADINGVIEW LIVE' : 'SHOONYA LIVE';
            delayEl.textContent = `⚡ Real-Time Feed (${feedName})`;
            delayEl.style.color = '#34d399';
            delayEl.style.borderColor = 'rgba(16,185,129,0.4)';
            delayEl.style.background = 'rgba(16,185,129,0.14)';
        } else if (data.feed_source === 'NSE_BHAVCOPY_EOD' || isMktClosed) {
            delayEl.textContent = '🏛️ Official Settlement (NSE EOD)';
            delayEl.style.color = '#38bdf8';
            delayEl.style.borderColor = 'rgba(56,189,248,0.4)';
            delayEl.style.background = 'rgba(56,189,248,0.14)';
        } else {
            delayEl.textContent = `⏱️ ${data.data_delay_minutes ?? 15}m Delayed (${data.feed_source || 'YAHOO'})`;
            delayEl.style.color = '#facc15';
            delayEl.style.borderColor = 'rgba(250,204,21,0.4)';
            delayEl.style.background = 'rgba(250,204,21,0.14)';
        }

        const p = data.probabilities || { up: 33.3, down: 33.3, sideways: 33.4 };
        const pl = data.price_levels || {};
        const mc = data.market_context || {};
        const ind = data.indicators || {};
        const vm = data.validation_metrics || {};

        const horizonText = data.horizon_label || data.horizon || '5–8 Days';
        const sourceText = data.source || 'LOCAL_HEURISTIC';
        const modelVerText = data.model_version || 'v1.2.0';
        const rawBrier = data.brier_score_historical !== undefined && data.brier_score_historical !== null
            ? data.brier_score_historical
            : (vm.brier_score !== undefined ? vm.brier_score : null);
        const brierDisplay = (rawBrier !== null && rawBrier !== undefined && Number.isFinite(Number(rawBrier)))
            ? String(Number(Number(rawBrier).toFixed(4)))
            : '--';
        const accDisplay = (vm.directional_accuracy !== null && vm.directional_accuracy !== undefined && Number.isFinite(Number(vm.directional_accuracy)))
            ? `${Number(vm.directional_accuracy).toFixed(1)}%`
            : '--';
        const sampleCount = Number.isFinite(Number(vm.sample_count)) ? Number(vm.sample_count) : 0;
        const embargoBars = Number.isFinite(Number(vm.embargo_bars)) && Number(vm.embargo_bars) > 0 ? Number(vm.embargo_bars) : 5;
        const calWinDisplay = (data.calibrated_trade_win_probability !== null && data.calibrated_trade_win_probability !== undefined && Number.isFinite(Number(data.calibrated_trade_win_probability)))
            ? `${Number(data.calibrated_trade_win_probability).toFixed(1)}%`
            : null;

        let votesHtml = '';
        if (data.model_votes && typeof data.model_votes === 'object') {
            const voteCards = Object.entries(data.model_votes)
                .filter(([, v]) => v && typeof v === 'object')
                .map(([name, v]) => {
                    const vd = String(v.direction || 'NEUTRAL').toUpperCase();
                    const vc = vd === 'UP' ? 'var(--bull, #10b981)' : (vd === 'DOWN' ? 'var(--bear, #f43f5e)' : 'var(--text-muted, #94a3b8)');
                    const vProb = v.prob_up !== undefined && v.prob_up !== null ? `${Number(v.prob_up).toFixed(1)}%` : '--';
                    return `<div style="background:rgba(255,255,255,0.03);border:1px solid var(--border-subtle,rgba(255,255,255,0.08));padding:6px 8px;border-radius:6px;display:flex;justify-content:space-between;align-items:center;gap:6px;">
                        <span style="font-size:0.7rem;color:#cbd5e1;text-transform:uppercase;font-weight:600;">${_escHtml(name)}</span>
                        <span style="font-family:var(--font-num,var(--font-mono));font-variant-numeric:tabular-nums;font-size:0.72rem;font-weight:700;color:${vc};">${_escHtml(vd)} · ${vProb}</span>
                    </div>`;
                }).join('');
            if (voteCards) {
                votesHtml = `
                    <div style="background:rgba(255,255,255,0.025);border:1px solid var(--border-subtle,rgba(255,255,255,0.08));border-radius:10px;padding:12px;">
                        <div style="font-size:0.72rem;font-weight:700;color:#94a3b8;text-transform:uppercase;letter-spacing:0.04em;margin-bottom:8px;">Model Votes Breakdown</div>
                        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:6px;">${voteCards}</div>
                    </div>
                `;
            }
        }

        contentEl.innerHTML = `
            <!-- Provenance & Model Metadata Strip -->
            <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;background:rgba(255,255,255,0.03);border:1px solid var(--border-subtle,rgba(255,255,255,0.08));border-radius:8px;padding:8px 12px;font-size:0.72rem;">
                <span>Source: <b style="color:var(--accent-brand,#22d3ee);font-family:var(--font-num,var(--font-mono));">${_escHtml(sourceText)}</b> · <span style="color:#94a3b8;font-family:var(--font-num,var(--font-mono));">${_escHtml(modelVerText)}</span></span>
                <span>Horizon: <b style="color:#e2e8f0;font-family:var(--font-num,var(--font-mono));">${_escHtml(horizonText)}</b>${calWinDisplay ? ` · Win Prob: <b style="color:var(--bull,#10b981);font-family:var(--font-num,var(--font-mono));font-variant-numeric:tabular-nums;">${calWinDisplay}</b>` : ''}</span>
            </div>

            ${isVetoed ? `<div style="background:rgba(245,158,11,0.12);border:1px solid rgba(245,158,11,0.35);border-radius:8px;padding:10px 12px;font-size:0.76rem;color:#fbbf24;">⚠️ Anomaly Veto Active (${_escHtml(data.anomaly_tier || 'SEVERE_ANOMALY')}): Actionable trade entry suppressed.</div>` : ''}

            <!-- Layer 3: 3-Class Probabilities Card -->
            <div style="background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.08);border-radius:10px;padding:14px;">
                <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
                    <span style="font-size:0.75rem;font-weight:700;color:#94a3b8;text-transform:uppercase;letter-spacing:0.04em;">Layer 3: Probabilistic Forecast (Sum = 100%)</span>
                    <span style="font-size:0.72rem;font-family:var(--font-num,var(--font-mono));font-variant-numeric:tabular-nums;color:#c084fc;font-weight:700;" title="Calibrated Confidence Score via Platt Sigmoid">Confidence: ${data.confidence_score !== null && data.confidence_score !== undefined ? data.confidence_score : '--'}%</span>
                </div>

                <!-- Multi-Class Segmented Bar -->
                <div style="height:12px;border-radius:6px;overflow:hidden;display:flex;background:#1e293b;margin-bottom:10px;">
                    <div style="width:${p.up}%;background:linear-gradient(90deg,#10b981,#34d399);" title="UP: ${p.up}%"></div>
                    <div style="width:${p.sideways}%;background:linear-gradient(90deg,#64748b,#94a3b8);" title="SIDEWAYS: ${p.sideways}%"></div>
                    <div style="width:${p.down}%;background:linear-gradient(90deg,#ef4444,#f87171);" title="DOWN: ${p.down}%"></div>
                </div>

                <!-- Tri-Pill Stats -->
                <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;text-align:center;">
                    <div style="background:rgba(16,185,129,0.08);border:1px solid rgba(16,185,129,0.22);padding:6px;border-radius:6px;">
                        <div style="font-size:0.68rem;color:#34d399;font-weight:600;">UP Probability</div>
                        <div style="font-size:1.15rem;font-weight:800;color:#34d399;font-family:var(--font-num,var(--font-mono));font-variant-numeric:tabular-nums;">${p.up}%</div>
                    </div>
                    <div style="background:rgba(148,163,184,0.08);border:1px solid rgba(148,163,184,0.22);padding:6px;border-radius:6px;">
                        <div style="font-size:0.68rem;color:#94a3b8;font-weight:600;">SIDEWAYS Prob</div>
                        <div style="font-size:1.15rem;font-weight:800;color:#cbd5e1;font-family:var(--font-num,var(--font-mono));font-variant-numeric:tabular-nums;">${p.sideways}%</div>
                    </div>
                    <div style="background:rgba(239,68,68,0.08);border:1px solid rgba(239,68,68,0.22);padding:6px;border-radius:6px;">
                        <div style="font-size:0.68rem;color:#f87171;font-weight:600;">DOWN Probability</div>
                        <div style="font-size:1.15rem;font-weight:800;color:#f87171;font-family:var(--font-num,var(--font-mono));font-variant-numeric:tabular-nums;">${p.down}%</div>
                    </div>
                </div>
            </div>

            <!-- Layer 5: Dynamic Volatility Range & Targets Card -->
            <div style="background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.08);border-radius:10px;padding:14px;">
                <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
                    <span style="font-size:0.75rem;font-weight:700;color:#94a3b8;text-transform:uppercase;letter-spacing:0.04em;">Layer 5: Expected Price Range (${_escHtml(horizonText)})</span>
                    <span style="font-size:0.72rem;color:#38bdf8;font-family:var(--font-num,var(--font-mono));font-variant-numeric:tabular-nums;">Range Width: ±${pl.range_width_pct || '--'}%</span>
                </div>

                <!-- Price Range Bracket Visual -->
                <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;background:rgba(0,0,0,0.3);padding:10px;border-radius:8px;border:1px solid rgba(255,255,255,0.04);margin-bottom:10px;">
                    <div>
                        <div style="font-size:0.68rem;color:#ef4444;text-transform:uppercase;">Lower Range (Floor)</div>
                        <div style="font-size:1.1rem;font-weight:800;color:#fca5a5;font-family:var(--font-num,var(--font-mono));font-variant-numeric:tabular-nums;">₹${Number(pl.lower_range || 0).toFixed(2)}</div>
                    </div>
                    <div style="text-align:center;">
                        <div style="font-size:0.68rem;color:#94a3b8;text-transform:uppercase;">Ref Mark (LTP)</div>
                        <div style="font-size:1.1rem;font-weight:800;color:#f8fafc;font-family:var(--font-num,var(--font-mono));font-variant-numeric:tabular-nums;">₹${Number(pl.reference_price || 0).toFixed(2)}</div>
                    </div>
                    <div style="text-align:right;">
                        <div style="font-size:0.68rem;color:#10b981;text-transform:uppercase;">Upper Range (Cap)</div>
                        <div style="font-size:1.1rem;font-weight:800;color:#86efac;font-family:var(--font-num,var(--font-mono));font-variant-numeric:tabular-nums;">₹${Number(pl.upper_range || 0).toFixed(2)}</div>
                    </div>
                </div>

                <!-- Scenario Targets Grid -->
                <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;font-size:0.75rem;">
                    <div style="background:rgba(16,185,129,0.06);border:1px solid rgba(16,185,129,0.18);padding:8px;border-radius:6px;">
                        <div style="color:var(--text-muted);font-size:0.68rem;">Expected Target</div>
                        <div style="font-size:0.95rem;font-weight:700;color:#34d399;font-family:var(--font-num,var(--font-mono));font-variant-numeric:tabular-nums;">₹${Number(pl.expected_target || 0).toFixed(2)}</div>
                    </div>
                    <div style="background:rgba(239,68,68,0.06);border:1px solid rgba(239,68,68,0.18);padding:8px;border-radius:6px;">
                        <div style="color:var(--text-muted);font-size:0.68rem;">Invalidation / Stop Loss</div>
                        <div style="font-size:0.95rem;font-weight:700;color:#f87171;font-family:var(--font-num,var(--font-mono));font-variant-numeric:tabular-nums;">${pl.stop_loss ? '₹' + Number(pl.stop_loss).toFixed(2) : '—'}</div>
                    </div>
                    <div style="background:rgba(59,130,246,0.06);border:1px solid rgba(59,130,246,0.18);padding:8px;border-radius:6px;">
                        <div style="color:var(--text-muted);font-size:0.68rem;">Risk : Reward Ratio</div>
                        <div style="font-size:0.95rem;font-weight:700;color:#60a5fa;font-family:var(--font-num,var(--font-mono));font-variant-numeric:tabular-nums;">${pl.risk_reward_ratio ? pl.risk_reward_ratio + 'R' : 'Range-Bound'}</div>
                    </div>
                </div>
            </div>

            ${votesHtml}

            <!-- Layer 4: Market Intelligence & Indicators Strip -->
            <div style="background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.08);border-radius:10px;padding:12px;">
                <div style="font-size:0.75rem;font-weight:700;color:#94a3b8;text-transform:uppercase;margin-bottom:8px;">Layer 4: Market Intelligence & Technical Confluence</div>
                <div style="display:flex;flex-wrap:wrap;gap:6px;font-size:0.72rem;">
                    <span style="background:rgba(255,255,255,0.05);padding:3px 8px;border-radius:4px;border:1px solid rgba(255,255,255,0.08);">
                        📊 <b>NIFTY 20d RS:</b> <span style="color:${(mc.nifty_rs_20d || 0) >= 0 ? '#34d399' : '#f87171'};font-weight:700;font-family:var(--font-num,var(--font-mono));">${(mc.nifty_rs_20d || 0) >= 0 ? '+' : ''}${mc.nifty_rs_20d || 0}%</span>
                    </span>
                    <span style="background:rgba(255,255,255,0.05);padding:3px 8px;border-radius:4px;border:1px solid rgba(255,255,255,0.08);">
                        ⚡ <b>India VIX:</b> <span style="color:#fbbf24;font-weight:700;font-family:var(--font-num,var(--font-mono));">${mc.vix_level || '--'}</span> (${_escHtml(mc.vix_regime || 'NORMAL')})
                    </span>
                    <span style="background:rgba(255,255,255,0.05);padding:3px 8px;border-radius:4px;border:1px solid rgba(255,255,255,0.08);">
                        🧭 <b>Supertrend:</b> <span style="color:${mc.supertrend_direction === 'BULLISH' ? '#34d399' : '#f87171'};font-weight:700;">${_escHtml(mc.supertrend_direction || '--')}</span> (<span style="font-family:var(--font-num,var(--font-mono));">₹${mc.supertrend_level || '--'}</span>)
                    </span>
                    <span style="background:rgba(255,255,255,0.05);padding:3px 8px;border-radius:4px;border:1px solid rgba(255,255,255,0.08);">
                        📈 <b>RSI (14):</b> <span style="font-family:var(--font-num,var(--font-mono));">${ind.rsi_14 || '--'}</span>
                    </span>
                    <span style="background:rgba(255,255,255,0.05);padding:3px 8px;border-radius:4px;border:1px solid rgba(255,255,255,0.08);">
                        🌊 <b>ATR (14):</b> <span style="font-family:var(--font-num,var(--font-mono));">₹${ind.atr_14 || '--'}</span>
                    </span>
                    <span style="background:rgba(255,255,255,0.05);padding:3px 8px;border-radius:4px;border:1px solid rgba(255,255,255,0.08);">
                        🎯 <b>Volume POC:</b> <span style="font-family:var(--font-num,var(--font-mono));">₹${(mc.volume_profile && mc.volume_profile.poc) || '--'}</span>
                    </span>
                    <span style="background:rgba(255,255,255,0.05);padding:3px 8px;border-radius:4px;border:1px solid rgba(255,255,255,0.08);">
                        🎯 <b>Brier Score:</b> <span style="color:var(--accent-brand,#38bdf8);font-family:var(--font-num,var(--font-mono));font-variant-numeric:tabular-nums;">${brierDisplay}</span>
                    </span>
                    <span style="background:rgba(255,255,255,0.05);padding:3px 8px;border-radius:4px;border:1px solid rgba(255,255,255,0.08);">
                        ✅ <b>Accuracy:</b> <span style="color:#34d399;font-family:var(--font-num,var(--font-mono));font-variant-numeric:tabular-nums;">${accDisplay}</span> (n=${sampleCount})
                    </span>
                </div>
            </div>

            <!-- Layer 6: Deterministic Plain-Language Rationale -->
            <div style="background:rgba(34,211,238,0.06);border-left:3px solid var(--accent-brand,#22d3ee);border-radius:6px;padding:10px 12px;font-size:0.75rem;color:#cbd5e1;line-height:1.45;">
                <div style="font-weight:700;color:var(--accent-brand,#22d3ee);margin-bottom:3px;font-size:0.72rem;text-transform:uppercase;">Layer 6 Synthesis & Rationale:</div>
                ${_escHtml(data.rationale || '')}
            </div>

            <!-- Timestamp & Validation Footer -->
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;font-size:0.68rem;color:#64748b;margin-top:2px;font-family:var(--font-num,var(--font-mono));">
                <span>As of: ${_escHtml(data.as_of || '--')}</span>
                <span>Walk-Forward Embargo: ${embargoBars} Bars (Zero Leakage · n=${sampleCount})</span>
                <button onclick="openAiPredictionModal('${_escHtml(cleanSym)}', true)" style="background:rgba(34,211,238,0.12);border:1px solid rgba(34,211,238,0.35);color:var(--accent-brand,#22d3ee);padding:2px 8px;border-radius:4px;cursor:pointer;font-size:0.68rem;font-family:var(--font-sans,sans-serif);font-weight:600;" title="Bypass cache and run fresh prediction">🔄 Refresh</button>
            </div>
        `;

    } catch (err) {
        const isTimeout = err && err.name === 'TimeoutError';
        const errTitle = isTimeout ? 'Prediction Timed Out' : 'Prediction Fetch Error';
        const errBody = isTimeout
            ? 'The prediction engine did not finish in 55s. Cold computes on the free tier can exceed the edge timeout; retry once — a warm cache answers in under a second.'
            : (err && err.message ? err.message : 'Unknown error');
        contentEl.innerHTML = `
            <div style="background:rgba(239,68,68,0.1);border:1px solid rgba(239,68,68,0.3);border-radius:8px;padding:16px;text-align:center;">
                <div style="color:#f87171;font-weight:700;font-size:0.95rem;">${_escHtml(errTitle)}</div>
                <div style="color:#cbd5e1;font-size:0.8rem;margin-top:6px;">${_escHtml(errBody)}</div>
                <button onclick="openAiPredictionModal('${cleanSym}')" style="margin-top:12px;background:rgba(59,130,246,0.2);border:1px solid #3b82f6;color:#60a5fa;padding:6px 14px;border-radius:4px;cursor:pointer;font-size:0.75rem;">
                    🔄 Retry Prediction
                </button>
            </div>
        `;
    }
}

// ── F&O Derivatives Intelligence Tab Loader ─────────────────────────
let _fnoOverviewCache = null;
let _fnoSelectedSymbol = "NIFTY 50";
let _fnoUnderlyingsLoaded = false;

async function populateFnoUnderlyingsDropdown() {
    const selectEl = document.getElementById("fnoUnderlyingSelect");
    if (!selectEl || _fnoUnderlyingsLoaded) return;
    try {
        const res = await fetchSafeJSON(`${API}/api/fno/underlyings`, {}, 10000);
        const items = res && res.ok && Array.isArray(res.data?.underlyings) ? res.data.underlyings : [];
        if (items.length > 0) {
            const current = _fnoSelectedSymbol || selectEl.value || "NIFTY 50";
            selectEl.innerHTML = items.map(sym => `<option value="${_escHtml(sym)}">${_escHtml(sym)}</option>`).join("");
            if (items.includes(current)) selectEl.value = current;
            _fnoUnderlyingsLoaded = true;
        }
    } catch (_) {}
}

async function loadFnoAnalyticsTab(symbolOverride = null) {
    if (symbolOverride) {
        _fnoSelectedSymbol = symbolOverride;
    }
    await populateFnoUnderlyingsDropdown();
    const selectEl = document.getElementById("fnoUnderlyingSelect");
    if (selectEl && !selectEl._hasChangeListener) {
        selectEl.value = _fnoSelectedSymbol;
        selectEl.addEventListener("change", (e) => {
            _fnoSelectedSymbol = e.target.value;
            loadFnoSymbolDetail(_fnoSelectedSymbol);
        });
        selectEl._hasChangeListener = true;
    }

    const refreshBtn = document.getElementById("fnoRefreshBtn");
    if (refreshBtn && !refreshBtn._hasClickListener) {
        refreshBtn.addEventListener("click", () => {
            _fnoOverviewCache = null;
            loadFnoAnalyticsTab(_fnoSelectedSymbol);
        });
        refreshBtn._hasClickListener = true;
    }

    const cleanSym = (_fnoSelectedSymbol || "NIFTY 50").trim().toUpperCase();
    // Instant paint from cached overview row if available while fresh requests run in parallel
    if (_fnoOverviewCache && _fnoOverviewCache.data && _fnoOverviewCache.data[cleanSym]) {
        renderFnoSymbolKPIs(_fnoOverviewCache.data[cleanSym]);
    }

    const overviewPromise = fetchSafeJSON(`${API}/api/fno/overview?universe=all&limit=24`, {}, 20000);
    const detailPromise = loadFnoSymbolDetail(cleanSym);

    try {
        const res = await overviewPromise;
        if (res && res.ok && res.data) {
            const data = res.data;
            _fnoOverviewCache = data;
            renderFnoOverviewTable(data);
            const asOfEl = document.getElementById("fnoOverviewAsOf");
            if (asOfEl && data.as_of) {
                asOfEl.textContent = `As of: ${new Date(data.as_of).toLocaleTimeString()} · ${data.count || 0} Underlyings`;
            }
            // Populate KPI cards right away from overview row instead of waiting on a second round-trip
            if (data.data && data.data[cleanSym]) {
                renderFnoSymbolKPIs(data.data[cleanSym]);
            }
        }
    } catch (err) {
        console.warn("[FNO] Overview fetch failed:", err);
    }

    await detailPromise;
}

async function loadFnoSymbolDetail(symbol) {
    const cleanSym = (symbol || "NIFTY 50").trim().toUpperCase();
    const corridorSymEl = document.getElementById("fnoCorridorSymbol");
    if (corridorSymEl) corridorSymEl.textContent = cleanSym;

    const selectEl = document.getElementById("fnoUnderlyingSelect");
    if (selectEl) selectEl.value = cleanSym;

    try {
        const res = await fetchSafeJSON(`${API}/api/fno/symbol/${encodeURIComponent(cleanSym)}`, {}, 20000);
        if (res && res.ok && res.data) {
            renderFnoSymbolKPIs(res.data);
        } else {
            throw new Error(res ? res.error : 'offline');
        }
    } catch (err) {
        console.warn(`[FNO] Detail fetch failed for ${cleanSym}:`, err);
        // Fall back to overview cache row if present
        if (_fnoOverviewCache && _fnoOverviewCache.data && _fnoOverviewCache.data[cleanSym]) {
            renderFnoSymbolKPIs(_fnoOverviewCache.data[cleanSym]);
        }
    }
}

function renderFnoSymbolKPIs(d) {
    if (!d) return;

    const isLive = d.envelope_source === "BOX_C_STREAM" || d.envelope_source === "SHOONYA_OPTIONS_CHAIN";
    const isCached = d.envelope_source === "BOX_C_CACHED" || d.envelope_source === "BOX_C_STALE";
    const isModel = d.envelope_source === "BOX_C_MODEL";

    // Header telemetry pill (honest live OI vs fallback provenance)
    const feedPill = document.getElementById("fnoFeedPill");
    const feedDot = document.getElementById("fnoFeedDot");
    const feedText = document.getElementById("fnoFeedStatusText");
    if (feedPill && feedText) {
        feedPill.classList.toggle("live", isLive);
        if (feedDot) {
            feedDot.classList.toggle("live", isLive);
            feedDot.style.background = isLive ? "#10b981" : (isCached ? "#38bdf8" : "#f59e0b");
        }
        feedText.textContent = isLive
            ? "Box C Derivatives: Live OI"
            : (isCached
                ? "Box C: Cached Last OI"
                : "ATR Estimated · No Live OI Feed");
    }

    // Source badge
    const srcBadge = document.getElementById("fnoEnvelopeSourceBadge");
    if (srcBadge) {
        const label = isLive
            ? "BOX_C_STREAM (Live Institutional)"
            : (isCached
                ? "BOX_C_CACHED (Last Valid OI)"
                : (isModel ? "BOX_C_MODEL (Volatility Corridor)" : "ATR_FALLBACK (No Live OI Feed)"));
        srcBadge.textContent = label;
        srcBadge.style.color = isLive ? "#0284c7" : (isCached ? "#38bdf8" : (isModel ? "#818cf8" : "#f59e0b"));
        srcBadge.style.borderColor = isLive ? "rgba(14,165,233,0.3)" : (isCached ? "rgba(56,189,248,0.3)" : (isModel ? "rgba(99,102,241,0.3)" : "rgba(245,158,11,0.3)"));
    }

    // 1. PCR
    const pcrValEl = document.getElementById("fnoPcrVal");
    const pcrSubEl = document.getElementById("fnoPcrSub");
    if (pcrValEl) {
        if (d.pcr_oi !== null && d.pcr_oi !== undefined && Number(d.pcr_oi) > 0) {
            const pcrNum = Number(d.pcr_oi);
            pcrValEl.textContent = pcrNum.toFixed(2);
            if (pcrNum >= 1.05) {
                pcrValEl.style.color = "#10b981";
                if (pcrSubEl) pcrSubEl.textContent = `BULLISH BIAS (Put Writing Base) · Vol PCR: ${d.pcr_volume != null && Number(d.pcr_volume) > 0 ? Number(d.pcr_volume).toFixed(2) : '--'}`;
            } else if (pcrNum <= 0.8) {
                pcrValEl.style.color = "#ef4444";
                if (pcrSubEl) pcrSubEl.textContent = `BEARISH BIAS (Call Overhead) · Vol PCR: ${d.pcr_volume != null && Number(d.pcr_volume) > 0 ? Number(d.pcr_volume).toFixed(2) : '--'}`;
            } else {
                pcrValEl.style.color = "#fbbf24";
                if (pcrSubEl) pcrSubEl.textContent = `NEUTRAL BALANCED · Vol PCR: ${d.pcr_volume != null && Number(d.pcr_volume) > 0 ? Number(d.pcr_volume).toFixed(2) : '--'}`;
            }
        } else {
            pcrValEl.textContent = "--";
            pcrValEl.style.color = "var(--text-3, #94a3b8)";
            if (pcrSubEl) {
                pcrSubEl.textContent = d.feed_reason || "Live OI unavailable (Off-Hours / Box C Shoonya Static-IP offline)";
            }
        }
    }

    // 2. Implied Move
    const moveEl = document.getElementById("fnoImpliedMoveVal");
    const straddleSubEl = document.getElementById("fnoStraddleSub");
    if (moveEl) {
        const m1 = d.implied_move_1d_pct != null ? `±${Number(d.implied_move_1d_pct).toFixed(2)}% (1D)` : '--';
        const m5 = d.implied_move_5d_pct != null ? `±${Number(d.implied_move_5d_pct).toFixed(2)}% (5D)` : '--';
        moveEl.textContent = `${m1} · ${m5}`;
    }
    const spot = Number(d.spot_price || 0);
    if (straddleSubEl) {
        const strPrice = d.straddle_price != null && Number(d.straddle_price) > 0 ? `₹${Number(d.straddle_price).toFixed(1)}` : '--';
        const iv = d.straddle_iv != null ? `${(Number(d.straddle_iv) * 100).toFixed(1)}%` : '--';
        straddleSubEl.textContent = `ATM Straddle: ${strPrice} · Black-76 IV: ${iv}`;
    }

    // 3. Walls
    const wallsValEl = document.getElementById("fnoWallsVal");
    const wallsSubEl = document.getElementById("fnoWallsSub");
    if (wallsValEl) {
        if (d.pe_wall != null && d.ce_wall != null) {
            const peStr = `₹${Number(d.pe_wall).toLocaleString('en-IN')}`;
            const ceStr = `₹${Number(d.ce_wall).toLocaleString('en-IN')}`;
            wallsValEl.textContent = `PE: ${peStr} | CE: ${ceStr}`;
            if (wallsSubEl) wallsSubEl.textContent = "Institutional Option Walls (Max Put / Call OI)";
        } else if (spot > 0 && d.implied_move_5d_pct) {
            const m5Val = spot * (Number(d.implied_move_5d_pct) / 100);
            const estCe = Math.round(spot + m5Val);
            const estPe = Math.round(spot - m5Val);
            wallsValEl.textContent = `PE: ~₹${estPe.toLocaleString('en-IN')} | CE: ~₹${estCe.toLocaleString('en-IN')}`;
            if (wallsSubEl) wallsSubEl.textContent = "Estimated Reachability Corridor (5-Day Horizon)";
        } else {
            wallsValEl.textContent = "PE: -- | CE: --";
            if (wallsSubEl) wallsSubEl.textContent = "Awaiting derivatives feed";
        }
    }

    // 4. Max Pain
    const maxPainEl = document.getElementById("fnoMaxPainVal");
    const maxPainSubEl = document.getElementById("fnoMaxPainSub");
    if (maxPainEl) {
        if (d.max_pain != null) {
            maxPainEl.textContent = `₹${Number(d.max_pain).toLocaleString('en-IN')}`;
        } else if (d.atm_strike != null) {
            maxPainEl.textContent = `₹${Number(d.atm_strike).toLocaleString('en-IN')}`;
        } else if (spot > 0) {
            maxPainEl.textContent = `₹${Math.round(spot).toLocaleString('en-IN')}`;
        } else {
            maxPainEl.textContent = "--";
        }
    }
    if (maxPainSubEl) {
        const dte = d.days_to_expiry != null ? `${Number(d.days_to_expiry).toFixed(0)} Days to Expiry` : 'Weekly Expiry';
        maxPainSubEl.textContent = `${dte} · Expiry Magnet Strike`;
    }

    // 5. Strike Ladder Corridor Visualizer
    let pe = d.pe_wall != null ? Number(d.pe_wall) : null;
    let ce = d.ce_wall != null ? Number(d.ce_wall) : null;
    let isEst = false;
    if (pe === null && ce === null && spot > 0 && d.implied_move_5d_pct) {
        const m5Val = spot * (Number(d.implied_move_5d_pct) / 100);
        ce = Math.round(spot + m5Val);
        pe = Math.round(spot - m5Val);
        isEst = true;
    }

    const ladderSpotVal = document.getElementById("fnoLadderSpotVal");
    const ladderStraddleVal = document.getElementById("fnoLadderStraddleVal");
    if (ladderSpotVal) ladderSpotVal.textContent = spot > 0 ? `₹${spot.toLocaleString('en-IN', {minimumFractionDigits: 1, maximumFractionDigits: 2})}` : '₹--';
    if (ladderStraddleVal) {
        const atm = d.atm_strike != null ? `₹${Number(d.atm_strike).toLocaleString('en-IN')}` : (spot > 0 ? `₹${Math.round(spot).toLocaleString('en-IN')}` : '₹--');
        const str = d.straddle_price != null && Number(d.straddle_price) > 0 ? `₹${Number(d.straddle_price).toFixed(1)}` : '₹--';
        ladderStraddleVal.textContent = `ATM Strike: ${atm} · Straddle: ${str}`;
    }

    const ladderPeVal = document.getElementById("fnoLadderPeVal");
    const ladderPeDist = document.getElementById("fnoLadderPeDist");
    if (ladderPeVal) ladderPeVal.textContent = pe ? `₹${pe.toLocaleString('en-IN')}` : '₹--';
    if (ladderPeDist) {
        if (pe && spot > 0) {
            const dist = ((spot - pe) / spot) * 100;
            ladderPeDist.textContent = `+${dist.toFixed(2)}% buffer above Support${isEst ? ' (5D Est)' : ''}`;
        } else {
            ladderPeDist.textContent = "--";
        }
    }

    const ladderCeVal = document.getElementById("fnoLadderCeVal");
    const ladderCeDist = document.getElementById("fnoLadderCeDist");
    if (ladderCeVal) ladderCeVal.textContent = ce ? `₹${ce.toLocaleString('en-IN')}` : '₹--';
    if (ladderCeDist) {
        if (ce && spot > 0) {
            const dist = ((ce - spot) / spot) * 100;
            ladderCeDist.textContent = `${dist.toFixed(2)}% buffer below Resistance${isEst ? ' (5D Est)' : ''}`;
        } else {
            ladderCeDist.textContent = "--";
        }
    }
}

function renderFnoOverviewTable(data) {
    const tbody = document.getElementById("fnoOverviewTableBody");
    if (!tbody || !data || !data.data) return;

    const underlyings = Object.keys(data.data);
    if (underlyings.length === 0) {
        tbody.innerHTML = `<tr><td colspan="9" style="padding:1.5rem;text-align:center;color:var(--text-muted);">No derivative underlyings returned.</td></tr>`;
        return;
    }

    tbody.innerHTML = underlyings.map(sym => {
        const row = data.data[sym];
        const spotNum = Number(row.spot_price || 0);
        const spot = spotNum > 0 ? `₹${spotNum.toLocaleString('en-IN', {minimumFractionDigits: 1, maximumFractionDigits: 2})}` : '--';
        
        let pcrBadge = '<span style="color:#94a3b8;font-size:0.75rem" title="Unavailable">--</span>';
        if (row.pcr_oi != null) {
            const p = Number(row.pcr_oi);
            const color = p >= 1.05 ? '#10b981' : (p <= 0.8 ? '#ef4444' : '#fbbf24');
            pcrBadge = `<span style="font-weight:700;color:${color}">${p.toFixed(2)}</span>`;
        }

        let peWall = '<span style="color:#64748b">--</span>';
        let ceWall = '<span style="color:#64748b">--</span>';
        if (row.pe_wall) {
            peWall = `<span style="color:#10b981;font-weight:600">₹${Number(row.pe_wall).toLocaleString('en-IN')}</span>`;
        } else if (spotNum > 0 && row.implied_move_5d_pct) {
            const estPe = Math.round(spotNum * (1 - Number(row.implied_move_5d_pct) / 100));
            peWall = `<span style="color:#10b981;font-size:0.75rem" title="5-Day Estimated Reachability Floor">~₹${estPe.toLocaleString('en-IN')}</span>`;
        }
        if (row.ce_wall) {
            ceWall = `<span style="color:#ef4444;font-weight:600">₹${Number(row.ce_wall).toLocaleString('en-IN')}</span>`;
        } else if (spotNum > 0 && row.implied_move_5d_pct) {
            const estCe = Math.round(spotNum * (1 + Number(row.implied_move_5d_pct) / 100));
            ceWall = `<span style="color:#ef4444;font-size:0.75rem" title="5-Day Estimated Reachability Ceiling">~₹${estCe.toLocaleString('en-IN')}</span>`;
        }

        const straddle = row.straddle_price ? `₹${Number(row.straddle_price).toFixed(1)}` : '--';
        
        const m1 = row.implied_move_1d_pct != null ? `±${Number(row.implied_move_1d_pct).toFixed(1)}%` : '--';
        const m5 = row.implied_move_5d_pct != null ? `±${Number(row.implied_move_5d_pct).toFixed(1)}%` : '--';
        const moves = `${m1} / ${m5}`;

        let maxPain = '--';
        if (row.max_pain) {
            maxPain = `₹${Number(row.max_pain).toLocaleString('en-IN')}`;
        } else if (row.atm_strike) {
            maxPain = `<span style="color:#94a3b8;font-size:0.75rem" title="ATM Magnet Level">₹${Number(row.atm_strike).toLocaleString('en-IN')}</span>`;
        }
        const isLive = row.envelope_source === 'BOX_C_STREAM' || row.envelope_source === 'SHOONYA_OPTIONS_CHAIN';
        const isCached = row.envelope_source === 'BOX_C_CACHED' || row.envelope_source === 'BOX_C_STALE';
        const isModel = row.envelope_source === 'BOX_C_MODEL';
        const src = isLive ?
            `<span style="color:#0284c7;background:rgba(14,165,233,0.1);padding:2px 6px;border-radius:4px;font-size:0.7rem;font-weight:600">BOX_C_STREAM</span>` :
            (isCached ?
                `<span style="color:#38bdf8;background:rgba(56,189,248,0.1);padding:2px 6px;border-radius:4px;font-size:0.7rem;font-weight:600">${_escHtml(row.envelope_source)}</span>` :
                (isModel ?
                    `<span style="color:#818cf8;background:rgba(99,102,241,0.1);padding:2px 6px;border-radius:4px;font-size:0.7rem;font-weight:600">BOX_C_MODEL</span>` :
                    `<span style="color:#f59e0b;background:rgba(245,158,11,0.1);padding:2px 6px;border-radius:4px;font-size:0.7rem;font-weight:600">ATR_FALLBACK</span>`
                )
            );

        return `
            <tr style="border-bottom: 1px solid var(--border-color); cursor: pointer;" onclick="loadFnoAnalyticsTab('${_escHtml(sym)}')">
                <td style="padding: 0.65rem 0.75rem; font-weight: 700; color: var(--text-primary);">${_escHtml(sym)}</td>
                <td style="padding: 0.65rem 0.75rem; font-family: var(--font-mono);">${spot}</td>
                <td style="padding: 0.65rem 0.75rem;">${pcrBadge}</td>
                <td style="padding: 0.65rem 0.75rem; font-family: var(--font-mono);">${peWall}</td>
                <td style="padding: 0.65rem 0.75rem; font-family: var(--font-mono);">${ceWall}</td>
                <td style="padding: 0.65rem 0.75rem; font-family: var(--font-mono);">${straddle}</td>
                <td style="padding: 0.65rem 0.75rem; font-family: var(--font-mono); color: #38bdf8;">${moves}</td>
                <td style="padding: 0.65rem 0.75rem; font-family: var(--font-mono); color: #f59e0b;">${maxPain}</td>
                <td style="padding: 0.65rem 0.75rem;">${src}</td>
            </tr>
        `;
    }).join("");
}

