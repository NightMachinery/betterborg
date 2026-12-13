"""The shared Codex pool (`uniborg/codex_pool.py`) and its sticky rotation.

The pool lives in a temporary directory, the usage-limit memory in a
process-local `QuotaMemory`, and Codex requests are faked.
"""

import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from uniborg import chatgpt_plan, codex_device, codex_pool, codex_util, openai_providers
from uniborg.constants import OPENAI_CODEX_LUNA_RESERVE, OPENAI_CODEX_SOL


def _payload(account_id, *, expires_in=3600):
    return {
        "access_token": f"access-{account_id}",
        "refresh_token": f"refresh-{account_id}",
        "expires_in": expires_in,
        "id_token": account_id,
    }


def _claims(payload):
    account_id = payload["id_token"]
    return codex_device.AccountClaims(
        f"sub-{account_id}", account_id, f"{account_id}@example.com", "plus"
    )


class _PoolTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name) / "codex-pool"
        for target, value in (
            (codex_pool, ("_root", lambda: root)),
            (codex_device, ("verified_claims", _claims)),
            (codex_pool, ("SPENT", openai_providers.QuotaMemory(get_redis=None))),
        ):
            patcher = patch.object(target, value[0], value[1])
            patcher.start()
            self.addCleanup(patcher.stop)

    def add(self, *account_ids, **kwargs):
        for account_id in account_ids:
            codex_pool.add(owner_id=1, payload=_payload(account_id, **kwargs))


class PoolTests(_PoolTestCase):
    def test_accounts_keep_the_order_they_were_added_in(self):
        self.add("aaa", "bbb", "ccc")
        self.assertEqual(
            [a.account_id for a in codex_pool.accounts()], ["aaa", "bbb", "ccc"]
        )
        self.assertEqual(codex_pool.accounts()[0].label, "aaa@example.com (plus)")

    def test_logging_in_again_renews_in_place(self):
        self.add("aaa", "bbb")
        codex_pool.add(owner_id=2, payload={**_payload("aaa"), "access_token": "new"})
        self.assertEqual([a.account_id for a in codex_pool.accounts()], ["aaa", "bbb"])
        self.assertEqual(codex_pool.credentials("aaa"), ("new", "aaa"))

    def test_records_are_private(self):
        self.add("aaa")
        path = codex_pool._account_path("aaa")
        self.assertEqual(os.stat(path).st_mode & 0o077, 0)
        self.assertEqual(os.stat(path.parent).st_mode & 0o077, 0)

    def test_move_and_remove(self):
        self.add("aaa", "bbb", "ccc")
        codex_pool.move_to_top("ccc")
        self.assertTrue(codex_pool.remove("aaa"))
        self.assertFalse(codex_pool.remove("aaa"))
        self.assertEqual([a.account_id for a in codex_pool.accounts()], ["ccc", "bbb"])
        with self.assertRaises(ValueError):
            codex_pool.move_to_top("aaa")

    def test_an_expiring_token_is_refreshed_and_saved(self):
        self.add("aaa", expires_in=10)

        def refresh(record):
            return {**record, "access_token": "fresh", "expires_at": time.time() + 3600}

        with patch.object(codex_device, "refresh", refresh):
            self.assertEqual(codex_pool.credentials("aaa"), ("fresh", "aaa"))
        self.assertEqual(codex_pool.credentials("aaa"), ("fresh", "aaa"))

    def test_a_lapsed_login_names_the_account(self):
        self.add("aaa", expires_in=10)

        def refresh(record):
            raise chatgpt_plan.PlanError(codex_device.CONNECT_NEEDED)

        with patch.object(codex_device, "refresh", refresh):
            with self.assertRaisesRegex(chatgpt_plan.PlanError, "aaa@example.com"):
                codex_pool.credentials("aaa")

    async def test_active_sticks_to_the_first_account_not_spent(self):
        self.add("aaa", "bbb")
        self.assertEqual((await codex_pool.active()).account_id, "aaa")
        soon = datetime.now(timezone.utc) + timedelta(hours=1)
        await codex_pool.mark_spent("aaa", soon)
        self.assertEqual((await codex_pool.active()).account_id, "bbb")
        self.assertIsNone(await codex_pool.earliest_reset())
        later = soon + timedelta(hours=1)
        await codex_pool.mark_spent("bbb", later)
        self.assertIsNone(await codex_pool.active())
        self.assertAlmostEqual(
            (await codex_pool.earliest_reset()).timestamp(), soon.timestamp(), delta=1
        )


