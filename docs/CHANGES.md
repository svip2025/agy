# 变更与演进记录

## 2026-12-09 — B4 方向过滤去除冗余 5 日斜率滞后
- **简化 `B4MarketContext.direction_dir`（`bot/e0_b4.py`）**：移除 `EMA20(1D) > 5日前 EMA20(1D)` 滞后约束，仅保留 `1D收盘 > EMA20(1D)` 且 `4H收盘 > EMA50(4H)`（做空对称）。基于 EMA 递推性质，`1D收盘 > EMA20(1D)` 已数学等价于当日均线拐头向上；2020–2026 七年全周期及 IS/OOS 严格验证表明，该减法在固定槽（7Y `+38,298 → +45,986`，DD `64.3% → 48.1%`，7/7 年回撤全部下降）与主盘 `aggressive_v2` 复利（B4 `+18,160 → +33,400`，双账本合并 `+25,813 → +41,053`，OOS Sharpe `+0.86 → +0.90`）下均严格占优，且对 BTC/ETH 与多/空双向全面有效。
- 同步更新 `tests/test_e0_b4.py`、`docs/rules/E0_B4.md` 与 `README.md`。

## 2026-12-06 — 模拟前推全量加固、币安双向持仓适配与统一 MarkPrice 触发
- **统一 `MarkPrice` 触发与逐仓设置**：`BybitAdapter.place_stop_entry` 触发源由 `LastPrice` 统一改为 `MarkPrice`，与防追高校验、保护性止损、`BinanceAdapter` 及 `PaperAdapter` 严格对齐；`ensure_symbol_setup` 补齐逐仓模式切换（兼容经典账户 `/v5/position/switch-isolated` 与 UTA `/v5/account/set-margin-mode`）。
- **补齐 `BinanceAdapter` 双向持仓（Hedge Mode）完整适配**：扩充 `bot/engine.py` 与 `bot/exchange.py`，完整支持 `dualSidePosition=true`、`positionSide=LONG/SHORT`（省略冲突的 `reduceOnly`）、逐仓 + 杠杆初始化、`algoOrder -> actualOrderId` 穿透查单、`/fapi/v1/userTrades` 分笔成交聚合与网络故障 `UNKNOWN` 状态区分。
- **双账本守护进程（`twobook_daemon`）对账与并发加固**：
  - `BybitAdapter` / `BinanceAdapter` 查单严格区分网络/限频失败（`UNKNOWN`）与真实不存在（`NOT_FOUND`），避免瞬时断网误删挂单或重复挂止损；
  - 新增 `fcntl.flock` 状态文件锁与同一交易所账户互斥锁（防止双开进程或同账号多实例对冲冲突），以及启动真实权益对账校验与防误触主网安全门（`LIVE_TRADE_CONFIRM=YES`）；
  - E0 OCO 补齐 `PartiallyFilledCanceled` 部分成交保护与极端上下插针双边同成交自动平仓保护（`#OCO_`），同品种双账本同向持仓对账按另一账本虚拟仓位精确扣减，多品种 1H K 线按最慢收盘对齐。
- **告警接入、Web 监控加固与回测对齐**：`bot/notify.py` 新增 `after_twobook_tick` 结构性快照差分与异常事件重试；`web/` 优化大 JSONL 尾部 `seek` 读取、修复告警待重试计数、补齐 CSP 头与 `WEB_AUTH_TOKEN` 鉴权；`backtest/twobook.py` 补齐 `--b4-mo-roll` / `--b4-roll-hm`；清理 `bot/rules.py` 遗留死代码并新增 `config/systemd/`、`config/logrotate.example` 模板。

## 2026-12-06 — A4 分账本调优、成交确认安全加固与清理旧版 21.2 策略
- **A4 分账本参数落地（`aggressive_v2`）**：基于 2020–2026 七年全周期及 IS/OOS 严格消融回测，保留 E0 账本 `20%` 基础槽 + `10%/20% → 0.50x/0.25x` 刹车；将 B4 账本独立调整为 `10%` 基础槽 + `15%/25% → 0.75x/0.50x` 刹车，彻底解除 B4 多年困于 0.25x 刹车牢笼的问题，同步至 `bot/sizing.py`、`bot/twobook_daemon.py`、`backtest/twobook.py` 与 Web 面板。
- **市价成交与保护止损执行安全加固**：
  - 市价入场/滚仓/平仓前置落盘唯一 `client_order_id`，严格按交易所累计成交增量记账与异常回滚；
  - 越价平仓改为先确认真实成交量再撤旧止损，支持部分成交按比例结算与剩余仓位重挂止损；
  - `BybitAdapter` 补齐 `/v5/execution/list` 分页成交查询，并修复 `/v5/order/history` 查条件单（`orderFilter="StopOrder"`）与 `Deactivated` 零成交归一，避免退休止损死锁品种开仓；
  - 交易流水引入 `trade_outbox` + `fsync` 幂等落盘。
- **全面移除旧版 `RULES_v2026-11-21.2` 遗留代码**：移除 `bot/daemon.py`、`bot/planner.py`、`bot/observe.py`、`bot/structure_guard.py`、`backtest/sim.py`、`backtest/cli.py`、旧版启动脚本、四代历史规则文档、Web 面板旧版 21.2 页签与对应旧单测；抽取共享回测过滤与时间工具至 `backtest/specs.py`，`python3 -m backtest` 直接入口指向 `backtest.twobook`。

## 2026-12-05 — E0 + B4 主盘上线、5 方案对照与只读 Web 监控面板
- **多实例前推部署（Bybit Demo + 4 组纸面对照）**：上线 `aggressive_v2 + B4 MoRoll` Bybit Demo 主盘，并同步运行 `paper7base`、`paper5`、`paper1k`、`paper5k` 四个纯纸面对照实例。
- **限频与稳定性加固**：`BybitAdapter` 增加幂等 `GET` 抖动重试与 PID 隔离退避文件；`twobook_daemon` 增加小时中段 K 线守卫与多实例错峰拉取，消除 `retCode 10006` 拥堵。
- **只读 Web 监控面板（`web/`）**：新增净值时间序列采样（`*_equity.jsonl`）、`/api/live/equity` 接口、公网自动隐藏回测入口、多方案对比页（Compare）、桌面/移动端深度适配与 PWA 支持（`manifest.json` + `icon.svg`）。

## 2026-11 — 早期架构与基础设施
- 引入 `bot/e0_b4.py`、`bot/sizing.py`、`backtest/twobook.py` 与山寨币研究归档 `docs/research/ALTCOIN_E0_B4_RESEARCH.md`。
- 建立原子写盘与 `.bak` 崩溃恢复（`bot/statefile.py`）以及结构性变动 Webhook 通知（`bot/notify.py`）。
