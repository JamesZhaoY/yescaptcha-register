"""YesCaptcha 注册机本地可视化控制台（本地邮箱清单版）。"""

from __future__ import annotations

import asyncio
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

from mailbox_store import (
    available_mailboxes,
    bind_result,
    counts,
    get_mailbox,
    import_accounts_csv,
    import_mailboxes,
    load_rows,
    release_registering,
    reset_mailbox,
    results_rows,
    sync_accounts_csv,
    update_mailbox,
)
from proxy_config import (
    DEFAULT_EXTRACT_SCHEME,
    browser_exit_ip,
    browser_proxy_args,
    browser_proxy_supported,
    fetch_extract_proxy,
    mask_proxy,
    playwright_proxy,
    public_config,
    read_env,
    save_config,
    test_proxies,
)
from register import (
    PickupMail,
    Result,
    YesCaptcha,
    browser_api,
    browser_captcha_page,
    browser_login,
    find_chromium,
    make_password,
    read_client_key,
    set_step_logger,
)
from trial import TrialOutcome, claim_first_reward, claim_second_reward, claim_trial_rewards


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


class RunConfig(BaseModel):
    count: int = Field(default=1, ge=1, le=100)
    interval: float = Field(default=5, ge=0, le=600)
    headless: bool = False
    fetch_key: bool = False
    mail_timeout: int = Field(default=150, ge=30, le=600)
    captcha_timeout: int = Field(default=90, ge=20, le=300)
    claim_trial: bool = True
    trial_wait: int = Field(default=660, ge=0, le=1800)


class TrialBatchConfig(BaseModel):
    wait: int = Field(default=0, ge=0, le=1800)
    include_claimed: bool = False
    mail_timeout: int = Field(default=150, ge=30, le=600)
    captcha_timeout: int = Field(default=90, ge=20, le=300)


class AccountClaimConfig(BaseModel):
    email: str
    stage: str
    wait: int = Field(default=0, ge=0, le=1800)
    mail_timeout: int = Field(default=150, ge=30, le=600)
    captcha_timeout: int = Field(default=90, ge=20, le=300)


LOGS: list[dict[str, Any]] = []
RESULTS: list[dict[str, Any]] = []
LISTENERS: set[asyncio.Queue] = set()
RUN_TASK: asyncio.Task | None = None
TRIAL_TASK: asyncio.Task | None = None
ACCOUNT_TASK: asyncio.Task | None = None
ACCOUNT_EMAIL = ""
ACCOUNT_STAGE = ""
STOP_REQUESTED = False
TRIAL_STOP_REQUESTED = False
LOOP: asyncio.AbstractEventLoop | None = None


def timestamp() -> str:
    return datetime.now().strftime("%H:%M:%S")


def broadcast(kind: str, data: Any) -> None:
    for queue in list(LISTENERS):
        try:
            queue.put_nowait({"type": kind, "data": data})
        except asyncio.QueueFull:
            pass


def log(message: str, kind: str = "info") -> None:
    item = {"time": timestamp(), "message": message, "kind": kind}
    LOGS.append(item)
    del LOGS[:-300]
    broadcast("log", item)


# register.py 里的导航 / 人机验证 / 取码等分步日志统一写进控制台日志。
set_step_logger(log)


