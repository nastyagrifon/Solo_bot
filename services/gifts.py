from __future__ import annotations

import uuid

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from database import (
    add_referral,
    get_balance,
    get_referral_by_referred_id,
    store_gift_link,
    update_balance,
    update_trial,
)
from database.access.resolution import TelegramId, UserId, resolve_user_optional
from database.gifts import (
    count_gift_usages,
    get_gift_locked,
    get_gift_usage,
    mark_gift_fully_redeemed,
    record_gift_usage,
)
from database.models import Gift, GiftUsage, Identity, User
from database.tariffs import get_tariff_by_id
from database.web_notifications import notify_web
from logger import logger
from services.formatting import format_days, format_months, get_gift_link, get_plural_form, get_site_gift_link

from .errors import InsufficientFundsError, NotFoundError, ValidationError


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


GIFT_CREATED = "created"
GIFT_EXTENDED = "extended"
GIFT_REPLACED = "replaced"
GIFT_NEEDS_CHOICE = "needs_choice"
CHOICE_REPLACE = "replace"
CHOICE_EXTEND = "extend"
_DAY_MS = 86_400_000


@dataclass
class GiftRedeemResult:
    message: str
    gift_id: str
    tariff_id: int
    duration_days: int
    state: str = GIFT_CREATED
    client_id: str | None = None
    # При needs_choice: что даст каждый вариант — остаток, цена подарка, излишек, дни продления.
    options: dict | None = None


@dataclass
class GiftCreateResult:
    gift_id: str
    gift_link: str
    site_gift_link: str
    tariff_name: str
    duration_days: int
    duration_text: str
    expiry_time: datetime
    price_charged: int


