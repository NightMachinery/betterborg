"""Which chats the shell bot's features work in (`uniborg/chat_settings.py`)."""

import asyncio
import importlib.util
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import stdborg
from uniborg import chat_settings, timetracker_util, util

from test_advanced_get_guest import _FakeBorg

ROOT = Path(__file__).resolve().parents[1]
FILE = """\
# The shell bot's chats
timetracker: -1001   # one chat
books: -1002, 1003
"""


@pytest.fixture
def chats_file(tmp_path, monkeypatch):
    path = tmp_path / "chats"
    path.write_text(FILE)
    monkeypatch.setenv("borg_chats_file", str(path))
    monkeypatch.setattr(chat_settings, "_reported", set())
    return path


def _load(name):
    spec = importlib.util.spec_from_file_location(
        f"_test_chats_{name}", ROOT / f"stdplugins/{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    module.borg = _FakeBorg()
    with patch.object(util, "borg", module.borg):
        spec.loader.exec_module(module)
    return module


def test_the_chats_come_from_the_file(chats_file, caplog):
    assert chat_settings.chat_id("timetracker") == -1001
    assert chat_settings.chat_ids("books") == (-1002, 1003)
    assert not caplog.records


@pytest.mark.parametrize("text", [None, "", "# timetracker: -1001\n", "books: 1\n"])
def test_a_feature_without_a_chat_is_off_and_says_so_once(chats_file, caplog, text):
    chats_file.unlink() if text is None else chats_file.write_text(text)
    for _ in range(3):
        assert chat_settings.chat_id("timetracker") is None
    (record,) = caplog.records
    assert record.getMessage().startswith("timetracker is off: ")


@pytest.mark.parametrize(
    "line",
    ["timetracker", "books: @somewhere", "books: 1 2", "books:", "timetracker: 2"],
)
def test_a_typo_is_an_error_that_does_not_quote_the_line(chats_file, line):
    chats_file.write_text(FILE + line)
    with pytest.raises(ValueError, match="line 4") as error:
        chat_settings.chat_ids("books")
    assert "somewhere" not in str(error.value)


def test_the_time_tracker_takes_one_chat(chats_file):
    with pytest.raises(ValueError, match="one chat"):
        chat_settings.chat_id("books")


def test_the_default_file_is_outside_the_repository(monkeypatch):
    monkeypatch.delenv("borg_chats_file")
    path = chat_settings._path()
    assert path == Path.home() / ".config/borg/chats"


@pytest.mark.parametrize("chat", [-1001, None])
def test_the_time_tracker_listens_to_its_chat_only(chat):
    with patch.object(timetracker_util, "timetracker_chat", chat):
        plugin = _load("timetracker")
    chats = [builder.chats for builder, _ in plugin.borg.handlers]
    assert chats == ([[chat]] if chat else [])


def test_the_mark_endpoint_is_off_without_a_chat():
    plugin = SimpleNamespace(timetracker_chat=None, process_msg=AsyncMock())
    borg = SimpleNamespace(_plugins={"timetracker": plugin}, send_message=AsyncMock())
    with patch.object(stdborg, "borg", borg, create=True):
        response = asyncio.run(stdborg.tt_mark(stdborg.TTMark(name="reading"), None))
    assert response.body == b"cold shoulder"
    borg.send_message.assert_not_awaited()
    plugin.process_msg.assert_not_awaited()


def test_the_code_names_no_chat():
    """They belong in the settings; an id with zeros is an example."""
    folders = [ROOT, ROOT / "uniborg", ROOT / "disabled", *ROOT.glob("*plugins")]
    found = [
        path.name
        for folder in folders
        for path in folder.glob("*.py")
        if re.search(r"-100(?!0{6})\d{10}\b", path.read_text())
    ]
    assert found == []
