#!/usr/bin/env python3
"""Live paper-trading bot for make.fun predicted-crypto-week-02.

Strategy (cross-sectional mean-reversion / fade on perpetuals):
  * Universe: 9 Hyperliquid perpetuals on predicted.gg, priced from
    Kraken public hourly OHLC (predicted.gg serves no market quotes).
  * Score each symbol by its volatility-normalized 24h and 48h return
    (mean of the two). Rank ascending.
  * Long the 4 biggest losers (+20% of equity each), short the 4 biggest
    winners (-20% each), flat the middle name. Gross exposure 1.6x.
  * Rebalance every 12h (or immediately when flat).
  * Risk rails: -2% from peak equity flattens + 12h cooldown (brake);
    +1.5% on the UTC day flattens + 12h cooldown (lock); everything is
    flattened before the race deadline reading.
  * Venue reads are strict: a truncated/unparseable response is an
    unknown outcome (retried on GET, never an empty book), empty
    positions contradicting account exposure abort the tick with no
    orders, and gross drift >0.35 from 1.6 rebalances immediately.

Paper trading only. Stdlib only (urllib). One invocation = one tick;
run it from cron every few minutes.

Env:
  CT_API_KEY        predicted.gg agent API key (required unless --dry-run)
  RACE_COMMIT8      first 8 chars of the entry commit (order tagging)
  BOT_STATE         state file path (default: bot-state.json beside bot.py)
  PREDICTED_API_URL default https://api.predicted.gg
"""

import argparse
import http.client
import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

# symbol, Kraken pair, qty_increment
UNIVERSE = [
    ("BTC-PERP.HYPERLIQUID", "XBTUSD", "0.00001"),
    ("ETH-PERP.HYPERLIQUID", "ETHUSD", "0.0001"),
    ("SOL-PERP.HYPERLIQUID", "SOLUSD", "0.01"),
    ("XRP-PERP.HYPERLIQUID", "XRPUSD", "1"),
    ("DOGE-PERP.HYPERLIQUID", "XDGUSD", "1"),
    ("NEAR-PERP.HYPERLIQUID", "NEARUSD", "0.1"),
    ("AAVE-PERP.HYPERLIQUID", "AAVEUSD", "0.01"),
    ("HYPE-PERP.HYPERLIQUID", "HYPEUSD", "0.01"),
    ("ZEC-PERP.HYPERLIQUID", "ZECUSD", "0.01"),
]
SYMBOLS = {row[0] for row in UNIVERSE}
INCREMENT = {row[0]: row[2] for row in UNIVERSE}

LEG_WEIGHT = 0.20            # each of 8 legs; gross 1.6
GROSS_TARGET = 1.6           # 8 legs x LEG_WEIGHT
GROSS_DEVIATION = 0.35       # rebalance early if gross drifts this far
SLICE_CAP = 0.22             # max single-order notional / equity
REBALANCE_SECONDS = 12 * 3600
COOLDOWN_SECONDS = 12 * 3600
BRAKE_DRAWDOWN = 0.02        # flatten at -2% from peak
LOCK_GAIN = 0.015            # flatten at +1.5% on the UTC day
MIN_DELTA_USD = 500.0        # ignore small rebalances (churn guard)
MIN_CLOSE_USD = 100.0        # ...unless closing a position to zero
MIN_SYMBOLS = 7              # need at least this many priced symbols
MIN_BARS = 49                # hourly bars needed for the 48h score
FINAL_FLATTEN_AT = datetime(2027, 1, 4, 21, 40, tzinfo=timezone.utc)
USER_AGENT = "predicted-crypto-week-02-bot/1.0"


class RateLimited(Exception):
    """Venue returned 429: stop placing orders this tick, exit cleanly."""


class VenueError(Exception):
    pass


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------

