import asyncio
import json
import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from test_llm_chat_guest import plugin
from uniborg import lesson_notes, llm_chat_config
from uniborg.lesson_notes import Mistake, Notes, Word

STAIRS = Word(kind="vocab", text="die Treppe", gloss="stairs", asked="meaning")
GENDER = Mistake(
    category="gender",
    said="der Treppe",
    corrected="die Treppe",
    why="Treppe is feminine",
    item="die Treppe",
)


def _config(user=None):
    return llm_chat_config.LLMChatConfig((), (), lesson_notes_user=user)


def _note(tmp_path, generate, **kwargs):
    fields = dict(
        note_id="12345-678",
        language="German",
        language_code="de",
        message="Was heißt Treppe?",
        answer="*Treppe* means stairs.",
        generate=generate,
        folder=tmp_path / "notes",
    )
    return asyncio.run(lesson_notes.note(**(fields | kwargs)))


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
                "why": "Treppe is feminine",
                "item": "die Treppe",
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
    mistakes = [GENDER.model_copy(update={"why": "w" * 300})] * 9
    line = lesson_notes.record(Notes(words=words, mistakes=mistakes), note_id="1-2")

    assert len(line["words"]) == 8 and len(line["mistakes"]) == 5
    assert [word["text"] for word in line["words"][:2]] == ["die Treppe", "das Wort 0"]
    assert "asked" not in line["words"][1]
    assert len(line["words"][1]["gloss"]) == 80
    assert len(line["mistakes"][0]["why"]) == 120


def test_capitals_and_punctuation_are_no_mistakes():
    slip = GENDER.model_copy(update={"said": "die treppe", "corrected": "Die Treppe."})
    assert lesson_notes.record(Notes(mistakes=[slip]), note_id="1-2") is None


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
    mistake = Mistake(category="spelling", said=said, corrected=corrected, why="rule")
    line = lesson_notes.record(Notes(mistakes=[mistake]), note_id="1-2")
    assert bool(line) == noted


def test_a_plural_that_only_adds_an_umlaut_stays_a_mistake():
    mistake = Mistake(
        category="plural", said="zwei Apfel", corrected="zwei Äpfel", why="rule"
    )
    assert lesson_notes.record(Notes(mistakes=[mistake]), note_id="1-2")


def test_a_word_in_another_language_is_asked_for_and_no_mistake():
    word = Word(kind="vocab", text="die Wäsche", gloss="laundry", asked="word")
    mistake = Mistake(
        category="word choice",
        said="laundry",
        corrected="Wäsche",
        why="The German word is Wäsche",
        item="die Wäsche",
    )
    line = lesson_notes.record(
        Notes(words=[word], mistakes=[mistake, GENDER]), note_id="1-2"
    )
    assert [entry["said"] for entry in line["mistakes"]] == ["der Treppe"]


def test_the_prompt_holds_both_texts_as_they_are():
    text = lesson_notes.prompt(language="German", message="a {answer}", answer="b\\1")
    assert "<message>\na {answer}\n</message>" in text
    assert "<answer>\nb\\1\n</answer>" in text
    assert "{language}" not in text


@pytest.mark.parametrize("code", ["", "../x", "DE", "d"])
def test_a_file_name_is_a_language_code(code):
    with pytest.raises(ValueError):
        lesson_notes.path(code)


def test_only_the_configured_account_is_noted():
    assert not lesson_notes.wanted_p(7, config=_config())
    assert not lesson_notes.wanted_p(None, config=_config())
    assert not lesson_notes.wanted_p(8, config=_config(7))
    assert lesson_notes.wanted_p(7, config=_config(7))
    assert llm_chat_config.DENY_ALL_CONFIG.lesson_notes_user is None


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


def _event(text, **fields):
    return SimpleNamespace(
        **(dict(text=text, sender_id=7, chat_id=70, id=9, voice=None) | fields)
    )


async def _schedule(event, *, answer="Eine Antwort.", user=7):
    with (
        patch.object(
            lesson_notes.llm_chat_config, "load_config", return_value=_config(user)
        ),
        patch.object(plugin, "_title_settings", return_value={"choice": "expensive"}),
        patch.object(plugin.lesson_notes, "note", new=AsyncMock()) as note,
    ):
        plugin._schedule_lesson_notes(event, answer=answer, codex_p=True)
        await asyncio.sleep(0)
    return note


def test_the_bot_notes_the_learners_message_without_the_shortcut():
    note = asyncio.run(_schedule(_event(".de Was heißt Treppe?")))
    sent = note.await_args.kwargs
    assert sent["note_id"] == "70-9"
    assert sent["message"] == "Was heißt Treppe?"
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


@pytest.mark.parametrize(
    "event, part",
    [
        (_event("", voice=object()), "voice message"),
        (_event("", file=object()), "file or picture"),
        (_event(".de"), "Nothing"),
    ],
)
def test_a_message_without_text_is_described(event, part):
    assert part in plugin._lesson_question(event)
