"""Shows videos to GPT, without leaving a file at OpenAI.

With an OpenAI API key, the Responses API has a tool, `video_read`, with which a model
asks for parts of a video. In its client mode the bot cuts them out of its own file:
https://developers.openai.com/api/docs/guides/tools-video-understanding#read-video-in-your-app.
A ChatGPT subscription lacks the tool, so there the model gets a limited number of
pictures from the whole length of the video, each with its time (`Way`).

The file itself stays here, so its size does not matter and it takes no storage at
OpenAI. The pictures and the sound are sent, and OpenAI may keep them for a while, also
with `store: false`: see docs/openai_provider.md, "Video".

The sound of a video goes along whole, as audio, so that a transcript misses
nothing. OpenAI takes `SOUND_MAX_SECONDS` of it; from longer videos the model asks
for the parts that it wants to hear, where it has the tool.
"""

import asyncio
import base64
import contextlib
from dataclasses import dataclass, field
from enum import Enum
import logging
import math
from pathlib import Path
import tempfile
from typing import AsyncIterator, Dict, List, Optional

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
#: On the server, looking one up in a 4K video took 0.75 s, and decoding a second 0.47 s.
SEEK_GAP_SECONDS = 2
#: The pictures of all videos in a request to a model without the tool. Of 1024x576,
#: each costs about 700 tokens, again with every message of a chat.
STILLS_MAX = 32
STILLS_PER_SECOND = 2
STILL_SIDE = 1024

UNREADABLE = "I could not read the picture"
MODEL_WITHOUT_VIDEO = "this model takes no video"
TOO_MANY = f"GPT gets pictures from the last {STILLS_MAX} videos only"
#: Requests with this login may have 48 KB (`chatgpt_plan.CONTEXT_BYTES`).
PREVIEW_WITHOUT_VIDEO = (
    "this ChatGPT login takes no pictures; connect your plan with /Codex_Login in the"
    " chat bot"
)
REFUSED = "OpenAI did not accept the video"
NO_MORE = "Nothing more can be read in this request. Answer with what you have."


LOOK = (
    " Before you answer, look at a few frames over its whole length, then at more where"
    " the picture matters, such as text on the screen, names or who is speaking."
)


