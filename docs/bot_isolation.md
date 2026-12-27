# Running a bot with little access

The chat, transcription, speech and papers bots need no shell and only a few
folders, so a host can run each as a user of its own, with the checkout read-only.
The shell bot (`stdplugins`) cannot be confined this way: its commands need
whatever its admins need.

## Starting

```bash
python deployment/run_bot.py llm_chat    # or stt, tts, papersonegai
```

This replaces the bot's environment with the variables it needs, then runs
`stdborg.py` with the same Python. Which variables those are is in `BOTS` in that
file; `--dry-run` prints their names. Everything else in the calling shell, such
as other programs' tokens, stays out of the process. The bots' own settings
(`borg_...`, `BORG_...`) are passed on.

`ffmpeg` must be on `PATH`. Chat and Transcribe also ask `codex --version` once,
and do without an answer.

`--check` instead of a start tells whether the bot could run here as this user: it
tries the bot's folders, databases, Redis, `ffmpeg` and the Antigravity endpoints,
without connecting to Telegram, and exits with 1 if something fails. It also notes
when this user could change the code or read well-known secrets.

It also sets `borg_admin_accounts_only=0`, so these bots go on trusting the members
of `adminChats`. The shell bot has the strict rule: only the listed accounts.

## What a bot reads

A sandbox can hide the rest of the checkout. Each bot needs, read-only: `stdborg.py`,
`uniborg/`, `epub_sum_lib/`, `prompts/`, `deployment/`, its own plugin folder and the
Python environment. A new top-level folder that a bot imports must be added to the
sandbox as well.

Under a service manager:

- **Stop with SIGINT.** Python then disconnects from Telegram before it exits.
- **Restart after every pull that changes shared code.** Plugins reload by themselves,
  `uniborg/` does not. Where `stdborg.py` is mounted as a single file, a running bot
  keeps the old one, since `git pull` puts a new file in its place.
- **Stop the bots one after another.** Each takes about 3 seconds. Stopped all at
  once, three of them once disconnected and then hung until they were killed; the
  cause is not known.

## What a bot writes

`BOTS` in `deployment/run_bot.py` lists the folders of each bot.

- **Its run folder**, `borg_run_dir`: the session file, `data/` and `dls/`. The
  launcher's default is `~/.local/state/borg/<bot>/`. Without the variable they stay
  in the working folder. A session file is a login: keep the folder private, and out
  of backups that leave the host. To move a bot, stop it, move its `.session` file,
  and start it; two processes on one session break the login.
- **State under `~/.borg`**, in one folder per purpose, since SQLite and atomic
  writes need the whole folder:
  - `llm_api_keys/`: users' API keys. Chat, Transcribe and Speech.
  - `llm_chat_config/`: who may use what. Written by Chat, read by Transcribe.
  - `llm_chat_media/`: files of guest messages, and lesson speech. Chat.
  - `vertex_latest_models/`, `codex-pool/`, `chatgpt-plan/`, `antigravity/`: Chat and
    Transcribe.
  - `llm_chat/`, `llm_chat_chats/`, `llm_chat_topics/`, `lesson-notes/`: Chat.
  - `stt/`, `stt_preferences/`: Transcribe.
  - `tts_bot/`, `tts_bot_preferences/`: Speech.
  - `papersonegai/`: the papers bot, which `run_bot.py` keeps away from the API keys.
- **Temporary files** in `TMPDIR` or `/tmp`.

The API keys, the configuration, the two media stores and the Vertex cache used to
lie directly in `~/.borg`. An older file is used as long as the new one does not
exist. To move one, stop every bot, move it with its `-wal` and `-shm` files, and
start them again.

For Redis without the admin password, see [redis.md](redis.md).
