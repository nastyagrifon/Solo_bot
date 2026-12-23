import unittest
from datetime import datetime
from types import SimpleNamespace

from sqlalchemy.dialects import postgresql

from database.payments import _balance_activity_union, subscription_event_moscow, utc_naive_to_moscow


class BalanceFeedTz(unittest.TestCase):
    def test_utc_naive_to_moscow(self):
        self.assertEqual(utc_naive_to_moscow(datetime(2026, 12, 15, 16, 18, 39)), datetime(2026, 12, 15, 19, 18, 39))
        self.assertIsNone(utc_naive_to_moscow(None))

    def test_feed_union_moves_utc_sources_to_moscow(self):
        sql = str(_balance_activity_union(1, 2, False).compile(dialect=postgresql.dialect()))
        # payments в МСК как есть, gifts и subscription_events переводятся из UTC
        self.assertEqual(sql.count("timezone("), 4)

    def test_backfill_events_are_already_moscow(self):
        at = datetime(2026, 6, 19, 21, 4, 40)
        self.assertEqual(subscription_event_moscow(SimpleNamespace(source="backfill", created_at=at)), at)
        self.assertEqual(
            subscription_event_moscow(SimpleNamespace(source="bot", created_at=at)), datetime(2026, 6, 20, 0, 4, 40)
        )
        sql = str(_balance_activity_union(1, 2, False).compile(dialect=postgresql.dialect()))
        self.assertRegex(sql, r"CASE WHEN \(subscription_events\.source = \S+ THEN subscription_events\.created_at ELSE timezone")


if __name__ == "__main__":
    unittest.main()
