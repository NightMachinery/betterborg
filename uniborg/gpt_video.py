"""Shows videos to GPT without uploading them.

The Responses API has a tool, `video_read`, with which a model asks for parts of a
video. In its client mode the bot cuts the frames out of its own file:
https://developers.openai.com/api/docs/guides/tools-video-understanding#read-video-in-your-app.
Nothing is stored at OpenAI, and the size of the file does not matter.

The sound of a video goes along whole, as audio, so that a transcript misses
nothing. OpenAI takes `SOUND_MAX_SECONDS` of it; from longer videos the model asks
for the parts that it wants to hear. See docs/openai_provider.md, "Video".
"""

import asyncio
import base64
import contextlib
from dataclasses import dataclass, field
import logging
import math
from pathlib import Path
import tempfile
from typing import Dict, List, Optional

from uniborg import ffmpeg, request_limits

logger = logging.getLogger(__name__)

TOOL = {"type": "video_read", "execution": "client"}
#: Each recording may last 20 minutes, and all in a request 64 MiB decoded:
#: https://developers.openai.com/api/docs/guides/audio-understanding#formats-and-limits
SOUND_MAX_SECONDS = 20 * 60
#: A 768x432 frame costs about 400 tokens, and all frames are sent again with every
#: further read. Somebody's API key pays for them.
READ_MAX_FRAMES = 100
MAX_FRAMES = 200
MAX_BYTES = 40 * request_limits.MB
MAX_READS = 30
#: The model is told to answer once a limit is reached; this ends one that does not.
MAX_ROUNDS = MAX_READS + 5
FRAME_MAX_SIDE = 2048
FRAME_SIDE = 1280
MIN_SOUND_SECONDS = 0.1
#: Frames further apart are looked up one by one instead of decoding what is between.
SEEK_GAP_SECONDS = 5

UNREADABLE = "I could not read the picture"
MODEL_WITHOUT_VIDEO = "this model takes no video"
#: The Codex backend answered "Unsupported tool type: video_read" on 2026-12-28.
SUBSCRIPTION_WITHOUT_VIDEO = (
    "GPT takes videos only with an OpenAI API key, not through a ChatGPT subscription"
)
REFUSED = "OpenAI did not accept the video"
NO_MORE = "Nothing more can be read in this request. Answer with what you have."


LOOK = (
    " Before you answer, look at a few frames over its whole length, then at more where"
    " the picture matters, such as text on the screen, names or who is speaking."
)


class VideoError(RuntimeError):
    """The model did not come to an end with the video."""


class _ReadError(Exception):
    """Why a read cannot be served; the text is for the model."""


@dataclass(frozen=True)
class Video:
    path: Path
    info: ffmpeg.VideoInfo
    #: Whether the model asks for the sound too, as it was not sent along.
    sound_on_demand: bool = False


def _data_url(mime_type: str, data: bytes) -> str:
    return f"data:{mime_type};base64," + base64.b64encode(data).decode("ascii")


