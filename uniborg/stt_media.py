"""How the files of a transcription reach Gemini: whole, or only their sound.

The model gets the whole video whenever it can. A request of up to
`stt_models.REQUEST_MAX_BYTES` carries its files inside. Larger files are uploaded
on Google AI Studio (`gemini_files`); Vertex AI has no uploads. A long video is
sent at a low resolution, which costs a third of the model's context. Only when
none of this is enough, the model gets the sound of a video, and the user is told
why. See docs/stt_models.md, "Large and long files".
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

import llm

from uniborg import ffmpeg, gemini_files, request_limits, stt_models

#: Gemini reads 1,048,576 tokens; the rest is for the prompt.
CONTEXT_TOKENS = 1_000_000
#: The highest rates of the models on the menu, with one frame per second:
#: https://ai.google.dev/gemini-api/docs/media-resolution. For Gemini 3 and
#: later, the default resolution of a video is the low one.
AUDIO_TOKENS = 32
VIDEO_TOKENS = 258 + AUDIO_TOKENS
LOW_VIDEO_TOKENS = 70 + AUDIO_TOKENS
#: No sound is long enough to matter in a smaller file.
PROBE_MIN_BYTES = 5 * request_limits.MB

TOO_LONG = "they are too long for the model, even at a low resolution"
TOO_BIG = "Google takes at most 2 GB per file"
UNKNOWN_FORMAT = "Google does not read this video format"
NO_UPLOADS = (
    f"Vertex AI takes at most {stt_models.REQUEST_MAX_BYTES // request_limits.MB} MB"
    " per request. Google AI Studio takes larger videos (/provider)"
)
UPLOAD_FAILED = "the upload to Google failed"


class VideoRefusedError(request_limits.MediaRefused):
    """A video that the model cannot get, and that has no sound either."""

    def __init__(self, reason: str):
        super().__init__(
            f"I cannot transcribe this video: it has no sound, and {reason}."
        )


@dataclass(frozen=True)
class MediaPlan:
    attachments: list
    #: Whether the files go through the Files API.
    upload: bool = False
    low_resolution: bool = False
    #: Why the model gets only the sound of a video, for the user.
    unseen: Optional[str] = None


def is_video(attachment) -> bool:
    return stt_models.mime_type(attachment).startswith("video/")


async def _seconds(attachment) -> float:
    if not (
        attachment.path
        and stt_models.has_sound(attachment)
        and stt_models.file_size(attachment) >= PROBE_MIN_BYTES
    ):
        return 0
    return await ffmpeg.duration(attachment.path) or 0


class _Files:
    """The files of one request while they are being planned."""

    def __init__(self, attachments, *, folder: Union[str, Path]):
        self.attachments = list(attachments)
        self.folder = Path(folder)
        self.seconds = [0.0] * len(self.attachments)
        self.unseen: Optional[str] = None

    async def measure(self) -> None:
        self.seconds = [await _seconds(each) for each in self.attachments]

    def tokens(self, *, video_rate: int) -> float:
        return sum(
            seconds * (video_rate if is_video(attachment) else AUDIO_TOKENS)
            for attachment, seconds in zip(self.attachments, self.seconds)
        )

    async def hear(self, index: int, reason: str) -> None:
        """Replaces the file at INDEX by its sound."""
        attachment = self.attachments[index]
        target = self.folder / f"{index}_sound.ogg"
        video = is_video(attachment)
        if not await stt_models.to_ogg_opus(Path(attachment.path), target):
            raise VideoRefusedError(reason)
        self.attachments[index] = llm.Attachment(path=str(target), type="audio/ogg")
        if video:
            self.unseen = self.unseen or reason

    async def fit_context(self) -> bool:
        """Makes the files fit the context; returns whether at low resolution."""
        if self.tokens(video_rate=VIDEO_TOKENS) <= CONTEXT_TOKENS:
            return False
        while self.tokens(video_rate=LOW_VIDEO_TOKENS) > CONTEXT_TOKENS:
            videos = [i for i, each in enumerate(self.attachments) if is_video(each)]
            if not videos:
                break
            await self.hear(max(videos, key=lambda i: self.seconds[i]), TOO_LONG)
        return True

    async def fit_uploads(self) -> None:
        """Replaces what the Files API does not take."""
        for index, attachment in enumerate(self.attachments):
            mime_type = gemini_files.file_type(stt_models.mime_type(attachment))
            if not stt_models.has_sound(attachment):
                continue
            if stt_models.file_size(attachment) > gemini_files.FILE_MAX_BYTES:
                await self.hear(index, TOO_BIG)
            elif mime_type not in gemini_files.VIDEO_TYPES | gemini_files.AUDIO_TYPES:
                await self.hear(index, UNKNOWN_FORMAT)


async def plan(attachments, *, folder: Union[str, Path], uploads: bool) -> MediaPlan:
    """How to send ATTACHMENTS to a Gemini model that sees video.

    UPLOADS is whether the provider has the Files API. Sound taken from videos is
    written to FOLDER. Raises `request_limits.MediaRefused` for the user.
    """
    files = _Files(attachments, folder=folder)
    await files.measure()
    low_resolution = await files.fit_context()
    upload = False
    if stt_models.total_size(files.attachments) > stt_models.REQUEST_MAX_BYTES:
        if uploads:
            await files.fit_uploads()
            total = stt_models.total_size(files.attachments)
            upload = total > stt_models.REQUEST_MAX_BYTES
        else:
            return await sound_plan(
                files.attachments,
                folder=folder,
                reason=files.unseen or NO_UPLOADS,
                low_resolution=low_resolution,
                unseen=files.unseen,
            )
    return MediaPlan(
        attachments=files.attachments,
        upload=upload,
        low_resolution=low_resolution,
        unseen=files.unseen,
    )


async def sound_plan(
    attachments,
    *,
    folder: Union[str, Path],
    reason: str,
    low_resolution: bool = False,
    unseen: Optional[str] = None,
) -> MediaPlan:
    """ATTACHMENTS in one request, the largest as sound if need be, for REASON."""
    fitted = await stt_models.fit_request(
        attachments, folder=folder, max_bytes=stt_models.REQUEST_MAX_BYTES
    )
    return MediaPlan(
        attachments=fitted.attachments,
        low_resolution=low_resolution,
        unseen=reason if fitted.unseen_video else unseen,
    )


async def videos_on_disk_plan(attachments, *, folder: Union[str, Path]) -> MediaPlan:
    """ATTACHMENTS for a model that reads the videos from here (`gpt_video`).

    Only the other files travel in the request, the largest as less sound.
    """
    files = list(attachments)
    others = [i for i, each in enumerate(files) if not (is_video(each) and each.path)]
    fitted = await sound_plan([files[i] for i in others], folder=folder, reason="")
    for index, attachment in zip(others, fitted.attachments):
        files[index] = attachment
    return MediaPlan(attachments=files)


def local_files(attachments) -> list:
    """ATTACHMENTS for `gemini_files.uploaded`."""
    return [
        gemini_files.LocalFile(
            path=attachment.path,
            mime_type=gemini_files.file_type(stt_models.mime_type(attachment))
            or "application/octet-stream",
        )
        for attachment in attachments
    ]
