"""Large files of a transcription without uploads: sound, one request at a time."""

import asyncio
from pathlib import Path
import shutil
import subprocess
from unittest.mock import AsyncMock, patch

import llm
import pytest

import test_stt
from uniborg import ffmpeg, llm_util, request_limits, stt_media, stt_models

stt = test_stt.stt
needs_ffmpeg = pytest.mark.skipif(
    not shutil.which("ffmpeg"), reason="ffmpeg is not installed"
)


def _make(path, *options):
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", *options, str(path)], check=True
    )
    return llm.Attachment(path=str(path), type=None)


def _sound(path, seconds):
    return _make(path, "-f", "lavfi", "-i", f"sine=duration={seconds}")


def test_files_are_named_and_not_read(tmp_path):
    for name in ("a.OGG", "b.mp4", "c.png"):
        (tmp_path / name).write_bytes(b"x" * 10)
    found = llm_util.create_attachments_from_dir(tmp_path)
    assert {Path(a.path).name: a.type for a in found} == {
        "a.OGG": "audio/ogg",
        "b.mp4": "video/mp4",
        "c.png": None,
    }
    assert all(a.content is None for a in found)
    assert stt_models.total_size(found) == 30


@needs_ffmpeg
def test_the_largest_files_become_sound_until_all_fit(tmp_path):
    video = _make(
        tmp_path / "a.mkv",
        *("-f", "lavfi", "-i", "testsrc=duration=5:size=320x240"),
        *("-f", "lavfi", "-i", "sine=duration=5", "-c:v", "mjpeg"),
    )
    small = _sound(tmp_path / "b.wav", 1)
    fitted = asyncio.run(
        stt_models.fit_request([small, video], folder=tmp_path, max_bytes=200_000)
    )
    assert fitted.unseen_video
    assert fitted.attachments[0] is small
    assert fitted.attachments[1].type == "audio/ogg"
    assert stt_models.total_size(fitted.attachments) <= 200_000

    same = asyncio.run(stt_models.fit_request([small], folder=tmp_path))
    assert same.attachments == [small] and not same.unseen_video


@needs_ffmpeg
def test_long_sound_is_made_smaller_again(tmp_path):
    sound = _sound(tmp_path / "a.wav", 60)
    fitted = asyncio.run(
        stt_models.fit_request([sound], folder=tmp_path, max_bytes=150_000)
    )
    assert not fitted.unseen_video
    assert "12k" in fitted.attachments[0].path
    with pytest.raises(stt_models.FilesTooLargeError):
        asyncio.run(stt_models.fit_request([sound], folder=tmp_path, max_bytes=100))


def test_what_has_no_sound_cannot_be_made_smaller(tmp_path):
    image = tmp_path / "a.png"
    image.write_bytes(b"x" * 100)
    with pytest.raises(stt_models.FilesTooLargeError):
        asyncio.run(
            stt_models.fit_request(
                [llm.Attachment(path=str(image), type="image/png")],
                folder=tmp_path,
                max_bytes=10,
            )
        )


def _job(size):
    return stt.SttJob(
        models=["m"],
        api_key="key",
        attachments=[llm.Attachment(content=b"x" * size, type="audio/ogg")],
    )


@pytest.mark.parametrize("size, together", [(20, 1), (5, 2)])
def test_one_large_request_runs_at_a_time(size, together):
    running, seen = [], []

    async def run(job, **kwargs):
        running.append(1)
        seen.append(len(running))
        await asyncio.sleep(0.01)
        running.pop()
        return stt.Transcription(text="", raw="")

    async def main():
        with patch.object(stt, "_LARGE_REQUESTS", asyncio.Semaphore(1)):
            await asyncio.gather(
                *(
                    stt.run_stt_job(_job(size), user_id=user, status_message=None)
                    for user in (1, 2)
                )
            )

    with patch.object(stt, "_run_fitted_stt_job", run), patch.object(
        stt, "LARGE_REQUEST_BYTES", 10
    ):
        asyncio.run(main())
    assert max(seen) == together


def test_the_transcript_says_that_a_video_was_only_heard():
    job = _job(20)
    job.provider = "vertex"
    job.attachments[0].type = "video/mp4"
    heard = llm.Attachment(content=b"x", type="audio/ogg")
    fitted = stt_models.FittedFiles(attachments=[heard], unseen_video=True)
    run = AsyncMock(return_value=stt.Transcription(text="hello", raw=""))
    with patch.object(stt_models, "REQUEST_MAX_BYTES", 10), patch.object(
        stt_models, "fit_request", AsyncMock(return_value=fitted)
    ), patch.object(stt, "_run_fitted_stt_job", run):
        result = asyncio.run(stt.run_stt_job(job, user_id=1, status_message=None))
    assert run.await_args.args[0].attachments == [heard]
    note = stt.unseen_video_note(stt_media.NO_UPLOADS)
    assert "Vertex AI takes at most 70 MB" in note
    assert result.text == f"hello\n\n__{note}__"

    error = stt_models.FilesTooLargeError(limit=70 * request_limits.MB)
    with patch.object(stt_models, "REQUEST_MAX_BYTES", 10), patch.object(
        stt_models, "fit_request", AsyncMock(side_effect=error)
    ), pytest.raises(stt.SttRequestError, match="70 MB"):
        asyncio.run(stt.run_stt_job(job, user_id=1, status_message=None))


def test_a_user_has_one_conversion_at_a_time():
    running, most = {}, {}

    class _Process:
        returncode = 0

        def __init__(self, user):
            self.user = user

        async def communicate(self):
            running[self.user] = running.get(self.user, 0) + 1
            most[self.user] = max(most.get(self.user, 0), running[self.user])
            await asyncio.sleep(0.01)
            running[self.user] -= 1
            return b"", b""

    async def start(*args, **kwargs):
        return _Process(ffmpeg._user.get())

    async def convert(user):
        with ffmpeg.for_user(user):
            await ffmpeg.convert("a", "b")

    async def main():
        with patch.object(ffmpeg, "_SLOTS", asyncio.Semaphore(9)):
            await asyncio.gather(
                *(convert(user) for user in (1, 1, 2)),
                *(ffmpeg.convert("a", "b") for _ in range(2)),
            )

    with patch.object(asyncio, "create_subprocess_exec", start):
        asyncio.run(main())
    assert most == {1: 1, 2: 1, None: 2}
