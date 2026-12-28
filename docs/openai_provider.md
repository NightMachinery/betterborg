# OpenAI Provider

`llm_chat` offers each GPT family once: **GPT Sol**, **GPT Astra** and the
hidden **GPT Luna**, stored as the provider-neutral ids
`openai/gpt-sol-latest`, `openai/gpt-astra-latest` and `openai/gpt-luna-latest`.
Each user's **OpenAI provider** decides which backend answers a request. Saved
models and per-model effort therefore survive a provider switch.

Code: `uniborg/openai_providers.py` (providers, routing, quota memory) and the
request path in `llm_chat_plugins/llm_chat.py` (`_route_request_model`).

## Providers

`/openaiProvider` shows a panel; `/openaiProvider <name>` switches directly.

- `openai` (the default): the user's OpenAI API key, set with `/setOpenAIKey`.
  Requests use the public Responses API through the same streaming code as
  Codex (`codex_util.stream_codex_response` with `api_key`), so web search and
  reasoning effort behave the same. When every OpenAI key the user may use is
  out of credit and they may use Codex, that message is retried on Codex. Unlike
  `auto-openai-first`, the next message tries the keys again.
- `codex`: the shared ChatGPT subscription, under the usual Codex access rules
  ([codex_models.md](codex_models.md)).
- `openrouter`: OpenRouter's router aliases `~openai/gpt-*-latest`, with the
  user's OpenRouter key. OpenRouter takes only low/medium/high effort, so
  `none` is sent as low and `xhigh`/`max` as high.
- `auto-openai-first`: the OpenAI key first. When a key runs out of credit, the
  same message is retried on Codex and the key is skipped for 72 hours.
- `auto-codex-first`: Codex first. When the Codex account hits its usage limit,
  the same message is retried on the OpenAI key, and Codex is skipped until the
  reset its error names (one hour when it names none). It also covers a Codex
  gate that is down (below).

A user on `openai` who has no OpenAI key yet is answered by Codex if they may
use it, else by OpenRouter if they have an OpenRouter key. Nobody with a
working backend is stranded behind a key prompt; with neither, the key prompt
appears. The answer carries a note pointing at `/setOpenAIKey` only when the
user chose `openai` themselves: a user still on the default (most Codex users,
whose saved Codex models migrated) is not reminded under every answer.

The OpenAI API is sent the slug the Codex alias of the family points at now
(`codex_aliases`). The two catalogs name models alike; only Codex's is read.

## Personal ChatGPT plan usage

The `codex` provider uses one account for all authorized users. For users who
want to pay for their own requests today, `/setOpenAIKey` and
`/openaiProvider openai` use OpenAI API billing. See the provider and key
fallback rules above.

