"""Gemini models on Vertex AI: routing, refusals, request shape and the provider panel."""

import asyncio
import builtins
import importlib
from contextlib import ExitStack
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from uniborg import gemini_providers, guest_util, title_util

VERTEX = gemini_providers.VERTEX
AI_STUDIO = gemini_providers.AI_STUDIO
FLASH = "gemini/gemini-2.5-flash"
#: A Gemini id that `VERTEX_CHAT_MODELS` does not list.
AI_STUDIO_ONLY = "gemini/gemini-9-ultra"
USER_ID = 999000771


class _FakeLoop:
    def create_task(self, coro):
        coro.close()


class _FakeBorg:
    loop = _FakeLoop()


def _import_plugin():
    previous = getattr(builtins, "borg", None)
    builtins.borg = _FakeBorg()
    try:

        async def _import():
            return importlib.import_module("llm_chat_plugins.llm_chat")

        return asyncio.run(_import())
    finally:
        if previous is not None:
            builtins.borg = previous


plugin = _import_plugin()

from test_llm_chat_guest import BOT_USERNAME, _query  # noqa: E402


def _on(provider):
    return patch.object(
        plugin.user_manager, "get_gemini_provider", return_value=provider
    )


class RoutingTests(unittest.TestCase):
    def test_native_gemini_chat_follows_the_users_provider(self):
        with _on(VERTEX):
            self.assertEqual(
                plugin._gemini_chat_service(USER_ID, FLASH, AI_STUDIO), VERTEX
            )
        with _on(AI_STUDIO):
            self.assertEqual(
                plugin._gemini_chat_service(USER_ID, FLASH, AI_STUDIO), AI_STUDIO
            )

    def test_image_models_follow_the_provider_and_other_services_stay(self):
        with _on(VERTEX):
            self.assertEqual(
                plugin._gemini_chat_service(
                    USER_ID, "gemini/gemini-2.5-flash-image-preview", AI_STUDIO
                ),
                VERTEX,
            )
            self.assertEqual(
                plugin._gemini_chat_service(
                    USER_ID, "openrouter/google/gemini-2.5-pro", "openrouter"
                ),
                "openrouter",
            )

    def test_vertex_names_preview_tts_and_image_models_by_their_ga_ids(self):
        self.assertEqual(
            gemini_providers.vertex_model_id("gemini-2.5-flash-preview-tts"),
            "gemini-2.5-flash-tts",
        )
        self.assertEqual(
            gemini_providers.vertex_model_id("gemini/gemini-2.5-flash-image-preview"),
            "gemini/gemini-2.5-flash-image",
        )
        self.assertEqual(gemini_providers.vertex_model_id(FLASH), FLASH)
        self.assertTrue(
            gemini_providers.vertex_serves_p("gemini/gemini-2.5-flash-image-preview")
        )
        self.assertFalse(
            gemini_providers.vertex_serves_p(
                "gemini/gemini-2.0-flash-preview-image-generation"
            )
        )

    def test_the_latest_aliases_go_to_the_newest_vertex_models(self):
        self.assertEqual(
            gemini_providers.vertex_model_id(plugin.GEMINI_FLASH_LATEST),
            "gemini/gemini-3.8-flash",
        )
        self.assertEqual(
            gemini_providers.vertex_model_id(plugin.GEMINI_FLASH_LITE_LATEST),
            "gemini/gemini-3.5-flash-lite",
        )
        self.assertIsNone(plugin._vertex_refusal(plugin.GEMINI_FLASH_LATEST, VERTEX))

    def test_a_model_vertex_lacks_is_refused_with_the_way_out(self):
        refusal = plugin._vertex_refusal(AI_STUDIO_ONLY, VERTEX)
        self.assertIn("not available on Vertex AI", refusal)
        self.assertIn("/geminiProvider", refusal)
        self.assertIsNone(plugin._vertex_refusal(FLASH, VERTEX))
        self.assertIsNone(plugin._vertex_refusal(AI_STUDIO_ONLY, AI_STUDIO))

    def test_vertex_attachments_are_sent_inline(self):
        self.assertTrue(plugin.is_native_gemini_files_mode(FLASH))
        self.assertFalse(
            plugin.is_native_gemini_files_mode(FLASH, gemini_provider=VERTEX)
        )


