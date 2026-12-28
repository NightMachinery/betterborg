from icecream import ic
from uniborg import util
from uniborg import llm_util
from uniborg import llm_db
from uniborg import guest_util, media_lookup, username_util
from uniborg import redis_util
from uniborg import vertex_latest
from uniborg import tg_compat
from uniborg import tg_format
from uniborg import tg_raw
from uniborg import callback_util
from uniborg import bot_util
from uniborg import prompts, stt_models
from uniborg import antigravity, antigravity_telegram
from uniborg import gemini_files, stt_media, stt_preferences, stt_providers
from uniborg import (
    chatgpt_plan,
    codex_aliases,
    codex_util,
    key_sharing,
    key_usage,
    llm_chat_config,
)
from uniborg import openai_providers
from uniborg import ffmpeg, redaction, request_limits
from uniborg.constants import (
    GPT_ASTRA,
    GEMINI_FLASH_LATEST,
    GEMINI_STT_LATEST,
    STT_FILE_LENGTH_THRESHOLD,
    STT_FILE_ONLY_LENGTH_THRESHOLD,
    GEMINI_STT_ROTATE_KEYS_P,
    ADMIN_ONLY_COMMAND_IGNORED,
    STT_MODELS,
    STT_MODEL_UNAVAILABLE_SECONDS,
    STT_RETRIES_PER_MODEL,
    STT_RETRY_SLEEP,
    STT_RETRY_MAX_DELAY,
)
import os
import llm
import httpx
import uuid
import asyncio
import contextlib
from contextvars import ContextVar
import json
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path
from telethon import errors, events
from telethon.extensions import markdown as telethon_markdown
from telethon.tl.types import (
    MessageMediaUnsupported,
    MessageMediaWebPage,
)
from pydantic import BaseModel, Field
from typing import Any, List, Optional
from dataclasses import dataclass, field, replace

# --- Bot Commands Registration ---
BOT_COMMANDS = [
    {"command": "start", "description": "Onboard and set API key"},
    {"command": "help", "description": "Show help and instructions"},
    {"command": "setgeminikey", "description": "Set or update your Gemini API key"},
    {"command": "setvertexkey", "description": "Set or update your Vertex AI API key"},
    {"command": "setopenaikey", "description": "Set or update your OpenAI API key"},
    {
        "command": "provider",
        "description": "Choose AI Studio, Vertex AI, OpenAI GPT or Google Antigravity",
    },
    {"command": "openaiprovider", "description": "Choose where GPT transcription runs"},
    {
        "command": "antigravity",
        "description": "Use Google Antigravity for transcription (admins)",
    },
    {
        "command": "antigravity_login",
        "description": "Connect Google Antigravity in DM (admins)",
    },
    {"command": "model", "description": "Choose the transcription model"},
    {"command": "settings", "description": "Configure transcription output"},
    {"command": "stop", "description": "Stop a transcription, or all yours privately"},
]
KNOWN_STRICT_COMMANDS = {
    "/rotatekeys"
}  # Undocumented admin-only command; do not add to help.

# Antigravity remains restricted to explicitly allowlisted Telegram user IDs.
ANTIGRAVITY_STT_GROUPS = True
ANTIGRAVITY_STT_GUESTS = True

# A guest answer has no stable message id that the bot can use. Its progress
# carries a random job marker so a reply can select one concurrent request.
STT_STOPPED = "⏹ Transcription stopped."
STT_NO_MATCH = "No matching transcription of yours is running."
STT_REPLY_TO_STOP = "Reply .stop or /stop to the transcription or its progress message."
_GUEST_STT_MARKER = re.compile(r"(?m)^STT #([0-9a-f]{12})\s*$")


@dataclass
class ActiveStt:
    event: Any
    task: asyncio.Task
    query: guest_util.GuestQuery | None = None
    token: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status_message: Any = None
    stop_requested: bool = False

    def progress_text(self, text: str) -> str:
        if self.query is None:
            return text
        return f"{text}\n\nSTT #{self.token}\nReply /stop to cancel."

    def cancel(self) -> bool:
        if self.task.done() or self.stop_requested:
            return False
        self.stop_requested = True
        self.task.cancel()
        return True


_active_stt: dict[str, ActiveStt] = {}
_current_stt: ContextVar[ActiveStt | None] = ContextVar("current_stt", default=None)


@contextlib.asynccontextmanager
async def _track_stt(request: ActiveStt):
    _active_stt[request.token] = request
    context = _current_stt.set(request)
    try:
        yield request
    except asyncio.CancelledError:
        if not request.stop_requested:
            raise
        try:
            if isinstance(request.status_message, guest_util.GuestAnswerMessage):
                await request.status_message.finalize(text=STT_STOPPED)
            elif request.status_message is not None:
                await _show_stt_status(request.status_message, STT_STOPPED)
            else:
                await request.event.reply(STT_STOPPED)
        except Exception:
            logger.exception("Could not show stopped STT request %s", request.token)
    finally:
        _active_stt.pop(request.token, None)
        _current_stt.reset(context)


def _is_stt_stop_text(text: str | None) -> bool:
    text = (text or "").strip()
    names = username_util.active_usernames(getattr(borg, "me", None))
    addressed = guest_util.text_after_leading_mention(text, username=names)
    if addressed is not None:
        text = addressed.strip()
    suffix = username_util.username_pattern(names)
    return (
        re.fullmatch(
            rf"(?:\.stop|/stop(?:@{suffix})?)(?:\s+@{suffix})?", text, re.IGNORECASE
        )
        is not None
    )


def _own_stt_requests(caller_id, *, chat_id=None) -> list[ActiveStt]:
    return [
        request
        for request in _active_stt.values()
        if request.event.sender_id == caller_id
        and (chat_id is None or request.event.chat_id == chat_id)
        and not request.task.done()
        and not request.stop_requested
    ]


def _guest_stt_targets(query) -> list[ActiveStt]:
    targets = []
    for request in _own_stt_requests(
        query.caller_id, chat_id=f"guest:{query.thread_key}"
    ):
        if request.query is None:
            continue
        trigger = guest_util.fingerprint_of(request.query.trigger)
        for reference in query.references:
            marker = request.token in _GUEST_STT_MARKER.findall(reference.message or "")
            seen = guest_util.find_seen(
                (
                    [{"caller_id": query.caller_id, "seen": [trigger.to_json()]}]
                    if trigger is not None
                    else []
                ),
                guest_util.fingerprint_of(reference),
                caller_id=query.caller_id,
            )
            if marker or seen is not None:
                targets.append(request)
                break
    return targets


def _stop_stt_requests(requests) -> str:
    count = sum(request.cancel() for request in requests)
    if not count:
        return STT_NO_MATCH
    return f"⏹ Stopping {count} transcription{'s' if count != 1 else ''}."


# --- Pydantic Schema and Prompt for Transcription ---


class TranscriptionResult(BaseModel):
    """The synthesized processing result for ALL provided media files."""

    transcription: str = Field(
        description="The combined verbatim audio transcription or OCR text from all files. Separate content from different files with '---'. Empty if no speech/text is found."
    )
    output_type: str = Field(
        "none",
        description="The dominant output type. One of: 'transcript' (if any audio/video), 'ocr' (if only images), or 'none'.",
    )
    error_message: Optional[str] = Field(
        None,
        description="If processing failed entirely, provide a brief error message here.",
    )


class TranscriptionWithVisuals(TranscriptionResult):
    """The result with a field for what videos show, kept out of the transcript."""

    visual_description: Optional[str] = Field(
        None,
        description="For video(s) ONLY, a short combined narrative of the key visual scenes: at most three sentences per video. MUST be null otherwise.",
    )


#: The `/settings` choice for the visual description field.
VISUALS_OFF = "off"
VISUALS_HIDDEN = "hidden"
VISUALS_SHOWN = "shown"
VISUALS_MODES = (VISUALS_OFF, VISUALS_HIDDEN, VISUALS_SHOWN)
VISUALS_DEFAULT = VISUALS_OFF


@dataclass(frozen=True)
class TranscribeAsk:
    """The prompt and JSON schema a media model transcribes with."""

    prompt: str
    schema: type


def transcribe_ask(visuals: str = VISUALS_DEFAULT) -> TranscribeAsk:
    """What to ask a media model for, under the VISUALS mode."""
    prompt = prompts.read("transcribe/transcribe")
    if visuals == VISUALS_OFF:
        return TranscribeAsk(prompt=prompt, schema=TranscriptionResult)
    if visuals in (VISUALS_HIDDEN, VISUALS_SHOWN):
        return TranscribeAsk(
            prompt=f"{prompt}\n{prompts.read('transcribe/visuals')}",
            schema=TranscriptionWithVisuals,
        )
    raise ValueError(f"Unknown visuals mode: {visuals!r}")


# --- New System Prompt for a Single, Synthesized JSON Output ---


# Set this as the active prompt

# Route llm-library Gemini calls through GEMINI_SPECIAL_HTTP_PROXY (no-op if unset).
llm_util.install_llm_gemini_proxy_patch()


# --- Core Transcription Logic ---


def get_effective_gemini_api_key(user_id: int) -> str | None:
    return llm_db.get_gemini_api_key(
        user_id=user_id,
        rotate_keys_p=GEMINI_STT_ROTATE_KEYS_P,
        service="gemini",
        scope="stt",
    )


def get_provider_key(user_id: int, provider: str | None = None) -> str | None:
    provider = provider or get_provider_choice(user_id)
    if provider == stt_providers.ANTIGRAVITY:
        return (
            provider
            if util.is_admin_by_id(user_id) and antigravity.linked(user_id)
            else None
        )
    if provider == stt_providers.GEMINI:
        return get_effective_gemini_api_key(user_id)
    return llm_db.get_api_key(user_id=user_id, service=provider)


#: OpenAI keys out of credit and a spent Codex account, shared with chat.
OPENAI_QUOTA = openai_providers.QuotaMemory(get_redis=redis_util.get_redis)


async def _codex_access(event) -> bool:
    """Whether EVENT's sender may use Codex here, as `/codexUsers` decides it."""
    try:
        return await llm_chat_config.can_use_codex_stt(
            event, llm_chat_config.load_config()
        )
    except Exception:
        logger.exception("STT: could not check Codex access")
        return False


async def _provider_ready(event, provider: str) -> bool:
    """Whether EVENT's sender can transcribe with PROVIDER without a new key."""
    user_id = event.sender_id
    if get_provider_key(user_id, provider):
        return True
    if provider != stt_providers.OPENAI:
        return False
    if get_openai_backend(user_id) == openai_providers.CHATGPT_PLAN:
        return chatgpt_plan.linked(user_id)
    #: As in chat, a user without a key falls back to Codex.
    codex_access = await _codex_access(event)
    keys = key_sharing.chain(
        user_id, "openai", codex_access=codex_access, own_key=_own_api_key
    )
    return bool(keys) or codex_access


def _own_api_key(user_id: int, service: str) -> str | None:
    return llm_db.get_api_key(user_id=user_id, service=service)


