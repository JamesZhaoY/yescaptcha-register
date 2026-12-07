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
from typing import Any, Callable

import httpx
from playwright.async_api import Browser, Error as PlaywrightError, async_playwright

from proxy_config import (
    DEFAULT_EXTRACT_SCHEME,
    browser_exit_ip,
    browser_proxy_args,
    browser_proxy_supported,
    fetch_extract_proxy,
    mask_proxy,
    playwright_proxy,
    read_env,
)


ROOT = Path(__file__).resolve().parent
RESULT_FIELDS = (
    "time",
    "email",
    "password",
    "username",
    "status",
    "client_key",
    "error",
    "trial_status",
    "trial_points",
    "trial_balance",
    "trial_error",
)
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


StepLogger = Callable[[str, str], None]
_step_logger: StepLogger | None = None


def set_step_logger(logger: StepLogger | None) -> None:
    """由 Web 控制台注入日志出口；留空时回退到 stdout。"""
    global _step_logger
    _step_logger = logger


def step(message: str, kind: str = "info") -> None:
    """注册流程的分步日志：导航、人机验证、取码、提交等每一步都留痕。"""
    if _step_logger is not None:
        _step_logger(message, kind)
    else:
        print(f"[*] {message}", flush=True)


class RegisterError(RuntimeError):
    """可读的注册失败原因。"""


def capcat_error_text(error: str) -> str:
    """把 Capcat 组件返回的错误码翻译成可读原因。"""
    if error == "rate_limited":
        return "尝试次数过多（Capcat 对当前出口 IP 限流），请等待几分钟或更换代理出口后重试"
    if error == "instr_blocked":
        return "浏览器环境校验未通过（instr_blocked），请使用有头模式或更换网络"
    if error == "request_timeout":
        return "Capcat 请求超时，请稍后重试"
    if error == "network_error":
        return "Capcat 网络请求失败，请检查代理出口"
    return error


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
    trial_status: str = ""
    trial_points: int = 0
    trial_balance: int = 0
    trial_error: str = ""


class PickupMail:
    """通过邮箱的取件地址读取邮件摘要；验证码在主题/预览中即可提取。"""

    def __init__(self, pickup_url: str, proxy: str = ""):
        url = str(pickup_url or "").strip()
        if not url:
            raise RegisterError("该邮箱没有取件地址，请先在邮箱清单中导入 pickup_url")
        self.pickup_url = url
        self._used_message_keys: set[tuple[str, str]] = set()
        self.http = httpx.AsyncClient(
            proxy=proxy or None,
            timeout=45,
            follow_redirects=True,
            headers={"Accept": "application/json"},
        )

    async def close(self) -> None:
        await self.http.aclose()

    async def messages(self) -> list[dict[str, Any]]:
        try:
            response = await self.http.get(self.pickup_url)
        except httpx.HTTPError as exc:
            raise RegisterError(f"取件地址请求失败：{exc}") from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise RegisterError(f"取件地址返回非 JSON（HTTP {response.status_code}）") from exc
        if not response.is_success or payload.get("success") is not True:
            message = payload.get("message") or f"HTTP {response.status_code}"
            raise RegisterError(f"取件地址读取失败：{message}")
        return (payload.get("data") or {}).get("messages") or []

    async def snapshot_message_keys(self, alias: str = "") -> set[tuple[str, str]]:
        """记录发码前已有的邮件标识，避免后续误读旧验证码。"""
        messages = await self.messages()
        return {key for message in messages if (key := message_key(message)) is not None}

    def _mark_used(self, message: dict[str, Any]) -> None:
        key = message_key(message)
        if key is not None:
            self._used_message_keys.add(key)

    async def wait_code(
        self,
        alias: str,
        sent_after: float,
        timeout: int = 150,
        *,
        exclude_keys: set[tuple[str, str]] | None = None,
    ) -> str:
        deadline = time.monotonic() + timeout
        started = time.monotonic()
        last_notice = started
        ignored_keys = set(exclude_keys or ()) | self._used_message_keys
        step(f"{alias}：等待邮件验证码（最多 {timeout} 秒）")
        while time.monotonic() < deadline:
            for message in await self.messages():
                key = message_key(message)
                if key is not None and key in ignored_keys:
                    continue
                # 新账号通常没有旧信；存在时间字段时只接收发码之后的新信。
                stamp = message.get("date") or message.get("received_at") or message.get("created_at")
                if stamp and not message_is_new(stamp, sent_after):
                    continue
                code = extract_code(message)
                if code:
                    self._mark_used(message)
                    step(f"{alias}：已收到验证码（用时 {time.monotonic() - started:.0f} 秒）", "success")
                    return code
            now = time.monotonic()
            if now - last_notice >= 15:
                last_notice = now
                step(f"{alias}：仍在等待验证码（已等待 {now - started:.0f} 秒）")
            await asyncio.sleep(3)
        raise RegisterError(f"等待 {alias} 的验证码超时（{timeout} 秒）")


