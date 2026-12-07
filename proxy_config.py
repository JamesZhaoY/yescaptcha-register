"""代理配置、持久化和连通性检查。"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import httpx


ROOT = Path(__file__).resolve().parent
RUNTIME_DIR = ROOT / ".runtime"
RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
# SSLKEYLOGFILE 指向不存在或只读目录时，Python ssl 会直接拒绝创建 HTTP 客户端。
_ssl_log = Path(os.getenv("SSLKEYLOGFILE", "")) if os.getenv("SSLKEYLOGFILE") else None
try:
    if _ssl_log is None:
        raise OSError
    _ssl_log.parent.mkdir(parents=True, exist_ok=True)
    with _ssl_log.open("a", encoding="utf-8"):
        pass
except OSError:
    os.environ["SSLKEYLOGFILE"] = str(RUNTIME_DIR / "sslkey.log")
ENV_PATH = ROOT / ".env"
PROXY_KEYS = (
    "ICLOUD_PROXY",
    "YESCAPTCHA_PROXY",
    "PROXY_USERNAME",
    "PROXY_PASSWORD",
    "PROXY_ROTATE_URL",
    "PROXY_EXTRACT_SCHEME",
    "PROXY_DOH_URL",
)
DEFAULT_EXTRACT_SCHEME = "socks5"
DEFAULT_DOH_URL = "https://doh.pub/dns-query"
PROXY_SCHEMES = {"http", "https", "socks5", "socks5h"}


class ProxyError(RuntimeError):
    """代理提取或连通性检查失败。"""


def read_env() -> dict[str, str]:
    values: dict[str, str] = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
    for key in PROXY_KEYS:
        if os.getenv(key):
            values[key] = os.environ[key]
    return values


def update_env(values: dict[str, str]) -> None:
    lines = ENV_PATH.read_text(encoding="utf-8-sig").splitlines() if ENV_PATH.exists() else []
    seen: set[str] = set()
    output: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key in values:
            output.append(f"{key}={values[key]}")
            seen.add(key)
        else:
            output.append(line)
    output.extend(f"{key}={value}" for key, value in values.items() if key not in seen)
    ENV_PATH.write_text("\n".join(output) + "\n", encoding="utf-8")


def proxy_url(server: str, username: str = "", password: str = "") -> str:
    if not server:
        return ""
    if "://" not in server:
        server = "http://" + server
    parts = urlsplit(server)
    if not parts.hostname:
        raise ValueError("代理格式不正确，示例：http://127.0.0.1:7890 或 socks5://127.0.0.1:1080")
    auth = ""
    if username:
        auth = quote(username, safe="") + ":" + quote(password, safe="") + "@"
    elif parts.username:
        auth = parts.netloc.rsplit("@", 1)[0] + "@"
    return urlunsplit((parts.scheme, auth + parts.hostname + (f":{parts.port}" if parts.port else ""), parts.path, parts.query, ""))


def normalize_proxy_server(server: str, scheme: str = "http") -> str:
    """把 ``ip:port`` 补成带协议的代理地址；已有协议时保持原样。"""
    server = str(server or "").strip()
    if not server:
        return ""
    if "://" not in server:
        scheme = (scheme or "http").strip().lower()
        if scheme not in PROXY_SCHEMES:
            scheme = "http"
        server = f"{scheme}://{server}"
    # Chromium 不支持 socks5h://，统一成 socks5://；远端 DNS 由 DoH 参数负责。
    if server.lower().startswith("socks5h://"):
        server = "socks5://" + server[len("socks5h://") :]
    return server


def playwright_proxy(
    server: str,
    username: str = "",
    password: str = "",
    scheme: str = "http",
) -> dict[str, str] | None:
    server = normalize_proxy_server(server, scheme)
    if not server:
        return None
    parts = urlsplit(server)
    host = parts.hostname
    if not host:
        return None
    # 代理地址里内嵌的 user:pass 要拆成 Playwright 的 username/password；
    # Chromium 不会解析 server URL 里的认证信息。
    username = username or unquote(parts.username or "")
    password = password or unquote(parts.password or "")
    netloc = host + (f":{parts.port}" if parts.port else "")
    result: dict[str, str] = {
        "server": urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))
    }
    if username:
        result.update({"username": username, "password": password})
    return result


def browser_proxy_supported(proxy: dict[str, str] | None) -> tuple[bool, str]:
    """Chromium 不支持带用户名/密码的 SOCKS5；返回是否可用及原因。"""
    if not proxy:
        return True, ""
    if proxy.get("server", "").lower().startswith("socks5://") and proxy.get("username"):
        return False, "Chromium 不支持带认证的 SOCKS5 代理；请改用同一网关的 HTTP 代理端口（如 http://host:1080），或使用本地 HTTP→SOCKS5 转发"
    return True, ""


def browser_proxy_args(proxy: dict[str, str] | None, doh_url: str = "") -> list[str]:
    """SOCKS5 代理在 Chromium 里会被本地 DNS 解析；用 DoH 拿真实 IP。

    本机若启用了 Clash/Surge 的 fake-ip，系统 DNS 会返回 198.18.x.x，
    Chromium 把该假 IP 交给 SOCKS5 上游就会报 ERR_SSL_PROTOCOL_ERROR。
    """
    if not proxy or not proxy.get("server", "").lower().startswith("socks5://"):
        return []
    template = (doh_url or read_env().get("PROXY_DOH_URL") or DEFAULT_DOH_URL).strip()
    return [f"--dns-over-https-templates={template}", "--dns-over-https-mode=secure"]


def mask_proxy(server: str) -> str:
    """日志里隐藏代理账号密码，只保留协议、主机和端口。"""
    if not server:
        return "直连"
    try:
        parts = urlsplit(server if "://" in server else "http://" + server)
        host = parts.hostname or "?"
        port = f":{parts.port}" if parts.port else ""
        auth = " (auth)" if parts.username else ""
        return f"{parts.scheme}://{host}{port}{auth}"
    except ValueError:
        return "代理"


def _proxy_from_payload(payload: Any) -> list[str]:
    """兼容纯文本、JSON 数组和常见 JSON 字段。"""
    if isinstance(payload, str):
        return [line.strip() for line in payload.splitlines() if line.strip()]
    if isinstance(payload, dict):
        host = payload.get("ip") or payload.get("host") or payload.get("server")
        port = payload.get("port")
        if host and port:
            return [f"{host}:{port}"]
        values: list[str] = []
        for key in ("proxy", "proxies", "data", "result", "ip", "list"):
            if key in payload:
                values.extend(_proxy_from_payload(payload[key]))
        return values
    if isinstance(payload, list):
        values: list[str] = []
        for item in payload:
            values.extend(_proxy_from_payload(item))
        return values
    return []


async def fetch_extract_proxy(
    api_url: str,
    scheme: str = DEFAULT_EXTRACT_SCHEME,
    timeout: float = 30,
) -> str:
    """调用提取 API，返回一条可直接使用的代理地址（如 socks5://ip:port）。"""
    api_url = str(api_url or "").strip()
    if not api_url:
        raise ProxyError("未配置代理提取 API")
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, trust_env=False) as client:
            response = await client.get(api_url)
            response.raise_for_status()
            text = response.text.strip()
    except Exception as exc:
        raise ProxyError(f"提取代理请求失败：{exc}") from exc
    if not text:
        raise ProxyError("代理提取 API 返回空内容")
    candidates: list[str] = []
    if text.startswith(("{", "[")):
        try:
            candidates = _proxy_from_payload(json.loads(text))
        except (TypeError, ValueError):
            candidates = []
    if not candidates:
        candidates = _proxy_from_payload(text)
    if not candidates:
        raise ProxyError(f"无法解析代理提取结果：{text[:120]}")
    server = normalize_proxy_server(candidates[0], scheme)
    try:
        proxy_url(server)
    except ValueError as exc:
        raise ProxyError(f"代理提取结果格式不正确：{server[:120]}") from exc
    return server


