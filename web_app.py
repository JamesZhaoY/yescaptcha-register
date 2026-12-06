"""YesCaptcha 注册机本地可视化控制台。"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import secrets
import string
import sys
import tempfile
import threading
import time
import webbrowser
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from browser_config import import_browser_settings, mask_token
from mailbox_store import load_mailboxes, save_mailboxes
from proxy_config import playwright_proxy, public_config, save_config, test_proxies
from register import ICloudMail, Result, YesCaptcha, browser_api, browser_captcha_page, browser_login, find_chromium, make_password, save_result


# 必须在导入 Playwright 之前设置：其 Node 驱动会继承进程启动时的 TEMP/TMP。
ROOT = Path(__file__).resolve().parent
_RUNTIME_EARLY = ROOT / ".runtime"
_RUNTIME_EARLY.mkdir(parents=True, exist_ok=True)
os.environ["TEMP"] = str(_RUNTIME_EARLY)
os.environ["TMP"] = str(_RUNTIME_EARLY)

from playwright.async_api import async_playwright

# Windows 当前用户的系统 Temp 可能被其他安全软件限制；统一用项目内可写目录。
RUNTIME_DIR = ROOT / ".runtime"
RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("TEMP", str(RUNTIME_DIR))
os.environ.setdefault("TMP", str(RUNTIME_DIR))
os.environ.setdefault("SSLKEYLOGFILE", str(RUNTIME_DIR / "sslkey.log"))
tempfile.tempdir = str(RUNTIME_DIR)
app = FastAPI(title="YesCaptcha 注册机", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


class Settings(BaseModel):
    token: str = ""
    account_id: str = ""
    base_url: str = "https://icloud.22y.uk"
    accounts: list[dict[str, Any]] = []
    aliases: list[dict[str, Any]] = []
    source: str = "尚未同步"
    profile: str = ""


class RunConfig(BaseModel):
    count: int = Field(default=1, ge=1, le=100)
    interval: float = Field(default=5, ge=0, le=600)
    headless: bool = False
    fetch_key: bool = False
    mail_timeout: int = Field(default=150, ge=30, le=600)
    captcha_timeout: int = Field(default=90, ge=20, le=300)
    reuse_mailboxes: bool = False


STATE = Settings()
LOGS: list[dict[str, Any]] = []
RESULTS: list[dict[str, Any]] = []
LISTENERS: set[asyncio.Queue] = set()
RUN_TASK: asyncio.Task | None = None
STOP_REQUESTED = False
LOOP: asyncio.AbstractEventLoop | None = None


def timestamp() -> str:
    return datetime.now().strftime("%H:%M:%S")


def log(message: str, kind: str = "info") -> None:
    item = {"time": timestamp(), "message": message, "kind": kind}
    LOGS.append(item)
    del LOGS[:-300]
    for queue in list(LISTENERS):
        try:
            queue.put_nowait({"type": "log", "data": item})
        except asyncio.QueueFull:
            pass


def public_settings() -> dict[str, Any]:
    data = STATE.model_dump()
    data["token_masked"] = mask_token(STATE.token) if STATE.token else ""
    data.pop("token", None)
    imported = load_mailboxes()
    if not data["aliases"] and imported.get("mailboxes"):
        data["aliases"] = imported["mailboxes"]
        data["account_id"] = imported.get("account_id", data["account_id"])
        data["imported_at"] = imported.get("imported_at", "")
    else:
        data["imported_at"] = imported.get("imported_at", "")
    data["proxy"] = public_config()
    return data


def serializable_result(result: Result) -> dict[str, Any]:
    data = asdict(result)
    RESULTS.insert(0, data)
    del RESULTS[200:]
    for queue in list(LISTENERS):
        try:
            queue.put_nowait({"type": "result", "data": data})
        except asyncio.QueueFull:
            pass
    return data


@app.get("/")
def index() -> FileResponse:
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/state")
def state() -> dict[str, Any]:
    return {"settings": public_settings(), "results": RESULTS, "running": RUN_TASK is not None and not RUN_TASK.done()}


@app.post("/api/import-browser")
async def import_browser() -> dict[str, Any]:
    global STATE
    try:
        imported = await import_browser_settings()
        STATE = Settings(**imported)
        pickup_count = sum(bool(alias.get("pickup_url")) for alias in STATE.aliases)
        log(f"已导入 {len(STATE.aliases)} 个邮箱、{pickup_count} 个取件地址", "success")
        return {"settings": public_settings(), "message": f"已初始化 {len(STATE.aliases)} 个邮箱及取件地址"}
    except Exception as exc:
        log(str(exc), "error")
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/select-account")
async def select_account(payload: dict[str, str]) -> dict[str, Any]:
    account_id = payload.get("account_id", "")
    if not account_id:
        raise HTTPException(400, "缺少 account_id")
    mail = ICloudMail(STATE.token, account_id, STATE.base_url)
    try:
        data = await mail.request("GET", "api/aliases", params={"account_id": account_id})
        STATE.account_id = account_id
        STATE.aliases = data.get("aliases") or []
        save_mailboxes(public_settings())
        return public_settings()
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        await mail.close()


@app.get("/api/events")
async def events() -> StreamingResponse:
    queue: asyncio.Queue = asyncio.Queue(maxsize=200)
    LISTENERS.add(queue)

    async def stream():
        try:
            yield f"data: {json.dumps({'type': 'snapshot', 'data': LOGS}, ensure_ascii=False)}\n\n"
            while True:
                item = await queue.get()
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
        finally:
            LISTENERS.discard(queue)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/proxy")
def get_proxy() -> dict[str, Any]:
    return public_config()


@app.post("/api/proxy")
def save_proxy(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        config = save_config(payload)
        log("代理出口配置已保存", "success")
        return config
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/proxy/test")
async def test_proxy(payload: dict[str, Any]) -> dict[str, Any]:
    results = await test_proxies(payload)
    for name, result in results.items():
        label = "iCloud" if name == "icloud" else "YesCaptcha"
        log(f"{label} 代理测试：" + (f"HTTP {result['status']}" if result["ok"] else result.get("error", "失败")), "success" if result["ok"] else "error")
    return results


@app.get("/api/mailboxes/export")
def export_mailboxes() -> FileResponse:
    path = ROOT / "mailboxes.csv"
    if not path.exists():
        raise HTTPException(404, "请先从浏览器初始化邮箱")
    return FileResponse(path, filename="mailboxes.csv", media_type="text/csv")


@app.get("/api/export")
def export_accounts() -> FileResponse:
    path = ROOT / "accounts.csv"
    if not path.exists():
        raise HTTPException(404, "还没有注册结果")
    return FileResponse(path, filename="yescaptcha-accounts.csv", media_type="text/csv")


@app.post("/api/run")
async def start_run(config: RunConfig) -> dict[str, Any]:
    global RUN_TASK, STOP_REQUESTED
    if RUN_TASK is not None and not RUN_TASK.done():
        raise HTTPException(409, "已有注册任务正在运行")
    if not STATE.token:
        raise HTTPException(400, "请先点击“从浏览器同步邮箱”")
    STOP_REQUESTED = False
    RUN_TASK = asyncio.create_task(run_batch(config))
    return {"ok": True}


@app.post("/api/stop")
async def stop_run() -> dict[str, Any]:
    global STOP_REQUESTED
    STOP_REQUESTED = True
    log("已请求停止：当前账号完成后退出", "info")
    return {"ok": True}


async def run_batch(config: RunConfig) -> None:
    mail = ICloudMail(STATE.token, STATE.account_id, STATE.base_url)
    successes = 0
    try:
        selected = await mail.select_account()
        log(f"开始注册 {config.count} 个账号，Apple 账号 {selected}（有头浏览器）")
        async with async_playwright() as p:
            executable = os.getenv("CHROMIUM_PATH") or await find_chromium()
            launch: dict[str, Any] = {"headless": False, "args": ["--disable-blink-features=AutomationControlled"]}
            if executable:
                launch["executable_path"] = executable
            proxy_values = public_config()
            proxy = playwright_proxy(proxy_values["yescaptcha_proxy"], proxy_values["username"], __import__("proxy_config").read_env().get("PROXY_PASSWORD", ""))
            if proxy:
                launch["proxy"] = proxy
                log(f"YesCaptcha 浏览器代理：{proxy['server']}")
            try:
                browser = await p.chromium.launch(**launch)
            except Exception as exc:
                if "EPERM" in str(exc) or "mkdtemp" in str(exc):
                    raise RuntimeError(f"浏览器临时目录不可写，已尝试使用 {RUNTIME_DIR}：{exc}") from exc
                raise
            try:
                for index in range(config.count):
                    if STOP_REQUESTED:
                        break
                    log(f"[{index + 1}/{config.count}] 创建 iCloud 隐私邮箱……")
                    result = await register_web_one(mail, browser, config)
                    serializable_result(result)
                    save_result(result, ROOT / "accounts.csv")
                    if result.status == "failed":
                        log(f"{result.email}：{result.error}", "error")
                    else:
                        successes += 1
                        log(f"{result.email} 注册成功，密码 {result.password}", "success")
                    if index + 1 < config.count and not STOP_REQUESTED:
                        await asyncio.sleep(config.interval)
            finally:
                await browser.close()
        log(f"任务完成：成功 {successes}/{config.count}，结果已写入 accounts.csv", "success")
    except Exception as exc:
        log(f"任务结束：{exc}", "error")
    finally:
        await mail.close()


async def register_web_one(mail: ICloudMail, browser: Any, config: RunConfig) -> Result:
    username = "yc" + "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(12))
    password = make_password()
    if config.reuse_mailboxes and STATE.aliases:
        used = {str(row.get("email", "")).lower() for row in RESULTS if row.get("status") != "failed"}
        available = [row for row in STATE.aliases if row.get("active", True) and str(row.get("email", "")).lower() not in used]
        if not available:
            raise RuntimeError("本地清单中没有可复用的邮箱")
        email = str(available[0]["email"]).lower()
    else:
        email = await mail.create_alias("YesCaptcha " + username)
    result = Result(datetime.now().astimezone().isoformat(timespec="seconds"), email, password, username, "created_alias")
    try:
        log(f"{email}：正在完成 Capcat 人机验证")
        page, token = await browser_captcha_page(browser, os.getenv("YESCAPTCHA_BASE_URL", "https://yescaptcha.com"), config.captcha_timeout)
        yc = YesCaptcha(os.getenv("YESCAPTCHA_BASE_URL", "https://yescaptcha.com"), os.getenv("YESCAPTCHA_PROXY", ""))
        try:
            sent_after = time.time()
            await browser_api(page, "POST", "/auth/send-code", {"email": email, "action": "register", "captcha_token": token})
            log(f"{email}：验证码已发送，等待邮件")
            code = await mail.wait_code(email, sent_after, config.mail_timeout)
            log(f"{email}：已读取验证码，提交注册")
            await browser_api(page, "POST", "/auth/register", {"email": email, "code": code, "username": username, "password": password, "captcha_token": token, "lang": "zh"})
            result.status = "registered"
            if config.fetch_key:
                try:
                    result.client_key = await browser_login(page, email, password, mail, config.mail_timeout)
                    result.status = "registered_with_key"
                    log(f"{email}：已读取 ClientKey", "success")
                except Exception as exc:
                    # 注册已成功，不能因为后续取 Key 失败把整条账号降级为 failed。
                    result.error = f"已注册成功；读取 ClientKey 失败：{exc}"
                    log(f"{email}：注册成功，但读取 ClientKey 失败：{exc}", "error")
        finally:
            await yc.close()
            await page.close()
    except Exception as exc:
        result.status = "failed"
        result.error = str(exc)
    return result


@app.on_event("startup")
async def startup() -> None:
    global LOOP
    LOOP = asyncio.get_running_loop()
    # 后台初始化不阻塞页面打开；失败时仍可在页面重试。
    async def initial_import() -> None:
        try:
            imported = await import_browser_settings()
            global STATE
            STATE = Settings(**imported)
            log(f"启动时已从本地浏览器读取 {len(STATE.accounts)} 个 Apple 账号", "success")
        except Exception as exc:
            log(f"启动时浏览器同步未完成：{exc}", "info")

    asyncio.create_task(initial_import())


def main() -> None:
    port = int(os.getenv("PORT", "8765"))
    if "--no-browser" not in sys.argv:
        threading.Timer(1.2, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
