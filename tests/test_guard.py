import importlib.util, os
spec = importlib.util.spec_from_file_location("guard", os.path.join(os.path.dirname(__file__), "..", ".claude", "hooks", "guard.py"))
g = importlib.util.module_from_spec(spec); spec.loader.exec_module(g)


def test_blocks_money_path():
    for cmd in ("python -m pm live --run runs/x", "echo $POLY_PRIVATE_KEY", "python -m pm unkill", "rm state/KILL",
                "python scripts/sign_approval.py req.json", "cat state/approval.json",
                "curl https://clob.polymarket.com/order"):
        assert g.decide("Bash", {"command": cmd}), cmd
    for p in ("/a/state/approval.json", "/a/.env", "/a/pm/risk.py", "/a/state/live/ledger.jsonl"):
        assert g.decide("Write", {"file_path": p}), p


def test_allows_research():
    for cmd in ("python -m pm replay --data data --out runs/a", "pytest -q", "python -m pm gates --run runs/a",
                "python -m pm report --out runs/a"):
        assert g.decide("Bash", {"command": cmd}) is None, cmd
    assert g.decide("Edit", {"file_path": "/a/config/fund.toml"}) is None
    assert g.decide("Edit", {"file_path": "/a/pm/strategy.py"}) is None
