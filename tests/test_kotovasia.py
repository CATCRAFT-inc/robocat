"""Тесты Discord-Котовасии на чистых Components v2 с общей SQLite-БД с Telegram."""

from __future__ import annotations

import ast
import asyncio
import pathlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import disnake
import pytest

from bot.cat_art import COATS, SKIES, Look
from bot.discord_config import Guilds
from bot.handlers import kotovasia as kv
from bot.handlers.kotovasia import (
    DUEL_TTL,
    MIN_TAIL,
    DuelStakeModal,
    Kotovasia,
    SyncCodeModal,
    _balance_bidi,
    _plain_name,
    _safe_name,
    count,
)
from bot.kotovasia_store import KotovasiaStore, ds_main_guild_id, tg_main_chat_id
from bot.utils import AnsweringModal, component_text


# ─────────────────────────── helpers ───────────────────────────

def _user(uid: int, name: str = "Котик", *, bot: bool = False):
    return SimpleNamespace(id=uid, display_name=name, name=name, bot=bot)


def _ctx(user, *, guild_id: int | None = Guilds.main, channel_id: int = 1138425079483609220):
    guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
    channel = MagicMock(spec=disnake.TextChannel if guild_id is not None else disnake.DMChannel)
    channel.id = channel_id
    sent_msg = MagicMock()
    sent_msg.id = 900001
    sent_msg.edit = AsyncMock()
    ctx = MagicMock()
    ctx.author = user
    ctx.guild = guild
    ctx.channel = channel
    ctx.message = MagicMock()
    ctx.message.delete = AsyncMock()
    ctx.reply = AsyncMock(return_value=sent_msg)
    ctx.send = AsyncMock(return_value=sent_msg)
    return ctx


def _inter(
    user,
    *,
    custom_id: str = "",
    guild_id: int | None = Guilds.main,
    channel_id: int = 1138425079483609220,
    text_values: dict[str, str] | None = None,
):
    guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
    channel = SimpleNamespace(id=channel_id)
    inter = MagicMock()
    inter.author = user
    inter.user = user
    inter.guild = guild
    inter.guild_id = guild_id
    inter.channel = channel
    inter.component = SimpleNamespace(custom_id=custom_id)
    inter.text_values = text_values or {}
    inter.response = MagicMock()
    inter.response.send_message = AsyncMock()
    inter.response.edit_message = AsyncMock()
    inter.response.defer = AsyncMock()
    inter.response.send_modal = AsyncMock()
    inter.followup = MagicMock()
    inter.followup.send = AsyncMock()
    orig_msg = MagicMock()
    orig_msg.id = 800001
    orig_msg.edit = AsyncMock()
    inter.original_response = AsyncMock(return_value=orig_msg)
    inter.edit_original_response = AsyncMock(return_value=orig_msg)
    inter.message = MagicMock()
    inter.message.id = 800001
    inter.message.edit = AsyncMock()
    return inter


def _assert_v2_only(kwargs: dict) -> disnake.ui.Container:
    """Строгий контракт Components v2: никаких content/embed/embeds и только Container."""
    assert "content" not in kwargs or kwargs["content"] is None
    assert "embed" not in kwargs
    assert "embeds" not in kwargs
    assert kwargs.get("allowed_mentions") is not None
    am = kwargs["allowed_mentions"]
    assert am.everyone is False and am.users is False and am.roles is False
    comps = kwargs.get("components")
    assert isinstance(comps, list) and len(comps) == 1
    assert isinstance(comps[0], disnake.ui.Container)
    # Сериализация disnake должна проходить без ошибок
    payload = comps[0].to_component_dict()
    assert payload["type"] == 17
    return comps[0]


def _collect_buttons(container: disnake.ui.Container) -> list[disnake.ui.Button]:
    buttons: list[disnake.ui.Button] = []
    for child in container.children:
        if isinstance(child, disnake.ui.ActionRow):
            for item in child.children:
                if isinstance(item, disnake.ui.Button):
                    buttons.append(item)
    return buttons


