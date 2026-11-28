"""Перерасчёт при смене тарифа: остаток вычитается из цены нового, на баланс не идёт.

Правило: клиент нажимает «Перерасчёт» → считается неиспользованный остаток текущей
подписки → он вычитается из суммы нового тарифа, в одной операции. Раньше излишек
остатка зачислялся на баланс, и было состояние «нажал, не закончил — ключа нет,
деньги на балансе».

Проверяем: арифметику (1/16 → 1/1, частичный остаток, пробный), что смена в боте и на
сайте берёт одну функцию с теми же числами, что при нехватке баланса ключ не меняется.
Ядро подменено заглушками (tests/stub_core.py), база и сеть не нужны.
Запуск из корня проекта: ``python3 -m unittest tests.test_recalc -v``
"""

import asyncio
import types
import unittest

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from tests import stub_core as sc

DAY_MS = 86_400_000
NOW_MS = 1_900_000_000_000
TARIFFS: dict[int, dict] = {}
M: dict = {}
MODES: dict = {}


async def fake_tariff(session, tid):
    row = TARIFFS.get(int(tid))
    return dict(row) if row else None


def config_price(tariff, selected_device_limit=None, selected_traffic_gb=None):
    """Цена как у конфигуратора: база + шаг (по умолчанию 99 ₽) за каждое устройство сверх одного.

    Неконфигурируемый тариф стоит свою цену при любом числе устройств, как в calculate_config_price.
    """
    if not tariff.get("configurable"):
        return tariff["price_rub"]
    devices = selected_device_limit or tariff.get("device_limit") or 1
    return tariff["price_rub"] + int(tariff.get("device_step_rub", 99)) * (int(devices) - 1)


def setUpModule():
    sc.install()
    sc.load("services.errors", "services/errors.py")
    sc.stub("database", get_tariff_by_id=fake_tariff)
    sc.stub("database.tariffs", get_tariff_by_id=fake_tariff)
    sc.stub("services.tariffs", calculate_config_price=config_price)
    sc.stub("services.addons", calc_carried_addons_price_rub=lambda *a, **k: 0)
    sc.stub("core.bootstrap", MODES_CONFIG=MODES)
    sc.stub("fastapi", HTTPException=sc.HTTPError)
    # Сайт продлевает через преемника тарифа: модуль настоящий, тарифы — из TARIFFS.
    sc.load("core.settings.tariffs_config", "core/settings/tariffs_config.py")
    sc.stub("services.tariffs.tariff_display", GB=1 << 30)
    sc.load("services.tariffs.pricing", "services/tariffs/pricing.py")
    sc.load("services.tariffs.successor", "services/tariffs/successor.py")
    M["keys"] = sc.load("services.keys", "services/keys.py")
    M["keys"].get_tariff_by_id = fake_tariff
    sc.stub("settings.texts", RENEWAL_SWITCH_TEXT="{old} → {new}\n{credit}\n{pay}",
            RENEWAL_SWITCH_PAY="К оплате {amount} ₽", RENEWAL_SWITCH_PAY_FREE="Доплачивать не нужно",
            RENEWAL_SWITCH_PAY_KEEP="К оплате {amount} ₽", RENEWAL_SWITCH_CREDIT_KEEP="Зачёт {credit} ₽")
    sc.stub("handlers.utils", render_text=lambda tpl, **kw: tpl.format(**kw))
    M["switch"] = sc.load("handlers.keys.renew.switch", "handlers/keys/renew/switch.py")
    common = sc.stub(
        "api.v2.routes.keys._common", user_router=sc.Router(), HTTPException=sc.HTTPError, datetime=datetime,
        timezone=timezone, timedelta=timedelta, get_tariff_by_id=fake_tariff,
        AccountKeyRenewResponse=lambda **kw: kw,
        _key_actions_config=lambda: types.SimpleNamespace(renew_enabled=True),
    )
    common.__all__ = ["HTTPException", "datetime", "timezone", "timedelta", "get_tariff_by_id",
                      "AccountKeyRenewResponse", "select", "Key", "Server", "Request", "Query", "Depends",
                      "AsyncSession", "get_session", "verify_identity_token", "AccountKeyRenewRequest", "logger"]
    for name in common.__all__:
        getattr(common, name)
    sc.load("services.tariffs.renewal_groups", "services/tariffs/renewal_groups.py")
    M["site"] = sc.load("api.v2.routes.keys.user.renew", "api/v2/routes/keys/user/renew.py")


