"""What a Gemini model gets of a large or long video (`uniborg/stt_media.py`)."""

import asyncio
import os
from unittest.mock import AsyncMock, Mock, patch
import uuid

import llm
import pytest

import test_stt
from uniborg import (
    ffmpeg,
    gemini_files,
    request_limits,
    stt_media,
    stt_models,
    stt_providers,
    util,
)

stt = test_stt.stt
MB = request_limits.MB
HOUR = 3600


@pytest.fixture
def media(tmp_path, monkeypatch):
    """Makes files of a stated size and length; ffmpeg is faked."""
    lengths, silent = {}, set()

    def make(name, *, size, hours=0.0, mime_type="video/mp4", sound=True):
        path = tmp_path / name
        with open(path, "wb") as file:
            file.truncate(size)
        lengths[str(path)] = hours * HOUR
        if not sound:
            silent.add(str(path))
        return llm.Attachment(path=str(path), type=mime_type)

    async def duration(path, **options):
        return lengths[str(path)]

    async def to_ogg_opus(source, target, **options):
        if str(source) in silent:
            return False
        target.write_bytes(b"sound")
        return True

    monkeypatch.setattr(ffmpeg, "duration", duration)
    monkeypatch.setattr(stt_models, "to_ogg_opus", to_ogg_opus)
    return make


def _plan(*attachments, tmp_path, uploads=True):
    return asyncio.run(stt_media.plan(attachments, folder=tmp_path, uploads=uploads))


def test_a_small_video_goes_inside_the_request(media, tmp_path):
    video = media("a.mp4", size=60 * MB, hours=0.5)
    for uploads in (True, False):
        plan = _plan(video, tmp_path=tmp_path, uploads=uploads)
        assert plan == stt_media.MediaPlan(attachments=[video])


@pytest.mark.parametrize("size", [71 * MB, 2000 * 1024**2])
def test_a_large_video_is_uploaded_whole(media, tmp_path, size):
    video = media("a.mp4", size=size, hours=0.5)
    plan = _plan(video, tmp_path=tmp_path)
    assert plan == stt_media.MediaPlan(attachments=[video], upload=True)


@pytest.mark.parametrize(
    "hours, low, heard", [(0.9, False, False), (2.5, True, False), (3, True, True)]
)
def test_a_long_video_gets_a_low_resolution_and_then_only_sound(
    media, tmp_path, hours, low, heard
):
    video = media("a.mp4", size=300 * MB, hours=hours)
    plan = _plan(video, tmp_path=tmp_path)
    assert plan.low_resolution is low
    assert plan.unseen == (stt_media.TOO_LONG if heard else None)
    assert plan.upload is not heard
    assert (plan.attachments == [video]) is not heard


def test_only_the_longest_video_loses_its_picture(media, tmp_path):
    short = media("a.mp4", size=100 * MB, hours=1)
    long = media("b.mp4", size=100 * MB, hours=2.5)
    plan = _plan(short, long, tmp_path=tmp_path)
    assert plan.attachments[0] is short
    assert plan.attachments[1].type == "audio/ogg"
    assert plan.upload and plan.unseen == stt_media.TOO_LONG


@pytest.mark.parametrize(
    "options, reason",
    [
        (dict(size=2 * 1024**3 + 1), stt_media.TOO_BIG),
        (dict(size=100 * MB, mime_type="video/x-matroska"), stt_media.UNKNOWN_FORMAT),
    ],
)
def test_what_google_does_not_take_is_heard(media, tmp_path, options, reason):
    plan = _plan(media("a", **options), tmp_path=tmp_path)
    assert (plan.unseen, plan.upload) == (reason, False)
    with pytest.raises(stt_media.VideoRefusedError, match="no sound"):
        _plan(media("b", sound=False, **options), tmp_path=tmp_path)


def test_without_uploads_a_large_video_is_heard(media, tmp_path):
    video = media("a.mp4", size=71 * MB)
    plan = _plan(video, tmp_path=tmp_path, uploads=False)
    assert (plan.unseen, plan.upload) == (stt_media.NO_UPLOADS, False)


def test_large_sound_is_uploaded_without_a_note(media, tmp_path):
    sound = media("a.mp3", size=100 * MB, hours=2, mime_type="audio/mpeg")
    plan = _plan(sound, tmp_path=tmp_path)
    assert plan == stt_media.MediaPlan(attachments=[sound], upload=True)
    odd = media("b.wma", size=100 * MB, hours=2, mime_type="audio/x-ms-wma")
    plan = _plan(odd, tmp_path=tmp_path)
    assert (plan.unseen, plan.attachments[0].type) == (None, "audio/ogg")


