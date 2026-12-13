"""Audio input for GPT models that hear it (GPT-6.3 Astra and newer).

Covers which slugs hear audio, the Responses `input_audio` parts and the audio
preparation. ffmpeg is faked.
"""

import unittest
from unittest.mock import AsyncMock, patch

from uniborg import codex_aliases, codex_util, openai_providers, stt_models
from uniborg.constants import GPT_ASTRA, GPT_SOL, OPENAI_CODEX_ASTRA


def _astra_at(slug):
    """Points the Astra alias at SLUG for one test."""
    resolution = codex_aliases.Resolution(
        slug, codex_aliases.OPENAI_NO_NONE_REASONING_LEVELS
    )
    return patch.dict(codex_aliases._resolved, {OPENAI_CODEX_ASTRA: resolution})


class SlugTests(unittest.TestCase):
    def test_astra_hears_audio_from_6_3(self):
        for slug, hears in (
            ("gpt-6.3-astra", True),
            ("gpt-6.10-astra", True),
            ("gpt-7-astra", True),
            ("gpt-6.2-astra", False),
            ("gpt-6-astra", False),
            ("gpt-6.3-sol", False),
            ("gpt-reserve", False),
            ("", False),
            (None, False),
        ):
            with self.subTest(slug=slug):
                self.assertEqual(codex_aliases.slug_hears_audio(slug), hears)

    def test_every_backend_id_follows_the_alias(self):
        ids = (
            GPT_ASTRA,
            OPENAI_CODEX_ASTRA,
            openai_providers.backend_model(GPT_ASTRA, openai_providers.OPENAI),
            openai_providers.backend_model(GPT_ASTRA, openai_providers.CHATGPT_PLAN),
        )
        with _astra_at("gpt-6.3-astra"):
            for model in ids:
                self.assertTrue(codex_util.hears_audio(model), model)
        with _astra_at("gpt-6-astra"):
            for model in ids:
                self.assertFalse(codex_util.hears_audio(model), model)

    def test_openrouter_and_other_families_do_not_hear(self):
        with _astra_at("gpt-6.3-astra"):
            self.assertFalse(
                codex_util.hears_audio(
                    openai_providers.backend_model(
                        GPT_ASTRA, openai_providers.OPENROUTER
                    )
                )
            )
            self.assertFalse(codex_util.hears_audio(GPT_SOL))
            self.assertFalse(codex_util.hears_audio("gemini/gemini-3.8-flash"))


def _url_part(mime_type, payload="QUJD"):
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{mime_type};base64,{payload}"},
    }


class PartTests(unittest.TestCase):
    def test_accepted_audio_becomes_input_audio(self):
        self.assertEqual(
            codex_util._content_part_to_codex(_url_part("audio/ogg")),
            {"type": "input_audio", "audio_url": "data:audio/ogg;base64,QUJD"},
        )

    def test_audio_aliases_take_the_api_names(self):
        for given, sent in (
            ("audio/x-m4a", "audio/mp4"),
            ("audio/mp3", "audio/mpeg"),
            ("audio/x-wav", "audio/wav"),
            ("audio/OGG", "audio/ogg"),
        ):
            with self.subTest(given=given):
                part = codex_util._content_part_to_codex(_url_part(given))
                self.assertEqual(part["audio_url"], f"data:{sent};base64,QUJD")

    def test_unaccepted_audio_and_video_are_dropped(self):
        for mime_type in ("audio/flac", "audio/aac", "video/mp4"):
            with self.subTest(mime_type=mime_type):
                self.assertIsNone(
                    codex_util._content_part_to_codex(_url_part(mime_type))
                )

    def test_images_are_unchanged(self):
        part = codex_util._content_part_to_codex(_url_part("image/png"))
        self.assertEqual(part["type"], "input_image")


class ResponsesAudioTests(unittest.IsolatedAsyncioTestCase):
    async def test_accepted_audio_is_sent_as_it_is(self):
        with patch.object(stt_models, "ogg_opus_bytes", AsyncMock()) as convert:
            audio = await codex_util.responses_audio(b"abc", "audio/x-m4a")
        self.assertEqual(audio, codex_util.ResponsesAudio("audio/mp4", b"abc"))
        convert.assert_not_called()

    async def test_other_audio_is_converted(self):
        with patch.object(stt_models, "ogg_opus_bytes", AsyncMock(return_value=b"ogg")):
            audio = await codex_util.responses_audio(b"abc", "audio/flac")
        self.assertEqual(audio, codex_util.ResponsesAudio("audio/ogg", b"ogg"))

    async def test_audio_too_large_for_a_data_url_is_converted(self):
        with patch.object(
            codex_util, "RESPONSES_AUDIO_DATA_URL_MAX_CHARS", 10
        ), patch.object(stt_models, "ogg_opus_bytes", AsyncMock(return_value=b"o")):
            audio = await codex_util.responses_audio(b"x" * 30, "audio/ogg")
        self.assertEqual(audio.data, b"o")

    async def test_silent_file_raises(self):
        with patch.object(stt_models, "ogg_opus_bytes", AsyncMock(return_value=None)):
            with self.assertRaises(RuntimeError):
                await codex_util.responses_audio(b"abc", "audio/flac")


if __name__ == "__main__":
    unittest.main()
