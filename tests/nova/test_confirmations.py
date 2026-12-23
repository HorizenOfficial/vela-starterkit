"""Check the TypeScript confirmation mode without running Docker."""

import io
import sys
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from confirmations import payment_source
import run


def example(name):
    return f"```typescript\nexport async function {name}() {{}}\n```\n"


class ConfirmationTests(unittest.TestCase):
    guide = "".join(example(name) for name in ("waitForSuccess", "deposit", "privateTransfer", "payWithTestUsdc"))

    def test_extract_payment_module_in_guide_order(self):
        module = payment_source(example("other") + self.guide)
        self.assertNotIn("other", module)
        self.assertLess(module.index("waitForSuccess"), module.index("deposit"))
        self.assertEqual(module.count("export async function"), 4)

    def test_missing_or_duplicate_wait_helper(self):
        for guide in (self.guide.replace(example("waitForSuccess"), ""), self.guide + example("waitForSuccess")):
            with self.subTest(guide=guide), self.assertRaisesRegex(ValueError, "waitForSuccess"):
                payment_source(guide)

    def test_reject_incompatible_modes_before_docker(self):
        for other in ("--reports", "--stop-authority"):
            args = ["run.py", "artifacts", "--confirmations", "guide.md", "typescript", other]
            with self.subTest(other=other), patch.object(sys, "argv", args), patch.object(run, "docker") as docker, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                run.main()
            self.assertEqual(raised.exception.code, 2)
            docker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
