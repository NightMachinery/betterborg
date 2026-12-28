"""Whose books are converted, and within which limits."""

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from brish import Brish
import pytest

from uniborg import chat_settings, shell_stream, util

from test_advanced_get_guest import _FakeBorg

PATH = Path(__file__).resolve().parents[1] / "stdplugins/ebook_processor.py"
BOOKS = -1004


@pytest.fixture(scope="module")
def plugin():
    spec = importlib.util.spec_from_file_location("_test_ebooks", PATH)
    module = importlib.util.module_from_spec(spec)
    module.borg = _FakeBorg()
    with patch.object(util, "borg", module.borg), patch.object(
        chat_settings, "chat_ids", {"books": (BOOKS,)}.get
    ):
        spec.loader.exec_module(module)
    return module


def _event(plugin, *, post, broadcast=True, chat_id=None, **fields):
    return SimpleNamespace(
        chat_id=chat_id or BOOKS,
        is_channel=True,
        is_group=not broadcast,
        message=SimpleNamespace(post=post),
        **fields,
    )


@pytest.mark.parametrize(
    ("event", "admin", "expected"),
    [
        (dict(post=True), False, True),
        (dict(post=False, broadcast=False), False, False),
        (dict(post=True, broadcast=False), False, False),
        (dict(post=False, broadcast=False), True, True),
        (dict(post=True, chat_id=-1005), True, False),
    ],
)
def test_who_may_send_books(plugin, event, admin, expected):
    with patch.object(util, "isAdmin", AsyncMock(return_value=admin)):
        result = asyncio.run(plugin.should_auto_process(_event(plugin, **event)))
    assert result is expected


def test_downloads_are_limited(plugin):
    event = _event(
        plugin,
        post=True,
        grouped_id=None,
        file=SimpleNamespace(name="a.pdf"),
        reply=AsyncMock(),
    )
    with patch.object(util, "run_and_upload", AsyncMock()) as run:
        asyncio.run(plugin.ebook_handler(event))
    assert run.await_args.kwargs["max_bytes"] == plugin.MAX_BYTES


class TestConversion:
    @pytest.fixture(scope="class")
    def shell(self):
        brish = Brish(
            boot_cmd="ebook-cover() {{ eval $COVER }}; epub2md() {{ print md }}",
            server_count=1,
        )
        yield brish
        brish.cleanup()

    def convert(self, plugin, shell, tmp_path, *, cover, timeout=30):
        folder = tmp_path / "book"
        folder.mkdir()
        (folder / "1_a.epub").write_text("book")
        event = SimpleNamespace(sender_id=1, chat_id=1, reply=AsyncMock())
        capture = util.brishz_capture

        async def on_shell(*, cmd, **kwargs):
            return await capture(cmd=f"COVER='{cover}'\n{cmd}", brish=shell, **kwargs)

        with patch.object(util, "brishz_capture", on_shell), patch.object(
            plugin, "CONVERT_TIMEOUT", timeout
        ), patch.object(util, "send_output", AsyncMock()) as output:
            asyncio.run(plugin.process_ebooks_and_clean(folder, event))
        return event.reply, output, {f.name for f in folder.iterdir()}

    def test_the_results_stay_and_the_book_goes(self, plugin, shell, tmp_path):
        reply, output, files = self.convert(
            plugin, shell, tmp_path, cover="print x > c.png"
        )
        assert files == {"1_a.md", "c.png"}
        reply.assert_not_awaited()
        output.assert_not_awaited()

    def test_a_failure_is_shown(self, plugin, shell, tmp_path):
        _, output, _ = self.convert(plugin, shell, tmp_path, cover="print oh; false")
        assert "oh" in output.await_args.args[1]

    def test_a_slow_converter_is_stopped(self, plugin, shell, tmp_path):
        reply, _, files = self.convert(
            plugin, shell, tmp_path, cover="print x > c.png; sleep 60", timeout=0.5
        )
        assert "too long" in reply.await_args.args[0]
        assert files == set()