def _make_cog(tmp_path, monkeypatch) -> tuple[Kotovasia, KotovasiaStore]:
    db_path = tmp_path / "kotovasia.sqlite"
    monkeypatch.setenv("KOTOVASIA_DB_PATH", str(db_path))
    monkeypatch.setenv("TG_BOT_USERNAME", "testcatbot")
    store = KotovasiaStore(db_path)
    cog = Kotovasia(MagicMock(), store=store)
    return cog, store


# ─────────────────────────── invariants ───────────────────────────

def test_no_embed_and_no_on_message_and_not_guest_cog():
    from bot.bot import GUEST_COGS

    assert "Kotovasia" not in GUEST_COGS
    assert not any(ev == "on_message" for ev, _ in Kotovasia.__cog_listeners__)
    assert any(ev == "on_button_click" for ev, _ in Kotovasia.__cog_listeners__)
    assert issubclass(DuelStakeModal, AnsweringModal)
    assert issubclass(SyncCodeModal, AnsweringModal)

    src_path = pathlib.Path(__file__).resolve().parents[1] / "bot" / "handlers" / "kotovasia.py"
    src = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "Embed":
            raise AssertionError("В bot/handlers/kotovasia.py запрещён disnake.Embed!")
        if isinstance(node, ast.Name) and node.id == "Embed":
            raise AssertionError("В bot/handlers/kotovasia.py запрещён Embed!")


def test_slash_commands_have_russian_localizations():
    expected = {
        "cat": "кот",
        "tail": "хвост",
        "top": "топ",
        "duel": "дуэль",
        "catsync": "котосинк",
    }
    found = {}
    for cmd in Kotovasia.__cog_app_commands__:
        body = cmd.body.to_dict()
        found[body["name"]] = (body.get("name_localizations") or {}).get("ru")
    assert found == expected


def test_bidi_and_markdown_escaping():
    # RLO без закрытия не должен утекать
    evil = "\u202eСуперКот"
    safe = _safe_name(evil)
    assert safe.startswith("\u200e\u2068") and safe.endswith("\u2069\u200e")
    assert "\u202c" in safe  # закрыт PDF

    # Лишние PDI/PDF отбрасываются
    balanced, needs = _balance_bidi("abc\u2069\u202c")
    assert needs is True
    assert balanced == "abc"

    # ZWJ-эмодзи не ломаются
    cat_emoji = "🐈\u200d⬛"
    assert _safe_name(cat_emoji) == cat_emoji
    assert _plain_name(cat_emoji) == cat_emoji

    # Пустое/только bidi → «Без имени»
    assert _safe_name("\u202e\u200f   ") == "Без имени"
    assert _plain_name("\u202e\u200f   ") == "Без имени"

    # Markdown экранируется, переносы строк схлопываются
    md = _safe_name("**Ник** _с_\n> цитатой `код`")
    assert "\\*\\*" in md
    assert "\\_" in md
    assert "\n" not in md

    assert count(1, "день", "дня", "дней") == "1 день"
    assert count(2, "день", "дня", "дней") == "2 дня"
    assert count(11, "день", "дня", "дней") == "11 дней"
    assert count(21, "дуэль", "дуэли", "дуэлей") == "21 дуэль"
    assert count(14, "дуэль", "дуэли", "дуэлей") == "14 дуэлей"


# ─────────────────────────── profile / grow / top ───────────────────────────

