import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import mailbox_store
from mailbox_store import MAILBOX_FIELDS
from register import RESULT_FIELDS, Result


class MailboxStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.csv_path = self.root / "mailboxes.csv"
        self.json_path = self.root / "mailboxes.json"
        self.patches = [
            patch.object(mailbox_store, "CSV_PATH", self.csv_path),
            patch.object(mailbox_store, "JSON_PATH", self.json_path),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()
        self.tmp.cleanup()

    def test_import_csv_and_deduplicate(self):
        summary = mailbox_store.import_mailboxes(
            "email,pickup_url,label\n"
            "A@icloud.com,https://x/pickup/a,甲\n"
            "b@icloud.com,https://x/pickup/b,\n"
            "not-an-email,,\n"
        )
        self.assertEqual((summary["added"], summary["skipped"], summary["total"]), (2, 1, 2))
        self.assertEqual(mailbox_store.get_mailbox("a@icloud.com")["pickup_url"], "https://x/pickup/a")

        again = mailbox_store.import_mailboxes("email,pickup_url\nA@icloud.com,https://x/pickup/a2\n")
        self.assertEqual((again["added"], again["updated"]), (0, 1))

    def test_import_preserves_bound_account_status(self):
        mailbox_store.import_mailboxes("email,pickup_url\na@icloud.com,https://x/pickup/a\n")
        mailbox_store.bind_result(Result("2026-12-06", "a@icloud.com", "pw", "user", "registered", "key-1"))
        mailbox_store.import_mailboxes("email,pickup_url\na@icloud.com,https://x/pickup/a\n")
        row = mailbox_store.get_mailbox("a@icloud.com")
        self.assertEqual(row["status"], "registered")
        self.assertEqual(row["client_key"], "key-1")

    def test_available_mailboxes_skip_registered_and_mark_registering(self):
        mailbox_store.import_mailboxes(
            "email,pickup_url,status\n"
            "a@icloud.com,https://x/pickup/a,\n"
            "b@icloud.com,,registered\n"
            "c@icloud.com,https://x/pickup/c,failed\n"
        )
        selected = mailbox_store.available_mailboxes(5)
        self.assertEqual([row["email"] for row in selected], ["a@icloud.com"])
        self.assertEqual(mailbox_store.get_mailbox("a@icloud.com")["status"], "registering")

    def test_reset_mailbox_keeps_pickup_and_clears_account(self):
        mailbox_store.import_mailboxes("email,pickup_url\na@icloud.com,https://x/pickup/a\n")
        mailbox_store.bind_result(Result("2026-12-06", "a@icloud.com", "pw", "user", "failed", "", "boom"))
        mailbox_store.reset_mailbox("a@icloud.com")
        row = mailbox_store.get_mailbox("a@icloud.com")
        self.assertEqual(row["status"], "")
        self.assertEqual(row["password"], "")
        self.assertEqual(row["trial_first"], "")
        self.assertEqual(row["trial_second"], "")
        self.assertEqual(row["pickup_url"], "https://x/pickup/a")

    def test_legacy_accounts_csv_binds_status(self):
        mailbox_store.import_mailboxes("email,pickup_url\na@icloud.com,https://x/pickup/a\n")
        legacy = self.root / "accounts.csv"
        legacy.write_text(
            "time,email,password,username,status,client_key,error,trial_status,trial_points,trial_balance,trial_error\n"
            "2026-12-06,a@icloud.com,pw,user,registered_with_key,key-9,,claimed,1500,1498,\n",
            encoding="utf-8-sig",
        )
        bound = mailbox_store.import_accounts_csv(legacy)
        self.assertEqual(bound, 1)
        row = mailbox_store.get_mailbox("a@icloud.com")
        self.assertEqual(row["status"], "registered_with_key")
        self.assertEqual(row["trial_points"], "1500")
        self.assertEqual(row["trial_first"], "1")
        self.assertEqual(row["trial_second"], "1")

        sync_path = self.root / "export.csv"
        mailbox_store.sync_accounts_csv(sync_path)
        with sync_path.open(encoding="utf-8-sig") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual(rows[0]["client_key"], "key-9")
        self.assertEqual(tuple(rows[0].keys()), RESULT_FIELDS)
        self.assertEqual(len(mailbox_store.load_rows()), 1)
        self.assertTrue(all(field in mailbox_store.load_rows()[0] for field in MAILBOX_FIELDS))


if __name__ == "__main__":
    unittest.main()
