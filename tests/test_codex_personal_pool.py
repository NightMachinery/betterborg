"""Personal Codex pools: one per user, same storage and rotation as the shared one.

Storage is a temporary directory, the usage-limit memory a process-local
`QuotaMemory`, and Codex requests are faked.
"""

import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from uniborg import chatgpt_plan, codex_device, codex_pool, codex_util, openai_providers
from uniborg.constants import GPT_SOL, OPENAI_CODEX_SOL

ALICE, BOB = 1001, 1002


def _payload(account_id):
    return {
        "access_token": f"access-{account_id}",
        "refresh_token": f"refresh-{account_id}",
        "expires_in": 3600,
        "id_token": account_id,
    }


def _claims(payload):
    account_id = payload["id_token"]
    return codex_device.AccountClaims(
        f"sub-{account_id}", account_id, f"{account_id}@example.com", "plus"
    )


def _limit(hours):
    return codex_util.CodexUsageLimit(
        resets_at=datetime.now(timezone.utc) + timedelta(hours=hours)
    )


class _PersonalTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        for target, name, value in (
            (chatgpt_plan, "_root", lambda: self.base / "plan"),
            (codex_pool, "_root", lambda: self.base / "pool"),
            (codex_device, "verified_claims", _claims),
            (codex_pool, "SPENT", openai_providers.QuotaMemory(get_redis=None)),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def add(self, user_id, *account_ids):
        for account_id in account_ids:
            codex_pool.add(
                owner_id=user_id, user_id=user_id, payload=_payload(account_id)
            )

    def ids(self, user_id=None):
        return [account.account_id for account in codex_pool.accounts(user_id)]

    def write_legacy(self, user_id, account_id="legacy", **extra):
        """The single personal account the bot stored before pools existed."""
        path = chatgpt_plan._path(user_id)
        with chatgpt_plan._locked(path):
            chatgpt_plan._write(
                path,
                {
                    "mode": "codex-device",
                    "subject": f"sub-{account_id}",
                    "account_id": account_id,
                    "client_id": codex_device.CLIENT_ID,
                    "link_id": "link",
                    "access_token": "legacy-access",
                    "refresh_token": "legacy-refresh",
                    "expires_at": time.time() + 3600,
                    **extra,
                },
            )
        return path


class StorageTests(_PersonalTestCase):
    def test_pools_are_separate_per_user_and_from_the_shared_pool(self):
        self.add(ALICE, "aaa", "bbb")
        self.add(BOB, "ccc")
        codex_pool.add(owner_id=1, payload=_payload("shared"))
        self.assertEqual(self.ids(ALICE), ["aaa", "bbb"])
        self.assertEqual(self.ids(BOB), ["ccc"])
        self.assertEqual(self.ids(), ["shared"])

    def test_two_users_link_the_same_account_independently(self):
        self.add(ALICE, "same")
        self.add(BOB, "same")
        codex_pool.add(
            owner_id=BOB,
            user_id=BOB,
            payload={**_payload("same"), "access_token": "bob-new"},
        )
        self.assertEqual(codex_pool.credentials("same", ALICE), ("access-same", "same"))
        self.assertEqual(codex_pool.credentials("same", BOB), ("bob-new", "same"))
        self.assertTrue(codex_pool.remove("same", ALICE))
        self.assertEqual(self.ids(ALICE), [])
        self.assertEqual(self.ids(BOB), ["same"])
        self.assertEqual(codex_pool.credentials("same", BOB), ("bob-new", "same"))

    def test_records_and_directory_are_private(self):
        self.add(ALICE, "aaa")
        path = codex_pool._account_path("aaa", ALICE)
        self.assertEqual(os.stat(path).st_mode & 0o077, 0)
        self.assertEqual(os.stat(path.parent).st_mode & 0o077, 0)

    def test_move_to_top_and_remove(self):
        self.add(ALICE, "aaa", "bbb", "ccc")
        codex_pool.move_to_top("ccc", ALICE)
        self.assertTrue(codex_pool.remove("aaa", ALICE))
        self.assertFalse(codex_pool.remove("aaa", ALICE))
        self.assertEqual(self.ids(ALICE), ["ccc", "bbb"])

    def test_a_user_cannot_add_to_another_users_pool(self):
        with self.assertRaises(ValueError):
            codex_pool.add(owner_id=ALICE, user_id=BOB, payload=_payload("aaa"))

    def test_linked_follows_the_pool(self):
        self.assertFalse(chatgpt_plan.linked(ALICE))
        self.add(ALICE, "aaa")
        self.assertTrue(chatgpt_plan.linked(ALICE))
        self.assertTrue(chatgpt_plan.device_linked(ALICE))
        self.assertFalse(chatgpt_plan.linked(BOB))
        codex_pool.remove("aaa", ALICE)
        self.assertFalse(chatgpt_plan.linked(ALICE))

    def test_an_account_id_cannot_shadow_the_order_file(self):
        with self.assertRaises(ValueError):
            codex_pool._account_path("order", ALICE)

    def test_a_lapsed_login_asks_the_user_to_reconnect(self):
        self.add(ALICE, "aaa")
        path = codex_pool._account_path("aaa", ALICE)
        record = chatgpt_plan._read(path)
        chatgpt_plan._write(path, {**record, "expires_at": time.time() - 1})

        def refresh(record):
            raise chatgpt_plan.PlanError(codex_device.CONNECT_NEEDED)

        with patch.object(codex_device, "refresh", refresh):
            with self.assertRaisesRegex(chatgpt_plan.PlanError, "Codex_Login"):
                codex_pool.credentials("aaa", ALICE)

    def test_disconnect_forgets_every_account_of_that_user_only(self):
        self.add(ALICE, "aaa", "bbb")
        self.add(BOB, "ccc")
        with patch.object(chatgpt_plan, "_revoke", return_value=True) as revoke:
            self.assertTrue(chatgpt_plan.disconnect(ALICE))
        self.assertEqual(revoke.call_count, 2)
        self.assertEqual(self.ids(ALICE), [])
        self.assertEqual(self.ids(BOB), ["ccc"])


class MigrationTests(_PersonalTestCase):
    def test_the_single_account_joins_the_pool_on_first_load(self):
        legacy = self.write_legacy(ALICE)
        self.assertTrue(chatgpt_plan.linked(ALICE))
        self.assertEqual(self.ids(ALICE), ["legacy"])
        self.assertFalse(legacy.exists())
        self.assertEqual(
            codex_pool.credentials("legacy", ALICE), ("legacy-access", "legacy")
        )
        self.assertEqual(
            os.stat(codex_pool._account_path("legacy", ALICE)).st_mode & 0o077, 0
        )

    def test_the_migrated_account_keeps_its_place_before_new_ones(self):
        self.write_legacy(ALICE)
        self.add(ALICE, "newer")
        self.assertEqual(self.ids(ALICE), ["legacy", "newer"])

    def test_migrating_twice_changes_nothing(self):
        self.write_legacy(ALICE)
        codex_pool._migrate(ALICE)
        codex_pool._migrate(ALICE)
        self.assertEqual(self.ids(ALICE), ["legacy"])

    def test_a_failure_before_the_old_file_goes_loses_nothing(self):
        legacy = self.write_legacy(ALICE)
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path == legacy:
                raise OSError("disk went away")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", unlink):
            with self.assertRaises(OSError):
                codex_pool._migrate(ALICE)
        #: The account and its place are already written; a retry finishes.
        self.assertEqual(codex_pool._order(ALICE), ["legacy"])
        self.assertTrue(codex_pool._account_path("legacy", ALICE).is_file())
        self.assertTrue(legacy.exists())
        self.assertEqual(self.ids(ALICE), ["legacy"])
        self.assertFalse(legacy.exists())

    def test_the_preview_login_is_left_alone(self):
        path = chatgpt_plan._path(ALICE)
        with chatgpt_plan._locked(path):
            chatgpt_plan._write(
                path,
                chatgpt_plan._token_record(
                    {
                        "access_token": "a",
                        "refresh_token": "r",
                        "scope": chatgpt_plan.SCOPES,
                        "expires_in": 3600,
                    },
                    {"client_id": "oaiapp_x", "subject": "s"},
                ),
            )
        self.assertEqual(self.ids(ALICE), [])
        self.assertTrue(path.exists())
        self.assertTrue(chatgpt_plan.linked(ALICE))
        self.assertFalse(chatgpt_plan.device_linked(ALICE))

    def test_one_users_migration_does_not_touch_another(self):
        self.write_legacy(ALICE, "one")
        bob = self.write_legacy(BOB, "two")
        self.assertEqual(self.ids(ALICE), ["one"])
        self.assertTrue(bob.exists())
        self.assertEqual(self.ids(BOB), ["two"])

    def test_a_new_login_after_a_legacy_one_does_not_need_a_reconnect(self):
        self.write_legacy(ALICE, "same")
        codex_pool.add(
            owner_id=ALICE,
            user_id=ALICE,
            payload={**_payload("same"), "access_token": "renewed"},
        )
        self.assertEqual(self.ids(ALICE), ["same"])
        self.assertEqual(codex_pool.credentials("same", ALICE)[0], "renewed")
        self.assertFalse(chatgpt_plan._path(ALICE).exists())


class RotationTests(_PersonalTestCase):
    async def run_request(self, user_id, outcomes, *, model=OPENAI_CODEX_SOL):
        self.calls = []

        async def once(**kwargs):
            self.calls.append((kwargs.get("codex_owner"), kwargs.get("codex_account")))
            outcome = outcomes[kwargs["codex_account"]]
            if isinstance(outcome, BaseException):
                raise outcome
            return codex_util.CodexResponse(text=outcome)

        with patch.object(codex_util, "_stream_codex_response", once):
            return await codex_util.stream_codex_response(
                event=None,
                response_message=None,
                model=model,
                messages=[],
                codex_owner=user_id,
            )

    def usage_error(self, hours):
        return codex_util.CodexStreamError(
            "usage limit", codex_util.CodexResponse(text=""), usage_limit=_limit(hours)
        )

    async def test_a_spent_account_hands_the_request_to_the_users_next_one(self):
        self.add(ALICE, "aaa", "bbb")
        response = await self.run_request(
            ALICE, {"aaa": self.usage_error(2), "bbb": "hi"}
        )
        self.assertEqual(response.text, "hi")
        self.assertEqual(self.calls, [(ALICE, "aaa"), (ALICE, "bbb")])
        self.assertIsNotNone(await codex_pool.spent_until("aaa", ALICE))
        await self.run_request(ALICE, {"bbb": "again"})
        self.assertEqual(self.calls, [(ALICE, "bbb")])

    async def test_one_users_limit_does_not_move_another_user(self):
        self.add(ALICE, "same", "other")
        self.add(BOB, "same")
        await self.run_request(ALICE, {"same": self.usage_error(2), "other": "hi"})
        self.assertIsNone(await codex_pool.spent_until("same", BOB))
        self.assertEqual((await codex_pool.active(BOB)).account_id, "same")
        self.assertEqual((await codex_pool.active(ALICE)).account_id, "other")

    async def test_the_shared_pool_is_not_marked_by_a_personal_limit(self):
        self.add(ALICE, "same")
        codex_pool.add(owner_id=1, payload=_payload("same"))
        with self.assertRaises(codex_util.CodexStreamError):
            await self.run_request(ALICE, {"same": self.usage_error(2)})
        self.assertIsNone(await codex_pool.spent_until("same"))
        self.assertEqual((await codex_pool.active()).account_id, "same")

    async def test_all_spent_reports_the_earliest_reset(self):
        self.add(ALICE, "aaa", "bbb")
        with self.assertRaises(codex_util.CodexStreamError) as caught:
            await self.run_request(
                ALICE, {"aaa": self.usage_error(3), "bbb": self.usage_error(1)}
            )
        error = caught.exception
        expected = datetime.now(timezone.utc) + timedelta(hours=1)
        self.assertAlmostEqual(
            error.usage_limit.resets_at.timestamp(), expected.timestamp(), delta=5
        )

    async def test_known_spent_accounts_get_the_users_own_message(self):
        self.add(ALICE, "aaa")
        await codex_pool.mark_spent("aaa", datetime.now(timezone.utc) + timedelta(hours=2), ALICE)
        with self.assertRaisesRegex(codex_util.CodexStreamError, "you linked"):
            await self.run_request(ALICE, {})
        self.assertEqual(self.calls, [])

    async def test_a_lapsed_login_is_skipped_without_being_marked_spent(self):
        self.add(ALICE, "aaa", "bbb")
        lapsed = codex_util.CodexStreamError("lapsed", codex_util.CodexResponse(text=""))
        lapsed.__cause__ = chatgpt_plan.PlanError("lapsed")
        response = await self.run_request(ALICE, {"aaa": lapsed, "bbb": "hi"})
        self.assertEqual(response.text, "hi")
        self.assertIsNone(await codex_pool.spent_until("aaa", ALICE))

    async def test_a_user_without_accounts_is_asked_to_connect(self):
        with self.assertRaisesRegex(codex_util.CodexStreamError, "Codex_Login"):
            await self.run_request(ALICE, {})
        self.assertEqual(self.calls, [])

    async def test_a_plan_model_rotates_across_the_users_pool(self):
        self.add(ALICE, "aaa", "bbb")
        response = await self.run_request(
            ALICE,
            {"aaa": self.usage_error(2), "bbb": "hi"},
            model=openai_providers.backend_model(GPT_SOL, openai_providers.CHATGPT_PLAN),
        )
        self.assertEqual(response.text, "hi")

    async def test_personal_requests_use_the_users_credentials(self):
        self.add(ALICE, "aaa")
        self.add(BOB, "aaa")
        codex_pool.add(
            owner_id=BOB, user_id=BOB, payload={**_payload("aaa"), "access_token": "bobs"}
        )
        self.assertEqual(
            codex_util._get_codex_auth("aaa", BOB)[0], "bobs"
        )
        token, headers, _ = codex_util._get_codex_auth("aaa", ALICE)
        self.assertEqual(token, "access-aaa")
        self.assertEqual(headers, {"ChatGPT-Account-ID": "aaa"})


class EndToEndTests(_PersonalTestCase):
    """The whole path: `stream_codex_response` over fake clients."""

    async def test_a_personal_request_rotates_through_the_streaming_code(self):
        from test_codex_streaming import _Client, _Stream, _completed

        self.add(ALICE, "aaa", "bbb")
        created = []
        spent = {"type": "error", "code": "usage_limit_reached"}
        streams = {
            "aaa": _Stream([spent]),
            "bbb": _Stream(
                [{"type": "response.output_text.delta", "delta": "hello"}, _completed()]
            ),
        }
        clients = {name: _Client(stream) for name, stream in streams.items()}

        async def create(**kwargs):
            created.append((kwargs["codex_account"], kwargs.get("codex_owner")))
            return clients[kwargs["codex_account"]]

        with patch.object(codex_util, "_create_async_client", create):
            result = await codex_util.stream_codex_response(
                event=None,
                response_message=None,
                model=openai_providers.backend_model(
                    GPT_SOL, openai_providers.CHATGPT_PLAN
                ),
                messages=[{"role": "user", "content": "hi"}],
                tools=[
                    {"type": "function", "name": "execute"},
                    {"type": "web_search", "extra": "drop"},
                ],
                codex_owner=ALICE,
            )
        self.assertEqual(result.text, "hello")
        self.assertEqual(created, [("aaa", ALICE), ("bbb", ALICE)])
        self.assertEqual(clients["bbb"].responses.kwargs["tools"], [{"type": "web_search"}])
        self.assertIsNotNone(await codex_pool.spent_until("aaa", ALICE))


if __name__ == "__main__":
    unittest.main()
