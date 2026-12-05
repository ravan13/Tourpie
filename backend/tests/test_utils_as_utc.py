"""Unit tests for the shared ``app.utils.as_utc`` helper.

Run with:
    backend/.venv/Scripts/python.exe tests/test_utils_as_utc.py
"""

import datetime
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.utils import as_utc  # noqa: E402


UTC = datetime.timezone.utc


class AsUtcTests(unittest.TestCase):
    def test_none_returns_none(self):
        self.assertIsNone(as_utc(None))

    def test_naive_is_treated_as_utc_preserving_wall_clock(self):
        naive = datetime.datetime(2026, 11, 29, 11, 14, 57, 596266)
        self.assertIsNone(naive.tzinfo)

        result = as_utc(naive)

        self.assertEqual(result.tzinfo, UTC)
        # Wall-clock fields are preserved exactly (replace, not conversion).
        self.assertEqual(
            (result.year, result.month, result.day, result.hour,
             result.minute, result.second, result.microsecond),
            (2026, 11, 29, 11, 14, 57, 596266),
        )
        self.assertEqual(result.utcoffset(), datetime.timedelta(0))
        self.assertEqual(result, naive.replace(tzinfo=UTC))

    def test_aware_utc_preserves_the_same_instant(self):
        aware = datetime.datetime(2026, 11, 29, 11, 14, 57, tzinfo=UTC)

        result = as_utc(aware)

        self.assertEqual(result, aware)
        self.assertEqual(result.tzinfo, UTC)

    def test_aware_non_utc_converts_to_correct_utc_instant(self):
        # 15:44:57 at +05:30 is 10:14:57 UTC on the same day.
        plus_0530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        aware = datetime.datetime(2026, 11, 29, 15, 44, 57, tzinfo=plus_0530)

        result = as_utc(aware)

        self.assertEqual(result.tzinfo, UTC)
        self.assertEqual(
            (result.year, result.month, result.day, result.hour,
             result.minute, result.second),
            (2026, 11, 29, 10, 14, 57),
        )
        # Same absolute instant as the original.
        self.assertEqual(result, aware)

    def test_idempotent(self):
        for value in (
            None,
            datetime.datetime(2026, 11, 29, 11, 14, 57),
            datetime.datetime(2026, 11, 29, 11, 14, 57, tzinfo=UTC),
            datetime.datetime(
                2026, 11, 29, 11, 14, 57,
                tzinfo=datetime.timezone(datetime.timedelta(hours=-7)),
            ),
        ):
            once = as_utc(value)
            self.assertEqual(as_utc(once), once)


if __name__ == "__main__":
    unittest.main(verbosity=2)
