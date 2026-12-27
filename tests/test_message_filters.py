"""What a stranger's message costs the shell bot: no pattern runs on it."""

import importlib.util
import logging
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from telethon import events, types

from uniborg import util

from test_advanced_get_guest import _FakeBorg

ROOT = Path(__file__).resolve().parents[1]
OWNER, STRANGER = 1001, 555
#: The time tracker reads one chat, whose members may all use it.
PLUGINS = sorted(
    path
    for path in [*(ROOT / "stdplugins").glob("*.py"), ROOT / "uniborg/_core.py"]
    if path.stem != "timetracker"
)


@pytest.fixture(params=PLUGINS, ids=lambda path: path.stem)
def builders(request):
    """The filters of a plugin's message handlers, resolved as Telethon does."""
    borg = _FakeBorg()
    spec = importlib.util.spec_from_file_location("_test_filters", request.param)
    module = importlib.util.module_from_spec(spec)
    module.borg, module.logger = borg, logging.getLogger("test.filters")
    with patch.object(util, "borg", borg), patch.object(util, "admins", [OWNER]):
        spec.loader.exec_module(module)
        if hasattr(module, "register_bot_handlers"):
            module.register_bot_handlers()
        found = [b for b, _ in borg.handlers if isinstance(b, events.NewMessage)]
        for builder in found:
            if builder.from_users is not None:
                builder.from_users = {borg.me.id, OWNER}
            builder.resolved = True
        yield found


def _event(sender_id, text=".a ls", **fields):
    message = types.Message(
        id=1,
        peer_id=types.PeerUser(sender_id),
        from_id=types.PeerUser(sender_id),
        message=text,
        **fields,
    )
    return SimpleNamespace(
        message=message, sender_id=sender_id, chat_id=sender_id, file=None
    )


def test_the_sender_is_checked_before_the_text(builders):
    for builder in builders:
        if builder.pattern is None:
            continue
        seen = []
        builder.pattern = seen.append
        assert not builder.filter(_event(STRANGER))
        assert not builder.filter(
            _event(OWNER, fwd_from=types.MessageFwdHeader(date=None))
        )
        assert seen == []
        builder.filter(_event(OWNER))
        assert seen == [".a ls"]


def _run(code):
    """Runs CODE in a process of its own, as a slow pattern cannot be stopped."""
    return subprocess.run(
        [sys.executable, "-c", code], timeout=20, capture_output=True, text=True
    )


@pytest.mark.parametrize(
    "text",
    [
        ("[In reply to" + " " * 1000 + "]\n") * 4 + "x",
        ".a" + " " * 4000 + "\0",
        ".a" + "\n " * 2000,
        " " * 4096,
    ],
)
def test_the_shell_pattern_is_quick(text):
    source = (ROOT / "stdplugins/advanced_get.py").read_text()
    start = source.index("pattern_a = re.compile(")
    pattern = source[start : source.index("\n)\n", start) + 3]
    code = (
        f"import re, time\n{pattern}\nstart = time.perf_counter()\n"
        f"pattern_a.match({text!r})\nassert time.perf_counter() - start < 0.5"
    )
    result = _run(code)
    assert result.returncode == 0, result.stderr


def test_a_command_starts_with_its_name():
    source = (ROOT / "stdplugins/advanced_get.py").read_text()
    assert "In reply to" not in source and "Forwarded from" not in source
