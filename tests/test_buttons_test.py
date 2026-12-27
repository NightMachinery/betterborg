"""`stdplugins/buttons_test.py` answers only the presses of its own buttons.

Its CallbackQuery handler once caught every press, echoed the data and
answered it, so it took presses meant for other plugins whenever it ran
first. The filter is checked through the real `events.CallbackQuery`
builder; no handler runs, so no shell does.
"""

import importlib.util
import logging
from pathlib import Path
from types import SimpleNamespace
import unittest
import tempfile
from unittest.mock import AsyncMock, patch

from telethon import events

from uniborg import tg_compat, util
from uniborg.storage import UserStorage

from test_advanced_get_guest import _FakeBorg

PLUGIN_PATH = Path(__file__).resolve().parent.parent / "stdplugins" / "buttons_test.py"


def _load_plugin(borg):
    previous = util.borg
    util.borg = borg
    try:
        spec = importlib.util.spec_from_file_location("_test_buttons", PLUGIN_PATH)
        mod = importlib.util.module_from_spec(spec)
        mod.borg = borg
        mod.logger = logging.getLogger("test.buttons_test")
        spec.loader.exec_module(mod)
        return mod
    finally:
        util.borg = previous


class OwnPressesTests(unittest.TestCase):
    def setUp(self):
        self.borg = _FakeBorg()
        self.plugin = _load_plugin(self.borg)
        (self.builder,) = [
            builder
            for builder, _fn in self.borg.handlers
            if isinstance(builder, events.CallbackQuery)
        ]

    def takes(self, data) -> bool:
        event = SimpleNamespace(query=SimpleNamespace(data=data, chat_instance=0))
        return bool(self.builder.filter(event))

    def test_its_own_buttons_and_commands_reach_it(self):
        self.assertTrue(self.takes(b"zsh_0b5e"))
        self.assertTrue(self.takes(b"jjson_0123456789abcdef0123456789abcdef"))

    def test_every_other_press_is_left_alone(self):
        for data in (
            b"shk:3",
            b"shs:render:off",
            b"stream:private:drafts",
            b"Click me",
            b".z echo hi",
            ".Z ls\n-la".encode(),
            b"jjson_not-a-token",
            b"\xff\xfe",
            None,
        ):
            with self.subTest(data=data):
                self.assertFalse(self.takes(data))


class CustomDataTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.borg = _FakeBorg()
        self.plugin = _load_plugin(self.borg)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = UserStorage(purpose="buttons", root=self.tmp.name)

    async def test_custom_data_echoes_literally_and_survives_reload(self):
        for payload in ("custom data", "shk:3", "**literal**", "x" * 64, "💎" * 16):
            with self.subTest(payload=payload):
                button = self.plugin.inline_button(
                    "Press", payload, callback_store=self.store
                )
                data = tg_compat.button_data(button)
                self.assertLessEqual(len(data), 64)
                self.assertTrue(self.plugin.is_own_data(data))
                reloaded = UserStorage(purpose="buttons", root=self.tmp.name)
                event = SimpleNamespace(
                    data=data, reply=AsyncMock(), answer=AsyncMock()
                )
                with patch.object(self.plugin, "z") as shell:
                    await self.plugin.callback(event, callback_store=reloaded)
                    shell.assert_not_called()
                event.reply.assert_awaited_once_with(payload, parse_mode=None)
                event.answer.assert_awaited_once_with()

    async def test_json_sends_owned_echo_buttons(self):
        self.borg.send_message = AsyncMock()
        await self.plugin.send_json(
            self.borg,
            '[{"caption":"Hi", "buttons_inline":[["One"],["Two","custom"]]}]',
            chat=7,
            callback_store=self.store,
        )
        args, kwargs = self.borg.send_message.await_args
        self.assertEqual(args, (7, "Hi"))
        for button, expected in zip(kwargs["buttons"][0], ("One", "custom")):
            event = SimpleNamespace(
                data=tg_compat.button_data(button),
                reply=AsyncMock(),
                answer=AsyncMock(),
            )
            await self.plugin.callback(event, callback_store=self.store)
            event.reply.assert_awaited_once_with(expected, parse_mode=None)

    def test_a_shell_button_keeps_its_data(self):
        button = self.plugin.inline_button("Run", "zsh_0123", callback_store=self.store)
        self.assertEqual(tg_compat.button_data(button), b"zsh_0123")

    def test_command_text_is_an_echo_like_any_other(self):
        button = self.plugin.inline_button(
            "Run", ".z printf sentinel", callback_store=self.store
        )
        self.assertTrue(tg_compat.button_data(button).startswith(b"jjson_"))

    def test_payload_limit_is_preserved(self):
        with self.assertRaises(ValueError):
            self.plugin.inline_button("Press", "x" * 65, callback_store=self.store)

    async def test_missing_data_answers_without_echoing(self):
        event = SimpleNamespace(
            data=b"jjson_0123456789abcdef0123456789abcdef",
            reply=AsyncMock(),
            answer=AsyncMock(),
        )
        await self.plugin.callback(event, callback_store=self.store)
        event.reply.assert_not_awaited()
        self.assertTrue(event.answer.await_args.kwargs["alert"])


ADMIN = 101
STRANGER = 555


class ShellButtonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.borg = _FakeBorg()
        self.borg.get_messages = AsyncMock(return_value=SimpleNamespace(id=5))
        self.plugin = _load_plugin(self.borg)

    async def press(self, data, *, sender_id, jaction="toast"):
        """Calls the handler directly, as if its filter had let DATA through."""
        event = SimpleNamespace(
            data=data,
            sender_id=sender_id,
            message_id=5,
            #: One of `util.adminChats`: the chat must not vouch for the presser.
            get_chat=AsyncMock(
                return_value=SimpleNamespace(id=int(util.adminChats[0]))
            ),
            reply=AsyncMock(),
            answer=AsyncMock(),
        )
        result = SimpleNamespace(iter0=lambda: iter(["out", jaction]))
        by_id = lambda user_id: user_id == ADMIN
        with (
            patch.object(self.plugin.util, "is_admin_by_id", by_id),
            patch.object(self.plugin, "z", return_value=result) as shell,
        ):
            await self.plugin.callback(event)
        return event, shell

    async def test_an_admins_press_runs_the_stored_command(self):
        event, shell = await self.press(b"zsh_0123", sender_id=ADMIN)
        shell.assert_called_once_with("jfromkey {key}")
        event.answer.assert_any_await(message="out")

    async def test_a_strangers_press_runs_nothing(self):
        for sender_id in (STRANGER, None):
            with self.subTest(sender_id=sender_id):
                event, shell = await self.press(b"zsh_0123", sender_id=sender_id)
                shell.assert_not_called()
                event.answer.assert_awaited_once_with(
                    self.plugin.ADMINS_ONLY, alert=True
                )

    async def test_data_no_button_has_runs_nothing(self):
        for data in (b".z echo hi", b".Z ls", b"zsh_$(id)", b"jjson_zz", b"echo hi"):
            with self.subTest(data=data):
                _event, shell = await self.press(data, sender_id=STRANGER)
                shell.assert_not_called()

    async def test_command_text_never_runs_even_for_an_admin(self):
        _event, shell = await self.press(b".z echo hi", sender_id=ADMIN)
        for call in shell.call_args_list:
            self.assertEqual(call.args, ("jfromkey {key}",))


if __name__ == "__main__":
    unittest.main()
