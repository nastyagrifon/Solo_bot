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
            resolve_price_to_charge=_rec("price", lambda s, d: TARIFFS[d["tariff_id"]]["price_rub"]),
        )
        for name, fn in stubs.items():
            setattr(mod, name, fn)
        ctx = types.SimpleNamespace(session=FakeSession(), get_tariff=lambda tid: dict(TARIFFS[tid]))
        return run(mod.try_auto_renew(ctx, key))

    def test_charges_successor_price_same_function(self):
        result = self.renew()
        self.assertEqual(result.status, M["auto"].RenewalStatus.SUCCESS)
        price_call = self.names("price")[0]
        self.assertEqual(price_call[1][1]["tariff_id"], 2)
        self.assertIsNone(price_call[1][1]["selected_device_limit"], "опции старого тарифа ушли на преемника")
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
            check_tariff_exists=_rec("exists", True), process_renewal_forbidden_groups=_rec("fg", []),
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
    def preview(self, body_tariff_id):
        mod = M["site_renew"]
        mod.resolve_billing_user_id = _rec("billing", 7)
        quote = types.SimpleNamespace(
            is_switch=True, net_cost_rub=300, keeps_period=False, credit_rub=0, refund_to_balance_rub=0,
            credit_days=0, credit_value_rub=0, selected_device_limit=None, total_gb=0, carried_addons_rub=0,
            carried_device_limit=None, carried_traffic_limit=None, selected_traffic_limit=None,
        )
        _stub(
            "services.keys",
            calculate_renewal_pricing=_rec("pricing", types.SimpleNamespace(
                balance=0, base_price_rub=300, discount_rub=0, applied_coupon_code=None)),
            compute_renewal_quote=_rec("quote", quote),
            normalize_expiry_ms=lambda x: x,
        )
        mod.autopay_terms_for_tariff = lambda *a: None
        db_key = types.SimpleNamespace(tariff_id=1, expiry_time=1, email="k1", server_id="srv", is_frozen=False,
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
