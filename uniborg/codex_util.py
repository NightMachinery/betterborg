import asyncio
import ast
import dataclasses
import base64
import binascii
import hashlib
import io
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import ssl
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

from urllib.parse import urlparse

import httpx
import openai
from PIL import Image

from uniborg import prompts
from uniborg import chatgpt_plan, codex_aliases, codex_device, codex_pool, openai_providers, stream_driver, util
from uniborg.constants import OPENAI_CODEX_LUNA_RESERVE

CODEX_MODEL_PREFIX = "openai-codex/"
logger = logging.getLogger(__name__)

#: The `error.type` (bodies) or `error.code` (stream events) that marks a
#: ChatGPT plan allowance as spent, as opposed to an ordinary rate limit.
CODEX_USAGE_LIMIT_TYPE = "usage_limit_reached"
#: No plan window legitimately runs longer than this; beyond it the reported
#: deadline is nonsense and is discarded rather than trusted.
CODEX_USAGE_LIMIT_MAX_WINDOW_SECONDS = 45 * 24 * 3600
#: Bounds how much of an exception string is handed to `ast.literal_eval`.
CODEX_ERROR_STRING_MAX_CHARS = 8192
_CODEX_ERROR_STRING_RE = re.compile(r"^Error code: \d+ - ")
#: Fields read off an SDK stream event when it is not a plain mapping.
_USAGE_LIMIT_FIELDS = (
    "type",
    "code",
    "message",
    "plan_type",
    "resets_at",
    "resets_in_seconds",
)


@dataclass(frozen=True)
class TokenUsage:
    """What one Responses call consumed, as its `usage` reported."""

    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class CodexResponse:
    text: str
    finish_reason: Optional[str] = None
    previews_delivered: int = 0
    images_delivered: int = 0
    usage: Optional[TokenUsage] = None

    @property
    def has_image(self) -> bool:
        return bool(self.previews_delivered or self.images_delivered)


@dataclass(frozen=True)
class CodexImage:
    """One validated output; preview indices are zero-based and local to an item."""

    data: bytes
    item_id: str
    preview_index: Optional[int] = None
    file_extension: str = ".png"

    @property
    def is_preview(self) -> bool:
        return self.preview_index is not None


@dataclass(frozen=True)
class CodexUsageLimit:
    """A parsed `usage_limit_reached` rejection from the Codex backend."""

    message: Optional[str] = None
    plan_type: Optional[str] = None
    #: Timezone-aware UTC. None when the payload carried no usable deadline.
    resets_at: Optional[datetime] = None


class CodexStreamError(RuntimeError):
    def __init__(
        self,
        message: str,
        response: CodexResponse,
        *,
        usage_limit: Optional[CodexUsageLimit] = None,
    ):
        self.response = response
        self.usage_limit = usage_limit
        super().__init__(
            message
            + (
                " Already-delivered images have been kept; no regeneration was attempted."
                if response.has_image
                else ""
            )
        )


def _network_error_message(exc: Exception) -> Optional[str]:
    """Describe transport failures without copying URLs, headers or credentials.

    HTTPX sometimes retains DNS errors only as text on ConnectError. Match known
    signatures, but never send arbitrary transport exception text to Telegram.
    """
    if not isinstance(exc, (openai.APIConnectionError, httpx.TransportError)):
        return None
    chain = []
    seen = set()
    current = exc
    while current is not None and id(current) not in seen and len(chain) < 8:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )

    dns_signatures = (
        "temporary failure in name resolution",
        "name or service not known",
        "no address associated with hostname",
        "nodename nor servname provided, or not known",
    )
    if any(
        isinstance(error, socket.gaierror)
        or any(signature in str(error).lower() for signature in dns_signatures)
        for error in chain
    ):
        reason = "DNS lookup failed."
        advice = (
            "If this persists, the bot operator should check the server's DNS resolver."
        )
    elif any(
        isinstance(error, ssl.SSLCertVerificationError)
        or "certificate_verify_failed" in str(error).lower()
        for error in chain
    ):
        reason = "TLS certificate verification failed."
        advice = "The bot operator should check the server's certificates and proxy settings."
    elif any(isinstance(error, httpx.ConnectTimeout) for error in chain):
        reason = "Timed out while connecting to Codex."
        advice = "Try again shortly."
    elif any(isinstance(error, httpx.ReadTimeout) for error in chain):
        reason = "Timed out while waiting for Codex response data."
        advice = "Try again shortly."
    elif any(isinstance(error, httpx.PoolTimeout) for error in chain):
        reason = "Timed out waiting for an available HTTP connection."
        advice = "Try again shortly."
    elif any(isinstance(error, httpx.WriteTimeout) for error in chain):
        reason = "Timed out while sending the request to Codex."
        advice = "Try again shortly."
    elif isinstance(exc, openai.APITimeoutError):
        reason = "The Codex request timed out."
        advice = "Try again shortly."
    elif any(isinstance(error, httpx.ProxyError) for error in chain):
        reason = "The HTTP proxy connection failed."
        advice = "The bot operator should check the server's proxy settings."
    elif any(isinstance(error, ConnectionRefusedError) for error in chain):
        reason = "The network connection was refused."
        advice = "If this persists, the bot operator should check network and proxy connectivity."
    elif any(isinstance(error, httpx.RemoteProtocolError) for error in chain):
        reason = "The server or proxy interrupted the HTTP connection."
        advice = "Try again shortly."
    else:
        reason = "Could not connect to Codex or the connection was interrupted."
        advice = "Try again shortly. If this persists, the bot operator should check network and proxy connectivity."
    types = list(dict.fromkeys(type(error).__name__ for error in chain))
    return f"{reason}\nDetails: {' -> '.join(types)}\n{advice}"


