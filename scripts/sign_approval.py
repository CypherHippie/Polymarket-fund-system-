#!/usr/bin/env python3
"""Run on the OPERATOR's machine only. Reads the payload printed by `pm approval-request`,
signs it with FUND_OPERATOR_KEY (env), prints approval.json. Needs only `eth-account`.
Read the payload before signing: it binds config hash, wallet, USD cap, expiry and gate report."""
import json, os, sys
from eth_account import Account
from eth_account.messages import encode_defunct

pl = json.load(open(sys.argv[1]))
key = os.environ["FUND_OPERATOR_KEY"]
print(json.dumps(pl, indent=1, sort_keys=True), file=sys.stderr)
if input("sign this? type 'yes': ", ) != "yes":
    sys.exit("not signed")
msg = json.dumps(pl, sort_keys=True, separators=(",", ":"))
sig = Account.sign_message(encode_defunct(text=msg), key).signature.hex()
print(json.dumps({"payload": pl, "signature": sig if sig.startswith("0x") else "0x" + sig}, indent=1))
