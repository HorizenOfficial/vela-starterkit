"""Exercise the report and multi-app observers with local subgraph responses."""

import io
import json
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import multi_app
import reports


def snapshot(request, users=1):
    row = {"requestId": request}
    return {
        "requestSubmitteds": [row],
        "requestCompleteds": [dict(row, status=0, errorCode=0, applicationFees="35")],
        "userEvents": [dict(row, id=f"{request}-{i}") for i in range(users)],
        "appEvents": [],
    }


def extend(before, new):
    return {key: rows + new[key] for key, rows in before.items()}


class ReportEventTests(unittest.TestCase):
    request = "0x" + "ab" * 32

    def setUp(self):
        self.before = snapshot("deposit")
        self.after = extend(self.before, snapshot(self.request, users=0))

    def download(self, indexed, final=None):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"

            def cli(command, *args, expected):
                if command == "requestreport":
                    return (None, self.request[2:])
                self.assertEqual(command, "downloadreport")
                path.write_text(json.dumps({
                    "applicationId": "1", "authority": "auditor",
                    "requestId": self.request, "reportData": {"nonce": 1},
                }), encoding="utf-8")

            rows = [self.before, indexed, final if final is not None else indexed]
            with patch.object(reports, "Path", return_value=path), patch.object(reports, "cli", cli), \
                    patch.object(reports, "events", side_effect=rows), redirect_stdout(io.StringIO()):
                return reports.report("1", "auditor", "balances")

    def test_report_has_one_submission_and_completion_without_user_events(self):
        self.assertEqual(self.download(self.after), {"nonce": 1})
        for field in ("requestSubmitteds", "requestCompleteds", "userEvents"):
            bad = deepcopy(self.after)
            bad[field].append(snapshot(self.request)[field][0])
            with self.subTest(field=field), self.assertRaises(SystemExit):
                self.download(bad)

    def test_download_cannot_swap_an_earlier_event_for_another_log(self):
        changed = deepcopy(self.after)
        changed["userEvents"][0]["id"] = "replacement"
        with self.assertRaisesRegex(SystemExit, "Existing user events"):
            self.download(self.after, changed)

    def test_download_must_preserve_old_rows_and_report_counts(self):
        for field in ("requestSubmitteds", "requestCompleteds", "userEvents"):
            bad = deepcopy(self.after)
            bad[field].pop(0)
            with self.subTest(field=field), self.assertRaises(SystemExit):
                self.download(self.after, bad)
        duplicate = deepcopy(self.after)
        duplicate["requestSubmitteds"].append({"requestId": self.request})
        with self.assertRaises(SystemExit):
            self.download(self.after, duplicate)


class MultiAppEventTests(unittest.TestCase):
    def setUp(self):
        self.before = {"A": snapshot("first"), "B": snapshot("second")}
        self.before["B"]["appEvents"] = [{"requestId": "second", "eventSubType": "receipt"}]

    def check(self, first, second, **kwargs):
        previous = deepcopy(self.before)
        with patch.object(multi_app, "events", side_effect=[first, second]):
            multi_app.check_requests(previous, "test", "A", **kwargs)

    def test_unchanged_app_preserves_every_row(self):
        first = extend(self.before["A"], snapshot("new"))
        self.check(first, self.before["B"])
        for field in self.before["B"]:
            for count in (0, 2):
                second = deepcopy(self.before["B"])
                second[field] *= count
                with self.subTest(field=field, count=count), self.assertRaises(SystemExit):
                    self.check(first, second)

    def test_changed_app_cannot_repeat_old_or_new_rows(self):
        for field in ("requestSubmitteds", "requestCompleteds", "userEvents"):
            for row in (0, 1):
                first = extend(self.before["A"], snapshot("new"))
                first[field].append(first[field][row])
                with self.subTest(field=field, row=row), self.assertRaises(SystemExit):
                    self.check(first, self.before["B"])

    def test_distinct_transfer_and_rejected_deposit_counts(self):
        for count in (0, 2):
            update = snapshot("new", users=count)
            if not count:
                update["requestCompleteds"][0].update(status=1, errorCode=5)
            first = extend(self.before["A"], update)
            self.check(first, self.before["B"], user_count=count)
            with self.assertRaises(SystemExit):
                self.check(first, self.before["B"], user_count=1)

    def test_unchanged_snapshot_cannot_gain_a_duplicate(self):
        after = deepcopy(self.before)
        after["A"]["requestCompleteds"] *= 2
        with patch.object(multi_app, "events", side_effect=after.values()), self.assertRaises(SystemExit):
            multi_app.check_requests(self.before, "claim", None)


if __name__ == "__main__":
    unittest.main()
