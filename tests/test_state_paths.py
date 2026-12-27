"""Where a bot keeps its session, downloads and shared files (`uniborg.state_paths`)."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest

from uniborg import state_paths, telethon_safety
from uniborg.uniborg import Uniborg

REPOSITORY = Path(__file__).resolve().parents[1]


def test_without_a_run_folder_the_session_stays_in_the_working_folder():
    assert state_paths.run_dir(environ={}) is None
    assert state_paths.run_dir(environ={"borg_run_dir": ""}) is None
    assert state_paths.session_path("session_x", environ={}) == "session_x"


def test_the_run_folder_holds_the_session_and_is_private(tmp_path):
    folder = tmp_path / "run" / "x"
    environ = {"borg_run_dir": str(folder)}
    assert state_paths.session_path("session_x", environ=environ) == str(
        folder / "session_x"
    )
    assert folder.stat().st_mode & 0o777 == 0o700


def test_a_session_object_is_left_alone(tmp_path):
    session = object()
    environ = {"borg_run_dir": str(tmp_path / "unused")}
    assert state_paths.session_path(session, environ=environ) is session
    assert not (tmp_path / "unused").exists()


def test_a_state_file_has_a_folder_of_its_own_unless_only_the_older_one_exists(
    tmp_path,
):
    new, older = tmp_path / "keys" / "a.db", tmp_path / "a.db"
    assert state_paths.state_file("keys", "a.db", root=tmp_path) == new
    older.touch()
    assert state_paths.state_file("keys", "a.db", root=tmp_path) == older
    new.parent.mkdir()
    new.touch()
    assert state_paths.state_file("keys", "a.db", root=tmp_path) == new


@pytest.mark.parametrize("separate", [False, True])
def test_a_bot_opens_its_session_and_data_in_the_run_folder(
    tmp_path, monkeypatch, separate
):
    working, run = tmp_path / "working", tmp_path / "run"
    working.mkdir()
    monkeypatch.chdir(working)
    if separate:
        monkeypatch.setenv("borg_run_dir", str(run))
    else:
        monkeypatch.delenv("borg_run_dir", raising=False)
    #: It patches Telethon for the whole process.
    monkeypatch.setattr(telethon_safety, "install_safety_nets", lambda **kwargs: None)
    monkeypatch.setattr(Uniborg, "_async_init", AsyncMock())
    monkeypatch.setattr(Uniborg, "_resolve_log_chat", AsyncMock(return_value=None))
    monkeypatch.setattr(Uniborg, "load_plugin_from_file", lambda self, path: None)

    async def create():
        borg = await Uniborg.create("session_x", plugin_path="no_plugins")
        borg.storage("session_x/some_plugin").value = 1
        borg.session.close()
        return borg

    borg = asyncio.run(create())

    base = run if separate else working
    assert borg._name == "session_x"
    assert (base / "session_x.session").is_file()
    assert (base / "data/session_x/some_plugin/data.json").is_file()
    assert (working.exists() and not any(working.iterdir())) is separate


def test_importing_the_shared_code_starts_no_shell_and_downloads_go_to_the_run_folder(
    tmp_path,
):
    """A bot without a shell plugin must work on a host that shows it no zsh."""
    code = (
        "import subprocess\n"
        "start = subprocess.Popen.__init__\n"
        "def refuse_zsh(self, *args, **kwargs):\n"
        "    if 'zsh' in repr((args, kwargs)):\n"
        "        raise SystemExit(f'started a shell: {args}')\n"
        "    start(self, *args, **kwargs)\n"
        "subprocess.Popen.__init__ = refuse_zsh\n"
        "from uniborg import util\n"
        "import uniborg, stdborg\n"
        "assert util.persistent_brish is None and util._plugin_brish is None\n"
        "print(util.dl_base)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPOSITORY,
        env={**os.environ, "borg_run_dir": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.splitlines()[-1] == f"{tmp_path}/dls/"
