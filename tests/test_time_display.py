# -*- coding: utf-8 -*-
import unittest

from modules.time_display import format_utc_as_shanghai


class TimeDisplayTest(unittest.TestCase):
    def test_sqlite_current_timestamp_utc_to_shanghai(self):
        self.assertEqual(format_utc_as_shanghai("2026-12-20 06:09:00"),
                         "2026-12-20 14:09:00")

    def test_crosses_date(self):
        self.assertEqual(format_utc_as_shanghai("2026-12-20 20:00:00"),
                         "2026-12-21 04:00:00")

    def test_aware_iso(self):
        self.assertEqual(format_utc_as_shanghai("2026-12-20T06:09:00Z"),
                         "2026-12-20 14:09:00")

    def test_empty_and_invalid_passthrough(self):
        self.assertEqual(format_utc_as_shanghai(""), "")
        self.assertEqual(format_utc_as_shanghai(None), "")
        self.assertEqual(format_utc_as_shanghai("从未运行"), "从未运行")


if __name__ == "__main__":
    unittest.main()