def _number(value, what: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise _ReadError(f"Give {what} as a number.")
    return value


class Reader:
    """Answers the model's calls for the VIDEOS of one request, by their ids."""

    def __init__(self, videos: Dict[str, Video], *, folder: Path):
        self._videos, self._folder = videos, Path(folder)
        self.reset()

    def reset(self) -> None:
        """Starts over, for a request that another account repeats."""
        self._reads = self._frames = self._bytes = 0
        self._sound_seconds = 0.0

    @staticmethod
    def calls(items) -> List[dict]:
        """The calls among the output ITEMS of a response."""
        return [
            item
            for item in items
            if item.get("type") in ("video_metadata_call", "video_read_call")
        ]

    @staticmethod
    def replayed(item: dict) -> dict:
        """The output ITEM as the next request has to repeat it."""
        if item.get("type") == "video_read_call":
            #: A response can leave it out, but a request cannot.
            return {**item, "execution": "client"}
        return item

    async def answer(self, call: dict) -> dict:
        """The input item that answers CALL."""
        if not call.get("call_id"):
            raise VideoError("A video call without an id.")
        answer = {"execution": "client", "call_id": call["call_id"]}
        #: The model names a video, never a file.
        video = self._videos.get(call.get("video_id"))
        if call["type"] == "video_metadata_call":
            if video is None:
                raise VideoError("The model asked about an unknown video.")
            info = video.info
            return {
                "type": "video_metadata_call_output",
                **answer,
                "output": {
                    "duration_seconds": info.seconds,
                    "width": info.width,
                    "height": info.height,
                    "source_fps": info.fps,
                    "has_audio": info.has_audio and video.sound_on_demand,
                },
            }
        try:
            output = await self._read(video, call)
        except _ReadError as exc:
            output = str(exc)
        except (ffmpeg.FfmpegError, OSError):
            output = "This part could not be decoded. Try a shorter one."
        return {
            "type": "video_read_call_output",
            **answer,
            "status": "completed",
            "output": output,
        }

    async def _read(self, video: Optional[Video], call: dict) -> dict:
        if video is None:
            raise _ReadError("There is no video with this id.")
        self._reads += 1
        if self._reads > MAX_READS:
            raise _ReadError(NO_MORE)
        start = _number(call.get("start_seconds"), "the start")
        end = min(_number(call.get("end_seconds"), "the end"), video.info.seconds)
        if not 0 <= start < end:
            raise _ReadError(
                f"Choose a part inside the video, which lasts {video.info.seconds:.1f} s."
            )
        wanted = call.get("modalities") or ()
        output = {}
        with tempfile.TemporaryDirectory(dir=self._folder) as folder:
            if "frames" in wanted:
                output["frames"] = await self._cut_frames(
                    video, call.get("frames") or {}, start=start, end=end, folder=folder
                )
            if "audio" in wanted and video.info.has_audio and video.sound_on_demand:
                output["audio"] = await self._cut_sound(
                    video, start=start, end=end, folder=folder
                )
        if not output:
            raise _ReadError(
                "The sound is already in the message. Ask for frames only."
            )
        return output

    def _take_bytes(self, count: int) -> None:
        if self._bytes + count > MAX_BYTES:
            raise _ReadError(
                "This is too much for one request. Ask for fewer or smaller frames, or"
                " answer with what you have."
            )
        self._bytes += count

    async def _cut_frames(
        self, video: Video, options: dict, *, start: float, end: float, folder: str
    ) -> list:
        info = video.info
        fps = min(_number(options.get("fps"), "the frame rate"), info.fps)
        if fps <= 0:
            raise _ReadError("Give a frame rate above 0.")
        count = max(1, math.ceil((end - start) * fps - 1e-6))
        if self._frames >= MAX_FRAMES:
            raise _ReadError(NO_MORE)
        most = min(READ_MAX_FRAMES, MAX_FRAMES - self._frames)
        if count > most:
            raise _ReadError(
                f"These are {count} frames; at most {most} can be read now. Choose a"
                " shorter part or a lower frame rate."
            )
        filters = self._picture_filters(info, options)

        async def cut(at: float, frames: int, *before: str) -> List[Path]:
            target = Path(folder) / f"{at:012.3f}_%05d.jpg"
            result = await ffmpeg.convert(
                video.path,
                target,
                start=at,
                max_seconds=end - at,
                output_options=(
                    *("-map", "0:V:0", "-an", "-sn", "-dn"),
                    *("-vf", ",".join((*before, *filters))),
                    *("-frames:v", str(frames), "-q:v", "4"),
                ),
            )
            if result.returncode:
                raise ffmpeg.FfmpegError(result.stderr)
            return sorted(Path(folder).glob(f"{at:012.3f}_*.jpg"))

        if count > 1 and 1 / fps < SEEK_GAP_SECONDS:
            files = await cut(start, count, f"fps={fps:.6f}")
            stamped = [(start + n / fps, file) for n, file in enumerate(files)]
        else:
            stamped = []
            for n in range(count):
                at = start + n / fps
                stamped += [(at, file) for file in await cut(at, 1)]
        if not stamped:
            raise _ReadError("There is no frame in this part. Choose a longer one.")
        self._take_bytes(sum(file.stat().st_size for _, file in stamped))
        self._frames += len(stamped)
        return [
            {
                "timestamp_seconds": round(at, 3),
                "image_url": _data_url("image/jpeg", file.read_bytes()),
            }
            for at, file in stamped
        ]

    @staticmethod
    def _picture_filters(info: ffmpeg.VideoInfo, options: dict) -> list:
        """The filters for the crop and the size that the model asked for.

        The crop is given in shares of the decoded picture, so that this one never
        has to be scaled to the size it is shown in.
        """

        def whole(source: dict, name: str) -> int:
            return round(_number(source.get(name), f"the {name}"))

        x, y, width, height = 0, 0, info.width, info.height
        crop = options.get("crop")
        filters = []
        if crop:
            x, y = whole(crop, "x"), whole(crop, "y")
            width, height = whole(crop, "width"), whole(crop, "height")
            if (
                min(x, y) < 0
                or min(width, height) < 1
                or x + width > info.width
                or y + height > info.height
            ):
                raise _ReadError(
                    f"Choose a crop inside the {info.width}x{info.height} picture."
                )
            across = [f"iw*{each / info.width:.6f}" for each in (width, x)]
            down = [f"ih*{each / info.height:.6f}" for each in (height, y)]
            filters.append(f"crop={across[0]}:{down[0]}:{across[1]}:{down[1]}")
        size = options.get("size")
        if size:
            width, height = whole(size, "width"), whole(size, "height")
            if min(width, height) < 1 or max(width, height) > FRAME_MAX_SIDE:
                raise _ReadError(f"Choose a size of at most {FRAME_MAX_SIDE} pixels.")
        else:
            shrink = min(1, FRAME_SIDE / max(width, height))
            width = max(1, round(width * shrink))
            height = max(1, round(height * shrink))
        return [*filters, f"scale={width}:{height}", "setsar=1"]

    async def _cut_sound(
        self, video: Video, *, start: float, end: float, folder: str
    ) -> dict:
        seconds = end - start
        if seconds < MIN_SOUND_SECONDS:
            raise _ReadError("Choose a longer part to hear.")
        left = SOUND_MAX_SECONDS - self._sound_seconds
        if seconds > left:
            raise _ReadError(
                f"At most {left:.0f} s of sound can still be heard. Choose a shorter part,"
                " ask for frames only, or answer with what you have."
            )
        target = Path(folder) / "sound.m4a"
        result = await ffmpeg.convert(
            video.path,
            target,
            start=start,
            max_seconds=seconds,
            output_options=("-vn", "-ac", "1", "-ar", "24000", "-c:a", "aac"),
        )
        if result.returncode:
            raise ffmpeg.FfmpegError(result.stderr)
        self._take_bytes(target.stat().st_size)
        self._sound_seconds += seconds
        return {
            "start_seconds": start,
            "audio_url": _data_url("audio/mp4", target.read_bytes()),
        }


@dataclass
class Prepared:
    """A chat's messages for GPT, with their videos taken care of."""

    #: With references to the videos for `reader`, if there is one.
    messages: List[dict]
    #: With only the sound of the videos.
    heard_messages: List[dict] = field(default_factory=list)
    reader: Optional[Reader] = None
    #: Why the model sees none, or not all, of the videos.
    unseen: Optional[str] = None
    #: Whether a video has no sound that could be sent instead of its picture.
    silent: bool = False


def unseen_note(reason: str, *, silent: bool) -> str:
    """Tells the user of a chat what the model missed, and why: REASON."""
    if silent:
        return (
            f"A video was left out: {reason}. Its sound could not be sent instead, as it"
            f" has none or more than {SOUND_MAX_SECONDS // 60} minutes of it."
        )
    return f"The model only heard the sound of the video: {reason}."


def _video_url(part) -> Optional[str]:
    if isinstance(part, dict) and part.get("type") == "image_url":
        url = (part.get("image_url") or {}).get("url")
        if isinstance(url, str) and url.startswith("data:video/"):
            return url
    return None


def is_video_part(part) -> bool:
    """PART is a video inside the message, or a `local_part`."""
    return isinstance(part, dict) and (
        part.get("type") == "local_video" or _video_url(part) is not None
    )


def local_part(path, *, look: bool = False) -> dict:
    """The part of a message for the video file PATH, which is never read whole.

    With LOOK, a model that can see it is told to, instead of deciding itself.
    """
    return {"type": "local_video", "path": str(path), "look": look}


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def _clock(seconds: float) -> str:
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes}:{seconds:02d}"


