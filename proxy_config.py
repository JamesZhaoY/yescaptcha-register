"""代理配置、持久化和连通性检查。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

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
)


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


def playwright_proxy(server: str, username: str = "", password: str = "") -> dict[str, str] | None:
    if not server:
        return None
    result: dict[str, str] = {"server": server if "://" in server else "http://" + server}
    if username:
        result.update({"username": username, "password": password})
    return result


def public_config(values: dict[str, str] | None = None) -> dict[str, Any]:
    values = values if values is not None else read_env()
    os.environ["SSLKEYLOGFILE"] = str(RUNTIME_DIR / "sslkey.log")
    return {
        "icloud_proxy": values.get("ICLOUD_PROXY", ""),
        "yescaptcha_proxy": values.get("YESCAPTCHA_PROXY", ""),
        "username": values.get("PROXY_USERNAME", ""),
        "password_set": bool(values.get("PROXY_PASSWORD", "")),
        "rotate_url": values.get("PROXY_ROTATE_URL", ""),
    }


def save_config(data: dict[str, Any]) -> dict[str, Any]:
    current = read_env()
    values = {
        "ICLOUD_PROXY": str(data.get("icloud_proxy", "")).strip(),
        "YESCAPTCHA_PROXY": str(data.get("yescaptcha_proxy", "")).strip(),
        "PROXY_USERNAME": str(data.get("username", "")).strip(),
        "PROXY_PASSWORD": str(data.get("password", "")) or current.get("PROXY_PASSWORD", ""),
        "PROXY_ROTATE_URL": str(data.get("rotate_url", "")).strip(),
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
    for name, server, target in (
        ("icloud", config["icloud_proxy"], "https://icloud.22y.uk/"),
        ("yescaptcha", config["yescaptcha_proxy"], "https://yescaptcha.com/api/v1/config"),
    ):
        try:
            url = proxy_url(server, username, password)
            async with httpx.AsyncClient(proxy=url or None, timeout=20, follow_redirects=True, trust_env=False) as client:
                response = await client.get(target)
                results[name] = {"ok": response.is_success, "status": response.status_code, "proxy": server or "直连"}
        except Exception as exc:
            results[name] = {"ok": False, "proxy": server or "直连", "error": str(exc)}
    return results
