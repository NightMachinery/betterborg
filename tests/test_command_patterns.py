"""The patterns of the public bots' commands: what they match, and that no text
of a message's length keeps one busy."""

import ast
import json
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

from uniborg import guest_util, llm_db, stt_providers, tg_format
from uniborg.command_pattern import LINE_ARGUMENT, line_argument

ROOT = Path(__file__).resolve().parents[1]
LENGTH = 4096
SOURCES = [
    "llm_chat_plugins/llm_chat.py",
    "stt_plugins/stt.py",
    "tts_plugins/tts_bot.py",
    "uniborg/antigravity_telegram.py",
]
#: The names that the patterns in SOURCES use.
NAMES = {
    "LINE_ARGUMENT": LINE_ARGUMENT,
    "line_argument": line_argument,
    "llm_db": llm_db,
    "bot_username_suffix_re": "(?:@some_bot)?",
    "suffix": "(?:@some_bot)?",
    "usernames": ["some_bot"],
}


def _patterns(source):
    for node in ast.walk(ast.parse((ROOT / source).read_text())):
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", "") in ("NewMessage", "UserMessage")
        ):
            for keyword in node.keywords:
                if keyword.arg == "pattern":
                    yield eval(ast.unparse(keyword.value), dict(NAMES))


def _slow_texts(pattern):
    """Texts that start like the command and end so that it does not match."""
    names = re.findall(r"/\w+", re.sub(r"\(\?:?(\w+)\|\w+\)", r"\1", pattern))
    for start in ["", *names, *(name + "@some_bot" for name in names)]:
        for run in (" ", "\n", " \n", "a ", "a", ",", "1"):
            for middle in ("", " a"):
                body = (start + middle + run * LENGTH)[: LENGTH - 4]
                yield body + "\nx\nx"
                yield body + "\0"


#: Reads [[pattern, texts], ...] and prints the patterns that need too long.
TIMER = """
import json, re, sys, time
for pattern, texts in json.load(sys.stdin):
    compiled = re.compile(pattern)
    for text in texts:
        start = time.perf_counter()
        compiled.match(text)
        if time.perf_counter() - start > 0.2:
            print(pattern, repr(text[:40]))
            break
"""


@pytest.mark.parametrize("source", SOURCES)
def test_no_text_keeps_a_command_pattern_busy(source):
    patterns = sorted(set(_patterns(source)))
    assert patterns
    cases = [[pattern, list(_slow_texts(pattern))] for pattern in patterns]
    #: A process of its own, as a slow pattern cannot be stopped.
    result = subprocess.run(
        [sys.executable, "-c", TIMER],
        input=json.dumps(cases),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (result.returncode, result.stdout) == (0, ""), result.stderr


@pytest.mark.parametrize(
    "text",
    [
        "/x",
        "/x ",
        "/x\n",
        "/x one",
        "/x  one two ",
        "/x one\n",
        "/x\none  \n \n",
        "/x \n one",
        "/x one\ntwo",
        "/xone",
        "/x one \x0b",
    ],
)
@pytest.mark.parametrize("end", [r"\s*$", "$"])
def test_a_line_argument_is_what_the_plain_pattern_matches(text, end):
    plain = re.match(rf"^/x(?:\s+(.*))?{end}", text)
    quick = re.match(rf"^/x{LINE_ARGUMENT}{end}", text)
    named = re.match(rf"^/x{line_argument('args')}{end}", text)
    if plain is None:
        assert quick is None and named is None
    else:
        assert quick.groups() == plain.groups()
        assert named["args"] == plain[1]


@pytest.mark.parametrize(
    "text, rest",
    [
        ("hello @some_bot", "hello"),
        ("hello , \n@some_bot  \n", "hello"),
        ("a, b,@some_bot", "a, b"),
        ("@some_bot hi", "hi"),
        ("hi @some_bot there", "hi @some_bot there"),
        (" " * LENGTH + "x@some_bot", " " * LENGTH + "x@some_bot"),
    ],
)
def test_a_mention_at_either_end_is_removed(text, rest):
    message = SimpleNamespace(message=text, entities=None, _text=None)
    guest_util.strip_mention(message, username="some_bot")
    assert message.message == rest


@pytest.mark.parametrize(
    "text, inner",
    [
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ("```\n{}\n```", "{}"),
        ("```", "```"),
        ("{} ```", "{} ```"),
        ("```json" + " " * LENGTH + "x", "```json" + " " * LENGTH + "x"),
    ],
)
def test_a_code_fence_around_a_reply_is_removed(text, inner):
    assert stt_providers.without_code_fence(text) == inner


def test_the_pipes_of_a_cell_keep_their_backslashes():
    assert tg_format._CELL_PIPE_RE.sub(r"<\1>", r"a|b\|c\\|") == r"a<>b<\>c<\\>"
