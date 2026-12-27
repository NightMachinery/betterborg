"""What one user can make the chat bot download, keep and run at a time."""

import asyncio
import base64
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import test_llm_chat_key_fallback as fallback
from test_llm_chat_failure_paths import plugin

USER = fallback.USER_ID
MB = plugin.request_limits.MB
CAPABILITIES = {"vision": True, "pdf_input": True}


class _Message(SimpleNamespace):
    """A message with a PDF that states SIZE and holds CONTENT."""

    def __init__(self, message_id, *, size, content=b"%PDF", grouped_id=None):
        super().__init__(
            id=message_id,
            chat_id=5,
            sender_id=USER,
            grouped_id=grouped_id,
            text="",
            raw_text="",
            media=SimpleNamespace(id=message_id),
            file=SimpleNamespace(size=size),
            downloads=0,
            content=content,
        )

    async def download_media(self, *, file):
        self.downloads += 1
        path = Path(file) / f"{self.id}.pdf"
        path.write_bytes(self.content)
        return str(path)


class MediaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp_dir = Path(tmp.name)
        self.cache = AsyncMock()
        for target, name, value in (
            (plugin.history_util, "get_cached_file", AsyncMock(return_value=None)),
            (plugin.history_util, "cache_file", self.cache),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def process(self, messages, *, admin_p=False, first=()):
        """The results for MESSAGES within one request; FIRST are its own."""

        async def main():
            budget = plugin._new_media_budget(admin_p=admin_p)
            plugin._MEDIA_BUDGET.set(budget)
            for message in first:
                budget.take(message)
            return [
                await plugin._process_media(
                    message,
                    self.temp_dir,
                    CAPABILITIES,
                    set(),
                    USER,
                    "key",
                    "openrouter/some/model",
                    is_private=True,
                )
                for message in messages
            ]

        return asyncio.run(main())

    def test_files_beyond_the_limit_of_a_request_are_not_downloaded(self):
        messages = [_Message(n, size=60 * MB) for n in (1, 2)] + [
            _Message(3, size=40 * MB)
        ]
        results = self.process(messages)
        self.assertEqual([m.downloads for m in messages], [1, 0, 1])
        self.assertEqual([bool(r.media_part) for r in results], [True, False, True])
        self.assertIn("100 MB", results[1].warnings[0])

    def test_admins_have_no_limit(self):
        messages = [_Message(n, size=600 * MB) for n in (1, 2)]
        self.process(messages, admin_p=True)
        self.assertEqual([m.downloads for m in messages], [1, 1])

    def test_the_files_of_the_request_come_before_its_context(self):
        old, own = _Message(1, size=60 * MB), _Message(2, size=60 * MB)
        self.process([old, own], first=[own])
        self.assertEqual((old.downloads, own.downloads), (0, 1))

    def test_only_small_files_are_kept_in_redis(self):
        with patch.object(plugin, "MEDIA_CACHE_MAX_BYTES", 10):
            small, large = (
                _Message(1, size=10, content=b"x" * 10),
                _Message(2, size=11, content=b"x" * 11),
            )
            results = self.process([small, large])
        self.assertTrue(all(r.media_part for r in results))
        self.assertEqual(self.cache.await_count, 1)
        self.assertIn("5_1_", self.cache.await_args.args[0])


class LogTests(unittest.TestCase):
    def test_a_log_names_media_without_their_content(self):
        data = base64.b64encode(b"x" * 3000).decode()
        messages = [
            {"role": "system", "content": "Be brief."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "what is data:text here?"},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{data}"},
                    },
                    {
                        "type": "file",
                        "file": {"file_id": f"data:application/pdf;base64,{data}"},
                    },
                    {"type": "file", "file": {"file_id": "https://files/abc"}},
                ],
            },
        ]
        event = SimpleNamespace(
            sender_id=USER,
            get_sender=AsyncMock(
                return_value=SimpleNamespace(
                    id=USER, first_name="U", last_name=None, username=None
                )
            ),
        )
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(plugin, "LOG_DIR", Path(folder)):
                asyncio.run(
                    plugin._log_conversation(
                        event, plugin.UserPrefs(), "m", messages, "an answer"
                    )
                )
            (path,) = Path(folder, str(USER)).iterdir()
            text = path.read_text()
        for kept in ("what is data:text here?", "image/png, 3000 bytes", "an answer"):
            self.assertIn(kept, text)
        self.assertNotIn(data[:40], text)
        #: The history of the request itself is unchanged.
        self.assertIn(data, messages[1]["content"][1]["image_url"]["url"])


