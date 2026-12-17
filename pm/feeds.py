"""Network feeds: Coinbase + Binance spot proxies, Polymarket Gamma discovery/resolution, CLOB market WS.

!! Parsers follow the public docs as read during development. NONE of this has been run against the
!! real services from the build sandbox (network allowlist). Parsers fail LOUDLY (SchemaError) instead
!! of guessing, and every parser has a unit test on a documented-format frame. Validate with
!! `python -m pm discover` and a short `pm record` run before trusting any of it."""
from __future__ import annotations
import asyncio, json, logging, time
import datetime as dt
from .types import FeeSchedule, Market

log = logging.getLogger("pm.feeds")
WINDOW = 300


class SchemaError(ValueError):
    pass


def _jl(x):
    return json.loads(x) if isinstance(x, str) else x


# ------------------------------------------------------------------ spot proxies
CB_PRODUCTS = {"BTC-USD": "btc", "ETH-USD": "eth"}
BN_SYMBOLS = {"BTCUSDT": "btc", "ETHUSDT": "eth"}


def parse_coinbase(msg, t):
    if msg.get("type") != "ticker":
        return None
    asset = CB_PRODUCTS.get(msg.get("product_id"))
    if not asset:
        return None
    try:
        bid, ask = float(msg["best_bid"]), float(msg["best_ask"])
        px = 0.5 * (bid + ask)
    except (KeyError, TypeError, ValueError):
        try:
            px = float(msg["price"])
        except (KeyError, TypeError, ValueError):
            raise SchemaError(f"coinbase ticker without price: {msg}")
    return {"k": "spot", "t": t, "src": "cb", "asset": asset, "px": px}


def parse_binance(msg, t):
    d = msg.get("data", msg)
    asset = BN_SYMBOLS.get(d.get("s"))
    if not asset:
        return None
    try:
        px = 0.5 * (float(d["b"]) + float(d["a"]))
    except (KeyError, TypeError, ValueError):
        raise SchemaError(f"binance bookTicker missing b/a: {msg}")
    return {"k": "spot", "t": t, "src": "bn", "asset": asset, "px": px}


# ------------------------------------------------------------------ gamma
def slug_for(asset, start):
    return f"{asset}-updown-5m-{int(start)}"


def parse_gamma_market(o, asset, start):
    """Strict. Needs per-market fee info; will not fall back to a hard-coded rate."""
    miss = [k for k in ("slug", "conditionId", "clobTokenIds", "outcomes") if k not in o]
    if miss:
        raise SchemaError(f"gamma market missing {miss}")
    toks, outs = _jl(o["clobTokenIds"]), [str(x) for x in _jl(o["outcomes"])]
    if len(toks) != 2 or sorted(outs) != ["Down", "Up"]:
        raise SchemaError(f"unexpected outcomes {outs} / tokens {toks}")
    tokens = dict(zip(outs, [str(x) for x in toks]))        # map by LABEL, never by index
    end = start + WINDOW
    if o.get("endDate"):
        e = dt.datetime.fromisoformat(str(o["endDate"]).replace("Z", "+00:00")).timestamp()
        if abs(e - end) > 2:
            raise SchemaError(f"endDate {o['endDate']} != slug epoch + 300 (slug semantics changed?)")
    fe = o.get("feesEnabled")
    fs = o.get("feeSchedule")
    if fe is False:
        fee = FeeSchedule(0.0, 1.0, True, False)
    elif isinstance(fs, dict) and "rate" in fs:
        fee = FeeSchedule(float(fs["rate"]), float(fs.get("exponent", 1.0)), bool(fs.get("takerOnly", True)), True)
    else:
        raise SchemaError("fees enabled/unknown but no feeSchedule on the market object; refusing to guess")
    return Market(o["slug"], asset, float(start), float(end), o["conditionId"], tokens, fee,
                  float(o.get("orderPriceMinTickSize", 0.01)), float(o.get("orderMinSize", 5)),
                  int(o.get("secondsDelay", 0) * (1000 if float(o.get("secondsDelay", 0)) < 10 else 1)))


def parse_gamma_resolution(o):
    """'Up'/'Down' once settled, else None."""
    if not o.get("closed"):
        return None
    outs, prices = [str(x) for x in _jl(o.get("outcomes", "[]"))], [float(x) for x in _jl(o.get("outcomePrices", "[]"))]
    if len(outs) != 2 or len(prices) != 2:
        return None
    hi = max(range(2), key=lambda i: prices[i])
    return outs[hi] if prices[hi] >= 0.99 and min(prices) <= 0.01 else None


