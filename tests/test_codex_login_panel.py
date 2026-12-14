"""`/Codex_Login`: one panel for a user's own ChatGPT accounts, plus the shared
Codex pool for admins. Add, remove (with confirmation) and the aliases."""

import asyncio
import builtins
import importlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from uniborg import codex_device, codex_pool, openai_providers, tg_compat

USER = 999000881


class _FakeLoop:
    def create_task(self, coro):
        coro.close()


class _FakeBorg:
    loop = _FakeLoop()


def _import_plugin():
    previous = getattr(builtins, "borg", None)
    builtins.borg = _FakeBorg()
    try:

        async def _import():
            return importlib.import_module("llm_chat_plugins.llm_chat")

        return asyncio.run(_import())
    finally:
        if previous is not None:
            builtins.borg = previous


plugin = _import_plugin()


def _payload(account_id):
    return {
        "access_token": f"secret-access-{account_id}",
        "refresh_token": f"secret-refresh-{account_id}",
        "expires_in": 3600,
        "id_token": account_id,
    }


def _claims(payload):
    account_id = payload["id_token"]
    return codex_device.AccountClaims(
        f"sub-{account_id}", account_id, f"{account_id}@example.com", "plus"
    )


def _data(buttons):
    return [
        tg_compat.button_data(button) if hasattr(tg_compat, "button_data") else button.data
        for row in buttons
        for button in row
    ]


def _event(*, pressed=None, user=USER, language_group=None):
    return SimpleNamespace(
        sender_id=user,
        chat_id=user,
        is_private=True,
        out=False,
        pattern_match=SimpleNamespace(group=lambda _: language_group),
        answer=AsyncMock(),
        edit=AsyncMock(),
    )


class PanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for target, name, value in (
            (codex_device, "verified_claims", _claims),
            (codex_pool, "SPENT", openai_providers.QuotaMemory(get_redis=None)),
            (plugin.codex_util, "fetch_codex_usage", AsyncMock(return_value=None)),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.admin = False
        patcher = patch.object(
            plugin, "_codex_users_admin", new=AsyncMock(side_effect=lambda e: self.admin)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def add(self, *account_ids, user=USER):
        for account_id in account_ids:
            codex_pool.add(owner_id=user, user_id=user, payload=_payload(account_id))

    async def panel(self, **kwargs):
        return await plugin._codex_login_panel(USER, admin=self.admin, **kwargs)

    async def test_a_non_admin_sees_only_their_own_accounts(self):
        self.add("mine")
        text, buttons = await self.panel()
        self.assertIn("Your ChatGPT accounts", text)
        self.assertIn("mine@example.com (plus)", text)
        self.assertNotIn("Shared Codex pool", text)
        self.assertNotIn("test-acc", text)
        self.assertNotIn("secret-", text)
        for data in _data(buttons):
            self.assertIn(b":u:", data if isinstance(data, bytes) else data.encode())

    async def test_an_admin_also_sees_the_shared_pool_with_its_own_buttons(self):
        self.admin = True
        self.add("mine")
        text, buttons = await self.panel()
        self.assertLess(text.index("Your ChatGPT accounts"), text.index("Shared Codex pool"))
        self.assertIn("test-acc", text)
        self.assertNotIn("secret-", text)
        scopes = {
            (data if isinstance(data, bytes) else data.encode()).split(b":")[2]
            for data in _data(buttons)
        }
        self.assertEqual(scopes, {b"u", b"s"})

    async def test_an_empty_personal_pool_says_how_to_add_one(self):
        text, buttons = await self.panel()
        self.assertIn("None yet. Add one", text)
        self.assertEqual(len(buttons), 1)

    async def test_an_admins_panel_explains_rotation_once_with_one_refresh(self):
        self.admin = True
        self.add("mine")
        text, buttons = await self.panel()
        labels = [tg_compat.button_text(b) for row in buttons for b in row]
        self.assertEqual(text.count("▶ marks the account"), 1)
        self.assertEqual(labels.count("↻ Refresh"), 1)
        self.assertIn("➕ My account", labels)
        self.assertIn("➕ Shared account", labels)

    async def test_only_accounts_below_the_first_can_move_up(self):
        self.add("aaa", "bbb")
        _, buttons = await self.panel()
        labels = [tg_compat.button_text(b) for row in buttons for b in row]
        self.assertNotIn("⬆ aaa@example.com (plus)", labels)
        self.assertIn("⬆ bbb@example.com (plus)", labels)
        self.assertIn("✖ Remove aaa@example.com (plus)", labels)

    async def test_the_active_account_is_marked_and_a_spent_one_is_not(self):
        from datetime import datetime, timedelta, timezone

        self.add("aaa", "bbb")
        await codex_pool.mark_spent(
            "aaa", datetime.now(timezone.utc) + timedelta(hours=2), USER
        )
        text, _ = await self.panel()
        self.assertIn("2. ▶ bbb@example.com", text)
        self.assertIn("1. aaa@example.com", text)
        self.assertIn("Over its usage limit until", text)

    async def test_the_persian_panel_has_persian_text_and_keeps_its_language(self):
        self.admin = True
        self.add("mine")
        text, buttons = await self.panel(language="fa")
        self.assertIn("حساب‌های ChatGPT شما", text)
        self.assertIn("مجموعهٔ مشترک Codex", text)
        self.assertNotIn("Your ChatGPT accounts", text)
        for data in _data(buttons):
            self.assertTrue((data if isinstance(data, bytes) else data.encode()).startswith(b"cpanel:fa:"))

    async def test_both_languages_define_the_same_strings(self):
        self.assertEqual(
            plugin.CODEX_PANEL_TEXT["en"].keys(), plugin.CODEX_PANEL_TEXT["fa"].keys()
        )

    async def test_login_command_and_alias_open_the_same_panel(self):
        self.add("mine")
        with patch.object(plugin, "send_info_message", AsyncMock()) as send:
            await plugin.codex_device_login_handler(_event())
            await plugin.codex_accounts_handler(_event())
            await plugin.codex_device_login_handler(_event(language_group="_fa"))
        first, second, third = send.await_args_list
        self.assertEqual(first.args[1], second.args[1])
        self.assertIn("mine@example.com", first.args[1])
        self.assertIn("حساب‌های ChatGPT شما", third.args[1])

    async def test_the_login_command_starts_no_login_by_itself(self):
        with patch.object(plugin.codex_device, "start", AsyncMock()) as start, patch.object(
            plugin, "send_info_message", AsyncMock()
        ):
            await plugin.codex_device_login_handler(_event())
        start.assert_not_called()

    async def test_add_starts_a_personal_login_and_sets_the_provider(self):
        login = SimpleNamespace(user_code="TEST-1234")
        card = SimpleNamespace(edit=AsyncMock())

        async def complete(_):
            self.add("fresh")
            return codex_pool.accounts(USER)[0]

        event = _event()
        with patch.object(plugin, "CODEX_DEVICE_LOGINS", {}) as pending, patch.object(
            plugin.codex_device, "start", AsyncMock(return_value=login)
        ) as start, patch.object(
            plugin.codex_device, "complete", complete
        ), patch.object(
            plugin, "send_info_message", AsyncMock(return_value=card)
        ), patch.object(plugin.user_manager, "set_openai_provider") as select:
            await plugin._codex_panel_press(event, "en:u:add")
            await pending[USER]
        start.assert_awaited_once_with(USER, pool=False)
        select.assert_called_once_with(USER, openai_providers.CHATGPT_PLAN)
        self.assertIn("fresh@example.com", card.edit.await_args.args[0])

    async def test_a_second_account_can_be_added_to_the_first(self):
        self.add("first")
        self.add("second")
        self.assertEqual(
            [a.account_id for a in codex_pool.accounts(USER)], ["first", "second"]
        )

    async def test_admin_can_add_to_the_shared_pool_but_a_user_cannot(self):
        login = SimpleNamespace(user_code="TEST-1234")
        card = SimpleNamespace(edit=AsyncMock())
        for admin, expected in ((False, 0), (True, 1)):
            self.admin = admin
            event = _event()
            with patch.object(plugin, "CODEX_DEVICE_LOGINS", {}) as pending, patch.object(
                plugin.codex_device, "start", AsyncMock(return_value=login)
            ) as start, patch.object(
                plugin.codex_device,
                "complete",
                AsyncMock(return_value=codex_pool.accounts()[0]),
            ), patch.object(
                plugin, "send_info_message", AsyncMock(return_value=card)
            ), patch.object(plugin.OPENAI_QUOTA, "clear_codex", AsyncMock()):
                await plugin._codex_panel_press(event, "en:s:add")
                if pending:
                    await pending[USER]
            self.assertEqual(start.await_count, expected)
            if expected:
                start.assert_awaited_once_with(USER, pool=True)
            else:
                event.answer.assert_awaited()

    async def test_remove_asks_first_then_forgets_only_that_account(self):
        self.add("aaa", "bbb")
        event = _event()
        await plugin._codex_panel_press(event, "en:u:rm:aaa")
        text, buttons = event.edit.await_args.args[0], event.edit.await_args.kwargs["buttons"]
        self.assertIn("Remove aaa@example.com (plus)?", " ".join(
            tg_compat.button_text(b) for row in buttons for b in row
        ))
        self.assertEqual(len(codex_pool.accounts(USER)), 2)
        await plugin._codex_panel_press(event, "en:u:rmok:aaa")
        self.assertEqual([a.account_id for a in codex_pool.accounts(USER)], ["bbb"])
        event.answer.assert_awaited_with("Removed.")
        #: The shared pool is untouched.
        self.assertTrue(codex_pool.accounts())

    async def test_keep_leaves_the_account(self):
        self.add("aaa")
        event = _event()
        await plugin._codex_panel_press(event, "en:u:rm:aaa")
        await plugin._codex_panel_press(event, "en:u:show")
        self.assertEqual(len(codex_pool.accounts(USER)), 1)

    async def test_a_user_cannot_press_the_shared_pools_buttons(self):
        event = _event()
        await plugin._codex_panel_press(event, "en:s:rmok:test-account")
        self.assertTrue(codex_pool.accounts())
        self.assertTrue(event.answer.await_args.kwargs.get("alert"))

    async def test_an_admin_removes_a_shared_account_with_confirmation(self):
        self.admin = True
        event = _event()
        await plugin._codex_panel_press(event, "en:s:rm:test-account")
        self.assertTrue(codex_pool.accounts())
        await plugin._codex_panel_press(event, "en:s:rmok:test-account")
        self.assertEqual(codex_pool.accounts(), [])

    async def test_old_shared_pool_buttons_still_work_for_admins_only(self):
        event = _event()
        await plugin._codex_pool_press(event, "rmok:test-account")
        self.assertTrue(codex_pool.accounts())
        self.admin = True
        await plugin._codex_pool_press(event, "rmok:test-account")
        self.assertEqual(codex_pool.accounts(), [])

    async def test_move_to_top_changes_the_users_order(self):
        self.add("aaa", "bbb")
        await plugin._codex_panel_press(_event(), "en:u:top:bbb")
        self.assertEqual([a.account_id for a in codex_pool.accounts(USER)], ["bbb", "aaa"])

    async def test_the_panel_works_for_a_pressed_callback_without_an_out_flag(self):
        event = _event()
        del event.out
        self.assertTrue(plugin._chatgpt_account_owner(event))


if __name__ == "__main__":
    unittest.main()