async def launch_browser_with_proxy(
    playwright: Any,
    *,
    headless: bool = False,
    used_exits: set[str] | None = None,
    attempts: int = 5,
    label: str = "YesCaptcha",
) -> tuple[Any, dict[str, str] | None, str]:
    """启动浏览器；配置了提取 API 时，每次换一个新出口并校验不重复。"""
    used_exits = used_exits if used_exits is not None else set()
    values = public_config()
    extract_url = str(values.get("rotate_url") or "").strip()
    scheme = str(values.get("extract_scheme") or DEFAULT_EXTRACT_SCHEME)
    username = str(values.get("username") or "")
    password = read_env().get("PROXY_PASSWORD", "")
    doh_url = str(values.get("doh_url") or "")

    def launch_args(proxy: dict[str, str] | None) -> list[str]:
        return ["--disable-blink-features=AutomationControlled", *browser_proxy_args(proxy, doh_url)]

    executable = os.getenv("CHROMIUM_PATH") or await find_chromium()
    last_error = ""

    if not extract_url:
        proxy = playwright_proxy(values.get("yescaptcha_proxy", ""), username, password, scheme="http")
        ok, reason = browser_proxy_supported(proxy)
        if not ok:
            raise RuntimeError(reason)
        launch: dict[str, Any] = {"headless": headless, "args": launch_args(proxy)}
        if executable:
            launch["executable_path"] = executable
        if proxy:
            launch["proxy"] = proxy
            auth = " (auth)" if proxy.get("username") else ""
            log(f"{label} 浏览器代理：{mask_proxy(proxy['server'])}{auth}")
        try:
            browser = await playwright.chromium.launch(**launch)
        except Exception as exc:
            if "EPERM" in str(exc) or "mkdtemp" in str(exc):
                raise RuntimeError(f"浏览器临时目录不可写，已尝试使用 {RUNTIME_DIR}：{exc}") from exc
            raise
        log(f"{label}：浏览器已启动（{'无头' if headless else '有头 / Xvfb'}）")
        return browser, proxy, ""

    for attempt in range(1, attempts + 1):
        try:
            server = await fetch_extract_proxy(extract_url, scheme)
        except Exception as exc:
            last_error = str(exc)
            log(f"{label} 第 {attempt}/{attempts} 次提取代理失败：{exc}", "error")
            await asyncio.sleep(1)
            continue
        proxy = playwright_proxy(server, username, password, scheme=scheme)
        ok, reason = browser_proxy_supported(proxy)
        if not ok:
            raise RuntimeError(reason)
        launch = {"headless": headless, "args": launch_args(proxy)}
        if executable:
            launch["executable_path"] = executable
        if proxy:
            launch["proxy"] = proxy
        browser = None
        try:
            browser = await playwright.chromium.launch(**launch)
            exit_ip = await browser_exit_ip(browser)
            if exit_ip in used_exits:
                last_error = f"出口重复：{exit_ip}"
                log(f"{label} 第 {attempt}/{attempts} 次提取到重复出口 {exit_ip}，重新提取", "info")
                await browser.close()
                continue
            used_exits.add(exit_ip)
            log(f"{label} 本次出口：{mask_proxy(server)} → {exit_ip}")
            return browser, proxy, exit_ip
        except Exception as exc:
            last_error = str(exc)
            log(f"{label} 第 {attempt}/{attempts} 次代理不可用（{mask_proxy(server)}）：{exc}", "error")
            if browser is not None:
                await browser.close()
            await asyncio.sleep(1)
    raise RuntimeError(f"连续 {attempts} 次未拿到可用代理：{last_error}")


def mailbox_public(row: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if key != "password"}


def public_settings() -> dict[str, Any]:
    rows = load_rows()
    mailboxes = [mailbox_public(row) for row in rows]
    updated = max((row.get("updated_at", "") for row in rows), default="")
    return {
        "source": "本地邮箱清单",
        "mailboxes": mailboxes,
        "aliases": mailboxes,
        "counts": counts(),
        "imported_at": updated,
        "proxy": public_config(),
    }


def refresh_results() -> list[dict[str, Any]]:
    RESULTS[:] = results_rows()
    return RESULTS


def broadcast_mailbox(row: dict[str, Any] | None) -> None:
    if row:
        broadcast("mailbox", mailbox_public(row))


def trial_candidates(include_claimed: bool = False) -> list[dict[str, str]]:
    """已注册、有密码和取件地址、未领满 1500 点的邮箱。"""
    result = []
    for row in load_rows():
        if row["status"] not in {"registered", "registered_with_key"}:
            continue
        if not row["password"] or not row["pickup_url"]:
            continue
        try:
            points = int(float(row["trial_points"] or 0))
        except ValueError:
            points = 0
        if not include_claimed and row["trial_status"] == "claimed" and points >= 1500:
            continue
        result.append(row)
    return result