#: What Google answers when a key has no Google Search quota. It names no quota.
SEARCH_REFUSAL = plugin.llm_util.RateLimitException(
    "API rate limit exceeded.",
    original_exception=Exception("429 You exceeded your current quota"),
)


class RequestShapeTests(unittest.TestCase):
    def _generate(
        self,
        provider,
        *,
        model=FLASH,
        tools=(),
        effort=None,
        answers=(None,),
        search_disabled_p=False,
    ):
        """Run one request. `answers` holds each attempt's error, or None.

        Returns the request bodies sent and the mock that remembers a refusal.
        """
        event = guest_util.GuestEvent(_query(f"{BOT_USERNAME} hi"))
        request = plugin.GenerationRequest(
            event=event,
            response_message=AsyncMock(),
            messages=[{"role": "user", "content": "hi"}],
            model=model,
            model_capabilities={},
            api_key="k",
            prefs=SimpleNamespace(json_mode=False, enabled_tools=list(tools)),
            prefix_effort=effort,
            image_generation=False,
            warnings=[],
            surface=plugin.GenerationSurface.GUEST,
            gemini_provider=provider,
        )
        sent = []

        async def call(event, response_message, api_kwargs, *args, **kwargs):
            sent.append(dict(api_kwargs))
            error = answers[len(sent) - 1]
            if error is not None:
                raise error
            return plugin.LLMResponse(text="ok", finish_reason="stop")

        remember = AsyncMock()
        with ExitStack() as stack:
            for name, mock in (
                (
                    "is_gemini_search_disabled",
                    AsyncMock(return_value=search_disabled_p),
                ),
                ("disable_gemini_search", remember),
            ):
                stack.enter_context(patch.object(plugin.history_util, name, mock))
            stack.enter_context(patch.object(plugin, "_call_llm_with_retry", call))
            stack.enter_context(patch.object(plugin, "ACTIVE_LLM_TASKS", {}))
            stack.enter_context(
                patch.object(
                    plugin.history_util,
                    "is_gemini_caching_disabled",
                    AsyncMock(return_value=False),
                )
            )
            stack.enter_context(
                patch.object(
                    plugin.llm_util, "create_litellm_proxy_client", return_value=None
                )
            )
            error = None
            try:
                asyncio.run(plugin._generate_response(request))
            except plugin.llm_util.RateLimitException as e:
                error = e
        self.assertEqual(len(sent), len(answers))
        self.assertIs(error, answers[-1])
        return sent, remember

    def _api_kwargs(self, provider, **options):
        return self._generate(provider, **options)[0][-1]

    def test_vertex_requests_go_to_vertex_without_explicit_caching(self):
        kwargs = self._api_kwargs(VERTEX)
        self.assertEqual(kwargs["api_base"], gemini_providers.VERTEX_API_BASE)
        self.assertNotIn("cache_control", kwargs["messages"][0])

    def test_vertex_requests_name_the_model_by_its_vertex_id(self):
        kwargs = self._api_kwargs(VERTEX, model=plugin.GEMINI_FLASH_LATEST)
        self.assertEqual(kwargs["model"], "gemini/gemini-3.8-flash")
        kwargs = self._api_kwargs(AI_STUDIO, model=plugin.GEMINI_FLASH_LATEST)
        self.assertEqual(kwargs["model"], plugin.GEMINI_FLASH_LATEST)

    def test_extra_high_effort_is_sent_as_geminis_own_field(self):
        #: litellm refuses `reasoning_effort="xhigh"` for Gemini.
        for model in (plugin.GEMINI_HELIUM, plugin.GEMINI_NEON):
            for provider in (AI_STUDIO, VERTEX):
                with self.subTest(model=model, provider=provider):
                    kwargs = self._api_kwargs(provider, model=model, effort="xhigh")
                    self.assertNotIn("reasoning_effort", kwargs)
                    config = kwargs["thinkingConfig"]
                    self.assertEqual(config["thinkingLevel"], "xhigh")
        kwargs = self._api_kwargs(AI_STUDIO, model=plugin.GEMINI_NEON, effort="high")
        self.assertEqual(kwargs["reasoning_effort"], "high")
        self.assertNotIn("thinkingConfig", kwargs)

    TOOLS = ("googleSearch", "urlContext")

    def _search(self, **options):
        sent, remember = self._generate(
            AI_STUDIO, model=plugin.GEMINI_HELIUM, **{"tools": self.TOOLS, **options}
        )
        return [body.get("tools") for body in sent], remember

    def test_search_is_sent_to_the_default_model(self):
        self.assertEqual(plugin.DEFAULT_MODEL, plugin.GEMINI_HELIUM)
        tools, remember = self._search()
        self.assertEqual(tools, [[{"googleSearch": {}}, {"urlContext": {}}]])
        remember.assert_not_awaited()

    def test_a_refused_search_is_retried_without_it_and_remembered(self):
        tools, remember = self._search(answers=(SEARCH_REFUSAL, None))
        self.assertIn({"googleSearch": {}}, tools[0])
        self.assertEqual(tools[1], [{"urlContext": {}}])
        remember.assert_awaited_once_with("k", plugin.GEMINI_HELIUM)

    def test_search_as_the_only_tool_leaves_no_tools_field(self):
        tools, _ = self._search(tools=("googleSearch",), answers=(SEARCH_REFUSAL, None))
        self.assertEqual(tools, [[{"googleSearch": {}}], None])
        tools, _ = self._search(tools=("googleSearch",), search_disabled_p=True)
        self.assertEqual(tools, [None])

    def test_a_remembered_refusal_leaves_search_out_at_once(self):
        tools, remember = self._search(search_disabled_p=True)
        self.assertEqual(tools, [[{"urlContext": {}}]])
        remember.assert_not_awaited()

    def test_a_limit_that_is_not_about_search_is_raised_and_not_remembered(self):
        limit = plugin.llm_util.RateLimitException("API rate limit exceeded.")
        _, remember = self._search(answers=(SEARCH_REFUSAL, limit))
        remember.assert_not_awaited()
        #: Without search there is nothing to retry.
        self._search(tools=("urlContext",), answers=(limit,))

    def test_ai_studio_requests_are_unchanged(self):
        kwargs = self._api_kwargs(AI_STUDIO)
        self.assertNotIn("api_base", kwargs)
        self.assertIn("cache_control", kwargs["messages"][0])


