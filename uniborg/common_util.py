"""
Common utilities for URL processing and media type detection.
"""

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx

from uniborg import public_http

logger = logging.getLogger(__name__)


AUDIO_EXTENSIONS = {
    ".mp3",
    ".m4a",
    ".wav",
    ".ogg",
    ".oga",
    ".flac",
    ".aac",
}


@dataclass
class UrlMediaInfo:
    """Information about a URL's media content."""

    mime: Optional[str]
    extension: Optional[str]
    audio_p: bool


def url_extension_get(url: str) -> Optional[str]:
    """
    Extract file extension from URL, handling query parameters correctly.

    Args:
        url: The URL to extract extension from

    Returns:
        File extension (e.g., ".mp3") or None if no extension found

    Examples:
        url_extension_get("http://example.com/audio.mp3") -> ".mp3"
        url_extension_get("http://example.com/audio.mp3?token=xyz") -> ".mp3"
        url_extension_get("http://example.com/path/") -> None
    """
    if not url:
        return None

    try:
        parsed = urlparse(url)
        path = parsed.path

        if not path or path.endswith("/"):
            return None

        suffix = Path(path).suffix.lower()
        return suffix if suffix else None

    except Exception:
        return None


async def url_audio_p(url: str) -> UrlMediaInfo:
    """
    Determine if a URL points to audio content, with fast extension checking.

    First checks if URL ends with known audio extensions to avoid network calls.
    Falls back to fetching mimetype for unknown extensions.

    Args:
        url: The URL to check

    Returns:
        UrlMediaInfo with mime, extension, and audio_p fields
    """
    if not url:
        return UrlMediaInfo(mime=None, extension=None, audio_p=False)

    extension = url_extension_get(url)

    # Fast path: check if extension is a known audio format
    if extension and extension in AUDIO_EXTENSIONS:
        return UrlMediaInfo(
            mime=None,  # Don't fetch mime for known extensions
            extension=extension,
            audio_p=True,
        )

    # Fallback: fetch mimetype for unknown or missing extensions
    mimetype = await _check_url_mimetype(url)
    is_audio = mimetype and get_media_type(mimetype) == "audio"

    return UrlMediaInfo(mime=mimetype, extension=extension, audio_p=bool(is_audio))


def get_media_type(mime_type: str) -> Optional[str]:
    """Determine media type category from MIME type."""
    if not mime_type:
        return None
    if mime_type.startswith("image/"):
        return "image"
    elif mime_type.startswith("audio/"):
        return "audio"
    elif mime_type.startswith("video/"):
        return "video"
    elif mime_type == "application/pdf":
        return "pdf"
    else:
        return None


async def _check_url_mimetype(
    url: str, *, attempts: int = 3, fetch=public_http.stream
) -> Optional[str]:
    """The media type of a public URL, from the headers alone; None if unknown.

    A GET for one byte, as some CDNs answer HEAD with a wrong type or without
    the redirect.
    """
    for attempt in range(attempts):
        if attempt:
            await asyncio.sleep(0.1)
        try:
            async with fetch(url, headers={"Range": "bytes=0-0"}, timeout=5) as found:
                if found.response.status_code in (200, 206) and found.content_type:
                    return found.content_type
                if found.response.status_code == 403:
                    return None
        except public_http.RefusedUrl:
            return None
        except httpx.HTTPError as e:
            logger.info("Checking the type of a URL failed: %s", type(e).__name__)
    return None
