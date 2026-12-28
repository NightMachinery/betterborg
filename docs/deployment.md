# Deployment checks

Routine deployment authorization is defined in the repository's
[AGENTS.md](../AGENTS.md). Follow the server-specific stop, pull, start
procedure referenced there, checking the complete pending diff to identify
affected bots.

**When the pending diff changes `requirements.txt`**, install it into the
launcher's Python environment (the one whose python its command line names) after the
pull and before starting any bot: `<that env's python> -m pip install -r
requirements.txt`. The bots import their dependencies at startup, so starting
them first fails with `ModuleNotFoundError`. `codexsub` is such a dependency.
Its pin is a git commit, and pip keeps an installed codexsub of the same version
number even when the pinned commit changed, so after a pin bump also run
`<python> -m pip install --force-reinstall --no-deps "<the codexsub line>"`.

Tmux's displayed `pane_start_command` includes shell escaping. Replaying it
as one raw shell command can preserve an extra quoting layer and fail with
exit status 127. Build the restart command from the existing launcher's
verified interpreter, working directory, environment assignments and script
arguments. Quote each argument for the shell exactly once.

Before retrying a failed launch, confirm the pane is dead and no bot process
for that session remains. After launch, check plugin-loading success, absence
of tracebacks and exactly one Python bot process per session. A successful
tmux command alone does not establish that the bot started.

## Log chat

Each bot sends log messages and alerts to its **log chat**. The code names no
chat; the launcher sets `borg_log_chat` for a bot that should log to a specific
chat. Without it, a bot falls back to the first admin in `uniborg.util.admins`
that Telegram resolves for it, and a userbot to its own Saved Messages. A bot
that resolves no admin runs without a log chat and says so at startup.
