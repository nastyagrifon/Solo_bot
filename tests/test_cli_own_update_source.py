"""CLI установщика обновляет себя, ядро и проект только из нашего форка и не стирает чужое для ref.

Раньше ``auto_update_cli``/``_sync_rpc_files`` тянули код из апстрима, а ``clean_project_dir_safe``
удалял всё, кроме короткого списка исключений: запуск CLI затирал форк чужим кодом и уносил
неотслеживаемые файлы. Проверяем: адреса обновления — наш форк; при отказе сети ничего не
пишется и не удаляется; очистка трогает только файлы, которые отслеживает git в текущем ref,
и сохраняет modules/img/static; без git не удаляет ничего.
Сеть не нужна: http_get и urlopen подменены. Ядро подменено заглушками (tests/stub_core.py).
Запуск из корня проекта: ``python3 -m unittest tests.test_cli_own_update_source -v``
"""

import os
import subprocess
import tempfile
import unittest
from unittest import mock
from urllib.error import URLError

from tests import stub_core as sc

FORK = "nastyagrifon/Solo_bot"
cli = None


def setUpModule():
    global cli
    sc.install()
    with mock.patch.dict(os.environ, {"_SOLOBOT_REEXEC": "1"}):
        cli = sc.load("cli_launcher_under_test", "cli_launcher.py")


def tearDownModule():
    sc.uninstall()


def _write(root, rel, text="x"):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)


