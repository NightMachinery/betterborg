import asyncio
from pathlib import Path
import shutil
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from telethon.tl import types

from test_llm_chat_guest import plugin
from uniborg import lesson_speech, media_store, tg_format, tg_raw, tts_util
from uniborg.lesson_speech import MODELS, Speech, SpeechUnavailable, Speed, Voice

ANSWER = """**Das Mädchen hat süße Füße.**

| Das Mädchen | hat | süße | Füße |
|:-:|:-:|:-:|:-:|
| das ˈmɛːtçən | hat | ˈzyːsə | ˈfyːsə |
| the girl | has | cute | feet |

The girl has cute feet.

**The forms of the article**

| der | die | das |
|:-:|:-:|:-:|
| masculine | feminine | neuter |

- **Meaning:** *süß* [zyːs] means “cute”.

**Ich gehe heute mit meiner Schwester nach Hause.**

| Ich | gehe | heute | mit | meiner Schwester |
|:-:|:-:|:-:|:-:|:-:|
| ɪç | ˈɡeːə | ˈhɔʏ̯tə | mɪt | ˈmaɪ̯nɐ ˈʃvɛstɐ |
| I | go | today | with | my sister |

| nach Hause |
|:-:|
| naːx ˈhaʊ̯zə |
| home |

**Das Mädchen hat süße Füße.**

| Das Mädchen | hat | süße | Füße |
|:-:|:-:|:-:|:-:|

**Your turn:** Say it again."""
SENTENCES = [
    "Das Mädchen hat süße Füße.",
    "Ich gehe heute mit meiner Schwester nach Hause.",
]


def test_only_the_lesson_sentences_are_spoken_each_once():
    assert lesson_speech.sentences(ANSWER) == SENTENCES
    assert lesson_speech.sentences(tg_format.classic_markdown(ANSWER)) == SENTENCES
    assert lesson_speech.sentences("**Hallo.**\n\nHello.") == []
    assert lesson_speech.sentences("") == []


@pytest.mark.parametrize("header", [True, False])
def test_the_sentences_are_found_in_the_message_telegram_gives_back(header):
    def cell(text):
        return types.PageTableCell(
            header=header, align_center=True, text=types.TextPlain(text)
        )

    rich = types.RichMessage(
        blocks=[
            types.PageBlockParagraph(types.TextBold(types.TextPlain("Ich gehe."))),
            types.PageBlockTable(
                title=types.TextEmpty(),
                rows=[types.PageTableRow([cell("Ich"), cell("gehe")])],
            ),
            types.PageBlockParagraph(types.TextPlain("I'm going.")),
        ],
        photos=[],
        documents=[],
    )
    text = tg_format.flatten_rich_message(rich)
    assert lesson_speech.sentences(text) == ["Ich gehe."]


class _Refused(Exception):
    def __init__(self, code):
        super().__init__(f"HTTP {code}")
        self.code = code


FREE = Voice("free-key", "gemini")
CLOUD = Voice("cloud-key", "vertex")


@pytest.fixture
def gemini(tmp_path):
    """Fakes the speech requests; `answers` maps (model, key) to an error."""
    calls = []
    answers = {}

    async def generate(text, *, model, api_key, **kwargs):
        calls.append(SimpleNamespace(text=text, model=model, key=api_key, **kwargs))
        error = answers.get((model, api_key))
        if error is not None:
            raise error
        path = tmp_path / f"{len(calls)}.ogg"
        path.write_bytes(f"sound {len(calls)}".encode())
        return str(path)

    store = media_store.MediaStore(tmp_path / "speech.sqlite3")
    with (
        patch.object(tts_util, "generate_tts_audio", generate),
        patch.object(lesson_speech, "store", store),
    ):
        yield SimpleNamespace(calls=calls, answers=answers, folder=tmp_path)


def _speak(*, keys=(FREE, CLOUD), speed=Speed.SLOW, voice="Leda"):
    return asyncio.run(
        lesson_speech.speak(
            SENTENCES,
            speed=speed,
            voice=voice,
            language_code="de-DE",
            keys=keys,
            user_id=1,
        )
    )


def test_a_new_sound_names_the_key_that_made_it(gemini):
    gemini.answers[(MODELS[0], "free-key")] = _Refused(429)
    first, kept = _speak(), _speak()
    assert (first.model, first.spoken_by) == (MODELS[0], CLOUD)
    assert kept.spoken_by is None


