import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import mailbox_store
import web_app
from register import Result


class WebMailboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.csv_path = root / "mailboxes.csv"
        self.json_path = root / "mailboxes.json"
        self.patches = [
            patch.object(mailbox_store, "CSV_PATH", self.csv_path),
            patch.object(mailbox_store, "JSON_PATH", self.json_path),
        ]
        for item in self.patches:
            item.start()
        self.client = TestClient(web_app.app)

    def tearDown(self):
        for item in self.patches:
            item.stop()
        self.tmp.cleanup()

    def test_import_and_state_expose_bound_mailboxes(self):
        response = self.client.post(
            "/api/mailboxes/import",
            json={"content": "email,pickup_url,label\na@icloud.com,https://x/pickup/a,甲\n"},
        )
        self.assertEqual(response.status_code, 200)
        settings = self.client.get("/api/state").json()["settings"]
        self.assertEqual(settings["counts"]["total"], 1)
        self.assertEqual(settings["counts"]["available"], 1)
        self.assertEqual(settings["mailboxes"][0]["label"], "甲")
        self.assertNotIn("password", settings["mailboxes"][0])

    def test_reset_unknown_mailbox_returns_404(self):
        response = self.client.post("/api/mailboxes/reset", json={"email": "missing@icloud.com"})
        self.assertEqual(response.status_code, 404)

    def test_second_claim_requires_first(self):
        self.client.post(
            "/api/mailboxes/import",
            json={"content": "email,pickup_url\na@icloud.com,https://x/pickup/a\n"},
        )
        mailbox_store.bind_result(
            Result("2026-12-06", "a@icloud.com", "pw", "user", "registered_with_key", "key-1")
        )
        response = self.client.post("/api/accounts/claim", json={"email": "a@icloud.com", "stage": "second"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("先领取 500", response.json()["detail"])

    def test_first_claim_disabled_after_claimed(self):
        self.client.post(
            "/api/mailboxes/import",
            json={"content": "email,pickup_url\na@icloud.com,https://x/pickup/a\n"},
        )
        mailbox_store.bind_result(
            Result("2026-12-06", "a@icloud.com", "pw", "user", "registered_with_key", "key-1", "", "", 500, 0, "")
        )
        response = self.client.post("/api/accounts/claim", json={"email": "a@icloud.com", "stage": "first"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("已领取 500", response.json()["detail"])

    def test_unknown_stage_rejected(self):
        response = self.client.post("/api/accounts/claim", json={"email": "a@icloud.com", "stage": "third"})
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