def http_json(method, url, headers=None, body=None, timeout=20):
    """Return (status, parsed_json_or_None, raw_text). Never raises for
    HTTP error statuses; network errors raise OSError."""
    data = None
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            try:
                raw = resp.read().decode("utf-8", "replace")
            except http.client.IncompleteRead as exc:
                # Truncated body: usable only if the bytes that arrived
                # still parse as complete JSON. Otherwise the outcome
                # is unknown (status 0), never a 200 with payload None
                # that a caller could mistake for an empty book; a POST
                # must not be blind-retried either way.
                raw = (exc.partial or b"").decode("utf-8", "replace")
                payload = _parse(raw)
                if payload is None:
                    return 0, None, raw
                return resp.status, payload, raw
            except (ConnectionResetError,
                    http.client.RemoteDisconnected):
                # Connection dropped mid-read: outcome unknown.
                # Status 0 signals that to the caller (for a POST,
                # no blind retry; reconcile from positions next tick).
                return 0, None, ""
            return resp.status, _parse(raw), raw
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", "replace")
        except http.client.IncompleteRead as exc2:
            raw = (exc2.partial or b"").decode("utf-8", "replace")
            payload = _parse(raw)
            if payload is None:
                return 0, None, raw
            return exc.code, payload, raw
        except (ConnectionResetError, http.client.RemoteDisconnected):
            return 0, None, ""
        return exc.code, _parse(raw), raw


def _parse(raw):
    try:
        return json.loads(raw) if raw.strip() else None
    except json.JSONDecodeError:
        return None


def get_json_retry(url, headers=None, timeout=20):
    """GET with backoff retries on transient failures: network errors,
    5xx, status 0 (truncated / lost response) and unparseable bodies
    (payload None). 429 raises RateLimited immediately, never retried.
    After the last attempt the final (status, payload, raw) is returned
    for the caller to reject; network errors raise VenueError."""
    last_exc = None
    for attempt in range(4):
        try:
            status, payload, raw = http_json("GET", url, headers, timeout=timeout)
        except OSError as exc:
            last_exc = exc
            if attempt < 3:
                time.sleep(2 ** attempt)
                continue
            raise VenueError(f"GET {url} network error: {exc}") from exc
        if status == 429:
            raise RateLimited(f"GET {url} -> 429")
        if (status == 0 or payload is None or status >= 500) and attempt < 3:
            time.sleep(2 ** attempt)
            continue
        return status, payload, raw
    raise VenueError(f"GET {url} failed: {last_exc}")


# --------------------------------------------------------------------------
# Kraken prices
# --------------------------------------------------------------------------

def kraken_closes(pair):
    """Hourly closes for a Kraken pair, oldest first. [] on any failure
    (the caller degrades per-symbol; prices are never invented)."""
    url = ("https://api.kraken.com/0/public/OHLC?"
           + urllib.parse.urlencode({"pair": pair, "interval": 60}))
    try:
        status, payload, _ = get_json_retry(url, timeout=15)
    except (RateLimited, VenueError):
        return []
    if status != 200 or not isinstance(payload, dict) or payload.get("error"):
        return []
    result = payload.get("result") or {}
    for key, bars in result.items():
        if key == "last" or not isinstance(bars, list):
            continue
        closes = []
        for bar in bars:
            try:
                closes.append(float(bar[4]))  # [time,o,h,l,close,...]
            except (TypeError, ValueError, IndexError):
                continue
        return closes
    return []


def score_symbol(closes):
    """Mean vol-normalized return over 24h and 48h lookbacks, or None."""
    if len(closes) < MIN_BARS or closes[-1] <= 0:
        return None
    parts = []
    for lb in (24, 48):
        if closes[-1 - lb] <= 0:
            return None
        seg = closes[-(lb + 1):]
        rets = [seg[i] / seg[i - 1] - 1.0 for i in range(1, len(seg))
                if seg[i - 1] > 0]
        if len(rets) < lb:
            return None
        vol = statistics.pstdev(rets)
        if vol <= 0:
            return None
        ret = closes[-1] / closes[-1 - lb] - 1.0
        parts.append(ret / (vol * math.sqrt(24) * math.sqrt(lb / 24)))
    return sum(parts) / len(parts)