class ProviderPanelTests(unittest.TestCase):
    def setUp(self):
        self.provider = AI_STUDIO
        self.keys = {AI_STUDIO: "ai-studio-key"}
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            patch.object(
                plugin.user_manager,
                "get_gemini_provider",
                side_effect=lambda uid: self.provider,
            )
        )
        stack.enter_context(
            patch.object(
                plugin.user_manager,
                "set_gemini_provider",
                side_effect=lambda uid, provider: setattr(self, "provider", provider),
            )
        )
        stack.enter_context(
            patch.object(
                plugin,
                "get_effective_api_key",
                side_effect=lambda uid, service: self.keys.get(service),
            )
        )
        stack.enter_context(
            patch.object(
                plugin.user_manager,
                "get_prefs",
                return_value=SimpleNamespace(model=AI_STUDIO_ONLY),
            )
        )
        self.request_key = stack.enter_context(
            patch.object(plugin.llm_db, "request_api_key_message", AsyncMock())
        )
        self.info = stack.enter_context(
            patch.object(plugin, "send_info_message", AsyncMock())
        )
        stack.enter_context(patch.object(plugin, "IS_BOT", True))

    def press(self, provider):
        event = SimpleNamespace(
            sender_id=USER_ID,
            data=f"{plugin.GEMINI_PROVIDER_CALLBACK_PREFIX}{provider}".encode(),
            edit=AsyncMock(),
            answer=AsyncMock(),
        )
        asyncio.run(plugin._gemini_provider_press_handler(event, provider))
        return event

    def test_switching_to_vertex_without_a_key_asks_for_one(self):
        event = self.press(VERTEX)
        self.assertEqual(self.provider, VERTEX)
        self.request_key.assert_awaited_once_with(event, VERTEX)
        text = event.edit.await_args.args[0]
        self.assertIn("Current: **Vertex AI**", text)
        self.assertIn("no key yet", text)

    def test_switching_warns_when_the_current_model_is_not_on_vertex(self):
        self.keys[VERTEX] = "vertex-key"
        event = self.press(VERTEX)
        self.request_key.assert_not_awaited()
        self.assertIn("is not available on Vertex AI", event.edit.await_args.args[0])

    def test_an_argument_switches_without_the_menu(self):
        self.keys[VERTEX] = "vertex-key"
        event = SimpleNamespace(
            sender_id=USER_ID,
            pattern_match=SimpleNamespace(group=lambda index: "Vertex"),
        )
        asyncio.run(plugin.gemini_provider_handler(event))
        self.assertEqual(self.provider, VERTEX)

    def test_an_unknown_argument_shows_the_usage(self):
        event = SimpleNamespace(
            sender_id=USER_ID,
            pattern_match=SimpleNamespace(group=lambda index: "azure"),
        )
        asyncio.run(plugin.gemini_provider_handler(event))
        self.assertEqual(self.provider, AI_STUDIO)
        self.assertIn("Usage", self.info.await_args.args[1])


