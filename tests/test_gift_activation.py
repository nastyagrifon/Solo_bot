"""Подарок — обычный тариф, активация в боте и на сайте идёт одной функцией ядра.

Нет живого ключа — новый ключ; живой ключ той же конфигурации — продлевается на срок
подарка, нового ключа нет; другой конфигурации — выбор: «Заменить тариф» (перерасчёт:
остаток вычитается из ценности подарка, на баланс ничего) или «Продлить текущий»
(ценность подарка в днях текущего тарифа по цене). Баланс отправителя не трогается.

Ядро подменено заглушками (tests/stub_core.py), база и сеть не нужны.
Запуск из корня проекта: ``python3 -m unittest tests.test_gift_activation -v``
"""

import asyncio
import time
import types
import unittest

from unittest.mock import AsyncMock, MagicMock

from tests import stub_core as sc

DAY_MS = 86_400_000
TARIFFS: dict[int, dict] = {}
KEYS: list[dict] = []
M: dict = {}


async def fake_tariff(session, tid):
    row = TARIFFS.get(int(tid))
    return dict(row) if row else None


def config_price(tariff, selected_device_limit=None, selected_traffic_gb=None):
    return tariff["price_rub"]


async def fake_limits(session, tariff_id=None, selected_device_limit=None, selected_traffic_gb=None, tariff=None):
    tariff = tariff or TARIFFS[int(tariff_id)]
    return (selected_device_limit or tariff["device_limit"], 0)


def gift(**kw):
    base = dict(gift_id="g1", tariff_id=79, sender_user_id=5, expiry_time=None, recipient_user_id=None,
                is_unlimited=False, is_used=False, max_usages=None, selected_device_limit=None,
                selected_traffic_gb=None, selected_price_rub=440)
    base.update(kw)
    return types.SimpleNamespace(**base)


def setUpModule():
    sc.install()
    sc.load("services.errors", "services/errors.py")
    sc.stub("core.bootstrap", MODES_CONFIG={}, BUTTONS_CONFIG={"GIFT_BUTTON_ENABLE": True})
    sc.stub("services.tariffs", calculate_config_price=config_price)
    sc.stub("services.addons", calc_carried_addons_price_rub=lambda *a, **k: 0)
    sc.stub("services.tariffs.tariff_display", GB=1 << 30, get_effective_limits_for_key=fake_limits)
    sc.load("services.tariffs.renewal_groups", "services/tariffs/renewal_groups.py")
    sc.stub("database.tariffs", get_tariff_by_id=fake_tariff)
    sc.stub("database", get_tariff_by_id=fake_tariff)
    M["keys"] = keys = sc.load("services.keys", "services/keys.py")
    keys.get_tariff_by_id = fake_tariff
    M["gifts"] = sc.load("services.gifts", "services/gifts.py")
    M["gifts"].get_tariff_by_id = fake_tariff
    sc.stub("fastapi", APIRouter=sc.Router, HTTPException=sc.HTTPError)
    sc.stub("aiogram", Router=sc.Router)
    sc.stub("api.v2.schemas.web_public", GiftRedeemResponse=lambda **kw: kw)
    M["site"] = sc.load("api.v2.routes.gifts", "api/v2/routes/gifts.py")
    M["site"].service_redeem_gift = M["gifts"].redeem_gift
    sc.stub("handlers.keys.renew.switch", rub=lambda v: f"{float(v):.2f}".rstrip("0").rstrip("."))
    M["bot"] = sc.load("handlers.start", "handlers/start.py")


def tearDownModule():
    sc.uninstall()


def run(coro):
    return asyncio.run(coro)