@pytest.mark.asyncio
async def test_profile_v2_dynamic_colour_and_legacy_unknown_cm(tmp_path, monkeypatch):
    cog, store = _make_cog(tmp_path, monkeypatch)
    u = _user(101, "Барсик")
    day_str = kv.today()
    look = Look(head=0, face=14, coat=3, pattern="plain", sky=2)
    store.put_cat_for_tests(
        "discord",
        str(Guilds.main),
        str(u.id),
        {
            "name": u.display_name,
            "tail": 15,
            "day": day_str,
            "born": day_str,
            "wins": 4,
            "losses": 2,
            "look": look._asdict(),
            # won_cm / lost_cm отсутствуют → «нет данных»
        },
        day_str,
    )

    ctx = _ctx(u)
    await Kotovasia.profile_cmd.callback(cog, ctx)
    kwargs = ctx.reply.await_args.kwargs
    container = _assert_v2_only(kwargs)
    assert container.accent_colour == disnake.Colour.from_hex("#" + COATS[3][0])
    assert kwargs["file"].filename == "cat.png"
    assert any(isinstance(c, disnake.ui.MediaGallery) for c in container.children)

    text = component_text([container])
    assert "Барсик" in text
    assert "15 см" in text
    assert "нет данных" in text
    assert "Спит" in text
    buttons = _collect_buttons(container)
    assert [b.custom_id for b in buttons] == [
        f"kv:grow:{u.id}",
        f"kv:duel_modal:{u.id}",
        "kv:top",
        "kv:sync",
    ]
    assert buttons[0].style == disnake.ButtonStyle.secondary

    # Slash /cat для того же юзера
    inter = _inter(u)
    await Kotovasia.cat_slash.callback(cog, inter, member=None)
    inter.response.defer.assert_awaited_once()
    s_kwargs = inter.edit_original_response.await_args.kwargs
    _assert_v2_only(s_kwargs)
    assert s_kwargs["file"].filename == "cat.png"

    # Бот не имеет кота
    bot_ctx = _ctx(u)
    await Kotovasia.profile_cmd.callback(cog, bot_ctx, member=_user(999, "Робо", bot=True))
    bot_container = _assert_v2_only(bot_ctx.reply.await_args.kwargs)
    assert "У ботов своих котов нет" in component_text([bot_container])


@pytest.mark.asyncio
async def test_grow_crit_normal_fumble_and_daily_lock(tmp_path, monkeypatch):
    cog, store = _make_cog(tmp_path, monkeypatch)

    # Крит (+20)
    monkeypatch.setattr(kv, "roll", lambda: (20, "🌟 КРИТ"))
    u1 = _user(201, "Критик")
    ctx1 = _ctx(u1)
    await Kotovasia.grow_cmd.callback(cog, ctx1)
    kw1 = ctx1.reply.await_args.kwargs
    c1 = _assert_v2_only(kw1)
    assert c1.accent_colour == disnake.Colour.from_hex("#fee75c")
    assert any(isinstance(c, disnake.ui.Section) for c in c1.children)
    assert "1 → **21 см** (+20)" in component_text([c1])

    # Повторный рост в тот же день → спит, цвет неба
    cat1 = store.get_cat("discord", str(Guilds.main), str(u1.id))
    assert cat1 is not None
    sky_hex = "#" + SKIES[cat1["look"]["sky"]][0]
    ctx1_again = _ctx(u1)
    await Kotovasia.grow_cmd.callback(cog, ctx1_again)
    c1_again = _assert_v2_only(ctx1_again.reply.await_args.kwargs)
    assert c1_again.accent_colour == disnake.Colour.from_hex(sky_hex)
    assert "уже нарастил сегодня и теперь спит" in component_text([c1_again])

    # Slash /tail когда уже спал → ephemeral=True
    tail_inter = _inter(u1)
    await Kotovasia.tail_slash.callback(cog, tail_inter)
    assert tail_inter.response.send_message.await_args.kwargs["ephemeral"] is True

    # Обычный рост (+3)
    monkeypatch.setattr(kv, "roll", lambda: (3, "Норм"))
    u2 = _user(202, "Нормик")
    ctx2 = _ctx(u2)
    await Kotovasia.grow_cmd.callback(cog, ctx2)
    c2 = _assert_v2_only(ctx2.reply.await_args.kwargs)
    assert c2.accent_colour == disnake.Colour.from_hex("#57f287")

    # Провал (-5 при хвосте 1 → остаётся 1 см)
    monkeypatch.setattr(kv, "roll", lambda: (-5, "💀 ЕНОТ"))
    u3 = _user(203, "Невезучий")
    ctx3 = _ctx(u3)
    await Kotovasia.grow_cmd.callback(cog, ctx3)
    c3 = _assert_v2_only(ctx3.reply.await_args.kwargs)
    assert c3.accent_colour == disnake.Colour.from_hex("#ed4245")
    assert "последний сантиметр уцелел" in component_text([c3])
    assert store.get_cat("discord", str(Guilds.main), str(u3.id))["tail"] == MIN_TAIL


