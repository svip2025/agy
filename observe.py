#!/usr/bin/env python3
"""Read-only diagnostic loop for comparing stall/freeze behavior.

Public Binance USDT-M futures market data only. No API keys, no account
reads, no orders. HTTP timeout/deadline constants and the urlopen-in-a-thread
deadline wrapper match engine.py (REQ_TIMEOUT=8, REQ_DEADLINE=10).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
# GRO-7: reuse the daemon's ban parsing so both processes agree on "banned until".
# Only pure helpers and constants are used; observe still sends no keys.
import engine as E

# Keep these identical to engine.py
REQ_TIMEOUT = 8
REQ_DEADLINE = 10
socket.setdefaulttimeout(REQ_TIMEOUT)

DEFAULT_BASE = "https://demo-fapi.binance.com"
SYMBOLS = ("BTCUSDC", "ETHUSDC")
DEFAULT_INTERVAL = 45  # same as daemon.py main loop sleep

LOG = os.path.join(ROOT, "observe.log")
HEARTBEAT = os.path.join(ROOT, "observe-heartbeat")
HEARTBEAT_LOCAL = os.environ.get(
    "PAPER_OBSERVE_HEARTBEAT_LOCAL",
    os.path.join(ROOT, "observe-heartbeat.local"),
)


def now_iso() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def beat(stage: str) -> None:
    line = f"{now_iso()} pid={os.getpid()} {stage}\n"
    for path in (HEARTBEAT, HEARTBEAT_LOCAL):
        try:
            with open(path, "w") as f:
                f.write(line)
        except OSError:
            pass


def log(msg: str) -> None:
    line = f"{now_iso()} {msg}"
    print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def _urlopen_read(req, timeout):
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode(), dict(resp.headers.items())


# ---------------------------------------------------------------------------
# Rate-limit backoff (GRO-7). observe writes its own file per host
# (backoff.observe.<host>.json; testnet keeps legacy backoff.json) and also
# honours, read-only, the daemon's file for the same host, since both share
# the VPS egress IP. Never send before the latest "until"; on our own 418/429
# merge the later time into our file with a unique temp file + os.replace.
# ---------------------------------------------------------------------------
BACKOFF = {"until": 0.0, "reason": "", "logged_until": 0.0, "ban": False}
# Set from --base in main(): the ban file belongs to the host observe polls,
# not to whatever BASE engine/.env uses for the daemon.
def observe_backoff_path_for(base: str) -> str:
    host = (urllib.parse.urlparse(base or "").hostname or "").lower()
    if not host or host == E.TESTNET_HOST:
        return E.backoff_path_for(base)  # legacy backoff.json
    safe = "".join(c for c in host if c.isalnum() or c in ".-")
    return os.path.join(E.ROOT, f"backoff.observe.{safe}.json")


BACKOFF_PATH = observe_backoff_path_for(DEFAULT_BASE)
SHARED_READ_PATHS: list = []  # set by configure_for_base
WEIGHT_SOFT_1M = 1800


def configure_for_base(base: str) -> None:
    global BACKOFF_PATH, WEIGHT_SOFT_1M, SHARED_READ_PATHS
    BACKOFF_PATH = observe_backoff_path_for(base)
    daemon_path = E.backoff_path_for(base)
    SHARED_READ_PATHS = [daemon_path] if daemon_path != BACKOFF_PATH else []
    host = (urllib.parse.urlparse(base).hostname or "").lower()
    # testnet's IP limit is 2400/min; other hosts use engine's configured soft limit.
    WEIGHT_SOFT_1M = 1800 if host == E.TESTNET_HOST else E.WEIGHT_SOFT_1M


def _read_one(path) -> tuple[float, str]:
    try:
        with open(path) as f:
            d = json.load(f)
        return float(d.get("until") or 0), str(d.get("reason") or "")
    except (OSError, ValueError, TypeError, AttributeError):
        return 0.0, ""


def _read_backoff_file() -> tuple[float, str]:
    """Own file only (used for merge-on-write)."""
    return _read_one(BACKOFF_PATH)


def _read_all_backoff() -> tuple[float, str]:
    best = _read_one(BACKOFF_PATH)
    for path in SHARED_READ_PATHS:
        u, r = _read_one(path)
        if u > best[0]:
            best = (u, "daemon: " + r if r and not r.startswith("daemon") else r)
    return best


def backoff_until() -> float:
    """Later of the shared file and our own in-memory backoff (capped)."""
    f_until, f_reason = _read_all_backoff()
    cap = time.time() + E.BACKOFF_MAX_SEC
    if f_until > BACKOFF["until"]:
        BACKOFF["until"] = min(f_until, cap)
        BACKOFF["reason"] = f_reason
        BACKOFF["ban"] = True
    return BACKOFF["until"]


def backoff_remaining() -> float:
    return max(0.0, backoff_until() - time.time())


def set_backoff(until: float, reason: str, persist: bool = True) -> None:
    until = min(float(until), time.time() + E.BACKOFF_MAX_SEC)
    if until > BACKOFF["until"]:
        BACKOFF["until"] = until
        BACKOFF["reason"] = reason[:200]
        BACKOFF["ban"] = persist
    if not persist:
        return
    f_until, f_reason = _read_backoff_file()
    if f_until >= BACKOFF["until"]:
        return  # file already has the later time (e.g. written by daemon)
    tmp = f"{BACKOFF_PATH}.observe-{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "w") as f:
            json.dump({"until": BACKOFF["until"], "reason": "observe: " + BACKOFF["reason"]}, f)
        os.replace(tmp, BACKOFF_PATH)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _note_rate_limit(status, body, headers) -> None:
    if E._is_rate_limited(status, body):
        msg = str((body or {}).get("msg") or "") if isinstance(body, dict) else ""
        set_backoff(E._ban_until_from(status, body, headers), f"HTTP {status} {msg}"[:200])


def _note_weight(headers) -> None:
    for k, v in (headers or {}).items():
        if str(k).lower() == "x-mbx-used-weight-1m":
            try:
                w = int(v)
            except (TypeError, ValueError):
                return
            if w >= WEIGHT_SOFT_1M:
                nxt = (int(time.time()) // 60 + 1) * 60 + 1
                # Soft throttle stays in-process; only real bans go to backoff.json.
                set_backoff(nxt, f"weight {w} >= soft {WEIGHT_SOFT_1M}", persist=False)
            return


def log_backoff_once() -> None:
    until = BACKOFF["until"]
    if not BACKOFF["ban"]:
        return  # short weight throttle: not logged
    if until and until != BACKOFF["logged_until"]:
        BACKOFF["logged_until"] = until
        until_s = dt.datetime.fromtimestamp(until).astimezone().isoformat(timespec="seconds")
        log(f"rate-limit backoff: no requests until {until_s} ({int(max(0, until - time.time()))}s); {BACKOFF['reason']}")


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


def public_get(base: str, path: str, params: dict):
    """Unsigned GET, same deadline behavior as engine._req (unsigned)."""
    rem = backoff_remaining()
    if rem > 0:
        return {"ok": False, "data": None, "latency_ms": 0,
                "error": f"error:Backoff: skipped, rate-limit backoff {int(rem)}s left"[:240],
                "kind": "error", "skipped": True}
    q = urllib.parse.urlencode(params)
    url = f"{base}{path}" + (f"?{q}" if q else "")
    req = urllib.request.Request(url, method="GET")
    t0 = time.monotonic()
    try:
        raw = _urlopen_deadline(req)
        headers = {}
        if isinstance(raw, tuple):
            raw, headers = raw
        _note_weight(headers)
        latency_ms = int((time.monotonic() - t0) * 1000)
        data = json.loads(raw)
        _note_rate_limit(None, data, headers)
        return {"ok": True, "data": data, "latency_ms": latency_ms, "error": None}
    except Exception as ex:
        if isinstance(ex, urllib.error.HTTPError):
            try:
                hdrs = dict(ex.headers.items()) if ex.headers is not None else {}
            except Exception:
                hdrs = {}
            try:
                body = json.loads(ex.read().decode())
            except Exception:
                body = None
            _note_weight(hdrs)
            _note_rate_limit(ex.code, body, hdrs)
        latency_ms = int((time.monotonic() - t0) * 1000)
        kind = "timeout" if isinstance(ex, (TimeoutError, socket.timeout, TimeoutError)) or "timeout" in type(ex).__name__.lower() or "timed out" in str(ex).lower() else "error"
        # urllib / SSL can also surface as URLError
        if isinstance(ex, urllib.error.URLError) and "timed out" in str(ex).lower():
            kind = "timeout"
        return {
            "ok": False,
            "data": None,
            "latency_ms": latency_ms,
            "error": f"{kind}:{type(ex).__name__}: {ex}"[:240],
            "kind": kind,
        }


def poll_symbol(base: str, sym: str) -> list[dict]:
    """Same public endpoints planner/engine use for mark, last price, and 1H klines."""
    calls = [
        ("ticker", "/fapi/v1/ticker/price", {"symbol": sym}),
        ("mark", "/fapi/v1/premiumIndex", {"symbol": sym}),
        ("klines_1h", "/fapi/v1/klines", {"symbol": sym, "interval": "1h", "limit": 80}),
    ]
    out = []
    for name, path, params in calls:
        r = public_get(base, path, params)
        r["name"] = name
        r["symbol"] = sym
        r["path"] = path
        out.append(r)
    return out


def classify(results: list[dict]) -> str:
    if all(r["ok"] for r in results):
        return "ok"
    if any(r.get("kind") == "timeout" for r in results):
        return "timeout"
    return "error"


def parse_args(argv):
    p = argparse.ArgumentParser(description="Read-only public-market poll loop (no keys, no orders).")
    # OBSERVE_BASE, not BASE: observe must not follow a daemon BASE in the shell env.
    p.add_argument("--base", default=os.environ.get("OBSERVE_BASE") or DEFAULT_BASE, help="Futures REST base URL (public endpoints only)")
    p.add_argument("--interval", type=float, default=DEFAULT_INTERVAL, help="Seconds between cycles (default 45, same as daemon)")
    p.add_argument("--cycles", type=int, default=0, help="Stop after N cycles (0 = run until Ctrl+C)")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    configure_for_base(args.base)
    log(
        f"START observe pid={os.getpid()} base={args.base} interval={args.interval}s "
        f"timeout={REQ_TIMEOUT}s deadline={REQ_DEADLINE}s cycles={args.cycles or 'inf'} "
        f"backoff_file={os.path.basename(BACKOFF_PATH)} "
        f"(read-only, no keys, no orders)"
    )
    beat("start")
    counts = {"ok": 0, "timeout": 0, "error": 0}
    n = 0
    try:
        while True:
            rem = backoff_remaining()
            if rem > 0:
                # Whole cycle skipped: no requests, one log line per ban.
                log_backoff_once()
                beat("backoff")
                time.sleep(min(args.interval, rem + 1) if rem < args.interval else args.interval)
                continue
            if BACKOFF["logged_until"]:
                log("rate-limit backoff over, resuming")
                BACKOFF["logged_until"] = 0.0
            n += 1
            beat("cycle_start")
            t0 = time.monotonic()
            results = []
            for sym in SYMBOLS:
                results.extend(poll_symbol(args.base, sym))
            status = classify(results)
            counts[status] = counts.get(status, 0) + 1
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            parts = []
            for r in results:
                mark = "ok" if r["ok"] else r.get("kind") or "error"
                parts.append(f"{r['symbol']}/{r['name']}={mark}:{r['latency_ms']}ms")
                if not r["ok"]:
                    parts.append(f"({r['error']})")
            log(f"cycle={n} status={status} elapsed={elapsed_ms}ms " + " ".join(parts))
            if backoff_remaining() > 0:
                log_backoff_once()
            beat("cycle_ok" if status == "ok" else f"cycle_{status}")
            if args.cycles and n >= args.cycles:
                break
            time.sleep(max(0.0, args.interval))
    except KeyboardInterrupt:
        log("STOP interrupted by user")
    summary = (
        f"SUMMARY cycles={n} ok={counts['ok']} timeout={counts['timeout']} "
        f"error={counts['error']} heartbeat={HEARTBEAT} log={LOG}"
    )
    log(summary)
    beat("stopped")
    return 0 if counts["error"] == 0 and n > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
