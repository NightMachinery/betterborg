"""What `run_bot.py BOT --check` runs: can this user, here, run the bot?

It uses the bot's folders, databases, Redis and programs the way the bot does, but
never connects to Telegram, so nobody gets a message and a running bot is not
disturbed. It prints no secret and no content of a file.
"""

import asyncio
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

REPOSITORY = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPOSITORY), str(REPOSITORY / "deployment")]

import run_bot

HOME = Path.home()
#: Files under the home folder that no bot started with little access should see.
SECRETS = (".redis-auth", ".ssh", ".codex/auth.json", ".claude/.credentials.json")


def _writable(folder: Path) -> str:
    with tempfile.TemporaryFile(dir=folder):
        return "writable"


def _readable(path: Path) -> str:
    if not path.exists():
        return "MISSING; the bot does without it"
    if path.is_dir():
        return f"{len(os.listdir(path))} entries"
    path.read_bytes()
    return "readable"


def _session(path: Path) -> str:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15)
    try:
        (count,) = connection.execute("SELECT count(*) FROM sessions").fetchone()
    finally:
        connection.close()
    if not count:
        raise ValueError("not logged in")
    return "logged in"


def _database(path: Path) -> str:
    if not path.exists():
        return "does not exist yet"
    connection = sqlite3.connect(path, timeout=15, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("ROLLBACK")
    finally:
        connection.close()
    return "can be written"


def _ffmpeg() -> str:
    audio = subprocess.run(
        "ffmpeg -v error -f lavfi -i anullsrc -t 0.2 -c:a libopus -f ogg pipe:1".split(),
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout
    if not audio.startswith(b"OggS"):
        raise ValueError("no Ogg came out")
    return "encodes Opus"


def _redis() -> str:
    import redis.asyncio

    from uniborg import redis_auth

    async def use():
        connection = await redis_auth.connect(
            redis_auth.settings_from_env(), from_url=redis.asyncio.from_url
        )
        key = f"borg:guest:count:check-{os.getpid()}"
        try:
            await connection.client.set(key, "1", ex=10)
            if await connection.client.get(key) != "1":
                raise ValueError("a value did not come back")
            await connection.client.delete(key)
        finally:
            await connection.client.aclose()
        return f"works via {connection.source}"

    return asyncio.run(use())


def _antigravity() -> str:
    from uniborg import antigravity_protocol as protocol

    needed = []
    if protocol.CONFIGURED.is_file():
        needed += [(protocol.SOCKET_PATH, os.W_OK), (protocol.EGRESS_DIR, os.W_OK)]
    gateway = HOME / ".config/betterborg/antigravity-gateway.json"
    if gateway.exists():
        config = json.loads(gateway.read_text())
        needed += [
            (Path(config["socket"]), os.W_OK),
            (Path(config["token_file"]), os.R_OK),
        ]
    refused = [str(path) for path, mode in needed if not os.access(path, mode)]
    if refused:
        raise PermissionError(", ".join(refused))
    return f"{len(needed)} endpoints open to this user"


def _admins(env) -> str:
    from uniborg import util

    sources = [name for name in ("borg_admins_file", "borg_admins") if env.get(name)]
    return f"{len(util.admins)} from {' and '.join(sources) or 'no setting'}"


def _plugin(path: Path) -> str:
    compile(path.read_text(), str(path), "exec")
    import uniborg  #: Its imports are most of what can fail in a bare environment.

    return "loads"


def checks(name: str, env):
    """(what, function) for each thing the bot NAME needs."""
    bot = run_bot.BOTS[name]
    run_dir, state = Path(env["borg_run_dir"]), HOME / ".borg"
    keys = env.get("borg_llm_db_path") or state / "llm_api_keys/llm_api_keys.db"
    yield "code", lambda: _plugin(next((REPOSITORY / bot.plugins).glob("[!.]*.py")))
    yield "admins", lambda: _admins(env)
    yield "session", lambda: _session(run_dir / f"{bot.session}.session")
    yield "API key database", lambda: _database(Path(keys))
    for folder in (run_dir, *(state / each for each in bot.writes)):
        yield f"folder {folder}", lambda folder=folder: _writable(folder)
    for each in bot.reads:
        path = Path(each.format(**{"NIGHTDIR": env.get("NIGHTDIR", ""), "HOME": HOME}))
        yield f"read {path}", lambda path=path: _readable(path)
    if bot.media:
        yield "ffmpeg", _ffmpeg
    if bot.redis:
        yield "Redis", _redis
        yield "Antigravity", _antigravity


def main(name: str) -> int:
    failed = 0
    for what, check in checks(name, os.environ):
        try:
            print(f"ok    {what}: {check()}")
        except Exception as e:
            failed += 1
            print(f"FAIL  {what}: {type(e).__name__}: {e}")
    if os.access(REPOSITORY, os.W_OK):
        print(f"note  this user can change the code in {REPOSITORY}")
    for each in SECRETS:
        if os.access(HOME / each, os.R_OK):
            print(f"note  this user can read ~/{each}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
