"""从本地 Chrome/Chromium 的 localStorage 快照读取 iCloud 管理台配置。"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import httpx

from register import ICloudMail, env
from mailbox_store import save_mailboxes


TOKEN_KEY = b"icloud-prime.api-token"


def save_env_settings(token: str, account_id: str) -> None:
    """把已验证的浏览器配置同步给命令行，其他 .env 项保持不变。"""
    path = Path(__file__).resolve().parent / ".env"
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    values = {"ICLOUD_API_TOKEN": token, "ICLOUD_ACCOUNT_ID": account_id}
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
    path.write_text("\n".join(output) + "\n", encoding="utf-8")


def chrome_storage_roots() -> list[Path]:
    roots: list[Path] = []
    local = Path(os.getenv("LOCALAPPDATA", ""))
    appdata = Path(os.getenv("APPDATA", ""))
    for relative in (
        r"Google\Chrome\User Data",
        r"Microsoft\Edge\User Data",
        r"Chromium\User Data",
        r"Google\Chrome SxS\User Data",
    ):
        base = local / relative
        for profile in ("Default", "Profile 1", "Profile 2", "Profile 3"):
            roots.append(base / profile / "Local Storage" / "leveldb")
    if appdata:
        roots.append(appdata / r"Mozilla\Firefox\Profiles")
    return roots


def read_token_from_storage(root: Path) -> tuple[str, str] | None:
    """只读扫描 LevelDB 文件，支持 Chrome 默认的 UTF-8 和 UTF-16LE 值。"""
    if not root.is_dir():
        return None
    latest: tuple[float, str, str] | None = None
    for path in root.iterdir():
        if path.suffix.lower() not in {".log", ".ldb"}:
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        for match in re.finditer(TOKEN_KEY, data):
            tail = data[match.end() : match.end() + 220]
            for raw in re.findall(rb"[\x20-\x7e]{32,160}", tail[:150]):
                value = raw.decode("ascii", errors="ignore")
                if re.fullmatch(r"[0-9a-fA-F]{32,128}", value):
                    candidate = (path.stat().st_mtime, str(root), value)
                    if latest is None or candidate[0] > latest[0]:
                        latest = candidate
            # 少数 Chrome 配置把 localStorage 值存为 UTF-16LE。
            for raw in re.findall(rb"(?:[\x20-\x7e]\x00){32,128}", tail):
                value = raw.decode("utf-16-le", errors="ignore")
                if re.fullmatch(r"[0-9a-fA-F]{32,128}", value):
                    candidate = (path.stat().st_mtime, str(root), value)
                    if latest is None or candidate[0] > latest[0]:
                        latest = candidate
    return (latest[1], latest[2]) if latest else None


def read_browser_token() -> dict[str, str]:
    found = [item for root in chrome_storage_roots() if (item := read_token_from_storage(root))]
    if not found:
        raise RuntimeError("未在 Chrome/Edge 的本地存储中找到 iCloud Token，请先打开并登录 https://icloud.22y.uk/")
    # 按 profile 目录去重，选最近写入的 Token。
    unique = {profile: token for profile, token in found}
    profile, token = list(unique.items())[-1]
    return {"token": token, "profile": profile, "source": "chrome"}


def public_account(account: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": account.get("id", ""),
        "name": account.get("name") or account.get("icloud_email") or account.get("real_email") or "Apple",
        "icloud_email": account.get("icloud_email", ""),
        "real_email": account.get("real_email", ""),
        "host": account.get("host", ""),
        "status": account.get("status", ""),
    }


async def import_browser_settings(include_aliases: bool = True) -> dict[str, Any]:
    browser = read_browser_token()
    token = browser["token"]
    base_url = env("ICLOUD_BASE_URL", "https://icloud.22y.uk")
    mail = ICloudMail(token, base_url=base_url, proxy=env("ICLOUD_PROXY"))
    try:
        accounts = await mail.request("GET", "api/accounts")
        selected = env("ICLOUD_ACCOUNT_ID") or (accounts[0].get("id") if accounts else "")
        aliases: list[dict[str, Any]] = []
        if include_aliases and selected:
            data = await mail.request("GET", "api/aliases", params={"account_id": selected})
            aliases = data.get("aliases") or []
    finally:
        await mail.close()
    result = {
        "token": token,
        "account_id": selected,
        "base_url": base_url,
        "profile": browser["profile"],
        "source": "本地 Chrome/Edge localStorage",
        "accounts": [public_account(account) for account in accounts],
        "aliases": aliases,
    }
    save_mailboxes(result)
    save_env_settings(token, selected)
    return result


def mask_token(token: str) -> str:
    return token[:6] + "…" + token[-4:] if len(token) > 14 else "已读取"


if __name__ == "__main__":
    print(json.dumps(read_browser_token(), ensure_ascii=False, indent=2))
