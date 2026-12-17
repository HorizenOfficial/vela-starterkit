"""Check app-scoped balances and address-scoped payouts on one local processor."""

import re
import sys

from erc20 import NATIVE, SUPPLY, USDC, amount, calldata, check, deploy_token, read, send
from wallet import (
    ACCOUNT, ETH, check_chain, claim, cli, deploy_app, events, pending, register,
    select_wallet, setup_wallets, submitted, verify_request, withdraw,
)


def check_requests(previous, stage, changed_app):
    """Only the targeted app can gain a request. Events must stay with that app."""
    seen = set()
    for app, before in previous.items():
        data = events(app)
        ids = submitted(data)
        check(f"{stage} app {app} new requests", len(ids - before), int(app == changed_app))
        check(f"{stage} app {app} lost requests", before - ids, set())
        if seen & ids:
            raise SystemExit(f"{stage}: request ID shared by multiple apps")
        for key in ("requestCompleteds", "userEvents"):
            if any(row["requestId"] not in ids for row in data[key]):
                raise SystemExit(f"{stage}: {key} without a submission in app {app}")
        seen.update(ids)
        previous[app] = ids


def main(processor, authenticator):
    check_chain(processor, authenticator)
    token = deploy_token(processor)
    alice, bob, address, first = setup_wallets(processor, authenticator, token)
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
    requests = {app: submitted(events(app)) for app in apps}
    select_wallet(bob)
    due = {"ETH": pending(), "USDC": 0}
    paid_usdc = 0
    alice_public = SUPPLY

    def snapshot(stage, changed_app=None):
        check_requests(requests, stage, changed_app)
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
        check("USDC pending", read(processor, "totalPendingClaims(address)", token), due["USDC"])
        check("USDC allowance", read(token, "allowance(address,address)", ACCOUNT, processor), 0)

    # Interleave the apps and use different amounts so a swapped ID cannot pass.
    payments = (
        (first, "ETH", ETH, 6 * ETH // 10, 4 * ETH // 10),
        (second, "USDC", 2_345_678, 1_234_567, 700_002),
        (second, "ETH", 7 * ETH // 10, 3 * ETH // 10, 12 * ETH // 100),
        (first, "USDC", 1_234_567, 654_321, 400_001),
    )
    snapshot("Registered")
    for app, symbol, deposit, transfer, _ in payments:
        _, decimals, args = assets[symbol]
        suffix = " ETH" if symbol == "ETH" else ""
        if symbol == "USDC":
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
        snapshot(f"Transfer {app} {symbol}", app)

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
