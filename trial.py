"""YesCaptcha 新用户体验点数：注册后领 500，完成首个成功任务后再领 1000。

体验点数规则（2026-12 官网前端 bundle 与 i18n 文案）：
- `GET /api/v1/trial` 返回 `stage`：`first`（可领 500）、`second`（可领 1000）、`contact`（需联系客服）。
- 首次领取需要注册满 10 分钟，并完成 Capcat 人机验证；第二次领取需要账户已有一次成功任务。
- 初始化调用使用 `ImageToTextTaskOcrBase`（同步、2 点/次），成功后即可领取剩余的 1000 点。
"""

from __future__ import annotations

import asyncio
import base64
import math
import os
import struct
import time
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from register import RegisterError, browser_api, browser_fetch

FIRST_TRIAL_POINTS = 500
SECOND_TRIAL_POINTS = 1000
TRIAL_ELIGIBLE_AFTER_SECONDS = 600
INIT_TASK_TYPE = "ImageToTextTaskOcrBase"
DEFAULT_API_URL = "https://api.yescaptcha.com"

LogFn = Callable[..., None]


class TrialError(RuntimeError):
    """可读的体验点数领取失败原因。"""


@dataclass
class TrialOutcome:
    status: str = "skipped"
    claimed: int = 0
    first_claimed: bool = False
    second_claimed: bool = False
    task_type: str = ""
    balance: int = 0
    error: str = ""

    @property
    def summary(self) -> str:
        if self.status == "claimed":
            return f"已领取 {self.claimed} 体验点数，余额 {self.balance}"
        if self.status == "partial":
            return f"已领取 {self.claimed} 体验点数；{self.error}"
        if self.status == "contact":
            return "该账户需联系 YesCaptcha 客服领取体验点数"
        if self.status == "failed":
            return self.error or "体验点数领取失败"
        return "未领取体验点数"


def _log(log: LogFn | None, message: str, kind: str = "info") -> None:
    if log is not None:
        log(message, kind)


async def get_trial_state(page: Any) -> dict[str, Any]:
    status, data = await browser_fetch(page, "GET", "/trial")
    if status != 200:
        raise TrialError(f"读取体验点数状态失败：HTTP {status}")
    return data


async def get_account_me(page: Any) -> dict[str, Any]:
    status, data = await browser_fetch(page, "GET", "/me")
    if status != 200:
        raise TrialError(f"读取账户信息失败：HTTP {status}")
    return data


def _parse_timestamp(value: Any) -> float | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1000 if value > 10_000_000_000 else float(value)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if not parsed.tzinfo:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


async def wait_until_claimable(page: Any, max_wait: int, log: LogFn | None = None) -> None:
    """首次领取要求注册满 10 分钟；在等待上限内按剩余时间休眠。"""
    me = await get_account_me(page)
    registered = _parse_timestamp(me.get("member_since") or me.get("created_at"))
    if registered is None:
        return
    wait = registered + TRIAL_ELIGIBLE_AFTER_SECONDS - time.time()
    if wait <= 0:
        return
    minutes = max(1, math.ceil(wait / 60))
    if wait > max_wait:
        raise TrialError(f"注册未满 10 分钟，还需约 {minutes} 分钟；已超过本次等待上限 {max_wait} 秒")
    _log(log, f"体验点数：注册未满 10 分钟，等待 {minutes} 分钟后领取 500 点")
    await asyncio.sleep(wait + 2)


