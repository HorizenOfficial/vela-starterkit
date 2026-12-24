"""Verify the guide and mock USDC recovery launcher without starting Docker."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
from pathlib import Path
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import confirmations
import run


class UsdcRecoveryTests(unittest.TestCase):
    binding = b'Bin: "0x12ab"\n'
    processor, auth = "0x" + "1" * 40, "0x" + "2" * 40

    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        (self.root / "MockERC20.go").write_bytes(self.binding.replace(b"\n", b"\r\n"))
        for name in ("nova_client.mjs", "confirmations.mjs", "usdc_recovery.mjs", "rpc_disconnect.mjs",
                     "ethers/dist/ethers.min.js", "@horizen/vela-common-ts/dist/index.js"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())

    def test_incompatible_options_stop_before_docker(self):
        for mode, other_mode in (
            ("--usdc-recovery", "--usdc-rpc-recovery"),
            ("--usdc-rpc-recovery", "--usdc-recovery"),
        ):
            for other in (["--stop-authority"], ["--erc20"], ["--confirmations", "guide", "ts"],
                          [other_mode, "guide", "ts"]):
                args = ["run.py", ".", mode, "guide", "typescript", *other]
                with self.subTest(mode=mode, other=other), patch.object(sys, "argv", args), \
                        patch.object(run, "docker") as docker, redirect_stderr(io.StringIO()), \
                        self.assertRaises(SystemExit) as raised:
                    run.main()
                self.assertEqual(raised.exception.code, 2)
                docker.assert_not_called()

    def launch(self, mode, payments, expect_start=True):
        args = ["run.py", str(self.root), mode, "guide.md", str(self.root / "typescript")]
        recovery = Mock()
        captured = {}

        def docker(*command, step=None, **options):
            if command[0] == "context":
                return "unix:///local"
            profile = command.index("--profile")
            self.assertEqual(command[profile + 1], "confirmations")
            if step == "compose config":
                return "{}"
            if step == "compose up":
                self.assertTrue(expect_start, "invalid input reached compose up")
            self.assertNotIn(step, ("compose pause", "compose unpause"))
            if "manager" in command:
                return f"CHAIN_PROCESSOR_ADDRESS={self.processor}\nCHAIN_TEEAUTHENTICATOR_ADDRESS={self.auth}"
            if "node-test" in command:
                self.assertNotIn("--detach", command)
                self.assertNotIn("payload", captured)
                if mode == "--usdc-rpc-recovery":
                    self.assertEqual(command[-4:], ("test", self.processor, self.auth, "rpc"))
                    self.assertIn(
                        'timeout 650 node --experimental-global-webcrypto usdc_recovery.mjs "$@"', command[-5]
                    )
                    self.assertEqual(options["stage"], ("Node USDC RPC recovery test", 650))
                else:
                    self.assertEqual(mode, "--confirmations")
                    self.assertEqual(command[-2:], (self.processor, self.auth))
                    self.assertIn("confirmations.mjs", command[-4])
                captured["payload"] = options["payload"]

        with patch.dict(sys.modules, {"usdc_recovery": recovery}), patch.object(sys, "argv", args), \
                patch.dict(run.ENV), patch.object(run.signal, "signal"), \
                patch.object(run, "docker", docker), patch.object(run, "preflight"), \
                patch.object(run, "has_resources", return_value=False), redirect_stdout(io.StringIO()), \
                patch.object(run, "release_files", return_value={"payment_app.wasm": b"wasm"}), \
                patch.object(run, "MOCK_SHA256", hashlib.sha256(self.binding).hexdigest()), \
                patch.object(confirmations, "__file__", str(self.root / "confirmations.py")), \
                patch.object(confirmations, "compile_guide", return_value=payments):
            run.main()
        if mode == "--usdc-recovery":
            recovery.recover_usdc.assert_called_once()
            compose, payload, processor, auth = recovery.recover_usdc.call_args.args
            self.assertTrue(callable(compose))
            self.assertEqual((processor, auth), (self.processor, self.auth))
        else:
            recovery.recover_usdc.assert_not_called()
            payload = captured["payload"]
        with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
            return {member.name: archive.extractfile(member).read() for member in archive}

    def test_modes_share_client_and_payments_but_ship_only_the_selected_script(self):
        payments = b"export class PaymentTimeout extends ConfirmationTimeout {}"
        base = self.launch("--confirmations", payments)
        self.assertEqual(base["payments.js"], payments)
        self.assertEqual(base["nova_client.mjs"], b"nova_client.mjs")
        self.assertEqual(base.pop("confirmations.mjs"), b"confirmations.mjs")
        self.assertNotIn("mock.hex", base)
        self.assertNotIn("usdc_recovery.mjs", base)
        self.assertNotIn("rpc_disconnect.mjs", base)
        expected = {**base, "mock.hex": b"0x12ab", "usdc_recovery.mjs": b"usdc_recovery.mjs"}
        self.assertEqual(self.launch("--usdc-recovery", payments), expected)

    def test_only_rpc_recovery_ships_the_disconnect_helper(self):
        payments = b"export class PaymentTimeout {}\nexport class PaymentInterrupted {}"
        normal = self.launch("--usdc-recovery", payments)
        self.assertNotIn("rpc_disconnect.mjs", normal)
        rpc = self.launch("--usdc-rpc-recovery", payments)
        self.assertEqual(rpc.pop("rpc_disconnect.mjs"), b"rpc_disconnect.mjs")
        self.assertEqual(rpc, normal)

    def test_only_rpc_recovery_requires_payment_interrupted(self):
        legacy = b"export class PaymentTimeout {}\nexport class PaymentInterruptedError {}"
        self.assertEqual(self.launch("--usdc-recovery", legacy)["payments.js"], legacy)
        with self.assertRaisesRegex(ValueError, "--usdc-rpc-recovery.*PaymentInterrupted"):
            self.launch("--usdc-rpc-recovery", legacy, expect_start=False)

    def test_missing_export_blocks_only_recovery(self):
        legacy = b"export class PaymentTimeoutError {}"
        self.assertEqual(self.launch("--confirmations", legacy)["payments.js"], legacy)
        for mode in ("--usdc-recovery", "--usdc-rpc-recovery"):
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "PaymentTimeout"):
                self.launch(mode, legacy, expect_start=False)

    def test_refuse_modified_binding(self):
        (self.root / "MockERC20.go").write_bytes(self.binding + b"modified")
        for mode in ("--usdc-recovery", "--usdc-rpc-recovery"):
            with self.subTest(mode=mode), self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch for MockERC20.go"):
                self.launch(mode, b"export class PaymentTimeout {}", expect_start=False)


if __name__ == "__main__":
    unittest.main()
