from datetime import datetime

from sqlalchemy.dialects import postgresql

from database.payments import _balance_activity_union, utc_naive_to_moscow


def test_utc_naive_to_moscow():
    assert utc_naive_to_moscow(datetime(2026, 12, 15, 16, 18, 39)) == datetime(2026, 12, 15, 19, 18, 39)
    assert utc_naive_to_moscow(None) is None


def test_feed_union_moves_utc_sources_to_moscow():
    sql = str(_balance_activity_union(1, 2, False).compile(dialect=postgresql.dialect()))
    # payments в МСК как есть, gifts и subscription_events переводятся из UTC
    assert sql.count("timezone(") == 4