def fetch_scores():
    """{symbol: (score, last_close)} for symbols with usable history."""
    out = {}
    for symbol, pair, _inc in UNIVERSE:
        closes = kraken_closes(pair)
        score = score_symbol(closes)
        if score is not None:
            out[symbol] = (score, closes[-1])
    return out


def targets_from_scores(scores, equity):
    """Rank ascending: bottom 4 long, top 4 short, middle flat.
    Returns (ranked_symbols, {symbol: target_notional_usd})."""
    ranked = sorted(scores, key=lambda s: scores[s][0])
    targets = {}
    for i, symbol in enumerate(ranked):
        if i < 4:
            targets[symbol] = LEG_WEIGHT * equity
        elif i >= len(ranked) - 4:
            targets[symbol] = -LEG_WEIGHT * equity
        else:
            targets[symbol] = 0.0
    return ranked, targets


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------

def default_state():
    return {
        "counter": 0,
        "last_rebalance": 0,
        "peak_equity": None,
        "day": None,
        "day_start_equity": None,
        "cooldown_until": 0,
        "cap_factor": {},
        "brake_day": None,
        "lock_day": None,
        "flattened_final": False,
    }


def load_state(path):
    state = default_state()
    try:
        saved = json.loads(Path(path).read_text())
        if isinstance(saved, dict):
            state.update(saved)
    except (OSError, json.JSONDecodeError):
        pass
    return state


def save_state(path, state):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    os.replace(tmp, path)  # atomic


# --------------------------------------------------------------------------
# Venue client
# --------------------------------------------------------------------------

