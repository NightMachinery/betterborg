import asyncio
import datetime
import json
import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from telethon import types
from telethon._updates import EntityCache

from test_llm_chat_guest import plugin
from uniborg import lesson_notes, llm_chat_config
from uniborg.lesson_notes import Mistake, Notes, Question, Word

STAIRS = Word(kind="vocab", text="die Treppe", gloss="stairs", asked="meaning")
GENDER = Mistake(
    category="gender",
    said="der Treppe",
    corrected="die Treppe",
    item="die Treppe",
    kind="vocab",
    gloss="stairs",
)


LEARNER = 7
#: What a learner wrote who made the mistakes of these tests themselves.
OWN = Question(text="Ich sehe der Treppe. Was heißt Treppe?")


def _mistake(**fields):
    return GENDER.model_copy(update=fields)


def _config(user=None):
    return llm_chat_config.LLMChatConfig((), (), lesson_notes_user=user)


def _note(tmp_path, generate, **kwargs):
    fields = dict(
        note_id="12345-678",
        language="German",
        language_code="de",
        question=OWN,
        answer="*Treppe* means stairs.",
        generate=generate,
    )
    writer = lesson_notes.writer_for(
        LEARNER, config=_config(LEARNER), folder=tmp_path / "notes"
    )
    return asyncio.run(writer.note(**(fields | kwargs)))


def _record(*mistakes, words=(), question=None):
    """The line for MISTAKES, which the learner wrote unless QUESTION says more."""
    question = question or Question(text=" ".join(m.said for m in mistakes))
    notes = Notes(words=list(words), mistakes=list(mistakes))
    return lesson_notes.record(notes, note_id="1-2", question=question)


def test_a_note_is_one_private_line_in_the_games_format(tmp_path):
    generate = AsyncMock(return_value=Notes(words=[STAIRS], mistakes=[GENDER]))
    _note(tmp_path, generate)
    _note(tmp_path, generate, note_id="12345-680")

    file = tmp_path / "notes" / "de.jsonl"
    first, second = file.read_text(encoding="utf-8").splitlines()
    assert json.loads(first) == {
        "id": "12345-678",
        "words": [
            {
                "kind": "vocab",
                "text": "die Treppe",
                "gloss": "stairs",
                "asked": "meaning",
            }
        ],
        "mistakes": [
            {
                "category": "gender",
                "said": "der Treppe",
                "corrected": "die Treppe",
                "item": "die Treppe",
                "kind": "vocab",
                "gloss": "stairs",
            }
        ],
    }
    assert json.loads(second)["id"] == "12345-680"
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert stat.S_IMODE(file.parent.stat().st_mode) == 0o700


def test_nothing_to_note_writes_nothing(tmp_path):
    assert _note(tmp_path, AsyncMock(return_value=Notes())) is None
    assert not (tmp_path / "notes").exists()


def test_a_failure_is_dropped_and_its_log_holds_no_lesson_text(tmp_path, caplog):
    generate = AsyncMock(side_effect=RuntimeError("Was heißt Treppe?"))
    assert _note(tmp_path, generate) is None
    assert generate.await_count == 1
    assert "RuntimeError" in caplog.text and "Treppe" not in caplog.text


def test_the_limits_of_a_line():
    words = [STAIRS] + [
        Word(kind="vocab", text=f"das Wort {n}", gloss="g" * 200) for n in range(20)
    ]
    words.insert(1, Word(kind="phrase", text="x" * 61, gloss="too long"))
    words.insert(1, Word(kind="vocab", text="**die Treppe**", gloss="again"))
    mistakes = [GENDER.model_copy(update={"gloss": "g" * 300})] * 9
    line = _record(*mistakes, words=words)

    assert len(line["words"]) == 8 and len(line["mistakes"]) == 5
    assert [word["text"] for word in line["words"][:2]] == ["die Treppe", "das Wort 0"]
    assert "asked" not in line["words"][1]
    assert len(line["words"][1]["gloss"]) == 60
    assert len(line["mistakes"][0]["gloss"]) == 60


def test_capitals_and_punctuation_are_no_mistakes():
    slip = GENDER.model_copy(update={"said": "die treppe", "corrected": "Die Treppe."})
    assert _record(slip) is None


@pytest.mark.parametrize(
    "said, corrected, noted",
    [
        ("Morgne", "Morgen", False),
        ("sehr schon", "sehr schön", False),
        ("schoen", "schön", False),
        ("Strasse", "Straße", False),
        ("Breife", "Briefe", True),
        ("bischen", "bisschen", True),
    ],
)
def test_slips_of_the_fingers_are_no_spelling_mistakes(said, corrected, noted):
    mistake = _mistake(category="spelling", said=said, corrected=corrected)
    assert bool(_record(mistake)) == noted


