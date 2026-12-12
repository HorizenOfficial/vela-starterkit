"""Verify one local Nova deposit from the disposable wallet container."""

import json
import re
import subprocess
import sys
import time
import urllib.request
from http.client import HTTPException
from pathlib import Path

RPC = "http://chain:8545"
AUTHORITY = "http://authorityservice:8081"
GRAPH = "http://subgraph-node:8000/subgraphs/name/hcce"
ACCOUNT = "0xf39fd6e51aad88f6f4ce6ab8827279cfffb92266"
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


def cli(command, *args, expected):
    print("Running", command)
    try:
        result = subprocess.run(
            ["./novaw-linux", command, *args], capture_output=True, text=True, timeout=110
        )
    except subprocess.TimeoutExpired:
        raise SystemExit(f"{command} timed out after 110s") from None
    # Nova can report errors with exit code zero. Never echo wallet output or keys.
    match = re.search(expected, result.stdout, re.MULTILINE)
    if result.returncode or "Error:" in result.stdout + result.stderr or not match:
        raise SystemExit(f"{command} did not confirm success (exit {result.returncode})")
    return match


def events(app):
    query = """query($app: BigInt!){
      requestSubmitteds(where:{applicationId:$app}){requestId}
      requestCompleteds(where:{applicationId:$app}){requestId status errorCode}
      userEvents(where:{applicationId:$app}){requestId}
    }"""
    reply = post(GRAPH, {"query": query, "variables": {"app": app}})
    if reply.get("errors") or not reply.get("data"):
        raise SystemExit("subgraph-node:8000 could not query Nova events")
    return reply["data"]


def submitted(data):
    return {row["requestId"] for row in data["requestSubmitteds"]}


def verify_deposit(app):
    previous = submitted(events(app))
    cli("deposit", "-a", "1 ETH", expected=r"^Deposit completed successfully$")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        data = events(app)
        new = submitted(data) - previous
        matches = [row for row in data["requestCompleteds"] if row["requestId"] in new]
        if len(new) == len(matches) == 1:
            completion = matches[0]
            request_id = completion["requestId"]
            if not re.fullmatch(r"0x[0-9a-fA-F]{64}", request_id):
                raise SystemExit("Invalid deposit request ID")
            if completion["status"] != 0 or completion["errorCode"] != 0:
                raise SystemExit("Deposit request failed")
            if any(row["requestId"] == request_id for row in data["userEvents"]):
                print("RequestCompleted", request_id, "status=0 errorCode=0")
                return
        time.sleep(2)
    raise SystemExit("No unique matching submission, completion and user event within 30s")


def main(processor, authenticator):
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
    conf = Path("wallet.conf")
    conf.write_bytes(Path("wallet.conf.template").read_bytes())
    key = cli("generatekeys", expected=r"^P521:\s*([0-9a-fA-F]+)$")[1]
    settings = {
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
    conf.write_text("".join(f"{name}={value}\n" for name, value in settings.items()))
    cli("getaddress", expected=rf"(?i)^{ACCOUNT}$")
    app = cli(
        "deployapp",
        "--wasm",
        "./payment_app.wasm",
        "--max-value-fee",
        "100 wei",
        expected=r"^Deploy app completed successfully\. ApplicationID: ([1-9][0-9]{0,19})$",
    )[1]
    print("ApplicationID", app)
    cli("registeruser", expected=r"^Public key registered successfully$")
    initial = cli("getprivatebalance", expected=r"^No ETH balance found|^0(\.0+)? ETH$")
    print("Before deposit:", "no previous ETH event" if initial[0].startswith("No") else "0 ETH")
    verify_deposit(app)
    cli("getprivatebalance", expected=r"^1(\.0+)? ETH$")
    print("Verified private balance: 1 ETH")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, TypeError, LookupError, AttributeError):
        raise SystemExit("Invalid wallet input or unexpected local service response") from None
