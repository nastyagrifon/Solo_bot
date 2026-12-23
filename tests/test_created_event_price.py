"""Событие покупки ``created`` пишется с ценой.

Раньше ``key_cluster_mode`` и ``create_vpn_key_headless`` звали
``create_key_on_cluster`` без цены: ``store_key`` писал событие ``created`` с
``price_rub=null``, а цену в ключ дописывал UPDATE уже после события, и
списание не попадало в ленту. Режим стран клал ``Key`` мимо ``store_key`` и
события ``created`` не писал вовсе.

Тест читает только исходник, база и aiogram не нужны.
Запуск из корня проекта: ``venv/bin/python -m unittest tests.test_created_event_price -v``
"""

import ast
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _func(path, name):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    return next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == name)


def _calls(node, name):
    return [c for c in ast.walk(node) if isinstance(c, ast.Call) and ast.unparse(c.func) == name]


def _kw(call):
    return {k.arg for k in call.keywords}


class CreatedEventPrice(unittest.TestCase):
    def _assert_cluster_call_priced(self, path, fn_name):
        calls = _calls(_func(path, fn_name), "create_key_on_cluster")
        self.assertTrue(calls)
        for c in calls:
            self.assertLessEqual({"selected_price_rub", "selected_device_limit", "selected_traffic_limit_gb"}, _kw(c))

    def test_cluster_handler_passes_price(self):
        self._assert_cluster_call_priced("handlers/keys/key_mode/key_cluster_mode.py", "key_cluster_mode")

    def test_headless_passes_price(self):
        self._assert_cluster_call_priced("services/keys.py", "create_vpn_key_headless")

    def test_country_mode_records_created_with_price(self):
        fn = _func("handlers/keys/key_mode/key_country_mode/finalize.py", "finalize_key_creation")
        events = [c for c in _calls(fn, "record_subscription_event")
                  if any(k.arg == "event_type" and ast.unparse(k.value) == "'created'" for k in c.keywords)]
        self.assertEqual(len(events), 1)
        self.assertIn("price_rub", _kw(events[0]))
        add_line = min(c.lineno for c in _calls(fn, "session.add"))
        self.assertGreater(events[0].lineno, add_line)


if __name__ == "__main__":
    unittest.main()