async def browser_exit_ip(browser: Any, timeout: int = 30_000) -> str:
    """在已启动的浏览器里检查当前出口 IP。"""
    page = await browser.new_page()
    try:
        await page.goto("https://api.ipify.org?format=json", wait_until="domcontentloaded", timeout=timeout)
        body = (await page.text_content("body") or "").strip()
        try:
            ip = str(json.loads(body).get("ip") or "").strip()
        except (TypeError, ValueError):
            ip = body
        if not ip:
            raise ProxyError("出口 IP 检测返回空内容")
        try:
            ipaddress.ip_address(ip)
        except ValueError as exc:
            raise ProxyError(f"出口 IP 检测返回无效内容：{ip[:80]}") from exc
        return ip
    finally:
        await page.close()


def public_config(values: dict[str, str] | None = None) -> dict[str, Any]:
    values = values if values is not None else read_env()
    os.environ["SSLKEYLOGFILE"] = str(RUNTIME_DIR / "sslkey.log")
    return {
        "icloud_proxy": values.get("ICLOUD_PROXY", ""),
        "yescaptcha_proxy": values.get("YESCAPTCHA_PROXY", ""),
        "username": values.get("PROXY_USERNAME", ""),
        "password_set": bool(values.get("PROXY_PASSWORD", "")),
        "rotate_url": values.get("PROXY_ROTATE_URL", ""),
        "extract_scheme": values.get("PROXY_EXTRACT_SCHEME", DEFAULT_EXTRACT_SCHEME) or DEFAULT_EXTRACT_SCHEME,
        "doh_url": values.get("PROXY_DOH_URL", DEFAULT_DOH_URL) or DEFAULT_DOH_URL,
    }


