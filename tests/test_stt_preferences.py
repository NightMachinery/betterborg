"""The Transcribe bot's settings in the shared database (`stt_preferences`).

The tests run on the temporary database conftest points `borg_llm_db_path` at.
"""

import itertools
import json
from pathlib import Path
import tempfile
import threading
import unittest

from sqlalchemy.exc import OperationalError

from uniborg import openai_providers, stt_models, stt_preferences, stt_providers
from uniborg.constants import GPT_ASTRA

_ids = itertools.count(870_000_000)


class PreferencesTests(unittest.TestCase):
    def setUp(self):
        self.user = next(_ids)
        self.preferences = stt_preferences.SttPreferences()

    def test_defaults_without_a_row(self):
        self.assertEqual(self.preferences.provider(self.user), stt_providers.GEMINI)
        self.assertEqual(self.preferences.model(self.user), stt_models.AUTO)
        self.assertEqual(
            self.preferences.openai_backend(self.user), openai_providers.DEFAULT
        )
        self.assertFalse(self.preferences.openai_backend_chosen(self.user))

    def test_another_process_sees_a_change(self):
        self.preferences.set_provider(self.user, stt_providers.OPENAI)
        self.preferences.set_model(self.user, GPT_ASTRA)
        self.preferences.set_openai_backend(self.user, openai_providers.CODEX)
        other = stt_preferences.SttPreferences()
        self.assertEqual(other.provider(self.user), stt_providers.OPENAI)
        self.assertEqual(other.model(self.user), GPT_ASTRA)
        self.assertEqual(other.openai_backend(self.user), openai_providers.CODEX)

    def test_a_model_of_another_provider_becomes_auto(self):
        self.preferences.set_model(self.user, GPT_ASTRA)
        self.assertEqual(self.preferences.model(self.user), stt_models.AUTO)

    def test_unknown_choices_are_refused(self):
        with self.assertRaises(ValueError):
            self.preferences.set_provider(self.user, "nobody")
        with self.assertRaises(ValueError):
            self.preferences.set_openai_backend(self.user, openai_providers.OPENROUTER)
        self.assertEqual(self.preferences.data(self.user), {})

    def test_writes_at_the_same_time_lose_nothing(self):
        def write(index):
            stt_preferences.SttPreferences().set(self.user, **{f"field{index}": index})

        threads = [threading.Thread(target=write, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(self.preferences.data(self.user)), 8)

    def test_a_failed_save_says_so(self):
        def broken():
            raise OperationalError("statement", {}, Exception("locked"))

        store = stt_preferences.DatabaseStore(session_factory=broken)
        with self.assertRaises(stt_preferences.PreferencesError) as caught:
            store.update(self.user, lambda data: None)
        self.assertEqual(str(caught.exception), stt_preferences.SAVE_FAILED)


class ImportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.user = next(_ids)
        self.preferences = stt_preferences.SttPreferences()

    def write(self, name, text):
        (self.folder / name).write_text(text)

    def test_files_are_copied_once_and_never_over_newer_settings(self):
        self.write(f"{self.user}.json", json.dumps({"provider": "vertex"}))
        self.write(f"{self.user}.json.lock", "")
        self.assertEqual(stt_preferences.import_files(folder=self.folder), 1)
        self.assertEqual(self.preferences.provider(self.user), "vertex")
        self.preferences.set_provider(self.user, "gemini")
        self.assertEqual(stt_preferences.import_files(folder=self.folder), 0)
        self.assertEqual(self.preferences.provider(self.user), "gemini")
        self.assertTrue((self.folder / f"{self.user}.json").exists())

    def test_broken_files_and_a_missing_folder_are_skipped(self):
        self.write(f"{self.user}.json", "{")
        self.write("notes.json", "{}")
        self.assertEqual(stt_preferences.import_files(folder=self.folder), 0)
        missing = self.folder / "missing"
        self.assertEqual(stt_preferences.import_files(folder=missing), 0)