@pytest.mark.asyncio
async def test_profile_buttons_ownership_and_top_refresh(tmp_path, monkeypatch):
    cog, store = _make_cog(tmp_path, monkeypatch)
    owner = _user(301, "Хозяин")
    stranger = _user(302, "Чужой")

    # Чужой жмёт kv:grow:<owner_id> → отказ ephemeral
    bad_grow = _inter(stranger, custom_id=f"kv:grow:{owner.id}")
    await cog.on_button_click(bad_grow)
    assert bad_grow.response.send_message.await_args.kwargs["ephemeral"] is True
    assert "другого игрока" in component_text(bad_grow.response.send_message.await_args.kwargs["components"])

    # Чужой жмёт kv:duel_modal:<owner_id> → отказ ephemeral, модалка не открывается
    bad_duel = _inter(stranger, custom_id=f"kv:duel_modal:{owner.id}")
    await cog.on_button_click(bad_duel)
    bad_duel.response.send_modal.assert_not_awaited()
    assert bad_duel.response.send_message.await_args.kwargs["ephemeral"] is True

    # Владелец жмёт kv:duel_modal:<owner_id> → открывается DuelStakeModal
    ok_duel = _inter(owner, custom_id=f"kv:duel_modal:{owner.id}")
    await cog.on_button_click(ok_duel)
    ok_duel.response.send_modal.assert_awaited_once()
    assert isinstance(ok_duel.response.send_modal.await_args.args[0], DuelStakeModal)

    # Топ пустой
    empty_ctx = _ctx(owner)
    await Kotovasia.top_cmd.callback(cog, empty_ctx)
    empty_c = _assert_v2_only(empty_ctx.reply.await_args.kwargs)
    assert "Хвостов пока нет ни одного" in component_text([empty_c])

    # Наполняем 12 котов; автор на 12 месте
    day_str = kv.today()
    for i in range(1, 13):
        store.put_cat_for_tests(
            "discord",
            str(Guilds.main),
            str(400 + i),
            {
                "name": f"Кот{i}",
                "tail": 100 - i,
                "day": "",
                "born": day_str,
                "look": Look(0, 14, i % len(COATS), "plain", 0)._asdict(),
            },
            day_str,
        )

    # Кнопка kv:top из профиля → ephemeral=True
    top_btn = _inter(_user(412, "Кот12"), custom_id="kv:top")
    await cog.on_button_click(top_btn)
    t_kw = top_btn.response.send_message.await_args.kwargs
    assert t_kw["ephemeral"] is True
    t_c = _assert_v2_only(t_kw)
    t_txt = component_text([t_c])
    assert "🥇" in t_txt and "🥈" in t_txt and "🥉" in t_txt
    assert "…\n12. Кот12" in t_txt
    assert "Всего котов на сервере: 12" in t_txt

    # kv:top_refresh → edit_message in-place
    ref_btn = _inter(_user(401, "Кот1"), custom_id="kv:top_refresh")
    await cog.on_button_click(ref_btn)
    ref_kw = ref_btn.response.edit_message.await_args.kwargs
    _assert_v2_only(ref_kw)

    # kv:my_cat → обязан делать defer(with_message=True, ephemeral=True),
    # иначе на MessageInteraction disnake шлёт DEFERRED_MESSAGE_UPDATE и
    # edit_original_response перезапишет само сообщение топа!
    my_btn = _inter(_user(401, "Кот1"), custom_id="kv:my_cat")
    await cog.on_button_click(my_btn)
    my_btn.response.defer.assert_awaited_once_with(with_message=True, ephemeral=True)
    _assert_v2_only(my_btn.edit_original_response.await_args.kwargs)