def _field(value, name, default=None):
    return (
        value.get(name, default)
        if isinstance(value, dict)
        else getattr(value, name, default)
    )


def _decode_image(encoded: str) -> tuple[bytes, str]:
    try:
        data = base64.b64decode(encoded, validate=True)
        with Image.open(io.BytesIO(data)) as img:
            extension = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}.get(img.format)
            if extension is None:
                raise ValueError("Unsupported image format")
            img.verify()
        return data, extension
    except (TypeError, ValueError, binascii.Error, OSError, SyntaxError) as exc:
        raise ValueError("Codex returned malformed image data.") from exc


def _positive_number(value) -> Optional[float]:
    """A finite, strictly positive number, rejecting `bool` and non-numerics."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")) or number <= 0:
        return None
    return number


def _epoch_seconds(value) -> Optional[float]:
    seconds = _positive_number(value)
    if seconds is None:
        return None
    #: Some backends report milliseconds; no second-scale timestamp reaches 1e11.
    return seconds / 1000 if seconds > 1e11 else seconds


def _plausible_deadline(value: datetime, *, now: datetime) -> bool:
    return now < value <= now + timedelta(seconds=CODEX_USAGE_LIMIT_MAX_WINDOW_SECONDS)


def _usage_limit_deadline(fields: dict, *, now: datetime) -> Optional[datetime]:
    """`resets_at` wins over `resets_in_seconds`; each is range-checked alone.

    Validating them independently means a bogus absolute timestamp degrades to
    the relative one instead of losing the deadline altogether.
    """
    absolute = _epoch_seconds(fields.get("resets_at"))
    if absolute is not None:
        try:
            candidate = datetime.fromtimestamp(absolute, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            candidate = None
        if candidate is not None and _plausible_deadline(candidate, now=now):
            return candidate

    relative = _positive_number(fields.get("resets_in_seconds"))
    if relative is not None:
        try:
            candidate = now + timedelta(seconds=relative)
        except OverflowError:
            return None
        if _plausible_deadline(candidate, now=now):
            return candidate
    return None


def _literal_body(text: str) -> Optional[dict]:
    """The mapping inside openai's `Error code: N - {...}` message, else None.

    That message interpolates the decoded body with `repr`, so it is a Python
    literal with `'` quotes and `None` rather than JSON.
    """
    if len(text) > CODEX_ERROR_STRING_MAX_CHARS:
        return None
    stripped = _CODEX_ERROR_STRING_RE.sub("", text.strip(), count=1)
    try:
        value = ast.literal_eval(stripped)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _fields_from_object(payload) -> dict:
    """Best-effort extraction from an SDK event object rather than a mapping."""
    fields = {}
    for name in _USAGE_LIMIT_FIELDS:
        value = _field(payload, name)
        if value is not None:
            fields[name] = value
    return fields


def _usage_limit_mapping(payload) -> Optional[dict]:
    """The mapping that may carry usage-limit fields, from any accepted payload."""
    body = getattr(payload, "body", None)
    if body is None:
        if isinstance(payload, (dict, str)):
            body = payload
        elif isinstance(payload, BaseException):
            body = str(payload)
        else:
            body = _fields_from_object(payload)
    if isinstance(body, str):
        body = _literal_body(body)
    if not isinstance(body, dict):
        return None
    #: `.body` arrives already unwrapped; the message string keeps the wrapper,
    #: and this backend also uses `detail` (sometimes holding a bare string).
    for key in ("error", "detail"):
        nested = body.get(key)
        if isinstance(nested, dict):
            return nested
    return body


def _is_usage_limit(fields: dict) -> bool:
    #: Response bodies carry `type`; stream `error` events carry `code`.
    return CODEX_USAGE_LIMIT_TYPE in (fields.get("type"), fields.get("code"))


def parse_usage_limit(
    payload, *, now: Optional[datetime] = None
) -> Optional[CodexUsageLimit]:
    """Read a ChatGPT usage-limit rejection out of `payload`, or return None.

    `payload` may be an `openai.APIStatusError` (its decoded `.body` is used), a
    mapping such as a response body or a `response.*` stream `error` event, or
    the `Error code: 429 - {...}` string openai builds. An ordinary rate limit
    is not a usage limit and yields None. Never raises.
    """
    try:
        fields = _usage_limit_mapping(payload)
    except Exception:
        return None
    if not isinstance(fields, dict) or not _is_usage_limit(fields):
        return None

    now = now or datetime.now(timezone.utc)
    message = fields.get("message")
    plan_type = fields.get("plan_type")
    return CodexUsageLimit(
        message=message if isinstance(message, str) else None,
        plan_type=plan_type if isinstance(plan_type, str) else None,
        resets_at=_usage_limit_deadline(fields, now=now),
    )


def _stream_error_message(stream_event) -> str:
    """Keep the backend's own code and message instead of discarding them."""
    detail = " ".join(
        str(part)
        for part in (_field(stream_event, "code"), _field(stream_event, "message"))
        if part
    )
    base = "Codex backend reported a streaming error."
    return f"{base} {detail}" if detail else base


