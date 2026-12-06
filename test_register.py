import asyncio
import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from register import RESULT_FIELDS, PickupMail, Result, extract_code, make_password, message_is_new, save_result


class _FakeMail(PickupMail):
    def __init__(self, polls):
        self._used_message_keys = set()
        self._polls = list(polls)

    async def messages(self):
        if len(self._polls) > 1:
            return self._polls.pop(0)
        return self._polls[0]


class RegisterTests(unittest.TestCase):
    def test_chinese_code_from_html(self):
        self.assertEqual(extract_code({"subject": "YesCaptcha 验证码", "body": "<b>验证码：123456</b>"}), "123456")

    def test_english_code(self):
        self.assertEqual(extract_code({"body": "Your verification code is 654321."}), "654321")

    def test_does_not_accept_five_or_seven_digits(self):
        self.assertIsNone(extract_code({"body": "12345 and 1234567"}))

    def test_password_contains_required_character_classes(self):
        password = make_password()
        self.assertGreaterEqual(len(password), 22)
        self.assertTrue(any(c.islower() for c in password))
        self.assertTrue(any(c.isupper() for c in password))
        self.assertTrue(any(c.isdigit() for c in password))

    def test_message_timestamp_allows_clock_skew(self):
        self.assertTrue(message_is_new(1_700_000_000, 1_700_000_100))
        self.assertFalse(message_is_new(1_700_000_000, 1_700_001_000))

    def test_wait_code_skips_previous_registration_email_for_login_verify(self):
        reg_msg = {"uid": "4111", "folder": "INBOX", "subject": "511930 是你的 YesCaptcha 验证码", "date": 1_700_000_000}
        login_msg = {"uid": "4112", "folder": "INBOX", "subject": "288286 是你的 YesCaptcha 验证码", "date": 1_700_000_042}
        # 第 1 次为注册收码，第 2 次为登录前快照，第 3 次登录新信尚未到达（仍只有旧信），第 4 次登录新信到达。
        mail = _FakeMail([[reg_msg], [reg_msg], [reg_msg], [login_msg, reg_msg]])

        async def scenario():
            with patch("register.asyncio.sleep", new=AsyncMock()):
                first = await mail.wait_code("demo@icloud.com", 1_700_000_000, timeout=10)
                before = await mail.snapshot_message_keys("demo@icloud.com")
                second = await mail.wait_code("demo@icloud.com", 1_700_000_040, timeout=10, exclude_keys=before)
            return first, second

        self.assertEqual(asyncio.run(scenario()), ("511930", "288286"))

    def test_save_result_migrates_old_csv_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.csv"
            path.write_text(
                "time,email,password,username,status,client_key,error\n"
                "2026-12-06,old@icloud.com,pw,user1,registered,,\n",
                encoding="utf-8-sig",
            )
            save_result(Result("2026-12-07", "new@icloud.com", "pw2", "user2", "registered_with_key", "key", "", "claimed", 1500, 1498, ""), path)
            with path.open(encoding="utf-8-sig") as file:
                rows = list(csv.DictReader(file))
            self.assertEqual(tuple(rows[0].keys()), RESULT_FIELDS)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["email"], "old@icloud.com")
            self.assertEqual(rows[1]["trial_points"], "1500")
            self.assertEqual(rows[1]["trial_status"], "claimed")


if __name__ == "__main__":
    unittest.main()