def record_trial_update(row: dict[str, Any], outcome: TrialOutcome, client_key: str = "") -> dict[str, Any]:
    """把领取结果绑定回邮箱清单，并推送给控制台。"""
    email = str(row.get("email") or "").lower()
    key = client_key or row.get("client_key", "")
    status_value = row.get("status") or "registered"
    if key and status_value == "registered":
        status_value = "registered_with_key"
    try:
        current_points = int(float(row.get("trial_points") or 0))
    except (TypeError, ValueError):
        current_points = 0
    try:
        current_balance = int(float(row.get("trial_balance") or 0))
    except (TypeError, ValueError):
        current_balance = 0
    first = "1" if outcome.first_claimed or row.get("trial_first") == "1" or current_points >= 500 else ""
    second = "1" if outcome.second_claimed or row.get("trial_second") == "1" or current_points >= 1500 else ""
    points = max(current_points, outcome.claimed)
    if first:
        points = max(points, 500)
    if second:
        points = max(points, 1500)
    balance = outcome.balance if outcome.status in {"claimed", "partial"} else current_balance
    fields = {
        "status": status_value,
        "client_key": key,
        "trial_status": outcome.status,
        "trial_first": first,
        "trial_second": second,
        "trial_points": points,
        "trial_balance": balance,
        "trial_error": outcome.error,
    }
    updated = update_mailbox(email, **fields)
    sync_accounts_csv(ROOT / "accounts.csv")
    data = next((item for item in RESULTS if str(item.get("email", "")).lower() == email), None)
    if data is None:
        data = {
            "time": datetime.now().astimezone().isoformat(timespec="seconds"),
            "email": row.get("email", ""),
            "password": row.get("password", ""),
            "username": row.get("username", ""),
            "status": fields["status"],
            "client_key": "",
            "error": "",
            "trial_status": "",
            "trial_first": "",
            "trial_second": "",
            "trial_points": 0,
            "trial_balance": 0,
            "trial_error": "",
        }
        RESULTS.insert(0, data)
        del RESULTS[200:]
    data.update(fields)
    broadcast("trial", data)
    broadcast_mailbox(updated)
    return data


def serializable_result(result: Result) -> dict[str, Any]:
    data = asdict(result)
    data["trial_first"] = "1" if result.trial_points >= 500 else ""
    data["trial_second"] = "1" if result.trial_points >= 1500 else ""
    RESULTS.insert(0, data)
    del RESULTS[200:]
    broadcast("result", data)
    return data


@app.get("/")
def index() -> FileResponse:
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/state")
def state() -> dict[str, Any]:
    return {
        "settings": public_settings(),
        "results": RESULTS,
        "running": RUN_TASK is not None and not RUN_TASK.done(),
        "trial_running": TRIAL_TASK is not None and not TRIAL_TASK.done(),
        "claim_running": ACCOUNT_TASK is not None and not ACCOUNT_TASK.done(),
        "claim_email": ACCOUNT_EMAIL,
        "claim_stage": ACCOUNT_STAGE,
    }


@app.post("/api/mailboxes/import")
def import_mailbox_list(payload: dict[str, str]) -> dict[str, Any]:
    content = str(payload.get("content") or "")
    if not content.strip():
        raise HTTPException(400, "导入内容为空")
    if len(content) > 20 * 1024 * 1024:
        raise HTTPException(400, "导入文件过大（上限 20 MB）")
    try:
        summary = import_mailboxes(content)
    except Exception as exc:
        log(f"邮箱导入失败：{exc}", "error")
        raise HTTPException(400, str(exc)) from exc
    log(
        f"邮箱导入完成：新增 {summary['added']}、更新 {summary['updated']}、跳过 {summary['skipped']}，"
        f"当前共 {summary['total']} 个邮箱",
        "success",
    )
    return {"settings": public_settings(), "message": f"已导入：新增 {summary['added']}，更新 {summary['updated']}，共 {summary['total']} 个邮箱"}


@app.post("/api/mailboxes/reset")
def reset_mailbox_status(payload: dict[str, str]) -> dict[str, Any]:
    email = str(payload.get("email") or "").strip()
    if not email:
        raise HTTPException(400, "缺少 email")
    row = reset_mailbox(email)
    if row is None:
        raise HTTPException(404, "邮箱清单中没有这个邮箱")
    sync_accounts_csv(ROOT / "accounts.csv")
    log(f"{email}：已重置为未注册，可重新使用", "info")
    broadcast_mailbox(row)
    return {"ok": True, "mailbox": mailbox_public(row), "settings": public_settings()}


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
        label = "取件" if name == "icloud" else "YesCaptcha"
        log(f"{label} 代理测试：" + (f"HTTP {result['status']}" if result["ok"] else result.get("error", "失败")), "success" if result["ok"] else "error")
    return results


