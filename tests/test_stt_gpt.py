"""The STT bot's OpenAI GPT provider (`uniborg/stt_providers.py`).

Covers its menu, its route (chat's `/openaiProvider` logic) and the request
with its key and backend fallbacks. No request leaves the process:
`stream_codex_response` is faked.
"""

import base64
import unittest
from unittest.mock import patch

from uniborg import (
    codex_aliases,
    codex_util,
    key_sharing,
    key_usage,
    openai_providers,
    stt_models,
    stt_providers,
)
from uniborg.constants import GPT_ASTRA, OPENAI_CODEX_ASTRA


def _astra_at(slug):
    """Points the Astra alias at SLUG for one test."""
    resolution = codex_aliases.Resolution(
        slug, codex_aliases.OPENAI_NO_NONE_REASONING_LEVELS
    )
    return patch.dict(codex_aliases._resolved, {OPENAI_CODEX_ASTRA: resolution})


class MenuTests(unittest.TestCase):
    def test_gemini_menus_leave_gpt_out(self):
        for provider in (stt_providers.GEMINI, stt_providers.VERTEX):
            with self.subTest(provider=provider):
                self.assertNotIn("gpt-astra", stt_providers.model_options(provider))

    def test_openai_menu_offers_astra(self):
        self.assertEqual(
            list(stt_providers.model_options(stt_providers.OPENAI)),
            [stt_models.AUTO, "gpt-astra"],
        )

    def test_openrouter_is_not_a_backend(self):
        self.assertNotIn(
            openai_providers.OPENROUTER, stt_providers.OPENAI_BACKEND_CHOICES
        )


class _Attachment:
    def __init__(self, mime_type, data=b"sound"):
        self.mime_type = mime_type
        self.data = data
        self.path = None

    def resolve_type(self):
        return self.mime_type

    def content_bytes(self):
        return self.data


class _Quota(openai_providers.QuotaMemory):
    def __init__(self):
        super().__init__(get_redis=None)


class _KeyFailure(Exception):
    status_code = 429

    def __str__(self):
        return "insufficient_quota"


class GptTranscriptionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = _astra_at("gpt-6.3-astra")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.quota = _Quota()
        self.calls = []

    async def _transcribe(self, route, attachments, *, outcomes):
        async def respond(**kwargs):
            self.calls.append(kwargs)
            outcome = outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return codex_util.CodexResponse(text=outcome)

        with patch.object(codex_util, "stream_codex_response", respond):
            return await stt_providers.transcribe_gpt(
                route=route,
                user_id=1,
                attachments=attachments,
                prompt="Transcribe.",
                schema=_Schema,
                quota=self.quota,
            )

    async def test_audio_goes_out_as_input_audio_on_the_alias(self):
        route = stt_providers.GptRoute(GPT_ASTRA, openai_providers.CODEX)
        transcript = await self._transcribe(
            route, [_Attachment("audio/ogg")], outcomes=['{"transcription": "hi"}']
        )
        self.assertEqual(transcript.raw, '{"transcription": "hi"}')
        call = self.calls[0]
        self.assertEqual(call["model"], OPENAI_CODEX_ASTRA)
        instructions, messages = codex_util.messages_to_codex(call["messages"])
        self.assertIn("JSON schema", instructions)
        self.assertEqual(
            messages[0]["content"],
            [
                {
                    "type": "input_audio",
                    "audio_url": "data:audio/ogg;base64,"
                    + base64.b64encode(b"sound").decode(),
                }
            ],
        )

    async def test_spent_key_falls_back_to_the_next_key_then_codex(self):
        route = stt_providers.GptRoute(
            GPT_ASTRA,
            openai_providers.OPENAI,
            keys=("sk-one", "sk-two"),
            fallback=openai_providers.CODEX,
        )
        transcript = await self._transcribe(
            route,
            [_Attachment("audio/ogg")],
            outcomes=[_KeyFailure(), _KeyFailure(), "done"],
        )
        self.assertEqual(transcript.raw, "done")
        self.assertEqual(
            [call.get("api_key") for call in self.calls], ["sk-one", "sk-two", None]
        )
        self.assertEqual(
            (transcript.payer_id, transcript.model),
            (key_usage.CODEX_PAYER, OPENAI_CODEX_ASTRA),
        )
        self.assertIsNotNone(await self.quota.key_spent_until("sk-one"))
        self.assertEqual(self.calls[2]["model"], OPENAI_CODEX_ASTRA)
        self.assertEqual(transcript.note, openai_providers.OPENAI_SPENT_NOTE)

    async def test_a_key_that_is_not_out_of_credit_does_not_move_to_codex(self):
        route = stt_providers.GptRoute(
            GPT_ASTRA,
            openai_providers.OPENAI,
            keys=("sk-one", "sk-two"),
            fallback=openai_providers.CODEX,
        )
        limited = type("RateLimitError", (Exception,), {"status_code": 429})
        with self.assertRaises(limited):
            await self._transcribe(
                route,
                [_Attachment("audio/ogg")],
                outcomes=[limited("slow down"), limited("slow down")],
            )
        self.assertEqual([c.get("api_key") for c in self.calls], ["sk-one", "sk-two"])

        self.calls.clear()
        transcript = await self._transcribe(
            route, [_Attachment("audio/ogg")], outcomes=[limited("slow down"), "done"]
        )
        self.assertIn("rate limited", transcript.note)

    async def test_a_move_from_codex_to_a_key_is_told(self):
        route = stt_providers.GptRoute(
            GPT_ASTRA,
            openai_providers.CODEX,
            keys=("sk-one",),
            fallback=openai_providers.OPENAI,
        )
        spent = codex_util.CodexStreamError(
            "limit",
            codex_util.CodexResponse(text=""),
            usage_limit=codex_util.CodexUsageLimit(),
        )
        transcript = await self._transcribe(
            route, [_Attachment("audio/ogg")], outcomes=[spent, "done"]
        )
        self.assertEqual(transcript.note, openai_providers.CODEX_SPENT_NOTE)

    async def test_a_subscription_never_moves_to_a_key_by_itself(self):
        spent = codex_util.CodexStreamError(
            "limit",
            codex_util.CodexResponse(text=""),
            usage_limit=codex_util.CodexUsageLimit(),
        )
        for backend in (openai_providers.CODEX, openai_providers.CHATGPT_PLAN):
            self.calls.clear()
            route = stt_providers.GptRoute(GPT_ASTRA, backend, keys=("sk-one",))
            with self.subTest(backend), patch.object(
                stt_providers.chatgpt_plan, "device_linked", return_value=True
            ), self.assertRaises(codex_util.CodexStreamError):
                await self._transcribe(
                    route, [_Attachment("audio/ogg")], outcomes=[spent]
                )
            self.assertEqual([c.get("api_key") for c in self.calls], [None])

    async def test_the_owner_of_the_key_that_answered_is_the_payer(self):
        route = stt_providers.GptRoute(
            GPT_ASTRA,
            openai_providers.OPENAI,
            keys=("sk-one", "sk-two"),
            owners={"sk-one": 1, "sk-two": 7},
        )
        transcript = await self._transcribe(
            route, [_Attachment("audio/ogg")], outcomes=[_KeyFailure(), "done"]
        )
        self.assertEqual((transcript.payer_id, transcript.backend), (7, "openai"))

    async def test_a_model_that_cannot_hear_is_refused_before_any_request(self):
        route = stt_providers.GptRoute(GPT_ASTRA, openai_providers.CODEX)
        with _astra_at("gpt-6-astra"):
            with self.assertRaises(stt_providers.GptTranscriptionError):
                await self._transcribe(route, [_Attachment("audio/ogg")], outcomes=[])
        self.assertEqual(self.calls, [])

    async def test_no_key_and_no_fallback_says_so(self):
        route = stt_providers.GptRoute(GPT_ASTRA, openai_providers.OPENAI)
        with self.assertRaisesRegex(
            stt_providers.GptTranscriptionError, "OpenAI API key"
        ):
            await self._transcribe(route, [_Attachment("audio/ogg")], outcomes=[])


class _Schema:
    @staticmethod
    def model_json_schema():
        return {"type": "object"}


class GptRouteTests(unittest.IsolatedAsyncioTestCase):
    async def route(self, provider, *, keys=(), codex_access=False):
        chain = [
            key_sharing.Credential(
                api_key=key, token=key, kind=key_sharing.OWN, owner_id=1
            )
            for key in keys
        ]
        with patch.object(key_sharing, "chain", return_value=chain):
            return await stt_providers.gpt_route(
                user_id=1,
                model=GPT_ASTRA,
                provider=provider,
                codex_access=codex_access,
                quota=_Quota(),
                own_key=lambda *_: None,
            )

    async def test_no_key_falls_back_to_codex_like_chat(self):
        route = await self.route(openai_providers.OPENAI, codex_access=True)
        self.assertEqual(route.backend, openai_providers.CODEX)
        self.assertEqual(route.note, openai_providers.NO_KEY_NOTE)

    async def test_codex_without_access_is_refused(self):
        with self.assertRaises(stt_providers.GptTranscriptionError):
            await self.route(openai_providers.CODEX)

    async def test_key_comes_first_with_codex_behind_it(self):
        route = await self.route(
            openai_providers.OPENAI, keys=("sk-one",), codex_access=True
        )
        self.assertEqual(route.backend, openai_providers.OPENAI)
        self.assertEqual(route.keys, ("sk-one",))
        self.assertEqual(route.fallback, openai_providers.CODEX)


if __name__ == "__main__":
    unittest.main()
