"""Smoke tests for the CLI entry point."""

import subprocess
import sys
import unittest


class CliTests(unittest.TestCase):
    def test_help(self):
        result = subprocess.run(
            [sys.executable, "-m", "font_exhumer", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("Unearth fonts from any website.", result.stdout)
        self.assertIn("Usage: font-exhumer <url>", result.stdout)


if __name__ == "__main__":
    unittest.main()