def _antigravity_stt_access_error(event):
    if getattr(event, "is_guest", False):
        allowed = ANTIGRAVITY_STT_GUESTS
    elif getattr(event, "is_private", False):
        if antigravity.private_admin(event):
            return None
        allowed = False
    else:
        allowed = ANTIGRAVITY_STT_GROUPS and getattr(event, "is_group", False)
    user_id = getattr(event, "sender_id", None)
    if (
        getattr(event, "out", False)
        or type(user_id) is not int
        or user_id <= 0
        or not util.is_admin_by_id(user_id)
    ):
        return "Antigravity transcription is available to bot admins."
    if not allowed:
        return "Antigravity transcription is available in this bot’s DM."
    return None


# Retry config lives in uniborg/constants.py:
#   STT_MODELS            — Auto's ordered model list; first is default, rest are fallbacks
#   STT_RETRIES_PER_MODEL — attempts per model before cycling to the next
#   STT_RETRY_SLEEP       — base sleep between attempts (seconds)
#   STT_RETRY_MAX_DELAY   — upper cap on sleep (seconds)


def _is_retriable_stt_error(exception) -> bool:
    """Whether an error from the transcription call is transient and worth retrying.

    Retries upstream-capacity / rate-limit style errors. Does NOT retry permanent
    failures (proxy restriction, unknown model, bad request, auth).
    """
    # Permanent: never retry (proxy gate and other user-facing permanent failures).
    if isinstance(exception, llm_util.TelegramUserReplyException):
        return False

    if isinstance(
        exception,
        (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError),
    ):
        return True

    text = str(exception).lower()
    retriable_markers = (
        "high demand",
        "overloaded",
        "try again later",
        "temporarily",
        "rate limit",
        "resource_exhausted",
        "quota",
        "429",
        "503",
        "500",
        "unavailable",
        "deadline",
        "timeout",
        "timed out",
        "connection",
        "readerror",
        "remoteprotocolerror",
    )
    return any(marker in text for marker in retriable_markers)


def _is_model_unavailable_error(exception) -> bool:
    """Whether the API refused the model itself for this key.

    Google answers 404 "This model models/gemini-2.5-flash is no longer
    available to new users" once a model is closed to new keys. Retrying the
    model cannot help, but the next one may work.
    """
    text = str(exception).lower()
    return "no longer available" in text or "is not found for api version" in text


async def _model_unavailable_p(
    api_key: str, model_name: str, provider="gemini"
) -> bool:
    scope = api_key if provider == "gemini" else f"{provider}:{api_key}"
    key = redis_util.model_unavailable_key(redis_util.api_key_hash(scope), model_name)
    return await redis_util.get_and_renew(key, renew=False) is not None


async def _mark_model_unavailable(
    api_key: str, model_name: str, provider="gemini"
) -> None:
    scope = api_key if provider == "gemini" else f"{provider}:{api_key}"
    key = redis_util.model_unavailable_key(redis_util.api_key_hash(scope), model_name)
    await redis_util.set_with_expiry(
        key, "1", expire_seconds=STT_MODEL_UNAVAILABLE_SECONDS
    )


async def _show_stt_status(status_message, text: str) -> None:
    request = _current_stt.get()
    if request is not None:
        text = request.progress_text(text)
    try:
        await util.edit_message(
            status_message,
            text,
            parse_mode="md",
            link_preview=False,
        )
    except Exception:
        pass  # Progress edit is best-effort.


#: Seconds between re-showing the status with the time elapsed.
STT_PROGRESS_INTERVAL = 10.0


def _format_elapsed(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"


class SttProgress:
    """The status message: the current step, re-shown with the time elapsed.

    `show` never waits for Telegram, so a flood wait on the status message
    cannot hold up the transcription. Edits happen only inside `async with`;
    without a status message, steps are only remembered.
    """

    def __init__(
        self,
        status_message=None,
        *,
        italics_marker: str = "__",
        interval: float = STT_PROGRESS_INTERVAL,
        clock=time.monotonic,
        show_status=None,
    ):
        self.status_message = status_message
        self.italics_marker = italics_marker
        self.interval = interval
        self.clock = clock
        self.show_status = show_status or _show_stt_status
        self.step = None
        self.started = clock()
        self._changed = asyncio.Event()
        self._task = None

    def show(self, step: str) -> None:
        self.step = step
        self._changed.set()

    def render(self) -> str:
        elapsed = self.clock() - self.started
        suffix = f" {_format_elapsed(elapsed)}" if elapsed >= 1 else ""
        marker = self.italics_marker
        return f"{marker}{self.step}…{suffix}{marker}"

    async def _run(self) -> None:
        while True:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._changed.wait(), self.interval)
            self._changed.clear()
            if self.step is not None:
                await self.show_status(self.status_message, self.render())

    async def __aenter__(self):
        if self.status_message is not None:
            self._task = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *exc_info):
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        return False


@dataclass
class SttAnswer:
    #: The model that answered.
    model_name: str
    #: Its answer: JSON from a media model, plain text from a speech model.
    raw: str
    #: Files a speech model could not hear (images, silent videos).
    silent: list = field(default_factory=list)
    #: Whether a speech model had any file with sound to transcribe.
    heard: bool = True
    #: The models that failed before this one answered, with their last error.
    failed: dict = field(default_factory=dict)


