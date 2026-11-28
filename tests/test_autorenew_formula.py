"""Автопродление считает цену той же функцией, что ручное продление, и не теряет докупку.

Автопродление брало цену из ``resolve_price_to_charge`` (без докупленных устройств) и писало
``current_device_limit = selected``: докупка не оплачивалась и стиралась, лимит в панели
падал до выбранного. Событие продления уходило без source=autorenew.

Проверяем: цена автопродления == цена ручного продления того же ключа тем же тарифом
(обычный ключ, ключ с докупкой, конфигурируемый тариф); докупленные устройства остаются в
ключе и в панели; событие renewed пишется один раз с ценой и source=autorenew; при нехватке
баланса нет ни списания, ни события; цены ручного продления прибиты числами.
Ядро подменено заглушками (tests/stub_core.py), функции цены — настоящие.
Запуск из корня проекта: ``python3 -m unittest tests.test_autorenew_formula -v``
"""

import asyncio
import contextlib
import time
import types
import unittest

from tests import stub_core as sc

DAY_MS = 86_400_000
TARIFFS: dict[int, dict] = {}
M: dict = {}
STATE: dict = {}


async def fake_tariff(session, tid):
    row = TARIFFS.get(int(tid))
    return dict(row) if row else None


async def fake_limits(session=None, tariff_id=None, selected_device_limit=None, selected_traffic_gb=None, tariff=None):
    tariff = tariff or TARIFFS[int(tariff_id)]
    devices = selected_device_limit if selected_device_limit is not None else tariff.get("device_limit")
    return (int(devices or 0), 0)


def setUpModule():
    sc.install()
    sc.load("services.errors", "services/errors.py")
    sc.stub("database.access.resolution", TelegramId=type("TelegramId", (int,), {}), UserId=type("UserId", (int,), {}))
    sc.stub("core.bootstrap", MODES_CONFIG={},
            TARIFFS_CONFIG={"KEY_ADDONS_CARRY_ON_RENEWAL": True, "KEY_ADDONS_PACK_MODE": "devices"})
    sc.load("core.settings.tariffs_config", "core/settings/tariffs_config.py")
    sc.stub("database", get_tariff_by_id=fake_tariff)
    # Настоящий модуль: старое автопродление брало цену из его resolve_price_to_charge.
    display = sc.load("services.tariffs.tariff_display", "services/tariffs/tariff_display.py")
    display.get_effective_limits_for_key = fake_limits
    pricing = sc.load("services.tariffs.pricing", "services/tariffs/pricing.py")
    sc.stub("services.tariffs", calculate_config_price=pricing.calculate_config_price)
    sc.load("services.tariffs.renewal_groups", "services/tariffs/renewal_groups.py")
    sc.stub("database", get_tariff_by_id=fake_tariff)
    sc.stub("database.tariffs", get_tariff_by_id=fake_tariff)
    sc.stub("services.coupons", resolve_percent_coupon=sc.rec(
        "coupon", lambda s=None, **kw: (kw["base_price_rub"], 0, None, None)))
    sc.load("services.tariffs.successor", "services/tariffs/successor.py")
    M["keys"] = keys = sc.load("services.keys", "services/keys.py")
    M["addons"] = sc.load("services.addons", "services/addons.py")

    @contextlib.asynccontextmanager
    async def operation_session(session):
        yield session

    sc.stub("middlewares.session", operation_session=operation_session)
    M["auto"] = sc.load("handlers.notifications.renewal", "handlers/notifications/renewal.py")


def tearDownModule():
    sc.uninstall()


def run(coro):
    return asyncio.run(coro)


