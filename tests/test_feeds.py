import json, pytest
from pm.feeds import (parse_coinbase, parse_binance, parse_gamma_market, parse_gamma_resolution,
                      parse_pm_ws, SchemaError, slug_for)

START = 1_800_000_300
GOOD = {"slug": slug_for("btc", START), "conditionId": "0xabc", "clobTokenIds": json.dumps(["111", "222"]),
        "outcomes": json.dumps(["Down", "Up"]), "endDate": "2027-01-15T08:05:00Z" if False else None,
        "feesEnabled": True, "feeSchedule": {"rate": 0.05, "exponent": 1, "takerOnly": True},
        "orderPriceMinTickSize": 0.01, "orderMinSize": 5, "secondsDelay": 0.15}


def test_coinbase_binance():
    e = parse_coinbase({"type": "ticker", "product_id": "BTC-USD", "best_bid": "100", "best_ask": "102", "price": "101.5"}, 5.0)
    assert e == {"k": "spot", "t": 5.0, "src": "cb", "asset": "btc", "px": 101.0}
    assert parse_coinbase({"type": "subscriptions"}, 1) is None
    assert parse_coinbase({"type": "ticker", "product_id": "DOGE-USD", "price": "1"}, 1) is None
    e = parse_binance({"stream": "ethusdt@bookTicker", "data": {"s": "ETHUSDT", "b": "3999", "a": "4001"}}, 2.0)
    assert e["asset"] == "eth" and e["px"] == 4000.0
    with pytest.raises(SchemaError):
        parse_binance({"data": {"s": "BTCUSDT"}}, 1)


def test_gamma_market_maps_by_label_not_index():
    m = parse_gamma_market(dict(GOOD), "btc", START)
    assert m.tokens == {"Down": "111", "Up": "222"}          # label order in the payload was Down, Up
    assert m.end == START + 300 and m.fee.rate == 0.05 and m.delay_ms == 150


def test_gamma_market_refuses_to_guess():
    bad = dict(GOOD); bad.pop("feeSchedule")
    with pytest.raises(SchemaError):
        parse_gamma_market(bad, "btc", START)
    bad = dict(GOOD); bad["outcomes"] = json.dumps(["Yes", "No"])
    with pytest.raises(SchemaError):
        parse_gamma_market(bad, "btc", START)
    bad = dict(GOOD); bad["endDate"] = "2030-01-01T00:00:00Z"
    with pytest.raises(SchemaError):
        parse_gamma_market(bad, "btc", START)
    nofee = dict(GOOD); nofee.pop("feeSchedule"); nofee["feesEnabled"] = False
    assert parse_gamma_market(nofee, "btc", START).fee.enabled is False


def test_gamma_resolution():
    o = {"closed": True, "outcomes": '["Up","Down"]', "outcomePrices": '["0","1"]'}
    assert parse_gamma_resolution(o) == "Down"
    assert parse_gamma_resolution({**o, "outcomePrices": '["0.55","0.45"]'}) is None
    assert parse_gamma_resolution({**o, "closed": False}) is None


def test_pm_ws_frames():
    book = {"event_type": "book", "asset_id": "222", "bids": [{"price": "0.48", "size": "10"}], "asks": [{"price": "0.52", "size": "7"}]}
    ev = parse_pm_ws(book, 9.0)
    assert ev == [{"k": "book", "t": 9.0, "token": "222", "bids": [[0.48, 10.0]], "asks": [[0.52, 7.0]]}]
    pc = {"event_type": "price_change", "price_changes": [{"asset_id": "222", "price": "0.52", "size": "0", "side": "SELL"},
                                                         {"asset_id": "111", "price": "0.47", "size": "3", "side": "BUY"}]}
    ev = parse_pm_ws([pc, {"event_type": "last_trade_price"}], 10.0)
    assert {e["token"] for e in ev} == {"222", "111"}
    with pytest.raises(SchemaError):
        parse_pm_ws({"event_type": "book", "asset_id": "1"}, 1.0)
