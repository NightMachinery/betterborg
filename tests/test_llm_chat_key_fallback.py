"""Moving a request down the user's credential chain when a key fails."""

import asyncio
import logging
import builtins
import importlib
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from uniborg import codex_util, guest_util, key_sharing, llm_chat_config
from uniborg.constants import GPT_SOL
from uniborg.llm_util import RateLimitException


class _FakeLoop:
    def create_task(self, coro):
        coro.close()


builtins.borg = SimpleNamespace(loop=_FakeLoop())


async def _import_plugin():
    return importlib.import_module("llm_chat_plugins.llm_chat")


plugin = asyncio.run(_import_plugin())

from test_llm_chat_guest import BOT_USERNAME, _query  # noqa: E402

USER_ID = 999000773
OWNER_ID = 999000774


def _credential(key, kind=key_sharing.OWN, owner_id=USER_ID):
    return key_sharing.Credential(
        key, key_sharing.token_for(kind, owner_id), kind, owner_id
    )


def _error(name, status):
    exc = type(name, (Exception,), {})("boom")
    exc.status_code = status
    return exc


class GenerationSignalTests(unittest.TestCase):
    """`_generate_response` hands a key failure back only when a next key exists."""

    def request(self, **overrides):
        event = guest_util.GuestEvent(_query(f"{BOT_USERNAME} hi"))
        fields = dict(
            event=event,
            response_message=AsyncMock(),
            messages=[{"role": "user", "content": "hi"}],
            model="openai-api/gpt-sol-latest",
            model_capabilities={"vision": True},
            api_key="sk-first",
            prefs=SimpleNamespace(json_mode=False, enabled_tools=[]),
            prefix_effort=None,
            image_generation=False,
            warnings=[],
            reasoning_model=GPT_SOL,
            next_key_p=True,
        )
        fields.update(overrides)
        return plugin.GenerationRequest(**fields)

    def run_codex(self, request, error):
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    plugin.codex_util,
                    "stream_codex_response",
                    AsyncMock(side_effect=error),
                )
            )
            stack.enter_context(patch.object(plugin, "ACTIVE_LLM_TASKS", {}))
            stack.enter_context(patch.object(plugin.util, "edit_message"))
            return asyncio.run(plugin._generate_response(request))

    def codex_error(self, cause, text=""):
        error = codex_util.CodexStreamError(
            str(cause), codex_util.CodexResponse(text=text)
        )
        error.__cause__ = cause
        return error

    def test_a_rejected_openai_key_moves_on(self):
        with self.assertRaises(plugin._CredentialFailed) as raised:
            self.run_codex(
                self.request(), self.codex_error(_error("AuthenticationError", 401))
            )
        self.assertEqual(raised.exception.failure, key_sharing.KeyFailure.AUTH)

    def test_the_last_key_reports_the_error_instead(self):
        result = self.run_codex(
            self.request(next_key_p=False),
            self.codex_error(_error("AuthenticationError", 401)),
        )
        self.assertTrue(result.delivered)

    def test_a_partly_streamed_answer_is_not_retried(self):
        result = self.run_codex(
            self.request(),
            self.codex_error(_error("RateLimitError", 429), text="half an answer"),
        )
        self.assertTrue(result.delivered)

    def test_a_litellm_rate_limit_moves_on(self):
        call = AsyncMock(
            side_effect=RateLimitException(
                "API rate limit exceeded.",
                original_exception=_error("RateLimitError", 429),
            )
        )
        with ExitStack() as stack:
            stack.enter_context(patch.object(plugin, "_call_llm_with_retry", call))
            stack.enter_context(patch.object(plugin, "ACTIVE_LLM_TASKS", {}))
            with self.assertRaises(plugin._CredentialFailed) as raised:
                asyncio.run(
                    plugin._generate_response(
                        self.request(
                            model="openrouter/~openai/gpt-sol-latest",
                            api_key="sk-or-first",
                            surface=plugin.GenerationSurface.GUEST,
                        )
                    )
                )
        self.assertEqual(raised.exception.failure, key_sharing.KeyFailure.RATE_LIMIT)


