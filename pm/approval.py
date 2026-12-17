"""Operator approvals. The trading machine holds only the operator ADDRESS; the operator signs
(EIP-191 personal_sign) a payload bound to config hash, wallet, USD cap, expiry and the gate report."""
from __future__ import annotations
import hashlib, json, time
from eth_account import Account
from eth_account.messages import encode_defunct


def canon(o) -> str:
    return json.dumps(o, sort_keys=True, separators=(",", ":"))


def config_hash(cfg) -> str:
    sub = {k: cfg[k] for k in ("assets", "model", "strategy", "risk")}
    return hashlib.sha256(canon(sub).encode()).hexdigest()


def file_hash(path) -> str:
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def payload(cfg_hash, wallet, cap_usd, expires, gate_report_hash, stage="live"):
    return {"v": 1, "stage": stage, "config_hash": cfg_hash, "wallet": wallet.lower(),
            "cap_usd": float(cap_usd), "expires": int(expires), "gate_report_hash": gate_report_hash}


def sign(pl, operator_key):
    sig = Account.sign_message(encode_defunct(text=canon(pl)), operator_key).signature.hex()
    return {"payload": pl, "signature": sig if sig.startswith("0x") else "0x" + sig}


def verify(doc, operator_address, cfg_hash, wallet, cap_usd, gate_report_path, now=None):
    """-> (ok, reason). All conditions must hold."""
    now = time.time() if now is None else now
    try:
        pl, sig = doc["payload"], doc["signature"]
        who = Account.recover_message(encode_defunct(text=canon(pl)), signature=sig)
    except Exception as e:                           # noqa: BLE001
        return False, f"unreadable approval: {e!r}"
    if who.lower() != operator_address.lower():
        return False, "signer is not the operator"
    if pl.get("stage") != "live" or pl.get("v") != 1:
        return False, "wrong stage/version"
    if pl["config_hash"] != cfg_hash:
        return False, "config changed since approval"
    if pl["wallet"] != wallet.lower():
        return False, "wallet mismatch"
    if float(cap_usd) > float(pl["cap_usd"]) + 1e-9:
        return False, "configured cap exceeds approved cap"
    if now >= pl["expires"]:
        return False, "approval expired"
    try:
        if file_hash(gate_report_path) != pl["gate_report_hash"]:
            return False, "gate report differs from the approved one"
        rep = json.load(open(gate_report_path))
    except OSError:
        return False, "gate report missing"
    if rep.get("verdict") != "PASS" or rep.get("config_hash") != cfg_hash:
        return False, "gate report is not a PASS for this config"
    return True, "ok"
