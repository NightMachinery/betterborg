"""Videos for GPT: what the model asks for is cut out of the bot's own file.

ffmpeg is real; OpenAI is faked, one list of output items per request.
"""

import asyncio
import base64
import io
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import openai
from PIL import Image, ImageChops, ImageStat
import pytest

from test_gpt_audio import _astra_at
from uniborg import (
    codex_util,
    ffmpeg,
    gpt_video,
    openai_providers,
    stt_media,
    stt_providers,
)
from uniborg.constants import GPT_ASTRA

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg is not installed"
)

REASONING = {
    "type": "reasoning",
    "id": "rs_1",
    "summary": [],
    "encrypted_content": "synthetic",
}


def _make(path, *options, size="320x180"):
    subprocess.run(
        [
            *("ffmpeg", "-loglevel", "error", "-y"),
            *("-f", "lavfi", "-i", f"testsrc=duration=4:size={size}:rate=10"),
            *("-f", "lavfi", "-i", "sine=duration=4"),
            *options,
            str(path),
        ],
        check=True,
    )
    return path


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    return _make(tmp_path_factory.mktemp("clip") / "clip.mp4", "-shortest")


@pytest.fixture(scope="module")
def silent_clip(tmp_path_factory):
    return _make(tmp_path_factory.mktemp("clip") / "silent.mp4", "-map", "0:v")


def _call(kind="video_read_call", **fields):
    call = {
        "type": kind,
        "id": "call",
        "call_id": "call_1",
        "video_id": "video-1",
        "status": "completed",
    }
    if kind == "video_read_call":
        call |= {
            "start_seconds": 1,
            "end_seconds": 3,
            "modalities": ["frames", "audio"],
            "frames": {"fps": 2, "size": {"width": 160, "height": 90}},
        }
    return call | fields


def _message(text):
    return {
        "type": "message",
        "id": "msg",
        "content": [{"type": "output_text", "text": text}],
    }


class _Stream:
    def __init__(self, items, *, listed):
        self._events = [
            {"type": "response.output_item.done", "item": item, "output_index": n}
            for n, item in enumerate(items)
        ]
        response = {
            "status": "completed",
            "output": items if listed else [],
            "usage": {"input_tokens": 10, "output_tokens": 1},
        }
        self._events.append({"type": "response.completed", "response": response})

    async def __aiter__(self):
        for event in self._events:
            yield event

    async def close(self):
        pass


def _refusal(status=400):
    import httpx

    response = httpx.Response(status, request=httpx.Request("POST", "https://x.test"))
    return openai.APIStatusError("Unknown tool", response=response, body=None)


def _ask(messages, rounds, *, listed=True, **options):
    """The response of `stream_codex_response`, and the requests it sent."""
    requests, rounds = [], iter(rounds)

    async def create(**kwargs):
        requests.append(kwargs)
        items = next(rounds)
        if isinstance(items, Exception):
            raise items
        return _Stream(items, listed=listed)

    client = SimpleNamespace(
        responses=SimpleNamespace(create=create), close=AsyncMock(), base_url=None
    )

    async def main():
        return await codex_util.stream_codex_response(
            event=None,
            response_message=None,
            model=openai_providers.backend_model(GPT_ASTRA, openai_providers.OPENAI),
            messages=messages,
            **{"api_key": "synthetic", **options},
        )

    with _astra_at("gpt-6.3-astra"), patch.object(
        codex_util, "_create_async_client", AsyncMock(return_value=client)
    ):
        return asyncio.run(main()), requests


def _user(*parts):
    return [{"role": "user", "content": list(parts)}]


def _image(frame):
    data = base64.b64decode(frame["image_url"].removeprefix("data:image/jpeg;base64,"))
    return Image.open(io.BytesIO(data))


