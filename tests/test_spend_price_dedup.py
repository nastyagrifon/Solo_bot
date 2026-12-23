"""Продление не теряет цену списания из-за дедупа событий подписки.

Продление пишет событие ``renewed`` дважды: сначала без цены (смена срока
ключа), затем с ценой. Дедуп выбрасывал второе — у события не оставалось
``price_rub``, и лента баланса не показывала списание ни клиенту, ни админу.

Модуль ``database/subscription_events.py`` грузится отдельно, sqlalchemy и
пакет ``database`` подменены заглушками, сессия фейковая.
Запуск из корня проекта: ``venv/bin/python -m unittest tests.test_spend_price_dedup -v``
"""

import asyncio
import importlib.util
import pathlib
import sys
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
_SAVED: dict = {}
MOD = None


class _Any:
    def __getattr__(self, attr):
        return _Any()

    def __call__(self, *a, **k):
        return _Any()

    def __eq__(self, other):
        return _Any()

    __ge__ = __gt__ = __le__ = __lt__ = __ne__ = __eq__
    __hash__ = object.__hash__


class SubscriptionEvent:
    event_type = client_id = expiry_time = created_at = _Any()

    def __init__(self, **kw):
        self.id = None
        for k, v in kw.items():
            setattr(self, k, v)


class FakeSession:
    def __init__(self):
        self.new = []

    def add(self, obj):
        self.new.append(obj)

    async def scalar(self, stmt):
        return None


def _mod(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


def setUpModule():
    global MOD
    stubs = {
        "sqlalchemy": _mod("sqlalchemy", and_=_Any(), func=_Any(), or_=_Any(), select=_Any()),
        "sqlalchemy.dialects": _mod("sqlalchemy.dialects"),
        "sqlalchemy.dialects.postgresql": _mod("sqlalchemy.dialects.postgresql", insert=_Any()),
        "sqlalchemy.ext": _mod("sqlalchemy.ext"),
        "sqlalchemy.ext.asyncio": _mod("sqlalchemy.ext.asyncio", AsyncSession=object),
        "core": _mod("core"),
        "core.constants": _mod("core.constants", PAYMENT_SYSTEMS_EXCLUDED=()),
        "database": _mod("database"),
        "database.access": _mod("database.access"),
        "database.access.resolution": _mod(
            "database.access.resolution", TelegramId=int, UserId=int, get_user_by_tg_id=_Any()
        ),
        "database.models": _mod(
            "database.models",
            DailySubscriptionMetric=_Any(),
            Key=_Any(),
            Payment=_Any(),
            SubscriptionEvent=SubscriptionEvent,
            User=_Any(),
        ),
        "database.users": _mod("database.users", exclude_shadow_placeholders=_Any()),
        "logger": _mod("logger", logger=_Any()),
    }
    for name, stub in stubs.items():
        _SAVED[name] = sys.modules.get(name)
        sys.modules[name] = stub
    spec = importlib.util.spec_from_file_location("_sub_events_under_test", ROOT / "database/subscription_events.py")
    MOD = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(MOD)


def tearDownModule():
    for name, saved in _SAVED.items():
        if saved is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = saved


def _record(session, **kw):
    base = {"event_type": "renewed", "user_id": 1, "client_id": "cid-1", "expiry_time": 1_000}
    base.update(kw)
    asyncio.run(MOD.record_subscription_event(session, **base))


class SpendPriceDedupTest(unittest.TestCase):
    def test_price_after_unpriced_is_kept(self):
        s = FakeSession()
        _record(s)
        _record(s, price_rub=150, tariff_id=7, duration_days=30)
        self.assertEqual(len(s.new), 1)
        ev = s.new[0]
        self.assertEqual((ev.price_rub, ev.tariff_id, ev.duration_days), (150.0, 7, 30))

    def test_unpriced_after_priced_keeps_price(self):
        s = FakeSession()
        _record(s, price_rub=150, tariff_id=7)
        _record(s)
        self.assertEqual(len(s.new), 1)
        self.assertEqual((s.new[0].price_rub, s.new[0].tariff_id), (150.0, 7))

    def test_priced_repeat_does_not_change(self):
        s = FakeSession()
        _record(s, price_rub=150, tariff_id=7)
        _record(s, price_rub=999, tariff_id=8)
        self.assertEqual(len(s.new), 1)
        self.assertEqual((s.new[0].price_rub, s.new[0].tariff_id), (150.0, 7))

    def test_price_written_into_event_from_db(self):
        s = FakeSession()
        stored = SubscriptionEvent(event_type="renewed", client_id="cid-1", expiry_time=1_000, price_rub=None)
        stored.tariff_id = stored.duration_days = None

        async def scalar(stmt):
            return stored

        s.scalar = scalar
        _record(s, price_rub=150, tariff_id=7)
        self.assertEqual(s.new, [])
        self.assertEqual((stored.price_rub, stored.tariff_id), (150.0, 7))


if __name__ == "__main__":
    unittest.main()
