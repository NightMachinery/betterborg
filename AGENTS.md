If `${nightNotes}/public/cheatsheets/borg/AGENTS.md` exists, read it first.

---

## Deployment authorization

Always deploy after finishing a self-contained change: commit, push to both
maintained remotes (`origin` and `gl`), and deploy it to the existing
Betterborg server before reporting it done. This holds for every change,
however small (a single alias or config entry included), not only for
explicit implement or fix requests; a change that is not deployed is not
finished. The server pulls from `origin` (GitHub) over HTTPS without a login, so
its clone is read-only; `gl` is only a mirror. Never commit or push on the
server. Routine deployments and the bot restarts they
require are pre-authorized. Do not ask for separate deployment or restart
approval unless the user explicitly requests code-only work or an action
falls outside the existing deployment procedure.

Before deployment, compare the deployed revision with the intended published
revision. The deployment scope includes already-published commits pending on
the current branch from earlier tasks. Inspect that entire diff and stop and
restart every bot it affects, even if another bot also needs a restart. These
related restarts are covered by the same deployment authorization.

Follow the referenced project's stop, pull, start procedure: verify a clean
server worktree, stop affected bots before updating files, fast-forward only,
restart with their existing launchers, and verify clean startup and one bot
process per session. Preserve unrelated work and keep global agent
instructions unchanged when updating this repository's deployment policy.

Use verified launcher arguments when restarting bots. Do not replay tmux's
displayed `pane_start_command` as raw shell text; its escaping can make the
whole command an executable name. See [deployment checks](docs/deployment.md).