#: Reports the account's rate-limit meters. Not part of the Codex API surface
#: proper, which is why it sits on a different path from CODEX_BASE_URL.
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
#: Opting in is what makes the Reserve meter appear in the reply at all.
CODEX_RESERVE_HEADER = "x-openai-codex-luna-reserve"
#: The `limit_name` the Luna Reserve meter is reported under.
CODEX_RESERVE_LIMIT_NAME = "gpt-reserve"


@dataclass(frozen=True)
class CodexMeter:
    """One rate-limit window as the Codex usage endpoint reports it."""

    name: str
    allowed: bool
    used_percent: Optional[float] = None
    resets_at: Optional[datetime] = None
    window_seconds: Optional[int] = None


@dataclass(frozen=True)
class CodexUsage:
    """The account's regular allowance plus any separately metered pools."""

    plan_type: Optional[str] = None
    primary: Optional[CodexMeter] = None
    additional: tuple = ()

    def reserve(self) -> Optional[CodexMeter]:
        """The Luna Reserve meter, or None when this account has no Reserve."""
        for meter in self.additional:
            if meter.name.lower() == CODEX_RESERVE_LIMIT_NAME:
                return meter
        return None


def _epoch_to_datetime(value) -> Optional[datetime]:
    seconds = _epoch_seconds(value)
    if seconds is None:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _meter_from_rate_limit(name: str, rate_limit) -> Optional[CodexMeter]:
    if not isinstance(rate_limit, dict):
        return None
    window = rate_limit.get("primary_window")
    window = window if isinstance(window, dict) else {}
    used = window.get("used_percent")
    return CodexMeter(
        name=name,
        allowed=bool(rate_limit.get("allowed")),
        used_percent=float(used) if isinstance(used, (int, float)) else None,
        resets_at=_epoch_to_datetime(window.get("reset_at")),
        window_seconds=(
            window.get("limit_window_seconds")
            if isinstance(window.get("limit_window_seconds"), int)
            else None
        ),
    )


def _usage_from_payload(payload) -> Optional[CodexUsage]:
    if not isinstance(payload, dict):
        return None
    plan_type = payload.get("plan_type")
    additional = []
    for entry in payload.get("additional_rate_limits") or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("limit_name")
        meter = _meter_from_rate_limit(name, entry.get("rate_limit"))
        if isinstance(name, str) and meter is not None:
            additional.append(meter)
    return CodexUsage(
        plan_type=plan_type if isinstance(plan_type, str) else None,
        primary=_meter_from_rate_limit("primary", payload.get("rate_limit")),
        additional=tuple(additional),
    )


async def fetch_codex_usage(
    *,
    timeout: float = 20.0,
    account_id: Optional[str] = None,
    owner_id: Optional[int] = None,
) -> Optional[CodexUsage]:
    """Read a pool account's rate-limit meters, or None when unavailable.

    ACCOUNT_ID defaults to the account requests use now (`codex_pool.active`).
    OWNER_ID names a user's personal pool; None is the shared one.
    Used by status surfaces only, never on the request path. Never raises: a
    status panel must still render when this lookup fails.
    """
    try:
        if account_id is None:
            account = await codex_pool.active(owner_id)
            if account is None:
                return None
            account_id = account.account_id
        token, headers, _ = await asyncio.to_thread(
            _get_codex_auth, account_id, owner_id
        )
        request_headers = dict(headers)
        request_headers["Authorization"] = f"Bearer {token}"
        request_headers[CODEX_RESERVE_HEADER] = "1"
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(CODEX_USAGE_URL, headers=request_headers)
        if response.status_code != 200:
            print(f"Codex usage lookup returned HTTP {response.status_code}.")
            return None
        return _usage_from_payload(response.json())
    except Exception as exc:
        print(f"Codex usage lookup failed: {exc}")
        return None


def is_codex_model(model: str) -> bool:
    return bool(model and model.startswith(CODEX_MODEL_PREFIX))


def codex_model_name(model: str) -> str:
    """The slug sent for MODEL: for an alias, the model it points at now."""
    return codex_aliases.slug_for(model) or model.removeprefix(CODEX_MODEL_PREFIX)


def responses_model_name(model: str) -> str:
    """The model name sent for MODEL, a Codex or an OpenAI API model id."""
    if openai_providers.is_openai_api_model(model) or (
        openai_providers.is_chatgpt_plan_model(model)
    ):
        return openai_providers.openai_api_slug(model)
    return codex_model_name(model)