def message_key(message: dict[str, Any]) -> tuple[str, str] | None:
    uid = str(message.get("uid") or message.get("id") or "").strip()
    if uid:
        return (str(message.get("folder") or "INBOX"), uid)
    stamp = str(message.get("date") or message.get("received_at") or message.get("created_at") or "").strip()
    subject = str(message.get("subject") or "").strip()
    if stamp or subject:
        return (stamp, subject)
    return None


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
    paths: list[Path] = []
    if local := os.getenv("LOCALAPPDATA"):
        paths.append(Path(local) / "ms-playwright")
    paths.extend([
        Path.home() / ".cache/ms-playwright",
        Path.home() / "Library/Caches/ms-playwright",
    ])
    candidates = []
    for root in paths:
        if not root.is_dir():
            continue
        candidates.extend(root.glob("chromium-*/chrome-win*/chrome.exe"))
        candidates.extend(root.glob("chromium-*/chrome-linux*/chrome"))
        candidates.extend(
            root.glob("chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing")
        )
        candidates.extend(root.glob("chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium"))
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
                raise RegisterError(f"Capcat 人机验证失败：{capcat_error_text(error)}；可更换网络、用有头模式或换浏览器配置重试")
            await asyncio.sleep(1)
        raise RegisterError("Capcat 人机验证超时")
    except PlaywrightError as exc:
        raise RegisterError(f"Capcat 浏览器操作失败：{exc}") from exc
    finally:
        await page.close()


async def browser_captcha_page(
    browser: Browser,
    base_url: str,
    timeout: int = 90,
    label: str = "",
) -> tuple[Any, str]:
    """返回保留打开的注册页面和 Capcat token，让后续请求共享浏览器会话。"""
    prefix = f"{label}：" if label else ""
    page = await browser.new_page(locale="zh-CN")
    try:
        url = base_url.rstrip("/") + "/register"
        step(f"{prefix}打开注册页 {url}")
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        step(f"{prefix}注册页已加载（{await page.title()}）")
        widget = page.locator("cap-widget")
        step(f"{prefix}等待 Capcat 组件加载")
        await widget.wait_for(state="attached", timeout=30_000)
        await widget.evaluate(
            """el => {
                window.__capToken = '';
                window.__capError = '';
                el.addEventListener('solve', e => window.__capToken = e.detail?.token || '');
                el.addEventListener('error', e => window.__capError = e.detail?.message || e.detail?.code || 'Capcat 验证失败');
            }"""
        )
        step(f"{prefix}已找到 Capcat 组件，触发人机验证（超时 {timeout} 秒）")
        clicked = time.monotonic()
        await page.locator("cap-widget .captcha-trigger").click(timeout=15_000)
        step(f"{prefix}已点击人机验证，等待验证结果")
        last_notice = clicked
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            token = await page.evaluate("window.__capToken")
            error = await page.evaluate("window.__capError")
            if token:
                step(f"{prefix}Capcat 人机验证通过（用时 {time.monotonic() - clicked:.1f} 秒）", "success")
                return page, str(token)
            if error:
                readable = capcat_error_text(error)
                step(f"{prefix}Capcat 人机验证失败：{readable}", "error")
                raise RegisterError(f"Capcat 人机验证失败：{readable}；可更换网络、用有头模式或换浏览器配置重试")
            now = time.monotonic()
            if now - last_notice >= 15:
                last_notice = now
                step(f"{prefix}仍在等待人机验证（已等待 {now - clicked:.0f} 秒）")
            await asyncio.sleep(1)
        step(f"{prefix}Capcat 人机验证超时（{timeout} 秒）", "error")
        raise RegisterError("Capcat 人机验证超时")
    except Exception:
        await page.close()
        raise


