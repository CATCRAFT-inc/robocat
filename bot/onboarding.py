"""Точка расширения для сценариев онбординга после `claim_code`.

Чтобы добавить новый режим (например, живой AI-онбординг с Робокотиком в ЛС),
достаточно реализовать `OnboardingHandler` и зарегистрировать его в
`get_onboarding_handler()` — переписывать `McBridgeCog` не требуется.
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import aiohttp
import disnake

from bot.bridge_client import BridgeError

logger = logging.getLogger("robocat.onboarding")


@dataclass(slots=True)
class OnboardingContext:
    """Контекст подтверждённого 4-значного кода привязки."""

    cog: Any
    message: disnake.Message
    mc_uuid: str
    mc_nick: str
    discord_id: int
    discord_name: str
    groups: list[str] = field(default_factory=lambda: ["default"])
    ip: str | None = None
    trusted_ip_until: int = 0


class OnboardingHandler(ABC):
    """Базовый контракт обработчика онбординга после успешного `claim_code`."""

    mode: str

    @abstractmethod
    async def handle_claimed(self, ctx: OnboardingContext) -> None:
        """Запустить сценарий онбординга для игрока, подтвердившего код."""


class LinkOnlyOnboarding(OnboardingHandler):
    """Режим `link_only`: мгновенная привязка, авто-аппрув и снятие барьера."""

    mode = "link_only"

    async def handle_claimed(self, ctx: OnboardingContext) -> None:
        cog = ctx.cog
        await cog.save_link(
            mc_uuid=ctx.mc_uuid,
            mc_nick=ctx.mc_nick,
            discord_id=ctx.discord_id,
            discord_name=ctx.discord_name,
            status="approved",
            approved_by=None,
            trusted_ip=ctx.ip,
            trusted_ip_until=ctx.trusted_ip_until if ctx.ip else 0,
        )
        try:
            await cog.bridge.approve(
                ctx.mc_uuid,
                ctx.mc_nick,
                ctx.discord_id,
                ctx.discord_name,
                "Готово! Барьер снят, добро пожаловать на Кошкокрафт!",
            )
        except (BridgeError, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            logger.error("MC bridge: approve упал после записи mc_links: %s", exc)
            await cog.save_link(
                mc_uuid=ctx.mc_uuid,
                mc_nick=ctx.mc_nick,
                discord_id=ctx.discord_id,
                discord_name=ctx.discord_name,
                status="pending",
                approved_by=None,
                trusted_ip=ctx.ip,
                trusted_ip_until=ctx.trusted_ip_until if ctx.ip else 0,
            )
            await ctx.message.channel.send(
                "Связь записал, но сервер не ответил при снятии барьера. "
                "Попробуй через минутку или напиши в поддержку."
            )
            return

        await cog._sync_member_roles_and_nick(
            discord_id=ctx.discord_id,
            mc_nick=ctx.mc_nick,
            groups=ctx.groups,
        )
        await ctx.message.channel.send(
            "Готово! Барьер снят, добро пожаловать на Кошкокрафт!"
        )


class ZbtApplicationOnboarding(OnboardingHandler):
    """Режим `zbt_application`: анкета через Modal и ревью администрацией."""

    mode = "zbt_application"

    async def handle_claimed(self, ctx: OnboardingContext) -> None:
        cog = ctx.cog
        await cog.save_link(
            mc_uuid=ctx.mc_uuid,
            mc_nick=ctx.mc_nick,
            discord_id=ctx.discord_id,
            discord_name=ctx.discord_name,
            status="pending",
            approved_by=None,
            trusted_ip=ctx.ip,
            trusted_ip_until=ctx.trusted_ip_until if ctx.ip else 0,
        )
        embed = disnake.Embed(
            title="Код подтверждён!",
            description=(
                f"Ник: **`{ctx.mc_nick}`**\n\n"
                "Нажми кнопку ниже, чтобы заполнить короткую заявку на ЗБТ."
            ),
            color=cog.default_embed_color(),
        )
        embed.set_thumbnail(url=f"https://vzge.me/face/256/{ctx.mc_uuid}")
        button = disnake.ui.Button(
            label="Заполнить заявку на ЗБТ",
            style=disnake.ButtonStyle.primary,
            custom_id=cog.open_zbt_custom_id(ctx.mc_uuid),
        )
        await ctx.message.channel.send(embed=embed, components=[disnake.ui.ActionRow(button)])


class AiOnboardingStub(ZbtApplicationOnboarding):
    """Зарезервированный режим `ai_onboarding` под будущий AI-онбординг.

    Планируемый сценарий:
    1. После `claim_code` встроенная нейросеть Робокотика начинает живой диалог
       с новичком прямо в ЛС Discord (без сухой формы).
    2. По ходу беседы бот знакомит игрока с правилами и вики Кошкокрафта,
       отвечает на вопросы и уточняет опыт/ожидания от игры.
    3. По завершении AI собирает структурированную выжимку (answers_json + краткий
       итог) и отправляет карточку в канал заявок с теми же кнопками
       «Принять» / «Отклонить» для администрации.

    Пока модуль AI-диалога не включён, безопасно фоллбечится на
    `ZbtApplicationOnboarding`, чтобы ни один игрок не застрял на регистрации.
    """

    mode = "ai_onboarding"

    async def handle_claimed(self, ctx: OnboardingContext) -> None:
        logger.info(
            "AI-онбординг ещё не включён — fallback на zbt_application для %s",
            ctx.mc_nick,
        )
        await super().handle_claimed(ctx)


def get_onboarding_handler(mode: str | None) -> OnboardingHandler:
    """Фабрика обработчика онбординга по значению `MC_ONBOARDING_MODE`."""
    normalized = (mode or "zbt_application").strip().lower()
    if normalized == "link_only":
        return LinkOnlyOnboarding()
    if normalized == "ai_onboarding":
        return AiOnboardingStub()
    return ZbtApplicationOnboarding()
