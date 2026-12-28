"""The Transcribe settings in the `/codexUsers` panel of the chat bot."""

import asyncio
import builtins
import contextlib
import dataclasses
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from stt_fakes import MemoryStore
from test_codex_users import Event, config, llm_chat
from uniborg import (
    llm_chat_config,
    openai_providers,
    stt_models,
    stt_preferences,
    stt_providers,
    tg_compat,
)
from uniborg.constants import GPT_ASTRA

USER = 123


class TranscribePanelTests(unittest.TestCase):
    def setUp(self):
        self.saved = {}
        self.keys = {}
        self.user = llm_chat_config.CodexUser(USER, "Ada", False, False)
        self.preferences = stt_preferences.SttPreferences(store=MemoryStore(self.saved))

    def press(self, data, *, admin=True):
        """Sends button DATA; the access update is applied to `self.user`."""
        event = Event()
        event.data = data.encode()

        def update(user_id, *, capability, enabled):
            self.user = dataclasses.replace(self.user, **{capability: enabled})
            return config(users=(self.user,))

        entity = SimpleNamespace(
            id=USER, first_name="Ada", last_name=None, username=None, is_self=False
        )
        prefs = llm_chat.UserPrefs(model="model", thinking_by_model={})
        with contextlib.ExitStack() as stack:
            for patcher in (
                patch.object(
                    llm_chat, "_codex_users_admin", AsyncMock(return_value=admin)
                ),
                patch.object(llm_chat, "STT_PREFERENCES", self.preferences),
                patch.object(
                    llm_chat.llm_chat_config,
                    "load_config",
                    side_effect=lambda: config(users=(self.user,)),
                ),
                patch.object(
                    llm_chat.llm_chat_config, "update_user_access", side_effect=update
                ),
                patch.object(
                    builtins.borg,
                    "get_entity",
                    AsyncMock(return_value=entity),
                    create=True,
                ),
                patch.object(llm_chat.user_manager, "get_prefs", return_value=prefs),
                patch.object(
                    llm_chat.llm_db,
                    "get_api_key",
                    side_effect=lambda user_id, service: self.keys.get(service),
                ),
                patch.object(llm_chat.chatgpt_plan, "linked", return_value=False),
            ):
                stack.enter_context(patcher)
            asyncio.run(llm_chat.callback_handler(event))
        return event

    def text(self, event):
        return event.edit.await_args.args[0]

    def buttons(self, event):
        return {
            tg_compat.button_data_text(button): tg_compat.button_text(button)
            for row in event.edit.await_args.kwargs["buttons"]
            for button in row
        }

    def test_detail_shows_provider_model_and_grant(self):
        self.keys["vertex"] = "key"
        self.preferences.set_provider(USER, stt_providers.VERTEX)
        event = self.press(f"cu:u:{USER}")
        text = self.text(event)
        self.assertIn("Codex in Transcribe: off (follows the Codex grant)", text)
        label = stt_providers.PROVIDERS[stt_providers.VERTEX].label
        self.assertIn(f"Provider: {label}\nModel: Auto", text)
        self.assertNotIn("no key for this provider", text)
        self.assertIn("GPT provider: ", text)
        self.assertIn("Gemini provider: ", text)
        buttons = self.buttons(event)
        self.assertEqual(buttons[f"cu:a:{USER}:t:1"], "Enable in Transcribe")
        self.assertIn(f"cu:st:{USER}", buttons)

    def test_enabling_moves_a_user_without_a_key_to_gpt(self):
        event = self.press(f"cu:a:{USER}:t:1")
        self.assertTrue(self.user.stt_enabled)
        self.assertFalse(self.user.codex_enabled)
        self.assertEqual(self.preferences.provider(USER), stt_providers.OPENAI)
        self.assertIn("now uses GPT", event.answer.await_args.args[0])
        self.assertIn("Codex in Transcribe: on", self.text(event))

    def test_enabling_keeps_a_provider_that_works(self):
        self.keys["gemini"] = "key"
        event = self.press(f"cu:a:{USER}:t:1")
        self.assertEqual(self.preferences.provider(USER), stt_providers.GEMINI)
        self.assertNotIn("GPT", event.answer.await_args.args[0])

    def test_disabling_leaves_the_settings(self):
        self.user = llm_chat_config.CodexUser(USER, "Ada", True, False)
        self.preferences.set_provider(USER, stt_providers.OPENAI)
        self.press(f"cu:a:{USER}:t:0")
        self.assertIs(self.user.stt_enabled, False)
        self.assertTrue(self.user.codex_enabled)
        self.assertEqual(self.preferences.provider(USER), stt_providers.OPENAI)

    def test_provider_backend_and_model_can_be_changed(self):
        event = self.press(f"cu:sp:{USER}:openai")
        self.assertEqual(self.preferences.provider(USER), stt_providers.OPENAI)
        buttons = self.buttons(event)
        self.assertIn(f"cu:sb:{USER}:codex", buttons)
        self.assertNotIn(f"cu:sb:{USER}:{openai_providers.CHATGPT_PLAN}", buttons)
        self.assertNotIn(f"cu:sp:{USER}:{stt_providers.ANTIGRAVITY}", buttons)

        event = self.press(f"cu:sb:{USER}:codex")
        self.assertEqual(self.preferences.openai_backend(USER), openai_providers.CODEX)
        self.assertTrue(self.buttons(event)[f"cu:sb:{USER}:codex"].startswith("✅"))

        event = self.press(f"cu:sm:{USER}:openai:gpt-astra")
        self.assertEqual(self.preferences.model(USER), GPT_ASTRA)
        self.press(f"cu:sm:{USER}:openai:auto")
        self.assertEqual(self.preferences.model(USER), stt_models.AUTO)

    def test_every_button_fits_and_only_offers_models_of_the_provider(self):
        user = dataclasses.replace(self.user, id=2**52)
        for provider in (
            stt_providers.GEMINI,
            stt_providers.VERTEX,
            stt_providers.OPENAI,
        ):
            with (
                self.subTest(provider=provider),
                patch.object(llm_chat, "STT_PREFERENCES", self.preferences),
            ):
                self.preferences.set_provider(user.id, provider)
                rows = llm_chat._codex_user_stt_buttons(user)
                data = [tg_compat.button_data(button) for row in rows for button in row]
                self.assertTrue(all(len(item) <= 64 for item in data))
                models = [item for item in data if item.startswith(b"cu:sm:")]
                self.assertEqual(
                    len(models), len(stt_providers.model_options(provider))
                )

    def test_bad_or_stale_buttons_change_nothing(self):
        for data in (
            f"cu:sp:{USER}:antigravity",
            f"cu:sp:{USER}:nobody",
            f"cu:sb:{USER}:openrouter",
            f"cu:sm:{USER}:vertex:3.8-flash",
            f"cu:sm:{USER}:gemini:gpt-astra",
            f"cu:sm:{USER}:gemini",
            "cu:sp:999:vertex",
        ):
            with self.subTest(data=data):
                event = self.press(data)
                self.assertIn("invalid or stale", event.answer.await_args.args[0])
                self.assertEqual(self.saved, {})

    def test_only_admins_may_press(self):
        event = self.press(f"cu:sp:{USER}:vertex", admin=False)
        self.assertEqual(self.saved, {})
        event.edit.assert_not_awaited()

    def test_a_failed_save_is_shown(self):
        failure = stt_preferences.PreferencesError(stt_preferences.SAVE_FAILED)
        with patch.object(self.preferences.store, "update", side_effect=failure):
            event = self.press(f"cu:sp:{USER}:vertex")
        self.assertEqual(event.answer.await_args.args[0], stt_preferences.SAVE_FAILED)