@pytest.mark.parametrize("listed", [True, False])
def test_the_model_gets_the_frames_it_asks_for(clip, listed):
    response, requests = _ask(
        _user(
            gpt_video.local_part(clip, look=True),
            {"type": "text", "text": "What is it?"},
        ),
        [
            [REASONING, _call("video_metadata_call")],
            [_message("Let me look."), _call()],
            [_message("A test picture.")],
        ],
        listed=listed,
    )
    assert response.text == "A test picture."
    assert response.unseen_video is None
    assert response.usage.input_tokens == 30

    first, second, third = [request["input"] for request in requests]
    for request in requests:
        assert request["tools"] == [{"type": "video_read", "execution": "client"}]
        assert request["store"] is False
        assert request["include"] == ["reasoning.encrypted_content"]
        assert str(clip) not in str(request)
    reference, about, sound, question = first[0]["content"]
    assert reference == {
        "type": "input_video_reference",
        "execution": "client",
        "video_id": "video-1",
    }
    assert "0:04" in about["text"] and "frames only" in about["text"]
    assert about["text"].endswith(gpt_video.LOOK)
    assert sound["type"] == "input_audio"
    assert sound["audio_url"].startswith("data:audio/ogg;base64,")
    assert question["text"] == "What is it?"

    assert second[: len(first) + 2] == [*first, REASONING, _call("video_metadata_call")]
    metadata = second[-1]
    assert metadata["type"] == "video_metadata_call_output"
    assert metadata["call_id"] == "call_1"
    assert metadata["output"] | {"duration_seconds": 4} == {
        "duration_seconds": 4,
        "width": 320,
        "height": 180,
        "source_fps": 10,
        "has_audio": False,
    }

    assert third[len(second) + 1] == _call(execution="client")
    read = third[-1]
    assert read["type"] == "video_read_call_output" and read["status"] == "completed"
    assert "audio" not in read["output"]
    frames = read["output"]["frames"]
    assert [each["timestamp_seconds"] for each in frames] == [1, 1.5, 2, 2.5]
    assert {_image(each).size for each in frames} == {(160, 90)}
    assert len({each["image_url"] for each in frames}) == 4


def test_a_video_inside_a_chat_message_works_too(clip):
    url = "data:video/mp4;base64," + base64.b64encode(clip.read_bytes()).decode()
    response, requests = _ask(
        _user({"type": "image_url", "image_url": {"url": url}}),
        [[_call()], [_message("Seen.")]],
    )
    assert response.text == "Seen."
    assert len(requests[1]["input"][-1]["output"]["frames"]) == 4
    assert "data:video" not in str(requests)


def test_a_backend_that_refuses_the_video_gets_its_sound(clip):
    response, requests = _ask(
        _user(gpt_video.local_part(clip)), [_refusal(), [_message("Only heard.")]]
    )
    assert response.text == "Only heard."
    assert response.unseen_video == gpt_video.REFUSED
    assert not response.silent_video
    assert "tools" not in requests[1] and "include" not in requests[1]
    note, sound = requests[1]["input"][0]["content"]
    assert "cannot see" in note["text"] and sound["type"] == "input_audio"


@pytest.mark.parametrize("status", [401, 429, 500])
def test_other_failures_are_not_repeated(clip, status):
    with pytest.raises(codex_util.CodexStreamError):
        _ask(
            _user(gpt_video.local_part(clip)),
            [_refusal(status)],
        )


def test_a_model_without_the_tool_gets_the_sound(clip):
    with patch.object(codex_util, "sees_video", return_value=False):
        response, (request,) = _ask(
            _user(gpt_video.local_part(clip)), [[_message("Heard.")]]
        )
    assert response.unseen_video == gpt_video.MODEL_WITHOUT_VIDEO
    assert "input_video_reference" not in str(request)
    assert "input_audio" in str(request)


def test_a_subscription_is_not_offered_the_tool(clip):
    """Neither the shared Codex accounts nor a user's own ChatGPT plan."""
    response, (request,) = _ask(
        _user(gpt_video.local_part(clip, look=True)),
        [[_message("Heard.")]],
        api_key=None,
    )
    assert response.unseen_video == gpt_video.SUBSCRIPTION_WITHOUT_VIDEO
    assert "video_read" not in str(request) and "tools" not in request
    assert "input_audio" in str(request)


def test_a_model_that_never_answers_is_stopped(clip):
    rounds = [[_call()] for _ in range(gpt_video.MAX_ROUNDS + 1)]
    response, requests = _ask(
        _user(gpt_video.local_part(clip)), [*rounds, [_message("Heard.")]]
    )
    assert response.unseen_video == gpt_video.REFUSED
    outputs = [request["input"][-1].get("output") for request in requests[1:-1]]
    assert outputs[gpt_video.MAX_READS] == gpt_video.NO_MORE


def _read(path, *calls, **video):
    async def main():
        info = await ffmpeg.video_info(path)
        reader = gpt_video.Reader(
            {"video-1": gpt_video.Video(path, info, **video)}, folder=path.parent
        )
        return [(await reader.answer(call))["output"] for call in calls]

    return asyncio.run(main())


