"""`.tex` and `.s` start programs on the host, so only an admin's own message may."""

import importlib.util
import logging
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from uniborg import util

from test_advanced_get_guest import _FakeBorg

PLUGINS = Path(__file__).resolve().parent.parent / "stdplugins"
#: Plugin, a message that matches it, and the `util` function that starts it.
COMMANDS = (
    ("tex2png", ".tex x^2", "run_and_upload"),
    ("spotify", ".s a song", "aget"),
)
STRANGER = 555


def _load_plugin(name, borg):
    spec = importlib.util.spec_from_file_location(
        f"_test_{name}", PLUGINS / f"{name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    mod.borg = borg
    mod.logger = logging.getLogger(f"test.{name}")
    spec.loader.exec_module(mod)
    return mod


def _event(text, *, pattern, sender_id, forward=None):
    sender = SimpleNamespace(id=sender_id, username="someone", is_self=False)
    return SimpleNamespace(
        sender=sender,
        sender_id=sender_id,
        message=SimpleNamespace(sender=sender, out=False, forward=forward),
        pattern_match=pattern(text),
        get_chat=AsyncMock(return_value=SimpleNamespace(id=7, username=None)),
    )


class MediaCommandTests(unittest.IsolatedAsyncioTestCase):
    async def starts(self, name, text, runner, **event_args) -> bool:
        borg = _FakeBorg()
        plugin = _load_plugin(name, borg)
        ((builder, handler),) = borg.handlers
        event = _event(text, pattern=builder.pattern, **event_args)
        self.assertIsNotNone(event.pattern_match)
        with patch.object(plugin.util, runner, AsyncMock()) as run:
            await handler(event)
        return run.await_count > 0

    async def test_an_admin_can_use_them(self):
        for command in COMMANDS:
            with self.subTest(command=command[0]):
                self.assertTrue(await self.starts(*command, sender_id=util.admins[0]))

    async def test_a_stranger_starts_nothing(self):
        for command in COMMANDS:
            with self.subTest(command=command[0]):
                self.assertFalse(await self.starts(*command, sender_id=STRANGER))

    async def test_a_forwarded_command_starts_nothing(self):
        for command in COMMANDS:
            with self.subTest(command=command[0]):
                self.assertFalse(
                    await self.starts(
                        *command, sender_id=util.admins[0], forward=object()
                    )
                )


if __name__ == "__main__":
    unittest.main()