class SlotTests(unittest.TestCase):
    def ask(self, *, admin):
        case = fallback.ChatHandlerFallbackTests()
        delivered = plugin.GenerationResult(
            text="", finish_reason=None, has_image=False, delivered=True
        )
        info = AsyncMock()
        with patch.object(plugin, "send_info_message", info):
            generate = case.run_request(
                [fallback._credential("AQ.mine")], [delivered], admin=admin
            )
        return generate.await_count, info

    def test_a_fifth_request_is_refused_until_one_ends(self):
        slots = plugin.request_limits.UserSlots(4)
        with patch.object(plugin, "CHAT_SLOTS", slots):
            for _ in range(4):
                self.assertTrue(slots.enter(USER))
            count, info = self.ask(admin=False)
            self.assertEqual(count, 0)
            self.assertIn("4 requests running", info.await_args.args[1])
            self.assertEqual(slots.running(USER), 4)

            self.assertEqual(self.ask(admin=True)[0], 1)

            slots.leave(USER)
            self.assertEqual(self.ask(admin=False)[0], 1)
            #: The request gave its slot back.
            self.assertEqual(slots.running(USER), 3)


class GroupSpeechTests(unittest.TestCase):
    """Speech in a group is for its admins to turn on."""

    MODEL = next(key for key in plugin.tts_util.TTS_MODELS if key != "Disabled")

    def run_as(self, handler, event, *, group_admin):
        with patch.object(
            plugin.util, "isAdmin", AsyncMock(return_value=False)
        ), patch.object(
            plugin.util, "is_group_admin", AsyncMock(return_value=group_admin)
        ), patch.object(
            plugin.bot_util, "present_options", AsyncMock()
        ) as menu, patch.object(
            plugin.chat_manager, "get_tts_model", return_value="Disabled"
        ), patch.object(
            plugin.chat_manager, "set_tts_model"
        ) as set_model:
            asyncio.run(handler(event))
        return menu, set_model

    def event(self, *, private=False, data=b""):
        return SimpleNamespace(
            is_private=private,
            chat_id=-5,
            sender_id=USER,
            data=data,
            reply=AsyncMock(),
            answer=AsyncMock(),
            edit=AsyncMock(),
        )

    def test_the_command_is_for_group_admins(self):
        for private, admin, allowed in (
            (False, False, False),
            (False, True, True),
            (True, False, True),
        ):
            event = self.event(private=private)
            menu, _ = self.run_as(plugin.tts_handler, event, group_admin=admin)
            self.assertEqual(menu.await_count, int(allowed))
            self.assertEqual(event.reply.await_count, int(not allowed))

    def test_the_menu_is_for_group_admins_too(self):
        data = f"tts_{plugin.bot_util.sanitize_callback_data(self.MODEL)}".encode()
        for admin in (False, True):
            event = self.event(data=data)
            _, set_model = self.run_as(
                plugin.callback_handler, event, group_admin=admin
            )
            if admin:
                set_model.assert_called_once_with(-5, self.MODEL)
            else:
                set_model.assert_not_called()

    def test_an_unknown_model_is_not_stored(self):
        event = self.event(data=b"tts_other")
        _, set_model = self.run_as(plugin.callback_handler, event, group_admin=True)
        set_model.assert_not_called()


if __name__ == "__main__":
    unittest.main()