The first option to test for a shared bot is native Codex sign-in with one
isolated [Codex App Server](https://learn.chatgpt.com/docs/app-server#authentication)
worker per linked Telegram user. A disposable worker obtained and cancelled a
ChatGPT device code without an app registration. Two local workers also
reported distinct account state from separate `CODEX_HOME` directories. A live
pilot still needs to verify sign-in, subscription usage, and `.i` delivery for
two linked users on the same bot.

**Personal ChatGPT plan** lets a Telegram user link their own Codex account
with a one-time code. It appears in `/openaiProvider` for linked users.
Betterborg sends HTTPS requests to the Codex backend with the caller's
credential. There is no local Codex process, workspace, terminal, MCP,
or client-side tool execution.

A personal Telegram bot is another deployment option for users who can run
their own process. A Betterborg runner could connect directly to Telegram and
use a local [Codex App Server](https://learn.chatgpt.com/docs/app-server#authentication)
with Codex-managed ChatGPT sign-in. The user would keep their credentials and
run the process on their own machine. Codex's [built-in image generation](https://learn.chatgpt.com/docs/image-generation)
uses the account's Codex allowance. A personal runner would need to verify
delivery of App Server image results to Telegram.

### Pilot setup

In the bot's private chat, send `/Codex_Login` (or tap **Connect ChatGPT** in
`/ChatGPT_Quickstart`). `/Codex_Login` opens a panel of your ChatGPT accounts;
tap **➕ Add account**, open the sign-in button in the browser and enter the
code from your private chat within 15 minutes. The bot edits the sign-in
message and selects your personal plan after you approve. If OpenAI requires
it, enable device-code authorization in ChatGPT security settings.
[Codex authentication](https://learn.chatgpt.com/docs/auth)

You can link several ChatGPT accounts. They form your personal pool: requests
use the first account that is not over its usage limit and move to the next
when it runs out, exactly like the bot's shared pool. The panel shows each
account's usage and lets you reorder or remove them. See
[Codex accounts](codex_pool.md).

Choose GPT Sol or GPT Astra in the quickstart and tap **Send a test message**.
The test sends one short prompt with low reasoning effort.
`/ChatGPT_Quickstart_fa` and `/ChatGPT_Login_fa` open the Farsi versions.

The provider shows reported input, cached and output tokens under each
answer. Image requests with `.i` and web search use OpenAI-hosted tools.
When one linked account reaches its limit, the request moves to your next
account; it fails only when all of them are spent.

Use `/ChatGPT_Logout` to disconnect all your accounts from Betterborg and
revoke their sign-ins. The panel's **✖ Remove** forgets one account in the bot
only; you can also revoke connections in ChatGPT settings.

Existing preview links keep working. `/ChatGPT_Preview_Login` opens the
original dynamic OAuth and loopback flow. This preview has a 48 KiB request
limit, supports text, and uses the
[Responses API](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference).
For API-key funded `.i` requests, a separate option would call the
[Images API](https://developers.openai.com/api/docs/guides/image-generation)
with the user's OpenAI project key. Eligible Pro and Business subscribers can
[claim API credits](https://developers.openai.com/api/docs/guides/chatgpt-api-credits)
that cover image generation and editing in the linked API organization.
If Betterborg adds coding sessions with workspace tools, use the
[Codex App Server integration](https://developers.openai.com/siwc/token-sharing-open-source/codex-app-server).

## Quota memory

`openai_providers.QuotaMemory` records two facts in Redis, so every process and
restart agrees (a process without Redis remembers in memory):

- An OpenAI key that answered `insufficient_quota` or
  `credit_balance_exhausted` (no credit left, not an ordinary rate limit; a
  prepaid balance reports the second, mid-stream), keyed by a hash of the key, for 72 hours. Everyone who
  uses that key, directly or shared, skips it together.
- That Codex is over its usage limit, until its reset: that is, every
  account of the shared pool is, and the reset is the earliest among them
  ([Codex accounts](codex_pool.md)). Each pool account's own limit is
  kept the same way. The Luna Reserve has its own meter and does not count.

Only the auto providers consult the memory when choosing a backend. If every
OpenAI key is marked spent and Codex is spent too, the key is tried anyway: the
credit may have been topped up. The panel's **Retry OpenAI now** button
forgets the user's spent keys at once.

A request moves to the other backend only when nothing has been streamed yet,
and the answer carries a note saying so. Codex and the OpenAI API take the same
history (text and images), so only the backend changes.

Both request paths, chat messages and guest answers (mentions in other chats),
fail over through one helper, `_generate_with_failover` in `llm_chat`. It moves
to the next key of the user's chain first (`key_sharing`), then to the other
backend. Guest answers used to start on the first key and stop there, so a
spent OpenAI key ended a guest answer with "OpenAI request failed" even on an
auto provider; only the next message, which found the key marked spent, went
to Codex. A chat answer streamed as a Telegram draft keeps streaming as a draft
across a retry, and its Stop button cancels whichever attempt is running.

## The Codex gate

A shared Codex account can be reached through a gate: a local server that holds
the login and passes requests on. A request counts as going through one when
its account's base URL (`codex_util._get_codex_auth`) is not OpenAI's own Codex
backend. As of 2026-12-26 every account talks to OpenAI directly, so none of
this applies yet.

On `auto-codex-first`, a request whose gate is down runs on the user's **own**
OpenAI key, in chat, guest answers and transcription. The answer says so,
because it costs that user money.

- **Down** means that the connection was refused, timed out or was lost, or that
  no HTTP answer came within `GATE_ANSWER_SECONDS` (60, upload included), and
  that nothing had been produced. After any output or tool call, the error is
  shown instead: a second run could repeat what the first one did.
- **A refusal is not down.** Any HTTP answer is shown as the error it is, and it
  ends the 60-second wait, so the SDK's own retries cannot run into it. A usage
  limit works as it does without a gate.
- **Only the user's own key.** Keys shared with the user and the admin share
  never stand in, and neither does an own key that is out of credit or turned
  off. Those users, and everyone on another provider setting, see "The bot's
  Codex gate is down."
- **Nothing is remembered.** No account is marked spent, so the next message
  tries the gate again. While a gate accepts and hangs, each message waits the
  full 60 seconds first.

A gate that sends its response headers and then stalls is caught only by the
SDK's read timeout of ten minutes.

## What stays on Codex

- The Luna Reserve (`.cr`), a Codex meter.
- Image generation (`.i`), a Codex tool. A GPT family selected with `.i` runs
  on its Codex model.
- Title models: a GPT family chosen as title model writes titles on Codex, or on
  the free default without Codex access, never on a paid key.

## Audio

GPT-6.3 Astra (released 2026-12-11) hears audio: OpenAI's audio guide says it
is the only model that does in the Responses API. So voice notes, audio files
and audio links reach GPT Astra once its alias points at 6.3 or newer, on the
backends that use the Responses API: Codex, an OpenAI key, and a
device-linked ChatGPT plan. Whether a model hears audio comes from the Codex
catalog: each entry lists `input_modalities`, and `codex_aliases` keeps them
with the alias that points at the entry. So a later Sol or Luna that hears
audio needs no code change. Until the catalog has been read (a pinned slug,
or aliases saved before 2026-12-13), `codex_aliases.AUDIO_INPUT_SINCE`
decides instead: Astra from 6.3 on.

Checked live on 2026-12-13: the Codex catalog lists `gpt-6.3-astra` with
`input_modalities: ["text", "image", "audio"]` (6.2 and 6 Astra: text and
image), and a Codex request with an Ogg Opus `input_audio` part was answered
correctly.

- Every backend reads the alias that the Codex catalog moves
  (`codex_aliases`), so if that catalog cannot be read, Astra stays on its old
  slug and hears nothing, even through an OpenAI key.
- Audio goes out as `{"type": "input_audio", "audio_url": "data:...;base64,..."}`.
  The API takes wav, mp3, m4a (`audio/mp4`), webm and ogg. Anything else
  (flac, raw AAC), and any file over the 50 MiB data-URL limit, is converted
  to mono Ogg Opus with ffmpeg first (`codex_util.responses_audio`).
- A recording may last 20 minutes; a request may carry 64 MiB of decoded
  audio, earlier turns included. Longer audio gets the API's error.
- OpenRouter gets no audio: its catalog listed no audio input for the GPT
  families (checked 2026-11-01), and its audio format is untested. A model
  that cannot hear still sends audio links to Gemini Flash (the audio URL
  fallback in `llm_chat`).

The STT bot's OpenAI GPT provider uses the same path; see
[stt_models.md](stt_models.md).

## Video

GPT-6.3 Astra (`codex_aliases.VIDEO_INPUT_SINCE`) sees videos in the chat and in
Transcribe. How depends on who pays (`gpt_video.Way`, code in `uniborg/gpt_video.py`):

- **With an OpenAI API key** the model has a tool,
  [`video_read`](https://developers.openai.com/api/docs/guides/tools-video-understanding),
  and asks for the parts of a video that it wants to see. The bot uses its client mode:
  it cuts the frames out of its own file with ffmpeg and sends them as JPEG.
- **On a ChatGPT subscription** (the shared Codex accounts or a user's own plan) the
  Codex backend refuses the tool: "Unsupported tool type: video_read", last on
  2026-12-28. There the bot sends pictures from the whole length of the video, each with
  its time: two per second, at most 32 in a request, of at most 1024 pixels a side
  (about 700 tokens each). A line under the answer says how many pictures the model saw
  and how far apart they are. What shows only between two of them is missed.
- **A preview login** (`/ChatGPT_Preview_Login`) has no room for pictures, so the model
  only hears the video, and the user is told.

If OpenAI refuses `video_read`, the same request goes out with pictures, and if it
refuses these, with the sound alone. The user is told each time. All attempts use the
same key or subscription, so a video never moves a request to another bill.

- **Sound** goes along whole, as `input_audio`, so that a transcript misses nothing.
  The API takes 20 minutes of it. In the chat, a model with the tool asks for the parts
  of a longer video that it wants to hear, 20 minutes in total; without it, the video is
  only seen. Transcribe refuses such a video and names Google AI Studio.
- **Limits** of one answer with the tool: 200 frames, 100 per read, 40 MB of frames, 30
  reads. The model is told when it reaches one, and answers with what it has. A 768x432
  frame costs about 400 input tokens, and every read is a request that repeats the
  earlier ones (mostly at the cached price).

**What OpenAI gets and keeps.** The file itself stays on the bot's disk: nothing is
uploaded to OpenAI's file storage, so no storage is used up and there is nothing to
delete. But the frames that the model asks for, or the pictures, and the sound are sent
to OpenAI. `store: false` only means that the response is not kept for later requests.
[By default](https://developers.openai.com/api/docs/guides/your-data) the API's abuse
monitoring logs, which can contain what was sent, are kept for up to 30 days, or longer
where the law requires it. Images are also scanned for child abuse material and may be
kept for a manual review. That page is about the API; for a subscription, the data
settings of the ChatGPT account apply.

**Checked live** on 2026-12-28 with synthetic clips of six seconds, whose codes were only
on the screen: the chat and Transcribe read them with an API key (`video_read`) and on
the shared subscription (pictures), also from a clip without sound.

## Migration

Settings saved with the Codex aliases (`openai-codex/gpt-*-latest`, and every
older Codex id) load as the neutral ids, effort included, and so follow the
provider default `openai`. Settings saved with OpenRouter's GPT Sol keep naming
OpenRouter explicitly; the picker no longer offers that entry.

## Shortcuts

`.c*` (Sol) and `.as*` (Astra), with their Persian aliases, select the GPT
families for everyone and run on the provider. `.cr` stays Codex-only.
