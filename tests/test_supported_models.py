"""Which model ids a user may type: litellm derives the host from them."""

import unittest

from uniborg import llm_util, llm_models


class SupportedModelTests(unittest.TestCase):
    def test_ids_that_choose_another_host_are_refused(self):
        for model in (
            "oobabooga/http://127.0.0.1:6999/any/path#",
            "ollama/x",
            "llamafile/x",
            "groq/x",
            "gpt-4o",
            "gemini-3-pro",
            "gemini/x\n",
            "gemini/x y",
            "gemini/x#",
            " gemini/x",
            "gemini/",
            "",
        ):
            with self.subTest(model):
                self.assertFalse(llm_util.is_supported_model_id(model))
                with self.assertRaises(ValueError):
                    llm_util.get_service_from_model(model)

    def test_every_model_offered_in_the_menus_is_accepted(self):
        for model in llm_models.MODEL_SPECS_BY_ID:
            with self.subTest(model):
                self.assertTrue(llm_util.is_supported_model_id(model))

    def test_custom_ids_of_known_providers_are_accepted(self):
        for model in (
            "openrouter/anthropic/claude-opus-5.5:free",
            "openai/gpt-6-mini",
            "deepseek/deepseek-chat",
            "mistral/mistral-large@latest",
        ):
            with self.subTest(model):
                self.assertTrue(llm_util.is_supported_model_id(model))


if __name__ == "__main__":
    unittest.main()