def tearDownModule():
    sc.uninstall()


def run(coro):
    return asyncio.run(coro)


class Base(unittest.TestCase):
    def setUp(self):
        sc.CALLS.clear()
        MODES.clear()
        TARIFFS.clear()
        # 78: базовый тариф 229 ₽ за 30 дней, каждое устройство сверх одного +99 ₽.
        TARIFFS[78] = {"id": 78, "name": "78", "group_code": "basic", "price_rub": 229, "duration_days": 30,
                       "device_limit": 1, "configurable": True}
        # Пробный с ненулевой ценой в прайсе: остаток всё равно 0 — по группе, а не по цене.
        TARIFFS[1] = {"id": 1, "name": "trial", "group_code": "trial", "price_rub": 90, "duration_days": 3,
                      "device_limit": 1}
        TARIFFS[50] = {"id": 50, "name": "50", "group_code": "basic", "price_rub": 300, "duration_days": 30,
                       "device_limit": 1}

    def remaining(self, tariff_id, days_left, devices=None):
        return run(M["keys"].compute_remaining_credit(
            None, now_ms=NOW_MS, current_expiry_ms=NOW_MS + int(days_left * DAY_MS),
            current_tariff_id=tariff_id, current_selected_device=devices, current_selected_traffic=None))

    def quote(self, *, tariff_id, days_left, devices, new_tariff_id, new_devices=None):
        keys = M["keys"]

        async def pricing(session, **kw):
            t = TARIFFS[kw["tariff_id"]]
            return types.SimpleNamespace(
                duration_days=t["duration_days"], selected_device_limit=kw.get("selected_device_limit"),
                selected_traffic_limit=None, final_price_rub=config_price(t, kw.get("selected_device_limit")),
                total_gb=0, coupon_id=None, applied_coupon_code=None, carried_addons_rub=0,
                carried_device_limit=None, carried_traffic_limit=None, balance=0.0, base_price_rub=0,
                discount_rub=0)

        keys.calculate_renewal_pricing = pricing
        keys._is_same_config = sc.rec("same", False)
        keys.compute_renewal_expiry = sc.rec("expiry", lambda s, **kw: kw["now_ms"] + 30 * DAY_MS)
        return run(keys.compute_renewal_quote(
            None, billing_user_id=7, key_email="k1", current_tariff_id=tariff_id,
            current_selected_device=devices, current_selected_traffic=None,
            current_expiry_ms=NOW_MS + int(days_left * DAY_MS), now_ms=NOW_MS, new_tariff_id=new_tariff_id,
            new_selected_device=new_devices, new_selected_traffic=None))


