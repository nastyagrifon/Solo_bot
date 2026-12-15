"""«Удалить клиентов» в «Забанившие» не врёт «никто не блокировал».

Кнопка удаляет только заблокировавших бота без ключей. Когда у всех
заблокировавших есть ключи, выборка пустая — и раньше бот отвечал
«Никто не блокировал бота», хотя список заблокировавших не пуст.
Запуск из корня проекта: ``venv/bin/python -m unittest tests.test_bans_delete_blocked_message -v``
"""

import types
import unittest

from tests.test_ban_import_export import E, _load_handler, run


class Result:
    def __init__(self, rows=(), scalar=None):
        self.rows, self._scalar = list(rows), scalar

    def all(self):
        return self.rows

    def scalar(self):
        return self._scalar


class Session:
    def __init__(self, deletable, total):
        self.results = [Result(rows=[(i,) for i in deletable]), Result(scalar=total)]

    async def execute(self, stmt):
        return self.results.pop(0)


class Msg:
    def __init__(self):
        self.sent = []

    async def answer(self, text, **k):
        self.sent.append(text)


class DeleteBlockedMessage(unittest.TestCase):
    def setUp(self):
        self.mod = _load_handler([])
        col = types.SimpleNamespace(user_id=E("col", "user_id"))
        self.mod.BlockedUser = self.mod.Key = col

    def press(self, deletable, total):
        cb = types.SimpleNamespace(message=Msg())
        run(self.mod.handle_bans_delete_banned(cb, Session(deletable, total)))
        return cb.message.sent[-1]

    def test_all_blocked_have_keys(self):
        text = self.press([], 9)
        self.assertNotIn("Никто не блокировал", text)
        self.assertIn("9", text)
        self.assertIn("ключи", text)

    def test_nobody_blocked(self):
        self.assertIn("Никто не блокировал", self.press([], 0))


if __name__ == "__main__":
    unittest.main()
