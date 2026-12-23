"""Verify Nova balance and transaction reports on the isolated Starter Kit chain."""

import base64
import json
import re
import sys
import time
from pathlib import Path

from erc20 import NATIVE, calldata, check, read, send
from wallet import (
    ACCOUNT, ETH, check_chain, cli, events, invoice_transfer, pending, private_balance,
    register_funded_wallet, select_wallet, setup_wallets, submitted, verify_request, withdraw,
)


def authorize(processor, app, auditor):
    registry = f"0x{read(processor, 'authorityRegistry()'):040x}"
    checker = f"0x{read(registry, 'defaultAuthorityContract()'):040x}"
    check("default authority owner", read(checker, "owner()"), int(ACCOUNT, 16))
    allowed = "checkAuthorityIsAllowed(uint256,address)"
    check("initial authority status", read(registry, allowed, int(app), auditor), 0)
    send("grant report authority", checker, calldata("addAllowedAuthority(uint256,address)", int(app), auditor))
    check("registered authority", read(registry, allowed, int(app), auditor), 1)


def check_encrypted_copy(app, auditor, request, report_id, expected):
    """Compare decryptreport output with the default download of the same request."""
    path = Path(request + ".enc.json")
    if path.exists():
        raise SystemExit("Encrypted report destination already exists")
    cli("downloadreport", "--report-id", report_id, "--decrypt=false", "--dest", str(path),
        expected=rf"^Report saved to {re.escape(str(path))}$")
    original = path.read_bytes()
    envelope = json.loads(original)
    check("encrypted report fields", set(envelope), {"applicationId", "reportId", "authority", "encryptedReport"})
    check("encrypted application ID", envelope["applicationId"], app)
    check("encrypted report ID", envelope["reportId"], request)
    check("encrypted authority", envelope["authority"].lower(), auditor.lower())
    if not base64.b64decode(envelope["encryptedReport"], validate=True):
        raise SystemExit("Missing encrypted report data")

    # The envelope uses 0x-prefixed IDs, while the CLI prints plain hex.
    hex_id = re.escape(request[2:])
    match = cli(
        "decryptreport", "--path", str(path),
        expected=(rf"^Application Id: {app}\nReport Id: (?:0x)?{hex_id}\n"
                  rf"Request Id: (?:0x)?{hex_id}\nReport Data: (.+)$"),
    )
    if json.loads(match[1]) != expected:
        raise SystemExit("Manual decryption differs from the default download")
    if path.read_bytes() != original:
        raise SystemExit("decryptreport modified the encrypted file")
    print("Verified encrypted file, separate decryption and unchanged ciphertext")


def report(app, auditor, kind, *args, encrypted_copy=False):
    before = submitted(events(app))
    match = cli(
        "requestreport", "--report-type", kind, *args,
        expected=rf"^Deanonymization request completed successfully\. Report id: {app}_(?:0x)?([0-9a-fA-F]{{64}})$",
    )
    request = "0x" + match[1].lower()

    # Report requests produce a completion and a report file, without a user event.
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        data = events(app)
        rows = [row for row in data["requestCompleteds"] if row["requestId"] == request]
        if rows and request in submitted(data):
            check("new report submission", submitted(data) - before, {request})
            check("report completions", len(rows), 1)
            check("report status", (rows[0]["status"], rows[0]["errorCode"]), (0, 0))
            break
        time.sleep(1)
    else:
        raise SystemExit("Missing indexed completion for the requested report")

    # Use both accepted ID formats. Never reuse a previous download.
    path = Path(request + ".json")
    if path.exists():
        raise SystemExit("Report destination already exists")
    report_id = match[1] if kind == "balances" else f"{app}_{match[1]}"
    cli("downloadreport", "--report-id", report_id, "--dest", str(path),
        expected=rf"^Report saved to {re.escape(str(path))}$")
    payload = json.loads(path.read_text(encoding="utf-8"))
    check("application ID", payload["applicationId"], app)
    check("request ID", payload["requestId"], request)
    check("authority", payload["authority"].lower(), auditor.lower())
    if encrypted_copy:
        check_encrypted_copy(app, auditor, request, report_id, payload["reportData"])
        check("downloads submitted no requests", submitted(events(app)), before | {request})
    print("Verified", kind, request, "status=0 errorCode=0")
    return payload["reportData"]


def check_eth(balances, expected):
    check("report tokens", set(balances), {NATIVE})
    check("reported wei", int(balances[NATIVE], 16), expected)


def check_balances(data, expected):
    check("payment nonce", data["nonce"], 3)
    check("report accounts", set(data["accounts"]), set(expected))
    for address, amount in expected.items():
        account = data["accounts"][address]
        check("account address", account["address"], address)
        check_eth(account["balances"], amount)


