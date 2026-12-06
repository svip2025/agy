(function () {
  "use strict";

  const VIEW_META = {
    overview: ["总览与状态", "监控进程心跳、Bybit 模拟盘权益曲线、双账本资金与回撤刹车状态"],
    compare: ["多方案对比", "同图对比各前推方案收益率曲线、当前持仓与历史平仓记录"],
    live: ["实盘详情", "E0 / B4 独立账本、挂单 Pending OCO、追踪止损、滚仓与冷却期"],
    logs: ["实时日志流", "支持 SSE 实时增量追踪、级别着色与关键词/正则检索"],
    backtests: ["回测分析对比", "资金曲线、水下回撤、多组归一化叠加与本地 K 线交易复盘"],
  };

  const state = {
    activeView: "overview",
    autoPoll: true,
    pollTimer: null,
    status: null,
    live: null,
    showBacktests: false,
    selectedInstanceId: null,
    // Live equity series
    ovChartMode: "total", // total | books | ret
    ovChartRange: "all",
    ovEquitySeries: null,
    cmpChartMode: "ret", // ret | equity
    cmpChartRange: "all",
    cmpEquityMap: {},
    cmpHiddenSchemes: new Set(),
    // Backtests
    backtests: [],
    selectedRunId: null,
    selectedBook: "combined",
    metricMode: "equity",
    currentDetail: null,
    compareIds: new Set(),
    compareCache: {},
    btKindFilter: "all",
    btSort: "mtime",
    btSearch: "",
    // Logs
    logFile: "",
    logLevel: "all",
    logQuery: "",
    logRegex: false,
    logLines: 500,
    logEntries: [],
    logAutoScroll: true,
    logWrap: true,
    logEventSource: null,
    // K-line modal
    activeTrade: null,
    klineInterval: "1h",
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtNum(v, digits = 2) {
    if (v == null || !isFinite(Number(v))) return "--";
    return Number(v).toLocaleString("en-US", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  function fmtSigned(v, digits = 2, prefix = "") {
    if (v == null || !isFinite(Number(v))) return "--";
    const n = Number(v);
    const sign = n > 0 ? "+" : "";
    return `${sign}${prefix}${fmtNum(n, digits)}`;
  }

  function fmtPct(v, digits = 2, signed = false) {
    if (v == null || !isFinite(Number(v))) return "--";
    const n = Number(v) * 100;
    const sign = signed && n > 0 ? "+" : "";
    return `${sign}${n.toFixed(digits)}%`;
  }

  function fmtBytes(bytes) {
    if (bytes == null) return "--";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  function fmtDuration(sec) {
    if (sec == null || !isFinite(Number(sec))) return "--";
    const s = Math.max(0, Math.floor(Number(sec)));
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    if (d > 0) return `${d}d ${h}h`;
    if (h > 0) return `${h}h ${m}m`;
    if (m > 0) return `${m}m ${r}s`;
    return `${r}s`;
  }

  function fmtMs(ms) {
    if (!ms) return "--";
    const d = new Date(Number(ms));
    if (isNaN(d.getTime())) return "--";
    const pad = (x) => String(x).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function fmtTimeShort(iso) {
    if (!iso) return "--";
    return String(iso).slice(5, 16).replace("T", " ");
  }

  function clsSign(v) {
    if (v == null || !isFinite(Number(v)) || Number(v) === 0) return "";
    return Number(v) > 0 ? "pos" : "neg";
  }

  async function apiGet(url) {
    const res = await fetch(url, { cache: "no-store" });
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const body = await res.json();
        if (body && body.error) msg = body.error;
      } catch (_) {}
      throw new Error(msg);
    }
    return res.json();
  }

  function shortInstName(instOrId) {
    const id = typeof instOrId === "string" ? instOrId : instOrId?.id || "twobook";
    return id === "twobook" ? "主实例 (Bybit)" : id.replace(/^twobook_/, "");
  }

  function instanceChipLabel(inst) {
    const id = inst?.id || "twobook";
    const tag = id === "twobook" ? "主实例" : id.replace(/^twobook_/, "");
    const preset = inst?.sizing_preset || inst?.heartbeat?.sizing_preset || "";
    const roll = inst?.b4_mo_roll ? "+Mo" : "";
    return preset ? `${tag} · ${preset}${roll}` : tag;
  }

  function getTwobookInstances() {
    if (Array.isArray(state.live?.twobook_instances) && state.live.twobook_instances.length) {
      return state.live.twobook_instances;
    }
    return state.live?.twobook ? [state.live.twobook] : [];
  }

  function getActiveTwobook() {
    const list = getTwobookInstances();
    if (!list.length) return null;
    if (state.selectedInstanceId) {
      const hit = list.find((x) => x.id === state.selectedInstanceId);
      if (hit) return hit;
    }
    return list.find((x) => x.id === "twobook") || list[0];
  }

  function getPrimaryBybitInstance() {
    const list = getTwobookInstances().filter((x) => x && x.available);
    if (!list.length) return null;
    if (state.selectedInstanceId) {
      const picked = list.find((x) => x.id === state.selectedInstanceId);
      if (picked) return picked;
    }
    return (
      list.find((x) => x.id === "twobook") ||
      list.find((x) => !String(x.exchange || "").startsWith("paper")) ||
      list[0]
    );
  }

  // ---------------- View Switching ----------------

  function switchView(view) {
    if (view === "backtests" && !state.showBacktests) {
      view = "overview";
    }
    state.activeView = view;
    document.querySelectorAll(".nav-item, .m-tab").forEach((el) => {
      el.classList.toggle("active", el.dataset.view === view);
    });
    document.querySelectorAll(".view").forEach((el) => {
      el.classList.toggle("active", el.id === `view-${view}`);
    });
    const meta = VIEW_META[view] || ["AGY Monitor", ""];
    $("page-title").textContent = meta[0];
    $("page-subtitle").textContent = meta[1];

    if (view === "overview") {
      requestAnimationFrame(() => renderOverviewChart());
    } else if (view === "compare") {
      renderCompareView();
      refreshCompareEquity();
    } else if (view === "logs") {
      populateLogFiles();
      if (state.logFile && !state.logEntries.length) loadLogTail();
    } else if (view === "backtests") {
      if (!state.backtests.length) {
        loadBacktests();
      } else if (state.currentDetail) {
        requestAnimationFrame(() => renderDetailCharts());
      }
    }
    window.scrollTo({ top: 0, behavior: "instant" });
  }

  // ---------------- Status, Live & Equity Polling ----------------

  async function refreshRuntime() {
    try {
      const [status, live] = await Promise.all([apiGet("/api/status"), apiGet("/api/live")]);
      state.status = status;
      state.live = live;

      // Feature toggle for backtests (auto-hidden on VPS with 0 runs)
      const showBT = Boolean(status.features ? status.features.backtests : (status.counts?.backtest_runs || 0) > 0);
      applyBacktestsVisibility(showBT);

      const now = new Date();
      const tStr = now.toTimeString().slice(0, 8);
      $("last-sync-time").textContent = tStr;
      $("mobile-sync-time").textContent = tStr.slice(0, 5);
      updatePollIndicators();

      renderTopStatus();
      renderOverview();
      renderCompareView();
      renderLive();
      populateLogFiles();

      // Refresh equity curves for active chart panels
      refreshOverviewEquity();
      if (state.activeView === "compare") {
        refreshCompareEquity();
      }
      if (showBT && !state.backtests.length) {
        loadBacktests();
      }
    } catch (ex) {
      $("top-overall-text").textContent = `接口异常`;
      $("top-overall-dot").className = "dot dot-red";
    }
  }

  function applyBacktestsVisibility(show) {
    state.showBacktests = show;
    const navBtn = $("nav-item-backtests");
    const mBtn = $("m-tab-backtests");
    const ovPanel = $("ov-runs-panel");
    if (navBtn) navBtn.style.display = show ? "" : "none";
    if (mBtn) mBtn.style.display = show ? "" : "none";
    if (ovPanel) ovPanel.style.display = show ? "" : "none";
    if (!show && state.activeView === "backtests") {
      switchView("overview");
    }
  }

  function updatePollIndicators() {
    $("btn-toggle-poll").textContent = state.autoPoll ? "自动 5s" : "已暂停";
    const mDot = $("mobile-poll-dot");
    if (mDot) {
      mDot.className = state.autoPoll ? "dot dot-green" : "dot dot-amber";
    }
  }

  async function refreshOverviewEquity() {
    const target = getPrimaryBybitInstance();
    if (!target) {
      state.ovEquitySeries = null;
      renderOverviewChart();
      return;
    }
    try {
      const qs = new URLSearchParams({
        instance: target.id,
        range: state.ovChartRange,
        max_points: "400",
      });
      const res = await apiGet(`/api/live/equity?${qs.toString()}`);
      state.ovEquitySeries = (res.instances || [])[0] || null;
      if (state.activeView === "overview") {
        renderOverviewChart();
      }
    } catch (_) {}
  }

  async function refreshCompareEquity() {
    try {
      const qs = new URLSearchParams({
        instance: "all",
        range: state.cmpChartRange,
        max_points: "400",
      });
      const res = await apiGet(`/api/live/equity?${qs.toString()}`);
      const map = {};
      for (const item of res.instances || []) {
        map[item.id] = item;
      }
      state.cmpEquityMap = map;
      if (state.activeView === "compare") {
        renderCompareChart();
      }
    } catch (_) {}
  }

  function renderTopStatus() {
    const st = state.status;
    if (!st) return;
    const map = {
      online: ["在线", "dot-green", "online", "LIVE"],
      backoff: ["退避中", "dot-amber", "backoff", "BACKOFF"],
      stale: ["超时", "dot-amber", "stale", "STALE"],
      idle: ["空闲", "dot", "", "IDLE"],
    };
    const [label, dotCls, badgeCls, badgeText] = map[st.overall] || map.idle;
    $("top-overall-dot").className = `dot ${dotCls}`;
    $("top-overall-text").textContent = label;
    const bOverall = $("nav-badge-overall");
    bOverall.textContent = badgeText;
    bOverall.className = `nav-badge ${badgeCls}`;
    const mDot = $("m-dot-overall");
    if (mDot) mDot.className = `m-tab-dot ${badgeCls}`;

    const tbInstances = getTwobookInstances().filter((x) => x && x.available);
    const tbOpenPos = tbInstances.reduce((acc, inst) => acc + (inst?.combined?.open_positions || 0), 0);
    const openPos = tbOpenPos + (state.live?.legacy?.state?.positions?.length || 0);
    const logCnt = st.counts?.log_files || 0;
    const runCnt = st.counts?.backtest_runs || 0;

    $("nav-badge-schemes").textContent = String(tbInstances.length);
    $("nav-badge-pos").textContent = String(openPos);
    $("nav-badge-logs").textContent = String(logCnt);
    $("nav-badge-runs").textContent = String(runCnt);

    setMobileBadge("m-badge-schemes", tbInstances.length);
    setMobileBadge("m-badge-pos", openPos);
    setMobileBadge("m-badge-logs", logCnt);
    setMobileBadge("m-badge-runs", runCnt);
  }

  function setMobileBadge(id, count) {
    const el = $(id);
    if (!el) return;
    el.textContent = String(count);
    el.classList.toggle("zero", !count);
  }

  // ---------------- Render Overview ----------------

  function renderProcessCard(title, sub, p, extras) {
    const stMap = {
      online: ["在线", "pill-green", "online"],
      stale: ["陈旧", "pill-amber", "stale"],
      offline: ["离线", "", "offline"],
    };
    const [text, pillCls, cardCls] = stMap[p.status] || stMap.offline;
    const kvHtml = extras
      .map(([k, v]) => `<div class="proc-kv"><span>${esc(k)}</span><span class="mono">${esc(v)}</span></div>`)
      .join("");
    const errHtml = p.last_error
      ? `<div class="pill pill-red" style="justify-content:flex-start;border-radius:6px;white-space:normal;">${esc(p.last_error)}</div>`
      : "";
    return `
      <div class="proc-card ${cardCls}">
        <div class="proc-top">
          <div style="min-width:0;">
            <div class="proc-title">${esc(title)}</div>
            <div class="panel-sub">${esc(sub)}</div>
          </div>
          <span class="pill ${pillCls}">${text}</span>
        </div>
        <div class="proc-meta">${kvHtml}</div>
        ${errHtml}
      </div>
    `;
  }

  function renderOverviewChart() {
    const s = state.ovEquitySeries;
    const canvas = $("canvas-ov-equity");
    const ddWrap = $("ov-dd-wrap");
    if (!canvas) return;
    if (!s || !s.points || !s.points.length) {
      $("ov-chart-title").textContent = "Bybit 模拟盘权益曲线";
      $("ov-chart-sub").textContent = "等待实例心跳与净值采样（启动后每 5 分钟及平仓自动记录）";
      $("ov-eq-hover-info").textContent = "暂无采样点";
      ddWrap.style.display = "none";
      window.AGYCharts.drawEmpty(canvas, "等待运行实例写入净值数据");
      return;
    }

    const name = shortInstName(s.id);
    const presetTag = `${s.sizing_preset || ""}${s.b4_mo_roll ? " + MoRoll" : ""}`;
    $("ov-chart-title").textContent = `${name} 权益曲线`;
    $("ov-chart-sub").textContent = `${s.exchange || "-"} · ${presetTag} · ${s.source === "equity_jsonl" ? "历史采样" : "实时合成"} (${s.total_points} 点)`;

    const pts = s.points;
    const mode = state.ovChartMode;
    let series = [];
    let isPct = false;

    if (mode === "total") {
      $("ov-chart-legend").innerHTML = `<span class="cyan">● 总权益(含金库)</span> <span class="dim" style="margin-left:8px;">--- 钱包(含金库)</span>`;
      series = [
        { name: "总权益", color: "#38bdf8", fill: true, points: pts.map((p) => ({ ms: p.ms, t: p.t, y: p.total_eq, raw: p })) },
        { name: "钱包", color: "#94a3b8", dashed: true, width: 1.25, points: pts.map((p) => ({ ms: p.ms, t: p.t, y: (p.wallet || 0) + (p.vault || 0), raw: p })) },
      ];
    } else if (mode === "books") {
      $("ov-chart-legend").innerHTML = `<span class="cyan">● Book A · E0</span> <span class="violet" style="margin-left:8px;">● Book B · B4</span>`;
      series = [
        { name: "E0", color: "#38bdf8", points: pts.map((p) => ({ ms: p.ms, t: p.t, y: p.e0_eq, raw: p })) },
        { name: "B4", color: "#a78bfa", points: pts.map((p) => ({ ms: p.ms, t: p.t, y: p.b4_eq, raw: p })) },
      ];
    } else {
      isPct = true;
      $("ov-chart-legend").innerHTML = `<span class="cyan">● 合并收益率%</span> <span class="pos" style="margin-left:8px;">● E0%</span> <span class="violet" style="margin-left:8px;">● B4%</span>`;
      series = [
        { name: "合并", color: "#38bdf8", fill: true, points: pts.map((p) => ({ ms: p.ms, t: p.t, y: p.ret_pct, raw: p })) },
        { name: "E0", color: "#10b981", width: 1.3, points: pts.map((p) => ({ ms: p.ms, t: p.t, y: p.e0_ret_pct, raw: p })) },
        { name: "B4", color: "#a78bfa", width: 1.3, points: pts.map((p) => ({ ms: p.ms, t: p.t, y: p.b4_ret_pct, raw: p })) },
      ];
    }

    const latest = pts[pts.length - 1];
    const defaultHint = `最新 ${fmtNum(latest.total_eq)} (${fmtPct(latest.ret_pct, 2, true)})`;
    $("ov-eq-hover-info").textContent = defaultHint;

    window.AGYCharts.drawLineChart(canvas, series, {
      isPct,
      zeroLine: isPct,
      endDots: pts.length <= 24,
      onHover: (hits) => {
        if (!hits || !hits.length) {
          $("ov-eq-hover-info").textContent = defaultHint;
          return;
        }
        const raw = hits[0].point.raw;
        $("ov-eq-hover-info").textContent = `${fmtTimeShort(raw.t)} | 总 ${fmtNum(raw.total_eq)} (${fmtPct(raw.ret_pct, 2, true)}) | E0 ${fmtNum(raw.e0_eq)} / B4 ${fmtNum(raw.b4_eq)}`;
      },
    });

    // Show underwater drawdown chart when meaningful drawdown exists
    const minDd = Math.min(...pts.map((p) => p.dd_pct || 0));
    if (minDd < -0.0005) {
      ddWrap.style.display = "block";
      const ddPts = pts.map((p) => ({ ms: p.ms, t: p.t, y: p.dd_pct, raw: p }));
      window.AGYCharts.drawLineChart(
        $("canvas-ov-dd"),
        [{ name: "回撤", color: "#f43f5e", fill: true, points: ddPts }],
        {
          isPct: true,
          underwater: true,
          onHover: (hits) => {
            if (!hits || !hits.length) {
              $("ov-dd-hover-info").textContent = `最大回撤 ${fmtPct(minDd, 2)}`;
              return;
            }
            const raw = hits[0].point.raw;
            $("ov-dd-hover-info").textContent = `${fmtTimeShort(raw.t)} | DD ${fmtPct(raw.dd_pct, 2)}`;
          },
        }
      );
      $("ov-dd-hover-info").textContent = `最大回撤 ${fmtPct(minDd, 2)}`;
    } else {
      ddWrap.style.display = "none";
    }
  }

  function renderOverview() {
    const st = state.status;
    if (!st) return;

    const tbList = Array.isArray(st.processes.twobook_instances) && st.processes.twobook_instances.length
      ? st.processes.twobook_instances
      : [st.processes.twobook];
    const dm = st.processes.daemon;
    const ob = st.processes.observe;

    const tbCardsHtml = tbList
      .map((tb) => {
        const title = tb.id && tb.id !== "twobook" ? tb.tag || tb.id : "Bybit 主实例";
        const sub = tb.id && tb.id !== "twobook" ? `twobook_daemon (--tag ${tb.tag || tb.id})` : "bot.twobook_daemon";
        const presetLabel = `${tb.sizing_preset || "-"}${tb.b4_mo_roll ? "+Mo" : ""}`;
        return renderProcessCard(title, sub, tb, [
          ["延迟", tb.age_sec != null ? `${tb.age_sec}s` : "--"],
          ["运行", fmtDuration(tb.uptime_sec)],
          ["模式", tb.exchange ? `${tb.exchange}${tb.dry_run ? "(D)" : ""}` : "--"],
          ["方案", presetLabel],
        ]);
      })
      .join("");

    const extraCardsHtml =
      (dm && dm.status && dm.status !== "offline"
        ? renderProcessCard("21.2 守护进程", "bot.daemon", dm, [
            ["延迟", dm.age_sec != null ? `${dm.age_sec}s` : "--"],
            ["PID", dm.pid ? `${dm.pid}` : "--"],
          ])
        : "") +
      (ob && ob.status && ob.status !== "offline"
        ? renderProcessCard("行情观测循环", "bot.observe", ob, [
            ["延迟", ob.age_sec != null ? `${ob.age_sec}s` : "--"],
            ["阶段", ob.stage || "--"],
          ])
        : "");

    $("overview-process-grid").innerHTML = tbCardsHtml + extraCardsHtml;

    // TwoBook Equity & Brake Panel
    const allInst = getTwobookInstances().filter((x) => x && x.available && x.combined);
    const tbLive = getActiveTwobook();
    if (tbLive && tbLive.available && tbLive.combined) {
      const c = tbLive.combined;
      const e0 = tbLive.e0;
      const b4 = tbLive.b4;
      const cmpHtml = allInst.length > 1
        ? renderInstancesComparisonBlock(allInst, tbLive.id, "pick")
        : "";
      $("ov-tb-sub").textContent = `当前聚焦: ${shortInstName(tbLive)} · ${tbLive.exchange || "-"} · 更新于 ${fmtTimeShort(tbLive.updated_at)}`;
      $("ov-tb-badges").innerHTML = `
        <span class="pill pill-cyan">${esc(tbLive.sizing_preset || "-")}${tbLive.b4_mo_roll ? " + MoRoll" : ""}</span>
        ${allInst.length > 1 ? `<button class="btn btn-ghost btn-sm" id="btn-ov-goto-cmp">方案对比 (${allInst.length}) →</button>` : ""}
        ${tbLive.meta?.recovered_from_bak ? '<span class="pill pill-amber">.bak 恢复</span>' : ""}
      `;
      $("ov-tb-body").innerHTML = `
        ${cmpHtml}
        <div class="kpi-grid">
          <div class="kpi-card">
            <div class="kpi-label">总权益（含金库）</div>
            <div class="kpi-value">${fmtNum(c.total_with_vault)}</div>
            <div class="kpi-sub ${clsSign(c.return_pct)}">${fmtPct(c.return_pct, 2, true)} vs ${fmtNum(c.starting_equity, 0)}</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">交易钱包 Wallet</div>
            <div class="kpi-value">${fmtNum(c.wallet)}</div>
            <div class="kpi-sub">已实现 ${fmtSigned(c.realized_pnl)}</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">实时浮盈 Unrealized</div>
            <div class="kpi-value ${clsSign(c.unrealized_pnl)}">${fmtSigned(c.unrealized_pnl)}</div>
            <div class="kpi-sub">持仓 ${c.open_positions} 笔</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">Vault 利润金库</div>
            <div class="kpi-value cyan">${fmtNum(c.vault_reserved)}</div>
            <div class="kpi-sub">手续费 ${fmtNum(c.fees_paid)}</div>
          </div>
        </div>
        <div class="grid grid-2">
          ${renderBookBrakeBox("Book A · E0（压缩突破 + 4H 吊灯）", e0, "cyan", tbLive.book_sizing_configs?.e0 || tbLive.sizing_config)}
          ${renderBookBrakeBox("Book B · B4（DIR + 4H PB + D1CH）", b4, "violet", tbLive.book_sizing_configs?.b4 || tbLive.sizing_config)}
        </div>
      `;
      const gotoCmp = $("btn-ov-goto-cmp");
      if (gotoCmp) gotoCmp.addEventListener("click", () => switchView("compare"));
      $("ov-tb-body").querySelectorAll("[data-pick-inst]").forEach((el) => {
        el.addEventListener("click", () => {
          state.selectedInstanceId = el.dataset.pickInst;
          renderOverview();
          renderLive();
          refreshOverviewEquity();
        });
      });
    } else {
      $("ov-tb-sub").textContent = "runtime/twobook_state.json 尚未生成";
      $("ov-tb-badges").innerHTML = "";
      $("ov-tb-body").innerHTML = `
        <div class="empty-state">
          <strong>双账本前推引擎当前未在本地运行</strong>
          面板会自动监听 <code>runtime/twobook_state.json</code> 与 <code>runtime/twobook_heartbeat.json</code>；如需只读观察行情可先运行：
          <br /><code>python3 -m bot.observe --cycles 10</code>
        </div>
      `;
    }

    // Backoff & Notify
    const backoffs = st.backoffs || [];
    const notify = st.notify || {};
    const backoffHtml = backoffs.length
      ? backoffs
          .map(
            (b) => `
          <div class="proc-kv" style="padding:5px 0;border-bottom:1px solid var(--border);">
            <span class="mono">${esc(b.file)}</span>
            <span class="pill ${b.active ? "pill-red" : "pill-green"}">
              ${b.active ? `退避剩余 ${b.remaining_sec}s` : "正常"}
            </span>
          </div>`
          )
          .join("")
      : `<div class="dim" style="padding:4px 0;">未检测到限频退避文件（无 418/429 封禁记录）</div>`;

    const notifyHtml = `
      <div class="proc-meta" style="margin-top:10px;">
        <div class="proc-kv"><span>Webhook</span><span class="pill ${notify.webhook_configured ? "pill-green" : ""}">${notify.webhook_configured ? "已配置" : "未配置"}</span></div>
        <div class="proc-kv"><span>待重试告警</span><span class="mono ${notify.pending_alerts_count ? "warn" : ""}">${notify.pending_alerts_count || 0}</span></div>
        <div class="proc-kv"><span>最近快照</span><span class="mono">${esc(fmtTimeShort(notify.snapshot_time))}</span></div>
        <div class="proc-kv"><span>告警历史</span><span class="mono">${notify.recent_alerts_count || 0} 条</span></div>
      </div>
    `;
    $("ov-alerts-body").innerHTML = backoffHtml + notifyHtml;

    // Config & Workspace Summary
    const cfg = st.config || {};
    const safeEnv = cfg.safe_env || {};
    const envKeys = Object.keys(safeEnv);
    const envHtml = envKeys.length
      ? envKeys
          .map((k) => `<div class="proc-kv"><span>${esc(k)}</span><span class="mono">${esc(safeEnv[k])}</span></div>`)
          .join("")
      : `<div class="dim">未检测到 config/.env（只读观测与本地回测无需密钥）</div>`;

    $("ov-config-body").innerHTML = `
      <div class="proc-meta" style="margin-bottom:10px;">
        <div class="proc-kv"><span>.env 配置</span><span class="pill ${cfg.env_exists ? "pill-green" : ""}">${cfg.env_exists ? "存在" : "未创建"}</span></div>
        <div class="proc-kv"><span>运行实例</span><span class="mono">${allInst.length} 套</span></div>
        <div class="proc-kv"><span>日志文件</span><span class="mono">${st.counts?.log_files || 0} 份</span></div>
        <div class="proc-kv"><span>回测 / K线</span><span class="mono">${st.counts?.backtest_runs || 0} / ${st.counts?.kline_files || 0}</span></div>
      </div>
      <div class="proc-meta">${envHtml}</div>
    `;

    if (state.showBacktests) renderOverviewRuns();
  }

  function renderInstancesComparisonBlock(allInst, activeId, clickMode) {
    const attr = clickMode === "goto-live" ? "data-goto-live" : "data-pick-inst";
    const tableHtml = `
      <div class="table-wrap desktop-table" style="margin-bottom:12px;">
        <table>
          <thead>
            <tr>
              <th>方案 / 实例</th><th>交易所</th><th>策略 Preset</th>
              <th class="num">E0 权益</th><th class="num">B4 权益</th><th class="num">总权益(含金库)</th>
              <th class="num">收益率</th><th class="num">Slot(E0/B4)</th>
              <th class="num">回撤(E0/B4)</th><th class="num">持仓 / 成交</th>
            </tr>
          </thead>
          <tbody>
            ${allInst
              .map((inst) => {
                const ic = inst.combined;
                const ie0 = inst.e0;
                const ib4 = inst.b4;
                const activeCls = activeId && inst.id === activeId ? "selected" : "";
                const presetTxt = `${inst.sizing_preset || "-"}${inst.b4_mo_roll ? " +Mo" : ""}`;
                return `
                <tr class="clickable ${activeCls}" ${attr}="${esc(inst.id)}">
                  <td class="mono"><strong>${esc(shortInstName(inst))}</strong></td>
                  <td><span class="pill ${String(inst.exchange || "").startsWith("paper") ? "pill-violet" : "pill-cyan"}">${esc(inst.exchange || "-")}</span></td>
                  <td><span class="pill">${esc(presetTxt)}</span></td>
                  <td class="num">${fmtNum(ie0.equity)}</td>
                  <td class="num">${fmtNum(ib4.equity)}</td>
                  <td class="num"><strong>${fmtNum(ic.total_with_vault)}</strong></td>
                  <td class="num ${clsSign(ic.return_pct)}">${fmtPct(ic.return_pct, 2, true)}</td>
                  <td class="num mono">${fmtNum(ie0.slot_usdc, 0)} / ${fmtNum(ib4.slot_usdc, 0)}</td>
                  <td class="num mono">${((ie0.drawdown_pct || 0) * 100).toFixed(1)}% / ${((ib4.drawdown_pct || 0) * 100).toFixed(1)}%</td>
                  <td class="num">${ic.open_positions} / ${ic.trade_count}</td>
                </tr>`;
              })
              .join("")}
          </tbody>
        </table>
      </div>
    `;

    const cardsHtml = `
      <div class="m-card-list" style="margin-bottom:12px;">
        ${allInst
          .map((inst) => {
            const ic = inst.combined;
            const ie0 = inst.e0;
            const ib4 = inst.b4;
            const activeCls = activeId && inst.id === activeId ? "selected" : "";
            const presetTxt = `${inst.sizing_preset || "-"}${inst.b4_mo_roll ? "+Mo" : ""}`;
            return `
            <div class="m-card clickable ${activeCls}" ${attr}="${esc(inst.id)}">
              <div class="m-card-row">
                <div style="display:flex;align-items:center;gap:6px;min-width:0;">
                  <strong class="mono">${esc(shortInstName(inst))}</strong>
                  <span class="pill ${String(inst.exchange || "").startsWith("paper") ? "pill-violet" : "pill-cyan"}">${esc(presetTxt)}</span>
                </div>
                <strong class="mono ${clsSign(ic.return_pct)}">${fmtPct(ic.return_pct, 2, true)}</strong>
              </div>
              <div class="m-card-grid">
                <div class="m-kv"><span>总权益</span><span>${fmtNum(ic.total_with_vault)}</span></div>
                <div class="m-kv"><span>持仓/成交</span><span>${ic.open_positions} / ${ic.trade_count}</span></div>
                <div class="m-kv"><span>E0 / B4</span><span>${fmtNum(ie0.equity, 0)} / ${fmtNum(ib4.equity, 0)}</span></div>
                <div class="m-kv"><span>回撤</span><span>${((ie0.drawdown_pct || 0) * 100).toFixed(1)}% / ${((ib4.drawdown_pct || 0) * 100).toFixed(1)}%</span></div>
              </div>
            </div>`;
          })
          .join("")}
      </div>
    `;
    return tableHtml + cardsHtml;
  }

  function renderBookBrakeBox(title, b, accent, sizingCfg) {
    const ddPct = (b.drawdown_pct || 0) * 100;
    const t1 = Number(sizingCfg?.brake_t1_dd || 0.15) * 100;
    const t2 = Number(sizingCfg?.brake_t2_dd || 0.25) * 100;
    const scaleMax = Math.max(t2 * 1.2, 24);
    const fillW = Math.min(100, (ddPct / scaleMax) * 100);
    const fillCls = ddPct >= t2 ? "danger" : ddPct >= t1 ? "warn" : "";
    const brakeCls = ddPct >= t2 && b.brake_mult < 1 ? "pill-red" : b.brake_mult < 1 ? "pill-amber" : "pill-green";
    return `
      <div class="kpi-card">
        <div class="proc-top" style="margin-bottom:8px;">
          <span class="${accent}" style="font-weight:650;font-size:14.5px;">${esc(title)}</span>
          <span class="pill ${brakeCls}">Brake ${b.brake_mult}x</span>
        </div>
        <div class="proc-meta">
          <div class="proc-kv"><span>Equity</span><span class="mono">${fmtNum(b.equity)}</span></div>
          <div class="proc-kv"><span>Slot</span><span class="mono">${fmtNum(b.slot_usdc, 0)}</span></div>
          <div class="proc-kv"><span>回撤</span><span class="mono ${ddPct >= t2 ? "neg" : ddPct >= t1 ? "warn" : ""}">${ddPct.toFixed(2)}%</span></div>
          <div class="proc-kv"><span>胜率</span><span class="mono">${fmtPct(b.win_rate, 1)} (${b.trade_count})</span></div>
        </div>
        <div class="brake-track"><div class="brake-fill ${fillCls}" style="width:${fillW.toFixed(1)}%"></div></div>
      </div>
    `;
  }

  // ---------------- Render Multi-Scheme Compare View ----------------

  function renderCompareView() {
    const allInst = getTwobookInstances().filter((x) => x && x.available && x.combined);

    // Sync dropdown filters for scheme selection
    syncSchemeSelect("cmp-pos-scheme-filter", allInst);
    syncSchemeSelect("cmp-hist-scheme-filter", allInst);

    // Performance Summary Block
    if (!allInst.length) {
      $("cmp-summary-body").innerHTML = `
        <div class="empty-state">
          <strong>暂无运行中的双账本方案</strong>
          当本地或 VPS 启动 <code>bot.twobook_daemon</code> 后，所有方案的曲线、持仓与历史平仓将自动汇总于此。
        </div>`;
    } else {
      $("cmp-summary-body").innerHTML = renderInstancesComparisonBlock(allInst, null, "goto-live");
      $("cmp-summary-body").querySelectorAll("[data-goto-live]").forEach((el) => {
        el.addEventListener("click", () => {
          state.selectedInstanceId = el.dataset.gotoLive;
          renderLive();
          switchView("live");
        });
      });
    }

    if (state.activeView === "compare") {
      renderCompareChart();
    }
    renderComparePositions(allInst);
    renderCompareHistory(allInst);
  }

  function syncSchemeSelect(selectId, allInst) {
    const sel = $(selectId);
    if (!sel) return;
    const prev = sel.value || "all";
    sel.innerHTML =
      `<option value="all">全部方案 (${allInst.length})</option>` +
      allInst.map((i) => `<option value="${esc(i.id)}">${esc(shortInstName(i))}</option>`).join("");
    sel.value = allInst.some((i) => i.id === prev) ? prev : "all";
  }

  function renderCompareChart() {
    const allInst = getTwobookInstances().filter((x) => x && x.available && x.combined);
    const toggleBox = $("cmp-scheme-toggles");
    const canvas = $("canvas-schemes-equity");
    if (!toggleBox || !canvas) return;

    if (!allInst.length) {
      toggleBox.innerHTML = "";
      window.AGYCharts.drawEmpty(canvas, "暂无方案净值曲线");
      return;
    }

    toggleBox.innerHTML = allInst
      .map((inst, idx) => {
        const color = window.AGYCharts.PALETTE[idx % window.AGYCharts.PALETTE.length];
        const off = state.cmpHiddenSchemes.has(inst.id);
        const retTxt = fmtPct(inst.combined?.return_pct, 2, true);
        return `
          <button class="scheme-toggle ${off ? "off" : ""}" data-toggle-scheme="${esc(inst.id)}">
            <span class="scheme-dot" style="background:${color};"></span>
            <span>${esc(shortInstName(inst))}</span>
            <span class="${clsSign(inst.combined?.return_pct)}">${retTxt}</span>
          </button>`;
      })
      .join("");

    toggleBox.querySelectorAll("[data-toggle-scheme]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = btn.dataset.toggleScheme;
        if (state.cmpHiddenSchemes.has(id)) state.cmpHiddenSchemes.delete(id);
        else state.cmpHiddenSchemes.add(id);
        renderCompareChart();
      });
    });

    const isPct = state.cmpChartMode === "ret";
    const series = [];
    allInst.forEach((inst, idx) => {
      if (state.cmpHiddenSchemes.has(inst.id)) return;
      const eqObj = state.cmpEquityMap[inst.id];
      const pts = eqObj?.points || [];
      if (!pts.length) return;
      const color = window.AGYCharts.PALETTE[idx % window.AGYCharts.PALETTE.length];
      series.push({
        name: shortInstName(inst),
        color,
        points: pts.map((p) => ({
          ms: p.ms,
          t: p.t,
          y: isPct ? p.ret_pct : p.total_eq,
          raw: p,
        })),
      });
    });

    if (!series.length) {
      window.AGYCharts.drawEmpty(canvas, "请至少勾选一个方案或等待净值加载…");
      return;
    }

    window.AGYCharts.drawLineChart(canvas, series, {
      isPct,
      zeroLine: isPct,
      endDots: true,
      onHover: (hits) => {
        if (!hits || !hits.length) {
          $("cmp-eq-hover-info").textContent = "滑动或悬停查看各方案数值";
          return;
        }
        const tStr = fmtTimeShort(hits[0].point.t);
        const parts = hits.map((h) => `${h.name} ${isPct ? fmtPct(h.point.y, 2, true) : fmtNum(h.point.y, 0)}`);
        $("cmp-eq-hover-info").textContent = `${tStr} | ${parts.join(" · ")}`;
      },
    });
  }

  function renderComparePositions(allInst) {
    const sf = $("cmp-pos-scheme-filter")?.value || "all";
    const bf = $("cmp-pos-book-filter")?.value || "all";
    const rows = [];
    for (const inst of allInst) {
      if (sf !== "all" && inst.id !== sf) continue;
      for (const p of inst.e0?.positions || []) {
        if (bf === "all" || bf === "E0") rows.push({ ...p, book: "E0", schemeId: inst.id, schemeName: shortInstName(inst) });
      }
      for (const p of inst.b4?.positions || []) {
        if (bf === "all" || bf === "B4") rows.push({ ...p, book: "B4", schemeId: inst.id, schemeName: shortInstName(inst) });
      }
    }

    $("cmp-pos-sub").textContent = `当前共 ${rows.length} 笔持仓（跨 ${allInst.length} 套方案）`;
    if (!rows.length) {
      $("cmp-positions-body").innerHTML = `<div class="dim">各方案当前均为空仓</div>`;
      return;
    }

    const tableHtml = `
      <div class="table-wrap desktop-table">
        <table>
          <thead>
            <tr>
              <th>方案</th><th>账本</th><th>标的</th><th>方向</th>
              <th class="num">数量</th><th class="num">入场价</th><th class="num">Mark 价</th>
              <th class="num">当前 SL</th><th>阶段</th><th class="num">浮盈</th><th class="num">R 倍数</th>
            </tr>
          </thead>
          <tbody>
            ${rows
              .map(
                (p) => `
              <tr>
                <td class="mono">${esc(p.schemeName)}</td>
                <td><span class="pill ${p.book === "E0" ? "pill-cyan" : "pill-violet"}">${esc(p.tranche || p.book)}</span></td>
                <td class="mono">${esc(p.symbol)}</td>
                <td><span class="pill ${p.side === "long" ? "pill-green" : "pill-red"}">${esc(p.side.toUpperCase())}</span></td>
                <td class="num">${fmtNum(p.qty, 4)}</td>
                <td class="num">${fmtNum(p.entry, 2)}</td>
                <td class="num">${fmtNum(p.mark, 2)}</td>
                <td class="num warn">${fmtNum(p.sl, 2)}</td>
                <td class="mono dim">${esc(p.trail_stage)}</td>
                <td class="num ${clsSign(p.unrealized_pnl)}">${fmtSigned(p.unrealized_pnl)}</td>
                <td class="num ${clsSign(p.r_multiple)}">${p.r_multiple != null ? fmtSigned(p.r_multiple, 2) + "R" : "--"}</td>
              </tr>`
              )
              .join("")}
          </tbody>
        </table>
      </div>
    `;

    const cardsHtml = `
      <div class="m-card-list">
        ${rows
          .map(
            (p) => `
          <div class="m-card">
            <div class="m-card-row">
              <div style="display:flex;align-items:center;gap:6px;">
                <span class="pill ${p.book === "E0" ? "pill-cyan" : "pill-violet"}">${esc(p.tranche || p.book)}</span>
                <strong class="mono">${esc(p.symbol)}</strong>
                <span class="pill ${p.side === "long" ? "pill-green" : "pill-red"}">${esc(p.side.toUpperCase())}</span>
              </div>
              <strong class="mono ${clsSign(p.unrealized_pnl)}">${fmtSigned(p.unrealized_pnl)} ${p.r_multiple != null ? `(${fmtSigned(p.r_multiple, 1)}R)` : ""}</strong>
            </div>
            <div class="m-card-grid">
              <div class="m-kv"><span>方案</span><span>${esc(p.schemeName)}</span></div>
              <div class="m-kv"><span>数量</span><span>${fmtNum(p.qty, 4)}</span></div>
              <div class="m-kv"><span>入场价</span><span>${fmtNum(p.entry, 2)}</span></div>
              <div class="m-kv"><span>Mark</span><span>${fmtNum(p.mark, 2)}</span></div>
              <div class="m-kv"><span>止损 SL</span><span class="warn">${fmtNum(p.sl, 2)}</span></div>
              <div class="m-kv"><span>阶段</span><span class="dim">${esc(p.trail_stage)}</span></div>
            </div>
          </div>`
          )
          .join("")}
      </div>
    `;
    $("cmp-positions-body").innerHTML = tableHtml + cardsHtml;
  }

  function renderCompareHistory(allInst) {
    const sf = $("cmp-hist-scheme-filter")?.value || "all";
    const bf = $("cmp-hist-book-filter")?.value || "all";
    const pf = $("cmp-hist-pnl-filter")?.value || "all";
    const q = ($("cmp-hist-search")?.value || "").trim().toLowerCase();

    const merged = [];
    for (const inst of allInst) {
      if (sf !== "all" && inst.id !== sf) continue;
      for (const t of inst.trades || []) {
        const bk = String(t.book || "").toUpperCase();
        if (bf !== "all" && bk !== bf) continue;
        const pnl = Number(t.net_pnl || 0);
        if (pf === "win" && pnl <= 0) continue;
        if (pf === "loss" && pnl >= 0) continue;
        if (q && !`${t.symbol || ""} ${t.tranche || ""} ${t.reason || ""} ${t.side || ""} ${inst.id}`.toLowerCase().includes(q)) continue;
        merged.push({ ...t, schemeId: inst.id, schemeName: shortInstName(inst) });
      }
    }
    merged.sort((a, b) => String(b.time || b.closed_at || "").localeCompare(String(a.time || a.closed_at || "")));

    $("cmp-hist-sub").textContent = `共匹配 ${merged.length} 笔历史平仓`;
    if (!merged.length) {
      $("cmp-history-body").innerHTML = `<div class="dim">暂无历史平仓记录</div>`;
      return;
    }

    const slice = merged.slice(0, 200);
    const tableHtml = `
      <div class="table-wrap desktop-table">
        <table>
          <thead>
            <tr>
              <th>时间</th><th>方案</th><th>账本</th><th>标的</th><th>方向</th>
              <th class="num">入场</th><th class="num">出场</th><th class="num">数量</th>
              <th>退出原因</th><th class="num">净盈亏</th><th class="num">平仓后钱包</th>
            </tr>
          </thead>
          <tbody>
            ${slice
              .map(
                (t) => `
              <tr>
                <td class="mono dim">${esc(fmtTimeShort(t.time || t.closed_at))}</td>
                <td class="mono">${esc(t.schemeName)}</td>
                <td><span class="pill ${t.book === "E0" ? "pill-cyan" : "pill-violet"}">${esc(t.tranche || t.book || "-")}</span></td>
                <td class="mono">${esc(t.symbol)}</td>
                <td><span class="pill ${t.side === "long" ? "pill-green" : "pill-red"}">${esc((t.side || "").toUpperCase())}</span></td>
                <td class="num">${fmtNum(t.entry_px, 2)}</td>
                <td class="num">${fmtNum(t.exit_px, 2)}</td>
                <td class="num">${fmtNum(t.qty, 4)}</td>
                <td class="dim">${esc(t.reason || "--")}</td>
                <td class="num ${clsSign(t.net_pnl)}">${fmtSigned(t.net_pnl)}</td>
                <td class="num">${fmtNum(t.wallet_after, 2)}</td>
              </tr>`
              )
              .join("")}
          </tbody>
        </table>
      </div>
    `;

    const cardsHtml = `
      <div class="m-card-list">
        ${slice
          .map(
            (t) => `
          <div class="m-card">
            <div class="m-card-row">
              <div style="display:flex;align-items:center;gap:6px;">
                <span class="pill ${t.book === "E0" ? "pill-cyan" : "pill-violet"}">${esc(t.tranche || t.book || "-")}</span>
                <strong class="mono">${esc(t.symbol)}</strong>
                <span class="pill ${t.side === "long" ? "pill-green" : "pill-red"}">${esc((t.side || "").toUpperCase())}</span>
              </div>
              <strong class="mono ${clsSign(t.net_pnl)}">${fmtSigned(t.net_pnl)}</strong>
            </div>
            <div class="m-card-grid">
              <div class="m-kv"><span>方案</span><span>${esc(t.schemeName)}</span></div>
              <div class="m-kv"><span>时间</span><span>${esc(fmtTimeShort(t.time || t.closed_at))}</span></div>
              <div class="m-kv"><span>进→出</span><span>${fmtNum(t.entry_px, 2)} → ${fmtNum(t.exit_px, 2)}</span></div>
              <div class="m-kv"><span>原因</span><span>${esc(t.reason || "--")}</span></div>
            </div>
          </div>`
          )
          .join("")}
      </div>
    `;
    $("cmp-history-body").innerHTML = tableHtml + cardsHtml;
  }

  // ---------------- Render Live View ----------------

  function renderLive() {
    const live = state.live;
    if (!live) return;

    const allInst = getTwobookInstances();
    const tb = getActiveTwobook();
    const wrap = $("live-instance-wrap");
    const sw = $("live-instance-switcher");
    if (wrap && sw) {
      if (allInst.length > 1) {
        wrap.style.display = "block";
        sw.innerHTML = allInst
          .map(
            (inst) =>
              `<button class="chip ${tb && inst.id === tb.id ? "active" : ""}" data-live-inst="${esc(inst.id)}">${esc(instanceChipLabel(inst))}</button>`
          )
          .join("");
        sw.querySelectorAll("[data-live-inst]").forEach((btn) => {
          btn.addEventListener("click", () => {
            state.selectedInstanceId = btn.dataset.liveInst;
            renderLive();
            renderOverview();
            refreshOverviewEquity();
          });
        });
      } else {
        wrap.style.display = "none";
      }
    }

    if (!tb || !tb.available) {
      $("live-books-cards").innerHTML = "";
      $("live-marks-bar").innerHTML = "";
      $("live-positions-table").innerHTML = `
        <div class="empty-state">
          <strong>尚未检测到 runtime/twobook_state.json</strong>
          当 <code>python3 -m bot.twobook_daemon</code> 运行后，此处将实时展示 E0 / B4 双账本持仓、追踪止损与挂单状态。
        </div>`;
      $("live-pending-table").innerHTML = `<div class="dim">暂无数据</div>`;
      $("live-cooldowns-box").innerHTML = `<div class="dim">暂无数据</div>`;
      $("live-trades-table").innerHTML = `<div class="dim">暂无成交记录</div>`;
    } else {
      $("live-books-cards").innerHTML =
        renderBookBrakeBox("Book A · E0", tb.e0, "cyan", tb.book_sizing_configs?.e0 || tb.sizing_config) +
        renderBookBrakeBox("Book B · B4", tb.b4, "violet", tb.book_sizing_configs?.b4 || tb.sizing_config);

      const marks = tb.marks || {};
      $("live-marks-bar").innerHTML = Object.entries(marks)
        .map(([sym, px]) => `<span class="pill">${esc(sym)} ${fmtNum(px, px >= 100 ? 2 : 4)}</span>`)
        .join("");

      const allPos = [
        ...(tb.e0.positions || []).map((p) => ({ ...p, book: "E0" })),
        ...(tb.b4.positions || []).map((p) => ({ ...p, book: "B4" })),
      ];
      $("live-positions-table").innerHTML = allPos.length
        ? `
          <div class="table-wrap desktop-table">
            <table>
              <thead>
                <tr>
                  <th>账本</th><th>标的</th><th>方向</th><th class="num">数量</th>
                  <th class="num">入场价</th><th class="num">Mark 价</th>
                  <th class="num">当前止损 SL</th><th>追踪阶段</th>
                  <th class="num">浮盈 PnL</th><th class="num">R 倍数</th>
                </tr>
              </thead>
              <tbody>
                ${allPos
                  .map(
                    (p) => `
                  <tr>
                    <td><span class="pill ${p.book === "E0" ? "pill-cyan" : "pill-violet"}">${esc(p.tranche || p.book)}</span></td>
                    <td class="mono">${esc(p.symbol)}</td>
                    <td><span class="pill ${p.side === "long" ? "pill-green" : "pill-red"}">${esc(p.side.toUpperCase())}</span></td>
                    <td class="num">${fmtNum(p.qty, 4)}</td>
                    <td class="num">${fmtNum(p.entry, 2)}</td>
                    <td class="num">${fmtNum(p.mark, 2)}</td>
                    <td class="num warn">${fmtNum(p.sl, 2)}</td>
                    <td class="mono dim">${esc(p.trail_stage)}</td>
                    <td class="num ${clsSign(p.unrealized_pnl)}">${fmtSigned(p.unrealized_pnl)}</td>
                    <td class="num ${clsSign(p.r_multiple)}">${p.r_multiple != null ? fmtSigned(p.r_multiple, 2) + "R" : "--"}</td>
                  </tr>`
                  )
                  .join("")}
              </tbody>
            </table>
          </div>
          <div class="m-card-list">
            ${allPos
              .map(
                (p) => `
              <div class="m-card">
                <div class="m-card-row">
                  <div style="display:flex;align-items:center;gap:6px;">
                    <span class="pill ${p.book === "E0" ? "pill-cyan" : "pill-violet"}">${esc(p.tranche || p.book)}</span>
                    <strong class="mono">${esc(p.symbol)}</strong>
                    <span class="pill ${p.side === "long" ? "pill-green" : "pill-red"}">${esc(p.side.toUpperCase())}</span>
                  </div>
                  <strong class="mono ${clsSign(p.unrealized_pnl)}">${fmtSigned(p.unrealized_pnl)}</strong>
                </div>
                <div class="m-card-grid">
                  <div class="m-kv"><span>数量</span><span>${fmtNum(p.qty, 4)}</span></div>
                  <div class="m-kv"><span>R 倍数</span><span class="${clsSign(p.r_multiple)}">${p.r_multiple != null ? fmtSigned(p.r_multiple, 2) + "R" : "--"}</span></div>
                  <div class="m-kv"><span>入场价</span><span>${fmtNum(p.entry, 2)}</span></div>
                  <div class="m-kv"><span>Mark</span><span>${fmtNum(p.mark, 2)}</span></div>
                  <div class="m-kv"><span>止损 SL</span><span class="warn">${fmtNum(p.sl, 2)}</span></div>
                  <div class="m-kv"><span>阶段</span><span class="dim">${esc(p.trail_stage)}</span></div>
                </div>
              </div>`
              )
              .join("")}
          </div>`
        : `<div class="dim">当前空仓（E0 与 B4 均无持仓）</div>`;

      const pend = tb.e0.pending || [];
      $("live-pending-table").innerHTML = pend.length
        ? `
          <table>
            <thead><tr><th>标的</th><th>方向</th><th class="num">触发价</th><th class="num">止损</th><th class="num">数量</th><th>过期时间</th></tr></thead>
            <tbody>
              ${pend
                .map(
                  (o) => `
                <tr>
                  <td class="mono">${esc(o.symbol)}</td>
                  <td><span class="pill ${o.side === "long" ? "pill-green" : "pill-red"}">${esc(o.side)}</span></td>
                  <td class="num">${fmtNum(o.trigger, 2)}</td>
                  <td class="num">${fmtNum(o.sl, 2)}</td>
                  <td class="num">${fmtNum(o.qty, 4)}</td>
                  <td class="mono dim">${fmtMs(o.expires_ms || o.created_ms)}</td>
                </tr>`
                )
                .join("")}
            </tbody>
          </table>`
        : `<div class="dim">当前无 E0 待触发挂单</div>`;

      const cds = tb.b4.cooldowns || [];
      $("live-cooldowns-box").innerHTML = `
        <div class="proc-meta" style="margin-bottom:10px;">
          <div class="proc-kv"><span>E0 1H</span><span class="mono">${fmtMs(tb.e0.last_1h_close_ms)}</span></div>
          <div class="proc-kv"><span>B4 1H</span><span class="mono">${fmtMs(tb.b4.last_1h_close_ms)}</span></div>
          <div class="proc-kv"><span>B4 4H</span><span class="mono">${fmtMs(tb.b4.last_4h_close_ms)}</span></div>
          <div class="proc-kv"><span>B4 1D</span><span class="mono">${fmtMs(tb.b4.last_1d_close_ms)}</span></div>
        </div>
        ${
          cds.length
            ? cds
                .map(
                  (c) => `
              <div class="proc-kv" style="padding:4px 0;border-top:1px solid var(--border);">
                <span class="mono">${esc(c.key)}</span>
                <span class="pill ${c.active ? "pill-amber" : ""}">${c.active ? `剩余 ${fmtDuration(c.remaining_sec)}` : "已结束"}</span>
              </div>`
                )
                .join("")
            : `<div class="dim">当前无活跃 B4 冷却窗口</div>`
        }
      `;

      renderLiveTrades();
    }

    // Legacy 21.2 pane (only show tab when runtime/state.json exists)
    const leg = live.legacy;
    const hasLegacy = Boolean(leg && leg.available && leg.state);
    const legacyTabBtn = document.querySelector('#view-live .subtab[data-live-tab="legacy"]');
    const liveSubtabs = document.querySelector("#view-live .subtabs");
    if (legacyTabBtn) legacyTabBtn.style.display = hasLegacy ? "" : "none";
    if (liveSubtabs) liveSubtabs.style.display = hasLegacy ? "" : "none";
    if (!hasLegacy) {
      $("live-twobook-pane").style.display = "block";
      $("live-legacy-pane").style.display = "none";
      $("live-legacy-body").innerHTML = "";
    } else {
      const s = leg.state;
      $("live-legacy-body").innerHTML = `
        <div class="kpi-grid">
          <div class="kpi-card"><div class="kpi-label">规则版本</div><div class="kpi-value" style="font-size:16px;">${esc(s.rules || "--")}</div><div class="kpi-sub">${esc(s.daemon || "--")}</div></div>
          <div class="kpi-card"><div class="kpi-label">账户权益</div><div class="kpi-value">${fmtNum(s.equity)}</div><div class="kpi-sub">初始 ${fmtNum(s.start)}</div></div>
          <div class="kpi-card"><div class="kpi-label">未实现盈亏</div><div class="kpi-value ${clsSign(s.unrealized)}">${fmtSigned(s.unrealized)}</div><div class="kpi-sub">已实现 ${fmtSigned(s.realized_approx)}</div></div>
          <div class="kpi-card"><div class="kpi-label">仓位槽位</div><div class="kpi-value">${s.slots_used || 0}</div><div class="kpi-sub">Slot ${fmtNum(s.slot_usdc, 0)}</div></div>
        </div>
        <div class="grid grid-2">
          <div>
            <div class="chart-title" style="margin-bottom:6px;">持仓（${(s.positions || []).length}） / 条件单（${(s.algo_open || []).length}）</div>
            <pre class="mono" style="background:#080b10;padding:10px;border-radius:6px;overflow:auto;max-height:260px;font-size:13.5px;">${esc(JSON.stringify({ positions: s.positions, algo_open: s.algo_open }, null, 2))}</pre>
          </div>
          <div>
            <div class="chart-title" style="margin-bottom:6px;">计划 Plans / 保护 Protections / 失效结构</div>
            <pre class="mono" style="background:#080b10;padding:10px;border-radius:6px;overflow:auto;max-height:260px;font-size:13.5px;">${esc(JSON.stringify({ plans: s.plans, protections: s.protections, invalidated: s.invalidated_structures }, null, 2))}</pre>
          </div>
        </div>
      `;
    }
  }

  function renderLiveTrades() {
    const trades = getActiveTwobook()?.trades || [];
    const bf = $("live-trade-book-filter").value;
    const q = $("live-trade-search").value.trim().toLowerCase();
    const filtered = trades.filter((t) => {
      if (bf !== "all" && (t.book || "").toUpperCase() !== bf) return false;
      if (q && !`${t.symbol || ""} ${t.reason || ""} ${t.side || ""}`.toLowerCase().includes(q)) return false;
      return true;
    });
    $("live-trades-table").innerHTML = filtered.length
      ? `
        <div class="table-wrap desktop-table">
          <table>
            <thead>
              <tr>
                <th>时间</th><th>账本</th><th>标的</th><th>方向</th>
                <th class="num">入场</th><th class="num">出场</th><th class="num">数量</th>
                <th>退出原因</th><th class="num">净盈亏</th><th class="num">平仓后钱包</th>
              </tr>
            </thead>
            <tbody>
              ${filtered
                .map(
                  (t) => `
                <tr>
                  <td class="mono dim">${esc(fmtTimeShort(t.time || t.closed_at))}</td>
                  <td><span class="pill ${t.book === "E0" ? "pill-cyan" : "pill-violet"}">${esc(t.tranche || t.book || "-")}</span></td>
                  <td class="mono">${esc(t.symbol)}</td>
                  <td><span class="pill ${t.side === "long" ? "pill-green" : "pill-red"}">${esc((t.side || "").toUpperCase())}</span></td>
                  <td class="num">${fmtNum(t.entry_px, 2)}</td>
                  <td class="num">${fmtNum(t.exit_px, 2)}</td>
                  <td class="num">${fmtNum(t.qty, 4)}</td>
                  <td class="dim">${esc(t.reason || "--")}</td>
                  <td class="num ${clsSign(t.net_pnl)}">${fmtSigned(t.net_pnl)}</td>
                  <td class="num">${fmtNum(t.wallet_after, 2)}</td>
                </tr>`
                )
                .join("")}
            </tbody>
          </table>
        </div>
        <div class="m-card-list">
          ${filtered
            .map(
              (t) => `
            <div class="m-card">
              <div class="m-card-row">
                <div style="display:flex;align-items:center;gap:6px;">
                  <span class="pill ${t.book === "E0" ? "pill-cyan" : "pill-violet"}">${esc(t.tranche || t.book || "-")}</span>
                  <strong class="mono">${esc(t.symbol)}</strong>
                  <span class="pill ${t.side === "long" ? "pill-green" : "pill-red"}">${esc((t.side || "").toUpperCase())}</span>
                </div>
                <strong class="mono ${clsSign(t.net_pnl)}">${fmtSigned(t.net_pnl)}</strong>
              </div>
              <div class="m-card-grid">
                <div class="m-kv"><span>时间</span><span>${esc(fmtTimeShort(t.time || t.closed_at))}</span></div>
                <div class="m-kv"><span>原因</span><span>${esc(t.reason || "--")}</span></div>
                <div class="m-kv"><span>进→出</span><span>${fmtNum(t.entry_px, 2)} → ${fmtNum(t.exit_px, 2)}</span></div>
                <div class="m-kv"><span>钱包</span><span>${fmtNum(t.wallet_after, 2)}</span></div>
              </div>
            </div>`
            )
            .join("")}
        </div>`
      : `<div class="dim">暂无匹配的成交流水</div>`;
  }

  // ---------------- Logs View + SSE ----------------

  function populateLogFiles() {
    const files = state.status?.logs || [];
    const sel = $("log-file-select");
    const prev = state.logFile || sel.value;
    if (!files.length) {
      sel.innerHTML = `<option value="">runtime/ 下暂无日志文件</option>`;
      state.logFile = "";
      if (state.activeView === "logs") {
        $("log-viewport").innerHTML = `
          <div class="empty-state" style="margin:20px;">
            <strong>runtime/ 目录暂无日志文件</strong>
            启动只读观察循环后会自动生成 <code>runtime/observe.log</code>。
          </div>`;
      }
      return;
    }
    sel.innerHTML = files
      .map((f) => `<option value="${esc(f.name)}">${esc(f.name)} (${fmtBytes(f.size)})</option>`)
      .join("");
    const exists = files.some((f) => f.name === prev);
    state.logFile = exists ? prev : files[0].name;
    sel.value = state.logFile;
  }

  async function loadLogTail() {
    if (!state.logFile) return;
    const qs = new URLSearchParams({
      file: state.logFile,
      lines: String(state.logLines),
      level: state.logLevel,
      q: state.logQuery,
      regex: state.logRegex ? "1" : "0",
    });
    try {
      const data = await apiGet(`/api/logs/tail?${qs.toString()}`);
      if (data.error) {
        $("log-meta-bar").innerHTML = `<span class="neg">${esc(data.error)}</span>`;
        return;
      }
      state.logEntries = data.entries || [];
      $("log-meta-bar").innerHTML = `
        <span><strong class="mono">${esc(data.file)}</strong> (${fmtBytes(data.size)})${data.truncated_head ? " · 尾部2MB" : ""}</span>
        <span class="mono">${state.logEntries.length} / ${data.matched_lines} / ${data.total_lines} 行</span>
      `;
      renderLogEntries();
    } catch (ex) {
      $("log-meta-bar").innerHTML = `<span class="neg">读取失败: ${esc(ex.message)}</span>`;
    }
  }

  function renderLogEntries() {
    const vp = $("log-viewport");
    vp.classList.toggle("nowrap", !state.logWrap);
    if (!state.logEntries.length) {
      vp.innerHTML = `<div class="dim" style="padding:18px;text-align:center;">没有匹配的日志行</div>`;
      return;
    }
    vp.innerHTML = state.logEntries
      .map(
        (e) =>
          `<div class="log-line lv-${esc(e.level)}"><span class="log-ln">${e.line_no ?? "•"}</span><span>${esc(e.text)}</span></div>`
      )
      .join("");
    if (state.logAutoScroll) vp.scrollTop = vp.scrollHeight;
  }

  function stopLogStream() {
    if (state.logEventSource) {
      state.logEventSource.close();
      state.logEventSource = null;
    }
    const btn = $("btn-log-stream");
    btn.classList.remove("live-on");
    btn.textContent = "● 实时追踪";
  }

  function toggleLogStream() {
    if (state.logEventSource) {
      stopLogStream();
      return;
    }
    if (!state.logFile) return;
    loadLogTail().then(() => {
      const es = new EventSource(`/api/logs/stream?file=${encodeURIComponent(state.logFile)}`);
      state.logEventSource = es;
      const btn = $("btn-log-stream");
      btn.classList.add("live-on");
      btn.textContent = "■ 停止 (SSE)";

      es.addEventListener("line", (ev) => {
        try {
          const item = JSON.parse(ev.data);
          if (state.logLevel !== "all" && item.level !== state.logLevel) return;
          if (state.logQuery) {
            if (state.logRegex) {
              if (!new RegExp(state.logQuery, "i").test(item.text)) return;
            } else if (!item.text.toLowerCase().includes(state.logQuery.toLowerCase())) {
              return;
            }
          }
          const nextNo = state.logEntries.length ? (state.logEntries[state.logEntries.length - 1].line_no || 0) + 1 : 1;
          state.logEntries.push({ line_no: nextNo, level: item.level, text: item.text });
          if (state.logEntries.length > state.logLines) state.logEntries.shift();
          renderLogEntries();
        } catch (_) {}
      });
      es.addEventListener("rotated", () => loadLogTail());
      es.onerror = () => {
        $("log-meta-bar").innerHTML = `<span class="warn">SSE 连接中断，正在重连…</span>`;
      };
    });
  }

  // ---------------- Backtests View (Local Only) ----------------

  function renderOverviewRuns() {
    if (!state.backtests.length) {
      $("ov-runs-body").innerHTML = `<div class="dim">暂无回测结果</div>`;
      return;
    }
    const top = state.backtests.slice(0, 6);
    $("ov-runs-body").innerHTML = `
      <table>
        <thead>
          <tr>
            <th>Run ID</th><th>策略</th><th>标的</th>
            <th class="num">净收益</th><th class="num">收益率</th>
            <th class="num">PF</th><th class="num">最大回撤</th><th class="num">交易数</th>
          </tr>
        </thead>
        <tbody>
          ${top
            .map(
              (r) => `
            <tr class="clickable" data-open-run="${esc(r.id)}">
              <td class="mono">${esc(r.id)}</td>
              <td><span class="pill ${r.kind === "twobook" ? "pill-cyan" : "pill-violet"}">${esc(r.rules)}</span></td>
              <td class="dim">${esc((r.symbols || []).join(", "))}</td>
              <td class="num ${clsSign(r.net_pnl)}">${fmtSigned(r.net_pnl)}</td>
              <td class="num ${clsSign(r.return_pct)}">${fmtPct(r.return_pct, 2, true)}</td>
              <td class="num">${r.profit_factor_infinite ? "∞" : fmtNum(r.profit_factor, 2)}</td>
              <td class="num neg">${r.max_drawdown_pct != null ? fmtPct(-Math.abs(r.max_drawdown_pct), 2) : "--"}</td>
              <td class="num">${r.trades}</td>
            </tr>`
            )
            .join("")}
        </tbody>
      </table>
    `;
    $("ov-runs-body").querySelectorAll("[data-open-run]").forEach((tr) => {
      tr.addEventListener("click", () => {
        switchView("backtests");
        selectBacktestRun(tr.dataset.openRun);
      });
    });
  }

  async function loadBacktests() {
    try {
      const res = await apiGet("/api/backtests");
      state.backtests = res.runs || [];
      $("nav-badge-runs").textContent = String(state.backtests.length);
      setMobileBadge("m-badge-runs", state.backtests.length);
      if (state.showBacktests) renderOverviewRuns();
      renderBacktestList();
      const stack = $("bt-chart-stack");
      if (stack) stack.style.display = state.backtests.length ? "flex" : "none";
      if (!state.selectedRunId && state.backtests.length) {
        selectBacktestRun(state.backtests[0].id);
      }
    } catch (ex) {
      $("bt-run-list").innerHTML = `<div class="neg" style="padding:12px;">加载回测列表失败: ${esc(ex.message)}</div>`;
    }
  }

  function renderBacktestList() {
    const q = state.btSearch.trim().toLowerCase();
    let list = state.backtests.filter((r) => {
      if (state.btKindFilter !== "all" && r.kind !== state.btKindFilter) return false;
      if (q && !`${r.id} ${(r.symbols || []).join(" ")} ${r.rules}`.toLowerCase().includes(q)) return false;
      return true;
    });

    const sortKey = state.btSort;
    list.sort((a, b) => {
      if (sortKey === "max_drawdown_pct") {
        return Math.abs(a.max_drawdown_pct ?? 99) - Math.abs(b.max_drawdown_pct ?? 99);
      }
      const va = sortKey === "profit_factor" && a.profit_factor_infinite ? 9999 : Number(a[sortKey] ?? -Infinity);
      const vb = sortKey === "profit_factor" && b.profit_factor_infinite ? 9999 : Number(b[sortKey] ?? -Infinity);
      return vb - va;
    });

    $("bt-count-sub").textContent = `显示 ${list.length} / 共 ${state.backtests.length} 组`;
    $("btn-bt-clear-cmp").style.display = state.compareIds.size ? "inline-block" : "none";

    $("bt-run-list").innerHTML = list.length
      ? list
          .map((r) => {
            const checked = state.compareIds.has(r.id) ? "checked" : "";
            const active = state.selectedRunId === r.id ? "active" : "";
            return `
              <div class="run-item ${active}" data-run-id="${esc(r.id)}">
                <div class="run-item-top">
                  <input type="checkbox" class="cmp-cb" data-cmp-id="${esc(r.id)}" ${checked} title="勾选加入多组对比" />
                  <span class="run-name" title="${esc(r.id)}">${esc(r.id)}</span>
                  <span class="pill ${r.kind === "twobook" ? "pill-cyan" : "pill-violet"}">${r.kind === "twobook" ? "E0+B4" : "21.2"}</span>
                </div>
                <div class="run-stats">
                  <span class="${clsSign(r.return_pct)}">${fmtPct(r.return_pct, 2, true)}</span>
                  <span>PF ${r.profit_factor_infinite ? "∞" : fmtNum(r.profit_factor, 2)}</span>
                  <span class="neg">DD ${r.max_drawdown_pct != null ? fmtPct(-Math.abs(r.max_drawdown_pct), 2) : "--"}</span>
                  <span>${r.trades}笔</span>
                </div>
              </div>`;
          })
          .join("")
      : `<div class="dim" style="padding:14px;text-align:center;">无匹配回测</div>`;

    $("bt-run-list").querySelectorAll(".run-item").forEach((el) => {
      el.addEventListener("click", (e) => {
        if (e.target.classList.contains("cmp-cb")) return;
        selectBacktestRun(el.dataset.runId);
      });
    });
    $("bt-run-list").querySelectorAll(".cmp-cb").forEach((cb) => {
      cb.addEventListener("change", () => {
        const id = cb.dataset.cmpId;
        if (cb.checked) {
          if (state.compareIds.size >= 5) {
            cb.checked = false;
            return;
          }
          state.compareIds.add(id);
        } else {
          state.compareIds.delete(id);
        }
        $("btn-bt-clear-cmp").style.display = state.compareIds.size ? "inline-block" : "none";
        updateComparison();
      });
    });
  }

  async function selectBacktestRun(runId, book) {
    state.selectedRunId = runId;
    state.selectedBook = book || "combined";
    renderBacktestList();
    $("bt-detail-title").textContent = `加载中: ${runId} …`;
    try {
      const detail = await apiGet(
        `/api/backtests/${encodeURIComponent(runId)}?book=${encodeURIComponent(state.selectedBook)}`
      );
      state.currentDetail = detail;
      state.compareCache[runId] = detail;
      renderBacktestDetail();
    } catch (ex) {
      $("bt-detail-title").textContent = `加载失败: ${ex.message}`;
    }
  }

  function renderBacktestDetail() {
    const d = state.currentDetail;
    if (!d) return;
    const c = d.card;
    const summary = d.summary || {};
    const isTB = c.kind === "twobook";
    const sub = isTB ? summary[d.book] || summary.combined || {} : summary;
    const stats = sub.stats || {};

    $("bt-detail-title").textContent = c.id;
    $("bt-detail-meta").textContent = `${c.rules} · 标的: ${(c.symbols || []).join(", ")} · 路径: ${c.path_mode || "-"} · Funding: ${c.use_funding ? "开" : "关"} · 滑点: ${c.slippage ?? 0}`;

    const switcher = $("bt-book-switcher");
    switcher.style.display = c.has_subbooks ? "inline-flex" : "none";
    switcher.querySelectorAll(".chip").forEach((ch) => {
      ch.classList.toggle("active", ch.dataset.book === d.book);
    });

    const startEq = sub.starting_equity ?? c.starting_equity;
    const netPnl = sub.net_pnl ?? c.net_pnl;
    const retPct = startEq > 0 ? netPnl / startEq : 0;

    $("bt-kpi-grid").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">净收益 Net PnL</div>
        <div class="kpi-value ${clsSign(netPnl)}">${fmtSigned(netPnl)}</div>
        <div class="kpi-sub ${clsSign(retPct)}">${fmtPct(retPct, 2, true)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">盈亏比 PF</div>
        <div class="kpi-value">${stats.profit_factor_infinite ? "∞" : fmtNum(stats.profit_factor, 2)}</div>
        <div class="kpi-sub">t-stat ${fmtNum(stats.t_stat, 2)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">最大回撤 Max DD</div>
        <div class="kpi-value neg">${stats.max_drawdown_pct != null ? fmtPct(-Math.abs(stats.max_drawdown_pct), 2) : "--"}</div>
        <div class="kpi-sub">绝对额 ${fmtNum(stats.max_drawdown)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">胜率 / 笔数</div>
        <div class="kpi-value">${fmtPct(stats.win_rate, 1)}</div>
        <div class="kpi-sub">${stats.wins || 0} 胜 / ${stats.losses || 0} 负</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">手续费 / 资金费</div>
        <div class="kpi-value">${fmtNum(sub.fees)}</div>
        <div class="kpi-sub ${clsSign(sub.funding)}">Funding ${fmtSigned(sub.funding)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">平均持仓</div>
        <div class="kpi-value">${stats.mean_hold_hours != null ? fmtNum(stats.mean_hold_hours, 1) + "h" : "--"}</div>
        <div class="kpi-sub">初始 ${fmtNum(startEq, 0)}</div>
      </div>
    `;

    renderDetailCharts();
    renderBreakdowns(stats, summary);
    renderBacktestTrades();
  }

  function renderDetailCharts() {
    const d = state.currentDetail;
    if (!d) return;
    const eq = d.equity || [];
    const isPct = state.metricMode === "ret_pct";
    const eqPoints = eq.map((p) => ({ ms: p.ms, t: p.t, y: isPct ? p.ret_pct : p.equity, raw: p }));
    const walPoints = eq.map((p) => ({
      ms: p.ms,
      t: p.t,
      y: isPct ? (eq[0]?.wallet ? (p.wallet - eq[0].wallet) / eq[0].wallet : 0) : p.wallet,
      raw: p,
    }));

    window.AGYCharts.drawLineChart(
      $("canvas-bt-equity"),
      [
        { name: "Equity", color: "#38bdf8", fill: true, points: eqPoints },
        { name: "Wallet", color: "#94a3b8", dashed: true, width: 1.25, points: walPoints },
      ],
      {
        isPct,
        zeroLine: isPct,
        onHover: (hits) => {
          if (!hits || !hits.length) {
            $("bt-eq-hover-info").textContent = "滑动或悬停查看明细";
            return;
          }
          const raw = hits[0].point.raw;
          $("bt-eq-hover-info").textContent = `${fmtTimeShort(raw.t)} | Eq ${fmtNum(raw.equity)} | Ret ${fmtPct(raw.ret_pct, 2, true)}`;
        },
      }
    );

    const ddPoints = eq.map((p) => ({ ms: p.ms, t: p.t, y: p.dd_pct, raw: p }));
    window.AGYCharts.drawLineChart(
      $("canvas-bt-dd"),
      [{ name: "Drawdown", color: "#f43f5e", fill: true, points: ddPoints }],
      {
        isPct: true,
        underwater: true,
        onHover: (hits) => {
          if (!hits || !hits.length) {
            $("bt-dd-hover-info").textContent = "";
            return;
          }
          const raw = hits[0].point.raw;
          $("bt-dd-hover-info").textContent = `${fmtTimeShort(raw.t)} | DD ${fmtPct(raw.dd_pct, 2)}`;
        },
      }
    );
  }

  function renderBreakdowns(stats, summary) {
    const bySym = stats.by_symbol || {};
    const byExit = stats.by_exit || {};
    const pair = summary.pair_metrics;

    const symRows = Object.entries(bySym)
      .map(([sym, v]) => {
        const wr = v.trades ? v.wins / v.trades : 0;
        return `<tr><td class="mono">${esc(sym)}</td><td class="num">${v.trades}</td><td class="num">${fmtPct(wr, 1)}</td><td class="num ${clsSign(v.net)}">${fmtSigned(v.net)}</td></tr>`;
      })
      .join("");

    const exitRows = Object.entries(byExit)
      .map(([k, v]) => {
        if (typeof v === "object" && v !== null) {
          return `<tr><td class="mono">${esc(k)}</td><td class="num">${v.trades}</td><td class="num ${clsSign(v.net)}">${fmtSigned(v.net)}</td></tr>`;
        }
        return `<tr><td class="mono">${esc(k)}</td><td class="num">${v}</td><td class="num dim">--</td></tr>`;
      })
      .join("");

    const pairHtml = pair?.mtm
      ? `
        <div class="proc-meta" style="margin-top:10px;padding-top:10px;border-top:1px solid var(--border);">
          <div class="proc-kv"><span>E0/B4 相关性</span><span class="mono cyan">${fmtNum(pair.mtm.correlation, 4)}</span></div>
          <div class="proc-kv"><span>回撤重叠占比</span><span class="mono">${fmtPct(pair.mtm.drawdown_overlap_share, 1)}</span></div>
          <div class="proc-kv"><span>E0亏日B4均值</span><span class="mono ${clsSign(pair.mtm.b4_mean_on_e0_loss_days)}">${fmtSigned(pair.mtm.b4_mean_on_e0_loss_days)}</span></div>
          <div class="proc-kv"><span>样本交易日</span><span class="mono">${pair.mtm.days} 天</span></div>
        </div>`
      : "";

    $("bt-breakdowns-grid").innerHTML = `
      <div class="panel">
        <div class="panel-header"><h2>按标的归因（By Symbol）</h2></div>
        <div class="panel-body table-wrap">
          ${symRows ? `<table><thead><tr><th>标的</th><th class="num">交易数</th><th class="num">胜率</th><th class="num">净盈亏</th></tr></thead><tbody>${symRows}</tbody></table>` : `<div class="dim">无标的归因数据</div>`}
        </div>
      </div>
      <div class="panel">
        <div class="panel-header"><h2>退出原因分布与双账本相关性</h2></div>
        <div class="panel-body table-wrap">
          ${exitRows ? `<table><thead><tr><th>退出原因</th><th class="num">次数</th><th class="num">净盈亏</th></tr></thead><tbody>${exitRows}</tbody></table>` : `<div class="dim">无退出归因数据</div>`}
          ${pairHtml}
        </div>
      </div>
    `;
  }

  function renderBacktestTrades() {
    const trades = state.currentDetail?.trades || [];
    const bf = $("bt-trade-book-filter").value;
    const pf = $("bt-trade-pnl-filter").value;
    const q = $("bt-trade-search").value.trim().toLowerCase();

    const filtered = trades.filter((t) => {
      if (bf !== "all" && (t.book || "").toUpperCase() !== bf) return false;
      const pnl = Number(t.net_pnl || 0);
      if (pf === "win" && pnl <= 0) return false;
      if (pf === "loss" && pnl >= 0) return false;
      if (q && !`${t.symbol || ""} ${t.side || ""} ${t.exit_reason || ""} ${t.trail_stage || ""}`.toLowerCase().includes(q)) return false;
      return true;
    });

    $("bt-trades-sub").textContent = `显示 ${filtered.length} / 共 ${trades.length} 笔`;
    if (!filtered.length) {
      $("bt-trades-table").innerHTML = `<div class="dim">没有符合筛选条件的交易</div>`;
      return;
    }

    const slice = filtered.slice(0, 300);
    $("bt-trades-table").innerHTML = `
      <table>
        <thead>
          <tr>
            <th>#</th><th>账本</th><th>标的</th><th>方向</th>
            <th>入场时间</th><th class="num">入场价</th>
            <th>出场时间</th><th class="num">出场价</th>
            <th>退出/追踪</th><th class="num">MFE R</th><th class="num">净盈亏</th>
          </tr>
        </thead>
        <tbody>
          ${slice
            .map(
              (t, idx) => `
            <tr class="clickable" data-trade-idx="${idx}">
              <td class="mono dim">${idx + 1}</td>
              <td><span class="pill ${t.book === "E0" ? "pill-cyan" : "pill-violet"}">${esc(t.book || t.kind || "-")}</span></td>
              <td class="mono">${esc(t.symbol)}</td>
              <td><span class="pill ${t.side === "long" ? "pill-green" : "pill-red"}">${esc((t.side || "").toUpperCase())}</span></td>
              <td class="mono dim">${esc((t.entry_time || "").slice(0, 16).replace("T", " "))}</td>
              <td class="num">${fmtNum(t.entry_px, 2)}</td>
              <td class="mono dim">${esc((t.exit_time || "").slice(0, 16).replace("T", " "))}</td>
              <td class="num">${fmtNum(t.exit_px, 2)}</td>
              <td class="dim">${esc(t.exit_reason || "-")} · ${esc(t.trail_stage || "-")}</td>
              <td class="num">${t.mfe_r != null ? fmtNum(t.mfe_r, 2) + "R" : "--"}</td>
              <td class="num ${clsSign(t.net_pnl)}">${fmtSigned(t.net_pnl)}</td>
            </tr>`
            )
            .join("")}
        </tbody>
      </table>
      ${filtered.length > 300 ? `<div class="dim" style="padding:8px 4px;">已显示前 300 笔，请使用筛选器缩小范围。</div>` : ""}
    `;

    $("bt-trades-table").querySelectorAll("[data-trade-idx]").forEach((tr) => {
      tr.addEventListener("click", () => {
        const trade = slice[Number(tr.dataset.tradeIdx)];
        if (trade) openKlineReplay(trade);
      });
    });
  }

  async function updateComparison() {
    const ids = Array.from(state.compareIds);
    const panel = $("bt-cmp-panel");
    if (ids.length < 2) {
      panel.style.display = "none";
      return;
    }
    panel.style.display = "block";
    $("bt-cmp-count").textContent = String(ids.length);

    const missing = ids.filter((id) => !state.compareCache[id]);
    await Promise.all(
      missing.map(async (id) => {
        try {
          state.compareCache[id] = await apiGet(`/api/backtests/${encodeURIComponent(id)}?max_points=500`);
        } catch (_) {}
      })
    );

    const series = [];
    const legendParts = [];
    const rows = [];
    ids.forEach((id, i) => {
      const det = state.compareCache[id];
      if (!det) return;
      const color = window.AGYCharts.PALETTE[i % window.AGYCharts.PALETTE.length];
      series.push({
        name: id,
        color,
        points: (det.equity || []).map((p) => ({ ms: p.ms, t: p.t, y: p.ret_pct })),
      });
      legendParts.push(`<span class="pill" style="color:${color};border:1px solid ${color}44;">● ${esc(id)}</span>`);
      rows.push({ card: det.card, color });
    });

    $("bt-cmp-legend").innerHTML = legendParts.join("");
    requestAnimationFrame(() => {
      window.AGYCharts.drawLineChart($("canvas-cmp-equity"), series, { isPct: true, zeroLine: true });
    });

    $("bt-cmp-table").innerHTML = `
      <table>
        <thead>
          <tr><th>Run ID</th><th>策略</th><th class="num">收益率</th><th class="num">净收益</th><th class="num">PF</th><th class="num">最大回撤</th><th class="num">胜率</th><th class="num">交易数</th></tr>
        </thead>
        <tbody>
          ${rows
            .map(
              ({ card: r, color }) => `
            <tr>
              <td class="mono" style="color:${color};">${esc(r.id)}</td>
              <td>${esc(r.rules)}</td>
              <td class="num ${clsSign(r.return_pct)}">${fmtPct(r.return_pct, 2, true)}</td>
              <td class="num ${clsSign(r.net_pnl)}">${fmtSigned(r.net_pnl)}</td>
              <td class="num">${r.profit_factor_infinite ? "∞" : fmtNum(r.profit_factor, 2)}</td>
              <td class="num neg">${r.max_drawdown_pct != null ? fmtPct(-Math.abs(r.max_drawdown_pct), 2) : "--"}</td>
              <td class="num">${fmtPct(r.win_rate, 1)}</td>
              <td class="num">${r.trades}</td>
            </tr>`
            )
            .join("")}
        </tbody>
      </table>
    `;
  }

  // ---------------- K-Line Trade Replay Modal ----------------

  async function openKlineReplay(trade) {
    state.activeTrade = trade;
    $("kline-modal").style.display = "grid";
    $("kline-modal-title").textContent = `${trade.symbol} · ${(trade.side || "").toUpperCase()} · ${trade.book || trade.kind || ""}`;
    $("kline-modal-sub").textContent = `${trade.entry_time || ""} → ${trade.exit_time || ""}`;

    $("kline-trade-strip").innerHTML = `
      <div class="kpi-card"><div class="kpi-label">入场价</div><div class="kpi-value cyan">${fmtNum(trade.entry_px, 2)}</div></div>
      <div class="kpi-card"><div class="kpi-label">出场价</div><div class="kpi-value violet">${fmtNum(trade.exit_px, 2)}</div></div>
      <div class="kpi-card"><div class="kpi-label">初始 / 最终 SL</div><div class="kpi-value warn" style="font-size:15.5px;">${fmtNum(trade.initial_sl, 2)} / ${fmtNum(trade.final_sl, 2)}</div></div>
      <div class="kpi-card"><div class="kpi-label">净盈亏</div><div class="kpi-value ${clsSign(trade.net_pnl)}">${fmtSigned(trade.net_pnl)}</div></div>
      <div class="kpi-card"><div class="kpi-label">退出 / 阶段</div><div class="kpi-value" style="font-size:15.5px;">${esc(trade.exit_reason || "-")} · ${esc(trade.trail_stage || "-")}</div></div>
    `;
    await loadKlineForModal();
  }

  async function loadKlineForModal() {
    const t = state.activeTrade;
    if (!t) return;
    $("kline-hover-info").textContent = "正在加载本地 K 线缓存…";
    const qs = new URLSearchParams({
      symbol: t.symbol || "",
      interval: state.klineInterval,
      start_ms: String(t.entry_ms || ""),
      end_ms: String(t.exit_ms || ""),
      pad_bars: state.klineInterval === "4h" ? "24" : "36",
    });
    try {
      const data = await apiGet(`/api/klines?${qs.toString()}`);
      $("kline-hover-info").textContent = `${data.source} (${data.count} 根)`;
      requestAnimationFrame(() => {
        window.AGYCharts.drawKlineChart($("canvas-kline"), data.bars || [], t, {
          onHover: (b) => {
            if (!b) {
              $("kline-hover-info").textContent = `${data.source} (${data.count} 根)`;
              return;
            }
            $("kline-hover-info").textContent = `${window.AGYCharts.fmtDateShort(b.t)} | O:${b.o} H:${b.h} L:${b.l} C:${b.c}`;
          },
        });
      });
    } catch (ex) {
      $("kline-hover-info").textContent = ex.message;
      window.AGYCharts.drawEmpty($("canvas-kline"), ex.message);
    }
  }

  // ---------------- Event Wiring ----------------

  function initEvents() {
    document.querySelectorAll(".nav-item, .m-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    $("btn-refresh").addEventListener("click", () => {
      refreshRuntime();
      if (state.activeView === "compare") refreshCompareEquity();
      if (state.activeView === "backtests" && state.showBacktests) loadBacktests();
      if (state.activeView === "logs" && !state.logEventSource) loadLogTail();
    });

    const togglePoll = () => {
      state.autoPoll = !state.autoPoll;
      updatePollIndicators();
      if (state.autoPoll) refreshRuntime();
    };
    $("btn-toggle-poll").addEventListener("click", togglePoll);
    $("btn-mobile-poll").addEventListener("click", togglePoll);

    $("btn-goto-backtests").addEventListener("click", () => switchView("backtests"));

    // Overview equity chart controls
    $("ov-chart-mode").querySelectorAll(".chip").forEach((ch) => {
      ch.addEventListener("click", () => {
        state.ovChartMode = ch.dataset.mode;
        $("ov-chart-mode").querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === ch));
        renderOverviewChart();
      });
    });
    $("ov-chart-range").querySelectorAll(".chip").forEach((ch) => {
      ch.addEventListener("click", () => {
        state.ovChartRange = ch.dataset.range;
        $("ov-chart-range").querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === ch));
        refreshOverviewEquity();
      });
    });

    // Compare view controls
    $("cmp-chart-mode").querySelectorAll(".chip").forEach((ch) => {
      ch.addEventListener("click", () => {
        state.cmpChartMode = ch.dataset.mode;
        $("cmp-chart-mode").querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === ch));
        renderCompareChart();
      });
    });
    $("cmp-chart-range").querySelectorAll(".chip").forEach((ch) => {
      ch.addEventListener("click", () => {
        state.cmpChartRange = ch.dataset.range;
        $("cmp-chart-range").querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === ch));
        refreshCompareEquity();
      });
    });
    $("cmp-pos-scheme-filter").addEventListener("change", () =>
      renderComparePositions(getTwobookInstances().filter((x) => x && x.available && x.combined))
    );
    $("cmp-pos-book-filter").addEventListener("change", () =>
      renderComparePositions(getTwobookInstances().filter((x) => x && x.available && x.combined))
    );
    const rerenderCmpHist = () =>
      renderCompareHistory(getTwobookInstances().filter((x) => x && x.available && x.combined));
    $("cmp-hist-scheme-filter").addEventListener("change", rerenderCmpHist);
    $("cmp-hist-book-filter").addEventListener("change", rerenderCmpHist);
    $("cmp-hist-pnl-filter").addEventListener("change", rerenderCmpHist);
    $("cmp-hist-search").addEventListener("input", rerenderCmpHist);

    // Live subtabs
    document.querySelectorAll("[data-live-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const t = btn.dataset.liveTab;
        document.querySelectorAll("[data-live-tab]").forEach((b) => b.classList.toggle("active", b === btn));
        $("live-twobook-pane").style.display = t === "twobook" ? "block" : "none";
        $("live-legacy-pane").style.display = t === "legacy" ? "block" : "none";
      });
    });
    $("live-trade-book-filter").addEventListener("change", renderLiveTrades);
    $("live-trade-search").addEventListener("input", renderLiveTrades);

    // Logs controls
    $("log-file-select").addEventListener("change", (e) => {
      state.logFile = e.target.value;
      const wasStreaming = !!state.logEventSource;
      stopLogStream();
      loadLogTail();
      if (wasStreaming) toggleLogStream();
    });
    $("btn-log-filter-toggle").addEventListener("click", () => {
      const row = $("logs-secondary-row");
      const open = row.classList.toggle("open");
      $("btn-log-filter-toggle").textContent = open ? "筛选 ▴" : "筛选 ▾";
    });
    $("log-level-chips").querySelectorAll(".chip").forEach((ch) => {
      ch.addEventListener("click", () => {
        state.logLevel = ch.dataset.level;
        $("log-level-chips").querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === ch));
        loadLogTail();
      });
    });
    let logDebounce = null;
    $("log-search").addEventListener("input", (e) => {
      state.logQuery = e.target.value;
      clearTimeout(logDebounce);
      logDebounce = setTimeout(loadLogTail, 220);
    });
    $("log-regex").addEventListener("change", (e) => {
      state.logRegex = e.target.checked;
      loadLogTail();
    });
    $("log-lines-select").addEventListener("change", (e) => {
      state.logLines = Number(e.target.value);
      loadLogTail();
    });
    $("btn-log-stream").addEventListener("click", toggleLogStream);
    $("btn-log-wrap").addEventListener("click", () => {
      state.logWrap = !state.logWrap;
      $("btn-log-wrap").textContent = `换行: ${state.logWrap ? "开" : "关"}`;
      renderLogEntries();
    });
    $("btn-log-autoscroll").addEventListener("click", () => {
      state.logAutoScroll = !state.logAutoScroll;
      $("btn-log-autoscroll").textContent = `滚动: ${state.logAutoScroll ? "开" : "关"}`;
    });

    // Backtest controls
    $("bt-search").addEventListener("input", (e) => {
      state.btSearch = e.target.value;
      renderBacktestList();
    });
    $("bt-kind-chips").querySelectorAll(".chip").forEach((ch) => {
      ch.addEventListener("click", () => {
        state.btKindFilter = ch.dataset.kind;
        $("bt-kind-chips").querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === ch));
        renderBacktestList();
      });
    });
    $("bt-sort").addEventListener("change", (e) => {
      state.btSort = e.target.value;
      renderBacktestList();
    });
    $("btn-bt-clear-cmp").addEventListener("click", () => {
      state.compareIds.clear();
      renderBacktestList();
      updateComparison();
    });
    $("bt-book-switcher").querySelectorAll(".chip").forEach((ch) => {
      ch.addEventListener("click", () => {
        if (!state.selectedRunId) return;
        selectBacktestRun(state.selectedRunId, ch.dataset.book);
      });
    });
    $("bt-metric-mode").querySelectorAll(".chip").forEach((ch) => {
      ch.addEventListener("click", () => {
        state.metricMode = ch.dataset.mode;
        $("bt-metric-mode").querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === ch));
        renderDetailCharts();
      });
    });
    $("bt-trade-book-filter").addEventListener("change", renderBacktestTrades);
    $("bt-trade-pnl-filter").addEventListener("change", renderBacktestTrades);
    $("bt-trade-search").addEventListener("input", renderBacktestTrades);

    // Modal controls
    $("btn-close-kline").addEventListener("click", () => ($("kline-modal").style.display = "none"));
    $("kline-modal").addEventListener("click", (e) => {
      if (e.target.id === "kline-modal") $("kline-modal").style.display = "none";
    });
    $("kline-interval-chips").querySelectorAll(".chip").forEach((ch) => {
      ch.addEventListener("click", () => {
        state.klineInterval = ch.dataset.interval;
        $("kline-interval-chips").querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === ch));
        loadKlineForModal();
      });
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") $("kline-modal").style.display = "none";
    });
  }

  // ---------------- Boot ----------------

  initEvents();
  refreshRuntime();
  state.pollTimer = setInterval(() => {
    if (state.autoPoll) refreshRuntime();
  }, 5000);
})();
