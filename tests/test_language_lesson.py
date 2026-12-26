import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from telethon import errors

from test_llm_chat_guest import plugin
from uniborg import prompts, tg_format, util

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


TABLE = """**Ich gehe.**

| Ich | gehe |
| :-: | :-: |
| ɪç | ˈɡeːə |
| I | go |

I'm going."""
READABLE = """**Ich gehe.**

Ich · gehe
ɪç · ˈɡeːə
I · go

I'm going."""


def _message(text, role="user"):
    return SimpleNamespace(text=text, _role=role)


@pytest.mark.parametrize(
    "messages, expected",
    [
        ([_message(".de Hallo")], True),
        ([_message(".s .f .de Hallo")], True),
        ([_message(".de"), _message("Gut!", "assistant"), _message("Danke")], True),
        ([_message("Hallo"), _message(None)], False),
        ([_message(".def Haus")], False),
        ([_message("Schreib .de davor")], False),
        ([_message(".de Hallo", "assistant")], False),
    ],
)
def test_a_lesson_is_a_shortcut_anywhere_in_the_context(messages, expected):
    assert asyncio.run(plugin._has_lesson(messages)) is expected


def _system_prompt(*, lesson_p, user_prompt=None):
    event = SimpleNamespace(sender_id=1, chat_id=2, is_private=True)
    prefs = plugin.UserPrefs(system_prompt=user_prompt)
    with (
        patch.object(plugin.chat_manager, "get_system_prompt", return_value=None),
        patch.object(plugin.user_manager, "get_prefs", return_value=prefs),
        patch.object(plugin.prompts, "legacy", return_value="THE BIDI RULES"),
    ):
        return plugin.get_system_prompt_info(event, lesson_p=lesson_p).effective_prompt


def test_the_default_prompt_and_its_language_rule_stay_out_of_lessons():
    rule = "Match the language of the user's last message"
    assert rule in _system_prompt(lesson_p=False)
    lesson = _system_prompt(lesson_p=True)
    assert rule not in lesson
    assert prompts.read("chat/default") not in lesson
    assert "THE BIDI RULES" in lesson
    assert prompts.read("chat/metadata") in lesson
    assert prompts.read("chat/rich-markdown") in lesson
    assert prompts.read("chat/telegram-markdown") not in lesson


def test_a_users_own_system_prompt_stays_in_lessons():
    assert _system_prompt(lesson_p=True, user_prompt="MINE").startswith("MINE")


def test_a_table_becomes_lines_at_every_stage_of_writing_it():
    assert tg_format.classic_markdown(TABLE) == READABLE
    assert tg_format.classic_markdown(READABLE) == READABLE
    for end in range(len(TABLE)):
        assert "|" not in tg_format.classic_markdown(TABLE[:end])


def test_the_classic_form_keeps_code_and_escaped_pipes():
    code = "```\n| a | b |\n# no heading\n```"
    assert tg_format.classic_markdown(code) == code
    assert tg_format.classic_markdown(r"| a \| b | c |") == "a | b · c"
    assert tg_format.classic_markdown("## The **dative** case") == (
        "**The dative case**"
    )


@pytest.mark.parametrize(
    "text, classic",
    [
        ("*Haus* [haʊ̯s] and *das Kind*.", "__Haus__ [haʊ̯s] and __das Kind__."),
        ("- *der* or **die**", "- __der__ or **die**"),
        ("* one\n* two", "* one\n* two"),
        ("2 * 3 * 4 and a*b*c", "2 * 3 * 4 and a*b*c"),
        ("`*raw*` *Haus", "`*raw*` *Haus"),
    ],
)
def test_the_classic_form_shows_italics(text, classic):
    assert tg_format.classic_markdown(text) == classic
    assert tg_format.classic_markdown(classic) == classic


class _Response:
    def __init__(self):
        self.id, self.chat_id, self.text = id(self), 2, ""
        self.reply_to_msg_id = None
        self.shown, self.children = [], []
        self.delete = AsyncMock()

    async def edit(self, text, **kwargs):
        self.shown.append(text)
        return self

    async def reply(self, text, **kwargs):
        child = _Response()
        self.children.append(child)
        return child


def _deliver(response, text, *, edit_error=None, send_error=None):
    event = SimpleNamespace(id=9)
    with (
        patch.object(
            plugin.tg_raw, "edit_rich_markdown", AsyncMock(side_effect=edit_error)
        ) as edit,
        patch.object(
            plugin.tg_raw, "send_rich_markdown", AsyncMock(side_effect=send_error)
        ) as send,
        patch.object(plugin, "_thread_topic_id", return_value=4),
        patch.object(
            plugin, "logger", SimpleNamespace(warning=lambda *a: None), create=True
        ),
    ):
        return asyncio.run(plugin._deliver_lesson(event, response, text)), edit, send


REFUSED = errors.BadRequestError(request=None, message="RICH_MESSAGE_INVALID")


def test_the_finished_answer_is_rich_and_the_streamed_one_readable():
    response = _Response()
    util.convert_edits(response, tg_format.classic_markdown)
    asyncio.run(util.edit_message(response, TABLE, parse_mode="md"))
    assert response.shown == [READABLE]
    delivered, edit, send = _deliver(response, TABLE)
    assert delivered
    assert edit.await_args.args[1:] == (response, TABLE)
    send.assert_not_awaited()


def test_a_long_streamed_answer_leaves_no_second_message():
    response = _Response()
    asyncio.run(util.edit_message(response, "Wort " * 1500, parse_mode="md"))
    assert response.children
    delivered, _, _ = _deliver(response, TABLE)
    assert delivered
    for child in response.children:
        child.delete.assert_awaited_once_with()
    response.delete.assert_not_awaited()


def test_a_refused_rich_lesson_goes_classic():
    response = _Response()
    delivered, _, send = _deliver(
        response, TABLE, edit_error=REFUSED, send_error=REFUSED
    )
    assert not delivered
    send.assert_awaited_once()
    response.delete.assert_not_awaited()


def test_a_lesson_too_long_for_a_rich_message_goes_classic():
    text = "ä" * plugin.GUEST_RICH_LIMIT_BYTES
    delivered, edit, _ = _deliver(_Response(), text)
    assert not delivered
    edit.assert_not_awaited()


def test_a_draft_is_sent_readable_before_it_turns_rich():
    sent = SimpleNamespace(id=77)

    class Draft(plugin.draft_stream.DraftAnswerMessage):
        def __init__(self):
            self.id, self.chat_id, self.message = 1234567, 2, None
            self.reply_to_msg_id, self.text = None, ""
            self.shown = []

        async def edit(self, text, **kwargs):
            self.shown.append(text)
            self.message = sent
            return self

    draft = Draft()
    util.convert_edits(draft, tg_format.classic_markdown)
    delivered, edit, _ = _deliver(draft, TABLE)
    assert delivered
    assert draft.shown == [READABLE]
    assert edit.await_args.args[1:] == (sent, TABLE)
