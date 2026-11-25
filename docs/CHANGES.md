# 相对云端原版的导出改动

策略与下单逻辑保持 `RULES_v2026-11-09.2`，没有改触发、止损、止盈、仓位或风控数字。原版在 `original-scripts/`。

## 未纳入本包（有意排除）

- `.env`、`account.json`，以及任何 API 密钥/凭据
- 当前 `state.json`、`heartbeat`、`daemon.pid`、`nfp/`（个人/账户/持仓状态）
- `daemon.log`、`daemon.out`、`supervise.log`、`supervise.out`（交易与守护日志）
- `__pycache__/`、备份目录（其中含账户与状态文件）

## 可移植化（仅导出副本）

- `daemon.py`：`ROOT` 改为脚本所在目录；`state.json` / 日志 / pid / 心跳都写在该目录。本地第二心跳默认为 `heartbeat.local`（云端原版是 `/tmp/paper-daemon-heartbeat`），可用环境变量 `PAPER_HEARTBEAT_LOCAL` 覆盖。
- `rules.py`：增加 `import os`；`RULES_PATH` 改为脚本目录下的 `RULES_v2026-11-09.2.md`。
- `engine.py`：`.env` 改为可选；也读取同名环境变量；缺少 `.env` 时不再在 import 时崩溃；`BASE` 缺省为 `https://testnet.binancefuture.com`；签名请求在缺少密钥时返回 `ERR=CONFIG`，不发起签名调用。未改超时、下单路径或参数。
- `planner.py`：原版已按脚本目录定位 `state.json`，导出时未改。
- `tests/test_resilience.py`：把写死的 `/workspace/paper` 改为测试文件的上一级目录。
- `tests/test_rules.py`：原版已可移植，未改。

## 本地运行相关（新增或改编）

- 新增 `observe.py`：只读公开行情循环，不需要密钥，网络超时逻辑与 `engine.py` 相同。
- 新增 `.env.example`、`state.example.json`。空状态模板不能接管已有仓位。
- 新增 `start_trading_daemon.sh`：必须设置 `PAPER_TRADE_CONFIRM=YES` 才会启动交易；缺 `.env` 或 `state.json` 会拒绝；不会自动把空模板拷成 `state.json`。
- 改编 `supervise.sh`：心跳改为目录内文件；没有 `/background` cgroup 时跳过（原版在云端盒子上会写入该 cgroup）。监督与重启逻辑相同。
- `original-scripts/start_daemon.sh`、`supervise.sh`、`disable-screensaver.sh` 仅作对照。原版启动脚本强依赖盒子的 `/background` cgroup 和 `/tmp/paper-daemon-heartbeat`，在普通电脑上会失败或误伤；本地不要直接用它们。`disable-screensaver.sh` 只针对云端桌面，本地无用。

## 规则文档

- `RULES_v2026-11-09.2.md` / `RULES_v2026-11-09.1.md` 正文未改。文中的 `/workspace/paper/...` 是云端路径说明，本地以本目录文件为准。

## 2026-11-13 变动即时通知

新增 notify.py：daemon 成功刷新后对比持仓/条件单/新成交，有变动才 webhook 叫醒 Grok Bot 例行。失败会写入 notify_alerts.jsonl 并重试，不影响交易循环。不因标记价或浮盈推送。
