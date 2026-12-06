from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import random
import re
import secrets
import string
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from typing import Any

import httpx
from playwright.async_api import Browser, Error as PlaywrightError, async_playwright


ROOT = Path(__file__).resolve().parent
RESULT_FIELDS = ("time", "email", "password", "username", "status", "client_key", "error")
CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def ensure_writable_ssl_log() -> None:
    """SSLKEYLOGFILE 指向只读文件时，httpx 会把所有请求都拦成 PermissionError。"""
    current = os.getenv("SSLKEYLOGFILE", "")
    candidates = [Path(current)] if current else []
    candidates.append(ROOT / ".runtime" / "sslkey.log")
    for path in candidates:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8"):
                pass
            os.environ["SSLKEYLOGFILE"] = str(path)
            return
        except OSError:
            continue
    os.environ.pop("SSLKEYLOGFILE", None)


ensure_writable_ssl_log()


class RegisterError(RuntimeError):
    """可读的注册失败原因。"""


def env(name: str, default: str = "") -> str:
    value = os.getenv(name, default).strip()
    if not value:
        env_file = ROOT / ".env"
        if env_file.exists():
            for raw in env_file.read_text(encoding="utf-8-sig").splitlines():
                if raw.startswith(name + "="):
                    return raw.split("=", 1)[1].strip().strip('"').strip("'")
    return value


def make_password(length: int = 22) -> str:
    alphabet = string.ascii_letters + string.digits
    chars = [secrets.choice(string.ascii_lowercase), secrets.choice(string.ascii_uppercase), secrets.choice(string.digits)]
    chars += [secrets.choice(alphabet) for _ in range(length - len(chars))]
    random.SystemRandom().shuffle(chars)
    return "".join(chars)


def text_from_message(message: dict[str, Any]) -> str:
    chunks: list[str] = []

    def visit(value: Any) -> None:
        if isinstance(value, str):
            chunks.append(value)
        elif isinstance(value, dict):
            for key, item in value.items():
                if key.lower() in {"body", "text", "html", "subject", "snippet", "preview", "content"}:
                    visit(item)

    visit(message)
    text = "\n".join(chunks)
    text = re.sub(r"<style\b[^>]*>.*?</style>|<script\b[^>]*>.*?</script>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    return unescape(text).replace("=", "").replace("\u00a0", " ")


def extract_code(message: dict[str, Any]) -> str | None:
    text = text_from_message(message)
    # 先找带语义的数字，排除邮件里的日期、ID 和样式数值。
    contextual = re.search(
        r"(?:验证码|校验码|verification\s+code|code\s+is|code:)[^\d]{0,40}(\d{6})(?!\d)",
        text,
        flags=re.I,
    )
    if contextual:
        return contextual.group(1)
    match = CODE_RE.search(text)
    return match.group(1) if match else None


@dataclass
class Result:
    time: str
    email: str
    password: str
    username: str
    status: str
    client_key: str = ""
    error: str = ""


class ICloudMail:
    def __init__(self, token: str, account_id: str = "", base_url: str = "https://icloud.22y.uk", proxy: str = ""):
        if not token:
            raise RegisterError("请先在 .env 设置 ICLOUD_API_TOKEN")
        self.account_id = account_id
        self.http = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            proxy=proxy or None,
            timeout=45,
            follow_redirects=True,
        )

    async def close(self) -> None:
        await self.http.aclose()

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = await self.http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise RegisterError(f"iCloud 网络请求失败：{exc}") from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise RegisterError(f"iCloud 返回非 JSON（HTTP {response.status_code}）") from exc
        if not response.is_success or payload.get("success") is not True:
            message = payload.get("message") or f"HTTP {response.status_code}"
            raise RegisterError(f"iCloud 接口失败：{message}")
        return payload.get("data")

    async def select_account(self) -> str:
        if self.account_id:
            return self.account_id
        accounts = await self.request("GET", "api/accounts")
        if not accounts:
            raise RegisterError("iCloud 管理台没有 Apple 账号，请先在网页中添加")
        self.account_id = str(accounts[0]["id"])
        return self.account_id

    async def create_alias(self, label: str) -> str:
        data = await self.request("POST", "api/create", json={"account_id": self.account_id, "label": label})
        email = str(data.get("email", "")).strip().lower()
        if not email:
            raise RegisterError(f"iCloud 创建别名成功但没有邮箱字段：{data}")
        return email

    async def inbox(self, alias: str) -> list[dict[str, Any]]:
        data = await self.request(
            "GET",
            "api/inbox",
            params={"account_id": self.account_id, "alias": alias, "limit": 20, "days": 2, "folder": "all"},
        )
        return data.get("messages") or []

    async def wait_code(self, alias: str, sent_after: float, timeout: int = 150) -> str:
        deadline = time.monotonic() + timeout
        seen_without_body: set[tuple[str, str]] = set()
        while time.monotonic() < deadline:
            messages = await self.inbox(alias)
            fresh: list[dict[str, Any]] = []
            for message in messages:
                # 新别名通常没有旧信；存在时间字段时只接收发码之后的新信。
                stamp = message.get("date") or message.get("received_at") or message.get("created_at")
                if stamp and not message_is_new(stamp, sent_after):
                    continue
                code = extract_code(message)
                if code:
                    return code
                fresh.append(message)

            need_body = []
            for message in fresh:
                uid = str(message.get("uid") or message.get("id") or "")
                folder = str(message.get("folder") or "INBOX")
                if uid and (uid, folder) not in seen_without_body:
                    seen_without_body.add((uid, folder))
                    need_body.append({"uid": message.get("uid", uid), "folder": folder})
            if need_body:
                data = await self.request(
                    "POST", "api/messages", json={"account_id": self.account_id, "messages": need_body[:20]}
                )
                for message in data.get("messages") or []:
                    code = extract_code(message)
                    if code:
                        return code
            await asyncio.sleep(3)
        raise RegisterError(f"等待 {alias} 的注册验证码超时（{timeout} 秒）")


