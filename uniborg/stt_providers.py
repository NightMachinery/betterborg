"""Provider metadata and the key-only Vertex transport for STT.

No project, region or service-account credentials are needed for Express mode.
HTTP clients are created inside the STT proxy context, including key validation.
"""

import asyncio
import base64
import json
from dataclasses import dataclass, field
from functools import partial
from typing import Dict, Optional

import httpx

from uniborg import (
    antigravity,
    chatgpt_plan,
    codex_aliases,
    codex_util,
    ffmpeg,
    gemini_providers,
    gpt_video,
    key_sharing,
    key_usage,
    openai_providers,
    prompts,
    stt_models,
)
from uniborg.constants import GEMINI_FLASH_LATEST, GEMINI_FLASH_LITE_LATEST, GPT_ASTRA

GEMINI = gemini_providers.AI_STUDIO
VERTEX = gemini_providers.VERTEX
ANTIGRAVITY = gemini_providers.ANTIGRAVITY
#: GPT models, on the backend the user's `/openaiProvider` picks.
OPENAI = "openai"
OPENAI_API_BASE = "https://api.openai.com/v1"


@dataclass(frozen=True)
class Provider:
    label: str
    key_url: str
    api_base: str
    model_ids: tuple[str, ...] = ()
    auto_models: tuple[str, ...] = ()
    #: The newest Flash Lite: it reads the files a speech model cannot hear.
    soundless_model: str = GEMINI_FLASH_LITE_LATEST


PROVIDERS = {
    GEMINI: Provider(
        gemini_providers.LABELS[GEMINI],
        "https://aistudio.google.com/app/apikey",
        "https://generativelanguage.googleapis.com/v1beta/models",
    ),
    VERTEX: Provider(
        gemini_providers.LABELS[VERTEX],
        "https://console.cloud.google.com/vertex-ai/studio/overview",
        f"{gemini_providers.VERTEX_API_BASE}/models",
        #: Every STT model (checked 2026-10-16). The `-latest` aliases are sent
        #: as `gemini_providers.VERTEX_LATEST_IDS` says.
        (
            GEMINI_FLASH_LATEST,
            GEMINI_FLASH_LITE_LATEST,
            "gemini/gemini-3.8-flash",
            "gemini/gemini-3.7-flash",
            "gemini/gemini-3.6-flash",
            "gemini/gemini-3.5-flash",
            "gemini/gemini-3.5-flash-lite",
            "gemini/gemini-3.1-flash-lite",
            "gemini/gemini-3-flash-preview",
            "gemini/gemini-2.5-flash",
            "gemini/gemini-2.5-flash-lite",
            "gemini/gemini-3.5-transcribe",
        ),
        #: The newest Flash and Flash Lite, then the speech model for files
        #: with sound.
        (
            GEMINI_FLASH_LATEST,
            GEMINI_FLASH_LITE_LATEST,
            "gemini/gemini-3.5-transcribe",
        ),
    ),
    ANTIGRAVITY: Provider(
        gemini_providers.CHAT_LABELS[ANTIGRAVITY],
        "",
        "",
        model_ids=("gemini/gemini-3.8-flash",),
        auto_models=("gemini/gemini-3.8-flash",),
    ),
    OPENAI: Provider(
        "OpenAI GPT",
        "https://platform.openai.com/api-keys",
        OPENAI_API_BASE,
        model_ids=(GPT_ASTRA,),
        auto_models=(GPT_ASTRA,),
    ),
}

#: The backends `/openaiProvider` offers for transcription: chat's, without
#: OpenRouter, whose audio input is untested.
OPENAI_BACKEND_CHOICES = tuple(
    provider
    for provider in openai_providers.LABELS
    if provider != openai_providers.OPENROUTER
)


def normalize_provider(provider: str | None) -> str:
    return provider if provider in PROVIDERS else GEMINI


def resolve_model(provider: str, model: str) -> str:
    """MODEL as PROVIDER names it: Vertex has no `-latest` aliases."""
    if provider == VERTEX:
        return gemini_providers.vertex_model_id(model)
    return model