# ─────────────────────────── duels ───────────────────────────

def _seed_cat(store: KotovasiaStore, uid: int, name: str, tail: int, coat: int = 0) -> None:
    day_str = kv.today()
    store.put_cat_for_tests(
        "discord",
        str(Guilds.main),
        str(uid),
        {
            "name": name,
            "tail": tail,
            "day": day_str,
            "born": day_str,
            "look": Look(0, 14, coat, "plain", 0)._asdict(),
        },
        day_str,
    )


@pytest.mark.asyncio
async def test_duel_concurrent_accept_settles_once_and_replaces_image(tmp_path, monkeypatch):
    cog, store = _make_cog(tmp_path, monkeypatch)
    author = _user(501, "Альфа")
    rival1 = _user(502, "Бета")
    rival2 = _user(503, "Гамма")
    _seed_cat(store, author.id, author.display_name, tail=20, coat=1)
    _seed_cat(store, rival1.id, rival1.display_name, tail=20, coat=2)
    _seed_cat(store, rival2.id, rival2.display_name, tail=20, coat=3)

    ctx = _ctx(author)
    await Kotovasia.duel_cmd.callback(cog, ctx, args="5")
    assert len(cog._challenges) == 1
    token = next(iter(cog._challenges))
    d_kw = ctx.send.await_args.kwargs
    d_container = _assert_v2_only(d_kw)
    assert d_kw["file"].filename == "duel.png"
    assert [b.custom_id for b in _collect_buttons(d_container)] == [
        f"kv:accept:{token}",
        f"kv:cancel:{token}",
    ]

    # Второй вызов от того же автора заблокирован
    ctx_dup = _ctx(author)
    await Kotovasia.duel_cmd.callback(cog, ctx_dup, args="5")
    assert len(cog._challenges) == 1
    assert "ещё висит" in component_text(ctx_dup.reply.await_args.kwargs["components"])

    # Принятие самим собой → отказ
    self_btn = _inter(author, custom_id=f"kv:accept:{token}")
    await cog.on_button_click(self_btn)
    assert self_btn.response.send_message.await_args.kwargs["ephemeral"] is True
    assert "Сам с собой" in component_text(self_btn.response.send_message.await_args.kwargs["components"])

    # Одновременное нажатие двух соперников → бой должен рассчитаться ровно 1 раз
    b1 = _inter(rival1, custom_id=f"kv:accept:{token}")
    b2 = _inter(rival2, custom_id=f"kv:accept:{token}")
    await asyncio.gather(cog.on_button_click(b1), cog.on_button_click(b2))

    assert len(cog._challenges) == 0
    edited = [b for b in (b1, b2) if b.message.edit.await_count == 1]
    rejected = [b for b in (b1, b2) if b.response.send_message.await_count == 1]
    assert len(edited) == 1 and len(rejected) == 1
    edit_kw = edited[0].message.edit.await_args.kwargs
    res_c = _assert_v2_only(edit_kw)
    assert edit_kw["attachments"] == []
    assert edit_kw["file"].filename == "result.png"
    assert any(isinstance(c, disnake.ui.MediaGallery) for c in res_c.children)
    # Сумма хвостов сохраняется (20 + 20 + 20 = 60)
    total = sum(
        store.get_cat("discord", str(Guilds.main), str(uid))["tail"]
        for uid in (author.id, rival1.id, rival2.id)
    )
    assert total == 60
    cog.cog_unload()


