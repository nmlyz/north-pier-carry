"""North Pier Carry: diversified favorite-carry sleeve for binary contracts.

Strategy design (Monte Carlo over the live contract list, scored with the
manipulation-proof performance measure at gamma=10 over eight daily splits,
correlated cluster shocks, fair-price and favorite-bias scenarios):

* Buy liquid favorites only: ask between 0.90 and 0.997, spread at most
  0.012, 24h volume at least $25k, ending within 21 days. Near-certain
  contracts that resolve inside the holding window pay a steady carry as
  they converge to $1; the favorite-longshot bias is the expected edge.
* Position weights grow with sqrt(1 - ask) and shrink with time to expiry,
  capped at 3% of equity per contract and 11% per correlated cluster
  (same underlying story: Cuba, Iran/Israel, Bitcoin, leader exits, ...),
  with gross exposure capped at 45% of equity. No leverage: every contract
  is paid for in full in cash.
* Risk controls: a drawdown brake scales gross exposure to 55% past a 1.2%
  drawdown and to 30% past 2.5%; a position is sold if its mid price falls
  0.07 below entry or under 0.80 (the story broke), and sold into strength
  at a 0.997 bid (carry collected, capital recycled into the next favorite).
* Candidates are rebuilt every cycle from the live instrument list, so
  contracts that resolve are replaced by fresh favorites and the sleeve
  keeps earning after each expiry wave. Pending orders are netted out of
  every delta so a slow fill never causes a duplicate order.

Orders are market orders, asset_class=prediction, time_in_force=gtc, tagged
client_order_id="mf1.<commit8>.<n>" with a persisted counter. Prices come
from Polymarket's public gamma/CLOB APIs; predicted.gg serves no quotes.

Environment:
  CT_API_KEY   predicted.gg agent key (required, never committed)
  RACE_COMMIT8 first 8 hex chars of the submitted commit (required)
  BOT_STATE    state file path (default ./north-pier-state.json)
  BOT_LOG      log file path (default ./north-pier-bot.log)
  BOT_DRY      "1" to compute targets and log orders without sending

Usage:
  python3 bot.py --selftest   deterministic offline checks
  python3 bot.py              run live through the race window
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API = "https://api.predicted.gg"
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
USER_AGENT = "north-pier-carry"

GROSS_CAP = 0.45
PER_CAP = 0.03
CLUSTER_CAP = 0.11
ASK_MIN, ASK_MAX = 0.90, 0.997
MAX_SPREAD = 0.012
MIN_VOLUME = 25_000.0
MAX_DAYS = 21.0
MIN_DAYS = 0.3
STOP_DROP = 0.07
STOP_FLOOR = 0.80
TAKE_BID = 0.997
BUY_HYSTERESIS = 0.004      # fraction of equity
SELL_HYSTERESIS = 0.010
MIN_ORDER_USD = 200.0
CYCLE_SEC = 600
STOP_BUYING = datetime(2027, 1, 2, 20, 0, tzinfo=timezone.utc)
FINAL_STOP = datetime(2027, 1, 3, 1, 0, tzinfo=timezone.utc)

CLUSTERS = (
    ("cuba", r"CUBA|DIAZ|CANEL|MADURO|VENEZUELA"),
    ("iran", r"IRAN|ISRAEL|HOUTHI|HORMUZ"),
    ("btc", r"BITCOIN|SATOSHI"),
    ("leader", r"PUTIN|TRUMP_OUT|XI_JINPING|HEGSETH|JENSEN|CLARITY|AI_CHIP|VARIATIONAL|JESUS"),
    ("ai", r"AI_MODEL|GOOGLE_HAVE|OPENAI_HAVE"),
    ("uspol", r"2028|MCENTEE|BUTTIGIEG|NEWSOM|YANG"),
    ("france", r"FRENCH|MELENCHON|BARDELLA|PHILIPPE|VILLEPIN|LISNARD"),
    ("fed", r"FED_"),
)


def cluster_of(symbol: str) -> str:
    for name, pattern in CLUSTERS:
        if re.search(pattern, symbol):
            return name
    return "other:" + symbol


def log(msg: str) -> None:
    line = f"[{datetime.now(timezone.utc).isoformat()}] {msg}"
    print(line, flush=True)
    path = os.environ.get("BOT_LOG", "./north-pier-bot.log")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def http_json(url: str, key: str | None = None, payload=None, retries: int = 4):
    last = None
    for attempt in range(retries):
        try:
            data = None if payload is None else json.dumps(payload).encode()
            req = urllib.request.Request(
                url,
                data=data,
                method="GET" if payload is None else "POST",
                headers={
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip",
                    "Content-Type": "application/json",
                    "User-Agent": USER_AGENT,
                    **({"Authorization": f"Bearer {key}"} if key else {}),
                },
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode())
        except urllib.error.HTTPError:
            raise
        except Exception as exc:  # flaky reads: retry, never retry an order POST blindly
            last = exc
            if payload is not None and key:
                raise
            time.sleep(1.5 * (attempt + 1))
    raise last  # type: ignore[misc]


def contract_symbol(slug: str, side: str, token: str) -> str:
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode()).hexdigest()[:8].upper()
        name = f"{name[: room - 9].rstrip('_')}_{digest}"
    return name + suffix


def fetch_instruments(key: str) -> set[str]:
    symbols: set[str] = set()
    cursor = ""
    while True:
        path = f"{API}/v1/instruments?asset_class=prediction&resolution_status=open&limit=50"
        if cursor:
            path += f"&cursor={cursor}"
        page = http_json(path, key)
        for item in page.get("items", []):
            if item.get("tradable") and not item.get("close_only"):
                symbols.add(item["symbol"])
        if not page.get("has_more"):
            return symbols
        cursor = page.get("next_cursor") or ""
        if not cursor:
            return symbols


def fetch_markets() -> list[dict]:
    markets: list[dict] = []
    for offset in range(0, 1000, 100):
        page = http_json(
            f"{GAMMA}/markets?active=true&closed=false"
            f"&order=volume24hr&ascending=false&limit=100&offset={offset}"
        )
        markets.extend(page)
        if len(page) < 100:
            break
    return markets


def fetch_books(tokens: list[str]) -> dict[str, tuple[float, float]]:
    books: dict[str, tuple[float, float]] = {}
    for i in range(0, len(tokens), 200):
        chunk = tokens[i : i + 200]
        for doc in http_json(f"{CLOB}/books", payload=[{"token_id": t} for t in chunk]):
            bids = [float(x["price"]) for x in doc.get("bids") or []]
            asks = [float(x["price"]) for x in doc.get("asks") or []]
            if bids and asks:
                books[doc["asset_id"]] = (max(bids), min(asks))
    return books


def brake_scale(equity: float, peak: float) -> float:
    if peak <= 0:
        return 1.0
    dd = 1.0 - equity / peak
    if dd < 0.012:
        return 1.0
    if dd < 0.025:
        return 0.55
    return 0.30


def target_weights(cands: list[dict], gross: float) -> dict[str, float]:
    """Weights prop. to sqrt(1-ask)/(days+2)^0.25, capped per contract/cluster."""
    w = {
        c["symbol"]: math.sqrt(max(1.0 - c["ask"], 0.001)) / (c["days"] + 2.0) ** 0.25
        for c in cands
    }
    by_symbol = {c["symbol"]: c for c in cands}
    for _ in range(60):
        total = sum(w.values())
        if total <= 0:
            break
        w = {k: v / total * gross for k, v in w.items()}
        changed = False
        for k in list(w):
            if w[k] > PER_CAP:
                w[k] = PER_CAP
                changed = True
        cluster_tot: dict[str, float] = {}
        for k, v in w.items():
            cl = cluster_of(k)
            cluster_tot[cl] = cluster_tot.get(cl, 0.0) + v
        for k in list(w):
            cl = cluster_of(k)
            if cluster_tot[cl] > CLUSTER_CAP:
                w[k] *= CLUSTER_CAP / cluster_tot[cl]
                changed = True
        if not changed:
            break
    return {k: v for k, v in w.items() if k in by_symbol and v > 0.0005}


def build_candidates(key: str, state: dict) -> tuple[list[dict], dict[str, tuple[float, float]]]:
    """Live favorite candidates plus best bid/ask for every contract we can price."""
    instruments = fetch_instruments(key)
    now = datetime.now(timezone.utc)
    contracts: dict[str, dict] = {}
    for market in fetch_markets():
        tokens = market.get("clobTokenIds") or []
        if isinstance(tokens, str):
            tokens = json.loads(tokens)
        if len(tokens) != 2 or not market.get("slug"):
            continue
        try:
            days = (
                datetime.fromisoformat(str(market["endDate"]).replace("Z", "+00:00")) - now
            ).total_seconds() / 86400.0
        except Exception:
            days = 999.0
        for side, token in zip(("YES", "NO"), tokens):
            symbol = contract_symbol(market["slug"], side, token)
            if symbol in instruments:
                contracts[symbol] = {
                    "symbol": symbol,
                    "token": token,
                    "slug": market["slug"],
                    "volume": float(market.get("volume24hr") or 0.0),
                    "days": days,
                }
    state.setdefault("tokens", {}).update({s: c["token"] for s, c in contracts.items()})
    books_by_token = fetch_books([c["token"] for c in contracts.values()])
    books: dict[str, tuple[float, float]] = {}
    cands: list[dict] = []
    seen_slugs: set[str] = set()
    for c in sorted(contracts.values(), key=lambda x: -x["volume"]):
        book = books_by_token.get(c["token"])
        if not book:
            continue
        bid, ask = book
        books[c["symbol"]] = book
        if c["slug"] in seen_slugs:
            continue
        if (
            ASK_MIN <= ask <= ASK_MAX
            and ask - bid <= MAX_SPREAD
            and c["volume"] >= MIN_VOLUME
            and MIN_DAYS <= c["days"] <= MAX_DAYS
        ):
            seen_slugs.add(c["slug"])
            cands.append({**c, "bid": bid, "ask": ask, "mid": (bid + ask) / 2.0})
    return cands, books


def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"seq": int(time.time()), "peak_equity": 0.0, "orders": 0, "entries": {}, "tokens": {}}


def save_state(path: str, state: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


def send_order(key: str, commit8: str, state: dict, order: dict, desc: str, dry: bool) -> bool:
    state["seq"] = int(state.get("seq", 0)) + 1
    client_id = f"mf1.{commit8}.{state['seq']}"
    order = {"client_order_id": client_id, **order}
    if dry:
        log(f"dry {desc} id={client_id}")
        return True
    try:
        accepted = http_json(f"{API}/v1/orders", key, order)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")[:200]
        log(f"order failed {desc} id={client_id} http={exc.code} {body}")
        return False
    except Exception as exc:
        log(f"order outcome unknown {desc} id={client_id}: {exc}")
        return False
    state["orders"] = state.get("orders", 0) + 1
    status = (accepted.get("order") or {}).get("status", "accepted")
    filled = (accepted.get("order") or {}).get("filled_qty", "?")
    log(f"{desc} id={client_id} status={status} filled_qty={filled}")
    return True


def cycle(key: str, commit8: str, state: dict, state_path: str, dry: bool) -> None:
    account = http_json(f"{API}/v1/account", key)
    equity = float(account["equity"])
    state["peak_equity"] = max(float(state.get("peak_equity", 0.0)), equity)

    positions: dict[str, dict] = {}
    for item in http_json(f"{API}/v1/positions", key).get("items", []):
        qty = float(item.get("qty") or 0.0)
        if qty > 0:
            positions[item["symbol"]] = {
                "qty": qty,
                "qty_text": str(item.get("qty")),
                "value": float(item.get("market_value") or 0.0),
                "mark": float(item["mark_price"]) if item.get("mark_price") else None,
            }

    pending: dict[str, float] = {}
    try:
        for order in http_json(f"{API}/v1/orders?limit=100", key).get("items", []):
            if order.get("status") in ("filled", "cancelled", "expired", "rejected"):
                continue
            sym = order.get("symbol", "")
            if sym == "BTC-USD":
                continue
            if order.get("notional"):
                amount = float(order["notional"])
            elif order.get("qty") and positions.get(sym, {}).get("mark"):
                amount = float(order["qty"]) * positions[sym]["mark"]
            else:
                continue
            pending[sym] = pending.get(sym, 0.0) + (-amount if order.get("side") == "sell" else amount)
    except Exception as exc:
        log(f"pending orders unavailable: {exc}")

    cands, books = build_candidates(key, state)
    gross = GROSS_CAP * brake_scale(equity, state["peak_equity"])
    targets = target_weights(cands, gross)
    cand_by_symbol = {c["symbol"]: c for c in cands}
    entries: dict = state.setdefault("entries", {})
    dd = 1.0 - equity / state["peak_equity"] if state["peak_equity"] else 0.0
    held_value = sum(p["value"] for p in positions.values())
    log(
        f"equity={equity:.2f} dd={dd:.2%} gross_target={gross:.3f} held={held_value / equity:.3f} "
        f"positions={len(positions)} candidates={len(cands)} pending={len(pending)}"
    )

    # Exits first: broken story, collected carry, or expiry with a soft price.
    for sym, pos in list(positions.items()):
        book = books.get(sym)
        if not book:
            continue
        bid, ask = book
        mid = (bid + ask) / 2.0
        entry = entries.get(sym, {}).get("mid")
        days = cand_by_symbol.get(sym, {}).get("days")
        reason = None
        if mid < STOP_FLOOR or (entry and mid <= entry - STOP_DROP):
            reason = f"stop mid={mid:.3f} entry={entry}"
        elif bid >= TAKE_BID:
            reason = f"take bid={bid:.3f}"
        elif days is not None and days < 0.2 and mid < 0.95:
            reason = f"expiry-soft mid={mid:.3f}"
        if reason:
            ok = send_order(
                key, commit8, state,
                {"symbol": sym, "asset_class": "prediction", "side": "sell",
                 "type": "market", "qty": pos["qty_text"], "time_in_force": "gtc"},
                f"sell {pos['qty_text']} {sym} ({reason})", dry,
            )
            if ok:
                entries.pop(sym, None)
                positions.pop(sym, None)
            time.sleep(0.4)

    # Trim positions that grew past target (price appreciation or brake cut).
    for sym, pos in list(positions.items()):
        target_value = targets.get(sym, 0.0) * equity
        excess = pos["value"] + pending.get(sym, 0.0) - target_value
        if sym in targets and excess > max(SELL_HYSTERESIS * equity, MIN_ORDER_USD) and pos["mark"]:
            sell_qty = min(pos["qty"], excess / pos["mark"])
            qty_text = f"{math.floor(sell_qty * 100) / 100:.2f}"
            if float(qty_text) >= 5:
                send_order(
                    key, commit8, state,
                    {"symbol": sym, "asset_class": "prediction", "side": "sell",
                     "type": "market", "qty": qty_text, "time_in_force": "gtc"},
                    f"trim {qty_text} {sym}", dry,
                )
                time.sleep(0.4)

    if datetime.now(timezone.utc) >= STOP_BUYING:
        log("past stop-buying time; holding only")
        save_state(state_path, state)
        return

    # Buys toward target weights, largest gap first.
    gaps = []
    for sym, weight in targets.items():
        held = positions.get(sym, {}).get("value", 0.0) + pending.get(sym, 0.0)
        gaps.append((weight * equity - held, sym))
    for delta, sym in sorted(gaps, reverse=True):
        if delta < max(BUY_HYSTERESIS * equity, MIN_ORDER_USD):
            continue
        cand = cand_by_symbol[sym]
        ok = send_order(
            key, commit8, state,
            {"symbol": sym, "asset_class": "prediction", "side": "buy",
             "type": "market", "notional": f"{delta:.2f}", "time_in_force": "gtc"},
            f"buy ${delta:.0f} {sym} ask={cand['ask']:.3f} days={cand['days']:.1f}", dry,
        )
        if ok and sym not in entries:
            entries[sym] = {"mid": cand["mid"], "ts": datetime.now(timezone.utc).isoformat()}
        time.sleep(0.4)
    save_state(state_path, state)


def selftest() -> int:
    assert cluster_of("WILL_THE_US_INVADE_CUBA_IN_2026_NO.POLYMARKET") == "cuba"
    assert cluster_of("WILL_BITCOIN_DIP_TO_40000_NO.POLYMARKET") == "btc"
    assert cluster_of("SOME_SPORTS_MARKET_YES.POLYMARKET").startswith("other:")
    assert brake_scale(100_000, 100_000) == 1.0
    assert brake_scale(98_500, 100_000) == 0.55
    assert brake_scale(97_000, 100_000) == 0.30
    cands = [
        {"symbol": f"CUBA_MARKET_{i}_NO.POLYMARKET", "ask": 0.95, "days": 5.0} for i in range(6)
    ] + [
        {"symbol": f"OTHER_MARKET_{i}_YES.POLYMARKET", "ask": 0.93, "days": 9.0} for i in range(10)
    ]
    w1 = target_weights(cands, GROSS_CAP)
    w2 = target_weights(cands, GROSS_CAP)
    assert w1 == w2, "deterministic"
    assert all(v <= PER_CAP + 1e-9 for v in w1.values()), "per-contract cap"
    cuba = sum(v for k, v in w1.items() if cluster_of(k) == "cuba")
    assert cuba <= CLUSTER_CAP + 1e-9, "cluster cap"
    assert sum(w1.values()) <= GROSS_CAP + 1e-9, "gross cap"
    assert contract_symbol("will-bitcoin-dip", "NO", "123").endswith("_NO.POLYMARKET")
    print(f"selftest ok: clusters, brake, caps (gross={sum(w1.values()):.3f}, n={len(w1)}), naming, determinism")
    return 0


def main() -> int:
    if "--selftest" in sys.argv:
        return selftest()
    key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not key:
        print("CT_API_KEY is required", file=sys.stderr)
        return 2
    if len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8):
        print("RACE_COMMIT8 must be 8 hex chars", file=sys.stderr)
        return 2
    state_path = os.environ.get("BOT_STATE", "./north-pier-state.json")
    dry = os.environ.get("BOT_DRY", "") == "1"
    state = load_state(state_path)
    log(f"start dry={dry} commit8={commit8} seq={state.get('seq', 0)}")
    while datetime.now(timezone.utc) < FINAL_STOP:
        try:
            cycle(key, commit8, state, state_path, dry)
        except Exception as exc:
            log(f"cycle error: {type(exc).__name__}: {exc}")
        if os.environ.get("ONCE", "") == "1":
            break
        time.sleep(CYCLE_SEC)
    log("race window closed; stopping")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