class Base(unittest.TestCase):
    def setUp(self):
        sc.CALLS.clear()
        KEYS.clear()
        self.now = int(time.time() * 1000)
        TARIFFS.clear()
        TARIFFS[79] = {"id": 79, "name": "79", "group_code": "basic", "subgroup_title": None, "price_rub": 440,
                       "duration_days": 60, "device_limit": 3, "traffic_limit": None}
        TARIFFS[78] = {"id": 78, "name": "78", "group_code": "basic", "subgroup_title": None, "price_rub": 229,
                       "duration_days": 30, "device_limit": 1, "traffic_limit": None}
        TARIFFS[1] = {"id": 1, "name": "trial", "group_code": "trial", "subgroup_title": None, "price_rub": 90,
                      "duration_days": 3, "device_limit": 1, "traffic_limit": None}
        db = __import__("database")
        stubs = dict(
            get_keys=sc.rec("get_keys", lambda *a: [types.SimpleNamespace(**k) for k in KEYS]),
            get_key_details=sc.rec("details", lambda s, email: next(dict(k) for k in KEYS if k["email"] == email)),
        )
        for name, fn in stubs.items():
            setattr(db, name, fn)
        g = M["gifts"]
        self.gift = gift()
        for name, fn in dict(
            get_gift_locked=sc.rec("locked", lambda *a: self.gift),
            resolve_user_optional=sc.rec("user", types.SimpleNamespace(id=7, tg_id=7, created_at=None, trial=1)),
            get_gift_usage=sc.rec("usage", None), count_gift_usages=sc.rec("count", 0),
            get_referral_by_referred_id=sc.rec("ref", object()), update_trial=sc.rec("update_trial"),
            record_gift_usage=sc.rec("record_usage"), mark_gift_fully_redeemed=sc.rec("mark"),
            notify_web=sc.rec("notify"), update_balance=sc.rec("update_balance"),
        ).items():
            setattr(g, name, fn)
        M["keys"].execute_renewal = sc.rec("execute_renewal")
        M["keys"].create_vpn_key_headless = sc.rec("create_key")

    def key(self, tariff_id, days_left, **kw):
        row = dict(email=f"k{len(KEYS)}", client_id=f"c{len(KEYS)}", server_id="srv", tariff_id=tariff_id,
                   expiry_time=self.now + int(days_left * DAY_MS), is_frozen=False, selected_device_limit=None,
                   selected_traffic_limit=None, selected_price_rub=None, current_device_limit=None,
                   current_traffic_limit=None, user_id=7)
        row.update(kw)
        KEYS.append(row)
        return row

    def redeem(self, choice=None):
        return run(M["gifts"].redeem_gift(sc.FakeSession(), "g1", 7, choice=choice))

    def renewal(self):
        calls = sc.called("execute_renewal")
        self.assertEqual(len(calls), 1, calls)
        return calls[0][2]

    def tearDown(self):
        self.assertEqual(sc.called("update_balance"), [], "баланс тронут при активации подарка")


