import unittest
from datetime import date, datetime, timezone

from conftest import history


class FaceHistoryTest(unittest.TestCase):
    def test_record_and_roundtrip(self):
        store = history.FaceHistory()
        day = date(2026, 12, 24)
        moment = datetime(2026, 12, 24, 8, 30, tzinfo=timezone.utc)
        store.record("42", day, moment.isoformat(), at=moment)
        store.record("42", day, moment.isoformat(), at=moment)
        restored = history.FaceHistory.from_dict(store.to_dict())
        self.assertEqual(restored.days["2026-12-24"]["42"], 2)
        self.assertEqual(restored.last_seen["42"], moment.isoformat())

    def test_prune_drops_old_days(self):
        store = history.FaceHistory.from_dict(
            {
                "days": {"2026-01-01": {"1": 1}, "2026-12-24": {"2": 3}},
                "last_seen": {"1": "2026-01-01T00:00:00+00:00",
                              "2": "2026-12-24T00:00:00+00:00"},
                "times": {},
            }
        )
        self.assertTrue(store.prune(90, date(2026, 12, 24)))
        self.assertNotIn("2026-01-01", store.days)
        self.assertNotIn("1", store.last_seen)

    def test_merge_moves_counts(self):
        store = history.FaceHistory.from_dict(
            {"days": {"2026-12-24": {"1": 2, "2": 1}}, "last_seen": {}, "times": {}}
        )
        self.assertTrue(store.merge("1", "2"))
        self.assertEqual(store.days["2026-12-24"], {"2": 3})

    def test_from_dict_ignores_garbage(self):
        store = history.FaceHistory.from_dict({"days": {"bad": {"x": "y"}}})
        self.assertEqual(store.days, {})


if __name__ == "__main__":
    unittest.main()