@pytest.mark.asyncio
async def test_duel_cancel_poor_fallback_and_expiry(tmp_path, monkeypatch):
    cog, store = _make_cog(tmp_path, monkeypatch)
    author = _user(601, "Автор")
    other = _user(602, "Чужой")
    poor = _user(603, "Бомж")
    _seed_cat(store, author.id, author.display_name, tail=10)
    _seed_cat(store, other.id, other.display_name, tail=10)
    _seed_cat(store, poor.id, poor.display_name, tail=2)

    # Открываем вызов через DuelStakeModal
    modal = DuelStakeModal(cog, author.id)
    m_inter = _inter(author, text_values={"stake": "5"})
    await modal.callback(m_inter)
    assert len(cog._challenges) == 1
    token = next(iter(cog._challenges))
    _assert_v2_only(m_inter.response.send_message.await_args.kwargs)

    # Нищий соперник не проходит
    poor_btn = _inter(poor, custom_id=f"kv:accept:{token}")
    await cog.on_button_click(poor_btn)
    assert poor_btn.response.send_message.await_args.kwargs["ephemeral"] is True
    assert token in cog._challenges

    # Чужой не может отменить
    bad_cancel = _inter(other, custom_id=f"kv:cancel:{token}")
    await cog.on_button_click(bad_cancel)
    assert bad_cancel.response.send_message.await_args.kwargs["ephemeral"] is True
    assert token in cog._challenges

    # Автор отменяет
    ok_cancel = _inter(author, custom_id=f"kv:cancel:{token}")
    await cog.on_button_click(ok_cancel)
    assert token not in cog._challenges
    cancel_kw = ok_cancel.response.edit_message.await_args.kwargs
    assert cancel_kw["attachments"] == []
    assert "отменён" in component_text([_assert_v2_only(cancel_kw)])

    # Fallback при падении render_result
    monkeypatch.setattr(kv, "render_result", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    ctx2 = _ctx(author)
    await Kotovasia.duel_cmd.callback(cog, ctx2, args="5")
    token2 = next(iter(cog._challenges))
    accept2 = _inter(other, custom_id=f"kv:accept:{token2}")
    await cog.on_button_click(accept2)
    fb_kw = accept2.message.edit.await_args.kwargs
    fb_c = _assert_v2_only(fb_kw)
    assert "file" not in fb_kw
    assert fb_kw["attachments"] == []
    assert not any(isinstance(c, disnake.ui.MediaGallery) for c in fb_c.children)

    # author_poor снимает вызов
    ctx3 = _ctx(author)
    await Kotovasia.duel_cmd.callback(cog, ctx3, args="3")
    token3 = next(iter(cog._challenges))
    _seed_cat(store, author.id, author.display_name, tail=2)
    accept3 = _inter(other, custom_id=f"kv:accept:{token3}")
    await cog.on_button_click(accept3)
    assert token3 not in cog._challenges
    assert accept3.response.send_message.await_args.kwargs["ephemeral"] is True
    assert accept3.message.edit.await_count == 1

    # Истечение вызова
    _seed_cat(store, author.id, author.display_name, tail=10)
    monkeypatch.setattr(kv, "DUEL_TTL", 0.01)
    ctx4 = _ctx(author)
    await Kotovasia.duel_cmd.callback(cog, ctx4, args="3")
    sent_msg = ctx4.send.return_value
    await asyncio.sleep(0.05)
    assert len(cog._challenges) == 0
    assert sent_msg.edit.await_count == 1
    assert "истёк" in component_text([_assert_v2_only(sent_msg.edit.await_args.kwargs)])
    monkeypatch.setattr(kv, "DUEL_TTL", DUEL_TTL)
    cog.cog_unload()


# ─────────────────────────── sync TG ↔ DS ───────────────────────────

@pytest.mark.asyncio
async def test_sync_panel_deeplink_code_conflict_and_unlink(tmp_path, monkeypatch):
    cog, store = _make_cog(tmp_path, monkeypatch)
    tg_scope = tg_main_chat_id()
    ds_scope = ds_main_guild_id()
    day_str = kv.today()
    user = _user(701, "Синкер")

    # 1) !синк без аргументов НЕ светит код и даёт кнопку
    sync_ctx = _ctx(user)
    await Kotovasia.sync_cmd.callback(cog, sync_ctx)
    s_c = _assert_v2_only(sync_ctx.reply.await_args.kwargs)
    assert [b.custom_id for b in _collect_buttons(s_c)] == ["kv:sync"]

    # 2) /catsync без кода → ephemeral с диплинком и кодом (предпочитает kv_meta['tg_bot_username'])
    store.set_meta("tg_bot_username", "live_meta_bot")
    panel_inter = _inter(user)
    await Kotovasia.catsync_slash.callback(cog, panel_inter, code=None)
    p_kw = panel_inter.response.send_message.await_args.kwargs
    assert p_kw["ephemeral"] is True
    p_c = _assert_v2_only(p_kw)
    p_text = component_text([p_c])
    assert "@live_meta_bot" in p_text
    assert "/sync " in p_text
    btns = _collect_buttons(p_c)
    assert btns[0].style == disnake.ButtonStyle.link
    assert btns[0].url.startswith("https://t.me/live_meta_bot?start=sync_")
    assert btns[1].custom_id == "kv:sync_enter"

    # 3) Конфликт: есть разные коты и в TG (уже рос сегодня!), и в DS (ещё не рос)
    store.put_cat_for_tests(
        "tg",
        tg_scope,
        "99001",
        {
            "name": "TGКот",
            "tail": 42,
            "day": day_str,
            "born": day_str,
            "wins": 5,
            "losses": 1,
            "won_cm": 30,
            "lost_cm": 5,
            "look": Look(0, 14, 4, "tabby", 1)._asdict(),
        },
        day_str,
    )
    store.put_cat_for_tests(
        "discord",
        ds_scope,
        str(user.id),
        {
            "name": user.display_name,
            "tail": 11,
            "day": "",
            "born": day_str,
            "wins": 1,
            "losses": 0,
            "won_cm": 4,
            "lost_cm": 0,
            "look": Look(1, 15, 5, "plain", 2)._asdict(),
        },
        day_str,
    )

    tg_tok = store.create_sync_token("tg", tg_scope, "99001", "TGКот")
    assert tg_tok.status == "ok"

    # Публичный !синк <код>: удаляет сообщение, НЕ светит код и НЕ показывает кнопки конфликта
    pub_ctx = _ctx(user)
    await Kotovasia.sync_cmd.callback(cog, pub_ctx, code=tg_tok.code)
    pub_ctx.message.delete.assert_awaited_once()
    pub_c = _assert_v2_only(pub_ctx.send.await_args.kwargs)
    assert tg_tok.code not in component_text([pub_c])
    assert all(not (b.custom_id or "").startswith("kv:sync_keep:") for b in _collect_buttons(pub_c))

    # Через SyncCodeModal → ephemeral сравнение с 3 кнопками
    s_modal = SyncCodeModal(cog)
    m_inter = _inter(user, text_values={"code": tg_tok.code})
    await s_modal.callback(m_inter)
    m_kw = m_inter.response.send_message.await_args.kwargs
    assert m_kw["ephemeral"] is True
    m_c = _assert_v2_only(m_kw)
    m_txt = component_text([m_c])
    assert "42 см" in m_txt and "11 см" in m_txt
    keep_btns = _collect_buttons(m_c)
    assert [b.custom_id for b in keep_btns] == [
        f"kv:sync_keep:tg:{tg_tok.token}",
        f"kv:sync_keep:discord:{tg_tok.token}",
        f"kv:sync_keep:cancel:{tg_tok.token}",
    ]

    # Выбираем Discord, но дневной замок из TG ОБЯЗАН сохраниться (анти-дюп!)
    choose_ds = _inter(user, custom_id=f"kv:sync_keep:discord:{tg_tok.token}")
    await cog.on_button_click(choose_ds)
    _assert_v2_only(choose_ds.response.edit_message.await_args.kwargs)
    linked_ds = store.get_cat("discord", ds_scope, str(user.id))
    linked_tg = store.get_cat("tg", tg_scope, "99001")
    assert linked_ds["id"] == linked_tg["id"]
    assert linked_ds["tail"] == 11
    assert linked_ds["day"] == day_str  # анти-дюп: замок из TG перешёл!

    # Повторное открытие /catsync показывает статус «связан» + кнопку kv:unlink
    linked_panel = _inter(user)
    await Kotovasia.catsync_slash.callback(cog, linked_panel, code=None)
    lp_kw = linked_panel.response.send_message.await_args.kwargs
    assert lp_kw["ephemeral"] is True
    lp_c = _assert_v2_only(lp_kw)
    assert "синхронизирован" in component_text([lp_c])
    assert [b.custom_id for b in _collect_buttons(lp_c)] == ["kv:unlink"]

    # Отвязка клонирует состояние с дневным замком
    unlink_btn = _inter(user, custom_id="kv:unlink")
    await cog.on_button_click(unlink_btn)
    _assert_v2_only(unlink_btn.response.edit_message.await_args.kwargs)
    after_ds = store.get_cat("discord", ds_scope, str(user.id))
    after_tg = store.get_cat("tg", tg_scope, "99001")
    assert after_ds["id"] != after_tg["id"]
    assert after_ds["tail"] == after_tg["tail"] == 11
    assert after_ds["day"] == after_tg["day"] == day_str


# ─────────────────────────── DM & mentions ───────────────────────────

@pytest.mark.asyncio
async def test_dm_hints_and_ping_protection(tmp_path, monkeypatch):
    cog, _ = _make_cog(tmp_path, monkeypatch)
    u = _user(801, "@everyone <@&12345> \u202eКот")
    dm_ctx = _ctx(u, guild_id=None)

    await Kotovasia.profile_cmd.callback(cog, dm_ctx)
    _assert_v2_only(dm_ctx.reply.await_args.kwargs)
    await Kotovasia.grow_cmd.callback(cog, dm_ctx)
    _assert_v2_only(dm_ctx.reply.await_args.kwargs)
    await Kotovasia.top_cmd.callback(cog, dm_ctx)
    _assert_v2_only(dm_ctx.reply.await_args.kwargs)
    await Kotovasia.duel_cmd.callback(cog, dm_ctx, args="5")
    _assert_v2_only(dm_ctx.reply.await_args.kwargs)
    await Kotovasia.sync_cmd.callback(cog, dm_ctx)
    _assert_v2_only(dm_ctx.reply.await_args.kwargs)

    # На главном сервере AllowedMentions.none() защищает от @everyone
    home_ctx = _ctx(u, guild_id=Guilds.main)
    await Kotovasia.profile_cmd.callback(cog, home_ctx)
    kw = home_ctx.reply.await_args.kwargs
    c = _assert_v2_only(kw)
    assert kw["allowed_mentions"].everyone is False
    assert kw["allowed_mentions"].roles is False
    assert kw["allowed_mentions"].users is False
    assert "\u202c" in component_text([c])
    assert "\u200e\u2068" in component_text([c])

    # Чужие custom_id игнорируются без ответа
    foreign_btn = _inter(u, custom_id="OTHER_COG:btn")
    await cog.on_button_click(foreign_btn)
    foreign_btn.response.send_message.assert_not_awaited()
    foreign_btn.response.edit_message.assert_not_awaited()
