"""Unit tests for the authoritative password policy in ``app.auth.validate_strong_password``.

The policy requires all five of:
  * at least 8 characters,
  * one uppercase letter,
  * one lowercase letter,
  * one digit,
  * one special character (``app.auth.SPECIAL_PASSWORD_CHARS``).

Only the validator is exercised here: it is pure and does not touch the database,
hashing, or any network resource, so the existing hashing/authentication behaviour is
left untouched.

Run with:
    backend/.venv/Scripts/python.exe tests/test_password_policy.py
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.auth import SPECIAL_PASSWORD_CHARS, validate_strong_password  # noqa: E402


class PasswordPolicyTestCase(unittest.TestCase):
    def assertRejected(self, password):
        with self.assertRaises(ValueError):
            validate_strong_password(password)


class ValidPasswordTests(PasswordPolicyTestCase):
    def test_all_five_requirements_accepted(self):
        # Upper, lower, digit and special character, length >= 8.
        validate_strong_password("Abcd123!")

    def test_every_documented_special_character_is_accepted(self):
        for char in SPECIAL_PASSWORD_CHARS:
            with self.subTest(char=char):
                validate_strong_password("Abcd123" + char)


class RejectedPasswordTests(PasswordPolicyTestCase):
    def test_missing_special_character(self):
        self.assertRejected("Abcd1234")

    def test_missing_uppercase_letter(self):
        self.assertRejected("abcd123!")

    def test_missing_lowercase_letter(self):
        self.assertRejected("ABCD123!")

    def test_missing_digit(self):
        self.assertRejected("Abcdefg!")

    def test_shorter_than_eight_characters(self):
        # Meets every character-class rule but is only 7 characters long.
        self.assertRejected("Abc12!x")


class UnicodePolicyTests(PasswordPolicyTestCase):
    """Non-ASCII letters count towards the upper/lower rules; the special-character set
    stays the documented ASCII list so ordinary Unicode letters are never treated as
    "special"."""

    def test_unicode_letters_satisfy_case_rules(self):
        # Azerbaijani letters: 'Ə' is uppercase, 'ə' is lowercase.
        validate_strong_password("Əbc1234!")

    def test_only_documented_ascii_characters_are_special(self):
        # A Unicode punctuation character is not in SPECIAL_PASSWORD_CHARS, so a password
        # relying on it alone lacks a special character.
        self.assertRejected("Abcd1234\u00a1")  # inverted exclamation mark, not ASCII '!'


if __name__ == "__main__":
    unittest.main(verbosity=2)
