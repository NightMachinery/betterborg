"""What reaches a log has no key and no login: checked on the printed text."""

import asyncio
import logging
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from uniborg import llm_util, redaction

GEMINI = "AI" + "za" + "SyntheticSyntheticSyntheticSynthetic"
SHAPES = {
    "a Gemini key": GEMINI,
    "a new Google key": "AQ." + "synthetic" * 4,
    "an OpenAI key": "sk-proj-" + "synthetic" * 3,
    "a Groq key": "gsk_" + "synthetic" * 3,
    "a bot token": "123456789:" + "S" * 35,
    "a JWT": "eyJ" + "synthetic" * 2 + ".synthetic.synthetic",
}


@pytest.mark.parametrize("secret", SHAPES.values(), ids=SHAPES)
def test_a_key_is_known_by_its_shape(secret):
    text = redaction.redact_secrets(f"refused {secret}, sorry")
    assert text == "refused [redacted], sorry"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("via http://user:pa-ss@10.0.0.1:20 now", "via http://10.0.0.1:20 now"),
        ("socks5h://only-user@host", "socks5h://host"),
        ("redis://:pass@w@host/0", "redis://host/0"),
        (
            "GET https://host/v1?key=abc&alt=sse",
            "GET https://host/v1?key=[redacted]&alt=sse",
        ),
        ("Authorization: Bearer abcdefgh.ijk", "Authorization: Bearer [redacted]"),
        ("{'x-goog-api-key': 'synthetic'}", "{'x-goog-api-key': '[redacted]'}"),
        ('"access_token": "synthetic"', '"access_token": "[redacted]"'),
    ],
)
def test_logins_and_fields(text, expected):
    assert redaction.redact_secrets(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "see https://ai.google.dev/gemini-api/docs/files and mail me@example.org",
        "https://t.me/name/5?thread=7",
        "API key not valid. Please pass a valid API key.",
        "task-force risk-averse-people at 12:30, id 1234567890",
        'File "/srv/uniborg/util.py", line 12, in run',
    ],
)
def test_other_text_stays(text):
    assert redaction.redact_secrets(text) == text


def _error():
    try:
        try:
            raise OSError("proxy http://user:proxy-login@127.0.0.1:2080 refused")
        except OSError as cause:
            raise RuntimeError(f"key={GEMINI} own-synthetic-key") from cause
    except RuntimeError as error:
        return error


def _assert_clean(text):
    assert "Traceback" in text and "OSError: proxy http://127.0.0.1:2080" in text
    for secret in (GEMINI, "proxy-login", "own-synthetic-key"):
        assert secret not in text


@pytest.mark.parametrize("handling", [True, False])
def test_the_error_handler_prints_no_secret(capsys, handling):
    event = SimpleNamespace(is_private=True, message=None)
    error = _error()

    async def handle():
        await llm_util.handle_llm_error(
            event=event, exception=error, secrets=("own-synthetic-key",)
        )

    async def main():
        if not handling:
            return await handle()
        try:
            raise error
        except RuntimeError:
            await handle()

    with patch.object(
        llm_util.util, "isAdmin", AsyncMock(return_value=False)
    ), patch.object(llm_util.util, "discreet_send", AsyncMock()):
        asyncio.run(main())
    printed = capsys.readouterr()
    _assert_clean(printed.out + printed.err)


def test_a_message_that_cannot_be_sent_prints_no_secret(capsys):
    event = SimpleNamespace(is_private=True, message=None)
    with patch.object(llm_util.util, "discreet_send", AsyncMock(side_effect=_error())):
        asyncio.run(
            llm_util.handle_llm_error(
                event=event,
                exception=llm_util.TelegramUserReplyException("for the user"),
                secrets=("own-synthetic-key",),
            )
        )
    printed = capsys.readouterr()
    _assert_clean(printed.out + printed.err)


def test_the_logging_of_a_bot_is_redacted(capsys):
    logger = logging.getLogger("synthetic-redaction")
    logger.propagate = False
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s:%(message)s"))
    logger.addHandler(handler)
    redaction.redact_logs(logger)
    redaction.redact_logs(logger)
    logger.error("failed with %s", GEMINI, exc_info=_error())
    text = capsys.readouterr().err
    assert text.startswith("ERROR:failed with [redacted]\n")
    assert GEMINI not in text and "proxy-login" not in text
