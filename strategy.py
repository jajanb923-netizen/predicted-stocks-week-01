"""Jajan Quality Momentum -- live paper-trading bot for predicted-stocks-week-01.

Runs on the entrant's own machine against https://predicted.gg (paper only,
no real funds). The make.fun sandbox never runs this file; it only copies
PREDICTED.json (see main.py). Scoring is MPPM(gamma=10) over five NYSE
daily splits, which punishes variance roughly five times harder than it
rewards mean return, so this bot is built to bank small, steady intraday
gains and to be flat whenever the edge is unclear:

- Long-only intraday momentum in liquid, low-volatility names (index ETFs
  first, mega-cap quality second, high-beta names capped small or absent).
- Entry only after the opening range has spoken (~12 minutes in, re-checked
  for up to an hour): the market (SPY) must be trending up on the day and
  breadth across the universe must confirm. Downtrend days are sat out --
  a flat split scores exactly par, a forced trade into a falling tape is
  how gamma=10 entries die.
- Moderate gross (about 0.55-0.90 of equity depending on signal strength),
  per-name cap 0.25, weights proportional to volatility-adjusted momentum.
- Per-session risk lock: flatten on +0.60% session gain, on a 0.50%
  drawdown from the session peak, on a -0.35% session loss, or 12 minutes
  before the close -- whichever comes first. No re-entry in the same
  session, flat overnight and over the Christmas break, always.
- Orders are chunked (<= $4,000 each) and every race order is tagged
  mf1.<commit8>.<n> with a persistent, crash-safe counter, so the
  >=10 window fills and >=80% tagged hard gates clear with room to spare.
- Every HTTP call (predicted.gg and the quote feed) retries with backoff
  and survives truncated bodies (IncompleteRead), dropped connections and
  5xx responses; one broken response can never kill the bot. Ambiguous
  order posts are reconciled against the order list before any retry, so
  a lost response cannot double-place an order.
- Session state (entered / flattening / flattened, start and peak equity,
  order counter) is persisted atomically after every change, so a VM
  restart mid-session resumes monitoring instead of re-entering.

Environment:
  CT_API_KEY    predicted.gg agent API key (required for live mode)
  RACE_COMMIT8  first 8 hex chars of the submitted commit SHA (required live)
  RACE_LIVE     "1" to place real paper orders; anything else is a dry run
  RACE_STATE    state file path (default: ./predicted-stocks-week-01-state.json)
  CT_API_URL    API base override (default https://predicted.gg)
"""

from __future__ import annotations

import http.client
import json
import math
import os
import random
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

# --------------------------------------------------------------------------
# Race calendar: five regular NYSE sessions, all times UTC.
# 24 Dec is the Christmas Eve early close (13:00 New York = 18:00 UTC).
# --------------------------------------------------------------------------
SESSIONS = [
    ("2026-12-23", "2026-12-23T14:30:00Z", "2026-12-23T21:00:00Z"),
    ("2026-12-24", "2026-12-24T14:30:00Z", "2026-12-24T18:00:00Z"),
    ("2026-12-28", "2026-12-28T14:30:00Z", "2026-12-28T21:00:00Z"),
    ("2026-12-29", "2026-12-29T14:30:00Z", "2026-12-29T21:00:00Z"),
    ("2026-12-30", "2026-12-30T14:30:00Z", "2026-12-30T21:00:00Z"),
]

# Liquid, comparatively low-volatility universe. The second number is a
# rough daily-volatility proxy used to volatility-adjust momentum scores
# and to keep high-beta names small. All symbols were verified against
# GET /v1/instruments (asset_class stock, close_only false) before entry.
UNIVERSE = {
    "SPY": 0.007,
    "QQQ": 0.009,
    "AAPL": 0.012,
    "MSFT": 0.011,
    "AMZN": 0.014,
    "GOOGL": 0.013,
    "META": 0.018,
    "NVDA": 0.022,
}
MARKET_SYMBOL = "SPY"

# Strategy parameters (fractions of session-start equity unless noted).
ENTRY_DELAY_MIN = 12          # wait for the opening range before judging
ENTRY_WINDOW_MIN = 60         # keep re-checking a weak signal this long
GROSS_WEAK = 0.55
GROSS_BASE = 0.75
GROSS_STRONG = 0.90
PER_NAME_CAP = 0.25
GAIN_LOCK = 0.006             # +0.60% session gain -> bank it, go flat
PEAK_DD_CUT = 0.005           # 0.50% drawdown from session peak -> flat
TRAIL_ARM = 0.003             # once peak gain reaches +0.30% ...
TRAIL_DD_CUT = 0.0025         # ... tighten the peak drawdown cut to 0.25%,
                              # so at least half a good day is always banked
