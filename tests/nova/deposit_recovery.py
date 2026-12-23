"""Recover a single ETH deposit after a real wallet polling timeout on Anvil."""

import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

from erc20 import NATIVE, check, read
from wallet import (
    ACCOUNT, ETH, check_chain, claim, cli, events, pending, private_balance, rpc, run_wallet,
    select_wallet, setup_wallets, transaction_cost,
)

BUDGET = 100
STATE = Path("deposit.json")


def nonce():
    return int(rpc("eth_getTransactionCount", ACCOUNT, "pending"), 16)


def balances(processor, app, custody, refund, *, credited):
    check("app custody", read(processor, "appCustody(uint64,address)", int(app), NATIVE), custody)
    check("total custody", read(processor, "totalAppCustody(address)", NATIVE), custody)
    check("contract pending", read(processor, "pendingClaims(address,address)", NATIVE, ACCOUNT), refund)
    check("wallet pending", pending(), refund)
    if credited:
        private_balance("1")
    else:
        cli("getprivatebalance", expected=r"^No ETH balance found |^0(\.0+)? ETH$")


def setup(processor, authenticator):
    check_chain(processor, authenticator)
    alice, _, _, app = setup_wallets(processor, authenticator)
    select_wallet(alice)
    # Settle setup refunds separately, so only the deposit can fund the next claim.
    refund = pending()
    if refund:
        claim(ACCOUNT, processor, refund)
    balances(processor, app, 0, 0, credited=False)
    select_wallet(dict(alice, BlockchainPollingInterval="1", BlockchainPollingTimeout="4"))
    state = dict(processor=processor, app=app, before=events(app), nonce=nonce(),
                 block=int(rpc("eth_blockNumber"), 16))
    STATE.write_text(json.dumps(state))


def timeout_id(result):
    matches = re.findall(
        r"Deposit: request submitted but not confirmed "
        r"\(polling timeout expired while waiting for confirmation from Vela\)\. "
        r"Request ID: (?:0x)?([0-9a-fA-F]{64})\. Check its status before retrying",
        result.stderr,
    )
    if (result.returncode != 1 or len(matches) != 1 or "Deposit completed successfully" in result.stdout
            or "Waiting for confirmation from Vela..." not in result.stdout
            or "Error getting request completion event" in result.stdout):
        raise SystemExit("Expected one deposit polling timeout with a request ID and a healthy indexer")
    return "0x" + matches[0].lower()


def verify_events(state, data, complete):
    request = state["request"]
    for field in ("requestSubmitteds", "requestCompleteds", "userEvents"):
        expected = Counter(row["requestId"] for row in state["before"][field])
        if request in expected:
            raise SystemExit("The deposit request ID already existed before submission")
        actual = Counter(row["requestId"] for row in data[field])
        # The subgraph can trail the receipt while processing is paused.
        if complete or (field == "requestSubmitteds" and request in actual):
            expected[request] += 1
        check(field, actual, expected)
    if complete:
        row = next(row for row in data["requestCompleteds"] if row["requestId"] == request)
        check("request status", (row["status"], row["errorCode"]), (0, 0))
        return int(row["applicationFees"])


def wait_index(state):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        data = events(state["app"])
        if any(row["requestId"] == state["request"] for row in data["requestCompleteds"]):
            return verify_events(state, data, True)
        time.sleep(1)
    raise SystemExit("Could not find the original deposit completion within 90s")


def deposit_cost(state):
    check("sender nonce", nonce(), state["nonce"] + 1)
    receipt, gas, delta = transaction_cost(ACCOUNT, state["processor"], state["block"], ETH + BUDGET)
    check("public ETH debit", delta, -ETH - BUDGET - gas)
    # Match the indexed applicationId, requestId and sender in the mined processor log.
    signature = rpc("web3_sha3", "0x" + b"RequestSubmitted(uint64,bytes32,address,address)".hex())
    submissions = [
        log["topics"] for log in receipt["logs"]
        if log["address"].lower() == state["processor"].lower() and log["topics"][:1] == [signature]
    ]
    expected = [signature, f"0x{int(state['app']):064x}", state["request"], f"0x{int(ACCOUNT, 16):064x}"]
    check("deposit submission in receipt", submissions, [expected])
    if gas <= 0:
        raise SystemExit("Expected positive deposit gas")
    return [receipt["transactionHash"], gas]


def check_completion(state, fee=None):
    signature = rpc("web3_sha3", "0x" + b"RequestCompleted(uint64,bytes32,uint256,uint8,uint8,string)".hex())
    logs = rpc("eth_getLogs", {
        "fromBlock": hex(state["block"] + 1), "toBlock": "latest", "address": state["processor"],
        "topics": [signature, f"0x{int(state['app']):064x}", state["request"]],
    })
    check("on-chain completion count", len(logs), 0 if fee is None else 1)
    if logs:
        # The first three ABI words are applicationFees, status and errorCode.
        check("on-chain fee and success codes", logs[0]["data"][2:194], f"{fee:064x}" + "0" * 128)


def submit(state):
    result = run_wallet("deposit", "-a", "1 ETH", "-f", f"{BUDGET} wei")
    state["request"] = timeout_id(result)
    print("Wallet timed out after submission, request ID", state["request"])
    state["cost"] = deposit_cost(state)
    print("Verified deposit transaction", state["cost"][0])
    check_completion(state)
    verify_events(state, events(state["app"]), False)
    # The processor takes custody on submission, before the app can credit Alice.
    balances(state["processor"], state["app"], ETH, 0, credited=False)
    STATE.write_text(json.dumps(state))
    print("Verified one mined submission, 1 ETH in custody, no completion, private credit or refund yet")


def recover(state):
    processor, app = state["processor"], state["app"]
    fee = wait_index(state)
    check_completion(state, fee)
    minimum = read(processor, "minFeePerRequest()")
    # The pinned payment WASM charges 35 fuel units. The dev executor prices each at 1 wei.
    check("deposit application fee", fee, max(35, minimum))
    if fee >= BUDGET:
        raise SystemExit("Expected a partial refund of the deposit fee budget")
    refund = BUDGET - fee
    check("deposit receipt and gas", deposit_cost(state), state["cost"])
    balances(processor, app, ETH, refund, credited=True)
    print(f"One credit of 1 ETH, deposit gas {state['cost'][1]} wei, fee {fee} wei, refund {refund} wei")

    # A second lookup after settlement must still see the same single deposit.
    claim(ACCOUNT, processor, refund)
    check_completion(state, fee)
    check("fee on re-read", verify_events(state, events(app), True), fee)
    check("only deposit and claim", nonce(), state["nonce"] + 2)
    balances(processor, app, ETH, 0, credited=True)
    print("Verified the same request after claim, private and custody balances unchanged")


if __name__ == "__main__":
    if sys.argv[1] == "setup":
        setup(*sys.argv[2:])
    elif sys.argv[1] == "submit":
        submit(json.loads(STATE.read_text()))
    elif sys.argv[1] == "recover":
        recover(json.loads(STATE.read_text()))
    else:
        raise SystemExit("Unknown recovery stage")
