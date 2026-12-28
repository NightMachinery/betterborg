"""Who may command a bot: the listed accounts, by user id, and nobody else."""

import asyncio
import datetime
import importlib.util
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import pytest
from telethon import types

from uniborg import util

from test_advanced_get_guest import _FakeBorg

PLUGINS = Path(__file__).resolve().parent.parent / "stdplugins"
OWNERS = (1001, 1002)
STRANGER = 555
JULIA = 999
CHANNEL = 777
GROUP = types.PeerChannel(888)
COMMAND = ".tex x^2"


def _message(sender, *, peer=GROUP, **fields):
    message = types.Message(
        id=5,
        peer_id=peer,
        from_id=sender,
        date=datetime.datetime(2026, 12, 27, tzinfo=datetime.timezone.utc),
        message=COMMAND,
        **fields,
    )
    message._sender = SimpleNamespace(id=1, username="someone", is_self=False)
    return message


def _account(user_id, **fields):
    return _message(types.PeerUser(user_id), **fields)


ALLOWED = {f"owner {n}": _account(i) for n, i in enumerate(OWNERS, start=1)}
REFUSED = {
    "a member of a group": _account(STRANGER),
    "a private message of a stranger": _account(
        STRANGER, peer=types.PeerUser(STRANGER)
    ),
    "a channel post": _message(None, post=True),
    "a signed channel post of an owner": _account(OWNERS[0], post=True),
    "a message sent as a channel": _message(types.PeerChannel(CHANNEL)),
    "a channel numbered as an owner": _message(types.PeerChannel(OWNERS[0])),
    "an anonymous admin of a group": _message(GROUP),
    "julia itself": _account(JULIA, out=True),
    "julia itself, not marked outgoing": _account(JULIA),
    "julia in a private chat with an owner": _message(
        None, peer=types.PeerUser(OWNERS[0]), out=True
    ),
    "an owner via a bot": _account(OWNERS[0], via_bot_id=JULIA),
    "a Business bot in an owner's name": _account(OWNERS[0], via_business_bot_id=JULIA),
}


def _event(message, *, pattern=None):
    return SimpleNamespace(
        message=message,
        sender=message.sender,
        sender_id=message.sender_id,
        chat_id=message.chat_id,
        is_private=False,
        raw_text=message.message,
        text=message.message,
        forward=message.forward,
        fwd_from=message.fwd_from,
        pattern_match=pattern and pattern(message.message),
        get_chat=AsyncMock(return_value=SimpleNamespace(id=GROUP.channel_id)),
        get_input_chat=AsyncMock(),
        reply=AsyncMock(),
    )


