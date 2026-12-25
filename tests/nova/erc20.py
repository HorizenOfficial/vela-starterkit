"""Exercise the released Nova wallet with Vela's MockERC20 on local Anvil."""

import re
import sys
import time
from functools import lru_cache
from pathlib import Path

from wallet import (
    ACCOUNT, ETH, check_chain, claim, cli, empty_claim, events, pending, private_balance, rpc, run_wallet,
    select_wallet, setup_wallets, submitted, verify_request, withdraw,
)

SUPPLY = 10_000_000
DEPOSIT = 1_234_567
TRANSFER = 654_321
WITHDRAW = 400_001
TO_BOB = 123_456
USDC = ("--token", "USDC")
NATIVE = "0x" + "00" * 20


def check(label, actual, expected):
    if actual != expected:
        raise SystemExit(f"{label}: expected {expected}, got {actual}")


def amount(units, decimals=6):
    whole, fraction = divmod(units, 10**decimals)
    return f"{whole}.{fraction:0{decimals}d}".rstrip("0").rstrip(".")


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


def mixed_claims(processor, token, alice, bob, address, balances):
    """Keep both assets in one app and settle two pairs of partial withdrawals."""
    app = alice["ApplicationID"]
    alice_eth = 4 * ETH // 10
    bob_eth = 6 * ETH // 10
    bob_usdc = TRANSFER
    paid_usdc = 0

    def snapshot(stage, eth_due, usdc_due):
        balances(stage, SUPPLY - DEPOSIT, paid_usdc, DEPOSIT - TRANSFER, bob_usdc, usdc_due)
        custody = alice_eth + bob_eth
        check("app ETH custody", read(processor, "appCustody(uint64,address)", int(app), NATIVE), custody)
        check("total ETH custody", read(processor, "totalAppCustody(address)", NATIVE), custody)
        for wallet, owner, private, due in (
            (alice, ACCOUNT, alice_eth, alice_due),
            (bob, address, bob_eth, eth_due),
        ):
            select_wallet(wallet)
            public = int(rpc("eth_getBalance", owner, "latest"), 16)
            cli("getpublicbalance", expected=rf"^{re.escape(amount(public, 18))} ETH$")
            private_balance(amount(private, 18))
            check("pending ETH", read(processor, "pendingClaims(address,address)", NATIVE, owner), due)
            check("wallet pending ETH", pending(), due)
        print(f"{stage} (wei): custody={custody} pending={eth_due}")

    # The same two wallets already hold private USDC. ETH operations must
    # leave their USDC balances and the processor's token holdings intact.
    select_wallet(alice)
    verify_request(app, "deposit", "-a", "1 ETH", expected=r"^Deposit completed successfully$")
    private_balance("1")
    balances("ETH deposit", SUPPLY - DEPOSIT, 0, DEPOSIT - TRANSFER, TRANSFER, 0)
    select_wallet(alice)
    verify_request(app, "privatetransfer", "--to", address, "-a", "0.6 ETH",
                   expected=r"^Private transfer completed successfully$")
    alice_due = pending()  # Bob's transactions must not affect Alice's refunds.
    select_wallet(bob)
    eth_due = pending()  # Registration can leave a fee refund.
    snapshot("ETH transfer", eth_due, 0)

    for order, wei, units in (
        (("USDC", "ETH"), 4 * ETH // 10, WITHDRAW),
        (("ETH", "USDC"), 15 * ETH // 100, 200_003),
    ):
        print("Claim order:", " then ".join(order))
        usdc_due = 0
        for symbol in ("ETH", "USDC"):
            select_wallet(bob)
            args = () if symbol == "ETH" else USDC
            value = amount(wei, 18) + " ETH" if symbol == "ETH" else amount(units)
            refund = withdraw(app, address, value, *args)
            if symbol == "ETH":
                bob_eth -= wei
                eth_due += wei
            else:
                bob_usdc -= units
                usdc_due = units
            eth_due += refund
            print(f"{symbol} withdrawal refunded {refund} wei")
            snapshot(f"Withdraw {symbol}", eth_due, usdc_due)

        for symbol in order:
            select_wallet(bob)
            if symbol == "USDC":
                claim(address, processor, usdc_due, token)
                paid_usdc += usdc_due
                usdc_due = 0
            else:
                claim(address, processor, eth_due)
                eth_due = 0
            snapshot(f"Claim {symbol}", eth_due, usdc_due)


def main(processor, authenticator, mode=None):
    if mode not in (None, "--mixed"):
        raise SystemExit("Unknown token test mode")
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
    if mode == "--mixed":
        return mixed_claims(processor, token, alice, bob, address, balances)

    select_wallet(bob)
    baseline = pending()
    refund = withdraw(app, address, amount(WITHDRAW), *USDC)
    remaining = TRANSFER - WITHDRAW
    balances("Withdraw", public, 0, left, remaining, WITHDRAW)
    select_wallet(bob)
    refund_balance = pending()
    check("ETH fee refund on USDC withdrawal", refund_balance, baseline + refund)
    claim(address, processor, WITHDRAW, token)
    check("pending ETH after USDC claim", pending(), refund_balance)
    balances("Claim", public, WITHDRAW, left, remaining, 0)

    # Alice pays the request fee, but only Bob can claim the withdrawn USDC.
    select_wallet(alice)
    alice_due = pending()
    refund = withdraw(app, address, amount(TO_BOB), *USDC)
    left -= TO_BOB
    balances("Alice withdraws to Bob", public, WITHDRAW, left, remaining, TO_BOB)
    select_wallet(alice)
    empty_claim(ACCOUNT, "USDC")
    check("Alice's ETH refund", pending(), alice_due + refund)
    print("Verified sender cannot claim Bob's USDC and sent no claim transaction")
    select_wallet(bob)
    check("Bob's pending ETH before claim", pending(), refund_balance)
    claim(address, processor, TO_BOB, token)
    check("Bob's pending ETH after claim", pending(), refund_balance)
    select_wallet(alice)
    check("Alice's pending ETH after Bob's claim", pending(), alice_due + refund)
    balances("Recipient claim", public, WITHDRAW + TO_BOB, left, remaining, 0)


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, TypeError, LookupError, AttributeError):
        raise SystemExit("Invalid ERC-20 fixture or unexpected local service response") from None
