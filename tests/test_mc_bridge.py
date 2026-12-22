"""Тесты стороны Discord-бота для моста CatCraftCore ↔ robocat (Stage 5)."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import disnake
import pytest
import yaml
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bot.ai.engine import _codex_safe_env
from bot.bridge_client import (
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    BridgeClient,
    BridgeError,
    auth_headers,
    sign_request,
    verify_signature,
)
from bot.discord_config import Roles
from bot.handlers.mc_bridge import (
    McBridgeCog,
    get_approved_state,
    get_link_by_discord,
    get_link_by_uuid,
    get_zbt_application,
    upsert_link,
)
from bot.handlers.ping_tab import PingTab
from bot.handlers.rcon import RCONHandler
from bot.server_status import is_server_closed
from data.db_init import dbInit


# ───────────────────────── HMAC-SHA256 ─────────────────────────


def test_hmac_sign_and_verify_contract():
    secret = "super-secret"
    ts = int(time.time())
    body = b'{"code":"4829"}'
    headers = auth_headers(secret, "POST", "/api/v1/auth/claim", body, timestamp=ts)

    assert headers[HEADER_TIMESTAMP] == str(ts)
    assert headers[HEADER_SIGNATURE] == sign_request(secret, ts, "POST", "/api/v1/auth/claim", body)
    assert headers[HEADER_SIGNATURE] == headers[HEADER_SIGNATURE].lower()

    assert verify_signature(
        secret, headers[HEADER_TIMESTAMP], headers[HEADER_SIGNATURE],
        "POST", "/api/v1/auth/claim", body, now=ts,
    )
    # Битая подпись
    assert not verify_signature(
        secret, headers[HEADER_TIMESTAMP], "0" * 64,
        "POST", "/api/v1/auth/claim", body, now=ts,
    )
    # Подмена тела
    assert not verify_signature(
        secret, headers[HEADER_TIMESTAMP], headers[HEADER_SIGNATURE],
        "POST", "/api/v1/auth/claim", b'{"code":"0000"}', now=ts,
    )
    # Подмена метода
    assert not verify_signature(
        secret, headers[HEADER_TIMESTAMP], headers[HEADER_SIGNATURE],
        "GET", "/api/v1/auth/claim", body, now=ts,
    )
    # Просроченный timestamp (> ±60с)
    assert not verify_signature(
        secret, headers[HEADER_TIMESTAMP], headers[HEADER_SIGNATURE],
        "POST", "/api/v1/auth/claim", body, now=ts + 61,
    )
    assert not verify_signature(
        secret, headers[HEADER_TIMESTAMP], headers[HEADER_SIGNATURE],
        "POST", "/api/v1/auth/claim", body, now=ts - 61,
    )
    # Пустые поля / битый timestamp
    assert not verify_signature(secret, "not-a-number", headers[HEADER_SIGNATURE], "GET", "/", "")
    assert not verify_signature(secret, None, headers[HEADER_SIGNATURE], "GET", "/", "")


def test_secret_env_strips_mc_bridge(monkeypatch):
    monkeypatch.setenv("MC_BRIDGE_SECRET", "top-secret")
    monkeypatch.setenv("MC_BRIDGE_URL", "http://127.0.0.1:25588")
    monkeypatch.setenv("PATH", "/usr/bin")
    env = _codex_safe_env()
    assert "MC_BRIDGE_SECRET" not in env
    assert "MC_BRIDGE_URL" not in env
    assert "PATH" in env


def test_server_status_dynamic_with_bridge_env(monkeypatch):
    monkeypatch.setenv("MC_BRIDGE_URL", "")
    monkeypatch.setenv("MC_BRIDGE_SECRET", "")
    monkeypatch.setattr("bot.server_status.SERVER_CLOSED", True)
    assert is_server_closed() is True

    monkeypatch.setenv("MC_BRIDGE_URL", "http://127.0.0.1:25588")
    monkeypatch.setenv("MC_BRIDGE_SECRET", "s3cr3t")
    assert is_server_closed() is False


def test_discord_config_accepts_legacy_file_without_mc_bridge(tmp_path):
    from bot import discord_config

    data = yaml.safe_load(discord_config.EXAMPLE_PATH.read_text(encoding="utf-8"))
    data.pop("mc_bridge")
    path = tmp_path / "legacy.yml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")

    snap = discord_config._validate(path, backfill=False)
    assert snap.sections["mc_bridge"]["nickname_sync"] is True
    assert snap.sections["mc_bridge"]["roles"]["kplus"] == "kotikplus"
    assert snap.sections["mc_bridge"]["roles"]["default"] == "player"


# ───────────────────────── DB schema ─────────────────────────


async def test_db_init_creates_mc_bridge_tables_idempotently(tmp_path):
    db_path = tmp_path / "robocat.sqlite"
    await dbInit(db_path)
    await dbInit(db_path)

    async with aiosqlite.connect(db_path) as db:
        mc_cols = {r[1] for r in await (await db.execute("PRAGMA table_info(mc_links)")).fetchall()}
        zbt_cols = {r[1] for r in await (await db.execute("PRAGMA table_info(zbt_applications)")).fetchall()}

    assert mc_cols == {
        "mc_uuid", "mc_nick", "discord_id", "discord_name",
        "status", "approved_by", "linked_at", "updated_at",
    }
    assert zbt_cols == {
        "id", "mc_uuid", "mc_nick", "discord_id", "answers_json",
        "status", "message_id", "channel_id", "created_at", "decided_by", "decided_at",
    }


# ───────────────────────── BridgeClient HTTP + WS ─────────────────────────


async def test_bridge_client_http_hmac_and_ws_sync():
    secret = "test-secret-123"
    received_events: list[dict] = []
    seen_sync: list[dict] = []

    async def auth_ok(request: web.Request) -> bool:
        body = await request.read()
        return verify_signature(
            secret,
            request.headers.get(HEADER_TIMESTAMP),
            request.headers.get(HEADER_SIGNATURE),
            request.method,
            request.path_qs,
            body,
        )

    async def handle_status(request: web.Request):
        if not await auth_ok(request):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        return web.json_response({
            "ok": True,
            "online": True,
            "players": ["Alice", "Bob"],
            "guests": [],
            "online_count": 2,
            "max_players": 100,
            "tps": [20.0, 19.9, 19.8],
        })

    async def handle_sync(request: web.Request):
        if not await auth_ok(request):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        seen_sync.append(await request.json())
        return web.json_response({"ok": True})

    async def handle_ws(request: web.Request):
        if not verify_signature(
            secret,
            request.headers.get(HEADER_TIMESTAMP),
            request.headers.get(HEADER_SIGNATURE),
            "GET",
            request.path_qs,
            b"",
        ):
            return web.Response(status=401)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"id": "ev-1", "type": "ping", "ts": int(time.time()), "payload": {}})
        await ws.send_json({
            "id": "ev-2", "type": "chat", "ts": int(time.time()),
            "payload": {"mc_uuid": "u1", "mc_nick": "Alice", "message": "hi"},
        })
        # Дубликат из кольцевого буфера должен отфильтроваться
        await ws.send_json({
            "id": "ev-2", "type": "chat", "ts": int(time.time()),
            "payload": {"mc_uuid": "u1", "mc_nick": "Alice", "message": "hi"},
        })
        msg = await ws.receive_json(timeout=2)
        assert msg["type"] == "pong"
        await ws.close()
        return ws

    app = web.Application()
    app.router.add_get("/api/v1/status", handle_status)
    app.router.add_post("/api/v1/auth/sync-state", handle_sync)
    app.router.add_get("/ws/v1/events", handle_ws)

    async with TestClient(TestServer(app)) as test_client:
        base_url = str(test_client.make_url("")).rstrip("/")

        async def state_provider():
            return ["uuid-1"], {"uuid-1": "123456"}

        async def on_event(ev):
            received_events.append(ev)

        client = BridgeClient(
            base_url, secret,
            event_handler=on_event,
            state_provider=state_provider,
            session=test_client.session,
        )
        status = await client.get_status()
        assert status["online_count"] == 2
        assert status["players"] == ["Alice", "Bob"]

        await client._ws_once()
        assert seen_sync == [{"approved_uuids": ["uuid-1"], "links": {"uuid-1": "123456"}}]
        assert len(received_events) == 1
        assert received_events[0]["payload"]["message"] == "hi"

        # Неверный секрет → BridgeError(unauthorized, 401)
        bad_client = BridgeClient(base_url, "wrong-secret", session=test_client.session)
        with pytest.raises(BridgeError) as exc_info:
            await bad_client.get_status()
        assert exc_info.value.status == 401


# ───────────────────────── Onboarding helpers ─────────────────────────


def _make_member(user_id: int, name: str = "szarkan", *, role_ids: list[int] | None = None):
    member = MagicMock()
    member.id = user_id
    member.name = name
    member.display_name = name
    member.nick = None
    member.roles = [SimpleNamespace(id=rid) for rid in (role_ids or [])]
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()
    member.edit = AsyncMock()
    return member


def _make_guild(member, *, roles_by_id: dict[int, MagicMock] | None = None):
    guild = MagicMock()
    guild.get_member.side_effect = lambda uid: member if uid == member.id else None
    guild.fetch_member = AsyncMock(side_effect=lambda uid: member if uid == member.id else None)
    role_map = roles_by_id or {}
    guild.get_role.side_effect = lambda rid: role_map.get(rid)
    return guild


def _make_dm_message(user_id: int, content: str, name: str = "szarkan"):
    msg = MagicMock()
    msg.content = content
    msg.author = MagicMock()
    msg.author.id = user_id
    msg.author.name = name
    msg.author.display_name = name
    msg.author.bot = False
    msg.channel = MagicMock(spec=disnake.DMChannel)
    msg.channel.send = AsyncMock()
    return msg


# ───────────────────────── link_only flow ─────────────────────────


async def test_onboarding_link_only_auto_approves(tmp_path):
    db_path = tmp_path / "db.sqlite"
    await dbInit(db_path)

    player_role = MagicMock(id=Roles.player)
    member = _make_member(1001, name="szarkan")
    guild = _make_guild(member, roles_by_id={Roles.player: player_role})

    bot = MagicMock()
    bot.get_guild.return_value = guild

    bridge = MagicMock(enabled=True)
    bridge.claim_code = AsyncMock(return_value={
        "ok": True,
        "mc_uuid": "uuid-link-1",
        "mc_nick": "CatPlayer",
        "already_verified": False,
        "groups": ["default"],
    })
    bridge.approve = AsyncMock(return_value={"ok": True, "was_online": True, "unlocked": True})

    cog = McBridgeCog(bot, bridge=bridge, db_path=db_path, onboarding_mode="link_only")
    msg = _make_dm_message(1001, "4829", name="szarkan")

    await cog.on_dm_code(msg)

    bridge.claim_code.assert_awaited_once_with("4829", 1001, "szarkan", "link_only")
    bridge.approve.assert_awaited_once()
    link = await get_link_by_discord(db_path, 1001)
    assert link is not None
    assert link["mc_uuid"] == "uuid-link-1"
    assert link["status"] == "approved"
    member.add_roles.assert_awaited_once_with(player_role, reason="MC bridge role sync")
    member.edit.assert_awaited_once_with(nick="CatPlayer | szarkan", reason="MC bridge nickname sync")
    assert "Барьер снят" in msg.channel.send.await_args.args[0]


# ───────────────────────── zbt_application flow ─────────────────────────


async def test_onboarding_zbt_application_and_staff_approve(tmp_path):
    db_path = tmp_path / "db.sqlite"
    await dbInit(db_path)

    player_role = MagicMock(id=Roles.player)
    applicant = _make_member(2002, name="kitty")
    staff = _make_member(9009, name="AdminCat", role_ids=[Roles.admin])
    guild = _make_guild(applicant, roles_by_id={Roles.player: player_role})

    app_channel = MagicMock(id=55555)
    sent_card_msg = MagicMock(id=77777)
    app_channel.send = AsyncMock(return_value=sent_card_msg)

    dm_user = MagicMock()
    dm_user.send = AsyncMock()

    bot = MagicMock()
    bot.get_guild.return_value = guild
    bot.get_channel.return_value = app_channel
    bot.get_user.return_value = dm_user

    bridge = MagicMock(enabled=True)
    bridge.claim_code = AsyncMock(return_value={
        "ok": True,
        "mc_uuid": "uuid-zbt-1",
        "mc_nick": "NewKitty",
        "groups": ["default"],
    })
    bridge.approve = AsyncMock(return_value={"ok": True, "was_online": True, "unlocked": True})

    cog = McBridgeCog(bot, bridge=bridge, db_path=db_path, onboarding_mode="zbt_application")

    # 1. Игрок вводит 4-значный код в ЛС
    dm_msg = _make_dm_message(2002, "1357", name="kitty")
    await cog.on_dm_code(dm_msg)

    bridge.approve.assert_not_awaited()
    pending_link = await get_link_by_uuid(db_path, "uuid-zbt-1")
    assert pending_link["status"] == "pending"

    # 2. Нажимает «Заполнить заявку на ЗБТ» → открывается Modal
    open_inter = MagicMock()
    open_inter.author = applicant
    open_inter.component.custom_id = "MC_ZBT_OPEN:uuid-zbt-1"
    open_inter.response.send_modal = AsyncMock()
    await cog.on_mc_bridge_button(open_inter)
    open_inter.response.send_modal.assert_awaited_once()

    # 3. Отправляет Modal → запись в zbt_applications + карточка в канал заявок
    modal_inter = MagicMock()
    modal_inter.author = applicant
    modal_inter.custom_id = "MC_ZBT_SUBMIT:uuid-zbt-1"
    modal_inter.text_values = {
        "about": "18, строю замки",
        "source": "От друга",
        "expectations": "Ламповой игры",
    }
    modal_inter.response.send_message = AsyncMock()
    await cog.on_zbt_modal_submit(modal_inter)

    app_channel.send.assert_awaited_once()
    zbt_app = await get_zbt_application(db_path, 1)
    assert zbt_app is not None
    assert zbt_app["status"] == "pending"
    assert zbt_app["message_id"] == 77777
    assert json.loads(zbt_app["answers_json"])["source"] == "От друга"

    # 4. Обычный игрок не может нажать «Принять»
    non_staff_inter = MagicMock()
    non_staff_inter.author = applicant
    non_staff_inter.component.custom_id = "MC_ZBT_APPROVE:1"
    non_staff_inter.response.send_message = AsyncMock()
    await cog.on_mc_bridge_button(non_staff_inter)
    non_staff_inter.response.send_message.assert_awaited_once()
    assert (await get_zbt_application(db_path, 1))["status"] == "pending"

    # 5. Админ нажимает «Принять» → approve + mc_links='approved' + роль + ЛС
    card_embed = disnake.Embed(title="Заявка на ЗБТ #1")
    approve_inter = MagicMock()
    approve_inter.author = staff
    approve_inter.component.custom_id = "MC_ZBT_APPROVE:1"
    approve_inter.message = MagicMock(embeds=[card_embed])
    approve_inter.response.edit_message = AsyncMock()
    approve_inter.response.send_message = AsyncMock()
    await cog.on_mc_bridge_button(approve_inter)

    bridge.approve.assert_awaited_once()
    approved_link = await get_link_by_uuid(db_path, "uuid-zbt-1")
    assert approved_link["status"] == "approved"
    assert approved_link["approved_by"] == 9009
    assert (await get_zbt_application(db_path, 1))["status"] == "approved"
    member_roles_call = applicant.add_roles.await_args.args[0]
    assert member_roles_call is player_role
    dm_user.send.assert_awaited_once()
    approve_inter.response.edit_message.assert_awaited_once()

    uuids, links = await get_approved_state(db_path)
    assert uuids == ["uuid-zbt-1"]
    assert links == {"uuid-zbt-1": "2002"}


# ───────────────────────── WS Events ─────────────────────────


async def test_ws_events_chat_informator_dm_and_role_sync(tmp_path):
    db_path = tmp_path / "db.sqlite"
    await dbInit(db_path)
    await upsert_link(
        db_path,
        mc_uuid="uuid-ev-1",
        mc_nick="VeryLongMinecraftNick",
        discord_id=3003,
        discord_name="OwnerWithLongDiscordName",
        status="approved",
    )

    kplus_role = MagicMock(id=Roles.kotikplus)
    player_role = MagicMock(id=Roles.player)
    member = _make_member(3003, name="OwnerWithLongDiscordName", role_ids=[Roles.player])
    # Симулируем владельца гильдии: смена ника бросает Forbidden
    http_resp = MagicMock(status=403, reason="Forbidden")
    member.edit = AsyncMock(side_effect=disnake.Forbidden(http_resp, "Missing Permissions"))

    guild = _make_guild(member, roles_by_id={Roles.kotikplus: kplus_role, Roles.player: player_role})
    out_channel = MagicMock()
    out_channel.send = AsyncMock()
    dm_user = MagicMock()
    dm_user.send = AsyncMock()

    bot = MagicMock()
    bot.get_guild.return_value = guild
    bot.get_channel.return_value = out_channel
    bot.get_user.return_value = dm_user

    bridge = MagicMock(enabled=True)
    cog = McBridgeCog(bot, bridge=bridge, db_path=db_path, chat_webhook_url="")

    # 1. chat (без вебхука)
    await cog.handle_event({
        "type": "chat",
        "payload": {"mc_uuid": "uuid-ev-1", "mc_nick": "Cat", "message": "Мяу @everyone"},
    })
    assert out_channel.send.await_count == 1
    assert "**Cat**: Мяу @everyone" in out_channel.send.await_args.args[0]

    # 2. informator с show_head=true → 3D-голова vzge.me/face/512/...?y=-40
    await cog.handle_event({
        "type": "informator",
        "payload": {
            "channel": "punishments",
            "title": "Бан",
            "description": "Нарушение",
            "color": "#ff3333",
            "mc_uuid": "uuid-ev-1",
            "show_head": True,
            "footer": "CatCraftCore",
        },
    })
    sent_embed = out_channel.send.await_args.kwargs["embed"]
    assert sent_embed.title == "Бан"
    assert sent_embed.thumbnail.url == "https://vzge.me/face/512/uuid-ev-1?y=-40"
    assert sent_embed.footer.text == "CatCraftCore"

    # 3. dm → ищет discord_id в mc_links
    await cog.handle_event({
        "type": "dm",
        "payload": {"mc_uuid": "uuid-ev-1", "title": "Внимание", "description": "Привет!"},
    })
    dm_user.send.assert_awaited_once()
    assert dm_user.send.await_args.kwargs["embed"].title == "Внимание"

    # 4. role_sync: выдаёт kplus, снимает default, режет ник до 32 и глотает Forbidden
    await cog.handle_event({
        "type": "role_sync",
        "payload": {
            "mc_uuid": "uuid-ev-1",
            "mc_nick": "VeryLongMinecraftNick",
            "groups": ["kplus"],
            "primary_group": "kplus",
        },
    })
    member.add_roles.assert_awaited_once_with(kplus_role, reason="MC bridge role sync")
    member.remove_roles.assert_awaited_once_with(player_role, reason="MC bridge role sync")
    attempted_nick = member.edit.await_args.kwargs["nick"]
    assert len(attempted_nick) == 32
    assert attempted_nick.startswith("VeryLongMinecraftNick | ")


# ───────────────────────── !пинг and /rcon via mc_bridge ─────────────────────────


async def test_ping_uses_mc_bridge_without_rcon(monkeypatch):
    import bot.handlers.ping_tab as ping_tab_mod

    monkeypatch.setattr(ping_tab_mod, "_snapshot", None)
    monkeypatch.setattr(ping_tab_mod, "_failure_at", None)
    monkeypatch.setattr(ping_tab_mod, "SERVER_CLOSED", True)

    async def explode(*args, **kwargs):
        raise AssertionError("RCON не должен вызываться, когда активен mc_bridge")

    monkeypatch.setattr(ping_tab_mod, "rcon_exec_many", explode)

    bridge = MagicMock(enabled=True)
    bridge.get_status = AsyncMock(return_value={
        "ok": True,
        "online": True,
        "players": ["Zed", "Alice"],
        "online_count": 2,
        "tps": [19.8, 19.9, 20.0],
    })

    bot = SimpleNamespace(mc_bridge=bridge)
    cog = PingTab(bot)

    ctx = MagicMock()
    ctx.reply = AsyncMock()
    typing_cm = MagicMock()
    typing_cm.__aenter__ = AsyncMock(return_value=None)
    typing_cm.__aexit__ = AsyncMock(return_value=None)
    ctx.typing.return_value = typing_cm

    await PingTab.pingPlayers.callback(cog, ctx, mode="текст")

    bridge.get_status.assert_awaited_once()
    ctx.reply.assert_awaited_once()
    container = ctx.reply.await_args.kwargs["components"]
    rendered = " ".join(getattr(child, "content", "") for child in container.children)
    assert "2 игрока" in rendered
    assert "Alice" in rendered and "Zed" in rendered
    assert "19.8" in rendered


async def test_rcon_slash_uses_mc_bridge():
    bridge = MagicMock(enabled=True)
    bridge.exec_command = AsyncMock(return_value={"ok": True, "output": "TPS: 20.0"})
    bot = SimpleNamespace(mc_bridge=bridge)
    cog = RCONHandler(bot)

    inter = MagicMock()
    inter.author = SimpleNamespace(id=531208170098655233, display_name="szarkan")
    inter.response.defer = AsyncMock()
    inter.edit_original_response = AsyncMock()
    inter.send = AsyncMock()

    await RCONHandler.rconCommand.callback(cog, inter, command="tps")

    bridge.exec_command.assert_awaited_once_with("tps", 531208170098655233, "szarkan")
    inter.edit_original_response.assert_awaited_once()
    container = inter.edit_original_response.await_args.kwargs["components"]
    rendered = " ".join(getattr(child, "content", "") for child in container.children)
    assert "TPS: 20.0" in rendered
