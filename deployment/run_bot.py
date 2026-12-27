#!/usr/bin/env python3
"""Starts one bot with its own run folder and only the environment it needs.

    python deployment/run_bot.py llm_chat

The bot runs with this Python, in the repository. Secrets of the calling shell
that the bot has no use for do not reach it. `--dry-run` prints the names of the
variables that would be passed, without values, and starts nothing. `--check` tests
whether the bot could run here as this user, without connecting to Telegram.

It imports only the standard library.
"""

import argparse
from dataclasses import dataclass, field
import os
from pathlib import Path
import sys
from typing import Mapping

REPOSITORY = Path(__file__).resolve().parents[1]
DEFAULT_RUN_ROOT = "~/.local/state/borg"

#: Every bot needs these.
COMMON = (
    "HOME",
    "PATH",
    "LANG",
    "LC_ALL",
    "TZ",
    "TMPDIR",
    "TELEGRAM_API_ID",
    "TELEGRAM_API_HASH",
    #: Without it, litellm downloads its price list when it is imported.
    "LITELLM_LOCAL_MODEL_COST_MAP",
)
#: The bots' own settings; the prefixes are the repository's.
SETTING_PREFIXES = ("borg_", "BORG_")
SETTINGS = ("borgp",)
LLM_SETTINGS = (
    "REDIS_URL",
    "LLM_CHAT_CONFIG_PATH",
    "GEMINI_SPECIAL_HTTP_PROXY",
    "GEMINI_SPECIAL_HTTP_PROXY_ADMIN_ONLY_P",
)


@dataclass(frozen=True)
class Bot:
    session: str
    plugins: str
    #: Variables passed on besides COMMON and the settings.
    passed: tuple = ()
    #: Defaults; `{run_dir}` is the bot's run folder.
    defaults: Mapping[str, str] = field(default_factory=dict)
    #: Folders under `~/.borg` that it writes, besides its run folder.
    writes: tuple = ()
    #: What it only reads, apart from the code; it does without one that is missing.
    reads: tuple = ()
    #: Whether it runs ffmpeg.
    media: bool = False
    #: Whether it uses Redis and the Antigravity services.
    redis: bool = False


#: Model logins and caches, kept by the chat and transcription bots together.
_LLM_STATE = (
    "llm_api_keys",
    "codex-pool",
    "chatgpt-plan",
    "antigravity",
    "vertex_latest_models",
)
_LLM_READS = ("{HOME}/.gemini_api_keys", "{HOME}/.config/betterborg")


BOTS = {
    "llm_chat": Bot(
        "session_llm_chat",
        "llm_chat_plugins",
        passed=(
            *LLM_SETTINGS,
            #: Holds the operator's own prompts, in `PE/`.
            "NIGHTDIR",
            "AUDIO_URL_MAGIC_P",
            "GEMINI_IMAGE_GEN_SYSTEM_MODE",
            "GEMINI_NATIVE_FILE_MODE",
            "NO_RESPONSE_RETRIES_MAX",
            "WARN_UNSUPPORTED_TO_USER_P",
        ),
        writes=(
            *_LLM_STATE,
            "llm_chat_config",
            "llm_chat_media",
            "llm_chat",
            "llm_chat_chats",
            "llm_chat_topics",
            "lesson-notes",
        ),
        reads=(*_LLM_READS, "{NIGHTDIR}/PE"),
        media=True,
        redis=True,
    ),
    "stt": Bot(
        "session_stt",
        "stt_plugins",
        passed=LLM_SETTINGS,
        writes=(*_LLM_STATE, "stt", "stt_preferences"),
        reads=(*_LLM_READS, "{HOME}/.borg/llm_chat_config"),
        media=True,
        redis=True,
    ),
    "tts": Bot(
        "session_tts",
        "tts_plugins",
        passed=LLM_SETTINGS,
        writes=("llm_api_keys", "tts_bot", "tts_bot_preferences"),
        media=True,
    ),
    "papersonegai": Bot(
        "session_papersonegai",
        "papersonegai_plugins",
        #: It uses no API keys, so it gets an empty database, not everybody's.
        defaults={"borg_llm_db_path": "{run_dir}/llm_api_keys.db"},
        writes=("papersonegai",),
    ),
}


def bot_env(name: str, environ: Mapping[str, str]) -> dict:
    """The environment of the bot NAME, taken from ENVIRON."""
    bot = BOTS[name]
    allowed = {*COMMON, *SETTINGS, *bot.passed}
    env = {
        key: value
        for key, value in environ.items()
        if key in allowed or key.startswith(SETTING_PREFIXES)
    }
    env["borg_session"] = bot.session
    env["borg_plugin_path"] = bot.plugins
    run_dir = str(
        Path(env.get("borg_run_dir") or f"{DEFAULT_RUN_ROOT}/{name}").expanduser()
    )
    env["borg_run_dir"] = run_dir
    #: These bots run no commands on the host; to them, trusted chats still count.
    env.setdefault("borg_admin_accounts_only", "0")
    for key, value in bot.defaults.items():
        env.setdefault(key, value.format(run_dir=run_dir))
    return env


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("bot", choices=BOTS)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    env = bot_env(args.bot, os.environ)
    if args.dry_run:
        print("\n".join(sorted(env)))
        return
    os.chdir(REPOSITORY)
    command = (
        [str(REPOSITORY / "deployment/check_bot.py"), args.bot]
        if args.check
        else [str(REPOSITORY / "stdborg.py")]
    )
    os.execve(sys.executable, [sys.executable, *command], env)


if __name__ == "__main__":
    main()