def is_responses_model(model: Optional[str]) -> bool:
    """MODEL is sent through the Responses API by `stream_codex_response`."""
    return bool(model) and (
        is_codex_model(model)
        or openai_providers.is_openai_api_model(model)
        or openai_providers.is_chatgpt_plan_model(model)
    )


def hears_audio(model: Optional[str]) -> bool:
    """MODEL, a Responses or provider-neutral GPT id, takes `input_audio`.

    A neutral id is judged by the slug its Codex alias points at, which is
    also the slug the OpenAI API is sent (`openai_providers.openai_api_slug`).
    """
    if openai_providers.is_neutral_gpt(model):
        model = openai_providers.backend_model(model, openai_providers.CODEX)
    if not is_responses_model(model):
        return False
    return codex_aliases.slug_hears_audio(responses_model_name(model))


# --- Audio input ---

#: The audio types the Responses API takes (OpenAI's audio understanding
#: guide, 2026-12-11). Raw PCM needs a sample rate, which a file lacks.
RESPONSES_AUDIO_TYPES = frozenset(
    {"audio/wav", "audio/mpeg", "audio/mp4", "audio/webm", "audio/ogg"}
)
#: Other names of those types. `audio/aac` is left out: it may be a raw ADTS
#: stream, not an MP4 container, so it is converted instead.
_AUDIO_TYPE_ALIASES = {
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/vnd.wave": "audio/wav",
    "audio/mp3": "audio/mpeg",
    "audio/x-m4a": "audio/mp4",
    "audio/m4a": "audio/mp4",
    "audio/opus": "audio/ogg",
    "audio/x-opus+ogg": "audio/ogg",
}
#: An inline audio data URL, prefix and base64 included, may be 50 MiB.
RESPONSES_AUDIO_DATA_URL_MAX_CHARS = 50 * 1024 * 1024


def responses_audio_type(mime_type: Optional[str]) -> Optional[str]:
    """MIME_TYPE as the Responses API names it, or None when it is not taken."""
    mime_type = (mime_type or "").split(";", 1)[0].strip().lower()
    mime_type = _AUDIO_TYPE_ALIASES.get(mime_type, mime_type)
    return mime_type if mime_type in RESPONSES_AUDIO_TYPES else None


def _audio_data_url_chars(mime_type: str, size: int) -> int:
    return len(f"data:{mime_type};base64,") + 4 * ((size + 2) // 3)


@dataclass(frozen=True)
class ResponsesAudio:
    mime_type: str
    data: bytes


async def responses_audio(data: bytes, mime_type: Optional[str]) -> ResponsesAudio:
    """DATA, of MIME_TYPE, in a form the Responses API takes inline.

    A type it does not take, or a file too large for a data URL, is converted
    to mono Ogg Opus, which also shrinks it. Raises `RuntimeError` when
    ffmpeg finds no sound in it.
    """
    accepted = responses_audio_type(mime_type)
    if accepted and (
        _audio_data_url_chars(accepted, len(data)) <= RESPONSES_AUDIO_DATA_URL_MAX_CHARS
    ):
        return ResponsesAudio(accepted, data)
    from uniborg import stt_models

    converted = await stt_models.ogg_opus_bytes(data)
    if converted is None:
        raise RuntimeError("The audio file has no sound track.")
    return ResponsesAudio("audio/ogg", converted)


def _audio_data_url_part(url: str) -> Optional[dict]:
    """The `input_audio` part for an audio data URL the Responses API takes."""
    if not isinstance(url, str) or not url.startswith("data:"):
        return None
    metadata, _, payload = url.partition(",")
    mime_type = responses_audio_type(metadata.removeprefix("data:").split(";", 1)[0])
    if mime_type is None or not metadata.endswith(";base64"):
        return None
    return {"type": "input_audio", "audio_url": f"data:{mime_type};base64,{payload}"}


def _token_usage(response) -> Optional[TokenUsage]:
    usage = _field(response, "usage")
    if usage is None:
        return None
    details = _field(usage, "input_tokens_details")

    def count(value) -> int:
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    return TokenUsage(
        input_tokens=count(_field(usage, "input_tokens")),
        cached_input_tokens=count(_field(details, "cached_tokens")),
        output_tokens=count(_field(usage, "output_tokens")),
    )


def is_luna_reserve_model(model: str) -> bool:
    """Whether `model` routes to the Luna Reserve rather than the plan allowance."""
    return bool(model) and codex_model_name(model) == codex_model_name(
        OPENAI_CODEX_LUNA_RESERVE
    )


def codex_prompt_cache_key(*, model: str, chat_id=None, user_id=None) -> str:
    """Build a stable, non-secret cache routing key for Codex Responses calls.

    ``user_id`` is accepted for backward compatibility with existing callers, but
    cache affinity is intentionally scoped only by model and chat.
    """
    raw_key = f"betterborg:codex:{codex_model_name(model)}:chat:{chat_id}"
    return "bb-codex-" + hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:32]