@pytest.mark.parametrize(
    "fields, answer",
    [
        ({"video_id": "/etc/passwd"}, "no video with this id"),
        ({"start_seconds": 9, "end_seconds": 12}, "inside the video, which lasts 4.0"),
        ({"start_seconds": "0; rm", "end_seconds": 2}, "the start as a number"),
        ({"start_seconds": float("nan")}, "the start as a number"),
        ({"frames": {"fps": 0}}, "frame rate above 0"),
        ({"frames": None}, "the frame rate as a number"),
        ({"frames": {"fps": 1, "size": {"width": 9000, "height": 9}}}, "at most 2048"),
        (
            {
                "frames": {
                    "fps": 1,
                    "crop": {"x": 300, "y": 0, "width": 99, "height": 9},
                }
            },
            "inside the 320x180 picture",
        ),
        ({"modalities": ["audio"]}, "sound is already in the message"),
    ],
)
def test_a_read_that_cannot_be_served_is_explained(clip, fields, answer):
    (output,) = _read(clip, _call(**fields))
    assert answer in output
    assert str(clip) not in output


def test_the_frames_of_a_request_are_limited(clip):
    with patch.object(gpt_video, "READ_MAX_FRAMES", 5), patch.object(
        gpt_video, "MAX_FRAMES", 6
    ):
        many, four, rest, nothing = _read(
            clip,
            _call(frames={"fps": 10}),
            _call(),
            _call(frames={"fps": 1}),
            _call(),
        )
    assert "20 frames; at most 5" in many
    assert len(four["frames"]) == 4 and len(rest["frames"]) == 2
    assert nothing == gpt_video.NO_MORE

    with patch.object(gpt_video, "MAX_BYTES", 100):
        assert "too much for one request" in _read(clip, _call())[0]


def test_a_crop_and_a_size_of_our_choice(clip):
    crop = {"x": 160, "y": 0, "width": 160, "height": 180}
    ((output),) = _read(clip, _call(frames={"fps": 1, "crop": crop}))
    assert {_image(each).size for each in output["frames"]} == {(160, 180)}


def test_frames_far_apart_are_looked_up_one_by_one(clip):
    with patch.object(gpt_video, "SEEK_GAP_SECONDS", 0.5):
        (output,) = _read(clip, _call(frames={"fps": 1}))
    assert [each["timestamp_seconds"] for each in output["frames"]] == [1, 2]


def test_a_long_video_is_heard_in_parts(clip):
    with patch.object(gpt_video, "SOUND_MAX_SECONDS", 3):
        response, requests = _ask(
            _user(gpt_video.local_part(clip)),
            [
                [_call("video_metadata_call")],
                [_call(modalities=["audio"], frames=None)],
                [_call(modalities=["audio"], frames=None)],
                [_message("Heard a part.")],
            ],
        )
    assert "input_audio" not in str(requests[0]["input"])
    assert requests[1]["input"][-1]["output"]["has_audio"] is True
    sound = requests[2]["input"][-1]["output"]["audio"]
    assert sound["start_seconds"] == 1
    assert sound["audio_url"].startswith("data:audio/mp4;base64,")
    assert "At most 1 s of sound" in requests[3]["input"][-1]["output"]


def test_a_turned_video_has_the_size_it_is_shown_in(clip, tmp_path):
    turned = tmp_path / "turned.mp4"
    subprocess.run(
        [
            *("ffmpeg", "-loglevel", "error", "-display_rotation", "90"),
            *("-i", str(clip), "-c", "copy", str(turned)),
        ],
        check=True,
    )
    info = asyncio.run(ffmpeg.video_info(turned))
    assert (info.width, info.height, info.has_audio) == (180, 320, True)
    (output,) = _read(turned, _call(frames={"fps": 1}))
    assert {_image(each).size for each in output["frames"]} == {(180, 320)}


def test_the_chat_is_told_what_was_missed():
    reason = gpt_video.SUBSCRIPTION_WITHOUT_VIDEO
    heard = gpt_video.unseen_note(reason, silent=False)
    assert "only heard the sound" in heard and "OpenAI API key" in heard
    assert "left out" in gpt_video.unseen_note(reason, silent=True)


def test_the_chat_takes_videos_for_astra():
    from uniborg.constants import GPT_SOL

    with _astra_at("gpt-6.3-astra"):
        assert codex_util.sees_video(GPT_ASTRA)
        assert not codex_util.sees_video(GPT_SOL)
    with _astra_at("gpt-6.2-astra"):
        assert not codex_util.sees_video(GPT_ASTRA)