def normalize_gift_code(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    if "/gift/" in s:
        from_url = s.split("/gift/")[-1]
        s = from_url.split("?")[0].split("#")[0].strip()
    if s.startswith("gift_"):
        s = s[5:].strip()
    for prefix in ("start=gift_", "start="):
        idx = s.find(prefix)
        if idx >= 0:
            token = s[idx + len(prefix) :]
            return token.split("&")[0].split("?")[0].split("#")[0].strip()
    return s.split("?")[0].split("#")[0].strip()


def _format_duration(days: int) -> str:
    return format_months(days // 30) if days % 30 == 0 else format_days(days)


def _format_devices_limit(value: int | None) -> str | None:
    if value is None:
        return None
    value_int = int(value)
    if value_int <= 0:
        return "безлимит устройств"
    return f"{value_int} {get_plural_form(value_int, 'устройство', 'устройства', 'устройств')}"


def _format_traffic_limit(value: int | None) -> str | None:
    if value is None:
        return None
    value_int = int(value)
    if value_int <= 0:
        return "безлимит трафика"
    return f"{value_int} ГБ"


async def _resolve_user_label(
    session: AsyncSession,
    user_id: int | None,
    tg_id: int | None = None,
    *,
    detailed: bool = False,
) -> str | None:
    user: User | None = None
    if user_id is not None:
        result = await session.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
    if user_id is None and tg_id is not None:
        user = await resolve_user_optional(session, TelegramId(tg_id))

    if user is None:
        if tg_id is not None:
            return f"TG <code>{tg_id}</code>" if detailed else str(tg_id)
        if user_id is not None:
            return f"Web #{user_id}" if detailed else f"#{user_id}"
        return None

    identity: Identity | None = None
    if user.identity_id:
        identity_result = await session.execute(select(Identity).where(Identity.id == user.identity_id))
        identity = identity_result.scalar_one_or_none()

    parts: list[str] = []
    if user.tg_id is not None:
        if user.username:
            parts.append(f"@{user.username}")
        parts.append(f"TG <code>{user.tg_id}</code>" if detailed else str(user.tg_id))
    elif identity and identity.email:
        parts.append(identity.email if not detailed else f"<code>{identity.email}</code>")
    elif identity and identity.tg_id is not None:
        parts.append(f"TG <code>{identity.tg_id}</code>" if detailed else str(identity.tg_id))
    else:
        parts.append(f"Web #{user.id}" if detailed else f"#{user.id}")

    if detailed and user.id:
        parts.append(f"id <code>{user.id}</code>")

    return " • ".join(parts)


async def format_gift_recipient_display(
    session: AsyncSession,
    gift: Gift,
    usages: Sequence[GiftUsage] | None = None,
    *,
    detailed: bool = False,
) -> str:
    if gift.recipient_tg_id or gift.recipient_user_id:
        label = await _resolve_user_label(
            session,
            gift.recipient_user_id,
            gift.recipient_tg_id,
            detailed=detailed,
        )
        if label:
            return label

    if usages:
        usage = usages[0]
        label = await _resolve_user_label(
            session,
            usage.user_id,
            usage.tg_id,
            detailed=detailed,
        )
        if label:
            return label

    if gift.is_used:
        return "Активирован (получатель не указан)" if detailed else "Активирован"

    return "Не активирован"


async def format_gift_limits_display(
    session: AsyncSession,
    gift: Gift | None = None,
    tariff: dict[str, Any] | None = None,
    *,
    tariff_id: int | None = None,
    selected_device_limit: int | None = None,
    selected_traffic_gb: int | None = None,
) -> str:
    if gift is not None:
        if tariff_id is None:
            tariff_id = gift.tariff_id
        if selected_device_limit is None:
            selected_device_limit = gift.selected_device_limit
        if selected_traffic_gb is None:
            selected_traffic_gb = gift.selected_traffic_gb

    if tariff is None and tariff_id:
        tariff = await get_tariff_by_id(session, int(tariff_id))

    device_value = selected_device_limit
    traffic_value = selected_traffic_gb

    if tariff:
        if device_value is None and tariff.get("device_limit") is not None:
            device_value = int(tariff["device_limit"])
        if traffic_value is None and tariff.get("traffic_limit") is not None:
            traffic_value = int(tariff["traffic_limit"])

    parts: list[str] = []
    devices_label = _format_devices_limit(device_value)
    traffic_label = _format_traffic_limit(traffic_value)
    if devices_label:
        parts.append(f"📱 {devices_label}")
    if traffic_label:
        parts.append(f"📡 {traffic_label}")

    return " • ".join(parts) if parts else "—"


async def mark_gift_redeemed_if_complete(
    session: AsyncSession,
    gift: Gift,
    recipient_user_id: int,
    recipient_tg_id: int | None,
) -> None:
    if gift.is_unlimited:
        return

    usage_count = await count_gift_usages(session, gift.gift_id)
    max_usages = gift.max_usages
    should_mark = (max_usages is not None and usage_count >= max_usages) or (max_usages is None and usage_count >= 1)
    if should_mark:
        await mark_gift_fully_redeemed(session, gift.gift_id, recipient_user_id, recipient_tg_id)


async def _gift_plan(session: AsyncSession, user_id: int, tariff: dict, gift, now_ms: int) -> dict | None:
    """Куда ложится подарок: None — ключей нет, иначе ключ и варианты для него.

    Живых ключей нет, но есть истёкший незамороженный (ещё не удалён ядром) — подарок оживляет
    последний истёкший, а не создаёт второй ключ: у клиента остаётся прежняя ссылка подписки.

    Та же конфигурация — правило продления `_is_same_config` (services/keys.py): та же группа и
    подгруппа тарифа и те же итоговые лимиты устройств и трафика; срок тарифа не сравнивается.
    """
    from database import get_key_details, get_keys
    from services.keys import (
        _is_same_config,
        compute_remaining_credit,
        current_config_price_rub,
        normalize_expiry_ms,
        recalc_to_pay,
    )
    from services.tariffs import calculate_config_price

    gift_dev = getattr(gift, "selected_device_limit", None)
    gift_trf = getattr(gift, "selected_traffic_gb", None)
    keys = await get_keys(session, UserId(user_id))
    unfrozen = sorted(
        (k for k in keys if not k.is_frozen), key=lambda k: normalize_expiry_ms(k.expiry_time), reverse=True
    )
    live = [k for k in unfrozen if normalize_expiry_ms(k.expiry_time) > now_ms]
    # Несколько живых ключей: подарок ложится на ключ той же конфигурации, иначе на самый долгий.
    # Живых нет — на последний истёкший; выбора не предлагаем: остатка у него нет.
    revive = not live
    if revive:
        live = unfrozen[:1]
    plans = []
    for key in live:
        details = await get_key_details(session, key.email)
        if not details:
            continue
        same = await _is_same_config(
            session,
            current_tariff_id=details.get("tariff_id"),
            current_selected_device=details.get("selected_device_limit"),
            current_selected_traffic=details.get("selected_traffic_limit"),
            new_tariff_id=int(tariff["id"]),
            new_selected_device=gift_dev,
            new_selected_traffic=gift_trf,
        )
        plans.append({"key": details, "same": same})
    if not plans:
        return None
    plan = next((p for p in plans if p["same"]), plans[0])
    if plan["same"] or revive:
        return plan

    details = plan["key"]
    expiry_ms = normalize_expiry_ms(details.get("expiry_time"))
    # Ценность подарка — цена его тарифа в выбранной конфигурации, как при покупке подарка.
    gift_value = float(calculate_config_price(tariff, gift_dev, gift_trf))
    remaining = await compute_remaining_credit(
        session,
        now_ms=now_ms,
        current_expiry_ms=expiry_ms,
        current_tariff_id=details.get("tariff_id"),
        current_selected_device=details.get("selected_device_limit"),
        current_selected_traffic=details.get("selected_traffic_limit"),
        current_device_limit=details.get("current_device_limit"),
        current_traffic_limit=details.get("current_traffic_limit"),
    )
    _, surplus = recalc_to_pay(gift_value, remaining)
    current_tariff = await get_tariff_by_id(session, int(details["tariff_id"])) if details.get("tariff_id") else None
    current_price = 0.0
    if current_tariff and (current_tariff.get("group_code") or "").strip() != "trial":
        current_price = current_config_price_rub(
            current_tariff,
            details.get("selected_device_limit"),
            details.get("selected_traffic_limit"),
            details.get("current_device_limit"),
            details.get("current_traffic_limit"),
        )
    current_duration = int((current_tariff or {}).get("duration_days") or 0)
    # Продлить текущий: ценность подарка переводится в срок текущего тарифа по цене его секунды.
    extend_ms = int(gift_value * current_duration * _DAY_MS / current_price) if current_price > 0 else 0
    plan["options"] = {
        "client_id": details.get("client_id"),
        "remaining_rub": remaining,
        "gift_value_rub": round(gift_value, 2),
        "surplus_rub": surplus,
        "extend_ms": extend_ms,
        "extend_days": round(extend_ms / _DAY_MS, 2),
        "can_extend": extend_ms > 0,
    }
    return plan


async def _apply_gift_to_key(
    session: AsyncSession,
    user_id: int,
    details: dict,
    *,
    tariff_id: int,
    new_expiry_ms: int,
    selected_device_limit: int | None,
    selected_traffic_limit: int | None,
    carry_addons: bool,
) -> None:
    """Меняет срок и тариф живого ключа без списания: подарок оплачен отправителем при покупке."""
    from services.keys import execute_renewal, renewal_key_snapshot
    from services.tariffs.tariff_display import GB, get_effective_limits_for_key

    _, traffic_bytes = await get_effective_limits_for_key(
        session,
        tariff_id=int(tariff_id),
        selected_device_limit=selected_device_limit,
        selected_traffic_gb=selected_traffic_limit,
    )
    await execute_renewal(
        session=session,
        billing_user_id=UserId(user_id),
        client_id=details["client_id"],
        key_email=details["email"],
        key_server_id=details["server_id"],
        tariff_id=int(tariff_id),
        new_expiry_time=int(new_expiry_ms),
        total_gb=int(traffic_bytes / GB) if traffic_bytes else 0,
        cost=0,
        selected_device_limit=selected_device_limit,
        selected_traffic_limit=selected_traffic_limit,
        expected_key_snapshot=renewal_key_snapshot(details),
        carry_addons=carry_addons,
    )


async def redeem_gift(
    session: AsyncSession,
    gift_code: str,
    billing_user_ref: int,
    choice: str | None = None,
) -> GiftRedeemResult:
    """Активирует подарок — единая точка для бота и сайта.

    Нет живого ключа — оживляется последний истёкший незамороженный (той же конфигурации — продление
    от сегодня, другой — тариф подарка, без выбора), ключей нет совсем — новый ключ; живой ключ той же конфигурации — продлевается на срок подарка;
    другой конфигурации — без choice возвращает needs_choice, с choice: replace — тариф ключа
    меняется на подарочный (остаток текущей подписки вычитается из ценности подарка, на баланс
    ничего), extend — ценность подарка переводится в дни текущего тарифа. Баланс отправителя
    после покупки подарка не трогается.
    """
    code = normalize_gift_code(gift_code)
    if not code:
        raise ValidationError("Укажите ссылку или код подарка")

    gift_info = await get_gift_locked(session, code)
    if not gift_info:
        raise NotFoundError("Подарок не найден или срок ссылки истёк")

    wu = await resolve_user_optional(session, billing_user_ref)
    if wu is None:
        raise NotFoundError("Пользователь не найден")

    if gift_info.expiry_time and gift_info.expiry_time < datetime.utcnow():
        raise ValidationError("Срок действия подарка истёк")

    if gift_info.sender_user_id == wu.id:
        raise ValidationError("Нельзя активировать подарок, который вы создали сами")

    if await get_gift_usage(session, gift_info.gift_id, wu.id) is not None:
        raise ValidationError("Вы уже активировали этот подарок")

    if gift_info.recipient_user_id and not gift_info.is_unlimited:
        raise ValidationError("Этот подарок уже был активирован другим пользователем")

    if not gift_info.is_unlimited:
        usage_count = await count_gift_usages(session, gift_info.gift_id)
        if (
            gift_info.is_used
            or (gift_info.max_usages is not None and usage_count >= gift_info.max_usages)
            or (gift_info.max_usages is None and gift_info.recipient_user_id is not None)
        ):
            raise ValidationError("Этот подарок уже был использован")

    tariff = await get_tariff_by_id(session, int(gift_info.tariff_id)) if gift_info.tariff_id else None
    if not tariff:
        raise NotFoundError("Тариф, связанный с подарком, не найден")
    duration_days = int(tariff["duration_days"] or 0)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    plan = await _gift_plan(session, wu.id, tariff, gift_info, now_ms)
    options = (plan or {}).get("options")
    if options and not options["can_extend"]:
        choice = CHOICE_REPLACE  # текущий ключ пробный или бесплатный: продлевать нечем, остаток 0
    if options and choice not in (CHOICE_REPLACE, CHOICE_EXTEND):
        return GiftRedeemResult(
            message="У вас уже есть подписка другого тарифа: заменить тариф подарком или продлить текущую?",
            gift_id=gift_info.gift_id,
            tariff_id=int(tariff["id"]),
            duration_days=duration_days,
            state=GIFT_NEEDS_CHOICE,
            client_id=options["client_id"],
            options=options,
        )

    existing_referral = await get_referral_by_referred_id(session, UserId(wu.id))
    if not existing_referral and gift_info.sender_user_id:
        created_at = getattr(wu, "created_at", None)
        if created_at is not None:
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            is_fresh_user = (datetime.now(timezone.utc) - created_at) <= timedelta(minutes=5)
        else:
            is_fresh_user = False
        trial_value = int(getattr(wu, "trial", 0) or 0)
        if is_fresh_user and trial_value == 0:
            from hooks.hooks import run_hooks

            sender = await resolve_user_optional(session, UserId(gift_info.sender_user_id))
            results = await run_hooks(
                "referral_register",
                referrer=sender.tg_id if sender is not None else None,
                referred=wu.tg_id,
                referrer_user_id=UserId(gift_info.sender_user_id),
                referred_user_id=UserId(wu.id),
                context="gift_web",
                session=session,
            )
            if not (results and "HANDLED" in results):
                await add_referral(session, UserId(wu.id), UserId(gift_info.sender_user_id))

    await update_trial(session, UserId(wu.id), 1)

    from services.keys import create_vpn_key_headless, normalize_expiry_ms

    selected_device_limit = getattr(gift_info, "selected_device_limit", None)
    selected_traffic_gb = getattr(gift_info, "selected_traffic_gb", None)
    selected_price_rub = getattr(gift_info, "selected_price_rub", None)
    gift_dev = int(selected_device_limit) if selected_device_limit is not None else None
    gift_trf = int(selected_traffic_gb) if selected_traffic_gb is not None else None

    state, client_id = GIFT_CREATED, None
    if plan is None:
        await create_vpn_key_headless(
            session=session,
            tg_id=UserId(wu.id),
            expiry_time=datetime.now(timezone.utc) + timedelta(days=duration_days),
            plan=int(tariff["id"]),
            selected_device_limit=gift_dev,
            selected_traffic_gb=gift_trf,
            selected_price_rub=int(selected_price_rub) if selected_price_rub is not None else None,
            skip_balance_charge=True,
        )
    else:
        key = plan["key"]
        client_id = key["client_id"]
        expiry_ms = normalize_expiry_ms(key.get("expiry_time"))
        if plan["same"] or (choice == CHOICE_EXTEND and options):
            state = GIFT_EXTENDED
            extend_ms = duration_days * _DAY_MS if plan["same"] else options["extend_ms"]
            await _apply_gift_to_key(
                session,
                wu.id,
                key,
                tariff_id=int(key["tariff_id"]),
                new_expiry_ms=max(expiry_ms, now_ms) + extend_ms,
                selected_device_limit=key.get("selected_device_limit"),
                selected_traffic_limit=key.get("selected_traffic_limit"),
                carry_addons=True,
            )
        else:
            state = GIFT_REPLACED
            await _apply_gift_to_key(
                session,
                wu.id,
                key,
                tariff_id=int(tariff["id"]),
                new_expiry_ms=now_ms + duration_days * _DAY_MS,
                selected_device_limit=gift_dev,
                selected_traffic_limit=gift_trf,
                carry_addons=False,
            )

    await record_gift_usage(session, gift_info.gift_id, wu.id, wu.tg_id)
    await session.flush()
    await mark_gift_redeemed_if_complete(session, gift_info, wu.id, wu.tg_id)

    duration_text = _format_duration(duration_days)

    try:
        await notify_web(
            session,
            user_ref=UserId(wu.id),
            type="gift_received",
            template_vars={"name": tariff["name"], "duration": duration_text},
            data={"gift_id": gift_info.gift_id, "tariff_id": int(tariff["id"])},
        )
        if gift_info.sender_user_id:
            sender = await resolve_user_optional(session, UserId(gift_info.sender_user_id))
            if sender:
                await notify_web(
                    session,
                    user_ref=UserId(sender.id),
                    type="gift_redeemed",
                    title="Ваш подарок активирован",
                    message=f"Получатель активировал подарок — подписка на {duration_text}.",
                    data={"gift_id": gift_info.gift_id, "tariff_id": int(tariff["id"])},
                )
    except Exception as e:
        logger.warning("[Gifts] Ошибка отправки уведомления о подарке: {}", e)

    messages = {
        GIFT_CREATED: f"Подарок активирован — подписка на {duration_text}",
        GIFT_EXTENDED: "Подарок активирован — текущая подписка продлена",
        GIFT_REPLACED: f"Подарок активирован — тариф подписки заменён, срок {duration_text}",
    }
    return GiftRedeemResult(
        message=messages[state],
        gift_id=gift_info.gift_id,
        tariff_id=int(tariff["id"]),
        duration_days=duration_days,
        state=state,
        client_id=client_id,
        options=options,
    )


async def create_gift(
    session: AsyncSession,
    sender_user_ref: int,
    tariff_id: int,
    selected_device_limit: int | None = None,
    selected_traffic_gb: int | None = None,
    selected_price_rub: int | None = None,
) -> GiftCreateResult:
    """Создаёт подарок со списанием средств с баланса."""
    tariff = await get_tariff_by_id(session, int(tariff_id))
    if not tariff or tariff.get("group_code") != "gifts":
        raise NotFoundError("Тариф не найден")

    price_to_charge = int(selected_price_rub) if selected_price_rub is not None else int(tariff["price_rub"])

    if price_to_charge > 0:
        debited = await update_balance(session, sender_user_ref, -price_to_charge)
        if debited is None:
            raise InsufficientFundsError(
                "Недостаточно средств для создания подарка",
                required=price_to_charge,
                balance=await get_balance(session, sender_user_ref),
            )

    duration_days = int(tariff["duration_days"] or 0)
    expiry_time = datetime.utcnow() + timedelta(days=duration_days)
    gift_id = uuid.uuid4().hex
    gift_link = get_gift_link(sender_user_ref, gift_id)
    site_gift_link = get_site_gift_link(gift_id)

    await store_gift_link(
        session=session,
        gift_id=gift_id,
        sender_legacy_ref=sender_user_ref,
        selected_months=duration_days // 30,
        expiry_time=expiry_time,
        gift_link=gift_link,
        tariff_id=int(tariff["id"]),
        max_usages=1,
        selected_device_limit=selected_device_limit,
        selected_traffic_gb=selected_traffic_gb,
        selected_price_rub=price_to_charge,
    )

    return GiftCreateResult(
        gift_id=gift_id,
        gift_link=gift_link,
        site_gift_link=site_gift_link,
        tariff_name=tariff["name"],
        duration_days=duration_days,
        duration_text=_format_duration(duration_days),
        expiry_time=expiry_time,
        price_charged=price_to_charge,
    )
