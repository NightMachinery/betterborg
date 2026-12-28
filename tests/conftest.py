"""Keeps the test run off the stores under ~/.borg, and off the user's zsh
startup files."""

import atexit
import os
import shutil
import sys
import tempfile

import pytest

_store_dir = tempfile.mkdtemp(prefix="borg-tests-")
atexit.register(shutil.rmtree, _store_dir, ignore_errors=True)
os.environ["borg_media_store_path"] = os.path.join(_store_dir, "media_store.sqlite3")
#: API keys and the tables built on uniborg.llm_db.
os.environ["borg_llm_db_path"] = os.path.join(_store_dir, "llm_api_keys.db")
#: `uniborg.util` has no admin of its own.
os.environ.pop("borg_admins_file", None)
os.environ["borg_admins"] = "1001"
os.environ.pop("borg_guest_shell_errors", None)
#: No chat of the user's own settings; the file does not exist.
os.environ["borg_chats_file"] = os.path.join(_store_dir, "chats")
#: uniborg.timetracker_util opens its database there when imported.
os.environ["timetracker_dir"] = os.path.join(_store_dir, "timetracker")

#: Every zsh the tests start (`.aa`'s `zsh -c`, the brish workers, which run
#: as zsh scripts) reads `$ZDOTDIR/.zshenv` instead of `~/.zshenv`; an empty
#: directory makes them read no user startup file, so what those files print
#: or start cannot reach a command's output. The bot itself leaves ZDOTDIR
#: alone, so `.aa` and the pools still load the user's files.
_zdotdir = os.path.join(_store_dir, "zdotdir")
os.mkdir(_zdotdir)
os.environ["ZDOTDIR"] = _zdotdir


@pytest.fixture(autouse=True)
def _private_quota_memory():
    """Keeps llm_chat's OpenAI and Codex quota memory out of the local Redis.

    A test that hits a usage limit would otherwise mark the real Codex account
    spent for every bot sharing that Redis.
    """
    plugin = sys.modules.get("llm_chat_plugins.llm_chat")
    if plugin is None or not hasattr(plugin, "OPENAI_QUOTA"):
        yield
        return
    from uniborg import openai_providers

    saved = plugin.OPENAI_QUOTA
    plugin.OPENAI_QUOTA = openai_providers.QuotaMemory()
    try:
        yield
    finally:
        plugin.OPENAI_QUOTA = saved


@pytest.fixture(autouse=True)
def _private_codex_pool(tmp_path, monkeypatch):
    """Gives every test its own shared Codex pool with one test account.

    Requests on shared Codex then need no login, the real pool under ~/.borg
    is never read or changed, and the accounts' usage-limit memory stays out
    of the local Redis. Tests of the pool itself replace both.
    """
    import json
    import time

    from uniborg import codex_pool, openai_providers

    from uniborg import chatgpt_plan

    monkeypatch.setattr(chatgpt_plan, "_root", lambda: tmp_path / "chatgpt-plan")
    root = tmp_path / "codex-pool"
    root.mkdir(mode=0o700)
    account = root / "test-account.json"
    account.write_text(
        json.dumps(
            {
                "mode": "codex-device",
                "account_id": "test-account",
                "access_token": "test-token",
                "refresh_token": "test-refresh",
                "expires_at": time.time() + 86400,
                "owner_id": 1,
            }
        )
    )
    account.chmod(0o600)
    order = root / "order.json"
    order.write_text(json.dumps(["test-account"]))
    order.chmod(0o600)
    saved = codex_pool._root, codex_pool.SPENT
    codex_pool._root = lambda: root
    codex_pool.SPENT = openai_providers.QuotaMemory()
    try:
        yield
    finally:
        codex_pool._root, codex_pool.SPENT = saved
