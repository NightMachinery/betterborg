# STT Models

Which provider and Gemini model the STT bot (`stt_plugins/stt.py`) transcribes
with. Each user picks a provider with `/provider` and a model with `/model`.
Provider metadata and the Vertex transport are in `uniborg/stt_providers.py`;
the common model menu and AI Studio calls are in `uniborg/stt_models.py`.

The call runs with the caller's selected provider and API key, so
whether a model works can depend on the key. A guest mention (in a chat the
bot is not in) uses the settings of the person who mentioned it. Existing
users keep Google AI Studio and their saved model choice.

## The transcription answer

Models other than the speech models answer with JSON: the transcript, an
output type and an optional error. The prompt is
`prompts/transcribe/transcribe.md` and the schema `TranscriptionResult`, both
in `stt_plugins/stt.py`.

### Visual descriptions: `/settings`

The schema can also hold a `visual_description` field
(`TranscriptionWithVisuals`, prompt addition `prompts/transcribe/visuals.md`).
Its purpose is to give the model a place for what a video shows, so that such
notes stay out of the transcript. Each user picks one of three modes in
`/settings` (private chat):

- **Off**, the default: the field is not requested. The transcript prompt
  alone forbids describing visuals. Newer models may not need the field; if
  transcripts start narrating scenes, switch to Hidden.
- **Hidden**: the field is requested and discarded.
- **Shown**: the field is requested and shown under the transcript as
  **Visuals:**, except when every file is audio, where it would be made up.

The mode applies to every provider (Gemini, Vertex, GPT, Antigravity) and to
guest transcriptions, which use the settings of the person who asked. The
field is capped in the prompt at three sentences per video: on 2026-12-14 a
model looped inside it until it hit its output limit. Saved settings from the
older "Discard audio-only visuals" switch are ignored, and its old buttons
point to `/settings`.

### Recovering malformed answers

`format_transcription` recovers what it can before it falls back to showing
the raw answer:

1. Control characters (raw newlines) inside strings are accepted.
2. A JSON object surrounded by other text is found and parsed.
3. An answer cut off after a complete `transcription` string shows that
   transcript as usual.
4. An answer cut off inside the transcript shows what it holds, with a
   note that it was cut off. A half-written escape at the end is dropped.

Only when no `transcription` string can be found is the raw answer shown.

## Provider and key setup

In a private chat, `/provider` shows the selected provider, its model, and
whether each provider has a saved key. Tap a provider with a saved key to
switch immediately. Tap one without a key to open setup, follow **Get API
key**, then send the key. The bot checks it with `countTokens`, saves it, and
only then switches. A failed check or cancellation preserves the old key and
provider. A saved key can later expire or lose model access; validation does
not guarantee that every transcription model is available.

**Manage API keys**, `/setGeminiKey [key]`, and `/setVertexKey [key]` update
keys without changing the selected provider. Setup deletes the submitted
message before checking the key, warns if deletion fails, and never displays
key values. Group commands direct users to private setup; an inline key sent
in a group is deleted on a best-effort basis and is not stored.

Google AI Studio uses its Gemini Developer API key. Vertex AI uses an
**Express-mode API key**, created through Vertex AI Studio. No project id,
region, service-account file or OAuth setup is required by the bot. The
providers use separate quota and billing, so switching is always explicit.
The bot does not infer a provider from the key's prefix.

Each provider remembers its own model choice. The provider, key and model
list are captured when a transcription job is prepared; changing settings
does not reroute an already prepared job. Retries, Auto fallbacks and Vertex
transcript filename generation stay on that job's provider.

The AI Studio admin key-rotation behavior is preserved. Vertex always uses
the caller's saved Vertex key.

## Large and long files

The model gets the whole video whenever it can (`uniborg/stt_media.py`):

1. **Up to 70 MB together** (`stt_models.REQUEST_MAX_BYTES`): the files travel inside the
   request, on AI Studio and on Vertex.
