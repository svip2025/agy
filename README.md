# 币安模拟盘盯盘脚本（本地工作区 `/home/debian/bot/agy`）

当前现行策略为 `RULES_v2026-11-21.2`（规则正文见 `RULES_v2026-11-21.2.md`，代码在 `rules.py`）。

本目录默认不含 `.env`、`account.json`、API 密钥、账户权益、持仓快照或交易日志。

需要：Python 3（只用标准库，不必 pip 安装）。在本目录里运行下面的命令。

## 默认：只读观察（推荐，不需要密钥）

用与交易代码相同的 HTTP 超时（8 秒）和截止时间（10 秒）拉公开行情，记录成功/超时/失败和心跳，用来对比本机是否也会“冻住”。**不会读账户，不会下单。**

```bash
# 先跑 10 轮（约 45 秒一轮，可提前 Ctrl+C）
python3 observe.py --cycles 10

# 持续观察
python3 observe.py
```

可选：`--interval 45`（默认与交易 daemon 相同）、`--base https://demo-fapi.binance.com`（可用环境变量 `OBSERVE_BASE` 覆盖，不受交易 `BASE` 影响）。看 `observe.log` 和 `observe-heartbeat`。

单元测试（合成数据 / mock，不会对交易所下单，也不会写入工作区运行文件）：

```bash
for f in tests/test_*.py; do python3 "$f" || exit 1; done
```

## 不要一启动就跑交易

`daemon.py` / `supervise.sh` / `start_trading_daemon.sh` 会按计划在 **同一币安期货模拟盘账户** 上下单、撤单、补挂止损止盈。

- **不能**和云端同时作为交易实例跑。
- 若要切换到本机交易，必须先协调并确认云端 `supervise.sh` / `daemon.py` 已停。**导出此刻云端尚未停止。**
- 空白 `state.example.json` **不能**用来接管云端已有仓位：daemon 虽会从交易所读取持仓，但止损/止盈来自 `state.json` 里的 `plans`；空计划不会按原策略补保护单。
- 需要时再自行 `cp .env.example .env` 填入你的测试网密钥，并准备好合适的 `state.json`，然后：

```bash
PAPER_TRADE_CONFIRM=YES ./start_trading_daemon.sh
```

不加这个环境变量会直接拒绝启动。不要在未停云端、未理解保护单风险时执行。

## 改动说明

路径可移植化和本地安全启动方式写在 `CHANGES.md`。`original-scripts/` 是未改动的云端原版，供对照。策略规则没有改。

## 变动通知

交易进程在每次成功刷新后对比持仓、条件单和新成交；只有结构性变动才会向 Grok Bot 例行发 webhook，再由那边核实后通知聊天。浮盈和标记价变化不会推送。

配置：把例行面板里的 webhook URL 和 sender key 写入 `webhook.json`（可先复制 `webhook.json.example`），权限建议 `chmod 600`。不要把密钥写进日志或聊天。
查看：`python3 notify.py status`

## 回测（现行 RULES_v2026-11-21.2）

本目录新增了按现行 21.2 规则的本地回测，入口是 backtest.py，说明见 BACKTEST.md。不需要密钥，不会启动 daemon.py 或 supervise.sh，也不会改 sgvps 上正在跑的进程。

    python3 tests/test_backtest.py
    python3 backtest.py --start 2026-10-01 --end 2026-11-25
    python3 backtest.py --start 2026-10-01 --end 2026-11-25 -t NVDAUSDT

