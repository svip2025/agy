import hmac,hashlib,time,urllib.request,urllib.error,urllib.parse,json,os,re,socket,threading
from bot import rules as R
from bot.paths import RUNTIME_DIR, ensure_parent, resolve_config_file

def _load_env():
    env = {}
    path = resolve_config_file(".env")
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            for l in f:
                s = l.strip()
                if not s or s.startswith("#"):
                    continue
                k, _, v = s.partition("=")
                if k:
                    env[k] = v
    for k in ("BASE", "BINANCE_API_KEY", "BINANCE_API_SECRET"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env

ENV = _load_env()
BASE = ENV.get("BASE") or "https://testnet.binancefuture.com"
KEY = ENV.get("BINANCE_API_KEY") or ""
SEC = ENV.get("BINANCE_API_SECRET") or ""

# Hard deadline around each HTTP call. testnet/proxy stalls have been observed
# to ignore socket timeouts for a long time; a thread join bounds the wait.
REQ_TIMEOUT = 8
REQ_DEADLINE = 10
socket.setdefaulttimeout(REQ_TIMEOUT)


def _urlopen_read(req, timeout):
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode(), dict(resp.headers.items())


def _urlopen_deadline(req, timeout=REQ_TIMEOUT, deadline=REQ_DEADLINE):
    box = {}
    def run():
        try:
            box["data"] = _urlopen_read(req, timeout)
        except Exception as ex:
            box["exc"] = ex
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(deadline)
    if t.is_alive():
        raise TimeoutError(f"urlopen exceeded {deadline}s deadline")
    if "exc" in box:
        raise box["exc"]
    return box["data"]


# ---------------------------------------------------------------------------
# Rate-limit guard (GRO-7).
# Binance counts request weight and 418/429 bans per egress IP as seen by the
# REST host (X-MBX-USED-WEIGHT-1M). On testnet.binancefuture.com that IP was a
# CloudFront edge shared with other testnet users; demo-fapi is a separate host
# with its own weight and bans. Once a 418/429 is seen, every further request
# only prolongs the ban, so all requests (signed and public) are refused
# locally until the ban ends.
# ---------------------------------------------------------------------------
ROOT = RUNTIME_DIR
TESTNET_HOST = "testnet.binancefuture.com"


def backoff_path_for(base: str) -> str:
    """One ban file per REST host. testnet keeps the legacy name backoff.json so
    observe.py (still on testnet) and a daemon switched back to testnet share it."""
    host = (urllib.parse.urlparse(base or "").hostname or "").lower()
    if not host or host == TESTNET_HOST:
        return os.path.join(ROOT, "backoff.json")
    safe = "".join(c for c in host if c.isalnum() or c in ".-")
    return os.path.join(ROOT, f"backoff.{safe}.json")


def _cfg(name, default):
    # Process env wins, then .env (read by _load_env), then the default.
    return os.environ.get(name) or ENV.get(name) or default


BACKOFF_PATH = os.environ.get("PAPER_BACKOFF_PATH") or backoff_path_for(BASE)
WEIGHT_LIMIT_1M = int(_cfg("PAPER_WEIGHT_LIMIT_1M", 2400))
WEIGHT_SOFT_1M = int(_cfg("PAPER_WEIGHT_SOFT_1M", 1800))
BACKOFF_MARGIN_SEC = 3
BACKOFF_MAX_SEC = 24 * 3600
DEFAULT_418_SEC = 120
DEFAULT_429_SEC = 60

RL = {
    "until": 0.0,          # epoch seconds; no request before this
    "reason": "",
    "weight_1m": None,     # last X-MBX-USED-WEIGHT-1M seen
    "weight_ts": 0.0,
    "requests": 0,         # network requests actually sent (monotonic)
    "mutations": 0,        # non-GET requests sent (cache invalidation)
    "bans": 0,             # 418/429 responses seen
}


def _save_backoff():
    try:
        ensure_parent(BACKOFF_PATH)
        tmp = BACKOFF_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"until": RL["until"], "reason": RL["reason"]}, f)
        os.replace(tmp, BACKOFF_PATH)
    except OSError:
        pass


