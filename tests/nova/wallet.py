"""Exercise a two-user Nova payment and claim on isolated Anvil."""

import json
import re
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from decimal import Decimal
from http.client import HTTPException
from pathlib import Path

RPC = "http://chain:8545"
AUTHORITY = "http://authorityservice:8081"
GRAPH = "http://subgraph-node:8000/subgraphs/name/hcce"
ACCOUNT = "0xf39fd6e51aad88f6f4ce6ab8827279cfffb92266"
ETH = 10**18
CONF = Path("wallet.conf")
http = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def wait_for_authority():
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        try:
            with http.open(AUTHORITY + "/nonce", timeout=2) as response:
                if json.load(response).get("nonce"):
                    return
        except (OSError, HTTPException, ValueError, AttributeError):
            pass
        time.sleep(1)
    raise SystemExit("authorityservice:8081 did not become ready")


def post(url, payload):
    request = urllib.request.Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    try:
        with http.open(request, timeout=8) as response:
            return json.load(response)
    except (OSError, HTTPException, ValueError):
        raise SystemExit(f"Could not read a JSON response from {request.host}") from None


def rpc(method, *params):
    result = post(RPC, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if "result" not in result:
        raise SystemExit(f"chain:8545 failed to answer {method}")
    return result["result"]


def run_wallet(command, *args):
    print("Running", command)
    try:
        return subprocess.run(
            ["./novaw-linux", command, *args], capture_output=True, text=True, timeout=110
        )
    except subprocess.TimeoutExpired:
        raise SystemExit(f"{command} timed out after 110s") from None


def cli(command, *args, expected):
    result = run_wallet(command, *args)
    # Nova can report errors with exit code zero. Never echo wallet output or keys.
    match = re.search(expected, result.stdout, re.MULTILINE)
    if result.returncode or "Error:" in result.stdout + result.stderr or not match:
        raise SystemExit(f"{command} did not confirm success (exit {result.returncode})")
    return match


def events(app):
    query = """query($app: BigInt!){
      requestSubmitteds(where:{applicationId:$app}){requestId}
      requestCompleteds(where:{applicationId:$app}){requestId status errorCode applicationFees}
      userEvents(where:{applicationId:$app}){id requestId}
      appEvents(where:{applicationId:$app}){requestId eventSubType}
    }"""
    reply = post(GRAPH, {"query": query, "variables": {"app": app}})
    if reply.get("errors") or not reply.get("data"):
        raise SystemExit("subgraph-node:8000 could not query Nova events")
    return reply["data"]


def submitted(data):
    return {row["requestId"] for row in data["requestSubmitteds"]}


def user_event_requests(data):
    # Transfers share a request ID, but each log has a distinct subgraph entity ID.
    requests = {}
    for row in data["userEvents"]:
        event_id = row.get("id")
        if not isinstance(event_id, str) or not event_id or event_id in requests:
            raise SystemExit("Missing or duplicate user event ID")
        requests[event_id] = row["requestId"]
    return requests


def verify_event_counts(before, data, request_id, *, user_count, complete=True):
    """Keep previous logs intact and match the exact count change per request."""
    if not user_event_requests(before).items() <= user_event_requests(data).items():
        raise SystemExit("Existing user events changed or disappeared")

    for field in ("requestSubmitteds", "requestCompleteds", "userEvents"):
        expected = Counter(row["requestId"] for row in before[field])
        if request_id is not None and request_id in expected:
            raise SystemExit("Request ID already existed before submission")
        actual = Counter(row["requestId"] for row in data[field])
        if request_id is not None and complete:
            count = user_count if field == "userEvents" else 1
            if count:
                expected[request_id] += count
        elif not complete and field == "requestSubmitteds" and request_id in actual:
            # During a timeout the subgraph may still trail the mined submission.
            expected[request_id] += 1
        if actual != expected:
            raise SystemExit(f"Unexpected {field} counts for request {request_id}")


def verify_payment_events(before, data, request_id, *, user_count=1, complete=True):
    verify_event_counts(before, data, request_id, user_count=user_count, complete=complete)
    if complete:
        row = next(row for row in data["requestCompleteds"] if row["requestId"] == request_id)
        if row["status"] != 0 or row["errorCode"] != 0:
            raise SystemExit(f"Payment request {request_id} failed")
        return int(row["applicationFees"])


def verify_request(app, command, *args, expected, invoice_receipt=None):
    before = events(app)
    previous = submitted(before)
    cli(command, *args, expected=expected)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        data = events(app)
        new = submitted(data) - previous
        if len(new) > 1:
            raise SystemExit(f"Unexpected extra submission for {command}")
        if any(row["requestId"] in new for row in data["requestCompleteds"]):
            request_id = new.pop()
            if not re.fullmatch(r"0x[0-9a-fA-F]{64}", request_id):
                raise SystemExit(f"Invalid {command} request ID")
            users = 2 if command == "privatetransfer" else 1
            fee = verify_payment_events(before, data, request_id, user_count=users)
            if invoice_receipt is not None:
                receipts = [row["eventSubType"] for row in data["appEvents"] if row["requestId"] == request_id]
                if receipts != [invoice_receipt]:
                    raise SystemExit("Expected one matching invoice receipt")
            print("RequestCompleted", request_id, "status=0 errorCode=0")
            return fee
        time.sleep(2)
    raise SystemExit(f"No matching {command} submission and completion within 30s")


def withdraw(app, address, value, *token_args):
    # A successful direct request splits its 100 wei budget between the
    # application fee and the sender's pending ETH, even when withdrawing USDC.
    fee = verify_request(app, "withdraw", *token_args, "--to", address, "-a", value, "-f", "100 wei",
                         expected=r"^Withdrawal completed successfully,")
    if not 0 <= fee <= 100:
        raise SystemExit("Application fee outside the withdrawal budget")
    return 100 - fee


def select_wallet(settings):
    CONF.write_text("".join(f"{name}={value}\n" for name, value in settings.items()))


def register():
    cli("registeruser", expected=r"^Public key registered successfully$")
    cli("getprivatebalance", expected=r"^No ETH balance found |^0(\.0+)? ETH$")


def private_balance(amount):
    cli("getprivatebalance", expected=rf"^{re.escape(amount)} ETH$")
    print("Verified private balance:", amount, "ETH")


def pending():
    match = cli("getpendingpayments", expected=r"^Pending claims: (\d+(?:\.\d{1,18})?) ETH$")
    return int(Decimal(match[1]) * ETH)


def transaction_cost(address, processor, start, value):
    """Check one mined wallet transaction and measure its public ETH delta."""
    before = int(rpc("eth_getBalance", address, hex(start)), 16)
    end = int(rpc("eth_blockNumber"), 16)
    txs = [
        tx for number in range(start + 1, end + 1)
        for tx in rpc("eth_getBlockByNumber", hex(number), True)["transactions"]
        if tx["from"].lower() == address.lower()
    ]
    if len(txs) != 1 or txs[0]["to"].lower() != processor.lower():
        raise SystemExit("Expected one wallet transaction to ProcessorEndpoint")
    if int(txs[0]["value"], 16) != value:
        raise SystemExit("Unexpected transaction value sent to ProcessorEndpoint")
    receipt = rpc("eth_getTransactionReceipt", txs[0]["hash"])
    if not receipt or int(receipt["status"], 16) != 1:
        raise SystemExit("Wallet transaction failed")
    gas = int(receipt["gasUsed"], 16) * int(receipt["effectiveGasPrice"], 16)
    after = int(rpc("eth_getBalance", address, hex(end)), 16)
    return receipt, gas, after - before


def claim(address, processor, amount, token=None):
    symbol = "USDC" if token else "ETH"
    args = ("--token", symbol) if token else ()
    start = int(rpc("eth_blockNumber"), 16)
    cli("claimpendingpayments", *args, expected=r"^Pending payments claimed successfully$")
    receipt, gas, delta = transaction_cost(address, processor, start, 0)
    if delta + gas != (0 if token else amount):
        raise SystemExit("Unexpected ETH balance after claim and gas")
    if token:
        transfer = rpc("web3_sha3", "0x" + b"Transfer(address,address,uint256)".hex())
        topics = [transfer, f"0x{int(processor, 16):064x}", f"0x{int(address, 16):064x}"]
        payouts = [
            int(log["data"], 16) for log in receipt["logs"]
            if log["address"].lower() == token.lower() and log["topics"] == topics
        ]
        if payouts != [amount]:
            raise SystemExit("Expected one exact USDC transfer from the processor to the claimant")
        print(f"Verified USDC claim paid {amount} units and charged {gas} wei of gas in ETH")
    else:
        if pending() != 0:
            raise SystemExit("Claim did not settle the exact pending amount")
        print(f"Verified public credit: {amount} wei before {gas} wei gas, pending: 0")
    empty_claim(address, symbol)
    print("Verified repeat claim sent no transaction")


def empty_claim(address, symbol):
    nonce = rpc("eth_getTransactionCount", address, "pending")
    args = ("--token", symbol) if symbol == "USDC" else ()
    cli("claimpendingpayments", *args, expected=rf"^Nothing to claim for {symbol}$")
    if rpc("eth_getTransactionCount", address, "pending") != nonce:
        raise SystemExit("Empty claim unexpectedly submitted a transaction")


def check_chain(processor, authenticator):
    print("Checking local Anvil and contracts")
    if (
        int(rpc("eth_chainId"), 16) != 31337
        or "anvil" not in rpc("web3_clientVersion").lower()
        or rpc("eth_accounts")[0].lower() != ACCOUNT
    ):
        raise SystemExit("Expected local Anvil chain 31337 and its default test account")
    for name, address in (("ProcessorEndpoint", processor), ("TeeAuthenticator", authenticator)):
        if not re.fullmatch(r"0x[0-9a-fA-F]{40}", address):
            raise SystemExit(f"Invalid address for {name}")
        if not re.fullmatch(r"0x(?:[0-9a-fA-F]{2})+", rpc("eth_getCode", address, "latest")):
            raise SystemExit(f"Missing contract code for {name}")
    wait_for_authority()


def deploy_app(alice, *, allow_usdc=True):
    select_wallet(alice)
    cli("getaddress", expected=rf"(?i)^{ACCOUNT}$")
    options = ["--allowed-tokens", "USDC"] if allow_usdc and "token.USDC.address" in alice else []
    app = cli(
        "deployapp",
        "--wasm",
        "./payment_app.wasm",
        "--max-value-fee",
        "100 wei",
        *options,
        expected=r"^Deploy app completed successfully\. ApplicationID: ([1-9][0-9]{0,19})$",
    )[1]
    print("ApplicationID", app)
    return app


def setup_wallets(processor, authenticator, token=None, *, allow_usdc=True):
    CONF.write_bytes(Path("wallet.conf.template").read_bytes())
    key = cli("generatekeys", expected=r"^P521:\s*([0-9a-fA-F]+)$")[1]
    alice = {
        "keySecp256k1": Path("test-account").read_text().strip(),
        "keyP521": key,
        "rpcUrl": RPC,
        "ProcessorAddress": processor,
        "TeeAuthenticatorAddress": authenticator,
        "AuthorityServiceURL": AUTHORITY,
        "SubgraphURL": GRAPH,
        "BlockchainPollingInterval": "2",
        "BlockchainPollingTimeout": "80",
    }
    if token:
        alice.update({"token.USDC.address": token, "token.USDC.decimals": "6"})
    app = deploy_app(alice, allow_usdc=allow_usdc)
    alice["ApplicationID"] = app
    register()

    bob, address = register_funded_wallet(alice)
    return alice, bob, address, app


def register_funded_wallet(settings):
    keys = cli("generatekeys", expected=r"^P521:\s*([0-9a-fA-F]+)\s+secp:\s*([0-9a-fA-F]+)$")
    wallet = dict(settings, keyP521=keys[1], keySecp256k1=keys[2])
    select_wallet(wallet)
    address = cli("getaddress", expected=r"^(0x[0-9a-fA-F]{40})$")[1]
    if address.lower() == ACCOUNT or int(rpc("eth_getBalance", address, "latest"), 16):
        raise SystemExit("Expected a fresh wallet")
    rpc("anvil_setBalance", address, hex(ETH))
    register()
    return wallet, address


def eth_invoice_receipt(invoice, recipient, amount):
    # Nova v0.3.0 prefixes the UTF-8 bytes with their uint32 length. The
    # native asset uses the zero address and the amount is a uint256 in wei.
    raw = invoice.encode("utf-8")
    payload = (len(raw).to_bytes(4, "big") + raw + bytes.fromhex(ACCOUNT[2:]) + bytes(20)
               + amount.to_bytes(32, "big") + bytes.fromhex(recipient[2:]))
    receipt = rpc("web3_sha3", "0x" + payload.hex())
    if not isinstance(receipt, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", receipt):
        raise SystemExit("Invalid ETH invoice receipt from Anvil")
    return receipt


def invoice_transfer(app, processor, alice, bob, address):
    invoice = "\u042f" * 50  # Cyrillic capital Ya, two UTF-8 bytes per character.
    oversized = invoice + "A"
    args = ("--to", address, "-a", "0.6 ETH", "-f", "100 wei", "--invoice-id")

    def balances(wallet, owner, private):
        select_wallet(wallet)
        if private == "0":
            cli("getprivatebalance", expected=r"^No ETH balance found |^0(\.0+)? ETH$")
        else:
            private_balance(private)
        return int(rpc("eth_getBalance", owner, "latest"), 16), pending()

    alice_before = balances(alice, ACCOUNT, "1")
    bob_before = balances(bob, address, "0")
    select_wallet(alice)
    previous = submitted(events(app))
    nonce = rpc("eth_getTransactionCount", ACCOUNT, "pending")
    result = run_wallet("privatetransfer", *args, oversized)
    # The pinned release says "characters" and may exit zero on this error.
    output = result.stdout + result.stderr
    if not re.search(r"invoice_id exceeds maximum length of 100 (?:characters|UTF-8 bytes)", output) or (
        "Private transfer completed successfully" in output
    ):
        raise SystemExit("Expected the invoice length error for 101 UTF-8 bytes")
    if rpc("eth_getTransactionCount", ACCOUNT, "pending") != nonce or submitted(events(app)) != previous:
        raise SystemExit("Rejected invoice submitted a transaction or request")
    if balances(bob, address, "0") != bob_before or balances(alice, ACCOUNT, "1") != alice_before:
        raise SystemExit("Rejected invoice changed public balances or pending ETH")
    print("Verified 101-byte invoice rejection: no transaction, request, balance change or fee")

    select_wallet(alice)
    start = int(rpc("eth_blockNumber"), 16)
    fee = verify_request(
        app, "privatetransfer", *args, invoice,
        expected=r"^Private transfer completed successfully$",
        invoice_receipt=eth_invoice_receipt(invoice, address, 6 * ETH // 10),
    )
    _, gas, delta = transaction_cost(ACCOUNT, processor, start, 100)
    if not 0 <= fee <= 100 or delta != -100 - gas:
        raise SystemExit("Unexpected invoice transfer fee or ETH debit including gas")
    public, due = balances(alice, ACCOUNT, "0.4")
    if (public, due) != (alice_before[0] + delta, alice_before[1] + 100 - fee):
        raise SystemExit("Unexpected sender balance or pending fee refund")
    if balances(bob, address, "0.6") != bob_before:
        raise SystemExit("Invoice transfer changed the recipient's public or pending ETH")
    print(f"Verified 100-byte invoice receipt: fee={fee} refund={100 - fee} gas={gas} wei")
    return invoice


def main(processor, authenticator):
    check_chain(processor, authenticator)
    alice, bob, address, app = setup_wallets(processor, authenticator)

    select_wallet(alice)
    verify_request(app, "deposit", "-a", "1 ETH", expected=r"^Deposit completed successfully$")
    invoice_transfer(app, processor, alice, bob, address)
    select_wallet(bob)
    baseline = pending()
    refund = withdraw(app, address, "0.4 ETH")
    private_balance("0.2")
    outstanding = pending()
    if outstanding != baseline + 4 * ETH // 10 + refund:
        raise SystemExit("Pending claims did not increase by 0.4 ETH plus the fee refund")
    print(f"Pending: {baseline} wei + 0.4 ETH + {refund} wei refunded")
    claim(address, processor, outstanding)
    private_balance("0.2")
    select_wallet(alice)
    private_balance("0.4")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, TypeError, LookupError, AttributeError):
        raise SystemExit("Invalid wallet input or unexpected local service response") from None
