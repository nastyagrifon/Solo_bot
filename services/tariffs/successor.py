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