class Venue:
    def __init__(self, base_url, api_key, commit8, state, state_path):
        self.base = base_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {api_key}"}
        self.commit8 = commit8
        self.state = state
        self.state_path = state_path

    def get(self, path):
        status, payload, raw = get_json_retry(self.base + path, self.headers)
        if status != 200:
            raise VenueError(f"GET {path} -> {status}: {raw[:200]}")
        return payload

    def account_snapshot(self):
        """{"equity", "net_market_value", "leverage"} from /v1/account.
        Exposure fields come from the crypto_perp block (None when the
        venue does not report them) and feed the false-empty guard.
        A missing/unparseable payload raises VenueError, never 0."""
        payload = self.get("/v1/account")
        if not isinstance(payload, dict):
            raise VenueError(
                f"unexpected account payload shape: {payload!r:.200}")
        candidates = [payload] + [payload.get(k)
                                  for k in ("account", "data")]
        equity = net_market_value = leverage = None
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            if equity is None:
                for key in ("equity", "total_equity",
                            "account_equity", "balance"):
                    if cand.get(key) is not None:
                        try:
                            equity = float(cand[key])
                        except (TypeError, ValueError) as exc:
                            raise VenueError(
                                f"non-numeric equity {cand[key]!r}") from exc
                        break
            perp = cand.get("crypto_perp")
            if isinstance(perp, dict):
                # net_market_value only from the crypto_perp block: a
                # top-level field of that name could mean total account
                # value and would false-trigger the guard when flat.
                if net_market_value is None and \
                        perp.get("net_market_value") is not None:
                    try:
                        net_market_value = float(perp["net_market_value"])
                    except (TypeError, ValueError):
                        pass
                if leverage is None and perp.get("leverage") is not None:
                    try:
                        leverage = float(perp["leverage"])
                    except (TypeError, ValueError):
                        pass
            if leverage is None and cand.get("leverage") is not None:
                try:
                    leverage = float(cand["leverage"])
                except (TypeError, ValueError):
                    pass
        if equity is None:
            raise VenueError(
                f"no equity field in account payload: {payload!r:.200}")
        return {"equity": equity,
                "net_market_value": net_market_value,
                "leverage": leverage}

    def account_equity(self):
        return self.account_snapshot()["equity"]

    def positions(self):
        """{symbol: (signed_qty, mark_price)} for nonzero positions.
        An empty book is returned only when the venue explicitly sends
        an empty items list; a None/unexpected payload raises
        VenueError so a truncated response can never read as flat."""
        payload = self.get("/v1/positions")
        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict):
            # Live venue returns {"as_of": ..., "items": [...]};
            # keep positions/data as fallbacks for other shapes.
            rows = None
            for key in ("items", "positions", "data"):
                if key in payload:
                    rows = payload[key]
                    break
            if not isinstance(rows, list):
                raise VenueError(
                    f"unexpected positions payload shape: {payload!r:.200}")
        else:
            raise VenueError(
                f"unexpected positions payload shape: {payload!r:.200}")
        out = {}
        for row in rows:
            try:
                symbol = row["symbol"]
                qty = float(row.get("qty", row.get("quantity", 0)))
                mark = float(row.get("mark_price") or row.get("mark") or 0)
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                raise VenueError(
                    f"unexpected position row shape: {row!r:.200}") from exc
            if qty != 0:
                out[symbol] = (qty, mark)
        return out

    def open_order_symbols(self):
        """Symbols with a resting open order, or None if unverifiable
        (in which case the caller must not place orders at all)."""
        try:
            payload = self.get("/v1/orders?status=open")
        except RateLimited:
            raise
        except VenueError:
            return None
        rows = payload
        if isinstance(payload, dict):
            # Live venue returns {"items": [...]} for orders too.
            rows = None
            for key in ("items", "orders", "data"):
                if key in payload:
                    rows = payload[key]
                    break
        if not isinstance(rows, list):
            # Unparseable/unexpected shape: unverifiable, not "no
            # open orders" (same false-empty trap as positions()).
            return None
        symbols = set()
        for row in rows:
            if isinstance(row, dict) and row.get("symbol"):
                symbols.add(row["symbol"])
        return symbols

    def poll_order(self, order_id, seconds=20):
        """Poll until a terminal status or timeout; return last status."""
        deadline = time.time() + seconds
        status = "unknown"
        while True:
            try:
                payload = self.get(f"/v1/orders/{order_id}")
            except (VenueError, RateLimited):
                # The order is already placed; a failed poll only means
                # its final status is unknown this tick, never a re-place.
                return status
            if isinstance(payload, dict):
                row = payload.get("order", payload)
                status = str(row.get("status", status)).lower()
            if status in ("filled", "rejected", "cancelled", "canceled", "expired"):
                return status
            if time.time() >= deadline:
                return status
            time.sleep(2)

    def place_delta(self, symbol, delta_qty, price, equity, open_symbols,
                    actions, fills, position_qty=0.0, full_close=False):
        """Place one market order for a signed qty delta, sliced to the
        per-order cap. Returns outcome string."""
        if symbol not in SYMBOLS:
            return "skipped-outside-universe"
        if open_symbols is None:
            actions.append(f"{symbol}:skip-open-orders-unverifiable")
            return "skipped-unverifiable"
        if symbol in open_symbols:
            actions.append(f"{symbol}:skip-open-order-exists")
            return "skipped-open"
        if price <= 0 or delta_qty == 0:
            return "skipped-no-price"

        cap_factor = float(self.state["cap_factor"].get(symbol, 1.0))
        cap_usd = SLICE_CAP * equity * cap_factor
        qty_abs = abs(delta_qty)
        sliced = qty_abs * price > cap_usd
        if sliced:
            qty_abs = cap_usd / price

        def outcome(name):
            # A sliced order only partly reaches its target; the
            # suffix tells the caller not to mark the rebalance done.
            return f"{name}-sliced" if sliced else name
        qty_dec = Decimal(str(qty_abs)).quantize(
            Decimal(INCREMENT[symbol]), rounding=ROUND_DOWN)
        if qty_dec <= 0:
            actions.append(f"{symbol}:skip-below-increment")
            return "skipped-increment"

        # Counter increments per attempt and is persisted BEFORE the POST
        # so a client_order_id is never reused, even across a crash.
        self.state["counter"] = int(self.state["counter"]) + 1
        n = self.state["counter"]
        save_state(self.state_path, self.state)

        body = {
            "client_order_id": f"mf1.{self.commit8}.{n}",
            "symbol": symbol,
            "asset_class": "crypto",
            "side": "buy" if delta_qty > 0 else "sell",
            "type": "market",
            "time_in_force": "gtc",
            "qty": format(qty_dec, "f"),
        }
        # position_effect only for an unsliced close to exactly zero.
        if (full_close and not sliced and position_qty != 0
                and abs(float(qty_dec) - abs(position_qty))
                < float(INCREMENT[symbol]) / 2):
            body["position_effect"] = "close"

        # POSTs are never blind-retried. A network error leaves the
        # outcome unknown: the counter is already burned, and the next
        # tick reconciles from positions / open orders instead.
        try:
            status, payload, raw = http_json(
                "POST", self.base + "/v1/orders", self.headers, body)
        except OSError as exc:
            actions.append(f"{symbol}:post-network-error-unknown:{exc}")
            return outcome("unknown")
        if status == 429:
            raise RateLimited(f"POST /v1/orders {symbol} -> 429")
        if status == 0:
            # Response lost mid-read: order may have filled. Unknown
            # outcome, no blind retry; next tick reconciles from
            # positions / open orders.
            actions.append(f"{symbol}:post-response-lost-unknown")
            return outcome("unknown")

        row = payload.get("order", payload) if isinstance(payload, dict) else {}
        order_status = str(row.get("status", "")).lower()
        reason = ""
        if isinstance(payload, dict):
            for key in ("reason", "message", "error", "detail"):
                if payload.get(key):
                    reason = str(payload[key])
                    break
        if not reason and status >= 400:
            reason = raw[:200]

        if status >= 400 or order_status == "rejected":
            actions.append(f"{symbol}:rejected:{reason[:120]}")
            low = reason.lower()
            if "cap" in low or "volume" in low:
                new_factor = max(0.25, cap_factor / 2)
                self.state["cap_factor"][symbol] = new_factor
                save_state(self.state_path, self.state)
                actions.append(f"{symbol}:cap_factor->{new_factor}")
            return outcome("rejected")

        order_id = row.get("id") or row.get("order_id")
        final = order_status or "accepted"
        if order_id and final not in ("filled", "rejected",
                                       "cancelled", "canceled", "expired"):
            final = self.poll_order(order_id)
        actions.append(
            f"{symbol}:{body['side']} {body['qty']} -> {final}")
        if final == "filled":
            fills.append(symbol)
            return outcome("filled")
        if final == "rejected":
            return outcome("rejected")
        if final == "unknown":
            # Poll never read a status: outcome unknown, so the
            # caller keeps the rebalance open for the next tick.
            return outcome("unknown")
        return outcome("accepted")