def model_options(provider: str) -> dict[str, str]:
    """The menu of PROVIDER; one without a model list offers every Gemini model."""
    supported = PROVIDERS[provider].model_ids
    return {
        slug: label
        for slug, label in stt_models.menu_options().items()
        if slug == stt_models.AUTO
        or (
            stt_models.model_for_slug(slug).model_id in supported
            if supported
            else stt_models.model_for_slug(slug).kind != stt_models.GPT
        )
    }


def normalize_model(provider: str, choice: str | None) -> str:
    choice = stt_models.normalize_choice(choice)
    return (
        choice
        if stt_models.slug_for_choice(choice) in model_options(provider)
        else stt_models.AUTO
    )


class ProviderError(Exception):
    """A safe API error: no request URL, key, or raw Google error body."""

    def __init__(self, provider: str, status_code: int):
        self.status_code = status_code
        label = PROVIDERS[provider].label
        if status_code in (401, 403):
            detail = "The key was rejected or lacks access. Check it with /provider."
        elif status_code == 400:
            detail = "The key or request was rejected. Check the key and media format."
        elif status_code == 404:
            detail = "The model is not found for API version or this key."
        elif status_code == 429:
            detail = "Rate limit or quota exceeded. Try again later."
        elif status_code == 413:
            detail = "The media is too large. Try a smaller file or another provider."
        else:
            detail = "The API request failed. Try again later."
        super().__init__(f"{label} API error {status_code}: {detail}")


async def _post(
    provider: str, model: str, action: str, key: str, body: dict, *, timeout=600
):
    url = f"{PROVIDERS[provider].api_base}/{model.removeprefix('gemini/')}:{action}"
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(url, headers={"x-goog-api-key": key}, json=body)
    if response.status_code != 200:
        raise ProviderError(provider, response.status_code)
    try:
        payload = response.json()
    except ValueError:
        raise RuntimeError(
            f"{PROVIDERS[provider].label} returned an invalid response."
        ) from None
    if not isinstance(payload, dict):
        raise RuntimeError(f"{PROVIDERS[provider].label} returned an invalid response.")
    return payload


async def _validate_openai_key(key: str) -> None:
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.get(
            f"{OPENAI_API_BASE}/models", headers={"Authorization": f"Bearer {key}"}
        )
    if response.status_code != 200:
        raise ProviderError(OPENAI, response.status_code)


async def validate_key(provider: str, key: str) -> None:
    """Check the intended endpoint without generating text."""
    if provider == OPENAI:
        await _validate_openai_key(key)
        return
    payload = await _post(
        provider,
        "gemini-2.5-flash-lite",
        "countTokens",
        key,
        {"contents": [{"role": "user", "parts": [{"text": "test"}]}]},
        timeout=30,
    )
    if not isinstance(payload.get("totalTokens"), int):
        raise RuntimeError(
            "The provider could not validate this key. Please try again."
        )


async def transcribe_google(
    *,
    model: str,
    attachments,
    key: str,
    prompt: str,
    schema,
    provider: str = VERTEX,
    uploads=None,
    low_resolution: bool = False,
) -> str:
    """The answer of Gemini MODEL on AI Studio or Vertex AI, over its REST API.

    UPLOADS are `gemini_files.UploadedFile`s, sent in place of ATTACHMENTS.
    """
    parts = [{"text": prompt}]
    if uploads:
        for file in uploads:
            parts.append(
                {"fileData": {"mimeType": file.mime_type, "fileUri": file.uri}}
            )
    else:
        for attachment in attachments:
            parts.append(
                {
                    "inlineData": {
                        "mimeType": attachment.resolve_type()
                        or "application/octet-stream",
                        "data": base64.b64encode(attachment.content_bytes()).decode(
                            "ascii"
                        ),
                    }
                }
            )
    config = {
        "temperature": 0,
        "responseMimeType": "application/json",
        "responseJsonSchema": schema.model_json_schema(),
    }
    if low_resolution:
        config["mediaResolution"] = "MEDIA_RESOLUTION_LOW"
    payload = await _post(
        provider,
        model,
        "generateContent",
        key,
        {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": config,
        },
    )
    text = "".join(
        part.get("text", "")
        for candidate in (payload.get("candidates") or [])[:1]
        for part in (candidate.get("content") or {}).get("parts", [])
        if not part.get("thought")
    )
    if not text.strip():
        raise RuntimeError(
            f"{PROVIDERS[provider].label} returned no transcription. "
            "Try another model with /model."
        )
    return text