class Way(Enum):
    """How a model gets a video, the best way first."""

    #: It asks for the parts that it wants to see, with `video_read`.
    READ = "read"
    #: It gets pictures from the whole length.
    STILLS = "stills"
    #: It only hears it.
    SOUND = "sound"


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

    async def stills(self, video: Video, *, most: int) -> list:
        """Up to MOST pictures from the whole VIDEO, evenly spread, with their times.

        Raises `_ReadError` or `ffmpeg.FfmpegError`.
        """
        seconds = video.info.seconds
        count = min(most, max(1, math.ceil(seconds * STILLS_PER_SECOND)))
        shrink = min(1, STILL_SIDE / max(video.info.width, video.info.height))
        size = {
            "width": max(1, round(video.info.width * shrink)),
            "height": max(1, round(video.info.height * shrink)),
        }
        with tempfile.TemporaryDirectory(dir=self._folder) as folder:
            return await self._cut_frames(
                video,
                {"fps": count / seconds, "size": size},
                start=seconds / count / 2,
                end=seconds,
                folder=folder,
            )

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

        async def cut(
            at: float, frames: int, *before: str, seconds: float
        ) -> List[Path]:
            target = Path(folder) / f"{at:012.3f}_%05d.jpg"
            result = await ffmpeg.convert(
                video.path,
                target,
                start=at,
                max_seconds=seconds,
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
            #: Without these options a picture is from up to half a step after its time.
            steps = f"fps=fps={fps:.6f}:start_time=0:round=up"
            #: The number of frames ends it; a limit of the exact time lost the last one.
            files = await cut(start, count, steps, seconds=(count + 1) / fps)
            stamped = [(start + n / fps, file) for n, file in enumerate(files)]
        else:
            stamped = []
            for n in range(count):
                at = start + n / fps
                stamped += [(at, file) for file in await cut(at, 1, seconds=end - at)]
        if not stamped:
            raise _ReadError("There is no frame in this part. Choose a longer one.")
        self._take_bytes(sum(file.stat().st_size for _, file in stamped))
        self._frames += len(stamped)
        return [
            {
                "timestamp_seconds": round(at, 6),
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
    """A chat's messages for GPT, with their videos in one `Way`."""

    #: With references to the videos for `reader`, if there is one.
    messages: List[dict] = field(default_factory=list)
    reader: Optional[Reader] = None
    #: Tells the user that the model got only some pictures of the videos.
    sampled: Optional[str] = None
    #: Why the model sees none, or not all, of the videos.
    unseen: Optional[str] = None
    #: Whether an unseen video has no sound that could be sent instead.
    silent: bool = False

    @property
    def shows(self) -> bool:
        """Whether the model sees something of a video."""
        return self.reader is not None or self.sampled is not None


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


def sampled_note(pictures: int, *, gap: float, unheard: bool, reason=None) -> str:
    """Tells the user which PICTURES of the videos the model got, GAP seconds apart.

    UNHEARD is whether some sound was too long to send.
    """
    what = "one picture" if pictures == 1 else f"{pictures} pictures"
    if gap:
        what += f", at most {_seconds(gap)} s apart,"
    note = f"From the video, the model saw {what} and may have missed other moments."
    if unheard:
        note += (
            " It did not hear the sound, which has more than"
            f" {SOUND_MAX_SECONDS // 60} minutes."
        )
    return f"{reason}. {note}" if reason else note


def local_part(path, *, look: bool = False) -> dict:
    """The part of a message for the video file PATH, which is never read whole.

    With LOOK, a model that can see it is told to, instead of deciding itself.
    """
    return {"type": "local_video", "path": str(path), "look": look}


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def _seconds(seconds: float) -> str:
    return f"{seconds:.1f}".removesuffix(".0")


def _clock(seconds: float) -> str:
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes}:{seconds:02d}"


def _clock_tenths(seconds: float) -> str:
    minutes, tenths = divmod(round(seconds * 10), 600)
    return f"{minutes}:{tenths // 10:02d}.{tenths % 10}"


@dataclass
class _Clip:
    """A video of the messages."""

    name: str
    path: Path
    #: None without a usable picture.
    info: Optional[ffmpeg.VideoInfo]
    #: The part of a message with its whole sound, if that can be sent.
    sound: Optional[dict]
    #: Whether it has sound that is too long to send.
    unheard: bool
    look: bool
    #: How many pictures of it may be sent.
    stills_max: int


def _parts(messages: List[dict]):
    for message in messages:
        if isinstance(message.get("content"), list):
            yield from message["content"]


@contextlib.asynccontextmanager
async def prepared(
    messages: List[dict], ways, *, reason: Optional[str] = None
) -> AsyncIterator["Attempts"]:
    """Yields MESSAGES, ready for GPT, in each of the WAYS; their files last as long.

    REASON is why the model gets the videos in none of the better ways, if the user
    should know.
    """
    if not any(map(is_video_part, _parts(messages))):
        yield Attempts([Way.SOUND], messages=messages, clips=[], folder=None)
        return
    with tempfile.TemporaryDirectory(prefix="gpt_video_") as folder:
        clips = await _clips(messages, folder=Path(folder))
        yield Attempts(
            ways, messages=messages, clips=clips, folder=Path(folder), reason=reason
        )


async def _clips(messages, *, folder: Path) -> List[_Clip]:
    from uniborg import stt_models

    parts = [part for part in _parts(messages) if is_video_part(part)]
    clips = []
    sound_left = SOUND_MAX_SECONDS
    for number, part in enumerate(parts, 1):
        name = f"video-{number}"
        if part["type"] == "local_video":
            path = Path(part["path"])
        else:
            path = folder / name
            await asyncio.to_thread(_write_data_url, _video_url(part), path)
        info = await ffmpeg.video_info(path)
        seconds = info.seconds if info else await ffmpeg.duration(path) or 0
        sound = None
        fits = seconds <= sound_left
        if fits and (info is None or info.has_audio):
            target = folder / f"{name}.ogg"
            if await stt_models.to_ogg_opus(path, target):
                url = _data_url("audio/ogg", target.read_bytes())
                sound = {"type": "image_url", "image_url": {"url": url}}
                sound_left -= seconds
        clips.append(
            _Clip(
                name=name,
                path=path,
                info=info,
                sound=sound,
                unheard=not fits and (info is None or info.has_audio),
                look=bool(part.get("look")),
                #: With more videos than pictures, the last ones get them.
                stills_max=(
                    max(1, STILLS_MAX // len(parts))
                    if number > len(parts) - STILLS_MAX
                    else 0
                ),
            )
        )
    return clips


class Attempts:
    """The WAYS in which a request can show its videos, tried until one is accepted."""

    def __init__(self, ways, *, messages, clips, folder, reason=None):
        self._ways = list(ways)
        self._messages, self._clips, self._folder = messages, clips, folder
        self._reason = reason

    @property
    def left(self) -> bool:
        """Whether another way remains to be tried."""
        return bool(self._ways)

    def refused(self) -> None:
        """OpenAI did not accept the last way."""
        self._reason = REFUSED

    async def next(self) -> Prepared:
        """The messages in the next way."""
        way = self._ways.pop(0)
        if not self._clips:
            return Prepared(self._messages)
        result = Prepared()
        reader = Reader(
            {
                clip.name: Video(
                    clip.path,
                    clip.info,
                    sound_on_demand=clip.info.has_audio and clip.sound is None,
                )
                for clip in self._clips
                if clip.info
            },
            folder=self._folder,
        )
        contents, times = [], {}
        for clip in self._clips:
            if way is Way.READ and clip.info:
                result.reader = reader
                contents.append(self._to_read(clip))
            elif way in (Way.READ, Way.STILLS):
                stills = await self._stills(clip, reader)
                if stills:
                    times[clip.name] = [each["timestamp_seconds"] for each in stills]
                    contents.append(self._pictures(clip, stills))
                else:
                    crowded = clip.info and not clip.stills_max
                    result.unseen = TOO_MANY if crowded else UNREADABLE
                    result.silent |= clip.sound is None
                    contents.append(self._heard(clip))
            elif way is Way.SOUND:
                result.unseen = self._reason or UNREADABLE
                result.silent |= clip.sound is None
                contents.append(self._heard(clip))
            else:
                raise ValueError(f"Unknown way to show a video: {way!r}")
        if times:
            result.sampled = sampled_note(
                sum(map(len, times.values())),
                gap=max(b - a for each in times.values() for a, b in _steps(each)),
                unheard=any(c.unheard for c in self._clips if c.name in times),
                reason=self._reason,
            )
        contents = iter(contents)
        for message in self._messages:
            if any(map(is_video_part, _parts([message]))):
                parts = []
                for part in message["content"]:
                    parts += next(contents) if is_video_part(part) else [part]
                message = {**message, "content": parts}
            result.messages.append(message)
        return result

    @staticmethod
    async def _stills(clip: _Clip, reader: Reader) -> list:
        if clip.info is None or not clip.stills_max:
            return []
        try:
            return await reader.stills(
                Video(clip.path, clip.info), most=clip.stills_max
            )
        except (_ReadError, ffmpeg.FfmpegError, OSError):
            return []

    @staticmethod
    def _heard(clip: _Clip) -> list:
        if clip.sound is None:
            return [_text("[A video that you can neither see nor hear.]")]
        return [
            _text("[The sound of a video, whose picture you cannot see:]"),
            clip.sound,
        ]

    @staticmethod
    def _to_read(clip: _Clip) -> list:
        #: Without the size, Astra asked for 4:3 pictures of a 16:9 video.
        about = (
            f"[{clip.name} lasts {_clock(clip.info.seconds)} and has"
            f" {clip.info.width}x{clip.info.height} pixels. "
        )
        if clip.sound:
            about += (
                "Its sound follows, on the same timeline. See its picture with"
                " video_read, frames only.]"
            )
        elif clip.info.has_audio:
            about += (
                "See and hear it with video_read, at most"
                f" {SOUND_MAX_SECONDS // 60} minutes of its sound.]"
            )
        else:
            about += "It has no sound. See it with video_read, frames only.]"
        if clip.look:
            about += LOOK
        reference = {
            "type": "input_video_reference",
            "execution": "client",
            "video_id": clip.name,
        }
        sound = [clip.sound] if clip.sound else []
        return [reference, _text(about), *sound]

    @staticmethod
    def _pictures(clip: _Clip, stills: list) -> list:
        about = (
            f"[{clip.name} lasts {_clock(clip.info.seconds)}. You get {len(stills)} of its"
            " pictures, each after its time, and see nothing of what happens in between."
            " Text that stays on the screen is in several of them, but is only one text. "
        )
        if clip.sound:
            about += "Its whole sound follows the pictures, on the same timeline.]"
        elif clip.unheard:
            about += "Its sound was too long to send.]"
        else:
            about += "It has no sound.]"
        parts = [_text(about)]
        for each in stills:
            parts += [
                _text(f"[{clip.name} at {_clock_tenths(each['timestamp_seconds'])}]"),
                {
                    "type": "image_url",
                    "image_url": {"url": each["image_url"], "detail": "high"},
                },
            ]
        return [*parts, clip.sound] if clip.sound else parts


def _steps(times: list) -> list:
    """The pairs of neighbours in TIMES."""
    return list(zip(times, times[1:])) or [(0, 0)]


def _write_data_url(url: str, path: Path) -> None:
    path.write_bytes(base64.b64decode(url.partition(",")[2]))