def message_is_new(stamp: Any, sent_after: float) -> bool:
    if isinstance(stamp, (int, float)):
        seconds = stamp / 1000 if stamp > 10_000_000_000 else stamp
        return seconds >= sent_after - 120
    if isinstance(stamp, str):
        try:
            dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if not dt.tzinfo:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp() >= sent_after - 120
        except ValueError:
            return True
    return True


class YesCaptcha:
    def __init__(self, base_url: str = "https://yescaptcha.com", proxy: str = ""):
        self.http = httpx.AsyncClient(base_url=base_url.rstrip("/"), proxy=proxy or None, timeout=45, follow_redirects=True)

    async def close(self) -> None:
        await self.http.aclose()

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = kwargs.pop("headers", {})
        headers.update({"Accept": "application/json", "X-YC-Lang": "zh"})
        if method != "GET":
            if not any(cookie.name == "yc_csrf" for cookie in self.http.cookies.jar):
                await self.http.get("/api/v1/config")
            csrf = next((cookie.value for cookie in self.http.cookies.jar if cookie.name == "yc_csrf"), "")
            headers["X-CSRF-Token"] = csrf
        try:
            response = await self.http.request(method, "/api/v1" + path, headers=headers, **kwargs)
            payload = response.json() if response.content else {}
        except (httpx.HTTPError, ValueError) as exc:
            raise RegisterError(f"YesCaptcha 请求失败：{exc}") from exc
        if not response.is_success:
            error = payload.get("error") or {}
            raise RegisterError(
                f"YesCaptcha {path}：{error.get('code') or response.status_code}"
                + (f" {error['params']}" if error.get("params") else "")
            )
        return payload

    async def send_code(self, email: str, captcha_token: str) -> None:
        await self.request(
            "POST", "/auth/send-code", json={"email": email, "action": "register", "captcha_token": captcha_token}
        )

    async def register(self, email: str, code: str, username: str, password: str, captcha_token: str) -> None:
        await self.request(
            "POST",
            "/auth/register",
            json={
                "email": email,
                "code": code,
                "username": username,
                "password": password,
                "captcha_token": captcha_token,
                "lang": "zh",
            },
        )

    async def login(self, email: str, password: str, captcha_token: str = "dev") -> None:
        data = await self.request(
            "POST",
            "/auth/login",
            json={"email": email, "password": password, "captcha_token": captcha_token, "lang": "zh"},
        )
        if data.get("stage") != "full":
            raise RegisterError("注册成功；首次登录需要邮箱二次验证码，ClientKey 未自动读取")

    async def client_key(self) -> str:
        data = await self.request("GET", "/key")
        key = data.get("client_key") or data.get("clientKey") or data.get("key") or ""
        if isinstance(key, dict):
            key = key.get("client_key") or key.get("key") or ""
        return str(key)