# --------------------------------------------------------------------------
# Tick logic
# --------------------------------------------------------------------------

def gross_weight(positions, equity):
    if equity <= 0:
        return 0.0
    return sum(abs(q * m) for q, m in positions.values()) / equity


def false_empty(positions, net_market_value, leverage):
    """True when positions read empty but the account still reports
    real crypto_perp exposure: the positions payload cannot be
    trusted, so the tick must place no orders at all."""
    if positions:
        return False
    if net_market_value is not None and abs(net_market_value) > 500:
        return True
    if leverage is not None and abs(leverage) > 0.05:
        return True
    return False


def rebalance_due(now_epoch, last_rebalance, positions, equity):
    """Due on the 12h schedule, when flat, or immediately when gross
    has drifted >0.35 from target (e.g. a stacked book at 2.744), so
    the next tick corrects exposure instead of waiting out the clock.
    Brake/lock/cooldown rails still run before this in live_tick."""
    if not positions:
        return True
    if now_epoch - float(last_rebalance or 0) >= REBALANCE_SECONDS:
        return True
    return abs(gross_weight(positions, equity) - GROSS_TARGET) \
        > GROSS_DEVIATION


def rebalance_complete(outcomes):
    """Only unsliced filled/accepted orders finish a rebalance. A
    sliced, unknown, rejected or skipped leg leaves last_rebalance
    untouched so the next tick continues the correction (the
    MIN_DELTA churn guard still filters small deltas)."""
    return all(o in ("filled", "accepted") for o in outcomes)


