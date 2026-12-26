"""Requests through the bot's own Codex gate, and the Auto setting while it is down.

The gate and the OpenAI API are stand-ins on local ports, spoken to over real
HTTP: a closed port, one that never answers, connections cut before and after
the first output, and refusals. See docs/openai_provider.md, "The Codex gate".
"""

import asyncio
import builtins
import importlib
import json
import socket
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from uniborg import (
    codex_aliases,
    codex_device,
    codex_pool,
    codex_util,
    guest_util,
    key_sharing,
    openai_providers,
    stt_providers,
)
from uniborg.constants import GPT_ASTRA, GPT_SOL, OPENAI_CODEX_ASTRA, OPENAI_CODEX_SOL


class _FakeLoop:
    def create_task(self, coro):
        coro.close()


def _import_plugin():
    previous = getattr(builtins, "borg", None)
    builtins.borg = SimpleNamespace(loop=_FakeLoop())
    try:

        async def _import():
            return importlib.import_module("llm_chat_plugins.llm_chat")

        return asyncio.run(_import())
    finally:
        if previous is not None:
            builtins.borg = previous


plugin = _import_plugin()

from test_llm_chat_guest import BOT_USERNAME, _query  # noqa: E402

USER_ID = 999000791
CREATED = {"type": "response.created", "response": {"status": "in_progress"}}
SEARCH = {
    "type": "response.output_item.added",
    "output_index": 0,
    "item": {"type": "web_search_call", "id": "ws_1", "status": "in_progress"},
}


def _delta(text):
    return {
        "type": "response.output_text.delta",
        "item_id": "msg_1",
        "output_index": 0,
        "content_index": 0,
        "delta": text,
    }


def _answer(text):
    return (
        CREATED,
        _delta(text),
        {
            "type": "response.completed",
            "response": {"status": "completed", "output": []},
        },
    )


class _Server:
    """A local HTTP port that answers every request the same way.

    EVENTS are streamed. CUT then drops the connection mid-body, where a
    finished answer ends the body properly. STATUS and BODY refuse instead,
    and SILENT accepts the request and says nothing.
    """

    def __init__(
        self,
        *events,
        cut=False,
        silent=False,
        hang_up=False,
        status=None,
        body=None,
        headers=(),
    ):
        self.events = events
        self.cut = cut
        self.silent = silent
        self.hang_up = hang_up
        self.status = status
        self.body = body
        self.headers = headers
        #: The bearer token of each request.
        self.tokens = []

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/codex"
        return self

    async def __aexit__(self, *_exc):
        self.server.close()

    async def _serve(self, reader, writer):
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
            fields = dict(
                line.split(": ", 1) for line in head.split("\r\n")[1:] if ": " in line
            )
            await reader.readexactly(int(fields.get("content-length", 0)))
            self.tokens.append(fields["authorization"].removeprefix("bearer "))
            if self.silent:
                await reader.read()
                return
            if self.hang_up:
                return
            if self.status is not None:
                body = json.dumps(self.body).encode()
                extra = "".join(f"{name}: {value}\r\n" for name, value in self.headers)
                writer.write(
                    f"HTTP/1.1 {self.status} No\r\ncontent-type: application/json\r\n"
                    f"{extra}content-length: {len(body)}\r\n\r\n".encode() + body
                )
                return
            writer.write(
                b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
                b"transfer-encoding: chunked\r\n\r\n"
            )
            for event in self.events:
                data = f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
                writer.write(b"%x\r\n%s\r\n" % (len(data), data))
            if not self.cut:
                writer.write(b"0\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()


def _closed_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}/codex"


class _GateTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.spent = AsyncMock()
        account = SimpleNamespace(account_id="acc", label="acc")

        async def active(_owner=None, *, exclude=()):
            return None if "acc" in exclude else account

        self.replace(codex_pool, "active", active)
        self.replace(codex_pool, "accounts", lambda _owner=None: [account])
        self.replace(codex_pool, "earliest_reset", AsyncMock(return_value=None))
        self.replace(codex_pool, "mark_spent", self.spent)
        self.replace(codex_util, "GATE_ANSWER_SECONDS", 0.4)

    def replace(self, target, name, value):
        self.stack.enter_context(patch.object(target, name, value))

    def use_gate(self, url):
        self.replace(codex_util, "_get_codex_auth", lambda *_: ("gate-key", {}, url))