class _Accounts(unittest.TestCase):
    bot = True

    def setUp(self):
        borg = SimpleNamespace(
            _logger=logging.getLogger("test.admin"),
            me=types.User(id=JULIA, bot=self.bot, is_self=True, first_name="J"),
        )
        for name, value in (("borg", borg), ("admins", list(OWNERS))):
            patcher = patch.object(util, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def is_admin(self, event, **kwargs):
        return asyncio.run(util.isAdmin(event, admins=list(OWNERS), **kwargs))


class BotTests(_Accounts):
    def test_is_admin(self):
        for expected, messages in ((True, ALLOWED), (False, REFUSED)):
            for name, message in messages.items():
                with self.subTest(name):
                    self.assertIs(self.is_admin(_event(message)), expected)
                    self.assertIs(self.is_admin(None, msg=message), expected)

    def test_admin_cmd(self):
        builder = util.admin_cmd(r"^\.tex")
        for expected, messages in ((True, ALLOWED), (False, REFUSED)):
            for name, message in messages.items():
                with self.subTest(name):
                    self.assertIs(builder.func(_event(message)), expected)

    def test_a_button_counts_for_who_presses_it(self):
        #: The event of a pressed button has no message, only who and where.
        for user_id, expected in ((OWNERS[0], True), (OWNERS[1], True)) + (
            (STRANGER, False),
            (JULIA, False),
            (-1001353500128, False),
        ):
            with self.subTest(user_id):
                press = SimpleNamespace(sender_id=user_id, sender=None)
                self.assertIs(self.is_admin(press), expected)

    def test_julia_is_no_admin_even_when_listed(self):
        message = REFUSED["julia itself"]
        self.assertFalse(asyncio.run(util.isAdmin(_event(message), admins=[JULIA])))


class UserAccountTests(_Accounts):
    bot = False

    def test_a_user_account_commands_itself(self):
        self.assertTrue(self.is_admin(_event(_account(JULIA, out=True))))
        self.assertFalse(self.is_admin(_event(_account(STRANGER))))


class PluginTests(_Accounts):
    """The commands that once took anyone, or were away for a while."""

    #: Plugin, a message that matches it, and what it starts for an admin.
    COMMANDS = (
        ("tex2png", ".tex x^2", (util, "run_and_upload")),
        ("ptv", "..ptv a film", (util, "aget_brishz")),
    )

    def starts(self, name, text, runner, *, message) -> bool:
        borg = _FakeBorg()
        spec = importlib.util.spec_from_file_location(
            f"_test_{name}", PLUGINS / f"{name}.py"
        )
        plugin = importlib.util.module_from_spec(spec)
        plugin.borg = borg
        plugin.logger = logging.getLogger(f"test.{name}")
        spec.loader.exec_module(plugin)
        ((builder, handler),) = borg.handlers
        event = _event(message)
        event.pattern_match = builder.pattern(text)
        self.assertIsNotNone(event.pattern_match)
        is_admin = util.isAdmin

        async def owners_only(event):
            return await is_admin(event, admins=list(OWNERS))

        with (
            patch.object(util, "isAdmin", owners_only),
            patch.object(*runner, AsyncMock()) as run,
        ):
            asyncio.run(handler(event))
        return run.await_count > 0

    def test_only_the_owners_start_them(self):
        for command in self.COMMANDS:
            for expected, messages in ((True, ALLOWED), (False, REFUSED)):
                for name, message in messages.items():
                    with self.subTest(command=command[0], sender=name):
                        self.assertIs(self.starts(*command, message=message), expected)

    def test_a_forward_starts_nothing(self):
        for command in self.COMMANDS:
            with self.subTest(command=command[0]):
                forward = SimpleNamespace(
                    forward=object(), sender=None, sender_id=OWNERS[0]
                )
                event_fields = dict(message="", chat_id=1, fwd_from=object())
                message = SimpleNamespace(**{**vars(forward), **event_fields})
                self.assertFalse(self.starts(*command, message=message))


@pytest.mark.parametrize(
    ("plugin", "text"),
    [("chat_id", ".chatID"), ("headpat", ".headpat"), ("all", ".allIDs")],
)
def test_a_stranger_gets_no_answer(plugin, text):
    borg = _FakeBorg()
    spec = importlib.util.spec_from_file_location(
        f"_test_{plugin}", PLUGINS / f"{plugin}.py"
    )
    module = importlib.util.module_from_spec(spec)
    module.borg = borg
    module.logger = logging.getLogger(f"test.{plugin}")
    with patch.object(util, "borg", borg):
        spec.loader.exec_module(module)
    ((builder, handler),) = borg.handlers
    event = _event(_account(STRANGER))
    event.raw_text = event.text = text
    pattern = getattr(builder, "pattern", None)
    event.pattern_match = pattern(text) if pattern else None
    is_admin = AsyncMock(return_value=False)
    with patch.object(util, "isAdmin", is_admin):
        asyncio.run(handler(event))
    is_admin.assert_awaited_once_with(event)
    event.reply.assert_not_awaited()
    assert borg.sent == []


class TestAdminsFile:
    def test_ids_and_comments(self, tmp_path):
        path = tmp_path / "admins"
        path.write_text("# owners\n1001  # one\n\n1002\n")
        assert util.admin_ids_from_file(path) == [1001, 1002]

    @pytest.mark.parametrize(
        "text", ["", "# nobody\n", "1001\n-1002\n", "secretname\n"]
    )
    def test_anything_else_stops_the_bot(self, tmp_path, text):
        path = tmp_path / "admins"
        path.write_text(text)
        with pytest.raises(ValueError) as error:
            util.admin_ids_from_file(path)
        assert "secretname" not in str(error.value)

    def test_the_variable_takes_ids_and_nothing_else(self):
        assert util.admin_ids_from_text("") == []
        assert util.admin_ids_from_text("1001, 1002,") == [1001, 1002]
        for text in ("1001,secretname", "@secretname", "-1002"):
            with pytest.raises(ValueError) as error:
                util.admin_ids_from_text(text)
            assert "secretname" not in str(error.value)

    def test_nobody_is_an_admin_by_default(self):
        code = (
            "from uniborg import util; print(util.admins);"
            "print(util.is_admin_by_id(1)); util.require_admins()"
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith("borg_admins")}

        def start(**setting):
            return subprocess.run(
                [sys.executable, "-c", code],
                cwd=PLUGINS.parent,
                env={**env, **setting},
                capture_output=True,
                text=True,
            )

        none = start()
        assert none.stdout.split() == ["[]", "False"]
        assert none.returncode != 0 and "No admin is configured" in none.stderr
        assert start(borg_admins="1").stdout.split() == ["[1]", "True"]

    def test_a_missing_file_stops_the_bot(self, tmp_path):
        with pytest.raises(OSError):
            util.admin_ids_from_file(tmp_path / "none")


@pytest.mark.skipif(
    not (shutil.which("pdflatex") and shutil.which("pdftoppm")), reason="needs LaTeX"
)
class TestTex:
    @pytest.fixture
    def tex2png(self):
        spec = importlib.util.spec_from_file_location(
            "_test_tex2png_render", PLUGINS / "tex2png.py"
        )
        module = importlib.util.module_from_spec(spec)
        module.borg = _FakeBorg()
        with patch.object(util, "borg", module.borg):
            spec.loader.exec_module(module)
        return module

    def test_a_formula_becomes_an_image(self, tex2png, tmp_path):
        import PIL.Image

        target = tmp_path / "f.png"
        asyncio.run(tex2png.render(r"\sum_{i=1}^n \mathbb{E}[x_i^2]", target))
        with PIL.Image.open(target) as image:
            assert 200 < image.width < 3000 and 100 < image.height < 2000
            assert image.convert("L").getextrema()[0] < 50

    @pytest.mark.parametrize(
        "tex",
        [
            r"\undefinedcommand",
            r"\input{/etc/hostname}",
            r"\input{../../etc/hostname}",
            r"\rule{2000pt}{1pt}",
            r"{}",
        ],
    )
    def test_errors_are_reported(self, tex2png, tmp_path, tex):
        target = tmp_path / "f.png"
        with pytest.raises(tex2png.TexError) as error:
            asyncio.run(tex2png.render(tex, target))
        assert str(error.value).startswith("!")
        assert not target.exists()

    def test_no_program_starts(self, tex2png, tmp_path):
        marker = tmp_path / "ran"
        tex = rf"x \immediate\write18{{touch {marker}}}"
        asyncio.run(tex2png.render(tex, tmp_path / "f.png"))
        assert not marker.exists()

    def test_the_environment_stays_with_the_bot(self, tex2png, tmp_path):
        seen = {}
        run = tex2png._run

        async def record(*command, cwd, env=None):
            if command[0] == "pdflatex":
                seen.update(env)
            return await run(*command, cwd=cwd, env=env)

        with (
            patch.dict(os.environ, {"BORG_TEST_SECRET": "x"}),
            patch.object(tex2png, "_run", record),
        ):
            asyncio.run(tex2png.render("x", tmp_path / "f.png"))
        assert "BORG_TEST_SECRET" not in seen and seen


if __name__ == "__main__":
    unittest.main()
