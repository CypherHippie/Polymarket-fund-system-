import asyncio, gzip, json, os, tomllib
from pm.book import Book
from pm.engine import AssetState, Engine
from pm.exchange import SimExchange
from pm.feeds import Throttle, decode_ws, parse_pm_ws
from pm.recorder import DayWriter, iter_events, compress_dir, stats

CFG = tomllib.load(open(os.path.join(os.path.dirname(__file__), "..", "config", "fund.toml"), "rb"))
T0 = 1_800_000_000.0


def test_throttle_one_per_key_per_gap():
    th = Throttle(250)
    ts = [T0 + i * 0.05 for i in range(100)]                       # 20 Hz for 5 s
    kept = [t for t in ts if th.ok(("btc", "bn"), t)]
    assert 19 <= len(kept) <= 21 and all(b - a >= 0.25 - 1e-9 for a, b in zip(kept, kept[1:]))
    assert th.ok(("eth", "bn"), T0) and th.ok(("btc", "cb"), T0)    # independent keys


def test_gzip_roundtrip_append_and_mixed_read(tmp_path):
    d = str(tmp_path)
    evs = [{"k": "spot", "t": T0 + i, "src": "cb", "asset": "btc", "px": 1.0 + i} for i in range(10)]
    w = DayWriter(d, compress=True)
    for e in evs[:5]: w.write(e)
    w.close()
    w = DayWriter(d, compress=True)                                 # restarted recorder appends a 2nd gzip member
    for e in evs[5:]: w.write(e)
    w.close()
    assert list(iter_events(d)) == evs
    assert os.path.exists(os.path.join(d, "events-2027-01-15.jsonl.gz"))
    # legacy plain file for the NEXT day + a plain file for the same day are both readable, in time order
    w = DayWriter(d, compress=False)
    nxt = {"k": "spot", "t": T0 + 86400, "src": "cb", "asset": "btc", "px": 9.0}
    w.write(nxt); w.close()
    assert list(iter_events(d)) == evs + [nxt]


def test_compress_dir_verifies_and_is_rerunnable(tmp_path):
    d = str(tmp_path)
    w = DayWriter(d)
    for i in range(200):
        w.write({"k": "spot", "t": T0 + i, "src": "bn", "asset": "eth", "px": 4000.0 + i})
    w.close()
    plain = list(iter_events(d))
    res = compress_dir(d)
    assert res and res[0][1] == 200 and res[0][3] < res[0][2]
    assert not [f for f in os.listdir(d) if f.endswith(".jsonl") or f.endswith(".tmp")]
    assert list(iter_events(d)) == plain
    assert compress_dir(d) == []                                    # nothing left to do
    c, size = stats(d)
    assert c[("spot", "bn")] == 200 and size > 0


def test_book_trim_bounds_depth_and_keeps_touch():
    b = Book()
    b.snapshot([(0.50 - 0.01 * i, 10) for i in range(40)], [(0.52 + 0.01 * i, 10) for i in range(40)], 1.0)
    b.trim(0.10)
    assert b.best_bid == 0.50 and b.best_ask == 0.52
    assert min(b.bids) >= 0.40 - 1e-9 and max(b.asks) <= 0.62 + 1e-9 and len(b.bids) == 11 and len(b.asks) == 11
    b2 = Book(); b2.trim(0.1); assert b2.best_ask is None          # empty book is fine


def test_source_dropout_does_not_move_the_aggregate():
    """Binance sits 25 USD under Coinbase. When Coinbase goes stale the aggregate must stay on one level."""
    mc = CFG["model"]
    a = AssetState(mc)
    t = T0
    for _ in range(200):                                            # both sources alive: learn the offset
        t += 0.25
        a.update(t, "cb", 100000.0, 3.0)
        a.update(t, "bn", 99975.0, 3.0)
    before = a.hp[-1]
    for _ in range(40):                                             # coinbase silent for 10 s
        t += 0.25
        a.update(t, "bn", 99975.0, 3.0)
    assert a.nsrc == 1
    assert abs(a.hp[-1] - before) < 0.5, (before, a.hp[-1])         # naive averaging would jump ~12.5
    # a naive mean would have moved by half the basis; check the learned offset is the basis
    assert abs(a.off["bn"] - 25.0) < 1e-6


def test_engine_thins_legacy_spot_and_is_idempotent_on_throttled_data(tmp_path):
    def run(events, name):
        async def go():
            eng = Engine(CFG, SimExchange(500, 150), str(tmp_path / name))
            for e in events:
                await eng.on_event(e)
            return len(eng.assets["btc"].ht)
        return asyncio.run(go())
    raw = [{"k": "spot", "t": T0 + i * 0.05, "src": "cb", "asset": "btc", "px": 100000.0 + (i % 7)} for i in range(400)]
    thin = run(raw, "a")
    assert 70 <= thin <= 85                                         # 20 s of 20 Hz -> ~4 Hz
    th = Throttle(250)
    pre = [e for e in raw if th.ok(("btc", "cb"), e["t"])]
    assert run(pre, "b") == len(pre)                                # already-throttled data loses nothing in the engine


def test_ws_pruning_and_decoding():
    book = {"event_type": "book", "asset_id": "T", "bids": [{"price": str(0.5 - 0.01 * i), "size": "5"} for i in range(30)],
            "asks": [{"price": str(0.52 + 0.01 * i), "size": "5"} for i in range(30)]}
    (ev,) = parse_pm_ws(book, 1.0, span=0.10)
    assert len(ev["bids"]) == 11 and len(ev["asks"]) == 11
    (full,) = parse_pm_ws(book, 1.0)
    assert len(full["bids"]) == 30
    pc = {"event_type": "price_change", "price_changes": [
        {"asset_id": "T", "price": "0.20", "size": "9", "side": "BUY", "best_bid": "0.50", "best_ask": "0.52"},
        {"asset_id": "T", "price": "0.51", "size": "9", "side": "BUY", "best_bid": "0.50", "best_ask": "0.52"},
        {"asset_id": "T", "price": "0.90", "size": "9", "side": "SELL", "best_bid": "0.50", "best_ask": "0.52"},
        {"asset_id": "T", "price": "0.53", "size": "9", "side": "SELL"}]}
    (e2,) = parse_pm_ws(pc, 2.0, span=0.10)
    assert [c[1] for c in e2["changes"]] == [0.51, 0.53]            # far ones dropped, one without best_* kept
    assert decode_ws("PONG") is None and decode_ws("") is None and decode_ws(None) is None
    assert decode_ws("INVALID OPERATION") == ("text", "INVALID OPERATION")
    assert decode_ws("{broken") == ("text", "{broken")
    assert decode_ws(b'[{"a":1}]') == ("json", [{"a": 1}])
    assert parse_pm_ws([], 1.0) == [] and parse_pm_ws(["x"], 1.0) == []
