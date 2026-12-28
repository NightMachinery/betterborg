import asyncio
from contextvars import ContextVar
from pynight.common_icecream import (
    ic,
)  #: used for debugging, DO NOT REMOVE even if currently unused
from pynight.common_files import (
    mime_guess,
)
from pynight.common_iterable import (
    to_iterable,
)
import traceback
import os
import time
import uuid
import base64
import binascii
import copy
import io
import mimetypes
import re
import json
import tempfile
import hashlib
import html
import secrets
from datetime import datetime, timedelta, timezone
import pytz
from pathlib import Path
from shutil import rmtree
from itertools import groupby
from functools import partial

import httpx
import litellm
from cachetools import TTLCache

# litellm._turn_on_debug()

from litellm.llms.vertex_ai.gemini.transformation import (
    _gemini_convert_messages_with_history,
)
from google import genai
from google.genai import types
from google.api_core import exceptions as google_exceptions
from telethon import events, errors, functions
from telethon.tl.functions.messages import GetMessagesReactionsRequest
from telethon.tl.types import (
    DocumentAttributeAudio,
    Message,
    MessageActionRequestedPeerSentMe,
    MessageMediaUnsupported,
    MessageService,
    PeerUser,
    ReplyKeyboardHide,
    RequestPeerTypeUser,
    RequestedPeerUser,
    UpdateNewMessage,
    User,
    UpdateMessageReactions,
)
from pydantic import BaseModel, Field, model_validator
from typing import Any, Callable, Optional, List, Dict, Sequence, Tuple
from dataclasses import dataclass, field, replace
from enum import Enum

REACTION_REFRESH_CHUNK_SIZE = 100


def _reaction_refresh_chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _iter_reaction_updates(updates):
    if isinstance(updates, UpdateMessageReactions):
        yield updates
        return

    update = getattr(updates, "update", None)
    if isinstance(update, UpdateMessageReactions):
        yield update

    for update in getattr(updates, "updates", None) or []:
        if isinstance(update, UpdateMessageReactions):
            yield update


async def _refresh_message_reactions(client, chat_id, messages: List[Message]) -> None:
    """Populate Message.reactions using cache and Telegram's reaction refresh endpoint.

    Telethon's get_messages()/iter_messages() can return messages with
    reactions=None even when Telegram has reaction metadata. The refresh endpoint
    returns UpdateMessageReactions objects keyed by message ID; copy those
    reactions back onto the already-selected Message objects before history
    conversion reads them.
    """
    if not messages:
        return

    await history_util.hydrate_message_reactions(chat_id, messages)

    if IS_BOT:
        return

    messages_by_id = {
        getattr(message, "id", None): message
        for message in messages
        if getattr(message, "id", None) is not None
    }
    if not messages_by_id:
        return

    try:
        input_chat = await client.get_input_entity(chat_id)
    except Exception:
        return

    for message_ids in _reaction_refresh_chunks(
        list(messages_by_id), REACTION_REFRESH_CHUNK_SIZE
    ):
        try:
            updates = await client(
                GetMessagesReactionsRequest(peer=input_chat, id=message_ids)
            )
        except Exception:
            continue

        for update in _iter_reaction_updates(updates):
            message = messages_by_id.get(getattr(update, "msg_id", None))
            if message is not None:
                reactions = getattr(update, "reactions", None)
                message.reactions = reactions
                await history_util.record_message_reactions(
                    chat_id,
                    message.id,
                    reactions,
                    updated_at=getattr(update, "date", None),
                )


# Import uniborg utilities and storage
from uniborg import util
from uniborg import telegram_queue
from uniborg import llm_db
from uniborg import llm_util
from uniborg import antigravity, antigravity_telegram, gemini_providers, prompts, vertex_latest
from uniborg.llm_util import (
    AutoDeleteMode,
    AUTO_DELETE_TIME,
    send_info_message as send_info_message_generic,
)
from uniborg import ffmpeg
from uniborg import tts_util
from uniborg import history_util
from uniborg.history_util import LAST_N_MAX
from uniborg import bot_util
from uniborg import callback_util
from uniborg import tg_compat
from uniborg.topics import (
    ReplyTarget,
    TopicRootCache,
    is_real_reply,
    resolve_reply_target,
)
from uniborg.storage import UserStorage
from uniborg.constants import (
    BOT_META_INFO_PREFIX,
    BOT_META_INFO_LINE,
    DEFAULT_FILE_LENGTH_THRESHOLD,
    DEFAULT_FILE_ONLY_LENGTH_THRESHOLD,
    GEMINI_FLASH_LATEST,
    GEMINI_FLASH_LITE_LATEST,
    GEMINI_HELIUM,
    GEMINI_NEON,
    DEEPSEEK_FLASH,
    GEMINI_CHAT_ROTATE_KEYS_P,
    ADMIN_ONLY_COMMAND_IGNORED,
    OR_OPENAI_SOL,
    OR_OPENAI_LATEST,
    OPENAI_CODEX_SOL,
    OPENAI_CODEX_ASTRA,
    OPENAI_CODEX_LATEST,
    OPENAI_CODEX_LUNA_RESERVE,
    GPT_SOL,
    GPT_ASTRA,
)

# Import live mode utilities
from uniborg import gemini_live_util
from uniborg import chatgpt_plan, codex_device, codex_pool, codex_util
from uniborg import key_sharing
from uniborg import key_usage
from uniborg import openai_providers
from uniborg import stt_models, stt_preferences, stt_providers
from uniborg import title_util
from uniborg.command_pattern import LINE_ARGUMENT, line_argument
from uniborg import topic_titles
from uniborg import llm_models
from uniborg import llm_chat_config
from uniborg.llm_models import DEFAULT_REASONING_EFFORT, ModelSpec

# Redis utilities for smart context state persistence
from uniborg import redis_util
from uniborg import public_http, request_limits
from uniborg import common_util
from uniborg import topics
from uniborg import codex_aliases
from uniborg import draft_stream
from uniborg import stream_driver
from uniborg.stream_driver import (
    STREAM_MODE_NAMES,
    STREAM_SCOPE_GROUPS,
    STREAM_SCOPE_NAMES,
    STREAM_SCOPE_PRIVATE,
    StreamMode,
)
from uniborg import guest_util, username_util
from uniborg import lesson_notes, lesson_speech, media_lookup, media_store
from uniborg import tg_format
from uniborg import tg_raw

# --- Constants and Configuration ---
GEMINI_NATIVE_FILE_MODE = os.getenv(
    "GEMINI_NATIVE_FILE_MODE",
    "files",
    # "base64",
)
# DEFAULT_CHECK_GEMINI_CACHED_FILES_P = True
DEFAULT_CHECK_GEMINI_CACHED_FILES_P = False
NOT_SET_HERE_DISPLAY_NAME = "Not Set for This Chat Specifically"
NOT_SET_IN_TOPIC_DISPLAY_NAME = "Not Set for This Topic"

# Use the litellm model naming convention.
# See https://docs.litellm.ai/docs/providers/gemini
DEFAULT_MODEL = GEMINI_HELIUM  #: Do NOT change the default model unless explicitly instructed to.
# Alternatives:
# - "gemini/gemini-2.5-pro"
# Old 2.5 version: "gemini/gemini-2.5-flash"
##

# Prefix-to-model mapping for hardcoded model selection
#: @hiddenDep Update `Quick Model Selection Shortcuts` in `/help` command to reflect changes here.
PREFIX_MODEL_MAPPING = {
    (".fl", ".فل"): GEMINI_FLASH_LITE_LATEST,
    #: `.f` is the best Gemini model free API keys can use; `.g` is a paid one.
    (".f", ".ف"): GEMINI_HELIUM,
    (".g", ".ج"): GEMINI_NEON,
    (".d", ".د"): DEEPSEEK_FLASH,
    #: GPT families answer on the user's /openaiProvider.
    (".cl", ".چل"): (GPT_SOL, "low"),
    (".cm", ".چم"): (GPT_SOL, "medium"),
    (".ch", ".چه"): (GPT_SOL, "high"),
    (".cx", ".چخ"): (GPT_SOL, "xhigh"),
    (".cxx", ".چخخ"): (GPT_SOL, "max"),
    (".c", ".چ"): (GPT_SOL, "medium"),
    #: `.a` belongs to advanced_get, so Astra uses `.as`.
    (".asl", ".اسل"): (GPT_ASTRA, "low"),
    (".asm", ".اسم"): (GPT_ASTRA, "medium"),
    (".ash", ".اسه"): (GPT_ASTRA, "high"),
    (".asx", ".اسخ"): (GPT_ASTRA, "xhigh"),
    (".asxx", ".اسخخ"): (GPT_ASTRA, "max"),
    (".as", ".اس"): (GPT_ASTRA, "medium"),
}

CODEX_PREFIX_MODEL_MAPPING = {
    #: The Luna Reserve meter, which survives the regular allowance running out.
    (".cr", ".چر"): (OPENAI_CODEX_LUNA_RESERVE, "medium"),
}

# Restricted Codex prefixes, which have no public-provider meaning. Recognize
# these for denied requests too, so they cannot silently become prompt text.
DENIED_CODEX_PREFIX_MODEL_MAPPING = dict(CODEX_PREFIX_MODEL_MAPPING)

CODEX_ACCESS_DENIED = "Codex access is not enabled for you."
CODEX_IMAGEGEN_ACCESS_DENIED = "Codex image generation access is not enabled for you."
CODEX_IMAGEGEN_MODEL_CONFLICT = "`.i` can only be combined with a Codex model."
CODEX_SETTINGS_UNCHANGED = "Your saved model settings are unchanged."
#: The timezone absolute times are presented in.
DISPLAY_TIMEZONE = "Asia/Tehran"

#: Sets reasoning effort for one message without changing the model. Available
#: to everyone; a level the model does not accept is ignored by the resolver.
#: `.t` plus a level's alias: `.tn`, `.tl`, `.tm`, `.th`, `.tx` and `.txx`.
#: @hiddenDep Update `Quick Model Selection Shortcuts` in `/help` to match.
EFFORT_PREFIX_MAPPING = {
    f".t{alias}": level for level, alias in llm_models.REASONING_LEVEL_ALIASES.items()
}

# Pattern constants
COMMON_PATTERN_SUFFIX = r"(?:\s+|$)"

# Global registry for tracking all prompt registrations for help generation
PROMPT_REGISTRY = []


def _register_manual_prompt(shortcut, description):
    """Register a manually defined prompt for help generation."""
    PROMPT_REGISTRY.append(
        {
            "shortcut": shortcut,
            "description": description,
            "versions": [],
            "default_version": None,
        }
    )


def _extract_shortcut_from_pattern(pattern):
    r"""Extract user-friendly shortcut from regex pattern.

    Examples:
        "^\.teach" -> ".teach"
    """
    res = pattern.replace("^\\", "")
    res = res.replace(r"\.", ".")
    res = res.replace("(?:", "(")
    res = res.replace(")?", ")")
    # res = res.replace("(?:", "/").replace(")?", "")

    return res


@dataclass
class PromptVersion:
    path_infix: str
    patterns: list[str]
    description: Optional[str] = None

    @classmethod
    def from_string(cls, version_str: str) -> "PromptVersion":
        return cls(f"v{version_str}", [re.escape(version_str)])


def _register_prompt_family(
    *,
    pattern_prefix,
    file_base,
    default_version,
    versions=[],
    pattern_suffix=COMMON_PATTERN_SUFFIX,
    content_postfix="",
    versioned_file_base=None,
    regex_flags=re.IGNORECASE,
    description="",
):
    r"""
    Helper function to register a family of related prompts with versions.

    Args:
        pattern_prefix: Regex prefix (e.g., r"^\.teach")
        file_base: Base filename for prompts (e.g., "socratic_teacher")
        default_version: Default version used for base pattern (e.g., "1.3")
        versions: List of PromptVersion or str to create patterns for
        pattern_suffix: Regex suffix, defaults to COMMON_PATTERN_SUFFIX
        content_postfix: Text to append to loaded prompt content (e.g., language instructions)
        versioned_file_base: Alternative file base for versioned files
        regex_flags: Regex compilation flags, defaults to re.IGNORECASE
        description: Human-readable description of what this prompt family does
    """
    replacements = {}

    # Base pattern (uses default version)
    default_version = (
        default_version
        if isinstance(default_version, PromptVersion)
        else PromptVersion.from_string(default_version)
    )
    base_pattern = f"{pattern_prefix}{pattern_suffix}"
    base_file = f"{file_base}_{default_version.path_infix}.md"
    replacements[re.compile(base_pattern, regex_flags)] = partial(_legacy_replacement, base_file, content_postfix)

    # Convert strings to PromptVersion objects
    prompt_versions = [
        v if isinstance(v, PromptVersion) else PromptVersion.from_string(str(v))
        for v in versions
    ]

    # Versioned patterns
    for version in prompt_versions:
        version_file_base = versioned_file_base if versioned_file_base else file_base
        version_file = f"{version_file_base}_{version.path_infix}.md"
        version_content = partial(_legacy_replacement, version_file, content_postfix)

        # Create pattern for each pattern in this version
        for pattern in version.patterns:
            version_pattern = f"{pattern_prefix}{pattern}{pattern_suffix}"
            replacements[re.compile(version_pattern, regex_flags)] = version_content

    # Register this prompt family for help generation
    # Extract the base shortcut from pattern_prefix (e.g., "^\.teach" -> ".teach")
    base_shortcut = _extract_shortcut_from_pattern(pattern_prefix)

    # Convert PromptVersion objects to version strings for display
    version_strings = []
    for v in prompt_versions:
        if hasattr(v, "patterns"):
            # Clean up regex patterns in version patterns for display
            cleaned_patterns = [_extract_shortcut_from_pattern(p) for p in v.patterns]
            version_strings.extend(cleaned_patterns)
        else:
            version_strings.append(str(v))

    PROMPT_REGISTRY.append(
        {
            "shortcut": base_shortcut,
            "description": description,
            "versions": version_strings,
            "default_version": default_version,
        }
    )

    return replacements


def _legacy_replacement(filename, postfix):
    return prompts.legacy(filename) + (postfix() if callable(postfix) else postfix)


PROMPT_REPLACEMENTS = {
    re.compile(r"^\.\.\.$", re.IGNORECASE): partial(prompts.read, "magic/continue"),
    re.compile(r"^\.ocr$", re.MULTILINE | re.IGNORECASE): partial(prompts.read, "magic/ocr"),
    re.compile(r"^\.suma$", re.MULTILINE | re.IGNORECASE): partial(prompts.read, "magic/summarize-audio"),
    re.compile(r"^\.sumaauto$", re.MULTILINE | re.IGNORECASE): lambda: prompts.read("magic/summarize-audio") + "\n\n" + prompts.read("chat/match-language"),
    re.compile(
        r"^\.sumafa$", re.MULTILINE | re.IGNORECASE
    ): partial(prompts.read, "magic/summarize-audio-fa"),
    #: Rewrite LessWrong and Alignment Forum links to their readable mirrors.
    re.compile(
        r"\bhttps?://(?:www\.)?(lesswrong\.com|alignmentforum\.org)/",
        re.IGNORECASE,
    ): r"https://greaterwrong.com/",
}
##
TELEGRAM_SUTCSE_REWRITE_PATTERN_PREFIX = r"^\.tlg"
TELEGRAM_SUTCSE_REWRITE_FILE_NAME = "Telegram_SUTCSE_rewrite"
telegram_sutcse_rewrite_postfix = f"\n---\n"

TELEGRAM_SUTCSE_REWRITE_PROMPTS = _register_prompt_family(
    pattern_prefix=TELEGRAM_SUTCSE_REWRITE_PATTERN_PREFIX,
    file_base=TELEGRAM_SUTCSE_REWRITE_FILE_NAME,
    default_version=PromptVersion("v1", []),
    versions=[],
    pattern_suffix=r"(?:\s+|$)",
    content_postfix=telegram_sutcse_rewrite_postfix,
    description="Rewrite content in Telegram style",
)
PROMPT_REPLACEMENTS.update(TELEGRAM_SUTCSE_REWRITE_PROMPTS)
##
TEACH_PATTERN_PREFIX = r"^\.teach"
TEACH_FILE_NAME = "socratic_teacher"

TEACH_PROMPTS = _register_prompt_family(
    pattern_prefix=TEACH_PATTERN_PREFIX,
    file_base=TEACH_FILE_NAME,
    default_version="1.3",
    versions=[
        "1",
        "1.1",
        "1.2",
        "1.3",
        "1.4",
        "2",
    ],  #: 1.4 possibly best for material already studied
    content_postfix="\n",
    description="Socratic teaching mode - helps learn through guided questions",
)
PROMPT_REPLACEMENTS.update(TEACH_PROMPTS)
##
DEEP_RESEARCH_PATTERN_PREFIX = r"^\.res(?:earch)?"
DEEP_RESEARCH_FILE_NAME = "deep_research"

DEEP_RESEARCH_PROMPTS = _register_prompt_family(
    pattern_prefix=DEEP_RESEARCH_PATTERN_PREFIX,
    file_base=DEEP_RESEARCH_FILE_NAME,
    default_version="1",
    versions=[],
    description="Deep research mode - helps find and synthesize information",
)
PROMPT_REPLACEMENTS.update(DEEP_RESEARCH_PROMPTS)
##
REDTEAM_PATTERN_PREFIX = r"^\.red(?:team)?"
REDTEAM_FILE_NAME = "redteam"

REDTEAM_PROMPTS = _register_prompt_family(
    pattern_prefix=REDTEAM_PATTERN_PREFIX,
    file_base=REDTEAM_FILE_NAME,
    default_version="1.1",
    versions=["1", "1.1"],
    content_postfix=lambda: "\n\n" + prompts.read("chat/match-language") + "\n---\n",
    description="find flaws",
)
PROMPT_REPLACEMENTS.update(REDTEAM_PROMPTS)
##
EXTRACTOR_PATTERN_PREFIX = r"^\.ext(?:ract)?"
EXTRACTOR_FILE_NAME = "extractor"

EXTRACTOR_PROMPTS = _register_prompt_family(
    pattern_prefix=EXTRACTOR_PATTERN_PREFIX,
    file_base=EXTRACTOR_FILE_NAME,
    default_version="1",
    versions=[],
    content_postfix="\n",
    description="Extracts the key information",
)
PROMPT_REPLACEMENTS.update(EXTRACTOR_PROMPTS)
##
RESOURCERANGER_PATTERN_PREFIX = r"^\.learn"
RESOURCERANGER_FILE_NAME = "learning_resources"

RESOURCERANGER_PROMPTS = _register_prompt_family(
    pattern_prefix=RESOURCERANGER_PATTERN_PREFIX,
    file_base=RESOURCERANGER_FILE_NAME,
    default_version="1",
    versions=[],
    content_postfix="\n",
    description="Gathers resources for self-studying the given topic",
)
PROMPT_REPLACEMENTS.update(RESOURCERANGER_PROMPTS)
##
CBT_PATTERN_PREFIX = r"^\.cbt"
CBT_FILE_NAME = "CBT"

CBT_PROMPTS = _register_prompt_family(
    pattern_prefix=CBT_PATTERN_PREFIX,
    file_base=CBT_FILE_NAME,
    default_version="2",
    versions=[
        "1",
        "2",
    ],
    content_postfix="\n",
    description="Cognitive behavioral therapy (CBT)",
)
PROMPT_REPLACEMENTS.update(CBT_PROMPTS)
##
ACT_PATTERN_PREFIX = r"^\.act"
ACT_FILE_NAME = "ACT"

ACT_PROMPTS = _register_prompt_family(
    pattern_prefix=ACT_PATTERN_PREFIX,
    file_base=ACT_FILE_NAME,
    default_version="3.2",
    versions=[
        "1",
        "2",
        "2.1",
        "3",
        "3.1",
        "3.2",
    ],
    content_postfix="\n",
    description="Acceptance and commitment therap (ACT)",
)
PROMPT_REPLACEMENTS.update(ACT_PROMPTS)
##
KNOW_PARTNER_PATTERN_PREFIX = r"^\.know(?:partner)?"
KNOW_PARTNER_FILE_NAME = "know_partner"
KNOW_PARTNER_PROMPTS = _register_prompt_family(
    pattern_prefix=KNOW_PARTNER_PATTERN_PREFIX,
    file_base=KNOW_PARTNER_FILE_NAME,
    default_version=PromptVersion("eight_dates_G25_v1.1", []),
    versions=[
        PromptVersion("GPT5T_DR_v1", ["GPT5?"]),
        PromptVersion("Opus4.1T_v1", ["O(?:pus)?4?"]),
        PromptVersion(
            "eight_dates_G25_v1.1",
            ["G25", "8dates"],
            description="G25 personalized for our situation",
        ),
        PromptVersion("eight_dates_G25_v1", ["G25v1"]),
    ],
    content_postfix="\n",
    description="Relationship guidance to get to know your partner better",
)
PROMPT_REPLACEMENTS.update(KNOW_PARTNER_PROMPTS)
##
REVIEW_PATTERN_PREFIX = r"^\.rev"
REVIEW_FILE_NAME = "review"

REVIEW_PROMPTS = _register_prompt_family(
    pattern_prefix=REVIEW_PATTERN_PREFIX,
    file_base=REVIEW_FILE_NAME,
    default_version="1",
    versions=[],
    pattern_suffix=r"(?:\s+|$)",
    content_postfix=" ",
    description="Product review and analysis (can be a movie, a book, a company, etc.)",
)
PROMPT_REPLACEMENTS.update(REVIEW_PROMPTS)
##
DICTIONARY_LEXI_PATTERN_PREFIX = r"^\.(?:dic(?:t)?|def(?:ine)?)"
DICTIONARY_LEXI_FILE_NAME = "dictionary_Lexi"
def lexi_postfix():
    return "\n\n" + prompts.read("chat/telegram-markdown") + prompts.read("magic/dictionary-format") + " "

DICTIONARY_LEXI_PROMPTS = _register_prompt_family(
    pattern_prefix=DICTIONARY_LEXI_PATTERN_PREFIX,
    file_base=DICTIONARY_LEXI_FILE_NAME,
    default_version=PromptVersion("v1", []),
    versions=[],
    pattern_suffix=r"(?:\s+|$)",
    content_postfix=lexi_postfix,
    description="→English&Farsi dictionary",
)
PROMPT_REPLACEMENTS.update(DICTIONARY_LEXI_PROMPTS)


DICTIONARY_LEXI_SHORT_PATTERN_PREFIX = r"^\.defc(?:oncise)?"
DICTIONARY_LEXI_SHORT_PROMPTS = _register_prompt_family(
    pattern_prefix=DICTIONARY_LEXI_SHORT_PATTERN_PREFIX,
    file_base=DICTIONARY_LEXI_FILE_NAME,
    default_version=PromptVersion("v1", []),
    versions=[],
    pattern_suffix=r"(?:\s+|$)",
    content_postfix=lambda: prompts.read("magic/dictionary-compact") + lexi_postfix(),
    description="→English&Farsi dictionary (concise mode)",
)
PROMPT_REPLACEMENTS.update(DICTIONARY_LEXI_SHORT_PROMPTS)
##
COMPACT_PATTERN_PREFIX = r"^\.com(?:pact)?"
COMPACT_FILE_NAME = "compacter"

COMPACT_PROMPTS = _register_prompt_family(
    pattern_prefix=COMPACT_PATTERN_PREFIX,
    file_base=COMPACT_FILE_NAME,
    default_version=PromptVersion("GPT5_v1", []),
    versions=[],
    pattern_suffix=r"(?:\s+|$)",
    content_postfix="\n\n",
    description="Compact conversation history",
)
PROMPT_REPLACEMENTS.update(COMPACT_PROMPTS)
##
#: Shortcut to the language it teaches. `.tl`, `.th`, `.tm`, `.tn` and `.tx` are
#: effort prefixes, and `.as`, `.ch`, `.cl`, `.cm` and `.cr` are model prefixes.
LESSON_LANGUAGES = {".de": "German"}
#: What the 🔊 buttons under a lesson speak. A second language needs its code in
#: the button's data, since a press names no lesson.
LESSON_SPEECH_LANGUAGE = "de-DE"
#: The language and file of the lesson notes. A second language needs the
#: shortcut that `_has_lesson` found.
LESSON_NOTES_LANGUAGE = "German"
LESSON_NOTES_LANGUAGE_CODE = "de"


def _lesson_prompt(language: str) -> str:
    return prompts.read("magic/language-lesson").replace("{language}", language)


LESSON_PATTERNS = []
for _shortcut, _language in LESSON_LANGUAGES.items():
    LESSON_PATTERNS.append(
        re.compile(rf"^{re.escape(_shortcut)}{COMMON_PATTERN_SUFFIX}", re.IGNORECASE)
    )
    PROMPT_REPLACEMENTS[LESSON_PATTERNS[-1]] = partial(_lesson_prompt, _language)
    _register_manual_prompt(
        _shortcut,
        f"{_language} lesson: corrections, IPA and the meaning of every word",
    )
##

# Register manual prompts for help generation
_register_manual_prompt(".ocr", "OCR images and combine text into clean document")
_register_manual_prompt(".suma", "Comprehensive audio summarization in English")
_register_manual_prompt(".sumaauto", "Auto-language audio summarization")
_register_manual_prompt(".sumafa", "Persian/Farsi audio summarization")
_register_manual_prompt(".media / .imdb", "Spoiler-free film, series, anime, and game profiles with linked ratings")
##
# --- Event Proxy ---
class ProxyEvent:
    """A lightweight proxy around a Telethon event.

    Forwards all attributes/methods to the original event unless overridden.
    We override `message`, `text`, and `id` when needed while keeping the
    original `client`, `chat_id`, `sender_id`, etc.
    """

    def __init__(
        self,
        base_event,
        *,
        message=None,
        text: Optional[str] = None,
        id: Optional[int] = None,
    ):
        self._base_event = base_event
        self._override_message = message
        self._override_text = text
        self._override_id = id

    # Explicit overrides / pass-throughs commonly used in this codebase
    @property
    def client(self):  # type: ignore
        return self._base_event.client

    @property
    def chat_id(self):  # type: ignore
        return getattr(self._base_event, "chat_id", None)

    @property
    def sender_id(self):  # type: ignore
        return getattr(self._base_event, "sender_id", None)

    @property
    def is_private(self):  # type: ignore
        return getattr(self._base_event, "is_private", None)

    @property
    def id(self):  # type: ignore
        if self._override_id is not None:
            return self._override_id
        return getattr(self._base_event, "id", None)

    @property
    def message(self):  # type: ignore
        return (
            self._override_message
            if self._override_message is not None
            else getattr(self._base_event, "message", None)
        )

    @message.setter
    def message(self, value):  # type: ignore
        self._override_message = value

    @property
    def text(self):  # type: ignore
        if self._override_text is not None:
            return self._override_text
        return getattr(self._base_event, "text", None)

    @text.setter
    def text(self, value):  # type: ignore
        self._override_text = value

    # Convenience methods matching Telethon event API
    async def reply(self, *args, **kwargs):  # type: ignore
        file = kwargs.pop("file", None)
        if file is not None:
            return await self.client.send_file(
                self.chat_id, file, reply_to=self.id, **kwargs
            )
        return await self.client.send_message(
            self.chat_id, *args, reply_to=self.id, **kwargs
        )

    async def respond(self, *args, **kwargs):  # type: ignore
        file = kwargs.pop("file", None)
        if file is not None:
            return await self.client.send_file(self.chat_id, file, **kwargs)
        return await self.client.send_message(self.chat_id, *args, **kwargs)

    def __getattr__(self, name):
        # Fallback to original event for everything else (download_media, edit, answer, etc.)
        return getattr(self._base_event, name)


# Directory for logs, mirroring the STT plugin's structure
LOG_DIR = Path(os.path.expanduser("~/.borg/llm_chat/log/"))
LOG_DIR.mkdir(parents=True, exist_ok=True)


# --- New Constants for Features ---
GEMINI_IMAGE_GENERATION_MODELS = {
    "gemini/gemini-2.5-flash-image-preview",
    "gemini/gemini-2.0-flash-preview-image-generation",
    "gemini/gemini-2.0-flash-exp-image-generation",
}

IMAGE_GENERATION_MODELS = GEMINI_IMAGE_GENERATION_MODELS

# Configuration for how to handle system messages with Gemini image generation models
# "SKIP": Skip the system message for native gemini image models
# "PREPEND": Prepend the system message to the first prompt and add "\n\n---\n"
GEMINI_IMAGE_GEN_SYSTEM_MODE = os.getenv("GEMINI_IMAGE_GEN_SYSTEM_MODE", "SKIP")

# Audio URL Magic: automatically process URLs pointing to audio files
AUDIO_URL_MAGIC_P = os.getenv("AUDIO_URL_MAGIC_P", "True").lower() in (
    "true",
    "1",
    "yes",
)
#: Summarizes an audio URL when the model in use cannot hear audio.
AUDIO_URL_FALLBACK_MODEL = GEMINI_HELIUM

# Security constants for image processing
MAX_IMAGE_SIZE = 50 * 1024 * 1024  # 50MB limit
ALLOWED_IMAGE_FORMATS = {"png", "jpg", "jpeg", "gif", "webp"}

# Pre-compiled regex for better performance and security
IMAGE_PATTERN = re.compile(r"data:image/([^;]{1,20});base64,([A-Za-z0-9+/=]+)")

# Magic string to force message role to user
MAGIC_STR_AS_USER = "MAGIC_AS_USER"
MAGIC_PATTERN_AS_USER = re.compile(rf"\b{MAGIC_STR_AS_USER}\b")

#: Model catalogue and per-model reasoning levels live in `uniborg/llm_models.py`.
MODEL_CHOICES = llm_models.public_model_choices()

ADMIN_MODEL_CHOICES = llm_models.admin_model_choices()
CODEX_MODEL_CHOICES = llm_models.codex_model_choices()


def _refresh_model_names() -> None:
    """Names each GPT family after the model it points at now (`codex_aliases`).

    The families everyone can pick are in `MODEL_CHOICES`, not only in the
    Codex choices. Updated in place, as the ids stay the same and readers hold
    these dicts.
    """
    MODEL_CHOICES.update(llm_models.public_model_choices())
    ADMIN_MODEL_CHOICES.update(llm_models.admin_model_choices())
    CODEX_MODEL_CHOICES.update(llm_models.codex_model_choices())


def _model_display_name(model: str, *, include_restricted: bool = True) -> str:
    if model in MODEL_CHOICES:
        return MODEL_CHOICES[model]
    if include_restricted:
        if model in ADMIN_MODEL_CHOICES:
            return ADMIN_MODEL_CHOICES[model]
        if model in CODEX_MODEL_CHOICES:
            return CODEX_MODEL_CHOICES[model]
    #: Models kept out of the menus, such as the default one, still have names.
    spec = llm_models.MODEL_SPECS_BY_ID.get(model)
    if spec and (include_restricted or not (spec.admin_only or spec.codex_access)):
        return llm_models.spec_for_model(model).display_name
    return model


def _model_choices_for_access(*, admin_p: bool, codex_p: bool) -> dict:
    choices = dict(MODEL_CHOICES)
    if admin_p:
        choices.update(ADMIN_MODEL_CHOICES)
    if codex_p:
        choices.update(CODEX_MODEL_CHOICES)
    return choices


def _chat_model_options_for_access(*, admin_p: bool, codex_p: bool) -> dict:
    choices = {"": "Model: Use Personal Default"}
    choices.update(_model_choices_for_access(admin_p=admin_p, codex_p=codex_p))
    return choices


def _topic_model_options_for_access(*, admin_p: bool, codex_p: bool) -> dict:
    choices = {"": "Model: Use Chat/Personal Default"}
    choices.update(_model_choices_for_access(admin_p=admin_p, codex_p=codex_p))
    return choices


def _is_admin_only_model(model: str) -> bool:
    return model in ADMIN_MODEL_CHOICES


UNSUPPORTED_MODEL_ID = "Unknown model. Its id must start with one of: " + ", ".join(
    llm_util.SUPPORTED_MODEL_PREFIXES
)


async def _can_user_access_model(event, model: str, *, config=None) -> bool:
    """Whether EVENT's sender may use MODEL.

    A provider-neutral GPT id is open to everyone: its provider decides the
    backend, which is checked once the request is routed.
    """
    if not model:
        return True
    if not llm_util.is_supported_model_id(model):
        return False
    if codex_util.is_codex_model(model):
        config = config or llm_chat_config.load_config()
        return await llm_chat_config.can_use_codex(event, config)
    if not _is_admin_only_model(model):
        return True
    return await util.isAdmin(event)


async def _guard_model_access(event, model: str, *, config=None) -> bool:
    if llm_models.is_retired_model(model):
        await send_info_message(event, "Pioneer models have been retired.")
        return False
    if await _can_user_access_model(event, model, config=config):
        return True
    await send_info_message(event, _model_access_denial(model))
    return False


def _model_access_denial(model: str) -> str:
    if not llm_util.is_supported_model_id(model):
        return UNSUPPORTED_MODEL_ID
    return (
        CODEX_ACCESS_DENIED
        if codex_util.is_codex_model(model)
        else ADMIN_ONLY_COMMAND_IGNORED
    )


def _resolve_image_generation_model(
    *,
    prefix_model: Optional[str],
    selected_model: Optional[str],
    stand_in: Optional[str] = None,
) -> str:
    """The Codex model an `.i` request should generate on.

    `.i` is a *flag*, not a model choice: unlike `.c` / `.as` / `.cr` it says
    what to do, not which model to do it with. So an armed stand-in applies to
    it, where those prefixes deliberately pin the request to Codex proper.
    That only helps when the stand-in is itself a Codex model -- the Reserve
    is, and generates images -- since image generation runs as a Codex tool
    and there is nowhere else to send it.
    """
    #: Image generation runs only on Codex, so a GPT family means its Codex model.
    if prefix_model and openai_providers.is_neutral_gpt(prefix_model):
        prefix_model = openai_providers.family_for(prefix_model).codex_id
    if selected_model and openai_providers.is_neutral_gpt(selected_model):
        selected_model = openai_providers.family_for(selected_model).codex_id
    if prefix_model:
        if not codex_util.is_codex_model(prefix_model):
            raise ValueError(CODEX_IMAGEGEN_MODEL_CONFLICT)
        return prefix_model
    if stand_in and codex_util.is_codex_model(stand_in):
        return stand_in
    if selected_model and codex_util.is_codex_model(selected_model):
        return selected_model
    return OPENAI_CODEX_SOL


async def _image_generation_model(event, *, config, prefix_model: Optional[str]) -> str:
    """The model an `.i` request in EVENT generates on.

    Raises `ValueError` with the text to show the user when they may not
    generate images, or PREFIX_MODEL is a model that cannot.
    """
    user_id = event.sender_id
    personal_plan = (
        (prefix_model is None or openai_providers.is_neutral_gpt(prefix_model))
        and user_manager.get_openai_provider(user_id) == openai_providers.CHATGPT_PLAN
    )
    if personal_plan and not chatgpt_plan.linked(user_id):
        raise ValueError(codex_device.CONNECT_NEEDED)
    personal = personal_plan and chatgpt_plan.device_linked(user_id)
    if not personal and not await llm_chat_config.can_use_codex_imagegen(event, config):
        raise ValueError(CODEX_IMAGEGEN_ACCESS_DENIED)
    selected_model, _ = _get_effective_model_and_service(
        event.chat_id, user_id, topic_id=_thread_topic_id(event)
    )
    if personal:
        model = prefix_model or openai_providers.neutral_for_codex(selected_model) or selected_model
        if not openai_providers.is_neutral_gpt(model):
            model = GPT_SOL
        return openai_providers.backend_model(model, openai_providers.CHATGPT_PLAN)
    quota_fallback = user_manager.get_codex_quota_fallback(user_id)
    return _resolve_image_generation_model(
        prefix_model=prefix_model,
        selected_model=selected_model,
        stand_in=(quota_fallback.model if quota_fallback is not None else None),
    )


def _codex_tools_for_request(enabled_tools, *, image_generation: bool) -> list:
    tools = []
    if "googleSearch" in enabled_tools:
        tools.append({"type": "web_search"})
    if image_generation:
        tools.append({"type": "image_generation", "partial_images": 3})
    return tools


# Text input patterns for clearing/resetting values
CANCEL_KEYWORDS = ["cancel"]
RESET_KEYWORDS = ["not set", "none", "clear", "remove", "reset"]

LAST_N_MESSAGES_LIMIT = 100
#: The default cap for Topic Thread and Until Separator in a private topic.
#: Separate from the Last N limit; `/setThreadLastN` sets a personal one.
THREAD_LAST_N_MESSAGES_LIMIT = 200
LAST_N_QUICK_PICK_LIMITS = (50, 100, 200, 400, 800)
HISTORY_MESSAGE_LIMIT = 1000
REPLY_QUOTE_MAX_CHARS = 120
REACTIONS_MAX_SENDERS = 20
LOG_COUNT_LIMIT = 3
AVAILABLE_TOOLS = ["googleSearch", "urlContext", "codeExecution"]
DEFAULT_ENABLED_TOOLS = ["googleSearch", "urlContext"]

# Global override for chat context modes (chat_id -> context_mode_string or None)
override_chat_context_mode: Dict[int, Optional[str]] = {}
# Controls when to show warnings about unsupported media, etc. to the user.
# "always": Show in all chats. "private_only": Show only in private chats. "never": Never show.
WARN_UNSUPPORTED_TO_USER_P = os.getenv("WARN_UNSUPPORTED_TO_USER_P", "private_only")
WARN_UNAVAILABLE_TOOLS_P = False
#: Sentinel used by the menus to mean "fall back to this model's default".
REASONING_CLEAR_KEY = "clear"
CONTEXT_SEPARATOR = "---"
CONTEXT_MODE_NAMES = {
    "reply_chain": "Reply Chain",
    "until_separator": f"Until Separator (`{CONTEXT_SEPARATOR}`)",
    "last_N": "Last N Messages",
    "smart": "Smart Mode (Auto-Switches)",
}
CONTEXT_MODES = list(CONTEXT_MODE_NAMES.keys())
#: The default inside private topics: the topic's own recorded messages,
#: oldest first, up to the topic limit. Separators do not cut Topic Thread.
#: Kept out of CONTEXT_MODES so outside-topic setters still reject it.
THREAD_CONTEXT_MODE = "thread"
THREAD_CONTEXT_MODE_NAME = "Topic Thread"
TOPIC_CONTEXT_MODE_NAMES = {
    THREAD_CONTEXT_MODE: THREAD_CONTEXT_MODE_NAME,
    "reply_chain": "Reply Chain",
    "until_separator": "Until Separator",
}
TOPIC_CONTEXT_MODES = list(TOPIC_CONTEXT_MODE_NAMES)
#: Internal build mode, never stored: the capped topic after its last separator.
TOPIC_UNTIL_SEPARATOR_MODE = "topic_until_separator"
THREAD_CONTEXT_MENU_NOTE = (
    f"**In private topics:** each topic has its own context mode: "
    f"`{THREAD_CONTEXT_MODE_NAME}` (its own messages, up to the topic limit "
    "below) unless you pick `Reply Chain` or `Until Separator` with "
    "/contextModeHere inside the topic. "
    "The mode you pick here applies outside topics."
)
THREAD_SEPARATOR_REPLY = (
    f"`{CONTEXT_SEPARATOR}` does nothing in this topic: it uses "
    f"`{THREAD_CONTEXT_MODE_NAME}`, all of the topic's own messages up to your "
    "topic limit (/setThreadLastN). To make it start fresh, switch this topic "
    "to `Until Separator` with /contextModeHere, or open a new topic."
)
TOPIC_REPLY_CHAIN_SEPARATOR_REPLY = (
    f"`{CONTEXT_SEPARATOR}` does nothing in this topic: it uses `Reply Chain`, "
    "so a message that replies to nothing already starts fresh."
)
TOPIC_CONTEXT_CLEARED_REPLY = (
    "Context cleared in this topic. It starts fresh from your next message here."
)
THREAD_LAST_N_CALLBACK_PREFIX = "lastn_thread_"
GROUP_ACTIVATION_MODES = {
    "mention_only": "Mention Only",
    "mention_and_reply": "Mention and Replies",
}
METADATA_MODES = {
    "no_metadata": "No Metadata (Merged Turns)",
    "separate_turns": "Separate Turns",
    "only_forwarded": "Only Forwarded Metadata",
    "full_metadata": "Full Metadata",
}


STREAM_CALLBACK_PREFIX = "stream:"
LESSON_SPEECH_CALLBACK_PREFIX = "lesson:"
GEMINI_PROVIDER_CALLBACK_PREFIX = "geminiprovider:"
OPENAI_PROVIDER_CALLBACK_PREFIX = "openaiprovider:"
KEYS_CALLBACK_PREFIX = "keys:"
OPENAI_PROVIDER_RETRY = "retry"
#: The placeholder an answer streams into, when nothing else is shown first.
RESPONSE_PLACEHOLDER = "..."

MAX_RETRIES = 5

# Maximum number of retries for "no response" scenarios
NO_RESPONSE_RETRIES_MAX = int(os.getenv("NO_RESPONSE_RETRIES_MAX", "30"))


# --- Single Source of Truth for Bot Commands ---
BOT_COMMANDS = [
    {"command": "start", "description": "Onboard and set API key"},
    {"command": "help", "description": "Show detailed help and instructions"},
    {"command": "status", "description": "Show your current settings"},
    {"command": "stop", "description": "Stop all in-progress chat requests"},
    {
        "command": "log",
        "description": f"Get your last {LOG_COUNT_LIMIT} conversation logs",
    },
    {"command": "setgeminikey", "description": "Set or update your Gemini API key"},
    {"command": "setvertexkey", "description": "Set or update your Vertex AI API key"},
    {
        "command": "geminiprovider",
        "description": "Choose where to run Gemini models",
    },
    {"command": "antigravity_login", "description": "Connect Google Antigravity in DM (admins)"},
    {"command": "antigravity_usage", "description": "Check your Google Antigravity quota (admins)"},
    {"command": "antigravity_logout", "description": "Disconnect Google Antigravity in DM (admins)"},
    {
        "command": "openaiprovider",
        "description": "Run GPT models on your OpenAI key, Codex or OpenRouter",
    },
    {"command": "chatgpt_quickstart", "description": "Set up and test your ChatGPT plan"},
    {"command": "chatgpt_quickstart_fa", "description": "راهنمای راه‌اندازی و آزمایش اشتراک ChatGPT"},
    {"command": "chatgpt_login", "description": "Connect your ChatGPT account"},
    {"command": "chatgpt_login_fa", "description": "اتصال حساب ChatGPT"},
    {"command": "codex_login", "description": "Manage your ChatGPT accounts for Codex"},
    {"command": "chatgpt_logout", "description": "Disconnect your linked ChatGPT account"},
    {
        "command": "keys",
        "description": "Order your API keys and see the keys you share",
    },
    {
        "command": "sharekey",
        "description": "Let someone use one of your API keys without seeing it",
    },
    {
        "command": "setopenrouterkey",
        "description": "Set or update your OpenRouter API key",
    },
    {"command": "setopenaikey", "description": "Set or update your OpenAI API key"},
    {"command": "setdeepseekkey", "description": "Set or update your DeepSeek API key"},
    {
        "command": "setmistralkey",
        "description": "Set or update your Mistral AI API key",
    },
    {"command": "setmodel", "description": "Set your preferred chat model"},
    {
        "command": "settitlemodel",
        "description": "Title model, topic icons and initial topic names",
    },
    {
        "command": "codexstatus",
        "description": "Codex usage limits and temporary stand-in model",
    },
    {
        "command": "setsystemprompt",
        "description": "Customize the bot's system prompt (default in all chats)",
    },
    {
        "command": "setsystemprompthere",
        "description": "Set a system prompt for this chat, or this topic",
    },
    {
        "command": "resetsystemprompthere",
        "description": "Reset the system prompt of this chat, or this topic",
    },
    {
        "command": "getsystemprompthere",
        "description": "View the effective system prompt here",
    },
    {
        "command": "setthink",
        "description": "Adjust the current model's reasoning effort",
    },
    {
        "command": "setthinkhere",
        "description": "Adjust the reasoning effort for this chat, or this topic",
    },
    {
        "command": "contextmode",
        "description": "Change how PRIVATE chat history is read",
    },
    {
        "command": "groupcontextmode",
        "description": "Change how GROUP chat history is read",
    },
    {
        "command": "contextmodehere",
        "description": "Set context mode for this chat, or this topic",
    },
    {
        "command": "getcontextmodehere",
        "description": "View context mode for this chat, or this topic",
    },
    {
        "command": "setlastn",
        "description": "Set your default 'Last N' message limit",
    },
    {
        "command": "getlastn",
        "description": "View your default 'Last N' message limit",
    },
    {
        "command": "setlastnhere",
        "description": "Set whole-chat Last N limit outside private topics",
    },
    {
        "command": "setthreadlastn",
        "description": "Set how many messages of a private topic I read",
    },
    {
        "command": "getthreadlastn",
        "description": "View your private-topic message limit",
    },
    {
        "command": "getlastnhere",
        "description": "View whole-chat Last N limit outside private topics",
    },
    {
        "command": "sep",
        "description": "Switch to smart mode with until separator context",
    },
    {
        "command": "metadatamode",
        "description": "Change how PRIVATE chat metadata is handled",
    },
    {
        "command": "groupmetadatamode",
        "description": "Change how GROUP chat metadata is handled",
    },
    {
        "command": "groupactivationmode",
        "description": "Change how the bot is triggered in groups",
    },
    {"command": "tools", "description": "Enable or disable tools like search"},
    {"command": "json", "description": "Toggle JSON output mode"},
    {"command": "stream", "description": "Stream answers as drafts or edits"},
    {"command": "tts", "description": "Set TTS model for this chat"},
    {"command": "geminivoice", "description": "Set global Gemini voice"},
    {"command": "geminivoicehere", "description": "Set Gemini voice for this chat"},
    {
        "command": "live",
        "description": "Toggle live mode for real-time audio/video chat",
    },
    {"command": "livemodel", "description": "Set your preferred live mode model"},
    {"command": "testlive", "description": "Test live session connection (admin only)"},
    {
        "command": "setmodelhere",
        "description": "Set the model for this chat, or this topic",
    },
    {
        "command": "getmodelhere",
        "description": "View effective and saved model/effort settings here",
    },
    {
        "command": "helpmagics",
        "description": "Show all available magic prompt shortcuts",
    },
    {
        "command": "asfile",
        "description": "Export conversation history as markdown file",
    },
]
# This command is intentionally omitted from Telegram's public command list.
CODEX_USERS_COMMAND = "/codexUsers"
#: The admins' panel of the shared Codex pool (`codex_pool`), also unlisted.
CODEX_ACCOUNTS_COMMAND = "/codexAccounts"
#: Toggles Gemini key rotation for its sender; undocumented, also unlisted.
ROTATE_KEYS_COMMAND = "/rotateKeys"
# Create a set of command strings (e.g., {"/start", "/help"}) for efficient lookup
KNOWN_COMMAND_SET = {f"/{cmd['command']}".lower() for cmd in BOT_COMMANDS} | {
    "/codex_login_fa", "/chatgpt_preview_login", "/chatgpt_preview_login_fa",
}
#: KNOWN_STRICT_COMMANDS will be skipped when constructing the message history only if the whole text of message equals them. KNOWN_COMMAND_SET only checks if the first word of the message is a command.
KNOWN_STRICT_COMMANDS = {
    ".",
    #: allow single dot for simply bookmarking a message
    ##
    "..",
    ".tgcaps",  # _core's admin-only capability report.
    CODEX_USERS_COMMAND,
    CODEX_ACCOUNTS_COMMAND,
}


SAFETY_SETTINGS = [
    {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
]


# --- State Management & Dataclasses ---
BOT_USERNAME = None
BOT_ID = None
AWAITING_INPUT_FROM_USERS = {}
IS_BOT = None
USERBOT_HISTORY_CACHE = {}
SMART_CONTEXT_STATE = {}

# Track active LLM tasks by user_id for cancellation support
ACTIVE_LLM_TASKS = {}
_CHAT_REQUEST_TASK = ContextVar("chat_request_task", default=None)

#: Limits for users who are no admins: the files one request may download, and
#: their requests that run at a time.
MEDIA_MAX_BYTES = 100 * request_limits.MB
CHAT_SLOTS = request_limits.UserSlots(4)
CHAT_SLOTS_TAKEN = (
    f"You already have {CHAT_SLOTS.limit} requests running. Wait until one is "
    "done, or stop them with /stop."
)
#: The `MediaBudget` of the request being built; None is without a limit.
_MEDIA_BUDGET = ContextVar("media_budget", default=None)
#: The text of a history, its text files included: well above what the largest
#: model reads (2 million tokens). The oldest messages are left out first.
HISTORY_MAX_CHARACTERS = 10_000_000
#: `HISTORY_MAX_CHARACTERS` for the request being built; None is without a limit.
_TEXT_LIMIT = ContextVar("text_limit", default=None)
#: Larger files are downloaded again when needed, not kept in Redis.
MEDIA_CACHE_MAX_BYTES = 20 * request_limits.MB
#: For the audio that an audio URL leads to, for everybody.
AUDIO_URL_MAX_BYTES = 500 * request_limits.MB
AUDIO_URL_TIMEOUT = 15 * 60  # seconds


@dataclass
class ConversationHistoryResult:
    """Dataclass to hold the results of building the conversation history."""

    history: List[Dict]
    warnings: List[str]
    #: A lesson shortcut is in the context (`_has_lesson`).
    lesson_p: bool = False


@dataclass
class ProcessMediaResult:
    """Dataclass for the return type of _process_media."""

    media_part: Optional[Dict]
    warnings: List[str]


class StoredMediaPart(dict):
    """A content part of a file the media store keeps, under `media_key`.

    It is sent like any other part; the key is an attribute, so the model
    never sees it. A guest record keeps the key in place of the part.
    """

    def __init__(self, part: dict, *, media_key: str):
        super().__init__(part)
        self.media_key = media_key


@dataclass
class FileReference:
    """Dataclass for file references in export mode."""

    name: str
    type: str  # photo, audio, video, document
    telegram_id: str

    def to_export_string(self) -> str:
        return (
            f"File{{Name={self.name}, Type={self.type}, TelegramID={self.telegram_id}}}"
        )


@dataclass
class ProcessContentResult:
    """Dataclass for the return type of _process_message_content."""

    text_parts: List[str]
    media_parts: List[Dict]
    warnings: List[str]


@dataclass
class MediaCapabilityCheckResult:
    """Dataclass for the return type of _check_media_capability."""

    should_skip: bool = False
    has_warning: bool = False
    warnings: List[str] = field(default_factory=list)


@dataclass
class PrefixProcessResult:
    """Dataclass for the return type of _detect_and_process_message_prefix."""

    model: Optional[str] = None
    reasoning_effort: Optional[str] = None
    image_generation: bool = False
    processed_text: str = ""


@dataclass
class LLMResponse:
    """Dataclass for the return type of _call_llm_with_retry."""

    text: str
    finish_reason: Optional[str] = None
    has_image: bool = False


# --- Smart Context State Management ---


async def load_smart_context_states():
    """Load all smart context states from Redis into memory on startup."""
    if not redis_util.is_redis_available():
        return

    try:
        redis_client = await redis_util.get_redis()
        if not redis_client:
            return

        #: SCAN, not KEYS: KEYS blocks Redis for the whole keyspace, and the
        #: bots' ACL user may not run it. SCAN can repeat a key, hence the set.
        pattern = "borg:smart_context:*"
        keys = {key async for key in redis_client.scan_iter(match=pattern, count=500)}

        for key in keys:
            try:
                # Extract user_id from key (format: "borg:smart_context:{user_id}")
                user_id = int(key.split(":")[-1])
                mode = await redis_client.get(key)
                if mode:
                    SMART_CONTEXT_STATE[user_id] = mode
                    # Renew expiry for another month
                    await redis_client.expire(
                        key, redis_util.get_long_expire_duration()
                    )
            except (ValueError, IndexError):
                continue  # Skip malformed keys

        if keys:
            print(f"LLM_Chat: Loaded {len(keys)} smart context states from Redis")
    except Exception as e:
        print(f"LLM_Chat: Failed to load smart context states from Redis: {e}")
        redis_util.note_error(e)


def get_smart_context_mode(user_id: int) -> str:
    """Get smart context mode for user from in-memory storage."""
    return SMART_CONTEXT_STATE.get(user_id, "reply_chain")


async def set_smart_context_mode(user_id: int, mode: str):
    """Set smart context mode for user with Redis persistence and in-memory update."""
    # Update in-memory immediately
    SMART_CONTEXT_STATE[user_id] = mode

    # Persist to Redis with long expiry (1 month)
    if redis_util.is_redis_available():
        try:
            await redis_util.set_with_expiry(
                redis_util.smart_context_key(user_id),
                mode,
                expire_seconds=redis_util.get_long_expire_duration(),
            )
        except Exception as e:
            print(f"LLM_Chat: Redis set_smart_context_mode failed: {e}")


def cancel_input_flow(user_id: int):
    """Cancels any pending input requests for a user."""
    AWAITING_INPUT_FROM_USERS.pop(user_id, None)


#: The flow key holding the `InputTopic` a flow's prompt was issued in. A flow
#: issued outside private topics has no such key.
INPUT_TOPIC_KEY = "topic"


@dataclass(frozen=True)
class InputTopic:
    """A private topic, as the place a pending input flow takes its answer from."""

    chat_id: int
    topic_id: int


#: The flow key holding the `InputMenu` whose message asked for the flow.
INPUT_MENU_KEY = "menu"


@dataclass(frozen=True)
class InputMenu:
    """The bot message whose inline menu armed a pending input flow."""

    chat_id: int
    message_id: int


def cancel_menu_input_flows(
    menu: InputMenu, *, pending_inputs: Optional[dict] = None
) -> list:
    """Drops the pending flows MENU armed, and returns their owners' ids.

    A flow is matched by its menu, not by who presses: in a group another admin
    may close the menu, and a user's newer flow is not this menu's to cancel.
    PENDING_INPUTS defaults to `AWAITING_INPUT_FROM_USERS`.
    """
    if pending_inputs is None:
        pending_inputs = AWAITING_INPUT_FROM_USERS
    owners = _menu_flow_owners(menu, pending_inputs)
    for user_id in owners:
        pending_inputs.pop(user_id, None)
    return owners


def retarget_menu_input_flows(
    menu: InputMenu, update: dict, *, pending_inputs: Optional[dict] = None
) -> list:
    """Applies UPDATE to the pending flows MENU armed; returns their owners.

    An Apply-to press moves a menu to another layer, and the answer the menu
    asked for has to follow it there.
    """
    if pending_inputs is None:
        pending_inputs = AWAITING_INPUT_FROM_USERS
    owners = _menu_flow_owners(menu, pending_inputs)
    for user_id in owners:
        pending_inputs[user_id] = {**pending_inputs[user_id], **update}
    return owners


def _menu_flow_owners(menu: InputMenu, pending_inputs: dict) -> list:
    return [
        user_id
        for user_id, flow in pending_inputs.items()
        if flow.get(INPUT_MENU_KEY) == menu
    ]


def _input_topic(event) -> Optional[InputTopic]:
    """The private topic EVENT's message sits in, or None outside topics."""
    if not getattr(event, "is_private", False):
        return None
    topic_id = topics.private_topic_id(getattr(event, "message", event))
    if topic_id is None:
        return None
    return InputTopic(chat_id=event.chat_id, topic_id=topic_id)


def _topic_reply_target(event):
    """EVENT's message when it sits in a private topic, else None.

    Placement puts a send in a private topic only when it replies to a message
    there (docs/private_topics.md, "Limits"); outside topics, a send given this
    target stays as it was, with no reply.
    """
    return event.message if _input_topic(event) is not None else None


def _thread_topic_id(event) -> Optional[int]:
    """The private topic whose thread context EVENT's message gets, or None.

    Only a bot uses thread context. Private topics are a feature of bots'
    private chats, and the thread is read from the history `history_util`
    records in bot mode; a user account reads history from Telegram
    directly, so it keeps its context mode.
    """
    if not IS_BOT:
        return None
    topic = _input_topic(event)
    return None if topic is None else topic.topic_id


async def _thread_topic_id_for_display(event) -> Optional[int]:
    """`_thread_topic_id` for a message or a button press, for status and menus.

    A press carries no reply header, only the id of the message whose button
    was pressed. That message's topic comes from the client's topic registry
    (`TopicPlacement` filed it when the bot sent it), or from loading the
    message once, which files it there.
    """
    topic_id = _thread_topic_id(event)
    if topic_id is not None or not IS_BOT:
        return topic_id
    msg_id = getattr(event, "message_id", None)
    if (
        getattr(event, "message", None) is not None
        or not hasattr(event, "get_message")
        or not msg_id
        or not getattr(event, "is_private", False)
    ):
        return None
    placement = getattr(event.client, "topic_placement", None)
    registry = getattr(placement, "registry", None)
    if registry is not None:
        known = registry.get(event.chat_id, msg_id)
        if known is not topics.UNKNOWN:
            return known
    try:
        message = await event.get_message()
    except Exception:
        return None
    if message is None:
        return None
    topic_id = topics.private_message_topic_id(message)
    if registry is not None:
        registry.record(event.chat_id, msg_id, topic_id=topic_id)
    return topic_id


def _topic_context_mode_display_name(mode: str, *, limit: int) -> str:
    if mode in (THREAD_CONTEXT_MODE, "until_separator"):
        return f"{TOPIC_CONTEXT_MODE_NAMES[mode]} (Limit: {limit})"
    if mode == "reply_chain":
        return TOPIC_CONTEXT_MODE_NAMES[mode]
    raise ValueError(f"Unknown topic context mode: {mode!r}")


def start_input_flow(
    event, flow: dict, *, pending_inputs: Optional[dict] = None
) -> dict:
    """Make the next message from EVENT's sender answer FLOW, and return it.

    EVENT is the message that asked for the flow. When it sits in a private
    topic, the flow records that topic, and `pending_input_flow` then takes
    the answer from that topic only. The prompt lands there too, because
    Uniborg's topic placement puts a reply in its parent's topic.
    PENDING_INPUTS defaults to `AWAITING_INPUT_FROM_USERS`.
    """
    if pending_inputs is None:
        pending_inputs = AWAITING_INPUT_FROM_USERS
    topic = _input_topic(event)
    if topic is not None:
        flow = {**flow, INPUT_TOPIC_KEY: topic}
    pending_inputs[event.sender_id] = flow
    return flow


def pending_input_flow(
    event, *, pending_inputs: Optional[dict] = None
) -> Optional[dict]:
    """The pending input flow EVENT answers, or None.

    That is the flow of EVENT's sender, unless the flow was started in a
    private topic and EVENT sits anywhere else: in another topic, outside
    topics, or in another chat. Such a message leaves the flow pending and is
    handled as if no flow were pending. A flow started outside private topics
    takes its answer from anywhere, as before topics existed.
    PENDING_INPUTS defaults to `AWAITING_INPUT_FROM_USERS`.
    """
    if pending_inputs is None:
        pending_inputs = AWAITING_INPUT_FROM_USERS
    flow = pending_inputs.get(event.sender_id)
    if flow is None:
        return None
    origin = flow.get(INPUT_TOPIC_KEY)
    #: A message from elsewhere leaves the flow pending rather than cancelling
    #: it, because each topic is its own conversation. The prompt stays the
    #: last word in its topic, so the user can still answer it there after a
    #: detour, and a message typed in "All" opens a new topic: a new
    #: conversation, not an answer to a prompt in another one. Cancelling on
    #: the detour would turn that later answer into a chat message. Commands
    #: that reset pending input, such as /start and /help, still reset it in
    #: every topic.
    if origin is not None and _input_topic(event) != origin:
        return None
    return flow


def add_active_llm_task(user_id: int, task: asyncio.Task):
    """Add an active LLM task for tracking and cancellation."""
    root = _CHAT_REQUEST_TASK.get()
    if root is not None and task is not root:
        return
    if user_id not in ACTIVE_LLM_TASKS:
        ACTIVE_LLM_TASKS[user_id] = set()
    ACTIVE_LLM_TASKS[user_id].add(task)


def remove_active_llm_task(user_id: int, task: asyncio.Task):
    """Remove a completed/cancelled LLM task from tracking."""
    if user_id in ACTIVE_LLM_TASKS:
        ACTIVE_LLM_TASKS[user_id].discard(task)
        if not ACTIVE_LLM_TASKS[user_id]:
            del ACTIVE_LLM_TASKS[user_id]


def cleanup_completed_tasks(user_id: int):
    """Remove completed tasks from tracking."""
    if user_id in ACTIVE_LLM_TASKS:
        ACTIVE_LLM_TASKS[user_id] = {
            task for task in ACTIVE_LLM_TASKS[user_id] if not task.done()
        }
        if not ACTIVE_LLM_TASKS[user_id]:
            del ACTIVE_LLM_TASKS[user_id]


def cancel_all_llm_tasks(user_id: int) -> int:
    """Cancel all active LLM tasks for a user. Returns count of cancelled tasks."""
    if user_id not in ACTIVE_LLM_TASKS:
        return 0

    active_tasks = ACTIVE_LLM_TASKS[user_id]
    cancelled_count = 0

    for task in active_tasks.copy():
        if not task.done():
            task.cancel()
            cancelled_count += 1

    # Clear the user's active tasks
    ACTIVE_LLM_TASKS[user_id] = set()

    return cancelled_count


# --- Preference Management ---

#: Settings fields that hold one model id.
MODEL_ID_FIELDS = ("model", "title_model", "codex_quota_fallback_model")


def _current_model_settings(data):
    """Saved settings DATA with retired model ids moved to their replacements
    (`llm_models.RETIRED_MODELS`), effort keys included.

    A key already saved under the new id keeps its own effort.
    """
    if not isinstance(data, dict):
        return data
    data = dict(data)
    for field in MODEL_ID_FIELDS:
        if data.get(field):
            data[field] = llm_models.current_model_id(data[field])
    thinking = data.get("thinking_by_model")
    if isinstance(thinking, dict):
        moved = {
            llm_models.current_model_id(model): level
            for model, level in thinking.items()
            if llm_models.current_model_id(model) != model
        }
        moved.update(
            (model, level)
            for model, level in thinking.items()
            if llm_models.current_model_id(model) == model
        )
        data["thinking_by_model"] = moved
    return data


class _SavedSettings(BaseModel):
    """Settings loaded from storage. A retired model id loads as its
    replacement, and is saved that way on the next write."""

    @model_validator(mode="before")
    @classmethod
    def _move_retired_models(cls, data):
        return _current_model_settings(data)


class UserPrefs(_SavedSettings):
    """Pydantic model for type-safe user preferences."""

    model: str = Field(default=DEFAULT_MODEL)
    #: Where native Gemini chat runs: Google AI Studio or Vertex AI (/geminiProvider).
    gemini_provider: str = Field(default=gemini_providers.AI_STUDIO)
    #: Where GPT models run (/openaiProvider, `openai_providers`).
    #: None until the user picks one; `openai_providers.DEFAULT` applies.
    openai_provider: Optional[str] = None
    system_prompt: Optional[str] = Field(default=None)
    #: Reasoning effort is per-model: {model_id: level}.
    thinking_by_model: Dict[str, str] = Field(default_factory=dict)
    enabled_tools: list[str] = Field(default_factory=lambda: DEFAULT_ENABLED_TOOLS)
    json_mode: bool = Field(default=False)
    context_mode: str = Field(default="reply_chain")
    group_context_mode: str = Field(default="reply_chain")
    group_activation_mode: str = Field(default="mention_and_reply")
    metadata_mode: str = Field(default="only_forwarded")
    group_metadata_mode: str = Field(default="full_metadata")
    #: How answers stream in private chats, and in groups (/stream).
    stream_private: StreamMode = Field(default=StreamMode.DRAFTS)
    stream_groups: StreamMode = Field(default=StreamMode.EDITS)
    tts_global_voice: str = Field(default=tts_util.DEFAULT_VOICE)
    live_model: str = Field(default="gemini-2.5-flash-preview-native-audio-dialog")
    #: Writes the titles and summaries of files, and the names of new private
    #: topics: a model id, or "auto" (`title_util.resolve_title_model`). Set
    #: with /setTitleModel.
    title_model: str = Field(default=title_util.AUTO_TITLE_MODEL)
    topic_initial_name: str = Field(default=topic_titles.DEFAULT_INITIAL_NAME_STYLE)
    last_n_messages_limit: Optional[int] = Field(default=None)
    thread_last_n_messages_limit: Optional[int] = Field(default=None)
    include_reply_chain: bool = Field(default=True)
    #: A temporary, per-user redirect away from saved Codex defaults while both
    #: the plan allowance and the Luna Reserve are spent. Epoch seconds, not a
    #: datetime: prefs are persisted with a plain json.dump.
    codex_quota_fallback_model: Optional[str] = Field(default=None)
    codex_quota_fallback_until: Optional[int] = Field(default=None)


class ChatPrefs(_SavedSettings):
    """Pydantic model for chat-specific settings."""

    system_prompt: Optional[str] = Field(default=None)
    context_mode: Optional[str] = Field(default=None)
    #: Default for private topics that have no context mode of their own.
    topic_context_mode: Optional[str] = Field(default=None)
    model: Optional[str] = Field(default=None)
    #: Reasoning effort is per-model: {model_id: level}.
    thinking_by_model: Dict[str, str] = Field(default_factory=dict)
    tts_model: str = Field(default="Disabled")
    tts_voice_override: Optional[str] = Field(default=None)
    live_mode_enabled: bool = Field(default=False)
    last_n_messages_limit: Optional[int] = Field(default=None)
    auto_delete_info_p: AutoDeleteMode = Field(default=AutoDeleteMode.GROUP_ONLY)
    include_reply_chain: Optional[bool] = Field(default=None)


class TopicPrefs(_SavedSettings):
    """Model, effort, prompt and context mode of one private topic.

    See docs/private_topics.md, "Per-topic settings", for their resolution.
    """

    model: Optional[str] = Field(default=None)
    #: Reasoning effort is per-model: {model_id: level}.
    thinking_by_model: Dict[str, str] = Field(default_factory=dict)
    system_prompt: Optional[str] = Field(default=None)
    context_mode: Optional[str] = Field(default=None)


@dataclass(frozen=True)
class CodexQuotaFallback:
    """One user's temporary redirect away from Codex, and when it lapses."""

    model: str
    until: datetime

    def is_expired(self, *, now: Optional[datetime] = None) -> bool:
        return (now or datetime.now(timezone.utc)) >= self.until


class UserManager:
    """High-level manager for user preferences, using the UserStorage class."""

    def __init__(self, *, storage: Optional[UserStorage] = None):
        self.storage = (
            storage if storage is not None else UserStorage(purpose="llm_chat")
        )

    def get_prefs(self, user_id: int) -> UserPrefs:
        data = self.storage.get(user_id)
        return UserPrefs.model_validate(data or {})

    def _save_prefs(self, user_id: int, prefs: UserPrefs):
        self.storage.set(user_id, prefs.model_dump(exclude_defaults=True))

    def set_model(self, user_id: int, model_name: str):
        prefs = self.get_prefs(user_id)
        prefs.model = model_name
        self._save_prefs(user_id, prefs)

    def get_gemini_provider(self, user_id: int) -> str:
        return gemini_providers.normalize_chat(self.get_prefs(user_id).gemini_provider)

    def set_gemini_provider(self, user_id: int, provider: str):
        if provider not in gemini_providers.CHAT_LABELS:
            raise ValueError(f"Unknown Gemini provider: {provider!r}")
        prefs = self.get_prefs(user_id)
        prefs.gemini_provider = provider
        self._save_prefs(user_id, prefs)

    def get_openai_provider(self, user_id: int) -> str:
        return openai_providers.normalize(
            getattr(self.get_prefs(user_id), "openai_provider", None)
        )

    def openai_provider_chosen(self, user_id: int) -> bool:
        return getattr(self.get_prefs(user_id), "openai_provider", None) is not None

    def set_openai_provider(self, user_id: int, provider: str):
        if provider not in openai_providers.LABELS:
            raise ValueError(f"Unknown OpenAI provider: {provider!r}")
        prefs = self.get_prefs(user_id)
        prefs.openai_provider = provider
        self._save_prefs(user_id, prefs)

    def set_system_prompt(self, user_id: int, prompt: Optional[str]):
        prefs = self.get_prefs(user_id)
        prefs.system_prompt = prompt
        self._save_prefs(user_id, prefs)

    def get_thinking(self, user_id: int, *, model: str) -> Optional[str]:
        return self.get_prefs(user_id).thinking_by_model.get(model)

    def set_thinking(self, user_id: int, *, model: str, level: Optional[str]):
        prefs = self.get_prefs(user_id)
        if level is None:
            prefs.thinking_by_model.pop(model, None)
        else:
            prefs.thinking_by_model[model] = level
        self._save_prefs(user_id, prefs)

    def set_tool_state(self, user_id: int, tool_name: str, enabled: bool):
        if tool_name not in AVAILABLE_TOOLS:
            print(f"Invalid tool name: tool_name='{tool_name}', user_id={user_id}")
            return
        prefs = self.get_prefs(user_id)
        if enabled and tool_name not in prefs.enabled_tools:
            prefs.enabled_tools.append(tool_name)
        elif not enabled and tool_name in prefs.enabled_tools:
            prefs.enabled_tools.remove(tool_name)
        self._save_prefs(user_id, prefs)

    def toggle_json_mode(self, user_id: int) -> bool:
        prefs = self.get_prefs(user_id)
        prefs.json_mode = not prefs.json_mode
        self._save_prefs(user_id, prefs)
        return prefs.json_mode

    def set_context_mode(self, user_id: int, mode: str):
        if mode not in CONTEXT_MODES:
            print(f"Invalid context mode: mode='{mode}', user_id={user_id}")
            return

        prefs = self.get_prefs(user_id)
        prefs.context_mode = mode
        self._save_prefs(user_id, prefs)

    def set_group_context_mode(self, user_id: int, mode: str):
        if mode not in CONTEXT_MODES:
            print(f"Invalid group context mode: mode='{mode}', user_id={user_id}")
            return

        prefs = self.get_prefs(user_id)
        prefs.group_context_mode = mode
        self._save_prefs(user_id, prefs)

    def set_metadata_mode(self, user_id: int, mode: str):
        if mode not in METADATA_MODES:
            print(f"Invalid metadata mode: mode='{mode}', user_id={user_id}")
            return

        prefs = self.get_prefs(user_id)
        prefs.metadata_mode = mode
        self._save_prefs(user_id, prefs)

    def set_group_metadata_mode(self, user_id: int, mode: str):
        if mode not in METADATA_MODES:
            print(f"Invalid group metadata mode: mode='{mode}', user_id={user_id}")
            return

        prefs = self.get_prefs(user_id)
        prefs.group_metadata_mode = mode
        self._save_prefs(user_id, prefs)

    def set_stream_mode(self, user_id: int, *, scope: str, mode: StreamMode):
        prefs = self.get_prefs(user_id)
        stream_driver.set_stream_mode(prefs, scope=scope, mode=mode)
        self._save_prefs(user_id, prefs)

    def set_group_activation_mode(self, user_id: int, mode: str):
        if mode not in GROUP_ACTIVATION_MODES:
            print(f"Invalid group activation mode: mode='{mode}', user_id={user_id}")
            return
        prefs = self.get_prefs(user_id)
        prefs.group_activation_mode = mode
        self._save_prefs(user_id, prefs)

    def get_tts_global_voice(self, user_id: int) -> str:
        return self.get_prefs(user_id).tts_global_voice

    def set_tts_global_voice(self, user_id: int, voice: str):
        if voice not in tts_util.GEMINI_VOICES:
            print(f"Invalid TTS voice: voice='{voice}', user_id={user_id}")
            return
        prefs = self.get_prefs(user_id)
        prefs.tts_global_voice = voice
        self._save_prefs(user_id, prefs)

    def set_live_model(self, user_id: int, model: str):
        prefs = self.get_prefs(user_id)
        prefs.live_model = model
        self._save_prefs(user_id, prefs)

    def get_title_model(self, user_id: int) -> str:
        return self.get_prefs(user_id).title_model

    def set_title_model(self, user_id: int, model: str):
        prefs = self.get_prefs(user_id)
        prefs.title_model = model
        self._save_prefs(user_id, prefs)

    def get_topic_initial_name(self, user_id: int) -> str:
        style = getattr(
            self.get_prefs(user_id),
            "topic_initial_name",
            topic_titles.DEFAULT_INITIAL_NAME_STYLE,
        )
        if style not in topic_titles.INITIAL_NAME_STYLES:
            logger.warning("Unknown initial topic name style: %r", style)
            return topic_titles.DEFAULT_INITIAL_NAME_STYLE
        return style

    def set_topic_initial_name(self, user_id: int, *, style: str) -> None:
        if style not in topic_titles.INITIAL_NAME_STYLES:
            raise ValueError(f"Unknown initial topic name style: {style!r}")
        prefs = self.get_prefs(user_id)
        prefs.topic_initial_name = style
        self._save_prefs(user_id, prefs)

    def get_last_n_messages_limit(self, user_id: int) -> Optional[int]:
        return self.get_prefs(user_id).last_n_messages_limit

    def set_last_n_messages_limit(self, user_id: int, limit: Optional[int]):
        prefs = self.get_prefs(user_id)
        prefs.last_n_messages_limit = limit
        self._save_prefs(user_id, prefs)

    def get_thread_last_n_messages_limit(self, user_id: int) -> Optional[int]:
        return self.get_prefs(user_id).thread_last_n_messages_limit

    def set_thread_last_n_messages_limit(self, user_id: int, limit: Optional[int]):
        prefs = self.get_prefs(user_id)
        prefs.thread_last_n_messages_limit = limit
        self._save_prefs(user_id, prefs)

    def toggle_include_reply_chain(self, user_id: int) -> bool:
        prefs = self.get_prefs(user_id)
        prefs.include_reply_chain = not prefs.include_reply_chain
        self._save_prefs(user_id, prefs)
        return prefs.include_reply_chain

    def get_codex_quota_fallback(
        self, user_id: int, *, now=None
    ) -> Optional[CodexQuotaFallback]:
        """The active redirect, or None. A lapsed record is dropped on read.

        Expiry is checked here rather than scheduled, so it survives restarts
        and leaves no timer behind.
        """
        prefs = self.get_prefs(user_id)
        model = getattr(prefs, "codex_quota_fallback_model", None)
        until = getattr(prefs, "codex_quota_fallback_until", None)
        if not model or not isinstance(until, int) or isinstance(until, bool):
            return None
        try:
            deadline = datetime.fromtimestamp(until, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            self.clear_codex_quota_fallback(user_id)
            return None
        record = CodexQuotaFallback(model=model, until=deadline)
        if record.is_expired(now=now):
            self.clear_codex_quota_fallback(user_id)
            return None
        return record

    def set_codex_quota_fallback(self, user_id: int, *, model: str, until: datetime):
        prefs = self.get_prefs(user_id)
        prefs.codex_quota_fallback_model = model
        prefs.codex_quota_fallback_until = int(until.timestamp())
        self._save_prefs(user_id, prefs)

    def clear_codex_quota_fallback(self, user_id: int) -> bool:
        """Drop any redirect. Returns whether one was actually cleared."""
        prefs = self.get_prefs(user_id)
        if (
            getattr(prefs, "codex_quota_fallback_model", None) is None
            and getattr(prefs, "codex_quota_fallback_until", None) is None
        ):
            return False
        prefs.codex_quota_fallback_model = None
        prefs.codex_quota_fallback_until = None
        self._save_prefs(user_id, prefs)
        return True


class _LayerManager:
    """The model, reasoning and system-prompt settings of one layer, by key.

    ChatManager keys them by chat id and TopicManager by (chat, topic). The
    storage is injectable; by default it is a `UserStorage` for PURPOSE.
    """

    prefs_class: type = None
    purpose: str = None

    def __init__(self, *, storage=None):
        self.storage = storage or UserStorage(purpose=self.purpose)

    def get_prefs(self, key):
        data = self.storage.get(key)
        return self.prefs_class.model_validate(data or {})

    def _save_prefs(self, key, prefs):
        self.storage.set(key, prefs.model_dump(exclude_defaults=True))

    def get_thinking(self, key, *, model: str) -> Optional[str]:
        return self.get_prefs(key).thinking_by_model.get(model)

    def set_thinking(self, key, *, model: str, level: Optional[str]):
        prefs = self.get_prefs(key)
        if level is None:
            prefs.thinking_by_model.pop(model, None)
        else:
            prefs.thinking_by_model[model] = level
        self._save_prefs(key, prefs)

    def get_system_prompt(self, key) -> Optional[str]:
        return self.get_prefs(key).system_prompt

    def set_system_prompt(self, key, prompt: Optional[str]):
        prefs = self.get_prefs(key)
        prefs.system_prompt = prompt
        self._save_prefs(key, prefs)

    def get_model(self, key) -> Optional[str]:
        return self.get_prefs(key).model

    def set_model(self, key, model: Optional[str]):
        prefs = self.get_prefs(key)
        prefs.model = model
        self._save_prefs(key, prefs)


def _check_topic_context_mode(mode: Optional[str]) -> None:
    """Raises unless MODE is a topic context mode or None (unset)."""
    if mode is not None and mode not in TOPIC_CONTEXT_MODES:
        raise ValueError(f"Unknown topic context mode: {mode!r}")


class ChatManager(_LayerManager):
    """High-level manager for chat-specific settings, keyed by chat id."""

    prefs_class = ChatPrefs
    purpose = "llm_chat_chats"

    def get_topic_context_mode(self, chat_id: int) -> Optional[str]:
        return self.get_prefs(chat_id).topic_context_mode

    def set_topic_context_mode(self, chat_id: int, mode: Optional[str]):
        _check_topic_context_mode(mode)
        prefs = self.get_prefs(chat_id)
        prefs.topic_context_mode = mode
        self._save_prefs(chat_id, prefs)

    def get_context_mode(self, chat_id: int) -> Optional[str]:
        return self.get_prefs(chat_id).context_mode

    def set_context_mode(self, chat_id: int, mode: Optional[str]):
        if mode is not None and mode not in CONTEXT_MODES:
            print(f"Invalid context mode: mode='{mode}', chat_id={chat_id}")
            return

        prefs = self.get_prefs(chat_id)
        prefs.context_mode = mode
        self._save_prefs(chat_id, prefs)

    def get_tts_model(self, chat_id: int) -> str:
        return self.get_prefs(chat_id).tts_model

    def set_tts_model(self, chat_id: int, model: str):
        if model not in tts_util.TTS_MODELS:
            print(f"Invalid TTS model: model='{model}', chat_id={chat_id}")
            return
        prefs = self.get_prefs(chat_id)
        prefs.tts_model = model
        self._save_prefs(chat_id, prefs)

    def get_tts_voice_override(self, chat_id: int) -> Optional[str]:
        return self.get_prefs(chat_id).tts_voice_override

    def set_tts_voice_override(self, chat_id: int, voice: Optional[str]):
        if voice is not None and voice not in tts_util.GEMINI_VOICES:
            print(f"Invalid TTS voice override: voice='{voice}', chat_id={chat_id}")
            return
        prefs = self.get_prefs(chat_id)
        prefs.tts_voice_override = voice
        self._save_prefs(chat_id, prefs)

    def set_live_mode_enabled(self, chat_id: int, enabled: bool):
        prefs = self.get_prefs(chat_id)
        prefs.live_mode_enabled = enabled
        self._save_prefs(chat_id, prefs)

    def is_live_mode_enabled(self, chat_id: int) -> bool:
        return self.get_prefs(chat_id).live_mode_enabled

    def get_auto_delete_info_p(self, chat_id: int) -> AutoDeleteMode:
        return self.get_prefs(chat_id).auto_delete_info_p

    def set_auto_delete_info_p(self, chat_id: int, mode: AutoDeleteMode):
        prefs = self.get_prefs(chat_id)
        prefs.auto_delete_info_p = mode
        self._save_prefs(chat_id, prefs)

    def get_last_n_messages_limit(self, chat_id: int) -> Optional[int]:
        return self.get_prefs(chat_id).last_n_messages_limit

    def set_last_n_messages_limit(self, chat_id: int, limit: Optional[int]):
        prefs = self.get_prefs(chat_id)
        prefs.last_n_messages_limit = limit
        self._save_prefs(chat_id, prefs)

    def toggle_include_reply_chain(self, chat_id: int) -> bool:
        prefs = self.get_prefs(chat_id)
        current = prefs.include_reply_chain
        # None means "inherit from user prefs"; treat None as True for toggling
        prefs.include_reply_chain = not (current if current is not None else True)
        self._save_prefs(chat_id, prefs)
        return prefs.include_reply_chain

    def get_include_reply_chain(self, chat_id: int) -> Optional[bool]:
        return self.get_prefs(chat_id).include_reply_chain


class TopicManager(_LayerManager):
    """Settings of private topics, keyed by `TopicManager.key(chat, topic)`."""

    prefs_class = TopicPrefs
    purpose = "llm_chat_topics"

    def get_context_mode(self, key: str) -> Optional[str]:
        return self.get_prefs(key).context_mode

    def set_context_mode(self, key: str, mode: Optional[str]):
        _check_topic_context_mode(mode)
        prefs = self.get_prefs(key)
        prefs.context_mode = mode
        self._save_prefs(key, prefs)

    @staticmethod
    def key(chat_id: int, topic_id: int) -> str:
        #: T comes from the chat's own user's message box, so the pair is
        #: unique (docs/private_topics.md).
        return f"{chat_id}:{topic_id}"


user_manager = UserManager()
chat_manager = ChatManager()
topic_manager = TopicManager()


def _topic_setting(chat_id: int, topic_id: Optional[int], read: Callable):
    """READ(key) for the topic layer, or None outside topics."""
    if topic_id is None:
        return None
    return read(TopicManager.key(chat_id, topic_id))


# Plugin-specific wrapper that provides chat_manager integration
async def send_info_message(
    event,
    text: str,
    *,
    auto_delete: AutoDeleteMode | bool | str = False,
    delay: int = AUTO_DELETE_TIME,
    prefix: str = BOT_META_INFO_PREFIX,
    reply_to=True,
    **kwargs,
):
    """Plugin-specific wrapper for send_info_message with chat_manager integration.

    This is a convenience wrapper around llm_util.send_info_message() that automatically
    provides the chat_manager's auto-delete mode lookup function.

    Args:
        event: The event to reply to
        text: Message text (prefix will be prepended automatically)
        auto_delete: Auto-delete control - False (default, no delete), True (always delete),
                    "from_chat" (use chat_manager settings), or AutoDeleteMode enum value
        delay: Delay before deletion in seconds
        prefix: Prefix to prepend (default: BOT_META_INFO_PREFIX)
        reply_to: If True, uses event.reply(); otherwise uses event.respond(reply_to=...)
                 with the provided value (False/None/int/Message)
        **kwargs: Additional arguments passed to reply/respond (parse_mode, link_preview, etc.)

    Returns:
        The sent message object
    """
    # Transform "from_chat" to the generic "MAGIC_FROM_CALLABLE" sentinel
    if auto_delete == "from_chat":
        auto_delete = "MAGIC_FROM_CALLABLE"

    return await send_info_message_generic(
        event,
        text,
        auto_delete=auto_delete,
        delay=delay,
        prefix=prefix,
        reply_to=reply_to,
        get_auto_delete_mode=lambda chat_id: chat_manager.get_auto_delete_info_p(
            chat_id
        ),
        **kwargs,
    )


# --- Core Logic & Helpers ---


def is_native_gemini_files_mode(
    model: str, *, gemini_provider: str = gemini_providers.AI_STUDIO
) -> bool:
    """Check if we should use the native Gemini Files API for attachments.

    Vertex AI has no Files API, so its attachments are sent inline.
    """
    return (
        is_native_gemini(model)
        and GEMINI_NATIVE_FILE_MODE == "files"
        and gemini_provider == gemini_providers.AI_STUDIO
    )


def _get_effective_last_n_limit(chat_id: int, user_id: int) -> int:
    """Gets the effective 'Last N' limit, prioritizing chat, then user, then global default."""
    chat_limit = chat_manager.get_last_n_messages_limit(chat_id)
    if chat_limit is not None:
        return chat_limit

    user_limit = user_manager.get_last_n_messages_limit(user_id)
    if user_limit is not None:
        return user_limit

    return LAST_N_MESSAGES_LIMIT


def _get_effective_thread_last_n_limit(user_id: int) -> int:
    """The topic limit: the user's own, else `THREAD_LAST_N_MESSAGES_LIMIT`.

    There is no chat override, since private topics live only in the user's
    own chat with the bot.
    """
    user_limit = user_manager.get_thread_last_n_messages_limit(user_id)
    if user_limit is not None:
        return user_limit
    return THREAD_LAST_N_MESSAGES_LIMIT


def _parse_last_n_limit(text: str) -> int:
    """TEXT as a limit; ValueError unless it is an integer from 2 to LAST_N_MAX."""
    limit = int(text)
    if not (1 < limit <= LAST_N_MAX):
        raise ValueError("Limit out of range.")
    return limit


def _get_last_n_limit_status(chat_id: int, user_id: int) -> dict:
    """Return Last-N chat/user/effective values plus a human-readable source."""
    chat_limit = chat_manager.get_last_n_messages_limit(chat_id)
    user_limit = user_manager.get_last_n_messages_limit(user_id)

    if chat_limit is not None:
        effective_limit = chat_limit
        source = "this chat override"
    elif user_limit is not None:
        effective_limit = user_limit
        source = "your personal default"
    else:
        effective_limit = LAST_N_MESSAGES_LIMIT
        source = "global default"

    return {
        "chat_limit": chat_limit,
        "user_limit": user_limit,
        "effective_limit": effective_limit,
        "source": source,
    }


def _format_last_n_optional_limit(limit: Optional[int], *, default_label: str) -> str:
    if limit is None:
        return default_label
    return f"`{limit}`"


def _format_personal_last_n_menu_text(chat_id: int, user_id: int) -> str:
    status = _get_last_n_limit_status(chat_id, user_id)
    personal = _format_last_n_optional_limit(
        status["user_limit"], default_label=f"Default (`{LAST_N_MESSAGES_LIMIT}`)"
    )
    return (
        "**Last N Limit**\n"
        f"• **Personal default:** {personal}\n"
        f"• **Effective here:** `{status['effective_limit']}` ({status['source']})"
    )


def _format_thread_last_n_menu_text(user_id: int) -> str:
    personal = _format_last_n_optional_limit(
        user_manager.get_thread_last_n_messages_limit(user_id),
        default_label=f"Default (`{THREAD_LAST_N_MESSAGES_LIMIT}`)",
    )
    return f"**Topic Limit**\n• **Personal:** {personal}"


def _format_chat_last_n_menu_text(chat_id: int, user_id: int) -> str:
    status = _get_last_n_limit_status(chat_id, user_id)
    chat_value = _format_last_n_optional_limit(
        status["chat_limit"], default_label="Not set"
    )
    return (
        "**Last N Limit for This Chat**\n"
        f"• **Chat override:** {chat_value}\n"
        f"• **Effective here:** `{status['effective_limit']}` ({status['source']})"
    )


def _build_context_mode_buttons(
    options: Dict[str, str],
    *,
    current_mode: str,
    mode_callback_prefix: str,
    include_reply_chain: bool,
    reply_chain_callback: str,
) -> list:
    """Build context mode option buttons plus the Include Reply Chain toggle button."""
    buttons = [
        tg_compat.callback_button(
            f"✅ {name}" if key == current_mode else name,
            data=f"{mode_callback_prefix}{bot_util.sanitize_callback_data(key)}",
        )
        for key, name in options.items()
    ]
    rc_label = (
        "✅ Include Reply Chain: ON"
        if include_reply_chain
        else "❌ Include Reply Chain: OFF"
    )
    buttons.append(tg_compat.callback_button(rc_label, data=reply_chain_callback))
    return buttons


def _build_last_n_limit_buttons(
    *,
    current_limit: int,
    callback_prefix: str,
    reset_callback: Optional[str] = None,
    reset_label: str = "Reset Last N",
    label: str = "Last N",
) -> list:
    """Build quick-pick buttons for Last-N message limits."""
    buttons = [
        tg_compat.callback_button(
            f"{'✅ ' if limit == current_limit else ''}{label}: {limit}",
            data=f"{callback_prefix}{limit}",
        )
        for limit in LAST_N_QUICK_PICK_LIMITS
    ]
    if reset_callback:
        buttons.append(tg_compat.callback_button(reset_label, data=reset_callback))
    return buttons


def _build_personal_context_mode_menu(
    chat_id: int,
    user_id: int,
    *,
    current_mode: str,
    mode_callback_prefix: str,
    include_reply_chain: bool,
    reply_chain_callback: str,
    last_n_callback_prefix: str,
) -> list:
    context_buttons = _build_context_mode_buttons(
        _build_context_mode_menu_options(chat_id, user_id),
        current_mode=current_mode,
        mode_callback_prefix=mode_callback_prefix,
        include_reply_chain=include_reply_chain,
        reply_chain_callback=reply_chain_callback,
    )
    user_limit = user_manager.get_last_n_messages_limit(user_id)
    last_n_buttons = _build_last_n_limit_buttons(
        current_limit=user_limit if user_limit is not None else LAST_N_MESSAGES_LIMIT,
        callback_prefix=last_n_callback_prefix,
        reset_callback=(
            f"{last_n_callback_prefix}reset" if user_limit is not None else None
        ),
        reset_label=f"Reset Last N (Default {LAST_N_MESSAGES_LIMIT})",
    )
    return [[button] for button in context_buttons] + util.build_menu(
        last_n_buttons, n_cols=3
    )


def _build_thread_last_n_buttons(user_id: int) -> list:
    """Quick picks for the topic limit, three to a row."""
    user_limit = user_manager.get_thread_last_n_messages_limit(user_id)
    return util.build_menu(
        _build_last_n_limit_buttons(
            current_limit=_get_effective_thread_last_n_limit(user_id),
            callback_prefix=THREAD_LAST_N_CALLBACK_PREFIX,
            reset_callback=(
                f"{THREAD_LAST_N_CALLBACK_PREFIX}reset"
                if user_limit is not None
                else None
            ),
            reset_label=f"Reset Topic N (Default {THREAD_LAST_N_MESSAGES_LIMIT})",
            label="Topic N",
        ),
        n_cols=3,
    )


def _build_chat_context_mode_menu(
    chat_id: int,
    user_id: int,
    *,
    current_mode: Optional[str],
    include_reply_chain: bool,
) -> list:
    options_for_menu = _build_context_mode_menu_options(chat_id, user_id)
    options_for_menu["not_set"] = NOT_SET_HERE_DISPLAY_NAME
    context_buttons = _build_context_mode_buttons(
        options_for_menu,
        current_mode=current_mode if current_mode is not None else "not_set",
        mode_callback_prefix="contexthere_",
        include_reply_chain=include_reply_chain,
        reply_chain_callback="replychainhere_toggle",
    )
    status = _get_last_n_limit_status(chat_id, user_id)
    chat_limit = status["chat_limit"]
    last_n_buttons = _build_last_n_limit_buttons(
        current_limit=(
            chat_limit if chat_limit is not None else status["effective_limit"]
        ),
        callback_prefix="lastnhere_",
        reset_callback=("lastnhere_reset" if chat_limit is not None else None),
        reset_label="Reset chat Last N",
    )
    return [[button] for button in context_buttons] + util.build_menu(
        last_n_buttons, n_cols=3
    )


@dataclass(frozen=True)
class MenuContent:
    """A menu message: its text and its inline buttons."""

    text: str
    buttons: list


async def _personal_context_mode_menu(event, kind: str) -> MenuContent:
    """The /contextMode (KIND "private") or /groupContextMode ("group") menu.

    Inside a private topic the private menu explains its separate context
    mode, and offers the personal topic limit.
    """
    prefs = user_manager.get_prefs(event.sender_id)
    if kind == "group":
        title = "Set Group Chat Context Mode"
        current_mode = prefs.group_context_mode
        mode_callback_prefix = "groupcontext_"
        reply_chain_callback = "replychain_group"
        last_n_callback_prefix = "lastn_user_group_"
    elif kind == "private":
        title = "Set Private Chat Context Mode"
        current_mode = prefs.context_mode
        mode_callback_prefix = "context_"
        reply_chain_callback = "replychain_private"
        last_n_callback_prefix = "lastn_user_private_"
    else:
        raise ValueError(f"Unknown context mode menu kind: {kind!r}")

    buttons = _build_personal_context_mode_menu(
        event.chat_id,
        event.sender_id,
        current_mode=current_mode,
        mode_callback_prefix=mode_callback_prefix,
        include_reply_chain=prefs.include_reply_chain,
        reply_chain_callback=reply_chain_callback,
        last_n_callback_prefix=last_n_callback_prefix,
    )
    text = f"{BOT_META_INFO_PREFIX}**{title}**\n\n"
    in_topic = (
        kind == "private" and await _thread_topic_id_for_display(event) is not None
    )
    if in_topic:
        text += f"{THREAD_CONTEXT_MENU_NOTE}\n\n"
    text += _format_personal_last_n_menu_text(event.chat_id, event.sender_id)
    if in_topic:
        text += f"\n\n{_format_thread_last_n_menu_text(event.sender_id)}"
        buttons = buttons + _build_thread_last_n_buttons(event.sender_id)
    return MenuContent(text=text, buttons=buttons)


async def _edit_personal_context_mode_menu(event, kind: str):
    menu = await _personal_context_mode_menu(event, kind)
    await event.edit(text=menu.text, buttons=menu.buttons, parse_mode="md")


def _chat_include_reply_chain_display(chat_id: int) -> bool:
    value = chat_manager.get_include_reply_chain(chat_id)
    return value if value is not None else True


async def _edit_chat_context_mode_menu(event):
    chat_prefs = chat_manager.get_prefs(event.chat_id)
    buttons = _build_chat_context_mode_menu(
        event.chat_id,
        event.sender_id,
        current_mode=chat_prefs.context_mode,
        include_reply_chain=_chat_include_reply_chain_display(event.chat_id),
    )
    new_status_text = await _get_context_mode_status_text(event)
    new_title = (
        f"**Current Status:**\n{new_status_text}\n\n"
        f"{_format_chat_last_n_menu_text(event.chat_id, event.sender_id)}\n\n"
        "**Set Context Mode for This Chat**"
    )
    await event.edit(
        text=f"{BOT_META_INFO_PREFIX}{new_title}",
        buttons=buttons,
        parse_mode="md",
    )


@dataclass
class ReasoningResolution:
    """The reasoning effort in force for a model, and where it came from."""

    level: Optional[str]
    #: "prefix" | "topic" | "chat" | "personal" | "model_default" | "unsupported"
    source: str
    spec: ModelSpec


REASONING_SOURCE_NAMES = {
    "prefix": "message prefix",
    "topic": "this topic",
    "chat": "this chat",
    "personal": "personal",
    "model_default": "model default",
    "unsupported": "not supported by this model",
}


def _get_effective_reasoning(
    chat_id: int,
    user_id: int,
    *,
    model: str,
    prefix_effort: Optional[str] = None,
    topic_id: Optional[int] = None,
) -> ReasoningResolution:
    """Resolve reasoning effort for `model`: prefix > topic > chat > personal >
    default. TOPIC_ID is the private topic the request is in, if any.

    Stored levels that the model does not accept are skipped, so a preference
    kept from another model never produces an invalid API request.
    """
    spec = llm_models.spec_for_model(model)
    if not spec.supports_reasoning_p():
        return ReasoningResolution(level=None, source="unsupported", spec=spec)

    candidates = (
        ("prefix", prefix_effort),
        (
            "topic",
            _topic_setting(
                chat_id,
                topic_id,
                lambda key: topic_manager.get_thinking(key, model=model),
            ),
        ),
        ("chat", chat_manager.get_thinking(chat_id, model=model)),
        ("personal", user_manager.get_thinking(user_id, model=model)),
    )
    for source, level in candidates:
        if spec.supports_level_p(level):
            return ReasoningResolution(level=level, source=source, spec=spec)

    return ReasoningResolution(
        level=spec.effective_default_reasoning(), source="model_default", spec=spec
    )


#: Levels are stored as the API sends them; these are only for display.
REASONING_LEVEL_DISPLAY_NAMES = {
    "disable": "Disable",
    "none": "None",
    "minimal": "Minimal",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Extra High",
    "max": "Max",
}


def _reasoning_level_display(level: str) -> str:
    return REASONING_LEVEL_DISPLAY_NAMES.get(level, level.capitalize())


def _build_think_options(
    spec: ModelSpec, *, not_set_label: Optional[str] = None
) -> Dict[str, str]:
    """Menu entries for a model's reasoning levels, plus a reset entry.

    The reset entry is NOT_SET_LABEL for a layer that inherits (a chat or a
    topic), else the model's default.
    """
    options = {
        level: _reasoning_level_display(level) for level in spec.reasoning_levels
    }
    if not_set_label is not None:
        options[REASONING_CLEAR_KEY] = not_set_label
    else:
        default_level = spec.effective_default_reasoning() or "provider default"
        options[REASONING_CLEAR_KEY] = f"Default ({default_level})"
    return options


REASONING_SCOPE_PERSONAL = "personal"
REASONING_SCOPE_CHAT = "chat"
#: One private topic of the chat. The "Here" menus write it by default inside
#: a topic, and their Apply-to row switches them to the chat.
REASONING_SCOPE_TOPIC = "topic"
REASONING_SCOPE_CALLBACK_PREFIXES = {
    REASONING_SCOPE_PERSONAL: "think_",
    REASONING_SCOPE_CHAT: "thinkhere_",
    REASONING_SCOPE_TOPIC: "thinktopic_",
}
REASONING_SCOPE_AWAITING_KEYS = {
    REASONING_SCOPE_PERSONAL: "think_selection",
    REASONING_SCOPE_CHAT: "think_here_selection",
    #: Unused: topics need a bot, and only a user account awaits a number.
    REASONING_SCOPE_TOPIC: "think_topic_selection",
}
NOT_SET_LABELS = {
    REASONING_SCOPE_CHAT: "Use Personal Default",
    REASONING_SCOPE_TOPIC: "Use Chat/Personal Default",
}

TOPIC_CONTEXT_SOURCE_DEFAULT = "default"
TOPIC_CONTEXT_SOURCE_NAMES = {
    REASONING_SCOPE_TOPIC: "this topic's own setting",
    REASONING_SCOPE_CHAT: "this chat's default for topics",
    TOPIC_CONTEXT_SOURCE_DEFAULT: "the default inside private topics",
}


@dataclass(frozen=True)
class TopicContextModeChoice:
    """A private topic's effective mode and the layer it came from."""

    mode: str
    source: str


def _get_effective_topic_context_mode(
    chat_id: int, *, topic_id: int
) -> TopicContextModeChoice:
    """Topic > chat's default for topics > Topic Thread.

    Unknown stored values are logged and skipped so they cannot break a
    topic's messages or discard its other settings. Writes are validated.
    Outside-topic and personal modes never apply here.
    """
    candidates = (
        (
            REASONING_SCOPE_TOPIC,
            topic_manager.get_context_mode(TopicManager.key(chat_id, topic_id)),
        ),
        (REASONING_SCOPE_CHAT, chat_manager.get_topic_context_mode(chat_id)),
    )
    for source, mode in candidates:
        if mode is None:
            continue
        if mode in TOPIC_CONTEXT_MODES:
            return TopicContextModeChoice(mode=mode, source=source)
        logger.warning(
            "Skipping unknown topic context mode %r (%s layer, chat %s, topic %s)",
            mode,
            source,
            chat_id,
            topic_id,
        )
    return TopicContextModeChoice(
        mode=THREAD_CONTEXT_MODE, source=TOPIC_CONTEXT_SOURCE_DEFAULT
    )


@dataclass
class ThinkMenuState:
    """Everything needed to render a reasoning menu for one scope."""

    model: str
    spec: ModelSpec
    options: Dict[str, str]
    current_value: str


def _topic_key(chat_id: int, topic_id: Optional[int]) -> str:
    """The topic store's key; a topic scope without a topic is a bug."""
    if topic_id is None:
        raise ValueError("The topic scope needs a topic id")
    return TopicManager.key(chat_id, topic_id)


def _scope_selected_model(
    chat_id: int, user_id: int, *, scope: str, topic_id: Optional[int] = None
) -> str:
    """The model a scope's picker currently has selected.

    TOPIC_ID is where the picker is. The chat scope looks past the topic, since
    it sets what every topic inherits.
    """
    if scope == REASONING_SCOPE_TOPIC:
        _topic_key(chat_id, topic_id)  #: Raises without a topic.
        return _get_effective_model_and_service(chat_id, user_id, topic_id=topic_id)[0]
    if scope == REASONING_SCOPE_CHAT:
        return (
            chat_manager.get_model(chat_id)
            or _get_effective_model_and_service(chat_id, user_id)[0]
        )
    if scope == REASONING_SCOPE_PERSONAL:
        return user_manager.get_prefs(user_id).model
    raise ValueError(f"Unknown reasoning scope: {scope}")


def _think_menu_state(
    chat_id: int,
    user_id: int,
    *,
    scope: str,
    model: Optional[str] = None,
    topic_id: Optional[int] = None,
) -> ThinkMenuState:
    """State for a reasoning menu. `model` defaults to the effective model
    where the menu is (TOPIC_ID), or to the chat's for the chat scope."""
    if model is None:
        model, _ = _get_effective_model_and_service(
            chat_id,
            user_id,
            topic_id=None if scope == REASONING_SCOPE_CHAT else topic_id,
        )
    spec = llm_models.spec_for_model(model)

    if scope == REASONING_SCOPE_TOPIC:
        stored = topic_manager.get_thinking(_topic_key(chat_id, topic_id), model=model)
    elif scope == REASONING_SCOPE_CHAT:
        stored = chat_manager.get_thinking(chat_id, model=model)
    elif scope == REASONING_SCOPE_PERSONAL:
        stored = user_manager.get_thinking(user_id, model=model)
    else:
        raise ValueError(f"Unknown reasoning scope: {scope}")

    return ThinkMenuState(
        model=model,
        spec=spec,
        options=_build_think_options(spec, not_set_label=NOT_SET_LABELS.get(scope)),
        current_value=(
            stored if spec.supports_level_p(stored) else REASONING_CLEAR_KEY
        ),
    )


def _set_reasoning_level(
    chat_id: int,
    user_id: int,
    *,
    scope: str,
    model: str,
    level: Optional[str],
    topic_id: Optional[int] = None,
) -> None:
    if scope == REASONING_SCOPE_TOPIC:
        topic_manager.set_thinking(
            _topic_key(chat_id, topic_id), model=model, level=level
        )
    elif scope == REASONING_SCOPE_CHAT:
        chat_manager.set_thinking(chat_id, model=model, level=level)
    elif scope == REASONING_SCOPE_PERSONAL:
        user_manager.set_thinking(user_id, model=model, level=level)
    else:
        raise ValueError(f"Unknown reasoning scope: {scope}")


REASONING_MENU_KEY_PREFIX = "think:"


def _reasoning_menu_key_level(key: str) -> Optional[str]:
    """The level encoded in a `think:<level>` menu key, else None."""
    if key.startswith(REASONING_MENU_KEY_PREFIX):
        return key[len(REASONING_MENU_KEY_PREFIX) :]
    return None


@dataclass
class ModelMenu:
    """A model picker with the selected model's reasoning levels appended."""

    options: Dict[str, str]
    current_value: str
    #: None for a picker without reasoning levels (the title model's).
    think_state: Optional[ThinkMenuState]
    extra_rows: list = field(default_factory=list)


#: The model menu of /setTitleModel. It is not a reasoning scope: titles take
#: no reasoning setting.
MODEL_MENU_SCOPE_TITLE = "title"


def _build_title_model_menu(user_id: int, *, admin_p: bool, codex_p: bool) -> ModelMenu:
    """Title model choices: Auto, then the chat models this user may use."""
    auto_model = title_util.resolve_title_model(
        title_util.AUTO_TITLE_MODEL, codex_p=codex_p
    )
    options = {
        title_util.AUTO_TITLE_MODEL: f"Auto ({_model_display_name(auto_model)})",
        **_model_choices_for_access(admin_p=admin_p, codex_p=codex_p),
    }
    initial_name = user_manager.get_topic_initial_name(user_id)
    return ModelMenu(
        options=options,
        current_value=user_manager.get_title_model(user_id),
        think_state=None,
        extra_rows=[
            [
                tg_compat.callback_button(
                    f"{'✅ ' if style == initial_name else ''}Initial: {label}",
                    data=f"topictitle:initial:{style}",
                )
                for style, label in topic_titles.INITIAL_NAME_STYLES.items()
            ]
        ],
    )


def _title_settings(user_id: int, *, codex_p: bool) -> dict:
    """USER_ID's title model, as keyword arguments of `title_util.generate_title`."""
    gemini_provider = gemini_providers.normalize(
        user_manager.get_gemini_provider(user_id)
    )

    def record(model: str, api_key: Optional[str]) -> None:
        if title_util.is_codex_model(model):
            key_usage.record_for_others(
                payer_id=key_usage.CODEX_PAYER,
                user_id=user_id,
                backend=key_usage.CODEX,
                model=model,
            )
            return
        service = llm_util.get_service_from_model(model)
        if service == gemini_providers.AI_STUDIO:
            service = gemini_provider
        _record_key_use(user_id, model=model, service=service, api_key=api_key)

    return dict(
        choice=user_manager.get_title_model(user_id),
        codex_p=codex_p,
        api_keys={
            gemini_providers.AI_STUDIO: get_effective_gemini_api_key(user_id),
            gemini_providers.VERTEX: get_effective_api_key(
                user_id, gemini_providers.VERTEX
            ),
        },
        api_user_id=user_id,
        gemini_provider=gemini_provider,
        on_answer=record,
    )


def _file_title_generator(user_id: int, *, codex_p: bool) -> util.TitleGenerator:
    """Titles and summaries of the files sent to USER_ID, by their title model."""
    return title_util.file_title_generator(**_title_settings(user_id, codex_p=codex_p))


def _topic_title_generator(
    user_id: int, *, codex_p: bool
) -> topic_titles.TopicTitleGenerator:
    """Titles of USER_ID's new private topics, by their title model."""
    settings = _title_settings(user_id, codex_p=codex_p)

    async def generate(prompt: str) -> topic_titles.TopicTitle:
        return await title_util.generate_title(
            prompt, topic_titles.TopicTitle, **settings
        )

    return generate


def _topic_badge(
    model: str, *, reasoning_level: Optional[str]
) -> topic_titles.TopicBadge:
    return topic_titles.TopicBadge(
        model_emoji=llm_models.model_emoji(model),
        effort_symbol=llm_models.reasoning_level_symbol(reasoning_level),
        icon_emoji=llm_models.topic_icon_emoji(model),
    )


async def _topic_ref(event, topic_id: int) -> topic_titles.TopicRef:
    return topic_titles.TopicRef(
        peer=await event.get_input_chat(),
        chat_id=event.chat_id,
        topic_id=topic_id,
        message_date=event.message.date,
    )


async def _start_topic_title(
    event, *, model: str, prefix_effort: Optional[str]
) -> Optional[asyncio.Task]:
    """Badge EVENT's private topic in the background now, if it is new
    (docs/topic_titles.md); the task is what `_schedule_topic_title` waits on.

    None outside private topics. Never raises: the answer comes first.
    """
    topic_id = _thread_topic_id(event)
    if topic_id is None:
        return None
    try:
        reasoning = _get_effective_reasoning(
            event.chat_id,
            event.sender_id,
            model=model,
            prefix_effort=prefix_effort,
            topic_id=topic_id,
        )
        return topic_titles.schedule_prefix_new_topic(
            event.client,
            await _topic_ref(event, topic_id),
            badge=_topic_badge(model, reasoning_level=reasoning.level),
            initial_title=topic_titles.initial_topic_title(
                event.text or "",
                style=user_manager.get_topic_initial_name(event.sender_id),
            ),
        )
    except Exception:
        logger.exception("Could not start the title of topic %s", topic_id)
        return None


async def _schedule_topic_title(
    event,
    *,
    question: str,
    answer: str,
    model: str,
    reasoning_level: Optional[str],
    codex_p: bool,
    prefixed: Optional[asyncio.Task] = None,
) -> None:
    """Name EVENT's private topic in the background, if this was its first
    answer (docs/topic_titles.md).

    PREFIXED is the task `_start_topic_title` returned for this answer. Never
    raises: the answer is already delivered.
    """
    topic_id = _thread_topic_id(event)
    if topic_id is None or answer.startswith(BOT_META_INFO_PREFIX):
        return
    if not (question.strip() or answer.strip()):
        return
    try:
        topic_titles.schedule_title_new_topic(
            event.client,
            topic_titles.TopicTitleRequest(
                topic=await _topic_ref(event, topic_id),
                question=question,
                answer=answer,
                badge=_topic_badge(model, reasoning_level=reasoning_level),
            ),
            generate=_topic_title_generator(event.sender_id, codex_p=codex_p),
            prefixed=prefixed,
            choose_icon=True,
        )
    except Exception:
        logger.exception("Could not schedule the title of topic %s", topic_id)


def _build_model_menu(
    chat_id: int,
    user_id: int,
    *,
    scope: str,
    admin_p: bool,
    codex_p: bool,
    topic_id: Optional[int] = None,
) -> ModelMenu:
    """Model choices for `scope`, followed by reasoning levels for its model.

    TOPIC_ID is the private topic the menu is in, if any.
    """
    if scope == REASONING_SCOPE_TOPIC:
        options = _topic_model_options_for_access(admin_p=admin_p, codex_p=codex_p)
        current_value = topic_manager.get_model(_topic_key(chat_id, topic_id)) or ""
    elif scope == REASONING_SCOPE_CHAT:
        options = _chat_model_options_for_access(admin_p=admin_p, codex_p=codex_p)
        current_value = chat_manager.get_model(chat_id) or ""
    elif scope == REASONING_SCOPE_PERSONAL:
        options = _model_choices_for_access(admin_p=admin_p, codex_p=codex_p)
        current_value = user_manager.get_prefs(user_id).model
    else:
        raise ValueError(f"Unknown reasoning scope: {scope}")

    state = _think_menu_state(
        chat_id,
        user_id,
        scope=scope,
        model=_scope_selected_model(chat_id, user_id, scope=scope, topic_id=topic_id),
        topic_id=topic_id,
    )

    options = dict(options)
    can_show_reasoning = (not state.spec.admin_only or admin_p) and (
        not state.spec.codex_access or codex_p
    )
    if state.spec.supports_reasoning_p() and can_show_reasoning:
        for key, display in state.options.items():
            #: present_options only ticks `current_value`, so tick these here.
            tick = "✅ " if key == state.current_value else ""
            options[f"{REASONING_MENU_KEY_PREFIX}{key}"] = f"{tick}🧠 Effort: {display}"

    return ModelMenu(options=options, current_value=current_value, think_state=state)


def _model_menu_buttons(
    menu: ModelMenu,
    *,
    callback_data: Callable[[str], str],
    model_label: Optional[Callable[[str, str], str]] = None,
) -> list[tg_compat.CallbackButton]:
    """Render a model+reasoning menu with caller-specific labels and callbacks."""
    buttons = []
    for key, display in menu.options.items():
        is_reasoning = _reasoning_menu_key_level(key) is not None
        label = (
            display
            if is_reasoning or model_label is None
            else model_label(key, display)
        )
        if key == menu.current_value:
            label = f"✅ {label}"
        buttons.append(tg_compat.callback_button(label, data=callback_data(key)))
    return buttons


MODEL_MENU_CALLBACK_PREFIXES = {
    REASONING_SCOPE_PERSONAL: "model_",
    REASONING_SCOPE_CHAT: "chatmodel_",
    REASONING_SCOPE_TOPIC: "topicmodel_",
    MODEL_MENU_SCOPE_TITLE: "titlemodel_",
}
#: Followed by the scope. It must not start like a model callback prefix.
MODEL_MENU_CANCEL_PREFIX = "mm:cancel:"
MODEL_MENU_TITLES = {
    REASONING_SCOPE_PERSONAL: "**Set Your Personal Model**",
    REASONING_SCOPE_CHAT: "**Set Model for the Whole Chat**",
    REASONING_SCOPE_TOPIC: "**Set Model for This Topic**",
    MODEL_MENU_SCOPE_TITLE: (
        "**Set Title Model**\n\nIt writes the titles and summaries of files, "
        "and the names of new topics."
    ),
}
MODEL_MENU_CUSTOM_ID_HINTS = {
    REASONING_SCOPE_PERSONAL: "Or, send a custom model ID below.\n(Type `cancel` to stop.)",
    REASONING_SCOPE_CHAT: (
        "Or, send a custom model ID below."
        "\n(Type `cancel` or `not set` to stop/clear.)"
    ),
    REASONING_SCOPE_TOPIC: (
        "Or, send a custom model ID below."
        "\n(Type `cancel` or `not set` to stop/clear.)"
    ),
    MODEL_MENU_SCOPE_TITLE: (
        "Or, send a custom model ID below."
        "\n(Type `auto` to reset, `cancel` to stop.)"
    ),
}
#: A group menu arms no prompt: only private text can answer one, and a
#: pending prompt would silence the user's messages in the group meanwhile.
MODEL_MENU_GROUP_CUSTOM_ID_HINT = (
    "Or, set a custom model ID with `/setModelHere MODEL_ID`."
)


#: The "Apply to" row of a "Here" menu inside a private topic, which picks
#: the layer the menu writes. Followed by `<kind>:<scope>`.
APPLY_TO_CALLBACK_PREFIX = "applyto:"
APPLY_TO_KIND_MODEL = "model"
APPLY_TO_KIND_THINK = "think"
APPLY_TO_KIND_PROMPT = "prompt"
APPLY_TO_KIND_CONTEXT = "context"
APPLY_TO_TARGETS = {
    REASONING_SCOPE_TOPIC: "📍 This Topic",
    REASONING_SCOPE_CHAT: "💬 Whole Chat",
}
#: A press whose menu's topic cannot be found must not write the chat instead.
MENU_TOPIC_UNKNOWN = (
    "I can't tell which topic this menu is in. Send the command again inside "
    "the topic."
)


def _apply_to_row(kind: str, *, scope: str) -> list:
    """The Apply-to row of a KIND menu that currently writes SCOPE."""
    return [
        tg_compat.callback_button(
            f"✅ {label}" if target == scope else label,
            data=f"{APPLY_TO_CALLBACK_PREFIX}{kind}:{target}",
        )
        for target, label in APPLY_TO_TARGETS.items()
    ]


def _model_menu_rows(menu: ModelMenu, *, scope: str, apply_to_p: bool = False) -> list:
    """The keyboard of a bot's model menu: its choices, the Apply-to row when
    APPLY_TO_P (the menu is in a private topic), then a Cancel row."""
    prefix = MODEL_MENU_CALLBACK_PREFIXES[scope]
    buttons = _model_menu_buttons(
        menu,
        callback_data=lambda key: f"{prefix}{bot_util.sanitize_callback_data(key)}",
    )
    rows = util.build_menu(buttons, n_cols=2)
    rows.extend(menu.extra_rows)
    if apply_to_p:
        rows.append(_apply_to_row(APPLY_TO_KIND_MODEL, scope=scope))
    rows.append(
        [
            tg_compat.callback_button(
                "❌ Cancel", data=f"{MODEL_MENU_CANCEL_PREFIX}{scope}"
            )
        ]
    )
    return rows


def _model_menu_text(*, scope: str, prompt_p: bool = True) -> str:
    """A model menu's text. PROMPT_P: it asks for a custom ID as the next message."""
    hint = (
        MODEL_MENU_CUSTOM_ID_HINTS[scope]
        if prompt_p
        else MODEL_MENU_GROUP_CUSTOM_ID_HINT
    )
    if scope == MODEL_MENU_SCOPE_TITLE:
        hint += (
            "\n\nInitial topic name: New Chat or the question text. After the"
            " answer, the title model chooses a short title and topic icon."
        )
    elif scope in (
        REASONING_SCOPE_PERSONAL,
        REASONING_SCOPE_CHAT,
        REASONING_SCOPE_TOPIC,
    ):
        scope_notes = {
            REASONING_SCOPE_PERSONAL: "These are your personal defaults.",
            REASONING_SCOPE_CHAT: (
                "This sets the whole-chat default. Topics with their own model"
                " override keep it."
            ),
            REASONING_SCOPE_TOPIC: (
                "Here means this topic. Its model override takes precedence over"
                " the whole-chat and personal defaults."
            ),
        }
        hint = (
            f"{scope_notes[scope]}\n\nModel and 🧠 Effort are separate settings;"
            " each has its own checkmark. Effort buttons apply to the selected model."
            f"\n\n{hint}"
        )
    return f"{BOT_META_INFO_PREFIX}{MODEL_MENU_TITLES[scope]}\n\n{hint}"


def _model_menu_closed_text(
    *, scope: str, chat_id, user_id: int, topic_id: Optional[int] = None
) -> str:
    """A closed model menu's text: it says the model that is now in effect."""
    if scope == REASONING_SCOPE_TOPIC:
        topic_model = _topic_setting(chat_id, topic_id, topic_manager.get_model)
        current = (
            f"`{topic_model}`"
            if topic_model
            else "not set (the chat's or your personal model applies)"
        )
    elif scope == REASONING_SCOPE_PERSONAL:
        current = f"`{user_manager.get_prefs(user_id).model}`"
    elif scope == REASONING_SCOPE_CHAT:
        chat_model = chat_manager.get_model(chat_id)
        current = (
            f"`{chat_model}`" if chat_model else "not set (personal defaults apply)"
        )
    elif scope == MODEL_MENU_SCOPE_TITLE:
        current = f"`{user_manager.get_title_model(user_id)}`"
    else:
        raise ValueError(f"Unknown model menu scope: {scope}")
    return f"{BOT_META_INFO_PREFIX}{MODEL_MENU_TITLES[scope]}\n\nCancelled. Current model: {current}."


async def _present_model_menu(
    event,
    *,
    scope: str,
    menu: ModelMenu,
    flow: Optional[dict],
    apply_to_p: bool = False,
):
    """Sends a bot's model menu, and arms FLOW for a custom model ID.

    The menu message carries the custom-ID hint and a Cancel row, and the flow
    records that message, so Cancel drops exactly the flow it armed. With FLOW
    None, the menu asks for no next message. APPLY_TO_P adds the Apply-to row.
    """
    message = await event.reply(
        _model_menu_text(scope=scope, prompt_p=flow is not None),
        buttons=_model_menu_rows(menu, scope=scope, apply_to_p=apply_to_p),
        parse_mode="md",
    )
    if flow is None:
        return
    start_input_flow(
        event,
        {
            **flow,
            INPUT_MENU_KEY: InputMenu(chat_id=event.chat_id, message_id=message.id),
        },
    )


async def _model_menu_cancel_handler(event, *, scope: str):
    """A press on a model menu's Cancel: drop the flow it armed, close it.

    A model already picked from the menu stays: its buttons apply at once.
    """
    if scope == REASONING_SCOPE_CHAT:
        if not event.is_private and not (
            await util.isAdmin(event) or await util.is_group_admin(event)
        ):
            await event.answer(
                "You must be a group admin or bot admin to change this chat's"
                " settings.",
                alert=True,
            )
            return
    elif scope in (
        REASONING_SCOPE_PERSONAL,
        REASONING_SCOPE_TOPIC,
        MODEL_MENU_SCOPE_TITLE,
    ):
        pass
    else:
        #: Wire input from a button: an unknown scope is answered, not raised.
        await event.answer("This menu is invalid.", alert=True)
        return

    cancel_menu_input_flows(
        InputMenu(chat_id=event.chat_id, message_id=event.message_id)
    )
    topic_id = (
        await _thread_topic_id_for_display(event)
        if scope == REASONING_SCOPE_TOPIC
        else None
    )
    #: Before the edit: `edit` answers the press itself, which would swallow
    #: this answer.
    await event.answer("Cancelled.")
    try:
        await event.edit(
            _model_menu_closed_text(
                scope=scope,
                chat_id=event.chat_id,
                user_id=event.sender_id,
                topic_id=topic_id,
            ),
            buttons=None,
            parse_mode="md",
        )
    except errors.rpcerrorlist.MessageNotModifiedError:
        pass


def _flow_topic_id(flow: dict) -> Optional[int]:
    """The private topic FLOW was started in, or None."""
    topic = flow.get(INPUT_TOPIC_KEY)
    return None if topic is None else topic.topic_id


async def _close_menu_of(event, flow: dict, *, outcome: str = "Cancelled.") -> None:
    """Best-effort: close the menu that armed FLOW, after a typed cancel or
    answer. OUTCOME says how it ended; only the prompt menu shows it."""
    menu = flow.get(INPUT_MENU_KEY)
    if menu is None:
        return
    flow_type = flow.get("type")
    chat_id = flow.get("chat_id", menu.chat_id)
    topic_id = _flow_topic_id(flow)
    if flow_type == "systemprompthere":
        text = _prompt_menu_closed_text(
            chat_id, scope=flow["scope"], topic_id=topic_id, outcome=outcome
        )
    else:
        if flow_type == "model":
            scope = REASONING_SCOPE_PERSONAL
        elif flow_type == "chatmodel":
            scope = REASONING_SCOPE_CHAT
        elif flow_type == "topicmodel":
            scope = REASONING_SCOPE_TOPIC
        elif flow_type == "titlemodel":
            scope = MODEL_MENU_SCOPE_TITLE
        else:
            raise ValueError(f"A menu armed an unknown flow: {flow_type}")
        text = _model_menu_closed_text(
            scope=scope, chat_id=chat_id, user_id=event.sender_id, topic_id=topic_id
        )
    try:
        await event.client.edit_message(
            menu.chat_id, menu.message_id, text, buttons=None, parse_mode="md"
        )
    except Exception:
        print(f"Could not close menu {menu}: {traceback.format_exc()}")


def _apply_reasoning_choice(
    chat_id: int,
    user_id: int,
    *,
    scope: str,
    model: str,
    level_key: str,
    topic_id: Optional[int] = None,
) -> Optional[str]:
    """Validate and store one model-specific reasoning choice."""
    state = _think_menu_state(
        chat_id, user_id, scope=scope, model=model, topic_id=topic_id
    )
    if not state.spec.supports_reasoning_p() or (
        level_key != REASONING_CLEAR_KEY and not state.spec.supports_level_p(level_key)
    ):
        return None

    level = None if level_key == REASONING_CLEAR_KEY else level_key
    _set_reasoning_level(
        chat_id, user_id, scope=scope, model=model, level=level, topic_id=topic_id
    )
    display = (
        _reasoning_level_display(level) if level else state.options[REASONING_CLEAR_KEY]
    )
    return f"Reasoning for {_model_display_name(model)}: {display}"


async def _apply_reasoning_menu_choice(
    event, *, scope: str, level_key: str, topic_id: Optional[int] = None
) -> Optional[str]:
    """Store a `think:` picker choice. Returns feedback text, or None if invalid."""
    chat_id = event.chat_id
    user_id = event.sender_id
    return _apply_reasoning_choice(
        chat_id,
        user_id,
        scope=scope,
        model=_scope_selected_model(chat_id, user_id, scope=scope, topic_id=topic_id),
        level_key=level_key,
        topic_id=topic_id,
    )


THINK_MENU_WHERE = {
    REASONING_SCOPE_PERSONAL: "You",
    REASONING_SCOPE_CHAT: "Whole Chat",
    REASONING_SCOPE_TOPIC: "This Topic",
}


def _think_menu_title(state: ThinkMenuState, *, scope: str) -> str:
    where = THINK_MENU_WHERE[scope]
    return f"Reasoning Effort for {_model_display_name(state.model)} ({where})"


def _think_menu_text(state: ThinkMenuState, *, scope: str) -> str:
    """A bot's reasoning menu text, as `bot_util.present_options` writes it."""
    return f"{BOT_META_INFO_PREFIX}**{_think_menu_title(state, scope=scope)}**"


def _think_menu_rows(
    state: ThinkMenuState, *, scope: str, apply_to_p: bool = False
) -> list:
    """A bot's reasoning menu: its levels, then the Apply-to row when
    APPLY_TO_P (the menu is in a private topic)."""
    rows = util.build_menu(
        bot_util.option_buttons(
            state.options,
            current_value=state.current_value,
            callback_prefix=REASONING_SCOPE_CALLBACK_PREFIXES[scope],
        ),
        n_cols=2,
    )
    if apply_to_p:
        rows.append(_apply_to_row(APPLY_TO_KIND_THINK, scope=scope))
    return rows


#: The prompt menu's own buttons, followed by `<action>:<scope>`.
PROMPT_MENU_CALLBACK_PREFIX = "prompthere:"
PROMPT_MENU_CLEAR = "clear"
PROMPT_MENU_CANCEL = "cancel"
PROMPT_MENU_TITLES = {
    REASONING_SCOPE_TOPIC: "**System Prompt for This Topic**",
    REASONING_SCOPE_CHAT: "**System Prompt for This Chat**",
}
#: What a prompt menu's layer falls back to when it has no prompt.
PROMPT_MENU_INHERITS = {
    REASONING_SCOPE_TOPIC: "the chat's prompt, or else your personal one, applies",
    REASONING_SCOPE_CHAT: "your personal prompt, or else the default, applies",
}
#: Where a topic command's reply points for the whole chat.
WHOLE_CHAT_HINTS = {
    APPLY_TO_KIND_MODEL: "send /setModelHere alone and press 💬 Whole Chat",
    APPLY_TO_KIND_THINK: "send /setThinkHere alone and press 💬 Whole Chat",
    APPLY_TO_KIND_PROMPT: "send /setSystemPromptHere alone and press 💬 Whole Chat",
}


def _whole_chat_hint(kind: str) -> str:
    return f"\n\nFor the whole chat instead, {WHOLE_CHAT_HINTS[kind]}."


#: Long prompts are cut in the menu; the stored prompt is whole.
PROMPT_MENU_PREVIEW_UNITS = 1500


def _layer_system_prompt(
    chat_id: int, *, scope: str, topic_id: Optional[int]
) -> Optional[str]:
    if scope == REASONING_SCOPE_TOPIC:
        return topic_manager.get_system_prompt(_topic_key(chat_id, topic_id))
    if scope == REASONING_SCOPE_CHAT:
        return chat_manager.get_system_prompt(chat_id)
    raise ValueError(f"Unknown system prompt scope: {scope}")


def _set_layer_system_prompt(
    chat_id: int, *, scope: str, topic_id: Optional[int], prompt: Optional[str]
) -> None:
    if scope == REASONING_SCOPE_TOPIC:
        topic_manager.set_system_prompt(_topic_key(chat_id, topic_id), prompt)
    elif scope == REASONING_SCOPE_CHAT:
        chat_manager.set_system_prompt(chat_id, prompt)
    else:
        raise ValueError(f"Unknown system prompt scope: {scope}")


def _prompt_menu_current(chat_id: int, *, scope: str, topic_id: Optional[int]) -> str:
    current = _layer_system_prompt(chat_id, scope=scope, topic_id=topic_id)
    if not current:
        return f"Not set: {PROMPT_MENU_INHERITS[scope]}."
    return f"\n```\n{_truncate_utf16(current, PROMPT_MENU_PREVIEW_UNITS)}\n```"


def _prompt_menu_text(chat_id: int, *, scope: str, topic_id: Optional[int]) -> str:
    return (
        f"{BOT_META_INFO_PREFIX}{PROMPT_MENU_TITLES[scope]}\n\n"
        f"**Current:** {_prompt_menu_current(chat_id, scope=scope, topic_id=topic_id)}"
        "\n\nSend the new system prompt as your next message in this topic."
        "\n(Type `clear` to remove it, or `cancel` to stop.)"
    )


def _prompt_menu_closed_text(
    chat_id: int, *, scope: str, topic_id: Optional[int], outcome: str
) -> str:
    return (
        f"{BOT_META_INFO_PREFIX}{PROMPT_MENU_TITLES[scope]}\n\n{outcome}\n\n"
        f"**Current:** {_prompt_menu_current(chat_id, scope=scope, topic_id=topic_id)}"
    )


def _prompt_menu_rows(*, scope: str) -> list:
    """The prompt menu's keyboard. The menu exists only in private topics, so
    it always has the Apply-to row."""
    return [
        _apply_to_row(APPLY_TO_KIND_PROMPT, scope=scope),
        [
            tg_compat.callback_button(
                "♻️ Clear",
                data=f"{PROMPT_MENU_CALLBACK_PREFIX}{PROMPT_MENU_CLEAR}:{scope}",
            ),
            tg_compat.callback_button(
                "❌ Cancel",
                data=f"{PROMPT_MENU_CALLBACK_PREFIX}{PROMPT_MENU_CANCEL}:{scope}",
            ),
        ],
    ]


APPLY_TO_FEEDBACK = {
    REASONING_SCOPE_TOPIC: "Now applies to this topic.",
    REASONING_SCOPE_CHAT: "Now applies to the whole chat.",
}
APPLY_TO_CONTEXT_FEEDBACK = {
    REASONING_SCOPE_TOPIC: "Now applies to this topic.",
    REASONING_SCOPE_CHAT: "Now sets the default for every topic of this chat. Outside topics keep the chat's own mode.",
}
#: The flow type a model menu's custom ID answers, by the layer it writes.
HERE_MODEL_FLOW_TYPES = {
    REASONING_SCOPE_TOPIC: "topicmodel",
    REASONING_SCOPE_CHAT: "chatmodel",
}


async def _apply_to_press_handler(event, *, kind: str, scope: str) -> None:
    """A press on an Apply-to row: the menu now writes SCOPE.

    The menu is redrawn for that layer, and the answer it asked for, if still
    pending, moves with it. Nothing is written until a choice is pressed.
    """
    if scope not in APPLY_TO_TARGETS or kind not in (
        APPLY_TO_KIND_MODEL,
        APPLY_TO_KIND_THINK,
        APPLY_TO_KIND_PROMPT,
        APPLY_TO_KIND_CONTEXT,
    ):
        #: Wire input from a button: an unknown value is answered, not raised.
        await event.answer("This menu is invalid.", alert=True)
        return
    #: Apply-to rows exist only in private topics, so no group admin check.
    topic_id = await _thread_topic_id_for_display(event)
    if topic_id is None:
        await event.answer(MENU_TOPIC_UNKNOWN, alert=True)
        return

    chat_id = event.chat_id
    user_id = event.sender_id
    menu = InputMenu(chat_id=chat_id, message_id=event.message_id)
    if kind == APPLY_TO_KIND_MODEL:
        config = llm_chat_config.load_config()
        model_menu = _build_model_menu(
            chat_id,
            user_id,
            scope=scope,
            admin_p=await util.isAdmin(event),
            codex_p=await llm_chat_config.can_use_codex(event, config),
            topic_id=topic_id,
        )
        retarget_menu_input_flows(menu, {"type": HERE_MODEL_FLOW_TYPES[scope]})
        text = _model_menu_text(scope=scope)
        buttons = _model_menu_rows(model_menu, scope=scope, apply_to_p=True)
    elif kind == APPLY_TO_KIND_THINK:
        state = _think_menu_state(chat_id, user_id, scope=scope, topic_id=topic_id)
        text = _think_menu_text(state, scope=scope)
        buttons = _think_menu_rows(state, scope=scope, apply_to_p=True)
    elif kind == APPLY_TO_KIND_PROMPT:
        retarget_menu_input_flows(menu, {"scope": scope})
        text = _prompt_menu_text(chat_id, scope=scope, topic_id=topic_id)
        buttons = _prompt_menu_rows(scope=scope)
    elif kind == APPLY_TO_KIND_CONTEXT:
        content = await _topic_context_mode_menu(event, scope=scope, topic_id=topic_id)
        text, buttons = content.text, content.buttons
    else:
        raise ValueError(f"Unknown Apply-to kind: {kind}")

    feedback = (
        APPLY_TO_CONTEXT_FEEDBACK[scope]
        if kind == APPLY_TO_KIND_CONTEXT
        else APPLY_TO_FEEDBACK[scope]
    )
    await event.answer(feedback)
    try:
        await event.edit(text, buttons=buttons, parse_mode="md")
    except errors.rpcerrorlist.MessageNotModifiedError:
        pass


async def _prompt_menu_press_handler(event, *, action: str, scope: str) -> None:
    """A press on the prompt menu's Clear or Cancel. Either closes the menu."""
    if scope not in PROMPT_MENU_TITLES or action not in (
        PROMPT_MENU_CLEAR,
        PROMPT_MENU_CANCEL,
    ):
        await event.answer("This menu is invalid.", alert=True)
        return
    topic_id = await _thread_topic_id_for_display(event)
    if topic_id is None:
        await event.answer(MENU_TOPIC_UNKNOWN, alert=True)
        return

    cancel_menu_input_flows(
        InputMenu(chat_id=event.chat_id, message_id=event.message_id)
    )
    if action == PROMPT_MENU_CLEAR:
        _set_layer_system_prompt(
            event.chat_id, scope=scope, topic_id=topic_id, prompt=None
        )
        outcome = "Cleared."
    else:
        outcome = "Cancelled."
    await event.answer(outcome)
    try:
        await event.edit(
            _prompt_menu_closed_text(
                event.chat_id, scope=scope, topic_id=topic_id, outcome=outcome
            ),
            buttons=None,
            parse_mode="md",
        )
    except errors.rpcerrorlist.MessageNotModifiedError:
        pass


TOPIC_CONTEXT_CALLBACK_PREFIX = "topicctx:"
TOPIC_CONTEXT_NOT_SET = "not_set"
TOPIC_CONTEXT_REPLY_CHAIN_TOGGLE = "rc"
TOPIC_CONTEXT_MENU_TITLES = {
    REASONING_SCOPE_TOPIC: "**Set Context Mode for This Topic**",
    REASONING_SCOPE_CHAT: "**Set Context Mode for All Topics of This Chat**",
}
TOPIC_CONTEXT_MENU_NOTES = {
    REASONING_SCOPE_TOPIC: "Not set: this topic follows the chat's default for topics, else `Topic Thread`.",
    REASONING_SCOPE_CHAT: "Topics with a mode of their own keep it. Outside topics, the chat keeps its own mode.",
}
TOPIC_CONTEXT_MENU_FOOTER = (
    "`Reply Chain` follows explicit replies only. `Until Separator` starts "
    f"fresh after a message that is only `{CONTEXT_SEPARATOR}`. The topic limit "
    "caps `Topic Thread` and `Until Separator` (/setThreadLastN).\n"
    "Include Reply Chain is one setting for the whole chat, inside and outside "
    "topics; `Reply Chain` mode ignores it."
)
TOPIC_CONTEXT_FEEDBACK = {
    REASONING_SCOPE_TOPIC: "Context mode set for this topic.",
    REASONING_SCOPE_CHAT: "Default context mode set for every topic of this chat.",
}


def _topic_context_layer_value(
    chat_id: int, *, scope: str, topic_id: int
) -> Optional[str]:
    if scope == REASONING_SCOPE_TOPIC:
        return topic_manager.get_context_mode(_topic_key(chat_id, topic_id))
    if scope == REASONING_SCOPE_CHAT:
        return chat_manager.get_topic_context_mode(chat_id)
    raise ValueError(f"Unknown topic context scope: {scope!r}")


def _set_topic_context_layer(
    chat_id: int, *, scope: str, topic_id: int, mode: Optional[str]
) -> None:
    if scope == REASONING_SCOPE_TOPIC:
        topic_manager.set_context_mode(_topic_key(chat_id, topic_id), mode)
    elif scope == REASONING_SCOPE_CHAT:
        chat_manager.set_topic_context_mode(
            chat_id, None if mode == THREAD_CONTEXT_MODE else mode
        )
    else:
        raise ValueError(f"Unknown topic context scope: {scope!r}")


def _topic_context_mode_rows(
    chat_id: int, user_id: int, *, scope: str, topic_id: int
) -> list:
    options = {
        mode: _topic_context_mode_display_name(
            mode, limit=_get_effective_thread_last_n_limit(user_id)
        )
        for mode in TOPIC_CONTEXT_MODES
    }
    value = _topic_context_layer_value(chat_id, scope=scope, topic_id=topic_id)
    if scope == REASONING_SCOPE_TOPIC:
        options[TOPIC_CONTEXT_NOT_SET] = NOT_SET_IN_TOPIC_DISPLAY_NAME
        current_mode = value if value is not None else TOPIC_CONTEXT_NOT_SET
    elif scope == REASONING_SCOPE_CHAT:
        options[THREAD_CONTEXT_MODE] += " (Default)"
        current_mode = value if value is not None else THREAD_CONTEXT_MODE
    else:
        raise ValueError(f"Unknown topic context scope: {scope!r}")
    prefix = f"{TOPIC_CONTEXT_CALLBACK_PREFIX}{scope}:"
    buttons = _build_context_mode_buttons(
        options,
        current_mode=current_mode,
        mode_callback_prefix=prefix,
        include_reply_chain=_chat_include_reply_chain_display(chat_id),
        reply_chain_callback=f"{prefix}{TOPIC_CONTEXT_REPLY_CHAIN_TOGGLE}",
    )
    return [[button] for button in buttons] + [
        _apply_to_row(APPLY_TO_KIND_CONTEXT, scope=scope)
    ]


async def _topic_context_mode_menu(event, *, scope: str, topic_id: int) -> MenuContent:
    buttons = _topic_context_mode_rows(
        event.chat_id, event.sender_id, scope=scope, topic_id=topic_id
    )
    text = (
        f"{BOT_META_INFO_PREFIX}**Current Status:**\n"
        f"{await _get_context_mode_status_text(event)}\n\n"
        f"{_format_thread_last_n_menu_text(event.sender_id)}\n\n"
        f"{TOPIC_CONTEXT_MENU_TITLES[scope]}\n"
        f"{TOPIC_CONTEXT_MENU_NOTES[scope]}\n\n{TOPIC_CONTEXT_MENU_FOOTER}"
    )
    return MenuContent(text=text, buttons=buttons)


async def _topic_context_press_handler(event, *, scope: str, choice: str) -> None:
    if scope not in APPLY_TO_TARGETS or choice not in (
        *TOPIC_CONTEXT_MODES,
        TOPIC_CONTEXT_NOT_SET,
        TOPIC_CONTEXT_REPLY_CHAIN_TOGGLE,
    ):
        await event.answer("This menu is invalid.", alert=True)
        return
    topic_id = await _thread_topic_id_for_display(event)
    if topic_id is None:
        await event.answer(MENU_TOPIC_UNKNOWN, alert=True)
        return
    if choice == TOPIC_CONTEXT_REPLY_CHAIN_TOGGLE:
        enabled = chat_manager.toggle_include_reply_chain(event.chat_id)
        feedback = (
            f"Include Reply Chain {'enabled' if enabled else 'disabled'} for this chat."
        )
    else:
        _set_topic_context_layer(
            event.chat_id,
            scope=scope,
            topic_id=topic_id,
            mode=None if choice == TOPIC_CONTEXT_NOT_SET else choice,
        )
        feedback = TOPIC_CONTEXT_FEEDBACK[scope]
    menu = await _topic_context_mode_menu(event, scope=scope, topic_id=topic_id)
    await event.answer(feedback)
    try:
        await event.edit(menu.text, buttons=menu.buttons, parse_mode="md")
    except errors.rpcerrorlist.MessageNotModifiedError:
        pass


def _build_context_mode_menu_options(chat_id: int, user_id: int) -> Dict[str, str]:
    """Build context mode menu options with appropriate limit displays."""
    effective_last_n_limit = _get_effective_last_n_limit(chat_id, user_id)
    options = CONTEXT_MODE_NAMES.copy()
    if "last_N" in options:
        options["last_N"] = (
            f"{CONTEXT_MODE_NAMES['last_N']} (Limit: {effective_last_n_limit})"
        )
    return options


def _coerce_prefix_model_config(config) -> tuple[str, Optional[str]]:
    if isinstance(config, tuple):
        return config[0], config[1]
    return config, None


def _match_message_prefix(text: str, mapping: dict):
    """Longest prefix of `text` found in `mapping`.

    Returns `(config, remaining_text)`, or None. A prefix only matches when it
    is followed by whitespace or ends the message, so `.tl` never swallows the
    start of another plugin's `.tlg` command.
    """
    best_length = 0
    best_config = None
    for prefix_key, config in mapping.items():
        for prefix in to_iterable(prefix_key):
            if not text.startswith(prefix):
                continue
            if len(text) != len(prefix) and not text[len(prefix)].isspace():
                continue
            if len(prefix) > best_length:
                best_length = len(prefix)
                best_config = config

    if best_config is None:
        return None
    return best_config, text[best_length:].lstrip()


def _detect_and_process_message_prefix(
    text: str, *, admin_p: bool = False, codex_p: bool = False
) -> PrefixProcessResult:
    """
    Detects if a message starts with a model prefix and returns the model and processed text.

    Args:
        text: The original message text

    Returns:
        PrefixProcessResult: Contains model/reasoning (if detected) and processed text with prefix removed
    """
    if not text:
        return PrefixProcessResult(processed_text=text or "")

    #: [[id:5afef6f3-51e1-4536-a85f-f1cf3bbed5ee][@hack I need to think of a better magic command language.]]
    other_prefixes = {
        ".s ": False,
    }
    for p in other_prefixes:
        if text.startswith(p):
            other_prefixes[p] = True
            text = text[len(p) :]

    def add_back_prefixes(text: str) -> str:
        for p, v in other_prefixes.items():
            if v:
                text = p + text
        return text

    processed_text = text.lstrip()
    prefix_mappings = []
    if codex_p:
        prefix_mappings.append(CODEX_PREFIX_MODEL_MAPPING)
    else:
        prefix_mappings.append(DENIED_CODEX_PREFIX_MODEL_MAPPING)
    prefix_mappings.append(PREFIX_MODEL_MAPPING)

    model = None
    reasoning_effort = None
    explicit_effort_p = False
    image_generation = False

    #: A model prefix and an effort prefix may be combined, in either order:
    #: `.c .th ask`, `.th .c ask`.
    while True:
        if not image_generation:
            matched_image = _match_message_prefix(processed_text, {".i": True})
            if matched_image is not None:
                image_generation, processed_text = matched_image
                continue

        if model is None:
            matched = None
            for prefix_mapping in prefix_mappings:
                matched = _match_message_prefix(processed_text, prefix_mapping)
                if matched is not None:
                    break
            if matched is not None:
                config, processed_text = matched
                model, model_effort = _coerce_prefix_model_config(config)
                if model_effort is not None and not explicit_effort_p:
                    reasoning_effort = model_effort
                continue

        if not explicit_effort_p:
            matched = _match_message_prefix(processed_text, EFFORT_PREFIX_MAPPING)
            if matched is not None:
                reasoning_effort, processed_text = matched
                explicit_effort_p = True
                continue

        break

    processed_text = add_back_prefixes(processed_text)
    return PrefixProcessResult(
        model=model,
        reasoning_effort=reasoning_effort,
        image_generation=image_generation,
        processed_text=processed_text,
    )


def _is_media_lookup(prefix):
    text = prefix.processed_text.removeprefix(".s ").lstrip()
    return not prefix.image_generation and bool(media_lookup.SHORTCUT.match(text))


def _media_prompt() -> str:
    return "## Media lookup instructions\n\n" + prompts.read("magic/media")


def _is_url_only_message(text: str) -> Optional[str]:
    """
    Checks if a message contains only a single URL.

    Args:
        text: The message text to check

    Returns:
        The URL if message contains only a URL, None otherwise
    """
    if not text:
        return None

    text = text.strip()
    if not text:
        return None

    # Fast early rejection for non-URLs (most common case)
    # Check length and basic prefix before expensive regex/DNS
    if (
        len(text) < 7
        or len(text) > 2048
        or not (text.startswith("http://") or text.startswith("https://"))
    ):
        return None

    # Fast check: no tabs or newlines (URL-only requirement)
    # Allow spaces in URLs as they can be legitimately part of file paths
    if "\t" in text or "\n" in text:
        return None

    # More secure URL pattern - allow spaces in the path portion
    url_pattern = re.compile(
        r"^https?://(?:[a-zA-Z0-9-]+\.)*[a-zA-Z0-9-]+(?:\.[a-zA-Z]{2,})(?::\d{1,5})?(?:/[^\t\n]*)?$"
    )

    match = url_pattern.match(text)
    if not match:
        return None

    return text


#: What a server may call the audio of a URL that ends like an audio file.
AUDIO_FILE_TYPES = {"", "application/octet-stream", "binary/octet-stream"}


def _audio_response_p(content_type: str, extension: Optional[str]) -> bool:
    return (
        content_type.startswith("audio/")
        or content_type == "application/ogg"
        or (
            content_type in AUDIO_FILE_TYPES
            and extension in common_util.AUDIO_EXTENSIONS
        )
    )


async def _download_audio_from_url(
    url: str,
    *,
    temp_dir: Path,
    max_bytes: int = AUDIO_URL_MAX_BYTES,
    timeout: float = AUDIO_URL_TIMEOUT,
    fetch=public_http.stream,
) -> Tuple[Optional[Path], Optional[str]]:
    """
    Downloads audio from a public URL and returns the file path.

    Returns:
        (Path, None) on success; (None, error_message) on failure
    """
    too_large = f"The file is larger than {max_bytes // request_limits.MB} MB."
    try:
        async with asyncio.timeout(timeout), fetch(url) as found:
            response, content_type = found.response, found.content_type
            if response.status_code not in (200, 206):
                return None, f"The server answered with HTTP {response.status_code}."
            extension = common_util.url_extension_get(str(found.url))
            if not _audio_response_p(content_type, extension):
                return None, "The URL does not lead to an audio file."
            if extension not in common_util.AUDIO_EXTENSIONS:
                extension = mimetypes.guess_extension(content_type) or ".audio"
            if int(response.headers.get("content-length") or 0) > max_bytes:
                return None, too_large

            #: Streamed to a file to avoid loading large content in memory.
            audio_file = temp_dir / f"audio_download{extension}"
            size = 0
            with open(audio_file, "wb") as f:
                async for chunk in response.aiter_bytes(64 * 1024):
                    size += len(chunk)
                    if size > max_bytes:
                        return None, too_large
                    f.write(chunk)
        return audio_file, None
    except public_http.RefusedUrl as e:
        return None, str(e)
    except TimeoutError:
        return None, "The download took too long."
    except httpx.HTTPError as e:
        logger.warning("Audio URL download failed: %s", type(e).__name__)
        return None, "The connection to the server failed."
    except Exception:
        logger.exception("Audio URL download failed")
        return None, "Something went wrong while downloading."


@dataclass(frozen=True)
class AudioUrlModel:
    """The model that answers an audio URL, and why it was chosen."""

    #: None keeps the model the request would use anyway.
    model: Optional[str]
    notes: List[str] = field(default_factory=list)


def _audio_url_model(
    event,
    *,
    prefix_model: Optional[str] = None,
    fallback_model: str = AUDIO_URL_FALLBACK_MODEL,
) -> AudioUrlModel:
    """Swap in FALLBACK_MODEL for this one answer when the model cannot hear.

    Only the audio URL answer switches: summarizing audio is its whole job, and
    a model without audio input would just answer without it. Saved settings
    are untouched. An explicit PREFIX_MODEL is never overridden.
    """
    if prefix_model:
        return AudioUrlModel(model=prefix_model)
    model = _resolve_request_model(
        event.chat_id, event.sender_id, topic_id=_thread_topic_id(event)
    ).model
    if get_model_capabilities(model).get("audio_input", False):
        return AudioUrlModel(model=None)
    return AudioUrlModel(
        model=fallback_model,
        notes=[
            f"Using {_model_display_name(fallback_model)} for this audio, "
            f"because {_model_display_name(model)} does not support audio input."
        ],
    )


async def _process_audio_url_magic(
    event,
    url: str,
    *,
    prefix_model: Optional[str] = None,
    prefix_effort: Optional[str] = None,
) -> bool:
    """
    Handles the complete audio URL magic flow: download, upload, and process.

    Args:
        event: The original user event containing the URL
        url: The URL to download
        prefix_model: The model prefix of the URL message, if any
        prefix_effort: The effort prefix of the URL message, if any

    Returns:
        True if processing was initiated, False if failed
    """
    try:
        new_text = f"{MAGIC_STR_AS_USER} .sumaauto"
        with tempfile.TemporaryDirectory(prefix="llm_chat_audio_") as temp_dir:
            audio_file_path, err = await _download_audio_from_url(
                url, temp_dir=Path(temp_dir)
            )
            if not audio_file_path:
                details = f"\n\nError: {err}" if err else ""
                await event.reply(
                    f"{BOT_META_INFO_PREFIX}❌ Failed to download audio from URL{details}"
                )
                return False

            # Send the audio file to the chat as a normal file upload
            async with borg.action(event.chat, "audio") as action:
                audio_message = await event.client.send_file(
                    event.chat_id,
                    file=str(audio_file_path),
                    caption=new_text,
                    reply_to=event.id,
                )
        # audio_message._role = "user"
        #: @deprecated This role will only persist for the current conversation turn.

        # audio_message.text = new_text
        #: @deprecated This text will only persist for the current conversation turn.

        # print(f"Audio message sent: {audio_message}")

        # Build a proxy event that points to the uploaded audio message
        proxy = ProxyEvent(
            event,
            message=audio_message,
            text=new_text,
            id=getattr(audio_message, "id", None),
        )
        try:
            #: The uploaded caption carries no prefix, so pass on the URL's own.
            audio_model = _audio_url_model(event, prefix_model=prefix_model)
            await chat_handler(
                proxy,
                forced_model=audio_model.model,
                forced_effort=prefix_effort,
                notes=audio_model.notes,
            )
        except Exception:
            #: We don't want this URL processed normally at this stage, even if an error happens.
            #: A cancellation (/stop, a disconnect) still propagates.
            traceback.print_exc()
            logger.error("Audio URL magic: answering the uploaded audio failed")
        return True

    except Exception as e:
        traceback.print_exc()
        logger.error(f"Audio URL magic failed: {e}")
        await send_info_message(event, "❌ Error processing audio URL.")
        return False


def _get_effective_model_and_service(
    chat_id: int,
    user_id: int,
    *,
    prefix_model: str = None,
    topic_id: Optional[int] = None,
) -> tuple[str, str]:
    """
    Gets the effective model and the corresponding service ('gemini' or 'openrouter').
    Prioritizes prefix model > topic > chat-specific settings > user-default
    settings. TOPIC_ID is the private topic the request is in, if any.
    """
    prefs = user_manager.get_prefs(user_id)

    model_in_use = (
        prefix_model
        or _topic_setting(chat_id, topic_id, topic_manager.get_model)
        or chat_manager.get_model(chat_id)
        or prefs.model
    )

    service_needed = llm_util.get_service_from_model(model_in_use)

    return model_in_use, service_needed


@dataclass(frozen=True)
class RequestModel:
    """The model one request will actually use, and what it displaced."""

    model: str
    service: str
    #: The saved Codex model a quota fallback redirected, when it did.
    quota_fallback_from: Optional[str] = None
    #: The provider-neutral GPT id MODEL was routed from (`openai_providers`).
    selected_model: Optional[str] = None
    #: Why the provider picked this backend, to show the user.
    route_note: Optional[str] = None
    #: The backend to retry on if this one turns out to be spent.
    fallback_backend: Optional[str] = None

    @property
    def display_model(self) -> str:
        """The model the user chose: what titles and effort follow."""
        return self.selected_model or self.model


def _resolve_request_model(
    chat_id: int,
    user_id: int,
    *,
    prefix_model: Optional[str] = None,
    topic_id: Optional[int] = None,
    now=None,
) -> RequestModel:
    """Apply a temporary Codex quota fallback to saved defaults only.

    Kept out of `_get_effective_model_and_service` on purpose: the model menus,
    `/status` and the image-generation resolver all need the model the user
    actually saved, not the stand-in this one request happens to use.

    A per-message prefix is a deliberate Codex request and is never redirected,
    so `.c`/`.ch`/`.as*`/`.cr` and their Persian aliases still reach Codex.
    """
    model, service = _get_effective_model_and_service(
        chat_id, user_id, prefix_model=prefix_model, topic_id=topic_id
    )
    return _with_codex_stand_in(
        RequestModel(model=model, service=service),
        user_id=user_id,
        prefix_p=bool(prefix_model),
        now=now,
    )


def _with_codex_stand_in(
    request: RequestModel, *, user_id: int, prefix_p: bool, now=None
) -> RequestModel:
    """REQUEST, redirected to the user's Codex stand-in when one is armed."""
    if prefix_p or not codex_util.is_codex_model(request.model):
        return request
    fallback = user_manager.get_codex_quota_fallback(user_id, now=now)
    if fallback is None:
        return request
    return replace(
        request,
        model=fallback.model,
        service=llm_util.get_service_from_model(fallback.model),
        quota_fallback_from=request.model,
        fallback_backend=None,
    )


#: Which OpenAI keys are out of credit, and whether Codex is spent.
OPENAI_QUOTA = openai_providers.QuotaMemory(get_redis=redis_util.get_redis)


def _openai_api_keys(user_id: int, *, codex_access: Optional[bool] = None) -> list[str]:
    """The OpenAI keys USER_ID's requests may use, in order."""
    return [
        credential.api_key
        for credential in _credential_chain(
            user_id, "openai", codex_access=codex_access
        )
    ]


async def _own_openai_credential(user_id: int) -> Optional[key_sharing.Credential]:
    """USER_ID's own OpenAI key, unless it is off, missing or out of credit."""
    own = key_sharing.own_credential(_credential_chain(user_id, "openai"))
    if own is None or await OPENAI_QUOTA.key_spent_until(own.api_key):
        return None
    return own


async def _request_credentials(
    user_id: int, service: str, *, codex_access: bool, model: Optional[str] = None
) -> list[key_sharing.Credential]:
    """USER_ID's chain for SERVICE, with OpenAI keys known to be spent last.

    The admin share pays only for the GPT families (MODEL), not for any model
    id a user can type.
    """
    credentials = _credential_chain(user_id, service, codex_access=codex_access)
    if service != "openai":
        return credentials
    if not openai_providers.is_family_api_model(model):
        credentials = [c for c in credentials if c.kind != key_sharing.ADMIN]
    fresh, spent = [], []
    for credential in credentials:
        if await OPENAI_QUOTA.key_spent_until(credential.api_key):
            spent.append(credential)
        else:
            fresh.append(credential)
    return fresh + spent


def _chainless_api_key(user_id: int, service: str, **kwargs) -> str | None:
    """The key for SERVICE when `_request_credentials` found none.

    That leaves Codex's OAuth marker. An OpenAI chain may be empty only
    because the admin share does not pay for the model, so no key is looked up
    behind its back.
    """
    if service == "openai":
        return None
    return get_effective_api_key(user_id, service, **kwargs)


def _credential_label(credential: key_sharing.Credential) -> str:
    if credential.kind == key_sharing.OWN:
        return "your own key"
    name = _user_display_name(credential.owner_id)
    if credential.kind == key_sharing.SHARE:
        return f"the key {name} shares with you"
    return f"the key {name} shares with Codex users"


def _user_display_name(user_id: int) -> str:
    """A known name for USER_ID, from the bot's recorded profiles."""
    try:
        profile = (
            llm_db.get_user_profile(BOT_ID, user_id) if BOT_ID is not None else None
        )
    except Exception:
        profile = None
    if profile is not None:
        return _markup_free(_profile_display_name(profile, user_id))
    return f"user {user_id}"


#: Characters Telegram markdown treats as markup; a name must not carry any.
_MARKUP_CHARS = re.compile(r"[\[\]()*_`~|]")


def _markup_free(text: str) -> str:
    return _MARKUP_CHARS.sub("", text)


class _CredentialFailed(Exception):
    """A key failed in a way the next key in the chain might not."""

    def __init__(self, failure: key_sharing.KeyFailure):
        super().__init__(failure.value)
        self.failure = failure


async def _route_request_model(
    request: RequestModel,
    *,
    user_id: int,
    codex_access: bool,
    prefix_p: bool = False,
    now=None,
) -> RequestModel:
    """REQUEST with a provider-neutral GPT id sent to its backend.

    The user's /openaiProvider picks the backend (`openai_providers`). Codex
    reached this way honours an armed stand-in unless PREFIX_P, like a saved
    Codex model always did.
    """
    model = request.model
    if not openai_providers.is_neutral_gpt(model):
        return request
    provider = user_manager.get_openai_provider(user_id)
    if provider == openai_providers.CHATGPT_PLAN:
        return RequestModel(
            model=openai_providers.backend_model(model, provider),
            service=provider,
            selected_model=model,
        )
    keys = _openai_api_keys(user_id, codex_access=codex_access)
    usable = [key for key in keys if not await OPENAI_QUOTA.key_spent_until(key)]
    route = openai_providers.choose_backend(
        provider,
        codex_access=codex_access,
        openai_any=bool(keys),
        openai_usable=bool(usable),
        codex_exhausted=bool(await OPENAI_QUOTA.codex_spent_until()),
        openrouter_any=bool(
            get_effective_api_key(user_id, "openrouter", codex_access=codex_access)
        ),
        chosen=user_manager.openai_provider_chosen(user_id),
    )
    concrete = openai_providers.backend_model(model, route.backend)
    routed = RequestModel(
        model=concrete,
        service=llm_util.get_service_from_model(concrete),
        selected_model=model,
        route_note=route.note,
        fallback_backend=route.fallback,
    )
    return _with_codex_stand_in(routed, user_id=user_id, prefix_p=prefix_p, now=now)


def _rerouted(request: RequestModel, backend: str, *, note: str) -> RequestModel:
    """REQUEST moved to BACKEND after its first backend turned out spent."""
    concrete = openai_providers.backend_model(request.display_model, backend)
    return replace(
        request,
        model=concrete,
        service=llm_util.get_service_from_model(concrete),
        route_note=note,
        fallback_backend=None,
    )


class _RerouteRequest(Exception):
    """A provider-routed GPT request's backend is spent or down; try BACKEND.

    With CREDENTIAL, only on that key; otherwise on the user's whole chain.
    """

    def __init__(
        self,
        backend: str,
        *,
        note: str,
        credential: Optional[key_sharing.Credential] = None,
    ):
        super().__init__(note)
        self.backend = backend
        self.note = note
        self.credential = credential


def _apply_personal_model_choice(user_id: int, model: str):
    """Save an explicit personal model; an explicit choice ends any redirect."""
    user_manager.set_model(user_id, model)
    user_manager.clear_codex_quota_fallback(user_id)


def _apply_chat_model_choice(chat_id: int, user_id: int, *, model: Optional[str]):
    chat_manager.set_model(chat_id, model)
    user_manager.clear_codex_quota_fallback(user_id)


def _apply_topic_model_choice(
    chat_id: int, topic_id: int, *, user_id: int, model: Optional[str]
):
    """Save a topic's model; like any explicit choice, it ends a redirect."""
    topic_manager.set_model(TopicManager.key(chat_id, topic_id), model)
    user_manager.clear_codex_quota_fallback(user_id)


def _apply_here_model_choice(
    chat_id: int,
    user_id: int,
    *,
    scope: str,
    topic_id: Optional[int],
    model: Optional[str],
) -> str:
    """Save MODEL (None: inherit) for the chat or the topic; returns feedback."""
    if scope == REASONING_SCOPE_TOPIC:
        _apply_topic_model_choice(chat_id, topic_id, user_id=user_id, model=model)
        if model is None:
            return "Topic model cleared (using the chat's or personal default)"
        return f"Topic model set to {_model_display_name(model)}"
    if scope == REASONING_SCOPE_CHAT:
        _apply_chat_model_choice(chat_id, user_id, model=model)
        if model is None:
            return "Chat model cleared (using personal default)"
        return f"Chat model set to {_model_display_name(model)}"
    raise ValueError(f"Unknown model scope: {scope}")


def get_effective_gemini_api_key(user_id: int) -> str | None:
    return llm_db.get_gemini_api_key(
        user_id=user_id,
        rotate_keys_p=GEMINI_CHAT_ROTATE_KEYS_P,
        service="gemini",
        scope="chat",
    )


def _own_api_key(user_id: int, service: str) -> str | None:
    if service == "gemini":
        return get_effective_gemini_api_key(user_id)
    return llm_db.get_api_key(user_id=user_id, service=service)


def _roster_codex_access(user_id: int) -> bool:
    """USER_ID's personal Codex grant: what is known without a message.

    An admin's access depends on who sent the message, so the request path passes
    its own answer instead.
    """
    config = llm_chat_config.load_config()
    return config.valid and llm_chat_config._manual_flag(
        user_id, config, "codex_enabled"
    )


def _credential_chain(
    user_id: int, service: str, *, codex_access: Optional[bool] = None
) -> list[key_sharing.Credential]:
    """The keys USER_ID's SERVICE requests try, first to last (`key_sharing`)."""
    if codex_access is None:
        codex_access = _roster_codex_access(user_id)
    return key_sharing.chain(
        user_id, service, codex_access=codex_access, own_key=_own_api_key
    )


def get_effective_api_key(
    user_id: int, service: str, *, codex_access: Optional[bool] = None
) -> str | None:
    """The first key of USER_ID's chain for SERVICE, shared keys included."""
    if service == "codex":
        return "codex-oauth"
    credentials = _credential_chain(user_id, service, codex_access=codex_access)
    return credentials[0].api_key if credentials else None


def _gemini_chat_service(user_id: int, model: str, service: str) -> str:
    """Use the chosen provider for native Gemini requests."""
    if service == gemini_providers.AI_STUDIO and is_native_gemini(model):
        return user_manager.get_gemini_provider(user_id)
    return service


def _gemini_provider_of(service: str) -> str:
    return gemini_providers.normalize_chat(service)


def _vertex_model_names() -> str:
    return ", ".join(
        _model_display_name(model) for model in gemini_providers.VERTEX_CHAT_MODELS
    )


def _vertex_refusal(model: str, service: str) -> Optional[str]:
    """Why MODEL cannot answer on SERVICE, or None when it can."""
    if service != gemini_providers.VERTEX or gemini_providers.vertex_serves_p(model):
        return None
    return (
        f"{_model_display_name(model)} is not available on Vertex AI. "
        f"Choose one of {_vertex_model_names()} with /setModel, "
        "or switch back to Google AI Studio with /geminiProvider."
    )


def _reasoning_kwargs(model: str, level: str) -> dict:
    """The litellm arguments that ask MODEL for the reasoning effort LEVEL."""
    if level == "xhigh" and is_native_gemini(model):
        #: litellm (1.104.0) refuses `xhigh` for Gemini, which takes it, so
        #: send the request field that litellm would otherwise fill in.
        return {"thinkingConfig": {"thinkingLevel": level, "includeThoughts": True}}
    return {"reasoning_effort": level}


async def _create_server_error_message(
    event,
    exception,
    *,
    message_postfix="",
    secrets=(),
) -> str:
    """Create a server error message with admin details if applicable."""
    base_message = "The AI model's server is currently unavailable. This is likely an upstream issue. Please try again later."
    base_message += message_postfix

    if await llm_util.may_show_admin_details(event):
        details = llm_util.redact_secrets(str(exception), secrets)
        base_message += f"\n\n**Error:**\n```{details}\n```"
    return base_message


async def _call_llm_with_retry(
    event,
    response_message,
    api_kwargs: dict,
    edit_interval: float = None,
    *,
    max_retries: int = MAX_RETRIES,
    max_retriable_text_length: int = 3000,
) -> LLMResponse:
    """Call LLM with retry logic for both streaming and non-streaming responses.

    Returns:
        LLMResponse: Response containing text and finish_reason
    """
    response_text = ""  # Initialize at function scope for error handling

    try:
        response = await litellm.acompletion(**api_kwargs)

        # Check if streaming mode based on edit_interval parameter
        if edit_interval is not None:
            # Streaming mode
            editor = stream_driver.PacedEditor(
                response_message, edit_interval=edit_interval
            )
            #: Tracked per chunk, so a stream that yields nothing still returns.
            finish_reason = None

            async for chunk in response:
                if not chunk.choices:
                    #: e.g. a trailing usage-only chunk
                    continue

                choice = chunk.choices[0]
                finish_reason = choice.finish_reason
                delta = choice.delta.content
                if delta:
                    response_text += delta
                    await editor.show(response_text)

            return LLMResponse(
                text=response_text, finish_reason=finish_reason, has_image=False
            )
        else:
            # Non-streaming mode
            content = response.choices[0].message.content or ""
            finish_reason = (
                response.choices[0].finish_reason if response.choices else None
            )
            return LLMResponse(
                text=content, finish_reason=finish_reason, has_image=False
            )

    except asyncio.CancelledError:
        raise

    except (
        litellm.exceptions.RateLimitError,
        httpx.HTTPStatusError,
        litellm.exceptions.MidStreamFallbackError,
        litellm.exceptions.InternalServerError,
    ) as e:
        # Handle RateLimitError separately and do not retry
        if (
            isinstance(e, litellm.exceptions.RateLimitError)
            or "RateLimitError" in str(e)
            or "quota" in str(e).lower()
        ):
            raise llm_util.RateLimitException(
                "API rate limit exceeded.", original_exception=e
            )

        # Handle BadRequestError (400-level) separately and do not retry
        if "BadRequestError" in str(e):
            # A 400 error indicates a problem with the request itself.
            # Retrying won't help. Re-raise to be handled by the caller.
            raise

        is_500_error = False

        # Check if it's a 500 error from different exception types
        if isinstance(e, httpx.HTTPStatusError):
            is_500_error = e.response.status_code == 500
        elif isinstance(
            e,
            (
                litellm.exceptions.MidStreamFallbackError,
                litellm.exceptions.InternalServerError,
            ),
        ):
            # These litellm exceptions typically indicate 500-type server errors
            is_500_error = True

        if is_500_error and max_retries > 0:
            # Check if we have accumulated significant text - if so, avoid retrying
            if len(response_text) >= max_retriable_text_length:
                msg = f"LLM call failed but accumulated text ({len(response_text)} chars) exceeds retry threshold ({max_retriable_text_length}). Not retrying."
                print(msg)
                error_message = await _create_server_error_message(
                    event,
                    e,
                    message_postfix=f"\n\n{msg}",
                    secrets=(api_kwargs.get("api_key"),),
                )
                raise llm_util.TelegramUserReplyException(error_message)

            print(
                f"LLM call failed with server error. Retrying (attempt {MAX_RETRIES - max_retries + 1}/{MAX_RETRIES})..."
            )
            await asyncio.sleep(5)  # Small delay before retrying
            return await _call_llm_with_retry(
                event,
                response_message,
                api_kwargs,
                edit_interval,
                max_retries=max_retries - 1,
                max_retriable_text_length=max_retriable_text_length,
            )
        elif is_500_error:
            traceback.print_exc()
            msg = f"LLM call failed after {MAX_RETRIES} attempts."
            print(msg)
            error_message = await _create_server_error_message(
                event,
                e,
                message_postfix=f"\n\n{msg}",
                secrets=(api_kwargs.get("api_key"),),
            )
            raise llm_util.TelegramUserReplyException(error_message)
        else:
            # Re-raise other errors
            raise


async def _call_llm_with_retry_tracked(
    user_id: int,
    event,
    response_message,
    api_kwargs: dict,
    edit_interval: Optional[float] = None,
    max_retries: int = MAX_RETRIES,
) -> LLMResponse:
    """Wrapper around _call_llm_with_retry that tracks the task for cancellation."""

    async def _wrapped_call():
        try:
            return await _call_llm_with_retry(
                event,
                response_message,
                api_kwargs,
                edit_interval,
                max_retries=max_retries,
            )
        except asyncio.CancelledError:
            # Handle cancellation gracefully
            await util.edit_message(
                response_message,
                f"{BOT_META_INFO_PREFIX}❌ Request was canceled.",
                append_p=True,
                parse_mode="md",
            )
            raise
        except Exception:
            # Re-raise other exceptions
            raise

    # Create and track the task
    task = asyncio.create_task(_wrapped_call())
    add_active_llm_task(user_id, task)

    try:
        result = await task
        return result
    finally:
        # Clean up task tracking
        remove_active_llm_task(user_id, task)


async def _retry_on_no_response_with_reasons(
    user_id: int,
    event,
    response_message,
    api_kwargs: dict,
    edit_interval: Optional[float] = None,
    model_capabilities: dict = None,
    streaming_p=True,
    no_response_retries_max=NO_RESPONSE_RETRIES_MAX,
    sleep=90,
) -> LLMResponse:
    """
    Retry LLM calls specifically for no-response scenarios with progress display.
    Shows retry progress and finish_reason in messages.
    """
    has_image = False
    last_finish_reason = None

    for attempt in range(1, no_response_retries_max + 1):
        try:
            # Make the LLM call
            llm_response = await _call_llm_with_retry_tracked(
                user_id, event, response_message, api_kwargs, edit_interval
            )

            response_text = llm_response.text
            finish_reason = llm_response.finish_reason
            last_finish_reason = finish_reason

            # Process image content if present for image generation models
            if (
                not streaming_p
                and model_capabilities
                and model_capabilities.get("image_generation", False)
            ):
                response_text, has_image = await _process_image_response(
                    event, response_text, response_message=response_message
                )

            # Check if we got a meaningful response
            if response_text.strip() or has_image:
                #: The text without the images already sent, so their data URLs
                #: never reach the placeholder.
                llm_response.text = response_text
                llm_response.has_image = has_image
                return llm_response

            # No response - show retry progress if not the last attempt
            if attempt < no_response_retries_max:
                finish_reason_text = (
                    f" (finish_reason: `{finish_reason}`)" if finish_reason else ""
                )
                retry_message = f"{BOT_META_INFO_PREFIX}__[No response: retrying {attempt}/{no_response_retries_max}]__{finish_reason_text}"

                await util.edit_message(
                    response_message,
                    retry_message,
                    parse_mode="md",
                    link_preview=False,
                )

                # Small delay before retry
                await asyncio.sleep(sleep)
        finally:
            pass

    # All retries exhausted - create final failure message
    final_finish_reason_text = (
        f" (last finish_reason: `{last_finish_reason}`)" if last_finish_reason else ""
    )

    final_text = f"{BOT_META_INFO_PREFIX}__[No response after {no_response_retries_max} attempts]__{final_finish_reason_text}"

    # Create a final LLMResponse with the failure message
    final_response = LLMResponse(
        text=final_text,
        finish_reason=last_finish_reason,
        has_image=has_image,
    )

    return final_response


def _bot_usernames() -> tuple[str, ...]:
    """The bot's primary name and active aliases, without @ prefixes."""
    return username_util.active_usernames(
        getattr(borg, "me", None)
    ) or username_util.normalize_usernames(BOT_USERNAME)


def strip_leading_bot_username(text: str) -> str:
    """Strip a leading bot @username mention from text, preserving other mentions."""
    stripped = (text or "").strip()
    if not stripped:
        return stripped
    remaining = guest_util.text_after_leading_mention(
        stripped, username=_bot_usernames()
    )
    return remaining.strip() if remaining is not None else stripped


def _is_known_command(text: str, *, strip_bot_username: bool = True) -> bool:
    """Checks if text starts with a known command, with optional bot username stripping."""
    if not text:
        return False

    if strip_bot_username:
        text = strip_leading_bot_username(text)
    else:
        text = text.strip()

    if not text:
        return False

    if text in KNOWN_STRICT_COMMANDS:
        return True

    # Extract first word/command
    command = text.split(None, 1)[0].lower()

    base, separator, name = command.rpartition("@")
    if separator and name in {n.lower() for n in _bot_usernames()}:
        command = base
    return command in KNOWN_COMMAND_SET or command in {
        unlisted.lower()
        for unlisted in (
            CODEX_USERS_COMMAND,
            CODEX_ACCOUNTS_COMMAND,
            ROTATE_KEYS_COMMAND,
        )
    }


def _is_pending_input_message(event, *, awaiting: bool) -> bool:
    """Whether private text may be consumed by a pending key/menu input flow."""
    return bool(
        event.is_private
        and awaiting
        and event.text
        and not _is_provider_login_link(getattr(event, "raw_text", event.text))
        and not event.text.startswith("/")
        and not _is_known_command(event.text)
    )


def _answers_pending_input_flow(event) -> bool:
    """Whether `generic_input_handler` should consume EVENT."""
    return _is_pending_input_message(
        event, awaiting=pending_input_flow(event) is not None
    )


def is_gemini_model(model_name):
    """Check if model is a Gemini model."""

    return llm_models.is_gemini_model_p(model_name)


def is_native_gemini(model: str) -> bool:
    """Whether MODEL uses a native Gemini provider."""
    return model.startswith("gemini/")


def _apply_cache_control(messages: list) -> None:
    """Add ephemeral cache_control to all messages for full context caching."""
    for message in messages:
        message["cache_control"] = {"type": "ephemeral"}


def _strip_cache_control(messages: list) -> None:
    """Remove cache_control from all messages (used when caching is disabled for a key/model)."""
    for message in messages:
        message.pop("cache_control", None)


def is_cache_storage_quota_error(exception) -> bool:
    """Detect the free-tier 'cached content storage tokens' 429 (limit=0).

    This is distinct from an ordinary rate limit: it only affects caching, so it is
    recoverable by retrying the same request without cache_control.
    """
    text = str(getattr(exception, "original_exception", "")) or str(exception)
    return "CachedContentStorageTokens" in text


def may_be_search_refusal(exception) -> bool:
    """Whether a Gemini request may succeed without its Google Search tool.

    Any 429 may: when search has no quota, Google's 429 does not say so.
    """
    text = str(getattr(exception, "original_exception", None) or exception)
    return isinstance(exception, llm_util.RateLimitException) or bool(
        re.search(r"grounding|google_?search", text, re.IGNORECASE)
    )


def _drop_tool(api_kwargs: dict, name: str) -> None:
    tools = [tool for tool in api_kwargs.get("tools", ()) if name not in tool]
    if tools:
        api_kwargs["tools"] = tools
    else:
        api_kwargs.pop("tools", None)


def is_image_generation_model(model: str) -> bool:
    """Check if model supports image generation."""
    return model in IMAGE_GENERATION_MODELS


def is_native_gemini_image_generation(model: str) -> bool:
    """Check if model is native Gemini image generation (not via litellm)."""
    return model in GEMINI_IMAGE_GENERATION_MODELS


async def _send_image_to_telegram(
    event,
    image_data: bytes,
    *,
    filename_base: str = "generated_image",
    file_extension: str = ".png",
    file_index: Optional[int] = None,
    caption: Optional[str] = None,
    response_message: Any = None,
    preview: bool = False,
) -> bool:
    """
    Send image data to Telegram with proper resource management.

    Args:
        event: Telegram event object
        image_data: Raw image bytes
        filename_base: Base name for the file (keyword-only)
        file_extension: File extension including dot (keyword-only)
        file_index: Optional index to append to filename (keyword-only)
        response_message: The answer being streamed. A guest answer cannot
            send messages, so it becomes the image instead, and CAPTION is
            not used: its text is the caption.
        preview: Whether this is a preview a later image replaces; a guest
            answer skips one during a flood wait.

    Returns:
        bool: True if image was sent successfully, False otherwise
    """
    try:
        # Create filename with optional index
        if file_index is not None:
            filename = f"{filename_base}_{file_index}{file_extension}"
        else:
            filename = f"{filename_base}{file_extension}"

        if isinstance(response_message, guest_util.GuestAnswerMessage):
            await response_message.show_image(
                image_data, file_name=filename, preview=preview
            )
            return True

        # Create BytesIO object for Telegram
        image_io = io.BytesIO(image_data)
        image_io.name = filename

        try:
            # Send image to Telegram with uploading photo action
            async with borg.action(event.chat, "photo") as action:
                send_kwargs = {
                    "file": image_io,
                    "reply_to": event.id,
                }
                if caption is not None:
                    send_kwargs["caption"] = caption
                await event.client.send_file(event.chat_id, **send_kwargs)
            return True
        finally:
            image_io.close()

    except Exception as e:
        print(f"Error sending image to Telegram: {e}")
        return False


async def _process_image_response(
    event, response_content: str, *, response_message: Any = None
) -> tuple[str, bool]:
    """Process response content that may contain base64 image data.

    RESPONSE_MESSAGE is passed on to `_send_image_to_telegram`.

    Returns:
        tuple: (text_content, has_image) where has_image indicates if an image was sent
    """
    # Check if response contains base64 image data using pre-compiled regex
    match = IMAGE_PATTERN.search(response_content)

    if not match:
        return response_content, False

    try:
        image_format = match.group(1).lower()
        image_data = match.group(2)

        # Validate image format
        if image_format not in ALLOWED_IMAGE_FORMATS:
            print(f"Unsupported image format: {image_format}, defaulting to png")
            image_format = "png"

        # Validate base64 data size before decoding
        if len(image_data) > MAX_IMAGE_SIZE * 4 / 3:  # base64 is ~33% larger
            print(f"Image data too large: {len(image_data)} characters")
            return response_content, False

        # Decode base64 image data with validation
        try:
            image_bytes = base64.b64decode(image_data, validate=True)
        except Exception as decode_error:
            print(f"Invalid base64 image data: {decode_error}")
            return response_content, False

        # Validate decoded image size
        if len(image_bytes) > MAX_IMAGE_SIZE:
            print(f"Decoded image too large: {len(image_bytes)} bytes")
            return response_content, False

        # Send image using shared utility function
        image_sent = await _send_image_to_telegram(
            event,
            image_bytes,
            filename_base="generated_image",
            file_extension=f".{image_format}",
            response_message=response_message,
        )

        if image_sent:
            # Remove image data from text response using the same pattern
            text_without_image = IMAGE_PATTERN.sub("", response_content).strip()
            return text_without_image, True
        else:
            return response_content, False

    except binascii.Error as e:
        print(f"Base64 decoding error: {e}")
        return response_content, False
    except ValueError as e:
        print(f"Image validation error: {e}")
        return response_content, False
    except Exception as e:
        print(f"Unexpected error processing image response: {e}")
        traceback.print_exc()
        return response_content, False


async def _handle_native_gemini_image_generation(
    event,
    messages: list,
    api_key: str,
    model: str,
    response_message,
    model_capabilities: Dict[str, bool] = None,
    *,
    max_retries: int = MAX_RETRIES,
    gemini_provider: str = gemini_providers.AI_STUDIO,
) -> tuple[str, bool]:
    """Handle native Gemini image generation with streaming support.

    Returns:
        tuple: (text_content, has_image) where has_image indicates if an image was sent
    """
    try:
        client = llm_util.create_genai_client(
            api_key=api_key,
            user_id=event.sender_id,
            read_bufsize=2 * 2**20,
            proxy_p=True,
            gemini_provider=gemini_provider,
        )
        api_model = (
            gemini_providers.vertex_model_id(model)
            if gemini_provider == gemini_providers.VERTEX
            else model
        )

        # Initialize model capabilities and warnings tracking if not provided
        if model_capabilities is None:
            model_capabilities = get_model_capabilities(model)
        issued_warnings = set()
        #: issued_warnings and model_capabilities checks should be redundant, as the message history built already processed these. remove in future commits?

        # Extract system prompt and apply GEMINI_IMAGE_GEN_SYSTEM_MODE preprocessing
        system_prompt = None
        for msg in messages:
            if msg["role"] == "system":
                system_prompt = msg["content"]
                break

        # Preprocess messages based on GEMINI_IMAGE_GEN_SYSTEM_MODE
        processed_messages = messages
        system_instruction_for_config = system_prompt

        if system_prompt:
            if GEMINI_IMAGE_GEN_SYSTEM_MODE == "SKIP":
                # Remove system messages entirely
                processed_messages = [
                    msg for msg in messages if msg["role"] != "system"
                ]
                system_instruction_for_config = None
            elif GEMINI_IMAGE_GEN_SYSTEM_MODE == "PREPEND":
                # Prepend system to first user message and remove system messages
                modified_messages = []
                first_user_found = False
                for msg in messages:
                    if msg["role"] == "system":
                        continue  # Skip system messages
                    elif msg["role"] == "user" and not first_user_found:
                        # Prepend system to first user message
                        if isinstance(msg["content"], str):
                            content = f"{system_prompt}\n\n---\n\n{msg['content']}"
                        else:
                            # Handle list content by prepending to first text part
                            content = (
                                msg["content"].copy()
                                if isinstance(msg["content"], list)
                                else [msg["content"]]
                            )
                            for i, part in enumerate(content):
                                if (
                                    isinstance(part, dict)
                                    and part.get("type") == "text"
                                ):
                                    content[i] = {
                                        **part,
                                        "text": f"{system_prompt}\n\n---\n\n{part['text']}",
                                    }
                                    break
                            else:
                                # No text part found, add system as first text part
                                content.insert(
                                    0,
                                    {
                                        "type": "text",
                                        "text": f"{system_prompt}\n\n---\n\n",
                                    },
                                )

                        modified_messages.append({"role": "user", "content": content})
                        first_user_found = True
                    else:
                        modified_messages.append(msg)
                processed_messages = modified_messages
                system_instruction_for_config = None

        # Convert messages using litellm's proven conversion function
        contents = _gemini_convert_messages_with_history(processed_messages)

        # Create config with system instruction if available
        config_kwargs = {"response_modalities": ["IMAGE", "TEXT"]}
        if system_instruction_for_config:
            config_kwargs["system_instruction"] = system_instruction_for_config

        generate_content_config = types.GenerateContentConfig(**config_kwargs)

        response_text = ""
        has_image = False
        file_index = 0

        # Get streaming delay for updating message
        model_in_use, _ = _get_effective_model_and_service(
            event.chat_id, event.sender_id, topic_id=_thread_topic_id(event)
        )
        editor = stream_driver.PacedEditor(
            response_message,
            edit_interval=get_streaming_delay(model_in_use),
            pace=stream_driver.fixed_pace(),
        )

        # Stream the response
        try:
            async for chunk in await client.aio.models.generate_content_stream(
                model=re.sub(
                    r"^gemini/", "", api_model
                ),  # Remove prefix for native API
                contents=contents,
                config=generate_content_config,
            ):
                if (
                    chunk.candidates is None
                    or chunk.candidates[0].content is None
                    or chunk.candidates[0].content.parts is None
                ):
                    continue

                # Handle image data
                if (
                    chunk.candidates[0].content.parts[0].inline_data
                    and chunk.candidates[0].content.parts[0].inline_data.data
                ):

                    inline_data = chunk.candidates[0].content.parts[0].inline_data
                    data_buffer = inline_data.data
                    file_extension = (
                        mimetypes.guess_extension(inline_data.mime_type) or ".png"
                    )

                    # Send image using shared utility function
                    image_sent = await _send_image_to_telegram(
                        event,
                        data_buffer,
                        filename_base="generated_image",
                        file_extension=file_extension,
                        file_index=file_index,
                        response_message=response_message,
                    )

                    if image_sent:
                        has_image = True
                        file_index += 1

                # Handle text data
                if hasattr(chunk, "text") and chunk.text:
                    response_text += chunk.text
                    await editor.show(response_text)

        except (
            httpx.HTTPStatusError,
            litellm.exceptions.MidStreamFallbackError,
            litellm.exceptions.InternalServerError,
        ) as e:
            is_500_error = False

            # Check if it's a 500 error from different exception types
            if isinstance(e, httpx.HTTPStatusError):
                is_500_error = e.response.status_code == 500
            elif isinstance(
                e,
                (
                    litellm.exceptions.MidStreamFallbackError,
                    litellm.exceptions.InternalServerError,
                ),
            ):
                # These litellm exceptions typically indicate 500-type server errors
                is_500_error = True

            if is_500_error and max_retries > 0:
                print(
                    f"Gemini image generation failed with 500 error. Retrying (attempt {MAX_RETRIES - max_retries + 1}/{MAX_RETRIES})..."
                )
                await asyncio.sleep(1)  # Small delay before retrying
                return await _handle_native_gemini_image_generation(
                    event,
                    messages,
                    api_key,
                    model,
                    response_message,
                    model_capabilities,
                    max_retries=max_retries - 1,
                    gemini_provider=gemini_provider,
                )
            elif is_500_error:
                traceback.print_exc()
                print(f"Gemini image generation failed after {MAX_RETRIES} attempts.")
                raise llm_util.TelegramUserReplyException(
                    "The Gemini model's server is currently unavailable (500 Internal Server Error). This is likely an upstream issue. Please try again later."
                )
            else:
                # Re-raise other errors
                raise

        return response_text.strip(), has_image

    except Exception as e:
        raise


def get_model_capabilities(model: str) -> Dict[str, bool]:
    """Get model capabilities for vision, audio input, video input, audio output, PDF input, and image generation support."""
    capabilities = {
        "vision": False,
        "audio_input": False,
        "video_input": False,
        "audio_output": False,
        "pdf_input": False,
        "image_generation": False,
    }
    if openai_providers.is_chatgpt_plan_model(model):
        #: Images and audio need a device-linked plan (`_plan_capabilities`).
        return capabilities
    if (
        codex_util.is_codex_model(model)
        or openai_providers.is_openai_api_model(model)
        or openai_providers.is_neutral_gpt(model)
    ):
        #: Every backend of the GPT families takes text and images. Audio is
        #: sent only through the Responses API, to a model that hears it;
        #: OpenRouter's audio path is untested, so it gets none.
        capabilities["vision"] = True
        capabilities["audio_input"] = codex_util.hears_audio(model)
        return capabilities
    try:
        capabilities["vision"] = litellm.supports_vision(model)
    except Exception as e:
        print(f"Error checking vision support for {model}: {e}")
    try:
        capabilities["audio_input"] = (
            litellm.supports_audio_input(model)
            or is_gemini_model(model)
            or model
            in (
                GEMINI_FLASH_LITE_LATEST,
                GEMINI_FLASH_LATEST,
                "gemini/gemini-2.5-flash-lite",
                "gemini/gemini-2.5-flash",
            )
        )
        #: hardcoding some models because of upstream bugs
    except Exception as e:
        print(f"Error checking audio input support for {model}: {e}")
    try:
        video_input_p = False
        if hasattr(litellm, "supports_video_input"):
            video_input_p = litellm.supports_video_input(model)
        elif hasattr(litellm.utils, "supports_video_input"):
            video_input_p = litellm.utils.supports_video_input(model)
        #: This function seems to not have been written yet in LiteLLM.

        video_input_p = video_input_p or is_gemini_model(model)

        capabilities["video_input"] = video_input_p
    except Exception as e:
        print(f"Error checking video input support for {model}: {e}")
    try:
        capabilities["audio_output"] = litellm.supports_audio_output(model)
    except Exception as e:
        print(f"Error checking audio output support for {model}: {e}")

    try:
        capabilities["pdf_input"] = litellm.utils.supports_pdf_input(model)

    except Exception as e:
        print(f"Error checking PDF input support for {model}: {e}")
        capabilities["pdf_input"] = False

    capabilities["image_generation"] = is_image_generation_model(model)
    return capabilities


def _plan_capabilities(
    capabilities: Dict[str, bool], *, model: str, user_id: int
) -> Dict[str, bool]:
    """CAPABILITIES of the ChatGPT plan MODEL for USER_ID.

    Only a device-linked plan reaches the Codex backend, which takes images,
    and audio for a model that hears it.
    """
    if openai_providers.is_chatgpt_plan_model(model) and chatgpt_plan.device_linked(
        user_id
    ):
        capabilities = {
            **capabilities,
            "vision": True,
            "audio_input": codex_util.hears_audio(model),
        }
    return capabilities


def _set_request_limits(*, admin_p: bool) -> None:
    """Starts the limits of a request whose history is built next, in this task."""
    _MEDIA_BUDGET.set(
        None if admin_p else request_limits.MediaBudget(MEDIA_MAX_BYTES)
    )
    _TEXT_LIMIT.set(None if admin_p else HISTORY_MAX_CHARACTERS)


def _stored_file_size(data: str, *, storage_type: str) -> int:
    """The bytes of a file whose DATA are kept as text or in Base64."""
    if storage_type == media_store.STORAGE_BASE64:
        return len(data) * 3 // 4
    return len(data)


def _take_from_budget(size: int, *, key) -> None:
    """Counts SIZE bytes, once per KEY, or raises MediaTooLarge."""
    budget = _MEDIA_BUDGET.get()
    if budget is not None and not budget.take_size(size, key=key):
        raise request_limits.MediaTooLarge(size=budget.used + size, limit=budget.limit)


def _text_size(content) -> int:
    """The characters of text in CONTENT, a history entry's or a list of parts."""
    if isinstance(content, str):
        return len(content)
    return sum(
        len(part) if isinstance(part, str) else len(part.get("text") or "")
        for part in content
        if isinstance(part, (str, dict))
    )


async def _get_and_cache_media_info(message, file_id, temp_dir):
    """
    Downloads media if not cached, determines its type, and caches it in a
    text-safe format (raw text or Base64).

    A guest message's file is also kept in the media store on disk, and read
    from there when Redis no longer has it. MESSAGE None reads the caches only.

    Returns a tuple of:
    (storage_type, content, filename, mime_type)
    - storage_type: 'text' or 'base64'
    - content: content (string for text, base64 string for base64)
    - filename: name of the file
    - mime_type: detected mime type
    Returns (None, None, None, None) on failure. Raises MediaTooLarge when the
    file, cached or not, does not fit the request's `MediaBudget`: all files of a
    request are in memory together.
    """
    if message is not None:
        _take_from_budget(
            request_limits.media_size([message]), key=(message.chat_id, message.id)
        )
    cached_file_info = await history_util.get_cached_file(file_id)
    if cached_file_info:
        if message is None:
            size = _stored_file_size(
                cached_file_info["data"],
                storage_type=cached_file_info["data_storage_type"],
            )
            _take_from_budget(size, key=file_id)
        return (
            cached_file_info["data_storage_type"],
            cached_file_info["data"],
            cached_file_info.get("filename"),
            cached_file_info.get("mime_type"),
        )
    if _is_guest_media_key(file_id):
        stored = await _guest_media.get(file_id)
        if stored is not None:
            if message is None:
                size = _stored_file_size(
                    stored.data, storage_type=stored.storage_type
                )
                _take_from_budget(size, key=file_id)
            return stored.storage_type, stored.data, stored.filename, stored.mime_type
    if message is None:
        return None, None, None, None

    # File not cached, download and process
    file_path_str = await message.download_media(file=temp_dir)
    if not file_path_str:
        return None, None, None, None

    file_path = Path(file_path_str)
    original_filename = file_path.name

    mime_type = mime_guess(file_path)
    print(f"Guessed MIME type: {original_filename}: {mime_type}")

    if (
        not mime_type
        and hasattr(message.media, "document")
        and hasattr(message.media.document, "mime_type")
    ):
        mime_type = message.media.document.mime_type

    if not mime_type:
        for ext, m_type in llm_util.MIME_TYPE_MAP.items():
            if original_filename.lower().endswith(ext):
                mime_type = m_type
                break

    # Fix file extension if we have a MIME type but no extension or a bad extension
    if mime_type:
        current_extension = file_path.suffix.lower()
        bad_extensions = {
            ".bin",
            ".tmp",
            ".dat",
            "",
        }  # Extensions that don't indicate file type

        if not current_extension or current_extension in bad_extensions:
            # Use Python's built-in mimetypes module to get proper extension
            proper_extension = mimetypes.guess_extension(mime_type)
            if proper_extension:
                # Create new file path with proper extension
                new_file_path = file_path.with_suffix(proper_extension)
                # Rename the file
                file_path.rename(new_file_path)
                file_path = new_file_path
                print(f"Fixed file extension: {original_filename} -> {file_path.name}")

    with open(file_path, "rb") as f:
        file_bytes = f.read()

    is_text_file = False
    text_extensions = {
        ".txt",
        ".md",
        ".py",
        ".js",
        ".html",
        ".css",
        ".json",
        ".xml",
        ".log",
        ".yaml",
        ".csv",
        ".sql",
        ".java",
        ".c",
        ".h",
        ".cpp",
        ".go",
        ".sh",
        ".rb",
        ".swift",
        ".toml",
        ".conf",
        ".ini",
        ".org",
        ".m",
        ".applescript",
        ".as",
        ".osa",
        ".nu",
        ".nush",
        ".el",
        ".ss",
        ".scm",
        ".lisp",
        ".rkt",
        ".jl",
        ".scala",
        ".sc",
        ".kt",
        ".clj",
        ".cljs",
        ".jxa",
        ".dart",
        ".rs",
        ".cr",
        ".zsh",
        ".dash",
        ".bash",
        ".php",
        ".lua",
        ".glsl",
        ".frag",
        ".cson",
        ".plist",
    }
    if mime_type and mime_type.startswith("text/"):
        is_text_file = True
    elif not mime_type and file_path.suffix.lower() in text_extensions:
        is_text_file = True
        mime_type = "text/plain"

    if is_text_file:
        info = media_store.MediaInfo(
            storage_type=media_store.STORAGE_TEXT,
            data=file_bytes.decode("utf-8", errors="ignore"),
            filename=file_path.name,
            mime_type=mime_type,
        )
    else:
        info = media_store.MediaInfo(
            storage_type=media_store.STORAGE_BASE64,
            data=base64.b64encode(file_bytes).decode("utf-8"),
            filename=file_path.name,
            mime_type=mime_type,
        )
    if len(file_bytes) <= MEDIA_CACHE_MAX_BYTES:
        await history_util.cache_file(
            file_id,
            data=info.data,
            data_storage_type=info.storage_type,
            filename=info.filename,
            mime_type=info.mime_type,
        )
    if _is_guest_media_key(file_id):
        #: A guest message cannot be downloaded again, and a reply may
        #: continue its exchange for days.
        await _guest_media.put(file_id, info)
    return info.storage_type, info.data, info.filename, info.mime_type


@dataclass
class SystemPromptInfo:
    """Contains all system prompt information for a chat context."""

    chat_prompt: Optional[str]
    user_prompt: Optional[str]
    default_prompt: str
    effective_prompt: str
    source: str  # "topic", "chat", "user", or "default"
    #: The private topic's own prompt; None outside topics.
    topic_prompt: Optional[str] = None


def get_default_system_prompt(*, lesson_p=False):
    """The prompt of users who set none.

    A lesson brings its own role, tone and language, and `chat/default` would
    win over them: it is in the system prompt, and the lesson in a user message.
    """
    bidi = prompts.legacy("BIDI_v1.1.md") + "\n"
    return bidi if lesson_p else prompts.read("chat/default") + "\n" + bidi


def get_system_prompt_info(
    event,
    *,
    include_username_p=True,
    include_current_time_p=False,
    include_telegram_markdown_p=True,
    timezone="Asia/Tehran",
    lesson_p=False,
) -> SystemPromptInfo:
    """Returns comprehensive system prompt information for the given event.

    LESSON_P is for an answer inside a language lesson.
    """
    user_id = event.sender_id
    topic_prompt = _topic_setting(
        event.chat_id, _thread_topic_id(event), topic_manager.get_system_prompt
    )
    chat_prompt = chat_manager.get_system_prompt(event.chat_id)
    user_prefs = user_manager.get_prefs(user_id)
    user_prompt = user_prefs.system_prompt

    default_prompt = get_default_system_prompt(lesson_p=lesson_p)

    # Determine effective prompt and source
    if topic_prompt:
        effective_prompt = topic_prompt
        source = "topic"
    elif chat_prompt:
        effective_prompt = chat_prompt
        source = "chat"
    elif user_prompt:
        effective_prompt = user_prompt
        source = "user"
    else:
        effective_prompt = default_prompt
        source = "default"

    # Build additional context sections
    additional_sections = [prompts.read("chat/metadata")]
    guest_p = guest_util.is_guest_event(event)
    lookup = _is_media_lookup(_detect_and_process_message_prefix(
        strip_leading_bot_username(getattr(event, "text", "") or ""), admin_p=True, codex_p=True,
    ))

    if guest_p:
        additional_sections.append(prompts.read("chat/guest"))
    # Add group chat etiquette for group chats using default prompt
    elif source not in ("topic", "chat") and not event.is_private:
        additional_sections.append(prompts.read("chat/group"))

    if include_username_p:
        usernames = _bot_usernames()
        if usernames:
            mentions = ", ".join(f"@{name}" for name in usernames)
            additional_sections.append(
                prompts.read("chat/identity").format(mentions=mentions)
            )

    if include_telegram_markdown_p:
        additional_sections.append(prompts.read(
            "chat/rich-markdown"
            if guest_p or lookup or lesson_p
            else "chat/telegram-markdown"
        ))
    if include_current_time_p:
        # Get current time in specified timezone
        tz = pytz.timezone(timezone)
        current_time = datetime.now(tz)
        # %Z includes timezone abbreviation (e.g., "IRST", "UTC", "EST")
        time_str = current_time.strftime("%Y-%m-%d %H:%M:%S %Z")

        additional_sections.append(f"Current date and time: {time_str}")

    # Add additional sections to effective prompt if any exist
    final_effective_prompt = effective_prompt
    if additional_sections:
        additional_context = "\n\n---\n\n" + "\n\n".join(additional_sections)
        final_effective_prompt = effective_prompt + additional_context

    return SystemPromptInfo(
        chat_prompt=chat_prompt,
        user_prompt=user_prompt,
        default_prompt=default_prompt,
        effective_prompt=final_effective_prompt,
        source=source,
        topic_prompt=topic_prompt,
    )


def get_runtime_context_text(*, timezone_name=DISPLAY_TIMEZONE) -> str:
    """Return volatile per-request facts that should stay out of the cacheable prefix."""
    tz = pytz.timezone(timezone_name)
    current_time = datetime.now(tz)
    time_str = current_time.strftime("%Y-%m-%d %H:%M:%S %Z")
    return f"Current date and time: {time_str}"


def _append_text_to_content(content, text: str):
    if not text:
        return content
    if isinstance(content, str):
        return f"{content}\n\n---\nRuntime context:\n{text}" if content else text
    if isinstance(content, list):
        content = list(content)
        content.append({"type": "text", "text": f"---\nRuntime context:\n{text}"})
        return content
    return f"{content}\n\n---\nRuntime context:\n{text}"


def append_runtime_context_to_latest_user_message(
    history: list[dict], runtime_context: str
) -> None:
    """Append volatile runtime context to the latest user turn to preserve prefix stability."""
    if not runtime_context:
        return
    for message in reversed(history):
        if message.get("role") == "user":
            message["content"] = _append_text_to_content(
                message.get("content", ""), runtime_context
            )
            return
    history.append({"role": "user", "content": f"Runtime context:\n{runtime_context}"})


async def _get_context_mode_status_text(event) -> str:
    """Generates a user-friendly string explaining the current context mode for a chat."""
    user_id = event.sender_id
    is_private = event.is_private
    chat_id = event.chat_id
    prefs = user_manager.get_prefs(user_id)

    effective_last_n_limit = _get_effective_last_n_limit(
        chat_id,
        user_id,
    )

    # Determine the base mode and its source
    chat_context_mode = chat_manager.get_context_mode(chat_id)
    if chat_context_mode:
        effective_mode = chat_context_mode
        source_text = "a specific setting for **this chat**"
    else:
        effective_mode = prefs.context_mode if is_private else prefs.group_context_mode
        source_text = (
            "your **personal default** for private chats"
            if is_private
            else "your **personal default** for group chats"
        )

    # Dynamically generate mode name
    mode_name_base = CONTEXT_MODE_NAMES.get(effective_mode, effective_mode)
    mode_name = mode_name_base
    if effective_mode == "last_N":
        mode_name = f"{mode_name_base} (Limit: {effective_last_n_limit})"

    topic_id = await _thread_topic_id_for_display(event)
    if topic_id is not None:
        choice = _get_effective_topic_context_mode(chat_id, topic_id=topic_id)
        limit = _get_effective_thread_last_n_limit(user_id)
        return "\n".join(
            [
                "∙ **Current Mode:** "
                f"`{_topic_context_mode_display_name(choice.mode, limit=limit)}`",
                f"∙ **Source:** Using {TOPIC_CONTEXT_SOURCE_NAMES[choice.source]}.",
                f"∙ **Outside Topics:** `{mode_name}`, from {source_text}.",
            ]
        )

    # Build the response message
    response_parts = [
        f"∙ **Current Mode:** `{mode_name}`",
        f"∙ **Source:** This is using {source_text}.",
    ]

    # If the effective mode is 'smart', add the current state
    if effective_mode == "smart":
        current_smart_state = get_smart_context_mode(user_id)
        smart_state_name_base = CONTEXT_MODE_NAMES.get(
            current_smart_state, current_smart_state
        )
        smart_state_name = smart_state_name_base
        if current_smart_state == "last_N":
            smart_state_name = (
                f"{smart_state_name_base} (Limit: {effective_last_n_limit})"
            )

        response_parts.append(
            f"∙ **Smart State:** The bot is currently using the `{smart_state_name}` method."
        )

    return "\n".join(response_parts)


def _check_media_capability(
    media_type: str,
    model_capabilities: Dict[str, bool],
    issued_warnings: set,
    *,
    private_p: bool,
) -> MediaCapabilityCheckResult:
    """
    Checks if the model supports the given media type and returns a consolidated
    warning if not, tracking which warnings have been issued. Unsupported media
    must always be skipped, even after its warning has already been emitted.
    """
    result = MediaCapabilityCheckResult()

    if media_type == "image" and not model_capabilities.get("vision", False):
        result.should_skip = True
        if "image" not in issued_warnings:
            issued_warnings.add("image")
            result.has_warning = True
            result.warnings.append(
                "Images were skipped because the current model does not support vision."
            )
    elif media_type == "audio" and not model_capabilities.get("audio_input", False):
        result.should_skip = True
        if "audio" not in issued_warnings:
            issued_warnings.add("audio")
            result.has_warning = True
            result.warnings.append(
                "Audio files were skipped because the current model does not support audio input."
            )
    elif media_type == "video" and not model_capabilities.get("video_input", False):
        result.should_skip = True
        if "video" not in issued_warnings:
            issued_warnings.add("video")
            result.has_warning = True
            result.warnings.append(
                "Video files were skipped because the current model does not support video input."
            )
    elif media_type == "pdf" and not model_capabilities.get("pdf_input", False):
        result.should_skip = True
        if "pdf" not in issued_warnings:
            issued_warnings.add("pdf")
            result.has_warning = True
            result.warnings.append(
                "PDF files were skipped because the current model does not support PDF input."
            )
    elif media_type is None:
        result.should_skip = True
        if "unknown" not in issued_warnings:
            issued_warnings.add("unknown")
            result.has_warning = True
            if private_p:
                result.warnings.append(
                    "Files with unknown or unsupported media types were skipped."
                )
    return result


#: Starts the media cache key of every file of a guest exchange.
GUEST_MEDIA_KEY_PREFIX = "guest_"
#: The files of guest messages, and the images of guest answers, for the
#: replies that continue their exchange (docs/guest_mode.md).
_guest_media = media_store.MediaStore()


def _is_guest_media_key(file_id: str) -> bool:
    return file_id.startswith(GUEST_MEDIA_KEY_PREFIX)


def _media_cache_key(message: Message) -> str:
    media = message.media
    held = getattr(media, "photo", None) or getattr(media, "document", None) or media
    media_id = getattr(held, "id", None)
    #: A file sent again in the same chat is kept once.
    file_id = f"{message.id}_unknown" if media_id is None else f"file_{media_id}"
    if guest_util.is_guest_message(message):
        #: Its chat id and message id are the caller's view of the chat, and
        #: can equal those of a message in one of the bot's own chats.
        caller_id = guest_util.caller_id_of(message)
        return f"{GUEST_MEDIA_KEY_PREFIX}{caller_id}_{message.chat_id}_{file_id}"
    return f"{message.chat_id}_{file_id}"


async def _process_media(
    message: Optional[Message],
    temp_dir: Path,
    model_capabilities: Dict[str, bool],
    issued_warnings: set,
    sender_id: int,
    api_key: str,
    model_in_use: str,
    *,
    is_private: bool,
    check_gemini_cached_files_p: bool = DEFAULT_CHECK_GEMINI_CACHED_FILES_P,
    media_key: Optional[str] = None,
    gemini_provider: str = gemini_providers.AI_STUDIO,
) -> ProcessMediaResult:
    """
    Downloads or retrieves media from cache, prepares it for litellm,
    and ensures it's cached in a text-safe format (raw text or Base64).
    Uses the Gemini Files API for native models if configured.

    MEDIA_KEY, with MESSAGE None, names a cached file instead. A part of a
    guest file is a `StoredMediaPart`.
    """
    if media_key is None and (not message or not message.media):
        return ProcessMediaResult(media_part=None, warnings=[])
    file_id = media_key or _media_cache_key(message)
    result = await _process_media_file(
        file_id,
        message=message,
        temp_dir=temp_dir,
        model_capabilities=model_capabilities,
        issued_warnings=issued_warnings,
        sender_id=sender_id,
        api_key=api_key,
        model_in_use=model_in_use,
        is_private=is_private,
        check_gemini_cached_files_p=check_gemini_cached_files_p,
        gemini_provider=gemini_provider,
    )
    part = result.media_part
    if part is not None and part.get("type") != "text" and _is_guest_media_key(file_id):
        result.media_part = StoredMediaPart(part, media_key=file_id)
    return result


async def _process_media_file(
    file_id: str,
    *,
    message: Optional[Message],
    temp_dir: Path,
    model_capabilities: Dict[str, bool],
    issued_warnings: set,
    sender_id: int,
    api_key: str,
    model_in_use: str,
    is_private: bool,
    check_gemini_cached_files_p: bool,
    gemini_provider: str = gemini_providers.AI_STUDIO,
) -> ProcessMediaResult:
    """`_process_media` for the file FILE_ID, of MESSAGE if it is not None."""
    try:
        # --- Branch 1: Gemini Files API Mode ---
        if is_native_gemini_files_mode(model_in_use, gemini_provider=gemini_provider):
            gemini_client = None

            cached_info = await history_util.get_cached_gemini_file_info(
                file_id, sender_id
            )

            cached_mime_type = None
            if cached_info:
                cached_mime_type = cached_info.get("mime_type")

            # ic(cached_mime_type)

            if cached_info and "name" in cached_info and "uri" in cached_info:
                # New: check media capability before proceeding
                media_type = common_util.get_media_type(cached_mime_type)
                check_result = _check_media_capability(
                    media_type,
                    model_capabilities,
                    issued_warnings,
                    private_p=is_private,
                )
                if check_result.should_skip:
                    return ProcessMediaResult(
                        media_part=None, warnings=check_result.warnings
                    )

                # If we need to check, verify the file still exists on Gemini's servers
                if check_gemini_cached_files_p:
                    try:
                        if gemini_client is None:
                            gemini_client = llm_util.create_genai_client(
                                api_key=api_key, user_id=sender_id, proxy_p=True
                            )

                        # This API call verifies the file's existence.
                        await gemini_client.aio.files.get(name=cached_info["name"])
                        # If it exists, we can use the cached info.
                        part = {
                            "type": "file",
                            "file": {
                                "file_id": cached_info["uri"],
                                "filename": "some_file",
                                "format": cached_mime_type,
                            },
                        }
                        return ProcessMediaResult(media_part=part, warnings=[])
                    except google_exceptions.NotFound:
                        # File has expired or was deleted from Gemini, so we'll proceed to re-upload.
                        pass
                    except Exception as e:
                        print(
                            f"Error validating Gemini file {cached_info['name']}: {e}"
                        )
                        # If validation fails for another reason, don't proceed with this file.
                        return ProcessMediaResult(
                            media_part=None,
                            warnings=["Failed to verify cached Gemini file."],
                        )
                else:
                    # If checking is disabled, we trust the cache is valid.
                    part = {
                        "type": "file",
                        "file": {
                            "file_id": cached_info["uri"],
                            "filename": "some_file",
                            "format": cached_mime_type,
                        },
                    }
                    return ProcessMediaResult(media_part=part, warnings=[])

            # --- File not cached in Gemini format, proceed to upload ---
            storage_type, content, filename, mime_type = (
                await _get_and_cache_media_info(message, file_id, temp_dir)
            )
            # ic(storage_type, type(content), filename, mime_type)

            if not storage_type:
                return ProcessMediaResult(media_part=None, warnings=[])

            if storage_type == "text":
                part = {
                    "type": "text",
                    "text": f"\n--- Attachment: {filename} ---\n{content}",
                }
                return ProcessMediaResult(media_part=part, warnings=[])

            # It must be 'base64' type. 'content' is a b64 string.
            # Check capability before uploading.
            media_type = common_util.get_media_type(mime_type)
            # ic(media_type)

            check_result = _check_media_capability(
                media_type, model_capabilities, issued_warnings, private_p=is_private
            )
            if check_result.should_skip:
                return ProcessMediaResult(
                    media_part=None, warnings=check_result.warnings
                )

            # Upload to Gemini Files API
            if gemini_client is None:
                gemini_client = llm_util.create_genai_client(
                    api_key=api_key, user_id=sender_id, proxy_p=True
                )
            with tempfile.NamedTemporaryFile(
                delete=False, suffix=Path(filename).suffix
            ) as temp_f:
                # The helper returns a base64 string for binary files,
                # so we decode it back to raw bytes before writing to a temp file.
                raw_bytes = base64.b64decode(content)
                temp_f.write(raw_bytes)
                temp_path = temp_f.name
            try:
                gemini_file = await gemini_client.aio.files.upload(
                    file=temp_path,
                )
                while gemini_file.state.name in (
                    "PROCESSING",
                    "STATE_UNSPECIFIED",
                ):
                    await asyncio.sleep(1)
                    gemini_file = await gemini_client.aio.files.get(
                        name=gemini_file.name
                    )
                if gemini_file.state.name == "FAILED":
                    raise Exception("Gemini file processing failed.")

                # Cache the name, URI and mime_type
                await history_util.cache_gemini_file_info(
                    file_id,
                    sender_id,
                    gemini_file.name,
                    gemini_file.uri,
                    gemini_file.mime_type,
                )

                part = {
                    "type": "file",
                    "file": {
                        "file_id": gemini_file.uri,
                        "filename": filename,
                        "format": gemini_file.mime_type,
                    },
                }
                return ProcessMediaResult(media_part=part, warnings=[])
            finally:
                os.unlink(temp_path)

        # --- Branch 2: Base64 Mode ---
        storage_type, content, filename, mime_type = await _get_and_cache_media_info(
            message, file_id, temp_dir
        )

        if not storage_type:
            return ProcessMediaResult(media_part=None, warnings=[])

        if storage_type == "text":
            part = {
                "type": "text",
                "text": f"\n--- Attachment: {filename} ---\n{content}",
            }
            return ProcessMediaResult(media_part=part, warnings=[])
        elif storage_type == "base64":
            media_type = common_util.get_media_type(mime_type)
            check_result = _check_media_capability(
                media_type, model_capabilities, issued_warnings, private_p=is_private
            )
            if check_result.should_skip:
                return ProcessMediaResult(
                    media_part=None, warnings=check_result.warnings
                )

            if not mime_type or (
                not mime_type.startswith(("image/", "audio/", "video/"))
                and mime_type != "application/pdf"
            ):
                print(
                    f"Unsupported binary media type '{mime_type}' for file {filename}"
                )
                return ProcessMediaResult(media_part=None, warnings=[])

            # Handle PDF files with the new file format for litellm
            if mime_type == "application/pdf":
                part = {
                    "type": "file",
                    "file": {
                        "file_id": f"data:{mime_type};base64,{content}",
                        "format": "application/pdf",
                    },
                }
            elif media_type == "audio" and codex_util.is_responses_model(model_in_use):
                try:
                    audio = await codex_util.responses_audio(
                        base64.b64decode(content), mime_type
                    )
                except RuntimeError as exc:
                    print(f"Could not prepare audio {filename}: {exc}")
                    return ProcessMediaResult(
                        media_part=None,
                        warnings=[f"Audio file {filename} was skipped: {exc}"],
                    )
                part = {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{audio.mime_type};base64,"
                        + base64.b64encode(audio.data).decode("ascii")
                    },
                }
            else:
                # Handle other media types (images, audio, video) with existing format
                part = {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{content}"},
                }
            return ProcessMediaResult(media_part=part, warnings=[])

    except request_limits.MediaTooLarge as e:
        return ProcessMediaResult(
            media_part=None,
            warnings=[
                "Files were skipped: a request can use "
                f"{e.limit // request_limits.MB} MB of them, the context included."
            ],
        )
    except Exception as e:
        print(f"Error processing media {file_id}: {e}")
        traceback.print_exc()
        return ProcessMediaResult(media_part=None, warnings=[])


def _without_media_data(value):
    """VALUE, a history or a part of one, with a note in place of file contents."""
    if isinstance(value, dict):
        return {key: _without_media_data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_without_media_data(item) for item in value]
    if isinstance(value, str) and value.startswith("data:"):
        header, base64_p, data = value.partition(";base64,")
        if base64_p:
            size = len(data) * 3 // 4
            return f"[{header.removeprefix('data:')}, {size} bytes, not logged]"
    return value


async def _log_conversation(
    event, prefs: UserPrefs, model_in_use: str, messages: list, final_response: str
):
    """Formats and writes the conversation log to a user-specific file."""
    try:
        user = await event.get_sender()
        user_id = user.id
        first_name = user.first_name or ""
        last_name = user.last_name or ""
        username = user.username or "N/A"
        full_name = f"{first_name} {last_name}".strip()

        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        unique_id = uuid.uuid4().hex
        log_filename = f"{timestamp}_{unique_id}.txt"

        user_log_dir = LOG_DIR / str(user_id)
        user_log_dir.mkdir(exist_ok=True)
        log_file_path = user_log_dir / log_filename

        # Log prefs object as JSON, excluding the system_prompt
        prefs_dict = prefs.model_dump()
        prefs_dict.pop("system_prompt", None)
        prefs_json = json.dumps(prefs_dict, indent=2)

        # Add the final assistant response to messages for unified processing
        messages_with_response = _without_media_data(messages) + [
            {"role": "assistant", "content": final_response}
        ]

        # Use unified formatter with full metadata mode and plain text format
        formatted_content = _format_conversation_history(
            messages_with_response,
            format_type="plain",
            metadata_mode="full",
            timestamp=timestamp,
            user_id=user_id,
            full_name=full_name,
            username=username,
            model_in_use=model_in_use,
            prefs_json=prefs_json,
        )

        with open(log_file_path, "w", encoding="utf-8") as f:
            f.write(formatted_content)
    except Exception as e:
        print(f"Failed to write chat log for user {event.sender_id}: {e}")
        traceback.print_exc()


async def _get_user_metadata_prefix(message: Message) -> str:
    """Generates the user and timestamp part of the metadata prefix."""
    sender = await message.get_sender()
    sender_name = getattr(sender, "first_name", None) or "Unknown"
    username = getattr(sender, "username", None)
    timestamp = message.date.isoformat()

    if message.sender_id == BOT_ID:
        #: no need to inject useless metadata about the bot itself
        return ""
    else:
        sender_info = {"name": sender_name, "id": message.sender_id}
        if username:
            sender_info["username"] = username
        return f"[Sender: {sender_info} | Sending Date: {timestamp}]"


async def _get_forward_metadata_prefix(message: Message) -> str:
    """Generates the forwarded part of the metadata prefix, if applicable."""
    if not message.forward:
        return ""

    fwd_parts = []
    fwd_from_name = None
    fwd_username = None
    fwd_entity = message.forward.sender or message.forward.chat
    if fwd_entity:
        fwd_from_name = getattr(
            fwd_entity, "title", getattr(fwd_entity, "first_name", None)
        )
        fwd_username = getattr(fwd_entity, "username", None)
    if not fwd_from_name:
        fwd_from_name = message.forward.from_name

    # Get from_id if available
    fwd_peer_id = None
    if message.forward.from_id:
        fwd_peer_id = (
            getattr(message.forward.from_id, "user_id", None)
            or getattr(message.forward.from_id, "chat_id", None)
            or getattr(message.forward.from_id, "channel_id", None)
        )

    if fwd_from_name or fwd_username or fwd_peer_id:
        from_info = {}
        if fwd_from_name:
            from_info["name"] = fwd_from_name
        if fwd_username:
            from_info["username"] = fwd_username
        if fwd_peer_id:
            from_info["id"] = fwd_peer_id
        fwd_parts.append(f"From: {from_info}")

    if message.forward.date:
        fwd_parts.append(f"Original Message Date: {message.forward.date.isoformat()}")

    if message.forward.channel_post:
        fwd_parts.append(f"Post's ID in Channel: {message.forward.channel_post}")

    if message.forward.post_author:
        fwd_parts.append(f"Post Author: {message.forward.post_author}")

    if message.forward.saved_from_peer:
        saved_peer_id = (
            getattr(message.forward.saved_from_peer, "user_id", None)
            or getattr(message.forward.saved_from_peer, "chat_id", None)
            or getattr(message.forward.saved_from_peer, "channel_id", None)
        )
        if saved_peer_id:
            fwd_parts.append(f"Saved From ID: {saved_peer_id}")
    if message.forward.saved_from_msg_id:
        fwd_parts.append(f"Saved Message ID: {message.forward.saved_from_msg_id}")

    if fwd_parts:
        return f"[Forwarded ({'; '.join(fwd_parts)})]"
    return ""


#: Used when Telegram did not return rich blocks that can be rendered.
UNREADABLE_RICH_MESSAGE_PLACEHOLDER = (
    "[Rich message content unavailable from Telegram]"
)
UNREADABLE_RICH_MESSAGE_NOTICE = (
    "I can't read that message: it was sent in Telegram's rich format "
    "(for example from the rich text editor), which I can't read yet. "
    "Please resend it as plain text."
)


def _is_rich_without_plain_text(message) -> bool:
    """Whether MESSAGE lacks ordinary Telegram text and looks like a rich message.

    Telethon 1.43 (layer 224) receives one as empty text plus
    `MessageMediaUnsupported`, so it must not be treated as an attachment.
    With newer layers the history reader can render the `rich_message` blocks.
    MESSAGE may be None or any message-like object.
    """
    if getattr(message, "text", None):
        return False

    return (
        isinstance(getattr(message, "media", None), MessageMediaUnsupported)
        or getattr(message, "rich_message", None) is not None
    )


async def _history_message_text(message: Message) -> str:
    """Read classic text or reconstruct rich Markdown for history and exports."""
    text = message.text or ""
    rich = getattr(message, "rich_message", None)
    if text or rich is None:
        return text

    get_rich = getattr(functions.messages, "GetRichMessageRequest", None)
    if getattr(rich, "part", False) and get_rich and not guest_util.is_guest_message(message):
        try:
            peer = await message.get_input_chat()
            if peer is not None:
                response = await message.client(get_rich(peer, message.id), flood_sleep_threshold=0)
                for item in getattr(response, "messages", ()):
                    full = getattr(item, "rich_message", None)
                    if item.id == message.id and full is not None and not getattr(full, "part", False):
                        rich = message.rich_message = full
                        break
        except (errors.RPCError, OSError, ValueError):
            pass

    flattened = tg_format.FlattenedRichMessage.from_rich(rich)
    if any(
        _is_provider_login_link(url)
        for url in re.findall(r"http://127\.0\.0\.1:[^\s<>)\]]+", flattened.text)
    ):
        return "[Provider sign-in link omitted]"
    if flattened.text and flattened.part:
        return flattened.text + "\n\n[Telegram only provided the beginning of this rich message]"
    return flattened.text


async def _build_reply_quote(
    message: Message,
    context_messages_by_id: Optional[Dict[int, Message]],
    *,
    topic_roots: Optional[TopicRootCache] = None,
) -> str:
    """
    Returns a Markdown blockquote of the replied-to message, for injecting into context.
    Falls back to fetching from Telegram if the parent is not in the context window.
    Includes a Media-ID tag when the parent has media.
    """
    target = await resolve_reply_target(
        message,
        context_messages_by_id=context_messages_by_id,
        topic_roots=topic_roots,
    )
    if target is None:
        return ""
    parent = target.message
    if parent is None:
        try:
            parent = await message.client.get_messages(
                message.chat_id, ids=target.msg_id
            )
        except Exception:
            return ""
    if not parent:
        return ""

    sender = await parent.get_sender()
    sender_name = (
        getattr(sender, "username", None)
        or getattr(sender, "first_name", None)
        or "Unknown"
    )
    ts = parent.date.isoformat() if parent.date else ""
    parent_rich_p = _is_rich_without_plain_text(parent)
    media_id_part = (
        f", Media-ID: {parent.id}" if parent.media and not parent_rich_p else ""
    )
    attribution = (
        f"@{sender_name} ({ts}{media_id_part})"
        if ts
        else f"@{sender_name}{media_id_part}"
    )

    parent_text = (await _history_message_text(parent)).strip()
    if not parent_text:
        if parent_rich_p:
            return (
                f"[Replying to {attribution}]:\n> {UNREADABLE_RICH_MESSAGE_PLACEHOLDER}"
            )
        if parent.media:
            return f"[Replying to {attribution} — media message]"
        return ""

    prefix = _detect_and_process_message_prefix(
        strip_leading_bot_username(parent_text), admin_p=True, codex_p=True,
    )
    if _is_media_lookup(prefix):
        parent_text += "\n\n" + _media_prompt()
    snippet = parent_text[:REPLY_QUOTE_MAX_CHARS]
    if len(parent_text) > REPLY_QUOTE_MAX_CHARS:
        snippet += "…"
    quote = "\n".join(f"> {line}" if line else ">" for line in snippet.splitlines())
    return f"[Replying to {attribution}]:\n{quote}"


async def _resolve_reaction_peer_name(peer, client) -> str:
    """Resolve a PeerUser/PeerChannel reference to a display name via the Telegram API."""
    try:
        entity = await client.get_entity(peer)
        return (
            getattr(entity, "username", None)
            or getattr(entity, "first_name", None)
            or getattr(entity, "title", None)
            or str(getattr(entity, "id", "?"))
        )
    except Exception:
        pass
    return str(
        getattr(peer, "user_id", None)
        or getattr(peer, "channel_id", None)
        or getattr(peer, "chat_id", None)
        or "?"
    )


async def _build_reactions_suffix(message: Message) -> str:
    """
    Returns per-reactor reaction lines followed by an aggregate count line.
    Format:
        Alice reacted: ❤️ 😁
        Bob reacted: 👍
        [Reactions: ❤️×2 👍×1]
    """
    reactions = getattr(message, "reactions", None)
    if not reactions or not getattr(reactions, "results", None):
        return ""

    from uniborg import export_util

    # Collect entries from recent_reactions (always available on live events, sometimes on fetched)
    all_entries = list(getattr(reactions, "recent_reactions", None) or [])

    # If the full list is accessible, union with _fetch_reaction_entries results
    if getattr(reactions, "can_see_list", False) and not IS_BOT:
        try:
            input_chat = await message.client.get_input_entity(message.chat_id)
            fetched = await export_util._fetch_reaction_entries(message, input_chat, {})
            # Union by (peer_id, reaction) to avoid duplicates
            seen = {
                (
                    getattr(e.peer_id, "user_id", None)
                    or getattr(e.peer_id, "channel_id", None),
                    getattr(e.reaction, "emoticon", None),
                )
                for e in all_entries
            }
            for e in fetched:
                key = (
                    getattr(e.peer_id, "user_id", None)
                    or getattr(e.peer_id, "channel_id", None),
                    getattr(e.reaction, "emoticon", None),
                )
                if key not in seen:
                    all_entries.append(e)
                    seen.add(key)
        except Exception:
            pass

    # Build aggregate counts line — always emit this as a safety net
    agg_parts = []
    for r in reactions.results:
        emoji = getattr(r.reaction, "emoticon", "?")
        agg_parts.append(f"{emoji}×{r.count}" if r.count > 1 else emoji)
    agg_line = ("[Reactions: " + " ".join(agg_parts) + "]") if agg_parts else ""

    if not all_entries:
        return agg_line

    # Resolve names and group emojis per sender
    sender_emojis: Dict[str, list] = {}
    for entry in all_entries:
        name = await _resolve_reaction_peer_name(entry.peer_id, message.client)
        emoji = getattr(entry.reaction, "emoticon", "?")
        sender_emojis.setdefault(name, []).append(emoji)

    items = list(sender_emojis.items())
    named_lines = [
        f"{name} reacted: {' '.join(emojis)}"
        for name, emojis in items[:REACTIONS_MAX_SENDERS]
    ]
    overflow = len(items) - REACTIONS_MAX_SENDERS
    if overflow > 0:
        named_lines.append(f"… and {overflow} more")

    if agg_line:
        named_lines.append(agg_line)
    return "\n".join(named_lines)


async def _get_message_role(message: Message) -> str:
    """
    Determines the message role ('assistant' or 'user'), correctly handling
    forwards of the bot's own messages.
    """
    # Default to 'user'
    role = "user"
    original_sender_id = None

    if hasattr(message, "_role"):
        #: allows forcefully setting a role programmatically
        return message._role

    # Check for magic pattern to force user role
    if message.text and MAGIC_PATTERN_AS_USER.search(message.text):
        return "user"

    if message.forward and message.forward.from_id:
        # from_id is a Peer object; we only care about user-to-user forwards for role assignment.
        original_sender_id = getattr(message.forward.from_id, "user_id", None)

    # A message is from the assistant if it was sent by the bot OR if it's a forward of a message originally from the bot.
    if message.sender_id == BOT_ID or original_sender_id == BOT_ID:
        role = "assistant"

    return role


async def _create_export_file_reference(message: Message) -> FileReference:
    """Create a simple file reference for export mode without downloading/processing media."""
    #: This function does not access the actual files, so it cannot guess the mime type based on the actual file.

    if not message.media:
        return None

    try:
        # Extract basic file info from Telegram message
        filename = "unknown_file"
        file_type = "document"
        telegram_id = str(message.id)

        if hasattr(message.media, "document") and message.media.document:
            doc = message.media.document
            telegram_id = str(doc.id)

            # Try to get filename from attributes
            for attr in doc.attributes:
                if hasattr(attr, "file_name") and attr.file_name:
                    filename = attr.file_name
                    break

            # Determine file type from mime_type
            if hasattr(doc, "mime_type") and doc.mime_type:
                mime_type = doc.mime_type
                if mime_type.startswith("image/"):
                    file_type = "photo"
                elif mime_type.startswith("video/"):
                    file_type = "video"
                elif mime_type.startswith("audio/"):
                    file_type = "audio"
                else:
                    file_type = "document"

        elif hasattr(message.media, "photo") and message.media.photo:
            # Photo media
            filename = "photo.jpg"
            file_type = "photo"
            telegram_id = str(message.media.photo.id)

        # Return FileReference directly
        return FileReference(name=filename, type=file_type, telegram_id=telegram_id)

    except Exception as e:
        print(f"Error creating export file reference: {e}")
        return FileReference(
            name="unknown_file", type="document", telegram_id=str(message.id)
        )


async def _process_message_content(
    message: Message,
    role: str,
    temp_dir: Path,
    model_capabilities: Dict[str, bool],
    issued_warnings: set,
    api_key: str,
    model_in_use: str,
    sender_id,
    *,
    metadata_prefix: str = "",
    context_messages_by_id: Optional[Dict[int, Message]] = None,
    check_gemini_cached_files_p: bool = DEFAULT_CHECK_GEMINI_CACHED_FILES_P,
    is_private: bool,
    export_mode: bool = False,
    gemini_provider: str = gemini_providers.AI_STUDIO,
) -> ProcessContentResult:
    """Processes a single message's text and media into litellm content parts."""
    text_buffer, media_parts, warnings = [], [], []

    # ic(message, message.id, message.text)

    processed_text = await _history_message_text(message)
    rich_only = _is_rich_without_plain_text(message)
    unreadable_rich_p = rich_only and not processed_text
    media_profile = False

    # Filter out meta-info messages and commands from history
    if role == "assistant" and processed_text.startswith(BOT_META_INFO_PREFIX):
        return ProcessContentResult(text_parts=[], media_parts=[], warnings=[])

    if role == "user" and _is_known_command(processed_text):
        return ProcessContentResult(text_parts=[], media_parts=[], warnings=[])

    if processed_text:
        processed_text = processed_text.split(BOT_META_INFO_LINE, 1)[0].strip()

    if role == "user" and processed_text:
        prefix_detection = _detect_history_prefix(processed_text)
        processed_text = prefix_detection.processed_text
        media_profile = _is_media_lookup(prefix_detection)
        if media_profile:
            processed_text = "Media lookup: " + media_lookup.SHORTCUT.sub(
                "", processed_text.removeprefix(".s ").lstrip(), count=1,
            ).lstrip()

        # Remove magic pattern to force user role
        processed_text = MAGIC_PATTERN_AS_USER.sub("", processed_text).strip()

        # Apply prompt replacements with simple regex substitutions.
        #: A shortcut is expanded once per message: a message of nothing but
        #: shortcuts would else become hundreds of times as long.
        for pattern, replacement in PROMPT_REPLACEMENTS.items():
            if callable(replacement):
                if pattern.search(processed_text):
                    content = replacement()
                    processed_text = pattern.sub(
                        lambda _: content, processed_text, count=1
                    )
            else:
                processed_text = pattern.sub(replacement, processed_text)

    if unreadable_rich_p:
        processed_text = UNREADABLE_RICH_MESSAGE_PLACEHOLDER
    has_media_p = bool(message.media) and not rich_only

    reply_quote = await _build_reply_quote(message, context_messages_by_id)
    media_id_tag = f"[Media-ID: {message.id}]" if has_media_p else ""

    parts = []
    if metadata_prefix:
        parts.append(metadata_prefix)
    if reply_quote:
        parts.append(reply_quote)
    if media_id_tag:
        parts.append(media_id_tag)
    if processed_text:
        parts.append(processed_text)
    if media_profile:
        parts.append("\n" + _media_prompt())
    processed_text = "\n".join(parts)

    if processed_text:
        text_buffer.append(processed_text)

    if has_media_p and export_mode:
        # Export mode: create file references without processing
        file_ref = await _create_export_file_reference(message)
        if file_ref:
            media_parts.append(file_ref)
    elif has_media_p:
        # Normal mode: process media fully
        media_result = await _process_media(
            message,
            temp_dir,
            model_capabilities,
            issued_warnings,
            sender_id,
            api_key,
            model_in_use,
            is_private=is_private,
            check_gemini_cached_files_p=check_gemini_cached_files_p,
            gemini_provider=gemini_provider,
        )
        warnings.extend(media_result.warnings)
        if media_result.media_part:
            media_parts.append(media_result.media_part)

    reactions_suffix = await _build_reactions_suffix(message)
    if reactions_suffix:
        text_buffer.append(reactions_suffix)

    return ProcessContentResult(
        text_parts=text_buffer, media_parts=media_parts, warnings=warnings
    )


async def _finalize_content_parts(text_buffer: list, media_parts: list) -> list:
    """Combines text and media parts into a final list for a history entry.

    Handles both dict media parts (normal mode) and FileReference objects
    (export mode). FileReference objects are converted into their export string
    and merged into a text part to avoid attribute errors downstream.
    """
    content_parts = []

    text_from_files = []
    for part in media_parts:
        # Handle export-mode file references
        if isinstance(part, FileReference):
            try:
                text_from_files.append(part.to_export_string())
            except Exception:
                # Fallback to a simple string representation if anything goes wrong
                text_from_files.append(str(part))
            continue

        # Normal dict-based media parts
        if isinstance(part, dict):
            part_type = part.get("type")
            if part_type == "text":
                text_from_files.append(part.get("text", ""))
            else:
                content_parts.append(part)
        else:
            # Unknown media part type; coerce to string and merge into text
            text_from_files.append(str(part))

    #: It seems that if the media parts are put first, the model will also see them first? I am not really sure, but it seems to help the model not say it doesn't have access to files when a file and its textual instructions are in the same message.

    if text_buffer:
        content_parts.append({"type": "text", "text": "\n".join(text_buffer)})

    if text_from_files:
        combined_file_text = "\n".join(filter(None, text_from_files))
        existing_text_part = next(
            (
                p
                for p in content_parts
                if isinstance(p, dict) and p.get("type") == "text"
            ),
            None,
        )
        if existing_text_part:
            if existing_text_part.get("text"):
                existing_text_part["text"] += "\n" + combined_file_text
            else:
                existing_text_part["text"] = combined_file_text
        else:
            content_parts.insert(0, {"type": "text", "text": combined_file_text})

    return content_parts


def _detect_history_prefix(text: str) -> "PrefixProcessResult":
    """What a user message in the history asks for, and its text without prefixes."""
    text = strip_leading_bot_username(text)
    if re.match(r"^\.s\b", text):
        text = text[2:].strip()
    #: Enable every access-controlled prefix so history stores no command text.
    #: This only removes text; model access is gated at send time.
    return _detect_and_process_message_prefix(text, admin_p=True, codex_p=True)


def _without_prefixes(text: str) -> str:
    text = _detect_history_prefix(text).processed_text
    return MAGIC_PATTERN_AS_USER.sub("", text).strip()


async def _has_lesson(messages: List[Message]) -> bool:
    """A user message among MESSAGES, the whole context, starts a language lesson.

    `_process_message_content` expands the shortcut in that message, so the
    lesson lasts for exactly as long as this is true.
    """
    for message in messages:
        text = getattr(message, "text", None)
        if not text or await _get_message_role(message) != "user":
            continue
        text = _without_prefixes(text)
        if any(pattern.search(text) for pattern in LESSON_PATTERNS):
            return True
    return False


@dataclass(frozen=True)
class HistoryTurn:
    """A message of the context, and what of it goes into the history."""

    role: str
    message: Message
    content: ProcessContentResult


HISTORY_CUT_WARNING = (
    "The conversation is longer than any model can read, so I left out its "
    "oldest messages."
)


async def _process_turns_to_history(
    event,
    message_list: List[Message],
    temp_dir: Path,
    model_capabilities: Dict[str, bool],
    api_key: str,
    model_in_use: str,
    check_gemini_cached_files_p: bool = DEFAULT_CHECK_GEMINI_CACHED_FILES_P,
    *,
    is_private: bool,
    export_mode: bool = False,
    include_system_prompt_p: bool = True,
    gemini_provider: str = gemini_providers.AI_STUDIO,
    lesson_p: bool = False,
) -> tuple[List[dict], List[str]]:
    """
    Processes a final, sorted list of messages into litellm history format,
    respecting the user's chosen metadata and context settings.
    Returns: (history, warnings)
    """
    sender_id = event.sender_id
    history = []
    all_warnings = []
    issued_warnings = set()  # Track issued warnings for this turn processing.
    message_list = [
        message for message in message_list
        if not _is_provider_login_link(getattr(message, "raw_text", None))
    ]

    budget = _MEDIA_BUDGET.get()
    if budget is not None:
        #: The files of the request itself come before those of its context.
        for message in message_list:
            if message.id == event.id or (
                event.grouped_id and message.grouped_id == event.grouped_id
            ):
                budget.take(message)

    #: We do NOT include the system prompt if there are no messages to process.
    if not message_list:
        return history, all_warnings

    if include_system_prompt_p:
        prompt_info = get_system_prompt_info(
            event, include_current_time_p=False, lesson_p=lesson_p
        )
        system_message = {"role": "system", "content": prompt_info.effective_prompt}
        history.insert(0, system_message)

    user_prefs = user_manager.get_prefs(sender_id)
    active_metadata_mode = (
        user_prefs.group_metadata_mode
        if not event.is_private
        else user_prefs.metadata_mode
    )

    # Build a lookup dict so reply-quote helpers can find parents without extra API calls.
    context_messages_by_id: Dict[int, Message] = {m.id: m for m in message_list}

    # Pre-calculate roles for all messages to use in grouping and processing.
    message_roles = [(await _get_message_role(m), m) for m in message_list]

    async def metadata_prefix(message) -> str:
        prefix_parts = []
        if active_metadata_mode == "full_metadata":
            prefix_parts.append(await _get_user_metadata_prefix(message))
            if message.forward:
                prefix_parts.append(await _get_forward_metadata_prefix(message))
        elif active_metadata_mode == "only_forwarded" and message.forward:
            prefix_parts.append(await _get_forward_metadata_prefix(message))
        return " ".join(filter(None, prefix_parts))

    #: From the newest message back, so the oldest are left out when the limit
    #: on text or files is reached.
    turns = []
    text_limit = _TEXT_LIMIT.get()
    characters = 0
    for role, message in reversed(message_roles):
        content = await _process_message_content(
            message,
            role,
            temp_dir,
            model_capabilities,
            issued_warnings,
            api_key,
            model_in_use,
            sender_id,
            metadata_prefix=await metadata_prefix(message),
            context_messages_by_id=context_messages_by_id,
            check_gemini_cached_files_p=check_gemini_cached_files_p,
            is_private=is_private,
            export_mode=export_mode,
            gemini_provider=gemini_provider,
        )
        characters += _text_size(content.text_parts) + _text_size(content.media_parts)
        if text_limit is not None and characters > text_limit and turns:
            all_warnings.append(HISTORY_CUT_WARNING)
            break
        turns.append(HistoryTurn(role=role, message=message, content=content))
        #: Thousands of long messages would hold up everybody else's.
        await asyncio.sleep(0)
    turns.reverse()
    for turn in turns:
        all_warnings.extend(turn.content.warnings)

    # --- Mode 1: No Metadata (Merge consecutive messages by role) ---
    if active_metadata_mode == "no_metadata":
        groups = [list(group) for _, group in groupby(turns, key=lambda t: t.role)]

    # --- Modes 2, 3, 4: Separate Turns ---
    else:
        # Skip messages that have no original text and no processable media.
        #: Keep rich turns, including previews and unavailable-content markers.
        groups = [
            [turn]
            for turn in turns
            if turn.message.text
            or turn.content.media_parts
            or _is_rich_without_plain_text(turn.message)
        ]

    for group in groups:
        final_content_parts = await _finalize_content_parts(
            [text for turn in group for text in turn.content.text_parts],
            [part for turn in group for part in turn.content.media_parts],
        )
        if not final_content_parts:
            continue
        only_text_p = (
            len(final_content_parts) == 1 and final_content_parts[0]["type"] == "text"
        )
        history.append(
            {
                "role": group[0].role,
                "content": (
                    final_content_parts[0]["text"]
                    if only_text_p
                    else final_content_parts
                ),
            }
        )

    return history, all_warnings


async def _get_initial_messages_for_reply_chain(
    event, *, topic_roots: Optional[TopicRootCache] = None
) -> List[Message]:
    async def fetch_message(msg_id):
        return await event.client.get_messages(event.chat_id, ids=msg_id)

    async def target_of(message):
        return await resolve_reply_target(
            message, fetch_message=fetch_message, topic_roots=topic_roots
        )

    messages = []
    try:
        target = await target_of(event.message)
        while target is not None:
            message = target.message
            if message is None:
                message = await fetch_message(target.msg_id)
            if not message:
                break
            messages.append(message)
            if len(messages) >= HISTORY_MESSAGE_LIMIT:
                break
            target = await target_of(message)
    except Exception:
        pass
    messages.reverse()
    return messages


def _is_separator_text(text: Optional[str]) -> bool:
    return bool(text) and text.strip() == CONTEXT_SEPARATOR


def _after_last_separator(messages: List[Message]) -> List[Message]:
    """MESSAGES after the last one whose text is only `CONTEXT_SEPARATOR`."""
    context_slice = []
    for msg in reversed(messages):
        if _is_separator_text(msg.text):
            break
        context_slice.append(msg)
    return list(reversed(context_slice))


def _topic_messages(messages: List[Message], *, topic_id: int) -> List[Message]:
    """The MESSAGES that are content of private topic TOPIC_ID.

    The history filed each message under a topic, but a loaded message's own
    header has the last word. Service messages, such as the topic's root, are
    not content. Separators are kept so Until Separator can cut at them.
    """
    return [
        message
        for message in messages
        if not isinstance(message, MessageService)
        and topics.private_message_topic_id(message) == topic_id
    ]


def _thread_messages(messages: List[Message], *, topic_id: int) -> List[Message]:
    """Topic content without separators, which do nothing in Topic Thread."""
    return [
        message
        for message in _topic_messages(messages, topic_id=topic_id)
        if not _is_separator_text(message.text)
    ]


def _without_twin_files(
    messages: List[Message], *, bot_id: Optional[int] = None
) -> List[Message]:
    """MESSAGES without the bot's twin files (docs/twin_files.md).

    `bot_id` defaults to `BOT_ID`, the account this plugin runs as.
    """
    if bot_id is None:
        bot_id = BOT_ID
    return [
        message
        for message in messages
        if not history_util.is_twin_file(message, self_id=bot_id)
    ]


async def build_conversation_history_for_export(
    event,
    context_mode: str,
    *,
    is_private: bool,
    include_system_prompt_p: bool = True,
) -> ConversationHistoryResult:
    """
    Wrapper for export mode with dummy credentials and export-optimized settings.
    No API key required - creates file references without downloading media.
    """
    # Use dummy credentials that won't require actual API calls
    dummy_api_key = "export_mode_dummy"
    dummy_model = "export_dummy_model"
    dummy_model_capabilities = {
        "vision": True,
        "audio_input": True,
        "video_input": True,
        "audio_output": True,
        "pdf_input": True,
        "image_generation": True,
    }

    # Use temporary directory for any processing that might be needed
    with tempfile.TemporaryDirectory() as temp_dir:
        return await build_conversation_history(
            event,
            context_mode=context_mode,
            temp_dir=Path(temp_dir),
            model_capabilities=dummy_model_capabilities,
            api_key=dummy_api_key,
            model_in_use=dummy_model,
            check_gemini_cached_files_p=False,  # Trust cache, avoid API calls
            is_private=is_private,
            export_mode=True,  # Skip media processing, create file references
            include_system_prompt_p=include_system_prompt_p,
        )


async def build_conversation_history(
    event,
    context_mode: str,
    temp_dir: Path,
    model_capabilities: Dict[str, bool],
    api_key: str,
    model_in_use: str,
    check_gemini_cached_files_p: bool = DEFAULT_CHECK_GEMINI_CACHED_FILES_P,
    *,
    is_private: bool,
    export_mode: bool = False,
    include_system_prompt_p: bool = True,
    gemini_provider: str = gemini_providers.AI_STUDIO,
) -> ConversationHistoryResult:
    """
    Orchestrates the construction of a conversation history based on the user's
    selected context mode, using the appropriate method for a bot or userbot.
    """
    messages_to_process = []
    chat_id = event.chat_id
    user_id = event.sender_id

    # Get effective LAST_N limit using the new helper function
    effective_last_n_limit = _get_effective_last_n_limit(chat_id, user_id)

    if IS_BOT:
        # --- Bot Logic (using history_util cache) ---
        message_ids = []
        if context_mode == "reply_chain":
            # For reply chains, we still need to fetch the messages directly.
            messages_to_process = await _get_initial_messages_for_reply_chain(event)
            messages_to_process.append(event.message)
            # No further processing needed for this case, jump to the end.
            expanded_messages = await bot_util.expand_and_sort_messages_with_groups(
                event, messages_to_process
            )
            await _refresh_message_reactions(event.client, chat_id, expanded_messages)
            lesson_p = await _has_lesson(expanded_messages)
            history, warnings = await _process_turns_to_history(
                event,
                expanded_messages,
                temp_dir,
                model_capabilities,
                api_key,
                model_in_use,
                check_gemini_cached_files_p=check_gemini_cached_files_p,
                is_private=is_private,
                export_mode=export_mode,
                include_system_prompt_p=include_system_prompt_p,
                gemini_provider=gemini_provider,
                lesson_p=lesson_p,
            )
            if include_system_prompt_p:
                append_runtime_context_to_latest_user_message(
                    history, get_runtime_context_text()
                )
            return ConversationHistoryResult(
                history=history, warnings=warnings, lesson_p=lesson_p
            )

        elif context_mode == "last_N":
            message_ids = await history_util.get_last_n_ids(
                chat_id, effective_last_n_limit
            )
        elif context_mode == "until_separator":
            message_ids = await history_util.get_all_ids(chat_id)
        elif context_mode in (THREAD_CONTEXT_MODE, TOPIC_UNTIL_SEPARATOR_MODE):
            thread_topic_id = _thread_topic_id(event)
            if thread_topic_id is None:
                raise ValueError("Topic context needs a message in a private topic")
            message_ids = await history_util.get_last_n_topic_ids(
                chat_id,
                thread_topic_id,
                n=_get_effective_thread_last_n_limit(user_id),
            )
        elif context_mode == "recent":
            now = datetime.now(timezone.utc)
            five_seconds_ago = now - timedelta(seconds=5)
            message_ids = await history_util.get_ids_since(chat_id, five_seconds_ago)
            # ic(message_ids)

        # Common logic for bot modes that use message_ids
        all_ids = sorted(list(set(message_ids + [event.id])))
        if all_ids:
            try:
                fetched_messages = [
                    m
                    for m in await event.client.get_messages(chat_id, ids=all_ids)
                    if m
                ]
                if context_mode == "until_separator":
                    messages_to_process = _after_last_separator(fetched_messages)
                elif context_mode == THREAD_CONTEXT_MODE:
                    messages_to_process = _thread_messages(
                        fetched_messages, topic_id=thread_topic_id
                    )
                elif context_mode == TOPIC_UNTIL_SEPARATOR_MODE:
                    messages_to_process = _after_last_separator(
                        _topic_messages(fetched_messages, topic_id=thread_topic_id)
                    )
                else:  # last_N and recent
                    messages_to_process = fetched_messages
            except Exception as e:
                print(f"LLM_Chat (Bot): Could not fetch from history cache: {e}")
                messages_to_process = [event.message]
        else:
            messages_to_process = [event.message]

    else:
        # --- Userbot Logic (using direct API calls + cache) ---
        if context_mode == "reply_chain":
            messages_to_process = await _get_initial_messages_for_reply_chain(event)
            messages_to_process.append(event.message)

        elif context_mode == "last_N":
            history_iter = event.client.iter_messages(
                chat_id, limit=effective_last_n_limit
            )
            messages_to_process = [msg async for msg in history_iter]
            messages_to_process.reverse()

        elif context_mode == "until_separator":
            cached_history = USERBOT_HISTORY_CACHE.get(chat_id)
            if not cached_history:
                full_history = [
                    msg
                    async for msg in event.client.iter_messages(
                        chat_id, limit=HISTORY_MESSAGE_LIMIT
                    )
                ]
                cached_history = list(reversed(full_history))
                USERBOT_HISTORY_CACHE[chat_id] = cached_history
            else:
                last_id = cached_history[-1].id
                if event.id > last_id:
                    new_messages = [
                        msg
                        async for msg in event.client.iter_messages(
                            chat_id, min_id=last_id
                        )
                    ]
                    cached_history.extend(list(reversed(new_messages)))
                    if len(cached_history) > HISTORY_MESSAGE_LIMIT:
                        cached_history = cached_history[-HISTORY_MESSAGE_LIMIT:]
                    USERBOT_HISTORY_CACHE[chat_id] = cached_history

            context_slice = []
            for msg in reversed(cached_history):
                context_slice.append(msg)
                if msg.text and msg.text.strip() == CONTEXT_SEPARATOR:
                    break
            messages_to_process = list(reversed(context_slice))
        elif context_mode == "recent":
            now = datetime.now(timezone.utc)
            five_seconds_ago = now - timedelta(seconds=5)
            messages_to_process = [
                msg
                async for msg in event.client.iter_messages(
                    event.chat_id, offset_date=now, reverse=True
                )
                if msg.date > five_seconds_ago
            ]

    # --- Universal Post-Processing ---

    # If include_reply_chain is enabled and we're not already in reply_chain mode,
    # merge the reply chain of the triggering message into the message set.
    if context_mode != "reply_chain":
        messages_to_process = _without_twin_files(messages_to_process)
        user_prefs = user_manager.get_prefs(user_id)
        chat_include_reply_chain = chat_manager.get_include_reply_chain(chat_id)
        effective_include_reply_chain = (
            chat_include_reply_chain
            if chat_include_reply_chain is not None
            else user_prefs.include_reply_chain
        )
        if effective_include_reply_chain:
            chain_messages = await _get_initial_messages_for_reply_chain(event)
            if chain_messages:
                #: The chain keeps its twins, as Reply Chain mode does, so a
                #: twin dropped from the window comes back when the chain
                #: reaches it.
                window_ids = {m.id for m in messages_to_process}
                new_chain = [m for m in chain_messages if m.id not in window_ids]
                messages_to_process = new_chain + messages_to_process

    expanded_messages = await bot_util.expand_and_sort_messages_with_groups(
        event, messages_to_process
    )
    if len(expanded_messages) > HISTORY_MESSAGE_LIMIT:
        expanded_messages = expanded_messages[-HISTORY_MESSAGE_LIMIT:]

    await _refresh_message_reactions(event.client, chat_id, expanded_messages)

    lesson_p = await _has_lesson(expanded_messages)
    history, warnings = await _process_turns_to_history(
        event,
        expanded_messages,
        temp_dir,
        model_capabilities,
        api_key,
        model_in_use,
        check_gemini_cached_files_p=check_gemini_cached_files_p,
        is_private=is_private,
        export_mode=export_mode,
        include_system_prompt_p=include_system_prompt_p,
        gemini_provider=gemini_provider,
        lesson_p=lesson_p,
    )
    if include_system_prompt_p:
        append_runtime_context_to_latest_user_message(
            history, get_runtime_context_text()
        )

    return ConversationHistoryResult(
        history=history, warnings=warnings, lesson_p=lesson_p
    )


# --- Bot/Userbot Initialization ---


async def observe_incoming_user_profile(event):
    """Remember live user identity and the first private contact with this bot."""
    if not IS_BOT or BOT_ID is None or getattr(event, "out", False):
        return
    user_id = getattr(event, "sender_id", None)
    if not isinstance(user_id, int) or user_id <= 0 or user_id == BOT_ID:
        return
    try:
        sender = await event.get_sender()
    except Exception:
        sender = None
    # Telegram users have first_name; bots, channels, and anonymous senders do not
    # qualify.  A failed private lookup can still record contact without replacing
    # a previously persisted identity.
    if sender is not None and (
        not hasattr(sender, "first_name") or getattr(sender, "bot", False)
    ):
        return
    contact_at = getattr(event, "date", None) if event.is_private else None
    if sender is None:
        if not event.is_private:
            return
        try:
            llm_db.record_user_profile(
                BOT_ID,
                user_id,
                None,
                None,
                None,
                private_contact_at=contact_at or datetime.now(timezone.utc),
                refresh_identity=False,
            )
        except Exception:
            pass
        return
    try:
        llm_db.record_user_profile(
            BOT_ID,
            user_id,
            getattr(sender, "first_name", None),
            getattr(sender, "last_name", None),
            getattr(sender, "username", None),
            private_contact_at=(
                (contact_at or datetime.now(timezone.utc)) if event.is_private else None
            ),
        )
    except Exception:
        pass


def register_handlers():
    """Dynamically registers all event handlers after initialization."""
    usernames = _bot_usernames()
    bot_username_suffix_re = rf"(?:@{username_util.username_pattern(usernames)})?"

    # Command Handlers
    borg.on(
        bot_util.UserMessage(
            #: A payload comes from deep links, such as the guest invite's.
            pattern=rf"(?i)^/start{bot_username_suffix_re}(?:\s+\S+)?\s*$",
            func=lambda e: e.is_private,
        )
    )(start_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/help{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(help_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/codexusers{bot_username_suffix_re}(?:\s+([\s\S]+))?\s*$"
        )
    )(codex_users_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/codexaccounts{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private and not e.out,
        )
    )(codex_accounts_handler)
    #: Not private-only: a stand-in armed in a group has to be cancellable there.
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/codexstatus{bot_username_suffix_re}\s*$"
        )
    )(codex_status_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/helpmagics{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(help_magics_handler)
    borg.on(bot_util.UserMessage(pattern=rf"(?i)^/rotatekeys{bot_username_suffix_re}\s*$"))(rotate_keys_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/status{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(status_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/stop{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(stop_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/log{bot_username_suffix_re}(?:\s+(\d+))?\s*$",
            func=lambda e: e.is_private,
        )
    )(log_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=llm_db.gemini_api_key_command_pattern(usernames),
            func=lambda e: e.is_private,
        )
    )(set_key_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/setopenrouterkey{bot_username_suffix_re}{LINE_ARGUMENT}\s*$",
            func=lambda e: e.is_private,
        )
    )(set_openrouter_key_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/setopenaikey{bot_username_suffix_re}{LINE_ARGUMENT}\s*$",
            func=lambda e: e.is_private,
        )
    )(set_openai_key_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/setdeepseekkey{bot_username_suffix_re}{LINE_ARGUMENT}\s*$",
            func=lambda e: e.is_private,
        )
    )(set_deepseek_key_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/setmistralkey{bot_username_suffix_re}{LINE_ARGUMENT}\s*$",
            func=lambda e: e.is_private,
        )
    )(set_mistral_key_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/setvertexkey{bot_username_suffix_re}{LINE_ARGUMENT}\s*$",
            func=lambda e: e.is_private,
        )
    )(set_vertex_key_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/geminiprovider{bot_username_suffix_re}(?:\s+(\S+))?\s*$",
            func=lambda e: e.is_private,
        )
    )(gemini_provider_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/antigravity_(usage|logout){bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private and not e.out,
        )
    )(antigravity_account_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/openaiprovider{bot_username_suffix_re}(?:\s+(\S+))?\s*$",
            func=lambda e: e.is_private,
        )
    )(openai_provider_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/chatgpt_quickstart(_fa)?{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(chatgpt_quickstart_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/chatgpt_preview_login(_fa)?{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private and not e.out,
        )
    )(chatgpt_login_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/(?:chatgpt|codex)_login(_fa)?{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private and not e.out,
        )
    )(codex_device_login_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/chatgpt_logout{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private and not e.out,
        )
    )(chatgpt_logout_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/keys{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(keys_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/keys{bot_username_suffix_re}\s+(\d+)\s*$",
        )
    )(admin_keys_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/sharekey{bot_username_suffix_re}(?:\s+(\S+))?(?:\s+(\S+))?\s*$",
            func=lambda e: e.is_private,
        )
    )(share_key_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/setmodel{bot_username_suffix_re}{LINE_ARGUMENT}\s*$",
            func=lambda e: e.is_private,
        )
    )(set_model_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/settitlemodel{bot_username_suffix_re}{LINE_ARGUMENT}\s*$",
            func=lambda e: e.is_private,
        )
    )(set_title_model_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/setsystemprompt{bot_username_suffix_re}(?:\s+([\s\S]+))?\s*$",
            func=lambda e: e.is_private,
        )
    )(set_system_prompt_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/setsystemprompthere{bot_username_suffix_re}(?:\s+([\s\S]+))?\s*$"
        )
    )(set_system_prompt_here_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/resetsystemprompthere{bot_username_suffix_re}\s*$"
        )
    )(reset_system_prompt_here_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/getsystemprompthere{bot_username_suffix_re}\s*$"
        )
    )(get_system_prompt_here_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/setmodelhere{bot_username_suffix_re}{LINE_ARGUMENT}$"
        )
    )(set_model_here_handler)
    borg.on(
        bot_util.UserMessage(pattern=rf"(?i)^/getmodelhere{bot_username_suffix_re}\s*$")
    )(get_model_here_handler)
    borg.on(
        bot_util.UserMessage(pattern=rf"(?i)^/contextmodehere{bot_username_suffix_re}\s*$")
    )(context_mode_here_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/getcontextmodehere{bot_username_suffix_re}\s*$"
        )
    )(get_context_mode_here_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/setlastn{bot_username_suffix_re}{LINE_ARGUMENT}$",
            func=lambda e: e.is_private,
        )
    )(set_last_n_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/getlastn{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(get_last_n_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/setlastnhere{bot_username_suffix_re}{LINE_ARGUMENT}$"
        )
    )(set_last_n_here_handler)
    borg.on(
        bot_util.UserMessage(pattern=rf"(?i)^/getlastnhere{bot_username_suffix_re}\s*$")
    )(get_last_n_here_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/setthreadlastn{bot_username_suffix_re}{LINE_ARGUMENT}$",
            func=lambda e: e.is_private,
        )
    )(set_thread_last_n_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/getthreadlastn{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(get_thread_last_n_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/contextmode{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(context_mode_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/groupcontextmode{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(group_context_mode_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/metadatamode{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(metadata_mode_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/groupmetadatamode{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(group_metadata_mode_handler)
    borg.on(bot_util.UserMessage(pattern=rf"(?i)^/sep{bot_username_suffix_re}\s*$"))(
        sep_handler
    )
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/groupactivationmode{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(group_activation_mode_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/setthink{bot_username_suffix_re}{LINE_ARGUMENT}$",
            func=lambda e: e.is_private,
        )
    )(set_think_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/setthinkhere{bot_username_suffix_re}{LINE_ARGUMENT}$"
        )
    )(set_think_here_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/tools{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(tools_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/(enable|disable)(?P<tool_name>\w+){bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(toggle_tool_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/json{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(json_mode_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/stream{bot_username_suffix_re}{line_argument('args')}\s*$",
            func=lambda e: e.is_private,
        )
    )(stream_handler)
    if IS_BOT:
        stream_driver.register_draft_stop(borg, module=__name__)
    borg.on(bot_util.UserMessage(pattern=rf"(?i)^/tts{bot_username_suffix_re}\s*$"))(
        tts_handler
    )
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/geminivoice{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(gemini_voice_handler)
    borg.on(
        bot_util.UserMessage(pattern=rf"(?i)^/geminivoicehere{bot_username_suffix_re}\s*$")
    )(gemini_voice_here_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/live{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(live_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/livemodel{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(livemodel_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/testlive{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(testlive_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^/asfile{bot_username_suffix_re}\s*$",
            func=lambda e: e.is_private,
        )
    )(as_file_handler)
    borg.on(
        bot_util.UserMessage(
            pattern=rf"(?i)^\.\.\s*$",
            func=lambda e: e.is_private,
        )
    )(as_file_handler)

    # Func-based Handlers
    #: API key flows stay chat-wide, unlike `pending_input_flow`.
    #: `llm_db.request_api_key_message` sends its prompt without a reply
    #: target, so the prompt lands in "All", outside every topic, and in
    #: threaded mode an answer typed under it opens a new topic. There is no
    #: topic to bind the flow to. A stray message such as "Hi" fails the
    #: service's key format, so it is refused, never stored as a key.
    borg.on(
        bot_util.UserMessage(
            func=lambda e: _is_pending_input_message(
                e, awaiting=llm_db.is_awaiting_key(e.sender_id)
            )
        )
    )(key_submission_handler)
    borg.on(bot_util.UserMessage(func=_answers_pending_input_flow))(generic_input_handler)
    borg.on(bot_util.UserMessage(func=is_valid_chat_message))(chat_handler)

    # Other Event Handlers
    borg.on(events.CallbackQuery())(callback_handler)

    borg.on(bot_util.UserMessage(func=_is_chatgpt_login_callback))(chatgpt_login_callback_handler)
    antigravity_login.register(borg)

    # ReverseList dispatches the most recently registered handler first.  Keep
    # these last so contact observation runs first, then consumes only matching
    # add-user input before ordinary commands and pending-input handlers.
    borg.on(CodexUserRequestedPeer())(codex_user_requested_peer_handler)
    borg.on(bot_util.UserMessage())(codex_user_add_input_handler)
    borg.on(bot_util.UserMessage())(observe_incoming_user_profile)

    print("LLM_Chat: All event handlers registered.")


async def initialize_llm_chat():
    """Initializes the plugin based on whether it's a bot or userbot."""
    global BOT_ID, BOT_USERNAME, IS_BOT
    if IS_BOT is None:
        IS_BOT = await borg.is_bot()

    if BOT_USERNAME is None:
        me = await borg.get_me()

        BOT_ID = me.id

        usernames = username_util.active_usernames(me)
        if usernames:
            BOT_USERNAME = f"@{usernames[0]}"
        else:
            if not IS_BOT:
                print(
                    "LLM_Chat (Userbot): No username found. Group mention features will be unavailable."
                )

    # Load smart context states from Redis on startup (both bot and userbot)
    await load_smart_context_states()

    await codex_aliases.load()
    _refresh_model_names()
    _restart_background_task(
        CODEX_ALIASES_REFRESH_ATTRIBUTE,
        codex_aliases.refresh_forever(
            notify=borg.send_log_alert, on_change=_refresh_model_names
        ),
    )

    # Populate callback hash map for persistent button handling
    bot_util.populate_callback_hash_map(
        MODEL_CHOICES, ADMIN_MODEL_CHOICES, CODEX_MODEL_CHOICES, tts_util.TTS_MODELS
    )

    register_handlers()
    register_guest_handlers()

    #: Registering the history event handlers last, as uniborg monkey patches `._event_builders` to be a ReverseList.
    #: [[zf:~\[borg\]/uniborg/uniborg.py::self._event_builders = hacks.ReverseList()]]
    if IS_BOT:
        await history_util.initialize_history_handler()
        print("LLM_Chat: Running as a BOT. History utility initialized.")
    else:
        print(
            "LLM_Chat: Running as a USERBOT. History utility and bot commands skipped."
        )

    # Notify log chat that the plugin initialized successfully
    try:
        chat = getattr(borg, "log_chat", None)
        if chat:
            mode = "BOT" if IS_BOT else "USERBOT"
            await borg.send_message(
                chat,
                f"{BOT_META_INFO_PREFIX}LLM_Chat initialized successfully. Running as {mode}.",
            )
    except Exception:
        # Silently ignore logging errors to avoid breaking startup
        pass

    if IS_BOT:
        #: This doesn't really matter, so we put it after the successful initialization message.
        await bot_util.register_bot_commands(borg, BOT_COMMANDS)


# --- Telethon Event Handlers ---


async def start_handler(event):
    """Handles the /start command to onboard new users."""
    user_id = event.sender_id
    # Cancel any pending input flows
    if llm_db.is_awaiting_key(user_id):
        llm_db.cancel_key_flow(user_id)
    cancel_input_flow(user_id)

    # Check for the key of the user's Gemini provider specifically
    provider = user_manager.get_gemini_provider(user_id)
    if provider == gemini_providers.ANTIGRAVITY:
        await send_info_message(
            event,
            "Google Antigravity is your Gemini provider. Use /geminiProvider to view it.",
            parse_mode=None,
        )
        return
    credentials = _credential_chain(user_id, provider)
    if credentials:
        first, label = credentials[0], gemini_providers.LABELS[provider]
        if first.kind == key_sharing.OWN:
            state = f"Your {label} API key is configured."
        else:
            state = (
                f"Your {label} requests use {_credential_label(first)}, and run "
                "on that account. /keys turns it off."
            )
        await event.reply(
            f"{BOT_META_INFO_PREFIX}Welcome back! {state} You can start chatting with me.\n\n"
            "Use /help to see all available commands."
        )
    else:
        # If no key, start the process for it.
        await llm_db.request_api_key_message(event, provider)


async def help_handler(event):
    """Provides detailed help information about features and usage."""
    if llm_db.is_awaiting_key(event.sender_id):
        llm_db.cancel_key_flow(event.sender_id)
        await send_info_message(event, "API key setup cancelled.")
    cancel_input_flow(event.sender_id)
    prefs = user_manager.get_prefs(event.sender_id)
    config = llm_chat_config.load_config()
    has_codex_access = await llm_chat_config.can_use_codex(event, config)
    has_codex_imagegen_access = await llm_chat_config.can_use_codex_imagegen(
        event, config
    )
    admin_help = (
        "\n- /codexUsers: Manage configured users' Codex/image access and personal defaults."
        "\n- /Codex_Login: Your ChatGPT accounts and, for admins, the shared Codex "
        "pool: add, reorder or remove accounts (/codexAccounts opens the same panel)."
        if await util.isAdmin(event)
        else ""
    )

    # Dynamically build the group trigger instructions based on user settings
    activation_instructions = []
    usernames = _bot_usernames()
    preferred_mention = f"@{usernames[0]}" if usernames else None
    if preferred_mention:
        activation_instructions.append(
            f"mention `{preferred_mention}` or any of my active usernames"
        )
    if prefs.group_activation_mode == "mention_and_reply":
        activation_instructions.append("**reply** to one of my messages")

    if not activation_instructions:
        activation_instructions.append(
            "ask the bot developer to set a username for this bot and then start your message with `@bot_username`"
        )

    group_trigger_text = " or ".join(activation_instructions)
    guest_help_text = (
        "\n**▶️ In Chats I Am Not In**\n"
        f"Mention me (`{preferred_mention}`, or any active alias) in any chat, even one I am not a member of, "
        "and I answer right there with your settings and API key. Mention me in a "
        "reply to make me read that message too. Everyone in the chat sees my answer.\n"
        if preferred_mention
        else ""
    )

    sol = codex_aliases.resolution_for(OPENAI_CODEX_SOL).display_name
    astra = codex_aliases.resolution_for(OPENAI_CODEX_ASTRA).display_name
    codex_shortcuts_text = (
        f"- `.c` / `.چ` / `.cm` / `.چم` → the newest GPT Sol, now {sol} (medium), "
        "on your /openaiProvider\n"
        "- `.cl` / `.چل` / `.ch` / `.چه` / `.cx` / `.چخ` / "
        f"`.cxx` / `.چخخ` → {sol} "
        "(low / high / extra high / max)\n"
        f"- `.as` / `.اس` / `.asm` / `.اسم` → the newest GPT Astra, now {astra} (medium)\n"
        "- `.asl` / `.اسل` / `.ash` / `.اسه` / `.asx` / `.اسخ` / "
        f"`.asxx` / `.اسخخ` → {astra} "
        "(low / high / extra high / max)"
    )
    if has_codex_access:
        codex_shortcuts_text += "\n- `.cr` / `.چر` → Codex Luna Reserve (medium)"
    if has_codex_imagegen_access:
        codex_shortcuts_text += (
            "\n- `.i` → enable Codex image generation for this message; combine "
            "with Codex and reasoning shortcuts in any order"
        )
    if has_codex_access:
        codex_shortcuts_text += (
            "\n\n**When Codex Hits Its Usage Limit**\n"
            "The Codex account is shared. When its allowance runs out I show "
            "you what is left and offer, never taking either on my own: one "
            "tap to answer that message from the Luna Reserve, which is "
            "metered separately; or a temporary stand-in until the reset -- "
            "the Reserve itself, or another provider. A stand-in is yours "
            "alone, applies only to your saved default, expires by itself and "
            "never rewrites your settings. Codex shortcuts always stay on "
            "Codex, so they keep reporting the limit. See /codexStatus."
        )

    help_text = f"""
**Hello! I am a Telegram chat bot powered by third-party AI providers.** It's like ChatGPT but in Telegram!

To get started, you'll need an API key. Send me /setgeminikey for Gemini models, /setopenaikey for GPT models on OpenAI, /setopenrouterkey for OpenRouter, /setdeepseekkey for DeepSeek models, or /setmistralkey for Mistral models.

**How to Chat with Me**

**▶️ In Private Chats**
To continue a conversation, simply **reply** to my last message. I will remember our previous messages in that chain. To start a new, separate conversation, just send a message without replying to anything.
With topics (threaded mode), each topic is its own conversation: inside a topic I read its earlier messages by default; /contextModeHere in a topic switches it to Reply Chain or Until Separator.

**▶️ In Group Chats**
To talk to me in a group, {group_trigger_text}. Conversation history works the same way (e.g., reply to my last message in the group to continue a thread).
{guest_help_text}
**▶️ Understanding Conversation Context**
I remember our conversations based on your chosen settings. You can configure these separately for private and group chats.

- **Context Mode:** This controls *which* messages are included.
  - `Reply Chain (Default)`: Only messages in the current reply thread.
  - `Until Separator`: Messages after the last message containing only `{CONTEXT_SEPARATOR}`.
  - `Last N Messages`: The most recent messages in the chat. The default limit is `{LAST_N_MESSAGES_LIMIT}`, and `/contextMode`, `/groupContextMode`, and `/contextModeHere` outside topics include quick buttons for `{", ".join(map(str, LAST_N_QUICK_PICK_LIMITS))}`.
  - `{THREAD_CONTEXT_MODE_NAME}`: The default inside a private topic: its own messages, up to the topic limit (default `{THREAD_LAST_N_MESSAGES_LIMIT}`, /setThreadLastN). Inside a topic, /contextModeHere picks it, `Reply Chain` (explicit replies only) or `Until Separator` (the topic's messages after its last `{CONTEXT_SEPARATOR}`), for this topic or every topic of the chat. The separator cuts context only in Until Separator mode.

- **Metadata Mode:** This controls *how* messages are formatted for the AI.
  - `No Metadata`: Merges consecutive messages and adds no extra info.
  - `Separate Turns`: Each message is a new turn, but no extra info.
  - `Only Forwarded`: Adds sender/time details only to forwarded messages.
  - `Full Metadata`: Adds sender/time details to every message (in groups).

You can attach **images, audio, video, and text files**. Sending multiple files as an **album** is also supported, and I will see all items in the album.

**Available Commands:**
- /start: Onboard and set up your API key.
- /help: Shows this detailed help message.
- /status: Shows a summary of your current settings.
- /stop: Stop all in-progress chat requests.
- /log: Get your last {LOG_COUNT_LIMIT} conversation logs as files.
- /asfile or ..: Export conversation history as markdown file.
- /setgeminikey: Sets or updates your Gemini API key.
- /setVertexKey: Sets or updates your Vertex AI (Express mode) API key.
- /setOpenAIKey: Sets or updates your OpenAI API key.
- /geminiProvider: Choose where Gemini models run. Current: `{gemini_providers.CHAT_LABELS[user_manager.get_gemini_provider(event.sender_id)]}`.
- /keys: The order in which your API keys are tried, keys others share with you, and the keys you share.
- /shareKey: Let someone use one of your API keys without seeing it, e.g. `/shareKey openai @username`.
- /openaiProvider: Run GPT models on your OpenAI key, Codex, OpenRouter, or automatically on one then the other. Current: `{openai_providers.LABELS[user_manager.get_openai_provider(event.sender_id)]}`.
- /setModel: Change the AI model. Current: `{prefs.model}`.
- /setTitleModel: The model that writes file titles and summaries, and names new topics with a matching topic icon. Its panel also chooses the initial name: New Chat or Question text. Current model: `{prefs.title_model}`.
- /codexStatus: Codex usage limits and the temporary stand-in model.
- /setSystemPrompt: Change my core instructions or reset to default.
- /setModelHere: Set this topic's model inside a private topic, or the whole-chat default outside topics. Model and Effort buttons have separate checkmarks.
- /getModelHere: View the effective model, its source and the saved topic/chat/personal defaults.
- /setSystemPromptHere: Set this topic's prompt inside a private topic, or the whole-chat default outside topics.
- /setLastN: Set your default 'Last N' message limit (global default: `{LAST_N_MESSAGES_LIMIT}`).
- /getLastN: View your default 'Last N' message limit.
- /setLastNHere: Set the whole-chat 'Last N' limit outside private topics (overrides personal/default).
- /getLastNHere: View that outside-topic limit. Topic Thread and Until Separator use /getThreadLastN instead.
- /setThreadLastN: Set how many messages of a private topic I read (default: `{THREAD_LAST_N_MESSAGES_LIMIT}`).
- /getThreadLastN: View your private-topic message limit.
- /contextMode: Change how **private** chat history is gathered.
- /contextModeHere: Set context mode for this chat, or this topic.
- /getContextModeHere: View the effective context mode and its source here.
- /groupContextMode: Change how **group** chat history is gathered.
- /metadataMode: Change how **private** chat metadata is handled.
- /groupMetadataMode: Change how **group** chat metadata is handled.
- /groupActivationMode: Change how I am triggered in groups.
- /setthink: Adjust the current model's reasoning effort (per model, personal).
- /setThinkHere: Same, but for this chat only. Overrides your personal setting.

**In private topics**, /setModelHere, /setThinkHere, /setSystemPromptHere and /contextModeHere set this topic's model, effort, prompt and context mode. Their menus have an **Apply to** row to set the whole chat instead (for context mode, the default for every topic of the chat). Topic overrides take precedence over whole-chat defaults. /getModelHere shows the effective model and reasoning effort with each setting's source, then lists every saved model and per-model effort in separate personal, whole-chat and topic blocks, hiding unset values; /getContextModeHere shows the topic's effective mode and its source.
- /tools: Enable/disable tools like Google Search and Code Execution.
- /json: Toggle JSON-only output mode for structured data needs.
- /stream: Stream answers as live drafts or as edits, for private chats and for groups.
{admin_help}

**Quick Model Selection Shortcuts**
Start your messages with these shortcuts to use specific models:
{codex_shortcuts_text}
- `.f` → Gemini Helium (works with a free API key)
- `.fl` → Gemini Flash Lite (Latest): Ultra-fast, efficient responses
- `.g` → Gemini 4 Neon (needs a paid API key)
- `.d` → DeepSeek Flash (Latest)

**Quick Reasoning Effort Shortcuts**
Set the effort for one message, without changing the model. Combine with a
model shortcut in either order, e.g. `.f .th your question`.
- `.tn` / `.tl` / `.tm` → none / low / medium
- `.th` / `.tx` / `.txx` → high / extra high / max

Levels a model does not support are ignored. Use /setThink or /setThinkHere to
make a level stick.
"""
    #: Longer than one message allows; each part keeps the prefix that keeps
    #: it out of conversation history.
    await util.reply_in_chunks(
        event, help_text, prefix=BOT_META_INFO_PREFIX, parse_mode="md"
    )


async def rotate_keys_handler(event):
    """Toggle Gemini API key rotation (admin-only, undocumented)."""
    user_id = event.sender_id
    if not llm_db.user_gemini_rotate_keys_p(
        user_id,
        rotate_keys_p=GEMINI_CHAT_ROTATE_KEYS_P,
        require_enabled_p=False,
        require_global_p=False,
        scope="chat",
    ):
        await event.reply(ADMIN_ONLY_COMMAND_IGNORED)
        return
    enabled = llm_db.toggle_gemini_rotate_keys_enabled(user_id=user_id, scope="chat")
    state = "enabled" if enabled else "disabled"
    await send_info_message(event, f"Gemini key rotation {state}.")


async def help_magics_handler(event):
    """Shows all available magic prompt shortcuts from the registry."""
    # Separate basic shortcuts from versioned ones
    basic_shortcuts = []
    versioned_shortcuts = []

    for entry in PROMPT_REGISTRY:
        shortcut = entry["shortcut"]
        description = entry["description"]
        versions = entry["versions"]

        res = f"`{shortcut}`"
        if description:
            res += f" - {description}"

        if versions:
            versions = [f"`{v}`" for v in versions]

            # Format versions nicely
            version_str = (
                ", ".join(versions)
                if len(versions) <= 6
                else f"{len(versions)} versions"
            )
            default_version = entry["default_version"].path_infix
            res = f"{res} (default: `{default_version}`, versions: {version_str})"
            versioned_shortcuts.append(res)
        else:
            basic_shortcuts.append(res)

    # Build the response text
    help_text = "**✨ Available Magic Prompt Shortcuts**\n\n"

    if basic_shortcuts:
        help_text += "**Basic Shortcuts:**\n"
        for shortcut_line in sorted(basic_shortcuts):
            help_text += f"• {shortcut_line}\n"
        help_text += "\n"

    if versioned_shortcuts:
        help_text += "**Advanced Shortcuts (with versions):**\n"
        for shortcut_line in sorted(versioned_shortcuts):
            help_text += f"• {shortcut_line}\n"
        help_text += "\n"

    help_text += "**How to use:**\nStart your message with any of these shortcuts to activate the corresponding prompt template.\n\n"
    help_text += "**Examples:**\n"
    help_text += "• `.ocr` + image → Clean OCR text extraction\n"
    help_text += "• `.suma` + audio → Comprehensive summarization\n"
    help_text += "• `.teach` + topic → Socratic learning session\n"
    help_text += "• `.res` + question → Deep research analysis\n"
    help_text += "• `.de` + a sentence, a question or nothing → German lesson\n"

    await util.reply_in_chunks(
        event, help_text, prefix=BOT_META_INFO_PREFIX, parse_mode="md"
    )


async def stop_handler(event):
    """Stop all in-progress chat requests for the user."""
    user_id = event.sender_id

    # Cancel any pending input flows first
    if llm_db.is_awaiting_key(user_id):
        llm_db.cancel_key_flow(user_id)
    cancel_input_flow(user_id)

    # Cancel live mode if active
    chat_id = event.chat_id
    if gemini_live_util.live_session_manager.is_live_mode_active(chat_id):
        session = gemini_live_util.live_session_manager.get_session(chat_id)
        if session and hasattr(session, "_response_task") and session._response_task:
            session._response_task.cancel()
        gemini_live_util.live_session_manager.end_session(chat_id)

    # Cancel all active LLM tasks
    cancelled_count = cancel_all_llm_tasks(user_id)

    if cancelled_count > 0:
        await event.reply(
            f"{BOT_META_INFO_PREFIX}✅ Stopped {cancelled_count} active chat request(s)."
        )
    else:
        await send_info_message(event, "No active chat requests to stop.")


async def status_handler(event):
    """Displays a summary of the user's current settings."""
    user_id = event.sender_id
    chat_id = event.chat_id

    config = llm_chat_config.load_config()
    prefs = user_manager.get_prefs(user_id)
    chat_prefs = chat_manager.get_prefs(chat_id)
    chat_prompt = chat_prefs.system_prompt

    enabled_tools_str = (
        ", ".join(prefs.enabled_tools) if prefs.enabled_tools else "None"
    )

    # Determine status of the user-specific system prompt
    user_system_prompt_status = "Default"
    if prefs.system_prompt is not None:
        user_system_prompt_status = "Custom"

    # Determine status of the chat-specific system prompt
    chat_system_prompt_status = "Not set"
    if chat_prompt:
        chat_system_prompt_status = "Custom (Overrides your personal prompt)"

    # Determine model status - check for chat-specific model
    visible_user_model = prefs.model
    if not await _can_user_access_model(event, visible_user_model, config=config):
        visible_user_model = DEFAULT_MODEL
    model_status = f"`{visible_user_model}`"
    chat_model = chat_manager.get_model(chat_id)
    if chat_model and not await _can_user_access_model(
        event, chat_model, config=config
    ):
        chat_model = None
    topic_id = _thread_topic_id(event)
    topic_model = _topic_setting(chat_id, topic_id, topic_manager.get_model)
    if topic_model and not await _can_user_access_model(
        event, topic_model, config=config
    ):
        topic_model = None
    if topic_model:
        model_status += f" (overridden in this topic)"
    elif chat_model:
        model_status += f" (overridden in this chat)"

    # 'Last N' limit status
    last_n_status = _get_last_n_limit_status(chat_id, user_id)
    user_last_n_limit = (
        f"`{last_n_status['user_limit']}`"
        if last_n_status["user_limit"] is not None
        else f"Default (`{LAST_N_MESSAGES_LIMIT}`)"
    )
    effective_last_n_limit = last_n_status["effective_limit"]
    chat_last_n_limit = last_n_status["chat_limit"]
    chat_last_n_status = (
        f"`{chat_last_n_limit}`" if chat_last_n_limit is not None else "Not set"
    )
    effective_last_n_status = f"`{effective_last_n_limit}` ({last_n_status['source']})"

    # Get context mode names and handle smart/last_N modes
    context_mode_name = CONTEXT_MODE_NAMES.get(
        prefs.context_mode, prefs.context_mode.replace("_", " ").title()
    )
    if prefs.context_mode == "last_N":
        context_mode_name += f" (Limit: {effective_last_n_limit})"

    smart_mode_status_str = ""
    if prefs.context_mode == "smart":
        current_smart_state = get_smart_context_mode(user_id)
        smart_state_name_base = CONTEXT_MODE_NAMES.get(
            current_smart_state, current_smart_state
        )
        smart_state_name = smart_state_name_base
        if current_smart_state == "last_N":
            smart_state_name = (
                f"{smart_state_name_base} (Limit: {effective_last_n_limit})"
            )
        smart_mode_status_str = f" (State: `{smart_state_name}`)"

    #: Only rendered inside a private topic, so the block is unchanged
    #: everywhere else.
    thread_status_line = ""
    if topic_id is not None:
        choice = _get_effective_topic_context_mode(chat_id, topic_id=topic_id)
        thread_status_line = (
            "• **In This Topic:** "
            f"`{_topic_context_mode_display_name(choice.mode, limit=_get_effective_thread_last_n_limit(user_id))}`, "
            f"from {TOPIC_CONTEXT_SOURCE_NAMES[choice.source]} "
            "(/contextModeHere; limit: /setThreadLastN)\n"
        )

    group_context_mode_name = CONTEXT_MODE_NAMES.get(
        prefs.group_context_mode, prefs.group_context_mode.replace("_", " ").title()
    )
    if prefs.group_context_mode == "last_N":
        group_context_mode_name += f" (Limit: {effective_last_n_limit})"

    group_smart_mode_status_str = ""
    if prefs.group_context_mode == "smart":
        current_smart_state = get_smart_context_mode(user_id)
        smart_state_name_base = CONTEXT_MODE_NAMES.get(
            current_smart_state, current_smart_state
        )
        smart_state_name = smart_state_name_base
        if current_smart_state == "last_N":
            group_smart_mode_status_str = (
                f" (State: `{smart_state_name}`, Limit: `{effective_last_n_limit}`)"
            )

    metadata_mode_name = METADATA_MODES.get(
        prefs.metadata_mode, prefs.metadata_mode.replace("_", " ").title()
    )
    group_metadata_mode_name = METADATA_MODES.get(
        prefs.group_metadata_mode,
        prefs.group_metadata_mode.replace("_", " ").title(),
    )
    group_activation_mode_name = GROUP_ACTIVATION_MODES.get(
        prefs.group_activation_mode,
        prefs.group_activation_mode.replace("_", " ").title(),
    )
    #: Only rendered while a stand-in is armed, so the block does not grow for
    #: everyone else.
    quota_fallback = user_manager.get_codex_quota_fallback(user_id)
    codex_quota_line = ""
    if quota_fallback is not None:
        codex_quota_line = (
            "• **Codex Stand-in:** "
            f"{_md_code(_model_display_name(quota_fallback.model))} until "
            f"{_md_code(_format_local(quota_fallback.until))} "
            f"({_format_relative(quota_fallback.until)})\n"
        )
    effective_model, _ = _get_effective_model_and_service(
        chat_id, user_id, topic_id=topic_id
    )
    reasoning = _get_effective_reasoning(
        chat_id, user_id, model=effective_model, topic_id=topic_id
    )
    if reasoning.level:
        thinking_status = (
            f"`{_reasoning_level_display(reasoning.level)}` "
            f"(from {REASONING_SOURCE_NAMES[reasoning.source]})"
        )
    else:
        thinking_status = "`Not supported by this model`"

    chat_reasoning = chat_manager.get_thinking(chat_id, model=effective_model)
    chat_reasoning_status = (
        f"`{_reasoning_level_display(chat_reasoning)}`"
        if chat_reasoning
        else "`Not set`"
    )
    #: Only rendered inside a private topic, and every line says so, so the
    #: block is unchanged everywhere else.
    topic_settings_lines = ""
    if topic_id is not None:
        topic_reasoning = _topic_setting(
            chat_id,
            topic_id,
            lambda key: topic_manager.get_thinking(key, model=effective_model),
        )
        topic_prompt = _topic_setting(
            chat_id, topic_id, topic_manager.get_system_prompt
        )
        topic_settings_lines = (
            f"• **Model In This Topic:** `{topic_model or 'Not set'}`\n"
            "• **System Prompt In This Topic:** "
            f"`{'Custom (Overrides the chat and personal prompts)' if topic_prompt else 'Not set'}`\n"
            "• **Reasoning Effort In This Topic:** "
            + (
                f"`{_reasoning_level_display(topic_reasoning)}`\n"
                if topic_reasoning
                else "`Not set`\n"
            )
        )

    # TTS Settings
    tts_model_display = tts_util.TTS_MODELS.get(chat_prefs.tts_model, "Unknown")
    if chat_prefs.tts_voice_override:
        effective_voice_display = f"`{chat_prefs.tts_voice_override}` (this chat)"
    else:
        effective_voice_display = f"`{prefs.tts_global_voice}` (global default)"

    lesson_notes_line = ""
    if lesson_notes.wanted_p(user_id):
        lesson_notes_line = (
            "• **Lesson Notes:** `On`: words you ask about and mistakes you make "
            f"in `.de` lessons are kept on the bot's server in "
            f"`{lesson_notes.directory()}`\n"
        )

    status_message = (
        f"**Your Personal Bot Settings**\n\n"
        f"• **Model:** {model_status}\n"
        f"• **Gemini Provider:** `{gemini_providers.CHAT_LABELS[user_manager.get_gemini_provider(user_id)]}`\n"
        f"• **Title Model:** `{prefs.title_model}`\n"
        f"• **Initial Topic Name:** `{topic_titles.INITIAL_NAME_STYLES[user_manager.get_topic_initial_name(user_id)]}`\n"
        f"{codex_quota_line}"
        f"• **Reasoning Effort ({_model_display_name(effective_model)}):** {thinking_status}\n"
        f"• **Enabled Tools:** `{enabled_tools_str}`\n"
        f"• **JSON Mode:** `{'Enabled' if prefs.json_mode else 'Disabled'}`\n"
        f"• **Streaming:** private chats `{stream_driver.stream_mode(prefs, scope=STREAM_SCOPE_PRIVATE).value}`, "
        f"groups `{stream_driver.stream_mode(prefs, scope=STREAM_SCOPE_GROUPS).value}`\n"
        f"• **Personal System Prompt:** `{user_system_prompt_status}`\n"
        f"• **Personal 'Last N' Limit:** {user_last_n_limit}\n"
        f"{lesson_notes_line}\n"
        f"**This Chat's Settings**\n"
        f"• **Chat Model:** `{chat_model or 'Not set'}`\n"
        f"• **Chat System Prompt:** `{chat_system_prompt_status}`\n"
        f"• **Chat Reasoning Effort:** {chat_reasoning_status}\n"
        f"{topic_settings_lines}"
        f"• **Chat 'Last N' Limit:** {chat_last_n_status}\n"
        f"• **Effective 'Last N' Limit:** {effective_last_n_status}\n\n"
        f"**TTS Settings (This Chat)**\n"
        f"• **TTS Model:** `{tts_model_display}`\n"
        f"• **Voice:** {effective_voice_display}\n\n"
        f"**Private Chat Context**\n"
        f"• **Context Mode:** `{context_mode_name}`{smart_mode_status_str}\n"
        f"{thread_status_line}"
        f"• **Metadata Mode:** `{metadata_mode_name}`\n\n"
        f"**Group Chat Context**\n"
        f"• **Context Mode:** `{group_context_mode_name}`{group_smart_mode_status_str}\n"
        f"• **Metadata Mode:** `{group_metadata_mode_name}`\n"
        f"• **Activation:** `{group_activation_mode_name}`\n"
    )
    await send_info_message(event, status_message, parse_mode="md")


async def log_handler(event):
    """Sends the last few conversation logs to the user."""
    user_id = event.sender_id
    user_log_dir = LOG_DIR / str(user_id)

    # Check if a number parameter was provided
    match = event.pattern_match
    custom_count = None
    if match and match.group(1):
        # Admin check required for custom count
        if await util.isAdmin(event):
            custom_count = int(match.group(1))
            if custom_count >= 20:
                custom_count = 20
                event.reply(
                    f"{BOT_META_INFO_PREFIX}Custom log count limited to 20 even for admins for privacy reasons."
                )

        else:
            if False:
                #: let us fall back gracefully
                await event.reply(
                    f"{BOT_META_INFO_PREFIX}Admin access required for custom log count."
                )
                return

    if not user_log_dir.is_dir():
        await send_info_message(event, "You have no conversation logs yet.")
        return

    try:
        log_files = sorted(
            [p for p in user_log_dir.glob("*.txt") if p.is_file()],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )

        if not log_files:
            await event.reply(
                f"{BOT_META_INFO_PREFIX}You have no conversation logs yet."
            )
            return

        count_to_use = custom_count if custom_count is not None else LOG_COUNT_LIMIT
        logs_to_send = log_files[:count_to_use]

        await event.reply(
            f"{BOT_META_INFO_PREFIX}Sending your last {len(logs_to_send)} conversation log(s)..."
        )
        # `of {len(log_files)}`

        # Sending files doesn't need the prefix, but the caption does if we want it ignored
        for log_file in logs_to_send:
            await event.client.send_file(
                event.chat_id,
                file=log_file,
                caption=f"{BOT_META_INFO_PREFIX}Log: `{log_file.name}`",
                reply_to=event.id,
            )
    except Exception as e:
        await llm_util.handle_llm_error(
            event=event,
            exception=e,
            base_error_message="Sorry, an error occurred while retrieving your logs.",
            error_id_p=True,
        )


async def set_key_handler(event):
    """Delegates /setgeminikey command logic to the shared module."""
    await llm_db.handle_set_key_command(event, "gemini")


async def set_openrouter_key_handler(event):
    """Delegates /setopenrouterkey command logic to the shared module."""
    await llm_db.handle_set_key_command(event, "openrouter")


async def set_openai_key_handler(event):
    """Delegates /setopenaikey command logic to the shared module."""
    await llm_db.handle_set_key_command(event, "openai")


async def set_deepseek_key_handler(event):
    """Delegates /setdeepseekkey command logic to the shared module."""
    await llm_db.handle_set_key_command(event, "deepseek")


async def set_mistral_key_handler(event):
    """Delegates /setmistralkey command logic to the shared module."""
    await llm_db.handle_set_key_command(event, "mistral")


async def set_vertex_key_handler(event):
    """Delegates /setvertexkey command logic to the shared module."""
    await llm_db.handle_set_key_command(event, gemini_providers.VERTEX)


#: `/geminiProvider ARG` names a provider without the menu.
GEMINI_PROVIDER_ARGS = {
    "aistudio": gemini_providers.AI_STUDIO,
    "studio": gemini_providers.AI_STUDIO,
    "gemini": gemini_providers.AI_STUDIO,
    "vertex": gemini_providers.VERTEX,
    "antigravity": gemini_providers.ANTIGRAVITY,
}
GEMINI_PROVIDER_USAGE = (
    "Usage: `/geminiProvider`, or `/geminiProvider aistudio|vertex`."
)


def _antigravity_admin(event) -> bool:
    return antigravity.private_admin(event)


ANTIGRAVITY_CHAT_GROUPS = True
ANTIGRAVITY_CHAT_GUESTS = True


def _antigravity_turn_allowed(event) -> bool:
    return antigravity.turn_allowed(
        event, groups=ANTIGRAVITY_CHAT_GROUPS, guests=ANTIGRAVITY_CHAT_GUESTS,
    )


def _gemini_provider_menu_text(user_id: int, *, antigravity_p=False) -> str:
    current = user_manager.get_gemini_provider(user_id)

    def key_status(service: str) -> str:
        return "key set" if get_effective_api_key(user_id, service) else "no key yet"

    ai_studio = gemini_providers.AI_STUDIO
    vertex = gemini_providers.VERTEX
    model = user_manager.get_prefs(user_id).model
    refusal = (
        _vertex_refusal(model, _gemini_chat_service(user_id, model, ai_studio))
        if is_native_gemini(model)
        else None
    )
    return "\n".join(
        [
            "**Gemini Provider**",
            "Where Gemini models run.",
            f"• **{gemini_providers.LABELS[ai_studio]}** ({key_status(ai_studio)}): "
            "every Gemini model. Key: /setGeminiKey",
            f"• **{gemini_providers.LABELS[vertex]}** ({key_status(vertex)}): "
            f"{_vertex_model_names()}. Other Gemini models are refused. "
            "Key: /setVertexKey",
            *(
                [
                    "• **Google Antigravity** (admin pilot). "
                    + (
                        "Google account connected. /antigravity_usage · /antigravity_logout"
                        if antigravity.linked(user_id)
                        else "Connect your Google account with /antigravity_login."
                    )
                ]
                if antigravity_p else []
            ),
            "",
            "Live mode always uses Google AI Studio.",
            "",
            f"Current: **{gemini_providers.CHAT_LABELS[current]}**",
            *(["", f"⚠️ Your model: {refusal}"] if refusal else []),
        ]
    )


def _gemini_provider_menu_buttons(user_id: int, *, antigravity_p=False) -> Optional[list]:
    if not IS_BOT:
        return None
    current = user_manager.get_gemini_provider(user_id)
    return util.build_menu(
        [
            tg_compat.callback_button(
                f"✅ {label}" if provider == current else label,
                data=f"{GEMINI_PROVIDER_CALLBACK_PREFIX}{provider}",
            )
            for provider, label in (
                gemini_providers.CHAT_LABELS if antigravity_p else gemini_providers.LABELS
            ).items()
        ],
        n_cols=2,
    )


async def _apply_gemini_provider(event, provider: str) -> bool:
    """Switch to PROVIDER, prompting for credentials when needed."""
    if provider == gemini_providers.ANTIGRAVITY:
        if not _antigravity_admin(event) or not antigravity.available():
            await send_info_message(event, antigravity.UNAVAILABLE, parse_mode=None)
            return False
        if not antigravity.linked(event.sender_id):
            await antigravity_login.start(event)
            return False
        user_manager.set_gemini_provider(event.sender_id, provider)
        return True
    user_manager.set_gemini_provider(event.sender_id, provider)
    if not get_effective_api_key(event.sender_id, provider):
        await llm_db.request_api_key_message(event, provider)
    return True


async def gemini_provider_handler(event):
    """Choose the provider for Gemini chat."""
    user_id = event.sender_id
    arg = (event.pattern_match.group(1) or "").strip().lower()
    if arg:
        provider = GEMINI_PROVIDER_ARGS.get(arg)
        if provider is None:
            await send_info_message(event, GEMINI_PROVIDER_USAGE, parse_mode="md")
            return
        if not await _apply_gemini_provider(event, provider):
            return
    show_antigravity = _antigravity_admin(event) and antigravity.available()
    await send_info_message(
        event,
        _gemini_provider_menu_text(user_id, antigravity_p=show_antigravity),
        parse_mode="md",
        buttons=_gemini_provider_menu_buttons(user_id, antigravity_p=show_antigravity),
    )


async def _gemini_provider_press_handler(event, provider: str):
    if provider not in gemini_providers.CHAT_LABELS:
        await event.answer("Unknown provider.", alert=True)
        return
    if not await _apply_gemini_provider(event, provider):
        await event.answer()
        return
    show_antigravity = _antigravity_admin(event) and antigravity.available()
    menu_text = _gemini_provider_menu_text(event.sender_id, antigravity_p=show_antigravity)
    try:
        await event.edit(
            f"{BOT_META_INFO_PREFIX}{menu_text}",
            parse_mode="md",
            buttons=_gemini_provider_menu_buttons(event.sender_id, antigravity_p=show_antigravity),
        )
    except errors.rpcerrorlist.MessageNotModifiedError:
        pass
    await event.answer(f"Gemini provider: {gemini_providers.CHAT_LABELS[provider]}.")


def _is_provider_login_link(text):
    return chatgpt_plan.is_callback_url(text) or antigravity.is_callback_url(text)


def _cancel_input_for_antigravity(user_id):
    if llm_db.is_awaiting_key(user_id):
        llm_db.cancel_key_flow(user_id)
    cancel_input_flow(user_id)


def _antigravity_connected(user_id):
    user_manager.set_gemini_provider(user_id, gemini_providers.ANTIGRAVITY)
    return "Antigravity is now your Gemini provider here. Send a message or check /antigravity_usage."


antigravity_login = antigravity_telegram.TelegramLogin(
    cancel_input=_cancel_input_for_antigravity, on_connected=_antigravity_connected,
)


async def _show_antigravity_quota(event, markdown):
    session, delimiter, quota = markdown.partition("### Quota Limits")
    if delimiter and "data not available yet" in session:
        markdown = delimiter + quota
    try:
        await tg_raw.send_rich_markdown(
            event, BOT_META_INFO_PREFIX + "\n\n" + markdown, topic_id=_thread_topic_id(event),
        )
    except (AttributeError, TypeError, errors.BadRequestError):
        # Some Telegram accounts or layers only accept classic message entities.
        text = re.sub(r"(?m)^#{1,6} (.+)$", r"**\1**", markdown)
        text = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"__\1__", text)
        await send_info_message(
            event, text, parse_mode="md", link_preview=False, reply_to=False,
        )


async def antigravity_account_handler(event):
    if not _antigravity_admin(event):
        return
    action = event.pattern_match.group(1).lower()
    try:
        if action == "logout":
            if not await antigravity.backend.logout(event.sender_id):
                raise antigravity.AntigravityError("Could not disconnect Google. Please try again.")
            if user_manager.get_gemini_provider(event.sender_id) == gemini_providers.ANTIGRAVITY:
                user_manager.set_gemini_provider(event.sender_id, gemini_providers.AI_STUDIO)
            text = "Disconnected Google. You can revoke access in your Google account settings."
        elif antigravity.linked(event.sender_id):
            chunks = []

            async def collect(chunk):
                chunks.append(chunk)

            async with antigravity.backend.turn_worker(event.sender_id) as client:
                await client.new_session()
                await client.prompt("/usage", collect)
            if chunks:
                await _show_antigravity_quota(event, "".join(chunks))
                return
            text = "Google did not report your Antigravity allowance."
        else:
            text = antigravity.CONNECT_NEEDED
    except antigravity.AntigravityError as exc:
        text = str(exc)
    await send_info_message(event, text, parse_mode=None, link_preview=False, reply_to=False)


OPENAI_PROVIDER_USAGE = (
    "Usage: `/openaiProvider`, or `/openaiProvider "
    "openai|codex|openrouter|auto-openai-first|auto-codex-first|chatgpt-plan`."
)
#: The API-key service each provider needs, when it needs one.
OPENAI_PROVIDER_KEY_SERVICES = {
    openai_providers.OPENAI: "openai",
    openai_providers.OPENROUTER: "openrouter",
    openai_providers.AUTO_OPENAI_FIRST: "openai",
}


async def _openai_keys_spent_until(user_id: int) -> Optional[datetime]:
    """When the last of USER_ID's spent OpenAI keys is tried again, if any is."""
    spent = [
        until
        for key in _openai_api_keys(user_id)
        if (until := await OPENAI_QUOTA.key_spent_until(key)) is not None
    ]
    return max(spent) if spent else None


async def _openai_provider_menu_text(event, target_id: int) -> str:
    config = llm_chat_config.load_config()
    codex_p = await llm_chat_config.can_use_codex(_UserProxy(event, target_id), config)
    current = user_manager.get_openai_provider(target_id)
    openai_keys = _openai_api_keys(target_id)
    spent_until = await _openai_keys_spent_until(target_id)
    codex_spent_until = await OPENAI_QUOTA.codex_spent_until()

    if not openai_keys:
        openai_state = "no key yet"
    elif spent_until is not None and len(openai_keys) == 1:
        openai_state = f"out of credit, skipped until {_format_local(spent_until)}"
    else:
        openai_state = "key set"
    codex_state = "available" if codex_p else "not enabled for you"
    if codex_p and codex_spent_until is not None:
        codex_state = f"over its usage limit until {_format_local(codex_spent_until)}"
    openrouter_state = (
        "key set" if get_effective_api_key(target_id, "openrouter") else "no key yet"
    )
    hours = int(openai_providers.OPENAI_QUOTA_TTL.total_seconds() // 3600)
    labels = openai_providers.LABELS
    plan_label = labels[openai_providers.CHATGPT_PLAN]
    plan_lines = (
        [f"• **{plan_label}**: uses your linked ChatGPT allowance for GPT chat."]
        if chatgpt_plan.linked(target_id)
        else []
    )
    return "\n".join(
        [
            "**OpenAI Provider**",
            "Where GPT models (GPT Sol, Astra and Luna) run.",
            f"• **{labels[openai_providers.OPENAI]}** ({openai_state}): billed to "
            "your OpenAI account. Key: /setOpenAIKey",
            f"• **{labels[openai_providers.CODEX]}** ({codex_state}): the shared "
            "ChatGPT subscription.",
            *plan_lines,
            f"• **{labels[openai_providers.OPENROUTER]}** ({openrouter_state}). "
            "Key: /setOpenRouterKey",
            f"• **{labels[openai_providers.AUTO_OPENAI_FIRST]}**: when an OpenAI "
            f"key runs out of credit, Codex answers and the key is skipped for "
            f"{hours} hours.",
            f"• **{labels[openai_providers.AUTO_CODEX_FIRST]}**: when Codex hits "
            "its usage limit, your OpenAI key answers until it resets. Your own "
            "key also answers while the bot's Codex gate is down.",
            "",
            "Without an OpenAI key, Codex answers whoever may use it. None of "
            "these models hear audio; audio links go to Gemini Flash. Luna "
            "Reserve and image generation always use Codex.",
            "",
            f"Current: **{labels[current]}**",
        ]
    )


def _openai_provider_menu_buttons(
    target_id: int, *, spent_p: bool, callback_prefix: str
) -> Optional[list]:
    if not IS_BOT:
        return None
    current = user_manager.get_openai_provider(target_id)
    buttons = [
        tg_compat.callback_button(
            f"✅ {label}" if provider == current else label,
            data=f"{callback_prefix}{provider}",
        )
        for provider, label in openai_providers.LABELS.items()
        if provider != openai_providers.CHATGPT_PLAN or chatgpt_plan.linked(target_id)
    ]
    if spent_p:
        buttons.append(
            tg_compat.callback_button(
                "🔄 Retry OpenAI now",
                data=f"{callback_prefix}{OPENAI_PROVIDER_RETRY}",
            )
        )
    return util.build_menu(buttons, n_cols=2)


class _UserProxy:
    """EVENT, answering access checks as if TARGET_ID had sent it."""

    def __init__(self, event, target_id: int):
        self._event = event
        self.sender_id = target_id

    def __getattr__(self, name):
        return getattr(self._event, name)


async def _openai_provider_menu(event, target_id: int, *, callback_prefix=None):
    text = await _openai_provider_menu_text(event, target_id)
    buttons = _openai_provider_menu_buttons(
        target_id,
        spent_p=await _openai_keys_spent_until(target_id) is not None,
        callback_prefix=callback_prefix or OPENAI_PROVIDER_CALLBACK_PREFIX,
    )
    return text, buttons


async def _apply_openai_provider(event, provider: str) -> bool:
    """Switch to PROVIDER, asking for its key when there is none yet."""
    if provider == openai_providers.CHATGPT_PLAN and not chatgpt_plan.linked(event.sender_id):
        await send_info_message(event, chatgpt_plan.CONNECT_NEEDED, parse_mode=None)
        return False
    user_manager.set_openai_provider(event.sender_id, provider)
    service = OPENAI_PROVIDER_KEY_SERVICES.get(provider)
    if service and not get_effective_api_key(event.sender_id, service):
        await llm_db.request_api_key_message(event, service)
    return True


async def _retry_openai_keys(user_id: int) -> None:
    for key in _openai_api_keys(user_id):
        await OPENAI_QUOTA.clear_key(key)


async def openai_provider_handler(event):
    """/openaiProvider: run GPT models on an OpenAI key, Codex or OpenRouter."""
    user_id = event.sender_id
    arg = (event.pattern_match.group(1) or "").strip().lower()
    if arg:
        provider = openai_providers.ARGS.get(arg)
        if provider is None:
            await send_info_message(event, OPENAI_PROVIDER_USAGE, parse_mode="md")
            return
        if not await _apply_openai_provider(event, provider):
            return
    text, buttons = await _openai_provider_menu(event, user_id)
    await send_info_message(event, text, parse_mode="md", buttons=buttons)


async def _openai_provider_press_handler(event, choice: str):
    user_id = event.sender_id
    if choice == OPENAI_PROVIDER_RETRY:
        await _retry_openai_keys(user_id)
        feedback = "OpenAI keys will be tried again."
    elif choice in openai_providers.LABELS:
        if not await _apply_openai_provider(event, choice):
            await event.answer()
            return
        feedback = f"OpenAI provider: {openai_providers.LABELS[choice]}."
    else:
        await event.answer("Unknown provider.", alert=True)
        return
    text, buttons = await _openai_provider_menu(event, user_id)
    try:
        await event.edit(
            f"{BOT_META_INFO_PREFIX}{text}", parse_mode="md", buttons=buttons
        )
    except errors.rpcerrorlist.MessageNotModifiedError:
        pass
    await event.answer(feedback)


CHATGPT_QUICKSTART_CALLBACK_PREFIX = "cgqs:"
CHATGPT_QUICKSTART_MODELS = {"sol": GPT_SOL, "astra": GPT_ASTRA}
CHATGPT_PENDING_LOGINS = TTLCache(maxsize=512, ttl=300)
CODEX_DEVICE_LOGINS = {}
CHATGPT_QUICKSTART_TEXT = {
    "en": {
        "help": (
            "<b>ChatGPT quickstart</b>\n\n"
            "{setup}\n"
            "Pick a model and tap <b>Send a test message</b> for a short reply on your plan.\n\n"
            "<b>Personal default</b> {model}"
        ),
        "setup": "Tap <b>Connect ChatGPT</b> or send /ChatGPT_Login to link your subscription.",
        "linked": "Tap <b>Use my ChatGPT plan</b> to use your subscription for GPT chat.",
        "active": "Your ChatGPT plan is selected for GPT chat.",
        "connect": "Connect ChatGPT",
        "enable": "Use my ChatGPT plan",
        "test": "Send a test message",
        "other": "/ChatGPT_Quickstart_fa",
        "unlinked": "Link your ChatGPT account first with /ChatGPT_Login.",
        "sign_in": "Sign in with ChatGPT",
        "login_steps": (
            "Open the button in your browser and allow plan usage. After you sign in, your browser "
            "will show a page it can’t open. Copy the full address starting with http://127.0.0.1: "
            "and paste it here within 5 minutes."
        ),
        "login_expired": "That link doesn’t match an active sign-in. Send /ChatGPT_Login to start again.",
        "login_failed": "Couldn’t link your ChatGPT account. Send /ChatGPT_Login to try again.",
        "login_done": "ChatGPT connected. Open /ChatGPT_Quickstart to choose a GPT model and send a test message.",
        "device_pending": "A Codex sign-in is already waiting. Use the code I sent or cancel with /ChatGPT_Logout.",
        "device_steps": (
            "Open the sign-in page and enter this one-time code within 15 minutes. "
            "This card will confirm when your account is connected. Keep the code private."
        ),
        "choose": "Choose a GPT model as your personal default first.",
        "saved": "Personal default saved.",
        "enabled": "ChatGPT plan selected.",
        "testing": "Testing {model} on your ChatGPT plan…",
        "prompt": "Say hello in one short sentence.",
        "usage": "Input tokens {input:,} ({cached:,} cached), output {output:,}.",
    },
    "fa": {
        "help": (
            "<b>راهنمای سریع ChatGPT</b>\n\n"
            "{setup}\n"
            "مدل خود را انتخاب کنید و <b>ارسال پیام آزمایشی</b> را بزنید تا با اشتراک خود پاسخ کوتاهی بگیرید.\n\n"
            "<b>مدل پیش‌فرض شخصی</b> {model}"
        ),
        "setup": "برای اتصال اشتراک، <b>اتصال حساب ChatGPT</b> را بزنید یا /ChatGPT_Login_fa را بفرستید.",
        "linked": "برای گفت‌وگو با مدل‌های GPT، <b>استفاده از اشتراک من</b> را بزنید.",
        "active": "اشتراک ChatGPT شما برای گفت‌وگو با مدل‌های GPT انتخاب شده است.",
        "connect": "اتصال حساب ChatGPT",
        "enable": "استفاده از اشتراک من",
        "test": "ارسال پیام آزمایشی",
        "other": "/ChatGPT_Quickstart",
        "unlinked": "ابتدا با /ChatGPT_Login_fa حساب ChatGPT خود را وصل کنید.",
        "sign_in": "ورود با ChatGPT",
        "login_steps": (
            "دکمه را در مرورگر باز کنید، وارد شوید و اجازهٔ استفاده از اشتراک را بدهید. "
            "مرورگر سپس صفحه‌ای را نشان می‌دهد که باز نمی‌شود. نشانی کامل صفحه را که با "
            "http://127.0.0.1: شروع می‌شود کپی کنید و تا ۵ دقیقه در همین گفتگو بفرستید."
        ),
        "login_expired": "این پیوند به ورود فعالی مربوط نیست. برای شروع دوباره /ChatGPT_Login_fa را بفرستید.",
        "login_failed": "اتصال حساب انجام نشد. برای تلاش دوباره /ChatGPT_Login_fa را بفرستید.",
        "login_done": "حساب ChatGPT وصل شد. برای انتخاب مدل و ارسال پیام آزمایشی، /ChatGPT_Quickstart_fa را باز کنید.",
        "device_pending": "یک ورود به Codex در حال انجام است. از کد قبلی استفاده کنید یا با /ChatGPT_Logout آن را لغو کنید.",
        "device_steps": (
            "صفحهٔ ورود را باز کنید و تا ۱۵ دقیقه این کد یک‌بارمصرف را وارد کنید. "
            "پس از اتصال حساب، همین پیام به‌روز می‌شود. کد را با کسی به اشتراک نگذارید."
        ),
        "choose": "ابتدا یک مدل GPT را به‌عنوان پیش‌فرض خود انتخاب کنید.",
        "saved": "مدل پیش‌فرض شخصی ذخیره شد.",
        "enabled": "اشتراک ChatGPT انتخاب شد.",
        "testing": "در حال آزمایش {model} با اشتراک ChatGPT شما…",
        "prompt": "در یک جملهٔ کوتاه به فارسی سلام کن.",
        "usage": "توکن ورودی {input:,} ({cached:,} از حافظهٔ نهان)، خروجی {output:,}.",
    },
}


async def _show_chatgpt_quickstart(event, language, *, edit=False):
    user_id = event.sender_id
    strings = CHATGPT_QUICKSTART_TEXT[language]
    model = user_manager.get_prefs(user_id).model
    linked = chatgpt_plan.linked(user_id)
    enabled = (
        linked and user_manager.get_openai_provider(user_id) == openai_providers.CHATGPT_PLAN
    )
    setup = strings["active"] if enabled else strings["linked" if linked else "setup"]
    text = strings["help"].format(
        setup=setup, model=_html_dynamic(_model_display_name(model))
    )
    buttons = None
    if IS_BOT:

        def button(label, action):
            return tg_compat.callback_button(
                label,
                data=f"{CHATGPT_QUICKSTART_CALLBACK_PREFIX}{user_id}:{language}:{action}",
            )

        provider_button = (
            button(f"✅ {strings['enable']}" if enabled else strings["enable"], "enable")
            if linked else button(strings["connect"], "connect")
        )
        buttons = [
            [provider_button],
            [
                button(
                    f"{'✅ ' if model == choice else ''}{_model_display_name(choice)}",
                    action,
                )
                for action, choice in CHATGPT_QUICKSTART_MODELS.items()
            ],
            [button(strings["test"], "test"), button(strings["other"], "language")],
        ]
    if edit:
        try:
            await event.edit(
                f"{BOT_META_INFO_PREFIX}{text}", parse_mode="html", buttons=buttons
            )
        except errors.rpcerrorlist.MessageNotModifiedError:
            pass
    else:
        await send_info_message(event, text, parse_mode="html", buttons=buttons)


async def chatgpt_quickstart_handler(event):
    language = "fa" if event.pattern_match.group(1) else "en"
    await _show_chatgpt_quickstart(event, language)


async def _start_chatgpt_login(event, language):
    strings = CHATGPT_QUICKSTART_TEXT[language]
    try:
        login = await asyncio.to_thread(chatgpt_plan.start_login, event.sender_id)
    except (chatgpt_plan.PlanError, OSError, ValueError):
        await send_info_message(event, strings["login_failed"], parse_mode=None)
        return
    CHATGPT_PENDING_LOGINS[event.sender_id] = (language, login)
    url = login.url(login.telegram_redirect)
    text = strings["login_steps"]
    buttons = [[tg_compat.url_button(strings["sign_in"], url)]] if IS_BOT else None
    if not buttons:
        text = f"{url}\n\n{text}"
    await send_info_message(
        event, text, parse_mode=None, buttons=buttons, link_preview=False
    )


async def chatgpt_login_handler(event):
    language = "fa" if event.pattern_match.group(1) else "en"
    await _start_chatgpt_login(event, language)


def _chatgpt_account_owner(event):
    user_id = getattr(event, "sender_id", None)
    return (
        #: A callback query has no `out`, and cannot come from the bot itself.
        event.is_private and not getattr(event, "out", False)
        and type(user_id) is int and user_id > 0
        and event.chat_id == user_id
    )


async def _start_codex_device_login(event, language, *, shared=False):
    """Posts a device-login card; SHARED adds to the shared pool (admins only)."""
    if not _chatgpt_account_owner(event):
        return
    user_id = event.sender_id
    strings = CHATGPT_QUICKSTART_TEXT[language]
    panel = CODEX_PANEL_TEXT[language]
    if shared and not await _codex_users_admin(event):
        return
    if user_id in CODEX_DEVICE_LOGINS:
        await send_info_message(event, strings["device_pending"], parse_mode=None)
        return
    if len(CODEX_DEVICE_LOGINS) >= 128:
        await send_info_message(event, strings["login_failed"], parse_mode=None)
        return
    CHATGPT_PENDING_LOGINS.pop(user_id, None)

    async def run():
        card = None
        try:
            login = await codex_device.start(user_id, pool=shared)
            button = tg_compat.url_button(strings["sign_in"], codex_device.DEVICE_URL)
            steps = panel["shared_steps"] if shared else strings["device_steps"]
            #: The URL as text too, so it can be copied with a tap.
            text = (
                f"{steps}\n\n<code>{html.escape(codex_device.DEVICE_URL)}</code>"
                f"\n\n<code>{login.user_code}</code>"
            )
            card = await send_info_message(
                event, text, parse_mode="html", buttons=[[button]], link_preview=False
            )
            account = await codex_device.complete(login)
            if shared:
                #: A fresh account means Codex as a whole has room again.
                await OPENAI_QUOTA.clear_codex()
                note = panel["shared_joined"].format(
                    label=account.label, count=len(codex_pool.accounts())
                )
            else:
                user_manager.set_openai_provider(
                    user_id, openai_providers.CHATGPT_PLAN
                )
                note = panel["added"].format(
                    label=account.label, count=len(codex_pool.accounts(user_id))
                )
        except (chatgpt_plan.PlanError, OSError, errors.RPCError):
            note = strings["login_failed"]
        except asyncio.CancelledError:
            if card is not None:
                try:
                    await card.delete()
                except errors.RPCError:
                    pass
            raise
        finally:
            CODEX_DEVICE_LOGINS.pop(user_id, None)
        if card is not None:
            try:
                await card.edit(note, parse_mode=None, buttons=None)
                return
            except errors.RPCError:
                pass
        await send_info_message(event, note, parse_mode=None, reply_to=False)

    CODEX_DEVICE_LOGINS[user_id] = asyncio.create_task(run())


#: The panel's strings (`/Codex_Login`, `/Codex_Login_fa`). Its shared-pool
#: section appears only to bot admins.
CODEX_PANEL_TEXT = {
    "en": {
        "title_own": "**Your ChatGPT accounts**",
        "title_shared": "**Shared Codex pool** (admins)",
        "none_own": "None yet. Add one to answer GPT chat with your own ChatGPT plan.",
        "none_shared": codex_pool.NO_ACCOUNT,
        "over_limit": "Over its usage limit until {when}",
        "unavailable": "Meters unavailable (login lapsed or backend down)",
        "now": "Now: {meter}",
        "unknown": "unknown",
        "used": "{used} used",
        "resets": ", resets {when}",
        "footer": (
            "▶ marks the account answering now: the first one under its usage "
            "limit. When it runs out, requests move to the next. Remove only "
            "forgets an account here; revoke the sign-in in your ChatGPT security "
            "settings to end it for good."
        ),
        "footer_provider": (
            "Whether Codex or your OpenAI key answers first is set with /openaiProvider."
        ),
        "add": "➕ Add account",
        "add_own": "➕ My account",
        "add_shared": "➕ Shared account",
        "refresh": "↻ Refresh",
        "top": "⬆ {label}",
        "remove": "✖ Remove",
        "remove_named": "✖ Remove {label}",
        "remove_confirm": "Remove {label}?",
        "keep": "Keep",
        "answer_top": "Tried first from now on.",
        "removed": "Removed.",
        "gone": "Already gone.",
        "outdated": "This menu is outdated. Send /Codex_Login again.",
        "shared_steps": (
            "This adds a ChatGPT account to the bot's shared Codex pool, which every "
            "Codex user's requests run on. Open the sign-in page and enter this one-time "
            "code within 15 minutes. Keep the code private."
        ),
        "added": (
            "✅ {label} is linked ({count} in total). Your ChatGPT plan now answers "
            "GPT chat. Manage your accounts with /Codex_Login."
        ),
        "shared_joined": (
            "✅ {label} is in the shared Codex pool ({count} in total). "
            "Manage the pool with /Codex_Login."
        ),
    },
    "fa": {
        "title_own": "**حساب‌های ChatGPT شما**",
        "title_shared": "**مجموعهٔ مشترک Codex** (مدیران)",
        "none_own": "هنوز حسابی ندارید. یکی اضافه کنید تا اشتراک ChatGPT خودتان به گفت‌وگوهای GPT پاسخ دهد.",
        "none_shared": "هیچ حساب مشترک Codex وارد نشده است. مدیر ربات می‌تواند با «افزودن حساب مشترک» یکی اضافه کند.",
        "over_limit": "به سقف مصرف رسیده، تا {when}",
        "unavailable": "شمارنده‌ها در دسترس نیست (ورود منقضی شده یا سرویس در دسترس نیست)",
        "now": "اکنون: {meter}",
        "unknown": "نامشخص",
        "used": "{used} مصرف‌شده",
        "resets": "، بازنشانی {when}",
        "footer": (
            "▶ حسابی است که اکنون پاسخ می‌دهد: اولین حسابی که به سقف مصرف نرسیده. "
            "با تمام‌شدن سهمیه، درخواست‌ها به حساب بعدی می‌روند. «حذف» فقط حساب را از "
            "این ربات پاک می‌کند؛ برای ابطال کامل، ورود را در تنظیمات امنیتی ChatGPT لغو کنید."
        ),
        "footer_provider": (
            "اینکه اول Codex پاسخ دهد یا کلید OpenAI شما، با /openaiProvider تعیین می‌شود."
        ),
        "add": "➕ افزودن حساب",
        "add_own": "➕ حساب من",
        "add_shared": "➕ حساب مشترک",
        "refresh": "↻ تازه‌سازی",
        "top": "⬆ {label}",
        "remove": "✖ حذف",
        "remove_named": "✖ حذف {label}",
        "remove_confirm": "حذف {label}؟",
        "keep": "نگه‌دار",
        "answer_top": "از این پس اول امتحان می‌شود.",
        "removed": "حذف شد.",
        "gone": "قبلاً حذف شده بود.",
        "outdated": "این منو قدیمی است. دوباره /Codex_Login_fa را بفرستید.",
        "shared_steps": (
            "این کار یک حساب ChatGPT به مجموعهٔ مشترک Codex ربات اضافه می‌کند که درخواست‌های "
            "همهٔ کاربران Codex با آن انجام می‌شود. صفحهٔ ورود را باز کنید و تا ۱۵ دقیقه این "
            "کد یک‌بارمصرف را وارد کنید. کد را با کسی به اشتراک نگذارید."
        ),
        "added": (
            "✅ {label} وصل شد ({count} حساب در کل). اشتراک ChatGPT شما اکنون به "
            "گفت‌وگوهای GPT پاسخ می‌دهد. حساب‌ها را با /Codex_Login_fa مدیریت کنید."
        ),
        "shared_joined": (
            "✅ {label} به مجموعهٔ مشترک Codex اضافه شد ({count} حساب در کل). "
            "مجموعه را با /Codex_Login_fa مدیریت کنید."
        ),
    },
}
#: Callback data is `cpanel:LANGUAGE:SCOPE:VERB[:ACCOUNT_ID]`; SCOPE is `u`
#: (the presser's own accounts) or `s` (the shared pool, admins only).
CODEX_PANEL_CALLBACK_PREFIX = "cpanel:"
#: The prefix of panels sent before the personal section existed.
CODEX_POOL_CALLBACK_PREFIX = "cpool:"


def _codex_meter_text(meter, panel) -> str:
    if meter is None:
        return panel["unknown"]
    used = "?" if meter.used_percent is None else f"{meter.used_percent:.0f}%"
    text = panel["used"].format(used=used)
    if meter.resets_at:
        text += panel["resets"].format(when=_format_local(meter.resets_at))
    return text


async def _codex_panel_section(
    language: str, owner_id: Optional[int], *, confirm: Optional[str]
):
    """The lines and button rows of one pool; OWNER_ID None is the shared pool."""
    panel = CODEX_PANEL_TEXT[language]
    scope = "s" if owner_id is None else "u"
    accounts = await asyncio.to_thread(codex_pool.accounts, owner_id)
    active = await codex_pool.active(owner_id)
    usages = await asyncio.gather(
        *(
            codex_util.fetch_codex_usage(
                account_id=account.account_id, owner_id=owner_id
            )
            for account in accounts
        )
    )
    lines = [panel["title_own" if owner_id else "title_shared"], ""]
    if not accounts:
        lines.append(panel["none_own" if owner_id else "none_shared"])
    for index, (account, usage) in enumerate(zip(accounts, usages), start=1):
        marker = "▶ " if active and account.account_id == active.account_id else ""
        lines.append(f"{index}. {marker}{account.label}")
        spent = await codex_pool.spent_until(account.account_id, owner_id)
        if spent is not None:
            lines.append("   " + panel["over_limit"].format(when=_format_local(spent)))
        if usage is None:
            lines.append("   " + panel["unavailable"])
        else:
            lines.append(
                "   " + panel["now"].format(meter=_codex_meter_text(usage.primary, panel))
            )
    def button(label, verb, account_id=None):
        return _codex_panel_button(language, scope, label, verb, account_id)

    rows = []
    for index, account in enumerate(accounts):
        if confirm == account.account_id:
            rows.append(
                [
                    button(
                        panel["remove_confirm"].format(label=account.label),
                        "rmok",
                        account.account_id,
                    ),
                    button(panel["keep"], "show"),
                ]
            )
            continue
        if index == 0:
            #: Already tried first: moving it up would do nothing.
            rows.append(
                [
                    button(
                        panel["remove_named"].format(label=account.label),
                        "rm",
                        account.account_id,
                    )
                ]
            )
            continue
        rows.append(
            [
                button(panel["top"].format(label=account.label), "top", account.account_id),
                button(panel["remove"], "rm", account.account_id),
            ]
        )
    return lines, rows


def _codex_panel_button(language, scope, label, verb, account_id=None):
    data = f"{CODEX_PANEL_CALLBACK_PREFIX}{language}:{scope}:{verb}"
    return tg_compat.callback_button(
        label, f"{data}:{account_id}" if account_id else data
    )


async def _codex_login_panel(
    user_id: int,
    *,
    admin: bool,
    language: str = "en",
    confirm: Optional[str] = None,
    confirm_scope: Optional[str] = None,
):
    """The text and buttons of `/Codex_Login`.

    Everyone sees their own accounts; only ADMIN sees the shared pool as a
    second section. CONFIRM asks, within CONFIRM_SCOPE (`u` or `s`), whether to
    remove that account.
    """
    panel = CODEX_PANEL_TEXT[language]
    lines, rows = await _codex_panel_section(
        language, user_id, confirm=confirm if confirm_scope == "u" else None
    )
    refresh = _codex_panel_button(language, "u", panel["refresh"], "show")
    if admin:
        shared_lines, shared_rows = await _codex_panel_section(
            language, None, confirm=confirm if confirm_scope == "s" else None
        )
        lines += [""] + shared_lines
        rows += shared_rows
        lines += ["", panel["footer"], panel["footer_provider"]]
        rows += [
            [
                _codex_panel_button(language, "u", panel["add_own"], "add"),
                _codex_panel_button(language, "s", panel["add_shared"], "add"),
            ],
            [refresh],
        ]
    else:
        lines += ["", panel["footer"]]
        rows.append([_codex_panel_button(language, "u", panel["add"], "add"), refresh])
    return "\n".join(lines), rows


async def _send_codex_login_panel(event, language: str) -> None:
    admin = await _codex_users_admin(event)
    text, buttons = await _codex_login_panel(
        event.sender_id, admin=admin, language=language
    )
    await send_info_message(event, text, parse_mode="md", buttons=buttons)


async def codex_accounts_handler(event):
    """`/codexAccounts`, kept as an alias of `/Codex_Login`."""
    if _chatgpt_account_owner(event):
        await _send_codex_login_panel(event, "en")


async def _codex_panel_press(event, data: str) -> None:
    """A press of the panel's buttons; DATA follows `CODEX_PANEL_CALLBACK_PREFIX`."""
    language, _, rest = data.partition(":")
    scope, _, rest = rest.partition(":")
    verb, _, account_id = rest.partition(":")
    if language not in CODEX_PANEL_TEXT:
        language = "en"
    panel = CODEX_PANEL_TEXT[language]
    if not _chatgpt_account_owner(event) or scope not in ("u", "s"):
        await event.answer(panel["outdated"], alert=True)
        return
    admin = await _codex_users_admin(event)
    if scope == "s" and not admin:
        await event.answer(ADMIN_ONLY_COMMAND_IGNORED, alert=True)
        return
    user_id = event.sender_id
    owner = None if scope == "s" else user_id
    confirm = None
    if verb == "add":
        await event.answer()
        await _start_codex_device_login(event, language, shared=scope == "s")
        return
    try:
        if verb == "top":
            await asyncio.to_thread(codex_pool.move_to_top, account_id, owner)
            await event.answer(panel["answer_top"])
        elif verb == "rm":
            confirm = account_id
            await event.answer()
        elif verb == "rmok":
            removed = await asyncio.to_thread(codex_pool.remove, account_id, owner)
            await event.answer(panel["removed"] if removed else panel["gone"])
        elif verb == "show":
            await event.answer()
        else:
            await event.answer(panel["outdated"], alert=True)
            return
    except (ValueError, chatgpt_plan.PlanError) as exc:
        await event.answer(str(exc), alert=True)
    text, buttons = await _codex_login_panel(
        user_id, admin=admin, language=language,
        confirm=confirm, confirm_scope=scope,
    )
    try:
        await event.edit(text, parse_mode="md", buttons=buttons)
    except errors.MessageNotModifiedError:
        pass


async def _codex_pool_press(event, action: str) -> None:
    """A button of a panel sent before the personal section existed."""
    await _codex_panel_press(event, f"en:s:{action}")


async def codex_device_login_handler(event):
    """`/Codex_Login`: the panel of the user's accounts, plus the shared pool for admins."""
    if _chatgpt_account_owner(event):
        language = "fa" if event.pattern_match.group(1) else "en"
        await _send_codex_login_panel(event, language)


async def chatgpt_logout_handler(event):
    if not _chatgpt_account_owner(event):
        return
    user_id = event.sender_id
    CHATGPT_PENDING_LOGINS.pop(user_id, None)
    pending = CODEX_DEVICE_LOGINS.get(user_id)
    if pending is not None:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        CODEX_DEVICE_LOGINS.pop(user_id, None)
    try:
        revoked = await asyncio.to_thread(chatgpt_plan.disconnect, user_id)
    except (chatgpt_plan.PlanError, OSError):
        await send_info_message(event, "Couldn’t disconnect the account. Try again.", parse_mode=None)
        return
    note = "ChatGPT disconnected."
    if not revoked:
        note = "ChatGPT disconnected from this bot. You can revoke the login in your ChatGPT security settings."
    await send_info_message(event, note, parse_mode=None)


def _is_chatgpt_login_callback(event):
    return event.is_private and not event.out and chatgpt_plan.is_callback_url(event.raw_text)


async def chatgpt_login_callback_handler(event):
    pending = CHATGPT_PENDING_LOGINS.get(event.sender_id)
    language, login = pending if pending is not None else ("en", None)
    strings = CHATGPT_QUICKSTART_TEXT[language]
    query = chatgpt_plan.telegram_callback(login, event.raw_text) if login else None
    if query is not None:
        # Consume the attempt before the first await to prevent duplicate exchanges.
        CHATGPT_PENDING_LOGINS.pop(event.sender_id, None)
    try:
        await event.delete()
    except errors.RPCError:
        pass
    if query is None:
        await send_info_message(
            event, strings["login_expired"], parse_mode=None, reply_to=False
        )
        raise events.StopPropagation
    try:
        await asyncio.to_thread(
            chatgpt_plan.finish_login, login, login.telegram_redirect, query
        )
    except (chatgpt_plan.PlanError, httpx.HTTPError, OSError, KeyError, TypeError, ValueError):
        await send_info_message(
            event, strings["login_failed"], parse_mode=None, reply_to=False
        )
        raise events.StopPropagation
    user_manager.set_openai_provider(event.sender_id, openai_providers.CHATGPT_PLAN)
    await send_info_message(event, strings["login_done"], parse_mode=None, reply_to=False)
    raise events.StopPropagation


async def _chatgpt_quickstart_press(event, data):
    owner, _, selection = data.partition(":")
    language, _, action = selection.partition(":")
    if (
        not event.is_private
        or owner != str(event.sender_id)
        or language not in CHATGPT_QUICKSTART_TEXT
    ):
        return
    strings = CHATGPT_QUICKSTART_TEXT[language]
    if action == "language":
        language = "en" if language == "fa" else "fa"
    elif action == "connect":
        await event.answer(strings["sign_in"])
        await _start_codex_device_login(event, language)
        return
    elif action in CHATGPT_QUICKSTART_MODELS:
        _apply_personal_model_choice(event.sender_id, CHATGPT_QUICKSTART_MODELS[action])
        await event.answer(strings["saved"])
    elif action in ("enable", "test"):
        if not chatgpt_plan.linked(event.sender_id):
            await event.answer(strings["unlinked"], alert=True)
            return
        if action == "test":
            await _test_chatgpt_default(event, strings)
            return
        user_manager.set_openai_provider(event.sender_id, openai_providers.CHATGPT_PLAN)
        await event.answer(strings["enabled"])
    else:
        return
    await _show_chatgpt_quickstart(event, language, edit=True)


async def _test_chatgpt_default(event, strings):
    prefs = user_manager.get_prefs(event.sender_id)
    model = prefs.model
    if not openai_providers.is_neutral_gpt(model):
        await event.answer(strings["choose"], alert=True)
        return
    testing = strings["testing"].format(model=_model_display_name(model))
    await event.answer(testing)
    message = await send_info_message(event, testing, parse_mode=None)
    preview_model = openai_providers.backend_model(model, openai_providers.CHATGPT_PLAN)
    result = await _generate_response(
        GenerationRequest(
            event=event,
            response_message=message,
            messages=[{"role": "user", "content": strings["prompt"]}],
            model=preview_model,
            model_capabilities=get_model_capabilities(preview_model),
            api_key=None,
            prefs=prefs,
            prefix_effort="low",
            image_generation=False,
            warnings=[],
            reasoning_model=model,
        )
    )
    if result.delivered:
        return
    text = f"{BOT_META_INFO_PREFIX}{_model_display_name(model)}\n\n{result.text}"
    if result.usage is not None:
        text += "\n\n" + strings["usage"].format(
            input=result.usage.input_tokens,
            cached=result.usage.cached_input_tokens,
            output=result.usage.output_tokens,
        )
    await util.edit_message(message, text, parse_mode=None)


# --- Key sharing and order (/keys, /shareKey) ---
#: Pending /shareKey confirmations:
#: {(owner_id, token): {"service", "recipient_id", "name"}}.
KEY_SHARE_PENDING: dict = {}
KEY_SHARE_USAGE = (
    "Usage: `/shareKey <service> <user-id or @username>`, for example "
    "`/shareKey openai @someone`. They can use the key for their requests but "
    "never see it, and you can stop sharing in /keys."
)


def _service_name(service: str) -> str:
    config = llm_db.API_KEY_CONFIG.get(service)
    return config["name"] if config else service


def _key_source_label(source: key_sharing.Source, *, viewer_id: int) -> str:
    if source.kind == key_sharing.OWN:
        label = "Own key" if source.owner_id != viewer_id else "Your own key"
    elif source.kind == key_sharing.SHARE:
        label = f"Shared by {_user_display_name(source.owner_id)}"
    else:
        label = f"Admin share by {_user_display_name(source.owner_id)}"
    if not source.available:
        label += " (no key set)"
    if not source.enabled:
        label += " (off)"
    return label


def _stored_api_key(user_id: int, service: str) -> str | None:
    """The saved key, read without advancing Gemini key rotation."""
    return llm_db.get_api_key(user_id=user_id, service=service)


def _key_sources(target_id: int, service: str) -> list[key_sharing.Source]:
    return key_sharing.sources(
        target_id,
        service,
        codex_access=_roster_codex_access(target_id),
        own_key=_stored_api_key,
    )


def _source_code(token: str) -> str:
    """A short callback form of a source token: `o`, `s42`, `a7`."""
    kind, _, owner = token.partition(":")
    return {key_sharing.OWN: "o", key_sharing.SHARE: "s", key_sharing.ADMIN: "a"}[
        kind
    ] + owner


def _source_by_code(found, code: str):
    for source in found:
        if _source_code(source.token) == code:
            return source
    return None


def _keys_panel(target_id: int, *, viewer_id: int):
    """The /keys text and buttons for TARGET_ID, as VIEWER_ID sees them."""
    own_view = target_id == viewer_id
    title = (
        "**Your API keys**"
        if own_view
        else f"**API keys of {_user_display_name(target_id)}** ({target_id})"
    )
    lines = [
        title,
        "Keys are never shown. Each request uses the first key in a list and "
        "moves to the next when a key is rejected, out of credit or rate limited.",
    ]
    buttons = []
    for service in llm_db.API_KEY_CONFIG:
        found = _key_sources(target_id, service)
        if not any(source.available for source in found):
            continue
        lines.append("")
        lines.append(f"**{_service_name(service)}**")
        for index, source in enumerate(found, start=1):
            lines.append(f"{index}. {_key_source_label(source, viewer_id=viewer_id)}")
        if len(found) > 1:
            buttons.append(
                tg_compat.callback_button(
                    f"Order: {_service_name(service)}",
                    data=f"{KEYS_CALLBACK_PREFIX}o:{target_id}:{service}",
                )
            )
    shares = key_sharing.shares_by(target_id)
    if shares:
        lines += ["", "**Keys shared by " + ("you" if own_view else "them") + "**"]
        for share in shares:
            since = (
                _format_utc(share.created_at, "%Y-%m-%d") if share.created_at else ""
            )
            lines.append(
                f"• {_service_name(share.service)} → "
                f"{_share_recipient_name(share)} ({share.recipient_id})"
                + (f", since {since}" if since else "")
            )
            buttons.append(
                tg_compat.callback_button(
                    f"✖ {_service_name(share.service)} → "
                    f"{_truncate_utf16(_share_recipient_name(share), 20)}",
                    data=(
                        f"{KEYS_CALLBACK_PREFIX}r:{target_id}:{share.service}:"
                        f"{share.recipient_id}"
                    ),
                )
            )
    usage_lines = _key_usage_lines(target_id)
    if usage_lines:
        lines += [
            "",
            f"**Use of {'your' if own_view else 'their'} keys by others "
            f"(last {key_usage.DEFAULT_DAYS} days, approximate)**",
        ] + usage_lines
    if len(lines) == 2:
        lines += ["", "No API keys yet. Set one with /setGeminiKey, /setOpenAIKey, …"]
    if own_view:
        lines += ["", "Share a key with /shareKey."]
    return "\n".join(lines), (util.build_menu(buttons, n_cols=1) if buttons else None)


def _usage_backend_name(backend: str) -> str:
    return "Codex" if backend == "codex" else _service_name(backend)


def _key_usage_lines(payer_id: int) -> list[str]:
    """One line per user who used PAYER_ID's keys, by service."""
    try:
        totals = key_usage.by_user(payer_id=payer_id)
    except Exception:
        return []
    per_user: dict[int, list[str]] = {}
    for (user_id, backend), total in sorted(totals.items()):
        per_user.setdefault(user_id, []).append(
            f"{_usage_backend_name(backend)} {key_usage.describe(total)}"
        )
    return [
        f"• {_user_display_name(user_id)} ({user_id}): " + "; ".join(parts)
        for user_id, parts in per_user.items()
    ]


def _codex_user_usage_text(target_id: int) -> str:
    """TARGET_ID's usage paid by Codex or by others' keys, for the admin."""
    try:
        totals = key_usage.of_user(target_id)
    except Exception:
        return "Usage unavailable"
    lines = []
    for (payer_id, backend), total in sorted(totals.items()):
        if payer_id == key_usage.CODEX_PAYER:
            source = "Codex"
        else:
            source = (
                f"{_usage_backend_name(backend)}, key of "
                f"{_html_dynamic(_user_display_name(payer_id), 60)}"
            )
        lines.append(f"• {source}: {key_usage.describe(total)}")
    return "\n".join(lines) or "Nothing on Codex or shared keys"


def _key_order_panel(target_id: int, service: str, *, viewer_id: int):
    found = _key_sources(target_id, service)
    lines = [
        f"**{_service_name(service)} keys of "
        f"{_user_display_name(target_id)}** ({target_id})",
        "Tried top to bottom. ⬆/⬇ reorder, ✅/🚫 turn a key on or off.",
        "",
    ]
    rows = []
    prefix = f"{KEYS_CALLBACK_PREFIX}"
    for index, source in enumerate(found):
        label = _key_source_label(source, viewer_id=viewer_id)
        code = _source_code(source.token)
        lines.append(f"{index + 1}. {label}")
        rows.append(
            [
                tg_compat.callback_button(
                    _truncate_utf16(f"{index + 1}. {label}", 40), data=b"keys:no"
                ),
                tg_compat.callback_button(
                    "⬆", data=f"{prefix}m:{target_id}:{service}:{code}:-1"
                ),
                tg_compat.callback_button(
                    "⬇", data=f"{prefix}m:{target_id}:{service}:{code}:1"
                ),
                tg_compat.callback_button(
                    "✅" if source.enabled else "🚫",
                    data=f"{prefix}t:{target_id}:{service}:{code}",
                ),
            ]
        )
    rows.append([tg_compat.callback_button("⬅ Keys", data=f"{prefix}v:{target_id}")])
    return "\n".join(lines), rows


async def _may_manage_keys(event, target_id: int) -> bool:
    return event.sender_id == target_id or await _codex_users_admin(event)


async def keys_handler(event):
    """/keys: key order, keys shared with you, and the keys you share."""
    text, buttons = _keys_panel(event.sender_id, viewer_id=event.sender_id)
    await send_info_message(event, text, parse_mode="md", buttons=buttons)


async def admin_keys_handler(event):
    """/keys <user-id>: a bot admin opens another user's /keys panel."""
    if not await _codex_users_admin(event):
        await send_info_message(event, ADMIN_ONLY_COMMAND_IGNORED, parse_mode=None)
        return
    target_id = int(event.pattern_match.group(1))
    text, buttons = _keys_panel(target_id, viewer_id=event.sender_id)
    text += _admin_provider_lines(target_id)
    await send_info_message(
        event,
        text,
        parse_mode="md",
        buttons=(buttons or []) + _admin_provider_buttons(target_id),
    )


def _admin_provider_lines(target_id: int) -> str:
    return (
        "\n\n**Providers**\n"
        f"OpenAI: {openai_providers.LABELS[user_manager.get_openai_provider(target_id)]}\n"
        f"Gemini: {gemini_providers.CHAT_LABELS[user_manager.get_gemini_provider(target_id)]}"
    )


def _admin_provider_buttons(target_id: int) -> list:
    return [
        [
            tg_compat.callback_button(
                "OpenAI provider", data=f"{KEYS_CALLBACK_PREFIX}po:{target_id}"
            ),
            tg_compat.callback_button(
                "Gemini provider", data=f"{KEYS_CALLBACK_PREFIX}pg:{target_id}"
            ),
        ]
    ]


def _admin_provider_panel(target_id: int, *, openai_p: bool):
    """A bot admin sets TARGET_ID's OpenAI or Gemini provider."""
    if openai_p:
        labels, current, kind, code = (
            openai_providers.LABELS,
            user_manager.get_openai_provider(target_id),
            "OpenAI",
            "so",
        )
    else:
        labels, current, kind, code = (
            gemini_providers.LABELS,
            user_manager.get_gemini_provider(target_id),
            "Gemini",
            "sg",
        )
    text = (
        f"**{kind} provider of {_user_display_name(target_id)}** ({target_id})\n"
        f"Current: **{(labels if openai_p else gemini_providers.CHAT_LABELS)[current]}**\n\n"
        "The change applies to their next message. A provider whose key they "
        "lack asks them for it then."
    )
    buttons = [
        tg_compat.callback_button(
            f"✅ {label}" if provider == current else label,
            data=f"{KEYS_CALLBACK_PREFIX}{code}:{target_id}:{provider}",
        )
        for provider, label in labels.items()
    ]
    buttons.append(
        tg_compat.callback_button("⬅ Keys", data=f"{KEYS_CALLBACK_PREFIX}v:{target_id}")
    )
    return text, util.build_menu(buttons, n_cols=1)


async def _resolve_share_target(value: str):
    """(user_id, entity, error) for the recipient VALUE names."""
    entity = None
    if value.startswith("@"):
        try:
            entity = await borg.get_entity(value)
        except Exception:
            return None, None, "That username could not be resolved to a Telegram user."
        if not isinstance(entity, User):
            return (
                None,
                None,
                "That username belongs to a group or channel, not a user.",
            )
        user_id = entity.id
    else:
        try:
            user_id = int(value)
        except ValueError:
            return None, None, "Name the user by numeric ID or @username."
        if not 0 < user_id <= TELEGRAM_SIGNED_ID_MAX:
            return None, None, "The numeric user ID is outside Telegram's range."
        #: No lookup: an id must not reveal who the bot knows, or their name.
    if BOT_ID is not None and user_id == BOT_ID:
        return None, None, "The bot itself cannot use your key."
    if entity is not None and getattr(entity, "bot", False):
        return None, None, "Keys cannot be shared with bots."
    if entity is not None and BOT_ID is not None:
        try:
            llm_db.record_user_profile(
                BOT_ID, user_id, entity.first_name, entity.last_name, entity.username
            )
        except Exception:
            pass
    return user_id, entity, None


async def share_key_handler(event):
    """/shareKey <service> <user>: share one of your keys without revealing it."""
    owner_id = event.sender_id
    service = (event.pattern_match.group(1) or "").strip().lower()
    target = (event.pattern_match.group(2) or "").strip()
    owned = [
        name
        for name in llm_db.API_KEY_CONFIG
        if llm_db.get_api_key(user_id=owner_id, service=name)
    ]
    if not service or not target:
        listing = (
            "Your keys: " + ", ".join(f"`{name}`" for name in owned) + "."
            if owned
            else "You have no API keys to share yet."
        )
        await send_info_message(
            event, f"{KEY_SHARE_USAGE}\n\n{listing}", parse_mode="md"
        )
        return
    if service not in llm_db.API_KEY_CONFIG:
        await send_info_message(
            event, f"Unknown service `{service}`.\n\n{KEY_SHARE_USAGE}", parse_mode="md"
        )
        return
    if service not in owned:
        await send_info_message(
            event,
            f"You have no {_service_name(service)} key of your own to share. "
            "Only your own keys can be shared.",
            parse_mode=None,
        )
        return
    recipient_id, entity, error = await _resolve_share_target(target)
    if error:
        await send_info_message(event, error, parse_mode=None)
        return
    if recipient_id == owner_id:
        await send_info_message(event, "That is you.", parse_mode=None)
        return
    name = (
        _markup_free(_codex_user_name(recipient_id, entity))
        if entity
        else f"user {recipient_id}"
    )
    token = secrets.token_hex(4)
    KEY_SHARE_PENDING[(owner_id, token)] = {
        "service": service,
        "recipient_id": recipient_id,
        "name": name,
    }
    await send_info_message(
        event,
        f"Share your **{_service_name(service)}** key with **{name}** "
        f"({recipient_id})?\n\nOnce they accept, their requests can use it, billed "
        "to you, but they never see the key. You see their approximate usage in /keys, and "
        "can stop sharing there at any time.",
        parse_mode="md",
        buttons=[
            [
                tg_compat.callback_button(
                    "Share", data=f"{KEYS_CALLBACK_PREFIX}s:{token}"
                ),
                tg_compat.callback_button(
                    "Cancel", data=f"{KEYS_CALLBACK_PREFIX}c:{token}"
                ),
            ]
        ],
    )


def _share_recipient_name(share: key_sharing.KeyShare) -> str:
    """The recipient as the owner may see them: by name once they use the key."""
    if key_sharing.share_enabled(
        owner_id=share.owner_id,
        recipient_id=share.recipient_id,
        service=share.service,
    ):
        return _user_display_name(share.recipient_id)
    return f"user {share.recipient_id}"


#: Each offer sends a message to somebody who may not have asked for it.
KEY_OFFERS_PER_DAY = 5
_KEY_OFFERS = guest_util.CallLimiter(
    window_seconds=24 * 3600,
    backend=guest_util.redis_counter_backend(redis_util.get_redis),
)


async def _notify_key_recipient(recipient_id: int, text: str, *, buttons=None) -> bool:
    """Tell RECIPIENT_ID; False for a user the bot cannot write to."""
    try:
        await borg.send_message(
            recipient_id,
            f"{BOT_META_INFO_PREFIX}{text}",
            parse_mode=None,
            buttons=buttons,
        )
    except Exception as exc:
        logger.info(f"Could not notify key-share recipient {recipient_id}: {exc}")
        return False
    return True


async def _edit_keys_message(event, text: str, buttons) -> None:
    try:
        await event.edit(
            f"{BOT_META_INFO_PREFIX}{text}", parse_mode="md", buttons=buttons
        )
    except errors.rpcerrorlist.MessageNotModifiedError:
        pass


async def _keys_press_handler(event, data: str):
    """Buttons of /keys, /shareKey and .keys."""
    parts = data.split(":")
    action = parts[0]
    if action == "no":
        await event.answer()
        return
    if action in ("s", "c") and len(parts) == 2:
        pending = KEY_SHARE_PENDING.pop((event.sender_id, parts[1]), None)
        if pending is None:
            await event.answer("This confirmation is stale.", alert=True)
            return
        if action == "c":
            await event.edit(f"{BOT_META_INFO_PREFIX}Not shared.", buttons=None)
            return
        service, recipient_id = pending["service"], pending["recipient_id"]
        if not llm_db.get_api_key(user_id=event.sender_id, service=service):
            await event.answer("You no longer have that key.", alert=True)
            return
        if not await _KEY_OFFERS.allow(
            f"keyoffer:{event.sender_id}", limit=KEY_OFFERS_PER_DAY
        ):
            await event.edit(
                f"{BOT_META_INFO_PREFIX}Not shared: you can offer keys "
                f"{KEY_OFFERS_PER_DAY} times a day. Please try again tomorrow.",
                buttons=None,
                parse_mode=None,
            )
            return
        if not key_sharing.share_key(
            owner_id=event.sender_id, recipient_id=recipient_id, service=service
        ):
            await event.edit(
                f"{BOT_META_INFO_PREFIX}You already share this key with them. "
                "Manage it in /keys.",
                buttons=None,
                parse_mode=None,
            )
            return
        source_data = f"{recipient_id}:{service}:" + _source_code(
            key_sharing.token_for(key_sharing.SHARE, event.sender_id)
        )
        await _notify_key_recipient(
            recipient_id,
            f"{_user_display_name(event.sender_id)} ({event.sender_id}) offers you "
            f"their {_service_name(service)} API key. If you accept, your requests "
            "can use it without you seeing it; /keys shows where it sits among "
            "your keys.\n\n"
            "Requests on it, with your messages and files, run on their account, "
            "so they may be able to read them there. Accept only from someone you "
            "trust. Until then the key is not used.",
            buttons=[
                [
                    tg_compat.callback_button(
                        label, data=f"{KEYS_CALLBACK_PREFIX}{code}:{source_data}"
                    )
                ]
                for label, code in (("Use this key", "u"), ("Don't use this key", "d"))
            ],
        )
        await event.edit(
            f"{BOT_META_INFO_PREFIX}Your {_service_name(service)} key is offered to "
            f"{pending['name']}. They use it once they accept. If they got no "
            "message from me, they have to start this bot first, and can then turn "
            "the key on in /keys. Manage it in /keys.",
            buttons=None,
            parse_mode=None,
        )
        return
    try:
        target_id = int(parts[1])
    except (IndexError, ValueError):
        await event.answer("Unknown button.", alert=True)
        return
    if not await _may_manage_keys(event, target_id):
        await event.answer(ADMIN_ONLY_COMMAND_IGNORED, alert=True)
        return
    admin_view = target_id != event.sender_id
    if action == "v":
        text, buttons = _keys_panel(target_id, viewer_id=event.sender_id)
        if admin_view:
            text += _admin_provider_lines(target_id)
            buttons = (buttons or []) + _admin_provider_buttons(target_id)
        await _edit_keys_message(event, text, buttons)
        await event.answer()
        return
    if action in ("o", "m", "t", "d", "u") and len(parts) >= 3:
        service = parts[2]
        if service not in llm_db.API_KEY_CONFIG:
            await event.answer("Unknown service.", alert=True)
            return
        found = _key_sources(target_id, service)
        if action in ("m", "t", "d", "u"):
            source = _source_by_code(found, parts[3]) if len(parts) >= 4 else None
            delta = parts[4] if len(parts) == 5 else None
            if source is None or (action == "m" and delta not in ("-1", "1")):
                await event.answer("This list changed; reopen it.", alert=True)
                return
            if action == "m":
                key_sharing.move_source(
                    user_id=target_id,
                    service=service,
                    token=source.token,
                    delta=int(delta),
                    current=[item.token for item in found],
                )
            elif action == "t":
                key_sharing.toggle_source(
                    user_id=target_id, service=service, token=source.token
                )
            else:
                key_sharing.set_source_enabled(
                    user_id=target_id,
                    service=service,
                    token=source.token,
                    enabled=action == "u",
                )
        text, buttons = _key_order_panel(target_id, service, viewer_id=event.sender_id)
        await _edit_keys_message(event, text, buttons)
        await event.answer()
        return
    if action in ("po", "pg", "so", "sg"):
        if not admin_view and not await _codex_users_admin(event):
            await event.answer(ADMIN_ONLY_COMMAND_IGNORED, alert=True)
            return
        openai_p = action in ("po", "so")
        labels = openai_providers.LABELS if openai_p else gemini_providers.LABELS
        if action in ("so", "sg"):
            choice = parts[2] if len(parts) == 3 else None
            if choice not in labels:
                await event.answer("Unknown provider.", alert=True)
                return
            if openai_p:
                user_manager.set_openai_provider(target_id, choice)
            else:
                user_manager.set_gemini_provider(target_id, choice)
        await _edit_keys_message(
            event,
            *_admin_provider_panel(target_id, openai_p=openai_p),
        )
        await event.answer()
        return
    if action == "r" and len(parts) == 4 and parts[3].isdigit():
        service, recipient_id = parts[2], int(parts[3])
        in_use = key_sharing.share_enabled(
            owner_id=target_id, recipient_id=recipient_id, service=service
        )
        if (
            key_sharing.revoke_share(
                owner_id=target_id, recipient_id=recipient_id, service=service
            )
            and in_use
        ):
            await _notify_key_recipient(
                recipient_id,
                f"{_user_display_name(target_id)} stopped sharing their "
                f"{_service_name(service)} API key with you.",
            )
        text, buttons = _keys_panel(target_id, viewer_id=event.sender_id)
        if admin_view:
            text += _admin_provider_lines(target_id)
            buttons = (buttons or []) + _admin_provider_buttons(target_id)
        await _edit_keys_message(event, text, buttons)
        await event.answer("Sharing stopped.")
        return
    await event.answer("Unknown button.", alert=True)


CODEX_USERS_PAGE_SIZE = 8
CODEX_USERS_DIALOG_SCAN_LIMIT = 500
CODEX_USERS_CALLBACK_PREFIX = "cu:"
CODEX_USERS_ADD_PENDING = {}
TELEGRAM_SIGNED_ID_MAX = 2**63 - 1
TELEGRAM_TEXT_UTF16_LIMIT = 4096
CODEX_USERS_PAYLOAD_MARGIN = 32
#: The settings of the Transcribe bot, which `/codexUsers` shows and changes.
STT_PREFERENCES = stt_preferences.SttPreferences()


class CodexUserRequestedPeer(bot_util.UserMessage):
    """Deliver requested-user service messages through NewMessage.Event."""

    @classmethod
    def build(cls, update, others=None, self_id=None):
        if (
            isinstance(update, UpdateNewMessage)
            and isinstance(update.message, MessageService)
            and isinstance(update.message.action, MessageActionRequestedPeerSentMe)
        ):
            return cls.Event(update.message)


def _codex_user_picker_markup(button_id: int):
    return tg_compat.reply_keyboard(
        [
            [
                tg_compat.request_peer_button(
                    "Choose user",
                    button_id=button_id,
                    peer_type=RequestPeerTypeUser(bot=False),
                    max_quantity=1,
                )
            ],
            [tg_compat.text_button("Cancel")],
        ],
        resize=True,
        single_use=True,
    )


def _random_signed32() -> int:
    value = secrets.randbits(32)
    return value - 2**32 if value >= 2**31 else value


def _truncate_utf16(value: str, limit: int, *, suffix: str = "…") -> str:
    if len(value.encode("utf-16-le")) // 2 <= limit:
        return value
    suffix_units = len(suffix.encode("utf-16-le")) // 2
    result = []
    used = 0
    for character in value:
        units = len(character.encode("utf-16-le")) // 2
        if used + units + suffix_units > limit:
            break
        result.append(character)
        used += units
    return "".join(result) + suffix


def _html_dynamic(value, limit: int = 180) -> str:
    return html.escape(_truncate_utf16(str(value), limit), quote=False)


def _bold_dynamic(value, limit: int = 180) -> str:
    return f"<b>{_html_dynamic(value, limit)}</b>"


def _format_local(value: datetime, *, timezone_name: str = DISPLAY_TIMEZONE) -> str:
    """An absolute time in the timezone the bot presents times in."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(pytz.timezone(timezone_name)).strftime("%Y-%m-%d %H:%M %Z")


def _format_relative(value: datetime, *, now: Optional[datetime] = None) -> str:
    """A coarse `in 4 days, 6 hours`, keeping only the two largest units."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    seconds = int((value - (now or datetime.now(timezone.utc))).total_seconds())
    if seconds <= 0:
        return "now"
    parts = []
    for label, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        count, seconds = divmod(seconds, size)
        if count:
            parts.append(f"{count} {label}{'s' if count != 1 else ''}")
    return "in " + ", ".join(parts[:2] or ["less than a minute"])


def _md_code(value, limit: int = 120) -> str:
    """One inline-code span from untrusted text; backticks cannot escape it."""
    return f"`{_truncate_utf16(str(value).replace('`', chr(39)), limit)}`"


def _format_utc(value: datetime, format_string: str = "%Y-%m-%d %H:%M UTC") -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime(format_string)


def _bounded_panel_text(text: str) -> str:
    """Keep generated Telegram HTML safely below its UTF-16 message limit."""
    # Reserve room for BOT_META_INFO_PREFIX, which the sending wrapper prepends.
    content_limit = TELEGRAM_TEXT_UTF16_LIMIT - 64
    plain = html.unescape(re.sub(r"<[^>]+>", "", text))
    if len(plain.encode("utf-16-le")) // 2 <= content_limit:
        return text
    # Dynamic fields are bounded before escaping, so this is only a final guard.
    return html.escape(_truncate_utf16(plain, content_limit), quote=False)


def _profile_display_name(profile, user_id: int) -> str:
    if profile is None:
        return str(user_id)
    name = " ".join(
        part for part in (profile.first_name, profile.last_name) if part
    ).strip()
    return name or (f"@{profile.username}" if profile.username else str(user_id))


def _profile_from_entity(user_id: int, entity):
    if entity is None:
        return None
    return llm_db.UserProfile(
        bot_id=BOT_ID or 0,
        user_id=user_id,
        first_name=getattr(entity, "first_name", None),
        last_name=getattr(entity, "last_name", None),
        username=getattr(entity, "username", None),
        private_contact_at=None,
    )


def _codex_user_ids(config) -> list[int]:
    """Return all configured roster IDs, including disabled personal grants."""
    if not config.valid:
        return []
    return [user.id for user in llm_chat_config.configured_users(config)]


async def _codex_user_entity(user_id: int):
    try:
        entity = await borg.get_entity(user_id)
        if getattr(entity, "id", None) != user_id:
            return None
        if getattr(entity, "is_self", False) or getattr(entity, "bot", False):
            return entity
        if not hasattr(entity, "first_name"):
            return None
        if BOT_ID is not None:
            try:
                llm_db.record_user_profile(
                    BOT_ID,
                    user_id,
                    getattr(entity, "first_name", None),
                    getattr(entity, "last_name", None),
                    getattr(entity, "username", None),
                )
            except Exception:
                pass
        return entity
    except Exception:
        if BOT_ID is None:
            return None
        try:
            return llm_db.get_user_profile(BOT_ID, user_id)
        except Exception:
            return None


def _entity_is_bot_admin(user_id: int, entity) -> bool:
    if util.is_admin_by_id(user_id):
        return True
    if entity is None:
        return False
    return bool(
        getattr(entity, "is_self", False)
        or getattr(entity, "bot", False)
        or getattr(entity, "id", user_id) in util.admins
    )


async def _backfill_codex_user_contacts(user_ids) -> dict[int, llm_db.UserProfile]:
    """Record positive private-dialog evidence for configured users, if available."""
    if IS_BOT is not True or not isinstance(BOT_ID, int) or BOT_ID <= 0:
        return {}
    pending = {
        user_id
        for user_id in user_ids
        if isinstance(user_id, int)
        and user_id > 0
        and user_id != BOT_ID
        and not util.is_admin_by_id(user_id)
    }
    if not pending:
        return {}

    profiles = {}
    try:
        # folder=None includes archived dialogs. The finite limit keeps a panel
        # refresh from walking an unbounded account history or hitting long
        # flood waits; anything not positively found remains unknown.
        async for dialog in borg.iter_dialogs(
            limit=CODEX_USERS_DIALOG_SCAN_LIMIT,
            folder=None,
        ):
            entity = getattr(dialog, "entity", None)
            user_id = getattr(entity, "id", None)
            if (
                user_id not in pending
                or not getattr(dialog, "is_user", False)
                or not isinstance(entity, User)
                or getattr(entity, "is_self", False)
                or getattr(entity, "bot", False)
                or _entity_is_bot_admin(user_id, entity)
            ):
                continue
            try:
                profile = llm_db.record_user_profile(
                    BOT_ID,
                    user_id,
                    getattr(entity, "first_name", None),
                    getattr(entity, "last_name", None),
                    getattr(entity, "username", None),
                    private_contact_at=datetime.now(timezone.utc),
                )
            except Exception:
                continue
            profiles[user_id] = profile
            pending.remove(user_id)
            if not pending:
                break
    except Exception:
        pass
    return profiles


async def _codex_users_admin(event) -> bool:
    """Authorize from the callback/message sender, never from the chat."""
    return await util.isAdmin(event)


def _codex_user_name(user_id: int, entity) -> str:
    if entity is None:
        return str(user_id)
    name = " ".join(
        part
        for part in (
            getattr(entity, "first_name", None),
            getattr(entity, "last_name", None),
        )
        if part
    ).strip()
    if not name and getattr(entity, "username", None):
        name = f"@{entity.username}"
    return name or str(user_id)


async def _eligible_codex_users(config):
    if not config.valid:
        return []
    users = []
    profiles = {}
    for configured_user in llm_chat_config.configured_users(config):
        entity = await _codex_user_entity(configured_user.id)
        if not _entity_is_bot_admin(configured_user.id, entity):
            telegram_name = _codex_user_name(configured_user.id, entity)
            profile = None
            if BOT_ID is not None:
                try:
                    profile = llm_db.get_user_profile(BOT_ID, configured_user.id)
                except Exception:
                    pass
            profiles[configured_user.id] = profile
            users.append(
                (
                    configured_user,
                    configured_user.name or telegram_name,
                    user_manager.get_prefs(configured_user.id).model,
                    telegram_name,
                    getattr(entity, "username", None),
                )
            )
    unknown_ids = {
        configured_user.id
        for configured_user, *_ in users
        if (
            profiles[configured_user.id] is None
            or profiles[configured_user.id].private_contact_at is None
        )
    }
    profiles.update(await _backfill_codex_user_contacts(unknown_ids))
    return [
        user
        + (
            (
                profiles[user[0].id].private_contact_at
                if profiles[user[0].id] is not None
                else None
            ),
        )
        for user in users
    ]


async def _eligible_codex_target(target_id: int, config):
    if not config.valid:
        return False, None
    configured_user = next(
        (
            user
            for user in llm_chat_config.configured_users(config)
            if user.id == target_id
        ),
        None,
    )
    if configured_user is None:
        return False, None
    entity = await _codex_user_entity(target_id)
    if _entity_is_bot_admin(target_id, entity):
        return False, entity
    return True, (configured_user, entity)


def _codex_users_model_choices() -> dict[str, str]:
    choices = dict(MODEL_CHOICES)
    choices.update(CODEX_MODEL_CHOICES)
    return choices


def _codex_users_model_token(model_id: str) -> str:
    return hashlib.sha256(model_id.encode("utf-8")).hexdigest()[:16]


def _codex_users_model_from_token(token: str) -> Optional[str]:
    matches = [
        model_id
        for model_id in _codex_users_model_choices()
        if _codex_users_model_token(model_id) == token
    ]
    return matches[0] if len(matches) == 1 else None


def _codex_users_model_callback_data(target_id: int, key: str) -> str:
    level = _reasoning_menu_key_level(key)
    if level is not None:
        return f"cu:r:{target_id}:{level}"
    return f"cu:m:{target_id}:{_codex_users_model_token(key)}"


def _utf16_units(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def _codex_users_key_names(user_id: int) -> tuple[str, ...]:
    """Return provider labels from the metadata-only query, never key values."""
    try:
        metadata = llm_db.get_api_key_metadata(user_id)
    except Exception:
        return ()
    if not metadata:
        return ()

    provider_names = {
        "gemini": "Gemini",
        "openrouter": "OpenRouter",
        "deepseek": "DeepSeek",
        "mistral": "Mistral",
    }
    names = []
    for item in metadata:
        service = str(item.service)
        if service.lower() == "pioneer":
            continue
        name = provider_names.get(service.lower(), service)
        if name not in names:
            names.append(name)
    return tuple(names)


def _on_off(enabled: bool) -> str:
    return "on" if enabled else "off"


def _codex_user_overview_entry(user, *, fallback: bool = False) -> str:
    configured_user, name, model, telegram_name, username, contact_at = user
    dynamic_limit = 32 if fallback else 64
    model_limit = 48 if fallback else 80
    codex_state = "on" if configured_user.codex_enabled else "off"
    if configured_user.imagegen_enabled and not configured_user.codex_enabled:
        image_state = "paused"
    else:
        image_state = "on" if configured_user.imagegen_enabled else "off"

    numeric_identity = str(configured_user.id)
    if name == numeric_identity:
        lines = [f"• <code>{configured_user.id}</code>"]
    else:
        lines = [
            f"• {_bold_dynamic(name, dynamic_limit)} · <code>{configured_user.id}</code>"
        ]
    identity_parts = []
    if (
        configured_user.name
        and telegram_name != numeric_identity
        and configured_user.name != telegram_name
    ):
        identity_parts.append(f"TG: {_bold_dynamic(telegram_name, dynamic_limit)}")
    if username and f"@{username}" != telegram_name:
        identity_parts.append(_bold_dynamic("@" + username, 24 if fallback else 40))
    if identity_parts:
        lines.append("  " + " · ".join(identity_parts))
    lines.append(
        f"  {_html_dynamic(_model_display_name(model), model_limit)}"
        f" · Codex {codex_state} · Images {image_state}"
        f" · Transcribe {_on_off(configured_user.may(llm_chat_config.STT_CAPABILITY))}"
    )
    if contact_at is not None:
        lines.append("  Contact: Started")
    key_names = _codex_users_key_names(configured_user.id)
    if key_names:
        lines.append(
            "  Keys: "
            + ", ".join(_html_dynamic(provider, 32) for provider in key_names)
        )
    return "\n".join(lines)


def _codex_users_page_text(entries, page: int, page_count: int) -> str:
    header = "<b>Codex users</b>"
    if page_count > 1:
        header += f" · Page {page + 1}/{page_count}"
    if not entries:
        return header + "\n\nNo eligible explicit users are configured."
    return (
        header
        + "\n\n"
        + "\n\n".join(entry_text for _, entry_text in entries)
    )


def _codex_users_overview_pages(users):
    """Build complete pages bounded by both user count and Telegram payload size."""
    if not users:
        return [[]]

    # Page count can never exceed user count. Reserving its widest possible
    # indicator makes the greedy split safe before the actual count is known.
    widest_page = str(len(users))
    worst_header = f"<b>Codex users</b> · Page {widest_page}/{widest_page}"

    def fits(entries) -> bool:
        candidate = (
            worst_header
            + "\n\n"
            + "\n\n".join(entry_text for _, entry_text in entries)
        )
        return (
            _utf16_units(BOT_META_INFO_PREFIX + candidate) + CODEX_USERS_PAYLOAD_MARGIN
            <= TELEGRAM_TEXT_UTF16_LIMIT
        )

    pages = []
    current = []
    for user in users:
        record = (user, _codex_user_overview_entry(user))
        if current and (
            len(current) >= CODEX_USERS_PAGE_SIZE or not fits(current + [record])
        ):
            pages.append(current)
            current = []
        if not fits([record]):
            record = (user, _codex_user_overview_entry(user, fallback=True))
        if not fits([record]):
            configured_user = user[0]
            record = (user, f"• <code>{configured_user.id}</code>")
        current.append(record)
    if current:
        pages.append(current)
    return pages


def _codex_users_user_buttons(users, page: int, *, pages=None, extra_buttons=()):
    if pages is None:
        pages = [
            users[start : start + CODEX_USERS_PAGE_SIZE]
            for start in range(0, len(users), CODEX_USERS_PAGE_SIZE)
        ] or [[]]
    page_count = len(pages)
    page = min(max(page, 0), page_count - 1)
    buttons = [
        tg_compat.callback_button(
            _truncate_utf16(f"{name} ({configured_user.id})", 48),
            data=f"cu:u:{configured_user.id}",
        )
        for configured_user, name, *_ in pages[page]
    ]
    if page_count > 1:
        if page:
            buttons.append(tg_compat.callback_button("⬅️", data=f"cu:p:{page - 1}"))
        buttons.append(
            tg_compat.callback_button(f"{page + 1}/{page_count}", data=b"cu:no")
        )
        if page + 1 < page_count:
            buttons.append(tg_compat.callback_button("➡️", data=f"cu:p:{page + 1}"))
    buttons.append(tg_compat.callback_button("＋ Add user", data="cu:add"))
    buttons.extend(extra_buttons)
    return util.build_menu(buttons, n_cols=2), page, page_count


def _admin_share_button(viewer_id: int):
    """The `/codexUsers` switch for sharing VIEWER_ID's OpenAI key with Codex users."""
    policy = key_sharing.admin_share_policy("openai")
    if policy is None or not policy.enabled:
        label = "🔑 Share my OpenAI key: off"
    elif policy.owner_id == viewer_id:
        label = "🔑 Share my OpenAI key: on"
    else:
        label = _truncate_utf16(
            f"🔑 OpenAI key of {_user_display_name(policy.owner_id)} shared", 48
        )
    return tg_compat.callback_button(label, data="cu:sh")


async def _toggle_admin_share(event) -> str:
    """Flip the admin OpenAI share for the pressing admin; returns feedback."""
    viewer_id = event.sender_id
    policy = key_sharing.admin_share_policy("openai")
    if policy is not None and policy.enabled and policy.owner_id == viewer_id:
        key_sharing.set_admin_share_policy(
            service="openai", owner_id=viewer_id, enabled=False
        )
        return "Your OpenAI key is no longer shared with Codex users."
    if not llm_db.get_api_key(user_id=viewer_id, service="openai"):
        raise _PanelRefusal("Set your OpenAI key with /setOpenAIKey first.")
    key_sharing.set_admin_share_policy(
        service="openai", owner_id=viewer_id, enabled=True
    )
    return "Your OpenAI key is now shared with Codex users."


class _PanelRefusal(Exception):
    """A panel button that cannot act; the message is shown as an alert."""


#: The admin share override a detail-panel press moves to.
ADMIN_SHARE_NEXT_MODE = {
    key_sharing.FOLLOW: key_sharing.ON,
    key_sharing.ON: key_sharing.OFF,
    key_sharing.OFF: key_sharing.FOLLOW,
}
ADMIN_SHARE_MODE_LABELS = {
    key_sharing.FOLLOW: "follows Codex grant",
    key_sharing.ON: "always on",
    key_sharing.OFF: "always off",
}


def _admin_share_user_text(target_id: int, *, codex_enabled: bool) -> str:
    mode = key_sharing.admin_share_override(service="openai", user_id=target_id)
    applies = key_sharing.admin_share_applies(
        service="openai", user_id=target_id, codex_access=codex_enabled
    )
    return (
        f"Admin OpenAI share: {ADMIN_SHARE_MODE_LABELS[mode]} "
        f"({'reaches them' if applies else 'does not reach them'})"
    )


async def _show_codex_users(event, *, page: int = 0, edit: bool = False):
    config = llm_chat_config.load_config()
    if not config.valid:
        text = "The LLM chat access configuration is invalid; no users were shown."
        if edit:
            await event.edit(
                f"{BOT_META_INFO_PREFIX}{text}", buttons=None, parse_mode=None
            )
        else:
            await send_info_message(event, text, parse_mode=None)
        return
    users = await _eligible_codex_users(config)
    overview_pages = _codex_users_overview_pages(users)
    button_pages = [[user for user, _ in entries] for entries in overview_pages]
    buttons, page, page_count = _codex_users_user_buttons(
        users,
        page,
        pages=button_pages,
        extra_buttons=[_admin_share_button(getattr(event, "sender_id", None))],
    )
    text = _codex_users_page_text(overview_pages[page], page, page_count)
    assert (
        _utf16_units(BOT_META_INFO_PREFIX + text) + CODEX_USERS_PAYLOAD_MARGIN
        <= TELEGRAM_TEXT_UTF16_LIMIT
    )
    if edit:
        await event.edit(
            f"{BOT_META_INFO_PREFIX}{text}", buttons=buttons, parse_mode="html"
        )
    else:
        await send_info_message(event, text, buttons=buttons, parse_mode="html")


def _codex_user_access_text(configured_user) -> str:
    codex_state = "on" if configured_user.codex_enabled else "off"
    if configured_user.imagegen_enabled and not configured_user.codex_enabled:
        image_state = "paused while Codex grant is off"
    else:
        image_state = "on" if configured_user.imagegen_enabled else "off"
    stt_state = _on_off(configured_user.may(llm_chat_config.STT_CAPABILITY))
    if configured_user.stt_enabled is None:
        stt_state += " (follows the Codex grant)"
    return (
        f"Personal Codex grant: {codex_state}\n"
        f"Personal image grant: {image_state}\n"
        f"Codex in Transcribe: {stt_state}"
    )


def _stt_provider_usable(configured_user, provider: str) -> bool:
    """Whether CONFIGURED_USER can transcribe with PROVIDER without a new key."""
    user_id = configured_user.id
    if provider != stt_providers.OPENAI:
        return bool(llm_db.get_api_key(user_id=user_id, service=provider))
    if STT_PREFERENCES.openai_backend(user_id) == openai_providers.CHATGPT_PLAN:
        return chatgpt_plan.linked(user_id)
    codex_access = configured_user.may(llm_chat_config.STT_CAPABILITY)
    return codex_access or bool(
        key_sharing.chain(
            user_id, "openai", codex_access=codex_access, own_key=_own_api_key
        )
    )


def _codex_user_stt_text(configured_user) -> str:
    """The Transcribe bot's settings of CONFIGURED_USER, as HTML lines."""
    user_id = configured_user.id
    provider = STT_PREFERENCES.provider(user_id)
    choice = STT_PREFERENCES.model(user_id)
    model = (
        stt_models.AUTO_LABEL
        if choice == stt_models.AUTO
        else stt_models.label_for(choice)
    )
    lines = [f"Provider: {_html_dynamic(stt_providers.PROVIDERS[provider].label)}"]
    if provider == stt_providers.OPENAI:
        backend = STT_PREFERENCES.openai_backend(user_id)
        lines.append(f"GPT runs on: {openai_providers.LABELS[backend]}")
    lines.append(f"Model: {_html_dynamic(model)}")
    if not _stt_provider_usable(configured_user, provider):
        lines.append("⚠️ They have no key for this provider, so the bot asks for one.")
    return "\n".join(lines)


def _use_gpt_if_no_key(configured_user) -> bool:
    """Moves CONFIGURED_USER's transcriptions to GPT if they cannot run now."""
    if _stt_provider_usable(
        configured_user, STT_PREFERENCES.provider(configured_user.id)
    ):
        return False
    STT_PREFERENCES.set_provider(configured_user.id, stt_providers.OPENAI)
    return True


def _codex_user_stt_buttons(configured_user) -> list:
    """The rows of the Transcribe panel: providers, models, GPT backends."""
    user_id = configured_user.id
    provider = STT_PREFERENCES.provider(user_id)

    def button(label: str, data: str, *, current: bool):
        return tg_compat.callback_button(
            f"✅ {label}" if current else label, data=f"cu:{data}"
        )

    rows = []
    for value, spec in stt_providers.PROVIDERS.items():
        if value == stt_providers.ANTIGRAVITY:
            #: It runs on an admin's own Google plan.
            continue
        label = spec.label
        if not _stt_provider_usable(configured_user, value):
            label += " · no key"
        rows.append(
            [button(label, f"sp:{user_id}:{value}", current=value == provider)]
        )
    if provider == stt_providers.OPENAI:
        backend = STT_PREFERENCES.openai_backend(user_id)
        for value in stt_providers.OPENAI_BACKEND_CHOICES:
            if value == openai_providers.CHATGPT_PLAN and not (
                value == backend or chatgpt_plan.linked(user_id)
            ):
                continue
            rows.append(
                [
                    button(
                        f"On {openai_providers.LABELS[value]}",
                        f"sb:{user_id}:{value}",
                        current=value == backend,
                    )
                ]
            )
    current_slug = stt_models.slug_for_choice(STT_PREFERENCES.model(user_id))
    rows += util.build_menu(
        [
            button(
                f"🎙 {label}",
                f"sm:{user_id}:{provider}:{slug}",
                current=slug == current_slug,
            )
            for slug, label in stt_providers.model_options(provider).items()
        ],
        n_cols=2,
    )
    rows.append(
        [tg_compat.callback_button("⬅️ Back to user", data=f"cu:u:{user_id}")]
    )
    return rows


async def _show_codex_user_stt(event, target_id: int) -> bool:
    """TARGET_ID's Transcribe settings, in the message of the panel."""
    config = llm_chat_config.load_config()
    eligible, target = await _eligible_codex_target(target_id, config)
    if not eligible:
        return False
    configured_user, entity = target
    name = configured_user.name or _codex_user_name(target_id, entity)
    text = (
        f"<b>Transcribe settings of {_html_dynamic(name, 180)}</b> ({target_id})\n\n"
        f"{_codex_user_stt_text(configured_user)}\n\n"
        "A change applies to their next file. Each provider keeps its own model (🎙)."
    )
    try:
        await event.edit(
            f"{BOT_META_INFO_PREFIX}{text}",
            buttons=_codex_user_stt_buttons(configured_user),
            parse_mode="html",
        )
    except errors.rpcerrorlist.MessageNotModifiedError:
        pass
    return True


async def _codex_users_stt_press(event, parts: list) -> str:
    """Applies a button of the Transcribe panel; returns the feedback.

    PARTS is `cu:sp:USER:PROVIDER`, `cu:sb:USER:BACKEND` or
    `cu:sm:USER:PROVIDER:MODEL_SLUG`, split. Raises ValueError for a button that
    is not offered, and `stt_preferences.PreferencesError` when saving failed.
    """
    action, target_id, value = parts[1], int(parts[2]), parts[3]
    config = llm_chat_config.load_config()
    eligible, _ = await _eligible_codex_target(target_id, config)
    if not eligible or value == stt_providers.ANTIGRAVITY:
        raise ValueError
    if action == "sp" and len(parts) == 4:
        STT_PREFERENCES.set_provider(target_id, value)
        return f"Transcribe provider: {stt_providers.PROVIDERS[value].label}"
    elif action == "sb" and len(parts) == 4:
        STT_PREFERENCES.set_openai_backend(target_id, value)
        return f"GPT transcription runs on: {openai_providers.LABELS[value]}"
    elif action == "sm" and len(parts) == 5:
        slug = parts[4]
        if (
            value != STT_PREFERENCES.provider(target_id)
            or slug not in stt_providers.model_options(value)
        ):
            raise ValueError
        model = stt_models.model_for_slug(slug)
        STT_PREFERENCES.set_model(
            target_id, stt_models.AUTO if model is None else model.model_id
        )
        label = stt_models.AUTO_LABEL if model is None else model.label
        return f"Transcribe model: {label}"
    else:
        raise ValueError


async def _show_codex_user_detail(
    event, target_id: int, *, edit: bool = False, reply_to=True
):
    config = llm_chat_config.load_config()
    eligible, target = await _eligible_codex_target(target_id, config)
    if not eligible:
        return False
    configured_user, entity = target
    current = user_manager.get_prefs(target_id).model
    telegram_name = _codex_user_name(target_id, entity)
    name = configured_user.name or telegram_name
    try:
        profile = (
            llm_db.get_user_profile(BOT_ID, target_id) if BOT_ID is not None else None
        )
    except Exception:
        profile = None
    if profile is None or profile.private_contact_at is None:
        profile = (await _backfill_codex_user_contacts({target_id})).get(
            target_id, profile
        )
    codex_action = "Disable" if configured_user.codex_enabled else "Enable"
    image_action = "Disable" if configured_user.imagegen_enabled else "Enable"
    stt_enabled = configured_user.may(llm_chat_config.STT_CAPABILITY)
    buttons = util.build_menu(
        [
            tg_compat.callback_button(
                f"{codex_action} Codex",
                data=f"cu:a:{target_id}:c:{int(not configured_user.codex_enabled)}",
            ),
            tg_compat.callback_button(
                f"{image_action} images",
                data=f"cu:a:{target_id}:i:{int(not configured_user.imagegen_enabled)}",
            ),
            tg_compat.callback_button(
                f"{'Disable' if stt_enabled else 'Enable'} in Transcribe",
                data=f"cu:a:{target_id}:t:{int(not stt_enabled)}",
            ),
            tg_compat.callback_button("🎙 Transcribe", data=f"cu:st:{target_id}"),
            tg_compat.callback_button("Model / effort", data=f"cu:models:{target_id}"),
            tg_compat.callback_button(
                "OpenAI share: "
                + ADMIN_SHARE_MODE_LABELS[
                    key_sharing.admin_share_override(
                        service="openai", user_id=target_id
                    )
                ],
                data=f"cu:so:{target_id}",
            ),
            tg_compat.callback_button(
                "Keys / providers", data=f"{KEYS_CALLBACK_PREFIX}v:{target_id}"
            ),
            tg_compat.callback_button("⬅ Users", data="cu:p:0"),
        ],
        n_cols=2,
    )
    identity_lines = [f"<b>{_html_dynamic(name, 180)}</b>"]
    if configured_user.name and configured_user.name != telegram_name:
        identity_lines.append(
            f"Configured label: {_bold_dynamic(configured_user.name)}"
        )
        identity_lines.append(f"Telegram name: {_bold_dynamic(telegram_name)}")
    username = getattr(entity, "username", None)
    if username and f"@{username}" != telegram_name:
        identity_lines.append(f"Username: {_bold_dynamic('@' + username)}")
    identity_lines.append(f"Numeric ID: {target_id}")
    contact_at = profile.private_contact_at if profile is not None else None
    contact = (
        "Unknown — no private contact recorded" if contact_at is None else "Started"
    )

    try:
        metadata = llm_db.get_api_key_metadata(target_id)
    except Exception:
        metadata = None
    if metadata:
        key_lines = []
        for item in metadata:
            if item.last_set_at is None:
                set_text = "Set date unknown"
            else:
                set_text = _format_utc(item.last_set_at)
            key_lines.append(f"• {_html_dynamic(item.service, 60)} — {set_text}")
        keys_text = "\n".join(key_lines)
    else:
        keys_text = (
            "API-key metadata unavailable"
            if metadata is None
            else "No personal API keys"
        )

    model_text = f"Personal default: {_html_dynamic(_model_display_name(current), 180)}"
    reasoning = _think_menu_state(
        event.chat_id,
        target_id,
        scope=REASONING_SCOPE_PERSONAL,
        model=current,
    )
    if reasoning.spec.supports_reasoning_p():
        model_text += "\nPersonal reasoning: " + _html_dynamic(
            reasoning.options[reasoning.current_value], 180
        )

    model_text += (
        "\nGPT provider: "
        + openai_providers.LABELS[user_manager.get_openai_provider(target_id)]
        + "\nGemini provider: "
        + gemini_providers.CHAT_LABELS[user_manager.get_gemini_provider(target_id)]
    )

    text = (
        "<b>Identity</b>\n" + "\n".join(identity_lines) + f"\nBot contact: {contact}"
        f"\n\n<b>Model</b>\n{model_text}"
        f"\n\n<b>Transcribe bot</b>\n{_codex_user_stt_text(configured_user)}"
        f"\n\n<b>Access</b>\n{_codex_user_access_text(configured_user)}"
        f"\n{_admin_share_user_text(target_id, codex_enabled=configured_user.codex_enabled)}"
        f"\n\n<b>API keys</b>\n{keys_text}"
        f"\n\n<b>Usage, last {key_usage.DEFAULT_DAYS} days (approximate)</b>\n"
        f"{_codex_user_usage_text(target_id)}"
    )
    if not configured_user.codex_enabled and codex_util.is_codex_model(current):
        text += f"\nUntil Codex is on, fallback model: {_html_dynamic(_model_display_name(DEFAULT_MODEL))}"
    text += "\n\nChat model overrides take precedence."
    text = _bounded_panel_text(text)
    if edit:
        try:
            await event.edit(
                f"{BOT_META_INFO_PREFIX}{text}", buttons=buttons, parse_mode="html"
            )
        except errors.rpcerrorlist.MessageNotModifiedError:
            pass
    else:
        await send_info_message(
            event, text, buttons=buttons, parse_mode="html", reply_to=reply_to
        )
    return True


async def _show_codex_user_models(event, target_id: int, *, edit: bool = False):
    config = llm_chat_config.load_config()
    eligible, target = await _eligible_codex_target(target_id, config)
    if not eligible:
        return False
    configured_user, entity = target
    menu = _build_model_menu(
        event.chat_id,
        target_id,
        scope=REASONING_SCOPE_PERSONAL,
        admin_p=False,
        codex_p=True,
    )
    current = menu.current_value
    buttons = _model_menu_buttons(
        menu,
        callback_data=lambda key: _codex_users_model_callback_data(target_id, key),
        model_label=lambda model_id, _: _truncate_utf16(model_id, 78),
    )
    buttons.append(
        tg_compat.callback_button("⬅️ Back to user", data=f"cu:u:{target_id}")
    )
    name = configured_user.name or _codex_user_name(target_id, entity)
    text = (
        f"{_bold_dynamic(name)} ({target_id})\n"
        f"Personal default: {_html_dynamic(current)}\n"
        "Choose a new personal default. The 🧠 buttons set personal reasoning "
        "for the selected model."
    )
    if edit:
        await event.edit(
            f"{BOT_META_INFO_PREFIX}{text}",
            buttons=util.build_menu(buttons, n_cols=2),
            parse_mode="html",
        )
    else:
        await send_info_message(
            event, text, buttons=util.build_menu(buttons, n_cols=2), parse_mode="html"
        )
    return True


def _codex_add_key(event):
    return (getattr(event, "sender_id", None), getattr(event, "chat_id", None))


async def _start_codex_user_add(event):
    key = _codex_add_key(event)
    pending = CODEX_USERS_ADD_PENDING.get(key)
    if pending is not None:
        await event.answer("An add-user prompt is already open.", alert=True)
        return
    token = secrets.token_urlsafe(12)
    private = bool(getattr(event, "is_private", False))
    request_id = _random_signed32() if private else None
    buttons = (
        _codex_user_picker_markup(request_id)
        if private
        else [[tg_compat.callback_button("Cancel", data=f"cu:add:cancel:{token}")]]
    )
    pending = {
        "token": token,
        "prompt_id": None,
        "phase": "prompting",
        "request_id": request_id,
    }
    CODEX_USERS_ADD_PENDING[key] = pending
    prompt_text = (
        "Choose a Telegram user, or reply with a positive numeric user ID or @username."
        if private
        else "Reply with a positive numeric Telegram user ID or @username. In groups, reply directly to this prompt."
    )
    try:
        message = await event.respond(
            f"{BOT_META_INFO_PREFIX}{prompt_text}",
            buttons=buttons,
            parse_mode=None,
        )
    except Exception:
        if CODEX_USERS_ADD_PENDING.get(key) is pending:
            CODEX_USERS_ADD_PENDING.pop(key, None)
        raise
    if CODEX_USERS_ADD_PENDING.get(key) is pending:
        pending.update(prompt_id=getattr(message, "id", None), phase="input")
    elif private:
        await send_info_message(
            event,
            "Add-user flow cancelled.",
            buttons=ReplyKeyboardHide(),
            parse_mode=None,
            reply_to=False,
        )
        replacement = CODEX_USERS_ADD_PENDING.get(key)
        if (
            replacement is not None
            and replacement is not pending
            and replacement.get("request_id") is not None
            and replacement.get("phase") in ("prompting", "input")
        ):
            await send_info_message(
                event,
                "Choose a Telegram user, or reply with a positive numeric user ID or @username.",
                buttons=_codex_user_picker_markup(replacement["request_id"]),
                parse_mode=None,
                reply_to=False,
            )
    await event.answer()


async def _resolve_codex_add_target(value: str):
    if value.startswith("@"):
        try:
            entity = await borg.get_entity(value)
        except Exception:
            return None, None, "That username could not be resolved to a Telegram user."
        if not isinstance(entity, User):
            return (
                None,
                None,
                "That username belongs to a group or channel, not a user.",
            )
        user_id = entity.id
    else:
        try:
            user_id = int(value)
        except ValueError:
            return None, None, "Enter a positive numeric user ID or @username."
        if user_id <= 0 or user_id > TELEGRAM_SIGNED_ID_MAX:
            return (
                None,
                None,
                "The numeric user ID is outside Telegram's supported range.",
            )
        try:
            candidate = await borg.get_entity(user_id)
        except Exception:
            candidate = None
        if candidate is not None and not isinstance(candidate, User):
            return None, None, "That ID belongs to a group or channel, not a user."
        entity = candidate
    if not isinstance(user_id, int) or user_id <= 0 or user_id > TELEGRAM_SIGNED_ID_MAX:
        return None, None, "The numeric user ID is outside Telegram's supported range."
    if BOT_ID is not None and user_id == BOT_ID:
        return None, None, "The bot itself cannot be added to the explicit-user roster."
    if user_id in util.admins:
        return (
            None,
            None,
            "Bot administrators cannot be added to the explicit-user roster.",
        )
    if entity is None and BOT_ID is not None:
        try:
            profile = llm_db.get_user_profile(BOT_ID, user_id)
        except Exception:
            profile = None
        if profile is not None and _entity_is_bot_admin(user_id, profile):
            return (
                None,
                None,
                "Bot administrators cannot be added to the explicit-user roster.",
            )
    if entity is not None:
        if entity.id != user_id or getattr(entity, "bot", False):
            return None, None, "Bots and mismatched Telegram entities cannot be added."
        if _entity_is_bot_admin(user_id, entity):
            return (
                None,
                None,
                "Bot administrators cannot be added to the explicit-user roster.",
            )
        if BOT_ID is not None:
            try:
                llm_db.record_user_profile(
                    BOT_ID,
                    user_id,
                    entity.first_name,
                    entity.last_name,
                    entity.username,
                )
            except Exception:
                pass
    return user_id, entity, None


async def _finish_codex_add_resolution(
    event, key, pending, user_id, entity, error, *, service=False
):
    if CODEX_USERS_ADD_PENDING.get(key) is not pending:
        raise events.StopPropagation
    picker = (
        _codex_user_picker_markup(pending["request_id"])
        if pending.get("request_id") is not None
        else None
    )
    if error:
        pending["phase"] = "input"
        await send_info_message(
            event,
            error,
            buttons=picker,
            parse_mode=None,
            reply_to=False if service else True,
        )
        raise events.StopPropagation
    config = llm_chat_config.load_config()
    if not config.valid:
        CODEX_USERS_ADD_PENDING.pop(key, None)
        await send_info_message(
            event,
            "The LLM chat access configuration is invalid.",
            buttons=ReplyKeyboardHide() if picker is not None else None,
            parse_mode=None,
            reply_to=False if picker is not None else True,
        )
        raise events.StopPropagation
    if user_id in _codex_user_ids(config):
        CODEX_USERS_ADD_PENDING.pop(key, None)
        if picker is not None:
            await send_info_message(
                event,
                "That user is already in the roster.",
                buttons=ReplyKeyboardHide(),
                parse_mode=None,
                reply_to=False,
            )
        await _show_codex_user_detail(
            event, user_id, reply_to=False if service else True
        )
        raise events.StopPropagation
    pending.update(target_id=user_id, phase="confirm", resolved=entity is not None)
    if entity is None:
        identity = f"<b>{user_id}</b>\nProfile not known yet."
    else:
        identity = (
            f"{_bold_dynamic(_codex_user_name(user_id, entity))}\nNumeric ID: {user_id}"
        )
        if getattr(entity, "username", None):
            identity += f"\nUsername: {_bold_dynamic('@' + entity.username)}"
    if picker is not None:
        await send_info_message(
            event,
            "Review the selected user below.",
            buttons=ReplyKeyboardHide(),
            parse_mode=None,
            reply_to=False,
        )
        if (
            CODEX_USERS_ADD_PENDING.get(key) is not pending
            or pending.get("phase") != "confirm"
        ):
            raise events.StopPropagation
    token = pending["token"]
    buttons = [
        [
            tg_compat.callback_button("Add user", data=f"cu:add:yes:{token}"),
            tg_compat.callback_button("Cancel", data=f"cu:add:cancel:{token}"),
        ]
    ]
    await send_info_message(
        event,
        f"{identity}\n\nInitial grants: Codex off; images off.",
        buttons=buttons,
        parse_mode="html",
        reply_to=False if service else True,
    )
    raise events.StopPropagation


async def codex_user_add_input_handler(event):
    key = _codex_add_key(event)
    pending = CODEX_USERS_ADD_PENDING.get(key)
    if pending is None or getattr(event, "out", False):
        return
    text = (
        getattr(event, "raw_text", None) or getattr(event, "text", None) or ""
    ).strip()
    if not event.is_private:
        reply_id = getattr(getattr(event, "message", None), "reply_to_msg_id", None)
        if pending.get("prompt_id") is None or reply_id != pending["prompt_id"]:
            return
    if text.lower() in ("cancel", "/cancel"):
        CODEX_USERS_ADD_PENDING.pop(key, None)
        await send_info_message(
            event,
            "Add-user flow cancelled.",
            buttons=(
                ReplyKeyboardHide() if pending.get("request_id") is not None else None
            ),
            parse_mode=None,
        )
        raise events.StopPropagation
    if pending["phase"] != "input":
        return
    if text.startswith("/"):
        return
    valid_input = re.fullmatch(r"(?:[1-9]\d{0,18}|@[A-Za-z0-9_]{5,32})", text)
    candidate_like = text.startswith("@") or re.fullmatch(r"-?\d+", text)
    if not valid_input:
        direct_group_reply = not event.is_private
        if not candidate_like and not direct_group_reply:
            return
        picker = (
            _codex_user_picker_markup(pending["request_id"])
            if pending.get("request_id") is not None
            else None
        )
        await send_info_message(
            event,
            "Enter a positive numeric user ID or a valid @username.",
            buttons=picker,
            parse_mode=None,
        )
        raise events.StopPropagation
    pending["phase"] = "resolving"
    authorized = await _codex_users_admin(event)
    if CODEX_USERS_ADD_PENDING.get(key) is not pending:
        raise events.StopPropagation
    if not authorized:
        CODEX_USERS_ADD_PENDING.pop(key, None)
        await send_info_message(
            event,
            ADMIN_ONLY_COMMAND_IGNORED,
            buttons=(
                ReplyKeyboardHide() if pending.get("request_id") is not None else None
            ),
            parse_mode=None,
            reply_to=False if pending.get("request_id") is not None else True,
        )
        raise events.StopPropagation
    user_id, entity, error = await _resolve_codex_add_target(text)
    await _finish_codex_add_resolution(event, key, pending, user_id, entity, error)


async def codex_user_requested_peer_handler(event):
    message = getattr(event, "message", None)
    action = getattr(message, "action", None)
    if (
        getattr(event, "out", False)
        or not getattr(event, "is_private", False)
        or not isinstance(action, MessageActionRequestedPeerSentMe)
    ):
        return
    key = _codex_add_key(event)
    pending = CODEX_USERS_ADD_PENDING.get(key)
    if (
        pending is None
        or pending.get("phase") != "input"
        or action.button_id != pending.get("request_id")
    ):
        return
    if len(action.peers) != 1 or not isinstance(action.peers[0], RequestedPeerUser):
        return
    requested = action.peers[0]
    user_id = requested.user_id
    if not isinstance(user_id, int) or user_id <= 0 or user_id > TELEGRAM_SIGNED_ID_MAX:
        return
    pending["phase"] = "resolving"
    authorized = await _codex_users_admin(event)
    if CODEX_USERS_ADD_PENDING.get(key) is not pending:
        raise events.StopPropagation
    if not authorized:
        CODEX_USERS_ADD_PENDING.pop(key, None)
        await send_info_message(
            event,
            ADMIN_ONLY_COMMAND_IGNORED,
            buttons=ReplyKeyboardHide(),
            parse_mode=None,
            reply_to=False,
        )
        raise events.StopPropagation
    checked_id, entity, error = await _resolve_codex_add_target(str(user_id))
    if CODEX_USERS_ADD_PENDING.get(key) is not pending:
        raise events.StopPropagation
    if entity is None and error is None:
        if _entity_is_bot_admin(user_id, requested):
            error = "Bot administrators cannot be added to the explicit-user roster."
        else:
            try:
                profile = (
                    llm_db.get_user_profile(BOT_ID, user_id)
                    if BOT_ID is not None
                    else None
                )
            except Exception:
                profile = None
            if profile is None:
                entity = requested
            else:
                entity = replace(
                    profile,
                    first_name=profile.first_name or requested.first_name,
                    last_name=profile.last_name or requested.last_name,
                    username=profile.username or requested.username,
                )
    await _finish_codex_add_resolution(
        event, key, pending, checked_id, entity, error, service=True
    )


async def codex_users_handler(event):
    """Inspect or force-set explicit non-admin Codex users' personal defaults."""
    if not await _codex_users_admin(event):
        await send_info_message(event, ADMIN_ONLY_COMMAND_IGNORED, parse_mode=None)
        return
    argument = (event.pattern_match.group(1) or "").strip()
    if not argument:
        await _show_codex_users(event)
        return
    parts = argument.split(None, 1)
    try:
        target_id = int(parts[0])
    except ValueError:
        await send_info_message(
            event, f"Use {CODEX_USERS_COMMAND} <numeric-user-id> [model-id].", parse_mode=None
        )
        return
    config = llm_chat_config.load_config()
    eligible, _ = await _eligible_codex_target(target_id, config)
    if not eligible:
        await send_info_message(
            event, "That user is not an eligible explicit Codex user.", parse_mode=None
        )
        return
    if len(parts) == 1:
        await _show_codex_user_detail(event, target_id)
        return
    model_id = parts[1].strip()
    if (
        not model_id
        or _is_admin_only_model(model_id)
        or llm_models.is_retired_model(model_id)
    ):
        await send_info_message(
            event, "That model cannot be assigned to this user.", parse_mode=None
        )
        return
    _apply_personal_model_choice(target_id, model_id)
    await send_info_message(
        event, f"Set {target_id}'s personal default to: {model_id}", parse_mode=None
    )


# --- Codex Quota Panel ---

CODEX_QUOTA_CALLBACK_PREFIX = "cq:"
#: Stand-ins offered once Codex cannot answer at all. Single-character tokens
#: keep the callback payload small; the map is closed, so an unknown token is
#: a stale button rather than a new model.
#: Ordered by preference, and read that way: `_codex_quota_recommended_model`
#: singles out the first of these the user can actually reach. The Reserve
#: leads because it is the smallest step of the three -- same subscription,
#: same provider, just the other meter -- where the other two hand the request
#: to a different vendor.
CODEX_QUOTA_FALLBACK_MODELS = {
    "l": OPENAI_CODEX_LUNA_RESERVE,
    "g": GEMINI_HELIUM,
    "o": OR_OPENAI_SOL,
}
CODEX_QUOTA_SETKEY_COMMANDS = {
    "gemini": "/setGeminiKey",
    "openrouter": "/setOpenRouterKey",
}
#: Used when a usage-limit payload reported no usable deadline, and by
#: /codexQuota when it is invoked with no limit in evidence.
CODEX_QUOTA_DEFAULT_WINDOW = timedelta(hours=6)


@dataclass(frozen=True)
class CodexQuotaCandidate:
    """One offered stand-in model, and whether this user can actually reach it."""

    token: str
    model: str
    service: str
    usable_p: bool
    #: What the user would have to run to make this one usable, or None when
    #: there is nothing they could run: the Reserve needs no key of its own,
    #: it is simply there or spent.
    setkey_command: Optional[str] = None


@dataclass(frozen=True)
class CodexQuotaPanel:
    """Rendered quota panel text with its inline buttons, if any."""

    text: str
    buttons: Optional[list] = None


def _codex_quota_candidates(user_id: int, *, usage=None) -> list:
    """The stand-ins this user could switch to, and whether each is reachable.

    `usage` is optional because reachability means different things: the
    vendor stand-ins need an API key, which is a local fact, while the Reserve
    needs the account to have one and not have spent it, which only the meters
    know. Unknown usage reads the Reserve as usable -- the panel that offered
    the button had the meters in hand, and the tap that follows should not pay
    to fetch them again.
    """
    reserve = usage.reserve() if usage is not None else None
    candidates = []
    for token, model in CODEX_QUOTA_FALLBACK_MODELS.items():
        service = llm_util.get_service_from_model(model)

        if codex_util.is_luna_reserve_model(model):
            candidates.append(
                CodexQuotaCandidate(
                    token=token,
                    model=model,
                    service=service,
                    usable_p=(
                        usage is None or (reserve is not None and reserve.allowed)
                    ),
                )
            )
            continue

        setkey_command = CODEX_QUOTA_SETKEY_COMMANDS.get(service)
        if setkey_command is None:
            raise ValueError(f"No key-setup command for stand-in service: {service}")
        candidates.append(
            CodexQuotaCandidate(
                token=token,
                model=model,
                service=service,
                usable_p=bool(get_effective_api_key(user_id, service)),
                setkey_command=setkey_command,
            )
        )
    return candidates


def _codex_quota_deadline(quota, usage, *, now):
    """When a stand-in window should end, and whether that was actually reported."""
    reported = [getattr(quota, "resets_at", None)]
    primary = getattr(usage, "primary", None)
    reported.append(getattr(primary, "resets_at", None))
    for value in reported:
        if value is not None and value > now:
            return value, True
    return now + CODEX_QUOTA_DEFAULT_WINDOW, False


def _codex_meter_line(label: str, meter, *, now) -> Optional[str]:
    if meter is None:
        return None
    parts = []
    if meter.used_percent is not None:
        parts.append(f"{meter.used_percent:g}% used")
    if meter.resets_at is not None:
        parts.append(
            f"resets {_md_code(_format_local(meter.resets_at))}"
            f" ({_format_relative(meter.resets_at, now=now)})"
        )
    state = "available" if meter.allowed else "exhausted"
    detail = f" — {', '.join(parts)}" if parts else ""
    return f"• **{label}:** {state}{detail}"


#: What a button's icon claims. `🔁` is a *state* -- this switch rule is in
#: force right now -- so it never sits on an offer; every offer button carries
#: an action icon saying what the tap does. An offer wearing the state icon is
#: what made the panel read as though it had already switched.
CODEX_QUOTA_ICON_ACTIVE = "🔁"
CODEX_QUOTA_ICON_SWITCH = "➡️"
CODEX_QUOTA_ICON_UNDO = "↩️"
CODEX_QUOTA_ICON_RESERVE = "🌙"
#: Trailing, not leading: the icon at the front says what the tap does, and
#: this says something about the option instead. One button can carry it.
CODEX_QUOTA_ICON_RECOMMENDED = "⭐"


def _codex_quota_recommended_model(candidates, *, fallback) -> Optional[str]:
    """The stand-in worth singling out, or None when none is.

    The first *usable* one, which makes `CODEX_QUOTA_FALLBACK_MODELS`' order
    the single place this preference lives. The Reserve leads because it keeps
    the request on Codex -- same subscription, same models, the answer the
    user was already going to get -- and the vendor stand-ins queue behind it.
    A Reserve that is absent or spent therefore hands the recommendation to
    Gemini Flash without anything here having to know that, and reordering the
    table is the whole of changing the policy.

    None once the winner is already armed: recommending what is in force is
    noise, not advice.
    """
    for candidate in candidates:
        if not candidate.usable_p:
            continue
        if fallback is not None and fallback.model == candidate.model:
            return None
        return candidate.model
    return None


def _codex_quota_switch_buttons(
    candidates,
    *,
    owner_id,
    deadline,
    reported_p,
    active_model=None,
    recommended_model=None,
):
    window = "until reset" if reported_p else "for ~6 hours"
    buttons = []
    for candidate in candidates:
        if not candidate.usable_p:
            continue

        if active_model is not None and candidate.model == active_model:
            #: The only button that reports a state instead of offering one,
            #: and so the only one wearing the state icon. It used to be
            #: dropped from the list entirely, which left the switch rule in
            #: force visible nowhere among the switches.
            buttons.append(
                tg_compat.callback_button(
                    _truncate_utf16(
                        f"{CODEX_QUOTA_ICON_ACTIVE} Using"
                        f" {_model_display_name(candidate.model)} {window}",
                        48,
                    ),
                    data=f"{CODEX_QUOTA_CALLBACK_PREFIX}a:{owner_id}",
                )
            )
            continue
        data = (
            f"{CODEX_QUOTA_CALLBACK_PREFIX}s:{owner_id}:{candidate.token}"
            f":{int(deadline.timestamp())}"
        )
        label = (
            f"{CODEX_QUOTA_ICON_SWITCH} Use"
            f" {_model_display_name(candidate.model)} {window}"
        )
        if recommended_model is not None and candidate.model == recommended_model:
            label = f"{label} {CODEX_QUOTA_ICON_RECOMMENDED}"
        buttons.append(tg_compat.callback_button(_truncate_utf16(label, 48), data=data))
    return buttons


def _codex_quota_reserve_buttons(usage, *, owner_id, source_message_id) -> list:
    """The one-tap "answer this message from the Reserve" offer, when it applies.

    Offered rather than taken, and for one message rather than until reset: the
    Reserve is a different meter on the same subscription, and moving to it is
    the user's call. Nothing is saved either way -- the next message asks
    again, because the allowance can come back at any time.

    Absent unless there is a message to answer, the account has a Reserve, and
    that Reserve is not itself spent.
    """
    if source_message_id is None:
        return []

    reserve = usage.reserve() if usage is not None else None
    if reserve is None or not reserve.allowed:
        return []

    return [
        tg_compat.callback_button(
            f"{CODEX_QUOTA_ICON_RESERVE} Answer this from the Luna Reserve",
            data=(f"{CODEX_QUOTA_CALLBACK_PREFIX}r:{owner_id}:{source_message_id}"),
        )
    ]


def _codex_quota_missing_key_lines(candidates) -> list:
    return [
        f"• {_model_display_name(candidate.model)} — needs {candidate.setkey_command}"
        for candidate in candidates
        #: An unusable Reserve is not a configuration gap, so it is left out
        #: rather than listed under something the user could go and fix.
        if not candidate.usable_p and candidate.setkey_command
    ]


#: The prefixes that keep going to Codex whatever is armed, named once.
CODEX_QUOTA_PREFIX_LIST = "`.as`, `.c`, `.ch`, `.cxx`, `.cr`"


def _codex_quota_scope_lines(*, limit_in_evidence_p: bool = True) -> list:
    """The two things a stand-in does not do, and nothing else.

    "Only you are affected", the plan type and the shared-account framing all
    came out: a panel is read in a hurry by someone who wants their answer
    back, and every line that is not about that costs the two that are.

    `limit_in_evidence_p` because "they keep erroring" is a claim about right
    now. On a panel opened with the allowance intact nothing is erroring, and
    saying otherwise would be the copy contradicting the meters above it.
    """
    prefixes = (
        f"• Magic prefixes ({CODEX_QUOTA_PREFIX_LIST} and Persian aliases)"
        " stay on Codex"
    )
    return [
        (
            f"{prefixes}, so they keep erroring."
            if limit_in_evidence_p
            else f"{prefixes}."
        ),
        "• You'll automatically go back to your Codex model when the quota resets.",
    ]


def _codex_quota_saved_model(
    user_id: int, *, chat_id: Optional[int] = None, topic_id: Optional[int] = None
) -> str:
    """The model this user's saved settings resolve to, ignoring any stand-in.

    `chat_id` is optional because the panel is built from places that have no
    chat in hand; without it the chat-specific override is invisible and the
    personal default is the best answer available. `topic_id` adds the
    private topic's model.
    """
    if chat_id is not None:
        model, _ = _get_effective_model_and_service(chat_id, user_id, topic_id=topic_id)
        return model
    return user_manager.get_prefs(user_id).model


def _codex_quota_model_line(model: str, *, stand_in: Optional[str] = None) -> str:
    """What this user is on, and whether the allowances below apply to it.

    The panel's first job is answering "does this affect me?". Someone whose
    saved model is Gemini saw the same exhausted meters as someone on Codex,
    with nothing on the panel to tell the two apart.
    """
    name = _md_code(_model_display_name(model))
    codex_p = codex_util.is_codex_model(model)

    if stand_in is not None:
        if not codex_p:
            #: An armed stand-in only redirects Codex, so a saved model that is
            #: no longer Codex leaves it armed but inert.
            return f"• **Your model:** {name} — not Codex, so the stand-in is idle."
        return (
            f"• **Your model:** {name}, temporarily switched to"
            f" {_md_code(_model_display_name(stand_in))}"
        )

    if codex_util.is_luna_reserve_model(model):
        return f"• **Your model:** {name} — uses the Reserve, not the allowance."
    if codex_p:
        return f"• **Your model:** {name} — uses the allowance below."
    return f"• **Your model:** {name} — not Codex, so none of this affects it."


def _codex_quota_panel(
    user_id: int,
    quota=None,
    *,
    chat_id: Optional[int] = None,
    topic_id: Optional[int] = None,
    usage=None,
    fallback=None,
    source_message_id: Optional[int] = None,
    buttons_p: bool = True,
    now=None,
) -> CodexQuotaPanel:
    """Render the quota panel for whichever state this user is actually in."""
    now = now or datetime.now(timezone.utc)
    candidates = _codex_quota_candidates(user_id, usage=usage)
    saved_model = _codex_quota_saved_model(user_id, chat_id=chat_id, topic_id=topic_id)
    usable = [candidate for candidate in candidates if candidate.usable_p]
    deadline, reported_p = _codex_quota_deadline(quota, usage, now=now)
    recommended = _codex_quota_recommended_model(candidates, fallback=fallback)
    primary = getattr(usage, "primary", None)
    limit_in_evidence_p = quota is not None or (
        primary is not None and not primary.allowed
    )
    lines = []

    #: A reported failure outranks an armed stand-in. Taking the stand-in
    #: branch whenever one existed meant a request that had just *failed* was
    #: answered with a green "Stand-in Active" panel that never said so --
    #: which is how `.i` looked broken rather than out of quota.
    if fallback is not None and quota is None:
        lines.append("✅ **Temporary Codex Stand-in Active**")
        lines.append("")
        lines.append(_codex_quota_model_line(saved_model, stand_in=fallback.model))
        lines.append(
            f"• **Until:** {_md_code(_format_local(fallback.until))}"
            f" ({_format_relative(fallback.until, now=now)})"
        )
        lines.append("")
        lines.extend(_codex_quota_scope_lines())
        buttons = [
            tg_compat.callback_button(
                f"{CODEX_QUOTA_ICON_UNDO} Switch back to Codex now",
                data=f"{CODEX_QUOTA_CALLBACK_PREFIX}u:{user_id}",
            )
        ]
        buttons += _codex_quota_switch_buttons(
            usable,
            owner_id=user_id,
            deadline=deadline,
            reported_p=reported_p,
            active_model=fallback.model,
            recommended_model=recommended,
        )
        return CodexQuotaPanel(
            text=_bounded_panel_text("\n".join(lines)),
            buttons=(util.build_menu(buttons, n_cols=1) if buttons_p else None),
        )

    if recommended is not None and limit_in_evidence_p:
        #: First, before the heading: someone who wants their answer back
        #: should not have to read a status report to find the one tap that
        #: gets it. Only with a limit actually in evidence -- there is nothing
        #: to recommend while the allowance is fine.
        lines.append(
            f"👉 **TL;DR:** tap **{CODEX_QUOTA_ICON_SWITCH} Use"
            f" {_model_display_name(recommended)} {'until reset' if reported_p else 'for ~6 hours'}"
            f" {CODEX_QUOTA_ICON_RECOMMENDED}** below."
        )
        lines.append("")

    if quota is not None:
        lines.append("❌ **Codex Usage Limit Reached**")
        lines.append("")
    else:
        lines.append("🧠 **Codex Status**")
        lines.append("")
        lines.append("No temporary stand-in is active.")
        lines.append("")

    lines.append(
        _codex_quota_model_line(
            saved_model, stand_in=(fallback.model if fallback is not None else None)
        )
    )

    meter_lines = [
        _codex_meter_line(
            "Regular allowance", getattr(usage, "primary", None), now=now
        ),
        #: Only selected accounts have a Reserve; say nothing when there is none.
        _codex_meter_line(
            "Luna Reserve", usage.reserve() if usage is not None else None, now=now
        ),
    ]
    meter_lines = [line for line in meter_lines if line]
    if meter_lines:
        lines.extend(meter_lines)
    elif quota is not None and quota.resets_at is not None:
        lines.append(
            f"• **Resets:** {_md_code(_format_local(quota.resets_at))}"
            f" ({_format_relative(quota.resets_at, now=now)})"
        )

    lines.append("")
    if usable:
        lines.append(
            "**Use another model for now?**"
            if limit_in_evidence_p
            else "**Want a stand-in ready anyway?**"
        )
        lines.append(
            "Tap one below and your saved Codex model goes there"
            + (" until the quota resets" if reported_p else " for about 6 hours")
            + "."
        )
        lines.append("")
        lines.extend(_codex_quota_scope_lines(limit_in_evidence_p=limit_in_evidence_p))
        missing = _codex_quota_missing_key_lines(candidates)
        if missing:
            lines.append("")
            lines.append("Also available once configured:")
            lines.extend(missing)
        lines.append("")
        lines.append("Use /codexStatus any time to change or cancel this.")
    else:
        lines.append("**No stand-in available** — I need an API key first:")
        lines.extend(_codex_quota_missing_key_lines(candidates))
        lines.append("")
        lines.append("Use /codexStatus any time to change or cancel this.")

    buttons = _codex_quota_reserve_buttons(
        usage, owner_id=user_id, source_message_id=source_message_id
    )
    if fallback is not None:
        #: Reachable now that a failure can be reported while a stand-in is
        #: armed: the undo has to come with it, or the panel names a rule it
        #: gives no way to lift.
        buttons.append(
            tg_compat.callback_button(
                f"{CODEX_QUOTA_ICON_UNDO} Switch back to Codex now",
                data=f"{CODEX_QUOTA_CALLBACK_PREFIX}u:{user_id}",
            )
        )
    buttons += _codex_quota_switch_buttons(
        usable,
        owner_id=user_id,
        deadline=deadline,
        reported_p=reported_p,
        active_model=(fallback.model if fallback is not None else None),
        recommended_model=recommended,
    )
    return CodexQuotaPanel(
        text=_bounded_panel_text("\n".join(lines)),
        buttons=(util.build_menu(buttons, n_cols=1) if buttons_p and buttons else None),
    )


async def _answer_from_luna_reserve(event, *, message_id: int) -> None:
    """Re-run one message on the Reserve, changing no saved setting.

    The model enters as a *prefix* model, which is what it is: a deliberate
    per-message choice. `_resolve_request_model` never redirects one, so this
    reaches the Reserve even while a stand-in is armed.
    """
    source = await borg.get_messages(event.chat_id, ids=message_id)
    if source is None:
        await event.answer("That message is no longer available.", alert=True)
        return
    #: The id comes from the button's data, which a client can make up, and the
    #: request runs with the rights of the message's author. So only the author
    #: may have it answered.
    if (
        getattr(source, "out", False)
        or event.sender_id is None
        or getattr(source, "sender_id", None) != event.sender_id
    ):
        await event.answer("Only its sender can have this answered.", alert=True)
        return

    await event.answer("Answering from the Luna Reserve…")
    proxy = ProxyEvent(
        source, message=source, text=source.text, id=getattr(source, "id", None)
    )
    await chat_handler(proxy, forced_model=OPENAI_CODEX_LUNA_RESERVE)


async def _show_codex_quota_panel(event, panel, *, message=None, edit=False):
    """Render a panel in place, into an existing message, or as a fresh reply."""
    body = f"{BOT_META_INFO_PREFIX}{panel.text}"
    if edit:
        try:
            await event.edit(body, buttons=panel.buttons, parse_mode="md")
        except errors.rpcerrorlist.MessageNotModifiedError:
            pass
        return
    if message is not None:
        try:
            await message.edit(
                body, buttons=panel.buttons, parse_mode="md", link_preview=False
            )
            return
        except errors.rpcerrorlist.MessageNotModifiedError:
            return
        except Exception as exc:
            print(f"Codex quota panel edit failed; sending a new message: {exc}")
    await send_info_message(event, panel.text, buttons=panel.buttons, parse_mode="md")


def _apply_codex_quota_choice(user_id: int, *, key: str, deadline=None) -> str:
    """Arm or clear a stand-in. `key` is a model token, or "" to clear."""
    if not key:
        user_manager.clear_codex_quota_fallback(user_id)
        return "Switched back to your saved Codex model."
    model = CODEX_QUOTA_FALLBACK_MODELS.get(key)
    if model is None:
        raise ValueError(f"Unknown Codex stand-in token: {key}")
    user_manager.set_codex_quota_fallback(user_id, model=model, until=deadline)
    return f"Using {_model_display_name(model)} until {_format_local(deadline)}"


async def _may_see_codex_status(event) -> bool:
    """Whether the sender may see the allowances and use the stand-in controls.

    An armed stand-in always opens, even for someone who has since lost Codex
    access, or they could never cancel it.
    """
    if user_manager.get_codex_quota_fallback(event.sender_id) is not None:
        return True
    return await llm_chat_config.can_use_codex(event, llm_chat_config.load_config())


async def codex_status_handler(event):
    """Show Codex allowances and the temporary stand-in controls."""
    user_id = event.sender_id
    if not await _may_see_codex_status(event):
        await send_info_message(event, CODEX_ACCESS_DENIED)
        return
    fallback = user_manager.get_codex_quota_fallback(user_id)

    usage = await codex_util.fetch_codex_usage()
    panel = _codex_quota_panel(
        user_id,
        chat_id=event.chat_id,
        topic_id=_thread_topic_id(event),
        usage=usage,
        fallback=fallback,
        buttons_p=bool(IS_BOT),
    )
    if IS_BOT:
        await _show_codex_quota_panel(event, panel)
        return

    await send_info_message(event, panel.text, parse_mode="md")
    candidates = [
        item for item in _codex_quota_candidates(user_id, usage=usage) if item.usable_p
    ]
    if not candidates:
        return
    deadline, _ = _codex_quota_deadline(None, usage, now=datetime.now(timezone.utc))
    options = {item.token: _model_display_name(item.model) for item in candidates}
    if fallback is not None:
        options[""] = "Switch back to Codex now"
    await bot_util.present_options(
        event,
        title="Codex Stand-in",
        options=options,
        current_value=(fallback.model if fallback is not None else ""),
        callback_prefix=CODEX_QUOTA_CALLBACK_PREFIX,
        awaiting_key="codexquota_selection",
        n_cols=1,
        awaiting_users_dict=AWAITING_INPUT_FROM_USERS,
        is_bot=False,
    )
    start_input_flow(
        event,
        {**AWAITING_INPUT_FROM_USERS[user_id], "deadline": int(deadline.timestamp())},
    )


async def key_submission_handler(event):
    """Delegates plain-text key submission logic to the shared module."""
    service = llm_db.get_awaiting_service(event.sender_id)
    service_name = llm_db.API_KEY_CONFIG[service]["name"]
    success_msg = f"You can now use {service_name} models."
    await llm_db.handle_key_submission(event, success_msg=success_msg)


async def set_model_handler(event):
    """Sets the user's preferred chat model, now with an interactive flow."""
    user_id = event.sender_id
    model_name_match = event.pattern_match.group(1)
    prefs = user_manager.get_prefs(user_id)
    config = llm_chat_config.load_config()
    codex_p = await llm_chat_config.can_use_codex(event, config)

    if model_name_match:
        model_name = model_name_match.strip()
        if not await _guard_model_access(event, model_name, config=config):
            return
        _apply_personal_model_choice(user_id, model_name)
        cancel_input_flow(user_id)
        await event.reply(
            f"{BOT_META_INFO_PREFIX}Your chat model has been set to: `{model_name}`"
        )
    else:
        menu = _build_model_menu(
            event.chat_id,
            user_id,
            scope=REASONING_SCOPE_PERSONAL,
            admin_p=await util.isAdmin(event),
            codex_p=codex_p,
        )
        if IS_BOT:
            await _present_model_menu(
                event, scope=REASONING_SCOPE_PERSONAL, menu=menu, flow={"type": "model"}
            )
            return
        await bot_util.present_options(
            event,
            title="Set Chat Model",
            options=menu.options,
            current_value=menu.current_value,
            callback_prefix="model_",
            awaiting_key="model_selection",
            n_cols=2,
        )
        # Also prompt for custom model
        await event.reply(
            f"{BOT_META_INFO_PREFIX}Or, send a custom model ID below."
            "\n(Type `cancel` to stop.)"
        )
        start_input_flow(event, {"type": "model"})


async def set_title_model_handler(event):
    """Sets the model for file titles and summaries, and topic names."""
    user_id = event.sender_id
    choice_match = event.pattern_match.group(1)
    config = llm_chat_config.load_config()
    codex_p = await llm_chat_config.can_use_codex(event, config)

    if choice_match:
        choice = choice_match.strip()
        if choice.lower() in (title_util.AUTO_TITLE_MODEL, *RESET_KEYWORDS):
            choice = title_util.AUTO_TITLE_MODEL
        elif not await _guard_model_access(event, choice, config=config):
            return
        user_manager.set_title_model(user_id, choice)
        cancel_input_flow(user_id)
        await event.reply(
            f"{BOT_META_INFO_PREFIX}Your title model has been set to: `{choice}`"
        )
        return

    menu = _build_title_model_menu(
        user_id, admin_p=await util.isAdmin(event), codex_p=codex_p
    )
    if IS_BOT:
        await _present_model_menu(
            event,
            scope=MODEL_MENU_SCOPE_TITLE,
            menu=menu,
            flow={"type": "titlemodel"},
        )
        return
    await event.reply(
        f"{BOT_META_INFO_PREFIX}Current title model: `{menu.current_value}`.\n"
        "Set it with `/setTitleModel MODEL_ID`, or `/setTitleModel auto`."
    )


async def set_system_prompt_handler(event):
    """Sets the user's custom system prompt or resets it, now with an interactive flow."""
    user_id = event.sender_id
    prompt_match = event.pattern_match.group(1)

    if prompt_match:
        prompt = prompt_match.strip()
        cancel_input_flow(user_id)
        if prompt.lower() == "reset":
            # Set the prompt to None to signify using the default
            user_manager.set_system_prompt(user_id, None)
            await event.reply(
                f"{BOT_META_INFO_PREFIX}Your system prompt has been reset to the default."
            )
        else:
            user_manager.set_system_prompt(user_id, prompt)
            await event.reply(
                f"{BOT_META_INFO_PREFIX}Your new system prompt has been saved."
            )
    else:
        start_input_flow(event, {"type": "system_prompt"})
        current_prompt = (
            user_manager.get_prefs(user_id).system_prompt or get_default_system_prompt()
        )
        await event.reply(
            f"{BOT_META_INFO_PREFIX}**Your current system prompt is:**\n\n```\n{current_prompt}\n```"
            "\n\nPlease send the new system prompt in the next message."
            "\n(You can also send `reset` to restore the default, or `cancel` to stop.)"
        )


async def set_system_prompt_here_handler(event):
    """Sets a system prompt for the current chat only."""
    is_bot_admin = await util.isAdmin(event)
    is_group_admin = await util.is_group_admin(event)

    if not event.is_private and not (is_bot_admin or is_group_admin):
        await send_info_message(
            event,
            "You must be a group admin or bot admin to use this command in a group.",
            auto_delete="from_chat",
        )
        return

    prompt_match = event.pattern_match.group(1)
    topic_id = _thread_topic_id(event)
    if not prompt_match or not prompt_match.strip():
        if topic_id is None:
            await send_info_message(
                event, "**Usage:** `/setSystemPromptHere <your prompt here>`"
            )
        else:
            await _present_prompt_menu(event, topic_id=topic_id)
        return

    prompt = prompt_match.strip()
    if topic_id is None:
        chat_manager.set_system_prompt(event.chat_id, prompt)
        await send_info_message(event, "✅ This chat's system prompt has been updated.")
    else:
        _set_layer_system_prompt(
            event.chat_id, scope=REASONING_SCOPE_TOPIC, topic_id=topic_id, prompt=prompt
        )
        await send_info_message(
            event,
            "✅ This topic's system prompt has been updated."
            + _whole_chat_hint(APPLY_TO_KIND_PROMPT),
        )


async def _present_prompt_menu(event, *, topic_id: int) -> None:
    """The prompt menu of a private topic: it writes the topic until its
    Apply-to row says otherwise, and takes the prompt as the next message."""
    message = await event.reply(
        _prompt_menu_text(
            event.chat_id, scope=REASONING_SCOPE_TOPIC, topic_id=topic_id
        ),
        buttons=_prompt_menu_rows(scope=REASONING_SCOPE_TOPIC),
        parse_mode="md",
    )
    start_input_flow(
        event,
        {
            "type": "systemprompthere",
            "scope": REASONING_SCOPE_TOPIC,
            "chat_id": event.chat_id,
            INPUT_MENU_KEY: InputMenu(chat_id=event.chat_id, message_id=message.id),
        },
    )


async def reset_system_prompt_here_handler(event):
    """Resets the system prompt for the current chat."""
    is_bot_admin = await util.isAdmin(event)
    is_group_admin = await util.is_group_admin(event)

    if not event.is_private and not (is_bot_admin or is_group_admin):
        await event.reply(
            f"{BOT_META_INFO_PREFIX}You must be a group admin or bot admin to use this command in a group."
        )
        return

    topic_id = _thread_topic_id(event)
    if topic_id is not None:
        _set_layer_system_prompt(
            event.chat_id, scope=REASONING_SCOPE_TOPIC, topic_id=topic_id, prompt=None
        )
        await event.reply(
            f"{BOT_META_INFO_PREFIX}✅ This topic's system prompt has been cleared:"
            f" {PROMPT_MENU_INHERITS[REASONING_SCOPE_TOPIC]}."
            "\n\nTo clear the whole chat's, send /setSystemPromptHere alone,"
            " press 💬 Whole Chat, then ♻️ Clear."
        )
        return
    chat_manager.set_system_prompt(event.chat_id, None)
    await event.reply(
        f"{BOT_META_INFO_PREFIX}✅ This chat's system prompt has been reset to default."
    )


#: How /getSystemPromptHere names a prompt the chat or topic inherits.
SYSTEM_PROMPT_SOURCE_NAMES = {
    "chat": "the whole-chat default prompt",
    "user": "your personal prompt",
    "default": "the bot's default system prompt",
}


async def get_system_prompt_here_handler(event):
    """Gets and displays the system prompt for the current chat."""
    prompt_info = get_system_prompt_info(event)
    in_topic_p = _thread_topic_id(event) is not None

    if prompt_info.source == "topic":
        await event.reply(
            f"{BOT_META_INFO_PREFIX}**System prompt in this topic**\nSource: this topic's saved override.\n\n```\n{prompt_info.topic_prompt}\n```",
            parse_mode="md",
        )
    elif prompt_info.source == "chat" and not in_topic_p:
        await event.reply(
            f"{BOT_META_INFO_PREFIX}**System prompt for the whole chat**\nSource: the whole-chat saved override.\n\n```\n{prompt_info.chat_prompt}\n```",
            parse_mode="md",
        )
    else:
        source_text = SYSTEM_PROMPT_SOURCE_NAMES[prompt_info.source]
        where = "This topic" if in_topic_p else "This chat"
        await event.reply(
            f"{BOT_META_INFO_PREFIX}{where} has no custom system prompt set. Using {source_text}:\n\n```\n{prompt_info.effective_prompt}\n```",
            parse_mode="md",
        )


async def set_model_here_handler(event):
    """Sets the topic's model inside a private topic, else the whole-chat default."""
    is_bot_admin = await util.isAdmin(event)
    is_group_admin = await util.is_group_admin(event)
    config = llm_chat_config.load_config()
    codex_p = await llm_chat_config.can_use_codex(event, config)

    if not event.is_private and not (is_bot_admin or is_group_admin):
        await event.reply(
            f"{BOT_META_INFO_PREFIX}You must be a group admin or bot admin to use this command in a group."
        )
        return

    model_match = event.pattern_match.group(1)
    chat_id = event.chat_id
    user_id = event.sender_id
    #: Inside a private topic, the topic is the default target.
    topic_id = _thread_topic_id(event)
    scope = REASONING_SCOPE_CHAT if topic_id is None else REASONING_SCOPE_TOPIC

    if model_match and model_match.strip():
        model = model_match.strip()
        if not await _guard_model_access(event, model, config=config):
            return
        _apply_here_model_choice(
            chat_id, user_id, scope=scope, topic_id=topic_id, model=model
        )
        cancel_input_flow(user_id)
        if topic_id is None:
            await event.reply(
                f"{BOT_META_INFO_PREFIX}✅ This chat's model has been set to: `{model}`"
            )
        else:
            await event.reply(
                f"{BOT_META_INFO_PREFIX}✅ This topic's model has been set to: "
                f"`{model}`{_whole_chat_hint(APPLY_TO_KIND_MODEL)}"
            )
    else:
        menu = _build_model_menu(
            chat_id,
            user_id,
            scope=scope,
            admin_p=await util.isAdmin(event),
            codex_p=codex_p,
            topic_id=topic_id,
        )
        if IS_BOT:
            await _present_model_menu(
                event,
                scope=scope,
                menu=menu,
                flow=(
                    {"type": HERE_MODEL_FLOW_TYPES[scope], "chat_id": chat_id}
                    if event.is_private
                    else None
                ),
                apply_to_p=topic_id is not None,
            )
            return
        await bot_util.present_options(
            event,
            title="Set Chat Model",
            options=menu.options,
            current_value=menu.current_value,
            callback_prefix="chatmodel_",
            awaiting_key="chatmodel_selection",
            n_cols=2,
        )
        # Also prompt for custom model
        await event.reply(
            f"{BOT_META_INFO_PREFIX}Or, send a custom model ID below."
            "\n(Type `cancel` or `not set` to stop/clear.)"
        )
        start_input_flow(event, {"type": "chatmodel", "chat_id": chat_id})


def _model_resolution_line(model: str, user_id: int) -> Optional[str]:
    """Where the `-latest` alias MODEL goes now for USER_ID; None for a pinned id."""
    codex_id = None
    if openai_providers.is_neutral_gpt(model):
        if user_manager.get_openai_provider(user_id) == openai_providers.OPENROUTER:
            routed = openai_providers.backend_model(model, openai_providers.OPENROUTER)
            return f"Resolves to: {_md_code(routed)}, which OpenRouter resolves itself."
        codex_id = openai_providers.family_for(model).codex_id
    elif codex_aliases.family_for(model) is not None:
        codex_id = model
    if codex_id is not None:
        resolution = codex_aliases.resolution_for(codex_id)
        return f"Resolves to: {resolution.display_name} ({_md_code(resolution.slug)})."
    if model in gemini_providers.VERTEX_LATEST_IDS:
        provider = user_manager.get_gemini_provider(user_id)
        if provider == gemini_providers.VERTEX:
            vertex = gemini_providers.vertex_model_id(model)
            return f"Resolves to: {_md_code(vertex)} on Vertex AI."
        if provider == gemini_providers.AI_STUDIO:
            return "Resolves to: whatever Google's AI Studio alias points at now."
    return None


async def get_model_here_handler(event):
    """Display the effective model and effort for the current chat or topic."""
    user_id = event.sender_id
    chat_id = event.chat_id
    topic_id = _thread_topic_id(event)
    effective_model, _ = _get_effective_model_and_service(
        chat_id, user_id, topic_id=topic_id
    )
    topic_prefs = _topic_setting(chat_id, topic_id, topic_manager.get_prefs)
    chat_prefs = chat_manager.get_prefs(chat_id)
    personal_prefs = user_manager.get_prefs(user_id)
    topic_model = topic_prefs.model if topic_prefs is not None else None
    chat_model = chat_prefs.model
    source_names = {
        "topic": "this topic's saved override",
        "chat": "the whole-chat default",
        "personal": "your personal default",
        "model_default": "the model's default",
        "unsupported": "this model's capabilities",
    }
    if topic_model:
        source = source_names["topic"]
    elif chat_model:
        source = source_names["chat"]
    else:
        source = source_names["personal"]
    config = llm_chat_config.load_config()
    if not await _can_user_access_model(event, effective_model, config=config):
        effective_model = DEFAULT_MODEL
        source = "the bot's default (access to the saved model is unavailable)"
    reasoning = _get_effective_reasoning(
        chat_id, user_id, model=effective_model, topic_id=topic_id
    )
    if reasoning.source == "unsupported":
        effort = "Not supported by this model"
    elif reasoning.level is None:
        effort = "Provider default"
    else:
        effort = _reasoning_level_display(reasoning.level)
    where = "in this topic" if topic_id is not None else "for the whole chat"
    sections = [
        f"**Effective settings {where}**",
        f"**Model:** {_md_code(effective_model)}\n"
        + "".join(
            f"{line}\n"
            for line in [_model_resolution_line(effective_model, user_id)]
            if line
        )
        + f"Source: {source}.",
        f"**Reasoning effort:** {_md_code(effort)}\nSource: {source_names[reasoning.source]}.",
    ]
    for title, prefs in (
        ("Saved personal defaults", personal_prefs),
        ("Saved whole-chat settings", chat_prefs),
        ("Saved settings in this topic", topic_prefs),
    ):
        if prefs is None:
            continue
        lines = [f"Model: {_md_code(prefs.model)}"] if prefs.model else []
        lines.extend(
            f"Effort for {_md_code(model)}: {_md_code(_reasoning_level_display(level))}"
            for model, level in sorted(prefs.thinking_by_model.items())
            if level
        )
        if lines:
            sections.append(f"**{title}**\n\n" + "\n".join(lines))
    await util.reply_in_chunks(
        event, "\n\n".join(sections), prefix=BOT_META_INFO_PREFIX, parse_mode="md"
    )


async def context_mode_here_handler(event):
    """Sets the current topic's context mode, or chat settings outside topics."""
    is_bot_admin = await util.isAdmin(event)
    is_group_admin = await util.is_group_admin(event)

    if not event.is_private and not (is_bot_admin or is_group_admin):
        await event.reply(
            f"{BOT_META_INFO_PREFIX}You must be a group admin or bot admin to use this command in a group."
        )
        return

    topic_id = _thread_topic_id(event)
    if topic_id is not None:
        menu = await _topic_context_mode_menu(
            event, scope=REASONING_SCOPE_TOPIC, topic_id=topic_id
        )
        await event.reply(menu.text, buttons=menu.buttons, parse_mode="md")
        return

    status_text = await _get_context_mode_status_text(event)
    chat_prefs = chat_manager.get_prefs(event.chat_id)
    buttons = _build_chat_context_mode_menu(
        event.chat_id,
        event.sender_id,
        current_mode=chat_prefs.context_mode,
        include_reply_chain=_chat_include_reply_chain_display(event.chat_id),
    )
    await event.reply(
        f"{BOT_META_INFO_PREFIX}**Current Status:**\n{status_text}\n\n"
        f"{_format_chat_last_n_menu_text(event.chat_id, event.sender_id)}\n\n"
        "**Set Context Mode for This Chat**",
        buttons=buttons,
        parse_mode="md",
    )


async def reset_context_mode_here_handler(event):
    """Resets the context mode for the current chat."""
    #: This command has been deprecated and is no longer registered.
    #: But we have kept its code for possible future use.
    ##
    is_bot_admin = await util.isAdmin(event)
    is_group_admin = await util.is_group_admin(event)

    if not event.is_private and not (is_bot_admin or is_group_admin):
        await event.reply(
            f"{BOT_META_INFO_PREFIX}You must be a group admin or bot admin to use this command in a group."
        )
        return

    chat_manager.set_context_mode(event.chat_id, None)
    await event.reply(
        f"{BOT_META_INFO_PREFIX}✅ This chat's context mode has been reset to default (uses user preferences)."
    )


async def get_context_mode_here_handler(event):
    """Displays the current topic's context mode, or the chat's outside topics."""
    status_text = await _get_context_mode_status_text(event)
    scope_name = "Topic" if _thread_topic_id(event) is not None else "Chat"
    await event.reply(
        f"{BOT_META_INFO_PREFIX}**{scope_name} Context Mode Status**\n\n{status_text}",
        parse_mode="md",
    )


async def set_last_n_handler(event):
    """Sets a user's personal default for 'Last N Messages' limit."""
    user_id = event.sender_id
    limit_match = event.pattern_match.group(1)

    if not limit_match or not limit_match.strip():
        await event.reply(
            f"{BOT_META_INFO_PREFIX}**Usage:** `/setLastN <number>` or `/setLastN reset`"
        )
        return

    limit_str = limit_match.strip()
    if limit_str.lower() in RESET_KEYWORDS:
        user_manager.set_last_n_messages_limit(user_id, None)
        await event.reply(
            f"{BOT_META_INFO_PREFIX}✅ Your personal 'Last N' limit has been reset. "
            f"The global default of `{LAST_N_MESSAGES_LIMIT}` will be used."
        )
        return

    try:
        limit = _parse_last_n_limit(limit_str)
        user_manager.set_last_n_messages_limit(user_id, limit)
        await event.reply(
            f"{BOT_META_INFO_PREFIX}✅ Your personal default for 'Last N Messages' is now **{limit}**."
        )
    except ValueError:
        await event.reply(
            f"{BOT_META_INFO_PREFIX}❌ Please provide a valid number between 2 and {LAST_N_MAX}."
        )


async def get_last_n_handler(event):
    """Gets the user's personal default for 'Last N Messages' limit."""
    user_id = event.sender_id
    user_limit = user_manager.get_last_n_messages_limit(user_id)

    if user_limit is not None:
        await event.reply(
            f"{BOT_META_INFO_PREFIX}Your personal 'Last N Messages' limit is set to **{user_limit}**."
        )
    else:
        await event.reply(
            f"{BOT_META_INFO_PREFIX}You have not set a personal 'Last N Messages' limit. "
            f"The global default is **{LAST_N_MESSAGES_LIMIT}**."
        )


async def set_thread_last_n_handler(event):
    """Sets a user's limit for thread context, used inside private topics."""
    user_id = event.sender_id
    limit_match = event.pattern_match.group(1)

    if not limit_match or not limit_match.strip():
        await event.reply(
            f"{BOT_META_INFO_PREFIX}**Usage:** `/setThreadLastN <number>` or `/setThreadLastN reset`"
        )
        return

    limit_str = limit_match.strip()
    if limit_str.lower() in RESET_KEYWORDS:
        user_manager.set_thread_last_n_messages_limit(user_id, None)
        await event.reply(
            f"{BOT_META_INFO_PREFIX}✅ Your private-topic limit has been reset. "
            f"The default of `{THREAD_LAST_N_MESSAGES_LIMIT}` will be used."
        )
        return

    try:
        limit = _parse_last_n_limit(limit_str)
    except ValueError:
        await event.reply(
            f"{BOT_META_INFO_PREFIX}❌ Please provide a valid number between 2 and {LAST_N_MAX}."
        )
        return
    user_manager.set_thread_last_n_messages_limit(user_id, limit)
    await event.reply(
        f"{BOT_META_INFO_PREFIX}✅ Inside private topics I will now read up to the last **{limit}** messages of the topic."
    )


async def get_thread_last_n_handler(event):
    """Gets the user's limit for thread context, used inside private topics."""
    user_limit = user_manager.get_thread_last_n_messages_limit(event.sender_id)
    if user_limit is not None:
        text = f"Your private-topic limit is set to **{user_limit}** messages."
    else:
        text = (
            "You have not set a private-topic limit. "
            f"The default is **{THREAD_LAST_N_MESSAGES_LIMIT}** messages."
        )
    await event.reply(f"{BOT_META_INFO_PREFIX}{text}")


def _last_n_here_scope_note(event) -> str:
    if _thread_topic_id(event) is None:
        return ""
    return (
        "\n\nScope: outside-topic context for the whole chat. For Topic Thread"
        " and Until Separator in private topics, use /getThreadLastN and"
        " /setThreadLastN instead."
    )


async def set_last_n_here_handler(event):
    """Sets a chat-specific limit for the 'Last N Messages' context mode."""
    is_bot_admin = await util.isAdmin(event)
    is_group_admin = await util.is_group_admin(event)

    if not event.is_private and not (is_bot_admin or is_group_admin):
        await event.reply(
            f"{BOT_META_INFO_PREFIX}You must be a group admin or bot admin to use this command in a group."
        )
        return

    limit_match = event.pattern_match.group(1)
    scope_note = _last_n_here_scope_note(event)
    if not limit_match or not limit_match.strip():
        await event.reply(
            f"{BOT_META_INFO_PREFIX}**Usage:** `/setLastNHere <number>` or `/setLastNHere reset`{scope_note}"
        )
        return

    limit_str = limit_match.strip()
    if limit_str.lower() in RESET_KEYWORDS:
        chat_manager.set_last_n_messages_limit(event.chat_id, None)
        await event.reply(
            f"{BOT_META_INFO_PREFIX}✅ Chat-specific 'Last N' limit has been reset. "
            f"Your personal or the global default will be used.{scope_note}"
        )
        return

    try:
        limit = _parse_last_n_limit(limit_str)
        chat_manager.set_last_n_messages_limit(event.chat_id, limit)
        await event.reply(
            f"{BOT_META_INFO_PREFIX}✅ This chat will now use the last **{limit}** messages for context when in 'Last N' mode.{scope_note}"
        )
    except ValueError:
        await event.reply(
            f"{BOT_META_INFO_PREFIX}❌ Please provide a valid number between 2 and {LAST_N_MAX}."
        )


async def get_last_n_here_handler(event):
    """Gets the chat-specific limit for the 'Last N Messages' context mode."""
    chat_limit = chat_manager.get_last_n_messages_limit(event.chat_id)
    scope_note = _last_n_here_scope_note(event)

    if chat_limit is not None:
        await event.reply(
            f"{BOT_META_INFO_PREFIX}The 'Last N Messages' limit for this chat is set to **{chat_limit}**.{scope_note}"
        )
    else:
        user_limit = user_manager.get_last_n_messages_limit(event.sender_id)
        if user_limit is not None:
            source = f"your personal default of **{user_limit}**"
        else:
            source = f"the global default of **{LAST_N_MESSAGES_LIMIT}**"

        await event.reply(
            f"{BOT_META_INFO_PREFIX}This chat has no specific 'Last N' limit and uses {source}.{scope_note}"
        )


# --- New Feature Handlers ---


async def context_mode_handler(event):
    menu = await _personal_context_mode_menu(event, "private")
    await event.reply(menu.text, buttons=menu.buttons, parse_mode="md")


async def group_context_mode_handler(event):
    menu = await _personal_context_mode_menu(event, "group")
    await event.reply(menu.text, buttons=menu.buttons, parse_mode="md")


async def metadata_mode_handler(event):
    prefs = user_manager.get_prefs(event.sender_id)
    await bot_util.present_options(
        event,
        title="Set Private Chat Metadata Mode",
        options=METADATA_MODES,
        current_value=prefs.metadata_mode,
        callback_prefix="metadata_",
        awaiting_key="metadata_mode_selection",
        n_cols=1,
    )


async def group_metadata_mode_handler(event):
    prefs = user_manager.get_prefs(event.sender_id)
    await bot_util.present_options(
        event,
        title="Set Group Chat Metadata Mode",
        options=METADATA_MODES,
        current_value=prefs.group_metadata_mode,
        callback_prefix="groupmetadata_",
        awaiting_key="group_metadata_mode_selection",
        n_cols=1,
    )


def _stream_menu_text(prefs) -> str:
    lines = [
        "**Streaming**",
        "How an answer shows while it is written:",
        "• **Drafts**: Telegram's live preview"
        f"{', with a Stop button' if draft_stream.STOP_SUPPORTED else ''}. The "
        "answer then arrives as one new message. Telegram allows drafts only in "
        "private chats, so elsewhere they fall back to edits.",
        "• **Edits**: a message edited as the answer grows.",
        "",
        *stream_driver.stream_mode_lines(prefs),
    ]
    if not draft_stream.DRAFTS_SUPPORTED:
        lines.append(
            "\nThis bot's Telethon cannot send drafts, so every answer streams "
            "by edits."
        )
    return "\n".join(lines)


def _stream_menu_buttons(prefs) -> list:
    return stream_driver.stream_mode_rows(prefs, callback_prefix=STREAM_CALLBACK_PREFIX)


STREAM_USAGE = "Usage: `/stream`, or `/stream private|groups drafts|edits`."


async def stream_handler(event):
    """/stream: drafts or edits, for private chats and for groups."""
    if not IS_BOT:
        await send_info_message(
            event, "Draft streaming needs a bot account; answers stream by edits."
        )
        return
    user_id = event.sender_id
    args = (event.pattern_match.group("args") or "").split()
    if args:
        choice = stream_driver.stream_choice_of_args(args)
        if choice is None:
            await send_info_message(event, STREAM_USAGE, parse_mode="md")
            return
        user_manager.set_stream_mode(user_id, scope=choice.scope, mode=choice.mode)
    prefs = user_manager.get_prefs(user_id)
    await send_info_message(
        event,
        _stream_menu_text(prefs),
        parse_mode="md",
        buttons=_stream_menu_buttons(prefs),
    )


async def _stream_menu_press_handler(event, *, scope: str, mode: StreamMode):
    user_manager.set_stream_mode(event.sender_id, scope=scope, mode=mode)
    prefs = user_manager.get_prefs(event.sender_id)
    try:
        await event.edit(
            f"{BOT_META_INFO_PREFIX}{_stream_menu_text(prefs)}",
            parse_mode="md",
            buttons=_stream_menu_buttons(prefs),
        )
    except errors.rpcerrorlist.MessageNotModifiedError:
        pass
    await event.answer(f"{STREAM_SCOPE_NAMES[scope]}: {STREAM_MODE_NAMES[mode]}.")


async def sep_handler(event):
    """Switch to smart mode and set to until_separator context."""
    user_id = event.sender_id

    # Set user's context mode to smart (enables smart mode)
    user_manager.set_context_mode(user_id, "smart")

    # Set smart context mode to until_separator
    await set_smart_context_mode(user_id, "until_separator")

    topic_note = (
        " This applies outside topics; in this topic, use /contextModeHere."
        if _thread_topic_id(event) is not None
        else ""
    )
    await event.reply(
        f"{BOT_META_INFO_PREFIX}✅ Switched to **Smart Mode** with `Until Separator` context. "
        f"All messages will be included until you reply to a message or send `{CONTEXT_SEPARATOR}`."
        f"{topic_note}"
    )


async def group_activation_mode_handler(event):
    prefs = user_manager.get_prefs(event.sender_id)
    await bot_util.present_options(
        event,
        title="Set Group Chat Activation Mode",
        options=GROUP_ACTIVATION_MODES,
        current_value=prefs.group_activation_mode,
        callback_prefix="groupactivation_",
        awaiting_key="group_activation_mode_selection",
    )


async def _set_think_common(event, *, scope: str, topic_id: Optional[int] = None):
    """Shared body of /setthink and /setthinkhere. TOPIC_ID is the private
    topic /setthinkhere was sent in; there its menu has an Apply-to row."""
    chat_id = event.chat_id
    user_id = event.sender_id
    state = _think_menu_state(chat_id, user_id, scope=scope, topic_id=topic_id)
    config = llm_chat_config.load_config()
    if not await _guard_model_access(event, state.model, config=config):
        return

    if not state.spec.supports_reasoning_p():
        await event.reply(
            f"{BOT_META_INFO_PREFIX}`{state.model}` does not support a reasoning "
            "effort setting.",
            parse_mode="md",
        )
        return

    level_match = event.pattern_match.group(1)
    if level_match and level_match.strip():
        level = level_match.strip().lower()
        if level in RESET_KEYWORDS or level == REASONING_CLEAR_KEY:
            level = None
        elif not state.spec.supports_level_p(level):
            supported = ", ".join(f"`{lvl}`" for lvl in state.spec.reasoning_levels)
            await event.reply(
                f"{BOT_META_INFO_PREFIX}`{level}` is not supported by "
                f"`{state.model}`. Supported levels: {supported}.",
                parse_mode="md",
            )
            return

        _set_reasoning_level(
            chat_id,
            user_id,
            scope=scope,
            model=state.model,
            level=level,
            topic_id=topic_id,
        )
        cancel_input_flow(user_id)
        display = (
            _reasoning_level_display(level)
            if level
            else state.options[REASONING_CLEAR_KEY]
        )
        where = (
            f" in this topic{_whole_chat_hint(APPLY_TO_KIND_THINK)}"
            if scope == REASONING_SCOPE_TOPIC
            else ""
        )
        await event.reply(
            f"{BOT_META_INFO_PREFIX}✅ Reasoning effort for "
            f"`{state.model}` set to: **{display}**{where}",
            parse_mode="md",
        )
        return

    if topic_id is not None:
        await event.reply(
            _think_menu_text(state, scope=scope),
            buttons=_think_menu_rows(state, scope=scope, apply_to_p=True),
            parse_mode="md",
        )
        return
    await bot_util.present_options(
        event,
        title=_think_menu_title(state, scope=scope),
        options=state.options,
        current_value=state.current_value,
        callback_prefix=REASONING_SCOPE_CALLBACK_PREFIXES[scope],
        awaiting_key=REASONING_SCOPE_AWAITING_KEYS[scope],
    )


async def set_think_handler(event):
    await _set_think_common(event, scope=REASONING_SCOPE_PERSONAL)


async def set_think_here_handler(event):
    """Sets reasoning effort for the current chat only."""
    is_bot_admin = await util.isAdmin(event)
    is_group_admin = await util.is_group_admin(event)

    if not event.is_private and not (is_bot_admin or is_group_admin):
        await event.reply(
            f"{BOT_META_INFO_PREFIX}You must be a group admin or bot admin to use this command in a group."
        )
        return

    topic_id = _thread_topic_id(event)
    await _set_think_common(
        event,
        scope=REASONING_SCOPE_CHAT if topic_id is None else REASONING_SCOPE_TOPIC,
        topic_id=topic_id,
    )


async def tools_handler(event):
    prefs = user_manager.get_prefs(event.sender_id)
    # For this one, the current value is a list, so we handle it differently
    if IS_BOT:
        buttons = [
            tg_compat.callback_button(
                f"{'✅' if tool in prefs.enabled_tools else '❌'} {tool}",
                data=f"tool_{tool}",
            )
            for tool in AVAILABLE_TOOLS
        ]
        await event.reply(
            f"{BOT_META_INFO_PREFIX}**Manage Tools**",
            buttons=util.build_menu(buttons, n_cols=1),
        )
    else:
        menu_text = ["**Manage Tools**\n"]
        for i, tool in enumerate(AVAILABLE_TOOLS):
            prefix = "✅" if tool in prefs.enabled_tools else "❌"
            menu_text.append(f"{i + 1}. {prefix} {tool}")
        menu_text.append("\nReply with a number to toggle that tool.")
        start_input_flow(event, {"type": "tool_selection", "keys": AVAILABLE_TOOLS})
        await send_info_message(event, "\n".join(menu_text))


async def toggle_tool_handler(event):
    action = event.pattern_match.group(1)
    tool_name_req = event.pattern_match.group("tool_name").lower()
    matched_tool = next(
        (t for t in AVAILABLE_TOOLS if t.lower() == tool_name_req), None
    )
    if matched_tool:
        is_enabled = action == "enable"
        user_manager.set_tool_state(event.sender_id, matched_tool, enabled=is_enabled)
        await event.reply(
            f"{BOT_META_INFO_PREFIX}`{matched_tool}` has been **{action}d**."
        )
    else:
        await event.reply(
            f"{BOT_META_INFO_PREFIX}Unknown tool: `{tool_name_req}`. Available: {', '.join(AVAILABLE_TOOLS)}"
        )


async def json_mode_handler(event):
    """Toggles JSON mode."""
    is_enabled = user_manager.toggle_json_mode(event.sender_id)
    await event.reply(
        f"{BOT_META_INFO_PREFIX}JSON response mode has been **{'enabled' if is_enabled else 'disabled'}**."
    )


async def _may_change_chat_speech(event) -> bool:
    """Whether the sender may choose the speech settings of the whole chat."""
    return bool(
        event.is_private
        or await util.isAdmin(event)
        or await util.is_group_admin(event)
    )


GROUP_ADMIN_NEEDED = (
    f"{BOT_META_INFO_PREFIX}You must be a group admin or bot admin "
    "to use this command in a group."
)


async def tts_handler(event):
    """Handle /tts command - per-chat TTS model selection"""
    if not await _may_change_chat_speech(event):
        await event.reply(GROUP_ADMIN_NEEDED)
        return
    current_model = chat_manager.get_tts_model(event.chat_id)
    await bot_util.present_options(
        event,
        title="🔊 TTS Settings for this chat",
        options=tts_util.TTS_MODELS,
        current_value=current_model,
        callback_prefix="tts_",
        awaiting_key="tts_selection",
        n_cols=1,
    )


async def gemini_voice_handler(event):
    """Handle /geminiVoice - global voice selection"""
    current_voice = user_manager.get_tts_global_voice(event.sender_id)
    voice_options = {
        name: f"{name}: {desc}" for name, desc in tts_util.GEMINI_VOICES.items()
    }
    await bot_util.present_options(
        event,
        title="🎤 Default Gemini voice (all chats)",
        options=voice_options,
        current_value=current_voice,
        callback_prefix="voice_",
        awaiting_key="voice_selection",
        n_cols=3,
    )


async def gemini_voice_here_handler(event):
    """Handle /geminiVoiceHere - per-chat voice override"""
    if not await _may_change_chat_speech(event):
        await event.reply(GROUP_ADMIN_NEEDED)
        return

    current_voice = chat_manager.get_tts_voice_override(event.chat_id)
    global_voice = user_manager.get_tts_global_voice(event.sender_id)

    # Add "Use Global Default" option and format all voice options
    voice_options = {"": f"Use Global Default ({global_voice})"}
    voice_options.update(
        {name: f"{name}: {desc}" for name, desc in tts_util.GEMINI_VOICES.items()}
    )

    await bot_util.present_options(
        event,
        title="🎤 Gemini voice for this chat only",
        options=voice_options,
        current_value=current_voice or "",
        callback_prefix="voicehere_",
        awaiting_key="voice_here_selection",
        n_cols=3,
    )


@callback_util.hold_bare_answers
async def callback_handler(event):
    """Handles all inline button presses for the plugin (BOT MODE ONLY)."""
    data_str = event.data.decode("utf-8")
    user_id = event.sender_id
    #: @Claude Based on the Telethon documentation, I can now confirm that event.sender_id in a CallbackQuery event is indeed the ID of the person who clicked the button, not the original sender of the menu message.

    if data_str.startswith(CHATGPT_QUICKSTART_CALLBACK_PREFIX):
        await _chatgpt_quickstart_press(
            event, data_str[len(CHATGPT_QUICKSTART_CALLBACK_PREFIX) :]
        )
        return

    if data_str.startswith(LESSON_SPEECH_CALLBACK_PREFIX):
        await _lesson_speech_press(
            event, data_str[len(LESSON_SPEECH_CALLBACK_PREFIX) :]
        )
        return

    if data_str.startswith(CODEX_PANEL_CALLBACK_PREFIX):
        await _codex_panel_press(
            event, data_str[len(CODEX_PANEL_CALLBACK_PREFIX) :]
        )
        return

    if data_str.startswith(CODEX_POOL_CALLBACK_PREFIX):
        await _codex_pool_press(event, data_str[len(CODEX_POOL_CALLBACK_PREFIX) :])
        return

    if (
        data_str == "replychainhere_toggle"
        or data_str.startswith(("contexthere_", "lastnhere_"))
    ) and await _thread_topic_id_for_display(event) is not None:
        await event.answer(
            "This menu is outdated. Send /contextModeHere again.", alert=True
        )
        return

    if data_str.startswith(MODEL_MENU_CANCEL_PREFIX):
        await _model_menu_cancel_handler(
            event, scope=data_str[len(MODEL_MENU_CANCEL_PREFIX) :]
        )
        return

    if data_str.startswith(CODEX_USERS_CALLBACK_PREFIX):
        parts = data_str.split(":")
        if parts == ["cu", "add"]:
            if not await _codex_users_admin(event):
                await event.answer(ADMIN_ONLY_COMMAND_IGNORED, alert=True)
                return
            config = llm_chat_config.load_config()
            if not config.valid:
                await event.answer(
                    "The LLM chat access configuration is invalid.", alert=True
                )
                return
            await _start_codex_user_add(event)
            return
        if len(parts) == 4 and parts[:3] == ["cu", "add", "cancel"]:
            pending = CODEX_USERS_ADD_PENDING.get(_codex_add_key(event))
            if pending is None or not secrets.compare_digest(
                pending["token"], parts[3]
            ):
                await event.answer("This add-user prompt is stale.", alert=True)
                return
            CODEX_USERS_ADD_PENDING.pop(_codex_add_key(event), None)
            await event.answer("Add-user flow cancelled")
            if pending.get("request_id") is not None:
                await send_info_message(
                    event,
                    "Add-user flow cancelled.",
                    buttons=ReplyKeyboardHide(),
                    parse_mode=None,
                    reply_to=False,
                )
            try:
                await event.edit(buttons=None)
            except Exception:
                pass
            return
        if len(parts) == 4 and parts[:3] == ["cu", "add", "yes"]:
            pending = CODEX_USERS_ADD_PENDING.get(_codex_add_key(event))
            if (
                pending is None
                or pending.get("phase") != "confirm"
                or not secrets.compare_digest(pending["token"], parts[3])
            ):
                await event.answer("This add-user confirmation is stale.", alert=True)
                return
            pending["phase"] = "confirming"
            if not await _codex_users_admin(event):
                if CODEX_USERS_ADD_PENDING.get(_codex_add_key(event)) is pending:
                    CODEX_USERS_ADD_PENDING.pop(_codex_add_key(event), None)
                await event.answer(ADMIN_ONLY_COMMAND_IGNORED, alert=True)
                return
            if CODEX_USERS_ADD_PENDING.get(_codex_add_key(event)) is not pending:
                await event.answer("This add-user confirmation is stale.", alert=True)
                return
            config = llm_chat_config.load_config()
            if not config.valid:
                CODEX_USERS_ADD_PENDING.pop(_codex_add_key(event), None)
                await event.answer(
                    "The LLM chat access configuration is invalid.", alert=True
                )
                return
            target_id = pending["target_id"]
            if target_id in util.admins:
                CODEX_USERS_ADD_PENDING.pop(_codex_add_key(event), None)
                await event.answer(
                    "Bot administrators cannot be added to the explicit-user roster.",
                    alert=True,
                )
                return
            if target_id in _codex_user_ids(config):
                CODEX_USERS_ADD_PENDING.pop(_codex_add_key(event), None)
                if not await _show_codex_user_detail(event, target_id, edit=True):
                    await event.answer(
                        "That existing user can no longer be opened.", alert=True
                    )
                    return
                await event.answer(
                    f"User {target_id} already exists; opened existing settings"
                )
                return
            else:
                checked_id, _, error = await _resolve_codex_add_target(str(target_id))
                if CODEX_USERS_ADD_PENDING.get(_codex_add_key(event)) is not pending:
                    await event.answer(
                        "This add-user confirmation is stale.", alert=True
                    )
                    return
                if error or checked_id != target_id:
                    CODEX_USERS_ADD_PENDING.pop(_codex_add_key(event), None)
                    await event.answer(
                        error or "The target identity changed.", alert=True
                    )
                    return
                if not await _codex_users_admin(event):
                    if CODEX_USERS_ADD_PENDING.get(_codex_add_key(event)) is pending:
                        CODEX_USERS_ADD_PENDING.pop(_codex_add_key(event), None)
                    await event.answer(ADMIN_ONLY_COMMAND_IGNORED, alert=True)
                    return
                if CODEX_USERS_ADD_PENDING.get(_codex_add_key(event)) is not pending:
                    await event.answer(
                        "This add-user confirmation is stale.", alert=True
                    )
                    return
                # Claim the mutation synchronously. Cancellation and a second
                # confirmation become stale before the thread can write.
                CODEX_USERS_ADD_PENDING.pop(_codex_add_key(event), None)
                try:
                    await asyncio.to_thread(llm_chat_config.add_user, target_id)
                except llm_chat_config.ConfigUpdateError as exc:
                    await event.answer(
                        _truncate_utf16(str(exc) or "Could not add user.", 200),
                        alert=True,
                    )
                    return
            if not await _show_codex_user_detail(event, target_id, edit=True):
                await event.answer(
                    "The user was added, but the panel could not be refreshed.",
                    alert=True,
                )
                return
            await event.answer(f"User {target_id} is in the roster; opened settings")
            return
        if not await _codex_users_admin(event):
            await event.answer(ADMIN_ONLY_COMMAND_IGNORED, alert=True)
            return
        try:
            if parts == ["cu", "no"]:
                await event.answer()
                return
            if len(parts) == 3 and parts[1] == "p":
                await _show_codex_users(event, page=int(parts[2]), edit=True)
                await event.answer()
                return
            if len(parts) == 3 and parts[1] == "u":
                target_id = int(parts[2])
                if not await _show_codex_user_detail(event, target_id, edit=True):
                    raise ValueError
                await event.answer()
                return
            if parts == ["cu", "sh"]:
                try:
                    feedback = await _toggle_admin_share(event)
                except _PanelRefusal as refusal:
                    await event.answer(str(refusal), alert=True)
                    return
                await _show_codex_users(event, edit=True)
                await event.answer(feedback)
                return
            if len(parts) == 3 and parts[1] == "so":
                target_id = int(parts[2])
                mode = ADMIN_SHARE_NEXT_MODE[
                    key_sharing.admin_share_override(
                        service="openai", user_id=target_id
                    )
                ]
                key_sharing.set_admin_share_override(
                    service="openai", user_id=target_id, mode=mode
                )
                if not await _show_codex_user_detail(event, target_id, edit=True):
                    raise ValueError
                await event.answer(
                    f"Admin OpenAI share: {ADMIN_SHARE_MODE_LABELS[mode]}"
                )
                return
            if len(parts) == 3 and parts[1] == "models":
                target_id = int(parts[2])
                if not await _show_codex_user_models(event, target_id, edit=True):
                    raise ValueError
                await event.answer()
                return
            if len(parts) == 3 and parts[1] == "st":
                if not await _show_codex_user_stt(event, int(parts[2])):
                    raise ValueError
                await event.answer()
                return
            if len(parts) in (4, 5) and parts[1] in ("sp", "sb", "sm"):
                feedback = await _codex_users_stt_press(event, parts)
                if not await _show_codex_user_stt(event, int(parts[2])):
                    raise ValueError
                await event.answer(feedback)
                return
            if len(parts) == 5 and parts[1] == "a":
                target_id = int(parts[2])
                capability = {
                    "c": "codex_enabled",
                    "i": "imagegen_enabled",
                    "t": llm_chat_config.STT_CAPABILITY,
                }.get(parts[3])
                if capability is None or parts[4] not in ("0", "1"):
                    raise ValueError
                config = llm_chat_config.load_config()
                eligible, _ = await _eligible_codex_target(target_id, config)
                if not eligible:
                    raise ValueError
                enabled = parts[4] == "1"
                try:
                    updated = await asyncio.to_thread(
                        llm_chat_config.update_user_access,
                        target_id,
                        capability=capability,
                        enabled=enabled,
                    )
                except llm_chat_config.ConfigUpdateError as exc:
                    error_text = str(exc) or "Could not update the Codex user roster."
                    await event.answer(
                        error_text[:200],
                        alert=True,
                    )
                    return
                state = "enabled" if enabled else "disabled"
                label = {
                    "codex_enabled": "Codex",
                    "imagegen_enabled": "Image generation",
                    llm_chat_config.STT_CAPABILITY: "Transcribe",
                }[capability]
                feedback = f"{label} personal grant {state}"
                if capability == llm_chat_config.STT_CAPABILITY and enabled:
                    target = next(
                        user
                        for user in llm_chat_config.configured_users(updated)
                        if user.id == target_id
                    )
                    if _use_gpt_if_no_key(target):
                        feedback += ". They had no key there, so it now uses GPT."
                if not await _show_codex_user_detail(event, target_id, edit=True):
                    raise ValueError
                await event.answer(feedback)
                return
            if len(parts) == 4 and parts[1] == "m":
                target_id = int(parts[2])
                config = llm_chat_config.load_config()
                eligible, _ = await _eligible_codex_target(target_id, config)
                model_id = _codex_users_model_from_token(parts[3])
                if not eligible or model_id is None or _is_admin_only_model(model_id):
                    raise ValueError
                _apply_personal_model_choice(target_id, model_id)
                await _show_codex_user_models(event, target_id, edit=True)
                await event.answer(f"Set {target_id}'s personal default to {model_id}")
                return
            if len(parts) == 4 and parts[1] == "r":
                target_id = int(parts[2])
                config = llm_chat_config.load_config()
                eligible, _ = await _eligible_codex_target(target_id, config)
                if not eligible:
                    raise ValueError
                menu = _build_model_menu(
                    event.chat_id,
                    target_id,
                    scope=REASONING_SCOPE_PERSONAL,
                    admin_p=False,
                    codex_p=True,
                )
                level_key = parts[3]
                if f"{REASONING_MENU_KEY_PREFIX}{level_key}" not in menu.options:
                    raise ValueError
                feedback = _apply_reasoning_choice(
                    event.chat_id,
                    target_id,
                    scope=REASONING_SCOPE_PERSONAL,
                    model=menu.current_value,
                    level_key=level_key,
                )
                if feedback is None:
                    raise ValueError
                if not await _show_codex_user_models(event, target_id, edit=True):
                    raise ValueError
                await event.answer(feedback)
                return
        except stt_preferences.PreferencesError as exc:
            await event.answer(str(exc), alert=True)
            return
        except (ValueError, OverflowError):
            pass
        await event.answer("This Codex user menu is invalid or stale.", alert=True)
        return

    if data_str.startswith(CODEX_QUOTA_CALLBACK_PREFIX):
        parts = data_str.split(":")
        #: Owner and deadline travel in the payload, so both checks survive a
        #: restart and need no server-side record of the panel.
        if len(parts) < 3 or not parts[2].lstrip("-").isdigit():
            await event.answer("This quota panel is invalid.", alert=True)
            return
        if int(parts[2]) != user_id:
            await event.answer("This panel belongs to another user.", alert=True)
            return
        if not await _may_see_codex_status(event):
            await event.answer(CODEX_ACCESS_DENIED, alert=True)
            return

        action = parts[1]
        if action == "r":
            if len(parts) != 4 or not parts[3].lstrip("-").isdigit():
                await event.answer("This quota panel is invalid.", alert=True)
                return
            await _answer_from_luna_reserve(event, message_id=int(parts[3]))
            return
        if action == "a":
            #: The state button. Nothing to write; say what is already true.
            current = user_manager.get_codex_quota_fallback(user_id)
            await event.answer(
                (
                    f"Already using {_model_display_name(current.model)}."
                    if current is not None
                    else "That stand-in is no longer active."
                ),
                alert=True,
            )
            return
        if action == "u":
            feedback = _apply_codex_quota_choice(user_id, key="")
        elif action == "s":
            if len(parts) != 5 or not parts[4].lstrip("-").isdigit():
                await event.answer("This quota panel is invalid.", alert=True)
                return
            candidate = next(
                (
                    item
                    for item in _codex_quota_candidates(user_id)
                    if item.token == parts[3]
                ),
                None,
            )
            if candidate is None:
                await event.answer("That option is no longer offered.", alert=True)
                return
            if not candidate.usable_p:
                await event.answer(
                    (
                        f"{_model_display_name(candidate.model)} needs"
                        f" {candidate.setkey_command} first."
                        if candidate.setkey_command
                        else f"{_model_display_name(candidate.model)} is not"
                        " available right now."
                    ),
                    alert=True,
                )
                return
            try:
                deadline = datetime.fromtimestamp(int(parts[4]), tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                await event.answer("This quota panel is invalid.", alert=True)
                return
            if deadline <= datetime.now(timezone.utc):
                await event.answer("That quota window has already passed.", alert=True)
                deadline = None
            if deadline is not None:
                feedback = _apply_codex_quota_choice(
                    user_id, key=parts[3], deadline=deadline
                )
            else:
                feedback = None
        else:
            await event.answer("This quota panel is invalid.", alert=True)
            return

        panel = _codex_quota_panel(
            user_id,
            chat_id=event.chat_id,
            topic_id=await _thread_topic_id_for_display(event),
            usage=await codex_util.fetch_codex_usage(),
            fallback=user_manager.get_codex_quota_fallback(user_id),
        )
        await _show_codex_quota_panel(event, panel, edit=True)
        if feedback is not None:
            await event.answer(_truncate_utf16(feedback, 200))
        return

    prefs = user_manager.get_prefs(user_id)
    config = llm_chat_config.load_config()
    codex_p = await llm_chat_config.can_use_codex(event, config)

    if data_str.startswith("model_"):
        admin_p = await util.isAdmin(event)
        model_id = bot_util.unsanitize_callback_data(data_str.split("_", 1)[1])
        level_key = _reasoning_menu_key_level(model_id)

        if level_key is not None:
            selected_model = _scope_selected_model(
                event.chat_id, user_id, scope=REASONING_SCOPE_PERSONAL
            )
            if not await _can_user_access_model(event, selected_model, config=config):
                await event.answer(_model_access_denial(selected_model), alert=True)
                return
            feedback = await _apply_reasoning_menu_choice(
                event, scope=REASONING_SCOPE_PERSONAL, level_key=level_key
            )
            if feedback is None:
                await event.answer(ADMIN_ONLY_COMMAND_IGNORED, alert=True)
                return
        else:
            model_choices = _model_choices_for_access(admin_p=admin_p, codex_p=codex_p)
            if model_id not in model_choices or not await _can_user_access_model(
                event, model_id, config=config
            ):
                await event.answer(_model_access_denial(model_id), alert=True)
                return
            _apply_personal_model_choice(user_id, model_id)
            cancel_input_flow(user_id)  # Cancel the custom input flow
            feedback = f"Model set to {model_choices[model_id]}"

        menu = _build_model_menu(
            event.chat_id,
            user_id,
            scope=REASONING_SCOPE_PERSONAL,
            admin_p=admin_p,
            codex_p=codex_p,
        )
        #: Before the edit, which answers the press itself and would swallow
        #: this toast.
        await event.answer(feedback)
        await event.edit(buttons=_model_menu_rows(menu, scope=REASONING_SCOPE_PERSONAL))

    elif data_str.startswith("topictitle:"):
        setting, _, choice = data_str[len("topictitle:") :].partition(":")
        if setting != "initial" or choice not in topic_titles.INITIAL_NAME_STYLES:
            await event.answer("Unknown topic title setting.", alert=True)
            return
        user_manager.set_topic_initial_name(user_id, style=choice)
        menu = _build_title_model_menu(
            user_id, admin_p=await util.isAdmin(event), codex_p=codex_p
        )
        await event.answer(
            f"Initial topic name: {topic_titles.INITIAL_NAME_STYLES[choice]}"
        )
        await event.edit(buttons=_model_menu_rows(menu, scope=MODEL_MENU_SCOPE_TITLE))

    elif data_str.startswith(MODEL_MENU_CALLBACK_PREFIXES[MODEL_MENU_SCOPE_TITLE]):
        choice = bot_util.unsanitize_callback_data(data_str.split("_", 1)[1])
        menu = _build_title_model_menu(
            user_id, admin_p=await util.isAdmin(event), codex_p=codex_p
        )
        if choice not in menu.options or (
            choice != title_util.AUTO_TITLE_MODEL
            and not await _can_user_access_model(event, choice, config=config)
        ):
            await event.answer(_model_access_denial(choice), alert=True)
            return
        user_manager.set_title_model(user_id, choice)
        cancel_input_flow(user_id)
        menu.current_value = choice
        await event.answer(f"Title model set to {menu.options[choice]}")
        await event.edit(buttons=_model_menu_rows(menu, scope=MODEL_MENU_SCOPE_TITLE))

    elif data_str.startswith(
        (
            MODEL_MENU_CALLBACK_PREFIXES[REASONING_SCOPE_CHAT],
            MODEL_MENU_CALLBACK_PREFIXES[REASONING_SCOPE_TOPIC],
        )
    ):
        scope = (
            REASONING_SCOPE_TOPIC
            if data_str.startswith(MODEL_MENU_CALLBACK_PREFIXES[REASONING_SCOPE_TOPIC])
            else REASONING_SCOPE_CHAT
        )
        admin_p = await util.isAdmin(event)
        chat_id = event.chat_id
        model_id = bot_util.unsanitize_callback_data(data_str.split("_", 1)[1])
        level_key = _reasoning_menu_key_level(model_id)

        if not event.is_private and not (admin_p or await util.is_group_admin(event)):
            await event.answer(
                "You must be a group admin or bot admin to change this chat's"
                " settings.",
                alert=True,
            )
            return
        #: A chat menu in a topic needs it too, to keep its Apply-to row.
        topic_id = await _thread_topic_id_for_display(event)
        if scope == REASONING_SCOPE_TOPIC and topic_id is None:
            await event.answer(MENU_TOPIC_UNKNOWN, alert=True)
            return

        if level_key is not None:
            selected_model = _scope_selected_model(
                chat_id, user_id, scope=scope, topic_id=topic_id
            )
            if not await _can_user_access_model(event, selected_model, config=config):
                await event.answer(_model_access_denial(selected_model), alert=True)
                return
            feedback_msg = await _apply_reasoning_menu_choice(
                event, scope=scope, level_key=level_key, topic_id=topic_id
            )
            if feedback_msg is None:
                await event.answer(ADMIN_ONLY_COMMAND_IGNORED, alert=True)
                return
        else:
            model_options = (
                _topic_model_options_for_access
                if scope == REASONING_SCOPE_TOPIC
                else _chat_model_options_for_access
            )(admin_p=admin_p, codex_p=codex_p)
            if model_id not in model_options or not await _can_user_access_model(
                event, model_id, config=config
            ):
                await event.answer(_model_access_denial(model_id), alert=True)
                return
            #: The empty key is "Not Set": the layer inherits again.
            feedback_msg = _apply_here_model_choice(
                chat_id,
                user_id,
                scope=scope,
                topic_id=topic_id,
                model=model_id or None,
            )
            cancel_input_flow(user_id)  # Cancel the custom input flow

        menu = _build_model_menu(
            chat_id,
            user_id,
            scope=scope,
            admin_p=admin_p,
            codex_p=codex_p,
            topic_id=topic_id,
        )
        #: Before the edit, which answers the press itself and would swallow
        #: this toast.
        await event.answer(feedback_msg)
        await event.edit(
            buttons=_model_menu_rows(menu, scope=scope, apply_to_p=topic_id is not None)
        )

    elif data_str.startswith(APPLY_TO_CALLBACK_PREFIX):
        kind, _, scope = data_str[len(APPLY_TO_CALLBACK_PREFIX) :].partition(":")
        await _apply_to_press_handler(event, kind=kind, scope=scope)

    elif data_str.startswith(TOPIC_CONTEXT_CALLBACK_PREFIX):
        scope, _, choice = data_str[len(TOPIC_CONTEXT_CALLBACK_PREFIX) :].partition(":")
        await _topic_context_press_handler(event, scope=scope, choice=choice)

    elif data_str.startswith(PROMPT_MENU_CALLBACK_PREFIX):
        action, _, scope = data_str[len(PROMPT_MENU_CALLBACK_PREFIX) :].partition(":")
        await _prompt_menu_press_handler(event, action=action, scope=scope)

    elif data_str.startswith(tuple(REASONING_SCOPE_CALLBACK_PREFIXES.values())):
        scope = next(
            scope
            for scope, prefix in REASONING_SCOPE_CALLBACK_PREFIXES.items()
            if data_str.startswith(prefix)
        )
        if scope == REASONING_SCOPE_CHAT and not event.is_private:
            if not (await util.isAdmin(event) or await util.is_group_admin(event)):
                await event.answer(
                    "You must be a group admin or bot admin to change this chat's"
                    " reasoning effort.",
                    alert=True,
                )
                return
        #: The personal menu never has an Apply-to row, and ignores topics.
        topic_id = (
            None
            if scope == REASONING_SCOPE_PERSONAL
            else await _thread_topic_id_for_display(event)
        )
        if scope == REASONING_SCOPE_TOPIC and topic_id is None:
            await event.answer(MENU_TOPIC_UNKNOWN, alert=True)
            return

        level = bot_util.unsanitize_callback_data(data_str.split("_", 1)[1])
        state = _think_menu_state(
            event.chat_id, user_id, scope=scope, topic_id=topic_id
        )
        if not await _can_user_access_model(event, state.model, config=config):
            await event.answer(_model_access_denial(state.model), alert=True)
            return
        if level != REASONING_CLEAR_KEY and not state.spec.supports_level_p(level):
            await event.answer(
                f"{level} is not supported by {_model_display_name(state.model)}.",
                alert=True,
            )
            return

        _set_reasoning_level(
            event.chat_id,
            user_id,
            scope=scope,
            model=state.model,
            level=None if level == REASONING_CLEAR_KEY else level,
            topic_id=topic_id,
        )
        state = _think_menu_state(
            event.chat_id, user_id, scope=scope, topic_id=topic_id
        )
        await event.edit(
            buttons=_think_menu_rows(
                state, scope=scope, apply_to_p=topic_id is not None
            )
        )
        await event.answer("Reasoning effort updated.")
    elif data_str.startswith(GEMINI_PROVIDER_CALLBACK_PREFIX):
        await _gemini_provider_press_handler(
            event, data_str[len(GEMINI_PROVIDER_CALLBACK_PREFIX) :]
        )
    elif data_str.startswith(OPENAI_PROVIDER_CALLBACK_PREFIX):
        await _openai_provider_press_handler(
            event, data_str[len(OPENAI_PROVIDER_CALLBACK_PREFIX) :]
        )
    elif data_str.startswith(KEYS_CALLBACK_PREFIX):
        await _keys_press_handler(event, data_str[len(KEYS_CALLBACK_PREFIX) :])
    elif data_str.startswith(STREAM_CALLBACK_PREFIX):
        choice = stream_driver.stream_choice(data_str[len(STREAM_CALLBACK_PREFIX) :])
        await _stream_menu_press_handler(event, scope=choice.scope, mode=choice.mode)
    elif data_str.startswith("tool_"):
        tool_name = data_str.split("_")[1]
        is_enabled = tool_name not in prefs.enabled_tools
        user_manager.set_tool_state(user_id, tool_name, enabled=is_enabled)
        prefs = user_manager.get_prefs(user_id)  # update prefs
        buttons = [
            tg_compat.callback_button(
                f"{'✅' if tool in prefs.enabled_tools else '❌'} {tool}",
                data=f"tool_{tool}",
            )
            for tool in AVAILABLE_TOOLS
        ]
        await event.edit(buttons=util.build_menu(buttons, n_cols=1))
        await event.answer(f"{tool_name} {'enabled' if is_enabled else 'disabled'}.")
    elif data_str in ("replychain_private", "replychain_group", "replychain_user"):
        new_val = user_manager.toggle_include_reply_chain(user_id)
        kind = "group" if data_str == "replychain_group" else "private"
        try:
            await _edit_personal_context_mode_menu(event, kind)
        except errors.rpcerrorlist.MessageNotModifiedError:
            pass
        await event.answer(
            f"Include Reply Chain {'enabled' if new_val else 'disabled'}."
        )
    elif data_str == "replychainhere_toggle":
        is_bot_admin = await util.isAdmin(event)
        is_group_admin = await util.is_group_admin(event)
        if not event.is_private and not (is_bot_admin or is_group_admin):
            await event.answer(
                "You must be a group admin or bot admin to change chat settings."
            )
            return
        new_val = chat_manager.toggle_include_reply_chain(event.chat_id)
        try:
            await _edit_chat_context_mode_menu(event)
        except errors.rpcerrorlist.MessageNotModifiedError:
            pass
        await event.answer(
            f"Include Reply Chain {'enabled' if new_val else 'disabled'} for this chat."
        )
    elif data_str.startswith("lastn_user_private_") or data_str.startswith(
        "lastn_user_group_"
    ):
        kind = "group" if data_str.startswith("lastn_user_group_") else "private"
        value = data_str.rsplit("_", 1)[1]
        if value == "reset":
            user_manager.set_last_n_messages_limit(user_id, None)
            feedback = (
                f"Personal Last N reset to global default {LAST_N_MESSAGES_LIMIT}."
            )
        else:
            limit = int(value)
            user_manager.set_last_n_messages_limit(user_id, limit)
            feedback = f"Personal Last N set to {limit}."
        try:
            await _edit_personal_context_mode_menu(event, kind)
        except errors.rpcerrorlist.MessageNotModifiedError:
            pass
        await event.answer(feedback)
    elif data_str.startswith(THREAD_LAST_N_CALLBACK_PREFIX):
        value = data_str[len(THREAD_LAST_N_CALLBACK_PREFIX) :]
        if value == "reset":
            user_manager.set_thread_last_n_messages_limit(user_id, None)
            feedback = f"Topic limit reset to default {THREAD_LAST_N_MESSAGES_LIMIT}."
        else:
            limit = _parse_last_n_limit(value)
            user_manager.set_thread_last_n_messages_limit(user_id, limit)
            feedback = f"Topic limit set to {limit}."
        try:
            await _edit_personal_context_mode_menu(event, "private")
        except errors.rpcerrorlist.MessageNotModifiedError:
            pass
        await event.answer(feedback)
    elif data_str.startswith("lastnhere_"):
        is_bot_admin = await util.isAdmin(event)
        is_group_admin = await util.is_group_admin(event)

        if not event.is_private and not (is_bot_admin or is_group_admin):
            await event.answer(
                "You must be a group admin or bot admin to change chat Last N limit."
            )
            return

        value = data_str.rsplit("_", 1)[1]
        if value == "reset":
            chat_manager.set_last_n_messages_limit(event.chat_id, None)
            feedback = "Chat Last N reset; using personal/global default."
        else:
            limit = int(value)
            chat_manager.set_last_n_messages_limit(event.chat_id, limit)
            feedback = f"Chat Last N set to {limit}."
        try:
            await _edit_chat_context_mode_menu(event)
        except errors.rpcerrorlist.MessageNotModifiedError:
            pass
        await event.answer(feedback)
    elif data_str.startswith("context_"):
        mode = data_str.split("_", 1)[1]
        user_manager.set_context_mode(user_id, mode)
        prefs = user_manager.get_prefs(user_id)  # update prefs

        try:
            await _edit_personal_context_mode_menu(event, "private")
        except errors.rpcerrorlist.MessageNotModifiedError:
            pass
        await event.answer("Private context mode updated.")
    elif data_str.startswith("contexthere_"):
        # Check admin permissions for chat context mode changes
        is_bot_admin = await util.isAdmin(event)
        is_group_admin = await util.is_group_admin(event)

        if not event.is_private and not (is_bot_admin or is_group_admin):
            await event.answer(
                "You must be a group admin or bot admin to change chat context mode."
            )
            return

        mode = data_str.split("_", 1)[1]

        # If user selected "not_set", we store None
        mode_to_set = None if mode == "not_set" else mode
        chat_manager.set_context_mode(event.chat_id, mode_to_set)

        try:
            await _edit_chat_context_mode_menu(event)
        except errors.rpcerrorlist.MessageNotModifiedError:
            pass  # Ignore if nothing changed

        await event.answer("Chat context mode updated.")
    elif data_str.startswith("groupcontext_"):
        mode = data_str.split("_", 1)[1]
        user_manager.set_group_context_mode(user_id, mode)
        prefs = user_manager.get_prefs(user_id)  # update prefs
        try:
            await _edit_personal_context_mode_menu(event, "group")
        except errors.rpcerrorlist.MessageNotModifiedError:
            pass
        await event.answer("Group context mode updated.")
    elif data_str.startswith("metadata_"):
        mode = data_str.split("_", 1)[1]
        user_manager.set_metadata_mode(user_id, mode)
        prefs = user_manager.get_prefs(user_id)
        buttons = [
            tg_compat.callback_button(
                f"✅ {name}" if key == prefs.metadata_mode else name,
                data=f"metadata_{key}",
            )
            for key, name in METADATA_MODES.items()
        ]
        await event.edit(buttons=util.build_menu(buttons, n_cols=1))
        await event.answer("Private metadata mode updated.")
    elif data_str.startswith("groupmetadata_"):
        mode = data_str.split("_", 1)[1]
        user_manager.set_group_metadata_mode(user_id, mode)
        prefs = user_manager.get_prefs(user_id)
        buttons = [
            tg_compat.callback_button(
                f"✅ {name}" if key == prefs.group_metadata_mode else name,
                data=f"groupmetadata_{key}",
            )
            for key, name in METADATA_MODES.items()
        ]
        await event.edit(buttons=util.build_menu(buttons, n_cols=1))
        await event.answer("Group metadata mode updated.")
    elif data_str.startswith("groupactivation_"):
        mode = data_str.split("_", 1)[1]
        user_manager.set_group_activation_mode(user_id, mode)
        prefs = user_manager.get_prefs(user_id)  # update prefs
        buttons = [
            tg_compat.callback_button(
                f"✅ {name}" if key == prefs.group_activation_mode else name,
                data=f"groupactivation_{key}",
            )
            for key, name in GROUP_ACTIVATION_MODES.items()
        ]
        await event.edit(buttons=util.build_menu(buttons, n_cols=2))
        await event.answer("Group activation mode updated.")
    elif data_str.startswith("tts_"):
        model = bot_util.unsanitize_callback_data(data_str.split("_", 1)[1])
        if not await _may_change_chat_speech(event):
            await event.answer("Admin access required.", alert=True)
            return
        if model not in tts_util.TTS_MODELS:
            await event.answer(
                "That model is no longer offered. Send /tts again.", alert=True
            )
            return
        chat_manager.set_tts_model(event.chat_id, model)
        buttons = [
            tg_compat.callback_button(
                f"✅ {name}" if key == model else name,
                data=f"tts_{key}",
            )
            for key, name in tts_util.TTS_MODELS.items()
        ]
        await event.edit(buttons=util.build_menu(buttons, n_cols=1))
        await event.answer(f"TTS set to {tts_util.TTS_MODELS[model]}")
    elif data_str.startswith("voice_"):
        voice = data_str.split("_", 1)[1]
        user_manager.set_tts_global_voice(user_id, voice)
        buttons = [
            tg_compat.callback_button(
                f"✅ {name}: {desc}" if name == voice else f"{name}: {desc}",
                data=f"voice_{name}",
            )
            for name, desc in tts_util.GEMINI_VOICES.items()
        ]
        await event.edit(buttons=util.build_menu(buttons, n_cols=3))
        await event.answer(f"Global voice set to {voice}")
    elif data_str.startswith("voicehere_"):
        voice = data_str.split("_", 1)[1]
        if not await _may_change_chat_speech(event):
            await event.answer("Admin access required.", alert=True)
            return

        chat_manager.set_tts_voice_override(event.chat_id, voice if voice else None)
        global_voice = user_manager.get_tts_global_voice(user_id)

        # Rebuild options with current selection and consistent formatting
        voice_options = {"": f"Use Global Default ({global_voice})"}
        voice_options.update(
            {name: f"{name}: {desc}" for name, desc in tts_util.GEMINI_VOICES.items()}
        )

        buttons = [
            tg_compat.callback_button(
                f"✅ {display}" if key == voice else display,
                data=f"voicehere_{key}",
            )
            for key, display in voice_options.items()
        ]
        await event.edit(buttons=util.build_menu(buttons, n_cols=3))
        voice_name = voice if voice else f"Global Default ({global_voice})"
        await event.answer(f"Chat voice set to {voice_name}")
    elif data_str.startswith("livemodel_"):
        model_key = bot_util.unsanitize_callback_data(data_str.split("_", 1)[1])
        user_manager.set_live_model(user_id, model_key)
        cancel_input_flow(user_id)
        prefs = user_manager.get_prefs(user_id)  # update prefs

        # Rebuild buttons with current selection
        live_model_options = {
            "gemini-2.5-flash-preview-native-audio-dialog": "Gemini 2.5 Flash (Native Audio Dialog)",
            "gemini-2.5-flash-exp-native-audio-thinking-dialog": "Gemini 2.5 Flash (Native Audio + Thinking)",
            "gemini-live-2.5-flash-preview": "Gemini Live 2.5 Flash Preview",
            "gemini-2.0-flash-live-001": "Gemini 2.0 Flash Live",
        }

        buttons = [
            tg_compat.callback_button(
                f"✅ {display}" if key == prefs.live_model else display,
                data=f"livemodel_{bot_util.sanitize_callback_data(key)}",
            )
            for key, display in live_model_options.items()
        ]
        await event.edit(buttons=util.build_menu(buttons, n_cols=1))
        await event.answer(f"Live model set to {live_model_options[model_key]}")

    else:
        #: A button from a feature or version that is gone.
        await event.answer("This button is no longer valid.", alert=True)


#: The flows whose answer is a model ID (or a `think:` key), by the layer
#: they write.
MODEL_FLOW_SCOPES = {
    "model": REASONING_SCOPE_PERSONAL,
    "chatmodel": REASONING_SCOPE_CHAT,
    "topicmodel": REASONING_SCOPE_TOPIC,
}


async def generic_input_handler(event):
    """Handles plain-text submissions for interactive commands."""
    user_id = event.sender_id
    text = event.text.strip()
    flow_data = pending_input_flow(event)
    if not flow_data:
        return

    input_type = flow_data.get("type")
    config = llm_chat_config.load_config()

    if input_type in ("chatmodel", "think_here_selection") and not event.is_private:
        if not (await util.isAdmin(event) or await util.is_group_admin(event)):
            cancel_input_flow(user_id)
            await send_info_message(
                event,
                "You must be a group admin or bot admin to change this chat's settings.",
            )
            return

    if text.lower() in CANCEL_KEYWORDS:
        cancel_input_flow(user_id)
        await _close_menu_of(event, flow_data)
        await send_info_message(event, "Process cancelled.")
        return

    #: The model menus end with `think:<level>` entries; treat those as an
    #: effort change rather than a custom model ID.
    if input_type in MODEL_FLOW_SCOPES:
        level_key = _reasoning_menu_key_level(text)
        if level_key is not None:
            scope = MODEL_FLOW_SCOPES[input_type]
            topic_id = _flow_topic_id(flow_data)
            selected_model = _scope_selected_model(
                event.chat_id, user_id, scope=scope, topic_id=topic_id
            )
            if not await _guard_model_access(event, selected_model, config=config):
                cancel_input_flow(user_id)
                return
            feedback = await _apply_reasoning_menu_choice(
                event, scope=scope, level_key=level_key, topic_id=topic_id
            )
            if feedback is None:
                await send_info_message(
                    event, f"`{level_key}` is not supported by this model."
                )
            else:
                await send_info_message(event, f"✅ {feedback}")
            cancel_input_flow(user_id)
            return

    # Handle simple text inputs
    if input_type == "model":
        if not await _guard_model_access(event, text, config=config):
            cancel_input_flow(user_id)
            return
        _apply_personal_model_choice(user_id, text)
        await send_info_message(event, f"✅ Model updated to: `{text}`")
    elif input_type == "titlemodel":
        if text.lower() in (title_util.AUTO_TITLE_MODEL, *RESET_KEYWORDS):
            text = title_util.AUTO_TITLE_MODEL
        elif not await _guard_model_access(event, text, config=config):
            cancel_input_flow(user_id)
            return
        user_manager.set_title_model(user_id, text)
        await send_info_message(event, f"✅ Title model updated to: `{text}`")
    elif input_type == "chatmodel":
        chat_id = flow_data.get("chat_id", event.chat_id)
        if text.lower() in RESET_KEYWORDS:
            _apply_chat_model_choice(chat_id, user_id, model=None)
            await event.reply(
                f"{BOT_META_INFO_PREFIX}✅ This chat's model cleared (using personal default)"
            )
        else:
            if not await _guard_model_access(event, text, config=config):
                cancel_input_flow(user_id)
                return
            _apply_chat_model_choice(chat_id, user_id, model=text)
            await event.reply(
                f"{BOT_META_INFO_PREFIX}✅ This chat's model updated to: `{text}`"
            )
    elif input_type == "topicmodel":
        chat_id = flow_data.get("chat_id", event.chat_id)
        model = None if text.lower() in RESET_KEYWORDS else text
        if model is not None and not await _guard_model_access(
            event, model, config=config
        ):
            cancel_input_flow(user_id)
            return
        feedback = _apply_here_model_choice(
            chat_id,
            user_id,
            scope=REASONING_SCOPE_TOPIC,
            topic_id=_flow_topic_id(flow_data),
            model=model,
        )
        await send_info_message(event, f"✅ {feedback}")
    elif input_type == "systemprompthere":
        scope = flow_data["scope"]
        clear_p = text.lower() in RESET_KEYWORDS
        _set_layer_system_prompt(
            flow_data.get("chat_id", event.chat_id),
            scope=scope,
            topic_id=_flow_topic_id(flow_data),
            prompt=None if clear_p else text,
        )
        cancel_input_flow(user_id)
        outcome = "Cleared." if clear_p else "Updated."
        await _close_menu_of(event, flow_data, outcome=outcome)
        where = "This topic's" if scope == REASONING_SCOPE_TOPIC else "This chat's"
        await send_info_message(
            event,
            f"✅ {where} system prompt has been {'cleared' if clear_p else 'updated'}.",
        )
    elif input_type == "system_prompt":
        if text.lower() in RESET_KEYWORDS:
            user_manager.set_system_prompt(user_id, "")
            await event.reply(
                f"{BOT_META_INFO_PREFIX}✅ System prompt reset to default."
            )
        else:
            user_manager.set_system_prompt(user_id, text)
            await send_info_message(event, "✅ System prompt updated.")
    # Handle numeric menu selections
    elif input_type and input_type.endswith("_selection"):
        try:
            choice_idx = int(text) - 1
            option_keys = flow_data.get("keys", [])
            if 0 <= choice_idx < len(option_keys):
                selected_key = option_keys[choice_idx]
                if input_type == "context_mode_selection":
                    user_manager.set_context_mode(user_id, selected_key)
                    await event.reply(
                        f"{BOT_META_INFO_PREFIX}✅ Private context mode set to: **{CONTEXT_MODE_NAMES[selected_key]}**"
                    )
                elif input_type == "group_context_mode_selection":
                    user_manager.set_group_context_mode(user_id, selected_key)
                    await event.reply(
                        f"{BOT_META_INFO_PREFIX}✅ Group context mode set to: **{CONTEXT_MODE_NAMES[selected_key]}**"
                    )
                elif input_type == "context_mode_here_selection":
                    mode_to_set = None if selected_key == "not_set" else selected_key
                    chat_manager.set_context_mode(event.chat_id, mode_to_set)

                    # Fetch the display name for the confirmation message
                    display_name = NOT_SET_HERE_DISPLAY_NAME
                    if mode_to_set:
                        display_name = CONTEXT_MODE_NAMES[mode_to_set]

                    await event.reply(
                        f"{BOT_META_INFO_PREFIX}✅ This chat's context mode has been set to: **{display_name}**"
                    )
                elif input_type == "metadata_mode_selection":
                    user_manager.set_metadata_mode(user_id, selected_key)
                    await event.reply(
                        f"{BOT_META_INFO_PREFIX}✅ Private metadata mode set to: **{METADATA_MODES[selected_key]}**"
                    )
                elif input_type == "group_metadata_mode_selection":
                    user_manager.set_group_metadata_mode(user_id, selected_key)
                    await event.reply(
                        f"{BOT_META_INFO_PREFIX}✅ Group metadata mode set to: **{METADATA_MODES[selected_key]}**"
                    )
                elif input_type == "codexquota_selection":
                    deadline_epoch = flow_data.get("deadline")
                    deadline = (
                        datetime.fromtimestamp(deadline_epoch, tz=timezone.utc)
                        if isinstance(deadline_epoch, int)
                        else None
                    )
                    feedback = _apply_codex_quota_choice(
                        user_id, key=selected_key, deadline=deadline
                    )
                    await event.reply(f"{BOT_META_INFO_PREFIX}✅ {feedback}")
                elif input_type == "group_activation_mode_selection":
                    user_manager.set_group_activation_mode(user_id, selected_key)
                    await event.reply(
                        f"{BOT_META_INFO_PREFIX}✅ Group activation mode set to: **{GROUP_ACTIVATION_MODES[selected_key]}**"
                    )
                elif input_type in (
                    "think_selection",
                    "think_here_selection",
                ):
                    scope = (
                        REASONING_SCOPE_CHAT
                        if input_type == "think_here_selection"
                        else REASONING_SCOPE_PERSONAL
                    )
                    state = _think_menu_state(event.chat_id, user_id, scope=scope)
                    if not await _guard_model_access(event, state.model, config=config):
                        return
                    level = (
                        None if selected_key == REASONING_CLEAR_KEY else selected_key
                    )
                    if level is not None and not state.spec.supports_level_p(level):
                        await event.reply(
                            f"{BOT_META_INFO_PREFIX}`{level}` is not supported by "
                            f"`{state.model}`.",
                            parse_mode="md",
                        )
                        return
                    _set_reasoning_level(
                        event.chat_id,
                        user_id,
                        scope=scope,
                        model=state.model,
                        level=level,
                    )
                    await event.reply(
                        f"{BOT_META_INFO_PREFIX}✅ Reasoning effort for "
                        f"`{state.model}` updated.",
                        parse_mode="md",
                    )
                elif input_type == "tool_selection":
                    prefs = user_manager.get_prefs(user_id)
                    is_enabled = selected_key not in prefs.enabled_tools
                    user_manager.set_tool_state(user_id, selected_key, is_enabled)
                    await event.reply(
                        f"{BOT_META_INFO_PREFIX}✅ Tool **{selected_key}** has been {'enabled' if is_enabled else 'disabled'}."
                    )
                elif input_type == "tts_selection":
                    if not await _may_change_chat_speech(event):
                        await event.reply(GROUP_ADMIN_NEEDED)
                        return
                    chat_manager.set_tts_model(event.chat_id, selected_key)
                    await event.reply(
                        f"{BOT_META_INFO_PREFIX}✅ TTS model set to: **{tts_util.TTS_MODELS[selected_key]}**"
                    )
                elif input_type == "voice_selection":
                    user_manager.set_tts_global_voice(user_id, selected_key)
                    await event.reply(
                        f"{BOT_META_INFO_PREFIX}✅ Global voice set to: **{selected_key}: {tts_util.GEMINI_VOICES[selected_key]}**"
                    )
                elif input_type == "voice_here_selection":
                    if not await _may_change_chat_speech(event):
                        await event.reply(GROUP_ADMIN_NEEDED)
                        return

                    voice_to_set = None if selected_key == "" else selected_key
                    chat_manager.set_tts_voice_override(event.chat_id, voice_to_set)

                    if voice_to_set:
                        voice_name = (
                            f"{voice_to_set}: {tts_util.GEMINI_VOICES[voice_to_set]}"
                        )
                    else:
                        global_voice = user_manager.get_tts_global_voice(user_id)
                        voice_name = f"Global Default ({global_voice})"

                    await event.reply(
                        f"{BOT_META_INFO_PREFIX}✅ Chat voice set to: **{voice_name}**"
                    )
            else:
                await event.reply(
                    f"{BOT_META_INFO_PREFIX}Invalid number. Please try again."
                )
                return
        except ValueError:
            await event.reply(
                f"{BOT_META_INFO_PREFIX}Please reply with a valid number."
            )
            return

    cancel_input_flow(user_id)


# --- Live Mode Handlers ---


async def live_handler(event):
    """Toggle live mode for real-time audio/video chat."""
    if not event.is_private:
        await event.reply(
            f"{BOT_META_INFO_PREFIX}❌ Live mode is only available in private chats."
        )
        return

    user_id = event.sender_id
    chat_id = event.chat_id

    # Get current live mode state
    is_active = gemini_live_util.live_session_manager.is_live_mode_active(chat_id)

    if is_active:
        # End live session
        ended = await gemini_live_util.live_session_manager.end_session(chat_id)
        if ended:
            chat_manager.set_live_mode_enabled(chat_id, False)
            await send_info_message(event, "🔴 Live mode disabled.")
        else:
            await send_info_message(event, "❌ No active live session found.")
    else:
        # Check if user can create a new session
        if not await gemini_live_util.live_session_manager.can_create_session(user_id):
            is_admin = await util.isAdmin(event)
            limit = (
                gemini_live_util.ADMIN_CONCURRENT_LIVE_LIMIT
                if is_admin
                else gemini_live_util.CONCURRENT_LIVE_LIMIT
            )
            await event.reply(
                f"{BOT_META_INFO_PREFIX}❌ Maximum concurrent sessions limit reached ({limit})."
            )
            return

        # Get user's live model preference and API key
        prefs = user_manager.get_prefs(user_id)
        live_model = prefs.live_model

        # Get API key
        api_key = get_effective_gemini_api_key(user_id)
        if not api_key:
            await event.reply(
                f"{BOT_META_INFO_PREFIX}❌ Please set your Gemini API key first using `/setgeminikey`."
            )
            return

        try:
            # Create new live session
            session = await gemini_live_util.live_session_manager.create_session(
                chat_id, user_id, live_model, api_key
            )
            chat_manager.set_live_mode_enabled(chat_id, True)
            await event.reply(
                f"{BOT_META_INFO_PREFIX}🟢 Live mode enabled with model **{live_model}**.\n"
                f"Send audio, video, or text messages for real-time conversation.\n"
                f"Session ID: `{session.session_id[:8]}...`"
            )
        except Exception as e:
            print(f"Error creating live session: {e}")
            traceback.print_exc()
            await event.reply(
                f"{BOT_META_INFO_PREFIX}❌ Failed to start live mode: {str(e)}"
            )


async def livemodel_handler(event):
    """Set your preferred live mode model."""
    user_id = event.sender_id

    # Available live models with display names
    live_model_options = {
        "gemini-2.5-flash-preview-native-audio-dialog": "Gemini 2.5 Flash (Native Audio Dialog)",
        "gemini-2.5-flash-exp-native-audio-thinking-dialog": "Gemini 2.5 Flash (Native Audio + Thinking)",
        "gemini-live-2.5-flash-preview": "Gemini Live 2.5 Flash Preview",
        "gemini-2.0-flash-live-001": "Gemini 2.0 Flash Live",
    }

    # Get current live model
    prefs = user_manager.get_prefs(user_id)
    current_model = prefs.live_model

    await bot_util.present_options(
        event,
        title="Select your preferred live mode model",
        options=live_model_options,
        current_value=current_model,
        callback_prefix="livemodel_",
        awaiting_key="livemodel_selection",
        n_cols=1,
    )


async def testlive_handler(event):
    """Test live session connection with official example (admin only)."""
    user_id = event.sender_id

    # Check if user is admin
    if not await util.isAdmin(event):
        await event.reply(
            f"{BOT_META_INFO_PREFIX}❌ This command is only available to administrators."
        )
        return

    # Get API key
    api_key = get_effective_gemini_api_key(user_id)
    if not api_key:
        await event.reply(
            f"{BOT_META_INFO_PREFIX}❌ Gemini API key not found. Please set it first with /setgeminikey"
        )
        return

    await send_info_message(event, "🧪 Testing live session connection...")

    try:
        print(f"[TestLive] Starting test for user {user_id}")

        # Import required modules
        from google import genai
        from google.genai import types
        import io
        import tempfile

        # Create client using the shared helper function
        client = llm_util.create_genai_client(
            api_key=api_key, user_id=user_id, proxy_p=True
        )
        # Try a more basic live model first
        model = "gemini-2.0-flash-live-001"

        config = {"response_modalities": ["TEXT"]}

        print(f"[TestLive] Created client and config")
        print(f"[TestLive] Model: {model}")
        print(f"[TestLive] Config: {config}")

        # Test basic API access first
        try:
            models = client.models.list()
            print(f"[TestLive] API key valid, found {len(list(models))} models")
        except Exception as api_error:
            print(f"[TestLive] API key validation failed: {api_error}")
            await event.reply(
                f"{BOT_META_INFO_PREFIX}❌ API key validation failed: {str(api_error)}"
            )
            return

        await event.reply(
            f"{BOT_META_INFO_PREFIX}🔗 Attempting WebSocket connection..."
        )
        print(f"[TestLive] Attempting WebSocket connection to Gemini Live API...")

        # Test connection
        async with client.aio.live.connect(model=model, config=config) as session:
            print(f"[TestLive] Successfully connected to live session!")
            await event.reply(
                f"{BOT_META_INFO_PREFIX}✅ Live session connected successfully!"
            )

            # Send a simple text message
            await session.send_client_content(
                turns={
                    "role": "user",
                    "parts": [{"text": "Hello, this is a test message"}],
                },
                turn_complete=True,
            )
            print(f"[TestLive] Sent test message")

            # Wait for response with timeout
            response_received = False
            async for response in session.receive():
                if response.text is not None:
                    print(f"[TestLive] Received response: {response.text[:100]}...")
                    await event.reply(
                        f"{BOT_META_INFO_PREFIX}📨 Received response: {response.text[:200]}..."
                    )
                    response_received = True
                    break

            if not response_received:
                await event.reply(
                    f"{BOT_META_INFO_PREFIX}⚠️ No response received from live session"
                )

        print(f"[TestLive] Test completed successfully")
        await event.reply(
            f"{BOT_META_INFO_PREFIX}✅ Live session test completed successfully!"
        )

    except Exception as test_error:
        error_msg = str(test_error)
        print(f"[TestLive] Test failed: {error_msg}")
        traceback.print_exc()
        await event.reply(
            f"{BOT_META_INFO_PREFIX}❌ Live session test failed: {error_msg}"
        )


async def _topic_context_mode_for_message(event, *, topic_id: int) -> Optional[str]:
    """The topic's build mode, or None when its separator was answered."""
    choice = _get_effective_topic_context_mode(event.chat_id, topic_id=topic_id)
    if choice.mode == THREAD_CONTEXT_MODE:
        build_mode = THREAD_CONTEXT_MODE
        separator_reply = THREAD_SEPARATOR_REPLY
    elif choice.mode == "reply_chain":
        build_mode = "reply_chain"
        separator_reply = TOPIC_REPLY_CHAIN_SEPARATOR_REPLY
    elif choice.mode == "until_separator":
        build_mode = TOPIC_UNTIL_SEPARATOR_MODE
        separator_reply = TOPIC_CONTEXT_CLEARED_REPLY
    else:
        raise ValueError(f"Unknown topic context mode: {choice.mode!r}")
    if _is_separator_text(event.text):
        await send_info_message(event, separator_reply)
        return None
    return build_mode


async def _determine_context_mode_and_handle_transitions(
    event,
    *,
    prefs,
    user_id: int,
    is_private: bool,
    group_id,
) -> Optional[str]:
    """
    Determine context mode and handle transitions/separators.

    Returns:
        None: Event was handled completely (early return case)
        str: Context mode to use for conversation processing
    """
    # --- Context and Separator Logic ---
    # Check for override context mode first
    override_mode = override_chat_context_mode.get(event.chat_id)
    if override_mode:
        if override_mode == "recent":
            return None  # Early return - first message handles the rest
        context_mode_to_use = override_mode
    elif (topic_id := _thread_topic_id(event)) is not None:
        #: Topics resolve separately; smart mode's per-user state is untouched.
        return await _topic_context_mode_for_message(event, topic_id=topic_id)
    else:
        # Check for chat-specific context mode
        chat_context_mode = chat_manager.get_context_mode(event.chat_id)
        if chat_context_mode:
            context_mode_to_use = chat_context_mode
        else:
            context_mode_to_use = (
                prefs.context_mode if is_private else prefs.group_context_mode
            )

    # Smart Mode logic
    if context_mode_to_use == "smart":
        current_smart_mode = get_smart_context_mode(user_id)

        # Separator message switches mode
        if event.text and event.text.strip() == CONTEXT_SEPARATOR:
            if not IS_BOT:
                USERBOT_HISTORY_CACHE.pop(event.chat_id, None)

            if current_smart_mode != "until_separator":
                await set_smart_context_mode(user_id, "until_separator")
                await event.reply(
                    f"{BOT_META_INFO_PREFIX}**Smart Mode**: Switched to `Until Separator` context. "
                    "All messages from now on will be included until you reply to a message."
                )
            else:  # Already in this mode
                await event.reply(
                    f"{BOT_META_INFO_PREFIX}**Smart Mode**: Context cleared. Still in `Until Separator` context mode."
                )

            return None

        # Reply (not to a forward) switches back to reply_chain
        if not event.forward and await is_real_reply(event):
            if current_smart_mode == "until_separator":
                await set_smart_context_mode(user_id, "reply_chain")

                await event.reply(
                    f"{BOT_META_INFO_PREFIX}**Smart Mode**: Switched to `Reply Chain` context."
                )
            context_mode_to_use = "reply_chain"
        else:  # Not a reply, use the current state
            context_mode_to_use = current_smart_mode

    # Standard separator logic for group chats or explicit "until_separator" mode
    elif context_mode_to_use == "until_separator" and event.text and not group_id:
        text_to_check = strip_leading_bot_username(event.text)

        if text_to_check == CONTEXT_SEPARATOR:
            if not IS_BOT:
                USERBOT_HISTORY_CACHE.pop(event.chat_id, None)
            reply_text = "Context cleared. The conversation will now start fresh from your next message"
            if not is_private:
                activation_mode = prefs.group_activation_mode
                if activation_mode == "mention_and_reply":
                    reply_text += " mentioning me or replying to me."
                else:
                    reply_text += " mentioning me."
            else:
                reply_text += "."
            await send_info_message(event, reply_text)
            return None

    # --- ENDED: Context and Separator Logic ---
    return context_mode_to_use


async def as_file_handler(event):
    """Export conversation history as markdown file, in one of the user's slots."""
    limited = not await util.isAdmin(event)
    with CHAT_SLOTS.held(event.sender_id, limited=limited) as free:
        if not free:
            await send_info_message(event, CHAT_SLOTS_TAKEN, parse_mode=None)
            return
        _set_request_limits(admin_p=not limited)
        await _export_history(event)


async def _export_history(event):
    user_id = event.sender_id
    chat_id = event.chat_id

    try:
        async with borg.action(event.chat, "document") as action:
            # Get effective context mode (for export, transitions won't execute)
            prefs = user_manager.get_prefs(user_id)
            effective_context_mode = (
                await _determine_context_mode_and_handle_transitions(
                    event,
                    prefs=prefs,
                    user_id=user_id,
                    is_private=event.is_private,
                    group_id=event.grouped_id,
                )
            )

            # Use export wrapper (no API key required)
            history_result = await build_conversation_history_for_export(
                event,
                context_mode=effective_context_mode,
                is_private=event.is_private,
            )

            # Format as markdown using unified formatter
            markdown_content = _format_conversation_history(
                history_result.history,
                format_type="markdown",
                metadata_mode="basic",
                chat_id=chat_id,
            )

            #: Inside a private topic, the export answers there.
            reply_to = _topic_reply_target(event)
            # Send as file with auto-generated title and description
            codex_p = await llm_chat_config.can_use_codex(
                event, llm_chat_config.load_config()
            )
            sent_file = await util.send_as_file_with_filename(
                text=markdown_content,
                parse_mode="md",
                file_name_mode="llm",
                message_obj=event,
                reply_to=reply_to,
                title_generator=_file_title_generator(user_id, codex_p=codex_p),
                default_caption="",
            )

            # Include warnings if any
            if history_result.warnings:
                warning_text = f"{BOT_META_INFO_PREFIX}⚠️ Warnings:\n" + "\n".join(
                    f"• {warning}" for warning in history_result.warnings
                )
                await event.respond(
                    warning_text,
                    reply_to=sent_file if sent_file is not None else reply_to,
                )

    except Exception as e:
        await llm_util.handle_llm_error(
            event=event,
            exception=e,
            base_error_message="Sorry, an error occurred while exporting conversation history.",
            error_id_p=True,
        )


def _format_message_content(content) -> str:
    """Format message content, handling both string and multi-part content.

    Converts file references to File{Name=..., Type=..., TelegramID=...} format.
    """
    if isinstance(content, str):
        return content
    elif isinstance(content, list):
        # Multi-part content
        parts = []
        for part in content:
            if isinstance(part, FileReference):
                # Direct FileReference - use its export string method
                parts.append(part.to_export_string())
            elif isinstance(part, dict):
                if part.get("type") == "text":
                    parts.append(part.get("text", ""))
                elif part.get("type") == "image_url":
                    # Convert image URLs to file reference format
                    url = part.get("image_url", {}).get("url", "N/A")
                    parts.append(f"File{{Name=image, Type=image, URL={url}}}")
                elif part.get("type") == "file":
                    # Convert file references to our standard format
                    file_info = part.get("file", {})
                    filename = file_info.get("filename", "unknown_file")
                    file_id = file_info.get("file_id", "unknown_id")
                    # Extract type from filename or file_id if available
                    if "." in filename:
                        ext = filename.split(".")[-1].lower()
                        if ext in ["jpg", "jpeg", "png", "gif", "webp"]:
                            file_type = "photo"
                        elif ext in ["mp4", "mov", "avi", "mkv"]:
                            file_type = "video"
                        elif ext in ["mp3", "wav", "ogg", "m4a"]:
                            file_type = "audio"
                        else:
                            file_type = "document"
                    else:
                        file_type = "document"
                    parts.append(
                        f"File{{Name={filename}, Type={file_type}, TelegramID={file_id}}}"
                    )
                else:
                    # Handle any other content types as generic file reference
                    content_type = part.get("type", "unknown")
                    parts.append(
                        f"File{{Name={content_type}_content, Type={content_type}, TelegramID=unknown}}"
                    )
            else:
                parts.append(str(part))
        return "\n".join(parts)
    else:
        return str(content)


def _format_conversation_history(
    messages: List[dict], format_type: str, metadata_mode: str, **metadata_kwargs
) -> str:
    """Format conversation history with unified content processing.

    Args:
        messages: List of message dictionaries
        format_type: "plain" or "markdown"
        metadata_mode: "none", "basic", or "full"
        **metadata_kwargs: Additional metadata to include in headers
    """
    lines = []

    # Add metadata headers based on mode
    if metadata_mode == "basic":
        if format_type == "markdown":
            lines.append("# Conversation History")
            lines.append("")
            lines.append(
                f"**Export Date:** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            )
            lines.append("")
            lines.append("---")
            lines.append("")
        else:
            lines.append("=== Conversation History ===")
            lines.append(f"Export Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
            if "chat_id" in metadata_kwargs:
                lines.append(f"Chat ID: {metadata_kwargs['chat_id']}")
            lines.append("=" * 40)
            lines.append("")

    elif metadata_mode == "full":
        if format_type == "markdown":
            lines.append("# Conversation Log")
            lines.append("")

        # Add full metadata (for log files)
        if "timestamp" in metadata_kwargs:
            lines.append(f"Date: {metadata_kwargs['timestamp']}")
        if "user_id" in metadata_kwargs:
            lines.append(f"User ID: {metadata_kwargs['user_id']}")
        if "full_name" in metadata_kwargs:
            lines.append(f"Name: {metadata_kwargs['full_name']}")
        if "username" in metadata_kwargs:
            lines.append(f"Username: @{metadata_kwargs['username']}")
        if "model_in_use" in metadata_kwargs:
            lines.append(f"Model: {metadata_kwargs['model_in_use']}")

        if "prefs_json" in metadata_kwargs:
            lines.append("--- Preferences ---")
            lines.append(metadata_kwargs["prefs_json"])

        lines.append("--- Conversation ---")
        lines.append("")

    # Format each message
    for i, turn in enumerate(messages, 1):
        role = turn.get("role", "unknown")
        content = turn.get("content", "")

        # Format role header based on format type
        if format_type == "markdown":
            if role == "user":
                lines.append(f"# 👤 User Message {i}")
            elif role == "assistant":
                lines.append(f"# 🤖 Assistant Message {i}")
            elif role == "system":
                lines.append(f"# ⚙️ System Message {i}")
            else:
                lines.append(f"# {role.title()} Message {i}")
            lines.append("")
        else:
            # Plain text format
            lines.append(f"\n[{role.capitalize()}]:")

        # Format content using unified content formatter
        formatted_content = _format_message_content(content)
        lines.append(formatted_content)

        if format_type == "markdown":
            lines.append("")
            lines.append("---")
            lines.append("")

    return "\n".join(lines)


async def is_valid_chat_message(event: events.NewMessage.Event) -> bool:
    """
    Determines if a message is a valid conversational message to be
    processed by the main chat handler.
    """
    # Universal filters
    if _is_provider_login_link(getattr(event, "raw_text", None)):
        return False
    if not (
        event.text
        or event.media
        or _is_rich_without_plain_text(getattr(event, "message", None))
    ):
        return False
    if event.forward:
        return False
    if guest_util.is_guest_answer(getattr(event, "message", None)):
        #: Our own guest answer, echoed back into a group we are not in.
        return False

    if _is_known_command(event.text):
        return False

    # Userbot-specific filters
    if not IS_BOT:
        if event.out:
            return False

    # Private chats are always valid if they pass the filters above
    if event.is_private:
        return True

    # Group chats: must be a mention or a reply to self
    if not event.is_private:
        prefs = user_manager.get_prefs(event.sender_id)
        if guest_util.mentions(event.text, username=_bot_usernames()):
            return True

        if prefs.group_activation_mode == "mention_and_reply" and (
            await is_real_reply(event)
        ):
            try:
                reply_msg = await event.get_reply_message()
                if reply_msg and reply_msg.sender_id == borg.me.id:
                    return True
            except Exception:
                return False

    return False


async def _handle_tts_response(event, response_text: str):
    """Handle TTS generation for LLM responses."""
    api_key = None
    try:
        sender_id = event.sender_id

        # Check if TTS is enabled for this chat
        tts_model = chat_manager.get_tts_model(event.chat_id)
        if tts_model == "Disabled":
            return

        # Get the key of the user's Gemini provider
        gemini_provider = user_manager.get_gemini_provider(sender_id)
        api_key = get_effective_api_key(sender_id, gemini_provider)
        if not api_key:
            return  # No API key, silently skip TTS

        # Determine voice to use (chat override or global default)
        voice_override = chat_manager.get_tts_voice_override(event.chat_id)
        if voice_override:
            voice = voice_override
        else:
            voice = user_manager.get_tts_global_voice(sender_id)

        # Truncate text if needed
        truncated_text, was_truncated = tts_util.truncate_text_for_tts(response_text)

        # Generate TTS audio (returns OGG file path)
        ogg_file_path = await tts_util.generate_tts_audio(
            truncated_text,
            voice=voice,
            model=tts_model,
            api_key=api_key,
            user_id=sender_id,
            gemini_provider=gemini_provider,
        )
        _record_key_use(
            sender_id, model=tts_model, service=gemini_provider, api_key=api_key
        )

        try:
            # Send as voice message with proper attributes
            async with borg.action(event.chat, "audio") as action:
                await event.client.send_file(
                    event.chat_id,
                    ogg_file_path,
                    voice_note=True,
                    reply_to=event.id,
                    attributes=[
                        DocumentAttributeAudio(
                            duration=0,  # Duration will be auto-detected by Telegram
                            voice=True,
                        )
                    ],
                )
        finally:
            # Clean up temporary file
            try:
                import os

                os.remove(ogg_file_path)
            except Exception as cleanup_error:
                print(
                    f"Warning: Failed to cleanup TTS temp file {ogg_file_path}: {cleanup_error}"
                )

        # Send truncation notice if needed
        if was_truncated:
            await event.reply(
                f"{BOT_META_INFO_PREFIX}🔊 **TTS Note:** Text was truncated to {tts_util.TTS_MAX_LENGTH} characters for voice generation."
            )

    except Exception as e:
        # Handle TTS errors gracefully
        await tts_util.handle_tts_error(
            event=event, exception=e, service="gemini", secrets=(api_key,)
        )


async def handle_live_mode_message(event):
    """Handle messages when live mode is active."""
    chat_id = event.chat_id
    session = gemini_live_util.live_session_manager.get_session(chat_id)

    if not session or session.is_expired():
        await event.reply(
            f"{BOT_META_INFO_PREFIX}❌ Live session disconnected. Use `/live` to restart."
        )
        return

    # Update session activity
    gemini_live_util.live_session_manager.update_session_activity(chat_id)

    try:
        # Get API key
        api_key = get_effective_gemini_api_key(event.sender_id)
        if not api_key:
            await send_info_message(event, "❌ API key not found.")
            return

        gemini_api = gemini_live_util.GeminiLiveAPI(api_key, user_id=event.sender_id)

        # Start the session context manager if not already started
        if session._session_context is None:
            try:
                # Store the context manager and enter it properly
                session._session_context = session.session
                session._live_connection = await session._session_context.__aenter__()
                session.is_connected = True
                print(f"Live session connected for chat {chat_id}")

                # Start response listener
                session._response_task = asyncio.create_task(
                    handle_live_mode_responses(session, event)
                )
            except Exception as conn_error:
                print(f"Failed to connect live session: {conn_error}")
                traceback.print_exc()

                # Clean up on connection failure
                session._session_context = None
                session.is_connected = False

                await event.reply(
                    f"{BOT_META_INFO_PREFIX}❌ Failed to connect to live session: {str(conn_error)}"
                )
                return

        live_session = session._live_connection

        # Handle different message types with connection error recovery
        if event.text:
            # Text message
            try:
                await gemini_api.send_text(live_session, event.text)
            except Exception as send_error:
                print(f"Error sending to live session: {send_error}")
                traceback.print_exc()

                # Check if it's a connection error - if so, mark session as disconnected
                if (
                    "connection" in str(send_error).lower()
                    or "websocket" in str(send_error).lower()
                ):
                    session.is_connected = False
                    session._session_context = None
                    await event.reply(
                        f"{BOT_META_INFO_PREFIX}❌ Live session connection lost. Use `/live` to restart."
                    )
                    return
                else:
                    # Other error - still notify user
                    await event.reply(
                        f"{BOT_META_INFO_PREFIX}❌ Error in live session: {str(send_error)}"
                    )
                    return

        elif event.audio or event.voice:
            # Audio message
            admin_p = await util.isAdmin(event)
            try:
                request_limits.check_media_size(
                    [event], None if admin_p else MEDIA_MAX_BYTES
                )
            except request_limits.MediaTooLarge as exc:
                await event.reply(f"{BOT_META_INFO_PREFIX}{exc}")
                return
            max_seconds = (
                gemini_live_util.ADMIN_MAX_AUDIO_SECONDS
                if admin_p
                else gemini_live_util.MAX_AUDIO_SECONDS
            )
            if (getattr(event.file, "duration", None) or 0) > max_seconds:
                await event.reply(
                    f"{BOT_META_INFO_PREFIX}❌ Live mode takes at most "
                    f"{max_seconds // 60} minutes of audio per message."
                )
                return
            #: On disk, as only the decoded sound has to be in memory.
            with tempfile.TemporaryDirectory(prefix="live_message_") as folder:
                temp_path = await event.download_media(file=f"{folder}/message.ogg")
                if temp_path:
                    # Convert OGG to PCM for Gemini
                    pcm_data = await gemini_live_util.AudioProcessor.convert_ogg_to_pcm(
                        temp_path, max_seconds=max_seconds
                    )

                    # Send audio with connection error handling
                    try:
                        await gemini_api.send_audio_chunk(live_session, pcm_data)
                    except Exception as send_error:
                        print(f"Error sending audio to live session: {send_error}")
                        traceback.print_exc()

                        # Check if it's a connection error
                        if (
                            "connection" in str(send_error).lower()
                            or "websocket" in str(send_error).lower()
                        ):
                            session.is_connected = False
                            session._session_context = None
                            await event.reply(
                                f"{BOT_META_INFO_PREFIX}❌ Live session connection lost. Use `/live` to restart."
                            )
                            return
                        else:
                            # Other error - still notify user
                            await event.reply(
                                f"{BOT_META_INFO_PREFIX}❌ Error sending audio to live session: {str(send_error)}"
                            )
                            return

        elif event.video:
            # For now, handle video as audio extraction
            print("Video messages not yet fully supported in live mode")
            await event.reply(
                f"{BOT_META_INFO_PREFIX}📹 Video messages are not yet fully supported in live mode."
            )

    except Exception as e:
        print(f"Error handling live mode message: {e}")
        traceback.print_exc()
        await event.reply(
            f"{BOT_META_INFO_PREFIX}❌ Error processing message: {str(e)}"
        )


async def handle_live_mode_responses(session, original_event):
    """Handle responses from Gemini Live API."""
    try:
        live_session = session._live_connection

        async for response in live_session:
            try:
                # Handle different types of responses
                if hasattr(response, "text") and response.text:
                    # Text response
                    await borg.send_message(session.chat_id, response.text)
                    print(f"Sent text response: {response.text[:50]}...")

                elif hasattr(response, "data") and response.data:
                    # Audio response
                    audio_data = response.data

                    # Convert audio to OGG format for Telegram
                    try:
                        ogg_data = (
                            await gemini_live_util.AudioProcessor.convert_pcm_to_ogg(
                                audio_data, sample_rate=24000
                            )
                        )

                        # Send as voice message
                        async with borg.action(session.chat_id, "audio") as action:
                            await borg.send_file(
                                session.chat_id,
                                ogg_data,
                                attributes=[],
                                voice_note=True,
                            )
                        print(f"Sent voice response: {len(ogg_data)} bytes")
                    except Exception as audio_error:
                        print(f"Error processing audio response: {audio_error}")
                        traceback.print_exc()
                        # Fallback: send as text if audio processing fails
                        await borg.send_message(
                            session.chat_id, "[Audio response - processing failed]"
                        )

                # Update session activity
                gemini_live_util.live_session_manager.update_session_activity(
                    session.chat_id
                )

            except Exception as e:
                print(f"Error processing individual response: {e}")
                traceback.print_exc()
                continue

    except Exception as e:
        print(f"Error in response handler: {e}")
        traceback.print_exc()
        # Mark session as disconnected
        session.is_connected = False


def get_streaming_delay(model_name: str) -> float:
    """Get streaming delay based on current model name."""
    if any(
        keyword in model_name.lower()
        for keyword in [
            ":free",
        ]
    ):
        return 2.0

    elif any(
        keyword in model_name.lower()
        for keyword in [
            "gemini-2.5-pro",
        ]
    ):
        return 2.0

    return 0.8


class GenerationSurface(str, Enum):
    """Where an answer is delivered."""

    #: A message in a chat the bot is in.
    CHAT = "chat"
    #: A guest answer: one inline message, edited in place, that can carry
    #: no buttons, and of generated images only the last.
    GUEST = "guest"


#: A guest answer should not show "retrying" for long in someone's chat.
GUEST_NO_RESPONSE_RETRIES_MAX = 2
GUEST_NO_RESPONSE_RETRY_SLEEP = 5


def _append_warnings(text: str, warnings: list, *, event) -> str:
    """TEXT with the unique WARNINGS as a note, where they are shown at all."""
    should_warn = WARN_UNSUPPORTED_TO_USER_P == "always" or (
        WARN_UNSUPPORTED_TO_USER_P == "private_only"
        and getattr(event, "is_private", False)
    )
    if not (should_warn and warnings):
        return text
    unique_warnings = sorted(list(set(warnings)))
    return f"{text}\n\n{BOT_META_INFO_LINE}\n**Note:**\n" + "\n".join(
        f"- {w}" for w in unique_warnings
    )


@dataclass
class GenerationRequest:
    """What `_generate_response` needs for one model call."""

    event: Any
    #: The placeholder that streaming edits.
    response_message: Any
    messages: list
    model: str
    model_capabilities: Dict[str, bool]
    api_key: str
    prefs: Any
    #: The reasoning effort a message prefix asked for, if any.
    prefix_effort: Optional[str]
    image_generation: bool
    #: Notes for the user; `_generate_response` appends to it.
    warnings: list
    surface: GenerationSurface = GenerationSurface.CHAT
    #: Where a native Gemini model runs (`gemini_providers`).
    gemini_provider: str = gemini_providers.AI_STUDIO
    #: The model whose saved reasoning effort applies: the provider-neutral
    #: GPT id MODEL was routed from, when it was.
    reasoning_model: Optional[str] = None
    #: Where a provider-routed GPT request may retry once its backend is spent.
    fallback_backend: Optional[str] = None
    #: Another key follows `api_key` in the user's chain (`key_sharing`).
    next_key_p: bool = False
    media_lookup_p: bool = False


@dataclass(frozen=True)
class GenerationResult:
    text: str
    finish_reason: Optional[str]
    has_image: bool
    #: The response message already shows the outcome (a Codex error or the
    #: quota panel), so the caller must not deliver anything else.
    delivered: bool = False
    #: The reasoning effort sent with the request, if any.
    reasoning_level: Optional[str] = None
    #: Tokens the response reported (Codex and the OpenAI API only).
    usage: Optional[codex_util.TokenUsage] = None


_ALREADY_DELIVERED = GenerationResult(
    text="", finish_reason=None, has_image=False, delivered=True
)


async def _response_placeholder(event, placeholder_text: str, *, prefs, rich_reply=False):
    """The message an answer to EVENT streams into (docs/draft_streaming.md).

    A draft stand-in where the user streams drafts here and Telegram shows
    one; otherwise PLACEHOLDER_TEXT, sent.
    """
    scope = stream_driver.stream_scope(event)
    drafts = bool(
        not rich_reply and IS_BOT
        and stream_driver.stream_mode(prefs, scope=scope) == StreamMode.DRAFTS
    )
    return await stream_driver.open_stream_target(
        event,
        client=borg,
        drafts=drafts,
        placeholder_text=placeholder_text,
        #: An empty draft shows Telegram's own "Thinking…".
        draft_text="" if placeholder_text == RESPONSE_PLACEHOLDER else None,
        send_placeholder=send_info_message,
        top_msg_id=_thread_topic_id(event) if drafts else None,
        #: Only a draft logs; tests import the plugin with no `logger`.
        logger=logger if drafts else None,
    )


def _openai_quota_hint(exc: Exception) -> str:
    if not openai_providers.is_insufficient_quota(exc):
        return ""
    return (
        " This OpenAI key is out of credit; I will skip it for "
        f"{int(openai_providers.OPENAI_QUOTA_TTL.total_seconds() // 3600)} hours "
        "where another backend can answer. See /openaiProvider."
    )


@dataclass(frozen=True)
class KeyedRequest:
    """A request's model, the keys it may try, and the one it tries now."""

    request_model: RequestModel
    #: What the keys are for: REQUEST_MODEL's service, or Vertex AI's for a
    #: native Gemini model the user runs there.
    service: str
    credentials: Tuple[key_sharing.Credential, ...]
    #: None when the user has no key for SERVICE.
    api_key: Optional[str]
    key_index: int = 0

    @property
    def model(self) -> str:
        return self.request_model.model

    @property
    def credential(self) -> Optional[key_sharing.Credential]:
        return self.credentials[self.key_index] if self.credentials else None

    @property
    def secrets(self) -> Tuple[str, ...]:
        """All the keys, for `llm_util.redact_secrets`."""
        keys = (self.api_key, *(c.api_key for c in self.credentials))
        return tuple(key for key in keys if key)

    @property
    def next_key_p(self) -> bool:
        return self.key_index + 1 < len(self.credentials)

    def with_next_key(self) -> "KeyedRequest":
        index = self.key_index + 1
        return replace(self, key_index=index, api_key=self.credentials[index].api_key)


async def _keyed_request(
    request_model: RequestModel,
    *,
    user_id: int,
    codex_access: bool,
    service: Optional[str] = None,
) -> KeyedRequest:
    """REQUEST_MODEL with USER_ID's keys for SERVICE (default: its own)."""
    service = service or request_model.service
    if service == gemini_providers.ANTIGRAVITY:
        marker = service if antigravity.linked(user_id) else None
        return KeyedRequest(request_model, service, (), marker)
    if service == openai_providers.CHATGPT_PLAN:
        # The bearer token is loaded inside generation, never as a shareable key.
        marker = service if chatgpt_plan.linked(user_id) else None
        return KeyedRequest(request_model, service, (), marker)
    credentials = tuple(
        await _request_credentials(
            user_id, service, codex_access=codex_access, model=request_model.model
        )
    )
    return KeyedRequest(
        request_model=request_model,
        service=service,
        credentials=credentials,
        api_key=(
            credentials[0].api_key
            if credentials
            else _chainless_api_key(user_id, service, codex_access=codex_access)
        ),
    )


@dataclass(frozen=True)
class FailoverResult:
    generation: GenerationResult
    #: The model and key that produced GENERATION.
    keyed: KeyedRequest


async def _generate_with_failover(
    keyed: KeyedRequest,
    *,
    user_id: int,
    codex_access: bool,
    warnings: list,
    build_request: Callable[[KeyedRequest], GenerationRequest],
    on_new_key: Optional[Callable[[KeyedRequest], Any]] = None,
) -> FailoverResult:
    """`_generate_response` on KEYED, moving on when a key or backend is spent.

    A key that failed in a way the next might not (`_CredentialFailed`) hands
    over to the next key in the chain; ON_NEW_KEY is then awaited, so the
    caller can redo what belonged to the old key, such as uploaded files. A
    provider-routed GPT request whose backend is spent (`_RerouteRequest`)
    moves to the other backend and its keys; Codex and the OpenAI API take
    the same history, so only the backend changes. Each move leaves a note in
    WARNINGS. BUILD_REQUEST makes each attempt's request.
    """
    while True:
        try:
            generation = await _generate_response(build_request(keyed))
        except _CredentialFailed as failed:
            failed_credential = keyed.credential
            keyed = keyed.with_next_key()
            warnings.append(
                f"{_credential_label(failed_credential).capitalize()} was "
                f"{failed.failure.value}, so I used "
                f"{_credential_label(keyed.credential)}."
            )
            if on_new_key is not None:
                await on_new_key(keyed)
            continue
        except _RerouteRequest as reroute:
            rerouted = await _keyed_request(
                _rerouted(keyed.request_model, reroute.backend, note=reroute.note),
                user_id=user_id,
                codex_access=codex_access,
            )
            if reroute.credential is not None:
                rerouted = replace(
                    rerouted,
                    credentials=(reroute.credential,),
                    api_key=reroute.credential.api_key,
                )
            if not rerouted.api_key:
                raise
            keyed = rerouted
            warnings.append(reroute.note)
            continue
        return FailoverResult(generation=generation, keyed=keyed)


async def _generate_streamed(
    keyed: KeyedRequest, *, response_message, **failover
) -> FailoverResult:
    """`_generate_with_failover`, ending a draft stream when it returns or fails.

    The whole failover is one task, so an answer retried on another key or
    backend still streams as a draft, and the draft's Stop button cancels
    whichever attempt is running, as /stop would.
    """
    return await stream_driver.run_stoppable(
        response_message, _generate_with_failover(keyed, **failover)
    )


async def _generate_antigravity_response(req: GenerationRequest) -> GenerationResult:
    user_id = req.event.sender_id
    if not _antigravity_turn_allowed(req.event):
        raise antigravity.AntigravityError(antigravity.UNAVAILABLE)
    instructions, prompt = antigravity.conversation_text(req.messages)
    reasoning = _get_effective_reasoning(
        req.event.chat_id, user_id, model=req.model,
        prefix_effort=req.prefix_effort, topic_id=_thread_topic_id(req.event),
    )
    editor = stream_driver.PacedEditor(
        None if req.media_lookup_p else req.response_message,
        edit_interval=get_streaming_delay(req.model),
    )
    chunks = []

    async def show(chunk):
        chunks.append(chunk)
        await editor.show("".join(chunks))

    async def run():
        if req.image_generation:
            for data, extension in await antigravity.generate_images(user_id, prompt):
                if not await _send_image_to_telegram(
                    req.event, data, file_extension=f".{extension}",
                    response_message=req.response_message,
                ):
                    raise antigravity.AntigravityError("Telegram could not deliver the generated image.")
            return {"stopReason": "end_turn"}
        async with antigravity.backend.turn_worker(user_id) as client:
            session = await client.new_session(
                instructions=instructions,
                search=req.media_lookup_p or "googleSearch" in req.prefs.enabled_tools,
            )
            await client.set_model(session, req.model, reasoning.level)
            return await client.prompt(prompt, show)

    task = asyncio.create_task(run())
    add_active_llm_task(user_id, task)
    try:
        result = await task
    except antigravity.AntigravityError as exc:
        note = f"{BOT_META_INFO_PREFIX}❌ {exc}"
        text = "\n\n".join(filter(None, ("".join(chunks), note)))
        if req.surface is GenerationSurface.GUEST:
            await _finalize_guest_answer(req.response_message, text)
        else:
            await util.edit_message(req.response_message, text, parse_mode=None)
        return _ALREADY_DELIVERED
    finally:
        remove_active_llm_task(user_id, task)
    usage = result.get("usage") or {}
    cached = usage.get("cachedReadTokens", 0)
    return GenerationResult(
        text="".join(chunks),
        finish_reason=result.get("stopReason"),
        has_image=req.image_generation,
        reasoning_level=reasoning.level,
        usage=codex_util.TokenUsage(
            input_tokens=usage.get("inputTokens", 0) + cached,
            cached_input_tokens=cached,
            output_tokens=usage.get("outputTokens", 0),
        ) if usage else None,
    )


async def _generate_response(req: GenerationRequest) -> GenerationResult:
    """Calls the model, streaming into `req.response_message`.

    Builds the API arguments (context caching, reasoning effort, JSON mode,
    tools), then dispatches to the backend: native Gemini image generation,
    Codex or litellm. The final delivery is the caller's.
    """
    if req.gemini_provider == gemini_providers.ANTIGRAVITY:
        return await _generate_antigravity_response(req)
    event = req.event
    response_message = req.response_message
    messages = req.messages
    warnings = req.warnings
    model_in_use = req.model
    model_capabilities = req.model_capabilities
    api_key = req.api_key
    prefs = req.prefs
    enabled_tools = ["googleSearch"] if req.media_lookup_p else prefs.enabled_tools
    json_mode = prefs.json_mode and not req.media_lookup_p
    user_id = event.sender_id
    chat_id = event.chat_id
    if req.surface is GenerationSurface.CHAT:
        guest_p = False
        no_response_retry = {}
    elif req.surface is GenerationSurface.GUEST:
        guest_p = True
        no_response_retry = dict(
            no_response_retries_max=GUEST_NO_RESPONSE_RETRIES_MAX,
            sleep=GUEST_NO_RESPONSE_RETRY_SLEEP,
        )
    else:
        raise ValueError(f"Unknown generation surface: {req.surface!r}")

    # --- Context Caching for Native Gemini Models ---
    # Free-tier keys have a per-model cached-content storage limit of 0; once we've seen
    # that 429 for this (key, model) we skip caching pre-emptively to avoid recurring errors.
    caching_applied_p = False
    #: Whether the request has a Google Search tool it can do without.
    optional_search_p = False
    vertex_p = req.gemini_provider == gemini_providers.VERTEX
    if is_native_gemini(model_in_use):
        #: Vertex AI Express keys cannot create cached contents.
        if (
            vertex_p
            or model_in_use in gemini_providers.GEMINI_4_CHAT_MODELS
            or await history_util.is_gemini_caching_disabled(api_key, model_in_use)
        ):
            _strip_cache_control(messages)
        else:
            _apply_cache_control(messages)
            caching_applied_p = True

    # --- Construct API call arguments ---
    is_gemini_model_p = is_gemini_model(model_in_use)
    is_openai_api_p = openai_providers.is_openai_api_model(model_in_use)
    is_chatgpt_plan_p = openai_providers.is_chatgpt_plan_model(model_in_use)
    #: Codex and the OpenAI API share one Responses-API client and stream.
    is_codex_model_p = (
        codex_util.is_codex_model(model_in_use) or is_openai_api_p or is_chatgpt_plan_p
    )

    # Media profiles are shown once the table and sources are ready.
    # Image generation models don't support streaming.
    # Note: Native Gemini image generation has separate handling with its own streaming
    use_streaming = not (
        req.media_lookup_p or model_capabilities.get("image_generation", False)
    )

    api_kwargs = {
        "model": model_in_use,
        "messages": messages,
        "api_key": api_key,
        "stream": use_streaming,
    }
    if vertex_p:
        api_kwargs["model"] = gemini_providers.vertex_model_id(model_in_use)
        api_kwargs["api_base"] = gemini_providers.VERTEX_API_BASE

    #: Reasoning effort is per-model: prefix > this chat > personal > default.
    reasoning = _get_effective_reasoning(
        chat_id,
        user_id,
        model=req.reasoning_model or model_in_use,
        prefix_effort=req.prefix_effort,
        topic_id=_thread_topic_id(event),
    )
    if req.reasoning_model and model_in_use.startswith("openrouter/"):
        reasoning = replace(
            reasoning, level=openai_providers.openrouter_level(reasoning.level)
        )
    if reasoning.level:
        api_kwargs.update(_reasoning_kwargs(model_in_use, reasoning.level))

    if json_mode and not is_codex_model_p:
        api_kwargs["response_format"] = {"type": "json_object"}
        if enabled_tools:
            warnings.append("Tools are disabled (not supported in JSON mode).")
    elif json_mode and is_codex_model_p:
        warnings.append(
            "JSON mode is disabled for OpenAI models."
            if is_openai_api_p or is_chatgpt_plan_p
            else "JSON mode is disabled for Codex models."
        )

    if is_gemini_model_p:
        api_kwargs["safety_settings"] = SAFETY_SETTINGS
        # Route native Gemini (Google API) traffic through the special proxy.
        # OpenRouter google/* models are excluded as they don't hit Google endpoints.
        if is_native_gemini(model_in_use):
            proxy_client = llm_util.create_litellm_proxy_client(event.sender_id)
            if proxy_client is not None:
                api_kwargs["client"] = proxy_client
        # Upstream Gemini Limitation: Only enable tools if JSON mode is OFF.
        if enabled_tools and not json_mode:
            tools_to_use = list(enabled_tools)

            # Fix for gemini/gemini-2.0-flash: cannot have both googleSearch and urlContext
            if (
                "gemini-2.0-flash" in model_in_use
                and "googleSearch" in tools_to_use
                and "urlContext" in tools_to_use
            ):
                tools_to_use.remove("urlContext")
                # print("Disabled url_context due to conflict with google_search for gemini/gemini-2.0-flash")
            if (
                "googleSearch" in tools_to_use
                and not req.media_lookup_p
                and is_native_gemini(model_in_use)
            ):
                #: Search is on by default, but free keys have no quota for it.
                #: Nothing tells a free key from a paid one in advance, so a
                #: refusal is remembered (below).
                if await history_util.is_gemini_search_disabled(api_key, model_in_use):
                    tools_to_use.remove("googleSearch")
                else:
                    optional_search_p = True

            if tools_to_use:
                api_kwargs["tools"] = [{t: {}} for t in tools_to_use]
            # ic(api_kwargs["tools"])

        # Add modalities for image generation models
        if model_capabilities.get("image_generation", False):
            api_kwargs["modalities"] = ["image", "text"]
    elif is_codex_model_p and not is_chatgpt_plan_p:
        codex_tools = _codex_tools_for_request(
            enabled_tools,
            image_generation=req.image_generation,
        )
        if codex_tools:
            api_kwargs["tools"] = codex_tools
    else:
        # Add warnings if user has Gemini-specific settings enabled
        if enabled_tools and WARN_UNAVAILABLE_TOOLS_P:
            warnings.append("Tools are disabled (Gemini-only feature).")

    # Make the API call
    response_text = ""
    has_image = False
    usage = None

    # Check if this is a native Gemini image generation model
    if is_native_gemini_image_generation(model_in_use):
        # Use native Gemini API for image generation with streaming
        response_text, has_image = await _handle_native_gemini_image_generation(
            event,
            messages,
            api_key,
            model_in_use,
            response_message,
            model_capabilities,
            gemini_provider=req.gemini_provider,
        )
        finish_reason = (
            None  # Native Gemini image generation doesn't provide finish_reason
        )
    elif is_codex_model_p:
        edit_interval = get_streaming_delay(model_in_use)
        delivered_image_count = 0
        image_sequence = 0

        async def deliver_codex_image(image):
            nonlocal delivered_image_count, image_sequence
            image_sequence += 1
            if image.is_preview:
                caption = f"Codex preview {image.preview_index + 1}"
                filename_base = "codex_preview"
            else:
                caption = None
                filename_base = "codex_generated_image"
            sent = await _send_image_to_telegram(
                event,
                image.data,
                filename_base=filename_base,
                file_extension=image.file_extension,
                file_index=image_sequence,
                caption=caption,
                response_message=response_message,
                preview=image.is_preview,
            )
            if not sent:
                raise RuntimeError("Telegram could not deliver a generated image.")
            delivered_image_count += 1

        async def _run_codex(model, *, reasoning_effort):
            """One Codex attempt, tracked so /stop can still cancel it."""
            credentials = {"api_key": api_key if is_openai_api_p else None}
            tools = api_kwargs.get("tools")
            if is_chatgpt_plan_p:
                try:
                    if await asyncio.to_thread(chatgpt_plan.device_linked, user_id):
                        #: The user's own pool; requests rotate across its accounts.
                        credentials["codex_owner"] = user_id
                        tools = _codex_tools_for_request(
                            enabled_tools, image_generation=req.image_generation,
                        )
                    else:
                        credentials["plan_token"] = (
                            await asyncio.to_thread(chatgpt_plan.credentials, user_id)
                        )[0]
                except chatgpt_plan.PlanError as exc:
                    raise codex_util.CodexStreamError(
                        str(exc), codex_util.CodexResponse(text="")
                    ) from None
            codex_task = asyncio.create_task(
                codex_util.stream_codex_response(
                    event=event,
                    response_message=None if req.media_lookup_p else response_message,
                    model=model,
                    messages=messages,
                    reasoning_effort=reasoning_effort,
                    tools=tools,
                    edit_interval=edit_interval,
                    prompt_cache_key=codex_util.codex_prompt_cache_key(
                        model=model,
                        chat_id=f"{user_id}:{chat_id}" if is_chatgpt_plan_p else chat_id,
                        user_id=user_id,
                    ),
                    image_callback=(
                        deliver_codex_image if req.image_generation else None
                    ),
                    **credentials,
                )
            )
            add_active_llm_task(user_id, codex_task)
            try:
                return await codex_task
            finally:
                remove_active_llm_task(user_id, codex_task)

        try:
            #: Deliberately no automatic retry on the Reserve. It cost a
            #: doomed request and a message edit on *every* message while
            #: the allowance was spent, and it moved the account to another
            #: meter without being asked. The panel offers it as a button
            #: instead; one tap answers this message and changes nothing.
            codex_response = await _run_codex(
                model_in_use,
                reasoning_effort=api_kwargs.get("reasoning_effort"),
            )
            response_text = codex_response.text
            finish_reason = codex_response.finish_reason
            has_image = codex_response.has_image
            usage = codex_response.usage
            if is_chatgpt_plan_p and usage is not None:
                warnings.append(
                    f"ChatGPT plan: {usage.input_tokens:,} input tokens "
                    f"({usage.cached_input_tokens:,} cached), {usage.output_tokens:,} output."
                )
        except codex_util.CodexStreamError as e:
            partial = e.response.text.strip()
            if is_chatgpt_plan_p:
                notice = f"{BOT_META_INFO_PREFIX}❌ {e}"
                await util.edit_message(
                    response_message,
                    f"{partial}\n\n{BOT_META_INFO_LINE}\n{notice}" if partial else notice,
                    parse_mode=None,
                )
                return _ALREADY_DELIVERED
            if is_openai_api_p and openai_providers.is_insufficient_quota(e):
                await OPENAI_QUOTA.mark_key_spent(api_key)
            failure = key_sharing.classify_key_failure(e) if is_openai_api_p else None
            if failure is not None and not partial and req.next_key_p:
                raise _CredentialFailed(failure) from e
            if is_openai_api_p and openai_providers.is_insufficient_quota(e):
                if not partial and req.fallback_backend == openai_providers.CODEX:
                    raise _RerouteRequest(
                        openai_providers.CODEX,
                        note=openai_providers.OPENAI_SPENT_NOTE,
                    ) from e
            if (
                e.usage_limit is not None
                and not is_openai_api_p
                and not codex_util.is_luna_reserve_model(model_in_use)
            ):
                await OPENAI_QUOTA.mark_codex_spent(e.usage_limit.resets_at)
                if not partial and req.fallback_backend == openai_providers.OPENAI:
                    raise _RerouteRequest(
                        openai_providers.OPENAI,
                        note=openai_providers.CODEX_SPENT_NOTE,
                    ) from e
            if e.gate_down and req.fallback_backend == openai_providers.OPENAI:
                own = await _own_openai_credential(user_id)
                if own is not None:
                    raise _RerouteRequest(
                        openai_providers.OPENAI,
                        note=openai_providers.GATE_DOWN_NOTE,
                        credential=own,
                    ) from e
            if e.usage_limit is not None and guest_p:
                #: The quota panel needs buttons and a message of its own.
                notice = (
                    f"{BOT_META_INFO_PREFIX}❌ Codex usage limit reached; "
                    "try again later, or ask me in a private chat."
                )
                await util.edit_message(
                    response_message,
                    (
                        f"{partial}\n\n{BOT_META_INFO_LINE}\n{notice}"
                        if partial
                        else notice
                    ),
                    parse_mode="md",
                )
                return _ALREADY_DELIVERED
            if e.usage_limit is not None:
                panel = _codex_quota_panel(
                    user_id,
                    e.usage_limit,
                    chat_id=chat_id,
                    topic_id=_thread_topic_id(event),
                    usage=await codex_util.fetch_codex_usage(),
                    fallback=user_manager.get_codex_quota_fallback(user_id),
                    #: Only when there is something the Reserve could still
                    #: answer: a request already aimed at it has nowhere
                    #: left to go.
                    source_message_id=(
                        None
                        if codex_util.is_luna_reserve_model(model_in_use)
                        else event.id
                    ),
                    buttons_p=IS_BOT,
                )
                if partial:
                    #: edit_message chunks a partial answer that a direct
                    #: Telethon edit would reject as too long, so keep it
                    #: where it is and put the panel in its own message.
                    await util.edit_message(
                        response_message,
                        f"{partial}\n\n{BOT_META_INFO_LINE}\n"
                        f"{BOT_META_INFO_PREFIX}❌ Codex usage limit reached.",
                        parse_mode="md",
                    )
                    await _show_codex_quota_panel(event, panel)
                else:
                    await _show_codex_quota_panel(
                        event, panel, message=response_message
                    )
                return _ALREADY_DELIVERED
            #: Fenced so JSON braces and backticks cannot break markdown.
            backend_name = "OpenAI" if is_openai_api_p else "Codex"
            error_text = (
                f"{BOT_META_INFO_PREFIX}❌ {backend_name} request failed."
                f"{_openai_quota_hint(e) if is_openai_api_p else ''}"
                f"\n```\n{e}\n```"
            )
            if partial:
                error_text = f"{partial}\n\n{BOT_META_INFO_LINE}\n{error_text}"
            await util.edit_message(
                response_message,
                error_text,
                parse_mode="md",
            )
            return _ALREADY_DELIVERED
        except asyncio.CancelledError:
            kept = (
                " Already-delivered images have been kept."
                if delivered_image_count
                else ""
            )
            await util.edit_message(
                response_message,
                f"{BOT_META_INFO_PREFIX}❌ Request was canceled.{kept}",
                append_p=True,
                parse_mode="md",
            )
            raise
    else:
        edit_interval = get_streaming_delay(model_in_use) if use_streaming else None

        async def _run_llm_call():
            return await _retry_on_no_response_with_reasons(
                user_id,
                event,
                response_message,
                api_kwargs,
                edit_interval,
                model_capabilities,
                streaming_p=use_streaming,
                **no_response_retry,
            )

        search_refused_p = False
        while True:
            try:
                llm_response = await _run_llm_call()
                break
            except Exception as e:
                if (
                    caching_applied_p
                    and isinstance(e, llm_util.RateLimitException)
                    and is_cache_storage_quota_error(e)
                ):
                    # Free-tier cached-content storage limit: caching can't work for
                    # this (key, model), but the request itself can. Disable caching
                    # for it and silently retry so the user still gets a reply.
                    print(
                        f"Gemini cache storage quota hit for model {model_in_use}; "
                        "disabling context caching for this key/model and retrying."
                    )
                    await history_util.disable_gemini_caching(api_key, model_in_use)
                    _strip_cache_control(messages)
                    caching_applied_p = False
                    continue
                if optional_search_p and may_be_search_refusal(e):
                    print(f"Retrying {model_in_use} without Google Search.")
                    search_refused_p = True
                    optional_search_p = False
                    _drop_tool(api_kwargs, "googleSearch")
                    continue
                failure = key_sharing.classify_key_failure(e)
                if failure is not None and req.next_key_p:
                    raise _CredentialFailed(failure) from e
                raise
        if search_refused_p:
            #: Remembered only now: had the retry failed too, search was not why.
            await history_util.disable_gemini_search(api_key, model_in_use)

        response_text = llm_response.text
        finish_reason = llm_response.finish_reason
        has_image = getattr(llm_response, "has_image", False)

    return GenerationResult(
        text=response_text,
        finish_reason=finish_reason,
        has_image=has_image,
        reasoning_level=reasoning.level,
        usage=usage,
    )


def _record_usage(
    user_id: int,
    *,
    model: str,
    service: str,
    credential: Optional[key_sharing.Credential],
    generation: GenerationResult,
) -> None:
    """Add an answered request to the usage ledger (`key_usage`).

    Only what someone else pays for is recorded: Codex requests, and requests
    made with another user's key.
    """
    if service == "codex":
        payer_id = key_usage.CODEX_PAYER
    elif credential is not None and credential.owner_id != user_id:
        payer_id = credential.owner_id
    else:
        return
    key_usage.record_for_others(
        payer_id=payer_id,
        user_id=user_id,
        backend=service,
        model=model,
        usage=generation.usage,
    )


def _record_key_use(user_id: int, *, model: str, service: str, api_key: str) -> None:
    """Add an answered request on API_KEY to the usage ledger, if it is another's.

    For requests that only keep the key they used, not its `Credential`.
    """
    try:
        credentials = key_sharing.chain(
            user_id,
            service,
            codex_access=_roster_codex_access(user_id),
            own_key=_stored_api_key,
        )
    except Exception as exc:
        logger.warning(f"Could not find whose key {user_id} used: {exc}")
        return
    payer_id = next((c.owner_id for c in credentials if c.api_key == api_key), None)
    key_usage.record_for_others(
        payer_id=payer_id, user_id=user_id, backend=service, model=model
    )


async def _antigravity_image_reply(event, prompt):
    if not _antigravity_turn_allowed(event) or not antigravity.available():
        await send_info_message(event, antigravity.UNAVAILABLE, parse_mode=None)
        return
    if not antigravity.linked(event.sender_id):
        await send_info_message(event, antigravity.CONNECT_NEEDED, parse_mode=None)
        return
    if not prompt:
        await send_info_message(event, "Write an image prompt after .i.", parse_mode=None)
        return
    status = await send_info_message(event, "Generating with Google Antigravity…", parse_mode=None)
    try:
        for data, extension in await antigravity.generate_images(event.sender_id, prompt):
            if not await _send_image_to_telegram(event, data, file_extension=f".{extension}"):
                raise antigravity.AntigravityError("Telegram could not deliver the generated image.")
        await status.delete()
    except antigravity.AntigravityError as exc:
        await util.edit_message(status, BOT_META_INFO_PREFIX + str(exc), parse_mode=None)


async def _edit_or_reply_rich(event, response, markdown: str, **kwargs) -> None:
    """Make RESPONSE show rich MARKDOWN, or replace it with a reply that does.

    KWARGS (`buttons`) go to whichever request shows it.
    """
    try:
        await tg_raw.edit_rich_markdown(event, response, markdown, **kwargs)
        return
    except errors.MessageNotModifiedError:
        return
    except media_lookup.RICH_DELIVERY_ERRORS:
        await tg_raw.send_rich_markdown(
            event, markdown, topic_id=_thread_topic_id(event), reply_to=event.id,
            **kwargs,
        )
    try:
        await response.delete()
    except errors.RPCError:
        pass


async def _deliver_media_profile(event, response, text):
    async def update_or_reply(markdown):
        await _edit_or_reply_rich(event, response, markdown)

    return await media_lookup.deliver(update_or_reply, text)


def _lesson_buttons(text: str) -> Optional[list]:
    """The 🔊 buttons under the lesson answer TEXT; None when it has no sentence."""
    if not IS_BOT or not lesson_speech.sentences(text):
        return None
    return [
        [
            tg_compat.callback_button(
                label, data=f"{LESSON_SPEECH_CALLBACK_PREFIX}{speed.value}"
            )
            for speed, label in LESSON_SPEECH_LABELS.items()
        ]
    ]


async def _add_lesson_buttons(event, response, text: str) -> None:
    """Puts the 🔊 buttons under a lesson answer sent as classic text."""
    buttons = _lesson_buttons(text)
    if isinstance(response, draft_stream.DraftAnswerMessage):
        response = response.message
    if buttons is None or response is None:
        return
    try:
        await tg_raw.edit_buttons(event, response, buttons)
    except errors.RPCError as e:
        logger.warning("Could not add the lesson's speech buttons: %r", e)


LESSON_SPEECH_LABELS = {
    lesson_speech.Speed.SLOW: "🔊 Slowly",
    lesson_speech.Speed.NORMAL: "🔊 Normal speed",
}
#: Presses being answered, as (chat id, message id, speed).
_LESSON_SPEECH_PENDING = set()


def _gemini_speech_keys(user_id: int) -> list:
    """USER_ID's Gemini keys for speech, AI Studio's first.

    Whatever /geminiProvider says: only AI Studio gives speech for free.
    """
    return [
        lesson_speech.Voice(api_key=credential.api_key, provider=provider)
        for provider in (gemini_providers.AI_STUDIO, gemini_providers.VERTEX)
        for credential in _credential_chain(user_id, provider)
    ]


async def _lesson_speech_press(event, value: str) -> None:
    """Answers a 🔊 button with the lesson sentences of its message, spoken.

    The presser's Gemini key pays, in the voice they chose.
    """
    speed = lesson_speech.Speed(value)
    message = await event.get_message()
    texts = (
        lesson_speech.sentences(await _history_message_text(message)) if message else []
    )
    if not texts:
        await event.answer("I can't find the sentences of this answer.", alert=True)
        return
    pending = (event.chat_id, message.id, speed)
    if pending in _LESSON_SPEECH_PENDING:
        await event.answer("Already on it…")
        return
    _LESSON_SPEECH_PENDING.add(pending)
    try:
        await event.answer("Making the voice message…")
        user_id = event.sender_id
        speech = await lesson_speech.speak(
            texts,
            speed=speed,
            voice=chat_manager.get_tts_voice_override(event.chat_id)
            or user_manager.get_tts_global_voice(user_id),
            language_code=LESSON_SPEECH_LANGUAGE,
            keys=_gemini_speech_keys(user_id),
            user_id=user_id,
        )
        if speech.spoken_by is not None:
            _record_key_use(
                user_id,
                model=speech.model,
                service=speech.spoken_by.provider,
                api_key=speech.spoken_by.api_key,
            )
        #: The prefix keeps the voice message out of the model's history.
        caption = f"{BOT_META_INFO_PREFIX}{LESSON_SPEECH_LABELS[speed]}"
        if speech.lighter_p:
            caption += "\nGemini's lighter voice: the better one is used up for now."
        voice_file = io.BytesIO(speech.data)
        voice_file.name = "lesson.ogg"
        await event.client.send_file(
            await event.get_input_chat(),
            voice_file,
            voice_note=True,
            caption=caption,
            parse_mode=None,
            reply_to=message.id,
            attributes=[DocumentAttributeAudio(duration=speech.seconds, voice=True)],
        )
    except lesson_speech.SpeechUnavailable as e:
        await send_info_message(event, str(e), parse_mode=None)
    except Exception:
        logger.warning("Could not speak a lesson", exc_info=True)
        await send_info_message(
            event, "The voice message failed. Please try again.", parse_mode=None
        )
    finally:
        _LESSON_SPEECH_PENDING.discard(pending)


async def _deliver_lesson(event, response, text: str) -> bool:
    """Show the lesson answer TEXT as a rich message; False when it must go classic.

    RESPONSE converts its edits (`tg_format.classic_markdown`). A draft cannot
    become a rich message, so it is first sent in that form, which also stays
    when Telegram refuses the rich one.
    """
    rich = media_lookup.without_remote_media(text)
    if len(rich.encode("utf-8")) > GUEST_RICH_LIMIT_BYTES:
        return False
    message = response
    if isinstance(response, draft_stream.DraftAnswerMessage):
        await util.edit_message(
            response, text, parse_mode="md", link_preview=False, strict_delivery=True
        )
        message = response.message
        if message is None:
            return False
    try:
        await _edit_or_reply_rich(event, message, rich, buttons=_lesson_buttons(text))
    except media_lookup.RICH_DELIVERY_ERRORS as e:
        logger.warning("Telegram refused a rich lesson (%r); sending it classic", e)
        return False
    await util.leave_only_head(response)
    return True


def _lesson_question(event) -> str:
    """What the learner wrote in EVENT, without `.de`, for the lesson notes."""
    text = _without_prefixes(event.text or "")
    for pattern in LESSON_PATTERNS:
        text = pattern.sub("", text, count=1)
    if getattr(event, "voice", None) or getattr(event, "audio", None):
        text += "\n(A voice message: the answer begins with what the teacher heard.)"
    elif getattr(event, "file", None):
        text += "\n(With a file or picture, which only the teacher saw.)"
    return text.strip() or "(Nothing: the learner lets the teacher begin.)"


_lesson_note_tasks = set()


def _schedule_lesson_notes(event, *, answer: str, codex_p: bool) -> None:
    """Note this lesson's words and mistakes in the background, for the one
    account `lesson_notes.wanted_p` allows. The answer is already delivered."""
    if not lesson_notes.wanted_p(event.sender_id):
        return
    if not answer.strip() or answer.startswith(BOT_META_INFO_PREFIX):
        return
    settings = _title_settings(event.sender_id, codex_p=codex_p)
    #: The cheapest model of the account, whatever writes the titles.
    settings["choice"] = title_util.AUTO_TITLE_MODEL

    async def generate(prompt: str) -> lesson_notes.Notes:
        return await title_util.generate_title(prompt, lesson_notes.Notes, **settings)

    task = asyncio.create_task(
        lesson_notes.note(
            #: The learner's message, so that a second answer to it counts once.
            note_id=f"{event.chat_id}-{event.id}",
            language=LESSON_NOTES_LANGUAGE,
            language_code=LESSON_NOTES_LANGUAGE_CODE,
            message=_lesson_question(event),
            answer=answer,
            generate=generate,
        )
    )
    _lesson_note_tasks.add(task)
    task.add_done_callback(_lesson_note_tasks.discard)


async def chat_handler(
    event,
    *,
    forced_model: Optional[str] = None,
    forced_effort: Optional[str] = None,
    notes: Sequence[str] = (),
):
    task = asyncio.current_task()
    token = _CHAT_REQUEST_TASK.set(task)
    add_active_llm_task(event.sender_id, task)
    try:
        with ffmpeg.for_user(event.sender_id):
            return await _chat_handler(
                event,
                forced_model=forced_model,
                forced_effort=forced_effort,
                notes=notes,
            )
    finally:
        remove_active_llm_task(event.sender_id, task)
        _CHAT_REQUEST_TASK.reset(token)


async def _chat_handler(
    event,
    *,
    forced_model: Optional[str] = None,
    forced_effort: Optional[str] = None,
    notes: Sequence[str] = (),
):
    """Main handler for all non-command messages in a private chat.

    `forced_model` answers a message on a model chosen outside its text: the
    quota panel's Reserve button, or the model prefix of an audio URL whose
    upload is being answered. It enters as a prefix model, so it is treated as
    the deliberate choice it is. `forced_effort` is the matching effort prefix.
    NOTES join the warnings shown under the answer.
    """
    user_id = event.sender_id
    chat_id = event.chat_id
    # ic(user_id, chat_id)

    # Clean up any completed tasks from previous requests
    cleanup_completed_tasks(user_id)

    # Intercept if user is in any waiting state first.
    if llm_db.is_awaiting_key(user_id) or pending_input_flow(event) is not None:
        return

    #: Before any mode or context transition, so the message has no side effect
    #: beyond asking for a plain-text resend.
    if _is_rich_without_plain_text(getattr(event, "message", None)):
        await send_info_message(event, UNREADABLE_RICH_MESSAGE_NOTICE)
        return

    # Intercept for live mode if active
    if gemini_live_util.live_session_manager.is_live_mode_active(chat_id):
        limited = not await util.isAdmin(event)
        with CHAT_SLOTS.held(user_id, limited=limited) as free:
            if free:
                await handle_live_mode_message(event)
            else:
                await send_info_message(event, CHAT_SLOTS_TAKEN, parse_mode=None)
        return

    group_id = event.grouped_id

    if group_id:
        if group_id in bot_util.PROCESSED_GROUP_IDS:
            return  # Already being processed

        bot_util.PROCESSED_GROUP_IDS.add(group_id)

    prefs = user_manager.get_prefs(user_id)
    is_private = event.is_private
    user_is_admin = await util.isAdmin(event)
    config = llm_chat_config.load_config()
    user_has_codex_access = await llm_chat_config.can_use_codex(event, config)

    # --- Context and Separator Logic ---
    context_mode_to_use = await _determine_context_mode_and_handle_transitions(
        event, prefs=prefs, user_id=user_id, is_private=is_private, group_id=group_id
    )
    if context_mode_to_use is None:
        return  # Event was handled by the function
    # --- ENDED: Context and Separator Logic ---

    # Detect model prefix and process message text
    prefix_text = strip_leading_bot_username(event.text)
    prefix_result = _detect_and_process_message_prefix(
        prefix_text, admin_p=user_is_admin, codex_p=user_has_codex_access
    )
    if forced_model is not None:
        #: Before the image-generation branch, so a re-run of an `.i` request
        #: is resolved against the model the user actually chose.
        prefix_result.model = forced_model
    if forced_effort is not None:
        prefix_result.reasoning_effort = forced_effort
    media_lookup_p = _is_media_lookup(prefix_result)

    if (
        prefix_result.image_generation
        and prefix_result.model is None
        and getattr(prefs, "gemini_provider", None) == gemini_providers.ANTIGRAVITY
    ):
        try:
            await _antigravity_image_reply(event, prefix_result.processed_text.strip())
        finally:
            if group_id:
                bot_util.PROCESSED_GROUP_IDS.discard(group_id)
        return
    if prefix_result.image_generation:
        try:
            prefix_result.model = await _image_generation_model(
                event, config=config, prefix_model=prefix_result.model
            )
        except ValueError as exc:
            await send_info_message(event, str(exc))
            return

    # Audio URL Magic: Check if message contains only a URL pointing to audio
    if AUDIO_URL_MAGIC_P and user_is_admin and not event.file and not group_id:

        # Use processed text from prefix detection (in case prefixes were stripped)
        text_to_check = prefix_result.processed_text or event.text
        url = _is_url_only_message(text_to_check)

        # ic(url)
        if url:
            media_info = await common_util.url_audio_p(url)
            if media_info.audio_p:
                # Process the audio URL and return early if successful
                if await _process_audio_url_magic(
                    event,
                    url,
                    prefix_model=prefix_result.model,
                    prefix_effort=prefix_result.reasoning_effort,
                ):
                    return

    # Determine effective model and service (with prefix model override)
    #: Resolved before the access check so a redirected request presents its
    #: stand-in model there and does not also draw the access notice.
    request_model = await _route_request_model(
        _resolve_request_model(
            chat_id,
            user_id,
            prefix_model=prefix_result.model,
            topic_id=_thread_topic_id(event),
        ),
        user_id=user_id,
        codex_access=user_has_codex_access,
        prefix_p=bool(prefix_result.model),
    )
    model_in_use, service_needed = request_model.model, request_model.service
    if not await _can_user_access_model(event, model_in_use, config=config):
        if prefix_result.model and codex_util.is_codex_model(prefix_result.model):
            await send_info_message(event, CODEX_ACCESS_DENIED)
            return
        if codex_util.is_codex_model(model_in_use):
            await send_info_message(
                event,
                "Codex access is unavailable for this request. "
                f"Falling back to {_model_display_name(DEFAULT_MODEL)}. "
                f"{CODEX_SETTINGS_UNCHANGED}",
                parse_mode=None,
            )
        model_in_use = DEFAULT_MODEL
        service_needed = llm_util.get_service_from_model(model_in_use)
        request_model = RequestModel(model=model_in_use, service=service_needed)
    model_capabilities = _plan_capabilities(
        get_model_capabilities(model_in_use), model=model_in_use, user_id=user_id
    )
    service_needed = _gemini_chat_service(user_id, model_in_use, service_needed)
    agy_p = service_needed == gemini_providers.ANTIGRAVITY
    if agy_p:
        if not _antigravity_turn_allowed(event) or not antigravity.available():
            await send_info_message(event, antigravity.UNAVAILABLE, parse_mode=None)
            return
        if is_native_gemini_image_generation(model_in_use):
            await send_info_message(
                event, "Choose a text model for Antigravity with /setModel.", parse_mode=None,
            )
            return
        model_capabilities = dict.fromkeys(model_capabilities, False)
    vertex_refusal = _vertex_refusal(model_in_use, service_needed)
    if vertex_refusal:
        await send_info_message(event, vertex_refusal, parse_mode=None)
        return
    gemini_provider = _gemini_provider_of(service_needed)
    keyed = await _keyed_request(
        request_model,
        user_id=user_id,
        codex_access=user_has_codex_access,
        service=service_needed,
    )
    api_key = keyed.api_key

    if not api_key:
        if agy_p:
            await send_info_message(event, antigravity.CONNECT_NEEDED, parse_mode=None)
            return
        if service_needed == openai_providers.CHATGPT_PLAN:
            await send_info_message(event, chatgpt_plan.CONNECT_NEEDED, parse_mode=None)
            return
        if request_model.quota_fallback_from:
            #: Prompting for a key the user never chose would be baffling; drop
            #: the stand-in instead and say why.
            user_manager.clear_codex_quota_fallback(user_id)
            await send_info_message(
                event,
                "Your temporary Codex stand-in "
                f"({_model_display_name(request_model.model)}) has no usable API "
                f"key, so I turned it off. {CODEX_SETTINGS_UNCHANGED}",
                parse_mode=None,
            )
            return
        await llm_db.request_api_key_message(event, service_needed)
        return

    topic_prefixed = None

    if prefix_text and re.match(r"^\.s\b", prefix_text):
        RECENT_WAIT_TIME = 1
        override_chat_context_mode[event.chat_id] = "recent"
        await asyncio.sleep(RECENT_WAIT_TIME)
        # Pop the recent mode after waiting
        override_chat_context_mode.pop(event.chat_id, None)
        context_mode_to_use = "recent"
        event.message.text = prefix_text[2:].strip()
        event.text = event.message.text  #: might be redundant

        placeholder_text = f"**Recent Context Mode:** I'll use only the recent messages to form the conversation context. I have waited {RECENT_WAIT_TIME} second(s) to receive all your messages.\n\nProcessing ... "

    else:
        placeholder_text = RESPONSE_PLACEHOLDER

    slot_p = not user_is_admin
    if slot_p and not CHAT_SLOTS.enter(user_id):
        if group_id:
            bot_util.PROCESSED_GROUP_IDS.discard(group_id)
        await send_info_message(event, CHAT_SLOTS_TAKEN, parse_mode=None)
        return

    response_message = None
    temp_dir = None
    try:
        topic_prefixed = await _start_topic_title(
            event,
            model=request_model.display_model,
            prefix_effort=prefix_result.reasoning_effort,
        )
        #: Inside `try`, so a chat the bot cannot post in reaches the error
        #: reply below instead of escaping the handler.
        response_message = await _response_placeholder(
            event, placeholder_text, prefs=prefs, rich_reply=media_lookup_p,
        )
        temp_dir = Path(tempfile.mkdtemp(prefix="llm_chat_"))

        if group_id:
            await asyncio.sleep(0.1)  # Allow album messages to arrive

        async def build_history(key):
            _set_request_limits(admin_p=user_is_admin)
            return await build_conversation_history(
                event,
                context_mode_to_use,
                temp_dir,
                model_capabilities,
                key,
                model_in_use,
                is_private=event.is_private,
                include_system_prompt_p=True,
                gemini_provider=gemini_provider,
            )

        history_result = await build_history(api_key)
        messages = history_result.history
        lesson_p = history_result.lesson_p and not media_lookup_p
        if lesson_p:
            util.convert_edits(response_message, tg_format.classic_markdown)
        warnings = history_result.warnings + list(notes)
        if request_model.quota_fallback_from:
            warnings.append(
                "Codex is over its shared usage limit; using "
                f"{_model_display_name(request_model.model)} for now. /codexStatus"
            )
        if request_model.route_note:
            warnings.append(request_model.route_note)

        # ic(messages)
        if not messages:
            unique_warnings = sorted(list(set(warnings)))
            warning_text = "\n".join(f"• {w}" for w in unique_warnings)

            error_message = f"{BOT_META_INFO_PREFIX}I couldn't find any valid text or supported media to process."
            if warning_text:
                error_message += f"\n\n**Notes:**\n{warning_text}"

            await util.edit_message(response_message, error_message, parse_mode="md")
            return

        def build_request(attempt: KeyedRequest) -> GenerationRequest:
            return GenerationRequest(
                event=event,
                response_message=response_message,
                messages=messages,
                model=attempt.model,
                model_capabilities=model_capabilities,
                api_key=attempt.api_key,
                prefs=prefs,
                prefix_effort=prefix_result.reasoning_effort,
                image_generation=prefix_result.image_generation,
                warnings=warnings,
                gemini_provider=gemini_provider,
                reasoning_model=attempt.request_model.selected_model,
                fallback_backend=attempt.request_model.fallback_backend,
                next_key_p=attempt.next_key_p,
                media_lookup_p=media_lookup_p,
            )

        async def on_new_key(attempt: KeyedRequest) -> None:
            nonlocal messages
            if is_native_gemini_files_mode(
                attempt.model, gemini_provider=gemini_provider
            ):
                #: Uploaded files belong to the key that uploaded them.
                messages = (await build_history(attempt.api_key)).history

        failover = await _generate_streamed(
            keyed,
            response_message=response_message,
            user_id=user_id,
            codex_access=user_has_codex_access,
            warnings=warnings,
            build_request=build_request,
            on_new_key=on_new_key,
        )
        generation, keyed = failover.generation, failover.keyed
        request_model = keyed.request_model
        model_in_use, service_needed = keyed.model, keyed.service
        if generation.delivered:
            return
        _record_usage(
            user_id,
            model=model_in_use,
            service=service_needed,
            credential=keyed.credential,
            generation=generation,
        )
        response_text = generation.text

        # Final text processing (now handles both success and failure cases)
        final_text = _append_warnings(response_text.strip(), warnings, event=event)

        # Only send text message if there's actual content
        if final_text.strip():
            file_only_threshold = DEFAULT_FILE_ONLY_LENGTH_THRESHOLD
            if not is_private:
                #: We should avoid spamming groups.
                file_only_threshold = 8000

            with telegram_queue.operation(telegram_queue.Priority.FINAL):
                rich_sent = False
                if media_lookup_p:
                    rich_sent = await _deliver_media_profile(
                        event, response_message, final_text,
                    )
                elif lesson_p:
                    rich_sent = await _deliver_lesson(
                        event, response_message, final_text
                    )
                if not rich_sent:
                    await util.edit_message(
                        response_message,
                        media_lookup.classic(final_text) if media_lookup_p else final_text,
                        parse_mode="md",
                        link_preview=False,
                        send_file_mode=util.SendFileMode.ALSO_IF_LESS_THAN,
                        file_length_threshold=DEFAULT_FILE_LENGTH_THRESHOLD,
                        file_only_threshold=file_only_threshold,
                        file_name_mode="timestamp" if agy_p else "llm",
                        title_generator=None if agy_p else _file_title_generator(
                            user_id, codex_p=user_has_codex_access
                        ),
                        reply_to=event.message,
                        #: The final answer must survive a head it can no longer edit.
                        send_new_on_head_failure=True,
                        strict_delivery=True,
                    )
                    if lesson_p:
                        await _add_lesson_buttons(event, response_message, final_text)
        else:
            # If we sent an image but have no text, delete the "..." message
            try:
                await response_message.delete()
            except Exception as e:
                print(f"Error deleting placeholder message: {e}")

        if lesson_p:
            _schedule_lesson_notes(
                event, answer=response_text, codex_p=user_has_codex_access
            )

        if not agy_p:
            await _schedule_topic_title(
                event,
                question=prefix_result.processed_text or event.text or "",
                answer=response_text,
                model=request_model.display_model,
                reasoning_level=generation.reasoning_level,
                codex_p=user_has_codex_access,
                prefixed=topic_prefixed,
            )
            await _handle_tts_response(
                event,
                tg_format.classic_markdown(final_text) if lesson_p else final_text,
            )

        await _log_conversation(event, prefs, model_in_use, messages, final_text)

    except asyncio.CancelledError:
        # print(f"chat_handler: Task was cancelled for event: {event.id}")
        pass

    except Exception as e:
        await llm_util.handle_llm_error(
            event=event,
            exception=e,
            response_message=response_message,
            service=service_needed,
            base_error_message="An error occurred. You can send the inputs that caused this error to the bot developer.",
            error_id_p=True,
            secrets=keyed.secrets,
        )
    finally:
        if slot_p:
            CHAT_SLOTS.leave(user_id)
        topic_titles.abandon_prefix(topic_prefixed)
        #: Whatever the draft last showed and nothing replaced, such as an
        #: error or a cancelled partial answer, is sent for real.
        if asyncio.current_task().cancelling():
            if isinstance(response_message, draft_stream.DraftAnswerMessage):
                await response_message.end_stream()
        else:
            with telegram_queue.operation(telegram_queue.Priority.FINAL):
                await stream_driver.flush_draft(response_message)
        if group_id:
            bot_util.PROCESSED_GROUP_IDS.discard(group_id)
        if temp_dir is not None:
            rmtree(temp_dir, ignore_errors=True)


# --- Guest mode ---
#: Answers to mentions in chats the bot is not in, with the caller's own model
#: and API key. The protocol and its safety rules are in docs/guest_mode.md.

GUEST_MAX_AGE_SECONDS = 120
#: A rich message allows 32768 UTF-8 characters; counting bytes is the safe
#: reading.
GUEST_RICH_LIMIT_BYTES = 32000
#: The classic fallback; the raw Markdown is never shorter than what it renders.
GUEST_CLASSIC_LIMIT_UNITS = 4000
GUEST_TRUNCATED_NOTE = "\n\n_(Truncated; ask me in a private chat for the rest.)_"
GUEST_PLACEHOLDER = "💭 Thinking…"
GUEST_INVITE_TEXT = (
    "To use me here, start me in a private chat and set an API key first "
    "(Gemini keys are free)."
)
GUEST_INVITE_TTL_SECONDS = 24 * 60 * 60

_guest_claims = guest_util.QueryClaims(
    backend=guest_util.redis_claim_backend(redis_util.get_redis)
)
_guest_limiter = guest_util.CallLimiter(
    backend=guest_util.redis_counter_backend(redis_util.get_redis)
)
#: How many answers each guest thread keeps. A record holds two turns or more,
#: so a chain alone in its thread reaches `HISTORY_MESSAGE_LIMIT`, the cap of a
#: private reply chain. Every chain of a group shares its thread's records, so
#: there a busy chat can cut a long chain shorter.
GUEST_THREAD_MAX_RECORDS = HISTORY_MESSAGE_LIMIT // 2
#: Earlier answers of each guest thread, for replies that continue one.
_guest_threads = guest_util.GuestThreadStore(
    get_redis=redis_util.get_redis, max_records=GUEST_THREAD_MAX_RECORDS
)
GUEST_ANSWER_DATE_TOLERANCE_SECONDS = 5.0
#: Folds an album's queries (one per item) into one answer.
_guest_albums = guest_util.AlbumBatcher()


@dataclass
class GuestRequestPlan:
    """The model and key a guest answer starts on, decided before answering.

    The answer may move on from them as a chat message would
    (`_generate_with_failover`).
    """

    #: The routed model, its keys, and where it may fail over to.
    keyed: KeyedRequest
    model_capabilities: Dict[str, bool]
    prefix_effort: Optional[str]
    warnings: list
    #: An `.i` request, which the guest answer shows as its photo.
    image_generation: bool = False
    #: The caller may use Codex, so a spent OpenAI key can fail over to it.
    codex_access: bool = False
    media_lookup_p: bool = False

    @property
    def model(self) -> str:
        return self.keyed.model

    @property
    def service(self) -> str:
        return self.keyed.service

    @property
    def api_key(self) -> Optional[str]:
        """None when the caller has no key for `service`."""
        return self.keyed.api_key

    @property
    def reasoning_model(self) -> Optional[str]:
        """The provider-neutral GPT id `model` was routed from, if any."""
        return self.keyed.request_model.selected_model

    @property
    def gemini_provider(self) -> str:
        return _gemini_provider_of(self.service)


@dataclass(frozen=True)
class _GuestHistory:
    """A guest answer's history, built on one key."""

    #: Empty when the query holds nothing to answer.
    history: list
    warnings: list
    #: The query's own turns, as the guest thread stores them.
    new_turns: list


class GuestRequestRefused(Exception):
    """A guest request the caller may not make; the message says why."""


def _guest_title() -> str:
    #: Required by Telegram but never shown.
    return getattr(borg.me, "first_name", None) or "Chat"


async def _guest_note(query, text: str, *, buttons=None) -> None:
    await guest_util.answer_note(
        borg, query, text, title=_guest_title(), buttons=buttons, logger=logger
    )


async def _guest_invite(query, *, explicit: bool, policy) -> None:
    """Invites a caller without a key: on every explicit call, else once a day."""
    if not policy.invite:
        if explicit:
            await _guest_note(query, "Not available here.")
        return
    if not explicit and not await _guest_claims.claim(
        f"invite:{BOT_ID}:{query.caller_id}", ttl_seconds=GUEST_INVITE_TTL_SECONDS
    ):
        return
    usernames = username_util.active_usernames(borg.me)
    buttons = None
    if usernames:
        url = f"https://t.me/{usernames[0]}?start=guest"
        buttons = [[tg_compat.url_button("Start a private chat", url)]]
    await _guest_note(
        query,
        GUEST_INVITE_TEXT,
        buttons=buttons,
    )


async def _plan_guest_request(event, *, config, is_admin: bool) -> GuestRequestPlan:
    """The model, service and key for a guest answer, as a chat message would get.

    An `.i` request is checked and resolved as in `chat_handler`; one the
    caller may not make raises `GuestRequestRefused`.
    """
    user_id = event.sender_id
    codex_p = await llm_chat_config.can_use_codex(event, config)
    prefix = _detect_and_process_message_prefix(
        event.text or "", admin_p=is_admin, codex_p=codex_p
    )
    prefix_model = prefix.model
    agy_image = (
        prefix.image_generation and prefix_model is None
        and user_manager.get_gemini_provider(user_id) == gemini_providers.ANTIGRAVITY
    )
    if agy_image:
        prefix_model = GEMINI_FLASH_LATEST
    elif prefix.image_generation:
        try:
            prefix_model = await _image_generation_model(
                event, config=config, prefix_model=prefix.model
            )
        except ValueError as exc:
            raise GuestRequestRefused(str(exc)) from exc
    request = await _route_request_model(
        _resolve_request_model(event.chat_id, user_id, prefix_model=prefix_model),
        user_id=user_id,
        codex_access=codex_p,
        prefix_p=bool(prefix_model),
    )
    warnings = [request.route_note] if request.route_note else []
    if not await _can_user_access_model(event, request.model, config=config):
        if prefix.image_generation:
            raise GuestRequestRefused(CODEX_IMAGEGEN_ACCESS_DENIED)
        request = RequestModel(
            model=DEFAULT_MODEL,
            service=llm_util.get_service_from_model(DEFAULT_MODEL),
        )
    service = _gemini_chat_service(
        user_id, request.model, request.service
    )
    if service == gemini_providers.ANTIGRAVITY:
        if not _antigravity_turn_allowed(event) or not antigravity.available():
            raise GuestRequestRefused(antigravity.UNAVAILABLE)
        if is_native_gemini_image_generation(request.model):
            raise GuestRequestRefused("Use .i without a model prefix for Antigravity images.")
    vertex_refusal = _vertex_refusal(request.model, service)
    if vertex_refusal:
        raise GuestRequestRefused(vertex_refusal)
    keyed = await _keyed_request(
        request, user_id=user_id, codex_access=codex_p, service=service
    )
    if service == openai_providers.CHATGPT_PLAN and keyed.api_key is None:
        raise GuestRequestRefused(chatgpt_plan.CONNECT_NEEDED)
    capabilities = get_model_capabilities(request.model)
    if service == gemini_providers.ANTIGRAVITY:
        if keyed.api_key is None:
            raise GuestRequestRefused(antigravity.CONNECT_NEEDED)
        capabilities = dict.fromkeys(capabilities, False)
    if service == openai_providers.CHATGPT_PLAN:
        capabilities = _plan_capabilities(
            capabilities, model=request.model, user_id=user_id
        )
    return GuestRequestPlan(
        keyed=keyed,
        model_capabilities=capabilities,
        prefix_effort=prefix.reasoning_effort,
        warnings=warnings,
        image_generation=prefix.image_generation,
        codex_access=codex_p,
        media_lookup_p=_is_media_lookup(prefix),
    )


def _guest_thread_name(query) -> str:
    return f"{BOT_ID}:{query.thread_key}"


def _is_own_guest_answer(message) -> bool:
    """Whether MESSAGE, a reference, is one of this bot's guest answers.

    `guestchat_via_from` marks every guest bot's answer, so it decides only
    when the message names no sender: our answer comes back from this bot.
    `sender_id` is not used, since in a private chat Telethon falls back to the
    chat's peer for it.
    """
    if getattr(message, "via_bot_id", None) == BOT_ID:
        return True
    from_id = getattr(message, "from_id", None)
    if from_id is not None:
        return isinstance(from_id, PeerUser) and from_id.user_id == BOT_ID
    return getattr(message, "guestchat_via_from", None) is not None


def _guest_seen(query, *, messages) -> list:
    """What a guest record keeps to recognise MESSAGES, its turns, later.

    Our own answers are left out: they are found by `answered_at`.
    """
    seen = []
    for message in messages:
        if _is_own_guest_answer(message):
            continue
        fingerprint = guest_util.fingerprint_of(message)
        if fingerprint is not None:
            seen.append(
                guest_util.seen_entry(
                    fingerprint,
                    reference=not any(message is t for t in query.triggers),
                )
            )
    return seen


def _within_history_limit(chain: list) -> list:
    """The newest records of CHAIN whose turns fit `HISTORY_MESSAGE_LIMIT`."""
    kept = []
    count = 0
    for record in reversed(chain):
        count += len(record.get("turns") or ()) + 1
        if kept and count > HISTORY_MESSAGE_LIMIT:
            break
        kept.append(record)
    return kept[::-1]


async def _guest_continuation(query) -> list:
    """The stored exchanges that a reply continues, oldest first.

    A reply to one of our answers finds its record by date. A reply to an
    earlier question finds that question's record by the message's
    fingerprint, and so does a reply to what the caller's own question
    replied to. Either way the chain of records it continued comes back, as
    long as a private reply chain may be. Empty when nothing matches. Our
    answer is read as the assistant's either way.
    """
    own = [m for m in query.references if _is_own_guest_answer(m)]
    for message in own:
        message._role = "assistant"
    if not query.references:
        return []
    records = await _guest_threads.records(_guest_thread_name(query))
    match = None
    if own:
        match = guest_util.find_answer(
            records,
            answered_at=own[0].date.timestamp(),
            tolerance_seconds=GUEST_ANSWER_DATE_TOLERANCE_SECONDS,
        )
    else:
        for message in query.references:
            match = guest_util.find_seen(
                records,
                guest_util.fingerprint_of(message),
                caller_id=query.caller_id,
            )
            if match is not None:
                break
    if match is None:
        return []
    return _within_history_limit(guest_util.answer_chain(records, match))


#: Stands for media a guest record could not keep, or no longer has.
GUEST_MEDIA_MARKER = "[media]"


def _stored_content(content):
    """A history entry's content as a guest record keeps it.

    Text stays; a part of a file the media store keeps becomes its key, and
    any other media part a marker.
    """
    if isinstance(content, str):
        return content
    stored = []
    for part in content:
        if part.get("type") == "text":
            stored.append({"type": "text", "text": part["text"]})
        elif isinstance(part, StoredMediaPart):
            stored.append({"type": "media", "key": part.media_key})
        else:
            stored.append({"type": "text", "text": GUEST_MEDIA_MARKER})
    return stored


async def _restored_content(content, *, media_part):
    """Stored CONTENT as history again; MEDIA_PART(key) rebuilds a media part.

    Media the store no longer has becomes the marker.
    """
    if isinstance(content, str):
        return content
    texts, parts = [], []
    for part in content:
        if part["type"] == "text":
            texts.append(part["text"])
        elif part["type"] == "media":
            restored = await media_part(part["key"])
            if restored is None:
                texts.append(GUEST_MEDIA_MARKER)
            else:
                parts.append(restored)
        else:
            raise ValueError(f"Unknown stored part type: {part['type']!r}")
    final = await _finalize_content_parts(texts, parts)
    if len(final) == 1 and final[0]["type"] == "text":
        return final[0]["text"]
    return final


async def _restored_chain(
    chain: list, *, media_part, max_characters: Optional[int] = None
) -> list:
    """The turns of CHAIN's records, oldest first, with their media rebuilt.

    The oldest are left out when their text exceeds MAX_CHARACTERS (None: any).
    """
    stored = [
        turn
        for record in chain
        for turn in [
            *record["turns"],
            {"role": "assistant", "content": record["answer"]},
        ]
    ]
    turns = []
    characters = 0
    for turn in reversed(stored):
        characters += _text_size(turn["content"])
        if max_characters is not None and characters > max_characters:
            break
        content = await _restored_content(turn["content"], media_part=media_part)
        turns.append({"role": turn["role"], "content": content})
    return turns[::-1]


async def _stored_answer(answer, text: str, *, record_id: str):
    """The answer as its guest record keeps it, with the image it shows."""
    if answer.image is None:
        return text
    key = f"{GUEST_MEDIA_KEY_PREFIX}answer_{record_id}"
    stored = await _guest_media.put(
        key,
        media_store.MediaInfo(
            storage_type=media_store.STORAGE_BASE64,
            data=base64.b64encode(answer.image.data).decode("ascii"),
            filename=answer.image.file_name,
            mime_type=mimetypes.guess_type(answer.image.file_name)[0],
        ),
    )
    image = (
        {"type": "media", "key": key}
        if stored
        else {"type": "text", "text": GUEST_MEDIA_MARKER}
    )
    return [image] + ([{"type": "text", "text": text}] if text else [])


async def _finalize_guest_answer(answer, text: str, *, media_lookup_p=False) -> None:
    """The last edit: rich Markdown, or classic Markdown if Telegram refuses it.

    An answer showing an image keeps it, with TEXT as its caption: classic
    Markdown, cut to the caption limit, and empty when TEXT is.
    """
    if answer.media is not None:
        await answer.finalize(
            text=tg_format.truncate_utf16(
                text, guest_util.CAPTION_LIMIT_UNITS, suffix=GUEST_TRUNCATED_NOTE
            ),
            parse_mode="md",
        )
        return
    text = text or "_(The model returned no answer.)_"
    if media_lookup_p:
        text = tg_format.truncate_utf8(text, GUEST_RICH_LIMIT_BYTES, suffix=GUEST_TRUNCATED_NOTE)
        if await media_lookup.deliver(lambda value: answer.finalize(markdown=value), text):
            return
        await answer.finalize(
            text=tg_format.truncate_utf16(media_lookup.classic(text), GUEST_CLASSIC_LIMIT_UNITS),
            parse_mode="md",
        )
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
        logger.warning(
            "Telegram refused a rich guest answer (%s); sending it classic", e
        )
    await answer.finalize(
        text=tg_format.truncate_utf16(
            tg_format.classic_markdown(text),
            GUEST_CLASSIC_LIMIT_UNITS,
            suffix=GUEST_TRUNCATED_NOTE,
        ),
        parse_mode="md",
    )


async def _run_guest_answer(
    event, answer, *, plan: GuestRequestPlan, answered_at: float
) -> None:
    """Builds the history from the guest query's own messages and answers.

    A reply that continues an earlier answer (`_guest_continuation`) gets
    the stored exchanges in place of the reference, which they hold already.
    Only that answer's chain of replies comes back, with the media its turns
    kept (`_guest_media`).
    """
    query = event.query
    temp_dir = Path(tempfile.mkdtemp(prefix="llm_chat_guest_"))
    issued_warnings = set()

    async def build_history(api_key) -> _GuestHistory:
        """The history on API_KEY, which owns any media it uploads."""
        _set_request_limits(admin_p=await util.isAdmin(event))
        restore_warnings = []

        async def media_part(key):
            result = await _process_media(
                None,
                temp_dir,
                plan.model_capabilities,
                issued_warnings,
                event.sender_id,
                api_key,
                plan.model,
                is_private=False,
                media_key=key,
                gemini_provider=plan.gemini_provider,
            )
            restore_warnings.extend(result.warnings)
            return result.media_part

        history, warnings = await _process_turns_to_history(
            event,
            messages,
            temp_dir,
            plan.model_capabilities,
            api_key,
            plan.model,
            is_private=False,
            gemini_provider=plan.gemini_provider,
            lesson_p=lesson_p,
        )
        if not any(entry["role"] != "system" for entry in history):
            return _GuestHistory(history=[], warnings=warnings, new_turns=[])
        new_turns = [
            {"role": entry["role"], "content": _stored_content(entry["content"])}
            for entry in history[1:]
        ]
        text_limit = _TEXT_LIMIT.get()
        history[1:1] = await _restored_chain(
            chain,
            media_part=media_part,
            max_characters=(
                None
                if text_limit is None
                else text_limit - sum(_text_size(e["content"]) for e in history)
            ),
        )
        append_runtime_context_to_latest_user_message(
            history, get_runtime_context_text()
        )
        return _GuestHistory(
            history=history,
            warnings=warnings + restore_warnings,
            new_turns=new_turns,
        )

    try:
        chain = await _guest_continuation(query)
        messages = query.triggers if chain else query.messages
        lesson_p = any(record.get("lesson") for record in chain) or await _has_lesson(
            messages
        )
        if lesson_p:
            util.convert_edits(answer, tg_format.classic_markdown)
        built = await build_history(plan.api_key)
        if not built.history:
            await answer.finalize(
                text="I couldn't find any text or supported media to answer."
            )
            return
        history, new_turns = built.history, built.new_turns
        warnings = plan.warnings + built.warnings
        prefs = user_manager.get_prefs(event.sender_id)

        def build_request(attempt: KeyedRequest) -> GenerationRequest:
            return GenerationRequest(
                event=event,
                response_message=answer,
                messages=history,
                model=attempt.model,
                model_capabilities=plan.model_capabilities,
                api_key=attempt.api_key,
                prefs=prefs,
                prefix_effort=plan.prefix_effort,
                image_generation=plan.image_generation,
                warnings=warnings,
                surface=GenerationSurface.GUEST,
                gemini_provider=plan.gemini_provider,
                reasoning_model=attempt.request_model.selected_model,
                fallback_backend=attempt.request_model.fallback_backend,
                next_key_p=attempt.next_key_p,
                media_lookup_p=plan.media_lookup_p,
            )

        async def on_new_key(attempt: KeyedRequest) -> None:
            nonlocal history
            if is_native_gemini_files_mode(
                attempt.model, gemini_provider=plan.gemini_provider
            ):
                #: Uploaded files belong to the key that uploaded them.
                history = (await build_history(attempt.api_key)).history

        failover = await _generate_with_failover(
            plan.keyed,
            user_id=event.sender_id,
            codex_access=plan.codex_access,
            warnings=warnings,
            build_request=build_request,
            on_new_key=on_new_key,
        )
        generation, keyed = failover.generation, failover.keyed
        if generation.delivered:
            return
        _record_usage(
            event.sender_id,
            model=keyed.model,
            service=keyed.service,
            credential=keyed.credential,
            generation=generation,
        )
        text = _append_warnings(generation.text.strip(), warnings, event=event)
        note = guest_util.album_note(query)
        await _finalize_guest_answer(
            answer, f"{text}\n\n{note}" if note else text, media_lookup_p=plan.media_lookup_p,
        )
        record_id = uuid.uuid4().hex
        await _guest_threads.add(
            _guest_thread_name(query),
            {
                "id": record_id,
                "answered_at": answered_at,
                "turns": new_turns,
                "answer": await _stored_answer(
                    answer, generation.text.strip(), record_id=record_id
                ),
                "parent": chain[-1]["id"] if chain else None,
                "lesson": lesson_p,
                "caller_id": query.caller_id,
                "seen": _guest_seen(query, messages=messages),
            },
        )
        #: Lengths only: the references are other people's messages.
        logger.info(
            "Guest answer for %s with %s: %d turns in, %d characters out",
            event.sender_id,
            plan.model,
            len(history),
            len(generation.text),
        )
    except asyncio.CancelledError:
        #: /stop from the caller's private chat; the backend has said so.
        pass
    except Exception as e:
        await llm_util.handle_llm_error(
            event=event,
            exception=e,
            response_message=answer,
            service=plan.service,
            base_error_message="An error occurred.",
            error_id_p=True,
            secrets=plan.keyed.secrets,
        )
    finally:
        rmtree(temp_dir, ignore_errors=True)


def _mentions_bot(query) -> bool:
    return guest_util.mentions(
        query.text, username=username_util.active_usernames(borg.me)
    )


async def guest_chat_handler(query) -> None:
    """Answers a guest query, as the caller's own chat with the bot would.

    An album's queries are answered once, by the one that mentions the bot,
    else the first item (`_guest_albums`).
    """
    logger.info("Chat received a Telegram guest query")
    query = await _guest_albums.collect(query, prefer=_mentions_bot)
    if query is None:
        #: Another item of its album answers for it.
        return
    explicit = _mentions_bot(query)
    logger.info(
        "Chat guest context: chat=%s mention=%s caller_present=%s references=%d",
        query.chat_kind.value, explicit, query.caller_id is not None, len(query.references),
    )
    if query.caller_id is None:
        if explicit:
            await _guest_note(query, "I can only answer people, not channels.")
        return
    config = llm_chat_config.load_config()
    policy = config.guest
    guest_util.strip_mention(
        query.trigger, username=username_util.active_usernames(borg.me)
    )
    event = guest_util.GuestEvent(query)
    is_admin = await util.isAdmin(event)

    if policy.policy is llm_chat_config.GuestPolicy.OFF:
        refusal = "Guest answers are turned off for this bot."
    elif policy.policy is llm_chat_config.GuestPolicy.ADMINS:
        refusal = None if is_admin else "Not available here."
    elif policy.policy is llm_chat_config.GuestPolicy.ONBOARDED:
        refusal = None
    else:
        raise ValueError(f"Unknown guest policy: {policy.policy!r}")
    if refusal is not None:
        logger.info("Chat guest request declined by policy")
        if explicit:
            await _guest_note(query, refusal)
        return

    if not is_admin and not await _guest_limiter.allow(
        f"chat:{BOT_ID}:{query.caller_id}", limit=policy.max_calls_per_hour
    ):
        if explicit:
            await _guest_note(
                query,
                f"You have had {policy.max_calls_per_hour} answers this hour; "
                "try again later, or ask me in a private chat.",
            )
        return

    try:
        plan = await _plan_guest_request(event, config=config, is_admin=is_admin)
    except GuestRequestRefused as e:
        logger.info("Chat guest request declined while choosing a provider")
        if explicit:
            await _guest_note(query, str(e))
        return
    if plan.api_key is None:
        logger.info("Chat guest request has no usable provider credentials")
        await _guest_invite(query, explicit=explicit, policy=policy)
        return

    slot_p = not await util.isAdmin(event)
    if slot_p and not CHAT_SLOTS.enter(event.sender_id):
        if explicit:
            await _guest_note(query, CHAT_SLOTS_TAKEN)
        return
    try:
        with ffmpeg.for_user(event.sender_id):
            await _answer_guest(query, event, plan=plan)
    finally:
        if slot_p:
            CHAT_SLOTS.leave(event.sender_id)


async def _answer_guest(query, event, *, plan: GuestRequestPlan) -> None:
    """Posts the placeholder of the one answer QUERY allows, then the answer."""
    try:
        inline_id = await tg_raw.answer_guest(
            borg,
            query_id=query.query_id,
            title=_guest_title(),
            text=GUEST_PLACEHOLDER,
        )
    except Exception:
        #: Not retried: a second answer could post twice.
        logger.exception("Could not answer guest query %s", query.query_id)
        return
    #: The answer's message is dated now; a reply to it is matched by that.
    logger.info("Telegram accepted the Chat guest reply for provider %s", plan.service)
    answered_at = time.time()
    async with tg_raw.InlineEditor(borg, inline_id) as editor:
        answer = guest_util.GuestAnswerMessage(editor, logger=logger)
        await _run_guest_answer(event, answer, plan=plan, answered_at=answered_at)


#: Where the hourly cleanup of `_guest_media` is kept, on `borg`, so that a
#: reloaded plugin can stop the old one.
GUEST_MEDIA_CLEANUP_ATTRIBUTE = "_llm_chat_guest_media_cleanup"
#: The same for the hourly refresh of the Codex aliases.
CODEX_ALIASES_REFRESH_ATTRIBUTE = "_llm_chat_codex_aliases_refresh"


def _restart_background_task(attribute: str, coro) -> None:
    """Runs CORO as a task kept on `borg` at ATTRIBUTE, cancelling the one there.

    A reloaded plugin thus replaces its old task instead of adding one.
    """
    previous = getattr(borg, attribute, None)
    if previous is not None:
        previous.cancel()
    setattr(borg, attribute, borg.loop.create_task(coro))


def register_guest_handlers():
    """Answers guest queries; a no-op on a user account or Telethon 1.43.

    Where guest queries are answered, also cleans up `_guest_media` now and
    every hour.
    """
    registered = guest_util.register_guest_handler(
        borg,
        guest_chat_handler,
        claims=_guest_claims,
        max_age_seconds=GUEST_MAX_AGE_SECONDS,
        logger=logger,
    )
    if registered is None:
        return
    logger.info(
        "Chat Telegram Guest Mode enabled: %s (active usernames: %s)",
        bool(getattr(getattr(borg, "me", None), "bot_guestchat", False)),
        ", ".join(_bot_usernames()) or "none",
    )
    _restart_background_task(
        GUEST_MEDIA_CLEANUP_ATTRIBUTE, _guest_media.cleanup_forever()
    )


# --- Initialization ---
# Schedule the command menu setup to run on the bot's event loop upon loading.
borg.loop.create_task(initialize_llm_chat())
vertex_latest.start(borg.loop)