class GiftBranches(Base):
    def test_no_keys_creates_key(self):
        r = self.redeem()
        self.assertEqual(r.state, "created")
        self.assertEqual(len(sc.called("create_key")), 1)
        self.assertEqual(sc.called("execute_renewal"), [])

    def test_expired_same_config_key_is_revived(self):
        k = self.key(79, -3)  # живых нет — оживляем истёкший, второй ключ не создаём
        r = self.redeem()
        self.assertEqual((r.state, r.client_id), ("extended", k["client_id"]))
        call = self.renewal()
        self.assertEqual((call["tariff_id"], call["cost"]), (79, 0))
        self.assertAlmostEqual(call["new_expiry_time"], self.now + 60 * DAY_MS, delta=5000)
        self.assertEqual(sc.called("create_key"), [])

    def test_expired_other_config_key_takes_gift_tariff_without_asking(self):
        k = self.key(1, -3)  # истёкший пробник
        r = self.redeem("extend")  # выбор «продлить» для истёкшего не применим
        self.assertEqual((r.state, r.client_id), ("replaced", k["client_id"]))
        call = self.renewal()
        self.assertEqual((call["tariff_id"], call["carry_addons"]), (79, False))
        self.assertAlmostEqual(call["new_expiry_time"], self.now + 60 * DAY_MS, delta=5000)
        self.assertEqual(sc.called("create_key"), [])

    def test_latest_expired_key_is_revived(self):
        self.key(78, -20)
        k = self.key(78, -2)
        self.assertEqual(self.redeem().client_id, k["client_id"])

    def test_frozen_expired_key_is_not_revived(self):
        self.key(78, -3, is_frozen=True)
        r = self.redeem()
        self.assertEqual(r.state, "created")
        self.assertEqual(sc.called("execute_renewal"), [])

    def test_same_config_extends_without_new_key(self):
        k = self.key(79, 10)
        r = self.redeem()
        self.assertEqual((r.state, r.client_id), ("extended", k["client_id"]))
        call = self.renewal()
        self.assertEqual((call["tariff_id"], call["cost"]), (79, 0))
        self.assertEqual(call["new_expiry_time"], k["expiry_time"] + 60 * DAY_MS)
        self.assertEqual(sc.called("create_key"), [])

    def test_other_config_asks_and_changes_nothing(self):
        self.key(78, 20)
        r = self.redeem()
        self.assertEqual(r.state, "needs_choice")
        o = r.options
        self.assertEqual((o["remaining_rub"], o["gift_value_rub"], o["surplus_rub"]), (152.67, 440, 0))
        self.assertEqual(o["extend_days"], 57.64)  # 440 ₽ по 229 ₽ за 30 дней
        for name in ("execute_renewal", "create_key", "update_trial", "record_usage"):
            self.assertEqual(sc.called(name), [], f"{name} вызван до выбора")

    def test_choice_replace_switches_to_gift_tariff(self):
        self.key(78, 20)
        r = self.redeem("replace")
        self.assertEqual(r.state, "replaced")
        call = self.renewal()
        self.assertEqual((call["tariff_id"], call["cost"], call["carry_addons"]), (79, 0, False))
        self.assertAlmostEqual(call["new_expiry_time"], self.now + 60 * DAY_MS, delta=5000)
        self.assertEqual(len(sc.called("record_usage")), 1)

    def test_choice_extend_converts_value_to_current_days(self):
        k = self.key(78, 20)
        r = self.redeem("extend")
        self.assertEqual(r.state, "extended")
        call = self.renewal()
        self.assertEqual((call["tariff_id"], call["cost"]), (78, 0))
        self.assertEqual(call["new_expiry_time"], k["expiry_time"] + int(440 * 30 * DAY_MS / 229))

    def test_trial_key_is_replaced_without_asking(self):
        self.key(1, 2)
        r = self.redeem()
        self.assertEqual(r.state, "replaced")
        self.assertEqual(self.renewal()["tariff_id"], 79)


class SameFunctionBotAndSite(Base):
    def site(self, choice):
        site = M["site"]
        sc.stub("api.ratelimit", enforce_rate_limit=sc.rec("ratelimit"))
        site.get_request_actor = lambda req: types.SimpleNamespace(billing_user_id=7)
        site._check_gifts_enabled = lambda: None
        body = types.SimpleNamespace(gift_code="g1", choice=choice)
        return run(site.redeem_gift(body, MagicMock(), session=sc.FakeSession(), identity=None))

    def bot(self, choice):
        msg = MagicMock()
        msg.answer = AsyncMock()
        run(M["bot"].activate_gift_in_bot(msg, sc.FakeSession(), "g1", 7, choice=choice))
        return msg.answer.call_args

    def test_site_returns_choice_state(self):
        self.key(78, 20)
        resp = self.site(None)
        self.assertEqual(resp["state"], "needs_choice")
        self.assertEqual(resp["options"]["extend_days"], 57.64)

    def test_bot_shows_two_buttons_then_applies_same(self):
        self.key(78, 20)
        shown = self.bot(None)
        self.assertIn("Заменить тариф", shown.args[0])
        self.assertIn("Продлить текущий", shown.args[0])
        self.assertEqual(sc.called("execute_renewal"), [])
        for choice in ("replace", "extend"):
            sc.CALLS.clear()
            self.bot(choice)
            bot_call = self.renewal()
            sc.CALLS.clear()
            self.site(choice)
            site_call = self.renewal()
            for volatile in ("new_expiry_time", "session"):
                bot_call.pop(volatile), site_call.pop(volatile)
            self.assertEqual(bot_call, site_call, f"бот и сайт разошлись на {choice}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
