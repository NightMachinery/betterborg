import re
import unittest

import pytest

from uniborg import llm_db


class GeminiApiKeyValidationTests(unittest.TestCase):
    def setUp(self):
        self.regex = llm_db.API_KEY_CONFIG["gemini"]["regex"]

    def assertGeminiKeyAccepted(self, key: str):
        self.assertTrue(llm_db.validate_api_key_format("gemini", key))
        self.assertIsNotNone(re.fullmatch(self.regex, key))

    def assertGeminiKeyRejected(self, key: str):
        self.assertFalse(llm_db.validate_api_key_format("gemini", key))
        self.assertIsNone(re.fullmatch(self.regex, key))

    def test_accepts_legacy_aiza_style_key(self):
        self.assertGeminiKeyAccepted("AIza" + "A" * 35)

    def test_accepts_aq_style_key(self):
        self.assertGeminiKeyAccepted("AQ." + "AbCdEf0123456789_-" * 3)

    def test_rejects_too_short_key(self):
        self.assertGeminiKeyRejected("AQ.short")

    def test_rejects_spaces_and_newlines(self):
        self.assertGeminiKeyRejected("AQ." + "A" * 25 + " with-space")
        self.assertGeminiKeyRejected("AQ." + "A" * 25 + "\n")

    def test_rejects_shell_punctuation_and_prose(self):
        self.assertGeminiKeyRejected("AQ." + "A" * 25 + "$")
        self.assertGeminiKeyRejected("this is not a gemini api key")

    def test_other_provider_prefixes_remain_invalid_for_gemini(self):
        self.assertGeminiKeyRejected("sk-or-v1-" + "A" * 40)
        self.assertGeminiKeyRejected("sk-" + "a" * 40)


class OpenAIApiKeyValidationTests(unittest.TestCase):
    def test_accepts_project_service_account_and_legacy_keys(self):
        for key in (
            "sk-proj-" + "Ab0_-" * 30,
            "sk-svcacct-" + "A" * 60,
            "sk-" + "a1B2" * 12,
        ):
            with self.subTest(key=key[:12]):
                self.assertTrue(llm_db.validate_api_key_format("openai", key))

    def test_rejects_openrouter_and_malformed_keys(self):
        for key in (
            "sk-or-v1-" + "a" * 64,
            "sk-short",
            "sk-proj-" + "A" * 30 + " space",
            "AIza" + "A" * 35,
        ):
            with self.subTest(key=key[:12]):
                self.assertFalse(llm_db.validate_api_key_format("openai", key))


class ApiKeyCommandPatternTests(unittest.TestCase):
    def test_multiple_bot_usernames_preserve_the_optional_key_capture(self):
        pattern = llm_db.gemini_api_key_command_pattern(("PrimaryBot", "@AliasAI"))
        for text, key in (
            ("/setgeminikey", None),
            ("/setgeminikey@primarybot synthetic-key", "synthetic-key"),
            ("/setgeminikey@ALIASAI", None),
        ):
            with self.subTest(text=text):
                match = re.match(pattern, text)
                self.assertIsNotNone(match)
                self.assertEqual(match.group(1), key)
        self.assertIsNone(re.match(pattern, "/setgeminikey@OtherAI"))
        self.assertIsNone(re.match(pattern, "/setgeminikey@AliasAIExtra"))

    def setUp(self):
        self.valid_key = "AQ." + "AbCdEf0123456789_-" * 3
        self.pattern = llm_db.gemini_api_key_command_pattern(bot_username="@SomeBot")

    def assertCommandMatches(self, text: str, expected_key: str | None):
        match = re.match(self.pattern, text)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), expected_key)

    def test_gemini_command_matches_inline_key_and_case(self):
        self.assertCommandMatches(f"/setgeminikey {self.valid_key}", self.valid_key)
        self.assertCommandMatches(f"/setGeminiKey {self.valid_key}", self.valid_key)

    def test_gemini_command_matches_optional_bot_username(self):
        self.assertCommandMatches(
            f"/setgeminikey@SomeBot {self.valid_key}", self.valid_key
        )

    def test_gemini_command_matches_without_inline_key(self):
        self.assertCommandMatches("/setgeminikey", None)
        self.assertCommandMatches("/setgeminikey@SomeBot", None)

    def test_gemini_command_rejects_embedded_text(self):
        self.assertIsNone(
            re.match(self.pattern, f"please /setgeminikey {self.valid_key}")
        )

    def test_trailing_prose_is_captured_for_central_validation(self):
        match = re.match(self.pattern, f"/setgeminikey {self.valid_key} extra prose")
        self.assertIsNotNone(match)
        self.assertFalse(llm_db.validate_api_key_format("gemini", match.group(1)))


def test_old_keys_are_overwritten_and_errors_show_none():
    from sqlalchemy import exc, text

    with llm_db.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA secure_delete").scalar() == 1
        with pytest.raises(exc.DBAPIError) as error:
            connection.execute(text("INSERT INTO nowhere VALUES (:key)"), {"key": "k1"})
    assert "k1" not in str(error.value)


if __name__ == "__main__":
    unittest.main()
