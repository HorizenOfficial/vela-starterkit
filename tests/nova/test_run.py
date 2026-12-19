"""Verify image selection and failure reporting without starting a Docker project."""

import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import run


class CleanupTests(unittest.TestCase):
    def exercise(self, primary=None, cleanup=None, remaining=False):
        calls = []

        def docker(*args, step=None, **kwargs):
            if args[0] == "context":
                return "unix:///local"
            calls.append(step)
            if step == "compose config":
                return '{"services":{"deployer":{"environment":{"PRIVATE_KEY":"dummy"}}}}'
            if step == "compose exec" and "nova-test" in args and primary:
                raise primary
            if step == "compose exec" and "manager" in args:
                return "CHAIN_PROCESSOR_ADDRESS=0x" + "1" * 40 + "\nCHAIN_TEEAUTHENTICATOR_ADDRESS=0x" + "2" * 40
            if step == "compose down" and cleanup:
                raise cleanup

        out, err = io.StringIO(), io.StringIO()
        with patch.object(run, "docker", docker), patch.object(run, "preflight"), \
                patch.object(run, "wallet_payload"), patch.object(run, "has_resources", side_effect=[False, remaining]), \
                patch.object(run.signal, "signal"), patch.dict(run.ENV), patch.object(sys, "argv", ["run.py", "."]), \
                redirect_stdout(out), redirect_stderr(err):
            with self.assertRaises((RuntimeError, KeyboardInterrupt)) as raised:
                run.main()
        self.assertEqual(calls.count("compose down"), 1)
        self.assertNotIn("PASS:", out.getvalue())
        return raised.exception, err.getvalue()

    def test_primary_failure_survives_cleanup_failure(self):
        for primary in (RuntimeError("wallet timed out"), KeyboardInterrupt()):
            with self.subTest(primary=type(primary)):
                error, diagnostic = self.exercise(primary, RuntimeError("down failed"))
                self.assertIs(error, primary)
                self.assertIn("down failed", diagnostic)
                self.assertIn("nova-smoke-", diagnostic)

    def test_remaining_resources_reported_alongside_primary_failure(self):
        primary = RuntimeError("wallet timed out")
        error, diagnostic = self.exercise(primary, remaining=True)
        self.assertIs(error, primary)
        self.assertIn("Resources remain", diagnostic)

    def test_cleanup_failure_alone_fails_run(self):
        error, _ = self.exercise(cleanup=RuntimeError("down failed"))
        self.assertIn("down failed", str(error))
        self.assertIn("nova-smoke-", str(error))


class ImageVersionTests(unittest.TestCase):
    def configured_tag(self, *args):
        seen = []

        def docker(*command, step=None, **kwargs):
            if command[0] == "context":
                return "unix:///local"
            self.assertEqual(step, "compose config")
            seen.append(run.ENV.get("VELA_IMAGE_TAG"))
            raise RuntimeError("stop before starting services")

        with patch.object(run, "docker", docker), patch.dict(run.ENV), \
                patch.object(sys, "argv", ["run.py", "artifacts", *args]):
            with self.assertRaisesRegex(RuntimeError, "stop before starting services"):
                run.main()
        return seen

    def test_default_uses_starter_kit_config(self):
        with patch.dict(run.os.environ, {"VELA_IMAGE_TAG": "latest"}):
            self.assertEqual(self.configured_tag(), [None])

    def test_explicit_tag_reaches_compose(self):
        for tag in ("v0.3.0", "v0.4.0"):
            with self.subTest(tag=tag):
                self.assertEqual(self.configured_tag("--mixed", "--vela-version", tag), [tag])

    def test_unsupported_tag_stops_before_docker(self):
        with patch.object(run, "docker") as docker, redirect_stderr(io.StringIO()), \
                patch.object(sys, "argv", ["run.py", "artifacts", "--vela-version", "latest"]):
            with self.assertRaises(SystemExit) as exc:
                run.main()
        self.assertEqual(exc.exception.code, 2)
        docker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
