import unittest

import register
from register import browser_captcha_page, browser_login


class _FakeWidget:
    async def wait_for(self, **kwargs):
        return None

    async def evaluate(self, script):
        return None


class _FakeTrigger:
    async def click(self, **kwargs):
        return None


class _FakePage:
    def __init__(self):
        self.closed = False

    async def goto(self, *args, **kwargs):
        return None

    async def title(self):
        return "Create your account · YesCaptcha"

    def locator(self, selector):
        return _FakeWidget() if selector == "cap-widget" else _FakeTrigger()

    async def evaluate(self, expression):
        return "capcat-token" if "__capToken" in expression else ""

    async def close(self):
        self.closed = True


class _FakeBrowser:
    async def new_page(self, **kwargs):
        return _FakePage()


class StepLogTests(unittest.TestCase):
    def setUp(self):
        self.messages = []
        register.set_step_logger(lambda message, kind="info": self.messages.append((kind, message)))

    def tearDown(self):
        register.set_step_logger(None)

    def test_captcha_success_is_logged_with_timing(self):
        import asyncio

        page, token = asyncio.run(browser_captcha_page(_FakeBrowser(), "https://yescaptcha.com", 5, label="demo"))
        self.assertEqual(token, "capcat-token")
        # 页面保持打开，后续发码 / 注册请求复用同一个浏览器会话。
        self.assertFalse(page.closed)
        text = "\n".join(message for _kind, message in self.messages)
        self.assertIn("打开注册页 https://yescaptcha.com/register", text)
        self.assertIn("注册页已加载（Create your account · YesCaptcha）", text)
        self.assertIn("已找到 Capcat 组件", text)
        self.assertIn("Capcat 人机验证通过", text)
        self.assertIn("success", [kind for kind, _message in self.messages])

    def test_login_skips_captcha_and_reports_key(self):
        import asyncio

        async def fake_api(page, method, path, payload=None):
            if path == "/auth/login-state":
                return {"captcha": False}
            if path == "/auth/login":
                return {"stage": "full"}
            if path == "/key":
                return {"client_key": "ck-123"}
            raise AssertionError(path)

        original = register.browser_api
        register.browser_api = fake_api
        try:
            key = asyncio.run(browser_login(_FakePage(), "demo@example.com", "pw", object(), 5, label="demo"))
        finally:
            register.browser_api = original
        self.assertEqual(key, "ck-123")
        text = "\n".join(message for _kind, message in self.messages)
        self.assertIn("打开登录页", text)
        self.assertIn("登录页无需人机验证", text)
        self.assertIn("提交登录请求", text)
        self.assertIn("登录成功，已读取 ClientKey", text)


if __name__ == "__main__":
    unittest.main()
