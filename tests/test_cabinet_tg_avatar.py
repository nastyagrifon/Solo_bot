"""Фото профиля Telegram в шапке кабинета идёт нашим путём, без токена бота.

Ссылка на файл Telegram (`/file/bot<токен>/...`) содержит токен бота. Сайт
должен получать только байты картинки с `/api/auth/me/avatar`, а `/me` —
отдавать этот путь, а не ссылку Telegram.
"""

import ast
import asyncio
import io
import unittest

from pathlib import Path
from types import SimpleNamespace

from utils import tg_avatar

JPEG = b"\xff\xd8\xff\xe0fake-jpeg"


class FakeBot:
    def __init__(self, photos=True, fail=False, size=None):
        self.photos, self.fail, self.size, self.calls = photos, fail, size, 0

    async def get_user_profile_photos(self, tg_id, limit=1):
        self.calls += 1
        if self.fail:
            raise RuntimeError("telegram down")
        small = SimpleNamespace(file_id="small")
        big = SimpleNamespace(file_id="big")
        return SimpleNamespace(photos=[[small, big]] if self.photos else [])

    async def get_file(self, file_id):
        self.file_id = file_id
        return SimpleNamespace(file_path=f"photos/{file_id}.jpg", file_size=self.size)

    async def download_file(self, file_path, destination: io.BytesIO, timeout=30):
        destination.write(JPEG)


def run(coro):
    return asyncio.run(coro)


class TgAvatar(unittest.TestCase):
    def setUp(self):
        tg_avatar._cache.clear()

    def test_otdayot_bajty_malenkogo_foto(self):
        bot = FakeBot()
        self.assertEqual(run(tg_avatar.tg_avatar_bytes(bot, 42)), JPEG)
        self.assertEqual(bot.file_id, "small")

    def test_bez_tg_id_ne_hodit_v_telegram(self):
        bot = FakeBot()
        self.assertIsNone(run(tg_avatar.tg_avatar_bytes(bot, None)))
        self.assertEqual(bot.calls, 0)

    def test_net_foto_i_oshibka_dayut_none(self):
        self.assertIsNone(run(tg_avatar.tg_avatar_bytes(FakeBot(photos=False), 1)))
        self.assertIsNone(run(tg_avatar.tg_avatar_bytes(FakeBot(fail=True), 2)))

    def test_slishkom_bolshoe_foto_ne_kachaem(self):
        self.assertIsNone(run(tg_avatar.tg_avatar_bytes(FakeBot(size=tg_avatar.MAX_AVATAR_BYTES + 1), 3)))

    def test_kesh_ne_dyorgaet_telegram_povtorno(self):
        bot = FakeBot()
        run(tg_avatar.tg_avatar_bytes(bot, 7))
        run(tg_avatar.tg_avatar_bytes(bot, 7))
        self.assertEqual(bot.calls, 1)
        failing = FakeBot(fail=True)
        run(tg_avatar.tg_avatar_bytes(failing, 8))
        run(tg_avatar.tg_avatar_bytes(failing, 8))
        self.assertEqual(failing.calls, 1)


class SessionRoute(unittest.TestCase):
    SRC = Path("api/v2/routes/auth/session.py").read_text(encoding="utf-8")
    TREE = ast.parse(SRC)

    def _func(self, name):
        return next(n for n in ast.walk(self.TREE) if isinstance(n, ast.AsyncFunctionDef) and n.name == name)

    def test_me_ukazyvaet_na_nash_put(self):
        self.assertIn('ACCOUNT_AVATAR_PATH = "/api/auth/me/avatar"', self.SRC)
        names = {n.id for n in ast.walk(self._func("me")) if isinstance(n, ast.Name)}
        self.assertIn("ACCOUNT_AVATAR_PATH", names)

    def test_ruchka_trebuet_vhoda_i_otdayot_bajty(self):
        func = self._func("my_avatar")
        deps = ast.unparse(func.args)
        self.assertIn("verify_identity_token", deps)
        body = ast.unparse(func)
        self.assertIn("Response(content=data", body)
        self.assertNotIn("RedirectResponse", body)
        self.assertNotIn("file_path", body)

    def test_ssylki_telegram_net_v_kode_otveta(self):
        for src in (self.SRC, Path("utils/tg_avatar.py").read_text(encoding="utf-8")):
            self.assertNotIn("api.telegram.org", src)
            self.assertNotIn("/file/bot", src)

    def test_net_odnoimyonnyh_funkcij(self):
        # 11.10.2026 одноимённая `_tg_profile` перекрыла соседнюю и дала 500 на /me.
        names = [n.name for n in self.TREE.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        self.assertEqual(len(names), len(set(names)))


if __name__ == "__main__":
    unittest.main()