@app.get("/api/mailboxes/export")
def export_mailboxes() -> FileResponse:
    path = ROOT / "mailboxes.csv"
    if not load_rows():
        raise HTTPException(404, "邮箱清单为空")
    return FileResponse(path, filename="mailboxes.csv", media_type="text/csv")


@app.get("/api/export")
def export_accounts() -> FileResponse:
    if not results_rows():
        raise HTTPException(404, "还没有已注册或失败的账号")
    path = sync_accounts_csv(ROOT / "accounts.csv")
    return FileResponse(path, filename="yescaptcha-accounts.csv", media_type="text/csv")


@app.post("/api/run")
async def start_run(config: RunConfig) -> dict[str, Any]:
    global RUN_TASK, STOP_REQUESTED
    if RUN_TASK is not None and not RUN_TASK.done():
        raise HTTPException(409, "已有注册任务正在运行")
    if TRIAL_TASK is not None and not TRIAL_TASK.done() or (ACCOUNT_TASK is not None and not ACCOUNT_TASK.done()):
        raise HTTPException(409, "体验点领取任务正在运行，请先等待完成")
    if not any(row["status"] in {"", "available"} and row["pickup_url"] for row in load_rows()):
        raise HTTPException(400, "邮箱清单中没有可用邮箱，请先导入邮箱和取件地址")
    STOP_REQUESTED = False
    RUN_TASK = asyncio.create_task(run_batch(config))
    return {"ok": True}


@app.post("/api/stop")
async def stop_run() -> dict[str, Any]:
    global STOP_REQUESTED
    STOP_REQUESTED = True
    log("已请求停止：当前账号完成后退出", "info")
    return {"ok": True}


@app.post("/api/claim-trial")
async def start_trial_claim(config: TrialBatchConfig = TrialBatchConfig()) -> dict[str, Any]:
    global TRIAL_TASK, TRIAL_STOP_REQUESTED
    if TRIAL_TASK is not None and not TRIAL_TASK.done():
        raise HTTPException(409, "体验点领取任务正在运行")
    if ACCOUNT_TASK is not None and not ACCOUNT_TASK.done():
        raise HTTPException(409, "正在为单个账号领取体验点，请稍候")
    if RUN_TASK is not None and not RUN_TASK.done():
        raise HTTPException(409, "注册任务正在运行，请等待完成")
    candidates = trial_candidates(config.include_claimed)
    if not candidates:
        raise HTTPException(400, "邮箱清单中没有可领取体验点的已注册账号")
    TRIAL_STOP_REQUESTED = False
    TRIAL_TASK = asyncio.create_task(run_trial_batch(candidates, config))
    return {"ok": True, "count": len(candidates)}


@app.post("/api/claim-trial/stop")
async def stop_trial_claim() -> dict[str, Any]:
    global TRIAL_STOP_REQUESTED
    TRIAL_STOP_REQUESTED = True
    log("已请求停止体验点领取：当前账号完成后退出", "info")
    return {"ok": True}