async def browser_fetch(
    page: Any, method: str, path: str, payload: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    """在页面同源会话中执行 fetch，返回原始状态码与 JSON，便于调用方区分错误码。"""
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
    return int(result["status"]), data


async def browser_api(page: Any, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    """在注册页面上执行与官网一致的 fetch，Cookie/CSRF/Origin 均由浏览器处理。"""
    status, data = await browser_fetch(page, method, path, payload)
    if not 200 <= status < 300:
        error = data.get("error") or {}
        params = error.get("params")
        detail = f" {params}" if params else ""
        raise RegisterError(f"YesCaptcha {path}：{error.get('code') or status}{detail}")
    return data


async def solve_captcha_on_page(page: Any, timeout: int = 90, label: str = "") -> str:
    """重置并重新求解页面上的 Capcat，供同一会话的登录请求使用。"""
    prefix = f"{label}：" if label else ""
    widget = page.locator("cap-widget")
    await widget.wait_for(state="attached", timeout=15_000)
    await widget.evaluate("el => { el.reset(); window.__capToken = ''; window.__capError = ''; }")
    step(f"{prefix}重新触发 Capcat 人机验证（超时 {timeout} 秒）")
    clicked = time.monotonic()
    await page.locator("cap-widget .captcha-trigger").click(timeout=15_000)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        token = await page.evaluate("window.__capToken")
        error = await page.evaluate("window.__capError")
        if token:
            step(f"{prefix}Capcat 人机验证通过（用时 {time.monotonic() - clicked:.1f} 秒）", "success")
            return str(token)
        if error:
            readable = capcat_error_text(error)
            step(f"{prefix}Capcat 人机验证失败：{readable}", "error")
            raise RegisterError(f"Capcat 验证失败：{readable}")
        await asyncio.sleep(1)
    step(f"{prefix}Capcat 人机验证超时（{timeout} 秒）", "error")
    raise RegisterError("Capcat 验证超时")


def _client_key_from(data: dict[str, Any]) -> str:
    key = data.get("client_key") or data.get("clientKey") or data.get("key") or ""
    if isinstance(key, dict):
        key = key.get("client_key") or key.get("key") or ""
    return str(key)


async def read_client_key(page: Any) -> str:
    """已登录会话直接读取 ClientKey；注册接口通常也会建立会话。"""
    return _client_key_from(await browser_api(page, "GET", "/key"))


async def browser_login(
    page: Any,
    email: str,
    password: str,
    mail: Any,
    timeout: int = 150,
    label: str = "",
) -> str:
    """在注册页面同一会话中登录，必要时处理邮件二次验证，返回 ClientKey。"""
    prefix = f"{label or email}："
    login_page = page
    step(f"{prefix}打开登录页")
    await login_page.goto("https://yescaptcha.com/login", wait_until="domcontentloaded", timeout=60_000)
    try:
        state = await browser_api(login_page, "GET", "/auth/login-state")
        token = "dev"
        if state.get("captcha"):
            step(f"{prefix}登录页需要 Capcat 人机验证")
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
            clicked = time.monotonic()
            await login_page.locator("cap-widget .captcha-trigger").click(timeout=15_000)
            step(f"{prefix}已触发登录页人机验证，等待结果")
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                token = await login_page.evaluate("window.__capToken")
                error = await login_page.evaluate("window.__capError")
                if token:
                    step(f"{prefix}登录页 Capcat 验证通过（用时 {time.monotonic() - clicked:.1f} 秒）", "success")
                    break
                if error:
                    readable = capcat_error_text(error)
                    step(f"{prefix}登录页 Capcat 验证失败：{readable}", "error")
                    raise RegisterError(f"登录页 Capcat 验证失败：{readable}")
                await asyncio.sleep(1)
            else:
                step(f"{prefix}登录页 Capcat 验证超时（{timeout} 秒）", "error")
                raise RegisterError("登录页 Capcat 验证超时")
        else:
            step(f"{prefix}登录页无需人机验证")
        before_keys = await mail.snapshot_message_keys(email) if hasattr(mail, "snapshot_message_keys") else set()
        sent_after = time.time()
        step(f"{prefix}提交登录请求")
        data = await browser_api(
            login_page, "POST", "/auth/login",
            {"email": email, "password": password, "captcha_token": token, "lang": "zh"},
        )
        if data.get("stage") != "full":
            step(f"{prefix}登录需要邮件二次验证")
            code = await mail.wait_code(email, sent_after, timeout, exclude_keys=before_keys)
            await browser_api(login_page, "POST", "/auth/login/verify", {"code": code})
            step(f"{prefix}登录验证码已提交")
        key = _client_key_from(await browser_api(login_page, "GET", "/key"))
        if not key:
            step(f"{prefix}登录成功，但响应中没有 ClientKey", "error")
            raise RegisterError("登录成功，但响应中没有 ClientKey")
        step(f"{prefix}登录成功，已读取 ClientKey", "success")
        return key
    finally:
        pass


def save_result(result: Result, path: Path) -> None:
    exists = path.exists() and path.stat().st_size > 0
    if exists:
        with path.open("r", newline="", encoding="utf-8-sig") as file:
            reader = csv.DictReader(file)
            current_fields = tuple(reader.fieldnames or ())
            rows = list(reader)
        if current_fields != RESULT_FIELDS:
            # 新版本增加了试用点数等列：按新表头重写已有记录，避免追加行错位。
            with path.open("w", newline="", encoding="utf-8-sig") as file:
                writer = csv.DictWriter(file, fieldnames=RESULT_FIELDS, extrasaction="ignore")
                writer.writeheader()
                for row in rows:
                    writer.writerow({field: row.get(field, "") for field in RESULT_FIELDS})
            exists = True
    with path.open("a", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=RESULT_FIELDS)
        if not exists:
            writer.writeheader()
        writer.writerow(asdict(result))


async def register_one(browser: Browser, args: argparse.Namespace, mailbox: dict[str, Any], proxy: str = "") -> Result:
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    username = "yc" + "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(12))
    password = make_password()
    email = str(mailbox.get("email") or "").strip().lower()
    proxy_server = proxy or args.yescaptcha_proxy
    mail = PickupMail(str(mailbox.get("pickup_url") or ""), args.icloud_proxy)
    result = Result(now, email, password, username, "created_alias")
    page: Any = None
    try:
        page, token = await browser_captcha_page(browser, args.yescaptcha_url, args.captcha_timeout, label=email)
        step(f"{email}：请求发送注册验证码")
        before_keys = await mail.snapshot_message_keys(email)
        sent_after = time.time()
        await browser_api(page, "POST", "/auth/send-code", {"email": email, "action": "register", "captcha_token": token})
        result.status = "code_sent"
        step(f"{email}：验证码已发送至邮箱，等待收件")
        code = await mail.wait_code(email, sent_after, args.mail_timeout, exclude_keys=before_keys)
        step(f"{email}：提交注册请求（用户名 {username}）")
        # 与官网行为一致：提交时复用本次 Capcat token。
        await browser_api(
            page,
            "POST",
            "/auth/register",
            {"email": email, "code": code, "username": username, "password": password, "captcha_token": token, "lang": "zh"},
        )
        result.status = "registered"
        step(f"{email}：注册接口返回成功", "success")

        async def login_for_key() -> str:
            if result.client_key:
                return result.client_key
            try:
                result.client_key = await read_client_key(page)
            except Exception:
                result.client_key = ""
            if not result.client_key:
                try:
                    result.client_key = await browser_login(page, email, password, mail, args.mail_timeout, label=email)
                except Exception as exc:
                    result.error = f"已注册成功；读取 ClientKey 失败：{exc}"
                    print(f"[-] {email}：注册成功，但读取 ClientKey 失败：{exc}", flush=True)
                    raise
            result.status = "registered_with_key"
            return result.client_key

        if args.claim_trial:
            from trial import claim_trial_rewards

            outcome = await claim_trial_rewards(
                page,
                result.client_key,
                key_provider=login_for_key,
                api_url=args.api_url,
                proxy=proxy_server,
                max_wait=args.trial_wait,
                captcha_timeout=args.captcha_timeout,
                log=lambda message, kind="info": print(f"[*] {message}", flush=True),
            )
            result.trial_status = outcome.status
            result.trial_points = outcome.claimed
            result.trial_balance = outcome.balance
            result.trial_error = outcome.error
            print(f"[*] {email}：{outcome.summary}", flush=True)
        if args.fetch_key and not result.client_key:
            try:
                await login_for_key()
            except Exception:
                pass
    except Exception as exc:
        result.status = "failed"
        result.error = str(exc)
    finally:
        if page is not None:
            await page.close()
        await mail.close()
    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="YesCaptcha 批量注册机（本地邮箱清单）")
    parser.add_argument("-n", "--count", type=int, default=1, help="注册数量，默认 1")
    parser.add_argument("--interval", type=float, default=5, help="每个账号之间的间隔秒数")
    parser.add_argument("--mail-timeout", type=int, default=150, help="等待邮件验证码秒数")
    parser.add_argument("--captcha-timeout", type=int, default=90, help="等待 Capcat 验证秒数")
    parser.add_argument("--output", type=Path, default=ROOT / "accounts.csv")
    parser.add_argument("--headless", action="store_true", help="无头浏览器；被 Capcat 拦截时改用有头模式")
    parser.add_argument("--fetch-key", action="store_true", help="注册后登录并读取 ClientKey（登录可能要求二次邮件验证）")
    parser.add_argument(
        "--claim-trial",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="注册后领取 500 体验点数，完成首个任务后再领 1000 点（首次领取需注册满 10 分钟）",
    )
    parser.add_argument("--trial-wait", type=int, default=660, help="等待首次体验点数可领取的最长秒数")
    parser.add_argument("--dry-run", action="store_true", help="只检查邮箱取件地址，不触发注册")
    parser.add_argument("--yescaptcha-url", default=env("YESCAPTCHA_BASE_URL", "https://yescaptcha.com"))
    parser.add_argument("--api-url", default=env("YESCAPTCHA_API_URL", "https://api.yescaptcha.com"))
    parser.add_argument("--icloud-proxy", default=env("ICLOUD_PROXY"), help="取件地址请求使用的代理")
    parser.add_argument("--yescaptcha-proxy", default=env("YESCAPTCHA_PROXY"))
    parser.add_argument("--proxy-api", default=env("PROXY_ROTATE_URL"), help="每次注册前提取一个新代理的 API")
    parser.add_argument(
        "--proxy-scheme",
        default=env("PROXY_EXTRACT_SCHEME", DEFAULT_EXTRACT_SCHEME),
        choices=["http", "https", "socks5", "socks5h"],
        help="提取结果的代理协议，默认 socks5",
    )
    args = parser.parse_args()
    if args.count < 1:
        parser.error("--count 必须大于 0")
    args.headless = args.headless or env("HEADLESS", "false").lower() in {"1", "true", "yes"}
    args.fetch_key = args.fetch_key or args.claim_trial
    return args


async def main() -> int:
    args = parse_args()
    from mailbox_store import available_mailboxes, bind_result, release_registering, sync_accounts_csv, update_mailbox

    mailboxes = available_mailboxes(args.count)
    if not mailboxes:
        print("[-] 邮箱清单中没有可用邮箱：请先导入包含 email、pickup_url 的 CSV。", file=sys.stderr)
        return 1
    total = len(mailboxes)
    if total < args.count:
        print(f"[*] 仅找到 {total} 个可用邮箱，本次注册 {total} 个（请求 {args.count} 个）。", flush=True)

    if args.dry_run:
        for mailbox in mailboxes:
            mail = PickupMail(mailbox.get("pickup_url", ""), args.icloud_proxy)
            try:
                messages = await mail.messages()
                print(f"[*] {mailbox['email']}：取件地址可用，收件箱 {len(messages)} 封", flush=True)
            except Exception as exc:
                print(f"[-] {mailbox['email']}：{exc}", flush=True)
            finally:
                await mail.close()
                update_mailbox(mailbox["email"], status="")
        return 0

    successes = 0
    try:
        async with async_playwright() as p:
            executable = os.getenv("CHROMIUM_PATH") or await find_chromium()
            base_args = ["--disable-blink-features=AutomationControlled"]
            used_exits: set[str] = set()

            async def finish_one(index: int, mailbox: dict[str, Any], result: Result) -> None:
                nonlocal successes
                bind_result(result)
                sync_accounts_csv(args.output)
                if result.status == "failed":
                    print(f"[-] {result.email}：{result.error}", flush=True)
                else:
                    successes += 1
                    print(f"[+] {result.email}：{result.status}，密码 {result.password}", flush=True)
                    if result.client_key:
                        print(f"    ClientKey：{result.client_key}", flush=True)
                if index + 1 < total:
                    await asyncio.sleep(args.interval)

            async def dynamic_browser(label: str) -> tuple[Browser, dict[str, str] | None]:
                """每次注册前提取新代理，校验出口 IP 且不与本批重复。"""
                last_error = ""
                for attempt in range(1, 6):
                    try:
                        server = await fetch_extract_proxy(args.proxy_api, args.proxy_scheme)
                    except Exception as exc:
                        last_error = str(exc)
                        print(f"[-] {label} 第 {attempt}/5 次提取代理失败：{exc}", flush=True)
                        await asyncio.sleep(1)
                        continue
                    proxy = playwright_proxy(
                        server,
                        env("PROXY_USERNAME"),
                        env("PROXY_PASSWORD"),
                        scheme=args.proxy_scheme,
                    )
                    ok, reason = browser_proxy_supported(proxy)
                    if not ok:
                        raise RuntimeError(reason)
                    launch: dict[str, Any] = {
                        "headless": args.headless,
                        "args": base_args + browser_proxy_args(proxy, env("PROXY_DOH_URL")),
                    }
                    if executable:
                        launch["executable_path"] = executable
                    if proxy:
                        launch["proxy"] = proxy
                    browser: Browser | None = None
                    try:
                        browser = await p.chromium.launch(**launch)
                        exit_ip = await browser_exit_ip(browser)
                        if exit_ip in used_exits:
                            last_error = f"出口重复：{exit_ip}"
                            print(f"[*] {label} 第 {attempt}/5 次提取到重复出口 {exit_ip}，重新提取", flush=True)
                            await browser.close()
                            continue
                        used_exits.add(exit_ip)
                        print(f"[*] {label} 本次出口：{mask_proxy(server)} → {exit_ip}", flush=True)
                        return browser, proxy
                    except Exception as exc:
                        last_error = str(exc)
                        print(f"[-] {label} 第 {attempt}/5 次代理不可用（{mask_proxy(server)}）：{exc}", flush=True)
                        if browser is not None:
                            await browser.close()
                        await asyncio.sleep(1)
                raise RuntimeError(f"连续 5 次未拿到可用代理：{last_error}")

            if args.proxy_api:
                for index, mailbox in enumerate(mailboxes):
                    print(f"\n[{index + 1}/{total}] {mailbox['email']}：开始注册……", flush=True)
                    browser: Browser | None = None
                    try:
                        browser, proxy = await dynamic_browser(mailbox["email"])
                        result = await register_one(
                            browser,
                            args,
                            mailbox,
                            proxy=(proxy or {}).get("server", ""),
                        )
                    finally:
                        if browser is not None:
                            await browser.close()
                    await finish_one(index, mailbox, result)
            else:
                launch = {"headless": args.headless, "args": list(base_args)}
                if executable:
                    launch["executable_path"] = executable
                if args.yescaptcha_proxy:
                    proxy = playwright_proxy(
                        args.yescaptcha_proxy,
                        env("PROXY_USERNAME"),
                        env("PROXY_PASSWORD"),
                        scheme="http",
                    )
                    ok, reason = browser_proxy_supported(proxy)
                    if not ok:
                        raise RuntimeError(reason)
                    launch["proxy"] = proxy
                    launch["args"] += browser_proxy_args(proxy, env("PROXY_DOH_URL"))
                browser = await p.chromium.launch(**launch)
                try:
                    for index, mailbox in enumerate(mailboxes):
                        print(f"\n[{index + 1}/{total}] {mailbox['email']}：开始注册……", flush=True)
                        result = await register_one(browser, args, mailbox)
                        await finish_one(index, mailbox, result)
                finally:
                    await browser.close()
    except KeyboardInterrupt:
        print("\n已停止；已完成的结果已绑定到邮箱清单。", file=sys.stderr)
        return 130
    except Exception as exc:
        release_registering([mailbox["email"] for mailbox in mailboxes])
        print(f"[-] {exc}", file=sys.stderr)
        return 1
    print(f"\n完成：{successes}/{total}，结果：{args.output.resolve()}")
    return 0 if successes == total else 2


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