async def find_chromium() -> str | None:
    paths = [
        Path(os.getenv("LOCALAPPDATA", "")) / "ms-playwright",
        Path.home() / ".cache/ms-playwright",
    ]
    candidates = []
    for root in paths:
        candidates.extend(root.glob("chromium-*/chrome-win*/chrome.exe"))
        candidates.extend(root.glob("chromium-*/chrome-linux*/chrome"))
    return str(max(candidates, key=lambda p: p.stat().st_mtime)) if candidates else None


async def get_captcha_token(browser: Browser, base_url: str, timeout: int = 90) -> str:
    page = await browser.new_page(locale="zh-CN")
    try:
        await page.goto(base_url.rstrip("/") + "/register", wait_until="domcontentloaded", timeout=60_000)
        widget = page.locator("cap-widget")
        await widget.wait_for(state="attached", timeout=30_000)
        await widget.evaluate(
            """el => {
                window.__capToken = '';
                window.__capError = '';
                el.addEventListener('solve', e => window.__capToken = e.detail?.token || '');
                el.addEventListener('error', e => window.__capError = e.detail?.message || e.detail?.code || 'Capcat 验证失败');
            }"""
        )
        await page.locator("cap-widget .captcha-trigger").click(timeout=15_000)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            token = await page.evaluate("window.__capToken")
            error = await page.evaluate("window.__capError")
            if token:
                return str(token)
            if error:
                raise RegisterError(f"Capcat 人机验证失败：{error}；可更换网络、用有头模式或换浏览器配置重试")
            await asyncio.sleep(1)
        raise RegisterError("Capcat 人机验证超时")
    except PlaywrightError as exc:
        raise RegisterError(f"Capcat 浏览器操作失败：{exc}") from exc
    finally:
        await page.close()


async def browser_captcha_page(browser: Browser, base_url: str, timeout: int = 90) -> tuple[Any, str]:
    """返回保留打开的注册页面和 Capcat token，让后续请求共享浏览器会话。"""
    page = await browser.new_page(locale="zh-CN")
    try:
        await page.goto(base_url.rstrip("/") + "/register", wait_until="domcontentloaded", timeout=60_000)
        widget = page.locator("cap-widget")
        await widget.wait_for(state="attached", timeout=30_000)
        await widget.evaluate(
            """el => {
                window.__capToken = '';
                window.__capError = '';
                el.addEventListener('solve', e => window.__capToken = e.detail?.token || '');
                el.addEventListener('error', e => window.__capError = e.detail?.message || e.detail?.code || 'Capcat 验证失败');
            }"""
        )
        await page.locator("cap-widget .captcha-trigger").click(timeout=15_000)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            token = await page.evaluate("window.__capToken")
            error = await page.evaluate("window.__capError")
            if token:
                return page, str(token)
            if error:
                raise RegisterError(f"Capcat 人机验证失败：{error}；可更换网络、用有头模式或换浏览器配置重试")
            await asyncio.sleep(1)
        raise RegisterError("Capcat 人机验证超时")
    except Exception:
        await page.close()
        raise