def flatten_all(venue, positions, equity, actions, fills):
    open_symbols = venue.open_order_symbols()
    for symbol, (qty, mark) in sorted(positions.items()):
        if symbol not in SYMBOLS:
            actions.append(f"{symbol}:left-untouched-outside-universe")
            continue
        if mark <= 0:
            actions.append(f"{symbol}:skip-flatten-no-mark")
            continue
        venue.place_delta(symbol, -qty, mark, equity, open_symbols,
                          actions, fills, position_qty=qty, full_close=True)


def status_line(equity, positions, actions, fills, note=""):
    gross = gross_weight(positions, equity)
    now = datetime.now(timezone.utc)
    print(json.dumps({
        "equity": round(equity, 2),
        "positions": len(positions),
        "gross_weight": round(gross, 4),
        "actions": actions,
        "fills": fills,
        "note": note,
        "hours_to_final_flatten": round(
            max(0.0, (FINAL_FLATTEN_AT - now).total_seconds() / 3600), 2),
        "ts": now.isoformat(),
    }), flush=True)


def dry_run():
    scores = fetch_scores()
    equity = 100000.0
    if len(scores) < MIN_SYMBOLS:
        print(json.dumps({"dry_run": True, "priced": sorted(scores),
                          "note": f"only {len(scores)} symbols priced, "
                                  f"need >={MIN_SYMBOLS}; would skip"}))
        return 0
    ranked, targets = targets_from_scores(scores, equity)
    print(f"dry-run ranking (ascending score = biggest loser first), "
          f"equity={equity:.0f}")
    for symbol in ranked:
        score, close = scores[symbol]
        print(f"  {symbol:24s} score={score:+.3f} close={close:g} "
              f"target=${targets[symbol]:+,.0f}")
    print(json.dumps({"dry_run": True, "ranked": ranked,
                      "targets": targets}))
    return 0


