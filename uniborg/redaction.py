"""Removes API keys and logins from text that goes to a log or into a chat.

Errors quote what failed: a request with its key, or a proxy with its login. What
prints an exception uses `print_exception` or `describe`; `redact_logs` does the same
for everything that goes through `logging`.
"""

import logging
import re
import sys
import traceback
from typing import Iterable, Optional

HIDDEN = "[redacted]"
#: The shapes of the providers' keys and of tokens, for one that `secrets` does not name.
API_KEY_RE = re.compile(
    r"\bAIza[\w-]{30,}"
    r"|\bAQ\.[\w-]{20,}"
    r"|\bya29\.[\w.-]{20,}"
    r"|\b(?:sk|gsk|xai|pplx|r8|hf)[-_][\w*-]{8,}"
    r"|\beyJ[\w-]{10,}(?:\.[\w-]+){1,4}"
    #: A Telegram bot token.
    r"|\b\d{8,10}:[\w-]{35}\b"
)
_AUTHORIZATION_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[\w.~+/=-]{8,}")
_KEY_FIELD_RE = re.compile(r"""(?ix)
    \b( (?:x-goog-|x-)?api[-_]?key | access[-_]token | refresh[-_]token
      | client[-_]secret | password )
    ( ["']? \s* [=:] \s* ["']? )
    (?! \[redacted\] ) [^\s"'&,;)}\]]{6,}""")
#: The query parameter `key` of a URL.
_URL_KEY_RE = re.compile(r"([?&]key=)[^\s\"'&]+")
_URL_LOGIN_RE = re.compile(
    r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/@\"'<>]+(?:@[^\s/@\"'<>]+)*@"
)


def redact_secrets(text: str, secrets: Iterable[Optional[str]] = ()) -> str:
    """TEXT without SECRETS, logins in URLs, and anything that looks like a key."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, HIDDEN)
    text = _URL_LOGIN_RE.sub(r"\1", text)
    text = _URL_KEY_RE.sub(rf"\1{HIDDEN}", text)
    text = API_KEY_RE.sub(HIDDEN, text)
    text = _AUTHORIZATION_RE.sub(rf"\1 {HIDDEN}", text)
    return _KEY_FIELD_RE.sub(rf"\1\2{HIDDEN}", text)


def describe(exception: BaseException, *, secrets=()) -> str:
    """The type and the text of EXCEPTION, for one line of a log."""
    return redact_secrets(f"{type(exception).__name__}: {exception}", secrets)


def exception_text(exception: Optional[BaseException] = None, *, secrets=()) -> str:
    """The traceback of EXCEPTION (default: the one being handled)."""
    exception = exception or sys.exc_info()[1]
    if exception is None:
        return ""
    return redact_secrets("".join(traceback.format_exception(exception)), secrets)


def print_exception(
    exception: Optional[BaseException] = None, *, secrets=(), file=None
) -> None:
    """Prints `exception_text` to FILE (default: stderr)."""
    print(exception_text(exception, secrets=secrets), end="", file=file or sys.stderr)


class RedactingFormatter(logging.Formatter):
    """Formats as INNER does, then redacts the whole entry with its traceback."""

    def __init__(self, inner: Optional[logging.Formatter] = None):
        super().__init__()
        self._inner = inner or logging.Formatter()

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(self._inner.format(record))


def redact_logs(logger: Optional[logging.Logger] = None) -> None:
    """Makes the handlers of LOGGER (default: the root) write redacted text."""
    for handler in (logger or logging.getLogger()).handlers:
        if not isinstance(handler.formatter, RedactingFormatter):
            handler.setFormatter(RedactingFormatter(handler.formatter))