def test_a_plural_that_only_adds_an_umlaut_stays_a_mistake():
    mistake = _mistake(category="plural", said="zwei Apfel", corrected="zwei Äpfel")
    assert _record(mistake)


def test_a_word_in_another_language_is_asked_for_and_no_mistake():
    word = Word(kind="vocab", text="die Wäsche", gloss="laundry", asked="word")
    mistake = Mistake(
        category="word choice",
        said="laundry",
        corrected="Wäsche",
        item="die Wäsche",
        kind="vocab",
        gloss="laundry",
    )
    line = _record(mistake, GENDER, words=[word])
    assert [entry["said"] for entry in line["mistakes"]] == ["der Treppe"]


def test_the_prompt_holds_both_texts_as_they_are():
    text = lesson_notes.prompt(
        language="German", question=Question(text="a {answer}"), answer="b\\1"
    )
    assert "<message>\na {answer}\n</message>" in text
    assert "<answer>\nb\\1\n</answer>" in text
    assert "{language}" not in text


@pytest.mark.parametrize("code", ["", "../x", "DE", "d"])
def test_a_file_name_is_a_language_code(code):
    with pytest.raises(ValueError):
        lesson_notes.path(code)


def test_only_the_configured_account_gets_a_writer():
    assert lesson_notes.writer_for(7, config=_config()) is None
    assert lesson_notes.writer_for(None, config=_config()) is None
    assert lesson_notes.writer_for(8, config=_config(7)) is None
    assert lesson_notes.writer_for(7, config=_config(7)) is not None
    assert llm_chat_config.DENY_ALL_CONFIG.lesson_notes_user is None


def test_no_writer_can_be_made_for_another_account():
    for user_id in (8, None):
        with pytest.raises(PermissionError):
            lesson_notes.Writer(user_id, config=_config(7))


@pytest.mark.parametrize(
    "question, noted",
    [
        (Question(text="Ich sehe der Treppe"), True),
        (Question(text="Ich sehe **der** Treppe!"), True),
        (Question(text="Was heißt Treppe?", others_p=True), False),
        (Question(), False),
        (Question(spoken_p=True), True),
        (Question(spoken_p=True, others_p=True), False),
        (Question(file_p=True), False),
    ],
)
def test_a_mistake_counts_only_in_the_learners_own_words(question, noted):
    line = _record(GENDER, words=[STAIRS], question=question)
    assert bool(line["mistakes"]) == noted
    assert line["words"]


@pytest.mark.parametrize(
    "fields, noted",
    [
        (dict(item="mit + Dativ", kind="grammar", gloss="mit takes the dative"), True),
        (dict(item=" "), False),
        (dict(item="x" * 61), False),
        (dict(gloss=""), False),
    ],
)
def test_a_mistake_names_what_to_practise(fields, noted):
    line = _record(_mistake(**fields))
    assert bool(line) == noted
    if noted:
        (mistake,) = line["mistakes"]
        assert {name: mistake[name] for name in fields} == fields


def test_an_umlaut_the_model_adds_keeps_the_mistake():
    mistake = _mistake(category="case", said="für der Bär", corrected="für den Bären")
    assert _record(mistake, question=Question(text="fuer der bar"))


@pytest.mark.parametrize("value", ['"7"', "[7]", "true"])
def test_a_wrong_setting_notes_nobody_and_keeps_the_rest(value):
    config = llm_chat_config.parse_config(
        "{codex_allowed_users: [5], codex_imagegen_allowed_users: [], "
        f"lesson_notes_user: {value}}}"
    )
    assert config.lesson_notes_user is None
    assert config.codex_allowed_users == (5,)


def test_the_setting_is_read():
    text = llm_chat_config.DEFAULT_CONFIG_TEXT
    assert llm_chat_config.parse_config(text).lesson_notes_user is None
    text = text.replace("// lesson_notes_user", "lesson_notes_user")
    assert llm_chat_config.parse_config(text).lesson_notes_user == 123456789


def _message(text="", *, sender=LEARNER, id=9, **fields):
    """A message in the learner's private chat with the bot."""
    message = types.Message(
        id=id,
        peer_id=types.PeerUser(LEARNER),
        from_id=types.PeerUser(sender),
        date=datetime.datetime.now(datetime.timezone.utc),
        message=text,
        **fields,
    )
    client = SimpleNamespace(
        _self_id=1, _mb_entity_cache=EntityCache(), parse_mode=None
    )
    message._finish_init(client, {}, None)
    return message


