"""What one message can make the speech and papers bots do."""

import asyncio
import importlib.util
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]


class _Borg:
    """Hands back the handlers, and drops the start-up task."""

    def __init__(self):
        self.loop = SimpleNamespace(create_task=lambda coro: coro.close())

    def on(self, *args, **kwargs):
        return lambda handler: handler

    def action(self, *args, **kwargs):
        return MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock())


class _PluginTest(unittest.TestCase):
    PLUGIN: str

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        patcher = patch.dict(os.environ, HOME=home.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        path = ROOT / self.PLUGIN
        spec = importlib.util.spec_from_file_location(f"_test_{path.stem}", path)
        self.plugin = importlib.util.module_from_spec(spec)
        self.plugin.borg = _Borg()
        spec.loader.exec_module(self.plugin)


def _file_message(message_id, name, content=b"text", *, size=None):
    async def download_media(*, file):
        path = Path(file) / f"{message_id}_{name}"
        path.write_bytes(content)
        return str(path)

    extension = os.path.splitext(name)[1]
    return SimpleNamespace(
        id=message_id,
        chat_id=5,
        media=object(),
        file=SimpleNamespace(
            name=name, ext=extension, size=len(content) if size is None else size
        ),
        download_media=AsyncMock(side_effect=download_media),
    )


class SpeechTests(_PluginTest):
    PLUGIN = "tts_plugins/tts_bot.py"

    def read(self, *messages):
        with tempfile.TemporaryDirectory() as temp_dir:
            return asyncio.run(
                self.plugin._get_text_from_files(list(messages), Path(temp_dir))
            )

    def test_only_text_files_are_downloaded(self):
        video = _file_message(1, "film.mp4")
        text, warnings = self.read(video, _file_message(2, "a.txt", b"hello"))
        video.download_media.assert_not_awaited()
        self.assertIn("hello", text)
        self.assertEqual(warnings, ["Ignored non-text file: `film.mp4`"])

    def test_the_files_of_a_request_share_one_limit(self):
        limit = self.plugin.FILES_MAX_BYTES
        first = _file_message(1, "a.txt", b"first", size=limit - 1)
        second = _file_message(2, "b.txt", size=2)
        text, warnings = self.read(first, second)
        self.assertIn("first", text)
        second.download_media.assert_not_awaited()
        self.assertIn("`b.txt`", warnings[0])

    def test_a_failed_file_is_named_without_the_reason(self):
        message = _file_message(1, "a.txt")
        message.download_media.side_effect = OSError("/private/path")
        with patch.object(self.plugin.traceback, "print_exc"):
            text, warnings = self.read(message)
        self.assertEqual((text, warnings), ("", ["Could not read `a.txt`"]))

    def test_bytes_that_are_not_utf8_do_not_drop_the_file(self):
        text, warnings = self.read(_file_message(1, "a.txt", b"ab\xffcd"))
        self.assertIn("ab\ufffdcd", text)
        self.assertEqual(warnings, [])

    def test_long_text_is_cut_and_the_user_told(self):
        plugin = self.plugin
        limit = plugin.tts_util.TTS_MAX_LENGTH
        event = SimpleNamespace(
            id=7,
            text="a" * (limit + 5),
            sender_id=42,
            chat=object(),
            chat_id=5,
            grouped_id=None,
            is_reply=False,
            reply=AsyncMock(return_value=AsyncMock()),
            client=AsyncMock(),
        )
        event.message = SimpleNamespace(id=7, text=event.text, file=None)
        generate = AsyncMock(return_value=None)
        prefs = plugin.UserPrefs()
        with patch.object(
            plugin.tts_util, "generate_tts_audio", generate
        ), patch.object(plugin.llm_db, "get_api_key", return_value="key"), patch.object(
            plugin.llm_db, "is_awaiting_key", return_value=False
        ), patch.object(
            plugin.bot_util,
            "expand_and_sort_messages_with_groups",
            AsyncMock(return_value=[event.message]),
        ), patch.object(
            plugin.user_manager, "get_prefs", return_value=prefs
        ):
            asyncio.run(plugin.message_handler(event, log_p=False))
        self.assertEqual(len(generate.await_args.kwargs["text"]), limit)
        self.assertIn(str(limit), event.reply.await_args.args[0])


class ReplyChainTests(_PluginTest):
    PLUGIN = "tts_plugins/tts_bot.py"

    def message(self, message_id, **fields):
        fields.setdefault("reply_to_msg_id", message_id - 1)
        return SimpleNamespace(
            id=message_id, text="a", file=None, media=None, grouped_id=None, **fields
        )

    def setUp(self):
        super().setUp()
        plugin = self.plugin
        for target, name, value in (
            (plugin.tts_util, "generate_tts_audio", AsyncMock(return_value=None)),
            (plugin.llm_db, "get_api_key", lambda **_: "key"),
            (plugin.llm_db, "is_awaiting_key", lambda user_id: False),
            (plugin.user_manager, "get_prefs", lambda user_id: plugin.UserPrefs()),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def speak(self, message, client):
        event = SimpleNamespace(
            **{**vars(message), "text": "read"},
            sender_id=42,
            chat=object(),
            chat_id=5,
            is_reply=True,
            message=message,
            reply=AsyncMock(return_value=AsyncMock()),
            client=client,
        )
        await self.plugin.message_handler(event, log_p=False)

    def test_a_long_chain_is_read_up_to_a_limit(self):
        client = AsyncMock()
        client.get_messages = AsyncMock(side_effect=lambda chat, ids: self.message(ids))
        asyncio.run(self.speak(self.message(500), client))
        self.assertEqual(client.get_messages.await_count, self.plugin.MAX_ANCESTORS)

    def test_a_user_has_two_requests_at_a_time(self):
        running, most = 0, 0

        async def get_messages(chat, ids):
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.01)
            running -= 1

        async def run():
            client = AsyncMock()
            client.get_messages = get_messages
            await asyncio.gather(
                *(self.speak(self.message(i), client) for i in range(10, 15))
            )

        asyncio.run(run())
        self.assertEqual(most, 2)


class PapersTests(_PluginTest):
    PLUGIN = "papersonegai_plugins/papersonegai.py"

    def event(self, text):
        return SimpleNamespace(
            message=SimpleNamespace(forward=None),
            reply_to_msg_id=None,
            sender=SimpleNamespace(first_name="A", username="a"),
            sender_id=42,
            pattern_match=SimpleNamespace(group=lambda index: text),
            reply=AsyncMock(),
        )

    def answer(self, event, look_up):
        with patch.object(self.plugin, "ss_get", look_up), patch.object(
            self.plugin, "get_user_format", return_value="csv"
        ), patch("builtins.print"):
            asyncio.run(self.plugin.papers_handler(event))
        return [call.args[0] for call in event.reply.await_args_list]

    def test_a_message_gets_a_limited_number_of_lookups(self):
        look_up = MagicMock(return_value=[SimpleNamespace(success=True, value="v")])
        lines = "\n\n".join(f"line {i}" for i in range(self.plugin.MAX_LINES + 3))
        replies = self.answer(self.event(lines), look_up)
        self.assertEqual(look_up.call_count, self.plugin.MAX_LINES)
        self.assertEqual(len(replies), self.plugin.MAX_LINES + 1)
        self.assertIn(f"at most {self.plugin.MAX_LINES} lines", replies[-1])

    def test_blank_lines_are_skipped(self):
        look_up = MagicMock(return_value=[SimpleNamespace(success=True, value="v")])
        self.assertEqual(len(self.answer(self.event("one\n\n \ntwo"), look_up)), 2)

    def test_a_slow_lookup_ends_and_the_next_line_goes_on(self):
        def look_up(*, urls, **options):
            if urls == ["slow"]:
                time.sleep(0.3)
            return [SimpleNamespace(success=True, value=urls[0])]

        with patch.object(self.plugin, "LOOKUP_TIMEOUT", 0.1):
            replies = self.answer(self.event("slow\nfast"), look_up)
        self.assertIn("did not answer in time", replies[0])
        self.assertIn("fast", replies[1])


if __name__ == "__main__":
    unittest.main()
