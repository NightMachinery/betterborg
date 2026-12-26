import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from test_llm_chat_guest import plugin
from uniborg import prompts

PROMPT = prompts.read("magic/language-lesson").replace("{language}", "German")


def _user_texts(tmp_path, *texts):
    """What the model reads for user messages TEXTS, with an answer after each."""
    turns = []
    for text in texts:
        for role, content in (("user", text), ("assistant", "Gut!")):
            turns.append(
                SimpleNamespace(
                    id=len(turns) + 1,
                    text=content,
                    _role=role,
                    media=None,
                    forward=None,
                    reply_to_msg_id=None,
                    reactions=None,
                )
            )
    event = SimpleNamespace(text=texts[-1], sender_id=22, is_private=True)
    prefs = SimpleNamespace(metadata_mode="only_forwarded")
    with patch.object(plugin.user_manager, "get_prefs", return_value=prefs):
        history, _ = asyncio.run(
            plugin._process_turns_to_history(
                event,
                turns,
                tmp_path,
                {},
                "",
                "",
                is_private=True,
                include_system_prompt_p=False,
            )
        )
    return [
        plugin._format_message_content(turn["content"]).strip()
        for turn in history
        if turn["role"] == "user"
    ]


def test_the_prompt_names_the_language():
    assert "{" not in PROMPT
    assert "Be my German teacher" in PROMPT


@pytest.mark.parametrize(
    "text, message",
    [
        (".de", ""),
        (".de Ich gehe", "Ich gehe"),
        (".De Ich gehe", "Ich gehe"),
        (".de\nIch gehe\nnach Hause", "Ich gehe\nnach Hause"),
        (".f .de Ich gehe", "Ich gehe"),
    ],
)
def test_the_shortcut_expands_before_the_message(tmp_path, text, message):
    assert _user_texts(tmp_path, text) == [(PROMPT + message).strip()]


def test_every_typed_shortcut_expands_and_other_messages_do_not(tmp_path):
    assert _user_texts(tmp_path, ".de Hallo", "Wie geht's?", ".de Danke") == [
        PROMPT + "Hallo",
        "Wie geht's?",
        PROMPT + "Danke",
    ]


@pytest.mark.parametrize(
    "text", [".def Haus", ".d Haus", ".delete Haus", "Was heißt .de hier?"]
)
def test_similar_text_starts_no_lesson(tmp_path, text):
    assert "German teacher" not in _user_texts(tmp_path, text)[0]


def test_a_model_shortcut_comes_first():
    result = plugin._detect_and_process_message_prefix(".f .de Hallo")
    assert (result.model, result.processed_text) == (plugin.GEMINI_HELIUM, ".de Hallo")
    result = plugin._detect_and_process_message_prefix(".de Hallo")
    assert (result.model, result.processed_text) == (None, ".de Hallo")
    assert plugin._detect_and_process_message_prefix(".d Haus").model == (
        plugin.DEEPSEEK_FLASH
    )


def test_the_magic_help_lists_the_lesson():
    with patch.object(plugin.util, "reply_in_chunks", AsyncMock()) as reply:
        asyncio.run(plugin.help_magics_handler(SimpleNamespace()))
    text = reply.await_args.args[1]
    assert "`.de` - German lesson: corrections, IPA" in text
    assert "`.de` + a sentence" in text