class SandboxedCli(unittest.TestCase):
    """CLI смотрит на временный каталог: и как проект, и как место своего файла."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        _write(self.tmp, "cli_launcher.py", "OUR CLI")
        _write(self.tmp, "core/__init__.py", "OUR CORE INIT")
        _write(self.tmp, "core/rpc.py", "OUR RPC")
        patches = [
            mock.patch.object(cli, "__file__", os.path.join(self.tmp, "cli_launcher.py")),
            mock.patch.object(cli, "PROJECT_DIR", self.tmp),
            mock.patch.object(cli.os, "execv", side_effect=AssertionError("перезапуск не ожидался")),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(subprocess.run, ["rm", "-rf", self.tmp])

    def snapshot(self):
        out = {}
        for root, _, files in os.walk(self.tmp):
            for name in files:
                path = os.path.join(root, name)
                with open(path, "rb") as fh:
                    out[os.path.relpath(path, self.tmp)] = fh.read()
        return out


class UpdateSourceIsFork(SandboxedCli):
    def test_constants_point_to_fork(self):
        self.assertEqual(cli.UPDATE_REPO, FORK)
        self.assertEqual(cli.GITHUB_REPO, f"https://github.com/{FORK}")
        self.assertTrue(cli.UPDATE_RAW_URL.startswith(f"https://raw.githubusercontent.com/{FORK}/"))

    def test_auto_update_cli_asks_fork(self):
        urls = []

        def fake_get(url, **kw):
            urls.append(url)
            return mock.Mock(status_code=404)

        with mock.patch.object(cli, "http_get", side_effect=fake_get):
            cli.auto_update_cli()
        self.assertEqual(urls, [f"https://raw.githubusercontent.com/{FORK}/dev/cli_launcher.py"])

    def test_sync_rpc_files_asks_fork(self):
        urls = []

        def fake_urlopen(req, **kw):
            urls.append(req.full_url)
            raise URLError("offline")

        with mock.patch.object(cli, "urlopen", side_effect=fake_urlopen):
            cli._sync_rpc_files()
        self.assertTrue(urls)
        for url in urls:
            self.assertTrue(url.startswith(f"https://raw.githubusercontent.com/{FORK}/dev/core/"), url)

    def test_remote_commit_asks_fork(self):
        urls = []

        def fake_get(url, **kw):
            urls.append(url)
            raise URLError("offline")

        with mock.patch.object(cli, "http_get", side_effect=fake_get):
            cli.get_remote_commit("dev")
        self.assertEqual(urls, [f"https://api.github.com/repos/{FORK}/commits/dev"])

    def test_repo_is_a_parameter(self):
        # Параметр окружения меняет источник целиком: CLI берёт адреса только из UPDATE_REPO.
        with mock.patch.object(cli, "UPDATE_RAW_URL", "https://raw.githubusercontent.com/me/fork/main"):
            urls = []
            with mock.patch.object(cli, "http_get", side_effect=lambda u, **k: urls.append(u) or mock.Mock(status_code=404)):
                cli.auto_update_cli()
        self.assertEqual(urls, ["https://raw.githubusercontent.com/me/fork/main/cli_launcher.py"])


class OfflineTouchesNothing(SandboxedCli):
    def test_auto_update_cli_offline(self):
        before = self.snapshot()
        with mock.patch.object(cli, "http_get", side_effect=URLError("offline")), \
                mock.patch.object(cli, "urlopen", side_effect=URLError("offline")):
            cli.auto_update_cli()
        self.assertEqual(self.snapshot(), before)

    def test_sync_rpc_files_offline(self):
        before = self.snapshot()
        with mock.patch.object(cli, "urlopen", side_effect=URLError("offline")):
            self.assertFalse(cli._sync_rpc_files())
        self.assertEqual(self.snapshot(), before)

    def test_failed_clone_does_not_clean(self):
        # Обновление тега: клон не удался — до очистки и rsync дело не доходит.
        before = self.snapshot()
        with mock.patch.object(cli, "settings_gate", return_value=True), \
                mock.patch.object(cli, "run_with_status", side_effect=subprocess.CalledProcessError(128, "git")), \
                mock.patch.object(cli, "clean_project_dir_safe") as clean, \
                mock.patch.object(cli.subprocess, "run") as run, \
                self.assertRaises(subprocess.CalledProcessError):
            cli._do_update_to_tag("v1", False, False, False)
        clean.assert_not_called()
        self.assertFalse([c for c in run.call_args_list if self.tmp in " ".join(map(str, c.args[0]))])
        self.assertEqual(self.snapshot(), before)


class CleanTouchesOnlyOurRef(SandboxedCli):
    def setUp(self):
        super().setUp()
        tracked = [
            "bot.py", "handlers/admin.py", "handlers/buttons.py", "img/logo.png",
            "modules/shop/mod.py", "static/web_uploads/a.png", "core/redis_cache.py",
        ]
        for rel in tracked:
            _write(self.tmp, rel)
        git = ["git", "-C", self.tmp, "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "add", *tracked], check=True)
        subprocess.run([*git, "commit", "-qm", "ref"], check=True)
        # Неотслеживаемое: наши данные, логи, свой инструмент, модуль и картинки вне git.
        for rel in ("data/bot.db", "logs/bot.log", "tools/ourtool.py", "modules/local/mod.py", "img/ours.png"):
            _write(self.tmp, rel)

    def test_removes_only_tracked_and_keeps_our_dirs(self):
        cli.clean_project_dir_safe()
        left = set(self.snapshot())
        for gone in ("bot.py", "handlers/admin.py"):
            self.assertNotIn(gone, left)
        for kept in (
            "data/bot.db", "logs/bot.log", "tools/ourtool.py", "cli_launcher.py", "core/rpc.py",
            "modules/shop/mod.py", "modules/local/mod.py", "img/logo.png", "img/ours.png",
            "static/web_uploads/a.png", "handlers/buttons.py", "core/redis_cache.py",
        ):
            self.assertIn(kept, left)
        self.assertTrue(os.path.isdir(os.path.join(self.tmp, ".git")))

    def test_without_git_deletes_nothing(self):
        subprocess.run(["rm", "-rf", os.path.join(self.tmp, ".git")], check=True)
        before = self.snapshot()
        cli.clean_project_dir_safe()
        self.assertEqual(self.snapshot(), before)

    def test_rsync_excludes_keep_our_dirs(self):
        excludes = cli._build_update_rsync_excludes(False, False, False)
        for path in ("modules", "img", "static/web_uploads", "static/web_packs", "core/redis_cache.py"):
            self.assertIn(f"--exclude={path}", excludes)


if __name__ == "__main__":
    unittest.main()