async def browser_api(page: Any, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    """在注册页面上执行与官网一致的 fetch，Cookie/CSRF/Origin 均由浏览器处理。"""
    result = await page.evaluate(
        """async ({method, path, payload}) => {
            const readCsrf = () => document.cookie.match(/(?:^|;\\s*)yc_csrf=([^;]+)/)?.[1] || '';
            if (!readCsrf()) await fetch('/api/v1/config', {credentials: 'same-origin'});
            const headers = {Accept: 'application/json', 'X-YC-Lang': 'zh'};
            if (method !== 'GET') {
                headers['X-CSRF-Token'] = decodeURIComponent(readCsrf());
                headers['Content-Type'] = 'application/json';
            }
            const response = await fetch('/api/v1' + path, {
                method, headers, credentials: 'same-origin',
                body: payload === null ? undefined : JSON.stringify(payload)
            });
            return {status: response.status, body: await response.text()};
        }""",
        {"method": method, "path": path, "payload": payload},
    )
    try:
        data = json.loads(result["body"]) if result["body"] else {}
    except json.JSONDecodeError:
        data = {}
    if not 200 <= result["status"] < 300:
        error = data.get("error") or {}
        raise RegisterError(f"YesCaptcha {path}：{error.get('code') or result['status']}")
    return data


async def solve_captcha_on_page(page: Any, timeout: int = 90) -> str:
    """重置并重新求解页面上的 Capcat，供同一会话的登录请求使用。"""
    widget = page.locator("cap-widget")
    await widget.wait_for(state="attached", timeout=15_000)
    await widget.evaluate("el => { el.reset(); window.__capToken = ''; window.__capError = ''; }")
    await page.locator("cap-widget .captcha-trigger").click(timeout=15_000)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        token = await page.evaluate("window.__capToken")
        error = await page.evaluate("window.__capError")
        if token:
            return str(token)
        if error:
            raise RegisterError(f"Capcat 验证失败：{error}")
        await asyncio.sleep(1)
    raise RegisterError("Capcat 验证超时")


async def browser_login(page: Any, email: str, password: str, mail: Any, timeout: int = 150) -> str:
    """在注册页面同一会话中登录，必要时处理邮件二次验证，返回 ClientKey。"""
    login_page = page
    await login_page.goto("https://yescaptcha.com/login", wait_until="domcontentloaded", timeout=60_000)
    try:
        state = await browser_api(login_page, "GET", "/auth/login-state")
        token = "dev"
        if state.get("captcha"):
            widget = login_page.locator("cap-widget")
            await widget.wait_for(state="attached", timeout=20_000)
            await widget.evaluate(
                """el => {
                    window.__capToken = '';
                    window.__capError = '';
                    el.addEventListener('solve', e => window.__capToken = e.detail?.token || '');
                    el.addEventListener('error', e => window.__capError = e.detail?.message || 'Capcat 验证失败');
                }"""
            )
            await login_page.locator("cap-widget .captcha-trigger").click(timeout=15_000)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                token = await login_page.evaluate("window.__capToken")
                error = await login_page.evaluate("window.__capError")
                if token:
                    break
                if error:
                    raise RegisterError(f"登录页 Capcat 验证失败：{error}")
                await asyncio.sleep(1)
            else:
                raise RegisterError("登录页 Capcat 验证超时")
        sent_after = time.time()
        data = await browser_api(
            login_page, "POST", "/auth/login",
            {"email": email, "password": password, "captcha_token": token, "lang": "zh"},
        )
        if data.get("stage") != "full":
            code = await mail.wait_code(email, sent_after, timeout)
            await browser_api(login_page, "POST", "/auth/login/verify", {"code": code})
        key_data = await browser_api(login_page, "GET", "/key")
        key = key_data.get("client_key") or key_data.get("clientKey") or key_data.get("key") or ""
        if isinstance(key, dict):
            key = key.get("client_key") or key.get("key") or ""
        if not key:
            raise RegisterError("登录成功，但响应中没有 ClientKey")
        return str(key)
    finally:
        pass


def save_result(result: Result, path: Path) -> None:
    exists = path.exists() and path.stat().st_size > 0
    with path.open("a", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=RESULT_FIELDS)
        if not exists:
            writer.writeheader()
        writer.writerow(asdict(result))


async def register_one(mail: ICloudMail, browser: Browser, args: argparse.Namespace) -> Result:
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    username = "yc" + "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(12))
    password = make_password()
    email = await mail.create_alias("YesCaptcha " + username)
    result = Result(now, email, password, username, "created_alias")
    try:
        token = await get_captcha_token(browser, args.yescaptcha_url, args.captcha_timeout)
        yc = YesCaptcha(args.yescaptcha_url, args.yescaptcha_proxy)
        try:
            sent_after = time.time()
            await yc.send_code(email, token)
            result.status = "code_sent"
            print(f"[*] 验证码已发送至 {email}，等待收件……", flush=True)
            code = await mail.wait_code(email, sent_after, args.mail_timeout)
            # 与官网行为一致：提交时复用本次 Capcat token。
            await yc.register(email, code, username, password, token)
            result.status = "registered"
            if args.fetch_key:
                await yc.login(email, password)
                result.client_key = await yc.client_key()
                result.status = "registered_with_key"
        finally:
            await yc.close()
    except Exception as exc:
        result.status = "dry_run_failed" if args.dry_run else "failed"
        result.error = str(exc)
    else:
        if args.dry_run:
            result.status = "dry_run_created"
    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="YesCaptcha + iCloud Hide My Email 批量注册机")
    parser.add_argument("-n", "--count", type=int, default=1, help="注册数量，默认 1")
    parser.add_argument("--interval", type=float, default=5, help="每个账号之间的间隔秒数")
    parser.add_argument("--mail-timeout", type=int, default=150, help="等待邮件验证码秒数")
    parser.add_argument("--captcha-timeout", type=int, default=90, help="等待 Capcat 验证秒数")
    parser.add_argument("--output", type=Path, default=ROOT / "accounts.csv")
    parser.add_argument("--headless", action="store_true", help="无头浏览器；被 Capcat 拦截时改用有头模式")
    parser.add_argument("--fetch-key", action="store_true", help="注册后登录并读取 ClientKey（登录可能要求二次邮件验证）")
    parser.add_argument("--dry-run", action="store_true", help="只创建隐私邮箱，不发送注册请求")
    parser.add_argument("--token", default=env("ICLOUD_API_TOKEN"), help="iCloud Bearer Token，默认读 .env")
    parser.add_argument("--account-id", default=env("ICLOUD_ACCOUNT_ID"), help="Apple 账号 ID，默认取第一个")
    parser.add_argument("--icloud-url", default=env("ICLOUD_BASE_URL", "https://icloud.22y.uk"))
    parser.add_argument("--yescaptcha-url", default=env("YESCAPTCHA_BASE_URL", "https://yescaptcha.com"))
    parser.add_argument("--icloud-proxy", default=env("ICLOUD_PROXY"))
    parser.add_argument("--yescaptcha-proxy", default=env("YESCAPTCHA_PROXY"))
    args = parser.parse_args()
    if args.count < 1:
        parser.error("--count 必须大于 0")
    args.headless = args.headless or env("HEADLESS", "false").lower() in {"1", "true", "yes"}
    return args