def _get_codex_auth(account_id: str, owner_id: Optional[int] = None):
    """The token, headers and base URL of the pool account ACCOUNT_ID.

    OWNER_ID names a user's personal pool; None is the shared one."""
    token, account = codex_pool.credentials(account_id, owner_id)
    return token, {"ChatGPT-Account-ID": account}, codex_device.BACKEND_URL


#: The catalog hides a model from clients older than its minimum version
#: (`gpt-6.3-astra` was missing for 0.174.0 and listed for 0.177.4), so the
#: bot sends a version no real release has reached yet. Once Codex releases
#: pass it, the installed CLI's version takes over (`catalog_client_version`).
CODEX_CATALOG_CLIENT_VERSION = "1.0.0"

_CODEX_VERSION_RE = re.compile(r"\b(\d+)\.(\d+)\.(\d+)\b")


def _version_tuple(version: str) -> tuple:
    match = _CODEX_VERSION_RE.search(version or "")
    return tuple(int(part) for part in match.groups()) if match else ()


def installed_codex_version() -> Optional[str]:
    """The `codex` CLI's version, such as "0.177.4", or None without one."""
    codex = shutil.which("codex") or os.path.expanduser("~/.local/bin/codex")
    try:
        output = subprocess.run(
            [codex, "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    match = _CODEX_VERSION_RE.search(output)
    return match.group(0) if match else None


def catalog_client_version(installed: Optional[str] = None) -> str:
    """The higher of `CODEX_CATALOG_CLIENT_VERSION` and INSTALLED."""
    if installed and _version_tuple(installed) > _version_tuple(
        CODEX_CATALOG_CLIENT_VERSION
    ):
        return installed
    return CODEX_CATALOG_CLIENT_VERSION


async def fetch_codex_catalog(*, timeout: float = 30.0) -> list:
    """The backend's model catalog (docs/codex_models.md): a list of dicts.

    Read with the pool account requests use now, or the first one when all
    are spent: the catalog does not count against the usage limit.
    """
    account = await codex_pool.active() or next(iter(codex_pool.accounts()), None)
    if account is None:
        raise RuntimeError(codex_pool.NO_ACCOUNT)
    token, headers, base_url = await asyncio.to_thread(
        _get_codex_auth, account.account_id
    )
    client_version = catalog_client_version(
        await asyncio.to_thread(installed_codex_version)
    )
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.get(
            f"{base_url}/models",
            params={"client_version": client_version},
            headers={"Authorization": f"Bearer {token}", **headers},
        )
        response.raise_for_status()
    return response.json().get("models") or []


def _is_image_data_url(url: str) -> bool:
    """Return True when a URL is an inline data URL with an image MIME type."""
    if not isinstance(url, str) or not url.startswith("data:"):
        return False

    metadata = url.split(",", 1)[0]
    mime_type = metadata.removeprefix("data:").split(";", 1)[0].lower()
    return mime_type.startswith("image/")


def _is_supported_codex_image_url(url: str) -> bool:
    """Codex image inputs support image data URLs and remote URLs.

    Betterborg currently produces inline data URLs for Telegram attachments;
    validate those strictly so video/audio/file parts cannot be forwarded as
    OpenAI Responses `input_image` content. Remote URLs are preserved for any
    future callers that pass them through.
    """
    if not isinstance(url, str) or not url:
        return False
    if url.startswith("data:"):
        return _is_image_data_url(url)

    scheme = urlparse(url).scheme.lower()
    return scheme in {"http", "https"}


async def _create_async_client(
    *,
    max_retries: Optional[int] = None,
    api_key: Optional[str] = None,
    plan_token: Optional[str] = None,
    plan_account_id: Optional[str] = None,
    codex_account: Optional[str] = None,
    codex_owner: Optional[int] = None,
) -> openai.AsyncOpenAI:
    """A client for the pool's CODEX_ACCOUNT (a user's personal pool when
    CODEX_OWNER is set), or with API_KEY one for the public OpenAI API."""
    if plan_account_id is not None:
        if not plan_token:
            raise chatgpt_plan.PlanError(codex_device.CONNECT_NEEDED)
        kwargs = {
            "api_key": plan_token,
            "base_url": codex_device.BACKEND_URL,
            "default_headers": {"ChatGPT-Account-ID": plan_account_id},
        }
    elif plan_token is not None:
        kwargs = {"api_key": plan_token, "base_url": chatgpt_plan.RESOURCE}
    elif api_key is not None:
        kwargs = {"api_key": api_key}
    else:
        if codex_account is None:
            raise chatgpt_plan.PlanError(codex_pool.NO_ACCOUNT)
        token, headers, base_url = await asyncio.to_thread(
            _get_codex_auth, codex_account, codex_owner
        )
        kwargs = {
            "api_key": token,
            "base_url": base_url,
            "default_headers": headers,
        }
    #: Left to the SDK default unless a caller caps it. A usage-limit 429 is not
    #: worth retrying, and the default of 2 triples the wait before we see it.
    if max_retries is not None:
        kwargs["max_retries"] = max_retries
    return openai.AsyncOpenAI(**kwargs)


def _content_part_to_codex(part: dict) -> Optional[dict]:
    part_type = part.get("type")
    if part_type == "text":
        text = part.get("text") or ""
        return {"type": "input_text", "text": text} if text else None

    if part_type == "image_url":
        image_url = (part.get("image_url") or {}).get("url")
        if _is_supported_codex_image_url(image_url):
            return {
                "type": "input_image",
                "image_url": image_url,
                "detail": "low",
            }
        #: Only a model that hears audio gets audio parts (`hears_audio`).
        return _audio_data_url_part(image_url)

    return None


def prepare_codex_response_kwargs(
    *,
    model: str,
    instructions: str,
    input_messages: list[dict],
    reasoning_effort: Optional[str] = None,
    tools: Optional[list[dict]] = None,
    prompt_cache_key: Optional[str] = None,
) -> dict:
    kwargs = {
        "model": responses_model_name(model),
        "input": input_messages,
        "store": False,
        "stream": True,
        "instructions": instructions or prompts.read("chat/codex-fallback"),
    }
    if reasoning_effort:
        kwargs["reasoning"] = {"effort": reasoning_effort}
    if prompt_cache_key:
        kwargs["prompt_cache_key"] = prompt_cache_key
    if tools:
        kwargs["tools"] = tools
    return kwargs


def messages_to_codex(messages: list[dict]) -> tuple[str, list[dict]]:
    instructions = []
    codex_messages = []

    for message in messages:
        role = message.get("role")
        content = message.get("content")

        if role == "system":
            if content:
                instructions.append(str(content))
            continue

        if role not in ("user", "assistant"):
            continue

        if isinstance(content, str):
            if content:
                codex_messages.append({"role": role, "content": content})
            continue

        if isinstance(content, list):
            converted_parts = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                converted_part = _content_part_to_codex(part)
                if converted_part:
                    converted_parts.append(converted_part)

            if converted_parts:
                if role == "assistant":
                    text = "\n".join(
                        part["text"]
                        for part in converted_parts
                        if part.get("type") == "input_text" and part.get("text")
                    )
                    if text:
                        codex_messages.append({"role": role, "content": text})
                else:
                    codex_messages.append({"role": role, "content": converted_parts})

    return "\n\n".join(instructions), codex_messages


async def stream_codex_response(**kwargs) -> CodexResponse:
    """One Responses request; see `_stream_codex_response` for the arguments.

    Without API_KEY or a preview plan token, it runs on a Codex pool: the
    shared one, or the personal pool of CODEX_OWNER (a user id) when given.
    It uses the account `codex_pool.active` picks, and the next one when
    the backend says that one is over its usage limit before anything was
    produced. That account is remembered as spent until its reset. When
    every account is spent, the last error is raised with the earliest reset
    as its deadline. The Luna Reserve is a meter of its own, so a limit there
    neither marks the account spent nor moves on.
    """
    owner = kwargs.get("codex_owner")
    if any(
        kwargs.get(name) is not None
        for name in ("api_key", "plan_token", "plan_account_id")
    ) or (owner is None and openai_providers.is_chatgpt_plan_model(kwargs["model"])):
        return await _stream_codex_response(**kwargs)
    rotate = not is_luna_reserve_model(kwargs["model"])
    tried = []
    last_error = None
    while True:
        account = await codex_pool.active(owner, exclude=tried)
        if account is None:
            break
        try:
            return await _stream_codex_response(
                **kwargs, codex_account=account.account_id
            )
        except CodexStreamError as exc:
            if exc.response.text or exc.response.has_image:
                raise
            if _login_lapsed(exc):
                logger.warning(
                    "The Codex login of %s has lapsed; trying the next account.",
                    account.label,
                )
            elif rotate and exc.usage_limit is not None:
                await codex_pool.mark_spent(
                    account.account_id, exc.usage_limit.resets_at, owner
                )
                logger.warning(
                    "Codex account %s is over its usage limit; trying the next one.",
                    account.label,
                )
            else:
                raise
            tried.append(account.account_id)
            last_error = exc
    if last_error is None:
        if not codex_pool.accounts(owner):
            raise CodexStreamError(
                codex_pool.NO_ACCOUNT if owner is None else codex_device.CONNECT_NEEDED,
                CodexResponse(text=""),
            )
        last_error = CodexStreamError(
            "Every shared Codex account is over its usage limit."
            if owner is None
            else "Every ChatGPT account you linked has reached its usage limit.",
            CodexResponse(text=""),
            usage_limit=CodexUsageLimit(),
        )
    reset = await codex_pool.earliest_reset(owner)
    if reset is not None and last_error.usage_limit is not None:
        last_error.usage_limit = dataclasses.replace(
            last_error.usage_limit, resets_at=reset
        )
    raise last_error


def _login_lapsed(exc: CodexStreamError) -> bool:
    """EXC says its pool account's login no longer works."""
    cause = exc.__cause__
    return isinstance(cause, chatgpt_plan.PlanError) or (
        getattr(cause, "status_code", None) == 401
    )


async def _stream_codex_response(
    *,
    event,
    response_message,
    model: str,
    messages: list[dict],
    reasoning_effort: Optional[str] = None,
    tools: Optional[list[dict]] = None,
    edit_interval: float = 0.8,
    prompt_cache_key: Optional[str] = None,
    image_callback: Optional[Callable[[CodexImage], Awaitable[None]]] = None,
    max_retries: Optional[int] = None,
    api_key: Optional[str] = None,
    plan_token: Optional[str] = None,
    plan_account_id: Optional[str] = None,
    codex_account: Optional[str] = None,
    codex_owner: Optional[int] = None,
) -> CodexResponse:
    """Deliver images serially; callback success means Telegram accepted the image.

    API_KEY and preview PLAN_TOKEN authenticate to the public Responses API.
    A PLAN_ACCOUNT_ID routes a personal token to the Codex backend, and a
    CODEX_ACCOUNT the pool's account (of the user CODEX_OWNER, when set; the
    shared pool otherwise). A personal pool gets the hosted tools only, like
    a PLAN_ACCOUNT_ID.

    Callback failures stop this request without retrying generation. Cancellation
    propagates after resource cleanup; already-delivered images remain intact.
    With `response_message` None, the text is collected without partial edits.
    """
    if plan_account_id is not None or codex_owner is not None:
        # The bot has no dispatcher for local or custom tools. Build the list
        # from the two hosted tool types even if a caller supplies other fields.
        kinds = [tool.get("type") for tool in tools or [] if isinstance(tool, dict)]
        tools = []
        if "web_search" in kinds:
            tools.append({"type": "web_search"})
        if "image_generation" in kinds and image_callback is not None:
            tools.append({"type": "image_generation", "partial_images": 3})
    instructions, input_messages = messages_to_codex(messages)
    kwargs = prepare_codex_response_kwargs(
        model=model,
        instructions=instructions,
        input_messages=input_messages,
        reasoning_effort=reasoning_effort,
        tools=tools,
        prompt_cache_key=prompt_cache_key,
    )
    result = CodexResponse(text="")
    previews_seen = set()
    images_seen = set()
    # Track individual text parts so terminal events only fill missing parts.
    text_parts = {}
    editor = stream_driver.PacedEditor(response_message, edit_interval=edit_interval)
    client = None
    stream = None
    completed = False
    usage_limit = None
    if (
        openai_providers.is_chatgpt_plan_model(model)
        and not plan_token
        and codex_owner is None
    ):
        raise CodexStreamError(chatgpt_plan.CONNECT_NEEDED, result)

    def text_key(item_id, output_index, content_index):
        return (item_id if item_id is not None else output_index, content_index)

    def add_text(key, text, *, delta=False):
        if not text:
            return
        if delta:
            text_parts[key] = text_parts.get(key, "") + text
        elif key not in text_parts:
            text_parts[key] = text
        result.text = "".join(text_parts.values())

    async def deliver_image(item_id, encoded, preview_index=None):
        if not isinstance(item_id, str) or not item_id:
            raise ValueError("Codex image output is missing its item identity.")
        if preview_index is not None:
            if type(preview_index) is not int or preview_index < 0:
                raise ValueError("Codex returned an invalid image preview index.")
            identity = (item_id, preview_index)
            seen = previews_seen
        else:
            identity = item_id
            seen = images_seen
        if identity in seen:
            return
        data, extension = _decode_image(encoded)
        if image_callback is None:
            raise RuntimeError(
                "Codex returned an image without an image delivery callback."
            )
        try:
            await image_callback(CodexImage(data, item_id, preview_index, extension))
        except Exception as exc:
            raise RuntimeError("Failed to deliver a Codex image to Telegram.") from exc
        seen.add(identity)
        if preview_index is None:
            result.images_delivered += 1
        else:
            result.previews_delivered += 1

    async def consume_item(item, output_index):
        item_id = _field(item, "id")
        if _field(item, "type") == "image_generation_call":
            if _field(item, "status") not in (None, "completed"):
                raise RuntimeError("Codex image generation did not complete.")
            await deliver_image(item_id, _field(item, "result"))
        elif _field(item, "type") == "message":
            for content_index, part in enumerate(_field(item, "content", []) or []):
                if _field(part, "type") in ("output_text", "refusal"):
                    add_text(
                        text_key(item_id, output_index, content_index),
                        _field(part, "text") or _field(part, "refusal"),
                    )

    try:
        if plan_account_id is not None:
            client = await _create_async_client(
                max_retries=0, plan_token=plan_token, plan_account_id=plan_account_id
            )
        elif plan_token is None:
            client = await _create_async_client(
                max_retries=max_retries,
                api_key=api_key,
                codex_account=codex_account,
                **({} if codex_owner is None else {"codex_owner": codex_owner}),
            )
        else:
            payload_bytes = len(json.dumps(kwargs, ensure_ascii=False).encode())
            if payload_bytes > chatgpt_plan.CONTEXT_BYTES:
                raise chatgpt_plan.PlanError(
                    "This chat exceeds the ChatGPT plan pilot's context budget. "
                    "Start a new topic or use a shorter history."
                )
            client = await _create_async_client(max_retries=0, plan_token=plan_token)
        stream = await client.responses.create(**kwargs)
        async for stream_event in stream:
            event_type = _field(stream_event, "type")
            if event_type in ("response.output_text.delta", "response.refusal.delta"):
                key = text_key(
                    _field(stream_event, "item_id"),
                    _field(stream_event, "output_index"),
                    _field(stream_event, "content_index", 0),
                )
                add_text(key, _field(stream_event, "delta"), delta=True)
                #: Even for an empty delta, so the pace is checked per event.
                await editor.show(result.text)
            elif event_type in ("response.output_text.done", "response.refusal.done"):
                key = text_key(
                    _field(stream_event, "item_id"),
                    _field(stream_event, "output_index"),
                    _field(stream_event, "content_index", 0),
                )
                add_text(
                    key, _field(stream_event, "text") or _field(stream_event, "refusal")
                )
            elif event_type == "response.image_generation_call.partial_image":
                preview_index = _field(stream_event, "partial_image_index")
                if preview_index is None:
                    raise ValueError("Codex image preview is missing its index.")
                await deliver_image(
                    _field(stream_event, "item_id"),
                    _field(stream_event, "partial_image_b64"),
                    preview_index,
                )
            elif event_type == "response.output_item.done":
                await consume_item(
                    _field(stream_event, "item"), _field(stream_event, "output_index")
                )
            elif event_type in (
                "response.completed",
                "response.failed",
                "response.incomplete",
            ):
                response = _field(stream_event, "response")
                result.finish_reason = _field(response, "status")
                result.usage = _token_usage(response)
                # Preserve any completed outputs even when the response later fails.
                for index, item in enumerate(_field(response, "output", []) or []):
                    if _field(item, "status") in (None, "completed"):
                        await consume_item(item, index)
                if event_type != "response.completed" or result.finish_reason not in (
                    None,
                    "completed",
                ):
                    if plan_token is not None:
                        error = _field(response, "error")
                        raise chatgpt_plan.PlanError(
                            chatgpt_plan.request_error(_field(error, "code"))
                        )
                    raise RuntimeError(
                        f"Codex response ended with {result.finish_reason or event_type}."
                    )
                completed = True
            elif event_type == "error":
                #: A plain RuntimeError here; raising CodexStreamError inside the
                #: try would be re-wrapped below and duplicate the message.
                usage_limit = parse_usage_limit(stream_event)
                if plan_token is not None:
                    raise chatgpt_plan.PlanError(
                        chatgpt_plan.request_error(_field(stream_event, "code"))
                    )
                raise RuntimeError(_stream_error_message(stream_event))
        if not completed:
            raise RuntimeError("Codex stream ended before response completion.")
        if not result.text.strip() and not result.has_image:
            raise RuntimeError("Codex returned an empty result (no text or images).")
        return result
    except Exception as exc:
        if plan_token is not None:
            if plan_account_id is not None:
                if getattr(exc, "status_code", None) in (401, 403):
                    raise CodexStreamError(codex_device.CONNECT_NEEDED, result) from None
                if usage_limit is not None or parse_usage_limit(exc) is not None:
                    raise CodexStreamError("Your Codex plan has reached its usage limit.", result) from None
            message = (
                str(exc) if isinstance(exc, chatgpt_plan.PlanError)
                else chatgpt_plan.request_error(
                    getattr(exc, "code", None), status=getattr(exc, "status_code", None)
                )
            )
            raise CodexStreamError(message, result) from None
        network_message = _network_error_message(exc)
        if network_message is not None:
            logger.warning(
                "Codex network request failed (%s): %s",
                codex_model_name(model),
                network_message,
            )
        raise CodexStreamError(
            network_message or str(exc),
            result,
            usage_limit=usage_limit or parse_usage_limit(exc),
        ) from exc
    finally:
        # Cleanup errors must not mask generation failures or cancellation.
        for name, resource in (("stream", stream), ("client", client)):
            if resource is not None:
                try:
                    await resource.close()
                except Exception as exc:
                    print(f"Error closing Codex {name}: {exc}")


async def complete_codex_text(
    *,
    model: str,
    instructions: str,
    text: str,
    reasoning_effort: Optional[str] = None,
    prompt_cache_key: Optional[str] = None,
    max_retries: Optional[int] = 0,
) -> str:
    """One Codex request outside any chat: the reply's text.

    It raises `CodexStreamError` like `stream_codex_response`, with
    `usage_limit` set when the account's meter is spent. `max_retries`
    defaults to 0, so a usage-limit 429 fails at once.
    """
    response = await stream_codex_response(
        event=None,
        response_message=None,
        model=model,
        messages=[
            {"role": "system", "content": instructions},
            {"role": "user", "content": text},
        ],
        reasoning_effort=reasoning_effort,
        prompt_cache_key=prompt_cache_key,
        max_retries=max_retries,
    )
    return response.text
