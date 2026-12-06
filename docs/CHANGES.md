# 变更与演进记录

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