@app.post("/api/accounts/claim")
async def claim_account_reward(config: AccountClaimConfig) -> dict[str, Any]:
    global ACCOUNT_TASK, ACCOUNT_EMAIL, ACCOUNT_STAGE
    if config.stage not in {"first", "second"}:
        raise HTTPException(400, "stage 只能是 first 或 second")
    if ACCOUNT_TASK is not None and not ACCOUNT_TASK.done():
        raise HTTPException(409, "正在为账号领取体验点，请稍候")
    if TRIAL_TASK is not None and not TRIAL_TASK.done():
        raise HTTPException(409, "体验点批量领取任务正在运行")
    if RUN_TASK is not None and not RUN_TASK.done():
        raise HTTPException(409, "注册任务正在运行，请等待完成")
    row = get_mailbox(config.email)
    if row is None:
        raise HTTPException(404, "邮箱清单中没有这个账号")
    if not str(row.get("status", "")).startswith("registered"):
        raise HTTPException(400, "该邮箱还没有注册成功")
    if not row.get("pickup_url") or not row.get("password"):
        raise HTTPException(400, "该账号缺少取件地址或密码")
    if config.stage == "first" and row.get("trial_first") == "1":
        raise HTTPException(400, "该账号已领取 500 点")
    if config.stage == "second":
        if row.get("trial_first") != "1":
            raise HTTPException(400, "请先领取 500 点，再领取 1000 点")
        if row.get("trial_second") == "1":
            raise HTTPException(400, "该账号已领取 1000 点")
    ACCOUNT_EMAIL = row["email"]
    ACCOUNT_STAGE = config.stage
    ACCOUNT_TASK = asyncio.create_task(run_account_claim(row, config))
    broadcast("claim", {"running": True, "email": ACCOUNT_EMAIL, "stage": ACCOUNT_STAGE})
    return {"ok": True}


async def run_account_claim(row: dict[str, str], config: AccountClaimConfig) -> None:
    """登录单个账号，只领取 500 或只领取 1000 点。"""
    global ACCOUNT_EMAIL, ACCOUNT_STAGE
    email = row["email"]
    stage = config.stage
    label = "500" if stage == "first" else "1000"
    outcome: TrialOutcome | None = None
    log(f"{email}：登录并领取 {label} 体验点")
    mail = PickupMail(row.get("pickup_url", ""), os.getenv("ICLOUD_PROXY", ""))
    try:
        async with async_playwright() as p:
            browser, proxy, _ = await launch_browser_with_proxy(p, headless=False, used_exits=set(), label=email)
            proxy_server = (proxy or {}).get("server", "")
            context = None
            try:
                context = await browser.new_context(locale="zh-CN")
                page = await context.new_page()
                client_key = await browser_login(page, email, row.get("password", ""), mail, config.mail_timeout, label=email)
                log(f"{email}：登录成功，开始领取 {label} 点")
                if stage == "first":
                    outcome = await claim_first_reward(
                        page,
                        max_wait=config.wait,
                        captcha_timeout=config.captcha_timeout,
                        log=log,
                    )
                else:
                    outcome = await claim_second_reward(
                        page,
                        client_key,
                        api_url=os.getenv("YESCAPTCHA_API_URL", "https://api.yescaptcha.com"),
                        proxy=proxy_server,
                        timeout=config.captcha_timeout,
                        log=log,
                    )
                record_trial_update(row, outcome, client_key=client_key)
                log(
                    f"{email}：{outcome.summary}",
                    "success" if outcome.status in {"claimed", "partial"} else ("error" if outcome.status == "failed" else "info"),
                )
            finally:
                if context is not None:
                    await context.close()
                await browser.close()
    except Exception as exc:
        outcome = TrialOutcome(status="failed", error=str(exc))
        record_trial_update(row, outcome)
        log(f"{email}：领取 {label} 点失败：{exc}", "error")
    finally:
        await mail.close()
        ACCOUNT_EMAIL = ""
        ACCOUNT_STAGE = ""
        broadcast("claim", {"running": False})