async def main() -> int:
    args = parse_args()
    mail: ICloudMail | None = None
    successes = 0
    try:
        mail = ICloudMail(args.token, args.account_id, args.icloud_url, args.icloud_proxy)
        account_id = await mail.select_account()
        print(f"[*] iCloud Apple 账号：{account_id}", flush=True)
        async with async_playwright() as p:
            executable = os.getenv("CHROMIUM_PATH") or await find_chromium()
            launch: dict[str, Any] = {"headless": args.headless, "args": ["--disable-blink-features=AutomationControlled"]}
            if executable:
                launch["executable_path"] = executable
            if args.yescaptcha_proxy:
                launch["proxy"] = {"server": args.yescaptcha_proxy}
            browser = await p.chromium.launch(**launch)
            try:
                for index in range(args.count):
                    print(f"\n[{index + 1}/{args.count}] 创建隐私邮箱……", flush=True)
                    result = await register_one(mail, browser, args)
                    save_result(result, args.output)
                    if result.status in {"failed", "dry_run_failed"}:
                        print(f"[-] {result.email}：{result.error}", flush=True)
                    else:
                        successes += 1
                        print(f"[+] {result.email}：{result.status}，密码 {result.password}", flush=True)
                        if result.client_key:
                            print(f"    ClientKey：{result.client_key}", flush=True)
                    if index + 1 < args.count:
                        await asyncio.sleep(args.interval)
            finally:
                await browser.close()
    except KeyboardInterrupt:
        print("\n已停止；已完成的结果在 accounts.csv。", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"[-] {exc}", file=sys.stderr)
        return 1
    finally:
        if mail is not None:
            await mail.close()
    print(f"\n完成：{successes}/{args.count}，结果：{args.output.resolve()}")
    return 0 if successes == args.count else 2


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