async def transcribe_antigravity(
    *, user_id, model, attachments, prompt, schema, progress=None
):
    media = []
    byte_count = 0
    for attachment in attachments:
        mime = attachment.resolve_type()
        if mime in antigravity.IMAGE_TYPES:
            files = [(mime, attachment.content_bytes())]
        elif stt_models.has_sound(attachment):
            try:
                sound = await stt_models.audio_inputs([attachment])
            except stt_models.NoSoundError:
                continue
            files = [(audio.mime_type, audio.data) for audio in sound.audio]
        else:
            continue
        for mime, data in files:
            byte_count += len(data)
            if byte_count > antigravity.MAX_MEDIA_BYTES:
                raise antigravity.AntigravityError(
                    "This job is too large for Antigravity. Split it into smaller clips."
                )
            media.append(
                {
                    "type": "image" if mime.startswith("image/") else "audio",
                    "mimeType": mime,
                    "data": base64.b64encode(data).decode("ascii"),
                }
            )
    if not media:
        raise antigravity.AntigravityError(
            "Send an audio clip, an image, or a video with sound."
        )

    chunks = []

    async def collect(text):
        chunks.append(text)

    on_wait = partial(progress, "Waiting for Antigravity") if progress else None
    on_started = partial(progress, "Connecting to Google Antigravity…") if progress else None

    def on_queue(position):
        progress(f"Waiting for Antigravity (queue position {position})")

    async with antigravity.backend.turn_worker(
        user_id, wait=True, on_wait=on_wait,
        on_queue=on_queue if progress else None, on_started=on_started,
    ) as client:
        session = await client.new_session()
        await client.set_model(session, model, "low")
        await client.prompt(
            json_prompt(prompt, schema),
            collect,
            media=media,
        )
    text = "".join(chunks).strip()
    text = without_code_fence(text)
    if not text:
        raise antigravity.AntigravityError(
            "Antigravity did not return a transcription."
        )
    return text


def without_code_fence(text: str) -> str:
    """TEXT without the code fence around the whole of it, if there is one."""
    fence = "`" * 3
    if len(text) < 2 * len(fence) or not (
        text.startswith(fence) and text.endswith(fence)
    ):
        return text
    return text[len(fence) : -len(fence)].removeprefix("json").strip()


def json_prompt(prompt: str, schema, *, sees_video: bool = False) -> str:
    """PROMPT, asking for an answer in SCHEMA, for a model without schema support."""
    about_videos = "" if sees_video else prompts.read("transcribe/videos-as-audio")
    return (
        prompt
        + about_videos
        + prompts.read("transcribe/json-format").format(
            schema=json.dumps(schema.model_json_schema())
        )
    )


# --- GPT models ---


class GptTranscriptionError(Exception):
    """A GPT transcription that cannot run; the message is for the user."""


#: The ChatGPT plan is connected in the chat bot; its login is shared.
PLAN_CONNECT_NEEDED = (
    "Your ChatGPT plan connection needs setup or renewal. Send /ChatGPT_Login "
    "to the chat bot privately, or choose another backend with /openaiProvider."
)


@dataclass(frozen=True)
class GptRoute:
    """Where one GPT transcription runs (`openai_providers.choose_backend`)."""

    #: The provider-neutral GPT id.
    model: str
    backend: str
    #: The OpenAI API keys to try, in order, when a backend is the API.
    keys: tuple[str, ...] = ()
    fallback: Optional[str] = None
    #: Why this backend answers, for the user.
    note: Optional[str] = None
    #: The user's own OpenAI key when it has credit: the only key that stands
    #: in while the Codex gate is down.
    own_key: Optional[str] = None
    #: Whose each of `keys` is.
    owners: Dict[str, int] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class GptTranscript:
    #: The model's JSON reply.
    raw: str
    #: Why the backend that answered did, for the user.
    note: Optional[str] = None
    #: Whose access paid (`key_usage`); None for the user's own ChatGPT plan.
    payer_id: Optional[int] = None
    backend: Optional[str] = None
    #: The model id on that backend.
    model: Optional[str] = None
    usage: Optional[codex_util.TokenUsage] = None
    #: For the user: which pictures of the videos the model got, if not all it asked
    #: for.
    sampled_video: Optional[str] = None
    #: Why the model got only the sound of a video, if so.
    unseen_video: Optional[str] = None


