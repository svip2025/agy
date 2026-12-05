# 回测模块（RULES_v2026-11-21.2）

本地 `/home/debian/bot/agy` 上的现行规则回测。策略逻辑直接复用 `bot/rules.py`、`bot/structure_guard.py`（入场、仓位、止损止盈、分档上移、结构作废），**不**改写一套平行公式。不导入 `bot/daemon.py` / `bot/engine.py`，不会下单，也不会启动交易进程。

行情只用官方公开接口 `https://fapi.binance.com` 的历史 K 线（不要用 demo-fapi，其低点可能异常）。不需要 API 密钥。

## 怎么跑

在本目录下，只需标准库 Python 3：

```bash
cd /home/debian/bot/agy

# 单元测试（不访问网络）
python3 tests/test_backtest.py

# 第一次历史回测：下载并缓存 K 线，然后回放
python3 -m backtest --start 2026-10-01 --end 2026-11-25

# 指定标的（可重复或逗号分隔）。省略 -t 时仍默认 BTCUSDC+ETHUSDC
python3 -m backtest --start 2026-10-01 --end 2026-11-25 -t NVDAUSDT
python3 -m backtest --start 2026-10-01 --end 2026-11-25 -t NVDAUSDT --compress-width 0.90
python3 -m backtest --start 2026-10-01 --end 2026-11-25 -t BTCUSDC -t ETHUSDC

# 常用参数
python3 -m backtest \
  --symbols BTCUSDC,ETHUSDC \
  --start 2026-01-01 --end 2026-11-25 \
  --starting-equity 5000 \
  --taker-fee 0.0004 \
  --funding \
  --path favorable-first \
  --expire-mode refresh \
  --cache-dir /home/debian/bot/agy/backtest_data \
  --out /home/debian/bot/agy/backtest_data/runs/example
```

日期没有时区时按 **Asia/Shanghai** 理解；只写到日的 `--end` 含当天 23:59:59。`--start` 之前会自动多取约 48 根 1H + 20 根 4H 作为结构预热，这段只用来计算，不下单。

`--cache-only` 只读本地缓存，缺数据会退出，适合已经下载过、或在离线环境复查。缓存目录默认是本树下的 `backtest_data/`（`klines/`、`funding/`、`filters/`、`runs/`），不会只写在 `/tmp`。增量下载：已缓存的 K 线会保留，只补缺口。

## 用 `-t` 指定标的

`-t` / `--symbol` 与 `--symbols` 作用相同，可重复、也可用逗号分隔。两个都不写时，默认仍是 `BTCUSDC,ETHUSDC`（现行实盘范围）。例如：

    python3 -m backtest --start 2026-10-01 --end 2026-11-25 -t NVDAUSDT --compress-width 0.90

任意在官方 `https://fapi.binance.com/fapi/v1/exchangeInfo` 里处于 TRADING 的 USDⓈ-M 合约都可以拉 K 线和资金费。过滤条件（tick、数量步长、最小名义）按交易所信息缓存到 `backtest_data/filters/`，**不会**把 BTC/ETH 的 tick 表套到别的标的上。

BTCUSDC / ETHUSDC 的压缩盒宽仍用规则里的 **0.90% / 1.30%**，`--compress-width` 不会改这两档。其他标的如果直接套用这两档会失真（波动更大或更小都会偏），所以默认**不算入场 A（压缩突破）**，只跑反抽失败。若要启用压缩，必须显式传入 `--compress-width`，单位是百分比（`0.90` 表示 0.90%）。这不是为美股/代币美股调过的参数，只是让用户自己选一档可复现的阈值。

仓位、5% 止损、2R 止盈、分档上移公式仍复用 `rules.py`。这些是为 BTC/ETH 模拟盘写的，**不能**理解为已经适合股票永续；回测结果只说明模块能跑，不能当作成交结论。实盘账户目前只交易 BTCUSDC / ETHUSDC，加 `-t` 不会授权、也不会部署到 sgvps。

输出（`--out` 或 `backtest_data/runs/<UTC时间戳>/`）：

- `summary.json` — 权益、费用、统计、假设
- `trades.json` — 已平仓明细
- `equity.json` — 每根已收盘 1H 的钱包/权益
- `events.json` — 挂单、成交、上移、撤单、作废等事件

## 实现了哪些现行规则

