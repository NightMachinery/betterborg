"""`deployment/run_bot.py`: the environment each bot gets."""

import importlib.util
import os
from pathlib import Path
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
    assert env["borg_admin_accounts_only"] == "0"
    assert env["borg_admins"] == "2" and env["BORG_REDIS_PROVISION"] == "0"
    assert ("NIGHTDIR" in env) is (name == "llm_chat")


def test_a_given_run_folder_is_kept_and_papersonegai_sees_no_api_keys():
    env = run_bot.bot_env("papersonegai", {**SHELL, "borg_run_dir": "/srv/run"})
    assert env["borg_run_dir"] == "/srv/run"
    assert env["borg_llm_db_path"] == "/srv/run/llm_api_keys.db"
    assert "borg_llm_db_path" not in run_bot.bot_env("tts", SHELL)


def test_a_check_tells_what_works_and_what_does_not(tmp_path):
    """On a host with no state yet, only the login and the folders are missing."""

    def check():
        return subprocess.run(
            [sys.executable, str(_PATH), "papersonegai", "--check"],
            env={**os.environ, "HOME": str(tmp_path), "borg_run_dir": str(run)},
            capture_output=True,
            text=True,
        )

    run = tmp_path / "run"
    run.mkdir()
    first = check()
    assert first.returncode == 1
    failed = [line for line in first.stdout.splitlines() if line.startswith("FAIL")]
    assert [line.split(":")[0].split()[1] for line in failed] == ["session", "folder"]

    (tmp_path / ".borg/papersonegai").mkdir(parents=True)
    with sqlite3.connect(run / "session_papersonegai.session") as connection:
        connection.execute("CREATE TABLE sessions (dc_id)")
        connection.execute("INSERT INTO sessions VALUES (1)")
    second = check()
    assert second.returncode == 0, second.stdout + second.stderr
    assert "session: logged in" in second.stdout
