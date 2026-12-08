"""Unified exchange adapter supporting Bybit v5 (Demo/Live) and Binance Futures (Demo/Live).

Pure Python 3 standard library (zero third-party dependencies).
Uses official public hosts for clean market klines / mark prices and routes signed
trading calls to the configured demo or live execution endpoint.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import math
import os
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from bot import rules as R
from bot import statefile
from bot.paths import RUNTIME_DIR, ensure_parent, resolve_config_file

REQ_TIMEOUT = 8
REQ_DEADLINE = 10
RECV_WINDOW_MS = 10000
UA = "agy-twobook/1.0"

DEFAULT_COMPRESS_WIDTH_BY_BASE = {
    "BTC": 0.0090,
    "ETH": 0.0130,
}

# Explicit order validation, permissions, balance and risk-limit refusals.
# A generic HTTP error, timeout or duplicate client ID cannot prove non-execution.
_BYBIT_ORDER_REJECTIONS = {
    10001, 10002, 10003, 10004, 10005, 10010, 110003, 110004, 110006,
    110007, 110009, 110012, 110017, 110020, 110021, 110023, 110032, 110092,
    110093, 110094,
}
_BINANCE_ORDER_REJECTIONS = {
    -1013, -1015, -1021, -1022, -1100, -1101, -1102, -1103, -1104, -1105,
    -1106, -1109, -1110, -1111, -1114, -1115, -1116, -1117, -1118, -1121,
    -1122, -1128, -1130, -1136, -2014, -2015, -2018, -2019, -2021, -2022,
    -2027, -4003, -4004, -4005, -4013, -4014, -4023, -4061, -4062, -4118,
    -4131, -4142, -4164, -5022,
}


def order_submission_outcome(reply: dict[str, Any]) -> str:
    """Classify a placement response without making any assumption about fills."""
    if not isinstance(reply, dict):
        return "unknown"
    if reply.get("ok"):
        return "accepted"
    error = reply.get("error")
    if not isinstance(error, dict):
        return "unknown"
    http_status = error.get("ERR")
    if error.get("request_sent") is False or http_status in ("BACKOFF", "CONFIG"):
        return "not_sent"
    code = error.get("retCode")
    if isinstance(code, int) and code in _BYBIT_ORDER_REJECTIONS:
        return "rejected"
    body = error.get("body")
    code = body.get("code") if isinstance(body, dict) else None
    if http_status in (400, 401, 403) and isinstance(code, int) and code in _BINANCE_ORDER_REJECTIONS:
        return "rejected"
    return "unknown"


@dataclass(frozen=True)
class ExchangeFilter:
    symbol: str
    tick: float
    step: float
    min_qty: float
    min_notional: float
    compress_width: float | None = None
    settle_coin: str = "USDT"


def load_dotenv(path: str | None = None) -> dict[str, str]:
    """Read key=value pairs from .env; process environment always overrides."""
    env: dict[str, str] = {}
    target = path or resolve_config_file(".env")
    if os.path.isfile(target):
        with open(target, encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, _, v = s.partition("=")
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k:
                    env[k] = v
    for k, v in os.environ.items():
        env[k] = v
    return env


def _urlopen_deadline(req: urllib.request.Request, timeout: int = REQ_TIMEOUT, deadline: int = REQ_DEADLINE) -> tuple[str, dict[str, str]]:
    box: dict[str, Any] = {}

    def _run() -> None:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                box["data"] = (resp.read().decode("utf-8", "replace"), dict(resp.headers.items()))
        except Exception as ex:
            box["exc"] = ex

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(deadline)
    if t.is_alive():
        raise TimeoutError(f"HTTP request exceeded {deadline}s deadline: {req.full_url}")
    if "exc" in box:
        raise box["exc"]
    return box["data"]


def install_symbol_filters(filters: dict[str, ExchangeFilter]) -> None:
    """Register exchange symbol precision & compression widths in bot.rules tables."""
    syms = list(R.SYMBOLS)
    for sym, flt in filters.items():
        R.TICK[sym] = float(flt.tick)
        R.QTY_STEP[sym] = float(flt.step)
        R.MIN_QTY[sym] = float(flt.min_qty)
        R.MIN_NOTIONAL[sym] = float(flt.min_notional)
        if flt.compress_width is not None:
            R.COMPRESS_MAX_WIDTH[sym] = float(flt.compress_width)
        if sym not in syms:
            syms.append(sym)
    R.SYMBOLS = tuple(syms)


def infer_compress_width(sym: str) -> float | None:
    s = sym.upper()
    if s in R.COMPRESS_MAX_WIDTH:
        return float(R.COMPRESS_MAX_WIDTH[s])
    for prefix, width in DEFAULT_COMPRESS_WIDTH_BY_BASE.items():
        if s.startswith(prefix):
            return width
    return None


def _interval_ms(interval: str) -> int:
    m = {"1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000, "60": 3_600_000, "240": 14_400_000, "D": 86_400_000}
    if interval not in m:
        raise ValueError(f"unsupported interval: {interval}")
    return m[interval]


# ---------------------------------------------------------------------------
# Bybit v5 Adapter (Linear Perpetuals — Demo & Live)
# ---------------------------------------------------------------------------

class BybitAdapter:
    """Bybit v5 Linear Perpetual adapter with official-host market data & Demo/Live trading."""

    exchange_name = "bybit"
    _INTERVAL_MAP = {"1h": "60", "4h": "240", "1d": "D"}
    _BENIGN_MODE_CODES = {110025}      # Position mode is not modified
    _BENIGN_LEV_CODES = {110043}       # Set leverage not modified
    _BENIGN_ISO_CODES = {110026}       # Cross/isolated margin mode is not modified
    _UTA_FORBIDDEN_ISO_CODES = {100028} # Unified account uses account-level margin mode
    _UTA_MARGIN_RETRY_SEC = 60
    _NOT_FOUND_CANCEL_CODES = {110001} # Order does not exist / already closed

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        *,
        trade_base: str = "https://api-demo.bybit.com",
        market_base: str = "https://api.bybit.com",
        category: str = "linear",
        settle_coin: str = "USDT",
        hedge_mode: bool = True,
        backoff_path: str | None = None,
    ) -> None:
        self.api_key = str(api_key or "").strip()
        self.api_secret = str(api_secret or "").strip()
        self.trade_base = trade_base.rstrip("/")
        self.market_base = market_base.rstrip("/")
        self.category = category
        self.settle_coin = settle_coin.upper()
        self.hedge_mode = bool(hedge_mode)
        self._offset_ms = 0.0
        self._synced_at = 0.0
        self._backoff_until = 0.0
        self._backoff_reason = ""
        self._rl_max_retries = 3
        self._rl_sleep_fn = time.sleep
        self._uta_margin_result: dict[str, Any] | None = None
        self._uta_margin_retry_at = 0.0
        host = (urllib.parse.urlparse(self.trade_base).hostname or "bybit").lower()
        self._backoff_path = backoff_path or os.path.join(RUNTIME_DIR, f"backoff.{host}.json")
        self._load_backoff()

    def account_identity(self) -> str:
        if not self.api_key:
            return ""
        digest = hashlib.sha256(f"bybit|{self.trade_base}|{self.api_key}".encode("utf-8")).hexdigest()[:16]
        return f"bybit_{digest}"

    # -- rate-limit backoff & time sync --

    def _load_backoff(self) -> None:
        try:
            with open(self._backoff_path, encoding="utf-8") as f:
                d = json.load(f)
            until = float(d.get("until") or 0.0)
            if until > time.time():
                self._backoff_until = until
                self._backoff_reason = str(d.get("reason") or "persisted")
        except (OSError, ValueError, TypeError):
            pass

    def _save_backoff(self) -> None:
        try:
            ensure_parent(self._backoff_path)
            tmp = f"{self._backoff_path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"until": self._backoff_until, "reason": self._backoff_reason}, f)
            os.replace(tmp, self._backoff_path)
        except OSError:
            pass

    def backoff_remaining(self) -> float:
        return max(0.0, self._backoff_until - time.time())

    def sync_server_time(self, force: bool = False) -> float:
        now_s = time.time()
        if not force and self._synced_at and (now_s - self._synced_at) < 300:
            return self._offset_ms
        t0 = time.time() * 1000.0
        r = self._request("GET", "/v5/market/time", signed=False, use_market_host=False)
        t1 = time.time() * 1000.0
        if isinstance(r, dict) and r.get("retCode") == 0:
            st = float(r.get("time") or 0)
            if st > 0 and (t1 - t0) <= 3000:
                self._offset_ms = st - (t0 + t1) / 2.0
                self._synced_at = now_s
        return self._offset_ms

    def _sign_v5(self, timestamp: str, payload: str, recv_window: str = str(RECV_WINDOW_MS)) -> str:
        raw = f"{timestamp}{self.api_key}{recv_window}{payload}"
        return hmac.new(self.api_secret.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        signed: bool = True,
        use_market_host: bool = False,
        _retried_ts: bool = False,
        _rl_attempt: int = 0,
    ) -> dict[str, Any]:
        if signed and self.backoff_remaining() > 0:
            return {"retCode": -429, "retMsg": f"local backoff {self.backoff_remaining():.1f}s: {self._backoff_reason}",
                    "request_sent": False}

        base = self.market_base if (use_market_host and not signed) else self.trade_base
        headers = {"User-Agent": UA}
        body_bytes: bytes | None = None
        url = f"{base}{path}"
        payload_for_sig = ""

        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        if method.upper() == "GET":
            qs = urllib.parse.urlencode(clean_params)
            if qs:
                url = f"{url}?{qs}"
            payload_for_sig = qs
        else:
            payload_for_sig = json.dumps(clean_params, separators=(",", ":"))
            body_bytes = payload_for_sig.encode("utf-8")
            headers["Content-Type"] = "application/json"

        if signed:
            if not self.api_key or not self.api_secret:
                return {"retCode": -401, "retMsg": "missing BYBIT_DEMO_API_KEY/SECRET", "request_sent": False}
            self.sync_server_time()
            ts = str(int(time.time() * 1000.0 + self._offset_ms))
            rw = str(RECV_WINDOW_MS)
            headers.update(
                {
                    "X-BAPI-API-KEY": self.api_key,
                    "X-BAPI-TIMESTAMP": ts,
                    "X-BAPI-RECV-WINDOW": rw,
                    "X-BAPI-SIGN": self._sign_v5(ts, payload_for_sig, rw),
                }
            )

        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method.upper())
        try:
            raw_text, _ = _urlopen_deadline(req)
            data = json.loads(raw_text)
        except urllib.error.HTTPError as ex:
            body_txt = ex.read().decode("utf-8", "replace")[:400]
            if ex.code in (403, 418, 429):
                self._backoff_until = time.time() + 60.0
                self._backoff_reason = f"HTTP {ex.code}"
                self._save_backoff()
            return {"retCode": -ex.code, "retMsg": f"HTTP {ex.code}: {body_txt}"}
        except Exception as ex:
            return {"retCode": -1, "retMsg": str(ex)}

        rc = int(data.get("retCode", -1)) if isinstance(data, dict) else -1
        # 10002 = invalid request timestamp; retry GET once after resync (never auto-resend POST writes)
        if rc == 10002 and signed and not _retried_ts:
            self.sync_server_time(force=True)
            if method.upper() == "GET":
                return self._request(method, path, params, signed=signed, use_market_host=use_market_host, _retried_ts=True)
        if rc == 10006:  # too many visits / rate limit
            # Only retry idempotent read-only GET requests with jittered backoff; never auto-resend POST writes.
            if method.upper() == "GET" and _rl_attempt < self._rl_max_retries:
                delay = (1.5 * (2 ** _rl_attempt)) + random.uniform(0.3, 1.5)
                self._rl_sleep_fn(delay)
                return self._request(
                    method,
                    path,
                    params,
                    signed=signed,
                    use_market_host=use_market_host,
                    _retried_ts=_retried_ts,
                    _rl_attempt=_rl_attempt + 1,
                )
            self._backoff_until = time.time() + 30.0 + random.uniform(0.0, 10.0)
            self._backoff_reason = "retCode 10006 rate limit"
            self._save_backoff()
        return data if isinstance(data, dict) else {"retCode": -1, "retMsg": "non-dict response"}

    # -- position index helper --

    def position_idx(self, pos_side: str) -> int:
        if not self.hedge_mode:
            return 0
        return 1 if pos_side == "long" else 2

    # -- public market data (official api.bybit.com) --

    def fetch_symbol_filters(self, symbols: tuple[str, ...] | list[str]) -> dict[str, ExchangeFilter]:
        out: dict[str, ExchangeFilter] = {}
        for sym in symbols:
            r = self._request(
                "GET",
                "/v5/market/instruments-info",
                {"category": self.category, "symbol": sym},
                signed=False,
                use_market_host=True,
            )
            lst = ((r.get("result") or {}).get("list") or []) if r.get("retCode") == 0 else []
            if not lst:
                raise RuntimeError(f"Bybit instruments-info failed for {sym}: {r}")
            x = lst[0]
            pf = x.get("priceFilter") or {}
            lf = x.get("lotSizeFilter") or {}
            out[sym] = ExchangeFilter(
                symbol=sym,
                tick=float(pf["tickSize"]),
                step=float(lf["qtyStep"]),
                min_qty=float(lf["minOrderQty"]),
                min_notional=float(lf.get("minNotionalValue") or 5.0),
                compress_width=infer_compress_width(sym),
                settle_coin=str(x.get("settleCoin") or self.settle_coin),
            )
        return out

    def get_klines(self, sym: str, interval: str, limit: int = 200) -> list[dict[str, Any]]:
        """Return strictly closed ascending klines [{t, o, h, l, c, v, close_t}, ...]."""
        bybit_iv = self._INTERVAL_MAP.get(interval, interval)
        span_ms = _interval_ms(interval)
        # Bybit caps single-page limit at 1000; fetch limit+2 to safely drop forming bar
        want = min(1000, max(10, int(limit) + 2))
        r = self._request(
            "GET",
            "/v5/market/kline",
            {"category": self.category, "symbol": sym, "interval": bybit_iv, "limit": want},
            signed=False,
            use_market_host=True,
        )
        if r.get("retCode") != 0:
            raise RuntimeError(f"Bybit kline failed ({sym} {interval}): {r}")
        server_ms = int(r.get("time") or (time.time() * 1000))
        rows = (r.get("result") or {}).get("list") or []
        bars: list[dict[str, Any]] = []
        for row in rows:
            t = int(row[0])
            close_t = t + span_ms - 1
            if close_t >= server_ms:
                continue  # strictly closed bars only (zero lookahead)
            bars.append(
                {
                    "t": t,
                    "close_t": close_t,
                    "o": float(row[1]),
                    "h": float(row[2]),
                    "l": float(row[3]),
                    "c": float(row[4]),
                    "v": float(row[5]),
                }
            )
        bars.sort(key=lambda b: b["t"])
        return bars[-int(limit) :]

    def get_mark_price(self, sym: str) -> float:
        r = self._request(
            "GET",
            "/v5/market/tickers",
            {"category": self.category, "symbol": sym},
            signed=False,
            use_market_host=True,
        )
        if r.get("retCode") != 0:
            raise RuntimeError(f"Bybit tickers failed ({sym}): {r}")
        lst = (r.get("result") or {}).get("list") or []
        if not lst:
            raise RuntimeError(f"Bybit tickers empty for {sym}")
        px = lst[0].get("markPrice") or lst[0].get("lastPrice")
        return float(px)

    # -- account, setup & queries --

    def get_wallet_balance(self, coin: str | None = None) -> dict[str, Any]:
        target = (coin or self.settle_coin).upper()
        r = self._request("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED", "coin": target})
        if r.get("retCode") != 0:
            raise RuntimeError(f"Bybit wallet-balance failed: {r}")
        accs = (r.get("result") or {}).get("list") or []
        for acc in accs:
            for c in acc.get("coin") or []:
                if str(c.get("coin", "")).upper() == target:
                    wb = float(c.get("walletBalance") or 0.0)
                    eq = float(c.get("equity") or wb)
                    avail = float(c.get("availableToWithdraw") or wb)
                    return {"coin": target, "wallet": wb, "equity": eq, "available": avail}
        return {"coin": target, "wallet": 0.0, "equity": 0.0, "available": 0.0}

    def _ensure_isolated_margin(self, sym: str, leverage: str) -> dict[str, Any]:
        # A 100028 identifies the account type, regardless of whether switching
        # the account-wide mode succeeds. Classic accounts still set each symbol.
        if self._uta_margin_result is None:
            symbol_reply = self._request(
                "POST",
                "/v5/position/switch-isolated",
                {"category": self.category, "symbol": sym, "tradeMode": 1,
                 "buyLeverage": leverage, "sellLeverage": leverage},
            )
            code = symbol_reply.get("retCode")
            if code in (0, *self._BENIGN_ISO_CODES):
                return {"margin_mode": "ISOLATED"}
            if code not in self._UTA_FORBIDDEN_ISO_CODES:
                return {"margin_warn": symbol_reply}
        elif "margin_mode" in self._uta_margin_result or time.monotonic() < self._uta_margin_retry_at:
            return self._uta_margin_result

        account_reply = self._request(
            "POST", "/v5/account/set-margin-mode", {"setMarginMode": "ISOLATED_MARGIN"},
        )
        if account_reply.get("retCode") == 0 and not (account_reply.get("result") or {}).get("reasons"):
            self._uta_margin_result = {"margin_mode": "ISOLATED_UTA"}
        else:
            self._uta_margin_result = {"margin_warn": account_reply}
            self._uta_margin_retry_at = time.monotonic() + self._UTA_MARGIN_RETRY_SEC
        return self._uta_margin_result

    def ensure_symbol_setup(
        self,
        sym: str,
        leverage: int,
        hedge_mode: bool | None = None,
        isolate_margin: bool = True,
    ) -> dict[str, Any]:
        hm = self.hedge_mode if hedge_mode is None else bool(hedge_mode)
        out: dict[str, Any] = {"symbol": sym}
        mode_val = 3 if hm else 0
        rm = self._request(
            "POST",
            "/v5/position/switch-mode",
            {"category": self.category, "symbol": sym, "mode": mode_val},
        )
        if rm.get("retCode") not in (0, *self._BENIGN_MODE_CODES):
            return {**out, "mode_ok": False, "mode_err": rm}
        out.update(mode_ok=True, mode=mode_val)
        lev_s = str(int(leverage))
        if isolate_margin:
            out.update(self._ensure_isolated_margin(sym, lev_s))
        rl = self._request(
            "POST",
            "/v5/position/set-leverage",
            {"category": self.category, "symbol": sym, "buyLeverage": lev_s, "sellLeverage": lev_s},
        )
        if rl.get("retCode") not in (0, *self._BENIGN_LEV_CODES):
            out["leverage_err"] = rl
        else:
            out["leverage"] = int(leverage)
        return out

    def get_positions(self, symbols: tuple[str, ...] | list[str] | None = None) -> list[dict[str, Any]]:
        r = self._request("GET", "/v5/position/list", {"category": self.category, "settleCoin": self.settle_coin, "limit": 100})
        if r.get("retCode") != 0:
            raise RuntimeError(f"Bybit position/list failed: {r}")
        wanted = set(symbols) if symbols else None
        out: list[dict[str, Any]] = []
        for p in (r.get("result") or {}).get("list") or []:
            sym = str(p.get("symbol") or "")
            if wanted is not None and sym not in wanted:
                continue
            size = float(p.get("size") or 0.0)
            if size <= 0.0:
                continue
            side = "long" if str(p.get("side", "")).lower() == "buy" else "short"
            out.append(
                {
                    "symbol": sym,
                    "side": side,
                    "qty": size,
                    "entry": float(p.get("avgPrice") or 0.0),
                    "mark": float(p.get("markPrice") or 0.0),
                    "unrealized": float(p.get("unrealisedPnl") or 0.0),
                    "leverage": int(float(p.get("leverage") or 1)),
                    "position_idx": int(p.get("positionIdx") or 0),
                }
            )
        return out

    def get_open_orders(self, sym: str) -> list[dict[str, Any]]:
        """Fetch BOTH regular active orders and conditional StopOrders on Bybit v5."""
        merged: dict[str, dict[str, Any]] = {}
        for filt in ("Order", "StopOrder"):
            r = self._request(
                "GET",
                "/v5/order/realtime",
                {"category": self.category, "symbol": sym, "orderFilter": filt, "limit": 50},
            )
            if r.get("retCode") != 0:
                raise RuntimeError(f"Bybit order/realtime failed ({sym} {filt}): {r}")
            for o in (r.get("result") or {}).get("list") or []:
                oid = str(o.get("orderId") or "")
                if oid:
                    merged[oid] = o
        return list(merged.values())

    def get_order_by_cid(self, sym: str, client_order_id: str) -> dict[str, Any]:
        """Look up order status across realtime (Order + StopOrder) and order history.

        Returns status='UNKNOWN' if any underlying query fails with a transport/HTTP/rate-limit
        error and the order was not positively located, so transient outages are never
        mistaken for status='NOT_FOUND'.
        """
        cid = str(client_order_id)[:36]
        any_error = False
        last_err: Any = None
        for filt in ("StopOrder", "Order"):
            r = self._request(
                "GET",
                "/v5/order/realtime",
                {"category": self.category, "symbol": sym, "orderLinkId": cid, "orderFilter": filt},
            )
            if r.get("retCode") == 0:
                lst = (r.get("result") or {}).get("list") or []
                for row in lst:
                    if row.get("orderLinkId") == cid and row.get("symbol") == sym:
                        return self._normalize_order(row, self.settle_coin)
            else:
                any_error = True
                last_err = r
        for filt in ("Order", "StopOrder"):
            rh = self._request(
                "GET",
                "/v5/order/history",
                {"category": self.category, "symbol": sym, "orderLinkId": cid, "orderFilter": filt, "limit": 5},
            )
            if rh.get("retCode") == 0:
                lst = (rh.get("result") or {}).get("list") or []
                for row in lst:
                    if row.get("orderLinkId") == cid and row.get("symbol") == sym:
                        return self._normalize_order(row, self.settle_coin)
            else:
                any_error = True
                last_err = rh
        if any_error:
            return {"status": "UNKNOWN", "client_order_id": cid, "error": last_err}
        return {"status": "NOT_FOUND", "client_order_id": cid}

    def get_market_executions(self, sym: str, client_order_id: str) -> dict[str, Any]:
        """Cumulative execution evidence for one CID; fills alone do not establish a terminal status."""
        cid = str(client_order_id)[:36]
        if not cid:
            return {}
        params = {"category": self.category, "symbol": sym, "orderLinkId": cid, "limit": 100}
        fills: dict[str, tuple[float, float, float | None, int]] = {}
        cursors: set[str] = set()
        # A partial page set must never be used as a cumulative fill or fee.
        for _ in range(50):
            result = self._request("GET", "/v5/execution/list", params)
            page = result.get("result") if result.get("retCode") == 0 else None
            if not isinstance(page, dict) or not isinstance(page.get("list"), list):
                return {}
            for row in page["list"]:
                if not isinstance(row, dict):
                    return {}
                if row.get("symbol") != sym or row.get("orderLinkId") != cid or row.get("execType") != "Trade":
                    continue
                exec_id = row.get("execId")
                if not exec_id:
                    return {}
                try:
                    qty = float(row["execQty"])
                    price = float(row["execPrice"])
                    value = float(row.get("execValue") or qty * price)
                    updated_ms = int(row["execTime"])
                except (KeyError, TypeError, ValueError, OverflowError):
                    return {}
                if not all(math.isfinite(n) and n > 0 for n in (qty, price, value)) or updated_ms < 0:
                    return {}
                fee = None
                if not row.get("feeCurrency") or row["feeCurrency"] == self.settle_coin:
                    fee = self._fee_amount(row.get("execFee"))
                fill = (qty, value, fee, updated_ms)
                if exec_id in fills and fills[exec_id] != fill:
                    return {}
                fills[exec_id] = fill
            cursor = page.get("nextPageCursor")
            if not cursor:
                break
            if cursor in cursors:
                return {}
            cursors.add(cursor)
            params = {**params, "cursor": cursor}
        else:
            return {}

        if not fills:
            return {}
        quantities, values, fees, timestamps = zip(*fills.values())
        qty = math.fsum(quantities)
        value = math.fsum(values)
        return {
            "status": "UNKNOWN",
            "client_order_id": cid,
            "symbol": sym,
            "filled_qty": qty,
            "filled_value": value,
            "avg_price": value / qty,
            "fee": None if None in fees else math.fsum(fees),
            "updated_ms": max(timestamps),
        }

    @staticmethod
    def _fee_amount(value: Any) -> float | None:
        try:
            amount = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return amount if math.isfinite(amount) else None

    @staticmethod
    def _normalize_order(o: dict[str, Any], settle_coin: str = "USDT") -> dict[str, Any]:
        raw_st = str(o.get("orderStatus") or "")
        if raw_st == "Triggered" or (raw_st == "PartiallyFilled" and float(o.get("triggerPrice") or 0) > 0):
            st = "TRIGGERED"
        elif raw_st in ("New", "Untriggered", "PartiallyFilled"):
            st = "OPEN"
        elif raw_st == "Filled":
            st = "FILLED"
        elif raw_st in ("Cancelled", "Rejected", "Deactivated", "PartiallyFilledCanceled"):
            st = "CANCELLED"
        else:
            st = raw_st.upper() or "UNKNOWN"
        detail = o.get("cumFeeDetail")
        fee = detail.get(settle_coin) if isinstance(detail, dict) and detail else o.get("cumExecFee")
        executed = o.get("cumExecQty")
        value = o.get("cumExecValue")
        filled_qty = float(executed) if executed not in (None, "") else (0.0 if raw_st == "Deactivated" else None)
        return {
            "status": st,
            "raw_status": raw_st,
            "order_id": str(o.get("orderId") or ""),
            "client_order_id": str(o.get("orderLinkId") or ""),
            "symbol": str(o.get("symbol") or ""),
            "side": str(o.get("side") or ""),
            "qty": float(o.get("qty") or 0.0),
            "filled_qty": filled_qty,
            "filled_value": float(value) if value not in (None, "") else None,
            "avg_price": float(o.get("avgPrice") or 0.0),
            "fee": BybitAdapter._fee_amount(fee),
            "trigger_price": float(o.get("triggerPrice") or 0.0),
            "reduce_only": bool(o.get("reduceOnly")),
            "working_stop": raw_st == "Untriggered" and float(o.get("triggerPrice") or 0) > 0,
            "updated_ms": int(o.get("updatedTime") or 0),
        }

    # -- order placement & cancellation --

    def place_stop_entry(
        self,
        sym: str,
        pos_side: str,
        qty: float,
        trigger_px: float,
        client_order_id: str,
    ) -> dict[str, Any]:
        """Place conditional breakout entry STOP_MARKET (MarkPrice trigger)."""
        side = "Buy" if pos_side == "long" else "Sell"
        tdir = 1 if pos_side == "long" else 2  # 1=rise to trigger, 2=fall to trigger
        body = {
            "category": self.category,
            "symbol": sym,
            "side": side,
            "orderType": "Market",
            "qty": R.fmt_qty(qty, sym),
            "triggerPrice": R.fmt_price(trigger_px, sym),
            "triggerDirection": tdir,
            "triggerBy": "MarkPrice",
            "reduceOnly": False,
            "positionIdx": self.position_idx(pos_side),
            "orderLinkId": str(client_order_id)[:36],
        }
        r = self._request("POST", "/v5/order/create", body)
        if r.get("retCode") == 0:
            res = r.get("result") or {}
            return {"ok": True, "order_id": str(res.get("orderId") or ""), "client_order_id": str(res.get("orderLinkId") or body["orderLinkId"]), "raw": r}
        return {"ok": False, "error": r}

    def place_market_entry(
        self,
        sym: str,
        pos_side: str,
        qty: float,
        client_order_id: str,
    ) -> dict[str, Any]:
        """Place immediate market entry order."""
        side = "Buy" if pos_side == "long" else "Sell"
        body = {
            "category": self.category,
            "symbol": sym,
            "side": side,
            "orderType": "Market",
            "qty": R.fmt_qty(qty, sym),
            "reduceOnly": False,
            "positionIdx": self.position_idx(pos_side),
            "orderLinkId": str(client_order_id)[:36],
        }
        r = self._request("POST", "/v5/order/create", body)
        if r.get("retCode") == 0:
            res = r.get("result") or {}
            return {"ok": True, "order_id": str(res.get("orderId") or ""), "client_order_id": str(res.get("orderLinkId") or body["orderLinkId"]), "raw": r}
        return {"ok": False, "error": r}

    def place_reduce_stop(
        self,
        sym: str,
        pos_side: str,
        qty: float,
        stop_px: float,
        client_order_id: str,
    ) -> dict[str, Any]:
        """Place per-book reduce-only conditional STOP_MARKET (MarkPrice trigger).

        Using reduce-only conditional orders instead of position-level set-trading-stop
        allows Book A (E0) and Book B (B4) to maintain independent stops even when both
        hold the same symbol & side on a single Hedge Mode account.
        """
        close_side = "Sell" if pos_side == "long" else "Buy"
        tdir = 2 if pos_side == "long" else 1  # long SL triggers on fall (2); short SL on rise (1)
        body = {
            "category": self.category,
            "symbol": sym,
            "side": close_side,
            "orderType": "Market",
            "qty": R.fmt_qty(qty, sym),
            "triggerPrice": R.fmt_price(stop_px, sym),
            "triggerDirection": tdir,
            "triggerBy": "MarkPrice",
            "reduceOnly": True,
            "closeOnTrigger": True,
            "positionIdx": self.position_idx(pos_side),
            "orderLinkId": str(client_order_id)[:36],
        }
        r = self._request("POST", "/v5/order/create", body)
        if r.get("retCode") == 0:
            res = r.get("result") or {}
            return {"ok": True, "order_id": str(res.get("orderId") or ""), "client_order_id": str(res.get("orderLinkId") or body["orderLinkId"]), "raw": r}
        return {"ok": False, "error": r}

    def close_position_market(
        self,
        sym: str,
        pos_side: str,
        qty: float,
        client_order_id: str,
    ) -> dict[str, Any]:
        close_side = "Sell" if pos_side == "long" else "Buy"
        body = {
            "category": self.category,
            "symbol": sym,
            "side": close_side,
            "orderType": "Market",
            "qty": R.fmt_qty(qty, sym),
            "reduceOnly": True,
            "positionIdx": self.position_idx(pos_side),
            "orderLinkId": str(client_order_id)[:36],
        }
        r = self._request("POST", "/v5/order/create", body)
        if r.get("retCode") == 0:
            res = r.get("result") or {}
            return {"ok": True, "order_id": str(res.get("orderId") or ""), "client_order_id": str(res.get("orderLinkId") or body["orderLinkId"]), "raw": r}
        return {"ok": False, "error": r}

    def cancel_order(self, sym: str, *, order_id: str | None = None, client_order_id: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"category": self.category, "symbol": sym}
        if order_id:
            body["orderId"] = str(order_id)
        elif client_order_id:
            body["orderLinkId"] = str(client_order_id)[:36]
        else:
            return {"ok": False, "error": "need order_id or client_order_id"}
        r = self._request("POST", "/v5/order/cancel", body)
        if r.get("retCode") in (0, *self._NOT_FOUND_CANCEL_CODES):
            return {"ok": True, "raw": r}
        return {"ok": False, "error": r}


# ---------------------------------------------------------------------------
# Binance Futures Adapter (preserves Binance Demo / Live option support)
# ---------------------------------------------------------------------------

class BinanceAdapter:
    """Binance USDⓈ-M Futures adapter (Hedge Mode + Isolated Margin + official fapi market data)."""

    exchange_name = "binance"
    MARKET_BASE = "https://fapi.binance.com"
    _NOT_FOUND_CODES = {-2013}
    _BENIGN_CANCEL_CODES = {-2011, -2013}

    def __init__(
        self,
        api_key: str | None = None,
        api_secret: str | None = None,
        *,
        trade_base: str | None = None,
        market_base: str | None = None,
        settle_coin: str = "USDC",
        hedge_mode: bool = True,
        public_only: bool = False,
        backoff_path: str | None = None,
    ) -> None:
        self.settle_coin = settle_coin.upper()
        self.hedge_mode = bool(hedge_mode)
        self.market_base = (market_base or self.MARKET_BASE).rstrip("/")
        if public_only:
            # The signing engine holds process-global keys. A public adapter must
            # neither modify those keys nor use a later trading adapter's keys.
            self.E = None
            self.trade_base = (trade_base or "https://demo-fapi.binance.com").rstrip("/")
            self.api_key = self.api_secret = ""
            return
        from bot import engine as E

        self.E = E
        self.E.configure_trade_base((trade_base or self.E.BASE).rstrip("/"), backoff_path)
        if api_key is not None:
            self.E.KEY = str(api_key).strip()
        if api_secret is not None:
            self.E.SEC = str(api_secret).strip()
        self.trade_base = str(self.E.BASE or "https://demo-fapi.binance.com").rstrip("/")
        self.api_key = str(self.E.KEY or "")
        self.api_secret = str(self.E.SEC or "")

    def account_identity(self) -> str:
        if self.E is None:
            return ""
        key = self.api_key or str(self.E.KEY or "")
        if not key:
            return ""
        base = self.trade_base or str(self.E.BASE or "")
        digest = hashlib.sha256(f"binance|{base}|{key}".encode("utf-8")).hexdigest()[:16]
        return f"binance_{digest}"

    def position_idx(self, pos_side: str) -> int:
        if not self.hedge_mode:
            return 0
        return 1 if pos_side == "long" else 2

    def position_side_str(self, pos_side: str) -> str | None:
        if not self.hedge_mode:
            return None
        return "LONG" if pos_side == "long" else "SHORT"

    def backoff_remaining(self) -> float:
        return self.E.backoff_remaining() if self.E is not None else 0.0

    @property
    def _trade_engine(self):
        if self.E is None:
            raise RuntimeError("Public-data Binance adapter has no trading credentials")
        return self.E

    def _public_get(self, path: str, params: dict[str, Any]) -> Any:
        qs = urllib.parse.urlencode(params)
        req = urllib.request.Request(f"{self.market_base}{path}?{qs}", headers={"User-Agent": UA})
        raw, _ = _urlopen_deadline(req)
        return json.loads(raw)

    def fetch_symbol_filters(self, symbols: tuple[str, ...] | list[str]) -> dict[str, ExchangeFilter]:
        info = self._public_get("/fapi/v1/exchangeInfo", {})
        by_sym = {str(s["symbol"]).upper(): s for s in info.get("symbols") or []}
        out: dict[str, ExchangeFilter] = {}
        for sym in symbols:
            if sym in R.TICK:
                out[sym] = ExchangeFilter(
                    symbol=sym,
                    tick=float(R.TICK[sym]),
                    step=float(R.QTY_STEP[sym]),
                    min_qty=float(R.MIN_QTY[sym]),
                    min_notional=float(R.MIN_NOTIONAL[sym]),
                    compress_width=infer_compress_width(sym),
                    settle_coin=self.settle_coin,
                )
                continue
            x = by_sym.get(sym.upper())
            if not x:
                raise RuntimeError(f"Binance exchangeInfo missing {sym}")
            fmap = {f["filterType"]: f for f in x.get("filters") or []}
            out[sym] = ExchangeFilter(
                symbol=sym,
                tick=float(fmap["PRICE_FILTER"]["tickSize"]),
                step=float(fmap["LOT_SIZE"]["stepSize"]),
                min_qty=float(fmap["LOT_SIZE"]["minQty"]),
                min_notional=float((fmap.get("MIN_NOTIONAL") or {}).get("notional") or 5.0),
                compress_width=infer_compress_width(sym),
                settle_coin=str(x.get("marginAsset") or self.settle_coin),
            )
        return out

    def get_klines(self, sym: str, interval: str, limit: int = 200) -> list[dict[str, Any]]:
        rows = self._public_get("/fapi/v1/klines", {"symbol": sym, "interval": interval, "limit": min(1500, int(limit) + 2)})
        now_ms = int(time.time() * 1000)
        bars: list[dict[str, Any]] = []
        for row in rows:
            t = int(row[0])
            close_t = int(row[6])
            if close_t >= now_ms:
                continue
            bars.append(
                {
                    "t": t,
                    "close_t": close_t,
                    "o": float(row[1]),
                    "h": float(row[2]),
                    "l": float(row[3]),
                    "c": float(row[4]),
                    "v": float(row[5]),
                }
            )
        bars.sort(key=lambda b: b["t"])
        return bars[-int(limit) :]

    def get_mark_price(self, sym: str) -> float:
        r = self._public_get("/fapi/v1/premiumIndex", {"symbol": sym})
        return float(r["markPrice"])

    def get_all_mark_prices(self) -> dict[str, float]:
        rows = self._public_get("/fapi/v1/premiumIndex", {})
        out: dict[str, float] = {}
        if isinstance(rows, list):
            for r in rows:
                if not isinstance(r, dict):
                    continue
                sym = str(r.get("symbol") or "").upper()
                try:
                    mp = float(r.get("markPrice") or 0.0)
                except (TypeError, ValueError):
                    mp = 0.0
                if sym and math.isfinite(mp) and mp > 0:
                    out[sym] = mp
        return out

    def discover_liquid_usdt_perps(
        self,
        *,
        pool_size: int = 80,
        min_24h_vol: float = 10_000_000.0,
        min_age_days: int = 90,
    ) -> list[str]:
        """Discover active USDT linear perpetuals aged >= min_age_days sorted by 24h quote volume."""
        stables = {"USDC", "FDUSD", "TUSD", "USDP", "BUSD", "DAI", "USDE", "USDT", "EUR"}
        info = self._public_get("/fapi/v1/exchangeInfo", {})
        tickers = self._public_get("/fapi/v1/ticker/24hr", {})
        vol_by_sym: dict[str, float] = {}
        if isinstance(tickers, list):
            for t in tickers:
                if isinstance(t, dict) and t.get("symbol"):
                    try:
                        vol_by_sym[str(t["symbol"]).upper()] = float(t.get("quoteVolume") or 0.0)
                    except (TypeError, ValueError):
                        pass

        now_ms = int(time.time() * 1000)
        cutoff_ms = now_ms - int(min_age_days) * 86_400_000
        filters_to_install: dict[str, ExchangeFilter] = {}
        candidates: list[tuple[float, str]] = []

        for s in info.get("symbols") or []:
            if not isinstance(s, dict):
                continue
            if s.get("contractType") != "PERPETUAL" or s.get("status") != "TRADING":
                continue
            if str(s.get("quoteAsset") or "").upper() != "USDT":
                continue
            base_asset = str(s.get("baseAsset") or "").upper()
            if base_asset in stables:
                continue
            onboard_ms = int(s.get("onboardDate") or 0)
            if onboard_ms > cutoff_ms:
                continue
            sym = str(s.get("symbol") or "").upper()
            if not sym:
                continue
            qv24 = vol_by_sym.get(sym, 0.0)
            if qv24 < min_24h_vol * 0.5:
                continue
            fmap = {f["filterType"]: f for f in s.get("filters") or [] if isinstance(f, dict) and "filterType" in f}
            pf = fmap.get("PRICE_FILTER") or {}
            ls = fmap.get("LOT_SIZE") or {}
            if not pf.get("tickSize") or not ls.get("stepSize"):
                continue
            filters_to_install[sym] = ExchangeFilter(
                symbol=sym,
                tick=float(pf["tickSize"]),
                step=float(ls["stepSize"]),
                min_qty=float(ls.get("minQty") or ls["stepSize"]),
                min_notional=float((fmap.get("MIN_NOTIONAL") or {}).get("notional") or 5.0),
                compress_width=infer_compress_width(sym),
                settle_coin="USDT",
            )
            candidates.append((qv24, sym))

        candidates.sort(key=lambda item: (-item[0], item[1]))
        chosen = [sym for _, sym in candidates[: max(1, int(pool_size))]]
        if chosen:
            install_symbol_filters({sym: filters_to_install[sym] for sym in chosen})
        return chosen

    def get_klines_rich(self, sym: str, interval: str = "1h", limit: int = 180) -> list[dict[str, Any]]:
        """Fetch strictly closed klines including quote asset volume (qv) and taker buy quote volume (tbq)."""
        rows = self._public_get(
            "/fapi/v1/klines",
            {"symbol": sym, "interval": interval, "limit": min(1500, int(limit) + 2)},
        )
        now_ms = int(time.time() * 1000)
        bars: list[dict[str, Any]] = []
        for row in rows:
            t = int(row[0])
            close_t = int(row[6])
            if close_t >= now_ms:
                continue
            bars.append(
                {
                    "t": t,
                    "close_t": close_t,
                    "o": float(row[1]),
                    "h": float(row[2]),
                    "l": float(row[3]),
                    "c": float(row[4]),
                    "v": float(row[5]),
                    "qv": float(row[7]),
                    "tbq": float(row[10]),
                }
            )
        bars.sort(key=lambda b: b["t"])
        return bars[-int(limit) :]

    def get_funding_rates(self, sym: str, limit: int = 200) -> list[dict[str, Any]]:
        rows = self._public_get("/fapi/v1/fundingRate", {"symbol": sym, "limit": min(1000, int(limit))})
        out: list[dict[str, Any]] = []
        if isinstance(rows, list):
            for r in rows:
                if not isinstance(r, dict):
                    continue
                try:
                    out.append({"ts": int(r["fundingTime"]), "rate": float(r["fundingRate"])})
                except (KeyError, TypeError, ValueError):
                    continue
        out.sort(key=lambda x: x["ts"])
        return out

    def get_open_interest_hist(self, sym: str, period: str = "1h", limit: int = 12) -> list[dict[str, Any]]:
        rows = self._public_get(
            "/futures/data/openInterestHist",
            {"symbol": sym, "period": period, "limit": min(500, int(limit))},
        )
        out: list[dict[str, Any]] = []
        if isinstance(rows, list):
            for r in rows:
                if not isinstance(r, dict):
                    continue
                try:
                    out.append(
                        {
                            "ts": int(r["timestamp"]),
                            "oi": float(r["sumOpenInterest"]),
                            "oi_val": float(r.get("sumOpenInterestValue") or 0.0),
                        }
                    )
                except (KeyError, TypeError, ValueError):
                    continue
        out.sort(key=lambda x: x["ts"])
        return out

    def get_wallet_balance(self, coin: str | None = None) -> dict[str, Any]:
        target = (coin or self.settle_coin).upper()
        acct = self._trade_engine.account()
        if isinstance(acct, dict) and not acct.get("ERR") and isinstance(acct.get("assets"), list):
            for a in acct["assets"]:
                if str(a.get("asset", "")).upper() == target:
                    wb = float(a.get("walletBalance") or 0.0)
                    eq = float(a.get("marginBalance") or (wb + float(a.get("unrealizedProfit") or 0.0)))
                    avail = float(a.get("availableBalance") or wb)
                    return {"coin": target, "wallet": wb, "equity": eq, "available": avail}
        bal = self._trade_engine.balances()
        for b in bal:
            if str(b.get("asset", "")).upper() == target:
                wb = float(b.get("balance") or 0.0)
                avail = float(b.get("availableBalance") or wb)
                return {"coin": target, "wallet": wb, "equity": wb + float(b.get("crossUnPnl") or 0.0), "available": avail}
        return {"coin": target, "wallet": 0.0, "equity": 0.0, "available": 0.0}

    def ensure_symbol_setup(
        self,
        sym: str,
        leverage: int,
        hedge_mode: bool | None = None,
        isolate_margin: bool = True,
    ) -> dict[str, Any]:
        hm = self.hedge_mode if hedge_mode is None else bool(hedge_mode)
        res = self._trade_engine.set_isolated_leverage(sym, int(leverage), hedge_mode=hm, isolate_margin=isolate_margin)
        return {"symbol": sym, "hedge_mode": hm, "mode_ok": res.get("mode_ok") is True, "res": res}

    def get_positions(self, symbols: tuple[str, ...] | list[str] | None = None) -> list[dict[str, Any]]:
        wanted = set(symbols) if symbols else None
        out = []
        for p in self._trade_engine.positions():
            sym = str(p.get("symbol") or "")
            if wanted is not None and sym not in wanted:
                continue
            amt = float(p.get("positionAmt") or 0.0)
            if amt == 0.0:
                continue
            ps = str(p.get("positionSide") or "BOTH").upper()
            if ps == "LONG":
                side = "long"
                pidx = 1
            elif ps == "SHORT":
                side = "short"
                pidx = 2
            else:
                side = "long" if amt > 0 else "short"
                pidx = 0
            out.append(
                {
                    "symbol": sym,
                    "side": side,
                    "qty": abs(amt),
                    "entry": float(p.get("entryPrice") or 0.0),
                    "mark": float(p.get("markPrice") or 0.0),
                    "unrealized": float(p.get("unRealizedProfit") or 0.0),
                    "leverage": int(float(p.get("leverage") or 1)),
                    "position_idx": pidx,
                }
            )
        return out

    def get_open_orders(self, sym: str) -> list[dict[str, Any]]:
        algos = self._trade_engine.open_algos(sym)
        if isinstance(algos, dict) and algos.get("ERR"):
            raise RuntimeError(f"Binance openAlgoOrders failed ({sym}): {algos}")
        regs = self._trade_engine.open_orders(sym)
        if isinstance(regs, dict) and regs.get("ERR"):
            raise RuntimeError(f"Binance openOrders failed ({sym}): {regs}")
        out: list[dict[str, Any]] = []
        if isinstance(algos, list):
            out.extend(algos)
        if isinstance(regs, list):
            out.extend(regs)
        return out

    @classmethod
    def _classify_err(cls, resp: Any) -> str:
        """Return 'ok', 'not_found', or 'error' for a bot.engine response."""
        if not isinstance(resp, dict):
            return "error"
        err = resp.get("ERR")
        if not err:
            return "ok"
        if err in ("NET", "BACKOFF", "CONFIG"):
            return "error"
        body = resp.get("body")
        code = body.get("code") if isinstance(body, dict) else None
        if code in cls._NOT_FOUND_CODES:
            return "not_found"
        return "error"

    @staticmethod
    def _normalize_regular_order(ro: dict[str, Any], cid_fallback: str = "") -> dict[str, Any]:
        raw = str(ro.get("status") or "").upper()
        if raw in ("NEW", "PARTIALLY_FILLED"):
            st = "OPEN"
        elif raw == "FILLED":
            st = "FILLED"
        elif raw in ("CANCELED", "CANCELLED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"):
            st = "CANCELLED"
        else:
            st = raw or "UNKNOWN"
        exec_raw = ro.get("executedQty")
        filled_qty = float(exec_raw) if exec_raw not in (None, "") else None
        quote_raw = ro.get("cumQuote")
        filled_val = float(quote_raw) if quote_raw not in (None, "") and float(quote_raw) > 0 else None
        avg_px = float(ro.get("avgPrice") or 0.0)
        if avg_px <= 0.0 and filled_val and filled_qty and filled_qty > 0:
            avg_px = filled_val / filled_qty
        side = str(ro.get("side") or "").upper()
        position_side = str(ro.get("positionSide") or "").upper()
        closes_hedge_leg = (position_side, side) in (("LONG", "SELL"), ("SHORT", "BUY"))
        return {
            "status": st,
            "raw_status": raw,
            "order_id": str(ro.get("orderId") or ""),
            "client_order_id": str(ro.get("clientOrderId") or cid_fallback),
            "symbol": str(ro.get("symbol") or ""),
            "side": str(ro.get("side") or ""),
            "qty": float(ro.get("origQty") or 0.0),
            "filled_qty": filled_qty,
            "filled_value": filled_val,
            "avg_price": avg_px,
            "fee": None,
            "trigger_price": float(ro.get("stopPrice") or 0.0),
            "reduce_only": str(ro.get("reduceOnly")).lower() == "true" or closes_hedge_leg,
            "working_stop": raw == "NEW" and ro.get("type") == "STOP_MARKET" and float(ro.get("stopPrice") or 0) > 0,
            "updated_ms": int(ro.get("updateTime") or 0),
        }

    def get_order_by_cid(self, sym: str, client_order_id: str) -> dict[str, Any]:
        cid = str(client_order_id)[:36]
        any_error = False
        last_err: Any = None

        r = self._trade_engine.req("/fapi/v1/algoOrder", {"symbol": sym, "clientAlgoId": cid})
        r_cls = self._classify_err(r)
        if (r_cls == "ok" and r.get("algoId") and r.get("symbol") == sym
                and r.get("clientAlgoId") == cid):
            raw = str(r.get("algoStatus") or "").upper()
            actual_oid = r.get("actualOrderId")
            if actual_oid not in (None, "", 0, "0"):
                child = self._trade_engine.req("/fapi/v1/order", {"symbol": sym, "orderId": actual_oid})
                if (self._classify_err(child) != "ok" or str(child.get("orderId")) != str(actual_oid)
                        or child.get("symbol") != sym):
                    return {"status": "UNKNOWN", "raw_status": raw, "client_order_id": cid, "triggered": True}
                norm = self._normalize_regular_order(child, cid_fallback=cid)
                if norm["status"] == "OPEN":
                    norm["status"] = "TRIGGERED"
                norm.update(client_order_id=cid, order_id=str(r["algoId"]), triggered=True,
                            trigger_price=float(r.get("triggerPrice") or 0.0))
                return norm
            if raw in ("NEW", "OPEN", "PENDING"):
                st = "OPEN"
            elif raw in ("TRIGGERING", "TRIGGERED"):
                st = "TRIGGERED"
            elif raw in ("CANCELED", "CANCELLED", "EXPIRED", "REJECTED"):
                st = "CANCELLED"
            else:
                st = "UNKNOWN"
            # quantity and triggerPrice describe the parent instruction, not an execution.
            f_qty = 0.0 if st in ("OPEN", "CANCELLED") else None
            return {
                "status": st,
                "raw_status": raw,
                "order_id": str(r.get("algoId")),
                "client_order_id": str(r.get("clientAlgoId") or cid),
                "symbol": str(r.get("symbol") or sym),
                "side": str(r.get("side") or ""),
                "qty": float(r.get("quantity") or 0.0),
                "filled_qty": f_qty,
                "filled_value": None,
                "avg_price": 0.0,
                "triggered": raw in ("TRIGGERING", "TRIGGERED", "FINISHED"), "parent_only": True,
                "fee": None,
                "trigger_price": float(r.get("triggerPrice") or 0.0),
                "reduce_only": str(r.get("reduceOnly") or "").lower() == "true",
                "updated_ms": int(r.get("updateTime") or r.get("triggerTime") or 0),
            }
        elif r_cls != "not_found":
            any_error = True
            last_err = r

        ro = self._trade_engine.req("/fapi/v1/order", {"symbol": sym, "origClientOrderId": cid})
        ro_cls = self._classify_err(ro)
        if (ro_cls == "ok" and ro.get("orderId") and ro.get("symbol") == sym
                and ro.get("clientOrderId") == cid):
            return self._normalize_regular_order(ro, cid_fallback=cid)
        if ro_cls != "not_found":
            any_error = True
            last_err = ro

        if any_error:
            return {"status": "UNKNOWN", "client_order_id": cid, "error": last_err}
        return {"status": "NOT_FOUND", "client_order_id": cid}

    def get_market_executions(self, sym: str, client_order_id: str) -> dict[str, Any]:
        """Fetch cumulative execution fills & commissions for one CID via /fapi/v1/userTrades."""
        cid = str(client_order_id)[:36]
        if not cid:
            return {}
        order_id: Any = None
        reported_qty = None
        ro = self._trade_engine.req("/fapi/v1/order", {"symbol": sym, "origClientOrderId": cid})
        if (self._classify_err(ro) == "ok" and ro.get("symbol") == sym
                and ro.get("clientOrderId") == cid):
            order_id = ro.get("orderId")
            if order_id not in (None, "", 0, "0"):
                reported_qty = ro.get("executedQty")
        if order_id in (None, "", 0, "0"):
            ra = self._trade_engine.req("/fapi/v1/algoOrder", {"symbol": sym, "clientAlgoId": cid})
            if (self._classify_err(ra) == "ok" and ra.get("symbol") == sym
                    and ra.get("clientAlgoId") == cid):
                order_id = ra.get("actualOrderId")
        if order_id in (None, "", 0, "0"):
            return {}
        trades = self._trade_engine.req("/fapi/v1/userTrades", {"symbol": sym, "orderId": order_id, "limit": 1000})
        if not isinstance(trades, list) or not trades:
            return {}
        fills: dict[str, tuple[float, float, float | None, int]] = {}
        for row in trades:
            if not isinstance(row, dict) or str(row.get("symbol") or "") != sym:
                return {}
            if str(row.get("orderId") or "") != str(order_id):
                continue
            tid = str(row["id"]) if row.get("id") is not None else ""
            if not tid:
                return {}
            try:
                qty = float(row["qty"])
                price = float(row["price"])
                value = float(row.get("quoteQty") or (qty * price))
                ts_ms = int(row["time"])
            except (KeyError, TypeError, ValueError, OverflowError):
                return {}
            if not all(math.isfinite(n) and n > 0 for n in (qty, price, value)) or ts_ms < 0:
                return {}
            fee: float | None = None
            c_asset = str(row.get("commissionAsset") or "").upper()
            if not c_asset or c_asset == self.settle_coin:
                fee = BybitAdapter._fee_amount(row.get("commission"))
            fill = (qty, value, fee, ts_ms)
            if tid in fills and fills[tid] != fill:
                return {}
            fills[tid] = fill
        if not fills:
            return {}
        quantities, values, fees, timestamps = zip(*fills.values())
        tot_q = math.fsum(quantities)
        # A full page can omit earlier fills. Only use it when the order confirms the total.
        if len(trades) >= 1000:
            try:
                if not math.isclose(tot_q, float(reported_qty), rel_tol=1e-12, abs_tol=0.0):
                    return {}
            except (TypeError, ValueError, OverflowError):
                return {}
        tot_v = math.fsum(values)
        return {
            "status": "UNKNOWN",
            "client_order_id": cid,
            "symbol": sym,
            "filled_qty": tot_q,
            "filled_value": tot_v,
            "avg_price": tot_v / tot_q,
            "fee": None if None in fees else math.fsum(fees),
            "updated_ms": max(timestamps),
        }

    def place_stop_entry(self, sym: str, pos_side: str, qty: float, trigger_px: float, client_order_id: str) -> dict[str, Any]:
        side = "BUY" if pos_side == "long" else "SELL"
        cid = str(client_order_id)[:36]
        r = self._trade_engine.place_algo(
            sym, side, "STOP_MARKET", qty, trigger_px,
            reduce=False, cid=cid, position_side=self.position_side_str(pos_side),
        )
        ok = isinstance(r, dict) and not r.get("ERR") and bool(r.get("algoId"))
        return {"ok": ok, "order_id": str(r.get("algoId") or "") if ok else "", "client_order_id": cid, "error": None if ok else r, "raw": r}

    def place_market_entry(self, sym: str, pos_side: str, qty: float, client_order_id: str) -> dict[str, Any]:
        side = "BUY" if pos_side == "long" else "SELL"
        cid = str(client_order_id)[:36]
        r = self._trade_engine.market(
            sym, side, qty, reduce=False, client_order_id=cid, position_side=self.position_side_str(pos_side),
        )
        ok = isinstance(r, dict) and not r.get("ERR") and bool(r.get("orderId"))
        return {"ok": ok, "order_id": str(r.get("orderId") or "") if ok else "", "client_order_id": cid, "error": None if ok else r, "raw": r}

    def place_post_only_entry(
        self,
        sym: str,
        pos_side: str,
        qty: float,
        limit_px: float,
        client_order_id: str,
        **_: Any,
    ) -> dict[str, Any]:
        """Place Post-Only (GTX) passive limit entry; never crosses spread as taker."""
        side = "BUY" if pos_side == "long" else "SELL"
        cid = str(client_order_id)[:36]
        r = self._trade_engine.limit_order(
            sym,
            side,
            qty,
            limit_px,
            time_in_force="GTX",
            reduce=False,
            client_order_id=cid,
            position_side=self.position_side_str(pos_side),
        )
        if isinstance(r, dict) and not r.get("ERR") and bool(r.get("orderId")):
            st = str(r.get("status") or "").upper()
            if st in ("CANCELED", "CANCELLED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"):
                return {
                    "ok": False,
                    "post_only_rejected": True,
                    "order_id": str(r.get("orderId") or ""),
                    "client_order_id": cid,
                    "error": {"ERR": 400, "body": {"code": -5022, "msg": f"Post-Only {st}"}},
                    "raw": r,
                }
            return {"ok": True, "order_id": str(r.get("orderId") or ""), "client_order_id": cid, "error": None, "raw": r}
        body = r.get("body") if isinstance(r, dict) else None
        is_po_rej = isinstance(body, dict) and body.get("code") == -5022
        return {"ok": False, "post_only_rejected": is_po_rej, "order_id": "", "client_order_id": cid, "error": r, "raw": r}

    def place_reduce_tp_limit(
        self,
        sym: str,
        pos_side: str,
        qty: float,
        limit_px: float,
        client_order_id: str,
        **_: Any,
    ) -> dict[str, Any]:
        """Place reduce-only passive take-profit LIMIT order."""
        close_side = "SELL" if pos_side == "long" else "BUY"
        cid = str(client_order_id)[:36]
        r = self._trade_engine.limit_order(
            sym,
            close_side,
            qty,
            limit_px,
            time_in_force="GTC",
            reduce=True,
            client_order_id=cid,
            position_side=self.position_side_str(pos_side),
        )
        ok = isinstance(r, dict) and not r.get("ERR") and bool(r.get("orderId"))
        return {"ok": ok, "order_id": str(r.get("orderId") or "") if ok else "", "client_order_id": cid, "error": None if ok else r, "raw": r}

    def place_reduce_stop(self, sym: str, pos_side: str, qty: float, stop_px: float, client_order_id: str) -> dict[str, Any]:
        close_side = "SELL" if pos_side == "long" else "BUY"
        cid = str(client_order_id)[:36]
        r = self._trade_engine.place_algo(
            sym, close_side, "STOP_MARKET", qty, stop_px,
            reduce=True, cid=cid, position_side=self.position_side_str(pos_side),
        )
        ok = isinstance(r, dict) and not r.get("ERR") and bool(r.get("algoId"))
        return {"ok": ok, "order_id": str(r.get("algoId") or "") if ok else "", "client_order_id": cid, "error": None if ok else r, "raw": r}

    def close_position_market(self, sym: str, pos_side: str, qty: float, client_order_id: str) -> dict[str, Any]:
        close_side = "SELL" if pos_side == "long" else "BUY"
        cid = str(client_order_id)[:36]
        r = self._trade_engine.market(
            sym, close_side, qty, reduce=True, client_order_id=cid, position_side=self.position_side_str(pos_side),
        )
        ok = isinstance(r, dict) and not r.get("ERR") and bool(r.get("orderId"))
        return {"ok": ok, "order_id": str(r.get("orderId") or "") if ok else "", "client_order_id": cid, "error": None if ok else r, "raw": r}

    def cancel_order(self, sym: str, *, order_id: str | None = None, client_order_id: str | None = None) -> dict[str, Any]:
        if not order_id and not client_order_id:
            return {"ok": False, "error": "need order_id or client_order_id"}
        ra = self._trade_engine.cancel_algo(algo_id=order_id, client_algo_id=client_order_id, sym=sym)
        if isinstance(ra, dict) and not ra.get("ERR"):
            return {"ok": True, "raw": ra}
        body = ra.get("body") if isinstance(ra, dict) else None
        code = body.get("code") if isinstance(body, dict) else None
        if not client_order_id or code not in self._BENIGN_CANCEL_CODES:
            return {"ok": False, "error": ra, "triggered": code == -4117}
        # The parent algoId is in a separate namespace from the regular orderId.
        ro = self._trade_engine.cancel_regular_order(sym, order_id=None, client_order_id=client_order_id)
        if isinstance(ro, dict) and not ro.get("ERR"):
            return {"ok": True, "raw": ro}
        body = ro.get("body") if isinstance(ro, dict) else None
        if isinstance(body, dict) and body.get("code") in self._BENIGN_CANCEL_CODES:
            return {"ok": True, "raw": ro}
        return {"ok": False, "error": {"algo": ra, "order": ro}}


# ---------------------------------------------------------------------------
# Paper Shadow Adapter (public live market data + local atomic order matching)
# ---------------------------------------------------------------------------

class PaperAdapter:
    """Zero-exchange-order shadow adapter using official public market data.

    Simulates market fills, conditional STOP_MARKET entries, reduce-only conditional
    stops, adverse slippage (default 2bp), and taker fees (default 4bp) in a local
    dual-backup ledger file so TwoBookDaemon runs the exact same execution code path
    without touching any exchange demo/live account or API keys.
    """

    def __init__(
        self,
        market_adapter: BybitAdapter | BinanceAdapter,
        *,
        ledger_path: str,
        slippage: float = 0.0002,
        taker_fee: float = 0.0004,
        maker_fee: float = 0.0002,
        settle_coin: str | None = None,
        initial_wallet: float = 20_000.0,
    ) -> None:
        self.market = market_adapter
        self.exchange_name = f"paper:{market_adapter.exchange_name}"
        self.ledger_path = ledger_path
        self.slippage = float(slippage)
        self.taker_fee = float(taker_fee)
        self.maker_fee = float(maker_fee)
        self.settle_coin = (settle_coin or getattr(market_adapter, "settle_coin", "USDT")).upper()
        self.initial_wallet = float(initial_wallet)
        self._ledger = self._load_ledger()

    def _load_ledger(self) -> dict[str, Any]:
        if os.path.exists(self.ledger_path) or os.path.exists(statefile.bak_path(self.ledger_path)):
            return statefile.load_state(self.ledger_path)
        data = {"seq": 0, "orders": {}, "positions": {}, "marks": {}}
        statefile.save_state(self.ledger_path, data)
        return data

    def _save_ledger(self) -> None:
        statefile.save_state(self.ledger_path, self._ledger)

    def _slipped_px(self, sym: str, pos_side: str, px: float, *, opening: bool) -> float:
        buying = (pos_side == "long") == opening
        raw = float(px) * (1.0 + self.slippage if buying else 1.0 - self.slippage)
        return float(R.fmt_price(raw, sym))

    def _next_oid(self) -> str:
        self._ledger["seq"] = int(self._ledger.get("seq") or 0) + 1
        return f"PAPER-{self._ledger['seq']}"

    def _apply_pos_delta(self, sym: str, pos_side: str, qty: float, fill_px: float, *, opening: bool, leverage: int = R.FIXED_LEVERAGE) -> None:
        key = f"{sym}:{pos_side}"
        pos = self._ledger["positions"].get(key)
        if opening:
            if pos and float(pos["qty"]) > 0:
                old_q = float(pos["qty"])
                new_q = old_q + float(qty)
                pos["entry"] = (float(pos["entry"]) * old_q + float(fill_px) * float(qty)) / new_q
                pos["qty"] = new_q
            else:
                self._ledger["positions"][key] = {
                    "symbol": sym,
                    "side": pos_side,
                    "qty": float(qty),
                    "entry": float(fill_px),
                    "leverage": int(leverage),
                }
        else:
            if pos:
                rem = float(pos["qty"]) - float(qty)
                step = R.QTY_STEP.get(sym, 0.001)
                if rem <= step * 0.5:
                    self._ledger["positions"].pop(key, None)
                else:
                    pos["qty"] = rem

    def account_identity(self) -> str:
        return ""

    # -- delegated read-only public market data --

    def backoff_remaining(self) -> float:
        return self.market.backoff_remaining()

    def fetch_symbol_filters(self, symbols: tuple[str, ...] | list[str]) -> dict[str, ExchangeFilter]:
        return self.market.fetch_symbol_filters(symbols)

    def get_klines(self, sym: str, interval: str, limit: int = 200) -> list[dict[str, Any]]:
        return self.market.get_klines(sym, interval, limit=limit)

    def get_klines_rich(self, sym: str, interval: str = "1h", limit: int = 180) -> list[dict[str, Any]]:
        return self.market.get_klines_rich(sym, interval=interval, limit=limit)

    def discover_liquid_usdt_perps(
        self,
        *,
        pool_size: int = 80,
        min_24h_vol: float = 10_000_000.0,
        min_age_days: int = 90,
    ) -> list[str]:
        return self.market.discover_liquid_usdt_perps(
            pool_size=pool_size,
            min_24h_vol=min_24h_vol,
            min_age_days=min_age_days,
        )

    def get_funding_rates(self, sym: str, limit: int = 200) -> list[dict[str, Any]]:
        return self.market.get_funding_rates(sym, limit=limit)

    def get_open_interest_hist(self, sym: str, period: str = "1h", limit: int = 12) -> list[dict[str, Any]]:
        return self.market.get_open_interest_hist(sym, period=period, limit=limit)

    def get_all_mark_prices(self) -> dict[str, float]:
        mp = self.market.get_all_mark_prices()
        self._ledger["marks"].update(mp)
        return mp

    def get_mark_price(self, sym: str) -> float:
        px = self.market.get_mark_price(sym)
        self._ledger["marks"][sym] = float(px)
        return float(px)

    # -- local paper matching hooks --

    def on_tick(self, marks: dict[str, float]) -> None:
        """Evaluate open conditional orders against latest live mark prices."""
        now_ms = int(time.time() * 1000)
        changed = False
        self._ledger["marks"].update({k: float(v) for k, v in marks.items()})

        # 1. Check protective reduce_stop orders first
        for o in list(self._ledger["orders"].values()):
            if o.get("status") != "OPEN" or o.get("kind") != "reduce_stop":
                continue
            sym = o["symbol"]
            mark = marks.get(sym)
            if mark is None:
                continue
            stop_px = float(o["trigger_price"])
            side = o["pos_side"]
            hit = (mark <= stop_px) if side == "long" else (mark >= stop_px)
            if hit:
                base_px = min(stop_px, mark) if side == "long" else max(stop_px, mark)
                fill_px = self._slipped_px(sym, side, base_px, opening=False)
                qty = float(o["qty"])
                o["status"] = "FILLED"
                o["filled_qty"] = qty
                o["avg_price"] = fill_px
                o["fee"] = round(qty * fill_px * self.taker_fee, 8)
                o["updated_ms"] = now_ms
                self._apply_pos_delta(sym, side, qty, fill_px, opening=False)
                changed = True

        # 2. Check reduce-only passive take-profit limit orders (after protective stops)
        for o in list(self._ledger["orders"].values()):
            if o.get("status") != "OPEN" or o.get("kind") != "reduce_tp_limit":
                continue
            sym = o["symbol"]
            side = o["pos_side"]
            pos_cur = self._ledger["positions"].get(f"{sym}:{side}")
            if not pos_cur or float(pos_cur.get("qty") or 0.0) <= 0:
                o["status"] = "CANCELLED"
                o["updated_ms"] = now_ms
                changed = True
                continue
            mark = marks.get(sym)
            if mark is None:
                continue
            lpx = float(o["limit_price"])
            hs = float(o.get("half_spread_frac") or 0.0)
            hit = (mark >= lpx * (1.0 + hs)) if side == "long" else (mark <= lpx * (1.0 - hs))
            if hit:
                qty = min(float(o["qty"]), float(pos_cur["qty"]))
                o["status"] = "FILLED"
                o["filled_qty"] = qty
                o["avg_price"] = lpx
                o["fee"] = round(qty * lpx * self.maker_fee, 8)
                o["updated_ms"] = now_ms
                self._apply_pos_delta(sym, side, qty, lpx, opening=False)
                changed = True

        # 3. Check conditional stop_entry orders (if both OCO sides trigger same tick, pick closest)
        by_sym: dict[str, list[dict[str, Any]]] = {}
        for o in self._ledger["orders"].values():
            if o.get("status") == "OPEN" and o.get("kind") == "stop_entry":
                by_sym.setdefault(o["symbol"], []).append(o)
        for sym, olist in by_sym.items():
            mark = marks.get(sym)
            if mark is None:
                continue
            hits = []
            for o in olist:
                trig = float(o["trigger_price"])
                side = o["pos_side"]
                if (side == "long" and mark >= trig) or (side == "short" and mark <= trig):
                    hits.append(o)
            if not hits:
                continue
            hits.sort(key=lambda x: abs(float(x["trigger_price"]) - mark))
            win = hits[0]
            trig = float(win["trigger_price"])
            side = win["pos_side"]
            base_px = max(trig, mark) if side == "long" else min(trig, mark)
            fill_px = self._slipped_px(sym, side, base_px, opening=True)
            qty = float(win["qty"])
            win["status"] = "FILLED"
            win["filled_qty"] = qty
            win["avg_price"] = fill_px
            win["fee"] = round(qty * fill_px * self.taker_fee, 8)
            win["updated_ms"] = now_ms
            lev = int((self._ledger.get("leverages") or {}).get(sym) or R.FIXED_LEVERAGE)
            self._apply_pos_delta(sym, side, qty, fill_px, opening=True, leverage=lev)
            changed = True

        # 4. Check resting Post-Only (GTX) passive limit entries (require spread penetration)
        for o in list(self._ledger["orders"].values()):
            if o.get("status") != "OPEN" or o.get("kind") != "post_only_entry":
                continue
            sym = o["symbol"]
            mark = marks.get(sym)
            if mark is None:
                continue
            lpx = float(o["limit_price"])
            hs = float(o.get("half_spread_frac") or 0.0003)
            side = o["pos_side"]
            hit = (mark <= lpx * (1.0 - hs)) if side == "long" else (mark >= lpx * (1.0 + hs))
            if hit:
                qty = float(o["qty"])
                o["status"] = "FILLED"
                o["filled_qty"] = qty
                o["avg_price"] = lpx
                o["fee"] = round(qty * lpx * self.maker_fee, 8)
                o["updated_ms"] = now_ms
                lev = int((self._ledger.get("leverages") or {}).get(sym) or R.FIXED_LEVERAGE)
                self._apply_pos_delta(sym, side, qty, lpx, opening=True, leverage=lev)
                changed = True

        if changed:
            self._save_ledger()

    def on_closed_bar(self, sym: str, bar: dict[str, Any]) -> None:
        """Catch fast intra-hour wicks that crossed an open stop/trigger between poll ticks."""
        bar_open = float(bar["o"])
        bar_hi = float(bar["h"])
        bar_lo = float(bar["l"])
        bar_close_ms = int(bar["close_t"])
        changed = False

        # Only consider orders created strictly before this bar closed
        for o in list(self._ledger["orders"].values()):
            if o.get("status") != "OPEN" or o.get("symbol") != sym or o.get("kind") != "reduce_stop":
                continue
            if int(o.get("created_ms") or 0) >= bar_close_ms:
                continue
            stop_px = float(o["trigger_price"])
            side = o["pos_side"]
            hit = (bar_lo <= stop_px) if side == "long" else (bar_hi >= stop_px)
            if hit:
                base_px = min(stop_px, bar_open) if (side == "long" and bar_open <= stop_px) else (
                    max(stop_px, bar_open) if (side == "short" and bar_open >= stop_px) else stop_px
                )
                fill_px = self._slipped_px(sym, side, base_px, opening=False)
                qty = float(o["qty"])
                o["status"] = "FILLED"
                o["filled_qty"] = qty
                o["avg_price"] = fill_px
                o["fee"] = round(qty * fill_px * self.taker_fee, 8)
                o["updated_ms"] = bar_close_ms
                self._apply_pos_delta(sym, side, qty, fill_px, opening=False)
                changed = True

        entry_hits = []
        for o in self._ledger["orders"].values():
            if o.get("status") != "OPEN" or o.get("symbol") != sym or o.get("kind") != "stop_entry":
                continue
            if int(o.get("created_ms") or 0) >= bar_close_ms:
                continue
            trig = float(o["trigger_price"])
            side = o["pos_side"]
            if (side == "long" and bar_hi >= trig) or (side == "short" and bar_lo <= trig):
                entry_hits.append(o)
        if entry_hits:
            entry_hits.sort(key=lambda x: abs(float(x["trigger_price"]) - bar_open))
            win = entry_hits[0]
            trig = float(win["trigger_price"])
            side = win["pos_side"]
            base_px = max(trig, bar_open) if (side == "long" and bar_open >= trig) else (
                min(trig, bar_open) if (side == "short" and bar_open <= trig) else trig
            )
            fill_px = self._slipped_px(sym, side, base_px, opening=True)
            qty = float(win["qty"])
            win["status"] = "FILLED"
            win["filled_qty"] = qty
            win["avg_price"] = fill_px
            win["fee"] = round(qty * fill_px * self.taker_fee, 8)
            win["updated_ms"] = bar_close_ms
            lev = int((self._ledger.get("leverages") or {}).get(sym) or R.FIXED_LEVERAGE)
            self._apply_pos_delta(sym, side, qty, fill_px, opening=True, leverage=lev)
            changed = True

        # Check reduce_tp_limit orders created strictly before this bar opened
        bar_open_ms = int(bar.get("t") or (bar_close_ms - 3_600_000 + 1))
        for o in list(self._ledger["orders"].values()):
            if o.get("status") != "OPEN" or o.get("symbol") != sym or o.get("kind") != "reduce_tp_limit":
                continue
            if int(o.get("created_ms") or 0) >= bar_open_ms:
                continue
            side = o["pos_side"]
            pos_cur = self._ledger["positions"].get(f"{sym}:{side}")
            if not pos_cur or float(pos_cur.get("qty") or 0.0) <= 0:
                o["status"] = "CANCELLED"
                o["updated_ms"] = bar_close_ms
                changed = True
                continue
            lpx = float(o["limit_price"])
            hs = float(o.get("half_spread_frac") or 0.0)
            hit = (bar_hi >= lpx * (1.0 + hs)) if side == "long" else (bar_lo <= lpx * (1.0 - hs))
            if hit:
                qty = min(float(o["qty"]), float(pos_cur["qty"]))
                o["status"] = "FILLED"
                o["filled_qty"] = qty
                o["avg_price"] = lpx
                o["fee"] = round(qty * lpx * self.maker_fee, 8)
                o["updated_ms"] = bar_close_ms
                self._apply_pos_delta(sym, side, qty, lpx, opening=False)
                changed = True

        # Check resting Post-Only entries created strictly before this bar closed
        for o in list(self._ledger["orders"].values()):
            if o.get("status") != "OPEN" or o.get("symbol") != sym or o.get("kind") != "post_only_entry":
                continue
            if int(o.get("created_ms") or 0) >= bar_close_ms:
                continue
            lpx = float(o["limit_price"])
            hs = float(o.get("half_spread_frac") or 0.0003)
            side = o["pos_side"]
            hit = (bar_lo <= lpx * (1.0 - hs)) if side == "long" else (bar_hi >= lpx * (1.0 + hs))
            if hit:
                qty = float(o["qty"])
                o["status"] = "FILLED"
                o["filled_qty"] = qty
                o["avg_price"] = lpx
                o["fee"] = round(qty * lpx * self.maker_fee, 8)
                o["updated_ms"] = bar_close_ms
                lev = int((self._ledger.get("leverages") or {}).get(sym) or R.FIXED_LEVERAGE)
                self._apply_pos_delta(sym, side, qty, lpx, opening=True, leverage=lev)
                changed = True

        if changed:
            self._save_ledger()

    # -- local account/order API matching BybitAdapter & BinanceAdapter --

    def get_wallet_balance(self, coin: str | None = None) -> dict[str, Any]:
        target = (coin or self.settle_coin).upper()
        return {"coin": target, "wallet": self.initial_wallet, "equity": self.initial_wallet, "available": self.initial_wallet}

    def ensure_symbol_setup(
        self, sym: str, leverage: int, hedge_mode: bool | None = None, isolate_margin: bool = True,
    ) -> dict[str, Any]:
        levs = self._ledger.setdefault("leverages", {})
        if levs.get(sym) != int(leverage):
            levs[sym] = int(leverage)
            self._save_ledger()
        return {"symbol": sym, "mode": "paper_hedge", "mode_ok": True, "leverage": int(leverage)}

    def get_positions(self, symbols: tuple[str, ...] | list[str] | None = None) -> list[dict[str, Any]]:
        wanted = set(symbols) if symbols else None
        out = []
        for p in self._ledger["positions"].values():
            sym = p["symbol"]
            if wanted is not None and sym not in wanted:
                continue
            qty = float(p["qty"])
            if qty <= 0:
                continue
            mark = float(self._ledger["marks"].get(sym) or p["entry"])
            out.append(
                {
                    "symbol": sym,
                    "side": p["side"],
                    "qty": qty,
                    "entry": float(p["entry"]),
                    "mark": mark,
                    "unrealized": (mark - float(p["entry"])) * qty if p["side"] == "long" else (float(p["entry"]) - mark) * qty,
                    "leverage": int(p.get("leverage") or R.FIXED_LEVERAGE),
                    "position_idx": 1 if p["side"] == "long" else 2,
                }
            )
        return out

    def get_open_orders(self, sym: str) -> list[dict[str, Any]]:
        return [o for o in self._ledger["orders"].values() if o.get("symbol") == sym and o.get("status") == "OPEN"]

    def get_order_by_cid(self, sym: str, client_order_id: str) -> dict[str, Any]:
        cid = str(client_order_id)[:36]
        o = self._ledger["orders"].get(cid)
        if not o:
            return {"status": "NOT_FOUND", "client_order_id": cid}
        return dict(o)

    def place_stop_entry(self, sym: str, pos_side: str, qty: float, trigger_px: float, client_order_id: str) -> dict[str, Any]:
        cid = str(client_order_id)[:36]
        if cid in self._ledger["orders"]:
            o = self._ledger["orders"][cid]
            return {"ok": True, "order_id": o["order_id"], "client_order_id": cid}
        oid = self._next_oid()
        now_ms = int(time.time() * 1000)
        self._ledger["orders"][cid] = {
            "status": "OPEN",
            "order_id": oid,
            "client_order_id": cid,
            "symbol": sym,
            "pos_side": pos_side,
            "kind": "stop_entry",
            "qty": float(R.fmt_qty(qty, sym)),
            "trigger_price": float(R.fmt_price(trigger_px, sym)),
            "filled_qty": 0.0,
            "avg_price": 0.0,
            "fee": 0.0,
            "reduce_only": False,
            "created_ms": now_ms,
            "updated_ms": now_ms,
        }
        self._save_ledger()
        return {"ok": True, "order_id": oid, "client_order_id": cid}

    def place_market_entry(self, sym: str, pos_side: str, qty: float, client_order_id: str) -> dict[str, Any]:
        cid = str(client_order_id)[:36]
        if cid in self._ledger["orders"]:
            o = self._ledger["orders"][cid]
            return {"ok": True, "order_id": o["order_id"], "client_order_id": cid}
        oid = self._next_oid()
        now_ms = int(time.time() * 1000)
        mark = float(self._ledger["marks"].get(sym) or self.get_mark_price(sym))
        fill_px = self._slipped_px(sym, pos_side, mark, opening=True)
        q = float(R.fmt_qty(qty, sym))
        fee = round(q * fill_px * self.taker_fee, 8)
        self._ledger["orders"][cid] = {
            "status": "FILLED",
            "order_id": oid,
            "client_order_id": cid,
            "symbol": sym,
            "pos_side": pos_side,
            "kind": "market_entry",
            "qty": q,
            "trigger_price": 0.0,
            "filled_qty": q,
            "avg_price": fill_px,
            "fee": fee,
            "reduce_only": False,
            "created_ms": now_ms,
            "updated_ms": now_ms,
        }
        self._apply_pos_delta(sym, pos_side, q, fill_px, opening=True)
        self._save_ledger()
        return {"ok": True, "order_id": oid, "client_order_id": cid}

    def place_reduce_stop(self, sym: str, pos_side: str, qty: float, stop_px: float, client_order_id: str) -> dict[str, Any]:
        cid = str(client_order_id)[:36]
        if cid in self._ledger["orders"]:
            o = self._ledger["orders"][cid]
            return {"ok": True, "order_id": o["order_id"], "client_order_id": cid}
        oid = self._next_oid()
        now_ms = int(time.time() * 1000)
        self._ledger["orders"][cid] = {
            "status": "OPEN",
            "order_id": oid,
            "client_order_id": cid,
            "symbol": sym,
            "pos_side": pos_side,
            "kind": "reduce_stop",
            "qty": float(R.fmt_qty(qty, sym)),
            "trigger_price": float(R.fmt_price(stop_px, sym)),
            "filled_qty": 0.0,
            "avg_price": 0.0,
            "fee": 0.0,
            "reduce_only": True,
            "created_ms": now_ms,
            "updated_ms": now_ms,
        }
        self._save_ledger()
        return {"ok": True, "order_id": oid, "client_order_id": cid}

    def place_post_only_entry(
        self,
        sym: str,
        pos_side: str,
        qty: float,
        limit_px: float,
        client_order_id: str,
        *,
        half_spread_frac: float = 0.0003,
    ) -> dict[str, Any]:
        """Simulate GTX Post-Only passive entry: reject if crossing current mark, else rest in book."""
        cid = str(client_order_id)[:36]
        if cid in self._ledger["orders"]:
            o = self._ledger["orders"][cid]
            return {"ok": True, "order_id": o["order_id"], "client_order_id": cid}
        lpx = float(R.fmt_price(limit_px, sym))
        q = float(R.fmt_qty(qty, sym))
        mark = self._ledger["marks"].get(sym)
        if mark is not None and mark > 0:
            crosses = (pos_side == "long" and lpx >= float(mark)) or (pos_side == "short" and lpx <= float(mark))
            if crosses:
                return {
                    "ok": False,
                    "post_only_rejected": True,
                    "order_id": "",
                    "client_order_id": cid,
                    "error": {"ERR": 400, "body": {"code": -5022, "msg": "Post-Only would cross mark"}},
                }
        oid = self._next_oid()
        now_ms = int(time.time() * 1000)
        self._ledger["orders"][cid] = {
            "status": "OPEN",
            "order_id": oid,
            "client_order_id": cid,
            "symbol": sym,
            "pos_side": pos_side,
            "kind": "post_only_entry",
            "qty": q,
            "limit_price": lpx,
            "trigger_price": lpx,
            "half_spread_frac": float(max(0.0, half_spread_frac)),
            "filled_qty": 0.0,
            "avg_price": 0.0,
            "fee": 0.0,
            "reduce_only": False,
            "created_ms": now_ms,
            "updated_ms": now_ms,
        }
        self._save_ledger()
        return {"ok": True, "order_id": oid, "client_order_id": cid}

    def place_reduce_tp_limit(
        self,
        sym: str,
        pos_side: str,
        qty: float,
        limit_px: float,
        client_order_id: str,
        *,
        half_spread_frac: float = 0.00015,
    ) -> dict[str, Any]:
        cid = str(client_order_id)[:36]
        if cid in self._ledger["orders"]:
            o = self._ledger["orders"][cid]
            return {"ok": True, "order_id": o["order_id"], "client_order_id": cid}
        lpx = float(R.fmt_price(limit_px, sym))
        q = float(R.fmt_qty(qty, sym))
        oid = self._next_oid()
        now_ms = int(time.time() * 1000)
        self._ledger["orders"][cid] = {
            "status": "OPEN",
            "order_id": oid,
            "client_order_id": cid,
            "symbol": sym,
            "pos_side": pos_side,
            "kind": "reduce_tp_limit",
            "qty": q,
            "limit_price": lpx,
            "trigger_price": lpx,
            "half_spread_frac": float(max(0.0, half_spread_frac)),
            "filled_qty": 0.0,
            "avg_price": 0.0,
            "fee": 0.0,
            "reduce_only": True,
            "created_ms": now_ms,
            "updated_ms": now_ms,
        }
        self._save_ledger()
        return {"ok": True, "order_id": oid, "client_order_id": cid}

    def close_position_market(self, sym: str, pos_side: str, qty: float, client_order_id: str) -> dict[str, Any]:
        cid = str(client_order_id)[:36]
        if cid in self._ledger["orders"]:
            o = self._ledger["orders"][cid]
            return {"ok": True, "order_id": o["order_id"], "client_order_id": cid}
        oid = self._next_oid()
        now_ms = int(time.time() * 1000)
        mark = float(self._ledger["marks"].get(sym) or self.get_mark_price(sym))
        fill_px = self._slipped_px(sym, pos_side, mark, opening=False)
        q = float(R.fmt_qty(qty, sym))
        fee = round(q * fill_px * self.taker_fee, 8)
        self._ledger["orders"][cid] = {
            "status": "FILLED",
            "order_id": oid,
            "client_order_id": cid,
            "symbol": sym,
            "pos_side": pos_side,
            "kind": "market_close",
            "qty": q,
            "trigger_price": 0.0,
            "filled_qty": q,
            "avg_price": fill_px,
            "fee": fee,
            "reduce_only": True,
            "created_ms": now_ms,
            "updated_ms": now_ms,
        }
        self._apply_pos_delta(sym, pos_side, q, fill_px, opening=False)
        self._save_ledger()
        return {"ok": True, "order_id": oid, "client_order_id": cid}

    def cancel_order(self, sym: str, *, order_id: str | None = None, client_order_id: str | None = None) -> dict[str, Any]:
        changed = False
        now_ms = int(time.time() * 1000)
        for cid, o in self._ledger["orders"].items():
            if o.get("status") != "OPEN":
                continue
            if (order_id and o.get("order_id") == str(order_id)) or (client_order_id and cid == str(client_order_id)[:36]):
                o["status"] = "CANCELLED"
                o["updated_ms"] = now_ms
                changed = True
        if changed:
            self._save_ledger()
        return {"ok": True}


def is_mainnet_trade_url(url: str) -> bool:
    """Require live confirmation for remote endpoints other than known demo/testnet hosts."""
    if not url:
        return False
    host = urllib.parse.urlsplit(url.strip()).hostname
    if not host:
        raise ValueError("Trading base URL must include a hostname")
    host = host.rstrip(".")
    if host in {
        "localhost", "api-demo.bybit.com", "api-testnet.bybit.com", "api-demo-testnet.bybit.com",
        "api-testnet.manepa.jp", "api-testnet.spark-fintech.com",
        "demo-fapi.binance.com", "testnet.binancefuture.com",
    }:
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


def _checked_trade_base(cfg: dict[str, str], exchange: str, *, read_only: bool) -> str:
    if exchange == "bybit":
        base = str(cfg.get("BYBIT_BASE") or "").strip() or "https://api-demo.bybit.com"
    elif exchange == "binance":
        base = str(cfg.get("BASE") or "").strip() or "https://demo-fapi.binance.com"
    else:
        raise ValueError(f"unsupported EXCHANGE={exchange!r}; expected 'bybit' or 'binance'")
    if not read_only and is_mainnet_trade_url(base):
        confirm = str(cfg.get("LIVE_TRADE_CONFIRM") or os.environ.get("LIVE_TRADE_CONFIRM") or "").strip()
        if confirm != "YES":
            raise RuntimeError(f"SAFETY GATE: Live trading endpoint {base} requires LIVE_TRADE_CONFIRM=YES.")
    return base


def validate_trade_target(
    env: dict[str, str] | None = None,
    *,
    paper: bool = False,
    dry_run: bool = False,
) -> None:
    """Validate credentials and block accidental live mainnet launches without LIVE_TRADE_CONFIRM=YES."""
    if paper:
        return
    cfg = load_dotenv() if env is None else env
    ex = str(cfg.get("EXCHANGE") or "bybit").strip().lower()
    _checked_trade_base(cfg, ex, read_only=dry_run)
    if ex == "bybit":
        key = str(cfg.get("BYBIT_DEMO_API_KEY") or cfg.get("BYBIT_API_KEY") or "").strip()
        sec = str(cfg.get("BYBIT_DEMO_API_SECRET") or cfg.get("BYBIT_API_SECRET") or "").strip()
        cred_hint = "BYBIT_DEMO_API_KEY / BYBIT_DEMO_API_SECRET"
    else:
        key = str(cfg.get("BINANCE_API_KEY") or "").strip()
        sec = str(cfg.get("BINANCE_API_SECRET") or "").strip()
        cred_hint = "BINANCE_API_KEY / BINANCE_API_SECRET"
    if not dry_run and (not key or not sec):
        raise RuntimeError(
            f"Missing API credentials ({cred_hint}) for EXCHANGE={ex} non-paper mode. "
            "Configure config/.env or pass --paper / --dry-run."
        )


def build_adapter(
    env: dict[str, str] | None = None,
    *,
    paper: bool = False,
    dry_run: bool = False,
    ledger_path: str | None = None,
) -> BybitAdapter | BinanceAdapter | PaperAdapter:
    """Factory selecting BybitAdapter, BinanceAdapter, or PaperAdapter wrapping official market data."""
    cfg = load_dotenv() if env is None else env
    ex = str(cfg.get("EXCHANGE") or "bybit").strip().lower()
    read_only = paper or dry_run
    trade_base = _checked_trade_base(cfg, ex, read_only=read_only)
    if ex == "bybit":
        base_adapter: BybitAdapter | BinanceAdapter = BybitAdapter(
            api_key="" if read_only else (cfg.get("BYBIT_DEMO_API_KEY") or cfg.get("BYBIT_API_KEY") or ""),
            api_secret="" if read_only else (cfg.get("BYBIT_DEMO_API_SECRET") or cfg.get("BYBIT_API_SECRET") or ""),
            trade_base=trade_base,
            market_base=cfg.get("BYBIT_MARKET_BASE") or "https://api.bybit.com",
            settle_coin=cfg.get("BYBIT_SETTLE_COIN") or "USDT",
            hedge_mode=str(cfg.get("BYBIT_HEDGE_MODE") or "true").lower() not in ("0", "false", "no"),
        )
    else:
        base_adapter = BinanceAdapter(
            api_key="" if read_only else (cfg.get("BINANCE_API_KEY") or ""),
            api_secret="" if read_only else (cfg.get("BINANCE_API_SECRET") or ""),
            trade_base=trade_base,
            market_base=cfg.get("BINANCE_MARKET_BASE") or None,
            settle_coin=cfg.get("BINANCE_SETTLE_COIN") or "USDC",
            hedge_mode=str(cfg.get("BINANCE_HEDGE_MODE") or "true").lower() not in ("0", "false", "no"),
            public_only=read_only,
            backoff_path=cfg.get("PAPER_BACKOFF_PATH"),
        )

    if paper:
        return PaperAdapter(
            base_adapter,
            ledger_path=ledger_path or os.path.join(RUNTIME_DIR, "twobook_paper_ledger.json"),
            slippage=float(cfg.get("PAPER_SLIPPAGE") or 0.0002),
            taker_fee=float(cfg.get("PAPER_TAKER_FEE") or 0.0004),
            settle_coin=getattr(base_adapter, "settle_coin", "USDT"),
            initial_wallet=float(cfg.get("TWOBOOK_INIT_EQUITY_PER_BOOK") or 10_000.0) * 2.0,
        )
    return base_adapter


def validate_h3_trade_target(
    env: dict[str, str] | None = None,
    *,
    paper: bool = False,
    dry_run: bool = False,
) -> None:
    """Validate dedicated H3 Binance USDS-M target & block accidental mainnet launches."""
    if paper:
        return
    cfg = load_dotenv() if env is None else env
    h3_cfg = dict(cfg)
    if cfg.get("H3_BASE"):
        h3_cfg["BASE"] = cfg["H3_BASE"]
    _checked_trade_base(h3_cfg, "binance", read_only=dry_run)
    key = str(cfg.get("H3_BINANCE_API_KEY") or cfg.get("BINANCE_API_KEY") or "").strip()
    sec = str(cfg.get("H3_BINANCE_API_SECRET") or cfg.get("BINANCE_API_SECRET") or "").strip()
    if not dry_run and (not key or not sec):
        raise RuntimeError(
            "Missing API credentials (H3_BINANCE_API_KEY / H3_BINANCE_API_SECRET) for H3 non-paper mode. "
            "Configure config/.env or pass --paper / --dry-run."
        )


def build_h3_adapter(
    env: dict[str, str] | None = None,
    *,
    paper: bool = False,
    dry_run: bool = False,
    ledger_path: str | None = None,
    init_equity: float = 50_000.0,
) -> BinanceAdapter | PaperAdapter:
    """Factory building Binance USDS-M adapter (or PaperAdapter) dedicated to H3 cross-sectional book."""
    cfg = load_dotenv() if env is None else env
    read_only = paper or dry_run
    h3_cfg = dict(cfg)
    if cfg.get("H3_BASE"):
        h3_cfg["BASE"] = cfg["H3_BASE"]
    trade_base = _checked_trade_base(h3_cfg, "binance", read_only=read_only)
    key = "" if read_only else str(cfg.get("H3_BINANCE_API_KEY") or cfg.get("BINANCE_API_KEY") or "").strip()
    sec = "" if read_only else str(cfg.get("H3_BINANCE_API_SECRET") or cfg.get("BINANCE_API_SECRET") or "").strip()
    base_adapter = BinanceAdapter(
        api_key=key,
        api_secret=sec,
        trade_base=trade_base,
        market_base=cfg.get("BINANCE_MARKET_BASE") or None,
        settle_coin="USDT",
        hedge_mode=str(cfg.get("H3_HEDGE_MODE") or "true").lower() not in ("0", "false", "no"),
        public_only=read_only,
        backoff_path=cfg.get("PAPER_BACKOFF_PATH"),
    )
    if paper:
        return PaperAdapter(
            base_adapter,
            ledger_path=ledger_path or os.path.join(RUNTIME_DIR, "h3_paper_ledger.json"),
            slippage=float(cfg.get("H3_PAPER_SLIPPAGE") or 0.0003),
            taker_fee=float(cfg.get("H3_PAPER_TAKER_FEE") or 0.0005),
            maker_fee=float(cfg.get("H3_PAPER_MAKER_FEE") or 0.0002),
            settle_coin="USDT",
            initial_wallet=float(init_equity),
        )
    return base_adapter
