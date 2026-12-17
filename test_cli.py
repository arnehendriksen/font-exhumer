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
        self.assertIn("usage: font-exhumer", result.stdout)
        self.assertIn("--browser", result.stdout)

    def test_invalid_url(self):
        result = subprocess.run(
            [sys.executable, "-m", "font_exhumer", "example.com"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("URL must start with", result.stderr)

    def test_version(self):
        result = subprocess.run(
            [sys.executable, "-m", "font_exhumer", "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0)
        self.assertRegex(result.stdout, r"font-exhumer (development|\d+\.\d+\.\d+)")


if __name__ == "__main__":
    unittest.main()