# ------------------------------------------------------------------ CLOB market websocket
def parse_pm_ws(msg, t):
    out = []
    for m in (msg if isinstance(msg, list) else [msg]):
        et = m.get("event_type")
        if et == "book":
            try:
                out.append({"k": "book", "t": t, "token": str(m["asset_id"]),
                            "bids": [[float(x["price"]), float(x["size"])] for x in m["bids"]],
                            "asks": [[float(x["price"]), float(x["size"])] for x in m["asks"]]})
            except (KeyError, TypeError, ValueError) as e:
                raise SchemaError(f"book frame: {e}: {str(m)[:200]}")
        elif et == "price_change":
            by = {}
            for c in m.get("price_changes", []):
                try:
                    by.setdefault(str(c["asset_id"]), []).append([c["side"], float(c["price"]), float(c["size"])])
                except (KeyError, TypeError, ValueError) as e:
                    raise SchemaError(f"price_change frame: {e}: {str(c)[:200]}")
            for tok, ch in by.items():
                out.append({"k": "pc", "t": t, "token": tok, "changes": ch})
    return out


# ------------------------------------------------------------------ runners (untested vs real services)
async def run_coinbase(q):
    import websockets
    while True:
        try:
            async with websockets.connect("wss://ws-feed.exchange.coinbase.com", ping_interval=20) as ws:
                await ws.send(json.dumps({"type": "subscribe", "product_ids": list(CB_PRODUCTS), "channels": ["ticker"]}))
                async for raw in ws:
                    ev = parse_coinbase(json.loads(raw), time.time())
                    if ev:
                        q.put_nowait(ev)
        except Exception as e:                      # noqa: BLE001 - reconnect on anything
            log.warning("coinbase feed: %r; reconnecting", e)
            await asyncio.sleep(2)


async def run_binance(q):
    import websockets
    url = "wss://stream.binance.com:9443/stream?streams=" + "/".join(s.lower() + "@bookTicker" for s in BN_SYMBOLS)
    while True:
        try:
            async with websockets.connect(url, ping_interval=20) as ws:
                async for raw in ws:
                    ev = parse_binance(json.loads(raw), time.time())
                    if ev:
                        q.put_nowait(ev)
        except Exception as e:                      # noqa: BLE001
            log.warning("binance feed: %r; reconnecting", e)
            await asyncio.sleep(2)


async def run_discovery(q, gamma_url, assets, token_set, lookahead=2):
    """Emit market events for the current and next windows; poll resolutions after close."""
    import aiohttp
    seen, watch = set(), {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
        while True:
            now = time.time()
            base = int(now // WINDOW) * WINDOW
            for a in assets:
                for i in range(0, lookahead + 1):
                    start = base + i * WINDOW
                    slug = slug_for(a, start)
                    if slug in seen:
                        continue
                    try:
                        async with s.get(f"{gamma_url}/markets/slug/{slug}") as r:
                            if r.status != 200:
                                continue
                            m = parse_gamma_market(await r.json(), a, start)
                    except SchemaError as e:
                        log.error("SCHEMA %s: %s", slug, e)
                        seen.add(slug)
                        continue
                    except Exception as e:           # noqa: BLE001
                        log.warning("gamma %s: %r", slug, e)
                        continue
                    seen.add(slug)
                    token_set.update(m.tokens.values())
                    watch[slug] = m
                    q.put_nowait(m.to_event(time.time()))
            for slug, m in list(watch.items()):
                if now > m.end + 5:
                    try:
                        async with s.get(f"{gamma_url}/markets/slug/{slug}") as r:
                            out = parse_gamma_resolution(await r.json()) if r.status == 200 else None
                    except Exception:                # noqa: BLE001
                        out = None
                    if out:
                        q.put_nowait({"k": "resolved", "t": time.time(), "slug": slug, "outcome": out})
                        watch.pop(slug)
                        token_set.difference_update(m.tokens.values())
                    elif now > m.end + 3600:
                        watch.pop(slug)
            await asyncio.sleep(5)


async def run_pm_ws(q, token_set, url="wss://ws-subscriptions-clob.polymarket.com/ws/market"):
    """Reconnects with the full token set whenever it changes (avoids guessing dynamic-subscribe syntax)."""
    import websockets
    while True:
        toks = set(token_set)
        if not toks:
            await asyncio.sleep(1)
            continue
        try:
            async with websockets.connect(url, ping_interval=None) as ws:
                await ws.send(json.dumps({"assets_ids": sorted(toks), "type": "market"}))
                last_ping = time.time()
                while set(token_set) == toks:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                    except asyncio.TimeoutError:
                        raw = None
                    if time.time() - last_ping > 9:
                        await ws.send("PING"); last_ping = time.time()
                    if not raw or raw == "PONG":
                        continue
                    for ev in parse_pm_ws(json.loads(raw), time.time()):
                        q.put_nowait(ev)
        except SchemaError as e:
            log.error("SCHEMA ws: %s", e)
            await asyncio.sleep(1)
        except Exception as e:                       # noqa: BLE001
            log.warning("pm ws: %r; reconnecting", e)
            await asyncio.sleep(2)
