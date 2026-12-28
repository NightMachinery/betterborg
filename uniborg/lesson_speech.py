"""The foreign sentences of a language lesson, spoken by Gemini.

A lesson answer sets every sentence in bold on a line of its own, with a table
of its words right below (`prompts/magic/language-lesson.md`). `sentences` finds
them in the answer as Telegram shows it, so nothing has to be remembered per
message, and `speak` turns them into one voice message, kept on disk
(`store`): asking for the same sentences again costs nothing.
"""

import asyncio
import base64
from dataclasses import dataclass, field
from enum import Enum
import hashlib
from pathlib import Path
import re
from typing import Iterable, Optional

from uniborg import media_store, state_paths, tts_util, util

#: Best first. Each has a daily limit of its own on a free key.
MODELS = ("gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts")


class Speed(str, Enum):
    SLOW = "slow"
    NORMAL = "normal"


#: These models read their text word for word, so the pace goes beside it.
STYLES = {
    Speed.SLOW: (
        "speaking slowly and clearly, like a patient teacher reading to a "
        "beginner, with a pause after each sentence"
    ),
    Speed.NORMAL: (
        "clear and natural, at everyday conversational speed, with a short "
        "pause after each sentence"
    ),
}
_PAUSE = " <short pause>\n"

#: Opus counts its samples at this rate whatever the input had.
_OPUS_RATE = 48000

_BOLD_LINE_RE = re.compile(r"\*\*(?P<text>[^*]+)\*\*")
#: A table's rule, or a row of empty cells, which Telegram may put on top.
_EMPTY_ROW_RE = re.compile(r"\|[\s|:-]*")
_WORD_RE = re.compile(r"[^\W\d_]+")


class SpeechUnavailable(Exception):
    """No voice message, for a reason to tell the user in the message's words."""


@dataclass(frozen=True)
class Voice:
    """A Gemini key to try, and where it works."""

    api_key: str
    provider: str


def _ogg_samples(data: bytes) -> int:
    page = data.rfind(b"OggS")
    return int.from_bytes(data[page + 6 : page + 14], "little") if page >= 0 else 0


@dataclass(frozen=True)
class Speech:
    #: OGG with Opus, as Telegram's voice messages are.
    data: bytes
    #: The best model was used up, so the lighter one spoke.
    lighter_p: bool = False
    #: What made it just now; None for a kept one.
    model: Optional[str] = field(default=None, compare=False)
    spoken_by: Optional[Voice] = field(default=None, compare=False)

    @property
    def seconds(self) -> int:
        """The length, read from the position of the last OGG page."""
        samples = _ogg_samples(self.data)
        return max(1, round(samples / _OPUS_RATE)) if samples else 0


def _words(text: str) -> set:
    return {word.lower() for word in _WORD_RE.findall(text)}


def sentences(text: str) -> list:
    """The lesson sentences in the answer TEXT, in order, each once.

    TEXT is Markdown with tables, or its classic form
    (`tg_format.classic_markdown`). A bold line counts when the row below it
    holds mostly words of that line; so a bold title over a table of forms
    does not.
    """
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line and not _EMPTY_ROW_RE.fullmatch(line)]
    found = {}
    for line, below in zip(lines, lines[1:]):
        match = _BOLD_LINE_RE.fullmatch(line)
        if match is None or not (below.startswith("|") or " · " in below):
            continue
        header = _words(below)
        if header and 2 * len(header & _words(match["text"])) >= len(header):
            found.setdefault(match["text"].strip())
    return list(found)


#: Kept long, since a free key allows only a few requests a day. 13 s of speech
#: take about 50 KB.
store = media_store.MediaStore(
    state_paths.state_file("llm_chat_media", "lesson_speech.sqlite3"),
    ttl_seconds=180 * media_store.DAY_SECONDS,
    max_total_bytes=200 * 2**20,
)


def _key(texts: Iterable[str], *, voice: str, model: str, speed: Speed) -> str:
    raw = "\0".join((model, voice, speed.value, *texts))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def _kept(texts, *, voice: str, speed: Speed) -> Optional[Speech]:
    for model in MODELS:
        info = await store.get(_key(texts, voice=voice, model=model, speed=speed))
        if info is not None:
            return Speech(base64.b64decode(info.data), lighter_p=model != MODELS[0])
    return None


def _status(exc: Exception) -> Optional[int]:
    return getattr(exc, "code", None) or getattr(exc, "status_code", None)


def _key_refused(exc: Exception) -> bool:
    return _status(exc) in (401, 403) or "API_KEY_INVALID" in str(exc)


async def speak(
    texts: list,
    *,
    speed: Speed,
    voice: str,
    language_code: str,
    keys: Iterable[Voice],
    user_id: int,
) -> Speech:
    """TEXTS read by VOICE, with a pause after each; kept for the next time.

    Every one of KEYS is tried on the best model before any on the lighter
    one. Raises `SpeechUnavailable` when no key can speak now.
    """
    kept = await _kept(texts, voice=voice, speed=speed)
    if kept is not None:
        return kept
    keys = list(keys)
    if not keys:
        raise SpeechUnavailable("This needs a Gemini key. Set one with /setGeminiKey.")
    used_up = False
    refused = set()
    for model in MODELS:
        for key in keys:
            if key in refused:
                continue
            try:
                path = await tts_util.generate_tts_audio(
                    _PAUSE.join(texts),
                    voice=voice,
                    model=model,
                    api_key=key.api_key,
                    user_id=user_id,
                    gemini_provider=key.provider,
                    delivery=STYLES[speed],
                    language_code=language_code,
                )
            except Exception as exc:
                if _status(exc) == 429:
                    used_up = True
                elif _key_refused(exc):
                    refused.add(key)
                else:
                    raise
                continue
            try:
                data = await asyncio.to_thread(Path(path).read_bytes)
            finally:
                await util.async_remove_file(path)
            await store.put(
                _key(texts, voice=voice, model=model, speed=speed),
                media_store.MediaInfo(
                    storage_type=media_store.STORAGE_BASE64,
                    data=base64.b64encode(data).decode("ascii"),
                    mime_type="audio/ogg",
                ),
            )
            return Speech(
                data, lighter_p=model != MODELS[0], model=model, spoken_by=key
            )
    if used_up:
        raise SpeechUnavailable(
            "Your Gemini key has reached its limit for speech. "
            "A free key allows only a few a day, so try again later."
        )
    raise SpeechUnavailable(
        "Google refuses your Gemini key for speech. Check it with /setGeminiKey."
    )
