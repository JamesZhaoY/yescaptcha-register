import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import mailbox_store
import web_app
from mailbox_store import MAILBOX_FIELDS
from trial import TrialOutcome


def _write_mailboxes(path: Path, rows):
    with path.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=MAILBOX_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in MAILBOX_FIELDS})


class TrialBatchTests(unittest.TestCase):
    def test_candidates_use_registered_mailboxes_with_pickup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            csv_path = root / "mailboxes.csv"
            json_path = root / "mailboxes.json"
            _write_mailboxes(
                csv_path,
                [
                    {"email": "a@icloud.com", "password": "pw", "status": "registered", "pickup_url": "https://x/pickup/a"},
                    {"email": "b@icloud.com", "password": "pw", "status": "registered_with_key", "pickup_url": "https://x/pickup/b", "trial_status": "claimed", "trial_points": "1500"},
                    {"email": "c@icloud.com", "password": "", "status": "registered", "pickup_url": "https://x/pickup/c"},
                    {"email": "d@icloud.com", "password": "pw", "status": "failed", "pickup_url": "https://x/pickup/d"},
                    {"email": "e@icloud.com", "password": "pw", "status": "registered"},
                ],
            )
            with patch.object(mailbox_store, "CSV_PATH", csv_path), patch.object(mailbox_store, "JSON_PATH", json_path):
                candidates = web_app.trial_candidates()
            self.assertEqual([row["email"] for row in candidates], ["a@icloud.com"])

    def test_stage_claims_are_cumulative(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            csv_path = root / "mailboxes.csv"
            json_path = root / "mailboxes.json"
            _write_mailboxes(csv_path, [{"email": "a@icloud.com", "password": "pw", "status": "registered_with_key", "pickup_url": "https://x/pickup/a", "client_key": "key-1"}])
            web_app.RESULTS.clear()
            row = {"email": "a@icloud.com", "password": "pw", "status": "registered_with_key", "pickup_url": "https://x/pickup/a", "client_key": "key-1"}
            with patch.object(mailbox_store, "CSV_PATH", csv_path), patch.object(mailbox_store, "JSON_PATH", json_path), patch.object(web_app, "ROOT", root):
                web_app.record_trial_update(row, TrialOutcome(status="partial", claimed=500, first_claimed=True, balance=498), client_key="key-1")
                first = mailbox_store.get_mailbox("a@icloud.com")
                self.assertEqual((first["trial_first"], first["trial_second"], first["trial_points"]), ("1", "", "500"))
                web_app.record_trial_update(first, TrialOutcome(status="claimed", claimed=1000, second_claimed=True, balance=1498), client_key="key-1")
                second = mailbox_store.get_mailbox("a@icloud.com")
                self.assertEqual((second["trial_first"], second["trial_second"], second["trial_points"], second["trial_balance"]), ("1", "1", "1500", "1498"))
            web_app.RESULTS.clear()

    def test_record_trial_update_binds_mailbox_and_result_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            csv_path = root / "mailboxes.csv"
            json_path = root / "mailboxes.json"
            _write_mailboxes(csv_path, [{"email": "a@icloud.com", "password": "pw", "status": "registered", "pickup_url": "https://x/pickup/a"}])
            web_app.RESULTS.clear()
            with patch.object(mailbox_store, "CSV_PATH", csv_path), patch.object(mailbox_store, "JSON_PATH", json_path), patch.object(web_app, "ROOT", root):
                web_app.record_trial_update(
                    {"email": "a@icloud.com", "password": "pw", "status": "registered", "pickup_url": "https://x/pickup/a"},
                    TrialOutcome(status="claimed", claimed=1500, balance=1498),
                    client_key="key-1",
                )
            with csv_path.open(encoding="utf-8-sig") as file:
                rows = list(csv.DictReader(file))
            self.assertEqual(rows[0]["client_key"], "key-1")
            self.assertEqual(rows[0]["status"], "registered_with_key")
            self.assertEqual(rows[0]["trial_status"], "claimed")
            self.assertEqual(rows[0]["trial_points"], "1500")
            self.assertEqual(rows[0]["trial_balance"], "1498")
            self.assertEqual(rows[0]["pickup_url"], "https://x/pickup/a")
            self.assertEqual(web_app.RESULTS[0]["trial_points"], 1500)
            web_app.RESULTS.clear()


if __name__ == "__main__":
    unittest.main()