class Base(unittest.TestCase):
    def setUp(self):
        sc.CALLS.clear()
        TARIFFS.clear()
        # 78 как в проде: конфигурируемый, 229 ₽ за 30 дней, база 1 устройство, +99 ₽ за устройство.
        TARIFFS[78] = {"id": 78, "name": "78", "group_code": "basic", "subgroup_title": None, "price_rub": 229,
                       "duration_days": 30, "device_limit": 1, "traffic_limit": None, "configurable": True,
                       "device_options": list(range(1, 17)), "device_step_rub": 99, "is_active": True}
        # 50: обычный неконфигурируемый тариф.
        TARIFFS[50] = {"id": 50, "name": "50", "group_code": "basic", "subgroup_title": None, "price_rub": 300,
                       "duration_days": 30, "device_limit": 3, "traffic_limit": None, "configurable": False,
                       "device_step_rub": 99, "is_active": True}
        STATE["balance"] = 5000.0

    def make_key(self, tariff_id, sel, cur):
        now = int(time.time() * 1000)
        return types.SimpleNamespace(
            user_id=7, tg_id=7, client_id="c1", email="k1", server_id="srv", tariff_id=tariff_id, is_frozen=False,
            expiry_time=now + 2 * DAY_MS, selected_device_limit=sel, selected_traffic_limit=None,
            current_device_limit=cur, current_traffic_limit=None, selected_price_rub=None,
        )

    def wire(self, key):
        details = {f: getattr(key, f) for f in vars(key)}
        keys, auto = M["keys"], M["auto"]
        for name, fn in dict(
            resolve_user_optional=sc.rec("user", types.SimpleNamespace(id=7)),
            get_key_details=sc.rec("details", lambda *a: dict(details)),
            get_key_by_user_and_email=sc.rec("by_email", key),
            get_balance=sc.rec("balance_k", lambda *a, **k: STATE["balance"]),
            get_tariff_by_id=fake_tariff,
        ).items():
            setattr(keys, name, fn)
        for name, fn in dict(
            lock_owned_key_for_operation=sc.rec("lock", key), check_notification_time=sc.rec("ntime", True),
            get_tariffs_for_cluster=sc.rec("cluster", [TARIFFS[78]]), run_hooks=sc.rec("hooks", []),
            get_balance=sc.rec("balance", lambda *a, **k: STATE["balance"]),
            update_balance=sc.rec("update_balance", 1.0), update_key_expiry=sc.rec("expiry"),
            update_key_tariff=sc.rec("tariff"), add_notification=sc.rec("notif"),
            renew_key_in_cluster=sc.rec("panel", True), resolve_key_operation_owner=sc.rec("owner", 7),
            record_subscription_event=sc.rec("event"), mark_coupon_used=sc.rec("coupon_used"),
            get_effective_limits_for_key=fake_limits, update=self.fake_update,
        ).items():
            setattr(auto, name, fn)

    def fake_update(self, model):
        test = self

        class Stmt:
            def where(self, *a):
                return self

            def values(self, **kw):
                test.key_values = kw
                return self

        return Stmt()

    def manual_price(self, key):
        """Ручное продление того же ключа тем же тарифом: та же функция без выбора опций."""
        self.wire(key)
        pricing = run(M["keys"].calculate_renewal_pricing(None, 7, key.email, key.tariff_id))
        sc.CALLS.clear()
        return pricing.final_price_rub

    def autorenew(self, key):
        self.wire(key)
        ctx = types.SimpleNamespace(session=sc.FakeSession(), get_tariff=lambda tid: dict(TARIFFS[tid]))
        return run(M["auto"].try_auto_renew(ctx, key))

    def charged(self):
        calls = sc.called("update_balance")
        self.assertEqual(len(calls), 1, calls)
        return -calls[0][1][2]

    def written_limits(self):
        stmt = [c for c in sc.CALLS if c[0] == "panel"]
        return stmt[0][2]["hwid_device_limit"] if stmt else None


class SamePriceAsManual(Base):
    def check(self, tariff_id, sel, cur, expected):
        key = self.make_key(tariff_id, sel, cur)
        manual = self.manual_price(key)
        self.assertEqual(manual, expected, "цена ручного продления изменилась")
        result = self.autorenew(key)
        self.assertEqual(result.status, M["auto"].RenewalStatus.SUCCESS)
        self.assertEqual(self.charged(), manual)
        return key

    def test_autorenew_uses_manual_pricing_function(self):
        self.assertIs(getattr(M["auto"], "calculate_renewal_pricing", None), M["keys"].calculate_renewal_pricing)

    def test_plain_key(self):
        self.check(50, None, None, 300)
        self.assertEqual(self.written_limits(), 3)

    def test_key_with_extra_devices(self):
        # 78: выбрано 1, докуплено до 3 → 229 + 2 × 99 = 427; раньше автопродление брало 229 и срезало до 1.
        self.check(78, 1, 3, 427)
        self.assertEqual(self.written_limits(), 3, "докупленные устройства потеряны в панели")
        self.assertEqual(self.key_values["current_device_limit"], 3, "докупленные устройства стёрты в ключе")
        self.assertEqual(self.key_values["selected_price_rub"], 427)

    def test_configurable_selection(self):
        # 78 с выбранными 5 устройствами без докупки → 229 + 4 × 99 = 625.
        self.check(78, 5, 5, 625)
        self.assertEqual(self.written_limits(), 5)


