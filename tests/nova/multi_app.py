"""Check app-scoped balances and address-scoped payouts on one local processor."""

import re
import sys
from collections import Counter

from erc20 import NATIVE, SUPPLY, USDC, amount, calldata, check, deploy_token, read, send
from wallet import (
    ACCOUNT, ETH, GRAPH, check_chain, claim, cli, deploy_app, events, pending, post,
    register, run_wallet, select_wallet, setup_wallets, submitted, verify_event_counts,
    verify_request, withdraw,
)


def check_requests(previous, stage, changed_app, *, user_count=1):
    """Only the targeted app can gain a request. Events must stay with that app."""
    seen = set()
    for app, before in previous.items():
        data = events(app)
        ids = submitted(data)
        new = ids - submitted(before)
        check(f"{stage} app {app} new requests", len(new), int(app == changed_app))
        verify_event_counts(before, data, next(iter(new), None), user_count=user_count)
        # Neither app issues invoice receipts in these scenarios.
        check(f"{stage} app {app} app events",
              Counter(row["requestId"] for row in data["appEvents"]),
              Counter(row["requestId"] for row in before["appEvents"]))
        if seen & ids:
            raise SystemExit(f"{stage}: request ID shared by multiple apps")
        for key in ("requestCompleteds", "userEvents", "appEvents"):
            if any(row["requestId"] not in ids for row in data[key]):
                raise SystemExit(f"{stage}: {key} without a submission in app {app}")
        seen.update(ids)
        previous[app] = data


def rejected_deposit(processor, token, alice, apps, units):
    """Submit a real, fully approved deposit and verify the app-level failure."""
    app = apps[0]
    select_wallet(dict(alice, ApplicationID=app))
    before = submitted(events(app))
    eth_before = pending()
    roots = [read(processor, "applicationStateRoots(uint64)", int(key)) for key in apps]
    send("approve ETH-only app attempt", token, calldata("approve(address,uint256)", processor, units))
    check("approved USDC", read(token, "allowance(address,address)", ACCOUNT, processor), units)
    result = run_wallet("deposit", *USDC, "-a", amount(units), "-f", "100 wei")
    output = result.stdout + result.stderr
    if "Deposit failed:" not in output or "Deposit completed successfully" in output:
        raise SystemExit("Expected the ETH-only app to reject the submitted deposit")

    data = events(app)
    new = submitted(data) - before
    check("rejected submissions", len(new), 1)
    request_id = new.pop()
    matches = [row for row in data["requestCompleteds"] if row["requestId"] == request_id]
    check("rejected completions", len(matches), 1)
    completion = matches[0]
    # Vela v0.3.0 Structs.sol: RequestResult.FAILED and ErrorCode.DEPOSIT_FAILED.
    check("deposit failure", (completion["status"], completion["errorCode"]), (1, 5))
    if any(row["requestId"] == request_id for row in data["userEvents"]):
        raise SystemExit("Rejected deposit created a user event")
    check("app state roots", [read(processor, "applicationStateRoots(uint64)", int(key)) for key in apps], roots)
    fee = read(processor, "minFeePerRequest()")
    check("rejection fee", int(completion["applicationFees"]), fee)
    eth_refund = 100 - fee
    query = """query($app: BigInt!){
      onChainRefunds(where:{applicationId:$app}){requestId to tokenAddress amount}
    }"""
    reply = post(GRAPH, {"query": query, "variables": {"app": app}})
    if reply.get("errors") or not reply.get("data"):
        raise SystemExit("Could not read deposit refunds from the subgraph")
    refunds = sorted((row["to"].lower(), row["tokenAddress"].lower(), int(row["amount"]))
                     for row in reply["data"]["onChainRefunds"] if row["requestId"] == request_id)
    expected = [(ACCOUNT, token.lower(), units)]
    if eth_refund:
        expected.append((ACCOUNT, NATIVE, eth_refund))
    check("refund recipients, assets and amounts", refunds, sorted(expected))
    check("Alice pending ETH", pending(), eth_before + eth_refund)
    print(f"Rejected {request_id} app={app} status=1 errorCode=5 fee={fee} wei"
          f" refunds={units} micro-USDC + {eth_refund} wei prior={eth_before} wei")
    return eth_before + eth_refund