def _load_backoff():
    try:
        with open(BACKOFF_PATH) as f:
            d = json.load(f)
        until = float(d.get("until") or 0)
        if until > time.time():
            RL["until"] = min(until, time.time() + BACKOFF_MAX_SEC)
            RL["reason"] = str(d.get("reason") or "persisted")
    except (OSError, ValueError, TypeError):
        pass


def _reset_for_tests():
    RL.update(until=0.0, reason="", weight_1m=None, weight_ts=0.0, requests=0, mutations=0, bans=0)


def backoff_remaining() -> float:
    return max(0.0, RL["until"] - time.time())


def backoff_info() -> dict:
    return {"until": RL["until"], "remaining": backoff_remaining(), "reason": RL["reason"]}


def set_backoff(until: float, reason: str):
    now_ts = time.time()
    until = min(float(until), now_ts + BACKOFF_MAX_SEC)
    if until > RL["until"]:
        RL["until"] = until
        RL["reason"] = reason[:200]
        _save_backoff()


_BANNED_UNTIL_RE = re.compile(r"banned until (\d{10,13})")


def _ban_until_from(status, body, headers) -> float:
    """Epoch seconds until which we must stay silent after a 418/429."""
    now_ts = time.time()
    cands = []
    msg = ""
    if isinstance(body, dict):
        msg = str(body.get("msg") or "")
    m = _BANNED_UNTIL_RE.search(msg)
    if m:
        v = int(m.group(1))
        cands.append(v / 1000.0 if v > 10**11 else float(v))
    ra = None
    for k, v in (headers or {}).items():
        if str(k).lower() == "retry-after":
            ra = v
    try:
        if ra is not None:
            cands.append(now_ts + float(ra))
    except (TypeError, ValueError):
        pass
    if not cands:
        cands.append(now_ts + (DEFAULT_418_SEC if status == 418 else DEFAULT_429_SEC))
    return max(cands) + BACKOFF_MARGIN_SEC


