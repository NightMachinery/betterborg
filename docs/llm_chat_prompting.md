# LLM Chat Prompting

## Media profiles

Use `.media Spirited Away` or `.imdb Disco Elysium` in Chat or as part of a
guest mention. For a shared title the bot picks the most likely work from
the conversation and search results. Add a medium, year, season, or platform
to select a specific release. The profile keeps the format, mood and setting
on one line and leaves all plot details out. A linked ratings table puts IMDb
first when verified. Short bullets cover cast and standout credits, and up to
three source links appear at the end.
Exact screen time appears only when there is a reliable public source.
The complete profile appears together when the layout is ready.
The model and history export use the same media expansion. A standalone
lookup carries the complete instructions. Reply quotes use the first 120
characters of the expanded text, plus an ellipsis when shortened. Exports
reconstruct the conversation using the current prompt files.

The shortcut requests web search on compatible Gemini, OpenAI, Codex, and
Antigravity routes. When the model supplies no approved artwork, Chat looks
for a poster on the linked Rotten Tomatoes, IMDb, MyAnimeList, or Steam title
pages. It sends one inline poster when available and can try a fresh rich
reply if editing the placeholder rejects the artwork. Classic Markdown
shows the scores as linked bullets.
See [Telegram rich messages](https://core.telegram.org/bots/api#rich-messages).

## Language lessons

`.de` starts a German lesson: `.de Ich gehe nach Hause`, `.de How do I order a
coffee?`, or `.de` alone. The bot corrects the learner's sentences and answers in
simple German. Each German sentence comes with its IPA, a translation and the
meaning of every word. Everything else is in English, also when the learner writes
in another language, unless they ask for a different one.

The shortcut expands to `prompts/magic/language-lesson.md` in the user's message,
as `.teach` does. The lesson therefore stays on for later messages without `.de`
for as long as that message is in the context: the same topic, or the same reply
chain. Every `.de` the user types expands again, on purpose. A model shortcut
comes first: `.f .de Guten Morgen`.

While a `.de` message is in the context (`_has_lesson`), the request also differs
in two ways:

- **System prompt.** `chat/default.md` is left out, and `chat/rich-markdown.md`
  replaces `chat/telegram-markdown.md`. The default prompt tells the model to
  match the language of the last message, and that beat the lesson's own rule: a
  Persian message got Persian explanations in 6 of 6 replays, and in none of 12
  without the default prompt. A system prompt set by the user, chat or topic
  stays.
- **Delivery.** The finished answer is a rich message, so it can hold tables.
  While it is written, tables show as plain lines (`tg_format.classic_markdown`,
  through `util.convert_edits`), and that form stays if Telegram refuses the rich
  message or the answer is too long for one. A draft is sent in that form first,
  then turned rich.

Another language is one more line in `LESSON_LANGUAGES` in `llm_chat.py`, plus its
codes for the voice (`LESSON_SPEECH_LANGUAGE`) and the notes
(`LESSON_NOTES_LANGUAGE_CODE`).

### The 🔊 buttons

Under an answer with at least one lesson sentence, **🔊 Slowly** and **🔊 Normal
speed** send its German sentences as one voice message, each once, with a pause
after each. Nothing else is read: `lesson_speech.sentences` takes only the bold
lines that have a table of their own words below, from the message itself, so the
buttons also work after a restart.

- **Voice and key:** Gemini 3.8 Flash TTS in the voice set with the bot's voice
  setting. The person who presses pays, with their AI Studio key first and Vertex AI
  only after it, whatever `/geminiProvider` says.
- **Limits:** when every key is used up, Gemini 3.8 Flash-Lite TTS speaks with the
  same voice name, and the caption says so. When that is used up too, the bot says it in
  one line.
- **Kept sounds:** `~/.borg/llm_chat_media/lesson_speech.sqlite3` keeps each one for 180 days after
  its last use, 200 MB at most.
- **Style:** these models read their text word for word, instructions included. The
  pace therefore goes into `speech_metadata.style`, not into the text.
- The voice message is left out of the model's history. Answers in guest mode have no
  buttons.

### Lesson notes

For one account, the bot notes the words the learner asked about and the mistakes
the lesson corrected, so that a vocabulary game can bring them up again. It is off
for everybody unless the server's `~/.borg/llm_chat_config/llm_chat_config.json5` names that account:

```json5
lesson_notes_user: 123456789,
```

`lesson_notes.writer_for` is the only check: it gives that account a `Writer`, and
everybody else None. Only through a `Writer` can a model be asked for notes and the file
be written. The model that answers has no part in it and no tool for it. `/status` tells
that account that notes are kept and where.

- **File:** `~/.borg/lesson-notes/de.jsonl`, one per language, readable only by the
  bot's user. The bot only adds lines. The game fetches them itself; the bot never
  connects to it and learns nothing from it.
- **Line:** one JSON object per answer that has something to note, with `id`, up to 8
  `words` and up to 5 `mistakes`. `lesson_notes.Notes` has the fields. The `id` is the
  chat and message of the learner, so a second answer to one message counts once. In
  guest mode it is `guest-` and the id of the stored answer, since a guest chat is known
  by the account ids of the people in it.
- **A mistake** has what the learner said and the correction, each understandable without
  the lesson, and the `item` to practise: a word in dictionary form, or a point of
  grammar by a general name, such as `mit + Dativ`, so that the next mistake of the same
  sort gets the same name. `kind` is `vocab`, `phrase` or `grammar`, and `gloss` is the
  meaning or the rule. A mistake without an item is dropped. No field is longer than 60
  characters, where the game cuts.
- **Request:** after the answer is delivered, one background request to the cheapest
  model of the account (what Auto means for titles) reads the learner's own text and
  the answer, with `prompts/magic/lesson-notes.md`. If it fails, nothing is noted, and
  the bot's log says so without any text of the lesson.
- **No mistakes:** differences in capitals or punctuation alone, and spelling that
  differs only by umlauts or swapped letters, are dropped in code. The prompt covers
  the other slips.
- **Only the learner's own text:** their message, and the message it replies to if they
  wrote that too. A message of somebody else, a forwarded one, one sent through a bot and
  one without a known sender are left out, and the request says that the lesson was about
  such a message. Its words are noted if the learner asked about them; its mistakes are
  not. `lesson_notes.Question` holds the learner's side.
- **Mistakes are checked in code too:** one is kept only if the words of `said` are in the
  learner's own text. So mistakes in a picture are never noted.
- **Voice messages** count through the answer, which begins with what the bot heard, so
  that check does not apply to them, unless they reply to somebody else's message.
- **Guest mode:** the same account's lessons are noted in chats the bot is not in. Only
  the `from_id` of the message that called the bot says who the learner is. When another
  person in the chat calls the bot, also inside the learner's lesson, nothing is noted.

## Rich messages in history

Chat reconstructs Markdown from Telegram's rich blocks in model history,
reply quotes, and `/asfile` exports. This includes headings, lists, links,
and ratings tables. If Telegram sends a preview in a regular chat, Chat tries
to fetch the full message. When only the preview is available, the export marks
it as partial. Guest history uses the rich blocks included in the guest query.

## Prompt files and reloading

Repository prompts live in [`prompts/`](../prompts/), including the default
chat prompt, rendering and context instructions, magic shortcuts,
transcription, speech, title generation, and image instructions. Changes to
the Markdown take effect on the next request. Run-time user and chat prompts
continue to come from their settings.

Existing versioned shortcuts can read `prompts/legacy/<filename>.md` as a
repository override. They otherwise read `$NIGHTDIR/PE/<filename>.md`, so an
operator's external prompts and variants can stay private. Those files also
reload on their next use. The Python registry retains aliases and versions.

## Context metadata

`llm_chat` always appends a short context-metadata instruction to the effective system prompt. Injected sender metadata, reply quotes, media IDs, reaction summaries, and runtime context are model-visible grounding data, not wording or formatting to copy into final replies.

This instruction is appended for default, user-custom, and chat-custom system prompts so custom prompts do not accidentally make the model echo metadata labels such as `[Replying to ...]`.

## Bot usernames

The system prompt identifies the bot by its primary Telegram username and all
active additional usernames, deduplicated in profile order. It tells the model
that every listed name refers to itself. This context applies in private,
group and guest chats, including with custom system prompts; inactive aliases
are omitted. Username context can still be disabled with `include_username_p`.

Ordinary group activation also recognizes every active username, anywhere in
the message, case-insensitively and with complete mention boundaries. A leading
mention is stripped before parsing model shortcuts, including forms such as
`@alias: .f question`. Commands accept every active `/command@alias` suffix
and stay out of the conversational handler. Existing reply-activation modes,
forward filters and guest-answer echo filters still apply. Alias-only profiles
work without a primary username. Restart the bot after changing usernames.
