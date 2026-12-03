"""Фото профиля Telegram для кнопки аккаунта в шапке кабинета.

‼️ Прямая ссылка на файл Telegram содержит токен бота, поэтому клиенту её не
отдаём: бот скачивает фото сам, а сайт получает только байты картинки по
нашему пути `/api/auth/me/avatar`.
"""

import asyncio
import io
import time

MAX_AVATAR_BYTES = 1024 * 1024
HIT_TTL = 6 * 3600
MISS_TTL = 600
# shortcut: кэш в памяти процесса без вытеснения по LRU, при переполнении чистится целиком; хватит до десятков тысяч активных клиентов.
_CACHE_LIMIT = 5000
_cache: dict[int, tuple[float, bytes | None]] = {}


async def _fetch(bot, tg_id: int) -> bytes | None:
    photos = await bot.get_user_profile_photos(tg_id, limit=1)
    if not photos or not photos.photos or not photos.photos[0]:
        return None
    # Размеры идут от меньшего к большему; для кружка в шапке хватает 160 px.
    size = photos.photos[0][0]
    tg_file = await bot.get_file(size.file_id)
    if tg_file.file_size and int(tg_file.file_size) > MAX_AVATAR_BYTES:
        return None
    buffer = io.BytesIO()
    await bot.download_file(tg_file.file_path, destination=buffer, timeout=15)
    data = buffer.getvalue()
    return data if 0 < len(data) <= MAX_AVATAR_BYTES else None


async def tg_avatar_bytes(bot, tg_id: int | None) -> bytes | None:
    """JPEG фото профиля клиента или None, если фото нет или Telegram не ответил."""
    if not tg_id:
        return None
    now = time.monotonic()
    cached = _cache.get(tg_id)
    if cached and cached[0] > now:
        return cached[1]
    try:
        async with asyncio.timeout(20):
            data = await _fetch(bot, tg_id)
        ttl = HIT_TTL if data else MISS_TTL
    except Exception:
        # Фото скрыто настройками приватности, бот заблокирован или сеть: кнопка
        # останется с силуэтом, а повторим не раньше чем через MISS_TTL.
        data, ttl = None, MISS_TTL
    if len(_cache) >= _CACHE_LIMIT:
        _cache.clear()
    _cache[tg_id] = (now + ttl, data)
    return data
