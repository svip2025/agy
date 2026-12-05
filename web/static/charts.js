/* Zero-dependency high-DPI HTML5 Canvas charts with mouse + touch support for AGY Monitor */
(function (global) {
  "use strict";

  const PALETTE = ["#38bdf8", "#a78bfa", "#10b981", "#f59e0b", "#f43f5e", "#ec4899", "#2dd4bf"];

  function prepCanvas(canvas) {
    const rect = canvas.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const w = Math.max(100, Math.floor(rect.width));
    const h = Math.max(80, Math.floor(rect.height));
    if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
      canvas.width = Math.floor(w * dpr);
      canvas.height = Math.floor(h * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return { ctx, w, h };
  }

  function fmtCompact(v, isPct, step) {
    if (isPct) return (v * 100 >= 0 ? "+" : "") + (v * 100).toFixed(2) + "%";
    const abs = Math.abs(v);
    if (abs >= 1e6) return (v / 1e6).toFixed(step && step < 1e4 ? 3 : 2) + "M";
    if (abs >= 1e4) return (v / 1e3).toFixed(step && step < 100 ? 2 : 1) + "k";
    return v.toFixed(2);
  }

  function fmtDateShort(msOrStr) {
    if (!msOrStr) return "";
    const d = typeof msOrStr === "number" ? new Date(msOrStr) : new Date(msOrStr);
    if (isNaN(d.getTime())) return String(msOrStr).slice(0, 10);
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    const hr = String(d.getHours()).padStart(2, "0");
    const mn = String(d.getMinutes()).padStart(2, "0");
    return `${m}-${day} ${hr}:${mn}`;
  }

  function drawEmpty(canvas, message) {
    if (canvas._chartCleanup) {
      canvas._chartCleanup();
      canvas._chartCleanup = null;
    }
    const { ctx, w, h } = prepCanvas(canvas);
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = "#5f708c";
    ctx.font = "14px ui-monospace, SFMono-Regular, Menlo, monospace";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(message || "暂无图表数据", w / 2, h / 2);
  }

  function attachScrubListeners(canvas, onX, onClear) {
    if (canvas._chartCleanup) canvas._chartCleanup();
    const getRelX = (clientX) => {
      const r = canvas.getBoundingClientRect();
      return clientX - r.left;
    };
    const onMove = (e) => onX(getRelX(e.clientX));
    const onLeave = () => onClear();
    const onTouchStart = (e) => {
      if (e.touches && e.touches.length === 1) {
        onX(getRelX(e.touches[0].clientX));
      }
    };
    const onTouchMove = (e) => {
      if (e.touches && e.touches.length === 1) {
        onX(getRelX(e.touches[0].clientX));
      }
    };
    const onTouchEnd = () => onClear();
    const onResize = () => onClear();

    canvas.addEventListener("mousemove", onMove);
    canvas.addEventListener("mouseleave", onLeave);
    canvas.addEventListener("touchstart", onTouchStart, { passive: true });
    canvas.addEventListener("touchmove", onTouchMove, { passive: true });
    canvas.addEventListener("touchend", onTouchEnd, { passive: true });
    canvas.addEventListener("touchcancel", onTouchEnd, { passive: true });
    window.addEventListener("resize", onResize);

    canvas._chartCleanup = () => {
      canvas.removeEventListener("mousemove", onMove);
      canvas.removeEventListener("mouseleave", onLeave);
      canvas.removeEventListener("touchstart", onTouchStart);
      canvas.removeEventListener("touchmove", onTouchMove);
      canvas.removeEventListener("touchend", onTouchEnd);
      canvas.removeEventListener("touchcancel", onTouchEnd);
      window.removeEventListener("resize", onResize);
    };
  }

  /**
   * Draw line chart supporting multiple series (equity vs wallet, or multi-scheme comparison).
   * Gracefully handles 1-point brand-new live instances by drawing a baseline + live marker dot.
   */
  function drawLineChart(canvas, series, opts) {
    opts = opts || {};
    const rawValid = (series || []).filter((s) => s.points && s.points.length >= 1);
    if (!rawValid.length) {
      drawEmpty(canvas, opts.emptyText || "暂无曲线数据");
      return;
    }

    // Pad 1-point series so freshly started daemons still show a crisp live baseline
    const validSeries = rawValid.map((s) => {
      if (s.points.length === 1) {
        const p = s.points[0];
        return {
          ...s,
          points: [{ ...p, ms: (p.ms || Date.now()) - 300_000 }, p],
        };
      }
      return s;
    });

    const isPct = !!opts.isPct;
    const isUnderwater = !!opts.underwater;

    let minT = Infinity, maxT = -Infinity, minY = Infinity, maxY = -Infinity;
    for (const s of validSeries) {
      for (const p of s.points) {
        if (p.ms < minT) minT = p.ms;
        if (p.ms > maxT) maxT = p.ms;
        if (p.y < minY) minY = p.y;
        if (p.y > maxY) maxY = p.y;
      }
    }
    if (isUnderwater) {
      maxY = 0;
      if (minY === 0) minY = -0.01;
    }
    if (minY === maxY) {
      const bump = isPct ? 0.005 : Math.abs(minY) * 0.005 || 10;
      minY -= bump;
      maxY += bump;
    } else {
      const span = maxY - minY;
      minY -= span * (isUnderwater ? 0.10 : 0.08);
      if (!isUnderwater) maxY += span * 0.08;
    }
    if (minT === maxT) maxT = minT + 300_000;

    function render(hoverX) {
      const { ctx, w, h } = prepCanvas(canvas);
      const compact = w < 440;
      const pad = { top: 14, right: compact ? 58 : 74, bottom: 28, left: compact ? 8 : 14 };
      ctx.clearRect(0, 0, w, h);
      const cw = Math.max(40, w - pad.left - pad.right);
      const ch = Math.max(40, h - pad.top - pad.bottom);

      const xOf = (t) => pad.left + ((t - minT) / (maxT - minT)) * cw;
      const yOf = (y) => pad.top + ((maxY - y) / (maxY - minY)) * ch;

      // Grid lines
      const yTicks = isUnderwater ? 3 : 4;
      ctx.strokeStyle = "rgba(148, 163, 184, 0.10)";
      ctx.lineWidth = 1;
      ctx.font = `${compact ? 10.5 : 12}px ui-monospace, SFMono-Regular, Menlo, monospace`;
      ctx.fillStyle = "#7687a3";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";

      const yStep = (maxY - minY) / yTicks;
      for (let i = 0; i <= yTicks; i++) {
        const ratio = i / yTicks;
        const val = maxY - ratio * (maxY - minY);
        const y = Math.round(pad.top + ratio * ch) + 0.5;
        ctx.beginPath();
        ctx.moveTo(pad.left, y);
        ctx.lineTo(w - pad.right, y);
        ctx.stroke();
        ctx.fillText(fmtCompact(val, isPct, yStep), w - pad.right + 5, y);
      }

      // Zero baseline
      if (opts.zeroLine && minY < 0 && maxY > 0) {
        const y0 = Math.round(yOf(0)) + 0.5;
        ctx.save();
        ctx.strokeStyle = "rgba(148, 163, 184, 0.30)";
        ctx.setLineDash([4, 4]);
        ctx.beginPath();
        ctx.moveTo(pad.left, y0);
        ctx.lineTo(w - pad.right, y0);
        ctx.stroke();
        ctx.restore();
      }

      // X-axis labels
      const xTicks = Math.min(compact ? 3 : 5, Math.max(2, Math.floor(cw / 120)));
      const showTime = maxT - minT < 3 * 86_400_000;
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      for (let i = 0; i <= xTicks; i++) {
        const t = minT + (i / xTicks) * (maxT - minT);
        const x = pad.left + (i / xTicks) * cw;
        const full = fmtDateShort(t);
        const label = showTime ? full : full.slice(0, 5);
        ctx.fillText(label, Math.min(w - pad.right - 26, Math.max(pad.left + 26, x)), h - pad.bottom + 7);
      }

      // Draw each series
      for (let si = 0; si < validSeries.length; si++) {
        const s = validSeries[si];
        const color = s.color || PALETTE[si % PALETTE.length];
        ctx.save();
        ctx.strokeStyle = color;
        ctx.lineWidth = s.width || 1.8;
        if (s.dashed) ctx.setLineDash([4, 4]);
        ctx.beginPath();
        for (let i = 0; i < s.points.length; i++) {
          const px = xOf(s.points[i].ms);
          const py = yOf(s.points[i].y);
          if (i === 0) ctx.moveTo(px, py);
          else ctx.lineTo(px, py);
        }
        ctx.stroke();

        if (s.fill) {
          const baseY = isUnderwater ? yOf(0) : pad.top + ch;
          ctx.lineTo(xOf(s.points[s.points.length - 1].ms), baseY);
          ctx.lineTo(xOf(s.points[0].ms), baseY);
          ctx.closePath();
          const grad = ctx.createLinearGradient(0, pad.top, 0, pad.top + ch);
          if (isUnderwater) {
            grad.addColorStop(0, "rgba(244, 63, 94, 0.05)");
            grad.addColorStop(1, "rgba(244, 63, 94, 0.28)");
          } else {
            grad.addColorStop(0, "rgba(56, 189, 248, 0.22)");
            grad.addColorStop(1, "rgba(56, 189, 248, 0.01)");
          }
          ctx.fillStyle = grad;
          ctx.fill();
        }

        // End live marker dot for short/live series
        if (opts.endDots) {
          const last = s.points[s.points.length - 1];
          ctx.setLineDash([]);
          ctx.beginPath();
          ctx.arc(xOf(last.ms), yOf(last.y), 3, 0, Math.PI * 2);
          ctx.fillStyle = color;
          ctx.fill();
        }
        ctx.restore();
      }

      // Crosshair hover / touch scrub
      if (hoverX !== null && hoverX >= pad.left && hoverX <= w - pad.right) {
        const targetT = minT + ((hoverX - pad.left) / cw) * (maxT - minT);
        ctx.save();
        ctx.strokeStyle = "rgba(226, 232, 240, 0.35)";
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(hoverX + 0.5, pad.top);
        ctx.lineTo(hoverX + 0.5, pad.top + ch);
        ctx.stroke();
        ctx.restore();

        const hits = [];
        for (let si = 0; si < validSeries.length; si++) {
          const s = validSeries[si];
          const color = s.color || PALETTE[si % PALETTE.length];
          let lo = 0, hi = s.points.length - 1;
          while (lo < hi) {
            const mid = (lo + hi) >> 1;
            if (s.points[mid].ms < targetT) lo = mid + 1;
            else hi = mid;
          }
          const pt = s.points[lo];
          if (pt) {
            const px = xOf(pt.ms);
            const py = yOf(pt.y);
            ctx.beginPath();
            ctx.arc(px, py, 3.8, 0, Math.PI * 2);
            ctx.fillStyle = color;
            ctx.fill();
            hits.push({ name: s.name, point: pt, color });
          }
        }
        if (opts.onHover) opts.onHover(hits);
      } else if (opts.onHover) {
        opts.onHover(null);
      }
    }

    render(null);
    attachScrubListeners(canvas, (x) => render(x), () => render(null));
  }

  /**
   * Draw OHLC candlestick chart with trade entry/exit/SL markers + touch scrub.
   */
  function drawKlineChart(canvas, bars, trade, opts) {
    opts = opts || {};
    if (!bars || !bars.length) {
      drawEmpty(canvas, "未找到该标的/时间段的本地 K 线缓存");
      return;
    }

    let minP = Infinity, maxP = -Infinity, maxV = 0;
    for (const b of bars) {
      if (b.l < minP) minP = b.l;
      if (b.h > maxP) maxP = b.h;
      if (b.v > maxV) maxV = b.v;
    }
    const levels = [trade.entry_px, trade.exit_px, trade.initial_sl, trade.final_sl].filter(
      (v) => typeof v === "number" && isFinite(v) && v > 0
    );
    for (const lv of levels) {
      if (lv < minP) minP = lv;
      if (lv > maxP) maxP = lv;
    }
    const span = maxP - minP || Math.abs(maxP) * 0.02 || 1;
    minP -= span * 0.06;
    maxP += span * 0.06;

    function nearestIdx(ms) {
      if (!ms) return -1;
      let best = 0, bestDiff = Infinity;
      for (let i = 0; i < bars.length; i++) {
        const d = Math.abs(bars[i].t - ms);
        if (d < bestDiff) { bestDiff = d; best = i; }
      }
      return best;
    }
    const entryIdx = nearestIdx(trade.entry_ms);
    const exitIdx = nearestIdx(trade.exit_ms);

    let lastPad = { left: 12, right: 72 };
    function render(hoverIdx) {
      const { ctx, w, h } = prepCanvas(canvas);
      const compact = w < 440;
      const pad = { top: 18, right: compact ? 62 : 82, bottom: 28, left: compact ? 8 : 12 };
      lastPad = pad;
      ctx.clearRect(0, 0, w, h);
      const cw = Math.max(40, w - pad.left - pad.right);
      const ch = Math.max(40, h - pad.top - pad.bottom);
      const priceH = ch * 0.80;
      const volH = ch * 0.16;
      const step = cw / bars.length;
      const bodyW = Math.max(2, Math.min(10, step * 0.65));

      const xOf = (i) => pad.left + (i + 0.5) * step;
      const yOf = (p) => pad.top + ((maxP - p) / (maxP - minP)) * priceH;

      // Grid
      ctx.strokeStyle = "rgba(148, 163, 184, 0.10)";
      ctx.lineWidth = 1;
      ctx.font = `${compact ? 10.5 : 12}px ui-monospace, SFMono-Regular, Menlo, monospace`;
      ctx.fillStyle = "#7687a3";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      for (let i = 0; i <= 4; i++) {
        const p = maxP - (i / 4) * (maxP - minP);
        const y = Math.round(pad.top + (i / 4) * priceH) + 0.5;
        ctx.beginPath();
        ctx.moveTo(pad.left, y);
        ctx.lineTo(w - pad.right, y);
        ctx.stroke();
        ctx.fillText(p >= 1000 ? p.toFixed(1) : p.toFixed(3), w - pad.right + 5, y);
      }

      // Highlight holding window
      if (entryIdx >= 0 && exitIdx >= entryIdx) {
        const x1 = xOf(entryIdx);
        const x2 = xOf(exitIdx);
        const isWin = (trade.net_pnl || 0) >= 0;
        ctx.fillStyle = isWin ? "rgba(16, 185, 129, 0.07)" : "rgba(244, 63, 94, 0.07)";
        ctx.fillRect(x1, pad.top, Math.max(2, x2 - x1), priceH);
      }

      // Candles & volume
      for (let i = 0; i < bars.length; i++) {
        const b = bars[i];
        const x = xOf(i);
        const up = b.c >= b.o;
        const col = up ? "#10b981" : "#f43f5e";
        ctx.strokeStyle = col;
        ctx.fillStyle = col;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(x, yOf(b.h));
        ctx.lineTo(x, yOf(b.l));
        ctx.stroke();

        const yO = yOf(b.o);
        const yC = yOf(b.c);
        const top = Math.min(yO, yC);
        const bh = Math.max(1.5, Math.abs(yC - yO));
        ctx.fillRect(x - bodyW / 2, top, bodyW, bh);

        if (maxV > 0) {
          const vh = (b.v / maxV) * volH;
          ctx.fillStyle = up ? "rgba(16, 185, 129, 0.28)" : "rgba(244, 63, 94, 0.28)";
          ctx.fillRect(x - bodyW / 2, pad.top + ch - vh, bodyW, vh);
        }
      }

      // Horizontal price guides with automatic label de-collision
      const placedLabelYs = [];
      function drawGuide(price, color, label) {
        if (typeof price !== "number" || !isFinite(price) || price <= 0) return;
        const y = Math.round(yOf(price)) + 0.5;
        ctx.save();
        ctx.strokeStyle = color;
        ctx.setLineDash([4, 4]);
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.moveTo(pad.left, y);
        ctx.lineTo(w - pad.right, y);
        ctx.stroke();

        let labelY = y - 6;
        let alignLeft = false;
        for (const prevY of placedLabelYs) {
          if (Math.abs(labelY - prevY) < 15) {
            alignLeft = true;
            break;
          }
        }
        if (!alignLeft) placedLabelYs.push(labelY);
        ctx.fillStyle = color;
        ctx.font = `${compact ? 10.5 : 11.5}px ui-monospace, SFMono-Regular, Menlo, monospace`;
        if (alignLeft) {
          ctx.textAlign = "left";
          ctx.fillText(`${label} ${price}`, pad.left + 6, Math.max(pad.top + 10, labelY));
        } else {
          ctx.textAlign = "right";
          ctx.fillText(`${label} ${price}`, w - pad.right - 4, Math.max(pad.top + 10, labelY));
        }
        ctx.restore();
      }
      drawGuide(trade.initial_sl, "#f43f5e", "INIT SL");
      if (trade.final_sl && trade.final_sl !== trade.initial_sl) {
        drawGuide(trade.final_sl, "#f59e0b", "FINAL SL");
      }
      drawGuide(trade.entry_px, "#38bdf8", "ENTRY");
      drawGuide(trade.exit_px, "#a78bfa", "EXIT");

      // Entry / Exit markers
      if (entryIdx >= 0 && trade.entry_px) {
        const ex = xOf(entryIdx);
        const ey = yOf(trade.entry_px);
        ctx.fillStyle = "#38bdf8";
        ctx.beginPath();
        if (trade.side === "short") {
          ctx.moveTo(ex, ey + 7);
          ctx.lineTo(ex - 6, ey - 5);
          ctx.lineTo(ex + 6, ey - 5);
        } else {
          ctx.moveTo(ex, ey - 7);
          ctx.lineTo(ex - 6, ey + 5);
          ctx.lineTo(ex + 6, ey + 5);
        }
        ctx.closePath();
        ctx.fill();
      }
      if (exitIdx >= 0 && trade.exit_px) {
        const xx = xOf(exitIdx);
        const xy = yOf(trade.exit_px);
        ctx.fillStyle = "#a78bfa";
        ctx.beginPath();
        ctx.arc(xx, xy, 5, 0, Math.PI * 2);
        ctx.fill();
        ctx.strokeStyle = "#0b0e14";
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }

      // X-axis timestamps
      ctx.fillStyle = "#7687a3";
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      const xTicks = Math.min(compact ? 3 : 6, Math.max(2, Math.floor(cw / 130)));
      for (let i = 0; i <= xTicks; i++) {
        const idx = Math.min(bars.length - 1, Math.floor((i / xTicks) * (bars.length - 1)));
        ctx.fillText(fmtDateShort(bars[idx].t), Math.min(w - pad.right - 34, Math.max(pad.left + 34, xOf(idx))), h - pad.bottom + 7);
      }

      // Hover crosshair
      if (hoverIdx !== null && hoverIdx >= 0 && hoverIdx < bars.length) {
        const x = xOf(hoverIdx);
        ctx.save();
        ctx.strokeStyle = "rgba(226, 232, 240, 0.35)";
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(x, pad.top);
        ctx.lineTo(x, pad.top + ch);
        ctx.stroke();
        ctx.restore();
        if (opts.onHover) opts.onHover(bars[hoverIdx]);
      } else if (opts.onHover) {
        opts.onHover(null);
      }
    }

    render(null);
    attachScrubListeners(
      canvas,
      (relX) => {
        const r = canvas.getBoundingClientRect();
        const cw = Math.max(40, r.width - lastPad.left - lastPad.right);
        const idx = Math.floor(((relX - lastPad.left) / cw) * bars.length);
        render(idx >= 0 && idx < bars.length ? idx : null);
      },
      () => render(null)
    );
  }

  global.AGYCharts = { PALETTE, drawLineChart, drawKlineChart, drawEmpty, fmtDateShort };
})(window);
