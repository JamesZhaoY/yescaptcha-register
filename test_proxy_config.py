import asyncio
import unittest
from unittest.mock import patch

from proxy_config import (
    ProxyError,
    browser_proxy_args,
    fetch_extract_proxy,
    normalize_proxy_server,
    playwright_proxy,
)


class _FakeResponse:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return None


class _FakeClient:
    def __init__(self, text):
        self.text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url):
        return _FakeResponse(self.text)


def _fetch(text, scheme="socks5"):
    with patch("proxy_config.httpx.AsyncClient", return_value=_FakeClient(text)):
        return asyncio.run(fetch_extract_proxy("https://proxy.example/api", scheme))


class ProxyConfigTests(unittest.TestCase):
    def test_normalize_proxy_server_adds_scheme(self):
        self.assertEqual(normalize_proxy_server("1.2.3.4:5678", "socks5"), "socks5://1.2.3.4:5678")
        self.assertEqual(normalize_proxy_server("http://1.2.3.4:5678", "socks5"), "http://1.2.3.4:5678")
        self.assertEqual(normalize_proxy_server("socks5h://1.2.3.4:5678"), "socks5://1.2.3.4:5678")

    def test_playwright_proxy_uses_requested_scheme(self):
        proxy = playwright_proxy("1.2.3.4:5678", scheme="socks5")
        self.assertEqual(proxy, {"server": "socks5://1.2.3.4:5678"})

    def test_browser_proxy_args_adds_doh_for_socks5_only(self):
        args = browser_proxy_args({"server": "socks5://1.2.3.4:5678"}, "https://doh.example/dns-query")
        self.assertIn("--dns-over-https-templates=https://doh.example/dns-query", args)
        self.assertIn("--dns-over-https-mode=secure", args)
        self.assertEqual(browser_proxy_args({"server": "http://1.2.3.4:5678"}, "https://doh.example/dns-query"), [])

    def test_fetch_extract_proxy_plain_text(self):
        self.assertEqual(_fetch("1.2.3.4:5678\n", "socks5"), "socks5://1.2.3.4:5678")

    def test_fetch_extract_proxy_keeps_full_url(self):
        self.assertEqual(_fetch("http://1.2.3.4:5678", "socks5"), "http://1.2.3.4:5678")

    def test_fetch_extract_proxy_json(self):
        self.assertEqual(_fetch('{"data": ["5.6.7.8:1080"]}', "socks5"), "socks5://5.6.7.8:1080")
        self.assertEqual(_fetch('{"data": {"ip": "5.6.7.8", "port": 1080}}', "socks5"), "socks5://5.6.7.8:1080")

    def test_fetch_extract_proxy_rejects_empty(self):
        with self.assertRaises(ProxyError):
            _fetch("", "socks5")


if __name__ == "__main__":
    unittest.main()
