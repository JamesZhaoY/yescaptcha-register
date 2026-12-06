import unittest

from register import extract_code, make_password, message_is_new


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


if __name__ == "__main__":
    unittest.main()
