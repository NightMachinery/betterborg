"""`deployment/run_bot.py`: the environment each bot gets."""

import importlib.util
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys

import pytest

_PATH = Path(__file__).resolve().parents[1] / "deployment/run_bot.py"
_SPEC = importlib.util.spec_from_file_location("run_bot", _PATH)
run_bot = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(run_bot)

SHELL = {
    "HOME": "/home/x",
    "PATH": "/usr/bin",
    "TELEGRAM_API_ID": "1",
    "TELEGRAM_API_HASH": "h",
    "NIGHTDIR": "/night",
    "BORG_REDIS_PROVISION": "0",
    "borg_admins": "2",
    "borg_session": "stdborg",
    "REDISCLI_AUTH": "secret",
    "TELEGRAM_TOKEN": "secret",
    "SOME_PASSWORD": "secret",
    "borgEndpoint": "secret",
}


@pytest.mark.parametrize("name", run_bot.BOTS)
def test_a_bot_gets_its_own_session_and_folder_and_no_other_secret(name):
    env = run_bot.bot_env(name, SHELL)
    assert "secret" not in env.values()
    assert env["borg_session"] == run_bot.BOTS[name].session
    assert (_PATH.parents[1] / env["borg_plugin_path"]).is_dir()
    assert Path(env["borg_run_dir"]).name == name
    assert Path(env["borg_run_dir"]).is_absolute()
    assert "borg_admin_accounts_only" not in env
    assert env["borg_admins"] == "2" and env["BORG_REDIS_PROVISION"] == "0"
    assert ("NIGHTDIR" in env) is (name == "llm_chat")


def test_a_given_run_folder_is_kept():
    env = run_bot.bot_env("tts", {**SHELL, "borg_run_dir": "/srv/run"})
    assert env["borg_run_dir"] == "/srv/run"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_a_check_tells_what_works_and_what_does_not(tmp_path):
    """On a host with no state yet, only the login and the folders are missing."""

    def check():
        return subprocess.run(
            [sys.executable, str(_PATH), "tts", "--check"],
            env={
                **{k: v for k, v in os.environ.items() if k != "borg_admins_file"},
                "HOME": str(tmp_path),
                "borg_run_dir": str(run),
                "borg_admins": "1001",
            },
            capture_output=True,
            text=True,
        )

    run = tmp_path / "run"
    run.mkdir()
    first = check()
    assert first.returncode == 1
    failed = [line for line in first.stdout.splitlines() if line.startswith("FAIL")]
    missing = [line.split(":")[0].split()[1] for line in failed]
    assert missing[0] == "session" and set(missing[1:]) == {"folder"}

    for folder in run_bot.BOTS["tts"].writes:
        (tmp_path / ".borg" / folder).mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(run / "session_tts.session") as connection:
        connection.execute("CREATE TABLE sessions (dc_id)")
        connection.execute("INSERT INTO sessions VALUES (1)")
    second = check()
    assert second.returncode == 0, second.stdout + second.stderr
    assert "session: logged in" in second.stdout
    assert re.search(r"admins: \d+ from borg_admins\n", second.stdout)