async def run_trial_batch(accounts: list[dict[str, str]], config: TrialBatchConfig) -> None:
    global TRIAL_STOP_REQUESTED
    total = len(accounts)
    successes = 0
    claimed_points = 0
    log(f"开始一键领取体验点：{total} 个账号")
    try:
        async with async_playwright() as p:
            used_exits: set[str] = set()
            for index, row in enumerate(accounts):
                if TRIAL_STOP_REQUESTED:
                    break
                email = str(row.get("email") or "")
                password = str(row.get("password") or "")
                log(f"[{index + 1}/{total}] {email}：登录并检查体验点")
                outcome: TrialOutcome | None = None
                client_key = str(row.get("client_key") or "")
                context = None
                browser = None
                mail = PickupMail(row.get("pickup_url", ""), os.getenv("ICLOUD_PROXY", ""))
                try:
                    browser, proxy, _ = await launch_browser_with_proxy(
                        p, headless=False, used_exits=used_exits, label=email
                    )
                    proxy_server = (proxy or {}).get("server", "")
                    context = await browser.new_context(locale="zh-CN")
                    page = await context.new_page()
                    client_key = await browser_login(page, email, password, mail, config.mail_timeout, label=email)
                    log(f"{email}：登录成功，开始领取体验点")
                    outcome = await claim_trial_rewards(
                        page,
                        client_key,
                        api_url=os.getenv("YESCAPTCHA_API_URL", "https://api.yescaptcha.com"),
                        proxy=proxy_server,
                        max_wait=config.wait,
                        captcha_timeout=config.captcha_timeout,
                        log=log,
                    )
                except Exception as exc:
                    outcome = TrialOutcome(status="failed", error=str(exc))
                finally:
                    if context is not None:
                        await context.close()
                    if browser is not None:
                        await browser.close()
                    await mail.close()
                if outcome is None:
                    outcome = TrialOutcome(status="failed", error="未知错误")
                record_trial_update(row, outcome, client_key=client_key)
                if outcome.status == "claimed":
                    successes += 1
                    claimed_points += outcome.claimed
                log(
                    f"{email}：{outcome.summary}",
                    "success" if outcome.status == "claimed" else ("error" if outcome.status == "failed" else "info"),
                )
                if index + 1 < total and not TRIAL_STOP_REQUESTED:
                    await asyncio.sleep(2)
    except Exception as exc:
        log(f"体验点领取任务结束：{exc}", "error")
    log(
        f"体验点领取完成：成功 {successes}/{total}，共 +{claimed_points} 点",
        "success" if successes else "info",
    )
    TRIAL_STOP_REQUESTED = False


async def run_batch(config: RunConfig) -> None:
    mailboxes = available_mailboxes(config.count)
    if not mailboxes:
        log("邮箱清单中没有可用邮箱，请先导入邮箱和取件地址", "error")
        return
    total = len(mailboxes)
    if total < config.count:
        log(f"可用邮箱只有 {total} 个，本次注册 {total} 个（请求 {config.count} 个）", "info")
    for mailbox in mailboxes:
        broadcast_mailbox(mailbox)
    successes = 0
    log(f"开始注册 {total} 个账号（本地邮箱清单，有头浏览器）")
    try:
        async with async_playwright() as p:
            used_exits: set[str] = set()
            for index, mailbox in enumerate(mailboxes):
                if STOP_REQUESTED:
                    break
                log(f"[{index + 1}/{total}] {mailbox['email']}：开始注册")
                started = time.monotonic()
                browser = None
                try:
                    browser, proxy, _ = await launch_browser_with_proxy(
                        p, headless=False, used_exits=used_exits, label=mailbox["email"]
                    )
                    result = await register_web_one(
                        browser,
                        config,
                        mailbox,
                        proxy=(proxy or {}).get("server", ""),
                    )
                finally:
                    if browser is not None:
                        await browser.close()
                serializable_result(result)
                updated = bind_result(result)
                sync_accounts_csv(ROOT / "accounts.csv")
                broadcast_mailbox(updated)
                elapsed = time.monotonic() - started
                if result.status == "failed":
                    log(f"{result.email}：{result.error}（用时 {elapsed:.0f} 秒）", "error")
                else:
                    successes += 1
                    log(f"{result.email} 注册成功，密码 {result.password}（用时 {elapsed:.0f} 秒）", "success")
                if index + 1 < total and not STOP_REQUESTED:
                    await asyncio.sleep(config.interval)
        log(f"任务完成：成功 {successes}/{total}，结果已绑定到邮箱清单并写入 accounts.csv", "success")
    except Exception as exc:
        release_registering([mailbox["email"] for mailbox in mailboxes])
        log(f"任务结束：{exc}", "error")