async def solve_trial_captcha(page: Any, timeout: int = 90, log: LogFn | None = None) -> str:
    """在已登录页面注入 Capcat 组件并完成验证，返回 token。"""
    config = await browser_api(page, "GET", "/config")
    site_key = str(config.get("capcat_site_key") or "")
    if not site_key:
        raise TrialError("页面配置中没有 Capcat site key")
    _log(log, f"体验点数：加载 Capcat 组件（site key {site_key[:8]}…），准备人机验证")
    await page.evaluate(
        """async (site) => {
            if (!customElements.get('cap-widget')) {
                await new Promise((resolve, reject) => {
                    const script = document.createElement('script');
                    script.src = 'https://capcat.ai/widget/cap.js';
                    script.onload = resolve;
                    script.onerror = reject;
                    document.head.appendChild(script);
                });
                await customElements.whenDefined('cap-widget');
            }
            let el = document.getElementById('__trial_cap');
            if (!el) {
                el = document.createElement('cap-widget');
                el.id = '__trial_cap';
                el.setAttribute('data-cap-api-endpoint', `https://api.capcat.ai/${site}/`);
                el.setAttribute('data-cap-theme', 'light');
                document.body.appendChild(el);
            }
            window.__capToken = '';
            window.__capError = '';
            el.addEventListener('solve', e => window.__capToken = e.detail?.token || '');
            el.addEventListener('error', e => {
                const detail = e.detail;
                window.__capError = typeof detail === 'string'
                    ? detail
                    : [detail?.code, detail?.message].filter(Boolean).join(' ') || JSON.stringify(detail ?? null);
            });
        }""",
        site_key,
    )
    await page.locator("#__trial_cap .captcha-trigger").click(timeout=15_000)
    _log(log, f"体验点数：已触发人机验证，等待结果（超时 {timeout} 秒）")
    clicked = time.monotonic()
    last_notice = clicked
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        token = await page.evaluate("window.__capToken")
        error = await page.evaluate("window.__capError")
        if token:
            _log(log, f"体验点数：Capcat 人机验证通过（用时 {time.monotonic() - clicked:.1f} 秒），提交领取请求", "success")
            return str(token)
        if error:
            _log(log, f"体验点数：Capcat 人机验证失败：{error}", "error")
            raise TrialError(f"Capcat 验证失败：{error}")
        now = time.monotonic()
        if now - last_notice >= 15:
            last_notice = now
            _log(log, f"体验点数：仍在等待人机验证（已等待 {now - clicked:.0f} 秒）")
        await asyncio.sleep(1)
    _log(log, f"体验点数：Capcat 人机验证超时（{timeout} 秒）", "error")
    raise TrialError("Capcat 验证超时")