@contextlib.asynccontextmanager
async def prepared(messages: List[dict], *, unseen: Optional[str] = None):
    """Yields MESSAGES, ready for GPT, as `Prepared`; its files last as long.

    UNSEEN is why the model cannot get any video, if so.
    """
    count = sum(
        is_video_part(part)
        for message in messages
        if isinstance(message.get("content"), list)
        for part in message["content"]
    )
    if not count:
        yield Prepared(messages)
        return
    with tempfile.TemporaryDirectory(prefix="gpt_video_") as folder:
        yield await _prepare(messages, folder=Path(folder), unseen=unseen)


async def _prepare(messages, *, folder: Path, unseen: Optional[str]) -> Prepared:
    from uniborg import stt_models

    videos: Dict[str, Video] = {}
    result = Prepared([], unseen=unseen)
    sound_left = SOUND_MAX_SECONDS
    number = 0
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list) or not any(map(is_video_part, content)):
            result.messages.append(message)
            result.heard_messages.append(message)
            continue
        seen_parts, heard_parts = [], []
        for part in content:
            if not is_video_part(part):
                seen_parts.append(part)
                heard_parts.append(part)
                continue
            number += 1
            name = f"video-{number}"
            if part["type"] == "local_video":
                path = Path(part["path"])
            else:
                path = folder / name
                await asyncio.to_thread(_write_data_url, _video_url(part), path)
            info = await ffmpeg.video_info(path)
            seconds = info.seconds if info else await ffmpeg.duration(path) or 0
            sound = None
            if seconds <= sound_left and (info is None or info.has_audio):
                target = folder / f"{name}.ogg"
                if await stt_models.to_ogg_opus(path, target):
                    sound = {
                        "type": "image_url",
                        "image_url": {
                            "url": _data_url("audio/ogg", target.read_bytes())
                        },
                    }
                    sound_left -= seconds
            heard_parts += (
                [_text("[The sound of a video, whose picture you cannot see:]"), sound]
                if sound
                else [_text("[A video that you can neither see nor hear.]")]
            )
            result.silent |= sound is None
            if unseen or info is None:
                seen_parts += heard_parts[-2:] if sound else heard_parts[-1:]
                result.unseen = unseen or UNREADABLE
                continue
            videos[name] = Video(
                path, info, sound_on_demand=info.has_audio and sound is None
            )
            seen_parts.append(
                {
                    "type": "input_video_reference",
                    "execution": "client",
                    "video_id": name,
                }
            )
            about = f"[{name} lasts {_clock(info.seconds)}. "
            if sound:
                about += (
                    "Its sound follows, on the same timeline. See its picture with"
                    " video_read, frames only.]"
                )
            elif info.has_audio:
                about += (
                    "See and hear it with video_read, at most"
                    f" {SOUND_MAX_SECONDS // 60} minutes of its sound.]"
                )
            else:
                about += "It has no sound. See it with video_read, frames only.]"
            if part.get("look"):
                about += LOOK
            seen_parts.append(_text(about))
            if sound:
                seen_parts.append(sound)
        result.messages.append({**message, "content": seen_parts})
        result.heard_messages.append({**message, "content": heard_parts})
    if videos:
        result.reader = Reader(videos, folder=folder)
    return result


def _write_data_url(url: str, path: Path) -> None:
    path.write_bytes(base64.b64decode(url.partition(",")[2]))
