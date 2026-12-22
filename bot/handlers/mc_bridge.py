"""Ког моста CatCraftCore ↔ robocat (Stage 5).

Отвечает за:
- Единый онбординг по 4-значному коду в ЛС (режимы `link_only` и `zbt_application`).
- Persistent кнопки/модалки заявок на ЗБТ (переживают рестарт бота).
- Обработку входящих WebSocket-событий: `chat`, `lifecycle`, `informator`, `dm`, `role_sync`.
- Синхронизацию одобренных привязок (`mc_links`) в `CatCraftCore` при подключении к WS.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

import aiohttp
import aiosqlite
import disnake
from disnake.ext import commands

from bot.bridge_client import BridgeClient, BridgeError
from bot.discord_config import Channels, Guilds, McBridge, Roles
from bot.utils import DEFAULT_COLOUR
from data.db_init import DB_PATH, dbInit

logger = logging.getLogger("robocat.mc_bridge")

_CODE_RE = re.compile(r"\A\d{4}\Z")
_CODE_RATE = commands.CooldownMapping.from_cooldown(5, 60.0, commands.BucketType.user)

_BTN_OPEN_PREFIX = "MC_ZBT_OPEN:"
_BTN_APPROVE_PREFIX = "MC_ZBT_APPROVE:"
_BTN_REJECT_PREFIX = "MC_ZBT_REJECT:"
_MODAL_SUBMIT_PREFIX = "MC_ZBT_SUBMIT:"

_NICKNAME_MAX_LEN = 32
_INVITE_URL = "https://discord.gg/catcraftmc"

_LIFECYCLE_STYLES = {
    "server_start": ("Сервер запущен", "#55ff55"),
    "server_stop": ("Сервер остановлен", "#ff5555"),
    "join": ("Вход на сервер", "#55ff55"),
    "first_join": ("Новый игрок на сервере", "#ffaa00"),
    "quit": ("Выход с сервера", "#aaaaaa"),
    "death": ("Смерть игрока", "#ff5555"),
    "advancement": ("Достижение", "#55ffff"),
    "vanish_fake_join": ("Вход на сервер", "#55ff55"),
    "vanish_fake_quit": ("Выход с сервера", "#aaaaaa"),
}


def _head_avatar_url(mc_uuid: str) -> str:
    return f"https://vzge.me/face/256/{mc_uuid}"


def _head_3d_url(mc_uuid: str) -> str:
    return f"https://vzge.me/face/512/{mc_uuid}?y=-40"


def _parse_color(raw: Any, default: str = DEFAULT_COLOUR) -> disnake.Colour:
    if isinstance(raw, disnake.Colour):
        return raw
    if isinstance(raw, int) and not isinstance(raw, bool):
        return disnake.Colour(raw & 0xFFFFFF)
    if isinstance(raw, str):
        text = raw.strip().lstrip("#")
        if re.fullmatch(r"[0-9a-fA-F]{6}", text):
            return disnake.Colour(int(text, 16))
    return disnake.Colour.from_hex(default)


def _format_nickname(fmt: str, mc_nick: str, discord_name: str) -> str:
    try:
        rendered = fmt.format(mc_nick=mc_nick, discord_name=discord_name)
    except (KeyError, ValueError, IndexError):
        rendered = f"{mc_nick} | {discord_name}"
    return rendered[:_NICKNAME_MAX_LEN]


def _onboarding_mode() -> str:
    mode = os.getenv("MC_ONBOARDING_MODE", "zbt_application").strip().lower()
    return mode if mode in ("link_only", "zbt_application") else "zbt_application"


def _staff_role_ids() -> frozenset[int]:
    return frozenset({Roles.admin, Roles.st_admin, Roles.moderator})


def _is_staff(member: Any) -> bool:
    allowed = _staff_role_ids()
    return any(getattr(role, "id", None) in allowed for role in getattr(member, "roles", ()))


def _disabled_decision_row(label: str, style: disnake.ButtonStyle) -> disnake.ui.ActionRow:
    return disnake.ui.ActionRow(
        disnake.ui.Button(
            label=label,
            style=style,
            custom_id="MC_ZBT_DECIDED",
            disabled=True,
        )
    )


# ───────────────────────── DB helpers ─────────────────────────

async def get_link_by_discord(db_path: Path, discord_id: int) -> dict[str, Any] | None:
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM mc_links WHERE discord_id = ?",
            (int(discord_id),),
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def get_link_by_uuid(db_path: Path, mc_uuid: str) -> dict[str, Any] | None:
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM mc_links WHERE mc_uuid = ?",
            (mc_uuid,),
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def get_link_by_nick(db_path: Path, mc_nick: str) -> dict[str, Any] | None:
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM mc_links WHERE lower(mc_nick) = lower(?) LIMIT 1",
            (mc_nick,),
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def upsert_link(
    db_path: Path,
    *,
    mc_uuid: str,
    mc_nick: str,
    discord_id: int,
    discord_name: str | None,
    status: str = "approved",
    approved_by: int | None = None,
) -> None:
    now = int(time.time())
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """
            INSERT INTO mc_links (
                mc_uuid, mc_nick, discord_id, discord_name,
                status, approved_by, linked_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(mc_uuid) DO UPDATE SET
                mc_nick = excluded.mc_nick,
                discord_id = excluded.discord_id,
                discord_name = excluded.discord_name,
                status = excluded.status,
                approved_by = excluded.approved_by,
                updated_at = excluded.updated_at
            """,
            (mc_uuid, mc_nick, int(discord_id), discord_name, status, approved_by, now, now),
        )
        await db.commit()


async def get_approved_state(db_path: Path) -> tuple[list[str], dict[str, str]]:
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            "SELECT mc_uuid, discord_id FROM mc_links WHERE status = 'approved'"
        )
        rows = await cur.fetchall()
    approved_uuids = [row[0] for row in rows]
    links = {row[0]: str(row[1]) for row in rows}
    return approved_uuids, links


async def create_zbt_application(
    db_path: Path,
    *,
    mc_uuid: str,
    mc_nick: str,
    discord_id: int,
    answers: dict[str, str],
) -> int:
    now = int(time.time())
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            """
            INSERT INTO zbt_applications (
                mc_uuid, mc_nick, discord_id, answers_json, status, created_at
            )
            VALUES (?, ?, ?, ?, 'pending', ?)
            """,
            (mc_uuid, mc_nick, int(discord_id), json.dumps(answers, ensure_ascii=False), now),
        )
        await db.commit()
        return int(cur.lastrowid)


async def set_zbt_application_message(
    db_path: Path,
    app_id: int,
    channel_id: int,
    message_id: int,
) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE zbt_applications SET channel_id = ?, message_id = ? WHERE id = ?",
            (int(channel_id), int(message_id), int(app_id)),
        )
        await db.commit()


async def get_zbt_application(db_path: Path, app_id: int) -> dict[str, Any] | None:
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM zbt_applications WHERE id = ?",
            (int(app_id),),
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def decide_zbt_application(
    db_path: Path,
    app_id: int,
    status: str,
    decided_by: int,
) -> bool:
    """Атомарно переводит заявку из pending в approved/rejected."""
    now = int(time.time())
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            """
            UPDATE zbt_applications
            SET status = ?, decided_by = ?, decided_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            (status, int(decided_by), now, int(app_id)),
        )
        await db.commit()
        return cur.rowcount > 0