- 标的仅 BTCUSDC / ETHUSDC；逐仓 10x；每份保证金 1000 USDC；最多 5 份；初始资金默认 5000。同一标的不叠仓。
- 入场 A：压缩突破（最近 6–10 根已收盘 1H 盒宽 ≤0.90% BTC / ≤1.30% ETH，且成交量收缩，4H 中轴约束与实盘相同）。在盒上下沿外 1 tick 挂两边突破；一边成交即取消对侧（OCO）。
- 入场 B：突破后反抽失败，且必须是刚收盘的那根确认（不回填旧 K）。触发价仍按结构，止损是触发价的 5%，不是结构失效位。
- 仓位：`qty = floor(10000/entry)`，若 `qty*|entry−sl| > 500` 再逐步减 1 步。止盈仍是 2R。
- 分档止损（仅 21.2 新开仓，本回测全部按 21.2 开仓）：R = |entry − 开仓冻结的 initial_sl|，只用标记价代理（见下）。1.0R 把止损收到保本减去 0.08% 手续费缓冲（至少 1 tick）；1.5R，或（MFE≥1.0R 且上海日历当日极值本身 ≥1.0R 再回吐超过 0.3R）把止损锁在 1.0R。2R 止盈不动。止损只收紧；新止损若已穿过当前标记价则跳过。上移状态跟在仓位上走，同一轮回放不会回退或重复上移。
- 未成交入场单：每根已收盘 1H 重新评估结构；结构不再成立就当作孤儿单撤销。这是目前实盘 daemon 的做法。
- 到期：`--expire-mode refresh`（默认）兼容历史实盘刷新到期时间的行为；`--expire-mode from-arm` 则从首次挂单起算 8h（反抽失败）/ 12h（压缩），与规则文档及已修复的实盘 `preserve_plan_expiries` 行为一致。实务上，反抽失败单在下一根已收盘 1H 不再是确认 K 时就会因“不回填”被当成孤儿撤销（往往不到 1 小时），这与实盘 `detect_pullback_fail` 只看最近一根已收盘 K 一致。压缩盒在窗口滚动后也可能先失去成交量收缩条件而被撤，不一定能挂满 12 小时。
- 反抽失败仓位无论因止损、止盈还是近似强平结束，都会把 `(symbol, side, swing, break_t)` 写入作废表，同一突破结构不得再挂（即使又出现一根新的确认 K）。压缩入场不受此限制。

## 费用和资金费

- 默认 taker 费率 **0.0004（0.04%）**，开平各收一次。这与 `rules.py` 里分档保本缓冲所用的 `FEE_ROUND_TRIP_PCT = 0.0008`（双边约 0.08%）一致。实盘模拟盘的实际手续费可能略有差别，可用 `--taker-fee` 改。
- 资金费默认**不计入**。加 `--funding` 时，使用官方 `GET /fapi/v1/fundingRate`，在 00:00 / 08:00 / 16:00 UTC（即上海时间 08:00 / 16:00 / 00:00）对当时仍持有的仓位结算；优先用记录里的 `markPrice`。若某时刻缓存里没有费率，该时点会跳过（事件日志里不会出现该笔）。

## 假设和局限（请先读）

1. **价格路径是 1H（及 4H）官方 K 线的 OHLC，当作标记价的代理。** 实盘入场和保护单的 `workingType` 是 `MARK_PRICE`。最新价 K 线的高低点与标记价不完全相同，因此触发时点、滑点都会和实盘有差。
2. **一根 K 线内部的顺序是假设出来的。** 默认 `--path favorable-first`：先走到有利极值（更新分档、若触及则按止盈离场），再走到不利极值（用可能已经上移后的止损判断）。若同一根 K 同时扫到止损和止盈，这个假设会让有利侧先发生（可能先止盈，或先锁 1.0R 再按锁定价止损）。`--path adverse-first` 更保守：先用**上移前**的止损/止盈看不利侧，再考虑盘中上移。两种都不是真实行情路径。
3. 分档用的当日极值和 MFE 来自 **1H 高低点**，实盘会把当天 5 分钟标记价 K 线折进去，因此回测里“回吐锁 1.0R”可能比实盘更少触发。
4. 入场按触发价成交；若该根开盘已穿越触发价，则按开盘价（跳空）。没有额外滑点模型。
5. 压缩两边触发价在同一根 K 都被扫到时，取离开盘更近的一侧成交，并取消另一侧。
6. 强平价是近似：逐仓保证金减去约 0.4% 维持保证金。10x 且初始止损 5% 时，除非跳空穿过止损，一般应先止损。
7. 回测按每根已收盘 1H 评估一次，实盘 daemon 是数秒一轮。规则函数相同，时点更粗。
8. 本模块只存在于本地副本，**没有**部署到 sgvps，也**不会**改正在跑的交易进程。

## 和实盘代码的关系

- 改规则请改 `bot/rules.py` / `bot/structure_guard.py`（及 `docs/rules/` 下规则文档），回测会跟着用。不要在 `backtest/sim.py` 里另写一套止损公式。
- 本模块不修改 daemon 默认入口、规则数字、或 notify/webhook 行为。

## E0 + B4 双账本回测（`python3 -m backtest.twobook`）

`bot/e0_b4.py` 与 `backtest/twobook.py` 同步了隔壁 `grok` 目录研究的 **E0 + B4 独立双账本方案**（规则全文见 `docs/rules/E0_B4.md`）：

- **账本 A（E0）**：仅 Entry A 压缩突破 + 箱体对侧结构止损（5% 硬帽）+ 无固定止盈 + 4H Chandelier（`3 × ATR14`）跟踪止损。
- **账本 B（B4）**：`DIR`（1D EMA20 方向与 5 日斜率 + 4H EMA50）+ 4H `PB` 回调延续入场 + 固定 5% 初始止损 + `D1CH`（完整 UTC 日线收盘更新 `3 × ATR14(1D)`）+ 同向 6 根 4H 冷却。

```bash
python3 -m backtest.twobook --start 2026-01-01 --end 2026-12-05 --funding
python3 -m backtest.twobook --start 2026-01-01 --end 2026-12-05 --funding --slippage 0.0002 --cache-only
```