async def gpt_route(
    *,
    user_id: int,
    model: str,
    provider: str,
    codex_access: bool,
    quota: openai_providers.QuotaMemory,
    own_key,
    chosen: bool = True,
) -> GptRoute:
    """The route of USER_ID's MODEL on PROVIDER, keys known to be spent last."""
    if provider == openai_providers.CHATGPT_PLAN:
        if not chatgpt_plan.linked(user_id):
            raise GptTranscriptionError(PLAN_CONNECT_NEEDED)
        return GptRoute(model, provider)
    credentials = key_sharing.chain(
        user_id, "openai", codex_access=codex_access, own_key=own_key
    )
    keys = [credential.api_key for credential in credentials]
    own = key_sharing.own_credential(credentials)
    fresh = [key for key in keys if not await quota.key_spent_until(key)]
    spent = [key for key in keys if key not in fresh]
    route = openai_providers.choose_backend(
        provider,
        codex_access=codex_access,
        openai_any=bool(keys),
        openai_usable=bool(fresh),
        codex_exhausted=bool(await quota.codex_spent_until()),
        chosen=chosen,
    )
    if route.backend == openai_providers.CODEX and not codex_access:
        raise GptTranscriptionError(
            "Codex is not enabled for you. Choose another backend with /openaiProvider."
        )
    return GptRoute(
        model,
        route.backend,
        keys=tuple(fresh + spent),
        fallback=route.fallback,
        note=route.note,
        own_key=own.api_key if own is not None and own.api_key in fresh else None,
        owners={c.api_key: c.owner_id for c in credentials},
    )


GPT_VIDEO_TOO_LONG = (
    f"GPT hears at most {gpt_video.SOUND_MAX_SECONDS // 60} minutes of sound per "
    "request. Send a shorter part, or choose Google AI Studio with /provider."
)

#: The order and the owners of a user's keys are in the chat bot's /keys.
NEXT_KEY_NOTE = (
    "An OpenAI key was {failure}, so I used the next one in your order (/keys in the"
    " chat bot)."
)


async def _gpt_parts(attachments, *, sees_video: bool = False) -> list[dict]:
    """Chat-format parts for ATTACHMENTS: their sound as audio, images as images.

    With SEES_VIDEO, a video file stays one, for `gpt_video`.
    """
    parts = []
    sounding = []
    for attachment in attachments:
        mime_type = stt_models.mime_type(attachment)
        if mime_type.startswith("image/"):
            data = base64.b64encode(attachment.content_bytes()).decode("ascii")
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{data}"},
                }
            )
        elif sees_video and attachment.path and mime_type.startswith("video/"):
            info = await ffmpeg.video_info(attachment.path)
            seconds = (
                info.seconds if info else await ffmpeg.duration(attachment.path) or 0
            )
            if seconds > gpt_video.SOUND_MAX_SECONDS and (
                info is None or info.has_audio
            ):
                raise GptTranscriptionError(GPT_VIDEO_TOO_LONG)
            parts.append(gpt_video.local_part(attachment.path, look=True))
        elif stt_models.has_sound(attachment):
            sounding.append(attachment)
    if sounding:
        try:
            sound = await stt_models.audio_inputs(sounding)
        except stt_models.NoSoundError:
            sound = None
        for item in sound.audio if sound else ():
            audio = await codex_util.responses_audio(item.data, item.mime_type)
            data = base64.b64encode(audio.data).decode("ascii")
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{audio.mime_type};base64,{data}"},
                }
            )
    if not parts:
        raise GptTranscriptionError(
            "Send an audio clip, an image, or a video with sound."
        )
    return parts


