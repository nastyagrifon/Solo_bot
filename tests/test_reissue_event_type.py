"""Перевыпуск подписки не пишет событие ``created``.

``update_subscription`` (перевыпуск) зовёт ``store_key``; при новой строке
ключа тот писал ``event_type="created"`` с ценой ключа, и лента считала
каждый перевыпуск ложным списанием (21-22.10.2026 — 7 клиентов, 1702 ₽).
Теперь тип события задаёт вызывающий: покупка — ``created``, перевыпуск — ``reissued``.

Тест читает только исходник, база не нужна.
Запуск из корня проекта: ``python3 -m unittest tests.test_reissue_event_type -v``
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


def _kwarg(call, arg):
    return next((ast.unparse(k.value) for k in call.keywords if k.arg == arg), None)


class ReissueEventType(unittest.TestCase):
    def test_store_key_records_given_event_type(self):
        fn = _func("database/keys.py", "store_key")
        events = _calls(fn, "record_subscription_event")
        self.assertEqual(len(events), 1)
        self.assertEqual(_kwarg(events[0], "event_type"), "event_type")
        defaults = dict(zip([a.arg for a in fn.args.args][-len(fn.args.defaults):], fn.args.defaults))
        self.assertEqual(ast.literal_eval(defaults["event_type"]), "created")

    def test_reissue_passes_reissued(self):
        calls = _calls(_func("services/operations/update.py", "update_subscription"), "store_key")
        self.assertTrue(calls)
        for c in calls:
            self.assertEqual(_kwarg(c, "event_type"), "'reissued'")

    def test_purchase_stays_created(self):
        for c in _calls(_func("services/operations/creation.py", "create_key_on_cluster"), "store_key"):
            self.assertIn(_kwarg(c, "event_type"), (None, "'created'"))


if __name__ == "__main__":
    unittest.main()
