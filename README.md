# AGY Quant — E0 + B4 双账本量化实盘、回测与监控系统

纯 **Python ≥ 3.10** 标准库实现（零第三方依赖），面向 **Bybit v5 永续合约（Demo 前推）**、**Binance Futures Demo（双向持仓 Hedge Mode）** 与 **本地高仿真纸面盘（PaperAdapter）** 的独立双账本（**E0 + B4**）量化前推测试、回测与只读监控系统。

> **安全边界**：当前默认面向模拟盘前推测试（`api-demo.bybit.com` / `demo-fapi.binance.com` + `PaperAdapter`），内置实盘主网安全门（未显式设置 `LIVE_TRADE_CONFIRM=YES` 时拒绝连接主网交易端点）及 `flock` 状态/账户双互斥锁。

- 策略规则全文：[docs/rules/E0_B4.md](docs/rules/E0_B4.md)
- 回测说明与口径：[docs/BACKTEST.md](docs/BACKTEST.md)
- 山寨币扩品种研究归档：[docs/research/ALTCOIN_E0_B4_RESEARCH.md](docs/research/ALTCOIN_E0_B4_RESEARCH.md)
- 演进记录：[docs/CHANGES.md](docs/CHANGES.md)

---

## 目录结构

```text
agy/
├── bot/            # 策略、风控、交易所适配与多账本实盘守护进程
│   ├── e0_b4.py          # E0 压缩突破 + B4 慢趋势核心信号与跟踪止损规则
│   ├── h3_exhaustion.py  # Book C · 1H PIT Top-50 极端费率拥挤反转与波动率动态杠杆封顶
│   ├── sizing.py         # 净值复利、分账本回撤刹车（A4）、阶梯降杠杆与金库锁利
│   ├── twobook_daemon.py # E0+B4 双账本前推守护进程（多实例隔离、B4 老恶魔滚仓、幂等成交对账）
│   ├── h3_daemon.py      # Book C · H3 独立前推/纸面守护进程（整点截面共享缓存、Post-Only 排队模拟）
│   ├── exchange.py       # Bybit v5 / Binance Futures / PaperAdapter 统一适配层
│   ├── rules.py          # 共享 tick/step 取整、压缩检测与风险计算原语
│   ├── statefile.py      # 原子写盘与 .bak 崩溃恢复
│   ├── notify.py         # 结构性变动 Webhook 通知
│   ├── engine.py         # Binance Futures 底层签名与限频模块（可选兼容）
│   └── paths.py          # 目录与配置路径解析
├── web/            # 严格只读 Web 监控与多方案对比面板（支持移动端 PWA）
├── backtest/       # E0 + B4 双账本本地回测引擎（python3 -m backtest / backtest.twobook）
├── scripts/        # 启动脚本（start_twobook.sh, start_web.sh）
├── config/         # 配置与运维模板（.env.example, webhook.json.example, systemd/, logrotate.example）
├── docs/           # 规则、回测与研究文档
├── runtime/        # 运行期状态、净值采样、成交流水与日志（已 .gitignore）
├── backtest_data/  # 回测行情缓存与结果输出（已 .gitignore）
└── tests/          # 全量离线单元测试（无网络、无副作用）
```

---

## 核心策略与主盘配置

系统在同一账户下将**快进快出突破（E0）**与**慢趋势持仓（B4）**拆为两个完全独立的虚拟账本，默认交易 `BTCUSDT,ETHUSDT`（逐仓双向持仓，多空对称）：

- **Book A · E0**：1H 缩量窄幅压缩箱体（BTC `≤ 0.90%` / ETH `≤ 1.30%`，长度 `6..10`）双边 OCO 条件单突破（统一按 `MarkPrice` 标记价触发）+ 结构止损（5% 硬帽）+ 无固定止盈 + `4H 3×ATR14` 吊灯跟踪止损。
- **Book B · B4**：`DIR`（1D 收盘 vs EMA20(1D) + 4H 收盘 vs EMA50(4H)）顺势过滤 + 4H 回调延续（`PB`）市价入场 + 固定 5% 初始止损 + 完整日线 `1D 3×ATR14` 吊灯跟踪止损 + 同向 `6×4H` 冷却。
- **主盘资金管理（`aggressive_v2` + `--b4-mo-roll`）**：
  - **E0 账本**：`20%` 基础槽 + `10%/20%` 回撤刹车（`0.50x / 0.25x`）+ `50% → 30%` 利润抽进金库。
  - **B4 账本（A4 分账本调优）**：`10%` 基础槽 + `15%/25%` 回撤刹车（`0.75x / 0.50x`）+ `50% → 30%` 利润抽进金库。
  - **B4 恒定杠杆浮盈滚仓（`--b4-mo-roll`）**：顺势浮盈每推进 `+10%` 以隔离独立子仓加仓 `+25%`（最多 2 层，每层独立 5% 止损且总有效杠杆不超过初始杠杆）。