def _limit(hours):
    return codex_util.CodexUsageLimit(
        resets_at=datetime.now(timezone.utc) + timedelta(hours=hours)
    )


class RotationTests(_PoolTestCase):
    async def run_request(self, outcomes, *, model=OPENAI_CODEX_SOL):
        self.calls = []

        async def once(**kwargs):
            self.calls.append(kwargs.get("codex_account"))
            outcome = outcomes[kwargs.get("codex_account")]
            if isinstance(outcome, BaseException):
                raise outcome
            return codex_util.CodexResponse(text=outcome)

        with patch.object(codex_util, "_stream_codex_response", once):
            return await codex_util.stream_codex_response(
                event=None, response_message=None, model=model, messages=[]
            )

    def usage_error(self, hours, *, text=""):
        return codex_util.CodexStreamError(
            "usage limit",
            codex_util.CodexResponse(text=text),
            usage_limit=_limit(hours),
        )

    async def test_a_spent_account_hands_the_request_to_the_next(self):
        self.add("aaa", "bbb")
        response = await self.run_request({"aaa": self.usage_error(2), "bbb": "hi"})
        self.assertEqual(response.text, "hi")
        self.assertEqual(self.calls, ["aaa", "bbb"])
        self.assertIsNotNone(await codex_pool.spent_until("aaa"))
        #: The next request starts on the account that answered.
        await self.run_request({"bbb": "again"})
        self.assertEqual(self.calls, ["bbb"])

    async def test_all_spent_raises_with_the_earliest_reset(self):
        self.add("aaa", "bbb")
        with self.assertRaises(codex_util.CodexStreamError) as caught:
            await self.run_request(
                {"aaa": self.usage_error(3), "bbb": self.usage_error(1)}
            )
        expected = datetime.now(timezone.utc) + timedelta(hours=1)
        self.assertAlmostEqual(
            caught.exception.usage_limit.resets_at.timestamp(),
            expected.timestamp(),
            delta=5,
        )

    async def test_a_lapsed_login_is_skipped_without_being_marked_spent(self):
        self.add("aaa", "bbb")
        lapsed = codex_util.CodexStreamError(
            "lapsed", codex_util.CodexResponse(text="")
        )
        lapsed.__cause__ = chatgpt_plan.PlanError("lapsed")
        response = await self.run_request({"aaa": lapsed, "bbb": "hi"})
        self.assertEqual(response.text, "hi")
        self.assertIsNone(await codex_pool.spent_until("aaa"))

    async def test_partial_output_is_not_retried(self):
        self.add("aaa", "bbb")
        with self.assertRaises(codex_util.CodexStreamError):
            await self.run_request({"aaa": self.usage_error(1, text="half")})
        self.assertEqual(self.calls, ["aaa"])

    async def test_the_reserve_meter_does_not_rotate(self):
        self.add("aaa", "bbb")
        with self.assertRaises(codex_util.CodexStreamError):
            await self.run_request(
                {"aaa": self.usage_error(1)}, model=OPENAI_CODEX_LUNA_RESERVE
            )
        self.assertEqual(self.calls, ["aaa"])
        self.assertIsNone(await codex_pool.spent_until("aaa"))

    async def test_an_empty_pool_says_how_to_add_an_account(self):
        with self.assertRaisesRegex(codex_util.CodexStreamError, "Codex_Login"):
            await self.run_request({})

    async def test_other_errors_are_raised_at_once(self):
        self.add("aaa", "bbb")
        error = codex_util.CodexStreamError("boom", codex_util.CodexResponse(text=""))
        with self.assertRaises(codex_util.CodexStreamError):
            await self.run_request({"aaa": error})
        self.assertEqual(self.calls, ["aaa"])

    async def test_personal_credentials_bypass_the_pool(self):
        async def once(**kwargs):
            self.assertIsNone(kwargs.get("codex_account"))
            return codex_util.CodexResponse(text="own")

        with patch.object(codex_util, "_stream_codex_response", once):
            response = await codex_util.stream_codex_response(
                event=None,
                response_message=None,
                model=OPENAI_CODEX_SOL,
                messages=[],
                api_key="sk-test",
            )
        self.assertEqual(response.text, "own")


if __name__ == "__main__":
    unittest.main()
