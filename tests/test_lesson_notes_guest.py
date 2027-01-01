"""Lessons in guest mode are noted for the one configured account alone.

`CALLER` is that account, and `OTHER` the other person of the private chat.
"""

import asyncio
import datetime
import json
from pathlib import Path
import tempfile
from unittest.mock import AsyncMock, patch

from telethon import types

from test_llm_chat_guest import (
    BOT_ID,
    BOT_USERNAME,
    CALLER,
    NOW,
    OTHER,
    _GuestTestCase,
    _query,
    plugin,
)
from uniborg import guest_util, lesson_notes, llm_chat_config
from uniborg.lesson_notes import Mistake, Notes, Word

NOTES = Notes(
    words=[Word(kind="vocab", text="die Treppe", gloss="stairs", asked="meaning")],
    mistakes=[
        Mistake(
            category="gender",
            said="der Treppe",
            corrected="die Treppe",
            item="die Treppe",
            kind="vocab",
            gloss="stairs",
        )
    ],
)
SENTENCE = "Ich sehe der Treppe"


class GuestLessonNotesTests(_GuestTestCase):
    answer_text = "*Treppe* means stairs."

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name) / "notes"
        self.ask = AsyncMock(return_value=NOTES)
        self.config = llm_chat_config.LLMChatConfig(
            (), (), guest=self.policy, lesson_notes_user=CALLER
        )
        for target, name, value in (
            (plugin.llm_chat_config, "load_config", lambda: self.config),
            (lesson_notes, "directory", lambda: self.folder),
            (plugin.title_util, "generate_title", self.ask),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_query(self, query):
        async def run():
            await plugin.guest_chat_handler(query)
            await asyncio.gather(*plugin._lesson_note_tasks)

        asyncio.run(run())
        self.assertEqual(self.borg.forbidden, [])

    def lines(self):
        file = self.folder / "de.jsonl"
        return [json.loads(x) for x in file.read_text("utf-8").splitlines()]

    def prompt(self):
        (call,) = self.ask.await_args_list
        return call.args[0]

    def assert_nothing_noted(self):
        self.ask.assert_not_awaited()
        self.assertFalse(self.folder.exists())

    def _reply_to_answer(self, text, *, caller=CALLER, query_id=2):
        return _query(
            text,
            caller=caller,
            chat=types.PeerUser(OTHER if caller == CALLER else CALLER),
            reference_text=self.answer_text,
            reference_from=BOT_ID,
            reference_date=datetime.datetime.now(datetime.timezone.utc),
            query_id=query_id,
        )

    def test_the_configured_accounts_lesson_is_noted(self):
        self.run_query(_query(f"{BOT_USERNAME} .de {SENTENCE}"))

        (line,) = self.lines()
        self.assertEqual(len(line["words"]), 1)
        self.assertEqual(len(line["mistakes"]), 1)
        self.assertIn(f"<message>\n{SENTENCE}\n</message>", self.prompt())

    def test_the_id_is_the_stored_records_and_names_no_account(self):
        query = _query(f"{BOT_USERNAME} .de {SENTENCE}")
        self.run_query(query)

        (record,) = asyncio.run(
            plugin._guest_threads.records(plugin._guest_thread_name(query))
        )
        (line,) = self.lines()
        self.assertEqual(line["id"], f"guest-{record['id']}")
        self.assertRegex(line["id"], r"^[A-Za-z0-9._:-]{1,80}$")
        self.assertNotIn(str(CALLER), line["id"])
        self.assertNotIn(str(OTHER), line["id"])

    def test_a_later_message_of_the_lesson_is_noted(self):
        self.run_query(_query(f"{BOT_USERNAME} .de Hallo"))
        self.ask.reset_mock()
        self.run_query(self._reply_to_answer(SENTENCE))

        self.assertEqual(len(self.lines()), 2)
        self.assertIn(f"<message>\n{SENTENCE}\n</message>", self.prompt())

    def test_another_caller_in_the_same_chat_is_not_noted(self):
        self.run_query(
            _query(
                f"{BOT_USERNAME} .de {SENTENCE}",
                caller=OTHER,
                chat=types.PeerUser(CALLER),
            )
        )
        self.assertEqual(self.generate.await_count, 1)
        self.assert_nothing_noted()

    def test_another_caller_inside_the_lesson_is_not_noted(self):
        self.ask.return_value = Notes()
        self.run_query(_query(f"{BOT_USERNAME} .de Hallo"))
        self.ask.reset_mock()
        self.run_query(self._reply_to_answer(SENTENCE, caller=OTHER))

        self.assertEqual(self.generate.await_count, 2)
        history = str(self.generate.await_args.args[0].messages)
        self.assertIn(self.answer_text, history)
        self.assert_nothing_noted()

    def test_a_trigger_without_a_sender_is_not_the_peers(self):
        message = types.Message(
            id=20,
            peer_id=types.PeerUser(CALLER),
            date=NOW,
            message=f"{BOT_USERNAME} .de {SENTENCE}",
        )
        query = _query("x")
        query = guest_util.guest_query_from_update(
            type(
                "Update",
                (),
                dict(query_id=3, message=message, reference_messages=[]),
            )(),
            client=query.client.wrapped,
        )
        self.assertEqual(query.trigger.sender_id, CALLER)
        self.run_query(query)
        self.assert_nothing_noted()

    def test_nobody_is_noted_without_the_setting(self):
        self.config = llm_chat_config.LLMChatConfig((), (), guest=self.policy)
        self.run_query(_query(f"{BOT_USERNAME} .de {SENTENCE}"))
        self.assertEqual(self.generate.await_count, 1)
        self.assert_nothing_noted()

    def test_somebody_elses_sentence_gives_words_and_no_mistakes(self):
        for sender in (OTHER, None):
            with self.subTest(sender=sender):
                self.ask.reset_mock()
                self.run_query(
                    _query(
                        f"{BOT_USERNAME} .de was heißt Treppe?",
                        reference_text=SENTENCE,
                        reference_from=sender,
                    )
                )
                line = self.lines()[-1]
                self.assertEqual(len(line["words"]), 1)
                self.assertEqual(line["mistakes"], [])
                self.assertNotIn(SENTENCE, self.prompt())
                self.assertIn("SOMEBODY ELSE", self.prompt())

    def test_ones_own_forwarded_or_relayed_message_is_somebody_elses(self):
        forward = types.MessageFwdHeader(date=NOW, from_name="Somebody")
        for fields in (dict(fwd_from=forward), dict(via_bot_id=5)):
            with self.subTest(fields=list(fields)):
                self.ask.reset_mock()
                query = _query(
                    f"{BOT_USERNAME} .de",
                    reference_text=SENTENCE,
                    reference_from=CALLER,
                )
                for name, value in fields.items():
                    setattr(query.references[0], name, value)
                self.run_query(query)
                self.assertEqual(self.lines()[-1]["mistakes"], [])
                self.assertNotIn(SENTENCE, self.prompt())

    def test_ones_own_sentence_gives_its_mistakes(self):
        self.run_query(
            _query(
                f"{BOT_USERNAME} .de", reference_text=SENTENCE, reference_from=CALLER
            )
        )
        (line,) = self.lines()
        self.assertEqual(len(line["mistakes"]), 1)
        self.assertIn(f"<message>\n{SENTENCE}\n</message>", self.prompt())

    def test_ones_own_voice_message_is_called_one(self):
        query = _query(f"{BOT_USERNAME} .de", reference_text="", reference_from=CALLER)
        query.references[0].media = types.MessageMediaDocument(
            document=types.Document(
                id=1,
                access_hash=1,
                file_reference=b"",
                date=NOW,
                mime_type="audio/ogg",
                size=1,
                dc_id=2,
                attributes=[types.DocumentAttributeAudio(duration=1, voice=True)],
            )
        )
        question = asyncio.run(plugin._lesson_question(guest_util.GuestEvent(query)))
        self.assertTrue(question.spoken_p)
        self.assertFalse(question.file_p)

    def test_no_notes_without_a_lesson_or_an_answer(self):
        self.run_query(_query(f"{BOT_USERNAME} {SENTENCE}"))
        self.run_query(_query(f"{BOT_USERNAME} .imdb Die Treppe", query_id=2))
        self.answer_text = ""
        self.run_query(_query(f"{BOT_USERNAME} .de {SENTENCE}", query_id=3))
        self.answer_text = f"{plugin.BOT_META_INFO_PREFIX}No answer."
        self.run_query(_query(f"{BOT_USERNAME} .de {SENTENCE}", query_id=4))
        self.assertEqual(self.generate.await_count, 4)
        self.assert_nothing_noted()

    def test_a_media_lookup_inside_a_lesson_is_not_noted(self):
        self.ask.return_value = Notes()
        self.run_query(_query(f"{BOT_USERNAME} .de Hallo"))
        self.ask.reset_mock()
        self.run_query(self._reply_to_answer(f"{BOT_USERNAME} .imdb Die Treppe"))
        self.assertTrue(self.generate.await_args.args[0].media_lookup_p)
        self.assert_nothing_noted()

    def test_a_lesson_that_fails_is_not_noted(self):
        self.generate.side_effect = RuntimeError("no")
        with patch.object(plugin.llm_util, "handle_llm_error", new=AsyncMock()):
            self.run_query(_query(f"{BOT_USERNAME} .de {SENTENCE}"))
        self.assert_nothing_noted()