class RecalcMath(Base):
    def test_sixteen_devices_to_one_surplus_not_on_balance(self):
        # 78 × 16 устройств = 229 + 15 × 99 = 1714 ₽ за 30 дней; через 10 дней переход на 78 × 1 (229 ₽).
        self.assertEqual(config_price(TARIFFS[78], 16), 1714)
        self.assertEqual(self.remaining(78, 20, devices=16), 1142.67)
        q = self.quote(tariff_id=78, days_left=20, devices=16, new_tariff_id=78, new_devices=1)
        self.assertEqual((q.credit_rub, q.net_cost_rub, q.refund_to_balance_rub), (1142.67, 0, 0))
        self.assertEqual(q.surplus_rub, 913.67)

    def test_partial_remaining_reduces_price(self):
        self.assertEqual(M["keys"].recalc_to_pay(229, 100), (129, 0))
        # 300 ₽ за 30 дней, осталось 10 дней ровно → остаток 100 ₽, переход на 229 ₽ → к оплате 129 ₽.
        q = self.quote(tariff_id=50, days_left=10, devices=None, new_tariff_id=78, new_devices=1)
        self.assertEqual((q.credit_rub, q.net_cost_rub, q.surplus_rub), (100, 129, 0))

    def test_remaining_counts_by_time_without_rounding_days(self):
        # 300 ₽ / 30 дней, осталось 10 дней и 1 час: 10,041(6) дня × 10 ₽ = 100,42 ₽, не 100 и не 110.
        self.assertEqual(self.remaining(50, 10 + 1 / 24), 100.42)

    def test_trial_and_free_give_zero(self):
        self.assertEqual(self.remaining(1, 2), 0)
        TARIFFS[51] = dict(TARIFFS[50], id=51, price_rub=0)
        self.assertEqual(self.remaining(51, 10), 0)
        q = self.quote(tariff_id=1, days_left=2, devices=None, new_tariff_id=78, new_devices=1)
        self.assertEqual((q.credit_rub, q.net_cost_rub), (0, 229))

    def test_keep_period_mode_never_refunds(self):
        MODES["RENEWAL_SWITCH_KEEP_PERIOD"] = True
        q = self.quote(tariff_id=78, days_left=20, devices=16, new_tariff_id=78, new_devices=1)
        self.assertTrue(q.keeps_period)
        self.assertEqual((q.net_cost_rub, q.refund_to_balance_rub), (0, 0))
        self.assertGreater(q.surplus_rub, 0)


class BotScreen(Base):
    def test_screen_states_surplus_before_confirm(self):
        q = self.quote(tariff_id=78, days_left=20, devices=16, new_tariff_id=78, new_devices=1)
        text = M["switch"]._build_switch_text(old_label="1/16", new_label="1/1", quote=q)
        self.assertIn("1142.67", text)
        self.assertIn("913.67", text)
        self.assertIn("на баланс не возвращается", text)

    def test_screen_partial_shows_to_pay(self):
        q = self.quote(tariff_id=50, days_left=10, devices=None, new_tariff_id=78, new_devices=1)
        text = M["switch"]._build_switch_text(old_label="a", new_label="b", quote=q)
        self.assertIn("К оплате 129 ₽", text)
        self.assertNotIn("не возвращается", text)


class SitePathSameAsBot(Base):
    def preview(self, balance, *, key_tariff=50, days_left=10, body_tariff=78, body_devices=1):
        site, keys = M["site"], M["keys"]
        self.quote(tariff_id=78, days_left=20, devices=16, new_tariff_id=78, new_devices=1)  # ставит заглушки
        real_pricing = keys.calculate_renewal_pricing

        async def pricing_with_balance(session, **kw):
            p = await real_pricing(session, **kw)
            p.balance = balance
            return p

        keys.calculate_renewal_pricing = pricing_with_balance
        site.resolve_billing_user_id = sc.rec("billing", 7)
        site.autopay_terms_for_tariff = lambda *a: None
        site.ensure_allowed_config = lambda *a: None
        db_key = types.SimpleNamespace(tariff_id=key_tariff, expiry_time=NOW_MS + days_left * DAY_MS, email="k1",
                                       server_id="srv", is_frozen=False, selected_device_limit=None,
                                       selected_traffic_limit=None, current_device_limit=None,
                                       current_traffic_limit=None)
        TARIFFS[50]["group_code"] = TARIFFS[78]["group_code"]
        body = types.SimpleNamespace(tariff_id=body_tariff, selected_device_limit=body_devices,
                                     selected_traffic_limit=None, coupon_code=None)
        site.datetime = types.SimpleNamespace(now=lambda tz=None: datetime.fromtimestamp(NOW_MS / 1000, tz=tz),
                                              fromtimestamp=datetime.fromtimestamp)
        return run(site.user_key_renew("c1", body, MagicMock(), force_web=False, preview=True,
                                       session=sc.FakeSession(db_key, "srv"), identity=None))

    def test_site_quote_is_the_same_recalc(self):
        resp = self.preview(balance=0)
        bot = self.quote(tariff_id=50, days_left=10, devices=None, new_tariff_id=78, new_devices=1)
        self.assertEqual(resp["final_price_rub"], bot.net_cost_rub)
        self.assertEqual(resp["credit_to_balance_rub"], bot.credit_rub)
        self.assertEqual((resp["final_price_rub"], resp["refund_to_balance_rub"]), (129, 0))
        self.assertEqual(resp["required_amount_rub"], 129, "нехватка баланса показана клиенту к доплате")

    def test_kopecks_shortfall_rounds_up(self):
        resp = self.preview(balance=128.5)
        self.assertEqual(resp["required_amount_rub"], 1)

    def test_disabled_tariff_renews_on_successor_with_devices_and_recalc(self):
        # Ключ на отключённом 36 (365 дней, 1799 ₽, 3 устройства в тарифе, в ключе пусто), осталось 100 дней.
        TARIFFS[36] = {"id": 36, "name": "36", "group_code": "business", "price_rub": 1799, "duration_days": 365,
                       "device_limit": 3, "is_active": False, "superseded_by": 93, "no_successor": False}
        # Преемник 93: конфигурируемый, 2335 ₽ за 1 устройство, +1010 ₽ за каждое следующее, 1–10.
        TARIFFS[93] = {"id": 93, "name": "93", "group_code": "business2", "price_rub": 2335, "duration_days": 365,
                       "device_limit": 1, "configurable": True, "device_options": list(range(1, 11)),
                       "device_step_rub": 1010, "is_active": True}
        resp = self.preview(balance=0, key_tariff=36, days_left=100, body_tariff=None, body_devices=None)
        self.assertEqual(resp["tariff_id"], 93)
        self.assertEqual(resp["new_device_limit"], 3, "устройства ключа не дошли до преемника")
        remaining = round(100 * 1799 / 365, 2)  # 492.88: остаток текущего ключа по прайсу 36
        self.assertEqual(resp["credit_to_balance_rub"], remaining)
        self.assertEqual(resp["final_price_rub"], round(4355 - remaining, 2))  # 93 × 3 = 2335 + 2 × 1010
        self.assertEqual((resp["refund_to_balance_rub"], resp["surplus_rub"]), (0, 0))
        self.assertEqual(resp["required_amount_rub"], 3863)