# ───────────────────────── Cog ─────────────────────────

class McBridgeCog(commands.Cog):

    def __init__(
        self,
        bot: commands.Bot,
        *,
        bridge: BridgeClient | None = None,
        db_path: Path = DB_PATH,
        chat_webhook_url: str | None = None,
        onboarding_mode: str | None = None,
    ):
        self.bot = bot
        self.db_path = Path(db_path)
        self.chat_webhook_url = (
            os.getenv("MC_CHAT_WEBHOOK_URL", "").strip()
            if chat_webhook_url is None
            else chat_webhook_url.strip()
        )
        self._explicit_mode = onboarding_mode
        self.bridge = bridge or BridgeClient.from_env(
            event_handler=self.handle_event,
            state_provider=self._load_approved_state,
        )
        if self.bridge.event_handler is None:
            self.bridge.event_handler = self.handle_event
        if self.bridge.state_provider is None:
            self.bridge.state_provider = self._load_approved_state
        self._webhook_session: aiohttp.ClientSession | None = None
        self._bg_tasks: set[asyncio.Task] = set()

    @property
    def onboarding_mode(self) -> str:
        return self._explicit_mode if self._explicit_mode is not None else _onboarding_mode()

    async def _load_approved_state(self) -> tuple[list[str], dict[str, str]]:
        return await get_approved_state(self.db_path)

    async def cog_load(self) -> None:
        await dbInit(self.db_path)
        self.bot.mc_bridge = self.bridge
        self.bridge.start()

    def cog_unload(self) -> None:
        if getattr(self.bot, "mc_bridge", None) is self.bridge:
            self.bot.mc_bridge = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._shutdown())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _shutdown(self) -> None:
        await self.bridge.close()
        if self._webhook_session is not None and not self._webhook_session.closed:
            await self._webhook_session.close()
            self._webhook_session = None

    # ───────────────────────── Helpers ─────────────────────────

    async def _resolve_channel(self, *channel_ids: int):
        for cid in channel_ids:
            if not cid:
                continue
            ch = self.bot.get_channel(cid)
            if ch is not None:
                return ch
            try:
                ch = await self.bot.fetch_channel(cid)
            except (disnake.NotFound, disnake.Forbidden, disnake.HTTPException):
                continue
            if ch is not None:
                return ch
        return None

    async def _resolve_member(self, guild, discord_id: int):
        member = guild.get_member(int(discord_id))
        if member is not None:
            return member
        try:
            return await guild.fetch_member(int(discord_id))
        except (disnake.NotFound, disnake.Forbidden, disnake.HTTPException):
            return None

    async def _resolve_user(self, discord_id: int):
        user = self.bot.get_user(int(discord_id))
        if user is not None:
            return user
        try:
            return await self.bot.fetch_user(int(discord_id))
        except (disnake.NotFound, disnake.Forbidden, disnake.HTTPException):
            return None

    async def _send_dm_safe(self, discord_id: int, **kwargs) -> bool:
        user = await self._resolve_user(discord_id)
        if user is None:
            return False
        try:
            await user.send(**kwargs)
            return True
        except (disnake.Forbidden, disnake.NotFound, disnake.HTTPException):
            logger.debug("MC bridge: не удалось отправить ЛС пользователю %s", discord_id)
            return False

    async def _sync_member_roles_and_nick(
        self,
        *,
        discord_id: int,
        mc_nick: str,
        groups: list[str] | set[str],
    ) -> None:
        guild = self.bot.get_guild(Guilds.main)
        if guild is None:
            return
        member = await self._resolve_member(guild, discord_id)
        if member is None:
            return

        groups_norm = {str(g).strip().lower() for g in groups if str(g).strip()}
        role_map = McBridge.roles
        current_role_ids = {getattr(r, "id", None) for r in getattr(member, "roles", ())}

        for lp_group, role_key in role_map.items():
            role_id = getattr(Roles, role_key, None)
            if not role_id:
                continue
            role = guild.get_role(role_id)
            if role is None:
                continue
            should_have = lp_group.lower() in groups_norm
            has_role = role_id in current_role_ids
            try:
                if should_have and not has_role:
                    await member.add_roles(role, reason="MC bridge role sync")
                elif not should_have and has_role:
                    await member.remove_roles(role, reason="MC bridge role sync")
            except disnake.Forbidden:
                logger.warning(
                    "MC bridge: нет прав на изменение роли %s у %s", role_key, discord_id
                )
            except disnake.HTTPException:
                logger.warning(
                    "MC bridge: HTTP-ошибка при синхронизации роли %s у %s",
                    role_key,
                    discord_id,
                    exc_info=True,
                )

        if McBridge.nickname_sync:
            base_name = getattr(member, "name", None) or getattr(member, "display_name", "")
            target_nick = _format_nickname(McBridge.nickname_format, mc_nick, base_name)
            if getattr(member, "nick", None) != target_nick:
                try:
                    await member.edit(nick=target_nick, reason="MC bridge nickname sync")
                except disnake.Forbidden:
                    # Владелец гильдии или роль выше бота — ожидаемая ситуация.
                    logger.debug(
                        "MC bridge: нет прав сменить ник у %s (вероятно владелец или выше ролью)",
                        discord_id,
                    )
                except disnake.HTTPException:
                    logger.warning(
                        "MC bridge: HTTP-ошибка при смене ника у %s",
                        discord_id,
                        exc_info=True,
                    )

    async def _post_chat_webhook(
        self,
        *,
        mc_uuid: str,
        mc_nick: str,
        message: str,
    ) -> bool:
        if not self.chat_webhook_url:
            return False
        if self._webhook_session is None or self._webhook_session.closed:
            self._webhook_session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=10.0)
            )
        payload: dict[str, Any] = {
            "username": mc_nick[:80] or "Player",
            "content": message[:2000],
            "allowed_mentions": {"parse": []},
        }
        if mc_uuid:
            payload["avatar_url"] = _head_avatar_url(mc_uuid)
        try:
            async with self._webhook_session.post(self.chat_webhook_url, json=payload) as resp:
                if 200 <= resp.status < 300:
                    return True
                logger.warning("MC bridge: вебхук чата вернул HTTP %s", resp.status)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            logger.warning("MC bridge: не удалось отправить сообщение в вебхук чата", exc_info=True)
        return False

    # ───────────────────────── Onboarding (DM 4-digit code) ─────────────────────────

    @commands.Cog.listener("on_message")
    async def on_dm_code(self, message: disnake.Message) -> None:
        if getattr(message.author, "bot", False):
            return
        if not isinstance(message.channel, disnake.DMChannel):
            return
        code = (message.content or "").strip()
        if not _CODE_RE.fullmatch(code):
            return
        if self.bridge is None or not self.bridge.enabled:
            return
        if _CODE_RATE.update_rate_limit(message):
            return

        guild = self.bot.get_guild(Guilds.main)
        member = guild.get_member(message.author.id) if guild is not None else None
        if member is None:
            await message.channel.send(
                "Привет! Чтобы привязать аккаунт и попасть на Кошкокрафт, сначала вступи "
                f"на наш Discord-сервер: {_INVITE_URL}\nПосле этого отправь код сюда снова."
            )
            return

        existing_by_discord = await get_link_by_discord(self.db_path, message.author.id)
        if existing_by_discord and existing_by_discord["status"] == "approved":
            await message.channel.send(
                f"Этот Discord уже привязан к аккаунту **`{existing_by_discord['mc_nick']}`**. "
                "Второй аккаунт привязать нельзя."
            )
            return

        mode = self.onboarding_mode
        discord_name = getattr(message.author, "name", None) or getattr(
            message.author, "display_name", str(message.author.id)
        )

        try:
            claimed = await self.bridge.claim_code(code, message.author.id, discord_name, mode)
        except BridgeError as exc:
            if exc.error == "invalid_code":
                await message.channel.send(
                    "Код не найден или истёк (он действует 15 минут). "
                    "Зайди на сервер и получи новый код!"
                )
            else:
                logger.warning("MC bridge: ошибка claim_code: %s", exc)
                await message.channel.send(
                    "Сейчас не получилось проверить код — попробуй через минутку."
                )
            return
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            logger.warning("MC bridge: сеть недоступна при claim_code", exc_info=True)
            await message.channel.send(
                "Сервер сейчас недоступен — попробуй ввести код чуть позже."
            )
            return

        mc_uuid = str(claimed["mc_uuid"])
        mc_nick = str(claimed["mc_nick"])
        groups = claimed.get("groups") or ["default"]

        existing_by_uuid = await get_link_by_uuid(self.db_path, mc_uuid)
        if (
            existing_by_uuid
            and existing_by_uuid["status"] == "approved"
            and int(existing_by_uuid["discord_id"]) != int(message.author.id)
        ):
            await message.channel.send(
                f"Аккаунт **`{mc_nick}`** уже привязан к другому Discord."
            )
            return

        if (
            existing_by_discord
            and existing_by_discord["mc_uuid"] != mc_uuid
            and existing_by_discord["status"] != "approved"
        ):
            # Пользователь ранее начал привязку другого ника — заменяем черновик.
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    "DELETE FROM mc_links WHERE discord_id = ? AND status != 'approved'",
                    (int(message.author.id),),
                )
                await db.commit()

        if mode == "link_only":
            await upsert_link(
                self.db_path,
                mc_uuid=mc_uuid,
                mc_nick=mc_nick,
                discord_id=message.author.id,
                discord_name=discord_name,
                status="approved",
                approved_by=None,
            )
            try:
                await self.bridge.approve(
                    mc_uuid,
                    mc_nick,
                    message.author.id,
                    discord_name,
                    "Готово! Барьер снят, добро пожаловать на Кошкокрафт!",
                )
            except (BridgeError, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                logger.error("MC bridge: approve упал после записи mc_links: %s", exc)
                await upsert_link(
                    self.db_path,
                    mc_uuid=mc_uuid,
                    mc_nick=mc_nick,
                    discord_id=message.author.id,
                    discord_name=discord_name,
                    status="pending",
                    approved_by=None,
                )
                await message.channel.send(
                    "Связь записал, но сервер не ответил при снятии барьера. "
                    "Попробуй через минутку или напиши в поддержку."
                )
                return

            await self._sync_member_roles_and_nick(
                discord_id=message.author.id,
                mc_nick=mc_nick,
                groups=groups,
            )
            await message.channel.send(
                "Готово! Барьер снят, добро пожаловать на Кошкокрафт!"
            )
            return

        # Режим zbt_application
        await upsert_link(
            self.db_path,
            mc_uuid=mc_uuid,
            mc_nick=mc_nick,
            discord_id=message.author.id,
            discord_name=discord_name,
            status="pending",
            approved_by=None,
        )
        embed = disnake.Embed(
            title="Код подтверждён!",
            description=(
                f"Ник: **`{mc_nick}`**\n\n"
                "Нажми кнопку ниже, чтобы заполнить короткую заявку на ЗБТ."
            ),
            color=_parse_color(DEFAULT_COLOUR),
        )
        embed.set_thumbnail(url=_head_avatar_url(mc_uuid))
        button = disnake.ui.Button(
            label="Заполнить заявку на ЗБТ",
            style=disnake.ButtonStyle.primary,
            custom_id=f"{_BTN_OPEN_PREFIX}{mc_uuid}",
        )
        await message.channel.send(embed=embed, components=[disnake.ui.ActionRow(button)])

    # ───────────────────────── ZBT Buttons & Modal ─────────────────────────

    @commands.Cog.listener("on_button_click")
    async def on_mc_bridge_button(self, inter: disnake.MessageInteraction) -> None:
        custom_id = getattr(getattr(inter, "component", None), "custom_id", "") or ""
        if custom_id.startswith(_BTN_OPEN_PREFIX):
            await self._handle_open_zbt_modal(inter, custom_id[len(_BTN_OPEN_PREFIX):])
        elif custom_id.startswith(_BTN_APPROVE_PREFIX):
            await self._handle_decide_zbt(inter, custom_id[len(_BTN_APPROVE_PREFIX):], approve=True)
        elif custom_id.startswith(_BTN_REJECT_PREFIX):
            await self._handle_decide_zbt(inter, custom_id[len(_BTN_REJECT_PREFIX):], approve=False)

    async def _handle_open_zbt_modal(
        self, inter: disnake.MessageInteraction, mc_uuid: str
    ) -> None:
        link = await get_link_by_uuid(self.db_path, mc_uuid)
        if not link or int(link["discord_id"]) != int(inter.author.id):
            await inter.response.send_message(
                "Эта заявка не найдена или относится к другому аккаунту.", ephemeral=True
            )
            return
        if link["status"] == "approved":
            await inter.response.send_message(
                "Твой аккаунт уже одобрен! Можешь заходить играть.", ephemeral=True
            )
            return

        modal = disnake.ui.Modal(
            title="Заявка на ЗБТ Кошкокрафта",
            custom_id=f"{_MODAL_SUBMIT_PREFIX}{mc_uuid}",
            components=[
                disnake.ui.TextInput(
                    label="Возраст и немного о себе",
                    custom_id="about",
                    style=disnake.TextInputStyle.paragraph,
                    required=True,
                    max_length=500,
                ),
                disnake.ui.TextInput(
                    label="Откуда узнал про Кошкокрафт?",
                    custom_id="source",
                    style=disnake.TextInputStyle.short,
                    required=True,
                    max_length=250,
                ),
                disnake.ui.TextInput(
                    label="Чего ждёшь от ЗБТ?",
                    custom_id="expectations",
                    style=disnake.TextInputStyle.paragraph,
                    required=True,
                    max_length=500,
                ),
            ],
        )
        await inter.response.send_modal(modal)

    @commands.Cog.listener("on_modal_submit")
    async def on_zbt_modal_submit(self, inter: disnake.ModalInteraction) -> None:
        custom_id = getattr(inter, "custom_id", "") or ""
        if not custom_id.startswith(_MODAL_SUBMIT_PREFIX):
            return
        mc_uuid = custom_id[len(_MODAL_SUBMIT_PREFIX):]
        link = await get_link_by_uuid(self.db_path, mc_uuid)
        if not link or int(link["discord_id"]) != int(inter.author.id):
            await inter.response.send_message(
                "Не удалось найти привязку для этой заявки. Отправь 4-значный код снова.",
                ephemeral=True,
            )
            return

        values = getattr(inter, "text_values", {}) or {}
        answers = {
            "about": str(values.get("about", "")).strip(),
            "source": str(values.get("source", "")).strip(),
            "expectations": str(values.get("expectations", "")).strip(),
        }
        app_id = await create_zbt_application(
            self.db_path,
            mc_uuid=mc_uuid,
            mc_nick=link["mc_nick"],
            discord_id=inter.author.id,
            answers=answers,
        )

        card = disnake.Embed(
            title=f"Заявка на ЗБТ #{app_id}",
            color=_parse_color("#ffaa00"),
        )
        card.set_thumbnail(url=_head_avatar_url(mc_uuid))
        card.add_field(name="Ник", value=f"`{link['mc_nick']}`", inline=True)
        card.add_field(name="Discord", value=f"<@{inter.author.id}>", inline=True)
        card.add_field(name="UUID", value=f"`{mc_uuid}`", inline=False)
        card.add_field(name="Возраст и о себе", value=answers["about"] or "—", inline=False)
        card.add_field(name="Откуда узнал", value=answers["source"] or "—", inline=False)
        card.add_field(name="Чего ждёт от ЗБТ", value=answers["expectations"] or "—", inline=False)

        row = disnake.ui.ActionRow(
            disnake.ui.Button(
                label="Принять",
                style=disnake.ButtonStyle.success,
                custom_id=f"{_BTN_APPROVE_PREFIX}{app_id}",
            ),
            disnake.ui.Button(
                label="Отклонить",
                style=disnake.ButtonStyle.danger,
                custom_id=f"{_BTN_REJECT_PREFIX}{app_id}",
            ),
        )

        channel = await self._resolve_channel(
            McBridge.zbt_applications,
            Channels.requests,
            Channels.secret,
        )
        if channel is not None:
            sent = await channel.send(embed=card, components=[row])
            if sent is not None:
                await set_zbt_application_message(self.db_path, app_id, channel.id, sent.id)
        else:
            logger.error("MC bridge: канал заявок на ЗБТ недоступен (app_id=%s)", app_id)

        await inter.response.send_message(
            f"Заявка #{app_id} отправлена! Как только администрация её рассмотрит, "
            "я напишу тебе сюда и сразу пущу на сервер.",
            ephemeral=True,
        )

    async def _handle_decide_zbt(
        self,
        inter: disnake.MessageInteraction,
        raw_app_id: str,
        *,
        approve: bool,
    ) -> None:
        if not _is_staff(inter.author):
            await inter.response.send_message(
                "Эта кнопка доступна только администрации :3", ephemeral=True
            )
            return
        try:
            app_id = int(raw_app_id)
        except ValueError:
            await inter.response.send_message("Некорректный ID заявки.", ephemeral=True)
            return

        app = await get_zbt_application(self.db_path, app_id)
        if app is None:
            await inter.response.send_message("Заявка не найдена.", ephemeral=True)
            return
        if app["status"] != "pending":
            await inter.response.send_message(
                f"Заявка #{app_id} уже рассмотрена ({app['status']}).", ephemeral=True
            )
            return

        target_status = "approved" if approve else "rejected"
        changed = await decide_zbt_application(self.db_path, app_id, target_status, inter.author.id)
        if not changed:
            await inter.response.send_message(
                f"Заявка #{app_id} уже была рассмотрена кем-то другим.", ephemeral=True
            )
            return

        mc_uuid = app["mc_uuid"]
        mc_nick = app["mc_nick"]
        discord_id = int(app["discord_id"])
        existing_link = await get_link_by_uuid(self.db_path, mc_uuid)
        discord_name = (existing_link or {}).get("discord_name") or str(discord_id)

        await upsert_link(
            self.db_path,
            mc_uuid=mc_uuid,
            mc_nick=mc_nick,
            discord_id=discord_id,
            discord_name=discord_name,
            status=target_status,
            approved_by=inter.author.id,
        )

        if approve:
            try:
                await self.bridge.approve(
                    mc_uuid,
                    mc_nick,
                    discord_id,
                    discord_name,
                    "Заявка одобрена! Добро пожаловать на Кошкокрафт!",
                )
            except (BridgeError, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                logger.warning("MC bridge: bridge.approve не удался для %s: %s", mc_uuid, exc)

            await self._sync_member_roles_and_nick(
                discord_id=discord_id,
                mc_nick=mc_nick,
                groups=["default"],
            )
            await self._send_dm_safe(
                discord_id,
                content=(
                    f"Твоя заявка на ЗБТ (#{app_id}) **одобрена**! "
                    "Барьер снят, добро пожаловать на Кошкокрафт!"
                ),
            )
            decision_label = f"Одобрил(а) {inter.author.display_name}"
            decision_color = "#55ff55"
            btn_style = disnake.ButtonStyle.success
            btn_label = "Принято"
        else:
            await self._send_dm_safe(
                discord_id,
                content=f"Твоя заявка на ЗБТ (#{app_id}) была **отклонена**.",
            )
            if self.bridge and self.bridge.enabled:
                try:
                    await self.bridge.notify_player(
                        mc_uuid,
                        "Твоя заявка на ЗБТ была отклонена.",
                        sound="entity.villager.no",
                    )
                except (BridgeError, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                    logger.warning("MC bridge: notify_player не удался для %s: %s", mc_uuid, exc)
            decision_label = f"Отклонил(а) {inter.author.display_name}"
            decision_color = "#ff5555"
            btn_style = disnake.ButtonStyle.danger
            btn_label = "Отклонено"

        msg = getattr(inter, "message", None)
        if msg is not None and getattr(msg, "embeds", None):
            updated_embed = msg.embeds[0].copy()
            updated_embed.color = _parse_color(decision_color)
            updated_embed.set_footer(text=decision_label)
            try:
                await inter.response.edit_message(
                    embed=updated_embed,
                    components=[_disabled_decision_row(btn_label, btn_style)],
                )
                return
            except (disnake.HTTPException, disnake.InteractionResponded):
                logger.debug("MC bridge: не удалось обновить карточку заявки #%s", app_id)

        await inter.response.send_message(
            f"Заявка #{app_id}: **{btn_label}** ({decision_label}).", ephemeral=True
        )

    # ───────────────────────── Incoming WS events ─────────────────────────

    async def handle_event(self, event: dict[str, Any]) -> None:
        ev_type = event.get("type")
        payload = event.get("payload") or {}
        if not isinstance(payload, dict):
            return

        if ev_type == "chat":
            await self._on_chat_event(payload)
        elif ev_type == "lifecycle":
            await self._on_lifecycle_event(payload)
        elif ev_type == "informator":
            await self._on_informator_event(payload)
        elif ev_type == "dm":
            await self._on_dm_event(payload)
        elif ev_type == "role_sync":
            await self._on_role_sync_event(payload)
        elif ev_type == "auth.code_issued":
            logger.debug("MC bridge: выдан код для %s", payload.get("mc_nick"))
        else:
            logger.debug("MC bridge: неизвестный тип события %r", ev_type)

    async def _on_chat_event(self, payload: dict[str, Any]) -> None:
        mc_uuid = str(payload.get("mc_uuid") or "")
        mc_nick = str(payload.get("mc_nick") or "Player")
        message = str(payload.get("message") or "").strip()
        if not message:
            return

        if self.chat_webhook_url:
            sent = await self._post_chat_webhook(
                mc_uuid=mc_uuid, mc_nick=mc_nick, message=message
            )
            if sent:
                return

        channel = await self._resolve_channel(McBridge.from_server)
        if channel is None:
            return
        await channel.send(
            f"**{mc_nick}**: {message}"[:2000],
            allowed_mentions=disnake.AllowedMentions.none(),
        )

    async def _on_lifecycle_event(self, payload: dict[str, Any]) -> None:
        kind = str(payload.get("kind") or "")
        title, color = _LIFECYCLE_STYLES.get(kind, (kind or "Событие сервера", DEFAULT_COLOUR))
        text = str(payload.get("text") or "").strip()
        mc_uuid = str(payload.get("mc_uuid") or "")
        mc_nick = str(payload.get("mc_nick") or "")

        if kind in ("server_start", "server_stop"):
            channel = await self._resolve_channel(McBridge.punishments, Channels.informator)
        else:
            channel = await self._resolve_channel(McBridge.from_server)
        if channel is None:
            return

        desc = text or (f"`{mc_nick}`" if mc_nick else title)
        embed = disnake.Embed(title=title, description=desc, color=_parse_color(color))
        if mc_uuid and kind not in ("server_start", "server_stop"):
            embed.set_thumbnail(url=_head_avatar_url(mc_uuid))
        await channel.send(embed=embed)

    async def _on_informator_event(self, payload: dict[str, Any]) -> None:
        channel_key = str(payload.get("channel") or "informator").strip().lower()
        channel_map = {
            "punishments": McBridge.punishments,
            "police": McBridge.police,
            "informator": Channels.informator,
            "from_server": McBridge.from_server,
        }
        target_id = channel_map.get(channel_key, Channels.informator)
        channel = await self._resolve_channel(target_id, Channels.informator)
        if channel is None:
            return

        title = payload.get("title")
        description = payload.get("description")
        color = _parse_color(payload.get("color"))
        embed = disnake.Embed(title=title, description=description, color=color)

        mc_uuid = str(payload.get("mc_uuid") or "")
        if payload.get("show_head") and mc_uuid:
            embed.set_thumbnail(url=_head_3d_url(mc_uuid))
        footer = payload.get("footer")
        if footer:
            embed.set_footer(text=str(footer))

        await channel.send(embed=embed)

    async def _lookup_link(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        mc_uuid = str(payload.get("mc_uuid") or "").strip()
        if mc_uuid:
            link = await get_link_by_uuid(self.db_path, mc_uuid)
            if link:
                return link
        mc_nick = str(payload.get("mc_nick") or "").strip()
        if mc_nick:
            return await get_link_by_nick(self.db_path, mc_nick)
        return None

    async def _on_dm_event(self, payload: dict[str, Any]) -> None:
        link = await self._lookup_link(payload)
        if not link:
            logger.debug("MC bridge: dm пропущен — игрок не привязан (%r)", payload.get("mc_uuid"))
            return
        embed = disnake.Embed(
            title=payload.get("title"),
            description=payload.get("description"),
            color=_parse_color(payload.get("color")),
        )
        await self._send_dm_safe(int(link["discord_id"]), embed=embed)

    async def _on_role_sync_event(self, payload: dict[str, Any]) -> None:
        link = await self._lookup_link(payload)
        if not link:
            return
        mc_nick = str(payload.get("mc_nick") or link["mc_nick"])
        groups = payload.get("groups") or []
        if not isinstance(groups, (list, tuple, set)):
            groups = []
        await self._sync_member_roles_and_nick(
            discord_id=int(link["discord_id"]),
            mc_nick=mc_nick,
            groups=groups,
        )


def setup(bot: commands.Bot) -> None:
    bot.add_cog(McBridgeCog(bot))
    logger.info("Ког McBridgeCog загружен")
