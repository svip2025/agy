# E0 + B4 双账本回测指南

本回测模块（[backtest/twobook.py](../backtest/twobook.py)、[backtest/specs.py](../backtest/specs.py)、[backtest/data.py](../backtest/data.py)）直接复用实盘规则 [bot/e0_b4.py](../bot/e0_b4.py)、[bot/sizing.py](../bot/sizing.py) 和 [bot/rules.py](../bot/rules.py)，绝不维护平行公式，不调用任何交易所下单接口，不需要 API 密钥。

历史 K 线与资金费率均拉取自官方公开接口 `https://fapi.binance.com`（绝不使用 demo/testnet 历史 K 线），并自动增量缓存至 `backtest_data/`。

---

## 常用命令

```bash
cd /home/debian/bot/agy

# 1. 运行 E0 + B4 主盘方案（aggressive_v2，含 A4 分账本参数）
python3 -m backtest \
  --symbols BTCUSDT,ETHUSDT \
  --start 2024-01-01 --end 2026-12-05 \
  --starting-equity 10000 \
  --sizing-preset aggressive_v2 \
  --taker-fee 0.0004 \
  --slippage 0.0002 \
  --funding \
  --out backtest_data/runs/s7_v2_a4

# 2. 离线复用本地缓存（不访问网络）
python3 -m backtest.twobook \
  --symbols BTCUSDT,ETHUSDT \
  --start 2020-01-01 --end 2026-12-05 \
  --starting-equity 10000 \
  --sizing-preset aggressive_v2 \
  --funding --slippage 0.0002 --cache-only

# 3. 测试其他 USDⓈ-M 永续合约（需为非 BTC/ETH 显式指定 E0 压缩箱宽）
python3 -m backtest -t SOLUSDT --compress-width 1.30 --start 2024-01-01 --end 2026-12-05 --funding
```

---

## 关键参数说明

- `--symbols` / `-t`：标的列表（可重复或逗号分隔，默认 `BTCUSDC,ETHUSDC`；实盘对照建议使用 `BTCUSDT,ETHUSDT`）。
  - `BTC*` / `ETH*` 自动应用默认 E0 压缩箱宽 `0.90%` / `1.30%`；其他标的需传 `--compress-width`（百分比）才会开启 E0 压缩突破。
- `--start` / `--end`：无时区时按 `Asia/Shanghai` 解析；仅写日期时 `--end` 含当日 `23:59:59`。系统会在 `--start` 前自动预拉 300 根 4H K 线（约 50 天）用于 EMA/ATR 预热，预热期不下单。
- `--sizing-preset`：`fixed`、`conservative`、`balanced`（方案 5）、`aggressive`（方案 7 基础）、`aggressive_v2`（方案 7 升级 + A4 分账本 B4 参数）。
- `--starting-equity`：单个账本起始资金（双账本总初始资金为其 2 倍）。
- `--taker-fee`：单边 Taker 费率，默认 `0.0004`（0.04%）。
- `--slippage`：每边不利滑点比例（如 `0.0002` 表示每边 2bp）。
- `--funding`：按官方 `GET /fapi/v1/fundingRate` 在每 8 小时结算时点计算持仓资金费。
- `--path`：单根 K 线内扫价顺序假设（`favorable-first` 或 `adverse-first`）。
- `--cache-only`：纯离线模式，仅读 `backtest_data/` 本地缓存。

---

## 输出产物（`backtest_data/runs/<run_id>/`）

- `summary.json` — 合并指标（总倍数、CAGR、最大回撤、Calmar、PF、胜率、E0/B4 相关性与回撤重叠度）及配置快照
- `trades.json` — 全部已平仓交易明细
- `equity.json` — 每根已收盘 1H 的钱包、权益与总名义曲线
- `events.json` — 挂单、成交、跟踪止损收紧、金库抽利与资金费事件日志
- `e0/`、`b4/` — 两个独立账本的分账本汇总与明细

所有写入 `backtest_data/runs/` 的回测目录都会被只读 Web 监控面板（`python3 -m web`）自动识别并支持多方案同图叠加与 K 线交易复盘。

---

## 模型假设与边界

1. 使用官方 1H / 4H 历史 OHLC 近似实盘标记价（MarkPrice）路径，触发时点与极端插针可能与真实盘口略有差异。
2. 单根 K 线内部先后顺序不可观测，提供 `favorable-first` 与 `adverse-first` 两档做稳健性交叉检查。
3. 强平价按逐仓保证金扣除 `0.4%` 维持保证金近似估算；正常 10x 杠杆下 5% 初始止损应先于强平触发（除非极端跳空穿仓）。
4. 实盘 `--b4-mo-roll` 恒定杠杆浮盈滚仓在守护进程 [bot/twobook_daemon.py](../bot/twobook_daemon.py) 中原生实现，回测研究亦已完成 2020–2026 七年全样本与 IS/OOS 交叉验证。