2. **Larger, on Google AI Studio**: the files are uploaded with the Gemini Files API
   (`uniborg/gemini_files.py`) and deleted right after the request, also when it fails or
   is cancelled. Google takes [2 GB per file and 20 GB per project](https://ai.google.dev/gemini-api/docs/files),
   at no cost, and deletes files after 48 hours if the bot could not. The SDK reads
   the file in pieces of 8 MB.
3. **Long videos**: above about 57 minutes in total (290 tokens a second) videos are sent at
   a [low media resolution](https://ai.google.dev/gemini-api/docs/media-resolution)
   (102 tokens a second), which fits about 2 hours and 40 minutes. The rates are the
   highest of the menu's models, at one frame per second; for Gemini 3 and later the
   default resolution of videos is already the low one.

Only the sound is sent, and a line under the transcript says why, when

- the videos are too long even at the low resolution (the longest go first),
- a file is above 2 GB, or in a format Google does not read, such as Matroska,
- the provider is Vertex AI and the files are above 70 MB, since it has no uploads,
- the upload fails, or
- the model takes no video at all: 3.5 Transcribe and Antigravity.

GPT Astra sees videos of up to 20 minutes, of any file size: with an OpenAI key the parts
that it asks for, on Codex or a ChatGPT plan up to 32 pictures ("Video" in
[openai_provider.md](openai_provider.md)).

A video without sound that cannot be sent is refused with the reason. If the sound
itself is above 70 MB, it is uploaded too, or made smaller where there are no uploads.

## Vertex AI models

Vertex offers Auto and every model: Flash Latest, Flash Lite Latest, 3.8, 3.7,
3.6 and 3.5 Flash, 3.5 and 3.1 Flash Lite, 3 Flash Preview, 2.5 Flash, 2.5 Flash
Lite and 3.5 Transcribe (checked 2026-10-16). Vertex itself lacks the `latest`
aliases, so the bot sends them as the newest Flash and Flash Lite it serves
(`stt_providers.resolve_model`; how those are found is in
[gemini_vertex_chat.md](gemini_vertex_chat.md)). Its Auto order is the newest
Flash and Flash Lite, then the speech model: 3.8 Flash, 3.5 Flash Lite, then
3.5 Transcribe, as of 2026-10-26. Transcribe is a fallback
for files with sound only: when no file is audio or video, Auto stops at Flash
Lite and reports its error. When Transcribe answers for a mix of audio and
images, the images are not sent to Flash Lite a second time (it has just
failed on them); the warning gives its error instead. An explicit model choice
uses that model alone.

Vertex calls the global Express endpoint directly with `x-goog-api-key` in a
header. Requests contain inline media and the transcription JSON schema.
HTTP clients are created inside the existing Gemini proxy context, including
key validation and filename generation. Upstream error bodies are replaced
with safe status descriptions before reaching error messages or logs.
Direct and guest transcriptions show these descriptions and next steps,
including for key-access failures.

Official references: [Express-mode setup and endpoints](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/start/express-mode/overview),
[Express-mode API methods](https://docs.cloud.google.com/gemini-enterprise-agent-platform/reference/express-mode/api-reference),
and [API-key client example](https://docs.cloud.google.com/vertex-ai/generative-ai/docs/samples/googlegenaisdk-vertexai-express-mode).

## Google AI Studio models

- **Auto**, the default: the fallthrough list `STT_MODELS` in
  `uniborg/constants.py`, which is `gemini/gemini-2.5-flash`, then
  `gemini/gemini-flash-lite-latest`. See "Auto" below.
- **Flash Latest** and **Flash Lite Latest**: Google's own aliases, which
  follow its newest Flash and Flash Lite (3.8 Flash and 3.5 Flash Lite on
  2026-10-01).
- **Versioned Flash models**: 3.8, 3.7, 3.6 and 3.5 Flash; 3.5 and 3.1 Flash
  Lite; 3 Flash Preview; 2.5 Flash and 2.5 Flash Lite.
- **3.5 Transcribe**, Google's dedicated speech-to-text model. See "The speech
  model" below.

Any choice other than Auto is used alone: transient errors are retried on
that model, but no other model is tried, and its last error is shown. When it
refuses the key (as 2.5 Flash does for new keys), the user is told to pick
another model.

Preferences are saved per user in the table `stt_preferences` of the API-key
database (`uniborg/stt_preferences.py`), which the chat bot shares: `provider`
selects the endpoint and `provider_models` maps each provider to a model id
or `auto`. The legacy `model` field remains readable and is maintained for
AI Studio. A saved model that its provider's menu no longer offers counts as
Auto. Older releases kept them in files under `~/.borg/stt_preferences/`; the bot
copies those when it starts, for users without a row, and leaves the files.

### What an admin can set

In the chat bot, a bot admin sees each roster user's transcription provider,
model and GPT backend in the detail panel of `/codexUsers`, and changes them with
**🎙 Transcribe**. A change applies to the user's next file. "no key" marks a
provider that would ask the user for a key first. Antigravity is not offered,
since it runs on an admin's own Google plan.

**Enable in Transcribe** lets the user transcribe on the shared Codex accounts
(`stt_enabled` in the roster). Until it is pressed, this follows the user's Codex
grant; afterwards the two are independent, so a user can have Codex in only one of
the bots. Enabling it for someone whose provider has no key also moves them to
OpenAI GPT, as they could not transcribe otherwise.

Two words used below: a **media model** is a general Gemini model, which gets
the bot's transcription prompt and a JSON schema, and reads audio, video and
images. The **speech model** is 3.5 Transcribe.

## Models the installed llm-gemini lacks

Media models are called through the `llm` library and its llm-gemini plugin,
which registers a fixed list of model ids. The server's llm-gemini (0.28.2)
stops at 2.5 Flash plus the two aliases, and newer releases need a newer `llm`,
which the Codex plugin may not support. So `load_media_model` builds a menu
model that llm-gemini does not know from llm-gemini's own `AsyncGeminiPro`
class, with schema support on. The class's constructor is the same in 0.28.2 and
0.32.

## The speech model

Gemini 3.5 Transcribe (generally available since 2026-08-26) works with the
free AI Studio keys the bot already uses. On the free tier Google may use the
data to improve its products, and on 2026-10-01 the free tier allowed only 3
requests a minute for this model. It differs from the media models:

- It takes audio and nothing else: an image, even with text, gets "Image input
  modality is not enabled for this model" (checked on Vertex, 2026-10-16).
  Voice notes (Ogg Opus) are sent as they
  are; other audio and the sound of videos are converted to mono Ogg Opus with
  ffmpeg.
- Files without sound (images, silent videos, audio ffmpeg cannot convert) go
  to the newest Flash Lite in a second call: `soundless_model` in
  `stt_providers.PROVIDERS`, Flash Lite Latest (on Vertex, the newest Flash
  Lite it serves). The reply puts a warning line
  between the speech transcript and Flash Lite's reading, which names both
  models and the number of files. When no file has sound, Transcribe is not
  called, and the reply is the warning and Flash Lite's reading alone. When the
  Flash Lite call fails, the speech transcript is still delivered and the
  warning says why the rest was not read; when nothing was heard, the failure
  is reported as any other STT error.
- It returns plain text: no speaker labels, emoji, translations or visual
  descriptions, which the media models' prompt asks for.
- It rejects a system instruction ("Developer instruction is not enabled for
  this model") and a JSON schema ("JSON mode is not enabled"), and ignores a
  text prompt.
- It answers generateContent with an `audioTranscription` part instead of a
  `text` part. llm-gemini reads only `text`, so through it the answer is empty.
  `stt_models.transcribe` therefore calls the REST API itself, with the key in
  the `x-goog-api-key` header, at the endpoint of the user's provider: Vertex
  takes the same request and answers the same way. Its HTTP client is made during the request, so
  `GEMINI_SPECIAL_HTTP_PROXY` applies to it as it does to llm-gemini.
- Several files go in one request and come back as one text, with no
  separator. One request per file would separate them, but would spend one
  request of the 3-a-minute allowance per file.

Google documents speaker diarization, timestamps and language hints for this
model only through its newer Interactions API (`transcription_config`). The
generateContent API rejects that field, and on 2026-10-01 the Interactions API
rejected the documented diarization option, so the bot uses neither.

## Auto

### Transient errors

A rate limit, overload or timeout (`_is_retriable_stt_error`) is retried up to
`STT_RETRIES_PER_MODEL` times on each model, `STT_RETRY_SLEEP` seconds apart,
before the next model in the list. The status message says so as it happens.

### Progress

A single request can take a minute or more on long media, and Google's
generateContent call reports nothing until it is done. So the status message
(`SttProgress`) shows the current step, such as "🎙 Transcribing with 3.8
Flash" or a retry, and re-shows it every `STT_PROGRESS_INTERVAL` (10) seconds
with the time since the job started. Steps are recorded without waiting for
Telegram, and a background task makes the edits, so a flood wait on the status
message never delays the transcription. Guest answers use the same status.

### Stopping a transcription

Reply `.stop` or `/stop` to a transcription request or its progress message to
cancel that job. In guest mode, replying to the progress message works without
another mention. Guest progress keeps a short `STT #…` marker so concurrent
jobs can be distinguished; the marker disappears from the final transcript.

Send `.stop` or `/stop` without a reply in the STT bot's private chat to cancel
all your running transcriptions, including jobs in guest and group chats. In
groups and guest chats, use a reply to select the job. Unknown or finished
replies never fall back to cancelling all jobs. Active username prefixes and
`/stop@alias` are accepted. Only the request's sender can cancel it.

Cancellation interrupts downloading, conversion, retries and model requests,
removes temporary files, and changes progress to "Transcription stopped."
The bot stops awaiting an API call; an upstream request already submitted may
still run and be billed. External task cancellation still propagates normally.

A live check on Vertex (2026-10-16, a 6-second spoken clip): 3.8 Flash took
12.5 s with the bot's prompt and schema, and 4.7 s with a one-line prompt and
no schema. Its thinking was 77 tokens; `thinkingLevel: low` saved under a
second, and 3.8 Flash rejects `minimal`.

### A model that refuses the key

Google closed Gemini 2.5 Flash to new API keys: for those it answers 404
"This model models/gemini-2.5-flash is no longer available to new users".
Retrying cannot help, so such a refusal (`_is_model_unavailable_error`) moves
to the next model at once, and the bot remembers it for that key:

- Redis key `borg:model_unavailable:<key hash>:<model>`, where the hash is the
  first 32 hex digits of the key's SHA-256 (`redis_util.api_key_hash`), never
  the key itself. Vertex hashes a provider-prefixed key to keep its cache
  separate from AI Studio while preserving existing AI Studio marks.
- It lasts `STT_MODEL_UNAVAILABLE_SECONDS` (30 days), and while it lasts that
  key skips the model without a call. Other keys still try it.
- When every model in the list has refused the key, all are tried again, so a
  stale mark cannot leave a key with nothing.

So keys that can still use 2.5 Flash keep it, and new keys use Flash Lite
Latest. When Google shuts 2.5 Flash off for everyone, every key falls through
the same way.

The transcript log (`~/.borg/stt/log/<user id>/`) records the model that
answered, not the first one tried.

## OpenAI GPT

The **OpenAI GPT** provider transcribes with GPT Astra, which hears audio from
GPT-6.3 Astra on (see "Audio" in [openai_provider.md](openai_provider.md)).
Its `/model` menu has Auto and GPT Astra, which are the same thing. While the
alias still points at an older Astra, a file with sound is refused before any
request is made.

- **Where it runs.** `/openaiProvider` in the STT bot offers chat's backends
  except OpenRouter: the user's OpenAI key, Codex (for users with Codex
  access in Transcribe, see "What an admin can set"), the personal ChatGPT
  plan, and the two Auto orders. The choice is saved apart from chat's, as
  `openai_provider` in the STT preferences. The default is chat's: the
  OpenAI key, or Codex when there is no key and the user has access, with a
  note under the transcript saying so.
- **Keys.** The OpenAI key is the one the chat bot saves (`llm_db`, service
  `openai`), so `/setOpenAIKey` in either bot sets it. Shared keys and the
  admin share apply as in chat (`key_sharing.chain`). A key out of credit is
  remembered in the Redis quota memory chat uses, and the next key or the
  fallback backend answers. A key that is rejected or rate limited hands over to the
  next key only, not to Codex. A line under the transcript tells of each such move.
  While the Codex gate is down, only the user's own
  key stands in (see "The Codex gate" in
  [openai_provider.md](openai_provider.md)). The ChatGPT plan is connected in the chat bot
  with `/ChatGPT_Login`.
- **Request.** One Responses request with the transcription prompt, the JSON
  schema written into the instructions (`prompts/transcribe/json-format.md`,
  as for Antigravity), each file's sound as `input_audio` (ffmpeg converts
  non-Ogg audio and the sound of videos to Ogg Opus) and images as
  `input_image`. With an OpenAI key, the model also sees the videos; through Codex or
  a ChatGPT plan it only hears them (see "Video" in
  [openai_provider.md](openai_provider.md)). Reasoning effort is `low`.
- **No retries.** Unlike Auto on the Gemini providers, a failed GPT request
  is not retried on another model.

## Not offered

Google Cloud's Chirp 3 was considered and left out. It refuses API keys: it
needs a Google Cloud project with billing and a service account. It has no
free tier ($0.016 a minute), its synchronous API takes at most 60 seconds of
audio, and its Persian support is a preview without speaker separation.
OpenRouter also resells it (`google/chirp-3`) at the same price, which would
need only an OpenRouter key.