class GateRequestTests(_GateTestCase):
    async def ask(self, url, *, max_retries=0):
        self.use_gate(url)
        return await codex_util.stream_codex_response(
            event=None,
            response_message=None,
            model=OPENAI_CODEX_SOL,
            messages=[{"role": "user", "content": "hi"}],
            max_retries=max_retries,
        )

    async def failure(self, url, **kwargs):
        with self.assertRaises(codex_util.CodexStreamError) as raised:
            await self.ask(url, **kwargs)
        return raised.exception

    async def assert_down(self, url, **kwargs):
        error = await self.failure(url, **kwargs)
        self.assertTrue(error.gate_down, error)
        self.assertIsNone(error.usage_limit)
        self.assertIn("gate is down", str(error))
        self.spent.assert_not_awaited()
        return error

    async def assert_not_down(self, server, **kwargs):
        async with server:
            error = await self.failure(server.url, **kwargs)
        self.assertFalse(error.gate_down, error)
        return error

    async def test_a_working_gate_answers(self):
        async with _Server(*_answer("hello")) as gate:
            self.assertEqual((await self.ask(gate.url)).text, "hello")
        self.assertEqual(gate.tokens, ["gate-key"])

    async def test_it_works_where_the_httpx_client_class_is_replaced(self):
        #: As the STT bot does (`llm_util.install_llm_gemini_proxy_patch`).
        self.replace(httpx, "AsyncClient", type("Patched", (httpx.AsyncClient,), {}))
        async with _Server(*_answer("hello")) as gate:
            self.assertEqual((await self.ask(gate.url)).text, "hello")
        await self.assert_down(_closed_port())

    async def test_a_closed_port_is_down(self):
        await self.assert_down(_closed_port())

    async def test_a_closed_port_is_down_after_the_sdks_retries(self):
        self.replace(codex_util, "GATE_ANSWER_SECONDS", 30)
        await self.assert_down(_closed_port(), max_retries=None)

    async def test_a_connect_timeout_is_down(self):
        async def refuse(_transport, request):
            raise httpx.ConnectTimeout("slow", request=request)

        self.replace(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
        error = await self.assert_down("http://gate.invalid/codex")
        self.assertIn("ConnectTimeout", str(error))

    async def test_a_port_that_never_answers_is_down_once_the_wait_ends(self):
        async with _Server(silent=True) as gate:
            async with asyncio.timeout(5):
                #: One request: the wait bounds the SDK's retries too.
                await self.assert_down(gate.url, max_retries=None)
        self.assertEqual(len(gate.tokens), 1)

    async def test_a_connection_cut_before_the_first_output_is_down(self):
        for name, gate in (
            ("before the headers", _Server(hang_up=True)),
            ("before any event", _Server(cut=True)),
            ("after the opening event", _Server(CREATED, cut=True)),
            ("a tidy end without an answer", _Server(CREATED)),
        ):
            with self.subTest(name):
                async with gate:
                    await self.assert_down(gate.url)

    async def test_a_connection_cut_after_output_keeps_the_output(self):
        error = await self.assert_not_down(_Server(CREATED, _delta("Half"), cut=True))
        self.assertEqual(error.response.text, "Half")
        self.assertIn("lost during the answer", str(error))

    async def test_a_connection_cut_after_a_tool_ran_is_not_down(self):
        error = await self.assert_not_down(_Server(CREATED, SEARCH, cut=True))
        self.assertIn("lost during the answer", str(error))

    async def test_a_refusal_shows_the_gates_own_error(self):
        for status in (401, 403, 429, 503):
            with self.subTest(status):
                error = await self.assert_not_down(
                    _Server(status=status, body={"error": {"message": "paused"}})
                )
                self.assertIn("paused", str(error))
                self.assertIsNone(error.usage_limit)

    async def test_a_refusal_the_sdk_retries_past_the_wait_is_not_down(self):
        gate = _Server(
            status=503,
            body={"error": {"message": "paused"}},
            headers=[("retry-after", "1")],
        )
        error = await self.assert_not_down(gate, max_retries=1)
        self.assertEqual(len(gate.tokens), 2)
        self.assertIn("paused", str(error))

    async def test_a_usage_limit_through_the_gate_is_still_one(self):
        error = await self.assert_not_down(
            _Server(
                status=429,
                body={"error": {"type": "usage_limit_reached", "message": "spent"}},
            )
        )
        self.assertIsNotNone(error.usage_limit)
        self.spent.assert_awaited_once()

    async def test_an_account_that_goes_to_openai_directly_is_never_gate_down(self):
        url = _closed_port()
        self.replace(codex_device, "BACKEND_URL", url)
        error = await self.failure(url)
        self.assertFalse(error.gate_down)
        self.assertNotIn("gate", str(error))

    async def test_stop_during_the_wait_is_a_cancellation(self):
        self.replace(codex_util, "GATE_ANSWER_SECONDS", 30)
        async with _Server(silent=True) as gate:
            task = asyncio.create_task(self.ask(gate.url))
            while not gate.tokens and not task.done():
                await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task


def _credential(key, kind=key_sharing.OWN, owner_id=USER_ID):
    return key_sharing.Credential(
        key, key_sharing.token_for(kind, owner_id), kind, owner_id
    )


OWN = _credential("sk-own")
SHARED = _credential("sk-shared", key_sharing.SHARE, 7)
ADMINS = _credential("sk-admin", key_sharing.ADMIN, 8)


class _AutoTestCase(_GateTestCase):
    def setUp(self):
        super().setUp()
        self.quota = openai_providers.QuotaMemory()

    async def asyncSetUp(self):
        #: Stands in for the OpenAI API, whose address the SDK reads here.
        self.api = await _Server(*_answer("from the key")).__aenter__()
        self.addAsyncCleanup(self.api.__aexit__)
        self.stack.enter_context(
            patch.dict("os.environ", {"OPENAI_BASE_URL": self.api.url})
        )


class ChatTests(_AutoTestCase):
    async def answer(
        self, gate_url, *, provider=openai_providers.AUTO_CODEX_FIRST, chain=(OWN,)
    ):
        """The chat request path: routing, generation and failover.

        Returns the outcome and the text of an error it showed, if any.
        """
        self.use_gate(gate_url)
        self.replace(plugin, "OPENAI_QUOTA", self.quota)
        self.replace(plugin, "ACTIVE_LLM_TASKS", {})
        self.replace(plugin, "_credential_chain", lambda *_a, **_k: list(chain))
        self.replace(plugin.user_manager, "get_openai_provider", lambda _id: provider)
        self.replace(
            plugin.user_manager, "get_codex_quota_fallback", lambda *_a, **_k: None
        )
        edit = AsyncMock()
        self.replace(plugin.util, "edit_message", edit)
        event = guest_util.GuestEvent(_query(f"{BOT_USERNAME} hi"))
        self.warnings = []

        def build_request(attempt):
            return plugin.GenerationRequest(
                event=event,
                response_message=AsyncMock(),
                messages=[{"role": "user", "content": "hi"}],
                model=attempt.model,
                model_capabilities={"vision": True},
                api_key=attempt.api_key,
                prefs=SimpleNamespace(json_mode=False, enabled_tools=[]),
                prefix_effort=None,
                image_generation=False,
                warnings=self.warnings,
                reasoning_model=attempt.request_model.selected_model,
                fallback_backend=attempt.request_model.fallback_backend,
                next_key_p=attempt.next_key_p,
            )

        request = await plugin._route_request_model(
            plugin.RequestModel(model=GPT_SOL, service="openai"),
            user_id=USER_ID,
            codex_access=True,
        )
        self.assertEqual(request.model, OPENAI_CODEX_SOL)
        result = await plugin._generate_with_failover(
            await plugin._keyed_request(request, user_id=USER_ID, codex_access=True),
            user_id=USER_ID,
            codex_access=True,
            warnings=self.warnings,
            build_request=build_request,
        )
        shown = edit.await_args.args[1] if edit.await_args else None
        return result, shown

    async def assert_error_only(self, gate_url, **kwargs):
        result, shown = await self.answer(gate_url, **kwargs)
        self.assertTrue(result.generation.delivered)
        self.assertIn("Codex request failed", shown)
        self.assertEqual(self.api.tokens, [])
        self.assertEqual(self.warnings, [])
        return shown

    async def test_the_users_own_key_answers_with_a_note(self):
        result, shown = await self.answer(_closed_port())
        self.assertEqual(result.generation.text, "from the key")
        self.assertEqual(self.api.tokens, ["sk-own"])
        self.assertEqual(self.warnings, [openai_providers.GATE_DOWN_NOTE])
        self.assertEqual(result.keyed.credential, OWN)
        self.assertIsNone(shown)
        #: The next message tries the gate again.
        self.assertIsNone(await self.quota.codex_spent_until())

    async def test_the_own_key_answers_even_behind_a_shared_one(self):
        result, _ = await self.answer(_closed_port(), chain=(SHARED, OWN, ADMINS))
        self.assertEqual(result.generation.text, "from the key")
        self.assertEqual(self.api.tokens, ["sk-own"])
        self.assertFalse(result.keyed.next_key_p)

    async def test_nobody_elses_key_stands_in(self):
        shown = await self.assert_error_only(_closed_port(), chain=(SHARED, ADMINS))
        self.assertIn("gate is down", shown)

    async def test_an_own_key_out_of_credit_does_not_stand_in(self):
        await self.quota.mark_key_spent("sk-own")
        await self.assert_error_only(_closed_port(), chain=(OWN, SHARED))

    async def test_codex_only_keeps_failing_and_says_why(self):
        shown = await self.assert_error_only(
            _closed_port(), provider=openai_providers.CODEX
        )
        self.assertIn("gate is down", shown)

    async def test_output_already_shown_is_kept_and_not_run_again(self):
        async with _Server(CREATED, _delta("Half"), cut=True) as gate:
            shown = await self.assert_error_only(gate.url)
        self.assertTrue(shown.startswith("Half"))
        self.assertEqual(len(gate.tokens), 1)

    async def test_a_refusal_is_shown_and_not_run_again(self):
        async with _Server(status=403, body={"error": {"message": "paused"}}) as gate:
            self.assertIn("paused", await self.assert_error_only(gate.url))


class TranscriptionTests(_AutoTestCase):
    async def transcribe(self, gate_url, *, provider, chain):
        self.use_gate(gate_url)
        self.replace(key_sharing, "chain", lambda *_a, **_k: list(chain))
        self.replace(
            stt_providers,
            "_gpt_parts",
            AsyncMock(return_value=[{"type": "text", "text": "sound"}]),
        )
        self.stack.enter_context(
            patch.dict(
                codex_aliases._resolved,
                {
                    OPENAI_CODEX_ASTRA: codex_aliases.Resolution(
                        "gpt-6.3-astra", codex_aliases.OPENAI_NO_NONE_REASONING_LEVELS
                    )
                },
            )
        )
        route = await stt_providers.gpt_route(
            user_id=USER_ID,
            model=GPT_ASTRA,
            provider=provider,
            codex_access=True,
            quota=self.quota,
            own_key=lambda *_: None,
        )
        return await stt_providers.transcribe_gpt(
            route=route,
            user_id=USER_ID,
            attachments=[],
            prompt="Transcribe.",
            schema=SimpleNamespace(model_json_schema=dict),
            quota=self.quota,
        )

    async def test_the_users_own_key_transcribes_with_a_note(self):
        transcript = await self.transcribe(
            _closed_port(),
            provider=openai_providers.AUTO_CODEX_FIRST,
            chain=(SHARED, OWN),
        )
        self.assertEqual(transcript.raw, "from the key")
        self.assertEqual(transcript.note, openai_providers.GATE_DOWN_NOTE)
        self.assertEqual(self.api.tokens, ["sk-own"])
        self.assertIsNone(await self.quota.codex_spent_until())

    async def test_without_auto_or_an_own_key_it_fails(self):
        for provider, chain in (
            (openai_providers.AUTO_CODEX_FIRST, (SHARED, ADMINS)),
            (openai_providers.CODEX, (OWN,)),
        ):
            with self.subTest(provider=provider):
                with self.assertRaisesRegex(
                    codex_util.CodexStreamError, "gate is down"
                ):
                    await self.transcribe(
                        _closed_port(), provider=provider, chain=chain
                    )
        self.assertEqual(self.api.tokens, [])


if __name__ == "__main__":
    unittest.main()
