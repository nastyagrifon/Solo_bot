"""Преемник отключённого тарифа: на что продлевать ключи, чей тариф выключили."""

from database.tariffs import get_tariff_by_id


MAX_SUCCESSOR_DEPTH = 10

DEACTIVATE_NEEDS_CHOICE = "Чтобы отключить тариф, выберите преемника (активный тариф) или «нет преемника»."


async def resolve_renewal_tariff(session, tariff):
    """Тариф для продления: сам тариф, если активен, иначе первый активный по цепочке преемников.

    None — цепочка кончилась «нет преемника», тарифом без выбора или глубже MAX_SUCCESSOR_DEPTH
    (цикл упирается в тот же предел).
    """
    current = tariff
    for _ in range(MAX_SUCCESSOR_DEPTH + 1):
        if not current:
            return None
        if current.get("is_active") is not False:
            return current
        next_id = current.get("superseded_by")
        if current.get("no_successor") or not next_id:
            return None
        current = await get_tariff_by_id(session, int(next_id))
    return None


async def successor_choice_error(session, tariff_id, *, is_active, superseded_by, no_successor) -> str | None:
    """Текст отказа, если состояние тарифа нарушает правило преемника; None — всё допустимо."""
    if superseded_by is not None and no_successor:
        return "Нельзя одновременно указать преемника и «нет преемника»."
    if superseded_by is not None:
        if tariff_id is not None and int(superseded_by) == int(tariff_id):
            return "Тариф не может быть преемником сам себе."
        successor = await get_tariff_by_id(session, int(superseded_by))
        # Преемник только активный: так цепочка от отключённого тарифа всегда кончается на нём, цикла не бывает.
        if not successor or successor.get("is_active") is False:
            return "Преемником может быть только активный тариф."
    if is_active is False and superseded_by is None and not no_successor:
        return DEACTIVATE_NEEDS_CHOICE
    return None


SUCCESSOR_FIELDS = ("is_active", "superseded_by", "no_successor")


async def successor_error_for_update(session, tariff, changes: dict) -> str | None:
    """Проверка правки тарифа из API: выбор преемника спрашивается, только если правка трогает эти поля."""
    if not set(SUCCESSOR_FIELDS) & changes.keys():
        return None
    state = {field: changes.get(field, getattr(tariff, field)) for field in SUCCESSOR_FIELDS}
    return await successor_choice_error(session, tariff.id, **state)


def _field(key, name):
    return key.get(name) if hasattr(key, "get") else getattr(key, name, None)


def _clamp_option(value, raw_options) -> int | None:
    """Ближайший вариант конфигуратора не меньше value; выше наибольшего — наибольший; 0 (безлимит) — если разрешён."""
    from services.tariffs.pricing import _parse_int_options

    options = sorted(set(_parse_int_options(raw_options)))
    if value is None or not options:
        return None
    value = int(value)
    positive = [o for o in options if o > 0]
    if value == 0:
        return 0 if 0 in options else (positive[-1] if positive else None)
    not_less = [o for o in positive if o >= value]
    return not_less[0] if not_less else (positive[-1] if positive else None)


async def successor_selection(session, key, successor) -> tuple[int | None, int | None]:
    """Опции ключа на преемнике: (устройства, трафик ГБ) или (None, None) — базовая конфигурация.

    Берутся только если `successor` — преемник отключённого тарифа ключа и он конфигурируемый.
    Устройства — эффективные у ключа: current, иначе selected, иначе device_limit старого тарифа;
    трафик так же. Значение прижимается к вариантам преемника (`_clamp_option`): клиент не теряет
    устройств, пока их хватает в вариантах, а сверх наибольшего варианта получает наибольший.
    """
    if not successor or not successor.get("configurable"):
        return None, None
    old_id = _field(key, "tariff_id")
    if not old_id or int(old_id) == int(successor["id"]):
        return None, None
    old = await get_tariff_by_id(session, int(old_id))
    if not old or old.get("is_active") is not False:
        return None, None
    resolved = await resolve_renewal_tariff(session, old)
    if not resolved or int(resolved["id"]) != int(successor["id"]):
        return None, None

    def effective(current, selected, base):
        for value in (_field(key, current), _field(key, selected), old.get(base)):
            if value is not None:
                return int(value)
        return None

    devices = effective("current_device_limit", "selected_device_limit", "device_limit")
    traffic = effective("current_traffic_limit", "selected_traffic_limit", "traffic_limit")
    if traffic is not None and traffic >= 1 << 30:
        traffic //= 1 << 30  # в тарифе лимит бывает в байтах, в ключе и вариантах — в ГБ
    return _clamp_option(devices, successor.get("device_options")), _clamp_option(
        traffic, successor.get("traffic_options_gb")
    )
