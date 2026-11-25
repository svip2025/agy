"""Historical market data for the 21.2 backtest.

Public official USDT-M/USDC-M futures klines and funding from
https://fapi.binance.com only. Never demo-fapi (its klines can have bad lows).
No API keys. Cache lives under the local tree so a rerun does not depend on /tmp.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

FAPI_BASE = "https://fapi.binance.com"
KLINE_LIMIT = 1500
FUNDING_LIMIT = 1000
UA = "paper-watch-backtest/RULES_v2026-11-21.2"

INTERVAL_MS = {"1h": 3_600_000, "4h": 14_400_000, "5m": 300_000, "1d": 86_400_000}


from bot.paths import DATA_DIR


def default_cache_dir(root: str | None = None) -> str:
    if root:
        return os.path.join(root, "backtest_data")
    return DATA_DIR


def _http_get(path: str, params: dict, timeout: float = 30.0) -> Any:
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    url = f"{FAPI_BASE}{path}?{qs}"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as ex:
        body = ex.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"HTTP {ex.code} {url}: {body}") from ex
    except urllib.error.URLError as ex:
        raise RuntimeError(f"network error {url}: {ex}") from ex
    return json.loads(raw)


def _ensure_dir(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def kline_cache_path(cache_dir: str, symbol: str, interval: str) -> str:
    return os.path.join(cache_dir, "klines", f"{symbol}_{interval}.json")


def funding_cache_path(cache_dir: str, symbol: str) -> str:
    return os.path.join(cache_dir, "funding", f"{symbol}.json")


def _load_json_list(path: str) -> list:
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise RuntimeError(f"cache is not a list: {path}")
    return data


def _save_json(path: str, data) -> None:
    _ensure_dir(os.path.dirname(path))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(tmp, path)


def _merge_klines(existing: list, incoming: list) -> list:
    by_t: dict[int, list] = {}
    for row in existing + incoming:
        try:
            t = int(row[0])
        except (TypeError, ValueError, IndexError):
            continue
        by_t[t] = list(row)
    return [by_t[t] for t in sorted(by_t)]


def interval_ms(interval: str, rows: list | None = None) -> int:
    if interval in INTERVAL_MS:
        return INTERVAL_MS[interval]
    if rows:
        try:
            return max(1, int(rows[0][6]) + 1 - int(rows[0][0]))
        except (TypeError, ValueError, IndexError):
            pass
    return 3_600_000


def _closed_only_rows(rows: list, end_open_ms: int | None = None) -> list:
    """Drop a still-forming last bar (closeTime in the future) and opens after end."""
    now_ms = int(time.time() * 1000)
    out = []
    for row in rows:
        try:
            close_ms = int(row[6])
            open_ms = int(row[0])
        except (TypeError, ValueError, IndexError):
            continue
        if close_ms >= now_ms:
            continue
        if end_open_ms is not None and open_ms > end_open_ms:
            continue
        out.append(row)
    return out


def load_cached_klines(
    cache_dir: str,
    symbol: str,
    interval: str,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> list:
    rows = _closed_only_rows(_load_json_list(kline_cache_path(cache_dir, symbol, interval)), end_ms)
    if start_ms is not None:
        rows = [r for r in rows if int(r[0]) >= start_ms]
    return rows


def _gaps(have: set[int], start_ms: int, end_ms: int, step: int) -> list[tuple[int, int]]:
    """Inclusive [gap_start, gap_end] openTime ranges missing from cache."""
    gaps = []
    gap_start = None
    t = start_ms
    # Align to the same grid as Binance opens when start is already aligned;
    # otherwise step from start_ms and let the API return the next open.
    while t <= end_ms:
        if t not in have:
            if gap_start is None:
                gap_start = t
        elif gap_start is not None:
            gaps.append((gap_start, t - 1))
            gap_start = None
        t += step
    if gap_start is not None:
        gaps.append((gap_start, end_ms))
    return gaps


def _fetch_kline_pages(symbol: str, interval: str, start_ms: int, end_ms: int,
                       pause_sec: float, progress) -> list:
    out = []
    cursor = int(start_ms)
    end = int(end_ms)
    step = INTERVAL_MS.get(interval, 3_600_000)
    while cursor <= end:
        page = _http_get(
            "/fapi/v1/klines",
            {
                "symbol": symbol,
                "interval": interval,
                "startTime": cursor,
                "endTime": end,
                "limit": KLINE_LIMIT,
            },
        )
        if not isinstance(page, list) or not page:
            break
        out.extend(page)
        last_open = int(page[-1][0])
        if progress:
            progress(f"{symbol} {interval}: fetched through {last_open} (+{len(page)})")
        nxt = last_open + step
        if nxt <= cursor:
            break
        cursor = nxt
        if len(page) < KLINE_LIMIT:
            break
        time.sleep(pause_sec)
    return out


def fetch_klines(
    symbol: str,
    interval: str,
    start_ms: int,
    end_ms: int,
    cache_dir: str,
    pause_sec: float = 0.15,
    progress=None,
) -> list:
    """Incrementally download official fapi klines into cache_dir and return the range.

    start_ms/end_ms refer to candle openTime. Already-cached closed bars in the
    range are reused; only gaps are requested.
    """
    path = kline_cache_path(cache_dir, symbol, interval)
    cached = _merge_klines(_load_json_list(path), [])
    step = interval_ms(interval, cached)
    have = {int(r[0]) for r in cached}
    # Also treat a requested start that is mid-bar as the preceding grid open
    # only for gap checks when the grid is known from cache; otherwise fetch
    # from start_ms and let the API align.
    for gap_start, gap_end in _gaps(have, int(start_ms), int(end_ms), step):
        incoming = _fetch_kline_pages(symbol, interval, gap_start, gap_end, pause_sec, progress)
        if incoming:
            cached = _merge_klines(cached, incoming)
            have = {int(r[0]) for r in cached}
            _save_json(path, cached)
            time.sleep(pause_sec)
    if not os.path.isfile(path):
        _save_json(path, cached)
    return [
        r
        for r in _closed_only_rows(cached, end_ms)
        if int(r[0]) >= start_ms and int(r[0]) <= end_ms
    ]


def fetch_funding(
    symbol: str,
    start_ms: int,
    end_ms: int,
    cache_dir: str,
    pause_sec: float = 0.15,
    progress=None,
) -> list:
    """Official /fapi/v1/fundingRate history, cached and merged by fundingTime."""
    path = funding_cache_path(cache_dir, symbol)
    cached = _load_json_list(path)
    by_t: dict[int, dict] = {}
    for row in cached:
        if isinstance(row, dict) and row.get("fundingTime") is not None:
            by_t[int(row["fundingTime"])] = row

    cursor = int(start_ms)
    end = int(end_ms)
    while cursor <= end:
        page = _http_get(
            "/fapi/v1/fundingRate",
            {
                "symbol": symbol,
                "startTime": cursor,
                "endTime": end,
                "limit": FUNDING_LIMIT,
            },
        )
        if not isinstance(page, list) or not page:
            break
        for row in page:
            if isinstance(row, dict) and row.get("fundingTime") is not None:
                by_t[int(row["fundingTime"])] = row
        last = int(page[-1]["fundingTime"])
        if progress:
            progress(f"{symbol} funding: through {last} (+{len(page)})")
        _save_json(path, [by_t[t] for t in sorted(by_t)])
        if last <= cursor or len(page) < FUNDING_LIMIT:
            break
        cursor = last + 1
        time.sleep(pause_sec)

    return [by_t[t] for t in sorted(by_t) if start_ms <= t <= end]


def load_cached_funding(cache_dir: str, symbol: str, start_ms: int, end_ms: int) -> list:
    rows = _load_json_list(funding_cache_path(cache_dir, symbol))
    out = []
    for row in rows:
        if not isinstance(row, dict) or row.get("fundingTime") is None:
            continue
        t = int(row["fundingTime"])
        if start_ms <= t <= end_ms:
            out.append(row)
    return out



def filters_cache_path(cache_dir: str, symbol: str) -> str:
    return os.path.join(cache_dir, "filters", f"{symbol}.json")


def _filters_from_exchange_symbol(row: dict) -> dict:
    """Extract tick/lot/min-notional and contract metadata from one exchangeInfo symbol."""
    if not isinstance(row, dict):
        raise ValueError("exchangeInfo symbol row is not an object")
    by = {f.get("filterType"): f for f in (row.get("filters") or []) if isinstance(f, dict)}
    price = by.get("PRICE_FILTER") or {}
    lot = by.get("LOT_SIZE") or {}
    notion = by.get("MIN_NOTIONAL") or {}
    tick = float(price.get("tickSize") or 0)
    step = float(lot.get("stepSize") or 0)
    min_qty = float(lot.get("minQty") or 0)
    min_notional = float(notion.get("notional") or 0)
    if tick <= 0 or step <= 0 or min_qty <= 0:
        raise RuntimeError(f"incomplete filters for {row.get('symbol')}: tick={tick} step={step} minQty={min_qty}")
    return {
        "symbol": row.get("symbol"),
        "status": row.get("status"),
        "contractType": row.get("contractType"),
        "underlyingType": row.get("underlyingType"),
        "underlyingSubType": row.get("underlyingSubType"),
        "baseAsset": row.get("baseAsset"),
        "quoteAsset": row.get("quoteAsset"),
        "marginAsset": row.get("marginAsset"),
        "onboardDate": row.get("onboardDate"),
        "tickSize": tick,
        "stepSize": step,
        "minQty": min_qty,
        "minNotional": min_notional if min_notional > 0 else None,
        "triggerProtect": row.get("triggerProtect"),
        "source": "https://fapi.binance.com/fapi/v1/exchangeInfo",
    }


def load_cached_filters(cache_dir: str, symbol: str) -> dict | None:
    path = filters_cache_path(cache_dir, symbol)
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not data.get("tickSize"):
        return None
    return data


def fetch_symbol_filters(
    symbol: str,
    cache_dir: str,
    cache_only: bool = False,
    progress=None,
) -> dict:
    """Public exchangeInfo filters for one symbol, cached under backtest_data/filters/."""
    symbol = str(symbol).upper()
    cached = load_cached_filters(cache_dir, symbol)
    if cache_only:
        if not cached:
            raise RuntimeError(
                f"cache-only: no filters for {symbol} in {cache_dir}/filters/. "
                "Run once without --cache-only so exchangeInfo can be stored."
            )
        return cached
    info = _http_get("/fapi/v1/exchangeInfo", {})
    rows = info.get("symbols") if isinstance(info, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("exchangeInfo did not return symbols")
    row = next((s for s in rows if isinstance(s, dict) and s.get("symbol") == symbol), None)
    if not row:
        raise RuntimeError(f"{symbol} is not in official fapi exchangeInfo")
    parsed = _filters_from_exchange_symbol(row)
    path = filters_cache_path(cache_dir, symbol)
    _save_json(path, parsed)
    if progress:
        progress(f"{symbol} filters: {parsed.get('status')} tick={parsed['tickSize']} step={parsed['stepSize']} cached {path}")
    return parsed
