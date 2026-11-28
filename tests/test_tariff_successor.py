"""Отключённый тариф продлевается на преемника.

Выключенный тариф (``is_active=false``) оставлял свои ключи без пути продления:
сайт получал 404 на ``/api/tariffs/config-price`` и показывал «0 ₽», автопродление
с баланса отказывало, бот предлагал пустую группу. Теперь у тарифа есть преемник
(``superseded_by``) или явное «нет преемника» (``no_successor``), и все три места
продления берут тариф через ``resolve_renewal_tariff``.

Проверяем: резолвер (цепочка, цикл, глубина, «нет преемника»); отказ админки
выключить тариф без выбора; бот, сайт и автопродление продлевают на преемника.
Ядро подменено заглушками, база и сеть не нужны.
Запуск из корня проекта: ``python3 -m unittest tests.test_tariff_successor -v``
"""

import asyncio
import contextlib
import importlib
import importlib.abc
import importlib.util
import pathlib
import sys
import types
import unittest

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

ROOT = pathlib.Path(__file__).resolve().parent.parent
STUB_ROOTS = {
    "aiogram", "sqlalchemy", "fastapi", "pydantic", "pytz", "core", "database", "handlers", "hooks",
    "logger", "middlewares", "services", "settings", "api", "filters", "panels", "utils",
}
TARIFFS: dict[int, dict] = {}
CALLS: list[tuple] = []
_SAVED_MODULES: dict = {}
M: dict[str, types.ModuleType] = {}


class _AutoModule(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        value = MagicMock(name=f"{self.__name__}.{name}")
        setattr(self, name, value)
        return value


class _StubFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path, target=None):
        if name.split(".")[0] in STUB_ROOTS:
            return importlib.util.spec_from_loader(name, self, is_package=True)
        return None

    def create_module(self, spec):
        module = _AutoModule(spec.name)
        module.__path__ = []
        return module

    def exec_module(self, module):
        pass


_FINDER = _StubFinder()


class _Router:
    """Декораторы роутеров возвращают функцию как есть."""

    def __getattr__(self, name):
        return lambda *a, **k: (lambda fn: fn)


class HTTPError(Exception):
    def __init__(self, status_code=500, detail=""):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class FakeResult:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value

    def scalar(self):
        return self.value

    def first(self):
        return self.value

    def scalars(self):
        return types.SimpleNamespace(all=lambda: list(self.value or []))


class FakeSession:
    def __init__(self, *results):
        self.results = list(results)

    async def execute(self, *a, **k):
        return FakeResult(self.results.pop(0) if self.results else None)


async def fake_get_tariff_by_id(session, tariff_id):
    row = TARIFFS.get(int(tariff_id))
    return dict(row) if row else None


def _tariff(tid, *, active=True, group="main", price=100, to=None, none=False):
    TARIFFS[tid] = {
        "id": tid, "name": f"t{tid}", "group_code": group, "subgroup_title": None, "price_rub": price,
        "duration_days": 30, "is_active": active, "superseded_by": to, "no_successor": none,
        "device_limit": 3, "traffic_limit": None, "configurable": False,
    }


