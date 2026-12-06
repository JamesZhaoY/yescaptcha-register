import asyncio
import base64
import struct
import unittest
from unittest.mock import patch

from trial import (
    TrialError,
    claim_first_reward,
    claim_second_reward,
    TrialOutcome,
    _parse_timestamp,
    build_sample_captcha,
    claim_first_trial,
    claim_second_trial,
    run_initialization_task,
)


class _FakeResponse:
    def __init__(self, data):
        self._data = data
        self.status_code = 200

    def json(self):
        return self._data


class _FakeClient:
    def __init__(self, balance=500, solution=None, captured=None):
        self.balance = balance
        self.solution = solution
        self.captured = captured if captured is not None else []
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, path, json=None, timeout=None):
        self.calls.append((path, json))
        if path == "/getBalance":
            return _FakeResponse({"errorId": 0, "balance": self.balance})
        if path == "/createTask":
            return _FakeResponse({"errorId": 0, "solution": self.solution or {"text": "A7K3"}})
        raise AssertionError(path)


class TrialTests(unittest.TestCase):
    def test_sample_captcha_is_valid_png(self):
        data = build_sample_captcha("A7K3")
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertGreater(len(data), 200)
        width, height = struct.unpack(">II", data[16:24])
        self.assertGreater(width, 200)
        self.assertGreater(height, 80)
        # 可被标准 base64 解码，且不带 data: 前缀
        encoded = base64.b64encode(data).decode("ascii")
        self.assertEqual(base64.b64decode(encoded), data)

    def test_sample_captcha_falls_back_for_unknown_characters(self):
        self.assertTrue(build_sample_captcha("??").startswith(b"\x89PNG"))

    def test_parse_timestamp_supports_iso_and_epoch(self):
        self.assertIsNotNone(_parse_timestamp("2026-12-06T11:08:13Z"))
        self.assertEqual(_parse_timestamp(1_700_000_000), 1_700_000_000.0)
        self.assertEqual(_parse_timestamp(1_700_000_000_000), 1_700_000_000.0)
        self.assertIsNone(_parse_timestamp("not-a-time"))

    def test_outcome_summary_mentions_points_and_error(self):
        self.assertIn("1500", TrialOutcome(status="claimed", claimed=1500, balance=1498).summary)
        partial = TrialOutcome(status="partial", claimed=500, error="初始化调用失败：余额不足")
        self.assertIn("500", partial.summary)
        self.assertIn("余额不足", partial.summary)
        self.assertIn("客服", TrialOutcome(status="contact").summary)

    def test_initialization_task_sends_image_and_reads_sync_solution(self):
        fake = _FakeClient(balance=500, solution={"text": "A7K3"})
        with patch("trial.httpx.AsyncClient", return_value=fake):
            text = asyncio.run(run_initialization_task("key-123"))
        self.assertEqual(text, "A7K3")
        paths = [path for path, _ in fake.calls]
        self.assertEqual(paths, ["/getBalance", "/createTask"])
        task = fake.calls[1][1]["task"]
        self.assertEqual(task["type"], "ImageToTextTaskOcrBase")
        self.assertGreater(len(base64.b64decode(task["body"])), 200)

    def test_initialization_task_rejects_too_low_balance(self):
        fake = _FakeClient(balance=0)
        with patch("trial.httpx.AsyncClient", return_value=fake):
            with self.assertRaises(TrialError):
                asyncio.run(run_initialization_task("key-123"))
        self.assertEqual([path for path, _ in fake.calls], ["/getBalance"])

    def test_claim_first_trial_solves_captcha_and_retries(self):
        from unittest.mock import AsyncMock

        calls = []

        async def fake_fetch(page, method, path, payload=None):
            calls.append((path, payload))
            if path == "/trial/claim" and len(calls) == 1:
                return 403, {"error": {"code": "captcha_required"}}
            return 200, {}

        async def scenario():
            with patch("trial.wait_until_claimable", AsyncMock()), \
                 patch("trial.solve_trial_captcha", AsyncMock(return_value="token-1")), \
                 patch("trial.browser_fetch", fake_fetch):
                await claim_first_trial(object(), max_wait=0)

        asyncio.run(scenario())
        self.assertEqual(calls[0], ("/trial/claim", {"captcha_token": "token-1"}))
        self.assertEqual(calls[1], ("/trial/claim", {"captcha_token": "token-1"}))

    def test_claim_first_trial_stops_when_wait_exceeds_limit(self):
        from unittest.mock import AsyncMock

        async def fake_fetch(page, method, path, payload=None):
            return 429, {"error": {"code": "trial_wait", "params": {"minutes": 5}}}

        async def scenario():
            with patch("trial.wait_until_claimable", AsyncMock()), \
                 patch("trial.solve_trial_captcha", AsyncMock(return_value="token")), \
                 patch("trial.browser_fetch", fake_fetch):
                await claim_first_trial(object(), max_wait=0)

        with self.assertRaises(TrialError) as raised:
            asyncio.run(scenario())
        self.assertIn("5 分钟", str(raised.exception))

    def test_claim_first_trial_raises_for_contact_stage(self):
        from unittest.mock import AsyncMock

        async def fake_fetch(page, method, path, payload=None):
            return 403, {"error": {"code": "trial_contact"}}

        async def scenario():
            with patch("trial.wait_until_claimable", AsyncMock()), \
                 patch("trial.solve_trial_captcha", AsyncMock(return_value="token")), \
                 patch("trial.browser_fetch", fake_fetch):
                await claim_first_trial(object(), max_wait=0)

        with self.assertRaises(TrialError):
            asyncio.run(scenario())

    def test_claim_first_reward_only_claims_500(self):
        from unittest.mock import AsyncMock

        async def scenario():
            with patch("trial.get_trial_state", AsyncMock(return_value={"stage": "first", "first_points": 500})), \
                 patch("trial.claim_first_trial", AsyncMock()), \
                 patch("trial._read_balance", AsyncMock(return_value=498)):
                return await claim_first_reward(object(), max_wait=0)

        outcome = asyncio.run(scenario())
        self.assertTrue(outcome.first_claimed)
        self.assertFalse(outcome.second_claimed)
        self.assertEqual(outcome.claimed, 500)
        self.assertEqual(outcome.status, "partial")
        self.assertEqual(outcome.balance, 498)

    def test_claim_first_reward_rejects_second_stage(self):
        from unittest.mock import AsyncMock

        async def scenario():
            with patch("trial.get_trial_state", AsyncMock(return_value={"stage": "second"})):
                return await claim_first_reward(object(), max_wait=0)

        outcome = asyncio.run(scenario())
        self.assertEqual(outcome.status, "failed")
        self.assertIn("1000", outcome.error)

    def test_claim_second_reward_requires_first(self):
        from unittest.mock import AsyncMock

        async def scenario():
            with patch("trial.get_trial_state", AsyncMock(return_value={"stage": "first"})):
                return await claim_second_reward(object(), "key")

        outcome = asyncio.run(scenario())
        self.assertEqual(outcome.status, "failed")
        self.assertIn("先领取 500", outcome.error)

    def test_claim_second_reward_runs_init_task_and_claims_1000(self):
        from unittest.mock import AsyncMock

        states = [{"stage": "second"}, {"stage": "second", "second_points": 1000}]

        async def fake_state(page):
            return states.pop(0)

        async def scenario():
            with patch("trial.get_trial_state", fake_state), \
                 patch("trial.run_initialization_task", AsyncMock(return_value="A7K3")), \
                 patch("trial.claim_second_trial", AsyncMock()), \
                 patch("trial._read_balance", AsyncMock(return_value=1498)):
                return await claim_second_reward(object(), "key")

        outcome = asyncio.run(scenario())
        self.assertTrue(outcome.second_claimed)
        self.assertEqual(outcome.claimed, 1000)
        self.assertEqual(outcome.status, "claimed")
        self.assertEqual(outcome.task_type, "ImageToTextTaskOcrBase")

    def test_claim_second_trial_success(self):
        from unittest.mock import AsyncMock

        async def scenario():
            with patch("trial.browser_fetch", AsyncMock(return_value=(200, {}))):
                await claim_second_trial(object())

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
