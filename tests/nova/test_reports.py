"""Check the report runner's inclusive transfer windows without Docker."""

import unittest
from unittest.mock import Mock

from reports import check_transfer_windows


class TransferWindowTests(unittest.TestCase):
    def exercise(self, times, expected):
        deposit, transfer, withdrawal = rows = [
            {"nonce": i, "timestamp": ts} for i, ts in enumerate(times, 1)
        ]
        history = Mock(side_effect=[[rows[i - 1] for i in nonces] for nonces in expected])
        check_transfer_windows(history, "alice", "bob", [deposit, transfer], [transfer, withdrawal])
        self.assertEqual(history.call_count, 3)

    def test_distinct_seconds(self):
        self.exercise((10, 11, 12), ([2], [2], [2]))

    def test_deposit_in_transfer_second(self):
        self.exercise((11, 11, 12), ([1, 2], [2], [2]))

    def test_withdrawal_in_transfer_second(self):
        self.exercise((10, 11, 11), ([2], [2, 3], [2, 3]))

    def test_all_in_one_second(self):
        self.exercise((11, 11, 11), ([1, 2], [2, 3], [2, 3]))

    def test_missing_boundary_payment_fails(self):
        with self.assertRaisesRegex(SystemExit, "one second"):
            self.exercise((10, 11, 11), ([2], [2, 3], [2]))


if __name__ == "__main__":
    unittest.main()
