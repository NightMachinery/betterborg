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
            plugin._set_request_limits(admin_p=admin_p)
            budget = plugin._MEDIA_BUDGET.get()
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
        self.assertEqual("5_file_1", self.cache.await_args.args[0])

    def test_a_cached_file_counts_as_much_as_a_downloaded_one(self):
        cached = {"data": "text", "data_storage_type": "text", "filename": "a.txt"}
        with patch.object(
            plugin.history_util, "get_cached_file", AsyncMock(return_value=cached)
        ):
            results = self.process([_Message(n, size=60 * MB) for n in (1, 2)])
        self.assertEqual([bool(r.media_part) for r in results], [True, False])

    def test_a_restored_file_counts_by_its_stored_size(self):
        info = plugin.media_store.MediaInfo(
            storage_type=plugin.media_store.STORAGE_BASE64,
            data=base64.b64encode(b"x" * 600).decode(),
            filename="a.png",
            mime_type="image/png",
        )

        async def main():
            plugin._set_request_limits(admin_p=False)
            return [
                await plugin._process_media(
                    None,
                    self.temp_dir,
                    CAPABILITIES,
                    set(),
                    USER,
                    "key",
                    "openrouter/some/model",
                    is_private=False,
                    media_key=f"guest_{n}",
                )
                for n in (1, 2)
            ]

        with patch.object(plugin, "MEDIA_MAX_BYTES", 1000), patch.object(
            plugin._guest_media, "get", AsyncMock(return_value=info)
        ):
            first, second = asyncio.run(main())
        self.assertTrue(first.media_part)
        self.assertIsNone(second.media_part)
        self.assertTrue(second.warnings)

    def test_the_same_file_in_a_chat_has_one_cache_entry(self):
        def key(message_id, *, chat_id=5, media):
            return plugin._media_cache_key(
                SimpleNamespace(id=message_id, chat_id=chat_id, media=media)
            )

        file = SimpleNamespace(document=SimpleNamespace(id=70))
        self.assertEqual(key(1, media=file), key(2, media=file))
        self.assertNotEqual(key(1, media=file), key(1, chat_id=6, media=file))
        #: Without an id, nothing says that two are the same.
        self.assertNotEqual(
            key(1, media=SimpleNamespace()), key(2, media=SimpleNamespace())
        )


class _Text(SimpleNamespace):
    def __init__(self, message_id, text):
        super().__init__(
            id=message_id,
            chat_id=5,
            sender_id=USER,
            grouped_id=None,
            text=text,
            raw_text=text,
            media=None,
            forward=None,
        )


class HistoryTextTests(unittest.TestCase):
    def history(self, texts, *, mode="no_metadata", limit=None):
        messages = [_Text(n, text) for n, text in enumerate(texts, start=1)]
        event = SimpleNamespace(
            id=len(texts), sender_id=USER, grouped_id=None, is_private=True
        )
        prefs = SimpleNamespace(metadata_mode=mode, group_metadata_mode=mode)

        async def main():
            plugin._set_request_limits(admin_p=limit is None)
            plugin._TEXT_LIMIT.set(limit)
            return await plugin._process_turns_to_history(
                event,
                messages,
                Path("."),
                {},
                "key",
                "model",
                is_private=True,
                include_system_prompt_p=False,
            )

        with patch.object(
            plugin, "_get_message_role", AsyncMock(return_value="user")
        ), patch.object(
            plugin, "_history_message_text", AsyncMock(side_effect=lambda m: m.text)
        ), patch.object(
            plugin, "_build_reply_quote", AsyncMock(return_value="")
        ), patch.object(
            plugin, "_build_reactions_suffix", AsyncMock(return_value="")
        ), patch.object(
            plugin.user_manager, "get_prefs", return_value=prefs
        ):
            return asyncio.run(main())

    def test_a_shortcut_is_expanded_once_per_message(self):
        prompt = plugin.prompts.read("magic/summarize-audio")
        (entry,), _ = self.history([".suma\n" * 600])
        self.assertEqual(entry["content"].count(prompt.strip()), 1)
        self.assertLess(len(entry["content"]), 5000 + len(prompt))

    def test_the_oldest_messages_are_left_out_of_a_long_history(self):
        texts = ["a" * 40, "b" * 40, "c" * 40]
        for mode in ("no_metadata", "separate_turns"):
            with self.subTest(mode):
                entries, warnings = self.history(texts, mode=mode, limit=90)
                text = "\n".join(entry["content"] for entry in entries)
                self.assertEqual(text, "\n".join(texts[1:]))
                self.assertEqual(warnings, [plugin.HISTORY_CUT_WARNING])

                entries, warnings = self.history(texts, mode=mode)
                text = "\n".join(entry["content"] for entry in entries)
                self.assertEqual((text, warnings), ("\n".join(texts), []))

    def test_the_newest_message_stays_whatever_its_length(self):
        (entry,), _ = self.history(["a", "b" * 40], limit=10)
        self.assertEqual(entry["content"], "b" * 40)

    def test_restored_guest_turns_have_the_same_limit(self):
        chain = [
            {"turns": [{"role": "user", "content": letter * 40}], "answer": "ok"}
            for letter in "abc"
        ]
        turns = asyncio.run(
            plugin._restored_chain(chain, media_part=None, max_characters=85)
        )
        self.assertEqual(
            [turn["content"] for turn in turns], ["b" * 40, "ok", "c" * 40, "ok"]
        )
        self.assertEqual(
            len(asyncio.run(plugin._restored_chain(chain, media_part=None))), 6
        )


