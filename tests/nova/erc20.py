"""Exercise the released Nova wallet with Vela's MockERC20 on local Anvil."""

import re
import sys
import time
from functools import lru_cache
from pathlib import Path

from wallet import (
    ACCOUNT, check_chain, claim, cli, events, pending, rpc, run_wallet,
    select_wallet, setup_wallets, submitted, verify_request,
)

SUPPLY = 10_000_000
DEPOSIT = 1_234_567
TRANSFER = 654_321
WITHDRAW = 400_001
USDC = ("--token", "USDC")


def check(label, actual, expected):
    if actual != expected:
        raise SystemExit(f"{label}: expected {expected}, got {actual}")


def amount(units):
    return f"{units // 10**6}.{units % 10**6:06d}".rstrip("0").rstrip(".")


def word(value):
    if isinstance(value, str):
        value = int(value, 16)
    return f"{value:064x}"


@lru_cache(maxsize=None)
def selector(signature):
    return rpc("web3_sha3", "0x" + signature.encode().hex())[:10]


def calldata(signature, *args):
    return selector(signature) + "".join(map(word, args))


def read(contract, signature, *args):
    data = calldata(signature, *args)
    return int(rpc("eth_call", {"to": contract, "data": data}, "latest"), 16)


def send(label, to, data):
    tx = {"from": ACCOUNT, "data": data}
    if to:
        tx["to"] = to
    print("Sending", label)
    tx_hash = rpc("eth_sendTransaction", tx)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        receipt = rpc("eth_getTransactionReceipt", tx_hash)
        if receipt:
            check(label, int(receipt["status"], 16), 1)
            return receipt
        time.sleep(0.5)
    raise SystemExit(f"{label} was not mined")


def deploy_token(processor):
    # ABI constructor (string,string,uint8). Each short string occupies two
    # words after the three-word head: byte length and padded string.
    code = Path("mock.hex").read_text()
    args = word(96) + word(160) + word(6)
    for text in (b"Test USD Coin", b"USDC"):
        args += word(len(text)) + text.hex().ljust(64, "0")
    token = send("deploy MockERC20", None, code + args)["contractAddress"]
    check("decimals", read(token, "decimals()"), 6)
    allowlist = f"0x{read(processor, 'tokenAllowlist()'):040x}"
    check("initial allowlist", read(allowlist, "isAllowedToken(address)", token), 0)
    send("allow USDC", allowlist, calldata("addAllowedToken(address)", token))
    check("allowlist", read(allowlist, "isAllowedToken(address)", token), 1)
    send("mint 10 USDC", token, calldata("mint(address,uint256)", ACCOUNT, SUPPLY))
    return token


def rejected(app, value, reason, *, before_rpc=False):
    before = submitted(events(app))
    nonce = rpc("eth_getTransactionCount", ACCOUNT, "pending")
    result = run_wallet("deposit", *USDC, "-a", value)
    output = result.stdout + result.stderr
    if not re.search(reason, output) or "Deposit completed successfully" in output:
        raise SystemExit(f"Unexpected result for rejected deposit of {value} USDC")
    if submitted(events(app)) != before:
        raise SystemExit("Rejected deposit created a request")
    if before_rpc:
        check("invalid precision nonce", rpc("eth_getTransactionCount", ACCOUNT, "pending"), nonce)
    print("Verified rejected deposit of", value, "USDC")


def main(processor, authenticator):
    check_chain(processor, authenticator)
    token = deploy_token(processor)
    alice, bob, address, app = setup_wallets(processor, authenticator, token)

    def balances(stage, alice_public, bob_public, alice_private, bob_private, outstanding, allowance=0):
        custody = alice_private + bob_private
        check("total supply", read(token, "totalSupply()"), SUPPLY)
        check("Alice + Bob + custody + pending", alice_public + bob_public + custody + outstanding, SUPPLY)
        check("allowance", read(token, "allowance(address,address)", ACCOUNT, processor), allowance)
        check("processor", read(token, "balanceOf(address)", processor), custody + outstanding)
        check("app custody", read(processor, "appCustody(uint64,address)", int(app), token), custody)
        check("total custody", read(processor, "totalAppCustody(address)", token), custody)
        check("total pending", read(processor, "totalPendingClaims(address)", token), outstanding)
        for wallet, owner, public, private, due in (
            (alice, ACCOUNT, alice_public, alice_private, 0),
            (bob, address, bob_public, bob_private, outstanding),
        ):
            check("public USDC", read(token, "balanceOf(address)", owner), public)
            check("pending USDC", read(processor, "pendingClaims(address,address)", token, owner), due)
            select_wallet(wallet)
            cli("getpublicbalance", *USDC, expected=rf"^{re.escape(amount(public))} USDC$")
            cli("getpendingpayments", *USDC, expected=rf"^Pending claims: {re.escape(amount(due))} USDC$")
            pattern = rf"^{re.escape(amount(private))} USDC$"
            if private == 0:
                pattern += r"|^No USDC balance found in the last \d+ events\.$"
            cli("getprivatebalance", *USDC, expected=pattern)
        print(f"{stage} (micro-USDC): public={alice_public}/{bob_public} private={alice_private}/{bob_private}"
              f" custody={custody} pending={outstanding} allowance={allowance}")

    balances("Mint", SUPPLY, 0, 0, 0, 0)
    select_wallet(alice)
    rejected(app, "1.2345678", r"Error: invalid amount: too many decimal places", before_rpc=True)
    send("approve one unit short", token, calldata("approve(address,uint256)", processor, DEPOSIT - 1))
    rejected(app, amount(DEPOSIT),
             r"Error: sending request to deposit 1\.234567 USDC: (failed to submit transaction|transaction failed)")
    balances("Rejected deposits", SUPPLY, 0, 0, 0, 0, DEPOSIT - 1)

    select_wallet(alice)
    send("approve exact amount", token, calldata("approve(address,uint256)", processor, DEPOSIT))
    check("approval", read(token, "allowance(address,address)", ACCOUNT, processor), DEPOSIT)
    verify_request(app, "deposit", *USDC, "-a", amount(DEPOSIT), expected=r"^Deposit completed successfully$")
    public = SUPPLY - DEPOSIT
    balances("Deposit", public, 0, DEPOSIT, 0, 0)
    select_wallet(alice)
    verify_request(app, "privatetransfer", *USDC, "--to", address, "-a", amount(TRANSFER),
                   expected=r"^Private transfer completed successfully$")
    left = DEPOSIT - TRANSFER
    balances("Transfer", public, 0, left, TRANSFER, 0)
    select_wallet(bob)
    baseline = pending()
    verify_request(app, "withdraw", *USDC, "--to", address, "-a", amount(WITHDRAW), "-f", "100 wei",
                   expected=r"^Withdrawal completed successfully,")
    remaining = TRANSFER - WITHDRAW
    balances("Withdraw", public, 0, left, remaining, WITHDRAW)
    select_wallet(bob)
    refund_balance = pending()
    if not 0 <= refund_balance - baseline <= 100:
        raise SystemExit("Unexpected ETH fee refund on USDC withdrawal")
    claim(address, processor, WITHDRAW, token)
    check("pending ETH after USDC claim", pending(), refund_balance)
    balances("Claim", public, WITHDRAW, left, remaining, 0)


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, TypeError, LookupError, AttributeError):
        raise SystemExit("Invalid ERC-20 fixture or unexpected local service response") from None