EXTENDED_MARKET = 0.008       # SPY already +0.80% at entry = chasing; size down
EXTENDED_NAME = 0.025         # a name already +2.5% intraday is not bought
SESSION_STOP = -0.0035        # -0.35% session loss -> flat, no heroics
FLATTEN_BEFORE_CLOSE_MIN = 12
CHUNK_USD = 4000.0            # max notional per order (fills + tagging)
MIN_ORDER_USD = 600.0         # ignore dust orders below this notional
TICK_SECONDS = 75
FALLBACK_FROM_SESSION = 3     # 0-based: from 29 Dec, guarantee the fills gate
FALLBACK_GROSS = 0.35


def parse_ts(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def session_at(now):
    """Return (index, date, open_dt, close_dt) if now is inside a session."""
    for i, (date, opens, closes) in enumerate(SESSIONS):
        o, c = parse_ts(opens), parse_ts(closes)
        if o <= now < c:
            return i, date, o, c
    return None


def next_session(now):
    for i, (date, opens, closes) in enumerate(SESSIONS):
        o, c = parse_ts(opens), parse_ts(closes)
        if now < c:
            return i, date, o, c
    return None


# --------------------------------------------------------------------------
# Pure strategy functions (unit-tested in --selftest).
# --------------------------------------------------------------------------
def momentum_score(day_return, vol_proxy):
    """Volatility-adjusted intraday momentum; <=0 means do not hold."""
    if day_return is None or vol_proxy <= 0:
        return 0.0
    return day_return / vol_proxy


def target_weights(scores, gross, cap=PER_NAME_CAP):
    """Weights proportional to positive scores, capped, summing to gross.

    Water-filling: names that hit the cap are pinned and the remainder is
    redistributed among the rest, so diversification is enforced even when
    one name's momentum dwarfs the others.
    """
    positive = {s: v for s, v in scores.items() if v and v > 0}
    if not positive or gross <= 0:
        return {}
    weights = {}
    remaining = dict(positive)
    budget = float(gross)
    while remaining and budget > 1e-12:
        total = sum(remaining.values())
        capped = [s for s, v in remaining.items() if budget * v / total > cap]
        if not capped:
            for s, v in remaining.items():
                weights[s] = budget * v / total
            break
        for s in capped:
            weights[s] = cap
            budget -= cap
            del remaining[s]
    return {s: w for s, w in weights.items() if w > 1e-9}


def entry_decision(returns, fallback=False):
    """Decide whether to enter now. Returns (enter, gross, reason).

    returns maps symbol -> intraday return vs previous close (or None).
    Normal mode demands an up-trending market with confirming breadth.
    Fallback mode (late in the week, fills gate still unmet) trades the
    strongest relative-strength names at small gross rather than risk a
    zero for missing the minimum-fills hard gate.
    """
    market = returns.get(MARKET_SYMBOL)
    known = {s: r for s, r in returns.items() if r is not None}
    positives = [s for s, r in known.items() if r > 0]
    if fallback:
        if len(positives) >= 2:
            return True, FALLBACK_GROSS, "fallback: relative strength, small gross"
        if known:
            return True, FALLBACK_GROSS * 0.7, "fallback: least-weak names, tiny gross"
        return False, 0.0, "fallback: no quotes at all"
    if market is None:
        return False, 0.0, "no market quote"
    if market < -0.0015:
        return False, 0.0, f"market downtrend day (SPY {market:+.3%}), sit out"
    if market <= 0.0003:
        return False, 0.0, f"market flat (SPY {market:+.3%}), wait"
    if len(positives) < 4:
        return False, 0.0, f"breadth weak ({len(positives)} positive), wait"
    if market > EXTENDED_MARKET:
        # The move already happened before we could enter; intraday
        # momentum bought this late mean-reverts as often as it extends,
        # and gamma=10 does not forgive the reversal. Trade it small.
        return True, GROSS_WEAK, f"extended tape (SPY {market:+.3%}), size down, no chasing"
    if market > 0.0025 and len(positives) >= 6:
        return True, GROSS_STRONG, f"strong tape (SPY {market:+.3%}, {len(positives)} up)"
    if market > 0.0012 and len(positives) >= 5:
        return True, GROSS_BASE, f"healthy tape (SPY {market:+.3%}, {len(positives)} up)"
    return True, GROSS_WEAK, f"mild tape (SPY {market:+.3%}, {len(positives)} up)"


def risk_action(session_ret, peak_ret, minutes_to_close):
    """Return a flatten reason or None. Pure; tested in --selftest."""
    if minutes_to_close <= FLATTEN_BEFORE_CLOSE_MIN:
        return f"{FLATTEN_BEFORE_CLOSE_MIN}m to close, flatten into the bell"
    if session_ret >= GAIN_LOCK:
        return f"gain lock hit ({session_ret:+.3%} >= {GAIN_LOCK:.3%})"
    if session_ret <= SESSION_STOP:
        return f"session stop hit ({session_ret:+.3%} <= {SESSION_STOP:.3%})"
    dd_cut = TRAIL_DD_CUT if peak_ret >= TRAIL_ARM else PEAK_DD_CUT
    if peak_ret - session_ret >= dd_cut:
        return (f"peak drawdown cut (peak {peak_ret:+.3%}, now {session_ret:+.3%}, "
                f"cut {dd_cut:.3%})")
    return None


def chunk_shares(notional_usd, price, chunk_usd=CHUNK_USD):
    """Split a notional into whole-share order sizes of <= chunk_usd each."""
    if price is None or price <= 0 or notional_usd < MIN_ORDER_USD:
        return []
    total_shares = int(notional_usd // price)
    if total_shares <= 0:
        return []
    per_chunk = max(1, int(chunk_usd // price))
    chunks = []
    left = total_shares
    while left > 0:
        take = min(per_chunk, left)
        chunks.append(take)
        left -= take
    return chunks


# --------------------------------------------------------------------------
# HTTP with retry/backoff. Nothing in here may raise into the main loop for
# a transient network fault: truncated bodies, dropped connections, DNS
# hiccups and 5xx all retry; only a definitive 4xx is returned to caller.
# --------------------------------------------------------------------------
class HttpResult:
    def __init__(self, status, body, error=None):
        self.status = status
        self.body = body
        self.error = error

    def json(self):
        try:
            return json.loads(self.body.decode("utf-8", "replace"))
        except Exception:
            return None


def http_call(method, url, payload=None, api_key=None, timeout=25, attempts=5):
    data = json.dumps(payload).encode() if payload is not None else None
    last_error = None
    for attempt in range(attempts):
        headers = {"User-Agent": "Mozilla/5.0 predicted-bot/1.0", "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return HttpResult(resp.status, resp.read())
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()
            except Exception:
                body = b""
            if exc.code < 500 and exc.code != 429:
                return HttpResult(exc.code, body)
            last_error = f"HTTP {exc.code}"
        except (urllib.error.URLError, http.client.IncompleteRead,
                http.client.RemoteDisconnected, ConnectionError,
                TimeoutError, OSError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        if attempt < attempts - 1:
            time.sleep(min(20.0, 1.5 * (2 ** attempt)) + random.uniform(0, 0.5))
    return HttpResult(0, b"", error=last_error or "unknown transport error")


# --------------------------------------------------------------------------
# Bot state: persisted atomically so restarts resume, never re-enter.
# --------------------------------------------------------------------------
class State:
    def __init__(self, path):
        self.path = path
        self.data = {"counter": 0, "orders_placed": 0, "sessions": {}}
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except Exception as exc:
                print(f"[state] could not load {path}: {exc}; starting fresh", flush=True)

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, self.path)

    def next_counter(self):
        # Persist BEFORE the order is sent: a crash can waste a number
        # (harmless gap) but can never reuse one (duplicate client id).
        self.data["counter"] = int(self.data.get("counter", 0)) + 1
        self.save()
        return self.data["counter"]

    def session(self, date):
        return self.data["sessions"].setdefault(date, {
            "entered": False, "flattening": False, "flattened": False,
            "start_equity": None, "peak_equity": None, "reason": None,
        })


class Bot:
    def __init__(self):
        self.api = os.environ.get("CT_API_URL", "https://predicted.gg").rstrip("/")
        self.key = os.environ.get("CT_API_KEY", "")
        self.commit8 = os.environ.get("RACE_COMMIT8", "")
        self.live = os.environ.get("RACE_LIVE", "") == "1"
        state_path = os.environ.get(
            "RACE_STATE",
            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "predicted-stocks-week-01-state.json"))
        self.state = State(state_path)

    # -- account / positions ------------------------------------------------
    def equity(self):
        res = http_call("GET", f"{self.api}/v1/account", api_key=self.key)
        data = res.json() or {}
        for domain in data.get("domains", []) or []:
            if domain.get("domain") == "equities_options":
                try:
                    return float(domain["domain_equity"])
                except Exception:
                    pass
        for field in ("equity", "domain_equity", "net_liquidation_value"):
            if data.get(field) is not None:
                try:
                    return float(data[field])
                except Exception:
                    pass
        try:
            return float(data["cash"]) + float(data.get("net_market_value", 0))
        except Exception:
            return None

    def positions(self):
        """Return {symbol: qty} for stock positions, or None on read failure."""
        res = http_call("GET", f"{self.api}/v1/positions", api_key=self.key)
        data = res.json()
        if data is None:
            return None
        out = {}
        for item in data.get("items", []) or []:
            symbol = item.get("symbol") or item.get("ticker")
            if not symbol or symbol == "BTC-USD":
                continue
            qty = None
            for field in ("qty", "quantity", "shares", "position_qty", "net_qty"):
                if item.get(field) is not None:
                    try:
                        qty = float(item[field])
                        break
                    except Exception:
                        pass
            if qty:
                out[symbol] = qty
        return out

    def order_exists(self, client_order_id):
        res = http_call("GET", f"{self.api}/v1/orders?limit=100", api_key=self.key)
        data = res.json() or {}
        for item in data.get("items", []) or []:
            if item.get("client_order_id") == client_order_id:
                return True
        return False

    # -- orders ---------------------------------------------------------------
    def place_order(self, symbol, side, shares):
        n = self.state.next_counter()
        client_id = f"mf1.{self.commit8}.{n}"
        payload = {
            "client_order_id": client_id,
            "symbol": symbol,
            "asset_class": "stock",
            "side": side,
            "type": "market",
            "qty": str(int(shares)),
            "time_in_force": "day",
        }
        if not self.live:
            print(f"[dry-run] would place {side} {shares} {symbol} id={client_id}", flush=True)
            return True
        res = http_call("POST", f"{self.api}/v1/orders", payload=payload,
                        api_key=self.key, attempts=3)
        if res.status and res.status < 300:
            self.state.data["orders_placed"] = int(self.state.data.get("orders_placed", 0)) + 1
            self.state.save()
            print(f"[order] {side} {shares} {symbol} id={client_id} -> HTTP {res.status}",
                  flush=True)
            return True
        if res.status == 0:
            # Ambiguous: the server may have accepted it and the response
            # was lost. Reconcile before even thinking about a retry.
            if self.order_exists(client_id):
                print(f"[order] {client_id} found on server after lost response; "
                      "counting as placed, not retrying", flush=True)
                self.state.data["orders_placed"] = int(self.state.data.get("orders_placed", 0)) + 1
                self.state.save()
                return True
            print(f"[order] {side} {shares} {symbol} id={client_id} transport "
                  f"failure ({res.error}), not on server; will retry next tick", flush=True)
            return False
        print(f"[order] {side} {shares} {symbol} id={client_id} rejected "
              f"HTTP {res.status}: {res.body[:200]!r}", flush=True)
        return False

    # -- quotes ---------------------------------------------------------------
    def quote(self, symbol):
        """(last_price, day_return_vs_prev_close) from Yahoo 5m chart, or Nones."""
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
               "?interval=5m&range=1d&includePrePost=false")
        res = http_call("GET", url, attempts=4, timeout=20)
        data = res.json() or {}
        try:
            result = data["chart"]["result"][0]
            meta = result.get("meta", {})
            price = meta.get("regularMarketPrice")
            prev = meta.get("chartPreviousClose") or meta.get("previousClose")
            if price is None:
                closes = [c for c in result["indicators"]["quote"][0]["close"] if c]
                price = closes[-1] if closes else None
            if price is None:
                return None, None
            # Stale-quote guard: during a live session a quote whose last
            # trade is >15 minutes old (feed stall, halt, wrong symbol)
            # must not drive an entry decision.
            market_time = meta.get("regularMarketTime")
            if market_time:
                age = time.time() - float(market_time)
                in_session = session_at(datetime.now(timezone.utc)) is not None
                if in_session and age > 15 * 60:
                    print(f"[quote] {symbol} stale ({age / 60:.0f}m old); ignoring",
                          flush=True)
                    return float(price), None
            day_ret = (price / prev - 1.0) if prev else None
            return float(price), day_ret
        except Exception:
            return None, None

    def quotes(self):
        prices, returns = {}, {}
        for symbol in UNIVERSE:
            price, day_ret = self.quote(symbol)
            prices[symbol] = price
            returns[symbol] = day_ret
        return prices, returns

    # -- trading actions --------------------------------------------------------
    def enter(self, date, prices, returns, gross, reason):
        equity = self.equity()
        if not equity or equity <= 0:
            print("[enter] no equity reading; deferring entry", flush=True)
            return False
        scores = {s: momentum_score(returns.get(s), UNIVERSE[s]) for s in UNIVERSE}
        # Never chase a single name that has already run +2.5% intraday:
        # its remaining upside is small and its reversal variance is not.
        for symbol, day_ret in returns.items():
            if day_ret is not None and day_ret > EXTENDED_NAME and scores.get(symbol, 0) > 0:
                print(f"[enter] {symbol} already {day_ret:+.2%} intraday; excluded",
                      flush=True)
                scores[symbol] = 0.0
        # In fallback mode on a down day every score may be negative; use
        # relative strength (least negative) so the fills gate still clears.
        if not any(v > 0 for v in scores.values()):
            scores = {s: (v + 3.0) for s, v in scores.items() if returns.get(s) is not None}
        weights = target_weights(scores, gross)
        if not weights:
            print("[enter] no positive-momentum names; staying flat", flush=True)
            return False
        sess = self.state.session(date)
        sess.update({"entered": True, "start_equity": equity,
                     "peak_equity": equity, "reason": reason,
                     "entered_at": datetime.now(timezone.utc).isoformat()})
        self.state.save()
        print(f"[enter] {date} equity={equity:.2f} gross={gross:.2f} "
              f"weights={ {s: round(w, 3) for s, w in sorted(weights.items())} } ({reason})",
              flush=True)
        placed = 0
        for symbol, weight in sorted(weights.items()):
            for shares in chunk_shares(weight * equity, prices.get(symbol)):
                if self.place_order(symbol, "buy", shares):
                    placed += 1
        print(f"[enter] placed {placed} chunked buy orders", flush=True)
        return placed > 0

    def flatten(self, date, reason):
        sess = self.state.session(date)
        if not sess.get("flattening"):
            sess["flattening"] = True
            sess["reason"] = reason
            self.state.save()
        print(f"[flatten] {date}: {reason}", flush=True)
        for attempt in range(6):
            positions = self.positions()
            if positions is None:
                print("[flatten] positions unreadable; retrying", flush=True)
                time.sleep(10)
                continue
            if not positions:
                sess["flattened"] = True
                self.state.save()
                print("[flatten] confirmed flat", flush=True)
                return True
            prices, _ = self.quotes()
            for symbol, qty in sorted(positions.items()):
                side = "sell" if qty > 0 else "buy"
                total = int(abs(qty))
                price = prices.get(symbol)
                chunks = chunk_shares(total * price, price) if price else [total]
                # chunk_shares drops dust; when flattening, sell everything.
                if sum(chunks) < total:
                    chunks = chunks + [total - sum(chunks)] if chunks else [total]
                for shares in chunks:
                    if shares > 0:
                        self.place_order(symbol, side, shares)
            time.sleep(8)
        print("[flatten] still not confirmed flat; will keep trying next tick", flush=True)
        return False

    # -- main loop ---------------------------------------------------------------
    def tick(self, now):
        current = session_at(now)
        if current is None:
            nxt = next_session(now)
            if nxt is None:
                print("[tick] race window over; bot done", flush=True)
                return False
            idx, date, opens, closes = nxt
            wait = (opens - now).total_seconds()
            print(f"[tick] outside session; next {date} opens {opens.isoformat()} "
                  f"in {wait / 3600:.2f}h", flush=True)
            time.sleep(min(900, max(30, wait)))
            return True

        idx, date, opens, closes = current
        sess = self.state.session(date)
        minutes_in = (now - opens).total_seconds() / 60.0
        minutes_to_close = (closes - now).total_seconds() / 60.0
        equity = self.equity()
        positions = self.positions()
        print(f"[tick] {date} +{minutes_in:.0f}m close_in={minutes_to_close:.0f}m "
              f"equity={equity} positions={positions} "
              f"entered={sess['entered']} flattening={sess['flattening']} "
              f"flattened={sess['flattened']} orders={self.state.data.get('orders_placed', 0)}",
              flush=True)

        if sess["flattened"]:
            time.sleep(min(TICK_SECONDS * 4, max(30, minutes_to_close * 60)))
            return True
        if sess["flattening"]:
            self.flatten(date, sess.get("reason") or "resume flatten")
            time.sleep(TICK_SECONDS)
            return True

        # Leftover positions from a missed flatten (e.g. VM down at a close):
        # clear them first, then the normal entry logic may still trade today.
        if positions and not sess["entered"]:
            if minutes_in < 2:
                time.sleep(30)
                return True
            print(f"[tick] leftover positions {positions}; flattening before any entry",
                  flush=True)
            # Use a scratch flatten that does not burn today's session flags.
            saved = dict(sess)
            self.flatten(date, "leftover from previous session")
            sess.update(saved)
            sess["entered"] = False
            sess["flattening"] = False
            sess["flattened"] = False
            self.state.save()
            time.sleep(TICK_SECONDS)
            return True

        if sess["entered"]:
            # If every buy was rejected the book is empty and there is
            # nothing to risk-manage; close the session out cleanly after
            # a grace period instead of monitoring a phantom position.
            entered_at = sess.get("entered_at")
            if positions == {} and entered_at:
                try:
                    age_min = (now - datetime.fromisoformat(entered_at)).total_seconds() / 60
                except Exception:
                    age_min = 999
                if age_min > 10:
                    print("[risk] entered but book is empty after grace period; "
                          "marking session flat (orders rejected?)", flush=True)
                    sess["flattened"] = True
                    sess["reason"] = "entered, no positions filled"
                    self.state.save()
                    time.sleep(TICK_SECONDS)
                    return True
            if equity and sess.get("start_equity"):
                start = float(sess["start_equity"])
                peak = max(float(sess.get("peak_equity") or start), equity)
                if peak != sess.get("peak_equity"):
                    sess["peak_equity"] = peak
                    self.state.save()
                session_ret = equity / start - 1.0
                peak_ret = peak / start - 1.0
                print(f"[risk] session_ret={session_ret:+.3%} peak_ret={peak_ret:+.3%} "
                      f"dd_from_peak={peak_ret - session_ret:.3%}", flush=True)
                reason = risk_action(session_ret, peak_ret, minutes_to_close)
                if reason:
                    self.flatten(date, reason)
            elif minutes_to_close <= FLATTEN_BEFORE_CLOSE_MIN:
                self.flatten(date, "close approaching, equity unreadable, flatten anyway")
            time.sleep(TICK_SECONDS)
            return True

        # Not entered yet today.
        if minutes_in < ENTRY_DELAY_MIN:
            print(f"[tick] waiting for opening range ({minutes_in:.0f}m in)", flush=True)
            time.sleep(min(TICK_SECONDS, max(15, (ENTRY_DELAY_MIN - minutes_in) * 60)))
            return True
        if minutes_to_close <= FLATTEN_BEFORE_CLOSE_MIN + 5:
            print("[tick] too late to enter today; staying flat", flush=True)
            sess["flattened"] = True
            sess["reason"] = "never entered (too late)"
            self.state.save()
            return True

        fallback = (idx >= FALLBACK_FROM_SESSION
                    and int(self.state.data.get("orders_placed", 0)) < 14)
        if minutes_in > ENTRY_WINDOW_MIN and not fallback:
            print("[tick] entry window passed with no qualifying tape; flat today",
                  flush=True)
            sess["flattened"] = True
            sess["reason"] = "never entered (no qualifying tape)"
            self.state.save()
            return True

        prices, returns = self.quotes()
        print(f"[quotes] " + " ".join(
            f"{s}={returns[s]:+.3%}" if returns.get(s) is not None else f"{s}=?"
            for s in UNIVERSE), flush=True)
        enter, gross, reason = entry_decision(returns, fallback=fallback)
        print(f"[decision] enter={enter} gross={gross:.2f} {reason}", flush=True)
        if enter:
            if not self.enter(date, prices, returns, gross, reason):
                # Entry failed (e.g. no equity): allow a retry next tick,
                # but do not leave the session marked entered with no book.
                sess["entered"] = False
                self.state.save()
        time.sleep(TICK_SECONDS)
        return True

    def run(self):
        if self.live and (not self.key or len(self.commit8) != 8):
            print("RACE_LIVE=1 needs CT_API_KEY and an 8-char RACE_COMMIT8; refusing",
                  file=sys.stderr)
            return 2
        print(f"[bot] Jajan Quality Momentum live={self.live} commit8={self.commit8 or '-'} "
              f"api={self.api}", flush=True)
        while True:
            try:
                if not self.tick(datetime.now(timezone.utc)):
                    return 0
            except Exception as exc:  # the bot must never die on one bad tick
                print(f"[bot] tick error {type(exc).__name__}: {exc}; continuing",
                      flush=True)
                time.sleep(30)


def selftest():
    # Calendar: early close on 24 Dec, nothing on Christmas Day / weekend.
    assert session_at(parse_ts("2026-12-23T15:00:00Z"))[1] == "2026-12-23"
    assert session_at(parse_ts("2026-12-24T17:59:00Z"))[1] == "2026-12-24"
    assert session_at(parse_ts("2026-12-24T18:01:00Z")) is None
    assert session_at(parse_ts("2026-12-25T15:00:00Z")) is None
    assert session_at(parse_ts("2026-12-30T20:59:00Z"))[1] == "2026-12-30"
    assert next_session(parse_ts("2026-12-31T00:00:00Z")) is None

    # Weights: positive only, capped, sum to gross.
    w = target_weights({"SPY": 2.0, "QQQ": 1.0, "AAPL": -1.0, "MSFT": 0.5}, 0.75)
    assert "AAPL" not in w and abs(sum(w.values()) - 0.75) < 1e-9
    assert all(v <= PER_NAME_CAP + 1e-9 for v in w.values()), w
    assert target_weights({"SPY": -1.0}, 0.75) == {}
    w2 = target_weights({s: 1.0 for s in UNIVERSE}, GROSS_STRONG)
    assert abs(sum(w2.values()) - GROSS_STRONG) < 1e-9

    # Entry decisions.
    up = {s: 0.004 for s in UNIVERSE}
    assert entry_decision(up)[0] and entry_decision(up)[1] == GROSS_STRONG
    down = {s: -0.004 for s in UNIVERSE}
    assert not entry_decision(down)[0]
    assert entry_decision(down, fallback=True)[0]
    flat = {s: 0.0 for s in UNIVERSE}
    assert not entry_decision(flat)[0]

    # Extended tape: enter, but small.
    extended = {s: 0.009 for s in UNIVERSE}
    assert entry_decision(extended)[:2] == (True, GROSS_WEAK)

    # Risk exits, including the tightened trailing cut once armed.
    assert risk_action(0.006, 0.006, 120)
    assert risk_action(-0.0035, 0.0, 120)
    assert risk_action(0.0005, 0.0055, 120)
    assert risk_action(0.001, 0.002, 10)
    assert risk_action(0.001, 0.002, 120) is None
    assert risk_action(0.0014, 0.004, 120)  # armed trail: 0.26% give-back cuts
    assert risk_action(0.0018, 0.004, 120) is None  # 0.22% give-back rides

    # Chunking: whole shares, each chunk <= $4,000, dust dropped.
    chunks = chunk_shares(25000, 650)
    assert sum(chunks) == 38 and all(c * 650 <= CHUNK_USD for c in chunks), chunks
    assert chunk_shares(500, 650) == []
    assert chunk_shares(25000, None) == []

    # MPPM sanity: steady small gains beat one big gain + one big loss.
    def mppm(rets, gamma=10):
        return (252 / (1 - gamma)) * math.log(
            sum((1 + r) ** (1 - gamma) for r in rets) / len(rets))
    assert mppm([0.004] * 5) > mppm([0.02, -0.02, 0.004, 0.004, 0.004])
    assert mppm([0.0] * 5) == 0.0
    assert mppm([-0.02, 0, 0, 0, 0]) < -1.0  # one -2% day: about -1.10 annualized,
    # erasing a full week of steady +0.4% days (about +1.01)
    print("selftest OK")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(selftest())
    raise SystemExit(Bot().run())