class LiveTests(unittest.TestCase):
    """Sound for a Live session."""

    def send(self, *, duration=5, admin=False):
        async def download_media(*, file):
            Path(file).write_bytes(b"ogg")
            return file

        event = SimpleNamespace(
            chat_id=5,
            sender_id=USER,
            text="",
            audio=None,
            voice=object(),
            file=SimpleNamespace(size=MB, duration=duration),
            download_media=AsyncMock(side_effect=download_media),
            reply=AsyncMock(),
        )
        session = SimpleNamespace(
            is_expired=lambda: False, _session_context=object(), _live_connection="live"
        )
        manager = SimpleNamespace(
            get_session=lambda chat_id: session,
            update_session_activity=lambda chat_id: None,
        )
        live = plugin.gemini_live_util
        convert = AsyncMock(return_value=b"pcm")
        api = SimpleNamespace(send_audio_chunk=AsyncMock())
        with patch.object(live, "live_session_manager", manager), patch.object(
            live.AudioProcessor, "convert_ogg_to_pcm", convert
        ), patch.object(live, "GeminiLiveAPI", lambda *a, **k: api), patch.object(
            plugin, "get_effective_gemini_api_key", return_value="key"
        ), patch.object(
            plugin.util, "isAdmin", AsyncMock(return_value=admin)
        ):
            asyncio.run(plugin.handle_live_mode_message(event))
        return event, convert, api

    def test_the_decoded_length_is_limited(self):
        _, convert, api = self.send()
        self.assertEqual(convert.await_args.kwargs["max_seconds"], 600)
        api.send_audio_chunk.assert_awaited_once_with("live", b"pcm")
        self.assertFalse(Path(convert.await_args.args[0]).exists())

    def test_long_sound_is_refused_before_its_download(self):
        event, convert, _ = self.send(duration=601)
        event.download_media.assert_not_awaited()
        convert.assert_not_awaited()
        self.assertIn("10 minutes", event.reply.await_args.args[0])
        event, convert, _ = self.send(duration=601, admin=True)
        convert.assert_awaited_once()

    def test_a_live_message_holds_one_of_the_users_slots(self):
        slots = plugin.request_limits.UserSlots(1)
        running = []

        async def handle(event):
            running.append(slots.running(USER))

        event = SimpleNamespace(
            chat_id=5, sender_id=USER, message=SimpleNamespace(), text="hi"
        )
        manager = SimpleNamespace(is_live_mode_active=lambda chat_id: True)
        info = AsyncMock()
        with patch.object(plugin, "CHAT_SLOTS", slots), patch.object(
            plugin.gemini_live_util, "live_session_manager", manager
        ), patch.object(plugin, "handle_live_mode_message", handle), patch.object(
            plugin, "send_info_message", info
        ), patch.object(
            plugin.util, "isAdmin", AsyncMock(return_value=False)
        ), patch.object(
            plugin.llm_db, "is_awaiting_key", return_value=False
        ), patch.object(
            plugin, "pending_input_flow", return_value=None
        ), patch.object(
            plugin, "_is_rich_without_plain_text", return_value=False
        ):
            asyncio.run(plugin.chat_handler(event))
            self.assertEqual((running, slots.running(USER)), ([1], 0))
            slots.enter(USER)
            asyncio.run(plugin.chat_handler(event))
        self.assertEqual(running, [1])
        self.assertIs(info.await_args.args[1], plugin.CHAT_SLOTS_TAKEN)


class ExportTests(unittest.TestCase):
    def test_an_export_holds_a_slot_and_has_the_text_limit(self):
        slots = plugin.request_limits.UserSlots(1)
        seen = []

        async def export(event):
            seen.append((slots.running(USER), plugin._TEXT_LIMIT.get()))

        event = SimpleNamespace(sender_id=USER)
        info = AsyncMock()
        with patch.object(plugin, "CHAT_SLOTS", slots), patch.object(
            plugin, "_export_history", export
        ), patch.object(plugin, "send_info_message", info):
            for admin in (False, True):
                with patch.object(
                    plugin.util, "isAdmin", AsyncMock(return_value=admin)
                ):
                    asyncio.run(plugin.as_file_handler(event))
            slots.enter(USER)
            with patch.object(plugin.util, "isAdmin", AsyncMock(return_value=False)):
                asyncio.run(plugin.as_file_handler(event))
        self.assertEqual(seen, [(1, plugin.HISTORY_MAX_CHARACTERS), (0, None)])
        info.assert_awaited_once()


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
