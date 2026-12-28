"""Settings saved by releases that had more features still load."""

import unittest

from test_codex_users import llm_chat


class OldSettingsTests(unittest.TestCase):
    def test_fields_of_the_removed_live_mode_are_ignored(self):
        user = llm_chat.UserPrefs.model_validate(
            {"live_model": "gemini-2.0-flash-live-001", "json_mode": True}
        )
        chat = llm_chat.ChatPrefs.model_validate(
            {"live_mode_enabled": True, "tts_voice_override": "Kore"}
        )
        self.assertTrue(user.json_mode)
        self.assertEqual(chat.tts_voice_override, "Kore")
        self.assertNotIn("live_model", user.model_dump())
        self.assertNotIn("live_mode_enabled", chat.model_dump())
