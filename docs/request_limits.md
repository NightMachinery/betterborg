# Limits and privacy of the bots

What one request, or one user, may cost a bot. The numbers are constants in the code.

## Files

- **Transcribe**: 500 MB per request, counting the message, its album and the message
  it answers. Nothing is downloaded before the user's key is found. Two files are
  downloaded at a time per user. Admins have no limit but Telegram's and Google's 2 GB per
  file. How large and long videos reach the model is in [stt_models.md](stt_models.md),
  "Large and long files". A download above 20 MB is refused when it would leave less than
  5 GB of the disk free, counting the other downloads that are running; this holds for
  admins too. Downloads are deleted with their request, and those of a killed bot when it
  starts again (only with a run folder of its own, `borg_run_dir`).
- **Chat**: 100 MB per request, whether a file is downloaded, cached or restored. The
  newest files come first; one that does not fit is left out, and the bot says so. Files
  above 20 MB are not kept in Redis; they are downloaded again when needed. A file that
  is sent again in the same chat is kept once.
- **Speech**: 2 MB of text files per request, and at most 100,000 characters.
- **Shell bot, books**: 300 MB per message and ten minutes for the conversion. Only
  posts of the configured channel, and messages of admins, are converted.

The limits of Transcribe and Chat do not apply to the bot's admins.

## Text

- **Chat** reads at most 10 million characters of a conversation, text files included.
  That is more than any model can take. The oldest messages are left out, and the bot
  says so. A shortcut such as `.suma` is expanded once per message.

## Work at a time

- **Chat** answers four requests of a user at a time; an export (`/asFile`) counts as
  well. `/stop` frees them.
- **Transcribe** sends one request above 50 MB at a time, whoever asks. An uploaded file
  is not held in memory, so uploads do not wait.
- **Speech** reads two messages of a user at a time, and 30 messages up a reply chain.
- **Key offers** (`/shareKey`): five per user and day.
- **ffmpeg** (`uniborg/ffmpeg.py`) runs twice at a time per bot and once per user, for
  five minutes at most. Sound is cut after ten hours. It opens local files only.
  Pictures of more than 4096x2304 pixels are not decoded, and on Linux one process may
  allocate 700 MB: a decoder keeps up to 16 pictures, so an 8K video took 1.9 GB. GPT
  gets only the sound of a larger video, and of one whose shown sides exceed 8192 or
  whose pixels are stretched more than 8 times. Gemini reads videos itself.

## Addresses that users send

An audio URL is opened through `uniborg/public_http.py`: every host, also after a
redirect, must have public addresses only. The answer must be audio, of 500 MB at most.

## Errors

An unexpected error shows an id. The text goes to the log, and to an admin who asks in
private. A quota error gets a fixed sentence. Keys and the logins of proxies are removed
from every such text and from the logs (`uniborg/redaction.py`).

The shell bot shows the text in its admins' private chats and in the groups it is in. In
a guest chat it shows the id only, and sends the text to the admin who ran the command,
in the private chat with the bot. With `/settings errors on`, that admin has the text in
the guest chat instead (`docs/shell_streaming.md`).

## What is kept

- The logs of a conversation contain the text of its text attachments (such as `.txt`,
  `.md` or source code), because that text is part of what the model gets. Other files
  (images, sound, video, PDF) appear only with their type and size.
- Deleted media and keys are overwritten in the SQLite files (`secure_delete`).
- The bots create files that only their own user can read. Commands of the shell bot
  keep the umask the bot was started with.

## Known and intended

- **Group history.** The bot remembers the messages it sees in a group. The context
  modes "last N" and "until separator" use them for whoever asks, also messages from
  before that person joined. In a group where that matters, do not let the bot read all
  messages.
- **Web access.** Search and opening pages are on by default for Gemini models. A model
  that reads a file or page can thus be led to open an address that the text names,
  with parts of the conversation in it. `/tools` turns this off.
