"""Котовасия — Discord-ког на чистых Components v2 с общей SQLite-БД с Telegram.

Один кот на игрока на весь главный сервер Кошкокрафт (`platform="discord"`,
`scope_id=str(guild.id)`). Вся БД и рендер Pillow вынесены в `asyncio.to_thread`,
чтобы не блокировать event loop. Строго без `disnake.Embed` и без `on_message`.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import random
import secrets
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

import disnake
from disnake.ext import commands

from bot.cat_art import COATS, SKIES, Look, render, render_result
from bot.discord_config import Guilds
from bot.kotovasia_store import (
    MIN_TAIL,
    CatDict,
    KotovasiaStore,
    LeaderboardResult,
    SyncRedeemResult,
)
from bot.utils import AnsweringModal

logger = logging.getLogger("robocat.kotovasia")

MSK = timezone(timedelta(hours=3))
DUEL_TTL = 600.0
MAX_STAKE_DIGITS = 18
TOP_SIZE = 10
MEDALS = ("🥇", "🥈", "🥉")
NO_MENTIONS = disnake.AllowedMentions.none()

DEFAULT_TG_BOT_USERNAME = "catcraftmcbot"

COLOUR_CRIT = "#fee75c"
COLOUR_GROW = "#57f287"
COLOUR_FUMBLE = "#ed4245"
COLOUR_TOP = "#fee75c"
COLOUR_DUEL = "#ed4245"
COLOUR_BLURPLE = "#5865f2"
COLOUR_SYNC_OK = "#57f287"

GROW_UP = (
    "Кот дорвался до валерьянки.",
    "Кот проспал весь день на солнце.",
    "Кот гонял лазерную точку до утра.",
    "Кот наелся и потянулся так, что хрустнуло.",
    "Кот победил соседского голубя в честном поединке взглядов.",
    "Кот нашёл коробку ровно по себе.",
    "Кот час смотрел в стену. Кажется, он что-то понял.",
    "Кот украл со стола кусок курицы и не был пойман.",
    "Кот залез на шкаф и слез сам, без спасателей.",
    "Кот мурчал на батарее восемь часов подряд.",
    "Кот занял тёплое место на ноутбуке в самый нужный момент.",
    "Кот сбил кружку со стола с идеальной точностью.",
    "Кот поймал бабочку и отпустил. Благородство.",
    "Кот всю ночь топтался по одеялу.",
    "Кота погладили ровно там, где надо.",
    "Кот выиграл спор с холодильником.",
)

GROW_DOWN = (
    "Кот полез в стиралку посмотреть, что там крутится.",
    "Кот сел в дверном проёме не подумав.",
    "Соседская собака оказалась быстрее.",
    "Кот застрял в заборе и вылез не весь.",
    "Кот решил проверить, горячая ли плита.",
    "Кот подрался с котом из подъезда. Проиграл.",
    "Кот сунул хвост в вентилятор. Не спрашивай.",
    "Кота искупали.",
    "Кот всю ночь просидел на сквозняке.",
    "У кота линька.",
    "Кот прищемил хвост дверью. Сам себе.",
    "Кот залез в кактус и требует тишины.",
    "Кот наступил себе на хвост. Дважды.",
    "Кот доверился дивану. Диван оказался с механизмом.",
    "Кот пытался пройти там, где проходит только его голова.",
)

GROW_CRIT = (
    "🌟 Кот нашёл коробку из-под холодильника. ХВОСТ РАСПУШИЛСЯ ДО НЕБЕС.",
    "🌟 Кот съел целую рыбину, которую несли не ему.",
    "🌟 Кот замурчал так, что задрожали стёкла.",
    "🌟 Кот час пролежал на солнечном пятне и вобрал в себя весь свет.",
)

GROW_FUMBLE = (
    "💀 Кот встретил ЕНОТА. Енот был больше.",
    "💀 Кот прыгнул на шкаф, промахнулся, задел люстру, приземлился в цветок.",
    "💀 Кот залез в лежанку к собаке. Собака была дома.",
    "💀 Кот решил, что умеет в паркур. Кот не умеет в паркур.",
)

# 🛑 Рамка «дерутся КОТЫ» не для красоты: ник в русском тексте не склоняется
# («прижал Серёжа к полу») и не имеет рода («победила Аня» / «победил Аня»).
# Слово «кот» и мужское, и в нужном падеже всегда — а ник остаётся приложением
# в именительном. Новую строку писать по тому же образцу.
DUEL_WIN = (
    "Три секунды визга и клок шерсти в воздухе. Победил кот {winner}.",
    "Коты сцепились в один клубок. Из клубка вышел кот {winner}.",
    "Кот {loser} моргнул первым. Так всё и решилось.",
    "Кот {winner} зашёл сверху со шкафа. Кот {loser} даже не понял, откуда.",
    "Дрались до первого «мяу». Мяукнул кот {loser}.",
    "Кот {winner} оказался быстрее ровно на полкогтя.",
    "Кот {loser} отвлёкся на пролетающую муху. Роковая ошибка.",
)

# 🛑 Управляющие символы направления (UAX #9: ALM/LRM/RLM, LRE..RLO, LRI..PDI):
# незакрытый RLI/RLO в нике утекает и разворачивает хвост строки бота
# (ставки, стрелки, баллы). Вместо вырезания балансируем стек (`PDF`/`PDI`) и
# изолируем внешним `LRM+FSI…PDI+LRM`. ZWJ (`\u200d`) не трогаем — на нём
# держатся составные эмодзи вроде `🐈‍⬛`.
_BIDI_ISOLATES = frozenset("\u2066\u2067\u2068")
_BIDI_FORMATS = frozenset("\u202a\u202b\u202d\u202e")
_BIDI_MARKS = frozenset("\u061c\u200e\u200f")
_BIDI_CONTROLS = str.maketrans(
    "", "",
    "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069",
)
_RTL_CLASSES = frozenset({"R", "AL", "AN"})
_MAX_BIDI_DEPTH = 16


def tg_bot_username() -> str:
    return (
        os.getenv("TG_BOT_USERNAME", DEFAULT_TG_BOT_USERNAME).strip().lstrip("@")
        or DEFAULT_TG_BOT_USERNAME
    )


def today() -> str:
    """Сегодняшняя дата по Москве — она же ключ дневного замка."""
    return datetime.now(MSK).date().isoformat()


def until_midnight() -> timedelta:
    now = datetime.now(MSK)
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0) - now


def roll() -> tuple[int, str]:
    """Бросок d20: 20 = крит +15..25, 1 = провал -1..5, 2..19 = +1..5."""
    d20 = random.randint(1, 20)
    if d20 == 20:
        return random.randint(15, 25), random.choice(GROW_CRIT)
    if d20 == 1:
        return -random.randint(1, 5), random.choice(GROW_DOWN + GROW_FUMBLE)
    return random.randint(1, 5), random.choice(GROW_UP)


def count(n: int, one: str, few: str, many: str) -> str:
    if 11 <= n % 100 <= 14:
        word = many
    elif n % 10 == 1:
        word = one
    elif 2 <= n % 10 <= 4:
        word = few
    else:
        word = many
    return f"{n} {word}"


def _centimetres(cat: CatDict, key: str, fights: int) -> str:
    if (key not in cat or cat[key] is None) and fights:
        return "нет данных"
    return f"{cat.get(key, 0) or 0} см"


def _balance_bidi(text: str) -> tuple[str, bool]:
    """Закрывает открытые изоляты/оверрайды и отбрасывает лишние PDI/PDF."""
    out: list[str] = []
    stack: list[str] = []
    needs_isolate = False
    for ch in text:
        if ch in _BIDI_ISOLATES:
            needs_isolate = True
            if len(stack) < _MAX_BIDI_DEPTH:
                stack.append("\u2069")
                out.append(ch)
        elif ch in _BIDI_FORMATS:
            needs_isolate = True
            if len(stack) < _MAX_BIDI_DEPTH:
                stack.append("\u202c")
                out.append(ch)
        elif ch == "\u2069":
            needs_isolate = True
            if "\u2069" in stack:
                while stack[-1] == "\u202c":
                    out.append(stack.pop())
                out.append(stack.pop())
        elif ch == "\u202c":
            needs_isolate = True
            if stack and stack[-1] == "\u202c":
                out.append(stack.pop())
        else:
            if ch in _BIDI_MARKS or unicodedata.bidirectional(ch) in _RTL_CLASSES:
                needs_isolate = True
            out.append(ch)
    out.extend(reversed(stack))
    return "".join(out), needs_isolate


def _plain_name(user_name: str, *, max_len: int = 120) -> str:
    """Безопасное имя без markdown-экранирования (для alt-описаний картинок)."""
    collapsed = " ".join(str(user_name or "").split())
    if not collapsed.translate(_BIDI_CONTROLS).strip():
        return "Без имени"
    balanced, needs_isolate = _balance_bidi(collapsed[:max_len])
    if needs_isolate:
        return f"\u200e\u2068{balanced}\u2069\u200e"
    return balanced


def _safe_name(user_name: str) -> str:
    """Безопасное имя для Markdown Discord с балансировкой bidi и экранированием."""
    collapsed = " ".join(str(user_name or "").split())
    if not collapsed.translate(_BIDI_CONTROLS).strip():
        return "Без имени"
    balanced, needs_isolate = _balance_bidi(collapsed)
    escaped = disnake.utils.escape_markdown(balanced)
    # Нейтрализуем @everyone / @here / <@...> на случай отображения в тексте
    # (основная защита от пингов — AllowedMentions.none()).
    if needs_isolate:
        return f"\u200e\u2068{escaped}\u2069\u200e"
    return escaped


def _parse_stake(raw: str | None) -> int | None:
    text = (raw or "").strip()
    if not (len(text) <= MAX_STAKE_DIGITS and text.isascii() and text.isdigit()):
        return None
    return int(text) or None


def _affordable(tail: int, stake: int) -> bool:
    return 0 < stake <= tail - MIN_TAIL


def _cat_age_and_stats(cat: CatDict, day_str: str) -> tuple[str, str]:
    days = (date.fromisoformat(day_str) - date.fromisoformat(str(cat["born"]))).days
    age = count(max(0, days), "день", "дня", "дней")
    wins, losses = int(cat["wins"]), int(cat["losses"])
    stats = count(wins + losses, "дуэль", "дуэли", "дуэлей")
    if since := cat.get("partial_since"):
        age = "минимум " + age if days > 0 else "пока неизвестен"
        stats = f"Дуэли с {date.fromisoformat(str(since)):%d.%m.%Y} — {wins + losses}"
    return age, stats


def _coat_colour(look: Look) -> disnake.Colour:
    return disnake.Colour.from_hex("#" + COATS[look.coat][0])


def _sky_colour(look: Look) -> disnake.Colour:
    return disnake.Colour.from_hex("#" + SKIES[look.sky][0])


def _left_hm() -> tuple[int, int]:
    left = until_midnight()
    return left.seconds // 3600, left.seconds % 3600 // 60


def _info_container(text: str, *, color: str = COLOUR_BLURPLE, title: str | None = None) -> disnake.ui.Container:
    children: list[Any] = []
    if title:
        children.append(disnake.ui.TextDisplay(title))
        children.append(disnake.ui.Separator(divider=True, spacing=disnake.SeparatorSpacing.small))
    children.append(disnake.ui.TextDisplay(text))
    return disnake.ui.Container(*children, accent_colour=disnake.Colour.from_hex(color))


def _build_profile_container(
    cat: CatDict,
    owner_id: int,
    day_str: str,
) -> disnake.ui.Container:
    look = Look(**cat["look"])
    safe = _safe_name(cat["name"])
    plain = _plain_name(cat["name"])
    age, stats = _cat_age_and_stats(cat, day_str)
    wins, losses = int(cat["wins"]), int(cat["losses"])
    can_grow = cat["day"] != day_str
    h, m = _left_hm()

    footer_parts: list[str] = []
    peer = cat.get("synced_with")
    if peer:
        footer_parts.append(f"🔗 Синхронизирован с Telegram ({_safe_name(peer.get('display_name', 'TG'))})")
    if can_grow:
        footer_parts.append("🌱 Можно отрастить прямо сейчас (!хвост)")
    else:
        footer_parts.append(f"😴 Спит · следующий рост через {h} ч {m} мин")

    return disnake.ui.Container(
        disnake.ui.TextDisplay(f"## 🐾 {safe}"),
        disnake.ui.MediaGallery(
            disnake.MediaGalleryItem("attachment://cat.png", description=f"Портрет кота {plain}")
        ),
        disnake.ui.TextDisplay(
            f"🎂 Возраст — **{age}**\n"
            f"📏 Хвост — **{cat['tail']} см**\n"
            f"⚔️ **{stats}** · Побед — **{wins}** · Поражений — **{losses}**\n"
            f"> Выиграно — **{_centimetres(cat, 'won_cm', wins)}**\n"
            f"> Проиграно — **{_centimetres(cat, 'lost_cm', losses)}**"
        ),
        disnake.ui.Separator(divider=True, spacing=disnake.SeparatorSpacing.small),
        disnake.ui.TextDisplay("-# " + " · ".join(footer_parts)),
        disnake.ui.ActionRow(
            disnake.ui.Button(
                label="Отрастить хвост",
                emoji="🌱",
                style=disnake.ButtonStyle.green if can_grow else disnake.ButtonStyle.secondary,
                custom_id=f"kv:grow:{owner_id}",
            ),
            disnake.ui.Button(
                label="На дуэль",
                emoji="⚔️",
                style=disnake.ButtonStyle.blurple,
                custom_id=f"kv:duel_modal:{owner_id}",
            ),
            disnake.ui.Button(
                label="Топ",
                emoji="🏆",
                style=disnake.ButtonStyle.secondary,
                custom_id="kv:top",
            ),
            disnake.ui.Button(
                label="TG",
                emoji="🔗",
                style=disnake.ButtonStyle.secondary,
                custom_id="kv:sync",
            ),
        ),
        accent_colour=_coat_colour(look),
    )


def _build_grow_container(
    cat: CatDict,
    *,
    already_grown: bool,
    before: int,
    after: int,
    delta: int,
    event_text: str,
) -> disnake.ui.Container:
    look = Look(**cat["look"])
    safe = _safe_name(cat["name"])
    plain = _plain_name(cat["name"])
    h, m = _left_hm()

    if already_grown:
        colour = _sky_colour(look)
        body = (
            f"**{safe}**\n"
            f"Кот уже нарастил сегодня и теперь спит. Приходи через {h} ч {m} мин.\n"
            f"Сейчас у тебя **{before} см**."
        )
    else:
        if delta >= 15:
            colour = disnake.Colour.from_hex(COLOUR_CRIT)
        elif delta > 0:
            colour = disnake.Colour.from_hex(COLOUR_GROW)
        else:
            colour = disnake.Colour.from_hex(COLOUR_FUMBLE)
        change = f"{delta:+d}" if delta else "последний сантиметр уцелел"
        body = f"**{safe}**\n{event_text}\nХвост: {before} → **{after} см** ({change})"

    footer = f"-# До полуночи МСК: {h} ч {m} мин"
    if cat.get("synced_with"):
        footer += " · 🔗 Синк с TG"

    return disnake.ui.Container(
        disnake.ui.Section(
            disnake.ui.TextDisplay(body),
            accessory=disnake.ui.Thumbnail("attachment://cat.png", description=f"Кот {plain}"),
        ),
        disnake.ui.TextDisplay(footer),
        accent_colour=colour,
    )


def _build_top_container(lb: LeaderboardResult) -> disnake.ui.Container:
    if not lb.entries:
        lines_text = "Хвостов пока нет ни одного. `!хвост` — и ты первый."
    else:
        lines = [
            f"{MEDALS[e.place - 1] if e.place <= len(MEDALS) else f'{e.place}.'} "
            f"{_safe_name(e.cat['name'])} — **{e.cat['tail']} см**"
            for e in lb.entries
        ]
        if lb.me is not None and all(e.user_id != lb.me.user_id for e in lb.entries):
            lines.append(
                f"…\n{lb.me.place}. {_safe_name(lb.me.cat['name'])} — **{lb.me.cat['tail']} см**"
            )
        lines_text = "\n".join(lines)

    return disnake.ui.Container(
        disnake.ui.TextDisplay("## 🐈 Котовасия — Топ хвостов"),
        disnake.ui.Separator(divider=True, spacing=disnake.SeparatorSpacing.small),
        disnake.ui.TextDisplay(lines_text),
        disnake.ui.TextDisplay(f"-# Всего котов на сервере: {lb.total_count}"),
        disnake.ui.ActionRow(
            disnake.ui.Button(
                label="Мой кот",
                emoji="🐾",
                style=disnake.ButtonStyle.secondary,
                custom_id="kv:my_cat",
            ),
            disnake.ui.Button(
                label="Отрастить",
                emoji="🌱",
                style=disnake.ButtonStyle.green,
                custom_id="kv:quick_grow",
            ),
            disnake.ui.Button(
                label="Обновить",
                emoji="🔄",
                style=disnake.ButtonStyle.secondary,
                custom_id="kv:top_refresh",
            ),
        ),
        accent_colour=disnake.Colour.from_hex(COLOUR_TOP),
    )


def _build_challenge_container(
    author_name: str,
    stake: int,
    token: str,
    expire_ts: int,
) -> disnake.ui.Container:
    safe = _safe_name(author_name)
    return disnake.ui.Container(
        disnake.ui.TextDisplay("## ⚔️ Вызов на дуэль!"),
        disnake.ui.TextDisplay(
            f"**{safe}** вызывает чат на дуэль.\n"
            f"Ставка — **{stake} см** хвоста.\n"
            f"-# Истекает <t:{expire_ts}:R> · Кто первым нажмёт, тот и дерётся."
        ),
        disnake.ui.MediaGallery(
            disnake.MediaGalleryItem("attachment://duel.png", description="Злой кот вызывает на дуэль")
        ),
        disnake.ui.ActionRow(
            disnake.ui.Button(
                label=f"Принять ({stake} см)",
                emoji="⚔️",
                style=disnake.ButtonStyle.danger,
                custom_id=f"kv:accept:{token}",
            ),
            disnake.ui.Button(
                label="Отменить",
                emoji="✖️",
                style=disnake.ButtonStyle.secondary,
                custom_id=f"kv:cancel:{token}",
            ),
        ),
        accent_colour=disnake.Colour.from_hex(COLOUR_DUEL),
    )


def _build_duel_result_container(
    winner: CatDict,
    loser: CatDict,
    stake: int,
    story: str,
    *,
    with_image: bool = True,
) -> disnake.ui.Container:
    winner_look = Look(**winner["look"])
    win_safe = _safe_name(winner["name"])
    loss_safe = _safe_name(loser["name"])
    children: list[Any] = [disnake.ui.TextDisplay(story)]
    if with_image:
        children.append(
            disnake.ui.MediaGallery(
                disnake.MediaGalleryItem("attachment://result.png", description="Итог дуэли котов")
            )
        )
    children.append(disnake.ui.Separator(divider=True, spacing=disnake.SeparatorSpacing.small))
    children.append(
        disnake.ui.TextDisplay(
            f"🏆 **{win_safe}** `+{stake} см` → **{winner['tail']} см**\n"
            f"💨 **{loss_safe}** `−{stake} см` → **{loser['tail']} см**"
        )
    )
    return disnake.ui.Container(*children, accent_colour=_coat_colour(winner_look))


def _build_conflict_container(res: SyncRedeemResult, day_str: str) -> disnake.ui.Container:
    assert res.tg_cat is not None and res.discord_cat is not None
    tg_age, _ = _cat_age_and_stats(res.tg_cat, day_str)
    ds_age, _ = _cat_age_and_stats(res.discord_cat, day_str)
    tg_name = _safe_name(res.tg_cat["name"])
    ds_name = _safe_name(res.discord_cat["name"])
    return disnake.ui.Container(
        disnake.ui.TextDisplay("## ⚖️ Найдено два кота"),
        disnake.ui.Separator(divider=True, spacing=disnake.SeparatorSpacing.small),
        disnake.ui.TextDisplay(
            f"🟦 **Telegram ({tg_name})**\n"
            f"Хвост: **{res.tg_cat['tail']} см** · Возраст: **{tg_age}** · "
            f"Побед: **{res.tg_cat['wins']}** / Поражений: **{res.tg_cat['losses']}**\n\n"
            f"🟪 **Discord ({ds_name})**\n"
            f"Хвост: **{res.discord_cat['tail']} см** · Возраст: **{ds_age}** · "
            f"Побед: **{res.discord_cat['wins']}** / Поражений: **{res.discord_cat['losses']}**\n\n"
            "-# Хвосты не складываются — выбранный кот заменит другого, а дневной замок сохранится."
        ),
        disnake.ui.ActionRow(
            disnake.ui.Button(
                label="Оставить из Telegram",
                emoji="🟦",
                style=disnake.ButtonStyle.blurple,
                custom_id=f"kv:sync_keep:tg:{res.token}",
            ),
            disnake.ui.Button(
                label="Оставить из Discord",
                emoji="🟪",
                style=disnake.ButtonStyle.blurple,
                custom_id=f"kv:sync_keep:discord:{res.token}",
            ),
            disnake.ui.Button(
                label="Отмена",
                emoji="✖️",
                style=disnake.ButtonStyle.secondary,
                custom_id=f"kv:sync_keep:cancel:{res.token}",
            ),
        ),
        accent_colour=disnake.Colour.from_hex(COLOUR_TOP),
    )


def _build_linked_panel(cat: CatDict, peer: dict[str, str], day_str: str) -> disnake.ui.Container:
    age, _ = _cat_age_and_stats(cat, day_str)
    peer_safe = _safe_name(peer.get("display_name", "Telegram"))
    return disnake.ui.Container(
        disnake.ui.TextDisplay("## 🔗 Синхронизация с Telegram"),
        disnake.ui.Separator(divider=True, spacing=disnake.SeparatorSpacing.small),
        disnake.ui.TextDisplay(
            f"Твой кот синхронизирован с Telegram (**{peer_safe}**).\n"
            f"📏 Хвост — **{cat['tail']} см** · 🎂 Возраст — **{age}**\n"
            f"⚔️ Побед: **{cat['wins']}** · Поражений: **{cat['losses']}**"
        ),
        disnake.ui.ActionRow(
            disnake.ui.Button(
                label="Отвязать",
                emoji="🔓",
                style=disnake.ButtonStyle.danger,
                custom_id="kv:unlink",
            )
        ),
        accent_colour=disnake.Colour.from_hex(COLOUR_SYNC_OK),
    )


def _build_sync_outcome_container(res: SyncRedeemResult, *, from_public: bool = False) -> disnake.ui.Container:
    if res.status == "linked" and res.cat is not None:
        peer_safe = _safe_name(res.peer_name or (res.cat.get("synced_with") or {}).get("display_name", "Telegram"))
        return _info_container(
            f"🔗 Кот синхронизирован с Telegram (**{peer_safe}**).\n"
            f"📏 Текущий хвост — **{res.cat['tail']} см**.",
            color=COLOUR_SYNC_OK,
            title="## ✅ Синхронизация готова",
        )
    if res.status == "already_same":
        return _info_container(
            "Этот Telegram-аккаунт уже синхронизирован с этим же котом.",
            color=COLOUR_SYNC_OK,
            title="## 🔗 Уже связано",
        )
    if res.status == "cancelled":
        return _info_container(
            "Синхронизация отменена. Коты остались раздельными.",
            color=COLOUR_BLURPLE,
        )
    if res.status == "conflict" and from_public:
        return disnake.ui.Container(
            disnake.ui.TextDisplay(
                "У тебя уже есть коты и в Telegram, и в Discord.\n"
                "Нажми кнопку ниже или вызови `/catsync`, чтобы выбрать, какого оставить в личной панели."
            ),
            disnake.ui.ActionRow(
                disnake.ui.Button(
                    label="Выбрать кота",
                    emoji="⚖️",
                    style=disnake.ButtonStyle.blurple,
                    custom_id="kv:sync_enter",
                )
            ),
            accent_colour=disnake.Colour.from_hex(COLOUR_TOP),
        )
    return _info_container(
        res.reason or "Не удалось выполнить синхронизацию.",
        color=COLOUR_FUMBLE,
    )


@dataclass
class Challenge:
    guild_id: int
    channel_id: int
    author_id: int
    author_name: str
    stake: int
    created: float
    expires_at: int
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    message_id: int | None = None
    message: Any = None
    expiry_task: asyncio.Task[None] | None = None


class DuelStakeModal(AnsweringModal):
    """Модалка ввода ставки для вызова на дуэль прямо из профиля кота."""

    def __init__(self, cog: Kotovasia, owner_id: int) -> None:
        super().__init__(
            title="Вызов на дуэль",
            components=[
                disnake.ui.TextInput(
                    label="Ставка (в сантиметрах хвоста)",
                    placeholder="Например: 5",
                    custom_id="stake",
                    style=disnake.TextInputStyle.short,
                    min_length=1,
                    max_length=MAX_STAKE_DIGITS,
                    required=True,
                )
            ],
            custom_id=f"kv:duel_modal_submit:{owner_id}",
        )
        self.cog = cog
        self.owner_id = owner_id

    async def callback(self, inter: disnake.ModalInteraction) -> None:
        if inter.author.id != self.owner_id:
            await inter.response.send_message(
                components=[_info_container("Вызвать на дуэль от чужого кота нельзя.", color=COLOUR_FUMBLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        if inter.guild is None or inter.guild.id != Guilds.main:
            await inter.response.send_message(
                components=[_info_container("Играй в Котовасию на сервере Кошкокрафт.", color=COLOUR_BLURPLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        raw_stake = inter.text_values.get("stake", "")
        await self.cog._handle_duel_interaction(inter, raw_stake)


class SyncCodeModal(AnsweringModal):
    """Модалка ввода 6-значного кода (или токена) из Telegram."""

    def __init__(self, cog: Kotovasia) -> None:
        super().__init__(
            title="Привязка кота из Telegram",
            components=[
                disnake.ui.TextInput(
                    label="Код из Telegram (6 цифр)",
                    placeholder="Например: 123456",
                    custom_id="code",
                    style=disnake.TextInputStyle.short,
                    min_length=4,
                    max_length=64,
                    required=True,
                )
            ],
            custom_id="kv:sync_modal_submit",
        )
        self.cog = cog

    async def callback(self, inter: disnake.ModalInteraction) -> None:
        if inter.guild is None or inter.guild.id != Guilds.main:
            await inter.response.send_message(
                components=[_info_container("Синхронизация доступна только на сервере Кошкокрафт.", color=COLOUR_BLURPLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        code = inter.text_values.get("code", "")
        await self.cog._handle_sync_redeem_ephemeral(inter, code)


class Kotovasia(commands.Cog):
    """Котовасия — выращивай хвост, дерись в дуэлях, синхронизируйся с Telegram."""

    def __init__(self, bot: commands.Bot, store: KotovasiaStore | None = None) -> None:
        self.bot = bot
        self.store = store if store is not None else KotovasiaStore()
        self._challenges: dict[str, Challenge] = {}

    def cog_unload(self) -> None:
        for ch in list(self._challenges.values()):
            if ch.expiry_task is not None and not ch.expiry_task.done():
                ch.expiry_task.cancel()
        self._challenges.clear()

    # ─────────────────────────── internal helpers ───────────────────────────

    def _drop_expired_sync(self, now: float) -> None:
        expired = [k for k, ch in self._challenges.items() if now - ch.created >= DUEL_TTL]
        for k in expired:
            ch = self._challenges.pop(k, None)
            if ch and ch.expiry_task is not None and not ch.expiry_task.done():
                ch.expiry_task.cancel()

    def _has_active_challenge(self, guild_id: int, author_id: int) -> bool:
        self._drop_expired_sync(time.monotonic())
        return any(
            ch.guild_id == guild_id and ch.author_id == author_id
            for ch in self._challenges.values()
        )

    async def _expire_challenge(self, token: str, challenge: Challenge) -> None:
        try:
            await asyncio.sleep(DUEL_TTL)
        except asyncio.CancelledError:
            return
        async with challenge.lock:
            if self._challenges.get(token) is not challenge:
                return
            self._challenges.pop(token, None)
            msg = challenge.message
        if msg is not None:
            try:
                await msg.edit(
                    components=[_info_container("⏳ Вызов на дуэль истёк.", color=COLOUR_BLURPLE)],
                    attachments=[],
                    allowed_mentions=NO_MENTIONS,
                )
            except disnake.HTTPException:
                logger.debug("Не удалось обновить истёкший вызов дуэли %s", token, exc_info=True)

    def _is_main_guild_ctx(self, ctx: commands.Context) -> bool:
        return ctx.guild is not None and ctx.guild.id == Guilds.main

    def _is_main_guild_inter(self, inter: disnake.Interaction) -> bool:
        return inter.guild is not None and inter.guild.id == Guilds.main

    async def _reply_dm_hint(self, ctx: commands.Context, *, for_sync: bool = False) -> None:
        if for_sync:
            text = (
                "🔗 Синхронизация кота с Telegram работает через `/catsync` (или `!синк`) "
                "на сервере Кошкокрафт — там код точно останется в личной панели."
            )
        else:
            text = "🐾 В Котовасию играют на сервере Кошкокрафт! Залетай туда и зови `!кот` или `!хвост`."
        await ctx.reply(
            components=[_info_container(text, color=COLOUR_BLURPLE)],
            allowed_mentions=NO_MENTIONS,
        )

    async def _prepare_profile(
        self,
        guild_id: int,
        target: Any,
    ) -> tuple[disnake.ui.Container, bytes]:
        day_str = today()
        cat, created = await asyncio.to_thread(
            self.store.get_or_create_cat,
            "discord",
            str(guild_id),
            str(target.id),
            target.display_name,
            day_str,
        )
        if created:
            logger.info("Котовасия (DS): новый кот %s в гильдии %s, хвост %d", target.id, guild_id, MIN_TAIL)
        portrait = await asyncio.to_thread(render, Look(**cat["look"]))
        container = _build_profile_container(cat, target.id, day_str)
        return container, portrait

    async def _prepare_grow(
        self,
        guild_id: int,
        user: Any,
    ) -> tuple[disnake.ui.Container, bytes, bool]:
        day_str = today()
        res = await asyncio.to_thread(
            self.store.grow_cat,
            "discord",
            str(guild_id),
            str(user.id),
            user.display_name,
            day_str,
            roll,
        )
        if res.created:
            logger.info("Котовасия (DS): новый кот %s в гильдии %s, хвост %d", user.id, guild_id, MIN_TAIL)
        if not res.already_grown:
            logger.info(
                "Котовасия (DS): %s вырос на %+d до %d в гильдии %s",
                user.id, res.delta, res.after, guild_id,
            )
        portrait = await asyncio.to_thread(render, Look(**res.cat["look"]))
        container = _build_grow_container(
            res.cat,
            already_grown=res.already_grown,
            before=res.before,
            after=res.after,
            delta=res.delta,
            event_text=res.text,
        )
        return container, portrait, res.already_grown

    async def _prepare_top(self, guild_id: int, user_id: int) -> disnake.ui.Container:
        lb = await asyncio.to_thread(
            self.store.get_leaderboard,
            "discord",
            str(guild_id),
            str(user_id),
            TOP_SIZE,
        )
        return _build_top_container(lb)

    async def _validate_duel(
        self,
        guild_id: int,
        author_id: int,
        raw_stake: str | int | None,
    ) -> tuple[int | None, CatDict | None, str | None]:
        stake = raw_stake if isinstance(raw_stake, int) else _parse_stake(raw_stake)
        if stake is None or stake <= 0:
            return (
                None,
                None,
                "Укажи ставку в сантиметрах, например `!дуэль 5`.\n"
                "Вызов открыт 10 минут. Кто первым нажмёт, тот и дерётся.",
            )
        cat = await asyncio.to_thread(self.store.get_cat, "discord", str(guild_id), str(author_id))
        tail = int(cat["tail"]) if cat is not None else 0
        if not _affordable(tail, stake):
            if tail <= MIN_TAIL:
                return (
                    None,
                    None,
                    "Сначала отрасти хвост командой `!хвост`. Последний сантиметр на кон не ставят.",
                )
            return (
                None,
                None,
                f"Сейчас у тебя **{tail}** см. Можно поставить до **{tail - MIN_TAIL} см** — "
                "последний сантиметр оставь коту.",
            )
        if self._has_active_challenge(guild_id, author_id):
            return None, None, "Твой прошлый вызов ещё висит. Он действует 10 минут."
        return stake, cat, None

    async def _handle_duel_interaction(
        self,
        inter: disnake.ApplicationCommandInteraction | disnake.ModalInteraction,
        raw_stake: str | int | None,
    ) -> None:
        guild = inter.guild
        assert guild is not None
        stake, cat, err = await self._validate_duel(guild.id, inter.author.id, raw_stake)
        if err is not None:
            await inter.response.send_message(
                components=[_info_container(err, color=COLOUR_FUMBLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        assert stake is not None and cat is not None

        now = time.monotonic()
        expire_ts = int(time.time() + DUEL_TTL)
        token = secrets.token_urlsafe(12)
        challenge = Challenge(
            guild_id=guild.id,
            channel_id=getattr(inter.channel, "id", 0),
            author_id=inter.author.id,
            author_name=inter.author.display_name,
            stake=stake,
            created=now,
            expires_at=expire_ts,
        )
        self._challenges[token] = challenge
        try:
            photo = await asyncio.to_thread(render, Look(**cat["look"]), angry=True)
            container = _build_challenge_container(inter.author.display_name, stake, token, expire_ts)
            await inter.response.send_message(
                components=[container],
                file=disnake.File(io.BytesIO(photo), filename="duel.png"),
                allowed_mentions=NO_MENTIONS,
            )
            try:
                sent = await inter.original_response()
            except Exception:
                sent = None
        except BaseException:
            self._challenges.pop(token, None)
            raise

        if token in self._challenges:
            challenge.message = sent
            challenge.message_id = getattr(sent, "id", None)
            challenge.created = time.monotonic()
            challenge.expiry_task = asyncio.create_task(self._expire_challenge(token, challenge))
            logger.info("Котовасия (DS): вызов %s от %s на %d в гильдии %s", token, inter.author.id, stake, guild.id)

    async def _open_sync_panel(self, inter: disnake.Interaction) -> None:
        guild = inter.guild
        assert guild is not None
        day_str = today()
        cat = await asyncio.to_thread(
            self.store.get_cat, "discord", str(guild.id), str(inter.author.id)
        )
        if cat is not None and cat.get("synced_with"):
            container = _build_linked_panel(cat, cat["synced_with"], day_str)
            await inter.response.send_message(
                components=[container],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return

        res = await asyncio.to_thread(
            self.store.create_sync_token,
            "discord",
            str(guild.id),
            str(inter.author.id),
            inter.author.display_name,
        )
        if res.status == "already_linked" and res.peer and cat is not None:
            container = _build_linked_panel(cat, res.peer, day_str)
        elif res.status != "ok":
            container = _info_container(res.reason or "Синхронизация недоступна.", color=COLOUR_FUMBLE)
        else:
            meta_bot = await asyncio.to_thread(self.store.get_meta, "tg_bot_username", "")
            tg_bot = (meta_bot or "").strip().lstrip("@") or tg_bot_username()
            container = disnake.ui.Container(
                disnake.ui.TextDisplay("## 🔗 Синхронизация с Telegram"),
                disnake.ui.Separator(divider=True, spacing=disnake.SeparatorSpacing.small),
                disnake.ui.TextDisplay(
                    f"Нажми кнопку ниже — откроется **@{tg_bot}** и свяжет котов в 1 клик.\n"
                    f"Или отправь боту в ЛС Telegram: `/sync {res.code}`\n"
                    f"-# Код действует до <t:{res.expires_at}:R> · Видно только тебе"
                ),
                disnake.ui.ActionRow(
                    disnake.ui.Button(
                        label="Открыть Telegram",
                        emoji="✈️",
                        style=disnake.ButtonStyle.link,
                        url=f"https://t.me/{tg_bot}?start=sync_{res.token}",
                    ),
                    disnake.ui.Button(
                        label="Ввести код из TG",
                        emoji="⌨️",
                        style=disnake.ButtonStyle.secondary,
                        custom_id="kv:sync_enter",
                    ),
                ),
                accent_colour=disnake.Colour.from_hex(COLOUR_BLURPLE),
            )
        await inter.response.send_message(
            components=[container],
            ephemeral=True,
            allowed_mentions=NO_MENTIONS,
        )

    async def _handle_sync_redeem_ephemeral(
        self,
        inter: disnake.ApplicationCommandInteraction | disnake.ModalInteraction,
        raw_code: str,
    ) -> None:
        guild = inter.guild
        assert guild is not None
        day_str = today()
        res = await asyncio.to_thread(
            self.store.redeem_sync_token,
            raw_code,
            "discord",
            str(guild.id),
            str(inter.author.id),
            inter.author.display_name,
            day_str,
        )
        if res.status == "conflict":
            container = _build_conflict_container(res, day_str)
        else:
            container = _build_sync_outcome_container(res)
        await inter.response.send_message(
            components=[container],
            ephemeral=True,
            allowed_mentions=NO_MENTIONS,
        )

    # ─────────────────────────── prefix commands ───────────────────────────

    @commands.command(name="кот", aliases=["профиль", "cat", "profile"])
    async def profile_cmd(self, ctx: commands.Context, member: disnake.Member | None = None) -> None:
        if not self._is_main_guild_ctx(ctx):
            await self._reply_dm_hint(ctx)
            return
        target = member or ctx.author
        if getattr(target, "bot", False):
            await ctx.reply(
                components=[_info_container("У ботов своих котов нет — посмотри свой профиль через `!кот`.", color=COLOUR_BLURPLE)],
                allowed_mentions=NO_MENTIONS,
            )
            return
        container, portrait = await self._prepare_profile(ctx.guild.id, target)
        await ctx.reply(
            components=[container],
            file=disnake.File(io.BytesIO(portrait), filename="cat.png"),
            allowed_mentions=NO_MENTIONS,
        )

    @profile_cmd.error
    async def _profile_cmd_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, (commands.MemberNotFound, commands.BadArgument)):
            if self._is_main_guild_ctx(ctx):
                await ctx.reply(
                    components=[_info_container("Не нашёл такого участника. Попробуй `!кот @участник` или просто `!кот`.", color=COLOUR_FUMBLE)],
                    allowed_mentions=NO_MENTIONS,
                )
            return
        raise error

    @commands.command(name="хвост", aliases=["tail"])
    async def grow_cmd(self, ctx: commands.Context) -> None:
        if not self._is_main_guild_ctx(ctx):
            await self._reply_dm_hint(ctx)
            return
        container, portrait, _ = await self._prepare_grow(ctx.guild.id, ctx.author)
        await ctx.reply(
            components=[container],
            file=disnake.File(io.BytesIO(portrait), filename="cat.png"),
            allowed_mentions=NO_MENTIONS,
        )

    @commands.command(name="топ", aliases=["top"])
    async def top_cmd(self, ctx: commands.Context) -> None:
        if not self._is_main_guild_ctx(ctx):
            await self._reply_dm_hint(ctx)
            return
        container = await self._prepare_top(ctx.guild.id, ctx.author.id)
        await ctx.reply(components=[container], allowed_mentions=NO_MENTIONS)

    @commands.command(name="дуэль", aliases=["дуель", "duel"])
    async def duel_cmd(self, ctx: commands.Context, *, args: str = "") -> None:
        if not self._is_main_guild_ctx(ctx):
            await self._reply_dm_hint(ctx)
            return
        stake, cat, err = await self._validate_duel(ctx.guild.id, ctx.author.id, args)
        if err is not None:
            await ctx.reply(
                components=[_info_container(err, color=COLOUR_FUMBLE)],
                allowed_mentions=NO_MENTIONS,
            )
            return
        assert stake is not None and cat is not None

        now = time.monotonic()
        expire_ts = int(time.time() + DUEL_TTL)
        token = secrets.token_urlsafe(12)
        challenge = Challenge(
            guild_id=ctx.guild.id,
            channel_id=ctx.channel.id,
            author_id=ctx.author.id,
            author_name=ctx.author.display_name,
            stake=stake,
            created=now,
            expires_at=expire_ts,
        )
        self._challenges[token] = challenge
        try:
            photo = await asyncio.to_thread(render, Look(**cat["look"]), angry=True)
            container = _build_challenge_container(ctx.author.display_name, stake, token, expire_ts)
            sent = await ctx.send(
                components=[container],
                file=disnake.File(io.BytesIO(photo), filename="duel.png"),
                allowed_mentions=NO_MENTIONS,
            )
        except BaseException:
            self._challenges.pop(token, None)
            raise

        if token in self._challenges:
            challenge.message = sent
            challenge.message_id = getattr(sent, "id", None)
            challenge.created = time.monotonic()
            challenge.expiry_task = asyncio.create_task(self._expire_challenge(token, challenge))
            logger.info("Котовасия (DS): вызов %s от %s на %d в гильдии %s", token, ctx.author.id, stake, ctx.guild.id)

    @commands.command(name="синк", aliases=["котосинк", "привязать", "catsync"])
    async def sync_cmd(self, ctx: commands.Context, *, code: str = "") -> None:
        if not self._is_main_guild_ctx(ctx):
            await self._reply_dm_hint(ctx, for_sync=True)
            return
        raw_code = code.strip()
        if not raw_code:
            container = disnake.ui.Container(
                disnake.ui.TextDisplay(
                    "🔗 Синхронизация кота с Telegram работает через личную панель, "
                    "чтобы никто не перехватил код."
                ),
                disnake.ui.ActionRow(
                    disnake.ui.Button(
                        label="Открыть панель синхронизации",
                        emoji="🔗",
                        style=disnake.ButtonStyle.blurple,
                        custom_id="kv:sync",
                    )
                ),
                accent_colour=disnake.Colour.from_hex(COLOUR_BLURPLE),
            )
            await ctx.reply(components=[container], allowed_mentions=NO_MENTIONS)
            return

        # Стараемся сразу удалить сообщение с кодом, чтобы никто его не подсмотрел.
        try:
            await ctx.message.delete()
        except Exception:
            pass

        res = await asyncio.to_thread(
            self.store.redeem_sync_token,
            raw_code,
            "discord",
            str(ctx.guild.id),
            str(ctx.author.id),
            ctx.author.display_name,
            today(),
        )
        container = _build_sync_outcome_container(res, from_public=True)
        await ctx.send(components=[container], allowed_mentions=NO_MENTIONS)

    # ─────────────────────────── slash commands ───────────────────────────

    @commands.slash_command(
        name=disnake.Localized("cat", data={disnake.Locale.ru: "кот"}),
        description=disnake.Localized(
            "Показать профиль кота",
            data={disnake.Locale.ru: "Показать профиль кота"},
        ),
    )
    async def cat_slash(
        self,
        inter: disnake.ApplicationCommandInteraction,
        member: disnake.Member | None = None,
    ) -> None:
        if not self._is_main_guild_inter(inter):
            await inter.response.send_message(
                components=[_info_container("Играй в Котовасию на сервере Кошкокрафт.", color=COLOUR_BLURPLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        target = member or inter.author
        if getattr(target, "bot", False):
            await inter.response.send_message(
                components=[_info_container("У ботов своих котов нет.", color=COLOUR_BLURPLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        await inter.response.defer()
        container, portrait = await self._prepare_profile(inter.guild.id, target)
        await inter.edit_original_response(
            components=[container],
            file=disnake.File(io.BytesIO(portrait), filename="cat.png"),
            allowed_mentions=NO_MENTIONS,
        )

    @commands.slash_command(
        name=disnake.Localized("tail", data={disnake.Locale.ru: "хвост"}),
        description=disnake.Localized(
            "Отрастить хвост (раз в день по МСК)",
            data={disnake.Locale.ru: "Отрастить хвост (раз в день по МСК)"},
        ),
    )
    async def tail_slash(self, inter: disnake.ApplicationCommandInteraction) -> None:
        if not self._is_main_guild_inter(inter):
            await inter.response.send_message(
                components=[_info_container("Играй в Котовасию на сервере Кошкокрафт.", color=COLOUR_BLURPLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        container, portrait, already_grown = await self._prepare_grow(inter.guild.id, inter.author)
        await inter.response.send_message(
            components=[container],
            file=disnake.File(io.BytesIO(portrait), filename="cat.png"),
            ephemeral=already_grown,
            allowed_mentions=NO_MENTIONS,
        )

    @commands.slash_command(
        name=disnake.Localized("top", data={disnake.Locale.ru: "топ"}),
        description=disnake.Localized(
            "Топ самых длинных хвостов на сервере",
            data={disnake.Locale.ru: "Топ самых длинных хвостов на сервере"},
        ),
    )
    async def top_slash(self, inter: disnake.ApplicationCommandInteraction) -> None:
        if not self._is_main_guild_inter(inter):
            await inter.response.send_message(
                components=[_info_container("Играй в Котовасию на сервере Кошкокрафт.", color=COLOUR_BLURPLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        container = await self._prepare_top(inter.guild.id, inter.author.id)
        await inter.response.send_message(components=[container], allowed_mentions=NO_MENTIONS)

    @commands.slash_command(
        name=disnake.Localized("duel", data={disnake.Locale.ru: "дуэль"}),
        description=disnake.Localized(
            "Вызвать чат на дуэль хвостами",
            data={disnake.Locale.ru: "Вызвать чат на дуэль хвостами"},
        ),
    )
    async def duel_slash(
        self,
        inter: disnake.ApplicationCommandInteraction,
        stake: int = commands.Param(ge=1, description="Ставка в сантиметрах хвоста"),
    ) -> None:
        if not self._is_main_guild_inter(inter):
            await inter.response.send_message(
                components=[_info_container("Играй в Котовасию на сервере Кошкокрафт.", color=COLOUR_BLURPLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        await self._handle_duel_interaction(inter, stake)

    @commands.slash_command(
        name=disnake.Localized("catsync", data={disnake.Locale.ru: "котосинк"}),
        description=disnake.Localized(
            "Синхронизировать кота с Telegram",
            data={disnake.Locale.ru: "Синхронизировать кота с Telegram"},
        ),
    )
    async def catsync_slash(
        self,
        inter: disnake.ApplicationCommandInteraction,
        code: str | None = None,
    ) -> None:
        if not self._is_main_guild_inter(inter):
            await inter.response.send_message(
                components=[_info_container("Синхронизация доступна только на сервере Кошкокрафт.", color=COLOUR_BLURPLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        if code is not None and code.strip():
            await self._handle_sync_redeem_ephemeral(inter, code)
        else:
            await self._open_sync_panel(inter)

    # ─────────────────────────── button listeners ───────────────────────────

    @commands.Cog.listener("on_button_click")
    async def on_button_click(self, inter: disnake.MessageInteraction) -> None:
        custom_id = getattr(inter.component, "custom_id", None) or ""
        if not custom_id.startswith("kv:"):
            return
        if not self._is_main_guild_inter(inter):
            await inter.response.send_message(
                components=[_info_container("Играй в Котовасию на сервере Кошкокрафт.", color=COLOUR_BLURPLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        if getattr(inter.author, "bot", False):
            await inter.response.send_message(
                components=[_info_container("Эта кнопка доступна только игрокам.", color=COLOUR_FUMBLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return

        if custom_id.startswith("kv:grow:"):
            await self._on_grow_button(inter, custom_id[8:])
        elif custom_id.startswith("kv:duel_modal:"):
            await self._on_duel_modal_button(inter, custom_id[14:])
        elif custom_id == "kv:top":
            container = await self._prepare_top(inter.guild.id, inter.author.id)
            await inter.response.send_message(
                components=[container], ephemeral=True, allowed_mentions=NO_MENTIONS
            )
        elif custom_id == "kv:top_refresh":
            container = await self._prepare_top(inter.guild.id, inter.author.id)
            await inter.response.edit_message(
                components=[container], allowed_mentions=NO_MENTIONS
            )
        elif custom_id == "kv:my_cat":
            await inter.response.defer(with_message=True, ephemeral=True)
            container, portrait = await self._prepare_profile(inter.guild.id, inter.author)
            await inter.edit_original_response(
                components=[container],
                file=disnake.File(io.BytesIO(portrait), filename="cat.png"),
                allowed_mentions=NO_MENTIONS,
            )
        elif custom_id == "kv:quick_grow":
            container, portrait, already_grown = await self._prepare_grow(inter.guild.id, inter.author)
            await inter.response.send_message(
                components=[container],
                file=disnake.File(io.BytesIO(portrait), filename="cat.png"),
                ephemeral=already_grown,
                allowed_mentions=NO_MENTIONS,
            )
        elif custom_id.startswith("kv:accept:"):
            await self._on_accept_duel(inter, custom_id[10:])
        elif custom_id.startswith("kv:cancel:"):
            await self._on_cancel_duel(inter, custom_id[10:])
        elif custom_id == "kv:sync":
            await self._open_sync_panel(inter)
        elif custom_id == "kv:sync_enter":
            await inter.response.send_modal(SyncCodeModal(self))
        elif custom_id.startswith("kv:sync_keep:"):
            await self._on_sync_keep(inter, custom_id[13:])
        elif custom_id == "kv:unlink":
            await self._on_unlink(inter)

    async def _on_grow_button(self, inter: disnake.MessageInteraction, owner_raw: str) -> None:
        if not owner_raw.isdigit() or inter.author.id != int(owner_raw):
            await inter.response.send_message(
                components=[_info_container("Это кот другого игрока — вызови `!кот` или `!хвост` для своего!", color=COLOUR_FUMBLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        container, portrait, already_grown = await self._prepare_grow(inter.guild.id, inter.author)
        await inter.response.send_message(
            components=[container],
            file=disnake.File(io.BytesIO(portrait), filename="cat.png"),
            ephemeral=already_grown,
            allowed_mentions=NO_MENTIONS,
        )

    async def _on_duel_modal_button(self, inter: disnake.MessageInteraction, owner_raw: str) -> None:
        if not owner_raw.isdigit() or inter.author.id != int(owner_raw):
            await inter.response.send_message(
                components=[_info_container("Это кот другого игрока — вызови `!кот` или `!дуэль` для своего!", color=COLOUR_FUMBLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        await inter.response.send_modal(DuelStakeModal(self, int(owner_raw)))

    async def _on_accept_duel(self, inter: disnake.MessageInteraction, token: str) -> None:
        self._drop_expired_sync(time.monotonic())
        challenge = self._challenges.get(token)
        if challenge is None:
            await inter.response.send_message(
                components=[_info_container("Этот вызов уже разобрали или он протух.", color=COLOUR_FUMBLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        if inter.guild.id != challenge.guild_id:
            await inter.response.send_message(
                components=[_info_container("Этот вызов из другого сервера.", color=COLOUR_FUMBLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return

        async with challenge.lock:
            self._drop_expired_sync(time.monotonic())
            if self._challenges.get(token) is not challenge:
                await inter.response.send_message(
                    components=[_info_container("Этот вызов уже разобрали или он протух.", color=COLOUR_FUMBLE)],
                    ephemeral=True,
                    allowed_mentions=NO_MENTIONS,
                )
                return
            if inter.author.id == challenge.author_id:
                await inter.response.send_message(
                    components=[_info_container("Сам с собой не подерёшься.", color=COLOUR_FUMBLE)],
                    ephemeral=True,
                    allowed_mentions=NO_MENTIONS,
                )
                return

            outcome = await asyncio.to_thread(
                self.store.settle_duel,
                "discord",
                str(challenge.guild_id),
                str(challenge.author_id),
                str(inter.author.id),
                inter.author.display_name,
                challenge.stake,
                bool(secrets.randbits(1)),
            )
            if outcome.status == "same_cat":
                await inter.response.send_message(
                    components=[_info_container("Сам с собой не подерёшься.", color=COLOUR_FUMBLE)],
                    ephemeral=True,
                    allowed_mentions=NO_MENTIONS,
                )
                return
            if outcome.status == "author_poor":
                self._challenges.pop(token, None)
                if challenge.expiry_task is not None and not challenge.expiry_task.done():
                    challenge.expiry_task.cancel()
                await inter.response.send_message(
                    components=[_info_container("У автора уже не хватает хвоста, вызов снят.", color=COLOUR_FUMBLE)],
                    ephemeral=True,
                    allowed_mentions=NO_MENTIONS,
                )
                try:
                    await inter.message.edit(
                        components=[_info_container("✖️ Вызов снят — у автора уже не хватает хвоста.", color=COLOUR_BLURPLE)],
                        attachments=[],
                        allowed_mentions=NO_MENTIONS,
                    )
                except disnake.HTTPException:
                    pass
                return
            if outcome.status == "rival_poor":
                await inter.response.send_message(
                    components=[
                        _info_container(
                            f"Ставка **{challenge.stake} см**, а у тебя **{outcome.rival_tail} см**. "
                            "Отрасти хвост — после боя должен остаться хотя бы 1 см.",
                            color=COLOUR_FUMBLE,
                        )
                    ],
                    ephemeral=True,
                    allowed_mentions=NO_MENTIONS,
                )
                return

            # Бой записан в БД — сразу снимаем вызов и таймер истечения.
            self._challenges.pop(token, None)
            if challenge.expiry_task is not None and not challenge.expiry_task.done():
                challenge.expiry_task.cancel()

        assert outcome.winner is not None and outcome.loser is not None
        winner, loser = outcome.winner, outcome.loser
        logger.info(
            "Котовасия (DS): дуэль %s — победил %s, проиграл %s, ставка %d",
            token, outcome.winner_user_id, outcome.loser_user_id, challenge.stake,
        )

        # Defer ДО рендера PNG, чтобы не вылететь по 3с дедлайну интеракции.
        try:
            await inter.response.defer()
        except Exception:
            logger.warning("Не удалось подтвердить кнопку дуэли %s", token, exc_info=True)

        win_safe = _safe_name(winner["name"])
        loss_safe = _safe_name(loser["name"])
        story = random.choice(DUEL_WIN).format(winner=f"**{win_safe}**", loser=f"**{loss_safe}**")
        result_container = _build_duel_result_container(winner, loser, challenge.stake, story, with_image=True)
        fallback_container = _build_duel_result_container(winner, loser, challenge.stake, story, with_image=False)

        try:
            result_png = await asyncio.to_thread(
                render_result, Look(**winner["look"]), Look(**loser["look"])
            )
            await inter.message.edit(
                components=[result_container],
                attachments=[],
                file=disnake.File(io.BytesIO(result_png), filename="result.png"),
                allowed_mentions=NO_MENTIONS,
            )
        except Exception:
            logger.warning("Дуэль %s записана, обновляю без картинки", token, exc_info=True)
            try:
                await inter.message.edit(
                    components=[fallback_container],
                    attachments=[],
                    allowed_mentions=NO_MENTIONS,
                )
            except Exception:
                logger.warning("Не удалось обновить сообщение дуэли %s", token, exc_info=True)
                await inter.followup.send(
                    components=[fallback_container],
                    allowed_mentions=NO_MENTIONS,
                )

    async def _on_cancel_duel(self, inter: disnake.MessageInteraction, token: str) -> None:
        self._drop_expired_sync(time.monotonic())
        challenge = self._challenges.get(token)
        if challenge is None:
            await inter.response.send_message(
                components=[_info_container("Этот вызов уже разобрали или он истёк.", color=COLOUR_FUMBLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        if inter.author.id != challenge.author_id:
            await inter.response.send_message(
                components=[_info_container("Отменить вызов может только его автор.", color=COLOUR_FUMBLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        async with challenge.lock:
            if self._challenges.get(token) is not challenge:
                await inter.response.send_message(
                    components=[_info_container("Этот вызов уже разобрали или он истёк.", color=COLOUR_FUMBLE)],
                    ephemeral=True,
                    allowed_mentions=NO_MENTIONS,
                )
                return
            self._challenges.pop(token, None)
            if challenge.expiry_task is not None and not challenge.expiry_task.done():
                challenge.expiry_task.cancel()
        await inter.response.edit_message(
            components=[_info_container("✖️ Вызов на дуэль отменён автором.", color=COLOUR_BLURPLE)],
            attachments=[],
            allowed_mentions=NO_MENTIONS,
        )

    async def _on_sync_keep(self, inter: disnake.MessageInteraction, payload: str) -> None:
        choice, sep, token = payload.partition(":")
        if not sep or choice not in ("tg", "discord", "cancel") or not token:
            await inter.response.send_message(
                components=[_info_container("Некорректный выбор синхронизации.", color=COLOUR_FUMBLE)],
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        res = await asyncio.to_thread(
            self.store.redeem_sync_token,
            token,
            "discord",
            str(inter.guild.id),
            str(inter.author.id),
            inter.author.display_name,
            today(),
            choice=choice,
        )
        container = _build_sync_outcome_container(res)
        await inter.response.edit_message(
            components=[container],
            allowed_mentions=NO_MENTIONS,
        )

    async def _on_unlink(self, inter: disnake.MessageInteraction) -> None:
        res = await asyncio.to_thread(
            self.store.unlink_account,
            "discord",
            str(inter.guild.id),
            str(inter.author.id),
        )
        if res.status == "not_linked":
            container = _info_container(
                "Кот и так не привязан к Telegram.",
                color=COLOUR_BLURPLE,
            )
        else:
            peer_name = _safe_name((res.former_peer or {}).get("display_name", "Telegram"))
            tail = res.cat["tail"] if res.cat else MIN_TAIL
            container = _info_container(
                f"Связь с Telegram (**{peer_name}**) снята.\n"
                f"Текущее состояние сохранено у обоих котов (хвост **{tail} см**, дневной замок не сброшен).",
                color=COLOUR_SYNC_OK,
                title="## 🔓 Аккаунт отвязан",
            )
        await inter.response.edit_message(
            components=[container],
            allowed_mentions=NO_MENTIONS,
        )


def setup(bot: commands.Bot) -> None:
    bot.add_cog(Kotovasia(bot))
    logger.info("Ког Kotovasia загружен")
