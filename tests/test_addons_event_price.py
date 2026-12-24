"""Докупка в боте пишет событие ``addons`` со списанной суммой.

Раньше оба режима и докупка после оплаты в кассе списывали деньги, а в журнал попадало только ``renewed`` без
цены из ``update_key_expiry``: списания не было в ленте баланса.

Тест читает только исходник, база и aiogram не нужны.
Запуск из корня проекта: ``venv/bin/python -m unittest tests.test_addons_event_price -v``
"""

import ast
import unittest

from tests.test_created_event_price import _calls, _func


class AddonsEventPrice(unittest.TestCase):
    def _assert_priced(self, mode):
        fn = _func(f"handlers/tariffs/addons/{mode}/router.py", "handle_addons_confirm")
        # событие обязано лежать в той же транзакции, что и списание
        nested = next(
            n
            for n in ast.walk(fn)
            if isinstance(n, ast.AsyncWith)
            and ast.unparse(n.items[0].context_expr) == "billing_session.begin_nested()"
        )
        (debit,) = _calls(nested, "update_balance")
        events = _calls(nested, "record_subscription_event")
        self.assertEqual(len(events), 1)
        kw = {k.arg: ast.unparse(k.value) for k in events[0].keywords}
        self.assertEqual(ast.unparse(events[0].args[0]), "billing_session")
        self.assertEqual(kw["event_type"], "'addons'")
        self.assertEqual(kw["price_rub"], "float(extra_price)")
        self.assertEqual(kw["user_id"], "billing_uid")
        self.assertEqual(ast.unparse(debit.args[2]), "-extra_price")
        self.assertGreater(events[0].lineno, debit.lineno)

    def test_pack_mode(self):
        self._assert_priced("pack_mode")

    def test_config_mode(self):
        self._assert_priced("config_mode")

    def test_paid_checkout(self):
        fn = _func("services/payments/checkout_intent.py", "_apply_addons")
        (debit,) = _calls(fn, "update_balance")
        (event,) = _calls(fn, "record_subscription_event")
        kw = {k.arg: ast.unparse(k.value) for k in event.keywords}
        self.assertEqual(kw["event_type"], "'addons'")
        self.assertEqual(ast.unparse(debit.args[2]), "-int(data['cost'])")
        self.assertEqual(kw["price_rub"], "float(data['cost'])")
        self.assertGreater(event.lineno, debit.lineno)


if __name__ == "__main__":
    unittest.main()
