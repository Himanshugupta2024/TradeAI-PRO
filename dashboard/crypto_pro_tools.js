/* TradeAI PRO — Delta-Style Paper Execution & Interactive Position R:R Tools
 * Strictly paper-trading only. Zero live broker execution.
 * Uses dashboard/tokens.css Obsidian Quant Terminal variables exclusively.
 */
(function (root) {
  'use strict';

  function _num(v, fallback = 0) {
    const n = Number(v);
    return Number.isFinite(n) ? n : fallback;
  }

  function _roundPx(v, refPx) {
    const n = _num(v, 0);
    const ref = Math.abs(_num(refPx, n));
    if (ref <= 0) return Number(n.toFixed(2));
    if (ref < 0.001) return Number(n.toFixed(8));
    if (ref < 0.1) return Number(n.toFixed(5));
    if (ref < 10) return Number(n.toFixed(4));
    return Number(n.toFixed(2));
  }

  function _fmtPx(v) {
    if (v == null || !Number.isFinite(Number(v))) return '—';
    const n = Math.abs(Number(v));
    const d = n < 0.001 ? 8 : (n < 0.1 ? 5 : (n < 10 ? 4 : 2));
    return Number(v).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
  }

  function _fmtInr(v) {
    if (v == null || !Number.isFinite(Number(v))) return '—';
    return '₹' + Number(v).toLocaleString('en-IN', { maximumFractionDigits: 2 });
  }

  function _esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function _makeId() {
    return 'pos_' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36).slice(-4);
  }

  function makeDrawingId(type) {
    const p = String(type || 'drw').replace(/[^a-z0-9]/gi, '').slice(0, 6).toLowerCase() || 'drw';
    return p + '_' + Math.random().toString(36).slice(2, 9) + Date.now().toString(36).slice(-4);
  }

  function ensureDrawingIds(drawings) {
    if (!Array.isArray(drawings)) return { list: [], changed: false };
    let changed = false;
    const seen = new Set();
    const list = drawings.map((d) => {
      if (!d || typeof d !== 'object') return d;
      if (d.id && typeof d.id === 'string' && !seen.has(d.id)) {
        seen.add(d.id);
        return d;
      }
      changed = true;
      const nid = makeDrawingId(d.type);
      seen.add(nid);
      return Object.assign({}, d, { id: nid });
    });
    return { list, changed };
  }

  function getHandleCursor(handle) {
    switch (handle) {
      case 'sl':
      case 'tp':
      case 'entry':
      case 'n':
      case 's':
      case 'hline':
        return 'ns-resize';
      case 'left':
      case 'right':
      case 'w':
      case 'e':
      case 'vline':
        return 'ew-resize';
      case 'nw':
      case 'se':
        return 'nwse-resize';
      case 'ne':
      case 'sw':
        return 'nesw-resize';
      case 'p1':
      case 'p2':
        return 'crosshair';
      case 'move':
        return 'move';
      default:
        return 'grab';
    }
  }

  function _distToSegment(px, py, x1, y1, x2, y2) {
    const dx = x2 - x1;
    const dy = y2 - y1;
    const lenSq = dx * dx + dy * dy;
    if (lenSq <= 1e-6) return Math.hypot(px - x1, py - y1);
    const t = Math.max(0, Math.min(1, ((px - x1) * dx + (py - y1) * dy) / lenSq));
    return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
  }

  function _isPosType(t) {
    return t === 'longpos' || t === 'shortpos';
  }

  const FIB_LEVELS = [0, 0.236, 0.382, 0.5, 0.618, 0.786, 1];

  function hitTestDrawing(drawings, mx, my, xForTime, priceY, tol = 7, measureTextWidth = null) {
    if (!Array.isArray(drawings)) return null;
    const hTol = Math.max(tol, 8);
    for (let i = drawings.length - 1; i >= 0; i--) {
      const d = drawings[i];
      if (!d || typeof d !== 'object') continue;
      const locked = Boolean(d.locked);
      const t = d.type;

      if (_isPosType(t)) {
        const x1 = xForTime(d.t1);
        const x2 = Math.max(x1 + 36, xForTime(d.t2));
        const yE = priceY(d.entry);
        const yS = priceY(d.sl);
        const yT = priceY(d.tp);
        const yMin = Math.min(yE, yS, yT);
        const yMax = Math.max(yE, yS, yT);
        if (mx >= x2 - tol && mx <= x2 + tol && my >= yMin - tol && my <= yMax + tol) {
          return { index: i, id: d.id, type: t, handle: 'right', locked };
        }
        if (mx >= x1 - tol && mx <= x1 + tol && my >= yMin - tol && my <= yMax + tol) {
          return { index: i, id: d.id, type: t, handle: 'left', locked };
        }
        if (mx >= x1 - 4 && mx <= x2 + 4) {
          if (Math.abs(my - yS) <= tol) return { index: i, id: d.id, type: t, handle: 'sl', locked };
          if (Math.abs(my - yT) <= tol) return { index: i, id: d.id, type: t, handle: 'tp', locked };
          if (Math.abs(my - yE) <= tol) return { index: i, id: d.id, type: t, handle: 'entry', locked };
          if (my >= yMin && my <= yMax) return { index: i, id: d.id, type: t, handle: 'move', locked };
        }
        continue;
      }

      if (t === 'hline') {
        const y = priceY(d.p1);
        if (Number.isFinite(y) && Math.abs(my - y) <= tol) {
          return { index: i, id: d.id, type: t, handle: 'hline', locked };
        }
      } else if (t === 'vline') {
        const x = xForTime(d.t1);
        if (Number.isFinite(x) && Math.abs(mx - x) <= tol) {
          return { index: i, id: d.id, type: t, handle: 'vline', locked };
        }
      } else if (t === 'text') {
        const x = xForTime(d.t1);
        const y = priceY(d.p1);
        const txt = String(d.text || 'Note');
        const tw = typeof measureTextWidth === 'function' ? measureTextWidth(txt) : Math.max(36, txt.length * 6.4);
        if (mx >= x - 6 && mx <= x + tw + 6 && my >= y - 14 && my <= y + 6) {
          return { index: i, id: d.id, type: t, handle: 'move', locked };
        }
      } else if (t === 'trendline') {
        const x1 = xForTime(d.t1), y1 = priceY(d.p1);
        const x2 = xForTime(d.t2), y2 = priceY(d.p2);
        if (Math.hypot(mx - x1, my - y1) <= hTol) return { index: i, id: d.id, type: t, handle: 'p1', locked };
        if (Math.hypot(mx - x2, my - y2) <= hTol) return { index: i, id: d.id, type: t, handle: 'p2', locked };
        if (_distToSegment(mx, my, x1, y1, x2, y2) <= tol) return { index: i, id: d.id, type: t, handle: 'move', locked };
      } else if (t === 'rect' || t === 'measure') {
        const x1 = xForTime(d.t1), y1 = priceY(d.p1);
        const x2 = xForTime(d.t2), y2 = priceY(d.p2);
        if (t === 'measure') {
          if (Math.hypot(mx - x1, my - y1) <= hTol) return { index: i, id: d.id, type: t, handle: 'p1', locked };
          if (Math.hypot(mx - x2, my - y2) <= hTol) return { index: i, id: d.id, type: t, handle: 'p2', locked };
        } else {
          const minX = Math.min(x1, x2), maxX = Math.max(x1, x2);
          const minY = Math.min(y1, y2), maxY = Math.max(y1, y2);
          if (Math.hypot(mx - minX, my - minY) <= hTol) return { index: i, id: d.id, type: t, handle: 'nw', locked };
          if (Math.hypot(mx - maxX, my - minY) <= hTol) return { index: i, id: d.id, type: t, handle: 'ne', locked };
          if (Math.hypot(mx - minX, my - maxY) <= hTol) return { index: i, id: d.id, type: t, handle: 'sw', locked };
          if (Math.hypot(mx - maxX, my - maxY) <= hTol) return { index: i, id: d.id, type: t, handle: 'se', locked };
          if (mx >= minX && mx <= maxX && Math.abs(my - minY) <= tol) return { index: i, id: d.id, type: t, handle: 'n', locked };
          if (mx >= minX && mx <= maxX && Math.abs(my - maxY) <= tol) return { index: i, id: d.id, type: t, handle: 's', locked };
          if (my >= minY && my <= maxY && Math.abs(mx - minX) <= tol) return { index: i, id: d.id, type: t, handle: 'w', locked };
          if (my >= minY && my <= maxY && Math.abs(mx - maxX) <= tol) return { index: i, id: d.id, type: t, handle: 'e', locked };
        }
        const minX = Math.min(x1, x2), maxX = Math.max(x1, x2);
        const minY = Math.min(y1, y2), maxY = Math.max(y1, y2);
        if (mx >= minX - 3 && mx <= maxX + 3 && my >= minY - 3 && my <= maxY + 3) {
          return { index: i, id: d.id, type: t, handle: 'move', locked };
        }
      } else if (t === 'fib') {
        const x1 = xForTime(d.t1);
        const x2 = Math.max(x1 + 30, xForTime(d.t2));
        const y1 = priceY(d.p1);
        const y2 = priceY(d.p2);
        if (Math.hypot(mx - x1, my - y1) <= hTol) return { index: i, id: d.id, type: t, handle: 'p1', locked };
        if (Math.hypot(mx - x2, my - y2) <= hTol) return { index: i, id: d.id, type: t, handle: 'p2', locked };
        if (mx >= x1 - 4 && mx <= x2 + 4) {
          for (let k = 0; k < FIB_LEVELS.length; k++) {
            const yf = priceY(d.p1 + (d.p2 - d.p1) * FIB_LEVELS[k]);
            if (Math.abs(my - yf) <= tol) {
              return { index: i, id: d.id, type: t, handle: 'move', locked };
            }
          }
        }
      }
    }
    return null;
  }

  function _shiftRectCorner(orig, handle, nextPrice, nextTime) {
    const out = Object.assign({}, orig);
    const leftKey = _num(orig.t1) <= _num(orig.t2) ? 't1' : 't2';
    const rightKey = leftKey === 't1' ? 't2' : 't1';
    const hiKey = _num(orig.p1) >= _num(orig.p2) ? 'p1' : 'p2';
    const loKey = hiKey === 'p1' ? 'p2' : 'p1';
    const ref = Math.max(1e-8, Math.abs(_num(orig.p1, 1)));
    const pOk = nextPrice != null && Number.isFinite(Number(nextPrice)) && Number(nextPrice) > 0;
    const tOk = nextTime != null && Number.isFinite(Number(nextTime));
    if (handle.includes('n') && pOk) out[hiKey] = _roundPx(nextPrice, ref);
    if (handle.includes('s') && pOk) out[loKey] = _roundPx(nextPrice, ref);
    if (handle.includes('w') && tOk) out[leftKey] = Number(nextTime);
    if (handle.includes('e') && tOk) out[rightKey] = Number(nextTime);
    return out;
  }

  function dragDrawingHandle(drawing, handle, nextPrice, nextTime, origDrawing, opts) {
    if (!drawing) return drawing;
    const orig = origDrawing || drawing;
    if (orig.locked) return Object.assign({}, orig);
    const t = orig.type;
    if (_isPosType(t)) {
      return dragPosHandle(orig, handle, nextPrice, nextTime, orig, opts);
    }
    const out = Object.assign({}, orig);
    const pOk = nextPrice != null && Number.isFinite(Number(nextPrice)) && Number(nextPrice) > 0;
    const tOk = nextTime != null && Number.isFinite(Number(nextTime));
    const ref = Math.max(1e-8, Math.abs(_num(orig.p1, 1)));
    const minGap = Math.max(ref * 0.0001, 1e-8);
    const startP = (opts && Number.isFinite(Number(opts.startPrice))) ? Number(opts.startPrice) : _num(orig.p1, 0);
    const startT = (opts && Number.isFinite(Number(opts.startTime))) ? Number(opts.startTime) : _num(orig.t1, 0);

    if (t === 'hline') {
      if (pOk) out.p1 = _roundPx(Math.max(minGap, Number(nextPrice)), ref);
      return out;
    }
    if (t === 'vline') {
      if (tOk) out.t1 = Number(nextTime);
      return out;
    }
    if (t === 'text') {
      if (pOk) out.p1 = _roundPx(Math.max(minGap, Number(nextPrice)), ref);
      if (tOk) out.t1 = Number(nextTime);
      return out;
    }
    if (t === 'rect' && ['nw', 'ne', 'sw', 'se', 'n', 's', 'w', 'e'].includes(handle)) {
      return _shiftRectCorner(orig, handle, nextPrice, nextTime);
    }
    if (handle === 'p1') {
      if (pOk) out.p1 = _roundPx(Math.max(minGap, Number(nextPrice)), ref);
      if (tOk) out.t1 = Number(nextTime);
      return out;
    }
    if (handle === 'p2') {
      if (pOk) out.p2 = _roundPx(Math.max(minGap, Number(nextPrice)), ref);
      if (tOk) out.t2 = Number(nextTime);
      return out;
    }
    if (handle === 'move') {
      if (pOk) {
        const dy = Number(nextPrice) - startP;
        const minP = Math.min(_num(orig.p1, 0), _num(orig.p2, orig.p1));
        const clampedDy = (minP + dy <= minGap) ? (minGap - minP) : dy;
        out.p1 = _roundPx(_num(orig.p1) + clampedDy, ref);
        if (orig.p2 != null) out.p2 = _roundPx(_num(orig.p2) + clampedDy, ref);
      }
      if (tOk) {
        const dt = Number(nextTime) - startT;
        out.t1 = _num(orig.t1) + dt;
        if (orig.t2 != null) out.t2 = _num(orig.t2) + dt;
      }
      return out;
    }
    return out;
  }

  function nudgeDrawingPrice(drawing, deltaPrice) {
    if (!drawing || drawing.locked || !Number.isFinite(Number(deltaPrice)) || Number(deltaPrice) === 0) return drawing;
    const d = Number(deltaPrice);
    const out = Object.assign({}, drawing);
    if (out.type === 'vline') return out;
    if (_isPosType(out.type)) {
      const ref = Math.max(1e-8, _num(out.entry, 1));
      const minGap = Math.max(ref * 0.0005, 1e-7);
      const minP = Math.min(_num(out.entry), _num(out.sl), _num(out.tp));
      const cd = (minP + d <= minGap) ? (minGap - minP) : d;
      out.entry = _roundPx(_num(out.entry) + cd, ref);
      out.sl = _roundPx(_num(out.sl) + cd, ref);
      out.tp = _roundPx(_num(out.tp) + cd, ref);
      out.p1 = out.entry;
      return out;
    }
    const ref = Math.max(1e-8, Math.abs(_num(out.p1, 1)));
    const minGap = Math.max(ref * 0.0001, 1e-8);
    const minP = out.p2 != null ? Math.min(_num(out.p1), _num(out.p2)) : _num(out.p1);
    const cd = (minP + d <= minGap) ? (minGap - minP) : d;
    out.p1 = _roundPx(_num(out.p1) + cd, ref);
    if (out.p2 != null) out.p2 = _roundPx(_num(out.p2) + cd, ref);
    return out;
  }

  function duplicateDrawing(drawing, priceOffset, timeOffset) {
    if (!drawing) return null;
    const clone = Object.assign({}, drawing, { id: makeDrawingId(drawing.type), locked: false });
    const dp = Number.isFinite(Number(priceOffset)) ? Number(priceOffset) : 0;
    const dt = Number.isFinite(Number(timeOffset)) ? Number(timeOffset) : 0;
    if (_isPosType(clone.type)) {
      clone.t1 = _num(clone.t1) + dt;
      clone.t2 = _num(clone.t2) + dt;
      return dp ? nudgeDrawingPrice(clone, dp) : clone;
    }
    if (clone.t1 != null) clone.t1 = _num(clone.t1) + dt;
    if (clone.t2 != null) clone.t2 = _num(clone.t2) + dt;
    if (clone.type !== 'vline' && dp) return nudgeDrawingPrice(clone, dp);
    return clone;
  }

  function renderDrawingSelection(ctx, drawing, lay, xForTime, priceY, isLight, isHover) {
    if (!ctx || !drawing || !lay || _isPosType(drawing.type)) return;
    const t = drawing.type;
    const accent = drawing.locked ? '#F59E0B' : (drawing.color || '#38BDF8');
    const drawDot = (x, y) => {
      if (!Number.isFinite(x) || !Number.isFinite(y)) return;
      ctx.fillStyle = '#FFFFFF';
      ctx.strokeStyle = accent;
      ctx.lineWidth = 1.6;
      ctx.beginPath();
      ctx.arc(x, y, 4.2, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
    };
    ctx.save();
    if (isHover) {
      ctx.globalAlpha = 0.55;
    }
    if (t === 'hline') {
      const y = priceY(drawing.p1);
      ctx.strokeStyle = accent;
      ctx.lineWidth = isHover ? 2 : 2.2;
      ctx.beginPath(); ctx.moveTo(lay.L, y); ctx.lineTo(lay.L + lay.plotW, y); ctx.stroke();
      if (!isHover) {
        drawDot(lay.L + lay.plotW * 0.25, y);
        drawDot(lay.L + lay.plotW * 0.75, y);
      }
    } else if (t === 'vline') {
      const x = xForTime(drawing.t1);
      ctx.strokeStyle = accent;
      ctx.lineWidth = isHover ? 2 : 2.2;
      ctx.beginPath(); ctx.moveTo(x, lay.T); ctx.lineTo(x, lay.priceBot); ctx.stroke();
      if (!isHover) {
        drawDot(x, lay.T + (lay.priceBot - lay.T) * 0.35);
        drawDot(x, lay.T + (lay.priceBot - lay.T) * 0.7);
      }
    } else if (t === 'trendline') {
      const x1 = xForTime(drawing.t1), y1 = priceY(drawing.p1);
      const x2 = xForTime(drawing.t2), y2 = priceY(drawing.p2);
      ctx.strokeStyle = accent;
      ctx.lineWidth = 2.4;
      ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke();
      if (!isHover) { drawDot(x1, y1); drawDot(x2, y2); }
    } else if (t === 'rect' || t === 'measure') {
      const x1 = xForTime(drawing.t1), y1 = priceY(drawing.p1);
      const x2 = xForTime(drawing.t2), y2 = priceY(drawing.p2);
      const minX = Math.min(x1, x2), maxX = Math.max(x1, x2);
      const minY = Math.min(y1, y2), maxY = Math.max(y1, y2);
      ctx.strokeStyle = accent;
      ctx.lineWidth = 1.6;
      ctx.strokeRect(minX, minY, Math.max(2, maxX - minX), Math.max(2, maxY - minY));
      if (!isHover) {
        if (t === 'measure') { drawDot(x1, y1); drawDot(x2, y2); }
        else { drawDot(minX, minY); drawDot(maxX, minY); drawDot(minX, maxY); drawDot(maxX, maxY); }
      }
    } else if (t === 'fib') {
      const x1 = xForTime(drawing.t1), y1 = priceY(drawing.p1);
      const x2 = Math.max(x1 + 30, xForTime(drawing.t2)), y2 = priceY(drawing.p2);
      ctx.strokeStyle = accent;
      ctx.lineWidth = 1.2;
      ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke();
      ctx.setLineDash([]);
      if (!isHover) { drawDot(x1, y1); drawDot(x2, y2); }
    } else if (t === 'text') {
      const x = xForTime(drawing.t1), y = priceY(drawing.p1);
      const txt = String(drawing.text || 'Note');
      ctx.font = 'bold 10px sans-serif';
      const tw = ctx.measureText ? ctx.measureText(txt).width : txt.length * 6.4;
      ctx.strokeStyle = accent;
      ctx.lineWidth = 1.2;
      ctx.strokeRect(x - 4, y - 12, tw + 8, 16);
      if (!isHover) drawDot(x - 4, y - 4);
    }
    ctx.restore();
  }

  function makePositionBox(dir, entry, tStart, tEnd, atr) {
    const d = String(dir || 'LONG').toUpperCase() === 'SHORT' ? 'SHORT' : 'LONG';
    const e = Math.max(1e-8, _num(entry, 0));
    const baseRisk = (atr && Number.isFinite(Number(atr)) && Number(atr) > 0)
      ? Math.max(Number(atr) * 1.5, e * 0.003)
      : e * 0.012;
    const reward = baseRisk * 2.5;
    const sl = d === 'LONG' ? Math.max(1e-8, e - baseRisk) : e + baseRisk;
    const tp = d === 'LONG' ? e + reward : Math.max(1e-8, e - reward);
    const t1 = _num(tStart, Date.now());
    const t2 = Math.max(t1 + 1, _num(tEnd, t1 + 18 * 3600 * 1000));
    return {
      id: _makeId(),
      type: d === 'SHORT' ? 'shortpos' : 'longpos',
      direction: d,
      t1,
      t2,
      entry: _roundPx(e, e),
      sl: _roundPx(sl, e),
      tp: _roundPx(tp, e),
      p1: _roundPx(e, e),
    };
  }

  function computePosMetrics(box) {
    if (!box) return { valid: false, rr: 0, risk: 0, reward: 0, riskPct: 0, rewardPct: 0, direction: 'LONG' };
    const dir = (box.type === 'shortpos' || String(box.direction || '').toUpperCase() === 'SHORT') ? 'SHORT' : 'LONG';
    const entry = _num(box.entry != null ? box.entry : box.p1, 0);
    const sl = _num(box.sl, 0);
    const tp = _num(box.tp, 0);
    if (entry <= 0 || sl <= 0 || tp <= 0) {
      return { valid: false, rr: 0, risk: 0, reward: 0, riskPct: 0, rewardPct: 0, direction: dir, entry, sl, tp };
    }
    const risk = dir === 'LONG' ? (entry - sl) : (sl - entry);
    const reward = dir === 'LONG' ? (tp - entry) : (entry - tp);
    const valid = risk > 0 && reward > 0;
    const rr = valid ? Number((reward / risk).toFixed(2)) : 0;
    const riskPct = entry > 0 ? Number(((Math.max(0, risk) / entry) * 100).toFixed(2)) : 0;
    const rewardPct = entry > 0 ? Number(((Math.max(0, reward) / entry) * 100).toFixed(2)) : 0;
    return { valid, direction: dir, entry, sl, tp, risk, reward, rr, riskPct, rewardPct };
  }

  function dragPosHandle(box, handle, nextPrice, nextTime, origBox, opts) {
    if (!box) return box;
    const orig = origBox || box;
    if (orig.locked) return Object.assign({}, orig);
    const out = Object.assign({}, box);
    const dir = (out.type === 'shortpos' || String(out.direction || '').toUpperCase() === 'SHORT') ? 'SHORT' : 'LONG';
    const ref = Math.max(1e-8, _num(out.entry, 1));
    const minGap = Math.max(ref * 0.0005, 1e-7);

    if (handle === 'right' && nextTime != null && Number.isFinite(Number(nextTime))) {
      const spanMinR = Math.max(1, Math.min(60000, Math.abs(_num(orig.t2) - _num(orig.t1)) * 0.25 || 60000));
      out.t2 = Math.max(_num(orig.t1, 0) + spanMinR, Number(nextTime));
      return out;
    }
    if (handle === 'left' && nextTime != null && Number.isFinite(Number(nextTime))) {
      const spanMinL = Math.max(1, Math.min(60000, Math.abs(_num(orig.t2) - _num(orig.t1)) * 0.25 || 60000));
      out.t1 = Math.min(_num(orig.t2, Number(nextTime) + spanMinL) - spanMinL, Number(nextTime));
      return out;
    }
    if (handle === 'move' && origBox) {
      const startP = (opts && Number.isFinite(Number(opts.startPrice))) ? Number(opts.startPrice) : _num(origBox.entry, 0);
      const startT = (opts && Number.isFinite(Number(opts.startTime))) ? Number(opts.startTime) : _num(origBox.t1, 0);
      if (nextPrice != null && Number.isFinite(Number(nextPrice))) {
        const dy = Number(nextPrice) - startP;
        const minP = Math.min(_num(origBox.entry), _num(origBox.sl), _num(origBox.tp));
        const clampedDy = (minP + dy <= minGap) ? (minGap - minP) : dy;
        out.entry = _roundPx(_num(origBox.entry) + clampedDy, ref);
        out.sl = _roundPx(_num(origBox.sl) + clampedDy, ref);
        out.tp = _roundPx(_num(origBox.tp) + clampedDy, ref);
        out.p1 = out.entry;
      }
      if (nextTime != null && Number.isFinite(Number(nextTime)) && opts && Number.isFinite(Number(opts.startTime))) {
        const dt = Number(nextTime) - startT;
        out.t1 = _num(origBox.t1) + dt;
        out.t2 = _num(origBox.t2) + dt;
      }
      return out;
    }
    if (nextPrice == null || !Number.isFinite(Number(nextPrice)) || Number(nextPrice) <= 0) return out;
    const p = Number(nextPrice);

    if (handle === 'sl') {
      const clamped = dir === 'LONG' ? Math.min(out.entry - minGap, p) : Math.max(out.entry + minGap, p);
      out.sl = _roundPx(Math.max(1e-8, clamped), ref);
    } else if (handle === 'tp') {
      const clamped = dir === 'LONG' ? Math.max(out.entry + minGap, p) : Math.min(out.entry - minGap, p);
      out.tp = _roundPx(Math.max(1e-8, clamped), ref);
    } else if (handle === 'entry') {
      const clamped = dir === 'LONG'
        ? Math.max(out.sl + minGap, Math.min(out.tp - minGap, p))
        : Math.max(out.tp + minGap, Math.min(out.sl - minGap, p));
      out.entry = _roundPx(Math.max(1e-8, clamped), ref);
      out.p1 = out.entry;
    }
    return out;
  }

  function hitTestPosBox(drawings, mx, my, xForTime, priceY, tol = 7) {
    if (!Array.isArray(drawings)) return null;
    for (let i = drawings.length - 1; i >= 0; i--) {
      const d = drawings[i];
      if (!d || (d.type !== 'longpos' && d.type !== 'shortpos')) continue;
      const x1 = xForTime(d.t1);
      const x2raw = xForTime(d.t2);
      const x2 = Math.max(x1 + 36, x2raw);
      const yE = priceY(d.entry);
      const yS = priceY(d.sl);
      const yT = priceY(d.tp);
      const yMin = Math.min(yE, yS, yT);
      const yMax = Math.max(yE, yS, yT);
      if (mx >= x2 - tol && mx <= x2 + tol && my >= yMin - tol && my <= yMax + tol) {
        return { index: i, id: d.id, handle: 'right' };
      }
      if (mx >= x1 - 4 && mx <= x2 + 4) {
        if (Math.abs(my - yS) <= tol) return { index: i, id: d.id, handle: 'sl' };
        if (Math.abs(my - yT) <= tol) return { index: i, id: d.id, handle: 'tp' };
        if (Math.abs(my - yE) <= tol) return { index: i, id: d.id, handle: 'entry' };
        if (my >= yMin && my <= yMax) return { index: i, id: d.id, handle: 'move' };
      }
    }
    return null;
  }

  function _renderPositionBoxAxisPills(ctx, lay, m, fmt, isLight) {
    if (!ctx || !lay || !m || !Number.isFinite(lay.plotW) || !Number.isFinite(lay.priceBot)) return;
    const axisW = Number.isFinite(lay.R) && lay.R > 24 ? lay.R : 62;
    const pillX = lay.L + lay.plotW + 2;
    const pillW = Math.max(44, Math.min(axisW - 4, 78));
    const pillH = 14;
    const topLim = Number.isFinite(lay.T) ? lay.T : 0;
    const botLim = Math.max(topLim + pillH, lay.priceBot - pillH);
    const items = [
      { key: 'TP', y: m.yT, px: m.tp, bg: isLight ? '#047857' : '#059669', fg: '#FFFFFF' },
      { key: 'EN', y: m.yE, px: m.entry, bg: isLight ? '#0F172A' : '#334155', fg: '#F8FAFC' },
      { key: 'SL', y: m.yS, px: m.sl, bg: isLight ? '#B91C1C' : '#DC2626', fg: '#FFFFFF' },
    ].filter((it) => Number.isFinite(it.y) && Number.isFinite(it.px) && it.px > 0);
    if (!items.length) return;
    items.forEach((it) => {
      it.cy = Math.max(topLim + pillH / 2, Math.min(lay.priceBot - pillH / 2, it.y));
    });
    // Sort vertically and separate overlapping pills within [topLim, priceBot]
    items.sort((a, b) => a.cy - b.cy);
    for (let i = 1; i < items.length; i++) {
      if (items[i].cy - items[i - 1].cy < pillH + 1) {
        items[i].cy = items[i - 1].cy + pillH + 1;
      }
    }
    const overflow = items[items.length - 1].cy + pillH / 2 - lay.priceBot;
    if (overflow > 0) {
      items.forEach((it) => { it.cy = Math.max(topLim + pillH / 2, it.cy - overflow); });
      for (let i = items.length - 2; i >= 0; i--) {
        if (items[i + 1].cy - items[i].cy < pillH + 1) {
          items[i].cy = Math.max(topLim + pillH / 2, items[i + 1].cy - (pillH + 1));
        }
      }
    }
    ctx.save();
    ctx.font = 'bold 8.5px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.textAlign = 'left';
    items.forEach((it) => {
      const py = Math.max(topLim, Math.min(botLim, it.cy - pillH / 2));
      const label = `${it.key} ${fmt(it.px)}`;
      ctx.fillStyle = it.bg;
      ctx.fillRect(pillX, py, pillW, pillH);
      ctx.fillStyle = it.fg;
      ctx.fillText(label, pillX + 3, py + 10, pillW - 6);
    });
    ctx.restore();
  }

  function renderPositionBoxes(ctx, drawings, lay, xForTime, priceY, fmtPrice, isLight, selectedId) {
    if (!Array.isArray(drawings) || !drawings.length || !lay) return;
    const fmt = typeof fmtPrice === 'function' ? fmtPrice : _fmtPx;
    const tpFill = isLight ? 'rgba(8,153,129,0.16)' : 'rgba(8,153,129,0.18)';
    const tpStroke = isLight ? 'rgba(5,122,85,0.72)' : 'rgba(52,211,153,0.72)';
    const slFill = isLight ? 'rgba(242,54,69,0.14)' : 'rgba(242,54,69,0.18)';
    const slStroke = isLight ? 'rgba(185,28,28,0.72)' : 'rgba(248,113,113,0.72)';
    const entStroke = isLight ? '#0F172A' : '#E2E8F0';
    const labelBg = isLight ? 'rgba(255,255,255,0.92)' : 'rgba(8,10,15,0.88)';

    drawings.forEach((d) => {
      if (!d || (d.type !== 'longpos' && d.type !== 'shortpos')) return;
      const m = computePosMetrics(d);
      if (!m.entry || !m.sl || !m.tp) return;
      const x1 = xForTime(d.t1);
      const x2 = Math.max(x1 + 36, xForTime(d.t2));
      const w = x2 - x1;
      const yE = priceY(m.entry);
      const yS = priceY(m.sl);
      const yT = priceY(m.tp);
      const isSel = Boolean(selectedId && d.id === selectedId);

      // Profit zone (green)
      const tpTop = Math.min(yE, yT);
      const tpH = Math.max(1, Math.abs(yT - yE));
      ctx.fillStyle = tpFill;
      ctx.fillRect(x1, tpTop, w, tpH);
      ctx.strokeStyle = tpStroke;
      ctx.lineWidth = isSel ? 1.5 : 1;
      ctx.beginPath();
      ctx.moveTo(x1, yT);
      ctx.lineTo(x2, yT);
      ctx.stroke();

      // Stop-loss zone (red)
      const slTop = Math.min(yE, yS);
      const slH = Math.max(1, Math.abs(yS - yE));
      ctx.fillStyle = slFill;
      ctx.fillRect(x1, slTop, w, slH);
      ctx.strokeStyle = slStroke;
      ctx.lineWidth = isSel ? 1.5 : 1;
      ctx.beginPath();
      ctx.moveTo(x1, yS);
      ctx.lineTo(x2, yS);
      ctx.stroke();

      // Entry line
      ctx.save();
      ctx.strokeStyle = entStroke;
      ctx.lineWidth = isSel ? 1.6 : 1.2;
      ctx.setLineDash([4, 3]);
      ctx.beginPath();
      ctx.moveTo(x1, yE);
      ctx.lineTo(x2, yE);
      ctx.stroke();
      ctx.restore();

      // Compact center/edge R:R badge (Delta/TradingView calm look)
      ctx.font = 'bold 9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
      const dirLbl = m.direction === 'LONG' ? 'LONG' : 'SHORT';
      const rrTxt = m.valid ? `1:${m.rr.toFixed(2)}` : 'INVALID';
      const badRr = !m.valid || m.rr < 1.5;
      const badgeTxt = `${dirLbl} ${rrTxt}  SL ${m.riskPct}%  TP ${m.rewardPct}%`;
      const tw = ctx.measureText(badgeTxt).width;
      const bw = Math.min(w + 180, tw + 10);
      const bx = Math.max(lay.L + 2, Math.min(lay.L + lay.plotW - bw - 2, x1 + (w - bw) / 2));
      const by = Math.max(lay.T + 20, Math.min(lay.priceBot - 18, yE - 9));
      ctx.fillStyle = labelBg;
      ctx.fillRect(bx, by, bw, 16);
      ctx.strokeStyle = badRr ? 'rgba(245,158,11,0.72)' : (m.direction === 'LONG' ? tpStroke : slStroke);
      ctx.lineWidth = 1;
      ctx.strokeRect(bx, by, bw, 16);
      ctx.fillStyle = badRr ? (isLight ? '#B45309' : '#FBBF24') : (m.direction === 'LONG' ? (isLight ? '#047857' : '#34D399') : (isLight ? '#B91C1C' : '#F87171'));
      ctx.textAlign = 'left';
      ctx.fillText(badgeTxt, bx + 5, by + 11.5);

      // Selected drag handles (SL, Entry, TP, Right edge)
      if (isSel) {
        const pts = [
          { x: x1 + w / 2, y: yT, c: '#10B981' },
          { x: x1 + w / 2, y: yS, c: '#EF4444' },
          { x: x1, y: yE, c: '#38BDF8' },
          { x: x2, y: yE, c: '#38BDF8' },
        ];
        pts.forEach((pt) => {
          ctx.fillStyle = '#FFFFFF';
          ctx.strokeStyle = pt.c;
          ctx.lineWidth = 1.6;
          ctx.beginPath();
          ctx.arc(pt.x, pt.y, 4, 0, Math.PI * 2);
          ctx.fill();
          ctx.stroke();
        });
      }

      // Right-edge price hints
      ctx.font = 'bold 8.5px ui-monospace, SFMono-Regular, Menlo, monospace';
      ctx.textAlign = 'right';
      const rx = Math.min(lay.L + lay.plotW - 4, x2 - 3);
      if (rx - x1 > 70) {
        ctx.fillStyle = isLight ? '#047857' : '#6EE7B7';
        ctx.fillText(`TP ${fmt(m.tp)}`, rx, yT + (m.direction === 'LONG' ? 10 : -3));
        ctx.fillStyle = isLight ? '#B91C1C' : '#FCA5A5';
        ctx.fillText(`SL ${fmt(m.sl)}`, rx, yS + (m.direction === 'LONG' ? -3 : 10));
      }
      ctx.textAlign = 'left';
    });
  }

  function renderSelectedBoxAxisPills(ctx, drawings, lay, priceY, fmtPrice, isLight, selectedId) {
    if (!selectedId || !Array.isArray(drawings) || !lay) return;
    const d = drawings.find((x) => x && x.id === selectedId && (x.type === 'longpos' || x.type === 'shortpos'));
    if (!d) return;
    const m = computePosMetrics(d);
    if (!m.entry || !m.sl || !m.tp) return;
    const fmt = typeof fmtPrice === 'function' ? fmtPrice : _fmtPx;
    _renderPositionBoxAxisPills(ctx, lay, {
      yE: priceY(m.entry),
      yS: priceY(m.sl),
      yT: priceY(m.tp),
      entry: m.entry,
      sl: m.sl,
      tp: m.tp,
    }, fmt, isLight);
  }

  function calcQtyFromPct({ pct, capitalInr, leverage, entry, usdInr }) {
    const p = Math.max(0, Math.min(100, _num(pct, 0)));
    const cap = Math.max(0, _num(capitalInr, 0));
    const lev = Math.max(1, Math.min(20, _num(leverage, 1)));
    const e = _num(entry, 0);
    const fx = _num(usdInr, 0);
    if (p <= 0 || cap <= 0 || e <= 0 || fx <= 0) return 0;
    const marginInr = cap * (p / 100);
    const notionalInr = marginInr * lev;
    const qty = notionalInr / (e * fx);
    return Number(qty.toPrecision(6));
  }

  function computeQuickOrderMetrics({
    side = 'LONG',
    entry = 0,
    qty = 0,
    leverage = 1,
    capitalInr = 100000,
    usdInr = 85,
    sl = null,
    tp = null,
    mmr = 0.005,
    roundtripBps = 34,
    slippageBps = 7,
  } = {}) {
    const dir = String(side || 'LONG').toUpperCase() === 'SHORT' ? 'SHORT' : 'LONG';
    const e = _num(entry, 0);
    const q = Math.max(0, _num(qty, 0));
    const lev = Math.max(1, Math.min(20, Math.round(_num(leverage, 1))));
    const cap = Math.max(0, _num(capitalInr, 0));
    const fx = _num(usdInr, 0);
    const slN = sl != null && sl !== '' && Number.isFinite(Number(sl)) && Number(sl) > 0 ? Number(sl) : null;
    const tpN = tp != null && tp !== '' && Number.isFinite(Number(tp)) && Number(tp) > 0 ? Number(tp) : null;
    const notionalInr = (e > 0 && q > 0 && fx > 0) ? e * q * fx : 0;
    const fundsReqInr = notionalInr > 0 ? notionalInr / lev : 0;
    const availableMarginInr = Math.max(0, cap - fundsReqInr);
    const estFeeInr = notionalInr * (roundtripBps / 10000);
    const overMargin = fundsReqInr > cap + 1e-6;

    let estLiqPrice = null;
    let liqStatus = lev === 1 ? 'SPOT_NO_LIQ' : 'OK';
    let maxSafeLeverage = 20;
    let riskInr = null;
    let rrTp = null;
    let rrAtFill = null;
    let fillRrOk = true;
    const errors = [];

    if (e > 0 && lev > 1) {
      const invL = 1 / lev;
      estLiqPrice = dir === 'SHORT' ? e * (1 + invL - mmr) : Math.max(0, e * (1 - invL + mmr));
      estLiqPrice = _roundPx(estLiqPrice, e);
    }

    if (e > 0 && slN != null) {
      const riskUnit = dir === 'LONG' ? (e - slN) : (slN - e);
      if (riskUnit <= 0) {
        errors.push(dir === 'LONG' ? 'LONG requires SL < Entry.' : 'SHORT requires SL > Entry.');
      } else {
        riskInr = q > 0 && fx > 0 ? riskUnit * q * fx : null;
        const slPct = riskUnit / e;
        const denom = slPct * 1.25 + mmr + (roundtripBps / 10000);
        maxSafeLeverage = denom > 0 ? Math.max(1, Math.min(20, Math.floor(1 / denom))) : 1;
        if (lev > 1) {
          const liqDist = (1 / lev) - mmr;
          const breached = dir === 'SHORT' ? (estLiqPrice <= slN || liqDist <= slPct) : (estLiqPrice >= slN || liqDist <= slPct);
          liqStatus = breached ? 'LIQ_BEFORE_SL' : (liqDist < slPct * 1.25 ? 'LIQ_BUFFER_TIGHT' : 'OK');
          if (breached) {
            errors.push(`LIQ_BEFORE_SL at ${lev}x (max before liquidation: ${maxSafeLeverage}x).`);
          }
        }
      }
      if (tpN != null) {
        const rewUnit = dir === 'LONG' ? (tpN - e) : (e - tpN);
        if (rewUnit <= 0) {
          errors.push(dir === 'LONG' ? 'LONG requires TP1 > Entry.' : 'SHORT requires TP1 < Entry.');
        } else if (riskUnit > 0) {
          rrTp = Number((rewUnit / riskUnit).toFixed(2));
          // Approximate adverse entry fill matching backend simulate_realistic_fill guardrail
          const slipMult = slippageBps / 10000;
          const fillPx = dir === 'LONG' ? e * (1 + slipMult) : e * (1 - slipMult);
          const fRisk = dir === 'LONG' ? (fillPx - slN) : (slN - fillPx);
          const fRew = dir === 'LONG' ? (tpN - fillPx) : (fillPx - tpN);
          rrAtFill = fRisk > 0 ? Number((fRew / fRisk).toFixed(2)) : 0;
          fillRrOk = rrAtFill + 1e-9 >= 1.5;
          if (rrTp + 1e-9 < 1.5) errors.push(`TP1 R:R ${rrTp.toFixed(2)}x < 1.50x min.`);
          else if (!fillRrOk) errors.push(`FILL_RR_BELOW_MIN: est. fill R:R ${rrAtFill.toFixed(2)}x < 1.50x.`);
        }
      }
    }

    if (overMargin) errors.push('Funds req exceed paper capital.');
    return {
      direction: dir,
      entry: e,
      qty: q,
      leverage: lev,
      notionalInr: Number(notionalInr.toFixed(2)),
      fundsReqInr: Number(fundsReqInr.toFixed(2)),
      availableMarginInr: Number(availableMarginInr.toFixed(2)),
      estFeeInr: Number(estFeeInr.toFixed(2)),
      estLiqPrice,
      liqStatus,
      maxSafeLeverage,
      riskInr: riskInr != null ? Number(riskInr.toFixed(2)) : null,
      rrTp,
      rrAtFill,
      fillRrOk,
      overMargin,
      errors,
      valid: e > 0 && slN != null && tpN != null && errors.length === 0,
    };
  }

  function buildPaperBracketPayload(order) {
    const sym = String(order.symbol || '').trim().toUpperCase();
    const dir = String(order.side || 'LONG').toUpperCase() === 'SHORT' ? 'SHORT' : 'LONG';
    const tf = String(order.timeframe || '4h').toLowerCase();
    const entry = _num(order.entry, 0);
    const sl = _num(order.sl, 0);
    const tp1 = _num(order.tp1, 0);
    const tp2 = order.tp2 != null && order.tp2 !== '' && Number(order.tp2) > 0 ? Number(order.tp2) : null;
    const lev = Math.max(1, Math.min(20, Math.round(_num(order.leverage, 1))));
    if (!sym) throw new Error('Symbol is required.');
    if (entry <= 0 || sl <= 0 || tp1 <= 0) throw new Error('Bracket TP1 and SL are required to track a paper order.');
    if (dir === 'LONG' && !(sl < entry && entry < tp1)) throw new Error('LONG requires SL < Entry < TP1.');
    if (dir === 'SHORT' && !(tp1 < entry && entry < sl)) throw new Error('SHORT requires TP1 < Entry < SL.');
    return {
      symbol: sym,
      market: 'CRYPTO',
      direction: dir,
      timeframe: tf,
      entry,
      sl,
      tp1,
      tp2,
      leverage: lev,
      margin_mode: lev > 1 ? 'ISOLATED' : 'SPOT',
      strategy_variant: 'MANUAL_BRACKET',
      regime_at_entry: 'UNKNOWN',
      auto_log_feedback: true,
      trigger_immediately: String(order.orderType || 'MARKET').toUpperCase() === 'MARKET',
    };
  }

  function injectStyles() {
    if (typeof document === 'undefined' || document.getElementById('cxProToolsCss')) return;
    const st = document.createElement('style');
    st.id = 'cxProToolsCss';
    st.textContent = `
      .cx-pos-bar {
        position: absolute; top: 34px; left: 50%; transform: translateX(-50%);
        display: none; align-items: center; justify-content: center; gap: 5px; flex-wrap: nowrap;
        padding: 3px 6px; border-radius: 6px;
        background: var(--surface-1); border: 1px solid var(--border-subtle);
        font-family: var(--font-num); font-size: 0.64rem; color: var(--text-1);
        z-index: 14; white-space: nowrap; max-width: calc(100% - 16px); overflow-x: auto;
      }
      @media (max-width: 520px) {
        .cx-pos-bar { flex-wrap: wrap; white-space: normal; width: calc(100% - 16px); }
      }
      .cx-pos-bar.is-on { display: flex; }
      .cx-pos-bar button {
        border: 1px solid var(--border-subtle); background: var(--surface-2); color: var(--text-1);
        border-radius: 4px; padding: 2px 6px; font-size: 0.6rem; font-family: var(--font-sans);
        font-weight: 600; cursor: pointer;
      }
      .cx-pos-bar button:hover { border-color: var(--accent-brand); color: var(--accent-brand); }
      .cx-pos-bar button.is-track { background: var(--bull); color: #fff; border-color: transparent; }
      .cx-pos-bar button.is-del { color: var(--bear-text); }
      .cx-pos-bar button.is-lock { border-color: var(--warn); color: var(--warn-text); }
      .cx-pos-bar .cx-swatch {
        width: 11px; height: 11px; min-width: 11px; padding: 0; border-radius: 99px;
        border: 1.5px solid transparent; cursor: pointer; display: inline-block;
      }
      .cx-pos-bar .cx-swatch.is-active { border-color: var(--text-1); transform: scale(1.12); }
      .cx-ot-wrap {
        display: flex; flex-direction: column; gap: 7px; padding: 8px;
        font-family: var(--font-sans); font-size: 0.68rem; color: var(--text-1);
      }
      .cx-ot-badge {
        font-size: 0.56rem; font-weight: 700; letter-spacing: 0.05em; text-transform: uppercase;
        padding: 1px 5px; border-radius: 4px; color: var(--warn-text);
        border: 1px solid var(--warn); background: rgba(245,158,11,0.12);
      }
      .cx-ot-row { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
      .cx-ot-seg { display: grid; grid-template-columns: 1fr 1fr; gap: 3px; width: 100%; }
      .cx-ot-seg button {
        padding: 4px 6px; border: 1px solid var(--border-subtle); border-radius: 4px;
        background: var(--surface-2); color: var(--text-2); font-size: 0.64rem; font-weight: 600; cursor: pointer;
      }
      .cx-ot-seg button.is-active { color: var(--text-1); border-color: var(--accent-brand); background: var(--surface-1); }
      .cx-ot-seg button.is-long.is-active { background: var(--bull); color: #fff; border-color: transparent; }
      .cx-ot-seg button.is-short.is-active { background: var(--bear); color: #fff; border-color: transparent; }
      .cx-ot-lbl { display: flex; flex-direction: column; gap: 2px; font-size: 0.58rem; color: var(--text-2); }
      .cx-ot-inp {
        width: 100%; box-sizing: border-box; padding: 4px 6px; border-radius: 4px;
        border: 1px solid var(--border-subtle); background: var(--surface-2); color: var(--text-1);
        font-family: var(--font-num); font-variant-numeric: tabular-nums; font-size: 0.69rem;
      }
      .cx-ot-pct { display: grid; grid-template-columns: repeat(5, 1fr); gap: 3px; }
      .cx-ot-pct button {
        padding: 2px 0; border-radius: 4px; border: 1px solid var(--border-subtle);
        background: var(--surface-2); color: var(--text-2); font-family: var(--font-num);
        font-size: 0.58rem; font-weight: 600; cursor: pointer;
      }
      .cx-ot-pct button:hover { border-color: var(--accent-brand); color: var(--text-1); }
      .cx-ot-bracket {
        border: 1px solid var(--border-subtle); border-radius: 5px; padding: 6px;
        background: var(--surface-1); display: grid; gap: 5px;
      }
      .cx-ot-kv {
        display: flex; justify-content: space-between; align-items: center;
        font-size: 0.62rem; color: var(--text-2); font-family: var(--font-num); font-variant-numeric: tabular-nums;
      }
      .cx-ot-kv strong { color: var(--text-1); font-weight: 600; }
      .cx-ot-submit {
        width: 100%; padding: 7px 8px; border: 0; border-radius: 5px;
        font-family: var(--font-sans); font-size: 0.72rem; font-weight: 700;
        color: #fff; cursor: pointer; background: var(--bull);
      }
      .cx-ot-submit.is-short { background: var(--bear); }
      .cx-ot-submit:disabled { opacity: 0.5; cursor: not-allowed; }
      .cx-ot-err {
        font-size: 0.6rem; color: var(--bear-text); background: rgba(239,68,68,0.12);
        border: 1px solid rgba(239,68,68,0.35); border-radius: 4px; padding: 4px 6px; display: none;
      }
      .cx-ot-err.is-on { display: block; }
      .cx-ot-note { font-size: 0.56rem; color: var(--text-3); line-height: 1.3; }
    `;
    document.head.appendChild(st);
  }

  // Browser Ticket Controller (mounted onto #tvWatchOrder)
  function createOrderTicketController(opts) {
    const getSym = opts.getSymbol;
    const getPrice = opts.getPrice;
    const getTf = opts.getTimeframe;
    const getCapitalInr = opts.getCapitalInr;
    const getUsdInr = opts.getUsdInr;
    const getAtr = opts.getAtr;
    const onTracked = opts.onTracked;
    const onToast = opts.onToast;
    const apiBase = opts.apiBase || '';

    const state = {
      side: 'LONG',
      orderType: 'MARKET',
      leverage: 1,
      entry: '',
      qty: '',
      bracketOpen: true,
      sl: '',
      tp1: '',
      tp2: '',
      lastSym: '',
      submitting: false,
    };

    let hostEl = null;

    function _effEntry() {
      if (state.orderType === 'MARKET') {
        const lp = _num(getPrice(), 0);
        return lp > 0 ? lp : _num(state.entry, 0);
      }
      return _num(state.entry, _num(getPrice(), 0));
    }

    function autoBracket() {
      const e = _effEntry();
      if (e <= 0) return;
      const atr = _num(getAtr(), 0);
      const risk = atr > 0 ? Math.max(atr * 1.5, e * 0.004) : e * 0.012;
      state.sl = String(_roundPx(state.side === 'LONG' ? Math.max(1e-8, e - risk) : e + risk, e));
      state.tp1 = String(_roundPx(state.side === 'LONG' ? e + risk * 2.0 : Math.max(1e-8, e - risk * 2.0), e));
      state.tp2 = String(_roundPx(state.side === 'LONG' ? e + risk * 3.0 : Math.max(1e-8, e - risk * 3.0), e));
      if (!state.qty) {
        state.qty = String(calcQtyFromPct({ pct: 10, capitalInr: getCapitalInr(), leverage: state.leverage, entry: e, usdInr: getUsdInr() || 85 }));
      }
      render();
    }

    function loadFromBox(box) {
      if (!box) return;
      state.side = String(box.direction || (box.type === 'shortpos' ? 'SHORT' : 'LONG')).toUpperCase() === 'SHORT' ? 'SHORT' : 'LONG';
      state.orderType = 'LIMIT';
      state.entry = String(_roundPx(box.entry, box.entry));
      state.sl = String(_roundPx(box.sl, box.entry));
      state.tp1 = String(_roundPx(box.tp != null ? box.tp : box.tp1, box.entry));
      state.tp2 = box.tp2 ? String(_roundPx(box.tp2, box.entry)) : '';
      state.bracketOpen = true;
      if (!state.qty) {
        state.qty = String(calcQtyFromPct({ pct: 10, capitalInr: getCapitalInr(), leverage: state.leverage, entry: box.entry, usdInr: getUsdInr() || 85 }));
      }
      render();
    }

    function syncSymbol() {
      const sym = getSym();
      if (state.lastSym && state.lastSym !== sym) {
        state.entry = '';
        state.qty = '';
        state.sl = '';
        state.tp1 = '';
        state.tp2 = '';
      }
      state.lastSym = sym;
      render();
    }

    async function submit() {
      if (state.submitting) return;
      const errEl = hostEl && hostEl.querySelector('#cxOtErr');
      const e = _effEntry();
      const sym = getSym();
      const tf = getTf();
      const fx = getUsdInr() || 85;
      const m = computeQuickOrderMetrics({
        side: state.side,
        entry: e,
        qty: _num(state.qty, 0),
        leverage: state.leverage,
        capitalInr: getCapitalInr(),
        usdInr: fx,
        sl: state.sl,
        tp: state.tp1,
      });
      if (!m.valid) {
        if (errEl) {
          errEl.textContent = m.errors.length ? m.errors.join(' · ') : 'Enter Entry, SL & TP1 (min 1.5x R:R).';
          errEl.classList.add('is-on');
        }
        return;
      }
      let payload;
      try {
        payload = buildPaperBracketPayload({
          symbol: sym,
          side: state.side,
          orderType: state.orderType,
          timeframe: tf,
          entry: e,
          sl: state.sl,
          tp1: state.tp1,
          tp2: state.tp2,
          leverage: state.leverage,
        });
      } catch (err) {
        if (errEl) { errEl.textContent = err.message; errEl.classList.add('is-on'); }
        return;
      }
      state.submitting = true;
      render();
      try {
        const _getKey = () => {
          try {
            return (sessionStorage.getItem('tradeai_admin_key') || sessionStorage.getItem('tradeai_pd_admin_key') || sessionStorage.getItem('admin_api_key') || '').trim();
          } catch (_) { return ''; }
        };
        const _admKey = _getKey();
        if (!_admKey && typeof root._cxPromptAdminKey === 'function') {
          state.submitting = false;
          render();
          root._cxPromptAdminKey(`Enter Operator Admin Key to track ${sym} ${state.side}:`, () => { void submit(); });
          return;
        }
        const _hdrs = { 'Content-Type': 'application/json' };
        if (_admKey) _hdrs['X-Admin-Key'] = _admKey;
        const res = await fetch(`${apiBase}/api/paper-alerts/track`, {
          method: 'POST',
          headers: _hdrs,
          body: JSON.stringify(payload),
        });
        const data = await res.json().catch(() => ({}));
        if ((res.status === 401 || res.status === 403) && typeof root._cxPromptAdminKey === 'function') {
          if (res.status === 403) {
            try { sessionStorage.removeItem('tradeai_admin_key'); sessionStorage.removeItem('tradeai_pd_admin_key'); sessionStorage.removeItem('admin_api_key'); } catch (_) {}
          }
          root._cxPromptAdminKey(res.status === 403 ? 'Invalid Admin Key (403) — enter correct key:' : 'Admin Key required (401) — enter key:', () => { void submit(); });
          if (errEl) { errEl.textContent = data.detail || `Admin key rejected (${res.status})`; errEl.classList.add('is-on'); }
          return;
        }
        if (!res.ok) {
          const msg = data.detail || `HTTP ${res.status}`;
          if (errEl) { errEl.textContent = msg; errEl.classList.add('is-on'); }
          if (onToast) onToast(`Blocked: ${msg}`, 'error');
        } else {
          if (errEl) { errEl.textContent = ''; errEl.classList.remove('is-on'); }
          if (onToast) onToast(`Tracked ${sym} ${state.side} (paper · ${tf.toUpperCase()})`, 'info');
          if (onTracked) await onTracked();
        }
      } catch (err) {
        if (errEl) { errEl.textContent = err.message; errEl.classList.add('is-on'); }
      } finally {
        state.submitting = false;
        render();
      }
    }

    function updateSummaryOnly() {
      if (!hostEl) return;
      const e = _effEntry();
      const fx = getUsdInr() || 85;
      const m = computeQuickOrderMetrics({
        side: state.side,
        entry: e,
        qty: _num(state.qty, 0),
        leverage: state.leverage,
        capitalInr: getCapitalInr(),
        usdInr: fx,
        sl: state.sl,
        tp: state.tp1,
      });
      const setTxt = (id, txt, col) => {
        const el = hostEl.querySelector('#' + id);
        if (!el) return;
        el.textContent = txt;
        if (col) el.style.color = col;
        else el.style.color = '';
      };
      setTxt('cxOtFunds', _fmtInr(m.fundsReqInr), m.overMargin ? 'var(--bear-text)' : '');
      setTxt('cxOtAvail', _fmtInr(m.availableMarginInr));
      setTxt('cxOtFees', _fmtInr(m.estFeeInr));
      setTxt('cxOtLiq', state.leverage > 1 && m.estLiqPrice != null ? _fmtPx(m.estLiqPrice) : 'None (Spot)', m.liqStatus === 'LIQ_BEFORE_SL' ? 'var(--bear-text)' : '');
      setTxt('cxOtRr', m.rrTp != null ? `1:${m.rrTp.toFixed(2)} (fill 1:${(m.rrAtFill || 0).toFixed(2)})` : '—', (m.rrTp != null && (!m.fillRrOk || m.rrTp < 1.5)) ? 'var(--bear-text)' : 'var(--bull-text)');
      setTxt('cxOtRisk', m.riskInr != null ? _fmtInr(m.riskInr) : '—');
      const errEl = hostEl.querySelector('#cxOtErr');
      if (errEl) {
        if (m.errors.length) { errEl.textContent = m.errors.join(' · '); errEl.classList.add('is-on'); }
        else { errEl.textContent = ''; errEl.classList.remove('is-on'); }
      }
      const btn = hostEl.querySelector('#cxOtSubmit');
      if (btn) {
        btn.disabled = state.submitting;
        btn.textContent = state.submitting
          ? 'Tracking...'
          : `${state.side === 'LONG' ? 'Long' : 'Short'} ${getSym().replace('USDT', '')} (Paper)`;
      }
    }

    function render() {
      if (!hostEl) return;
      const sym = getSym();
      const base = sym.replace('USDT', '');
      const tf = getTf().toUpperCase();
      const e = _effEntry();
      const cap = getCapitalInr();
      hostEl.innerHTML = `
        <div class="cx-ot-wrap">
          <div class="cx-ot-row">
            <strong>${_esc(base)}/USDT · ${_esc(tf)}</strong>
            <span class="cx-ot-badge">Paper Only</span>
          </div>
          <div class="cx-ot-row">
            <span style="color:var(--text-2);font-size:0.62rem;">Leverage (ISO)</span>
            <select id="cxOtLev" class="cx-ot-inp" style="width:auto;padding:2px 6px;" aria-label="Paper leverage">
              ${[1, 2, 3, 5, 10, 15, 20].map((l) => `<option value="${l}"${state.leverage === l ? ' selected' : ''}>${l === 1 ? '1x Spot' : l + 'x ISO'}</option>`).join('')}
            </select>
          </div>
          <div class="cx-ot-seg">
            <button type="button" data-ot-type="LIMIT" class="${state.orderType === 'LIMIT' ? 'is-active' : ''}">Limit</button>
            <button type="button" data-ot-type="MARKET" class="${state.orderType === 'MARKET' ? 'is-active' : ''}">Market</button>
          </div>
          <div class="cx-ot-seg">
            <button type="button" data-ot-side="LONG" class="is-long${state.side === 'LONG' ? ' is-active' : ''}">Long</button>
            <button type="button" data-ot-side="SHORT" class="is-short${state.side === 'SHORT' ? ' is-active' : ''}">Short</button>
          </div>
          <label class="cx-ot-lbl">Entry Price (USDT)${state.orderType === 'MARKET' ? ' · live' : ''}
            <input type="number" step="any" id="cxOtEntry" class="cx-ot-inp" value="${_esc(state.orderType === 'MARKET' ? (e > 0 ? String(_roundPx(e, e)) : '') : state.entry)}" ${state.orderType === 'MARKET' ? 'readonly' : ''} placeholder="Price">
          </label>
          <label class="cx-ot-lbl">Enter Quantity (${_esc(base)})
            <input type="number" step="any" id="cxOtQty" class="cx-ot-inp" value="${_esc(state.qty)}" placeholder="0.00">
          </label>
          <div class="cx-ot-pct">
            ${[10, 25, 50, 75, 100].map((p) => `<button type="button" data-ot-pct="${p}">${p}%</button>`).join('')}
          </div>
          <div class="cx-ot-bracket">
            <div class="cx-ot-row">
              <strong style="font-size:0.62rem;">Bracket TP/SL</strong>
              <button type="button" id="cxOtAutoBrk" style="border:1px solid var(--border-subtle);background:var(--surface-2);color:var(--accent-brand);border-radius:4px;padding:1px 6px;font-size:0.58rem;cursor:pointer;">+ Auto 2R/3R</button>
            </div>
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:5px;">
              <label class="cx-ot-lbl">SL
                <input type="number" step="any" id="cxOtSl" class="cx-ot-inp" value="${_esc(state.sl)}" placeholder="Stop Loss">
              </label>
              <label class="cx-ot-lbl">TP1 (min 1.5R)
                <input type="number" step="any" id="cxOtTp1" class="cx-ot-inp" value="${_esc(state.tp1)}" placeholder="Target 1">
              </label>
            </div>
            <label class="cx-ot-lbl">TP2 (optional)
              <input type="number" step="any" id="cxOtTp2" class="cx-ot-inp" value="${_esc(state.tp2)}" placeholder="Target 2">
            </label>
          </div>
          <div style="display:grid;gap:3px;border-top:1px dashed var(--border-subtle);padding-top:5px;">
            <div class="cx-ot-kv"><span>Paper Cap</span><strong>${_fmtInr(cap)}</strong></div>
            <div class="cx-ot-kv"><span>Funds req</span><strong id="cxOtFunds">—</strong></div>
            <div class="cx-ot-kv"><span>Avail Margin</span><strong id="cxOtAvail">—</strong></div>
            <div class="cx-ot-kv"><span>Risk @ SL</span><strong id="cxOtRisk">—</strong></div>
            <div class="cx-ot-kv"><span>R:R (min 1.5x)</span><strong id="cxOtRr">—</strong></div>
            <div class="cx-ot-kv"><span>Est. Fees (34bp)</span><strong id="cxOtFees">—</strong></div>
            <div class="cx-ot-kv"><span>Est. Liq</span><strong id="cxOtLiq">None (Spot)</strong></div>
          </div>
          <div id="cxOtErr" class="cx-ot-err"></div>
          <button type="button" id="cxOtSubmit" class="cx-ot-submit${state.side === 'SHORT' ? ' is-short' : ''}">${state.side === 'LONG' ? 'Long' : 'Short'} ${_esc(base)} (Paper)</button>
          <div class="cx-ot-note">Binance Spot data · Futures wicks/funding differ. Strictly simulated paper lifecycle (no live orders).</div>
        </div>
      `;

      hostEl.querySelector('#cxOtLev')?.addEventListener('change', (ev) => {
        state.leverage = Math.max(1, Math.min(20, Number(ev.target.value) || 1));
        updateSummaryOnly();
      });
      hostEl.querySelectorAll('[data-ot-type]').forEach((b) => {
        b.addEventListener('click', () => {
          state.orderType = b.getAttribute('data-ot-type');
          if (state.orderType === 'LIMIT' && !state.entry && _effEntry() > 0) {
            state.entry = String(_roundPx(_effEntry(), _effEntry()));
          }
          render();
        });
      });
      hostEl.querySelectorAll('[data-ot-side]').forEach((b) => {
        b.addEventListener('click', () => {
          state.side = b.getAttribute('data-ot-side');
          render();
        });
      });
      hostEl.querySelectorAll('[data-ot-pct]').forEach((b) => {
        b.addEventListener('click', () => {
          const pct = Number(b.getAttribute('data-ot-pct')) || 0;
          state.qty = String(calcQtyFromPct({
            pct,
            capitalInr: getCapitalInr(),
            leverage: state.leverage,
            entry: _effEntry(),
            usdInr: getUsdInr() || 85,
          }));
          const qInp = hostEl.querySelector('#cxOtQty');
          if (qInp) qInp.value = state.qty;
          updateSummaryOnly();
        });
      });
      const bindInp = (sel, key) => {
        const el = hostEl.querySelector(sel);
        if (!el) return;
        el.addEventListener('input', () => { state[key] = el.value; updateSummaryOnly(); });
      };
      if (state.orderType === 'LIMIT') bindInp('#cxOtEntry', 'entry');
      bindInp('#cxOtQty', 'qty');
      bindInp('#cxOtSl', 'sl');
      bindInp('#cxOtTp1', 'tp1');
      bindInp('#cxOtTp2', 'tp2');
      hostEl.querySelector('#cxOtAutoBrk')?.addEventListener('click', autoBracket);
      hostEl.querySelector('#cxOtSubmit')?.addEventListener('click', () => { void submit(); });
      updateSummaryOnly();
    }

    function mount(el) {
      injectStyles();
      hostEl = el;
      state.lastSym = getSym();
      render();
    }

    let lastTickMs = 0;
    function tickPrice(force) {
      if (!hostEl || state.orderType !== 'MARKET') return;
      const now = Date.now();
      if (!force && now - lastTickMs < 250) return;
      lastTickMs = now;
      const active = (typeof document !== 'undefined') ? document.activeElement : null;
      const typingInside = Boolean(active && hostEl.contains && hostEl.contains(active) && active.tagName === 'INPUT');
      const lp = _num(getPrice(), 0);
      const eInp = hostEl.querySelector('#cxOtEntry');
      if (eInp && lp > 0 && active !== eInp) {
        eInp.value = String(_roundPx(lp, lp));
      }
      if (!typingInside) updateSummaryOnly();
    }

    return { mount, render, syncSymbol, loadFromBox, autoBracket, tickPrice, state };
  }

  const api = {
    makeDrawingId,
    ensureDrawingIds,
    getHandleCursor,
    hitTestDrawing,
    dragDrawingHandle,
    nudgeDrawingPrice,
    duplicateDrawing,
    renderDrawingSelection,
    makePositionBox,
    computePosMetrics,
    dragPosHandle,
    hitTestPosBox,
    renderPositionBoxes,
    renderSelectedBoxAxisPills,
    calcQtyFromPct,
    computeQuickOrderMetrics,
    buildPaperBracketPayload,
    injectStyles,
    createOrderTicketController,
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.CryptoProTools = api;
  }
})(typeof window !== 'undefined' ? window : globalThis);