async def register_web_one(browser: Any, config: RunConfig, mailbox: dict[str, str], proxy: str = "") -> Result:
    username = "yc" + "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(12))
    password = make_password()
    email = str(mailbox.get("email") or "").strip().lower()
    proxy_server = proxy or os.getenv("YESCAPTCHA_PROXY", "")
    mail = PickupMail(mailbox.get("pickup_url", ""), os.getenv("ICLOUD_PROXY", ""))
    update_mailbox(email, status="registering")
    result = Result(datetime.now().astimezone().isoformat(timespec="seconds"), email, password, username, "created_alias")
    page: Any = None
    yc: YesCaptcha | None = None
    try:
        log(f"{email}：开始完成 Capcat 人机验证")
        page, token = await browser_captcha_page(
            browser,
            os.getenv("YESCAPTCHA_BASE_URL", "https://yescaptcha.com"),
            config.captcha_timeout,
            label=email,
        )
        yc = YesCaptcha(os.getenv("YESCAPTCHA_BASE_URL", "https://yescaptcha.com"), proxy_server)
        log(f"{email}：请求发送注册验证码")
        before_keys = await mail.snapshot_message_keys(email)
        sent_after = time.time()
        await browser_api(page, "POST", "/auth/send-code", {"email": email, "action": "register", "captcha_token": token})
        log(f"{email}：验证码已发送至邮箱")
        code = await mail.wait_code(email, sent_after, config.mail_timeout, exclude_keys=before_keys)
        log(f"{email}：已读取验证码，提交注册请求（用户名 {username}）")
        await browser_api(page, "POST", "/auth/register", {"email": email, "code": code, "username": username, "password": password, "captcha_token": token, "lang": "zh"})
        result.status = "registered"
        log(f"{email}：注册接口返回成功", "success")

        async def login_for_key() -> str:
            if result.client_key:
                return result.client_key
            try:
                result.client_key = await read_client_key(page)
            except Exception:
                result.client_key = ""
            if not result.client_key:
                try:
                    result.client_key = await browser_login(page, email, password, mail, config.mail_timeout, label=email)
                except Exception as exc:
                    # 注册已成功，不能因为后续取 Key 失败把整条账号降级为 failed。
                    result.error = f"已注册成功；读取 ClientKey 失败：{exc}"
                    log(f"{email}：注册成功，但读取 ClientKey 失败：{exc}", "error")
                    raise
            result.status = "registered_with_key"
            log(f"{email}：已读取 ClientKey", "success")
            return result.client_key

        if config.claim_trial:
            # 先领 500 点；需要 ClientKey 做初始化调用时再登录，登录失败也不影响已领的点数。
            log(f"{email}：检查体验点数领取资格")
            outcome = await claim_trial_rewards(
                page,
                result.client_key,
                key_provider=login_for_key,
                api_url=os.getenv("YESCAPTCHA_API_URL", "https://api.yescaptcha.com"),
                proxy=proxy_server,
                max_wait=config.trial_wait,
                captcha_timeout=config.captcha_timeout,
                log=log,
            )
            result.trial_status = outcome.status
            result.trial_points = outcome.claimed
            result.trial_balance = outcome.balance
            result.trial_error = outcome.error
            log(f"{email}：{outcome.summary}", "success" if outcome.status == "claimed" else "info")
        if config.fetch_key and not result.client_key:
            try:
                await login_for_key()
            except Exception:
                pass
    except Exception as exc:
        result.status = "failed"
        result.error = str(exc)
    finally:
        if yc is not None:
            await yc.close()
        if page is not None:
            await page.close()
        await mail.close()
    return result


@app.on_event("startup")
async def startup() -> None:
    global LOOP
    LOOP = asyncio.get_running_loop()
    # 旧版 accounts.csv 只在首次启动时绑定一次，避免重置后的邮箱被历史状态复活。
    marker = RUNTIME_DIR / "accounts-migrated.flag"
    bound = 0
    if not marker.exists():
        bound = import_accounts_csv(ROOT / "accounts.csv")
        marker.write_text(datetime.now().astimezone().isoformat(timespec="seconds"), encoding="utf-8")
    refresh_results()
    summary = counts()
    message = f"已加载本地邮箱清单：{summary['total']} 个邮箱，{summary['registered']} 个已注册，{summary['available']} 个可用"
    if bound:
        message += f"；已将 {bound} 条历史账号状态绑定到邮箱"
    log(message, "success")
    if not summary["total"]:
        log("邮箱清单为空：请点击“导入邮箱 CSV”导入 email、pickup_url", "info")


def main() -> None:
    port = int(os.getenv("PORT", "8765"))
    if "--no-browser" not in sys.argv:
        threading.Timer(1.2, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