def _error_code(data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    error = data.get("error") or {}
    return str(error.get("code") or ""), error.get("params") or {}


async def claim_first_trial(
    page: Any, *, max_wait: int, captcha_timeout: int = 90, log: LogFn | None = None
) -> None:
    """领取 500 点：处理 10 分钟等待与 Capcat 验证。"""
    await wait_until_claimable(page, max_wait, log)
    attempts = 0
    while attempts < 3:
        attempts += 1
        token = await solve_trial_captcha(page, captcha_timeout, log=log)
        status, data = await browser_fetch(page, "POST", "/trial/claim", {"captcha_token": token})
        if 200 <= status < 300:
            _log(log, f"体验点数：已领取 {FIRST_TRIAL_POINTS} 点", "success")
            return
        code, params = _error_code(data)
        if code == "trial_wait":
            minutes = int(params.get("minutes") or 1)
            wait = minutes * 60 + 2
            if wait > max_wait:
                raise TrialError(f"注册未满 10 分钟，还需约 {minutes} 分钟；已超过本次等待上限 {max_wait} 秒")
            _log(log, f"体验点数：还需等待约 {minutes} 分钟，等待后重试")
            await asyncio.sleep(wait)
            continue
        if code in {"captcha_required", "invalid_captcha"}:
            continue
        if code == "trial_contact":
            raise TrialError("账户需联系 YesCaptcha 客服领取体验点数")
        if code == "trial_not_eligible":
            raise TrialError("该账户已领取过体验点数或不是新用户")
        raise TrialError(f"领取 500 体验点数失败：{code or f'HTTP {status}'}")
    raise TrialError("领取 500 体验点数失败：Capcat 验证多次未通过")


async def claim_second_trial(page: Any, log: LogFn | None = None) -> None:
    """完成首个成功任务后领取 1000 点，此阶段不需要人机验证。"""
    status, data = await browser_fetch(page, "POST", "/trial/claim", {})
    if 200 <= status < 300:
        _log(log, f"体验点数：已领取 {SECOND_TRIAL_POINTS} 点", "success")
        return
    code, _ = _error_code(data)
    if code == "trial_need_task":
        raise TrialError("还没有成功的任务，无法领取剩余的 1000 点")
    if code == "trial_contact":
        raise TrialError("账户需联系 YesCaptcha 客服领取体验点数")
    if code == "trial_not_eligible":
        raise TrialError("该账户已领取过体验点数")
    raise TrialError(f"领取 1000 体验点数失败：{code or f'HTTP {status}'}")


async def _read_balance(page: Any) -> int:
    try:
        me = await get_account_me(page)
    except Exception:
        return 0
    balance = me.get("balance")
    return int(balance) if isinstance(balance, (int, float)) else 0


async def claim_first_reward(
    page: Any,
    *,
    max_wait: int = 0,
    captcha_timeout: int = 90,
    log: LogFn | None = None,
) -> TrialOutcome:
    """只领取第一段 500 点，供账号操作栏的「领 500」按钮使用。"""
    outcome = TrialOutcome()
    try:
        state = await get_trial_state(page)
        stage = state.get("stage")
        if stage == "contact":
            outcome.status = "contact"
            outcome.error = "账户需联系 YesCaptcha 客服领取体验点数"
            _log(log, "体验点数：该账户被要求联系客服领取", "info")
            return outcome
        if stage != "first":
            outcome.status = "failed"
            outcome.error = "当前不能领取 500 点（可能已领取，请直接领取 1000 点）"
            return outcome
        await claim_first_trial(page, max_wait=max_wait, captcha_timeout=captcha_timeout, log=log)
        outcome.first_claimed = True
        outcome.claimed = int(state.get("first_points") or FIRST_TRIAL_POINTS)
        outcome.status = "partial"
        outcome.error = "已领取 500 点，可继续领取 1000 点"
        outcome.balance = await _read_balance(page)
    except Exception as exc:
        outcome.status = "failed"
        outcome.error = str(exc)
        _log(log, f"领取 500 点失败：{exc}", "error")
    return outcome


async def claim_second_reward(
    page: Any,
    client_key: str,
    *,
    api_url: str = DEFAULT_API_URL,
    proxy: str = "",
    timeout: int = 90,
    log: LogFn | None = None,
) -> TrialOutcome:
    """完成初始化调用后只领取第二段 1000 点，供「领 1000」按钮使用。"""
    outcome = TrialOutcome()
    try:
        state = await get_trial_state(page)
        stage = state.get("stage")
        if stage == "contact":
            outcome.status = "contact"
            outcome.error = "账户需联系 YesCaptcha 客服领取体验点数"
            _log(log, "体验点数：该账户被要求联系客服领取", "info")
            return outcome
        if stage == "first":
            outcome.status = "failed"
            outcome.error = "请先领取 500 点，再领取 1000 点"
            return outcome
        if stage != "second":
            outcome.status = "failed"
            outcome.error = f"当前没有可领取的 1000 点（stage={stage}）"
            return outcome
        if not client_key:
            outcome.status = "failed"
            outcome.error = "缺少 ClientKey，无法完成初始化调用"
            return outcome
        await run_initialization_task(
            client_key, api_url=api_url, proxy=proxy, timeout=max(60, timeout), log=log
        )
        state = await get_trial_state(page)
        if state.get("stage") != "second":
            raise TrialError("初始化调用后仍未解锁剩余 1000 点")
        await claim_second_trial(page, log=log)
        outcome.second_claimed = True
        outcome.claimed = int(state.get("second_points") or SECOND_TRIAL_POINTS)
        outcome.task_type = INIT_TASK_TYPE
        outcome.status = "claimed"
        outcome.balance = await _read_balance(page)
    except Exception as exc:
        outcome.status = "failed"
        outcome.error = str(exc)
        _log(log, f"领取 1000 点失败：{exc}", "error")
    return outcome


# 5x7 点阵字体，用于生成一张干净的初始化识别图片。
_FONT: dict[str, tuple[str, ...]] = {
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11110", "10001", "10001", "10001", "10001", "10001", "11110"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01111"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00010", "00100", "01000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("00110", "01000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00010", "01100"),
}


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def build_sample_captcha(text: str = "A7K3", scale: int = 10) -> bytes:
    """生成白底黑字的 PNG 验证码图片（纯 Python，无第三方依赖）。"""
    text = (text or "A7K3").upper()
    glyphs = [_FONT[ch] for ch in text if ch in _FONT]
    if not glyphs:
        glyphs = [_FONT["A"], _FONT["7"], _FONT["K"], _FONT["3"]]
    char_width = 5 * scale
    gap = 2 * scale
    margin = 2 * scale
    width = margin * 2 + len(glyphs) * char_width + (len(glyphs) - 1) * gap
    height = margin * 2 + 7 * scale
    black = (0, 0, 0)
    white = (255, 255, 255)
    pixels = [[white] * width for _ in range(height)]
    x_offset = margin
    for glyph in glyphs:
        for row, line in enumerate(glyph):
            for col, bit in enumerate(line):
                if bit != "1":
                    continue
                for dy in range(scale):
                    for dx in range(scale):
                        pixels[margin + row * scale + dy][x_offset + col * scale + dx] = black
        x_offset += char_width + gap
    raw = b"".join(b"\x00" + b"".join(bytes(pixel) for pixel in row) for row in pixels)
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(raw, 9))
        + _png_chunk(b"IEND", b"")
    )