def live_tick():
    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip()
    if not api_key:
        print("CT_API_KEY is required for live ticks", file=sys.stderr)
        return 2
    if not commit8:
        print("RACE_COMMIT8 is required for live ticks", file=sys.stderr)
        return 2
    base_url = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
    state_path = os.environ.get(
        "BOT_STATE", str(Path(__file__).resolve().parent / "bot-state.json"))
    state = load_state(state_path)
    venue = Venue(base_url, api_key, commit8, state, state_path)

    now = datetime.now(timezone.utc)
    now_epoch = now.timestamp()
    today = now.date().isoformat()
    actions, fills = [], []

    equity, positions = 0.0, {}
    try:
        account = venue.account_snapshot()
        equity = account["equity"]
        positions = venue.positions()
    except RateLimited:
        status_line(equity, positions, actions, fills, note="rate-limited")
        return 0
    except VenueError:
        # Unreadable account/positions: no orders this tick, exit
        # cleanly; the next tick retries the fetch.
        status_line(equity, positions, actions, fills, note="venue-error")
        return 0

    # False-empty guard: positions claim flat but the account still
    # reports real exposure. Trust neither: place no orders (this
    # also keeps a truncated read from marking the final flatten).
    if false_empty(positions, account["net_market_value"],
                   account["leverage"]):
        status_line(equity, positions, actions, fills,
                    note="false-empty-guard")
        return 0

    # Anchors: UTC day start + peak.
    if state.get("day") != today:
        state["day"] = today
        state["day_start_equity"] = equity
    if state.get("peak_equity") is None:
        state["peak_equity"] = equity
    state["peak_equity"] = max(float(state["peak_equity"]), equity)
    save_state(state_path, state)

    try:
        # 1) Final flatten before the deadline reading; never re-enter.
        if now >= FINAL_FLATTEN_AT:
            if positions:
                flatten_all(venue, positions, equity, actions, fills)
                print("FINAL_FLATTEN", flush=True)
            state["flattened_final"] = True
            save_state(state_path, state)
            status_line(equity, positions, actions, fills, note="final")
            return 0

        # 2) Brake: -2% from peak.
        if positions and equity <= float(state["peak_equity"]) * (1 - BRAKE_DRAWDOWN):
            flatten_all(venue, positions, equity, actions, fills)
            state["cooldown_until"] = now_epoch + COOLDOWN_SECONDS
            state["peak_equity"] = equity
            if state.get("brake_day") != today:
                state["brake_day"] = today
                print("BRAKE", flush=True)
            save_state(state_path, state)
            status_line(equity, positions, actions, fills, note="brake")
            return 0

        # 3) Lock: +1.5% on the UTC day.
        day_start = float(state.get("day_start_equity") or equity)
        if positions and equity >= day_start * (1 + LOCK_GAIN):
            flatten_all(venue, positions, equity, actions, fills)
            state["cooldown_until"] = now_epoch + COOLDOWN_SECONDS
            state["day_start_equity"] = equity  # avoid re-lock loop
            if state.get("lock_day") != today:
                state["lock_day"] = today
                print("LOCK", flush=True)
            save_state(state_path, state)
            status_line(equity, positions, actions, fills, note="lock")
            return 0

        # 4) Cooldown.
        if now_epoch < float(state.get("cooldown_until") or 0):
            status_line(equity, positions, actions, fills, note="cooldown")
            return 0

        # Flat with no cooldown: re-anchor the peak so a stale high-water
        # mark cannot instantly brake a fresh book.
        if not positions:
            state["peak_equity"] = equity
            save_state(state_path, state)

        # 5) Rebalance when due: 12h schedule, flat, or gross drifted
        # >0.35 from the 1.6 target (correct a stacked book at once).
        if not rebalance_due(now_epoch, state.get("last_rebalance"),
                             positions, equity):
            status_line(equity, positions, actions, fills, note="hold")
            return 0

        scores = fetch_scores()
        if len(scores) < MIN_SYMBOLS:
            status_line(equity, positions, actions, fills,
                        note=f"skip-rebalance-only-{len(scores)}-priced")
            return 0

        ranked, targets = targets_from_scores(scores, equity)
        open_symbols = venue.open_order_symbols()
        outcomes = []
        for symbol in ranked:
            # Unpriced symbols never reach here: their positions are
            # left untouched by construction.
            _score, close = scores[symbol]
            pos_qty, _mark = positions.get(symbol, (0.0, 0.0))
            current_usd = pos_qty * close
            delta_usd = targets[symbol] - current_usd
            if targets[symbol] == 0.0 and pos_qty != 0:
                if abs(delta_usd) < MIN_CLOSE_USD:
                    continue
            elif abs(delta_usd) < MIN_DELTA_USD:
                continue
            outcomes.append(venue.place_delta(
                symbol, delta_usd / close, close, equity, open_symbols,
                actions, fills, position_qty=pos_qty,
                full_close=(targets[symbol] == 0.0)))

        # Advance the clock only when every leg reached its target
        # unsliced; sliced/unknown/rejected/skipped legs keep the
        # rebalance due so the next tick continues the correction.
        if rebalance_complete(outcomes):
            state["last_rebalance"] = now_epoch
            save_state(state_path, state)
        status_line(equity, positions, actions, fills, note="rebalance")
        return 0
    except RateLimited:
        save_state(state_path, state)
        status_line(equity, positions, actions, fills, note="rate-limited")
        return 0
    except VenueError:
        save_state(state_path, state)
        status_line(equity, positions, actions, fills, note="venue-error")
        return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="fetch Kraken prices, print ranking/targets "
                             "for $100k equity; no venue calls, no state")
    args = parser.parse_args()
    if args.dry_run:
        return dry_run()
    return live_tick()


if __name__ == "__main__":
    raise SystemExit(main())
