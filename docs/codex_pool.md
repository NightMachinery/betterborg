# Shared Codex accounts (the pool)

The bot's shared Codex is a **pool**: the ChatGPT accounts that bot admins
log in through the bot itself. Every Codex request that does not run on a
user's personal plan or API key runs on the pool, in the chat bot and the STT
bot alike. The bot no longer reads the host's `~/.codex/auth.json`, so the
Codex CLI need not be installed or logged in on the server.

Code: `uniborg/codex_pool.py` (the accounts), `codex_util.stream_codex_response`
(the rotation) and `uniborg/codex_device.py` (the device-code login).

## Adding an account

A bot admin sends `/Codex_Login` in the chat bot's private chat (or taps
**➕ Add account** under `.codex-accounts`). The bot answers with a sign-in
button and a one-time code. Open the button, sign in to the ChatGPT account
to add, enter the code within 15 minutes, and the bot confirms which account
joined. If OpenAI refuses the code, enable device-code authorization in the
account's ChatGPT security settings.

Logging in an account that is already in the pool renews its login in place,
keeping its position. Adding an account also clears the bot-wide "Codex is
over its usage limit" mark, so auto providers send requests to Codex again.

An admin's `/Codex_Login` always goes to the pool. A non-admin's links their
own personal plan, as described in [OpenAI provider](openai_provider.md).

## Managing the pool

`.codex-accounts` (admins, private chat) lists the accounts in the order they
are tried. The one requests use now is marked ▶. Each line shows the account's
email and plan, its primary usage meter, and, for an account known to be over
its limit, when it frees up. The buttons:

- **⬆ <account>**: moves the account to the top of the order.
- **✖ Remove**: logs the account out of the pool, after a confirmation.
- **➕ Add account**: starts the device login above.
- **↻ Refresh**: reads the meters again.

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
  in the pool until an admin renews or removes it.

Anything else, and any error after output began, ends the request as before.

The Luna Reserve has its own meter, so a usage limit there neither marks the
account spent nor moves on; the existing Reserve fallback handles it (see
[Codex Luna Reserve](codex_luna_reserve.md)).

Codex as a whole counts as spent only when every account is. The error then
carries the earliest reset among the accounts, which the quota fallback and
the auto providers use as Codex's reset (see
[Codex quota fallback](codex_quota_fallback.md)).

## Storage

Each account is a record under `~/.borg/codex-pool/<account id>.json`: its
OAuth tokens, the admin who added it, its email and plan, and when it was
added. Files are mode 0600 in a 0700 directory, and every write takes a file
lock. `order.json` holds the account ids in the order they are tried. Tokens
are refreshed shortly before they expire.

With an empty pool, shared Codex requests fail with a message telling users
that an admin can add an account with `/Codex_Login`.