def _event(text="", *, reply_to=None, **fields):
    """A question in the private chat, in reply to the message REPLY_TO."""
    if reply_to is not None:
        fields["reply_to"] = types.MessageReplyHeader(reply_to_msg_id=5)
    message = _message(text, **fields)
    client = SimpleNamespace(get_messages=AsyncMock(return_value=reply_to))
    return SimpleNamespace(
        text=text, sender_id=LEARNER, chat_id=70, id=9, message=message, client=client
    )


def _document(*attributes):
    return types.MessageMediaDocument(
        document=types.Document(
            id=1,
            access_hash=1,
            file_reference=b"",
            date=None,
            mime_type="audio/ogg",
            size=1,
            dc_id=2,
            attributes=list(attributes),
        )
    )


VOICE = _document(types.DocumentAttributeAudio(duration=1, voice=True))
FORWARDED = types.MessageFwdHeader(date=None, from_name="Somebody")


def _question(event):
    with patch.object(plugin, "BOT_ID", 1):
        return asyncio.run(plugin._lesson_question(event))


async def _schedule(event, *, answer="Eine Antwort.", user=LEARNER):
    with (
        patch.object(
            lesson_notes.llm_chat_config, "load_config", return_value=_config(user)
        ),
        patch.object(plugin, "_title_settings", return_value={"choice": "expensive"}),
        patch.object(plugin, "BOT_ID", 1),
        patch.object(plugin.lesson_notes.Writer, "note", new=AsyncMock()) as note,
    ):
        plugin._schedule_lesson_notes(
            event, note_id="70-9", answer=answer, codex_p=True
        )
        await asyncio.gather(*plugin._lesson_note_tasks)
    return note


def test_the_bot_notes_the_learners_message_without_the_shortcut():
    note = asyncio.run(_schedule(_event(".de Was heißt Treppe?")))
    sent = note.await_args.kwargs
    assert sent["note_id"] == "70-9"
    assert sent["question"] == Question(text="Was heißt Treppe?")
    assert (sent["language"], sent["language_code"]) == ("German", "de")


def test_the_cheapest_model_notes_whatever_writes_the_titles():
    note = asyncio.run(_schedule(_event("Hallo")))
    with patch.object(plugin.title_util, "generate_title", new=AsyncMock()) as title:
        asyncio.run(note.await_args.kwargs["generate"]("prompt"))
    assert title.await_args.kwargs["choice"] == plugin.title_util.AUTO_TITLE_MODEL


def test_no_notes_for_others_or_for_the_bots_own_messages():
    event = _event(".de Hallo")
    assert not asyncio.run(_schedule(event, user=8)).called
    assert not asyncio.run(_schedule(event, user=None)).called
    error = f"{plugin.BOT_META_INFO_PREFIX}No key."
    assert not asyncio.run(_schedule(event, answer=error)).called
    assert not asyncio.run(_schedule(event, answer=" ")).called


@pytest.mark.parametrize(
    "event, part",
    [
        (_event(media=VOICE), "voice message"),
        (_event(media=_document()), "file or picture"),
        (_event(".de"), "Nothing"),
    ],
)
def test_a_message_without_text_is_described(event, part):
    assert part in _question(event).described()


def test_a_reply_to_ones_own_message_is_about_both():
    event = _event(".de Richtig?", reply_to=_message("Ich sehe der Treppe", id=5))
    assert _question(event) == Question(text="Ich sehe der Treppe\nRichtig?")


def test_a_reply_to_the_teacher_is_only_the_learners_text():
    event = _event("Die Treppe", reply_to=_message("Was ist das?", id=5, sender=1))
    assert _question(event) == Question(text="Die Treppe")


@pytest.mark.parametrize(
    "fields", [dict(fwd_from=FORWARDED), dict(via_bot_id=3), dict(sender=8)]
)
def test_a_reply_to_somebody_elses_text_leaves_it_out(fields):
    event = _event(
        ".de Was heißt Treppe?",
        reply_to=_message("Ich sehe der Treppe", id=5, **fields),
    )
    question = _question(event)
    assert question == Question(text="Was heißt Treppe?", others_p=True)
    assert "SOMEBODY ELSE" in question.described()


def test_a_reply_target_that_cannot_be_loaded_is_not_taken_for_ones_own():
    event = _event(".de", reply_to=_message("Ich sehe der Treppe", id=5))
    event.client.get_messages.side_effect = ConnectionError()
    with patch.object(plugin, "logger", create=True):
        assert _question(event) == Question(others_p=True)