def save_config(data: dict[str, Any]) -> dict[str, Any]:
    current = read_env()
    scheme = str(data.get("extract_scheme") or current.get("PROXY_EXTRACT_SCHEME") or DEFAULT_EXTRACT_SCHEME).strip().lower()
    if scheme not in PROXY_SCHEMES:
        scheme = DEFAULT_EXTRACT_SCHEME
    values = {
        "ICLOUD_PROXY": str(data.get("icloud_proxy", "")).strip(),
        "YESCAPTCHA_PROXY": str(data.get("yescaptcha_proxy", "")).strip(),
        "PROXY_USERNAME": str(data.get("username", "")).strip(),
        "PROXY_PASSWORD": str(data.get("password", "")) or current.get("PROXY_PASSWORD", ""),
        "PROXY_ROTATE_URL": str(data.get("rotate_url", "")).strip(),
        "PROXY_EXTRACT_SCHEME": scheme,
        "PROXY_DOH_URL": str(data.get("doh_url") or current.get("PROXY_DOH_URL") or DEFAULT_DOH_URL).strip(),
    }
    # 启动前校验地址，避免任务运行到一半才暴露格式问题。
    proxy_url(values["ICLOUD_PROXY"])
    proxy_url(values["YESCAPTCHA_PROXY"])
    update_env(values)
    for key, value in values.items():
        os.environ[key] = value
    return public_config(values)


async def test_proxies(data: dict[str, Any]) -> dict[str, Any]:
    config = save_config(data)
    username = config["username"]
    password = read_env().get("PROXY_PASSWORD", "")
    results: dict[str, Any] = {}

    async def check(server: str, target: str) -> dict[str, Any]:
        url = proxy_url(server, username, password)
        async with httpx.AsyncClient(proxy=url or None, timeout=20, follow_redirects=True, trust_env=False) as client:
            response = await client.get(target)
            return {"ok": response.is_success, "status": response.status_code, "proxy": mask_proxy(server)}

    for name, server, target in (
        ("icloud", config["icloud_proxy"], "https://icloud.22y.uk/"),
        ("yescaptcha", config["yescaptcha_proxy"], "https://yescaptcha.com/api/v1/config"),
    ):
        # 动态提取的单个代理可能拿到坏节点；连通性测试同样重试几次。
        attempts = 5 if name == "yescaptcha" and config.get("rotate_url") else 1
        last_error = ""
        for attempt in range(attempts):
            try:
                if name == "yescaptcha" and config.get("rotate_url"):
                    server = await fetch_extract_proxy(
                        config["rotate_url"],
                        config.get("extract_scheme", DEFAULT_EXTRACT_SCHEME),
                    )
                results[name] = await check(server, target)
                break
            except Exception as exc:
                last_error = str(exc)
                if attempt + 1 < attempts:
                    await asyncio.sleep(1)
        else:
            results[name] = {"ok": False, "proxy": mask_proxy(server), "error": last_error}
    return results