---

## 快速使用

### 1. 启动双账本守护进程（Demo 前推 + 纸面对照）

复制 `config/.env.example` 为 `config/.env` 并执行 `chmod 600 config/.env`（Bybit / Binance Demo 需填入模拟盘密钥；`--paper` 纸面模式无需密钥）。`start_twobook.sh` 会在启动前自动校验 Python 版本、API 密钥与 Demo 端点安全门：

```bash
# Bybit Demo 主盘（默认 aggressive_v2，开启 B4 恒定杠杆滚仓；Binance Demo 只需在 .env 设 EXCHANGE=binance）
./scripts/start_twobook.sh --sizing-preset aggressive_v2 --b4-mo-roll

# 多方案纯纸面对照实例（零交易所下单，独立状态文件）
./scripts/start_twobook.sh --paper --sizing-preset aggressive --tag paper7base
./scripts/start_twobook.sh --paper --sizing-preset balanced --tag paper5
./scripts/start_twobook.sh --paper --sizing-preset fixed --slot-usdc 1000 --init-equity 10000 --tag paper1k
./scripts/start_twobook.sh --paper --sizing-preset fixed --slot-usdc 5000 --init-equity 50000 --tag paper5k

# 一键横向查看所有实例实时权益、槽位与回撤
python3 -m bot.twobook_daemon --compare

# Book C · 1H H3 极端费率拥挤反转（PIT Top-50 + Post-Only 0.20 ATR + 1/5 逐仓槽位 1x vs x3 纸面对照）
./scripts/start_h3.sh --paper --max-leverage 1 --init-equity 50000 --sizing-preset aggressive --tag paper1x
./scripts/start_h3.sh --paper --max-leverage 3 --init-equity 50000 --sizing-preset aggressive --tag paper3x
python3 -m bot.h3_daemon --compare
python3 -m bot.h3_daemon --scan-once
```

常驻进程与日志轮转模板见 `config/systemd/` 与 `config/logrotate.example`。

### 2. 启动只读 Web 监控面板

严格只读（禁用一切写接口、含 CSP 安全响应头、绝不输出 API Key/Secret、不调用交易所下单接口），支持可选 `WEB_AUTH_TOKEN` 访问鉴权（Bearer / HTTP Basic）及移动端 PWA：

```bash
./scripts/start_web.sh --port 8765
# 非 127.0.0.1 绑定时请设置 WEB_AUTH_TOKEN；公网隐藏回测页签可传 --hide-backtests 或设置 WEB_HIDE_BACKTESTS=1
```

面板功能：
- **总览与状态**：多实例心跳卡片、主实例净值与水下回撤曲线、E0/B4 分账本回撤刹车状态、退避/告警与脱敏配置。
- **实盘详情**：实例切换、当前持仓（含 `B4_R1/R2` 滚仓子仓、R 倍数与止损阶段）、E0 Pending OCO 挂单、B4 冷却期与历史平仓流水。
- **方案对比**：5 套方案归一化收益率同图叠加、绩效对照表、全方案持仓与平仓流水聚合检索。
- **实时日志流**：SSE 实时推送 + 级别/关键词筛选 + 手机端换行/横滑切换。

### 3. 本地回测

不需要 API 密钥，数据来自官方 `https://fapi.binance.com` 并自动增量缓存至 `backtest_data/`：

```bash
# 运行 E0 + B4 双账本回测（支持 --b4-mo-roll / --b4-roll-hm 与前推主盘 1:1 对齐）
python3 -m backtest --symbols BTCUSDT,ETHUSDT --start 2024-01-01 --end 2026-12-05 \
  --starting-equity 10000 --sizing-preset aggressive_v2 --b4-mo-roll --funding --slippage 0.0002
```

### 4. 运行单元测试

全部离线运行，不访问交易所，不污染 `runtime/`：

```bash
python3 -m unittest discover -s tests -p "test_*.py"
python3 tests/test_rules.py
```