def check_history(rows, expected):
    check("transaction count", len(rows), len(expected))
    for row, (nonce, kind, sender, recipient, amount, invoice) in zip(rows, expected):
        check("nonce", row["nonce"], nonce)
        check("transaction type", row["type"], kind)
        check("sender", row["from"], sender)
        check("recipient", row["to"], recipient)
        check("asset", row["tokenAddress"], NATIVE)
        check("transaction wei", int(row["amount"], 16), amount)
        check("invoice", row.get("invoice_id"), invoice)
        if type(row["timestamp"]) is not int or row["timestamp"] <= 0:
            raise SystemExit(f"Invalid transaction timestamp: {row['timestamp']}")


def check_transfer_windows(history, sender, recipient, sent, received):
    # Unix-second filters include every payment at the boundary, in nonce order.
    middle = sent[1]["timestamp"]
    since = [row for row in sent if row["timestamp"] >= middle]
    until = [row for row in received if row["timestamp"] <= middle]
    exact = [row for row in received if row["timestamp"] == middle]
    check("inclusive start", history(sender, "--from-timestamp", str(middle)), since)
    check("inclusive end", history(recipient, "--to-timestamp", str(middle)), until)
    check("one second", history(recipient, "--from-timestamp", str(middle), "--to-timestamp", str(middle)), exact)


def main(processor, authenticator):
    check_chain(processor, authenticator)
    alice, bob, address, app = setup_wallets(processor, authenticator)
    auditor_wallet, auditor = register_funded_wallet(alice)
    authorize(processor, app, auditor)

    def custody(expected):
        check("app custody", read(processor, "appCustody(uint64,address)", int(app), NATIVE), expected)

    select_wallet(alice)
    deposit_started = int(time.time())
    verify_request(app, "deposit", "-a", "1 ETH", expected=r"^Deposit completed successfully$")
    deposit_finished = int(time.time())
    custody(ETH)
    invoice = invoice_transfer(app, processor, alice, bob, address)
    transfer_finished = int(time.time())
    custody(ETH)
    select_wallet(bob)
    previous_due = pending()
    refund = withdraw(app, address, "0.4 ETH")
    withdrawal_finished = int(time.time())
    due = previous_due + 4 * ETH // 10 + refund
    check("withdrawal and fee refund", pending(), due)
    private_balance("0.2")
    select_wallet(alice)
    private_balance("0.4")

    a, b = ACCOUNT, address.lower()
    balances = {a: 4 * ETH // 10, b: 2 * ETH // 10}
    custody(sum(balances.values()))
    print(f"Verified private balances and custody: {sum(balances.values())} wei, withdrawal refund: {refund} wei")
    select_wallet(auditor_wallet)
    snapshot = report(app, auditor, "balances", encrypted_copy=True)
    check_balances(snapshot, balances)

    def history(owner, *options):
        data = report(app, auditor, "tx_history", "--address", owner, *options,
                      encrypted_copy=not options and owner == a)
        check("history owner", data["address"], owner)
        check_eth(data["balances"], balances[owner])
        print("History", "Alice" if owner == a else "Bob", *options,
              "nonces", [row["nonce"] for row in data["transactions"]])
        return data["transactions"]

    sent, received = history(a), history(b)
    transfer = (2, "transfer", a, b, 6 * ETH // 10, invoice)
    check_history(sent, [(1, "deposit", a, a, ETH, None), transfer])
    check_history(received, [transfer, (3, "withdrawal", b, b, 4 * ETH // 10, None)])
    check("both sides of transfer", sent[1], received[0])
    start, middle, end = [row["timestamp"] for row in (sent[0], sent[1], received[1])]
    print("History in seconds:", start, middle, end)
    if not (deposit_started <= start <= deposit_finished <= middle <= transfer_finished <= end <= withdrawal_finished):
        raise SystemExit("Reported timestamps fall outside the observed payment windows")
    check_transfer_windows(history, a, b, sent, received)
    check("after last", history(b, "--from-timestamp", str(end + 1)), [])
    check("before first", history(a, "--to-timestamp", str(start - 1)), [])
    check("unchanged snapshot", report(app, auditor, "balances"), snapshot)
    select_wallet(alice)
    private_balance("0.4")
    select_wallet(bob)
    private_balance("0.2")
    check("unchanged pending withdrawal", pending(), due)
    custody(sum(balances.values()))
    print("Verified nine reports, inclusive filters, pending withdrawal and unchanged balances")


if __name__ == "__main__":
    main(*sys.argv[1:])