class EventAndGuards(Base):
    def test_event_written_once_with_price_and_source(self):
        self.autorenew(self.make_key(78, 1, 3))
        events = sc.called("event")
        self.assertEqual(len(events), 1, events)
        kw = events[0][2]
        self.assertEqual((kw["event_type"], kw["source"], kw["price_rub"]), ("renewed", "autorenew", 427.0))
        self.assertEqual(kw["duration_days"], 30)
        expiry_calls = sc.called("expiry")
        self.assertTrue(
            all(c[2].get("record_event") is False for c in expiry_calls), "второе событие через update_key_expiry"
        )

    def test_short_balance_no_charge_no_event(self):
        STATE["balance"] = 426.0
        result = self.autorenew(self.make_key(78, 1, 3))
        self.assertEqual(result.status, M["auto"].RenewalStatus.NO_BALANCE)
        for name in ("update_balance", "event", "panel", "expiry"):
            self.assertEqual(sc.called(name), [], f"{name} при нехватке баланса")

    def test_inactive_tariff_still_forbidden(self):
        TARIFFS[78]["is_active"] = False
        result = self.autorenew(self.make_key(78, 1, 3))
        self.assertEqual(result.status, M["auto"].RenewalStatus.FORBIDDEN_TARIFF)
        self.assertEqual(sc.called("update_balance"), [])


class SuccessorAndAddonsTogether(Base):
    """Автопродление на преемника переносит устройства ключа, на своём тарифе — докупку; цена одна функция."""

    def setUp(self):
        super().setUp()
        # business 36: 365 дней, 3 устройства в тарифе, отключён → преемник 93 (1–10 устройств, +1010 ₽).
        TARIFFS[36] = {"id": 36, "name": "36", "group_code": "business", "subgroup_title": None, "price_rub": 1799,
                       "duration_days": 365, "device_limit": 3, "traffic_limit": None, "configurable": False,
                       "is_active": False, "superseded_by": 93, "no_successor": False}
        TARIFFS[93] = {"id": 93, "name": "93", "group_code": "business2", "subgroup_title": None, "price_rub": 2335,
                       "duration_days": 365, "device_limit": 1, "traffic_limit": None, "configurable": True,
                       "device_options": list(range(1, 11)), "device_step_rub": 1010, "is_active": True}

    def test_key_on_36_renews_on_93_with_three_devices(self):
        key = self.make_key(36, None, None)
        result = self.autorenew(key)
        self.assertEqual(result.status, M["auto"].RenewalStatus.SUCCESS)
        self.assertEqual(result.tariff["id"], 93)
        self.assertEqual(self.charged(), 4355)  # 2335 + 2 × 1010
        self.assertEqual(self.written_limits(), 3)
        self.assertEqual(
            (self.key_values["selected_device_limit"], self.key_values["current_device_limit"]), (3, 3)
        )
        self.assertEqual(sc.called("tariff")[0][1][2], 93)
        events = sc.called("event")
        self.assertEqual((len(events), events[0][2]["price_rub"], events[0][2]["source"]), (1, 4355.0, "autorenew"))

    def test_key_on_78_keeps_bought_devices(self):
        result = self.autorenew(self.make_key(78, 1, 3))
        self.assertEqual(result.status, M["auto"].RenewalStatus.SUCCESS)
        self.assertEqual(self.charged(), 427)
        self.assertEqual(self.written_limits(), 3)
        self.assertEqual(
            (self.key_values["selected_device_limit"], self.key_values["current_device_limit"]), (1, 3)
        )
        self.assertEqual(len(sc.called("event")), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
