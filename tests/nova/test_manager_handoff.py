"""Exercise the USDC manager handoff and cleanup without starting a stack."""

from contextlib import redirect_stdout
import io
import unittest

from usdc_recovery import recover_usdc


class ManagerHandoffTests(unittest.TestCase):
    def setUp(self):
        self.steps = []

    def drive(self, fail=None, exit_code="0"):
        def compose(*args, **kwargs):
            if args[0] in ("pause", "unpause"):
                self.assertEqual(args[1:], ("manager",))
                step = args[0]
            elif "--detach" in args:
                self.assertEqual(args[-2:], ("processor", "auth"))
                step = "start"
            elif args[3] == "timeout":
                step = "wait " + args[-1]
            elif args[3] == "touch":
                step = "signal " + args[-1]
            elif args[3] == "cat":
                step = "read " + args[-1]
            else:
                self.assertEqual(kwargs["payload"], b"payload")
                step = "unpack"
            self.steps.append(step)
            if step == fail:
                raise RuntimeError("interrupted test")
            return exit_code if step == "read exit-code" else ""

        with redirect_stdout(io.StringIO()):
            recover_usdc(compose, b"payload", "processor", "auth")

    def test_same_process_resumes_only_after_manager_restarts(self):
        self.drive()
        expected = ["unpack", "start"]
        for phase in ("deposit", "transfer"):
            expected.extend([
                f"wait {phase}.ready", "pause", f"signal {phase}.submit",
                f"wait {phase}.timeout", "unpause", f"signal {phase}.resume",
            ])
        self.assertEqual(self.steps, expected + ["wait finished", "read exit-code", "read recovery.log"])

    def test_interruption_unpauses_manager_without_releasing_continuation(self):
        for step in ("pause", "signal deposit.submit", "wait deposit.timeout", "wait transfer.timeout"):
            self.steps.clear()
            with self.subTest(step=step), self.assertRaisesRegex(RuntimeError, "interrupted test"):
                self.drive(fail=step)
            self.assertEqual(self.steps[-3:], [step, "unpause", "read recovery.log"])

    def test_failed_process_cannot_pass_even_after_last_resume(self):
        with self.assertRaisesRegex(RuntimeError, "USDC recovery failed"):
            self.drive(exit_code="1")
        self.assertEqual(self.steps[-1], "read recovery.log")
