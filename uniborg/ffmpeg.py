"""Runs ffmpeg on users' files, with limits on what one file can cost."""

import asyncio
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence, Union

from uniborg import request_limits

#: Longer sound is cut; Gemini takes at most 9.5 hours per request.
MAX_SECONDS = 10 * 60 * 60
#: Ten hours of FLAC take about 40 seconds.
TIMEOUT = 5 * 60
KILL_GRACE = 3  # seconds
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


async def convert(
    source: Union[str, Path],
    target: Union[str, Path],
    *,
    output_options: Sequence[str] = (),
    max_seconds: float = MAX_SECONDS,
    timeout: float = TIMEOUT,
) -> FfmpegResult:
    """Converts the file SOURCE to TARGET, which is overwritten.

    SOURCE can only refer to local files, so a playlist opens no connection.
    A cancelled or slow ffmpeg is stopped; a slow one raises FfmpegError.
    """
    async with _user_slot(), _SLOTS:
        try:
            process = await asyncio.create_subprocess_exec(
                "ffmpeg",
                *("-nostdin", "-loglevel", "error", "-y"),
                *("-protocol_whitelist", "file,pipe"),
                *("-i", str(source)),
                *output_options,
                *("-t", str(max_seconds)),
                str(target),
                stdin=asyncio.subprocess.DEVNULL,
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


async def duration(path: Union[str, Path], *, timeout: float = 30) -> Optional[float]:
    """The seconds of the audio or video file PATH, or None if it does not say."""
    async with _user_slot(), _SLOTS:
        try:
            process = await asyncio.create_subprocess_exec(
                "ffprobe",
                *("-loglevel", "error", "-protocol_whitelist", "file,pipe"),
                *("-show_entries", "format=duration", "-of", "csv=p=0"),
                *("-i", str(path)),
                stdin=asyncio.subprocess.DEVNULL,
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
        seconds = float(stdout)
    except ValueError:
        return None
    return seconds if 0 < seconds < float("inf") else None
