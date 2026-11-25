import hmac,hashlib,time,urllib.request,urllib.parse,json,os,socket,threading
import rules as R
ENV={}
for l in open(os.path.join(os.path.dirname(os.path.abspath(__file__)),".env")):
    k,_,v=l.strip().partition("=")
    if k: ENV[k]=v
BASE=ENV["BASE"]; KEY=ENV["BINANCE_API_KEY"]; SEC=ENV["BINANCE_API_SECRET"]

# Hard deadline around each HTTP call. testnet/proxy stalls have been observed
# to ignore socket timeouts for a long time; a thread join bounds the wait.
REQ_TIMEOUT = 8
REQ_DEADLINE = 10
socket.setdefaulttimeout(REQ_TIMEOUT)


def _urlopen_read(req, timeout):
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode()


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


def _req(path,params=None,signed=True,method="GET"):
    p=dict(params or {})
    if signed:
        p["timestamp"]=int(time.time()*1000); p["recvWindow"]=5000
    q=urllib.parse.urlencode(p)
    url=f"{BASE}{path}"+(f"?{q}" if q else "")
    if signed:
        url+="&signature="+hmac.new(SEC.encode(),q.encode(),hashlib.sha256).hexdigest()
    req=urllib.request.Request(url,headers={"X-MBX-APIKEY":KEY},method=method)
    try:
        return json.loads(_urlopen_deadline(req))
    except urllib.error.HTTPError as e:
        try: return {"ERR":e.code,"body":json.loads(e.read().decode())}
        except Exception: return {"ERR":e.code}
    except Exception as e:
        return {"ERR":"NET","body":{"msg":f"{type(e).__name__}: {e}"[:240]}}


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

def market(sym,side,qty,reduce=False):
    p={"symbol":sym,"side":side,"type":"MARKET","quantity":R.fmt_qty(qty,sym)}
    if reduce: p["reduceOnly"]="true"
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