class TitleTests(unittest.IsolatedAsyncioTestCase):
    async def test_vertex_titles_use_a_vertex_model_with_the_vertex_key(self):
        calls = []

        async def complete(prompt, schema, *, model, api_key, api_user_id, **extra):
            calls.append((model, api_key, extra))
            return schema(title="T")

        await title_util.generate_title(
            "prompt",
            plugin.topic_titles.TopicTitle,
            choice="auto",
            codex_p=False,
            api_keys={AI_STUDIO: "ai-studio-key", VERTEX: "vertex-key"},
            api_user_id=USER_ID,
            complete=complete,
            gemini_provider=VERTEX,
        )
        self.assertEqual(
            calls,
            [
                (
                    "gemini/gemini-3.5-flash-lite",
                    "vertex-key",
                    {"api_base": gemini_providers.VERTEX_API_BASE},
                )
            ],
        )


if __name__ == "__main__":
    unittest.main()


class _Stop(Exception):
    pass


def _fake_genai(calls):
    """A genai client that records each request's model, then stops it."""

    async def generate(*, model, config=None, **kwargs):
        calls.append((model, getattr(config, "temperature", None)))
        raise _Stop()

    models = SimpleNamespace(
        generate_content=generate, generate_content_stream=generate
    )
    return SimpleNamespace(aio=SimpleNamespace(models=models))


class GenaiOnVertexTests(unittest.TestCase):
    def test_the_client_targets_vertex_express(self):
        client = plugin.llm_util.create_genai_client(
            "synthetic-key-0000000000", gemini_provider=VERTEX
        )
        self.assertTrue(client._api_client.vertexai)
        with self.assertRaises(ValueError):
            plugin.llm_util.create_genai_client("k", gemini_provider="azure")

    def test_tts_uses_the_vertex_client_and_model_id(self):
        calls = []
        with patch.object(
            plugin.llm_util, "create_genai_client", return_value=_fake_genai(calls)
        ) as create, self.assertRaises(_Stop):
            asyncio.run(
                plugin.tts_util.generate_tts_audio(
                    "hi",
                    voice="Zephyr",
                    model="gemini-2.5-flash-preview-tts",
                    api_key="vertex-key",
                    user_id=USER_ID,
                    gemini_provider=VERTEX,
                )
            )
        self.assertEqual(create.call_args.kwargs["gemini_provider"], VERTEX)
        self.assertEqual(
            calls, [("gemini-2.5-flash-tts", plugin.tts_util.VERTEX_TTS_TEMPERATURE)]
        )

    def test_image_generation_uses_the_vertex_client_and_model_id(self):
        calls = []
        event = SimpleNamespace(sender_id=USER_ID, chat_id=USER_ID)
        with ExitStack() as stack:
            create = stack.enter_context(
                patch.object(
                    plugin.llm_util,
                    "create_genai_client",
                    return_value=_fake_genai(calls),
                )
            )
            stack.enter_context(
                patch.object(plugin, "_thread_topic_id", return_value=None)
            )
            with self.assertRaises(Exception):
                asyncio.run(
                    plugin._handle_native_gemini_image_generation(
                        event,
                        [{"role": "user", "content": "a red square"}],
                        "vertex-key",
                        "gemini/gemini-2.5-flash-image-preview",
                        AsyncMock(),
                        {},
                        max_retries=0,
                        gemini_provider=VERTEX,
                    )
                )
        self.assertEqual(create.call_args.kwargs["gemini_provider"], VERTEX)
        self.assertEqual([model for model, _ in calls], ["gemini-2.5-flash-image"])
