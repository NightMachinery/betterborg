"""Owner-bound Google login and the Telegram ACP tool boundary."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

import pytest
from telethon import errors, types
from telethon.tl.types import PeerChannel, PeerUser
from test_llm_chat_vertex import plugin

from uniborg import antigravity, gemini_providers


def login_link():
    params = urlencode(
        {
            "redirect_uri": "http://127.0.0.1:45678/",
            "state": "test-state",
        }
    )
    return antigravity.LoginLink.from_output(
        f"Open the following link: https://accounts.google.com/o/oauth2/v2/auth?{params}"
    )


def callback_query():
    return "http://127.0.0.1:45678/?state=test-state&code=test-code"


def test_accepts_only_matching_google_issued_return():
    link = login_link()
    assert link.callback(callback_query()) == "/?state=test-state&code=test-code"
    for bad in (
        callback_query().replace("45678", "45679"),
        callback_query().replace("test-state", "other"),
        callback_query().replace("127.0.0.1", "10.0.0.1"),
        callback_query() + "&state=test-state",
        callback_query() + "#fragment",
    ):
        assert link.callback(bad) is None
    assert "test-state" not in repr(link)


def test_callback_is_owner_bound_and_single_use():
    async def scenario():
        backend = antigravity.Antigravity()
        release = asyncio.Event()
        handled = []
        client = SimpleNamespace(
            login_url=asyncio.get_running_loop().create_future(),
            complete_login=AsyncMock(),
        )
        client.login_url.set_result(login_link())

        async def authenticate(method, **params):
            assert (method, params["methodId"]) == ("authenticate", "oauth-personal")
            await release.wait()

        async def complete(link, target):
            handled.append(target)
            release.set()

        client.request = authenticate
        client.complete_login.side_effect = complete

        @asynccontextmanager
        async def worker(user_id):
            assert user_id == 1
            yield client

        with (
            patch.object(backend, "worker", worker),
            patch.object(antigravity, "linked", side_effect=[False, True]),
        ):
            await backend.start_login(1)
            assert not await backend.finish_login(2, callback_query())
            assert not await backend.finish_login(
                1, callback_query().replace("test-state", "wrong")
            )
            first, replay = await asyncio.gather(
                backend.finish_login(1, callback_query()),
                backend.finish_login(1, callback_query()),
            )
            assert (first, replay) == (True, False)
            assert handled == ["/?state=test-state&code=test-code"]

    asyncio.run(scenario())


def test_session_exposes_only_requested_web_search_and_no_client_tools():
    async def scenario():
        client = antigravity.Client(None, "worker")
        client.request = AsyncMock(return_value={"sessionId": "unique"})
        await client.new_session(search=True)
        client.request.assert_awaited_once_with(
            "session/new",
            cwd="/work",
            mcpServers=[],
            _meta={"antigravity": {"enabledTools": ["search_web"]}},
        )
        client.send = AsyncMock()
        await client.dispatch({"id": 12, "method": "session/request_permission"})
        client.send.assert_awaited_once_with(
            id=12,
            result={"outcome": {"outcome": "cancelled"}},
        )
        await client.dispatch({"id": 13, "method": "terminal/create"})
        assert client.send.call_args.kwargs["error"]["code"] == -32601
        search = {
            "sessionId": "unique",
            "toolCall": {"title": "Run search_web?", "kind": "search"},
            "options": [{"optionId": "allow", "kind": "allow_once"}],
        }
        assert client.permission(search) == {"outcome": "selected", "optionId": "allow"}
        assert client.permission({**search, "sessionId": "other"}) == {
            "outcome": "cancelled"
        }
        search["toolCall"]["kind"] = "execute"
        assert client.permission(search) == {"outcome": "cancelled"}

    asyncio.run(scenario())


def test_an_admin_must_use_their_own_private_chat():
    with patch.object(plugin.util, "is_admin_by_id", side_effect=lambda uid: uid == 7):
        for sender, chat, private, outgoing, allowed in [
            (7, 7, True, False, True),
            (7, 8, True, False, False),
            (8, 8, True, False, False),
            (7, 7, False, False, False),
            (7, 7, True, True, False),
        ]:
            assert (
                plugin._antigravity_admin(
                    SimpleNamespace(
                        sender_id=sender,
                        chat_id=chat,
                        is_private=private,
                        out=outgoing,
                    )
                )
                is allowed
            )


@pytest.mark.parametrize("guest", [False, True])
def test_chat_turn_requires_a_verified_admin_sender(monkeypatch, guest):
    monkeypatch.setattr(plugin.util, "is_admin_by_id", lambda uid: uid == 7)
    event = SimpleNamespace(
        is_private=False, is_group=True, is_guest=guest, out=False,
        sender_id=7, message=SimpleNamespace(from_id=PeerUser(7)),
    )
    assert plugin._antigravity_turn_allowed(event)
    assert not plugin._antigravity_admin(event)
    event.message.from_id = PeerChannel(7)
    assert not plugin._antigravity_turn_allowed(event)
    event.message.from_id = PeerUser(8)
    event.sender_id = 8
    assert not plugin._antigravity_turn_allowed(event)
    event.message.from_id = PeerUser(7)
    event.sender_id = 7
    monkeypatch.setattr(plugin, "ANTIGRAVITY_CHAT_GUESTS" if guest else "ANTIGRAVITY_CHAT_GROUPS", False)
    assert not plugin._antigravity_turn_allowed(event)


def test_antigravity_dispatch_has_no_key_fallback():
    async def scenario():
        with (
            patch.object(antigravity, "linked", return_value=False),
            patch.object(
                plugin,
                "_request_credentials",
                new_callable=AsyncMock,
            ) as credentials,
        ):
            request = plugin.RequestModel(
                model=plugin.DEFAULT_MODEL, service=gemini_providers.AI_STUDIO
            )
            keyed = await plugin._keyed_request(
                request,
                user_id=7,
                codex_access=True,
                service=gemini_providers.ANTIGRAVITY,
            )
            assert keyed.api_key is None
            credentials.assert_not_awaited()

    asyncio.run(scenario())


def test_helium_uses_its_newest_listed_stand_in():
    def select(*ids):
        models = {"availableModels": [{"modelId": name} for name in ids]}
        return antigravity.select_model({"models": models}, "gemini/gemini-helium")

    flash, hydrogen = "gemini-3.8-flash-high", "gemini-4-hydrogen-high"
    assert select(flash) == flash
    assert select(flash, hydrogen) == hydrogen
    assert select(flash, hydrogen, "gemini-helium") == "gemini-helium"
    with pytest.raises(antigravity.AntigravityError, match="gemini-helium"):
        select("gemini-4-neon-high")


def test_select_only_the_requested_model_on_the_accounts_list():
    session = {
        "models": {
            "availableModels": [
                {"modelId": "gemini-3.8-flash-high"},
                {"modelId": "gemini-4-hydrogen-xhigh"},
            ]
        }
    }
    assert (
        antigravity.select_model(session, plugin.GEMINI_FLASH_LATEST)
        == "gemini-3.8-flash-high"
    )
    assert (
        antigravity.select_model(
            session,
            "gemini/gemini-4-hydrogen",
            "xhigh",
        )
        == "gemini-4-hydrogen-xhigh"
    )
    with pytest.raises(antigravity.AntigravityError, match="unavailable"):
        antigravity.select_model(session, "gemini/gemini-4-neon")


def test_worker_slot_is_shared_across_clients(tmp_path, monkeypatch):
    monkeypatch.setattr(antigravity, "PROFILES", tmp_path)
    with (
        antigravity._worker_slot(),
        pytest.raises(antigravity.AntigravityError, match="already in use"),
        antigravity._worker_slot(),
    ):
        pytest.fail("Two workers held the same server slot.")
    with antigravity._worker_slot():
        pass


def test_quota_uses_rich_markdown_and_skips_empty_session():
    async def scenario():
        event = SimpleNamespace(is_private=True)
        with (
            patch.object(
                plugin.tg_raw,
                "send_rich_markdown",
                new_callable=AsyncMock,
            ) as send,
            patch.object(plugin, "_thread_topic_id", return_value=None),
        ):
            await plugin._show_antigravity_quota(
                event,
                "### Session Usage\n- data not available yet\n\n### Quota Limits\n- **Weekly**",
            )
        assert send.await_args.args[1].endswith("### Quota Limits\n- **Weekly**")
        assert "Session Usage" not in send.await_args.args[1]

    asyncio.run(scenario())


@pytest.mark.parametrize("edit_refused", [False, True])
def test_signin_callback_updates_the_original_card_in_the_bot_that_sent_it(edit_refused):
    async def scenario():
        from uniborg import antigravity_telegram, tg_compat

        event = SimpleNamespace(
            sender_id=7, chat_id=7, is_private=True, out=False,
            raw_text=callback_query(), delete=AsyncMock(),
            client=SimpleNamespace(is_bot=AsyncMock(return_value=True)),
        )
        card = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        if edit_refused:
            card.edit.side_effect = errors.MessageEditTimeExpiredError(request=None)
        task = asyncio.get_running_loop().create_future()
        task.set_result(True)
        other_bot = antigravity_telegram.TelegramLogin(
            cancel_input=lambda _: None, on_connected=lambda _: "Wrong bot.",
        )
        with (
            patch.object(plugin.util, "is_admin_by_id", side_effect=lambda uid: uid == 7),
            patch.object(antigravity, "linked", return_value=False),
            patch.object(antigravity.backend, "start_login", AsyncMock(return_value=login_link())) as start,
            patch.object(antigravity.backend, "accept_callback", return_value=task) as accept,
            patch.object(plugin.user_manager, "set_gemini_provider") as set_provider,
            patch.object(plugin.llm_db, "is_awaiting_key", return_value=False),
            patch.object(antigravity_telegram.llm_util, "send_info_message", AsyncMock(return_value=card)) as send,
        ):
            await plugin.antigravity_login.start(SimpleNamespace(
                sender_id=8, chat_id=8, is_private=True, out=False,
            ))
            start.assert_not_awaited()
            await plugin.antigravity_login.start(event)
            start.assert_awaited_once_with(7)
            button = send.await_args.kwargs["buttons"][0][0]
            assert tg_compat.button_url(button) == login_link().url
            with pytest.raises(plugin.events.StopPropagation):
                await other_bot.finish(event)
            accept.assert_not_called()
            assert "same bot DM" in send.await_args.args[1]
            with pytest.raises(plugin.events.StopPropagation):
                await plugin.antigravity_login.finish(event)
            accept.assert_called_once_with(7, callback_query())
        assert event.delete.await_count == 2
        set_provider.assert_called_once_with(7, gemini_providers.ANTIGRAVITY)
        card.edit.assert_awaited_once()
        assert "connected across Chat, Transcribe, and Imagine" in card.edit.await_args.args[0]
        markup = card.edit.await_args.kwargs["buttons"]
        assert isinstance(markup, types.ReplyInlineMarkup) and markup.rows == []
        if edit_refused:
            card.delete.assert_awaited_once()
            assert "Google connected" in send.await_args.args[1]
        else:
            card.delete.assert_not_awaited()
            assert send.await_count == 2

    asyncio.run(scenario())


def test_only_completed_inline_acp_image_is_delivered():
    async def scenario():
        import base64

        client = antigravity.Client(None, "worker")
        client.request = AsyncMock(return_value={"sessionId": "unique"})
        await client.new_session(images=True)
        assert client.request.await_args.kwargs["_meta"]["antigravity"][
            "enabledTools"
        ] == ["generate_image"]
        client.on_image = AsyncMock()
        data = b"\x89PNG\r\n\x1a\nfixture"
        frame = {
            "method": "session/update",
            "params": {
                "sessionId": "unique",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "status": "in_progress",
                    "content": [
                        {
                            "type": "content",
                            "content": {
                                "type": "image",
                                "mimeType": "image/png",
                                "data": base64.b64encode(data).decode(),
                            },
                        }
                    ],
                    "rawOutput": {"imagePath": "/ignored"},
                },
            },
        }
        await client.dispatch(frame)
        client.on_image.assert_not_awaited()
        frame["params"]["update"]["status"] = "completed"
        await client.dispatch(frame)
        client.on_image.assert_awaited_once_with(data, "png")

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [False, True])
def test_transcription_waits_without_starting_a_second_worker(
    tmp_path,
    monkeypatch,
    cancel,
):
    monkeypatch.setattr(antigravity, "PROFILES", tmp_path)
    monkeypatch.setattr(antigravity, "WORKER_POLL_INTERVAL", 0.01)

    async def run():
        active = antigravity.Antigravity()
        transcribe = antigravity.Antigravity()
        waiting = asyncio.Event()
        started = []

        @asynccontextmanager
        async def fake_worker(owner):
            started.append(owner)
            yield owner

        monkeypatch.setattr(antigravity, "_worker", fake_worker)

        async def request():
            async with transcribe.worker(2, wait=True, on_wait=waiting.set) as worker:
                return worker

        async with active.worker(1):
            task = asyncio.create_task(request())
            try:
                await asyncio.wait_for(waiting.wait(), 1)
                assert started == [1]
                if cancel:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
            finally:
                if not waiting.is_set():
                    task.cancel()
        if cancel:
            assert started == [1]
        else:
            assert await asyncio.wait_for(task, 1) == 2
            assert started == [1, 2]
        with antigravity._worker_slot():
            pass

    asyncio.run(run())


def test_wait_expiry_never_claims_the_busy_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(antigravity, "PROFILES", tmp_path)
    monkeypatch.setattr(antigravity, "WORKER_WAIT_TIMEOUT", 0.02)

    async def run():
        backend = antigravity.Antigravity()
        with antigravity._worker_slot():
            with pytest.raises(antigravity.WorkerBusy):
                async with backend.worker(1):
                    pytest.fail("Account management should still fail fast.")
            with pytest.raises(antigravity.AntigravityError, match="stayed busy"):
                async with backend.worker(1, wait=True):
                    pytest.fail("A timed-out job should never start.")

    asyncio.run(run())


def test_systemd_transport_sign_in_logout_and_profile_status(monkeypatch, request):
    import shutil
    import tempfile
    from pathlib import Path

    from uniborg import antigravity_protocol as protocol, antigravity_worker as worker

    # The worker and egress sockets live under this root, and AF_UNIX paths
    # are limited to about 104 bytes. Pytest's tmp_path on macOS is longer.
    tmp_path = Path(tempfile.mkdtemp(prefix="ag-", dir="/tmp"))
    request.addfinalizer(lambda: shutil.rmtree(tmp_path, ignore_errors=True))

    state = tmp_path / "state"
    (state / "profiles").mkdir(parents=True)
    (state / "linked").mkdir()
    (tmp_path / "egress").mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(protocol, "STATE_DIR", state)
    monkeypatch.setattr(protocol, "EGRESS_DIR", tmp_path / "egress")
    monkeypatch.setattr(protocol, "SOCKET_PATH", tmp_path / "worker.sock")
    monkeypatch.setattr(protocol, "WORKDIR", str(scratch / "work"))
    monkeypatch.setattr(protocol, "CONFIGURED", tmp_path / "enabled")
    protocol.CONFIGURED.touch()
    monkeypatch.setattr(worker, "SCRATCH", scratch)
    monkeypatch.setattr(worker.network, "PROXY_PORT", 0)
    old_profile = state / "profiles" / "7"
    old_profile.mkdir()
    (old_profile / "AGENTS.md").write_text("persistent instructions")
    (old_profile / "skills").mkdir()
    agent = tmp_path / "fake_agent.py"
    agent.write_text("""
