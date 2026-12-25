"""Check indexed payment counts without Docker or a wallet process."""

import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import wallet


def snapshot(request, submissions=1, completions=1, users=1):
    row = {"requestId": request}
    return {
        "requestSubmitteds": [row] * submissions,
        "requestCompleteds": [dict(row, status=0, errorCode=0, applicationFees="35")] * completions,
        "userEvents": [dict(row, id=f"{request}-{i}") for i in range(users)],
    }


class PaymentEventTests(unittest.TestCase):
    request = "0x" + "ab" * 32

    def verify(self, command, *updates, invoice=None):
        before = snapshot("0x" + "cd" * 32, users=2)
        responses = [before] + [
            {key: values + update[key] for key, values in before.items()} | {"appEvents": update.get("appEvents", [])}
            for update in updates
        ]
        with patch.object(wallet, "events", side_effect=responses), patch.object(wallet, "cli") as cli, \
                patch.object(wallet.time, "monotonic", side_effect=[*range(len(responses)), 31]), \
                patch.object(wallet.time, "sleep"), redirect_stdout(io.StringIO()):
            fee = wallet.verify_request("123", command, expected="success", invoice_receipt=invoice)
        cli.assert_called_once()
        return fee

    def test_wait_for_one_submission_and_completion(self):
        for command in ("deposit", "withdraw"):
            with self.subTest(command=command):
                self.assertEqual(self.verify(
                    command, snapshot(self.request, 0, 0, 0), snapshot(self.request, 1, 0, 0),
                    snapshot(self.request),
                ), 35)

    def test_reject_duplicate_payment_events(self):
        for command in ("deposit", "withdraw", "privatetransfer"):
            users = 2 if command == "privatetransfer" else 1
            for counts in ((2, 1, users), (1, 2, users), (1, 1, users + 1)):
                with self.subTest(command=command, counts=counts), self.assertRaises(SystemExit):
                    self.verify(command, snapshot(self.request, *counts))

    def test_transfer_requires_both_events_even_without_an_invoice(self):
        with self.assertRaises(SystemExit):
            self.verify("privatetransfer", snapshot(self.request))
        self.assertEqual(self.verify("privatetransfer", snapshot(self.request, users=2)), 35)

    def test_reject_a_repeated_transfer_log_even_when_the_count_matches(self):
        update = snapshot(self.request, users=2)
        update["userEvents"][1] = update["userEvents"][0].copy()
        with self.assertRaisesRegex(SystemExit, "user event ID"):
            self.verify("privatetransfer", update)

    def test_reject_missing_event_id_and_reuse_from_a_previous_payment(self):
        for event_id in (None, "", "0x" + "cd" * 32 + "-0"):
            update = snapshot(self.request)
            if event_id is None:
                del update["userEvents"][0]["id"]
            else:
                update["userEvents"][0]["id"] = event_id
            with self.subTest(event_id=event_id), self.assertRaisesRegex(SystemExit, "user event ID"):
                self.verify("deposit", update)

    def test_reject_a_credit_for_an_unrelated_id(self):
        update = snapshot(self.request)
        update["userEvents"].append({"requestId": "0x" + "ee" * 32, "id": "unrelated"})
        with self.assertRaises(SystemExit):
            self.verify("deposit", update)

    def test_invoice_still_requires_a_unique_matching_receipt(self):
        update = snapshot(self.request, users=2)
        receipt = {"requestId": self.request, "eventSubType": "invoice"}
        self.assertEqual(self.verify("privatetransfer", dict(update, appEvents=[receipt]), invoice="invoice"), 35)
        for receipts in ([], [receipt, receipt], [dict(receipt, eventSubType="wrong")]):
            with self.subTest(receipts=receipts), self.assertRaises(SystemExit):
                self.verify("privatetransfer", dict(update, appEvents=receipts), invoice="invoice")


if __name__ == "__main__":
    unittest.main()
