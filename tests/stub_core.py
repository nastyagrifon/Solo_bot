"""Заглушки ядра для тестов без venv: пакеты ядра и библиотеки подменяются MagicMock-модулями.

Реальные файлы грузятся ``load()`` по пути; всё остальное из STUB_ROOTS отдаёт MagicMock на любое имя.
``install()`` в setUpModule, ``uninstall()`` в tearDownModule — sys.modules возвращается как было.
"""

import importlib
import importlib.abc
import importlib.util
import pathlib
import sys
import types

from unittest.mock import MagicMock

ROOT = pathlib.Path(__file__).resolve().parent.parent
STUB_ROOTS = {
    "aiogram", "sqlalchemy", "fastapi", "pydantic", "pytz", "core", "database", "handlers", "hooks", "logger",
    "middlewares", "services", "settings", "api", "filters", "panels", "utils", "bot", "config", "qrcode",
}
CALLS: list[tuple] = []
_SAVED: dict = {}


class _AutoModule(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        value = MagicMock(name=f"{self.__name__}.{name}")
        setattr(self, name, value)
        return value


class _Finder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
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


_FINDER = _Finder()


class Router:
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
        self.rolled_back = False

    async def execute(self, *a, **k):
        return FakeResult(self.results.pop(0) if self.results else None)

    async def flush(self):
        return None

    async def rollback(self):
        self.rolled_back = True


def rec(name, result=None):
    """Асинхронная заглушка, пишет вызов в CALLS; result может быть функцией от аргументов."""

    async def fn(*a, **k):
        CALLS.append((name, a, k))
        if isinstance(result, BaseException):
            raise result
        return result(*a, **k) if callable(result) else result

    return fn


def called(name):
    return [c for c in CALLS if c[0] == name]


def install():
    _SAVED.update(sys.modules)
    for name in list(sys.modules):
        if name.split(".")[0] in STUB_ROOTS:
            del sys.modules[name]
    sys.meta_path.insert(0, _FINDER)


def uninstall():
    sys.meta_path.remove(_FINDER)
    sys.modules.clear()
    sys.modules.update(_SAVED)


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def stub(name, **attrs):
    module = importlib.import_module(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module