import http.server
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlencode

token = Path(os.environ["GEMINI_HOME"]) / "antigravity-acp" / "acp_token.json"
assert not (token.parent.parent / "AGENTS.md").exists()
assert not (token.parent.parent / "skills").exists()
assert not list(Path.home().iterdir())
assert not list(Path.cwd().iterdir())

class Callback(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        token.write_text("synthetic grant")
        self.send_response(200)
        self.end_headers()

for line in sys.stdin:
    msg = json.loads(line)
    result = {}
    if msg["method"] == "initialize":
        result = {
            "protocolVersion": 1,
            "agentInfo": {"name": "antigravity-acp", "version": "1.5.0"},
        }
    elif msg["method"] == "authenticate":
        with http.server.HTTPServer(("127.0.0.1", 0), Callback) as server:
            query = urlencode({
                "redirect_uri": f"http://127.0.0.1:{server.server_port}/",
                "state": "synthetic-state",
            })
            print(f"https://accounts.google.com/o/oauth2/v2/auth?{query}", file=sys.stderr)
            server.handle_request()
    elif msg["method"] == "logout":
        token.unlink()
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
""")
    import sys

    spawn = asyncio.create_subprocess_exec

    async def fake_spawn(*args, **kwargs):
        assert args[-1] == "--agent"
        return await spawn(sys.executable, "-u", agent, **kwargs)

    monkeypatch.setattr(worker.asyncio, "create_subprocess_exec", fake_spawn)

    async def scenario():
        errors = []
        finished = asyncio.Event()

        async def accept(reader, writer):
            try:
                await worker.serve(reader, writer)
            except Exception as exc:
                errors.append(exc)
            finally:
                writer.close()
                await writer.wait_closed()
                finished.set()

        async with await asyncio.start_unix_server(accept, protocol.SOCKET_PATH):
            async with antigravity._worker(7) as client:
                assert not antigravity.linked(7)
                auth = asyncio.create_task(client.request("authenticate", methodId="oauth-personal"))
                link = await asyncio.wait_for(client.login_url, 5)
                with pytest.raises(antigravity.AntigravityError, match="sign-in failed"):
                    await client.complete_login(link, "/?state=wrong&code=test")
                target = "/?state=synthetic-state&code=test"
                await client.complete_login(link, target)
                await asyncio.wait_for(auth, 5)
                assert antigravity.linked(7)
                assert not antigravity.linked(8)
                with pytest.raises(antigravity.AntigravityError, match="sign-in failed"):
                    await client.complete_login(link, target)
                await client.request("logout")
                assert not antigravity.linked(7)
            await asyncio.wait_for(finished.wait(), 5)
        assert not errors
        assert not list(protocol.EGRESS_DIR.iterdir())

    asyncio.run(scenario())


def test_systemd_configuration_does_not_fall_back_to_docker(tmp_path, monkeypatch):
    from uniborg import antigravity_protocol as protocol

    monkeypatch.setattr(protocol, "CONFIGURED", tmp_path / "enabled")
    monkeypatch.setattr(protocol, "SOCKET_PATH", tmp_path / "missing")
    monkeypatch.setattr(protocol, "STATE_DIR", tmp_path / "worker-state")
    monkeypatch.setattr(antigravity, "PROFILES", tmp_path / "docker-profiles")
    token = antigravity.PROFILES / "7" / "antigravity-acp" / "acp_token.json"
    token.parent.mkdir(parents=True)
    token.touch()
    assert antigravity.linked(7)
    protocol.CONFIGURED.touch()
    assert not antigravity.available()
    assert not antigravity.linked(7)


def test_shared_gateway_uses_bound_operator_account_and_streams_queue(tmp_path, monkeypatch):
    import httpx
    import json

    from uniborg import antigravity_gateway

    token = tmp_path / "client-token"
    token.write_text("synthetic-test-token")
    monkeypatch.setenv("borg_antigravity_gateway_owner", "7")
    monkeypatch.setenv("borg_antigravity_gateway_socket", str(tmp_path / "gateway.sock"))
    monkeypatch.setenv("borg_antigravity_gateway_token_file", str(token))
    monkeypatch.setenv("borg_antigravity_gateway_account", "example")
    assert antigravity_gateway.OperatorEndpoint.for_user(8) is None

    def respond(request):
        assert request.url.path == "/v1/turns"
        assert request.headers["Authorization"] == "Bearer synthetic-test-token"
        body = json.loads(request.content)
        assert body["account"] == {"mode": "operator", "name": "example"}
        assert body["operation"] == "transcribe"
        assert body["model"] == "gemini/gemini-3.8-flash"
        assert body["media"] == [{"type": "audio", "mimeType": "audio/wav", "data": "YQ=="}]
        events = [
            {"type": "queued", "position": 2},
            {"type": "queued", "position": 1},
            {"type": "started"},
            {"type": "text", "text": "transcript"},
            {"type": "result", "result": {"stopReason": "end_turn"}},
            {"type": "done"},
        ]
        return httpx.Response(200, text="\n".join(map(json.dumps, events)) + "\n")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))

    async def scenario():
        progress = []
        on_text = AsyncMock()
        async with antigravity.backend.turn_worker(
            7, on_queue=progress.append, on_started=lambda: progress.append("started")
        ) as client:
            session = await client.new_session()
            await client.set_model(session, "gemini/gemini-3.8-flash", "low")
            result = await client.prompt("Transcribe", on_text, media=[
                {"type": "audio", "mimeType": "audio/wav", "data": "YQ=="}
            ])
        assert result["stopReason"] == "end_turn"
        assert progress == [2, 1, "started"]
        on_text.assert_awaited_once_with("transcript")

    asyncio.run(scenario())


@pytest.mark.parametrize("linked, code, status, expected", [
    (False, "login_required", 200, "Connect Google"),
    (True, "login_required", 200, "could not restore the saved Google sign-in"),
    (True, "provider_login_required", 200, "could not restore the saved Google sign-in"),
    (True, "rate_limited", 200, "Try again in 17s"),
    (True, "unsupported_operation", 403, "does not support the requested operation"),
])
def test_gateway_errors_explain_the_actual_failure_and_keep_the_reference(
    tmp_path, monkeypatch, linked, code, status, expected,
):
    import httpx

    from uniborg import antigravity_gateway

    token = tmp_path / "test-token"
    token.write_text("test-token")
    endpoint = antigravity_gateway.OperatorEndpoint("/example.sock", token, "main")
    monkeypatch.setattr(antigravity_gateway.OperatorEndpoint, "for_user", lambda _: endpoint)
    monkeypatch.setattr(antigravity, "linked", lambda _: linked)
    reference = "a" * 32
    response = httpx.Response(
        status, json={"type": "error", "code": code, "retry_after_seconds": 17},
        headers={"X-Request-ID": reference},
    )
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(lambda _: response))

    async def fail():
        async with antigravity.backend.turn_worker(7) as client:
            await client.prompt("example", AsyncMock())

    with pytest.raises(antigravity.AntigravityError) as error:
        asyncio.run(fail())
    assert expected in str(error.value)
    assert f"Reference {reference}." in str(error.value)


def test_systemd_startup_probe_preserves_failure_on_socket_reset(monkeypatch):
    from uniborg import antigravity_worker as worker

    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_eof()
        writer = SimpleNamespace(
            write=lambda _packet: None,
            drain=AsyncMock(),
            close=lambda: None,
            wait_closed=AsyncMock(side_effect=ConnectionResetError),
        )
        monkeypatch.setattr(worker.asyncio, "open_unix_connection", AsyncMock(
            return_value=(reader, writer),
        ))
        with pytest.raises(RuntimeError, match="No ACP response"):
            await worker.check_installed_socket()

    asyncio.run(scenario())