def _note_weight(headers):
    for k, v in (headers or {}).items():
        if str(k).lower() == "x-mbx-used-weight-1m":
            try:
                w = int(v)
            except (TypeError, ValueError):
                return
            RL["weight_1m"] = w
            RL["weight_ts"] = time.time()
            if w >= WEIGHT_SOFT_1M:
                # Proactive throttle: the 1m window resets on the minute boundary.
                nxt = (int(time.time()) // 60 + 1) * 60 + 1
                set_backoff(nxt, f"weight {w}/{WEIGHT_LIMIT_1M} >= soft {WEIGHT_SOFT_1M}")
            return


# ---------------------------------------------------------------------------
# Signed-request timestamps (2026-11-24).
# -1021 "outside of the recvWindow" means serverTime - timestamp > recvWindow
# (request arrived too late) or timestamp > serverTime + 1000 (local clock
# ahead). Timestamps use local time + an offset measured from /fapi/v1/time
# (refreshed every TIME_SYNC_SEC, and forced after a -1021), and recvWindow is
# 10s, which matches REQ_DEADLINE so a slow-but-delivered request is accepted.
# ---------------------------------------------------------------------------
RECV_WINDOW_MS = max(1000, min(60000, int(_cfg("PAPER_RECV_WINDOW_MS", 10000))))
TIME_SYNC_SEC = max(30, int(_cfg("PAPER_TIME_SYNC_SEC", 300)))
TIME_SYNC_RETRY_SEC = 60
TIME_SYNC_MAX_RTT_MS = 2000
TS = {"offset_ms": 0.0, "synced_at": 0.0, "rtt_ms": None, "syncs": 0, "fails": 0, "resyncs_1021": 0}


def _now_ms() -> float:
    return time.time() * 1000.0


def sync_server_time(force: bool = False) -> float:
    """Refresh TS['offset_ms'] = serverTime - local midpoint. Keeps the old offset on failure."""
    now_s = time.time()
    if not force and TS["synced_at"] and now_s - TS["synced_at"] < TIME_SYNC_SEC:
        return TS["offset_ms"]
    t0 = _now_ms()
    r = _req("/fapi/v1/time", None, signed=False)
    t1 = _now_ms()
    st = r.get("serverTime") if isinstance(r, dict) else None
    rtt = t1 - t0
    try:
        st = float(st) if st is not None else None
    except (TypeError, ValueError):
        st = None
    if st is None or rtt > TIME_SYNC_MAX_RTT_MS:
        TS["fails"] += 1
        # retry soon, but not on every signed call
        TS["synced_at"] = now_s - TIME_SYNC_SEC + TIME_SYNC_RETRY_SEC
        return TS["offset_ms"]
    TS["offset_ms"] = st - (t0 + t1) / 2.0
    TS["rtt_ms"] = rtt
    TS["synced_at"] = now_s
    TS["syncs"] += 1
    return TS["offset_ms"]


def signed_timestamp() -> int:
    sync_server_time()
    return int(_now_ms() + TS["offset_ms"])


def _is_1021(data) -> bool:
    body = data.get("body") if isinstance(data, dict) and "ERR" in data else data
    return isinstance(body, dict) and body.get("code") == -1021


def _is_rate_limited(status, body) -> bool:
    if status in (418, 429):
        return True
    return isinstance(body, dict) and body.get("code") == -1003


def _req(path,params=None,signed=True,method="GET"):
    data = _req_once(path, params, signed, method)
    if signed and _is_1021(data):
        TS["resyncs_1021"] += 1
        sync_server_time(force=True)
        # Only idempotent reads are retried; writes are never re-sent.
        if method == "GET" and backoff_remaining() <= 0:
            data = _req_once(path, params, signed, method)
    return data


def _req_once(path,params=None,signed=True,method="GET"):
    if signed and (not KEY or not SEC):
        return {"ERR":"CONFIG","body":{"msg":"missing BINANCE_API_KEY / BINANCE_API_SECRET"}}
    rem = backoff_remaining()
    if rem > 0:
        return {"ERR":"BACKOFF","body":{"msg":f"rate-limit backoff {int(rem)}s left: {RL['reason']}"[:240],
                                       "until": RL["until"]}}
    p=dict(params or {})
    if signed:
        p["timestamp"]=signed_timestamp(); p["recvWindow"]=RECV_WINDOW_MS
    q=urllib.parse.urlencode(p)
    url=f"{BASE}{path}"+(f"?{q}" if q else "")
    if signed:
        url+="&signature="+hmac.new(SEC.encode(),q.encode(),hashlib.sha256).hexdigest()
    req=urllib.request.Request(url,headers={"X-MBX-APIKEY":KEY},method=method)
    RL["requests"] += 1
    if method != "GET":
        RL["mutations"] += 1
    try:
        raw = _urlopen_deadline(req)
        headers = {}
        if isinstance(raw, tuple):
            raw, headers = raw
        _note_weight(headers)
        data = json.loads(raw)
        if _is_rate_limited(None, data):
            RL["bans"] += 1
            set_backoff(_ban_until_from(429, data, headers), f"{path} code -1003")
        return data
    except urllib.error.HTTPError as e:
        headers = dict(e.headers.items()) if getattr(e, "headers", None) is not None else {}
        _note_weight(headers)
        body = None
        try:
            body = json.loads(e.read().decode())
        except Exception:
            body = None
        if _is_rate_limited(e.code, body):
            RL["bans"] += 1
            set_backoff(_ban_until_from(e.code, body, headers), f"HTTP {e.code} on {path}: " + str((body or {}).get("msg") or "")[:150])
        if body is not None:
            return {"ERR":e.code,"body":body}
        return {"ERR":e.code}
    except Exception as e:
        return {"ERR":"NET","body":{"msg":f"{type(e).__name__}: {e}"[:240]}}


_load_backoff()


def _need_list(data, what):
    if isinstance(data, list):
        return data
    raise RuntimeError(f"{what} failed: {data!r}"[:300])


def price(sym):
    d=_req(f"/fapi/v1/ticker/price",{"symbol":sym},signed=False)
    if not isinstance(d, dict) or "price" not in d:
        raise RuntimeError(f"price failed: {d!r}"[:300])
    return float(d["price"])

def balance():
    b=_need_list(_req("/fapi/v2/balance"), "balance")
    return {x["asset"]:float(x["balance"]) for x in b if isinstance(x, dict) and float(x.get("balance") or 0)>0}

def positions():
    p=_need_list(_req("/fapi/v2/positionRisk"), "positions")
    return [x for x in p if isinstance(x, dict) and float(x.get("positionAmt") or 0)!=0]

def open_orders(sym=None):
    return _req("/fapi/v1/openOrders",{"symbol":sym} if sym else {})

def set_leverage(sym,lev):
    return _req("/fapi/v1/leverage",{"symbol":sym,"leverage":lev},method="POST")

def set_margin_isolated(sym):
    return _req("/fapi/v1/marginType",{"symbol":sym,"marginType":"ISOLATED"},method="POST")

def market(sym,side,qty,reduce=False,client_order_id=None):
    p={"symbol":sym,"side":side,"type":"MARKET","quantity":R.fmt_qty(qty,sym)}
    if reduce: p["reduceOnly"]="true"
    if client_order_id: p["newClientOrderId"]=str(client_order_id)[:36]
    return _req("/fapi/v1/order",p,method="POST")

def stop_entry(sym,side,stopPrice,qty):
    return _req("/fapi/v1/order",{"symbol":sym,"side":side,"type":"STOP_MARKET",
        "stopPrice":R.fmt_price(stopPrice,sym),"quantity":R.fmt_qty(qty,sym),"workingType":"MARK_PRICE","timeInForce":"GTC"},method="POST")

def stop_loss(sym,side,stopPrice):
    return _req("/fapi/v1/order",{"symbol":sym,"side":side,"type":"STOP_MARKET",
        "stopPrice":R.fmt_price(stopPrice,sym),"closePosition":"true","workingType":"MARK_PRICE"},method="POST")

def take_profit(sym,side,stopPrice,qty):
    return _req("/fapi/v1/order",{"symbol":sym,"side":side,"type":"TAKE_PROFIT_MARKET",
        "stopPrice":R.fmt_price(stopPrice,sym),"quantity":R.fmt_qty(qty,sym),"reduceOnly":"true","workingType":"MARK_PRICE"},method="POST")

def cancel_all(sym):
    return _req("/fapi/v1/allOpenOrders",{"symbol":sym},method="DELETE")

def algo_entry(sym,side,trigger,qty):
    return _req("/fapi/v1/algoOrder",{"algotype":"CONDITIONAL","symbol":sym,"side":side,
        "type":"STOP_MARKET","triggerprice":R.fmt_price(trigger,sym),"quantity":R.fmt_qty(qty,sym),
        "workingType":"MARK_PRICE","timeInForce":"GTC"},method="POST")

def algo_sl(sym,side,trigger,qty):
    return _req("/fapi/v1/algoOrder",{"algotype":"CONDITIONAL","symbol":sym,"side":side,
        "type":"STOP_MARKET","triggerprice":R.fmt_price(trigger,sym),"quantity":R.fmt_qty(qty,sym),
        "reduceOnly":"true","workingType":"MARK_PRICE","timeInForce":"GTC"},method="POST")

def algo_tp(sym,side,trigger,qty):
    return _req("/fapi/v1/algoOrder",{"algotype":"CONDITIONAL","symbol":sym,"side":side,
        "type":"TAKE_PROFIT_MARKET","triggerprice":R.fmt_price(trigger,sym),"quantity":R.fmt_qty(qty,sym),
        "reduceOnly":"true","workingType":"MARK_PRICE","timeInForce":"GTC"},method="POST")

def algo_open(sym=None):
    return _req("/fapi/v1/openAlgoOrders",{"symbol":sym} if sym else {})

def algo_cancel_all(sym):
    out=[]
    for o in _need_list(algo_open(sym) or [], "algo_open"):
        out.append(_req("/fapi/v1/algoOrder",{"algoid":o["algoId"]},method="DELETE"))
    return out