def test_a_sound_is_made_once_per_voice_and_speed(gemini):
    first = _speak()
    assert _speak() == first == Speech(b"sound 1")
    (call,) = gemini.calls
    assert call.text == " <short pause>\n".join(SENTENCES)
    assert (call.model, call.key, call.language_code) == (
        MODELS[0],
        "free-key",
        "de-DE",
    )
    assert "slowly" in call.delivery
    assert not list(gemini.folder.glob("*.ogg"))
    _speak(speed=Speed.NORMAL)
    _speak(voice="Puck")
    assert len(gemini.calls) == 3


def test_a_kept_sound_needs_no_key(gemini):
    _speak()
    assert _speak(keys=()).data == b"sound 1"


def test_every_key_is_tried_before_the_lighter_voice(gemini):
    gemini.answers[(MODELS[0], "free-key")] = _Refused(429)
    gemini.answers[(MODELS[0], "cloud-key")] = _Refused(403)
    speech = _speak()
    assert speech.lighter_p
    #: A refused key is not asked again; a used-up one is, on the other model.
    assert [(c.model, c.key) for c in gemini.calls] == [
        (MODELS[0], "free-key"),
        (MODELS[0], "cloud-key"),
        (MODELS[1], "free-key"),
    ]
    assert _speak().lighter_p


@pytest.mark.parametrize(
    "keys, code, words",
    [((), None, "/setGeminiKey"), ((FREE,), 429, "limit"), ((FREE,), 401, "refuses")],
)
def test_the_user_learns_why_there_is_no_sound(gemini, keys, code, words):
    for model in MODELS:
        gemini.answers[(model, "free-key")] = _Refused(code)
    with pytest.raises(SpeechUnavailable, match=words):
        _speak(keys=keys)


def test_other_errors_are_not_taken_for_a_limit(gemini):
    gemini.answers[(MODELS[0], "free-key")] = _Refused(500)
    with pytest.raises(_Refused):
        _speak()


def test_the_length_comes_from_the_last_page():
    page = b"OggS\0\0" + (48000 * 13).to_bytes(8, "little") + b"rest"
    first = b"OggS\0\0" + bytes(8)
    assert Speech(first + page).seconds == 13
    assert Speech(b"no pages").seconds == 0


def _generate(audio, mime_type, **kwargs):
    """What `generate_tts_audio` asks Gemini, and the WAV file it converts."""
    requests, wavs = [], []

    async def generate_content(**request):
        requests.append(request)
        part = SimpleNamespace(
            inline_data=SimpleNamespace(data=audio, mime_type=mime_type)
        )
        return SimpleNamespace(
            candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))]
        )

    async def convert(wav_path, ogg_path, *, lead_in_ms):
        assert bool(lead_in_ms) == ("delivery" in kwargs)
        wavs.append(Path(wav_path).read_bytes())

    models = SimpleNamespace(generate_content=generate_content)
    client = SimpleNamespace(aio=SimpleNamespace(models=models))
    with (
        patch.object(tts_util.llm_util, "create_genai_client", return_value=client),
        patch.object(tts_util, "_convert_wav_to_ogg", convert),
    ):
        path = asyncio.run(
            tts_util.generate_tts_audio(
                "Hallo.", voice="Leda", model="m", api_key="k", user_id=1, **kwargs
            )
        )
    Path(path).unlink()
    return requests[0], wavs[0]


def test_the_style_goes_beside_the_text_and_a_whole_wav_is_kept():
    request, wav = _generate(
        b"RIFFwhole file", "audio/wav", delivery="slowly", language_code="de-DE"
    )
    (part,) = request["contents"][0].parts
    assert (part.text, part.speech_metadata.style) == ("Hallo.", "slowly")
    assert request["config"].speech_config.language_code == "de-DE"
    assert wav == b"RIFFwhole file"


