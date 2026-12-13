"""The client version the bot sends when it reads the Codex catalog."""

import subprocess
import unittest
from unittest.mock import patch

from uniborg import codex_util


class CatalogClientVersionTest(unittest.TestCase):
    def test_floor_wins_over_older_cli(self):
        self.assertEqual(codex_util.catalog_client_version("0.177.4"), "1.0.0")

    def test_newer_cli_wins(self):
        self.assertEqual(codex_util.catalog_client_version("1.2.3"), "1.2.3")
        self.assertEqual(codex_util.catalog_client_version("1.0.10"), "1.0.10")

    def test_missing_or_garbled_cli_uses_floor(self):
        self.assertEqual(codex_util.catalog_client_version(None), "1.0.0")
        self.assertEqual(codex_util.catalog_client_version("dev"), "1.0.0")

    def test_installed_version_parses_cli_output(self):
        done = subprocess.CompletedProcess([], 0, stdout="codex-cli 0.177.4\n")
        with patch.object(codex_util.subprocess, "run", return_value=done):
            self.assertEqual(codex_util.installed_codex_version(), "0.177.4")

    def test_installed_version_without_cli(self):
        with patch.object(codex_util.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(codex_util.installed_codex_version())


if __name__ == "__main__":
    unittest.main()