async def run_initialization_task(
    client_key: str,
    *,
    api_url: str = DEFAULT_API_URL,
    proxy: str = "",
    timeout: int = 90,
    log: LogFn | None = None,
) -> str:
    """用 ClientKey 发出首个成功任务，解锁剩余 1000 体验点数。"""
    if not client_key:
        raise TrialError("缺少 ClientKey，无法完成初始化调用")
    override = os.getenv("YESCAPTCHA_INIT_IMAGE", "").strip()
    if override:
        try:
            image = base64.b64encode(Path(override).expanduser().read_bytes()).decode("ascii")
        except OSError as exc:
            raise TrialError(f"读取初始化图片失败：{exc}") from exc
    else:
        image = base64.b64encode(build_sample_captcha()).decode("ascii")
    async with httpx.AsyncClient(
        base_url=api_url.rstrip("/"),
        proxy=proxy or None,
        timeout=45,
        follow_redirects=True,
        trust_env=False,
    ) as client:
        balance_response = await client.post("/getBalance", json={"clientKey": client_key})
        try:
            balance_data = balance_response.json()
        except ValueError as exc:
            raise TrialError(f"getBalance 返回非 JSON：HTTP {balance_response.status_code}") from exc
        if balance_data.get("errorId"):
            raise TrialError(
                f"getBalance 失败：{balance_data.get('errorCode')} {balance_data.get('errorDescription', '')}".strip()
            )
        balance = balance_data.get("balance")
        _log(log, f"初始化调用：当前余额 {balance} 点")
        if isinstance(balance, (int, float)) and balance <= 10:
            raise TrialError(f"余额 {balance} 点不足，至少需要超过 10 点才能创建任务")

        response = await client.post(
            "/createTask",
            json={"clientKey": client_key, "task": {"type": INIT_TASK_TYPE, "body": image}},
            timeout=timeout,
        )
        try:
            data = response.json()
        except ValueError as exc:
            raise TrialError(f"createTask 返回非 JSON：HTTP {response.status_code}") from exc
        if data.get("errorId"):
            raise TrialError(f"createTask 失败：{data.get('errorCode')} {data.get('errorDescription', '')}".strip())

        solution = data.get("solution") or {}
        text = str(solution.get("text") or "").strip()
        if text:
            _log(log, f"初始化调用成功：{INIT_TASK_TYPE} 识别结果 {text[:20]}", "success")
            return text

        task_id = str(data.get("taskId") or "")
        if not task_id:
            raise TrialError("createTask 未返回 solution.text 或 taskId")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(2)
            poll = await client.post("/getTaskResult", json={"clientKey": client_key, "taskId": task_id})
            try:
                result = poll.json()
            except ValueError:
                continue
            if result.get("errorId"):
                raise TrialError(
                    f"getTaskResult 失败：{result.get('errorCode')} {result.get('errorDescription', '')}".strip()
                )
            if result.get("status") == "ready":
                text = str((result.get("solution") or {}).get("text") or "").strip()
                _log(log, f"初始化调用成功：{INIT_TASK_TYPE} 任务完成", "success")
                return text
        raise TrialError("初始化调用超时，未拿到任务结果")