class Atomicity(Base):
    def test_short_balance_changes_nothing(self):
        keys = M["keys"]
        key = types.SimpleNamespace(client_id="c1", email="k1", server_id="srv", expiry_time=NOW_MS, tariff_id=50,
                                    selected_device_limit=None, selected_traffic_limit=None,
                                    selected_price_rub=None, current_device_limit=None, current_traffic_limit=None,
                                    is_frozen=False)
        snapshot = keys.renewal_key_snapshot(key)
        stubs = dict(
            resolve_user_optional=sc.rec("user", types.SimpleNamespace(id=7)),
            get_key_details=sc.rec("details", dict(snapshot, user_id=7)),
            lock_owned_key_for_operation=sc.rec("lock", key),
            resolve_cluster_name=sc.rec("cluster", "cl1"),
            update_balance=sc.rec("update_balance", None),
            update_key_expiry=sc.rec("update_key_expiry"),
            update_key_renewal_snapshot=sc.rec("snapshot"),
        )
        for name, fn in stubs.items():
            setattr(keys, name, fn)
        keys.TelegramId, keys.UserId = type("TelegramId", (int,), {}), type("UserId", (int,), {})
        panel = sc.stub("services.operations", renew_key_in_cluster=sc.rec("panel", True))
        sc.stub("services.addons", resolve_carried_addons=lambda *a, **k: types.SimpleNamespace(
            device_limit=None, traffic_gb=None, has_any=False), CarriedAddons=MagicMock)
        sc.stub("services.tariffs.tariff_display", GB=1 << 30, get_effective_limits_for_key=sc.rec("lim", (1, 0)))
        with self.assertRaises(keys.InsufficientFundsError):
            run(keys.execute_renewal(None, 7, "c1", "k1", "srv", 78, NOW_MS + 30 * DAY_MS, 0, 129.0,
                                     expected_key_snapshot=snapshot))
        self.assertEqual(sc.called("panel"), [], "панель тронута без оплаты")
        self.assertEqual(sc.called("update_key_expiry") + sc.called("snapshot"), [], "ключ изменён без оплаты")


if __name__ == "__main__":
    unittest.main(verbosity=2)