def _rec(name, result=None):
    async def fn(*a, **k):
        CALLS.append((name, a, k))
        return result(*a, **k) if callable(result) else result

    return fn


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _stub(name, **attrs):
    module = importlib.import_module(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


def setUpModule():
    _SAVED_MODULES.update(sys.modules)
    for name in list(sys.modules):
        if name.split(".")[0] in STUB_ROOTS:
            del sys.modules[name]
    sys.meta_path.insert(0, _FINDER)

    _stub("database.tariffs", get_tariff_by_id=fake_get_tariff_by_id)
    M["successor"] = succ = _load("services.tariffs.successor", "services/tariffs/successor.py")

    _stub("aiogram", Router=_Router)
    _stub("fastapi", APIRouter=_Router, HTTPException=HTTPError)
    _stub("pytz", timezone=lambda name: timezone.utc)
    _stub("logger", logger=MagicMock())

    # Админка бота.
    _stub("handlers.admin.tariffs", router=_Router())
    _stub("handlers.admin.panel.headers", menu_text=lambda *a: "\n".join(map(str, a)), quote=lambda s: s)
    _stub("handlers.admin.tariffs.tariff_utils", render_tariff_card=lambda t: ("card", None))
    M["admin"] = _load("handlers.admin.tariffs.tariff_manage", "handlers/admin/tariffs/tariff_manage.py")

    # Автопродление.
    @contextlib.asynccontextmanager
    async def operation_session(session):
        yield session

    _stub("middlewares.session", operation_session=operation_session)
    M["auto"] = _load("handlers.notifications.renewal", "handlers/notifications/renewal.py")

    # Продление в боте.
    _stub("handlers.keys.renew.flow", normalize_expiry_ms=lambda x: x)
    _stub("handlers.utils", render_text=lambda *a, **k: "text")
    _stub("settings.texts", PLAN_SELECTION_TEXT="", PLAN_SELECTION_HINT="hint")
    M["bot"] = _load("handlers.keys.renew.router", "handlers/keys/renew/router.py")

    # Сайт.
    common = _stub(
        "api.v2.routes.keys._common",
        user_router=_Router(), HTTPException=HTTPError, datetime=datetime, timezone=timezone,
        timedelta=timedelta, get_tariff_by_id=fake_get_tariff_by_id,
        AccountKeyRenewResponse=lambda **kw: kw,
        _key_actions_config=lambda: types.SimpleNamespace(renew_enabled=True),
    )
    common.__all__ = [
        "HTTPException", "datetime", "timezone", "timedelta", "get_tariff_by_id", "AccountKeyRenewResponse",
        "select", "Key", "Server", "Request", "Query", "Depends", "AsyncSession", "get_session",
        "verify_identity_token", "AccountKeyRenewRequest", "logger",
    ]
    for name in common.__all__:
        getattr(common, name)
    _stub("services.tariffs", ensure_allowed_config=lambda t, d, tr: (d, tr),
          calculate_config_price=lambda t, d, tr: t["price_rub"])
    real_groups = _load("services.tariffs.renewal_groups", "services/tariffs/renewal_groups.py")
    assert real_groups.resolve_renewal_tariff_group
    _stub("api.v2.schemas.web_public", TariffConfigPriceResponse=lambda **kw: kw)
    M["site_renew"] = _load("api.v2.routes.keys.user.renew", "api/v2/routes/keys/user/renew.py")
    M["site_tariffs"] = _load("api.v2.routes.tariffs", "api/v2/routes/tariffs.py")
    for module in (M["auto"], M["bot"], M["site_renew"], M["site_tariffs"]):
        assert module.resolve_renewal_tariff is succ.resolve_renewal_tariff
    M["site_tariffs"].get_tariff_by_id = fake_get_tariff_by_id
    M["bot"].get_tariff_by_id = fake_get_tariff_by_id

    # Настоящие цены конфигуратора: сайт считает calculate_config_price, автопродление — resolve_price_to_charge.
    _stub("database", get_tariff_by_id=fake_get_tariff_by_id)
    _load("core.settings.tariffs_config", "core/settings/tariffs_config.py")
    M["display"] = _load("services.tariffs.tariff_display", "services/tariffs/tariff_display.py")
    M["pricing"] = _load("services.tariffs.pricing", "services/tariffs/pricing.py")


def tearDownModule():
    sys.meta_path.remove(_FINDER)
    sys.modules.clear()
    sys.modules.update(_SAVED_MODULES)


def run(coro):
    return asyncio.run(coro)


class Base(unittest.TestCase):
    def setUp(self):
        TARIFFS.clear()
        CALLS.clear()
        # Тариф ключа отключён, преемник — активный тариф другой группы.
        _tariff(1, active=False, group="biz", price=100, to=2)
        _tariff(2, group="main", price=300)
        _tariff(3, group="main", price=500)
        _tariff(4, group="srv", price=200)

    def names(self, name):
        return [c for c in CALLS if c[0] == name]


class Resolver(Base):
    def resolve(self, tid):
        result = run(M["successor"].resolve_renewal_tariff(None, TARIFFS.get(tid)))
        return result["id"] if result else None

    def test_active_tariff_renews_itself(self):
        self.assertEqual(self.resolve(2), 2)

    def test_chain_to_first_active(self):
        _tariff(5, active=False, to=1)
        self.assertEqual(self.resolve(5), 2)

    def test_explicit_no_successor(self):
        _tariff(5, active=False, to=2, none=True)
        self.assertIsNone(self.resolve(5))

    def test_choice_not_made(self):
        _tariff(5, active=False)
        self.assertIsNone(self.resolve(5))

    def test_cycle_does_not_hang(self):
        _tariff(5, active=False, to=6)
        _tariff(6, active=False, to=5)
        self.assertIsNone(self.resolve(5))

    def test_depth_ten_hops(self):
        for tid in range(10, 20):
            _tariff(tid, active=False, to=tid + 1)
        _tariff(20, group="main")
        self.assertEqual(self.resolve(10), 20)
        _tariff(9, active=False, to=10)
        self.assertIsNone(self.resolve(9), "одиннадцать переходов — глубже предела")

    def test_deleted_successor(self):
        _tariff(5, active=False, to=99)
        self.assertIsNone(self.resolve(5))


class AdminRefuse(Base):
    def check(self, tid=1, **state):
        return run(M["successor"].successor_choice_error(None, tid, **state))

    def test_disable_without_choice_refused(self):
        error = self.check(is_active=False, superseded_by=None, no_successor=False)
        self.assertEqual(error, M["successor"].DEACTIVATE_NEEDS_CHOICE)

    def test_valid_choices(self):
        self.assertIsNone(self.check(is_active=False, superseded_by=2, no_successor=False))
        self.assertIsNone(self.check(is_active=False, superseded_by=None, no_successor=True))

    def test_self_inactive_and_both_refused(self):
        self.assertIsNotNone(self.check(tid=2, is_active=False, superseded_by=2, no_successor=False))
        self.assertIsNotNone(self.check(tid=3, is_active=False, superseded_by=1, no_successor=False))
        self.assertIsNotNone(self.check(is_active=False, superseded_by=2, no_successor=True))

    def test_api_checks_only_activity_and_successor_edits(self):
        legacy = types.SimpleNamespace(id=5, is_active=False, superseded_by=None, no_successor=False)
        upd = M["successor"].successor_error_for_update
        self.assertIsNone(run(upd(None, legacy, {"name": "x"})), "старые выключенные тарифы правятся как раньше")
        self.assertIsNone(run(upd(None, legacy, {"is_active": True})), "включение без выбора")
        active = types.SimpleNamespace(id=2, is_active=True, superseded_by=None, no_successor=False)
        self.assertIsNotNone(run(upd(None, active, {"is_active": False})))
        self.assertIsNone(run(upd(None, active, {"is_active": False, "superseded_by": 3})))

    def test_bot_does_not_disable_without_choice(self):
        orm = types.SimpleNamespace(id=2, name="t2", is_active=True, superseded_by=None, no_successor=False)
        cands = [types.SimpleNamespace(id=3, name="t3", group_code="main", price_rub=500)]
        cb = MagicMock(data="toggle_active|2")
        cb.message.edit_text = AsyncMock()
        run(M["admin"].toggle_tariff_status(cb, FakeSession(orm, cands)))
        self.assertTrue(orm.is_active, "тариф выключился без выбора преемника")
        self.assertIn(M["successor"].DEACTIVATE_NEEDS_CHOICE, cb.message.edit_text.call_args.kwargs["text"])

    def test_bot_refuses_self_and_disables_with_choice(self):
        orm = types.SimpleNamespace(id=2, name="t2", is_active=True, superseded_by=None, no_successor=False)
        cb = MagicMock(data="tariff_successor|2|2")
        cb.answer, cb.message.edit_text = AsyncMock(), AsyncMock()
        run(M["admin"].deactivate_tariff_with_successor(cb, FakeSession(orm)))
        self.assertTrue(orm.is_active)
        self.assertTrue(cb.answer.call_args.kwargs.get("show_alert"))
        cb.data = "tariff_successor|2|3"
        run(M["admin"].deactivate_tariff_with_successor(cb, FakeSession(orm)))
        self.assertEqual((orm.is_active, orm.superseded_by, orm.no_successor), (False, 3, False))
        cb.data = "tariff_successor|2|0"
        run(M["admin"].deactivate_tariff_with_successor(cb, FakeSession(orm)))
        self.assertEqual((orm.is_active, orm.superseded_by, orm.no_successor), (False, None, True))

    def test_enable_clears_nothing(self):
        orm = types.SimpleNamespace(id=1, name="t1", is_active=False, superseded_by=2, no_successor=False)
        cb = MagicMock(data="toggle_active|1")
        cb.message.edit_text = AsyncMock()
        run(M["admin"].toggle_tariff_status(cb, FakeSession(orm)))
        self.assertEqual((orm.is_active, orm.superseded_by), (True, 2))


def pricing_for(tariff_id, selected_device_limit=None, selected_traffic_limit=None):
    """Заглушка calculate_renewal_pricing: цена конфигуратора тарифа, без докупок."""
    tariff = TARIFFS[int(tariff_id)]
    if "pricing" in M and tariff.get("configurable"):
        price = M["pricing"].calculate_config_price(tariff, selected_device_limit, selected_traffic_limit)
    else:
        price = tariff["price_rub"]
    return types.SimpleNamespace(
        final_price_rub=price, selected_device_limit=selected_device_limit,
        selected_traffic_limit=selected_traffic_limit, carried_device_limit=None, carried_traffic_limit=None,
        coupon_id=None,
    )


class AutoRenew(Base):
    def renew(self):
        mod = M["auto"]
        key = types.SimpleNamespace(
            user_id=7, tg_id=7, client_id="c1", email="k1", server_id="srv", tariff_id=1, is_frozen=False,
            expiry_time=1, selected_device_limit=5, selected_traffic_limit=None, current_device_limit=5,
            current_traffic_limit=None, selected_price_rub=100,
        )
        stubs = dict(
            lock_owned_key_for_operation=_rec("lock", key), check_notification_time=_rec("ntime", True),
            get_tariffs_for_cluster=_rec("cluster", [TARIFFS[2]]), run_hooks=_rec("hooks", []),
            get_balance=_rec("balance", 1000), update_balance=_rec("update_balance", 700),
            update_key_expiry=_rec("expiry"), update_key_tariff=_rec("update_key_tariff"),
            add_notification=_rec("notif"), renew_key_in_cluster=_rec("panel", True),
            resolve_key_operation_owner=_rec("owner", 7), get_effective_limits_for_key=_rec("limits", (3, 0)),
            calculate_renewal_pricing=_rec("price", lambda s, owner, email, tid, **kw: pricing_for(tid, **kw)),
            record_subscription_event=_rec("event"), mark_coupon_used=_rec("coupon_used"),
        )
        for name, fn in stubs.items():
            setattr(mod, name, fn)
        preload = (lambda tid: dict(TARIFFS[tid])) if self.preloaded else (lambda tid: None)
        ctx = types.SimpleNamespace(session=FakeSession(), get_tariff=preload)
        return run(mod.try_auto_renew(ctx, key))

    preloaded = True

    def test_successor_without_preload(self):
        # Без предзагрузки тариф берётся из базы и выключенным — иначе преемник не находится.
        self.preloaded = False
        self.assertEqual(self.renew().status, M["auto"].RenewalStatus.SUCCESS)
        self.assertEqual(self.names("update_key_tariff")[0][1][2], 2)

    def test_charges_successor_price_same_function(self):
        result = self.renew()
        self.assertEqual(result.status, M["auto"].RenewalStatus.SUCCESS)
        price_call = self.names("price")[0]
        self.assertEqual(price_call[1][3], 2)
        self.assertIsNone(price_call[2]["selected_device_limit"], "опции старого тарифа ушли на преемника")
        self.assertEqual(self.names("update_balance")[0][1][2], -300)
        self.assertEqual(self.names("update_key_tariff")[0][1][2], 2)

    def test_no_successor_does_not_renew(self):
        TARIFFS[1].update(superseded_by=None, no_successor=True)
        result = self.renew()
        self.assertEqual(result.status, M["auto"].RenewalStatus.FORBIDDEN_TARIFF)
        self.assertEqual(self.names("update_balance"), [])


class BotRenew(Base):
    def screen(self):
        mod = M["bot"]
        record = {"client_id": "c1", "user_id": 7, "expiry_time": 1_900_000_000_000, "server_id": "srv",
                  "tariff_id": 1}
        stubs = dict(
            resolve_key=_rec("rk", types.SimpleNamespace(email="k1", user_id=7, client_id="c1")),
            get_key_details=_rec("kd", record), key_owned_by_user=lambda r, u: True,
            check_tariff_exists=_rec("exists", lambda s, tid: TARIFFS[int(tid)].get("is_active") is not False),
            process_renewal_forbidden_groups=_rec("fg", []),
            check_hot_lead_discount=_rec("hot", {"available": False}),
            check_cold_lead_discount=_rec("cold", {"available": False}),
            process_purchase_tariff_group_override=_rec("ovr", None),
            get_tariffs=_rec("gt", lambda s, group_code, **k: {
                "tariffs": [dict(t) for t in TARIFFS.values() if t["group_code"] == group_code]}),
            order_tariff_items=lambda g: [("tariff", t) for t in g.get(None, [])] + [("sub", k) for k in g if k],
            add_tariff_button_generic=_rec("button", None), process_renew_tariffs=_rec("hb", []),
            get_balance=_rec("bal", 0), format_for_user=_rec("fmt", "0"), edit_or_send_message=_rec("edit"),
            format_tariff_descriptions=lambda *a, **k: "",
        )
        for name, fn in stubs.items():
            setattr(mod, name, fn)
        _stub("handlers.tariffs.buy.config", clear_user_renewal_context=_rec("clear"))
        mod.logger.error.reset_mock()
        cb = MagicMock(data="renew_key|c1")
        cb.from_user.id, cb.from_user.language_code = 7, None
        cb.message.answer = AsyncMock()
        run(mod.process_callback_renew_key(cb, AsyncMock(), FakeSession(("srv",))))
        self.assertTrue(self.names("edit"), f"экран не показан: {mod.logger.error.call_args}")
        return [c[2]["tariff"]["id"] for c in self.names("button")]

    def test_renew_screen_offers_successor(self):
        self.assertEqual(self.screen(), [2])

    def test_no_successor_shows_server_group(self):
        TARIFFS[1].update(superseded_by=None, no_successor=True)
        self.assertEqual(self.screen(), [4])


class SiteRenew(Base):
    def preview(self, body_tariff_id, key_tariff_id=1):
        mod = M["site_renew"]
        mod.resolve_billing_user_id = _rec("billing", 7)
        quote = types.SimpleNamespace(
            is_switch=True, net_cost_rub=300, keeps_period=False, credit_rub=0, refund_to_balance_rub=0,
            credit_days=0, credit_value_rub=0, selected_device_limit=None, total_gb=0, carried_addons_rub=0,
            carried_device_limit=None, carried_traffic_limit=None, selected_traffic_limit=None, surplus_rub=0,
        )
        _stub(
            "services.keys",
            calculate_renewal_pricing=_rec("pricing", types.SimpleNamespace(
                balance=0, base_price_rub=300, discount_rub=0, applied_coupon_code=None)),
            compute_renewal_quote=_rec("quote", quote),
            normalize_expiry_ms=lambda x: x,
        )
        mod.autopay_terms_for_tariff = lambda *a: None
        db_key = types.SimpleNamespace(tariff_id=key_tariff_id, expiry_time=1, email="k1", server_id="srv",
                                       is_frozen=False,
                                       selected_device_limit=None, selected_traffic_limit=None,
                                       current_device_limit=None, current_traffic_limit=None)
        body = types.SimpleNamespace(tariff_id=body_tariff_id, selected_device_limit=None,
                                     selected_traffic_limit=None, coupon_code=None)
        return run(mod.user_key_renew("c1", body, MagicMock(), force_web=False, preview=True,
                                      session=FakeSession(db_key, "srv"), identity=None))

    def test_old_tariff_renews_on_successor(self):
        for body_tariff_id in (None, 1):
            CALLS.clear()
            resp = self.preview(body_tariff_id)
            self.assertEqual(resp["tariff_id"], 2)
            self.assertEqual(self.names("pricing")[0][2]["tariff_id"], 2)

    def test_no_successor_asks_to_choose(self):
        TARIFFS[1].update(superseded_by=None, no_successor=True)
        resp = self.preview(None)
        self.assertTrue(resp["requires_tariff_selection"])
        self.assertEqual(resp["available_tariff_group"], "srv")

    def test_site_price_is_successor_price(self):
        resp = run(M["site_tariffs"].get_tariff_config_price(1, None, None, session=None))
        self.assertEqual(resp, {"price_rub": 300, "tariff_id": 2})
        TARIFFS[1].update(superseded_by=None, no_successor=True)
        with self.assertRaises(HTTPError) as caught:
            run(M["site_tariffs"].get_tariff_config_price(1, None, None, session=None))
        self.assertEqual(caught.exception.status_code, 404)


class SuccessorKeepsDevices(Base):
    """Устройства ключа переходят в выбор конфигуратора преемника; цены — как в одобренной раскладке."""

    def setUp(self):
        super().setUp()
        # business 36: 365 дней, 3 устройства в тарифе → 93 (1–10 устройств, +1010 ₽ за устройство).
        _tariff(36, active=False, group="business", price=2335, to=93)
        TARIFFS[36].update(device_limit=3, duration_days=365)
        _tariff(93, group="business2", price=2335)
        TARIFFS[93].update(configurable=True, device_limit=1, device_options=list(range(1, 11)),
                           device_step_rub=1010, duration_days=365)
        # 33: 30 дней, 3 устройства → 78 (+99 ₽ за устройство); 32: одно устройство → 78.
        _tariff(33, active=False, group="business", price=500, to=78)
        TARIFFS[33].update(device_limit=3)
        _tariff(32, active=False, group="business", price=300, to=78)
        TARIFFS[32].update(device_limit=1)
        _tariff(78, group="basic", price=229)
        TARIFFS[78].update(configurable=True, device_limit=1, device_options=list(range(1, 17)), device_step_rub=99)

    def pick(self, key):
        return run(M["successor"].successor_selection(None, key, TARIFFS[TARIFFS[key["tariff_id"]]["superseded_by"]]))

    def prices(self, tariff_id, devices):
        site = M["pricing"].calculate_config_price(TARIFFS[tariff_id], devices, None)
        state = {"tariff_id": tariff_id, "selected_device_limit": devices}
        auto = run(M["display"].resolve_price_to_charge(None, state))
        return site, auto

    def test_business_36_to_93_three_devices(self):
        key = {"tariff_id": 36, "current_device_limit": None, "selected_device_limit": None}
        self.assertEqual(self.pick(key), (3, None))
        self.assertEqual(self.prices(93, 3), (4355, 4355))  # 2335 + 2 × 1010

    def test_33_to_78_three_devices(self):
        self.assertEqual(self.pick({"tariff_id": 33}), (3, None))
        self.assertEqual(self.prices(78, 3), (427, 427))  # 229 + 2 × 99

    def test_one_device_stays_one(self):
        self.assertEqual(self.pick({"tariff_id": 32}), (1, None))
        self.assertEqual(self.prices(78, 1), (229, 229))

    def test_key_fields_win_and_clamp_to_options(self):
        self.assertEqual(self.pick({"tariff_id": 36, "current_device_limit": 12}), (10, None), "сверх наибольшего варианта")
        self.assertEqual(self.pick({"tariff_id": 36, "selected_device_limit": 5}), (5, None))
        TARIFFS[93]["device_options"] = [1, 2, 5]
        self.assertEqual(self.pick({"tariff_id": 36}), (5, None), "нет 3 — ближайший не меньше")

    def test_not_a_successor_keeps_base(self):
        sel = run(M["successor"].successor_selection(None, {"tariff_id": 2}, TARIFFS[78]))
        self.assertEqual(sel, (None, None), "обычная смена тарифа не трогается")

    def test_autorenew_charges_successor_price_for_key_devices(self):
        mod = M["auto"]
        key = {"user_id": 7, "tg_id": 7, "client_id": "c1", "email": "k1", "server_id": "srv", "tariff_id": 36,
               "is_frozen": False, "expiry_time": 1, "selected_device_limit": None, "selected_traffic_limit": None,
               "current_device_limit": None, "current_traffic_limit": None, "selected_price_rub": None}
        key = types.SimpleNamespace(get=key.get, **key)
        written = {}

        class Stmt:
            def where(self, *a):
                return self

            def values(self, **kw):
                written.update(kw)
                return self

        for name, fn in dict(
            lock_owned_key_for_operation=_rec("lock", key), check_notification_time=_rec("ntime", True),
            get_tariffs_for_cluster=_rec("cluster", [TARIFFS[93]]), run_hooks=_rec("hooks", []),
            get_balance=_rec("balance", 10000), update_balance=_rec("update_balance", 1),
            update_key_expiry=_rec("expiry"), update_key_tariff=_rec("update_key_tariff"),
            add_notification=_rec("notif"), renew_key_in_cluster=_rec("panel", True),
            resolve_key_operation_owner=_rec("owner", 7), get_effective_limits_for_key=_rec("limits", (3, 0)),
            calculate_renewal_pricing=_rec("price", lambda s, owner, email, tid, **kw: pricing_for(tid, **kw)),
            record_subscription_event=_rec("event"), mark_coupon_used=_rec("coupon_used"),
            update=lambda model: Stmt(),
        ).items():
            setattr(mod, name, fn)
        ctx = types.SimpleNamespace(session=FakeSession(), get_tariff=lambda tid: dict(TARIFFS[tid]))
        result = run(mod.try_auto_renew(ctx, key))
        self.assertEqual(result.status, mod.RenewalStatus.SUCCESS)
        self.assertEqual(self.names("update_balance")[0][1][2], -4355)
        self.assertEqual((written["selected_device_limit"], written["current_device_limit"]), (3, 3))

    def test_site_renew_carries_key_devices(self):
        CALLS.clear()
        SiteRenew.preview(self, None, key_tariff_id=36)
        kw = self.names("pricing")[0][2]
        self.assertEqual((kw["tariff_id"], kw["selected_device_limit"]), (93, 3))
        self.assertEqual(self.names("quote")[0][2]["new_selected_device"], 3)

    def test_site_config_price_uses_key_devices_of_old_tariff(self):
        M["site_tariffs"].calculate_config_price = M["pricing"].calculate_config_price
        resp = run(M["site_tariffs"].get_tariff_config_price(36, None, None, session=None))
        self.assertEqual(resp, {"price_rub": 4355, "tariff_id": 93})


if __name__ == "__main__":
    unittest.main(verbosity=2)