async def claim_trial_rewards(
    page: Any,
    client_key: str = "",
    *,
    key_provider: Callable[[], Any] | None = None,
    api_url: str = DEFAULT_API_URL,
    proxy: str = "",
    max_wait: int = 660,
    captcha_timeout: int = 90,
    log: LogFn | None = None,
) -> TrialOutcome:
    """注册成功后领取 500 点；完成初始化调用后再领取 1000 点。

    `key_provider` 用于在需要 ClientKey 时（登录/读取 Key）延迟获取，保证即使登录失败，
    只要注册页会话有效仍能先领到 500 点。
    """
    outcome = TrialOutcome()
    try:
        try:
            await get_account_me(page)
        except RegisterError:
            # 注册接口没有留下登录会话时，先登录再查看体验点状态。
            if key_provider is None:
                raise
            client_key = await key_provider()
        state = await get_trial_state(page)
        stage = state.get("stage")
        if stage == "contact":
            outcome.status = "contact"
            outcome.error = "账户需联系 YesCaptcha 客服领取体验点数"
            _log(log, "体验点数：该账户被要求联系客服领取", "info")
            return outcome

        if stage == "first":
            await claim_first_trial(page, max_wait=max_wait, captcha_timeout=captcha_timeout, log=log)
            outcome.first_claimed = True
            outcome.claimed += int(state.get("first_points") or FIRST_TRIAL_POINTS)
            state = await get_trial_state(page)
            stage = state.get("stage")

        if stage == "second":
            if not client_key and key_provider is not None:
                try:
                    client_key = await key_provider()
                except Exception as exc:
                    outcome.status = "partial" if outcome.claimed else "failed"
                    outcome.error = f"读取 ClientKey 失败：{exc}"
                    return outcome
            if not client_key:
                outcome.status = "partial" if outcome.claimed else "failed"
                outcome.error = "缺少 ClientKey，无法完成初始化调用"
                return outcome
            try:
                await run_initialization_task(
                    client_key, api_url=api_url, proxy=proxy, timeout=max(60, captcha_timeout), log=log
                )
            except Exception as exc:
                outcome.status = "partial" if outcome.claimed else "failed"
                outcome.error = f"初始化调用失败：{exc}"
                _log(log, f"初始化调用失败：{exc}", "error")
                return outcome
            state = await get_trial_state(page)
            if state.get("stage") == "second":
                await claim_second_trial(page, log=log)
                outcome.second_claimed = True
                outcome.claimed += int(state.get("second_points") or SECOND_TRIAL_POINTS)
            else:
                raise TrialError("初始化调用后仍未解锁剩余 1000 点")
            outcome.task_type = INIT_TASK_TYPE

        me = await get_account_me(page)
        balance = me.get("balance")
        outcome.balance = int(balance) if isinstance(balance, (int, float)) else 0
        if outcome.second_claimed:
            outcome.status = "claimed"
        elif outcome.claimed:
            outcome.status = "partial"
            outcome.error = outcome.error or "只领取了 500 点，剩余 1000 点未领取"
        else:
            outcome.status = "failed"
            outcome.error = outcome.error or f"暂无可领取的体验点数（stage={stage}）"
    except Exception as exc:
        # 体验点只是注册后的附加收益，任何异常都不能把已成功的注册降级为失败。
        outcome.status = "partial" if outcome.claimed else "failed"
        outcome.error = str(exc)
        _log(log, f"体验点数领取失败：{exc}", "error")
    return outcome
