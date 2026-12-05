# 币安模拟盘盯盘与回测系统（`/home/debian/bot/agy`）

当前现行策略为 `RULES_v2026-11-21.2`（规则正文见 `docs/rules/RULES_v2026-11-21.2.md`，代码在 `bot/rules.py`）。

需要：Python 3（仅用标准库，无需 `pip install`）。默认不含密钥、账户状态或交易日志。

## 目录结构

```text
agy/
├── bot/            # 实盘与策略核心（rules, structure_guard, engine, planner, daemon, notify, observe, paths）
├── web/            # 只读 Web 监控与回测分析面板（python3 -m web；纯标准库 + 零构建原生前端）
├── backtest/       # 本地回测引擎（cli, data, sim；支持 python3 -m backtest）
├── scripts/        # 运维启动与看门狗脚本（start_*.sh, supervise*.sh）
├── config/         # 配置模板（.env.example, state.example.json, webhook.json.example）
├── docs/           # 文档与四代策略规则（BACKTEST.md, CHANGES.md, rules/RULES_v*.md）
├── runtime/        # 运行期产物（state.json, *.log, heartbeat*, backoff*.json, notify_*；已加入 .gitignore）
├── backtest_data/  # 回测行情缓存与结果输出（已加入 .gitignore）
└── tests/          # 全部单元测试（无网络、无副作用）
```

## 默认：只读观察（推荐，不需要密钥）

使用与交易进程一致的 HTTP 超时（8 秒）与硬截止时间（10 秒）拉公开行情，记录延迟/超时/限频退避与心跳。**不会读账户，不会下单。**

```bash
# 先跑 10 轮（约 45 秒一轮，可提前 Ctrl+C）
python3 -m bot.observe --cycles 10

# 持续观察 / 后台看门狗
python3 -m bot.observe
./scripts/start_observe.sh
```

可选：`--interval 45`、`--base https://demo-fapi.binance.com`（可用环境变量 `OBSERVE_BASE` 覆盖，不受交易 `BASE` 影响）。日志与心跳输出在 `runtime/observe.log`、`runtime/observe-heartbeat`。

## 只读 Web 监控与回测面板

严格只读（禁用一切写接口、不读取密钥、不调用交易所 API），默认监听本地回环 `127.0.0.1:8765`：

```bash
python3 -m web
# 或指定端口 / 使用脚本启动
./scripts/start_web.sh --port 8765
```

面板覆盖：系统进程心跳与退避告警总览、E0+B4 双账本多实例对照（如方案 7 Bybit Demo vs 方案 5 纯纸面）与 21.2 实盘状态、SSE 实时日志流检索、以及 `backtest_data/runs/` 多方案对比与 K 线交易复盘。

## 单元测试

合成数据与 mock，不会访问交易所，也不会写入 `runtime/`：

```bash
for f in tests/test_*.py; do python3 -W always "$f" || exit 1; done
```

## 本地回测（现行 `RULES_v2026-11-21.2` 与 `E0+B4` 双账本）

详细参数与假设说明见 `docs/BACKTEST.md` 与 `docs/rules/E0_B4.md`。不需要密钥，不启动交易进程：

```bash
# 现行 21.2 规则回测
python3 -m backtest --start 2026-10-01 --end 2026-11-25
python3 -m backtest --start 2026-10-01 --end 2026-11-25 -t NVDAUSDT

# E0 + B4 独立双账本回测（同步自 grok twobook 方案）
python3 -m backtest.twobook --start 2026-01-01 --end 2026-12-05 --funding --slippage 0.0002
```

## 变动通知

交易进程在每次成功刷新后对比持仓、条件单和新成交；仅结构性变动才发送 Webhook（忽略浮盈与标记价波动）。

配置：将 `config/webhook.json.example` 复制为 `config/webhook.json`（建议 `chmod 600`）填入 URL 与密钥。  
查看状态：`python3 -m bot.notify status`

## 不要一启动就跑交易

`bot.daemon` / `scripts/supervise.sh` / `scripts/start_trading_daemon.sh` 会按计划在**币安期货模拟盘账户**上下单、撤单、补挂止损止盈：

- **不能**与云端或其他实例同时作为交易进程运行。
- 空白 `config/state.example.json` **不能**用来接管已有仓位。
- 确认环境后，复制 `config/.env.example` 到 `config/.env` 填入密钥，准备好 `runtime/state.json`，再显式确认启动：

```bash
PAPER_TRADE_CONFIRM=YES ./scripts/start_trading_daemon.sh
```