def test_a_stretched_video_is_cropped_as_it_is_shown(tmp_path):
    path = _make(tmp_path / "wide.mp4", "-vf", "setsar=2/1", "-shortest")
    crop = {"x": 320, "y": 0, "width": 320, "height": 180}
    whole, part = _read(
        path, _call(frames={"fps": 1}), _call(frames={"fps": 1, "crop": crop})
    )
    assert _image(whole["frames"][0]).size == (640, 180)
    right = _image(part["frames"][0])
    assert right.size == (320, 180)
    expected = _image(whole["frames"][0]).crop((320, 0, 640, 180))
    difference = ImageChops.difference(right, expected).convert("L")
    assert ImageStat.Stat(difference).mean[0] < 8


@pytest.mark.parametrize(
    "size, options",
    [
        ("320x180", ("-vf", "setsar=16/1")),
        ("320x180", ("-vf", "setsar=1/16")),
        ("2048x180", ("-vf", "setsar=5/1")),
        ("4096x2320", ()),
    ],
)
def test_a_video_of_extreme_size_or_shape_is_only_heard(tmp_path, size, options):
    path = _make(tmp_path / "huge.mp4", *options, "-t", "0.5", size=size)
    response, (request,) = _ask(
        _user(gpt_video.local_part(path)), [[_message("Heard.")]]
    )
    assert response.unseen_video == gpt_video.UNREADABLE
    assert not response.silent_video
    assert "input_audio" in str(request) and "tools" not in request


def test_a_picture_larger_than_the_file_claims_is_not_decoded(tmp_path):
    path = _make(tmp_path / "liar.mp4", "-t", "0.5", size="4096x2320")
    claimed = ffmpeg.VideoInfo(
        seconds=0.5, width=320, height=180, fps=10, has_audio=True
    )

    async def main():
        reader = gpt_video.Reader(
            {"video-1": gpt_video.Video(path, claimed)}, folder=tmp_path
        )
        return (await reader.answer(_call(start_seconds=0, end_seconds=0.5)))["output"]

    assert isinstance(asyncio.run(main()), str)


# --- Transcribe ---


def _attachment(path, mime_type="video/mp4"):
    return SimpleNamespace(
        path=str(path), type=mime_type, resolve_type=lambda: mime_type
    )


def _transcribe(path, response):
    sent = {}

    async def stream(**kwargs):
        sent.update(kwargs)
        return response

    route = stt_providers.GptRoute(GPT_ASTRA, openai_providers.CODEX)
    with _astra_at("gpt-6.3-astra"), patch.object(
        codex_util, "stream_codex_response", stream
    ):
        transcript = asyncio.run(
            stt_providers.transcribe_gpt(
                route=route,
                user_id=1,
                attachments=[_attachment(path)],
                prompt="Transcribe.",
                schema=SimpleNamespace(model_json_schema=dict),
                quota=openai_providers.QuotaMemory(get_redis=None),
            )
        )
    return transcript, sent


def test_transcribe_sends_the_video_and_asks_to_look_at_it(clip):
    transcript, sent = _transcribe(clip, codex_util.CodexResponse(text="{}"))
    assert sent["messages"][1]["content"] == [gpt_video.local_part(clip, look=True)]
    assert transcript.unseen_video is None

    unseen = codex_util.CodexResponse(text="{}", unseen_video=gpt_video.REFUSED)
    assert _transcribe(clip, unseen)[0].unseen_video == gpt_video.REFUSED


def test_transcribe_refuses_what_gpt_can_neither_see_nor_hear(silent_clip, clip):
    blind = codex_util.CodexResponse(
        text="{}", unseen_video=gpt_video.REFUSED, silent_video=True
    )
    with pytest.raises(stt_providers.GptTranscriptionError, match="it has no sound"):
        _transcribe(silent_clip, blind)
    with patch.object(gpt_video, "SOUND_MAX_SECONDS", 3), pytest.raises(
        stt_providers.GptTranscriptionError, match="20 minutes"
    ):
        _transcribe(clip, codex_util.CodexResponse(text="{}"))


def test_only_other_files_have_to_fit_the_request(clip, tmp_path):
    sound = tmp_path / "sound.wav"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", str(clip), "-vn", str(sound)], check=True
    )
    files = [_attachment(clip), _attachment(sound, "audio/wav")]
    with patch.object(stt_media.stt_models, "REQUEST_MAX_BYTES", 40_000):
        plan = asyncio.run(stt_media.videos_on_disk_plan(files, folder=tmp_path))
    assert plan.attachments[0] is files[0]
    assert Path(plan.attachments[1].path).suffix == ".ogg"