def main(processor, authenticator, mode=None):
    if mode not in (None, "--allowlists"):
        raise SystemExit("Unknown two-app mode")
    restricted = mode == "--allowlists"
    check_chain(processor, authenticator)
    token = deploy_token(processor)
    alice, bob, address, first = setup_wallets(processor, authenticator, token, allow_usdc=not restricted)
    second = deploy_app(alice)
    if first == second:
        raise SystemExit("Expected two distinct ApplicationIDs")
    apps = (first, second)
    for wallet in (alice, bob):
        select_wallet(dict(wallet, ApplicationID=second))
        register()

    # Each tuple is (Alice, Bob) in wei or micro-USDC. Both apps use the same
    # keys, processor and token contract, so only the application ID changes.
    assets = {"ETH": (NATIVE, 18, ()), "USDC": (token, 6, USDC)}
    private = {(app, symbol): (0, 0) for app in apps for symbol in assets}
    requests = {app: events(app) for app in apps}
    select_wallet(bob)
    due = {"ETH": pending(), "USDC": 0}
    paid_usdc = 0
    alice_public = SUPPLY

    def snapshot(stage, changed_app=None, alice_refund=0, *, user_count=1):
        check_requests(requests, stage, changed_app, user_count=user_count)
        for symbol, (contract, decimals, args) in assets.items():
            total = 0
            for app in apps:
                balances = private[app, symbol]
                custody = read(processor, "appCustody(uint64,address)", int(app), contract)
                check(f"{app} {symbol} custody", custody, sum(balances))
                total += custody
                for wallet, units in zip((alice, bob), balances):
                    select_wallet(dict(wallet, ApplicationID=app))
                    pattern = rf"^{re.escape(amount(units, decimals))} {symbol}$"
                    if units == 0:
                        pattern += rf"|^No {symbol} balance found in the last \d+ events\.$"
                    cli("getprivatebalance", *args, expected=pattern)
                # Pending claims belong to the recipient and asset across apps.
                select_wallet(dict(bob, ApplicationID=app))
                value = re.escape(amount(due[symbol], decimals))
                cli("getpendingpayments", *args, expected=rf"^Pending claims: {value} {symbol}$")
            check(f"total {symbol} custody", read(processor, "totalAppCustody(address)", contract), total)
            check(f"Bob pending {symbol}", read(processor, "pendingClaims(address,address)", contract, address),
                  due[symbol])
            print(f"{stage} {symbol}: private A={private[first, symbol]} B={private[second, symbol]}"
                  f" custody={total} pending={due[symbol]}")

        check("Alice USDC", read(token, "balanceOf(address)", ACCOUNT), alice_public)
        check("USDC supply", read(token, "totalSupply()"), SUPPLY)
        check("Bob USDC", read(token, "balanceOf(address)", address), paid_usdc)
        check("processor USDC", read(token, "balanceOf(address)", processor), SUPPLY - alice_public - paid_usdc)
        check("Alice pending USDC", read(processor, "pendingClaims(address,address)", token, ACCOUNT), alice_refund)
        check("USDC pending", read(processor, "totalPendingClaims(address)", token), due["USDC"] + alice_refund)
        check("USDC allowance", read(token, "allowance(address,address)", ACCOUNT, processor), 0)

    # Interleave the apps and use different amounts so a swapped ID cannot pass.
    payments = (
        (first, "ETH", ETH, 6 * ETH // 10, 4 * ETH // 10),
        (second, "USDC", 2_345_678, 1_234_567, 700_002),
        (second, "ETH", 7 * ETH // 10, 3 * ETH // 10, 12 * ETH // 100),
    )
    if not restricted:
        payments += ((first, "USDC", 1_234_567, 654_321, 400_001),)
    snapshot("Registered")
    for app, symbol, deposit, transfer, _ in payments:
        _, decimals, args = assets[symbol]
        suffix = " ETH" if symbol == "ETH" else ""
        if symbol == "USDC":
            if restricted:
                # The processor accepts USDC globally. Only A excludes it.
                alice_eth = rejected_deposit(processor, token, alice, apps, deposit)
                alice_public -= deposit
                snapshot("Rejected USDC", first, alice_refund=deposit, user_count=0)
                select_wallet(alice)
                claim(ACCOUNT, processor, deposit, token)
                alice_public += deposit
                check("Alice ETH after token refund", pending(), alice_eth)
                snapshot("Refund USDC")
                select_wallet(alice)
                claim(ACCOUNT, processor, alice_eth)
                snapshot("Refund ETH")

            send("approve deposit", token, calldata("approve(address,uint256)", processor, deposit))
            alice_public -= deposit
        select_wallet(dict(alice, ApplicationID=app))
        verify_request(app, "deposit", *args, "-a", amount(deposit, decimals) + suffix,
                       expected=r"^Deposit completed successfully$")
        private[app, symbol] = deposit, 0
        snapshot(f"Deposit {app} {symbol}", app)

        select_wallet(dict(alice, ApplicationID=app))
        verify_request(app, "privatetransfer", *args, "--to", address, "-a", amount(transfer, decimals) + suffix,
                       expected=r"^Private transfer completed successfully$")
        private[app, symbol] = deposit - transfer, transfer
        snapshot(f"Transfer {app} {symbol}", app, user_count=2)

    for app, symbol, _, _, units in payments:
        _, decimals, args = assets[symbol]
        select_wallet(dict(bob, ApplicationID=app))
        value = amount(units, decimals) + (" ETH" if symbol == "ETH" else "")
        refund = withdraw(app, address, value, *args)
        left, right = private[app, symbol]
        private[app, symbol] = left, right - units
        due[symbol] += units
        due["ETH"] += refund
        print(f"Withdrawal {app} {symbol} refunded {refund} wei")
        snapshot(f"Withdraw {app} {symbol}", app)

    select_wallet(dict(bob, ApplicationID=first))
    claim(address, processor, due["USDC"], token)
    paid_usdc = due["USDC"]
    due["USDC"] = 0
    snapshot("Claim USDC")
    select_wallet(dict(bob, ApplicationID=second))
    claim(address, processor, due["ETH"])
    due["ETH"] = 0
    snapshot("Claim ETH")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, TypeError, LookupError, AttributeError):
        raise SystemExit("Invalid multi-app fixture or unexpected local service response") from None