def _transcribe(attachments, *, provider="gemini", model=None, uploaded=None):
    """Runs a job; returns its text and what `_transcribe_with_retry` was given."""
    model = model or "gemini/gemini-flash-latest"
    answer = stt.SttAnswer(model_name=model, raw='{"transcription": "hi"}')
    retry = AsyncMock(return_value=answer)
    job = stt.SttJob(
        models=[model], api_key="key", attachments=attachments, provider=provider
    )
    with patch.object(stt, "_transcribe_with_retry", retry), patch.object(
        gemini_files, "uploaded", uploaded or Mock(side_effect=AssertionError)
    ), patch.object(stt.llm_util, "create_genai_client"), patch.object(
        stt.llm_util, "get_proxy_config_or_error", return_value=(None, None)
    ):
        result = asyncio.run(stt.run_stt_job(job, user_id=1, status_message=None))
    return result.text, retry.await_args.kwargs


class _Uploaded:
    """`gemini_files.uploaded`, noting whether its files are still there."""

    def __init__(self, *, error=None):
        self.error, self.files, self.deleted = error, None, False

    def __call__(self, files, *, client):
        self.files = files
        return self

    async def __aenter__(self):
        if self.error:
            raise self.error
        return [gemini_files.UploadedFile("uri", each.mime_type) for each in self.files]

    async def __aexit__(self, *exc_info):
        self.deleted = True


def test_the_model_gets_the_uploaded_video(media):
    uploaded = _Uploaded()
    text, given = _transcribe([media("a.mp4", size=100 * MB)], uploaded=uploaded)
    assert given["uploads"] == (gemini_files.UploadedFile("uri", "video/mp4"),)
    assert uploaded.deleted
    assert "only used the sound" not in text


def test_after_a_failed_upload_the_model_hears_the_video(media):
    uploaded = _Uploaded(error=gemini_files.UploadError("x"))
    text, given = _transcribe([media("a.mp4", size=100 * MB)], uploaded=uploaded)
    assert not given["uploads"]
    assert given["attachments"][0].type == "audio/ogg"
    assert stt.unseen_video_note(stt_media.UPLOAD_FAILED) in text


def test_a_speech_model_says_that_it_takes_only_sound(media):
    video, sound = media("a.mp4", size=MB), media(
        "b.ogg", size=MB, mime_type="audio/ogg"
    )
    speech = "gemini/gemini-3.5-transcribe"
    assert "3.5 Transcribe takes only sound" in _transcribe([video], model=speech)[0]
    assert "takes only sound" not in _transcribe([sound], model=speech)[0]


def test_the_request_names_the_uploads_and_the_resolution():
    post = AsyncMock(
        return_value={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
    )

    def ask(**options):
        with patch.object(stt_providers, "_post", post):
            asyncio.run(
                stt_providers.transcribe_google(
                    model="gemini/m",
                    attachments=[llm.Attachment(content=b"x", type="video/mp4")],
                    key="key",
                    prompt="p",
                    schema=stt.TranscriptionResult,
                    provider="gemini",
                    **options,
                )
            )
        body = post.await_args.args[4]
        return body["contents"][0]["parts"][1:], body["generationConfig"]

    parts, config = ask(
        uploads=[gemini_files.UploadedFile("uri", "video/mp4")], low_resolution=True
    )
    assert parts == [{"fileData": {"mimeType": "video/mp4", "fileUri": "uri"}}]
    assert config["mediaResolution"] == "MEDIA_RESOLUTION_LOW"
    parts, config = ask()
    assert "inlineData" in parts[0] and "mediaResolution" not in config
    assert post.await_args.args[0] == "gemini"


def test_a_killed_runs_downloads_are_deleted_and_nothing_else(tmp_path):
    old, new = tmp_path / str(uuid.uuid4()), tmp_path / str(uuid.uuid4())
    other, odd = tmp_path / "kept", tmp_path / "a-b-c-d-e"
    for folder in (old, new, other, odd):
        folder.mkdir()
        (folder / "file").write_bytes(b"x")
        if folder is not new:
            os.utime(folder, (1, 1))
    assert util.remove_abandoned_downloads(folder=tmp_path) == [old.name]
    assert not old.exists()
    assert all(folder.exists() for folder in (new, other, odd))
    with patch.dict(os.environ):
        os.environ.pop("borg_run_dir", None)
        assert util.remove_abandoned_downloads() == []
