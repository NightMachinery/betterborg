"""The bot's files are private; those of the user's commands are as before."""

import asyncio
import os
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

from brish import Brish
import pytest

from uniborg import shell_stream, util

ROOT = Path(__file__).resolve().parents[1]


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.mark.parametrize("script", ["stdborg.py", "start_server.py"])
def test_the_bot_starts_with_a_private_umask(script):
    """Runs the lines before the first heavy import, in a process of its own."""
    source = (ROOT / script).read_text().partition("\nimport logging")[0]
    source = source.partition("\nimport uvicorn")[0]
    code = f"{source}\nprint(os.environ['borg_shell_umask'], f'{{os.umask(0):03o}}')"
    env = {k: v for k, v in os.environ.items() if k != "borg_shell_umask"}
    for extra, expected in (({}, "027 077"), ({"borg_shell_umask": "022"}, "022 077")):
        result = subprocess.run(
            [sys.executable, "-c", code],
            env={**env, **extra},
            umask=0o027,
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout.strip() == expected


def test_reading_the_setting():
    assert util._shell_umask({}) is None
    assert util._shell_umask({"borg_shell_umask": "022"}) == 0o022


@pytest.fixture
def private_umask():
    before = os.umask(0o077)
    with patch.object(util, "SHELL_UMASK", 0o022):
        yield
    os.umask(before)


def test_commands_keep_the_umask_of_the_start(private_umask, tmp_path):
    async def main():
        await util.simple_run_capture(cwd=tmp_path, command="touch plain")
        job = shell_stream.ShellJob(owner_id=1, chat_id=1, command="")
        await util.simple_run_capture(cwd=tmp_path, command="touch live", job=job)

    asyncio.run(main())
    assert _mode(tmp_path / "plain") == _mode(tmp_path / "live") == 0o644


def test_the_shells_boot_with_it(private_umask, tmp_path):
    brish = Brish(boot_cmd="true ; umask 022", server_count=1)
    try:
        asyncio.run(
            util.brishz_capture(cwd=str(tmp_path), cmd="touch file", brish=brish)
        )
    finally:
        brish.cleanup()
    assert _mode(tmp_path / "file") == 0o644


def test_the_shells_of_brishs_own_z_keep_it_too(tmp_path):
    code = "from uniborg import util; print(util.z('umask').out)"
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "borg_shell_umask": "022"},
        cwd=ROOT,
        umask=0o077,
        capture_output=True,
        text=True,
    )
    assert result.stdout.split()[-1].lstrip("0") == "22", result.stderr


def test_a_download_can_be_copied_out_of_its_private_folder(private_umask, tmp_path):
    folder = f"{tmp_path}/request/"
    seen = {}

    async def download_media(*, message, file):
        Path(file).write_text("x")
        return file

    async def look(*, cwd, event):
        seen["folder"] = _mode(cwd)
        seen["file"] = _mode(next(Path(cwd).iterdir()))

    message = SimpleNamespace(id=1, file=SimpleNamespace(name="a.txt", size=1))
    with patch.object(
        util, "borg", SimpleNamespace(download_media=download_media)
    ), patch.object(util.guest_util, "download_target", lambda m: m):
        asyncio.run(util.run_and_get(None, look, folder, messages=[message]))
    assert seen == {"folder": 0o700, "file": 0o644}


def test_an_old_brish_stops_the_bot():
    util.require_brish_quoting()
    with pytest.raises(RuntimeError, match="0.4.1"):
        util.require_brish_quoting(find_spec=lambda name: None)