def test_a_silence_comes_before_the_voice(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("needs ffmpeg")
    loud = struct.pack("<24000h", *([20000, -20000] * 12000))
    wav, ogg = tmp_path / "in.wav", tmp_path / "out.ogg"
    wav.write_bytes(tts_util._convert_to_wav(loud, "audio/L16;rate=24000"))
    asyncio.run(tts_util._convert_wav_to_ogg(str(wav), str(ogg)))
    plain = lesson_speech._ogg_samples(ogg.read_bytes())
    asyncio.run(tts_util._convert_wav_to_ogg(str(wav), str(ogg), lead_in_ms=250))
    padded = lesson_speech._ogg_samples(ogg.read_bytes())
    assert abs(padded - plain - 12000) < 1000


def test_older_models_keep_the_template_and_get_a_header():
    request, wav = _generate(b"samples", "audio/L16;codec=pcm;rate=24000")
    (part,) = request["contents"][0].parts
    assert "Hallo." in part.text and part.text != "Hallo."
    assert part.speech_metadata is None
    assert wav.startswith(b"RIFF") and wav.endswith(b"samples")


# --- The buttons ---


def test_the_buttons_need_a_sentence_and_a_bot():
    with patch.object(plugin, "IS_BOT", True):
        ((slow, normal),) = plugin._lesson_buttons(ANSWER)
        assert plugin._lesson_buttons("Richtig!") is None
    assert "Slowly" in slow.text and "Normal" in normal.text
    with patch.object(plugin, "IS_BOT", False):
        assert plugin._lesson_buttons(ANSWER) is None


def test_rich_edits_and_button_edits_carry_the_buttons():
    requests = []

    class Client:
        def build_reply_markup(self, buttons):
            return ("markup", buttons)

        async def __call__(self, request):
            requests.append(request)

    event = SimpleNamespace(
        client=Client(), get_input_chat=AsyncMock(return_value="chat")
    )
    message = SimpleNamespace(id=5)
    asyncio.run(tg_raw.edit_rich_markdown(event, message, "x", buttons="b"))
    asyncio.run(tg_raw.send_rich_markdown(event, "x", buttons="b"))
    asyncio.run(tg_raw.edit_buttons(event, message, "b"))
    assert [r.reply_markup for r in requests] == [("markup", "b")] * 3
    assert requests[2].message is None and requests[2].rich_message is None


def _press(*, text=ANSWER, speak=None, data=b"lesson:slow", presses=1):
    message = text and SimpleNamespace(id=5, text=text)
    event = SimpleNamespace(
        data=data,
        sender_id=22,
        chat_id=2,
        client=SimpleNamespace(send_file=AsyncMock()),
        get_message=AsyncMock(return_value=message),
        get_input_chat=AsyncMock(return_value="chat"),
        answer=AsyncMock(),
        _answered=False,
    )
    toast = event.answer
    credential = SimpleNamespace(api_key="k")
    speak = speak or AsyncMock(return_value=Speech(b"sound"))

    async def run():
        await asyncio.gather(*(plugin.callback_handler(event) for _ in range(presses)))

    with (
        patch.object(lesson_speech, "speak", speak),
        patch.object(plugin, "_credential_chain", return_value=[credential]),
        patch.object(plugin.chat_manager, "get_tts_voice_override", return_value=None),
        patch.object(plugin.user_manager, "get_tts_global_voice", return_value="Leda"),
        patch.object(plugin, "send_info_message", AsyncMock()) as notice,
        patch.object(
            plugin, "logger", SimpleNamespace(warning=lambda *a, **k: None), create=True
        ),
    ):
        asyncio.run(run())
    assert not plugin._LESSON_SPEECH_PENDING
    return SimpleNamespace(
        speak=speak, toast=toast, notice=notice, send=event.client.send_file
    )


def test_a_press_sends_the_sentences_as_a_voice_message():
    result = _press()
    call = result.speak.await_args
    assert call.args == (SENTENCES,)
    assert (call.kwargs["speed"], call.kwargs["voice"]) == (Speed.SLOW, "Leda")
    assert [key.provider for key in call.kwargs["keys"]] == ["gemini", "vertex"]
    sent = result.send.await_args
    assert sent.args[1].getvalue() == b"sound"
    assert sent.kwargs["voice_note"] and sent.kwargs["reply_to"] == 5
    #: History drops the bot's messages that start with this.
    assert sent.kwargs["caption"].startswith(plugin.BOT_META_INFO_PREFIX)
    assert "lighter" not in sent.kwargs["caption"]
    result.notice.assert_not_awaited()


def test_the_lighter_voice_is_named():
    speak = AsyncMock(return_value=Speech(b"sound", lighter_p=True))
    assert "lighter voice" in _press(speak=speak).send.await_args.kwargs["caption"]


def test_a_second_press_while_the_first_runs_makes_nothing():
    async def slow(*args, **kwargs):
        await asyncio.sleep(0.01)
        return Speech(b"sound")

    result = _press(speak=AsyncMock(side_effect=slow), presses=2)
    result.speak.assert_awaited_once()
    result.send.assert_awaited_once()


@pytest.mark.parametrize(
    "error, words",
    [(SpeechUnavailable("used up"), "used up"), (RuntimeError("x"), "try again")],
)
def test_a_failure_is_one_short_line(error, words):
    result = _press(speak=AsyncMock(side_effect=error))
    result.send.assert_not_awaited()
    assert words in result.notice.await_args.args[1]


@pytest.mark.parametrize("text", [None, "Richtig!"])
def test_an_answer_without_sentences_says_so(text):
    result = _press(text=text)
    result.speak.assert_not_awaited()
    assert result.toast.await_args.kwargs == {"alert": True}