class SpentKeysLastTests(unittest.TestCase):
    def test_openai_keys_known_to_be_spent_go_last(self):
        memory = plugin.openai_providers.QuotaMemory()
        asyncio.run(memory.mark_key_spent("sk-spent"))
        chain = [_credential("sk-spent"), _credential("sk-ok", key_sharing.SHARE, 7)]
        with patch.object(
            plugin, "_credential_chain", return_value=chain
        ), patch.object(plugin, "OPENAI_QUOTA", memory):
            ordered = asyncio.run(
                plugin._request_credentials(USER_ID, "openai", codex_access=False)
            )
        self.assertEqual([c.api_key for c in ordered], ["sk-ok", "sk-spent"])


class _CancellingTask:
    """The current task, with `cancelling()` on Pythons older than 3.11."""

    def __init__(self, task):
        self._task = task

    def __getattr__(self, name):
        return getattr(self._task, name)

    def cancelling(self):
        return 0


def _current_task_shim():
    if hasattr(asyncio.Task, "cancelling"):
        return None
    current_task = asyncio.current_task
    return lambda loop=None: _CancellingTask(current_task(loop))


class ChatHandlerFallbackTests(unittest.TestCase):
    def run_request(self, credentials, outcomes, *, admin=False):
        event = SimpleNamespace(
            id=1,
            sender_id=USER_ID,
            chat_id=456,
            grouped_id=None,
            is_private=True,
            text="hello",
            file=None,
            message=SimpleNamespace(text="hello"),
        )
        config = llm_chat_config.LLMChatConfig(("MAGIC_ADMINS",), ())
        generate = AsyncMock(side_effect=outcomes)
        with ExitStack() as stack:
            stack.enter_context(patch.object(plugin, "cleanup_completed_tasks"))
            stack.enter_context(patch.object(plugin, "AWAITING_INPUT_FROM_USERS", {}))
            stack.enter_context(
                patch.object(plugin.llm_db, "is_awaiting_key", return_value=False)
            )
            stack.enter_context(
                patch.object(
                    plugin.gemini_live_util.live_session_manager,
                    "is_live_mode_active",
                    return_value=False,
                )
            )
            stack.enter_context(
                patch.object(plugin.util, "isAdmin", new=AsyncMock(return_value=admin))
            )
            stack.enter_context(
                patch.object(plugin.llm_chat_config, "load_config", return_value=config)
            )
            stack.enter_context(
                patch.object(
                    plugin,
                    "_determine_context_mode_and_handle_transitions",
                    new=AsyncMock(return_value="recent"),
                )
            )
            stack.enter_context(
                patch.object(
                    plugin,
                    "_get_effective_model_and_service",
                    return_value=(plugin.DEFAULT_MODEL, "gemini"),
                )
            )
            stack.enter_context(
                patch.object(
                    plugin, "_request_credentials", AsyncMock(return_value=credentials)
                )
            )
            stack.enter_context(
                patch.object(plugin, "_start_topic_title", AsyncMock(return_value=None))
            )
            stack.enter_context(
                patch.object(
                    plugin, "_response_placeholder", AsyncMock(return_value=AsyncMock())
                )
            )
            stack.enter_context(
                patch.object(
                    plugin,
                    "build_conversation_history",
                    AsyncMock(
                        return_value=plugin.ConversationHistoryResult(
                            history=[{"role": "user", "content": "hello"}],
                            warnings=[],
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(plugin, "is_native_gemini_files_mode", return_value=False)
            )
            stack.enter_context(
                patch.object(plugin, "_user_display_name", return_value="Owner")
            )
            stack.enter_context(patch.object(plugin, "_generate_response", generate))
            shim = _current_task_shim()
            if shim is not None:
                stack.enter_context(patch.object(plugin.asyncio, "current_task", shim))
            asyncio.run(plugin.chat_handler(event))
        return generate

    def test_a_failed_key_moves_to_the_next_with_a_note(self):
        delivered = plugin.GenerationResult(
            text="", finish_reason=None, has_image=False, delivered=True
        )
        generate = self.run_request(
            [_credential("AQ.mine"), _credential("AQ.theirs", key_sharing.SHARE, 7)],
            [plugin._CredentialFailed(key_sharing.KeyFailure.CREDIT), delivered],
        )
        first, second = (call.args[0] for call in generate.await_args_list)
        self.assertEqual((first.api_key, first.next_key_p), ("AQ.mine", True))
        self.assertEqual((second.api_key, second.next_key_p), ("AQ.theirs", False))
        self.assertIn(
            "Your own key was out of credit, so I used the key Owner shares with you.",
            second.warnings,
        )


class KeysPanelTests(unittest.TestCase):
    def setUp(self):
        self.user, self.owner = 999000775, 999000776
        plugin.llm_db.set_api_key(user_id=self.user, service="openai", key="sk-u")
        plugin.llm_db.set_api_key(user_id=self.owner, service="openai", key="sk-o")
        key_sharing.share_key(
            owner_id=self.owner, recipient_id=self.user, service="openai"
        )
        key_sharing.set_source_enabled(
            user_id=self.user,
            service="openai",
            token=f"share:{self.owner}",
            enabled=True,
        )
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            patch.object(
                plugin, "_user_display_name", side_effect=lambda uid: f"U{uid}"
            )
        )
        stack.enter_context(
            patch.object(plugin, "_roster_codex_access", return_value=False)
        )

    def labels(self, buttons):
        return [plugin.tg_compat.button_text(b) for row in buttons for b in row]

    def test_the_recipient_sees_the_order_but_never_a_key(self):
        text, buttons = plugin._keys_panel(self.user, viewer_id=self.user)
        self.assertIn("1. Your own key", text)
        self.assertIn(f"2. Shared by U{self.owner}", text)
        self.assertNotIn("sk-", text)
        self.assertIn("Order: OpenAI", " ".join(self.labels(buttons)))

    def test_an_admin_sees_another_users_keys_in_the_third_person(self):
        text, _ = plugin._keys_panel(self.user, viewer_id=self.owner + 1)
        self.assertIn("1. Own key", text)
        text, _ = plugin._key_order_panel(self.user, "openai", viewer_id=self.owner + 1)
        self.assertIn("1. Own key", text)

    def test_the_owner_sees_the_share_with_a_revoke_button(self):
        text, buttons = plugin._keys_panel(self.owner, viewer_id=self.owner)
        self.assertIn(f"OpenAI → U{self.user} ({self.user})", text)
        self.assertIn(f"✖ OpenAI → U{self.user}", self.labels(buttons))


class AdminShareScopeTests(unittest.TestCase):
    CHAIN = [
        _credential("sk-admin", key_sharing.ADMIN, 7),
        _credential("sk-friend", key_sharing.SHARE, 8),
    ]

    def credentials(self, model):
        with patch.object(plugin, "_credential_chain", return_value=self.CHAIN):
            return asyncio.run(
                plugin._request_credentials(
                    USER_ID, "openai", codex_access=True, model=model
                )
            )

    def test_the_admin_share_pays_only_for_gpt_families(self):
        self.assertEqual(
            [c.kind for c in self.credentials("openai-api/gpt-sol-latest")],
            [key_sharing.ADMIN, key_sharing.SHARE],
        )
        self.assertEqual(
            [c.kind for c in self.credentials("openai/gpt-5-pro")],
            [key_sharing.SHARE],
        )

    def test_an_empty_openai_chain_finds_no_key_behind_it(self):
        with patch.object(plugin, "get_effective_api_key", return_value="sk-admin"):
            self.assertIsNone(plugin._chainless_api_key(USER_ID, "openai"))
            self.assertEqual(plugin._chainless_api_key(USER_ID, "codex"), "sk-admin")


class KeyPressTests(unittest.TestCase):
    def setUp(self):
        self.user, self.owner = 999000777, 999000778
        plugin.llm_db.set_api_key(user_id=self.user, service="openai", key="sk-u2")
        plugin.llm_db.set_api_key(user_id=self.owner, service="openai", key="sk-o2")
        key_sharing.share_key(
            owner_id=self.owner, recipient_id=self.user, service="openai"
        )
        key_sharing.set_source_enabled(
            user_id=self.user,
            service="openai",
            token=f"share:{self.owner}",
            enabled=True,
        )
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            patch.object(plugin, "_roster_codex_access", return_value=False)
        )
        stack.enter_context(
            patch.object(plugin, "_user_display_name", return_value="U")
        )

    def press(self, data, *, sender_id=None):
        event = SimpleNamespace(
            sender_id=sender_id or self.user, answer=AsyncMock(), edit=AsyncMock()
        )
        asyncio.run(plugin._keys_press_handler(event, data))
        return event

    def tokens(self):
        return [
            c.token for c in key_sharing.chain(self.user, "openai", codex_access=False)
        ]

    def test_buttons_name_the_key_not_its_position(self):
        self.press(f"m:{self.user}:openai:s{self.owner}:-1")
        self.assertEqual(self.tokens(), [f"share:{self.owner}", "own"])

    def test_a_stale_or_malformed_button_changes_nothing(self):
        for data in (
            f"m:{self.user}:openai:s1:-1",
            f"m:{self.user}:openai:o:5",
            f"t:{self.user}:openai",
            f"r:{self.user}:openai:x",
        ):
            event = self.press(data)
            self.assertTrue(event.answer.await_args.kwargs.get("alert"), data)
        self.assertEqual(self.tokens(), ["own", f"share:{self.owner}"])

    def test_declining_a_share_turns_it_off_and_stays_off(self):
        for _ in range(2):
            self.press(f"d:{self.user}:openai:s{self.owner}")
        self.assertEqual(self.tokens(), ["own"])

    def test_accepting_a_share_turns_it_on(self):
        self.press(f"d:{self.user}:openai:s{self.owner}")
        for _ in range(2):
            self.press(f"u:{self.user}:openai:s{self.owner}")
        self.assertEqual(self.tokens(), ["own", f"share:{self.owner}"])

    def test_only_the_recipient_can_accept(self):
        self.press(f"d:{self.user}:openai:s{self.owner}")
        with patch.object(plugin, "_codex_users_admin", AsyncMock(return_value=False)):
            event = self.press(
                f"u:{self.user}:openai:s{self.owner}", sender_id=self.owner
            )
        self.assertTrue(event.answer.await_args.kwargs["alert"])
        self.assertEqual(self.tokens(), ["own"])

    def test_names_lose_markdown(self):
        self.assertEqual(
            plugin._markup_free("[click](http://x) *a*"), "clickhttp://x a"
        )


class ShareOfferTests(unittest.TestCase):
    """/shareKey: the recipient decides, and an id does not reveal a name."""

    def setUp(self):
        self.owner, self.recipient = 999000780, 999000781
        plugin.llm_db.set_api_key(user_id=self.owner, service="gemini", key="AQ.o")
        self.borg = SimpleNamespace(
            get_entity=AsyncMock(side_effect=AssertionError), send_message=AsyncMock()
        )
        self.info = AsyncMock()
        for target, name, value in (
            (plugin, "borg", self.borg),
            (plugin, "send_info_message", self.info),
            (plugin, "logger", logging.getLogger("test.share")),
            (plugin, "BOT_ID", 1),
            (plugin, "_KEY_OFFERS", guest_util.CallLimiter(window_seconds=86400)),
            (plugin, "_roster_codex_access", lambda user_id: False),
            (plugin, "_user_display_name", lambda user_id: f"Name{user_id}"),
        ):
            patcher = patch.object(target, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(
            key_sharing.revoke_share,
            owner_id=self.owner,
            recipient_id=self.recipient,
            service="gemini",
        )

    def offer(self):
        """Sends the command and presses Share; returns the edited text."""
        groups = {1: "gemini", 2: str(self.recipient)}
        event = SimpleNamespace(
            sender_id=self.owner,
            pattern_match=SimpleNamespace(group=groups.__getitem__),
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        asyncio.run(plugin.share_key_handler(event))
        ((_, token),) = [k for k in plugin.KEY_SHARE_PENDING if k[0] == self.owner]
        asyncio.run(plugin._keys_press_handler(event, f"s:{token}"))
        return event.edit.await_args.args[0]

    def chain(self):
        return plugin._credential_chain(self.recipient, "gemini")

    def test_the_key_is_unused_until_the_recipient_accepts(self):
        self.assertIn("once they accept", self.offer())
        self.assertEqual(self.chain(), [])
        (accept,), (decline,) = self.borg.send_message.await_args.kwargs["buttons"]
        self.assertIn("Use this key", plugin.tg_compat.button_text(accept))
        data = f"u:{self.recipient}:gemini:s{self.owner}"
        self.assertIn(data.encode(), bytes(accept))
        event = SimpleNamespace(
            sender_id=self.recipient, answer=AsyncMock(), edit=AsyncMock()
        )
        asyncio.run(plugin._keys_press_handler(event, data))
        self.assertEqual([c.owner_id for c in self.chain()], [self.owner])

    def test_the_answer_is_the_same_when_the_recipient_cannot_be_told(self):
        told = self.offer()
        key_sharing.revoke_share(
            owner_id=self.owner, recipient_id=self.recipient, service="gemini"
        )
        self.borg.send_message.side_effect = RuntimeError("no such chat")
        self.assertEqual(self.offer(), told)
        self.assertIn("start this bot first", told)
        self.assertEqual(self.chain(), [])

    def test_a_user_can_make_a_few_offers_a_day(self):
        for _ in range(plugin.KEY_OFFERS_PER_DAY):
            self.assertIn("once they accept", self.offer())
            key_sharing.revoke_share(
                owner_id=self.owner, recipient_id=self.recipient, service="gemini"
            )
        self.assertIn("Not shared", self.offer())
        self.assertEqual(self.borg.send_message.await_count, plugin.KEY_OFFERS_PER_DAY)
        self.assertFalse(
            key_sharing.revoke_share(
                owner_id=self.owner, recipient_id=self.recipient, service="gemini"
            )
        )

    def test_an_id_shows_no_name_before_the_recipient_accepts(self):
        name = f"Name{self.recipient}"
        shown = [self.offer()] + [str(call) for call in self.info.await_args_list]
        shown.append(plugin._keys_panel(self.owner, viewer_id=self.owner)[0])
        for text in shown:
            self.assertNotIn(name, text)
        key_sharing.set_source_enabled(
            user_id=self.recipient,
            service="gemini",
            token=f"share:{self.owner}",
            enabled=True,
        )
        text, _ = plugin._keys_panel(self.owner, viewer_id=self.owner)
        self.assertIn(name, text)

    def start(self):
        event = SimpleNamespace(sender_id=self.recipient, reply=AsyncMock())
        ask = AsyncMock()
        with (
            patch.object(plugin.llm_db, "request_api_key_message", ask),
            patch.object(
                plugin.user_manager,
                "get_gemini_provider",
                return_value=plugin.gemini_providers.AI_STUDIO,
            ),
        ):
            asyncio.run(plugin.start_handler(event))
        return ask.await_count, event.reply.await_args

    def test_start_asks_for_a_key_until_one_is_accepted_and_names_its_owner(self):
        self.offer()
        self.assertEqual(self.start(), (1, None))
        key_sharing.set_source_enabled(
            user_id=self.recipient,
            service="gemini",
            token=f"share:{self.owner}",
            enabled=True,
        )
        asked, reply = self.start()
        self.assertEqual(asked, 0)
        self.assertIn(f"the key Name{self.owner} shares with you", reply.args[0])


if __name__ == "__main__":
    unittest.main()
