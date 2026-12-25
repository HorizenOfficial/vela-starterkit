"""Guard the deposit recovery scenario against false positives and cleanup failures."""

import hashlib
import unittest
from subprocess import CompletedProcess
from unittest.mock import Mock, call, patch

import deposit_recovery as recovery
import run


class RecoveryTests(unittest.TestCase):
    request = "0x" + "ab" * 32

    def test_require_the_wallet_timeout_and_single_request_id(self):
        message = ("Error: Deposit: request submitted but not confirmed "
                   "(polling timeout expired while waiting for confirmation from Vela). "
                   f"Request ID: {self.request[2:]}. Check its status before retrying\n")
        waiting = "Waiting for confirmation from Vela...\n"
        self.assertEqual(recovery.timeout_id(CompletedProcess([], 1, waiting, message)), self.request)
        for status, output, error in [
            (0, "", message), (1, "", message * 2), (1, "", message.replace(self.request[2:], "")),
            (1, "Error getting request completion event", message), (1, "Deposit completed successfully", message),
        ]:
            with self.subTest(status=status, output=output, error=error), self.assertRaises(SystemExit):
                recovery.timeout_id(CompletedProcess([], status, waiting + output, error))

    def test_reject_duplicate_missing_or_mismatched_events(self):
        row = dict(requestId=self.request, status=0, errorCode=0, applicationFees="35", id="deposit-log")
        data = dict(requestSubmitteds=[row], requestCompleteds=[row], userEvents=[row])
        state = dict(request=self.request, before={field: [] for field in data})
        self.assertEqual(recovery.verify_events(state, data, True), 35)
        for field in data:
            for rows in ([], [row, row], [dict(row, requestId="0x" + "cd" * 32)]):
                with self.subTest(field=field, rows=rows), self.assertRaises(SystemExit):
                    recovery.verify_events(state, {**data, field: rows}, True)
        with self.assertRaises(SystemExit):
            recovery.verify_events(state, data, False)
        for field in ("status", "errorCode"):
            with self.subTest(field=field), self.assertRaises(SystemExit):
                recovery.verify_events(state, dict(data, requestCompleteds=[{**row, field: 1}]), True)

    def test_contract_completion_must_match_the_indexed_fee_and_status(self):
        state = dict(request=self.request, app="1", processor="processor", block=10)
        success = {"data": "0x" + f"{35:064x}" + "0" * 128}
        failure = {"data": "0x" + f"{35:064x}{1:064x}{0:064x}"}
        with patch.object(recovery, "rpc", side_effect=["signature", []]):
            recovery.check_completion(state)
        with patch.object(recovery, "rpc", side_effect=["signature", [success]]):
            recovery.check_completion(state, 35)
        for logs, fee in (([success], None), ([], 35), ([success, success], 35), ([success], 34), ([failure], 35)):
            with self.subTest(logs=logs, fee=fee), patch.object(recovery, "rpc", side_effect=["signature", logs]):
                with self.assertRaises(SystemExit):
                    recovery.check_completion(state, fee)

    def test_resume_manager_even_if_submission_fails(self):
        compose = Mock(side_effect=[None, RuntimeError("interrupted"), None])
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            run.recover_deposit(compose)
        self.assertEqual(compose.call_count, 3)
        self.assertEqual(compose.call_args_list[0], call("pause", "manager"))
        self.assertEqual(compose.call_args_list[-1], call("unpause", "manager"))

    def test_interrupted_pause_preserves_the_original_failure(self):
        compose = Mock(side_effect=[KeyboardInterrupt(), RuntimeError("resume failed")])
        with patch.object(run.sys, "stderr"), self.assertRaises(KeyboardInterrupt):
            run.recover_deposit(compose)
        self.assertEqual(compose.call_args_list, [call("pause", "manager"), call("unpause", "manager")])

    def test_pin_local_wallet_for_recovery_only(self):
        wallet = Mock()
        wallet.read_bytes.return_value = b"local"
        digest = hashlib.sha256(b"local").hexdigest()
        with patch.object(run, "release_files", side_effect=lambda _: {"novaw-linux": b"release"}), \
                patch.object(run, "archive_files", side_effect=lambda files: files):
            self.assertEqual(run.wallet_payload(None, "")["novaw-linux"], b"release")
            with patch.object(run, "Path", return_value=wallet):
                with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
                    run.wallet_payload(None, "", recovery=("wallet", "0" * 64))
                files = run.wallet_payload(None, "", recovery=("wallet", digest))
            self.assertEqual(files["novaw-linux"], b"local")