async def transcribe_gpt(
    *,
    route: GptRoute,
    user_id: int,
    attachments,
    prompt: str,
    schema,
    quota: openai_providers.QuotaMemory,
    reasoning_effort: str = "low",
) -> GptTranscript:
    """The JSON transcript of ATTACHMENTS by ROUTE's model.

    An OpenAI key out of credit, or a Codex account over its usage limit, is
    remembered in QUOTA, and ROUTE's fallback backend tries, as in the chat. Another
    key also stands in for one that is rejected or rate limited. While the Codex gate
    is down, only the user's own key stands in for it. The transcript's `note` tells
    of each such move.
    """
    if any(stt_models.has_sound(attachment) for attachment in attachments) and not (
        codex_util.hears_audio(route.model)
    ):
        raise GptTranscriptionError(
            f"{gpt_label(route.model)} cannot hear audio. "
            "Choose a Gemini provider with /provider."
        )
    sees_video = codex_util.sees_video(route.model)
    parts = await _gpt_parts(attachments, sees_video=sees_video)
    instructions = json_prompt(prompt, schema, sees_video=sees_video)
    messages = [
        {"role": "system", "content": instructions},
        {"role": "user", "content": parts},
    ]

    async def respond(backend, *, payer_id=None, **credentials):
        model = openai_providers.backend_model(route.model, backend)
        response = await codex_util.stream_codex_response(
            event=None,
            response_message=None,
            model=model,
            messages=messages,
            reasoning_effort=reasoning_effort,
            max_retries=0,
            **credentials,
        )
        if response.unseen_video and response.silent_video:
            raise GptTranscriptionError(
                "I cannot transcribe this video: it has no sound, and "
                f"{response.unseen_video}."
            )
        return GptTranscript(
            response.text,
            "\n".join(filter(None, notes)) or None,
            payer_id=payer_id,
            backend=backend,
            model=model,
            usage=response.usage,
            sampled_video=response.sampled_video,
            unseen_video=response.unseen_video,
        )

    last_error = None
    keys, notes = route.keys, [route.note]
    for backend in (route.backend, route.fallback):
        if backend == openai_providers.OPENAI:
            if not keys:
                last_error = GptTranscriptionError(
                    "No OpenAI API key is set. Add one with /setOpenAIKey."
                )
            for position, key in enumerate(keys, 1):
                try:
                    return await respond(
                        backend, api_key=key, payer_id=route.owners.get(key)
                    )
                except Exception as exc:
                    failure = key_sharing.classify_key_failure(exc)
                    if failure is None:
                        raise
                    spent = openai_providers.is_insufficient_quota(exc)
                    if spent:
                        await quota.mark_key_spent(key)
                    if position < len(keys):
                        notes.append(NEXT_KEY_NOTE.format(failure=failure.value))
                    elif not spent:
                        raise
                    elif backend != route.fallback:
                        notes = [openai_providers.OPENAI_SPENT_NOTE]
                    last_error = exc
        elif backend == openai_providers.CODEX:
            try:
                return await respond(backend, payer_id=key_usage.CODEX_PAYER)
            except codex_util.CodexStreamError as exc:
                own_key_p = route.fallback == openai_providers.OPENAI and route.own_key
                if exc.gate_down and own_key_p:
                    keys, notes = (route.own_key,), [openai_providers.GATE_DOWN_NOTE]
                elif exc.usage_limit is not None:
                    await quota.mark_codex_spent(exc.usage_limit.resets_at)
                    notes = [openai_providers.CODEX_SPENT_NOTE]
                else:
                    raise
                last_error = exc
        elif backend == openai_providers.CHATGPT_PLAN:
            if await asyncio.to_thread(chatgpt_plan.device_linked, user_id):
                #: The user's own pool; it rotates across the accounts.
                return await respond(backend, codex_owner=user_id)
            try:
                token = (
                    await asyncio.to_thread(chatgpt_plan.credentials, user_id)
                )[0]
            except chatgpt_plan.PlanError:
                raise GptTranscriptionError(PLAN_CONNECT_NEEDED) from None
            return await respond(backend, plan_token=token)
        elif backend is not None:
            raise ValueError(f"Unknown GPT backend: {backend!r}")
    raise last_error or GptTranscriptionError("No GPT backend is available.")


def gpt_label(model: str) -> str:
    """`GPT-6.3 Astra` for the neutral MODEL: the model its alias points at now."""
    codex_id = openai_providers.backend_model(model, openai_providers.CODEX)
    resolution = codex_aliases.resolution_for(codex_id)
    return resolution.display_name if resolution else stt_models.label_for(model)
