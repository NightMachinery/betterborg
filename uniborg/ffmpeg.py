"""Runs ffmpeg on users' files, with limits on what one file can cost."""

import asyncio
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
import json
from pathlib import Path
import resource
from typing import Optional, Sequence, Union

from uniborg import request_limits

#: Longer sound is cut; Gemini takes at most 9.5 hours per request.
MAX_SECONDS = 10 * 60 * 60
#: Ten hours of FLAC take about 40 seconds.
TIMEOUT = 5 * 60
KILL_GRACE = 3  # seconds
#: A larger picture is not decoded; 4K video has 4096x2304 at most. A decoder keeps
#: up to 16 pictures and more: with 8192x4320, ffmpeg took 1.9 GB.
MAX_PIXELS = 4096 * 2304
#: What one ffmpeg may allocate, whatever the file says; two run at a time.
MEMORY_MAX_BYTES = 700 * request_limits.MB
#: Limits of the shown sides and of the shape of a pixel, which a file can claim freely.
SHOWN_SIDE_MAX = 8192
PIXEL_ASPECT_MAX = 8
#: Conversions at a time, in one bot.
_SLOTS = asyncio.Semaphore(2)
#: And of one user, who else could take both.
_USER_SLOTS = request_limits.UserSlots(1)
_user: ContextVar[Optional[int]] = ContextVar("ffmpeg_user", default=None)


@contextlib.contextmanager
def for_user(user_id: int):
    """The conversions inside, and in tasks started there, are USER_ID's."""
    token = _user.set(user_id)
    try:
        yield
    finally:
        _user.reset(token)


def _user_slot():
    user_id = _user.get()
    return contextlib.nullcontext() if user_id is None else _USER_SLOTS.wait(user_id)


class FfmpegError(RuntimeError):
    """ffmpeg is missing, took too long or failed."""


@dataclass(frozen=True)
class FfmpegResult:
    returncode: int
    stderr: str


async def _stop(process) -> None:
    if process.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        process.terminate()
    try:
        await asyncio.wait_for(process.communicate(), KILL_GRACE)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.communicate()


async def _start(program: str, *arguments: str, **pipes):
    """Starts PROGRAM with the options and limits that hold for every file.

    ARGUMENTS follow the options of the first input.
    """
    process = await asyncio.create_subprocess_exec(
        program,
        *("-loglevel", "error", "-protocol_whitelist", "file,pipe"),
        *("-max_pixels", str(MAX_PIXELS)),
        *arguments,
        stdin=asyncio.subprocess.DEVNULL,
        **pipes,
    )
    if hasattr(resource, "prlimit"):  #: Linux
        with contextlib.suppress(ProcessLookupError):
            limit = (MEMORY_MAX_BYTES, MEMORY_MAX_BYTES)
            resource.prlimit(process.pid, resource.RLIMIT_DATA, limit)
    return process


async def convert(
    source: Union[str, Path],
    target: Union[str, Path],
    *,
    start: float = 0,
    output_options: Sequence[str] = (),
    max_seconds: float = MAX_SECONDS,
    timeout: float = TIMEOUT,
) -> FfmpegResult:
    """Converts the file SOURCE, from START seconds on, to TARGET, which is overwritten.

    SOURCE can only refer to local files, so a playlist opens no connection.
    A cancelled or slow ffmpeg is stopped; a slow one raises FfmpegError.
    """
    async with _user_slot(), _SLOTS:
        try:
            process = await _start(
                "ffmpeg",
                *("-nostdin", "-y"),
                *(("-ss", str(start)) if start else ()),
                *("-i", str(source)),
                *output_options,
                *("-t", str(max_seconds)),
                str(target),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            raise FfmpegError(
                "ffmpeg is not installed, so audio cannot be converted."
            ) from None
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), timeout)
        except asyncio.TimeoutError:
            await _stop(process)
            raise FfmpegError("Converting the audio took too long.") from None
        except asyncio.CancelledError:
            await _stop(process)
            raise
    return FfmpegResult(process.returncode, stderr.decode(errors="replace").strip())


async def _probe(
    path: Union[str, Path], entries: str, *, timeout: float = 30
) -> Optional[dict]:
    """What ffprobe says of ENTRIES in the file PATH, or None."""
    async with _user_slot(), _SLOTS:
        try:
            process = await _start(
                "ffprobe",
                *("-show_entries", entries, "-of", "json"),
                *("-i", str(path)),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except FileNotFoundError:
            return None
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout)
        except asyncio.TimeoutError:
            await _stop(process)
            return None
        except asyncio.CancelledError:
            await _stop(process)
            raise
    try:
        return json.loads(stdout)
    except ValueError:
        return None


def _positive(value) -> Optional[float]:
    """VALUE, a number or a fraction such as `30000/1001` or `8:9`, if above 0."""
    try:
        above, _, below = str(value).replace(":", "/").partition("/")
        number = float(above) / float(below or 1)
    except (ValueError, ZeroDivisionError):
        return None
    return number if 0 < number < float("inf") else None


async def duration(path: Union[str, Path]) -> Optional[float]:
    """The seconds of the audio or video file PATH, or None if it does not say."""
    found = await _probe(path, "format=duration")
    return _positive(((found or {}).get("format") or {}).get("duration"))


@dataclass(frozen=True)
class VideoInfo:
    seconds: float
    #: As shown, after any rotation and with square pixels.
    width: int
    height: int
    fps: float
    has_audio: bool


async def video_info(path: Union[str, Path]) -> Optional[VideoInfo]:
    """The properties of the video file PATH; None without a usable picture or length.

    The file can claim anything, so extreme sizes and shapes are not usable.
    """
    found = await _probe(
        path,
        "format=duration:stream=codec_type,width,height,avg_frame_rate,r_frame_rate,"
        "sample_aspect_ratio:stream_side_data=rotation:stream_disposition=attached_pic",
    )
    streams = (found or {}).get("streams") or []
    video = next(
        (
            each
            for each in streams
            if each.get("codec_type") == "video"
            and not (each.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )
    seconds = _positive(((found or {}).get("format") or {}).get("duration"))
    if video is None or seconds is None:
        return None
    fps = _positive(video.get("avg_frame_rate")) or _positive(video.get("r_frame_rate"))
    width, height = _positive(video.get("width")), _positive(video.get("height"))
    if not (fps and width and height):
        return None
    aspect = _positive(video.get("sample_aspect_ratio")) or 1
    if (
        width * height > MAX_PIXELS
        or not 1 / PIXEL_ASPECT_MAX <= aspect <= PIXEL_ASPECT_MAX
        or max(width * aspect, height) > SHOWN_SIDE_MAX
    ):
        return None
    width *= aspect
    rotation = next(
        (e["rotation"] for e in video.get("side_data_list") or () if "rotation" in e), 0
    )
    if round(rotation) % 180:
        width, height = height, width
    return VideoInfo(
        seconds=seconds,
        width=max(1, round(width)),
        height=max(1, round(height)),
        fps=fps,
        has_audio=any(each.get("codec_type") == "audio" for each in streams),
    )
