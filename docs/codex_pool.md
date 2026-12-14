# Codex accounts: the shared pool and personal pools

A **pool** is a list of ChatGPT accounts, tried in order, that the bot logs in
itself through the device-code flow. There are two kinds:

- The **shared pool**: accounts that bot admins add. Every Codex request that
  does not run on a user's personal plan or API key runs on it, in the chat
  bot and the STT bot alike.
- A **personal pool** per user: the accounts that user linked with
  `/Codex_Login`. Requests on that user's ChatGPT plan (see
  [OpenAI provider](openai_provider.md)) use it. Everyone, admins included,
  can have one.

Both kinds use the same code and the same rotation. The bot does not read the
host's `~/.codex/auth.json`, so the Codex CLI need not be installed or logged
in on the server.

Code: `uniborg/codex_pool.py` (the accounts; `user_id=None` is the shared pool),
`codex_util.stream_codex_response` (the rotation; `codex_owner=<user id>` picks a
personal pool) and `uniborg/codex_device.py` (the device-code login).

## The `/Codex_Login` panel

`/Codex_Login` (or `/codexAccounts`, an alias; `/Codex_Login_fa` for Farsi)
opens one panel in the bot's private chat. It starts no login by itself.

- **Your ChatGPT accounts**: everyone sees their own accounts, in the order
  they are tried. The one requests use now is marked ▶. Each shows the
  account's email and plan, its primary usage meter, and, when it is known to
  be over its limit, when it frees up.
- **Shared Codex pool (admins)**: only bot admins see this second section,
  with the same lines and its own buttons. A non-admin never sees it and
  cannot press its buttons.

Each account has a row of buttons:

- **⬆ <account>**: moves the account to the top of the order. The first
  account has none, since it is already tried first.
- **✖ Remove**: forgets the account in this bot, after a confirmation. It does
  not revoke the sign-in at OpenAI; end it in the ChatGPT security settings
  for good. `/ChatGPT_Logout` disconnects and revokes all of a user's accounts.

Below them, once for the whole panel:

- **➕ Add account** starts the device login below. Admins get two buttons
  instead: **➕ My account** and **➕ Shared account**.
- **↻ Refresh**: reads the meters again.

The text explains rotation once, at the end, and for admins says that
`/openaiProvider` decides whether Codex or the OpenAI key answers first.

Panels sent before the personal section existed (`cpool:` buttons) still work
for admins.

The pool, the store, the device login's token handling, usage-limit parsing,
the meters and the alias resolver live in
[codexsub](https://github.com/NightMachinery/codexsub), a package shared with
other apps and pinned in `requirements.txt`; these modules keep BetterBorg's
functions and wording on top of it.

## Adding an account

Tap **➕ Add account**. The bot answers with a sign-in button, the sign-in URL
as copyable text and a one-time code. Open the button, sign in to the
ChatGPT account to add, enter the code within 15 minutes, and the card edits
itself to confirm which account joined. If OpenAI refuses the code, enable
device-code authorization in the account's ChatGPT security settings.

Logging in an account that is already in the pool renews its login in place,
keeping its position. Adding a personal account selects the user's ChatGPT plan
as their GPT provider. Adding a shared account also clears the bot-wide "Codex
is over its usage limit" mark, so auto providers send requests to Codex again.

Two users may link the same ChatGPT account: each login has its own tokens and
its own file, and one user removing it does not affect the other. A user cannot
link a preview login (`/ChatGPT_Preview_Login`) while they have Codex accounts;
`/ChatGPT_Logout` clears both.

## Rotation

Rotation is **sticky**: requests stay on the first account in the order that
is not known to be over its usage limit, so its prompt cache stays warm. A
request moves to the next account only when:

- the backend answers with a usage limit before any text or image was
  produced. The account is then marked spent until the reset the backend
  reported (in Redis, so every bot process agrees), and the request is sent
  again on the next account;
- the account's login has lapsed (its refresh token no longer works, or the
  backend answers 401). It is skipped without being marked spent, and stays
  in the pool until its owner (an admin, for the shared pool) renews or
  removes it.

Anything else, and any error after output began, ends the request as before.

A personal pool rotates the same way, over that user's accounts only. Its
spent marks are the user's own, so one user's limit never moves another user
or the shared pool, even when both use the same ChatGPT account. When every one
of a user's accounts is spent, the request fails with the earliest reset.
Personal requests offer only the hosted tools (web search, image generation).

The Luna Reserve has its own meter, so a usage limit there neither marks the
account spent nor moves on; the existing Reserve fallback handles it (see
[Codex Luna Reserve](codex_luna_reserve.md)).

Codex as a whole counts as spent only when every account is. The error then
carries the earliest reset among the accounts, which the quota fallback and
the auto providers use as Codex's reset (see
[Codex quota fallback](codex_quota_fallback.md)).

## Storage

The shared pool keeps each account as `~/.borg/codex-pool/<account id>.json`
and its order in `order.json` there. A personal pool uses the same layout under
`~/.borg/chatgpt-plan/<user id>/`. A record holds the account's OAuth tokens,
the user who added it, its email and plan, and when it was added. Files are mode
0600 in a 0700 directory, and every write takes a file lock. Tokens are refreshed
shortly before they expire. Which accounts are spent is kept in Redis, under the
account id for the shared pool and `personal:<user id>:<account id>` for a
personal one.

### Migration

Before personal pools, a user's one Codex login lived in
`~/.borg/chatgpt-plan/<user id>.json` (`"mode": "codex-device"`). The first time
anything reads that user's pool (a request, the panel, `/ChatGPT_Quickstart`, or
a new login), the bot moves it: it writes the account record and its place in
`order.json`, and only then removes the old file. A crash in between loses
nothing: the next read finds the account already moved and removes the leftover.
The user is not asked to log in again, and the account stays first in their
order. Preview logins (`/ChatGPT_Preview_Login`) are not device logins and stay
where they are.

With an empty shared pool, shared Codex requests fail with a message telling
users that an admin can add an account with `/Codex_Login`. A user with no
account on the ChatGPT plan is told to connect with `/Codex_Login`.
