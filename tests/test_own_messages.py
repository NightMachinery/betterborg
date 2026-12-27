"""A public bot does not take its own messages for a user's."""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon import events, types

from uniborg import bot_util

ROOT = Path(__file__).resolve().parents[1]


def _event(*, out, bot):
    message = types.Message(
        id=1, peer_id=types.PeerUser(5), out=out, message="/codexUsers"
    )
    event = events.NewMessage.Event(message)
    event._client = SimpleNamespace(me=SimpleNamespace(id=9, bot=bot))
    return event


@pytest.mark.parametrize(
    "out, bot, seen",
    [(True, True, False), (False, True, True), (True, False, True)],
)
def test_only_a_bots_own_message_is_left_out(out, bot, seen):
    tried = []
    builder = bot_util.UserMessage(pattern=lambda text: tried.append(text) or True)
    builder.resolved = True
    assert bool(builder.filter(_event(out=out, bot=bot))) is seen
    assert bool(tried) is seen


@pytest.mark.parametrize(
    "source",
    [
        "llm_chat_plugins/llm_chat.py",
        "stt_plugins/stt.py",
        "tts_plugins/tts_bot.py",
        "papersonegai_plugins/papersonegai.py",
    ],
)
def test_the_public_bots_register_no_plain_message_handler(source):
    calls = [
        ast.unparse(node.func)
        for node in ast.walk(ast.parse((ROOT / source).read_text()))
        if isinstance(node, ast.Call)
    ]
    assert "bot_util.UserMessage" in calls
    assert "events.NewMessage" not in calls