async def _transcribe_with_retry(
    *,
    models: List[str],
    attachments,
    api_key,
    progress: Optional[SttProgress] = None,
    provider: str = "gemini",
    visuals: str = VISUALS_DEFAULT,
    uploads=(),
    low_resolution: bool = False,
) -> SttAnswer:
    """Transcribes ATTACHMENTS with the first of MODELS that answers.

    Each model gets STT_RETRIES_PER_MODEL attempts on transient errors before
    the next one is tried. Sleeps STT_RETRY_SLEEP seconds between every attempt
    (capped at STT_RETRY_MAX_DELAY). Shows each attempt and retry on PROGRESS.
    progress. A user's explicit choice is a list of one, so nothing else is
    tried. A speech model after the first only transcribes files with sound;
    with none, it is not tried.

    A model that refuses the API key is skipped at once, and for that key it
    stays skipped for STT_MODEL_UNAVAILABLE_SECONDS. When it was the last
    model, `SttModelRefusedError` says so.

    A media model reads UPLOADS, the uploaded copies of ATTACHMENTS, if any, and
    sees videos at LOW_RESOLUTION if so.

    Raises on the last failure.
    """
    ask = transcribe_ask(visuals)
    models_to_try = list(models)
    available = [
        name
        for name in models_to_try
        if not await _model_unavailable_p(api_key, name, provider)
    ]
    #: When every model refused this key before, try them all again.
    models_to_try = available or models_to_try
    if not any(stt_models.has_sound(attachment) for attachment in attachments):
        models_to_try = [
            name
            for index, name in enumerate(models_to_try)
            if index == 0 or not stt_models.is_speech_model(name)
        ]
    progress = progress or SttProgress()
    failed = {}

    total_attempts = len(models_to_try) * STT_RETRIES_PER_MODEL
    global_attempt = 0
    last_exception = None
    sound = None

    for current_idx, current_model_name in enumerate(models_to_try):
        speech_model = None
        if stt_models.is_speech_model(current_model_name):
            speech_model = stt_models.model_for_id(current_model_name)
        elif provider == stt_providers.GEMINI:
            try:
                current_model = stt_models.load_media_model(current_model_name)
            except Exception as e:
                print(
                    f"STT: could not load model {current_model_name!r}: "
                    f"{redaction.describe(e, secrets=(api_key,))}"
                )
                last_exception = failed[current_model_name] = e
                global_attempt += STT_RETRIES_PER_MODEL
                continue
        model_label = stt_models.label_for(current_model_name)
        if speech_model is not None and sound is None:
            progress.show(f"🎙 Converting audio for {model_label}")
            try:
                sound = await stt_models.audio_inputs(attachments)
            except stt_models.NoSoundError:
                if current_idx > 0:
                    #: A fallback with nothing to hear; the last error stands.
                    global_attempt += STT_RETRIES_PER_MODEL
                    continue
                return SttAnswer(
                    model_name=current_model_name,
                    raw="",
                    silent=list(attachments),
                    heard=False,
                )
        next_model_name = (
            models_to_try[current_idx + 1]
            if current_idx + 1 < len(models_to_try)
            else None
        )
        next_label = stt_models.label_for(next_model_name) if next_model_name else None

        for model_attempt in range(1, STT_RETRIES_PER_MODEL + 1):
            global_attempt += 1
            attempt = (
                f" (attempt {global_attempt}/{total_attempts})"
                if global_attempt > 1
                else ""
            )
            progress.show(f"🎙 Transcribing with {model_label}{attempt}")
            try:
                if speech_model is not None:
                    text = await stt_models.transcribe(
                        speech_model,
                        audio=sound.audio,
                        api_key=api_key,
                        models_url=stt_providers.PROVIDERS[provider].api_base,
                    )
                    return SttAnswer(
                        model_name=current_model_name,
                        raw=text,
                        silent=sound.silent,
                        failed=failed,
                    )
                if provider == stt_providers.VERTEX or uploads or low_resolution:
                    text = await stt_providers.transcribe_google(
                        model=current_model_name,
                        attachments=attachments,
                        key=api_key,
                        prompt=ask.prompt,
                        schema=ask.schema,
                        provider=provider,
                        uploads=uploads,
                        low_resolution=low_resolution,
                    )
                    return SttAnswer(
                        model_name=current_model_name, raw=text, failed=failed
                    )
                response = await current_model.prompt(
                    prompt=ask.prompt,
                    attachments=attachments,
                    schema=ask.schema,
                    key=api_key,
                    temperature=0,
                )
                return SttAnswer(
                    model_name=current_model_name,
                    raw=await response.text(),
                    failed=failed,
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                last_exception = failed[current_model_name] = e
                if _is_model_unavailable_error(e):
                    await _mark_model_unavailable(api_key, current_model_name, provider)
                    if next_model_name is None:
                        raise SttModelRefusedError(
                            f"{model_label} is not available for this API key. "
                            "Choose another model with /model."
                        ) from e
                    #: This model's remaining attempts are skipped.
                    global_attempt += STT_RETRIES_PER_MODEL - model_attempt
                    print(
                        f"STT: {current_model_name} refused this API key "
                        f"({redaction.describe(e, secrets=(api_key,))}); switching to {next_model_name}."
                    )
                    progress.show(
                        f"{model_label} is not available for this API key; "
                        f"switching to {next_label}"
                    )
                    break
                if not _is_retriable_stt_error(e):
                    raise

                is_last = global_attempt >= total_attempts
                if is_last:
                    raise

                delay = min(STT_RETRY_SLEEP, STT_RETRY_MAX_DELAY)
                switching = model_attempt >= STT_RETRIES_PER_MODEL

                print(
                    f"STT: attempt {global_attempt}/{total_attempts} "
                    f"(model={current_model_name}, try={model_attempt}/{STT_RETRIES_PER_MODEL}) "
                    f"failed ({redaction.describe(e, secrets=(api_key,))}); "
                    + (
                        f"switching to {next_model_name} after {delay:.0f}s."
                        if switching
                        else f"retrying in {delay:.0f}s."
                    )
                )
                if switching:
                    progress.show(
                        f"High demand on {model_label} — switching to {next_label} "
                        f"({global_attempt}/{total_attempts}), waiting {delay:.0f}s"
                    )
                else:
                    progress.show(
                        f"High demand — retrying with {model_label} "
                        f"({global_attempt}/{total_attempts}), waiting {delay:.0f}s"
                    )
                await asyncio.sleep(delay)

    if last_exception is not None:
        raise last_exception
    raise SttModelLoadError("No STT model could be tried.")


class SttRequestError(Exception):
    """A request that cannot be transcribed; the message is for the user."""


class MissingSttKeyError(SttRequestError):
    pass


class SttModelRefusedError(SttRequestError):
    """The last model to try refused the API key."""


class SttModelLoadError(Exception):
    """Loading the model failed unexpectedly; the cause is chained."""


# --- Model choice ---
#: Each user's choice from /model: a model id, or `stt_models.AUTO`.

PREFERENCES = stt_preferences.SttPreferences()


def _save_preference(save, user_id: int, value: str) -> None:
    try:
        save(user_id, value)
    except stt_preferences.PreferencesError as exc:
        raise SttRequestError(str(exc)) from exc


def get_model_choice(user_id: int) -> str:
    """USER_ID's model, or Auto when they chose none or one no longer offered."""
    return PREFERENCES.model(user_id)


def set_model_choice(user_id: int, choice: str) -> None:
    _save_preference(PREFERENCES.set_model, user_id, choice)


def get_provider_choice(user_id: int) -> str:
    return PREFERENCES.provider(user_id)


def set_provider_choice(user_id: int, provider: str) -> None:
    _save_preference(PREFERENCES.set_provider, user_id, provider)


def get_openai_backend(user_id: int) -> str:
    """USER_ID's `/openaiProvider` choice, chat's default when unset."""
    return PREFERENCES.openai_backend(user_id)


def openai_backend_chosen(user_id: int) -> bool:
    return PREFERENCES.openai_backend_chosen(user_id)


def set_openai_backend(user_id: int, backend: str) -> None:
    _save_preference(PREFERENCES.set_openai_backend, user_id, backend)


def get_visuals_mode(user_id: int) -> str:
    choice = PREFERENCES.data(user_id).get("visuals")
    return choice if choice in VISUALS_MODES else VISUALS_DEFAULT


def set_visuals_mode(user_id: int, mode: str) -> None:
    if mode not in VISUALS_MODES:
        raise ValueError(f"Unknown visuals mode: {mode!r}")
    _save_preference(
        lambda uid, value: PREFERENCES.set(uid, visuals=value), user_id, mode
    )


@dataclass
class SttJob:
    """A transcription that passed its checks: the key, models and files."""

    #: The models to try, in order: Auto's list, or the user's choice alone.
    models: List[str]
    api_key: str
    attachments: list
    provider: str = stt_providers.GEMINI
    #: For a GPT model: whether the sender may use Codex, and their backend.
    codex_access: bool = False
    openai_backend: str = openai_providers.DEFAULT
    #: The `/settings` visuals mode.
    visuals: str = VISUALS_DEFAULT
    #: `gemini_files.UploadedFile`s, when the files are too large for a request.
    uploads: tuple = ()
    #: Whether the model sees videos at a low resolution, as they are long.
    low_resolution: bool = False

    def sees_video(self) -> bool:
        """Whether the first model takes videos, not only their sound."""
        return self.provider in (
            stt_providers.GEMINI,
            stt_providers.VERTEX,
        ) and not stt_models.is_speech_model(self.models[0])

    def reads_video_here(self) -> bool:
        """Whether the model reads the videos from this disk (`gpt_video`)."""
        return self.provider == stt_providers.OPENAI and codex_util.sees_video(
            self.models[0]
        )

    def request_bytes(self) -> int:
        """The bytes of the files that the bot holds in memory for its request."""
        if self.uploads:
            return 0
        return stt_models.total_size(
            each
            for each in self.attachments
            if not (self.reads_video_here() and stt_media.is_video(each) and each.path)
        )

    def shows_visuals(self, attachments=None) -> bool:
        """Whether to show the visual description for ATTACHMENTS (default: all)."""
        return self.visuals == VISUALS_SHOWN and not _audio_only(
            self.attachments if attachments is None else attachments
        )


@dataclass
class Transcription:
    #: Markdown for the user.
    text: str
    #: What the model returned, for the log.
    raw: str
    #: The model that answered.
    model_name: str = ""
    #: Why that model took only the sound of videos, if it is one that does.
    sound_only: Optional[str] = None


def prepare_stt_job(
    cwd,
    *,
    user_id: int,
    model_choice: Optional[str] = None,
    codex_access: bool = False,
) -> SttJob:
    """Checks the key, the model and the files in CWD before any status message.

    MODEL_CHOICE defaults to the user's own (`get_model_choice`). CODEX_ACCESS
    lets a GPT model run without an OpenAI key; its route is chosen when the
    job runs.

    Raises `MissingSttKeyError`, `SttRequestError` (with a message for the
    user) or `SttModelLoadError`.
    """
    provider = get_provider_choice(user_id)
    api_key = get_provider_key(user_id, provider)
    if provider == stt_providers.OPENAI:
        api_key = api_key or ""
    elif not api_key:
        if provider == stt_providers.ANTIGRAVITY:
            raise SttRequestError(antigravity.CONNECT_NEEDED)
        raise MissingSttKeyError(
            f"No {stt_providers.PROVIDERS[provider].label} API key is set."
        )
    if model_choice is None:
        model_choice = get_model_choice(user_id)
    model_choice = stt_providers.normalize_model(provider, model_choice)
    models = [
        stt_providers.resolve_model(provider, model)
        for model in stt_models.models_for_choice(
            model_choice,
            auto=stt_providers.PROVIDERS[provider].auto_models or STT_MODELS,
        )
    ]
    first = models[0]
    if provider == stt_providers.GEMINI and not stt_models.is_speech_model(first):
        try:
            model = stt_models.load_media_model(first)
        except llm.UnknownModelError:
            raise SttRequestError(
                f"Error: '{first}' model not found. Perhaps the relevant LLM plugin has not been installed."
            ) from None
        except Exception as e:
            raise SttModelLoadError(first) from e
        if not getattr(model, "supports_schema", False):
            raise SttRequestError(
                f"Error: The model '{first}' does not support structured output (schemas)."
            )
    attachments = llm_util.create_attachments_from_dir(Path(cwd))
    if not attachments:
        raise SttRequestError("No valid media files found to transcribe.")
    return SttJob(
        models=models,
        api_key=api_key,
        attachments=attachments,
        provider=provider,
        codex_access=codex_access,
        openai_backend=get_openai_backend(user_id),
        visuals=get_visuals_mode(user_id),
    )


def format_speech_transcript(text: str, *, italics_marker: str) -> str:
    """A speech model's plain transcript as the message the user gets."""
    return text.strip() or f"{italics_marker}[No speech detected]{italics_marker}"


def format_soundless_warning(
    *,
    model_name: str,
    reader_name: str,
    count: int,
    italics_marker: str,
    error: Optional[str] = None,
) -> str:
    """The warning before what READER_NAME read of the COUNT files MODEL_NAME could not hear."""
    files = "the file" if count == 1 else f"the {count} files"
    speech_label = stt_models.label_for(model_name)
    reader_label = stt_models.label_for(reader_name)
    if error is None:
        tail = f"so {reader_label} read {files} without sound:"
    else:
        tail = f"and {reader_label} could not read {files} without sound. {error}"
    return (
        f"⚠️ {italics_marker}{speech_label} hears speech only, {tail}{italics_marker}"
    )


def _soundless_failure_reason(exception, provider: str) -> str:
    if isinstance(exception, (stt_providers.ProviderError, SttRequestError)):
        return str(exception)
    return _stt_failure_message(
        exception, provider, fallback="Choose a Flash model with /model to read them."
    )


def _audio_only(attachments) -> bool:
    """Whether every attachment is positively audio: such answers never show visuals."""
    try:
        return bool(attachments) and all(
            (attachment.resolve_type() or "").startswith("audio/")
            for attachment in attachments
        )
    except Exception:
        return False


_TRANSCRIPTION_KEY = re.compile(r'"transcription"\s*:\s*(?=")')
#: The longest tail a cut-off string can end in that is not yet valid JSON: `\\u12`.
_UNFINISHED_ESCAPE_MAX = 6


@dataclass
class SalvagedTranscript:
    text: str
    #: Whether the transcript itself was cut off, not only what came after it.
    cut_off: bool


def _salvaged_transcription(json_text: str) -> Optional[SalvagedTranscript]:
    """The `transcription` string of a JSON answer that does not parse.

    A model that runs away in another field hits its output limit and leaves
    the JSON unfinished, though the transcript before it is whole. When the
    transcript itself was cut off, what it holds so far is returned.
    """
    match = _TRANSCRIPTION_KEY.search(json_text)
    if match is None:
        return None
    decoder = json.JSONDecoder(strict=False)
    try:
        value, _ = decoder.raw_decode(json_text, match.end())
        cut_off = False
    except json.JSONDecodeError:
        value = None
        tail = json_text[match.end() :]
        for trim in range(min(_UNFINISHED_ESCAPE_MAX, len(tail) - 1) + 1):
            try:
                value, _ = decoder.raw_decode(tail[: len(tail) - trim] + '"')
                break
            except json.JSONDecodeError:
                continue
        cut_off = True
    if not isinstance(value, str) or not value.strip():
        return None
    return SalvagedTranscript(text=value, cut_off=cut_off)


def _parsed_answer(json_text: str) -> Optional[TranscriptionWithVisuals]:
    """JSON_TEXT as a result, also when the object sits among other text."""
    decoder = json.JSONDecoder(strict=False)
    try:
        return TranscriptionWithVisuals.model_validate(decoder.decode(json_text))
    except Exception:
        pass
    start = json_text.find("{")
    if start < 0:
        return None
    try:
        data, _ = decoder.raw_decode(json_text, start)
        return TranscriptionWithVisuals.model_validate(data)
    except Exception:
        return None


def format_transcription(
    json_response_text: str, *, italics_marker: str, show_visuals: bool = False
) -> str:
    """The model's JSON answer as the message the user gets.

    SHOW_VISUALS adds the visual description under the transcript; otherwise
    it is discarded.
    """
    clean_json_text = (
        json_response_text.strip().removeprefix("```json").removesuffix("```").strip()
    )
    result = _parsed_answer(clean_json_text)
    if result is None:
        print("STT: the model's JSON answer does not parse; salvaging it")
        salvaged = _salvaged_transcription(clean_json_text)
        if salvaged is None:
            return f"**Could not parse structured response, showing raw output:**\n\n```json\n{json_response_text}\n```"
        if salvaged.cut_off:
            return f"{salvaged.text}\n\n{italics_marker}[The answer was cut off here.]{italics_marker}"
        return salvaged.text

    output_parts = []
    if result.transcription:
        output_parts.append(result.transcription)
    if show_visuals and result.visual_description:
        output_parts.append(f"**Visuals:**\n{result.visual_description}")
    if not output_parts:
        message = result.error_message or "[No speech or text detected]"
        output_parts.append(f"{italics_marker}{message}{italics_marker}")
    return "\n\n".join(output_parts)


#: A request holds its files several times over while it is built and sent, so
#: only one with more than this runs at a time, whoever sent it.
LARGE_REQUEST_BYTES = 50 * request_limits.MB
_LARGE_REQUESTS = asyncio.Semaphore(1)
#: Keeps the disk from filling up with downloads, whoever asks.
DISK = request_limits.DiskBudget()


def unseen_video_note(reason: str) -> str:
    return f"I only used the sound of the videos: {reason}."


async def _media_plan(job: SttJob, *, folder: str) -> stt_media.MediaPlan:
    """How the files of JOB reach its model. Raises `SttRequestError`."""
    try:
        if job.sees_video():
            return await stt_media.plan(
                job.attachments,
                folder=folder,
                uploads=job.provider == stt_providers.GEMINI,
            )
        if job.provider == stt_providers.OPENAI:
            #: Which model the alias points at decides whether it sees video.
            await codex_aliases.load()
            if job.reads_video_here():
                return await stt_media.videos_on_disk_plan(
                    job.attachments, folder=folder
                )
        #: The reason is known once a model has answered (`Transcription`).
        plan = await stt_media.sound_plan(job.attachments, folder=folder, reason="")
        return replace(plan, unseen=None)
    except request_limits.MediaRefused as exc:
        raise SttRequestError(str(exc)) from None


@dataclass
class PreparedJob:
    job: SttJob
    #: Why the model gets only the sound of a video.
    unseen: Optional[str] = None


async def _prepared_job(
    job: SttJob, *, folder: str, stack, user_id: int, status: dict
) -> PreparedJob:
    """JOB with its files as they will be sent, uploaded if they are too large.

    STACK deletes the uploaded files when it unwinds.
    """
    async with SttProgress(**status) as progress:
        if stt_models.total_size(job.attachments) > stt_models.REQUEST_MAX_BYTES:
            progress.show("🎙 Preparing the files")
        plan = await _media_plan(job, folder=folder)
        job = replace(
            job, attachments=plan.attachments, low_resolution=plan.low_resolution
        )
        if not plan.upload:
            return PreparedJob(job, plan.unseen)
        megabytes = stt_models.total_size(job.attachments) // request_limits.MB
        progress.show(f"⬆️ Uploading {megabytes} MB to Google")
        client = llm_util.create_genai_client(
            job.api_key, user_id=user_id, proxy_p=True
        )
        try:
            uploads = await stack.enter_async_context(
                gemini_files.uploaded(
                    stt_media.local_files(job.attachments), client=client
                )
            )
            return PreparedJob(replace(job, uploads=tuple(uploads)), plan.unseen)
        except gemini_files.UploadError:
            progress.show("🎙 Extracting the sound")
        try:
            sound = await stt_media.sound_plan(
                job.attachments, folder=folder, reason=stt_media.UPLOAD_FAILED
            )
        except request_limits.MediaRefused as exc:
            raise SttRequestError(str(exc)) from None
        return PreparedJob(
            replace(job, attachments=sound.attachments), plan.unseen or sound.unseen
        )


async def run_stt_job(
    job: SttJob, *, user_id: int, status_message, italics_marker: str = "__"
) -> Transcription:
    """Transcribes JOB, showing its progress on STATUS_MESSAGE.

    A video is sent whole if the provider can take it (`stt_media`); if not, its
    sound is, and the answer says why.
    """
    videos = any(map(stt_media.is_video, job.attachments))
    status = dict(status_message=status_message, italics_marker=italics_marker)
    with (
        ffmpeg.for_user(user_id),
        tempfile.TemporaryDirectory(prefix="stt_sound_") as folder,
    ):
        async with contextlib.AsyncExitStack() as stack:
            prepared = await _prepared_job(
                job, folder=folder, stack=stack, user_id=user_id, status=status
            )
            transcription = await _run_in_turn(
                prepared.job, user_id=user_id, status=status
            )
    reason = prepared.unseen or transcription.sound_only
    if videos and reason:
        note = f"{italics_marker}{unseen_video_note(reason)}{italics_marker}"
        transcription = replace(transcription, text=f"{transcription.text}\n\n{note}")
    return transcription


async def _run_in_turn(job: SttJob, *, user_id: int, status: dict) -> Transcription:
    """Runs JOB; one that holds much media in memory waits for the others."""
    large = job.request_bytes() > LARGE_REQUEST_BYTES
    marker = status["italics_marker"]
    if large and _LARGE_REQUESTS.locked() and status["status_message"] is not None:
        await _show_stt_status(
            status["status_message"],
            f"{marker}🎙 Waiting for another large request…{marker}",
        )
    async with _LARGE_REQUESTS if large else contextlib.nullcontext():
        return await _run_fitted_stt_job(job, user_id=user_id, **status)


async def _run_fitted_stt_job(
    job: SttJob, *, user_id: int, status_message, italics_marker: str
) -> Transcription:
    if job.provider == stt_providers.OPENAI:
        return await _run_gpt_job(
            job,
            user_id=user_id,
            status_message=status_message,
            italics_marker=italics_marker,
        )
    if job.provider == stt_providers.ANTIGRAVITY:
        if not util.is_admin_by_id(user_id):
            raise SttRequestError(antigravity.UNAVAILABLE)
        ask = transcribe_ask(job.visuals)
        try:
            async with SttProgress(
                status_message, italics_marker=italics_marker
            ) as progress:
                raw = await stt_providers.transcribe_antigravity(
                    user_id=user_id,
                    model=job.models[0],
                    attachments=job.attachments,
                    prompt=ask.prompt,
                    schema=ask.schema,
                    progress=progress.show,
                )
        except antigravity.AntigravityError as exc:
            raise SttRequestError(str(exc)) from None
        return Transcription(
            text=format_transcription(
                raw, italics_marker=italics_marker, show_visuals=job.shows_visuals()
            ),
            raw=raw,
            model_name=job.models[0],
            sound_only="Antigravity takes no video",
        )
    # Route this request's Gemini traffic through GEMINI_SPECIAL_HTTP_PROXY if configured.
    # Honors the admin-only gate (may raise ProxyRestrictedException for blocked users).
    proxy_url, _ = llm_util.get_proxy_config_or_error(user_id)
    proxy_token = llm_util.set_llm_gemini_proxy(proxy_url)
    reader = stt_providers.resolve_model(
        job.provider, stt_providers.PROVIDERS[job.provider].soundless_model
    )
    soundless = soundless_error = None
    try:
        async with SttProgress(
            status_message, italics_marker=italics_marker
        ) as progress:
            retry = dict(
                api_key=job.api_key,
                progress=progress,
                provider=job.provider,
                visuals=job.visuals,
            )
            # Transcribe, cycling through fallback models on transient upstream errors.
            answer = await _transcribe_with_retry(
                models=job.models,
                attachments=job.attachments,
                uploads=job.uploads,
                low_resolution=job.low_resolution,
                **retry,
            )
            if answer.silent:
                try:
                    if reader in answer.failed:
                        #: Auto already tried it on these files.
                        raise answer.failed[reader]
                    soundless = await _transcribe_with_retry(
                        models=[reader], attachments=answer.silent, **retry
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    #: With nothing heard, there is no transcript to deliver instead.
                    if not answer.heard:
                        raise
                    print(
                        f"STT: {reader} could not read the files without sound: "
                        f"{redaction.describe(e, secrets=(job.api_key,))}"
                    )
                    soundless_error = _soundless_failure_reason(e, job.provider)
    finally:
        llm_util.reset_llm_gemini_proxy(proxy_token)
    if not stt_models.is_speech_model(answer.model_name):
        text = format_transcription(
            answer.raw, italics_marker=italics_marker, show_visuals=job.shows_visuals()
        )
        return Transcription(text=text, raw=answer.raw, model_name=answer.model_name)
    parts = []
    if answer.heard:
        parts.append(
            format_speech_transcript(answer.raw, italics_marker=italics_marker)
        )
    raws = [answer.raw] if answer.heard else []
    model_names = [answer.model_name]
    if answer.silent:
        parts.append(
            format_soundless_warning(
                model_name=answer.model_name,
                reader_name=reader,
                count=len(answer.silent),
                italics_marker=italics_marker,
                error=soundless_error,
            )
        )
    if soundless is not None:
        parts.append(
            format_transcription(
                soundless.raw,
                italics_marker=italics_marker,
                show_visuals=job.shows_visuals(answer.silent),
            )
        )
        raws.append(soundless.raw)
        model_names.append(soundless.model_name)
    return Transcription(
        text="\n\n".join(parts),
        raw="\n\n".join(raws),
        model_name=" + ".join(model_names),
        #: A silent video was read by the other model, which sees it.
        sound_only=(
            None
            if any(map(stt_media.is_video, answer.silent))
            else f"{stt_models.label_for(answer.model_name)} takes only sound"
        ),
    )


async def _run_gpt_job(
    job: SttJob, *, user_id: int, status_message, italics_marker: str
) -> Transcription:
    """Transcribes JOB with its GPT model, on the backend the user chose."""
    model = job.models[0]
    #: The alias the chat bot keeps current; this process only reads it.
    await codex_aliases.load()
    label = stt_providers.gpt_label(model)
    ask = transcribe_ask(job.visuals)
    try:
        async with SttProgress(
            status_message, italics_marker=italics_marker
        ) as progress:
            route = await stt_providers.gpt_route(
                user_id=user_id,
                model=model,
                provider=job.openai_backend,
                codex_access=job.codex_access,
                quota=OPENAI_QUOTA,
                own_key=_own_api_key,
                chosen=openai_backend_chosen(user_id),
            )
            progress.show(f"🎙 Transcribing with {label}")
            transcript = await stt_providers.transcribe_gpt(
                route=route,
                user_id=user_id,
                attachments=job.attachments,
                prompt=ask.prompt,
                schema=ask.schema,
                quota=OPENAI_QUOTA,
            )
    except stt_providers.GptTranscriptionError as exc:
        raise SttRequestError(str(exc)) from None
    key_usage.record_for_others(
        payer_id=transcript.payer_id,
        user_id=user_id,
        backend=transcript.backend,
        model=transcript.model,
        usage=transcript.usage,
    )
    raw = transcript.raw
    text = format_transcription(
        raw, italics_marker=italics_marker, show_visuals=job.shows_visuals()
    )
    for note in (transcript.note, transcript.sampled_video):
        if note:
            text += f"\n\n{italics_marker}{note}{italics_marker}"
    return Transcription(
        text=text,
        raw=raw,
        model_name=label,
        sound_only=(
            transcript.unseen_video
            if job.reads_video_here()
            else f"{label} takes no video"
        ),
    )


def _log_transcription(event, *, model_name: str, raw: str) -> None:
    try:
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        unique_id = str(uuid.uuid4())
        log_filename = f"{timestamp}_{unique_id}.txt"

        user = event.sender
        user_id = user.id
        first_name = user.first_name or ""
        last_name = user.last_name or ""
        username = user.username or "N/A"
        full_name = f"{first_name} {last_name}".strip()

        log_content = (
            f"Date: {timestamp}\n"
            f"User ID: {user_id}\n"
            f"Name: {full_name}\n"
            f"Username: @{username}\n"
            f"model: {model_name}\n"
        )
        print(f"\n{log_content}\n---")

        log_content += f"--- Transcription ---\n" f"{raw}"

        log_dir = os.path.expanduser(f"~/.borg/stt/log/{user_id}")
        os.makedirs(log_dir, exist_ok=True)
        log_file_path = os.path.join(log_dir, log_filename)

        with open(log_file_path, "w", encoding="utf-8") as f:
            f.write(log_content)

    except Exception as log_e:
        print("Failed to write transcription log")
        redaction.print_exception(log_e)


async def llm_stt(*, cwd, event, model_choice=None, log=True):
    """
    Performs speech-to-text on media with the sender's model (`/model`), or
    MODEL_CHOICE when given.
    """
    parse_mode = "md"
    italics_marker = "__"

    if get_provider_choice(event.sender_id) == stt_providers.ANTIGRAVITY:
        if note := _antigravity_stt_access_error(event):
            await event.reply(note)
            return
    codex_access = False
    if get_provider_choice(event.sender_id) == stt_providers.OPENAI:
        codex_access = await _codex_access(event)
    try:
        job = prepare_stt_job(
            cwd,
            user_id=event.sender_id,
            model_choice=model_choice,
            codex_access=codex_access,
        )
    except MissingSttKeyError:
        await _start_key_setup(
            event, get_provider_choice(event.sender_id), switch=False
        )
        return
    except SttRequestError as e:
        await event.reply(str(e))
        return
    except SttModelLoadError as e:
        await llm_util.handle_llm_error(
            event=event,
            exception=e.__cause__,
            base_error_message="An unexpected error occurred while loading the model.",
            error_id_p=True,
        )
        return

    agy = job.provider == stt_providers.ANTIGRAVITY
    if agy:
        if note := _antigravity_stt_access_error(event):
            await event.reply(note)
            return
    status_message = await event.reply(
        f"Transcribing with {stt_providers.PROVIDERS[job.provider].label}..."
    )
    request = _current_stt.get()
    if request is not None:
        request.status_message = status_message

    try:
        transcription = await run_stt_job(
            job,
            user_id=event.sender_id,
            status_message=status_message,
            italics_marker=italics_marker,
        )
        await util.edit_message(
            status_message,
            transcription.text,
            reply_to=event.message,
            link_preview=False,
            parse_mode=parse_mode,
            file_name_mode="timestamp" if agy else "llm",
            send_file_mode=util.SendFileMode.ALSO_IF_LESS_THAN,
            file_length_threshold=STT_FILE_LENGTH_THRESHOLD,
            file_only_threshold=STT_FILE_ONLY_LENGTH_THRESHOLD,
            api_keys={
                job.provider: job.api_key,
            },
            title_generator=None if agy else _job_title_generator(job, event.sender_id),
            #: The transcript must survive a status message it can no longer edit.
            send_new_on_head_failure=True,
        )

        if log:
            _log_transcription(
                event, model_name=transcription.model_name, raw=transcription.raw
            )

    except (SttRequestError, stt_providers.ProviderError) as e:
        await _show_stt_status(status_message, str(e))
    except Exception as e:
        await llm_util.handle_llm_error(
            event=event,
            exception=e,
            response_message=status_message,
            service=job.provider,
            base_error_message=_stt_failure_message(
                e,
                job.provider,
                fallback="Use /provider to check your settings.",
            ),
            error_id_p=True,
            proxy_url=llm_util.gemini_proxy_url(),
            secrets=(job.api_key,),
        )


def _stt_failure_message(exception, provider: str, *, fallback: str) -> str:
    """The user-facing summary of a failed STT API call, ending with FALLBACK advice."""
    label = stt_providers.PROVIDERS[provider].label
    if llm_util.find_connection_error(exception) is not None:
        return llm_util.connection_failure_message(label)
    return f"An error occurred during the {label} API call. {fallback}"


# --- Bot Command Setup ---


def _job_title_generator(job: SttJob, user_id: int):
    if job.provider != stt_providers.VERTEX:
        return None

    async def generate(text: str):
        proxy_url, _ = llm_util.get_proxy_config_or_error(user_id)
        token = llm_util.set_llm_gemini_proxy(proxy_url)
        try:
            raw = await stt_providers.transcribe_google(
                model="gemini/gemini-2.5-flash-lite",
                attachments=[],
                key=job.api_key,
                prompt=prompts.read("transcribe/summarize").format(text=text),
                schema=util.FilenameGeneration,
            )
            return util.FilenameGeneration.model_validate_json(raw)
        finally:
            llm_util.reset_llm_gemini_proxy(token)

    return generate


# --- Telethon Event Handlers ---

PROCESSED_GROUP_IDS = set()
PROVIDER_CALLBACK_PREFIX = "sttprovider:"


@dataclass(frozen=True)
class KeySetup:
    provider: str
    switch: bool
    token: str


_key_setups: dict[int, KeySetup] = {}


def _cancel_key_setup(user_id: int) -> None:
    llm_db.cancel_key_flow(user_id)
    _key_setups.pop(user_id, None)


def _antigravity_connected(user_id):
    try:
        set_provider_choice(user_id, stt_providers.ANTIGRAVITY)
    except SttRequestError:
        return "Run /antigravity to set it as your transcription provider."
    return "Antigravity is now your transcription provider. Send media to transcribe."


antigravity_login = antigravity_telegram.TelegramLogin(
    cancel_input=_cancel_key_setup,
    on_connected=_antigravity_connected,
)


def _provider_button(user_id: int, text: str, action: str):
    return tg_compat.callback_button(
        text, f"{PROVIDER_CALLBACK_PREFIX}{user_id}:{action}".encode()
    )


async def _require_private_setup(event) -> bool:
    if getattr(event, "is_private", False):
        return True
    username = getattr(getattr(borg, "me", None), "username", None)
    buttons = (
        [
            [
                tg_compat.url_button(
                    "Open private settings", f"https://t.me/{username}?start=provider"
                )
            ]
        ]
        if username
        else None
    )
    await llm_util.send_info_message(
        event,
        "Manage your provider and keys in a private chat with me.",
        buttons=buttons,
    )
    return False


async def _show_provider_panel(event, *, edit=False, welcome=False, keys=False):
    user_id = event.sender_id
    provider = get_provider_choice(user_id)
    title = "**API keys**" if keys else "**Transcription provider**"
    if welcome:
        title = "Welcome back! Send media to transcribe.\n\n" + title
    choice = get_model_choice(user_id)
    label = (
        stt_models.AUTO_LABEL
        if choice == stt_models.AUTO
        else stt_models.label_for(choice)
    )
    text = f"{title}\n\nProvider: {stt_providers.PROVIDERS[provider].label}\nModel: {label}\n\nEach provider uses its own quota and billing."
    buttons = []
    for value, spec in stt_providers.PROVIDERS.items():
        has_key = bool(get_provider_key(user_id, value))
        if value == stt_providers.OPENAI and not keys and not has_key:
            ready = await _provider_ready(event, value)
            marker = "✓ " if value == provider else ""
            status = "Ready" if ready else "Add key"
            button_text = f"{marker}{spec.label} · {status}"
            buttons.append([_provider_button(user_id, button_text, f"use:{value}")])
            continue
        if value == stt_providers.ANTIGRAVITY:
            if (
                not keys
                and antigravity.private_admin(event)
                and antigravity.available()
            ):
                marker = "✓ " if value == provider else ""
                status = "Connected" if has_key else "Sign in"
                buttons.append(
                    [
                        _provider_button(
                            user_id, f"{marker}{spec.label} · {status}", f"use:{value}"
                        )
                    ]
                )
            continue
        status = "Key saved" if has_key else "Add key"
        prefix = "✓ " if value == provider and not keys else ""
        action = f"key:{value}" if keys else f"use:{value}"
        button_label = (
            f"{'Update ' if has_key else 'Add '}{spec.label} key"
            if keys
            else f"{prefix}{spec.label} · {status}"
        )
        buttons.append([_provider_button(user_id, button_label, action)])
    buttons.append(
        [
            _provider_button(
                user_id,
                "Back to providers" if keys else "Manage API keys",
                "panel" if keys else "keys",
            )
        ]
    )
    if edit:
        try:
            await event.edit(text, buttons=buttons, parse_mode="md", link_preview=False)
        except errors.MessageNotModifiedError:
            pass
    else:
        await llm_util.send_info_message(
            event,
            text,
            buttons=buttons,
            parse_mode="md",
            link_preview=False,
            reply_to=False,
        )


async def _start_key_setup(event, provider: str, *, switch: bool) -> None:
    if not await _require_private_setup(event):
        return
    if provider == stt_providers.ANTIGRAVITY:
        await llm_util.send_info_message(
            event, antigravity.CONNECT_NEEDED, reply_to=False
        )
        return
    user_id = event.sender_id
    _cancel_key_setup(user_id)
    setup = KeySetup(provider, switch, uuid.uuid4().hex[:12])
    _key_setups[user_id] = setup
    llm_db.AWAITING_KEY_FROM_USERS[user_id] = provider
    llm_db.API_KEY_ATTEMPTS[user_id] = 0
    spec = stt_providers.PROVIDERS[provider]
    if provider == stt_providers.VERTEX:
        kind = "Vertex AI Express-mode API key"
    elif provider == stt_providers.OPENAI:
        kind = "OpenAI API key"
    else:
        kind = "Google AI Studio API key"
    text = f"**Set up {spec.label}**\n\nSend your {kind} in the next message. I'll check it before saving and delete your key message.\n\n"
    if provider == stt_providers.VERTEX:
        text += "Use the Express-mode key setup in Vertex AI Studio. Quota and billing follow your Google Cloud account.\n\n"
    elif provider == stt_providers.OPENAI:
        text += "The chat bot uses the same key. To run GPT through Codex or your ChatGPT plan instead, use /openaiProvider.\n\n"
    text += (
        "This will select the provider after the key is saved."
        if switch
        else "Your selected provider will stay the same."
    )
    text += "\nType `cancel` or press Cancel to keep your current settings."
    buttons = [
        [tg_compat.url_button("Get API key", spec.key_url)],
        [_provider_button(user_id, "Cancel", f"cancel:{setup.token}")],
    ]
    if provider == stt_providers.GEMINI:
        buttons.insert(
            1, [_provider_button(user_id, "Use Vertex AI instead", "use:vertex")]
        )
    await llm_util.send_info_message(
        event,
        text,
        buttons=buttons,
        parse_mode="md",
        link_preview=False,
        reply_to=False,
    )


async def _delete_key_message(event) -> bool:
    try:
        await event.delete()
        return True
    except Exception:
        return False


def _key_validation_failure_message(
    exception,
    provider: str,
    *,
    key: str,
    proxy_url: str | None,
    admin_p: bool,
    delete_note: str,
) -> str:
    if isinstance(exception, stt_providers.ProviderError):
        detail = str(exception)
    elif llm_util.find_connection_error(exception) is not None:
        detail = llm_util.connection_failure_message(
            stt_providers.PROVIDERS[provider].label
        )
    else:
        detail = "Couldn't verify the key. Please try again."
    text = f"{detail} Your saved key and provider are unchanged.{delete_note}"
    if admin_p and not isinstance(exception, stt_providers.ProviderError):
        text += "\n\n" + llm_util.admin_error_details(
            exception, proxy_url=proxy_url, secrets=(key,)
        )
    return text


async def _submit_provider_key(event, provider: str, key: str) -> None:
    user_id = event.sender_id
    setup = _key_setups.get(user_id)
    if key.lower() == "cancel":
        _cancel_key_setup(user_id)
        await llm_util.send_info_message(
            event, "API key setup cancelled. Your selected provider is unchanged."
        )
        return
    if setup is None or setup.provider != provider:
        _cancel_key_setup(user_id)
        await llm_util.send_info_message(
            event, "Open /provider to start key setup again."
        )
        return
    deleted = await _delete_key_message(event)
    delete_note = (
        ""
        if deleted
        else " I couldn't delete your key message; please delete it yourself."
    )
    if not llm_db.validate_api_key_format(provider, key):
        attempts = llm_db.API_KEY_ATTEMPTS.get(user_id, 0) + 1
        llm_db.API_KEY_ATTEMPTS[user_id] = attempts
        if attempts >= llm_db.MAX_KEY_ATTEMPTS:
            _cancel_key_setup(user_id)
            message = "Too many invalid attempts. Open /provider to try again."
        else:
            message = f"That doesn't look like a {stt_providers.PROVIDERS[provider].label} key. Please try again."
        await llm_util.send_info_message(event, message + delete_note, reply_to=False)
        return
    proxy_url = None
    try:
        proxy_url, _ = llm_util.get_proxy_config_or_error(user_id)
        token = llm_util.set_llm_gemini_proxy(proxy_url)
        try:
            await stt_providers.validate_key(provider, key)
        finally:
            llm_util.reset_llm_gemini_proxy(token)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await llm_util.send_info_message(
            event,
            _key_validation_failure_message(
                exc,
                provider,
                key=key,
                proxy_url=proxy_url,
                admin_p=llm_util.admin_private_chat_p(event),
                delete_note=delete_note,
            ),
            reply_to=False,
            parse_mode="md",
        )
        return
    if _key_setups.get(user_id) is not setup:
        return  # Cancelled or replaced while the network check was in flight.
    try:
        llm_db.set_api_key(user_id=user_id, service=provider, key=key)
    except Exception:
        await llm_util.send_info_message(
            event,
            "The key couldn't be saved. Please try again." + delete_note,
            reply_to=False,
        )
        return
    _cancel_key_setup(user_id)
    label = stt_providers.PROVIDERS[provider].label
    if setup.switch:
        try:
            set_provider_choice(user_id, provider)
        except SttRequestError as exc:
            await llm_util.send_info_message(
                event,
                f"Your {label} key was saved. {exc}" + delete_note,
                reply_to=False,
            )
            return
    text = f"✅ Your {label} key is saved and checked."
    text += (
        f" Now using {label}."
        if setup.switch
        else " Your selected provider is unchanged."
    )
    text += delete_note
    buttons = (
        [[_provider_button(user_id, f"Use {label}", f"use:{provider}")]]
        if get_provider_choice(user_id) != provider
        else None
    )
    await llm_util.send_info_message(event, text, buttons=buttons, reply_to=False)


async def _set_key_command(event, provider: str) -> None:
    key = event.pattern_match.group(1)
    if not getattr(event, "is_private", False):
        if key:
            if not await _delete_key_message(event):
                await llm_util.send_info_message(
                    event,
                    "I couldn't delete your key message. Please delete it yourself.",
                )
        await _require_private_setup(event)
        return
    if not key or not key.strip():
        await _start_key_setup(event, provider, switch=False)
        return
    _cancel_key_setup(event.sender_id)
    _key_setups[event.sender_id] = KeySetup(provider, False, uuid.uuid4().hex[:12])
    llm_db.AWAITING_KEY_FROM_USERS[event.sender_id] = provider
    await _submit_provider_key(event, provider, key.strip())


@borg.on(bot_util.UserMessage(pattern=r"(?i)^/provider(?:@\w+)?\s*$"))
async def provider_handler(event):
    if await _require_private_setup(event):
        _cancel_key_setup(event.sender_id)
        await _show_provider_panel(event)


@borg.on(bot_util.UserMessage(pattern=r"(?i)^/antigravity(?:@\w+)?\s*$"))
async def antigravity_provider_handler(event):
    if not await _require_private_setup(event):
        return
    user_id = event.sender_id
    provider = stt_providers.ANTIGRAVITY
    if not antigravity.private_admin(event) or not antigravity.available():
        text = antigravity.UNAVAILABLE
    elif not get_provider_key(user_id, provider):
        text = antigravity.CONNECT_NEEDED
    else:
        _cancel_key_setup(user_id)
        try:
            set_provider_choice(user_id, provider)
        except SttRequestError as exc:
            text = str(exc)
        else:
            text = "Using Google Antigravity. Send media to transcribe."
    await llm_util.send_info_message(event, text, parse_mode=None, reply_to=False)


VISUALS_LABELS = {
    VISUALS_OFF: "Off",
    VISUALS_HIDDEN: "Hidden",
    VISUALS_SHOWN: "Shown",
}


async def _show_settings_panel(event, *, edit=False):
    mode = get_visuals_mode(event.sender_id)
    text = (
        "**Transcription settings**\n\n"
        f"Visual descriptions: **{VISUALS_LABELS[mode]}**\n\n"
        "• **Off** (the default): the model is asked for the transcript only.\n"
        "• **Hidden**: the model also describes what videos show, in a separate "
        "field the bot discards. This gives it a place for visual notes, so they "
        "stay out of the transcript.\n"
        "• **Shown**: as Hidden, but the description is shown under the "
        "transcript. Never for audio-only files, where it would be made up."
    )
    buttons = [
        [
            _provider_button(
                event.sender_id,
                f"{'✓ ' if value == mode else ''}{label}",
                f"visuals:{value}",
            )
            for value, label in VISUALS_LABELS.items()
        ]
    ]
    if edit:
        try:
            await event.edit(text, buttons=buttons, parse_mode="md", link_preview=False)
        except errors.MessageNotModifiedError:
            pass
    else:
        await llm_util.send_info_message(
            event,
            text,
            buttons=buttons,
            parse_mode="md",
            link_preview=False,
            reply_to=False,
        )


@borg.on(bot_util.UserMessage(pattern=r"(?i)^/settings(?:@\w+)?\s*$"))
async def settings_handler(event):
    if await _require_private_setup(event):
        _cancel_key_setup(event.sender_id)
        await _show_settings_panel(event)


@borg.on(events.CallbackQuery(pattern=PROVIDER_CALLBACK_PREFIX.encode()))
@callback_util.hold_bare_answers
async def provider_callback_handler(event):
    parts = event.data.decode().split(":", 2)
    if len(parts) != 3 or parts[1] != str(event.sender_id):
        await event.answer("These settings belong to someone else.", alert=True)
        return
    action = parts[2]
    if not getattr(event, "is_private", False):
        await event.answer("Open /provider in our private chat.", alert=True)
        return
    if action.startswith("visuals:"):
        try:
            set_visuals_mode(event.sender_id, action.removeprefix("visuals:"))
        except ValueError:
            await event.answer("Unknown choice. Open /settings again.", alert=True)
            return
        except SttRequestError as exc:
            await event.answer(str(exc), alert=True)
            return
        await event.answer("Transcription setting saved.")
        await _show_settings_panel(event, edit=True)
        return
    if action.startswith("audio_visuals:"):
        await event.answer(
            "This setting was replaced. Open /settings for the new one.", alert=True
        )
        return
    if action.startswith("cancel:"):
        setup = _key_setups.get(event.sender_id)
        if setup is None or action.removeprefix("cancel:") != setup.token:
            await event.answer("This setup has already ended.")
            return
        _cancel_key_setup(event.sender_id)
        await event.answer("Key setup cancelled.")
        await _show_provider_panel(event, edit=True)
        return
    if action in ("panel", "keys"):
        _cancel_key_setup(event.sender_id)
        await event.answer()
        await _show_provider_panel(event, edit=True, keys=action == "keys")
        return
    if action.startswith("gpt:"):
        await _choose_openai_backend(event, action.removeprefix("gpt:"))
        return
    verb, _, provider = action.partition(":")
    if provider not in stt_providers.PROVIDERS or verb not in ("use", "key"):
        await event.answer(
            "This option is no longer available. Open /provider again.", alert=True
        )
        return
    if provider == stt_providers.ANTIGRAVITY:
        if (
            verb != "use"
            or not antigravity.private_admin(event)
            or not antigravity.available()
        ):
            await event.answer(antigravity.UNAVAILABLE, alert=True)
            return
        if not get_provider_key(event.sender_id, provider):
            await event.answer()
            await antigravity_login.start(event)
            return
    if verb == "key" or not await _provider_ready(event, provider):
        await event.answer()
        await _start_key_setup(event, provider, switch=verb == "use")
        return
    _cancel_key_setup(event.sender_id)
    try:
        set_provider_choice(event.sender_id, provider)
    except SttRequestError as exc:
        await event.answer(str(exc), alert=True)
        return
    await event.answer(f"Using {stt_providers.PROVIDERS[provider].label}.")
    await _show_provider_panel(event, edit=True)


@borg.on(bot_util.UserMessage(pattern="/start", func=lambda e: e.is_private))
async def start_handler(event):
    """Handles the /start command to onboard new users."""
    user_id = event.sender_id
    if llm_db.is_awaiting_key(user_id):
        _cancel_key_setup(user_id)
    if await _provider_ready(event, get_provider_choice(user_id)):
        await _show_provider_panel(event, welcome=True)
    else:
        await _start_key_setup(event, get_provider_choice(user_id), switch=True)


@borg.on(bot_util.UserMessage(pattern="/help"))
async def help_handler(event):
    """Provides help information."""
    if llm_db.is_awaiting_key(event.sender_id):
        _cancel_key_setup(event.sender_id)
        await event.reply("API key setup cancelled.")

    help_text = """
**Hello! I am a transcription bot powered by Google's Gemini.**

Here's how to use me:

1.  **Get a Gemini API Key:**
    Use a Google AI Studio key or a Vertex AI Express-mode key. Each provider uses its own quota and billing. Get an AI Studio key here:
    ➡️ **https://aistudio.google.com/app/apikey**

2.  **Set Your API Key:**
    Use /provider to choose a provider and manage both keys in a private chat. /setGeminiKey and /setVertexKey are shortcuts for saving a key.
    - Provide the key directly: `/setGeminiKey YOUR_API_KEY`
    - Or, just type /setGeminiKey and I will guide you.
3.  **Transcribe Media:**
    Simply send any audio file, voice message, or video. If you send multiple files as an album, I will process them in a single request.
4.  **In Other Chats:**
    Reply to a voice note, audio, video or image in any chat, even one I am not in, with a mention of me, and I post the transcript there. It uses your API key, and everyone in that chat sees it.
5.  **Choose a Provider and Model:**
    /provider switches providers; /model picks a model for that provider. Each provider remembers its own model choice. Auto falls back within the selected provider when a model is busy or unavailable; it never switches accounts. Both Gemini providers also offer 3.5 Transcribe: speech only, plain text; the newest Flash Lite reads the files it cannot hear, such as images.
6.  **GPT Astra:**
    The OpenAI GPT provider transcribes with GPT Astra (GPT-6.3 Astra and newer hear audio). /openaiProvider chooses where it runs: your OpenAI key (shared with the chat bot), Codex if it is enabled for you, or your ChatGPT plan.
**Available Commands:**
- `/start`: Onboard and set up your API key.
- `/help`: Shows this help message.
- `/setGeminiKey [API_KEY]`: Sets or updates your Gemini API key.
- `/setVertexKey [API_KEY]`: Sets or updates your Vertex AI Express-mode key.
- `/setOpenAIKey [API_KEY]`: Sets or updates your OpenAI API key.
- `/openaiProvider`: Chooses where GPT transcription runs.
- `/provider`: Chooses the transcription provider and manages keys.
- `/antigravity`: Switches to Google Antigravity for admins.
- `/antigravity_login`: Connects Google for Chat, Transcribe, and Imagine.
- `/model`: Chooses the transcription model.
- `/settings`: Whether the model describes what videos show (off by default), and whether you see it.
- `/stop` or `.stop`: Reply to a transcription or its progress message to stop it, including in guest chats. Without a reply in my private chat, stops all your running transcriptions, including guest jobs. Only you can stop your jobs.
"""
    await event.reply(help_text, link_preview=False)


@borg.on(
    bot_util.UserMessage(
        func=lambda e: e.text and e.text.strip().lower() in KNOWN_STRICT_COMMANDS
    )
)
async def rotate_keys_handler(event):
    """Toggle Gemini API key rotation (admin-only, undocumented)."""
    user_id = event.sender_id
    if not llm_db.user_gemini_rotate_keys_p(
        user_id,
        rotate_keys_p=GEMINI_STT_ROTATE_KEYS_P,
        require_enabled_p=False,
        require_global_p=False,
        scope="stt",
    ):
        await event.reply(ADMIN_ONLY_COMMAND_IGNORED)
        return
    enabled = llm_db.toggle_gemini_rotate_keys_enabled(user_id=user_id, scope="stt")
    state = "enabled" if enabled else "disabled"
    await event.reply(f"Gemini key rotation {state}.")


@borg.on(bot_util.UserMessage(pattern=llm_db.gemini_api_key_command_pattern()))
async def set_key_handler(event):
    await _set_key_command(event, stt_providers.GEMINI)


@borg.on(bot_util.UserMessage(pattern=llm_db.api_key_command_pattern("vertex")))
async def set_vertex_key_handler(event):
    await _set_key_command(event, stt_providers.VERTEX)


@borg.on(bot_util.UserMessage(pattern=llm_db.api_key_command_pattern("openai")))
async def set_openai_key_handler(event):
    await _set_key_command(event, stt_providers.OPENAI)


async def _openai_backend_panel(event):
    """The text and buttons of the `/openaiProvider` menu."""
    user_id = event.sender_id
    current = get_openai_backend(user_id)
    codex_access = await _codex_access(event)
    text = (
        "**Where GPT transcription runs**\n\n"
        f"Now: {openai_providers.LABELS[current]}\n\n"
        "Your OpenAI key is the one the chat bot uses (/setOpenAIKey). "
        "A personal ChatGPT plan is connected in the chat bot with /ChatGPT_Login. "
        "OpenRouter is not offered here: its audio input is untested."
    )
    buttons = []
    for backend in stt_providers.OPENAI_BACKEND_CHOICES:
        if backend == openai_providers.CODEX and not codex_access:
            continue
        marker = "✓ " if backend == current else ""
        buttons.append(
            [
                _provider_button(
                    user_id,
                    f"{marker}{openai_providers.LABELS[backend]}",
                    f"gpt:{backend}",
                )
            ]
        )
    return text, buttons


async def _choose_openai_backend(event, backend: str) -> None:
    if backend not in stt_providers.OPENAI_BACKEND_CHOICES or (
        backend == openai_providers.CODEX and not await _codex_access(event)
    ):
        await event.answer("This option is not available to you.", alert=True)
        return
    try:
        set_openai_backend(event.sender_id, backend)
    except SttRequestError as exc:
        await event.answer(str(exc), alert=True)
        return
    await event.answer(f"GPT runs on {openai_providers.LABELS[backend]}.")
    text, buttons = await _openai_backend_panel(event)
    try:
        await event.edit(text, buttons=buttons, parse_mode="md", link_preview=False)
    except errors.MessageNotModifiedError:
        pass


@borg.on(bot_util.UserMessage(pattern=r"(?i)^/openaiProvider(?:@\w+)?\s*$"))
async def openai_backend_handler(event):
    if not await _require_private_setup(event):
        return
    _cancel_key_setup(event.sender_id)
    text, buttons = await _openai_backend_panel(event)
    await llm_util.send_info_message(
        event,
        text,
        buttons=buttons,
        parse_mode="md",
        link_preview=False,
        reply_to=False,
    )


MODEL_CALLBACK_PREFIX = "sttmodel_"
MODEL_MENU_COLUMNS = 2


def _model_menu_title(provider: str = "gemini") -> str:
    spec = stt_providers.PROVIDERS[provider]
    if provider == stt_providers.ANTIGRAVITY:
        return "**Transcription model**\n\nAntigravity uses Gemini 3.8 Flash with your Google plan."
    if provider == stt_providers.OPENAI:
        return (
            "**Transcription model**\n\n"
            f"GPT Astra is now {stt_providers.gpt_label(GPT_ASTRA)}. It hears audio "
            "and the sound of videos, and reads images, but does not see video. "
            "Choose where it runs with /openaiProvider."
        )
    auto = ", then ".join(
        stt_models.label_for(name) for name in spec.auto_models or STT_MODELS
    )
    return (
        "**Choose the transcription model**\n\n"
        f"Provider: {spec.label}. Change it with /provider.\n\n"
        f"Auto tries {auto}, and skips a model your API key cannot use. "
        "Any other choice uses that model alone.\n\n"
        + (
            "3.5 Transcribe is Google's speech-to-text model: it hears audio "
            "only, and writes plain text without speaker labels or emoji."
            if provider == stt_providers.GEMINI
            else "These are Vertex AI Express-mode models."
        )
    )


@borg.on(bot_util.UserMessage(pattern=r"(?i)^/model(?:@\w+)?\s*$"))
async def model_handler(event):
    """Presents the transcription model menu."""
    choice = get_model_choice(event.sender_id)
    provider = get_provider_choice(event.sender_id)
    await bot_util.present_options(
        event,
        title=_model_menu_title(provider),
        options={
            f"{provider}:{slug}": label
            for slug, label in stt_providers.model_options(provider).items()
        },
        current_value=f"{provider}:{stt_models.slug_for_choice(choice)}",
        callback_prefix=MODEL_CALLBACK_PREFIX,
        awaiting_key="stt_model_selection",
        n_cols=MODEL_MENU_COLUMNS,
        is_bot=True,
    )


@borg.on(events.CallbackQuery(pattern=MODEL_CALLBACK_PREFIX.encode()))
@callback_util.hold_bare_answers
async def model_callback_handler(event):
    """Saves the model the user pressed, for the presser."""
    slug = bot_util.unsanitize_callback_data(
        event.data.decode("utf-8").removeprefix(MODEL_CALLBACK_PREFIX)
    )
    provider = get_provider_choice(event.sender_id)
    if ":" in slug:
        menu_provider, slug = slug.split(":", 1)
        if menu_provider != provider:
            await event.answer(
                "Your provider has changed. Send /model again.", alert=True
            )
            return
    elif provider != stt_providers.GEMINI:
        # Menus from before provider support always belonged to AI Studio.
        await event.answer("Your provider has changed. Send /model again.", alert=True)
        return
    if slug not in stt_providers.model_options(provider):
        await event.answer(
            "That model is not offered by your current provider. Send /model again.",
            alert=True,
        )
        return
    if slug == stt_models.AUTO:
        choice, label = stt_models.AUTO, stt_models.AUTO_LABEL
    else:
        model = stt_models.model_for_slug(slug)
        if model is None:
            await event.answer(
                "That model is no longer offered. Send /model again.", alert=True
            )
            return
        choice, label = model.model_id, model.label
    try:
        set_model_choice(event.sender_id, choice)
    except SttRequestError as exc:
        await event.answer(str(exc), alert=True)
        return
    await event.answer(f"Transcription model: {label}")
    buttons = bot_util.option_buttons(
        {
            f"{provider}:{key}": label
            for key, label in stt_providers.model_options(provider).items()
        },
        current_value=f"{provider}:{slug}",
        callback_prefix=MODEL_CALLBACK_PREFIX,
    )
    try:
        await event.edit(buttons=util.build_menu(buttons, n_cols=MODEL_MENU_COLUMNS))
    except Exception:
        pass  # The menu is unchanged, or too old to edit.


@borg.on(bot_util.UserMessage(func=lambda e: _is_stt_stop_text(e.raw_text)))
async def stop_stt_handler(event):
    if (
        event.sender_id is None
        or guest_util.is_guest_answer(event.message)
        or getattr(event.message, "fwd_from", None)
        or getattr(event.message, "via_bot_id", None)
    ):
        return
    reply_id = getattr(event.message, "reply_to_msg_id", None)
    if reply_id is not None:
        targets = [
            request
            for request in _own_stt_requests(event.sender_id, chat_id=event.chat_id)
            if request.query is None
            and reply_id
            in (
                request.event.message.id,
                getattr(request.status_message, "id", None),
            )
        ]
        text = _stop_stt_requests(targets) if len(targets) <= 1 else STT_REPLY_TO_STOP
    elif event.is_private:
        text = _stop_stt_requests(_own_stt_requests(event.sender_id))
    else:
        text = STT_REPLY_TO_STOP
    await event.reply(text)


@borg.on(
    bot_util.UserMessage(
        func=lambda e: e.is_private
        and llm_db.is_awaiting_key(e.sender_id)
        and not e.text.startswith("/")
        and not _is_stt_stop_text(e.text)
        and not antigravity.is_callback_url(e.text)
    )
)
async def key_submission_handler(event):
    provider = llm_db.get_awaiting_service(event.sender_id)
    if provider in (stt_providers.GEMINI, stt_providers.VERTEX, stt_providers.OPENAI):
        await _submit_provider_key(event, provider, event.text.strip())


#: Media with nothing to transcribe. On layer 224 a rich message arrives as
#: empty text plus `MessageMediaUnsupported`, and a link preview would have its
#: preview photo downloaded and OCR'd.
NON_TRANSCRIBABLE_MEDIA_TYPES = (MessageMediaUnsupported, MessageMediaWebPage)


def is_transcribable_media(message) -> bool:
    return message.media is not None and not isinstance(
        message.media, NON_TRANSCRIBABLE_MEDIA_TYPES
    )


def is_transcribable_media_event(event) -> bool:
    """Whether EVENT carries media `media_handler` should transcribe."""
    return (
        is_transcribable_media(event)
        and bool(event.sender)
        and not guest_util.is_guest_answer(getattr(event, "message", None))
        and not _is_stt_stop_text(getattr(event, "raw_text", None))
    )


@borg.on(bot_util.UserMessage(func=is_transcribable_media_event))
async def media_handler(event):
    """
    Handles incoming messages with media. If the user is being prompted for an
    API key, this will cancel the prompt and attempt to process the media.
    """
    user_id = event.sender_id

    # If user sends media while being prompted for a key, cancel the flow.
    if llm_db.is_awaiting_key(user_id):
        _cancel_key_setup(user_id)
        await event.reply("API key setup cancelled. Processing your media instead...")

    group_id = event.grouped_id
    if group_id:
        if group_id in PROCESSED_GROUP_IDS:
            return  # Already processing this group

        PROCESSED_GROUP_IDS.add(group_id)
        try:
            # util.run_and_upload is assumed to handle downloading files from the event
            # into a temporary directory `cwd` and passing it to the awaited function.
            await _run_stoppable_media(event)
        finally:
            await asyncio.sleep(
                5
            )  # Give some grace time for all messages to be processed
            PROCESSED_GROUP_IDS.remove(group_id)
    else:
        await _run_stoppable_media(event)


#: What one request of a user who is no admin may download, and how many of
#: their requests run at a time; the others wait.
MEDIA_MAX_BYTES = 500 * request_limits.MB
MEDIA_SLOTS = request_limits.UserSlots(2)


async def _run_stoppable_media(event):
    if not await _may_transcribe(event):
        return
    request = ActiveStt(event=event, task=asyncio.current_task())
    cwd = f"{util.dl_base}{uuid.uuid4()}/"
    admin = await util.isAdmin(event)
    slot = contextlib.nullcontext() if admin else MEDIA_SLOTS.wait(event.sender_id)
    async with _track_stt(request), slot:
        await util.run_and_upload(
            event=event,
            to_await=llm_stt,
            cwd=cwd,
            max_bytes=None if admin else MEDIA_MAX_BYTES,
            disk=DISK,
            reply_exc=False,
        )


async def _may_transcribe(event) -> bool:
    """Whether the sender can transcribe; if not, tells them what is missing.

    Asked before the download, which costs more than the answer.
    """
    provider = get_provider_choice(event.sender_id)
    if provider == stt_providers.ANTIGRAVITY:
        if note := _antigravity_stt_access_error(event):
            await event.reply(note)
            return False
    if await _provider_ready(event, provider):
        return True
    await _start_key_setup(event, provider, switch=False)
    return False


# --- Guest mode ---
#: Transcripts of media that a mention replies to, in chats the bot is not in.
#: The protocol and its safety rules are in docs/guest_mode.md.

GUEST_MAX_AGE_SECONDS = 120
GUEST_MAX_CALLS_PER_HOUR = 30
GUEST_CLASSIC_LIMIT_UNITS = 4096
#: A rich message allows 32768 UTF-8 characters; counting bytes is the safe
#: reading.
GUEST_RICH_LIMIT_BYTES = 32000
GUEST_TRUNCATED_NOTE = (
    "\n\n_(Truncated; send me the media privately for the whole transcript.)_"
)
GUEST_PLACEHOLDER = "🎙 Transcribing…"
GUEST_NO_MEDIA_TEXT = (
    "No voice note, audio, video or image in your message or the one you " "replied to."
)
GUEST_INVITE_TEXT = (
    "To use me here, start me in a private chat and set an API key for "
    "Google AI Studio or Vertex AI first."
)

_guest_claims = guest_util.QueryClaims(
    backend=guest_util.redis_claim_backend(redis_util.get_redis)
)
_guest_limiter = guest_util.CallLimiter(
    backend=guest_util.redis_counter_backend(redis_util.get_redis)
)


def _guest_title() -> str:
    #: Required by Telegram but never shown.
    return getattr(borg.me, "first_name", None) or "Transcriber"


async def _guest_note(query, text, *, buttons=None):
    await guest_util.answer_note(
        borg, query, text, title=_guest_title(), buttons=buttons, logger=logger
    )


async def _finalize_guest_transcript(answer, text: str) -> None:
    """Classic Markdown when it fits one message, else rich, else cut short.

    The transcript prompt asks for Telegram Markdown (`__italic__`), which
    rich Markdown reads as bold, so classic is preferred.
    """
    parsed, _entities = telethon_markdown.parse(text)
    if tg_format.utf16_len(parsed) <= GUEST_CLASSIC_LIMIT_UNITS:
        await answer.finalize(text=text, parse_mode="md")
        return
    try:
        await answer.finalize(
            markdown=tg_format.truncate_utf8(
                media_lookup.without_remote_media(text),
                GUEST_RICH_LIMIT_BYTES,
                suffix=GUEST_TRUNCATED_NOTE,
            )
        )
        return
    except errors.FloodWaitError:
        raise
    except errors.RPCError as e:
        logger.warning("Telegram refused a rich transcript (%s); cutting it", e)
    #: The raw Markdown is never shorter than what it renders.
    await answer.finalize(
        text=tg_format.truncate_utf16(
            text, GUEST_CLASSIC_LIMIT_UNITS - 96, suffix=GUEST_TRUNCATED_NOTE
        ),
        parse_mode="md",
    )


async def guest_stt_handler(query):
    """Transcribes the media of a guest mention and its reference, if any.

    Only an explicit mention transcribes; a stop reply can cancel a live job.
    Transcripts of guest chats are not logged.
    """
    usernames = username_util.active_usernames(borg.me)
    if _is_stt_stop_text(query.text):
        if query.caller_id is not None:
            targets = _guest_stt_targets(query)
            text = (
                _stop_stt_requests(targets) if len(targets) <= 1 else STT_REPLY_TO_STOP
            )
            await _guest_note(query, text if query.references else STT_REPLY_TO_STOP)
        return
    if not guest_util.mentions(query.text, username=usernames):
        return
    caller_id = query.caller_id
    if caller_id is None:
        await _guest_note(query, "I can only answer people, not channels.")
        return
    event = guest_util.GuestEvent(query)
    provider = get_provider_choice(caller_id)
    if provider == stt_providers.ANTIGRAVITY:
        if note := _antigravity_stt_access_error(event):
            await _guest_note(query, note)
            return
    media = [m for m in query.messages if is_transcribable_media(m)]
    if not media:
        await _guest_note(query, GUEST_NO_MEDIA_TEXT)
        return
    if not await util.isAdmin(event) and not await _guest_limiter.allow(
        f"stt:{borg.me.id}:{caller_id}", limit=GUEST_MAX_CALLS_PER_HOUR
    ):
        await _guest_note(
            query,
            f"You have had {GUEST_MAX_CALLS_PER_HOUR} transcripts this hour; "
            "try again later, or send me the media privately.",
        )
        return
    if not get_provider_key(caller_id):
        if provider == stt_providers.ANTIGRAVITY:
            await _guest_note(query, antigravity.CONNECT_NEEDED)
            return
        await _guest_note(
            query,
            GUEST_INVITE_TEXT,
            buttons=[
                [
                    tg_compat.url_button(
                        "Start a private chat",
                        f"https://t.me/{usernames[0]}?start=guest",
                    )
                ]
            ],
        )
        return

    request = ActiveStt(event=event, task=asyncio.current_task(), query=query)
    try:
        inline_id = await tg_raw.answer_guest(
            borg,
            query_id=query.query_id,
            title=_guest_title(),
            text=request.progress_text(GUEST_PLACEHOLDER),
        )
    except Exception:
        #: Not retried: a second answer could post twice.
        logger.exception("Could not answer guest query %s", query.query_id)
        return

    async with tg_raw.InlineEditor(borg, inline_id) as editor:
        answer = guest_util.GuestAnswerMessage(editor, logger=logger)
        request.status_message = answer
        job_provider = get_provider_choice(caller_id)

        async def transcribe(*, cwd, event):
            nonlocal job_provider
            try:
                job = prepare_stt_job(
                    cwd,
                    user_id=caller_id,
                    codex_access=job_provider == stt_providers.OPENAI
                    and await _codex_access(request.event),
                )
                job_provider = job.provider
                if job_provider == stt_providers.ANTIGRAVITY:
                    if note := _antigravity_stt_access_error(request.event):
                        await answer.finalize(text=note)
                        return
            except SttRequestError as e:
                await answer.finalize(text=str(e))
                return
            except SttModelLoadError as e:
                raise e.__cause__
            try:
                transcription = await run_stt_job(
                    job, user_id=caller_id, status_message=answer
                )
            except (SttRequestError, stt_providers.ProviderError) as e:
                await answer.finalize(text=str(e))
                return
            text = transcription.text
            note = guest_util.album_note(query)
            await _finalize_guest_transcript(
                answer, f"{text}\n\n{note}" if note else text
            )

        cwd = f"{util.dl_base}{uuid.uuid4()}/"
        async with _track_stt(request):
            try:
                admin = await util.isAdmin(event)
                async with (
                    contextlib.nullcontext() if admin else MEDIA_SLOTS.wait(caller_id)
                ):
                    await util.run_and_get(
                        None,
                        transcribe,
                        cwd,
                        messages=media,
                        max_bytes=None if admin else MEDIA_MAX_BYTES,
                        disk=DISK,
                    )
            except request_limits.MediaRefused as e:
                await answer.finalize(text=str(e))
            except Exception as e:
                await llm_util.handle_llm_error(
                    event=event,
                    exception=e,
                    response_message=answer,
                    service=job_provider,
                    base_error_message=_stt_failure_message(
                        e,
                        job_provider,
                        fallback="Check /provider in our private chat.",
                    ),
                    error_id_p=True,
                    proxy_url=llm_util.gemini_proxy_url(),
                )
            finally:
                await util.remove_potential_file(cwd)


async def register_guest_mode():
    """Answers guest queries; a no-op on a user account or Telethon 1.43."""
    guest_util.register_guest_handler(
        borg,
        guest_stt_handler,
        claims=_guest_claims,
        max_age_seconds=GUEST_MAX_AGE_SECONDS,
        logger=logger,
    )


async def import_older_preferences():
    copied = stt_preferences.import_files()
    if copied:
        logger.info("STT: copied the settings files of %d users", copied)


async def remove_abandoned_downloads():
    removed = await asyncio.to_thread(util.remove_abandoned_downloads)
    if removed:
        logger.info("STT: deleted %d download folders of a killed run", len(removed))


# --- Initialization ---
antigravity_login.register(borg)
borg.loop.create_task(import_older_preferences())
borg.loop.create_task(remove_abandoned_downloads())
# Schedule the command menu setup to run on the bot's event loop upon loading.
borg.loop.create_task(bot_util.register_bot_commands(borg, BOT_COMMANDS))
borg.loop.create_task(register_guest_mode())
vertex_latest.start(borg.loop)
