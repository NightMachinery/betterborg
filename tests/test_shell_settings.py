"""Each admin's shell settings (`uniborg/shell_settings.py`), on a temp dir."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from uniborg import env_switch, guest_util, shell_settings, stream_driver
from uniborg.shell_settings import FinalMode, ShellPrefs, ShellSettings
from uniborg.storage import UserStorage
from uniborg.stream_driver import StreamMode

USER = 1001
ROOT = Path(__file__).resolve().parent.parent


def _paragraph(path, *, start):
    """The paragraph of the file PATH that begins with START."""
    text = path.read_text()
    return text[text.index(start) :].split("\n\n", 1)[0]


class ShellSettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.storage = UserStorage(purpose=shell_settings.PURPOSE, root=tmp.name)
        self.settings = ShellSettings(storage=self.storage)

    def stored(self):
        path = self.storage.base_dir / f"{USER}.json"
        return json.loads(path.read_text())

    def test_the_defaults(self):
        prefs = self.settings.get(USER)

        self.assertEqual(
            prefs,
            ShellPrefs(
                stream_private=StreamMode.DRAFTS,
                stream_groups=StreamMode.EDITS,
                final_mode=FinalMode.EDIT_PREVIEW,
                render=True,
                guest_errors=False,
            ),
        )

    def test_the_scopes_use_the_chat_bots_names(self):
        prefs = self.settings.get(USER)

        self.assertEqual(
            stream_driver.stream_mode(prefs, scope=stream_driver.STREAM_SCOPE_PRIVATE),
            StreamMode.DRAFTS,
        )
        stream_driver.set_stream_mode(
            prefs, scope=stream_driver.STREAM_SCOPE_GROUPS, mode=StreamMode.DRAFTS
        )
        self.assertEqual(prefs.stream_groups, StreamMode.DRAFTS)

    def test_only_changed_values_are_stored_and_they_read_back(self):
        prefs = self.settings.get(USER)
        prefs.stream_private = StreamMode.EDITS
        prefs.final_mode = FinalMode.NEW_REPLY
        prefs.render = False

        self.assertTrue(self.settings.set(USER, prefs))

        self.assertEqual(
            self.stored(),
            {"stream_private": "edits", "final_mode": "new_reply", "render": False},
        )
        self.assertEqual(self.settings.get(USER), prefs)

    def test_back_to_the_defaults_stores_nothing(self):
        self.settings.set(USER, ShellPrefs(render=False))
        self.settings.set(USER, ShellPrefs())

        self.assertEqual(self.stored(), {})

    def test_unknown_stored_values_read_as_the_defaults(self):
        self.storage.set(
            USER,
            {
                "final_mode": "sideways",
                "render": "yes",
                "colour": 1,
                "stream_groups": "drafts",
            },
        )

        with self.assertLogs(shell_settings.__name__, level="WARNING") as logs:
            prefs = self.settings.get(USER)

        self.assertEqual(prefs, ShellPrefs(stream_groups=StreamMode.DRAFTS))
        self.assertEqual(len(logs.output), 3)

    def test_a_stored_file_that_is_not_an_object_reads_as_the_defaults(self):
        path = self.storage.base_dir / f"{USER}.json"
        for stored in ('["drafts"]', '"drafts"', "3"):
            with self.subTest(stored=stored):
                path.write_text(stored)

                with self.assertLogs(shell_settings.__name__, level="WARNING"):
                    prefs = self.settings.get(USER)

                self.assertEqual(prefs, ShellPrefs())

    def test_the_default_storage_is_made_on_first_use(self):
        settings = ShellSettings()

        self.assertIsNone(settings._storage)


class GuestErrorsSwitchTests(unittest.TestCase):
    """`borg_guest_shell_errors`, the default of `ShellPrefs.guest_errors`."""

    @staticmethod
    def switch(environ):
        return shell_settings.guest_errors_switch(environ=environ)

    def test_only_the_words_for_on_show_errors(self):
        self.assertIs(self.switch({}), False)
        for word in env_switch.ON_VALUES | env_switch.OFF_VALUES:
            for value in (word, f" {word.upper()}\n"):
                with self.subTest(value=value):
                    on = word != "" and word in env_switch.ON_VALUES
                    self.assertIs(
                        self.switch({shell_settings.GUEST_ERRORS_ENV: value}), on
                    )

    def test_anything_else_hides_them_and_is_logged(self):
        for value in ("2", "maybe", "enabled"):
            with self.subTest(value=value), self.assertLogs(
                shell_settings.__name__, "WARNING"
            ) as logs:
                shown = self.switch({shell_settings.GUEST_ERRORS_ENV: value})
                self.assertIs(shown, False)
                self.assertIn(shell_settings.GUEST_ERRORS_ENV, logs.output[0])

    def test_it_is_the_default_of_who_never_chose(self):
        with patch.object(shell_settings, "GUEST_ERRORS", True):
            with tempfile.TemporaryDirectory() as root:
                settings = ShellSettings(
                    storage=UserStorage(purpose=shell_settings.PURPOSE, root=root)
                )
                self.assertTrue(settings.get(USER).guest_errors)
                settings.set(USER, ShellPrefs(guest_errors=False))
                self.assertFalse(settings.get(USER).guest_errors)


class StreamingSwitchTests(unittest.TestCase):
    @staticmethod
    def switch(value):
        return shell_settings.streaming_switch(
            environ={shell_settings.STREAMING_ENV: value}
        )

    def test_it_takes_the_words_of_the_trigger_guard(self):
        self.assertTrue(shell_settings.streaming_switch(environ={}))
        for value, on in (
            ("", True),
            ("1", True),
            (" Yes ", True),
            ("TRUE", True),
            ("on", True),
            ("0", False),
            ("false", False),
            ("No", False),
            (" off\n", False),
        ):
            with self.subTest(value=value):
                self.assertIs(self.switch(value), on)
                self.assertIs(
                    guest_util.trigger_guard_enabled(
                        environ={guest_util.TRIGGER_GUARD_ENV: value}
                    ),
                    on,
                )

    def test_anything_else_is_refused(self):
        for value in ("2", "maybe", "o n", "enabled"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.switch(value)
                with self.assertRaises(ValueError):
                    guest_util.trigger_guard_enabled(
                        environ={guest_util.TRIGGER_GUARD_ENV: value}
                    )

    def test_the_docs_name_every_word(self):
        #: Each place that lists the words lists all of them, empty included.
        page = (ROOT / "pages" / "telegram_remote_shell" / "index.html").read_text()
        page_entry = re.search(
            r"<dt><code>borg_shell_streaming</code></dt>\s*<dd>(.*?)</dd>",
            page,
            re.S,
        ).group(1)
        places = {
            "shell_settings docstring": shell_settings.__doc__,
            "env_switch docstring": env_switch.env_switch.__doc__,
            "remote shell page": page_entry,
            "docs/shell_streaming.md": _paragraph(
                ROOT / "docs" / "shell_streaming.md",
                start="The **kill switch**",
            ),
            "docs/telethon_upgrade.md": _paragraph(
                ROOT / "docs" / "telethon_upgrade.md",
                start="`borg_tg_safety_nets` controls all of them.",
            ),
        }
        for place, text in places.items():
            for word in env_switch.ON_VALUES | env_switch.OFF_VALUES:
                named = "empty" if word == "" else word
                with self.subTest(place=place, word=named):
                    self.assertRegex(text, rf"\b{named}\b")

    def test_a_bad_value_stops_the_bot_at_startup(self):
        #: The plugin loader skips a plugin that fails to load, which would
        #: leave `.a` silent; so importing uniborg itself, as stdborg does
        #: first, must fail.
        env = {**os.environ, shell_settings.STREAMING_ENV: "maybe"}
        result = subprocess.run(
            [sys.executable, "-c", "import uniborg"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "borg_shell_streaming='maybe' is not a recognised switch", result.stderr
        )


if __name__ == "__main__":
    unittest.main()
