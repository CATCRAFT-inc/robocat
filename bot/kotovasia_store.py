"""Общее SQLite WAL-хранилище Котовасии для Telegram и Discord.

Один и тот же модуль живёт в обоих ботах (`robocat` и `robocat-dev`).
На одном VDS оба процесса указывают `KOTOVASIA_DB_PATH` на общий файл
`/opt/robocat-shared/kotovasia.sqlite`. Все пишущие операции идут через
`BEGIN IMMEDIATE` с `journal_mode=WAL` и `busy_timeout=5000`, поэтому
одновременный `!хвост` или дуэль в TG и Discord сериализуются без гонок и дюпов.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from bot.cat_art import Look, new_look

logger = logging.getLogger("robocat.kotovasia.store")

MIN_TAIL = 1
MSK = timezone(timedelta(hours=3))
SYNC_TOKEN_TTL = 600  # 10 минут

DEFAULT_TG_MAIN_CHAT_ID = "-1002293079487"
DEFAULT_DS_MAIN_GUILD_ID = "1138425078493753366"
CATCRAFT_GROUP_PLAYER_ID = "-1002293079487"

CatDict = dict[str, Any]
_CORE_KEYS = frozenset({
    "id", "name", "tail", "day", "born", "partial_since",
    "wins", "losses", "won_cm", "lost_cm", "look", "synced_with",
})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cats (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    tail          INTEGER NOT NULL DEFAULT 1 CHECK (tail >= 1),
    day           TEXT NOT NULL DEFAULT '',
    born          TEXT NOT NULL,
    partial_since TEXT,
    wins          INTEGER NOT NULL DEFAULT 0,
    losses        INTEGER NOT NULL DEFAULT 0,
    won_cm        INTEGER,
    lost_cm       INTEGER,
    look_head     INTEGER NOT NULL,
    look_face     INTEGER NOT NULL,
    look_coat     INTEGER NOT NULL,
    look_pattern  TEXT NOT NULL,
    look_sky      INTEGER NOT NULL,
    extra_json    TEXT,
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS cat_accounts (
    platform      TEXT NOT NULL CHECK (platform IN ('tg', 'discord')),
    scope_id      TEXT NOT NULL,
    user_id       TEXT NOT NULL,
    cat_id        INTEGER NOT NULL REFERENCES cats(id) ON DELETE CASCADE,
    display_name  TEXT NOT NULL,
    linked_at     INTEGER NOT NULL,
    PRIMARY KEY (platform, scope_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_cat_accounts_cat_id
    ON cat_accounts (cat_id);

CREATE TABLE IF NOT EXISTS sync_tokens (
    token            TEXT PRIMARY KEY,
    code             TEXT NOT NULL UNIQUE,
    source_platform  TEXT NOT NULL CHECK (source_platform IN ('tg', 'discord')),
    source_scope_id  TEXT NOT NULL,
    source_user_id   TEXT NOT NULL,
    source_name      TEXT NOT NULL,
    created_at       INTEGER NOT NULL,
    expires_at       INTEGER NOT NULL,
    consumed_at      INTEGER
);

CREATE INDEX IF NOT EXISTS idx_sync_tokens_expires
    ON sync_tokens (expires_at);

CREATE TABLE IF NOT EXISTS kv_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def default_db_path() -> Path:
    env_path = os.getenv("KOTOVASIA_DB_PATH", "").strip()
    if env_path:
        return Path(env_path)
    return Path(__file__).resolve().parents[1] / "data" / "kotovasia.sqlite"


def tg_main_chat_id() -> str:
    return os.getenv("KOTOVASIA_TG_MAIN_CHAT_ID", DEFAULT_TG_MAIN_CHAT_ID).strip() or DEFAULT_TG_MAIN_CHAT_ID


def ds_main_guild_id() -> str:
    return os.getenv("KOTOVASIA_DS_MAIN_GUILD_ID", DEFAULT_DS_MAIN_GUILD_ID).strip() or DEFAULT_DS_MAIN_GUILD_ID


@dataclass(frozen=True)
class GrowResult:
    already_grown: bool
    before: int
    after: int
    delta: int
    text: str
    cat: CatDict
    created: bool


@dataclass(frozen=True)
class LeaderboardEntry:
    place: int
    user_id: str
    cat: CatDict


@dataclass(frozen=True)
class LeaderboardResult:
    entries: list[LeaderboardEntry]
    total_count: int
    me: LeaderboardEntry | None


@dataclass(frozen=True)
class DuelOutcome:
    status: str  # "ok" | "same_cat" | "author_poor" | "rival_poor"
    winner: CatDict | None = None
    loser: CatDict | None = None
    winner_user_id: str | None = None
    loser_user_id: str | None = None
    rival_tail: int = 0


@dataclass(frozen=True)
class SyncTokenResult:
    status: str  # "ok" | "already_linked" | "forbidden"
    token: str = ""
    code: str = ""
    expires_at: int = 0
    peer: dict[str, str] | None = None
    reason: str = ""


@dataclass(frozen=True)
class SyncRedeemResult:
    status: str  # "linked" | "conflict" | "already_same" | "already_linked_other" | "invalid" | "expired" | "same_platform" | "forbidden" | "cancelled"
    cat: CatDict | None = None
    token: str = ""
    tg_cat: CatDict | None = None
    discord_cat: CatDict | None = None
    peer_name: str = ""
    reason: str = ""


@dataclass(frozen=True)
class UnlinkResult:
    status: str  # "ok" | "not_linked"
    cat: CatDict | None = None
    former_peer: dict[str, str] | None = None


def _row_to_cat(
    row: sqlite3.Row,
    display_name: str,
    peer_row: sqlite3.Row | None = None,
) -> CatDict:
    cat: CatDict = {}
    extra_raw = row["extra_json"]
    if extra_raw:
        try:
            extra = json.loads(extra_raw)
            if isinstance(extra, dict):
                for k, v in extra.items():
                    if k not in _CORE_KEYS:
                        cat[k] = v
        except ValueError:
            pass
    cat.update({
        "id": int(row["id"]),
        "name": display_name,
        "tail": int(row["tail"]),
        "day": str(row["day"]),
        "born": str(row["born"]),
        "wins": int(row["wins"]),
        "losses": int(row["losses"]),
        "look": {
            "head": int(row["look_head"]),
            "face": int(row["look_face"]),
            "coat": int(row["look_coat"]),
            "pattern": str(row["look_pattern"]),
            "sky": int(row["look_sky"]),
        },
    })
    if row["partial_since"] is not None:
        cat["partial_since"] = str(row["partial_since"])
    if row["won_cm"] is not None:
        cat["won_cm"] = int(row["won_cm"])
    if row["lost_cm"] is not None:
        cat["lost_cm"] = int(row["lost_cm"])
    if peer_row is not None:
        cat["synced_with"] = {
            "platform": str(peer_row["platform"]),
            "scope_id": str(peer_row["scope_id"]),
            "user_id": str(peer_row["user_id"]),
            "display_name": str(peer_row["display_name"]),
        }
    else:
        cat["synced_with"] = None
    return cat


class KotovasiaStore:
    """Транзакционное хранилище Котовасии поверх SQLite WAL."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else default_db_path()
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self.db_path,
            timeout=5.0,
            isolation_level=None,  # явные BEGIN IMMEDIATE / COMMIT / ROLLBACK
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def ensure_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA_SQL)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR IGNORE INTO kv_meta (key, value) VALUES ('schema_version', '1')"
            )
            conn.execute("COMMIT")
            self._initialized = True
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _open(self) -> sqlite3.Connection:
        if not self._initialized or not self.db_path.exists():
            self.ensure_schema()
        return self._connect()

    # ─────────────────────────── meta ───────────────────────────

    def set_meta(self, key: str, value: str) -> None:
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO kv_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_meta(self, key: str, default: str = "") -> str:
        conn = self._open()
        try:
            row = conn.execute("SELECT value FROM kv_meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default
        finally:
            conn.close()

    # ─────────────────────────── internal helpers ───────────────────────────

    @staticmethod
    def _used_looks(conn: sqlite3.Connection, platform: str, scope_id: str) -> set[Look]:
        rows = conn.execute(
            """
            SELECT c.look_head, c.look_face, c.look_coat, c.look_pattern, c.look_sky
            FROM cat_accounts a
            JOIN cats c ON c.id = a.cat_id
            WHERE a.platform = ? AND a.scope_id = ?
            """,
            (platform, scope_id),
        ).fetchall()
        return {
            Look(int(r["look_head"]), int(r["look_face"]), int(r["look_coat"]),
                 str(r["look_pattern"]), int(r["look_sky"]))
            for r in rows
        }

    @staticmethod
    def _find_peer(conn: sqlite3.Connection, cat_id: int, platform: str) -> sqlite3.Row | None:
        return conn.execute(
            """
            SELECT platform, scope_id, user_id, display_name
            FROM cat_accounts
            WHERE cat_id = ? AND platform != ?
            LIMIT 1
            """,
            (cat_id, platform),
        ).fetchone()

    @classmethod
    def _fetch_account_cat(
        cls, conn: sqlite3.Connection, platform: str, scope_id: str, user_id: str
    ) -> CatDict | None:
        row = conn.execute(
            """
            SELECT c.*, a.display_name
            FROM cat_accounts a
            JOIN cats c ON c.id = a.cat_id
            WHERE a.platform = ? AND a.scope_id = ? AND a.user_id = ?
            """,
            (platform, scope_id, user_id),
        ).fetchone()
        if row is None:
            return None
        peer = cls._find_peer(conn, int(row["id"]), platform)
        return _row_to_cat(row, str(row["display_name"]), peer)

    @classmethod
    def _insert_new_cat(
        cls,
        conn: sqlite3.Connection,
        platform: str,
        scope_id: str,
        user_id: str,
        display_name: str,
        today_str: str,
        *,
        tail: int = MIN_TAIL,
        day: str = "",
        born: str | None = None,
        partial_since: str | None = None,
        wins: int = 0,
        losses: int = 0,
        won_cm: int | None = 0,
        lost_cm: int | None = 0,
        look: Look | None = None,
        extra: dict[str, Any] | None = None,
        now_ts: int | None = None,
    ) -> CatDict:
        ts = int(time.time()) if now_ts is None else now_ts
        if look is None:
            used = cls._used_looks(conn, platform, scope_id)
            look = new_look(used)
        extra_json = json.dumps(extra, ensure_ascii=False) if extra else None
        cur = conn.execute(
            """
            INSERT INTO cats (
                tail, day, born, partial_since, wins, losses, won_cm, lost_cm,
                look_head, look_face, look_coat, look_pattern, look_sky,
                extra_json, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                max(MIN_TAIL, int(tail)),
                day,
                born or today_str,
                partial_since,
                int(wins),
                int(losses),
                won_cm,
                lost_cm,
                look.head,
                look.face,
                look.coat,
                look.pattern,
                look.sky,
                extra_json,
                ts,
                ts,
            ),
        )
        cat_id = int(cur.lastrowid)
        conn.execute(
            """
            INSERT INTO cat_accounts (platform, scope_id, user_id, cat_id, display_name, linked_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (platform, scope_id, user_id, cat_id, display_name, ts),
        )
        cat = cls._fetch_account_cat(conn, platform, scope_id, user_id)
        assert cat is not None
        return cat

    @staticmethod
    def _is_sync_allowed(platform: str, scope_id: str, user_id: str) -> tuple[bool, str]:
        if platform == "tg":
            if user_id == CATCRAFT_GROUP_PLAYER_ID:
                return False, "Общего кота беседы Кошкокрафт нельзя синхронизировать с личным аккаунтом."
            if scope_id != tg_main_chat_id():
                return False, "Синхронизация с Discord работает только для кота из беседы Кошкокрафта."
            return True, ""
        if platform == "discord":
            if scope_id != ds_main_guild_id():
                return False, "Синхронизация с Telegram доступна только на сервере Кошкокрафт."
            return True, ""
        return False, "Неизвестная платформа."

    # ─────────────────────────── JSON migration ───────────────────────────

    def migrate_from_json(self, json_path: Path, today_str: str) -> int:
        """Разовая идемпотентная миграция legacy `kotovasia.json` в SQLite.

        Если в таблице `cats` уже есть данные или миграция уже отмечена в `kv_meta`,
        ничего не делает. Повреждённый JSON карантинит рядом (как старый `_quarantine`).
        """
        if not json_path.exists():
            return 0
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            already = conn.execute(
                "SELECT 1 FROM kv_meta WHERE key = 'migrated_from_json'"
            ).fetchone()
            has_tg_cats = conn.execute(
                "SELECT 1 FROM cat_accounts WHERE platform = 'tg' LIMIT 1"
            ).fetchone()
            if already is not None or has_tg_cats is not None:
                conn.execute("COMMIT")
                return 0

            try:
                loaded = json.loads(json_path.read_text("utf-8"))
            except ValueError:
                self._quarantine_json(json_path, "не разбирается как JSON")
                conn.execute("COMMIT")
                return 0

            if not isinstance(loaded, dict):
                self._quarantine_json(json_path, "верхний уровень не объект")
                conn.execute("COMMIT")
                return 0

            ts = int(time.time())
            migrated = 0
            for chat_key, players in loaded.items():
                if not isinstance(players, dict):
                    continue
                scope_id = str(chat_key)
                used: set[Look] = set()
                for raw_cat in players.values():
                    if isinstance(raw_cat, dict) and "look" in raw_cat:
                        used.add(Look(**raw_cat["look"]))

                for user_key, raw_cat in players.items():
                    if not isinstance(raw_cat, dict):
                        continue
                    tail_val = raw_cat.get("tail", MIN_TAIL)
                    if type(tail_val) is not int:
                        raise ValueError(f"Повреждена длина хвоста у {scope_id}/{user_key}")
                    tail = max(MIN_TAIL, tail_val)

                    if "look" in raw_cat:
                        look = Look(**raw_cat["look"])
                    else:
                        look = new_look(used)
                        used.add(look)

                    day = str(raw_cat.get("day", ""))
                    if "born" in raw_cat:
                        born = str(raw_cat["born"])
                        partial_since = raw_cat.get("partial_since")
                        wins = int(raw_cat.get("wins", 0))
                        losses = int(raw_cat.get("losses", 0))
                        # Сохраняем отсутствие won_cm/lost_cm (старые бои без суммы) как NULL.
                        won_cm = int(raw_cat["won_cm"]) if "won_cm" in raw_cat and raw_cat["won_cm"] is not None else (0 if wins == 0 else None)
                        lost_cm = int(raw_cat["lost_cm"]) if "lost_cm" in raw_cat and raw_cat["lost_cm"] is not None else (0 if losses == 0 else None)
                    else:
                        born = day or today_str
                        partial_since = today_str
                        wins = 0
                        losses = 0
                        won_cm = 0
                        lost_cm = 0

                    extra = {k: v for k, v in raw_cat.items() if k not in _CORE_KEYS}
                    self._insert_new_cat(
                        conn,
                        "tg",
                        scope_id,
                        str(user_key),
                        str(raw_cat.get("name", "Без имени")),
                        today_str,
                        tail=tail,
                        day=day,
                        born=born,
                        partial_since=partial_since,
                        wins=wins,
                        losses=losses,
                        won_cm=won_cm,
                        lost_cm=lost_cm,
                        look=look,
                        extra=extra or None,
                        now_ts=ts,
                    )
                    migrated += 1

            conn.execute(
                "INSERT OR REPLACE INTO kv_meta (key, value) VALUES ('migrated_from_json', ?)",
                (datetime.now(MSK).isoformat(),),
            )
            conn.execute("COMMIT")
            logger.info("Котовасия: мигрировано %d котов из %s в %s", migrated, json_path, self.db_path)
            return migrated
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _quarantine_json(json_path: Path, why: str) -> None:
        broken = json_path.with_name(
            f"{json_path.name}.broken-{datetime.now(MSK):%Y%m%d-%H%M%S}-{secrets.token_hex(4)}"
        )
        logger.error("Файл Котовасии %s, откладываю в %s", why, broken)
        os.replace(json_path, broken)

    # ─────────────────────────── gameplay operations ───────────────────────────

    def get_cat(self, platform: str, scope_id: str, user_id: str) -> CatDict | None:
        conn = self._open()
        try:
            return self._fetch_account_cat(conn, platform, str(scope_id), str(user_id))
        finally:
            conn.close()

    def get_or_create_cat(
        self,
        platform: str,
        scope_id: str,
        user_id: str,
        display_name: str,
        today_str: str,
    ) -> tuple[CatDict, bool]:
        scope_s, user_s = str(scope_id), str(user_id)
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = self._fetch_account_cat(conn, platform, scope_s, user_s)
            if existing is not None:
                if existing["name"] != display_name:
                    conn.execute(
                        "UPDATE cat_accounts SET display_name = ? "
                        "WHERE platform = ? AND scope_id = ? AND user_id = ?",
                        (display_name, platform, scope_s, user_s),
                    )
                    existing["name"] = display_name
                conn.execute("COMMIT")
                return existing, False
            cat = self._insert_new_cat(conn, platform, scope_s, user_s, display_name, today_str)
            conn.execute("COMMIT")
            return cat, True
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_scope_cats(self, platform: str, scope_id: str) -> dict[str, CatDict]:
        scope_s = str(scope_id)
        conn = self._open()
        try:
            rows = conn.execute(
                """
                SELECT c.*, a.user_id, a.display_name
                FROM cat_accounts a
                JOIN cats c ON c.id = a.cat_id
                WHERE a.platform = ? AND a.scope_id = ?
                """,
                (platform, scope_s),
            ).fetchall()
            out: dict[str, CatDict] = {}
            for row in rows:
                peer = self._find_peer(conn, int(row["id"]), platform)
                out[str(row["user_id"])] = _row_to_cat(row, str(row["display_name"]), peer)
            return out
        finally:
            conn.close()

    def get_leaderboard(
        self,
        platform: str,
        scope_id: str,
        user_id: str | None = None,
        limit: int = 10,
    ) -> LeaderboardResult:
        scope_s = str(scope_id)
        user_s = str(user_id) if user_id is not None else None
        conn = self._open()
        try:
            rows = conn.execute(
                """
                SELECT c.*, a.user_id, a.display_name
                FROM cat_accounts a
                JOIN cats c ON c.id = a.cat_id
                WHERE a.platform = ? AND a.scope_id = ?
                ORDER BY c.tail DESC, c.wins DESC, c.id ASC
                """,
                (platform, scope_s),
            ).fetchall()
            total = len(rows)
            entries: list[LeaderboardEntry] = []
            me: LeaderboardEntry | None = None
            for idx, row in enumerate(rows, start=1):
                uid = str(row["user_id"])
                if idx <= limit or (user_s is not None and uid == user_s):
                    peer = self._find_peer(conn, int(row["id"]), platform)
                    cat = _row_to_cat(row, str(row["display_name"]), peer)
                    entry = LeaderboardEntry(place=idx, user_id=uid, cat=cat)
                    if idx <= limit:
                        entries.append(entry)
                    if user_s is not None and uid == user_s:
                        me = entry
            return LeaderboardResult(entries=entries, total_count=total, me=me)
        finally:
            conn.close()

    def grow_cat(
        self,
        platform: str,
        scope_id: str,
        user_id: str,
        display_name: str,
        today_str: str,
        roll_fn: Callable[[], tuple[int, str]],
    ) -> GrowResult:
        scope_s, user_s = str(scope_id), str(user_id)
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = self._fetch_account_cat(conn, platform, scope_s, user_s)
            created = existing is None
            if existing is None:
                cat = self._insert_new_cat(conn, platform, scope_s, user_s, display_name, today_str)
            else:
                cat = existing
                if cat["name"] != display_name:
                    conn.execute(
                        "UPDATE cat_accounts SET display_name = ? "
                        "WHERE platform = ? AND scope_id = ? AND user_id = ?",
                        (display_name, platform, scope_s, user_s),
                    )
                    cat["name"] = display_name

            before = int(cat["tail"])
            if cat["day"] == today_str:
                conn.execute("COMMIT")
                return GrowResult(
                    already_grown=True,
                    before=before,
                    after=before,
                    delta=0,
                    text="",
                    cat=cat,
                    created=False,
                )

            raw_delta, text = roll_fn()
            after = max(MIN_TAIL, before + int(raw_delta))
            delta = after - before
            ts = int(time.time())
            conn.execute(
                "UPDATE cats SET tail = ?, day = ?, updated_at = ? WHERE id = ?",
                (after, today_str, ts, int(cat["id"])),
            )
            updated = self._fetch_account_cat(conn, platform, scope_s, user_s)
            assert updated is not None
            conn.execute("COMMIT")
            return GrowResult(
                already_grown=False,
                before=before,
                after=after,
                delta=delta,
                text=text,
                cat=updated,
                created=created,
            )
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def settle_duel(
        self,
        platform: str,
        scope_id: str,
        author_id: str,
        rival_id: str,
        rival_name: str,
        stake: int,
        winner_is_author: bool,
    ) -> DuelOutcome:
        scope_s, author_s, rival_s = str(scope_id), str(author_id), str(rival_id)
        if author_s == rival_s:
            return DuelOutcome(status="same_cat")
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            author_cat = self._fetch_account_cat(conn, platform, scope_s, author_s)
            rival_cat = self._fetch_account_cat(conn, platform, scope_s, rival_s)

            if author_cat is None or int(author_cat["tail"]) - MIN_TAIL < stake or stake <= 0:
                conn.execute("COMMIT")
                return DuelOutcome(status="author_poor")

            rival_tail = int(rival_cat["tail"]) if rival_cat is not None else 0
            if rival_cat is None or rival_tail - MIN_TAIL < stake:
                conn.execute("COMMIT")
                return DuelOutcome(status="rival_poor", rival_tail=rival_tail)

            if int(author_cat["id"]) == int(rival_cat["id"]):
                conn.execute("COMMIT")
                return DuelOutcome(status="same_cat")

            if rival_cat["name"] != rival_name:
                conn.execute(
                    "UPDATE cat_accounts SET display_name = ? "
                    "WHERE platform = ? AND scope_id = ? AND user_id = ?",
                    (rival_name, platform, scope_s, rival_s),
                )
                rival_cat["name"] = rival_name

            if winner_is_author:
                win_cat, win_uid = author_cat, author_s
                loss_cat, loss_uid = rival_cat, rival_s
            else:
                win_cat, win_uid = rival_cat, rival_s
                loss_cat, loss_uid = author_cat, author_s

            ts = int(time.time())
            new_win_tail = int(win_cat["tail"]) + stake
            new_loss_tail = int(loss_cat["tail"]) - stake
            new_wins = int(win_cat["wins"]) + 1
            new_losses = int(loss_cat["losses"]) + 1
            # У старого профиля до переноса сумма неизвестна — не выдумываем её.
            new_won_cm = (
                int(win_cat.get("won_cm", 0)) + stake
                if ("won_cm" in win_cat or int(win_cat["wins"]) == 0)
                else None
            )
            new_lost_cm = (
                int(loss_cat.get("lost_cm", 0)) + stake
                if ("lost_cm" in loss_cat or int(loss_cat["losses"]) == 0)
                else None
            )

            conn.execute(
                "UPDATE cats SET tail = ?, wins = ?, won_cm = ?, updated_at = ? WHERE id = ?",
                (new_win_tail, new_wins, new_won_cm, ts, int(win_cat["id"])),
            )
            conn.execute(
                "UPDATE cats SET tail = ?, losses = ?, lost_cm = ?, updated_at = ? WHERE id = ?",
                (new_loss_tail, new_losses, new_lost_cm, ts, int(loss_cat["id"])),
            )
            winner_after = self._fetch_account_cat(conn, platform, scope_s, win_uid)
            loser_after = self._fetch_account_cat(conn, platform, scope_s, loss_uid)
            conn.execute("COMMIT")
            return DuelOutcome(
                status="ok",
                winner=winner_after,
                loser=loser_after,
                winner_user_id=win_uid,
                loser_user_id=loss_uid,
            )
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # ─────────────────────────── cross-platform sync ───────────────────────────

    def create_sync_token(
        self,
        platform: str,
        scope_id: str,
        user_id: str,
        display_name: str,
        *,
        now_ts: int | None = None,
    ) -> SyncTokenResult:
        scope_s, user_s = str(scope_id), str(user_id)
        allowed, reason = self._is_sync_allowed(platform, scope_s, user_s)
        if not allowed:
            return SyncTokenResult(status="forbidden", reason=reason)

        ts = int(time.time()) if now_ts is None else now_ts
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM sync_tokens WHERE expires_at <= ? OR consumed_at IS NOT NULL",
                (ts,),
            )
            existing = self._fetch_account_cat(conn, platform, scope_s, user_s)
            if existing is not None and existing.get("synced_with") is not None:
                conn.execute("COMMIT")
                return SyncTokenResult(
                    status="already_linked",
                    peer=existing["synced_with"],
                )

            conn.execute(
                "DELETE FROM sync_tokens "
                "WHERE source_platform = ? AND source_scope_id = ? AND source_user_id = ?",
                (platform, scope_s, user_s),
            )
            token = secrets.token_urlsafe(12)
            code = ""
            for _ in range(32):
                candidate = f"{secrets.randbelow(1_000_000):06d}"
                if conn.execute("SELECT 1 FROM sync_tokens WHERE code = ?", (candidate,)).fetchone() is None:
                    code = candidate
                    break
            if not code:
                raise RuntimeError("Не удалось подобрать уникальный код синхронизации")
            expires_at = ts + SYNC_TOKEN_TTL
            conn.execute(
                """
                INSERT INTO sync_tokens (
                    token, code, source_platform, source_scope_id, source_user_id,
                    source_name, created_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (token, code, platform, scope_s, user_s, display_name, ts, expires_at),
            )
            conn.execute("COMMIT")
            return SyncTokenResult(status="ok", token=token, code=code, expires_at=expires_at)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def redeem_sync_token(
        self,
        identifier: str,
        platform: str,
        scope_id: str,
        user_id: str,
        display_name: str,
        today_str: str,
        *,
        choice: str | None = None,  # None | "tg" | "discord" | "cancel"
        now_ts: int | None = None,
    ) -> SyncRedeemResult:
        raw = identifier.strip()
        if raw and all(ch.isdigit() or ch in " -" for ch in raw):
            digits = "".join(ch for ch in raw if ch.isdigit())
            normalized_code = digits if len(digits) == 6 else ""
        else:
            normalized_code = ""
        scope_s, user_s = str(scope_id), str(user_id)
        allowed, reason = self._is_sync_allowed(platform, scope_s, user_s)
        if not allowed:
            return SyncRedeemResult(status="forbidden", reason=reason)

        ts = int(time.time()) if now_ts is None else now_ts
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM sync_tokens WHERE token = ? OR (? != '' AND code = ?)",
                (raw, normalized_code, normalized_code),
            ).fetchone()
            if row is None or row["consumed_at"] is not None:
                conn.execute("COMMIT")
                return SyncRedeemResult(status="invalid", reason="Код не найден или уже использован.")
            if int(row["expires_at"]) <= ts:
                conn.execute("DELETE FROM sync_tokens WHERE token = ?", (row["token"],))
                conn.execute("COMMIT")
                return SyncRedeemResult(status="expired", reason="Код истёк (действует 10 минут). Запроси новый.")

            tok = str(row["token"])
            src_platform = str(row["source_platform"])
            src_scope = str(row["source_scope_id"])
            src_user = str(row["source_user_id"])
            src_name = str(row["source_name"])

            if src_platform == platform:
                conn.execute("COMMIT")
                return SyncRedeemResult(
                    status="same_platform",
                    reason="Этот код нужно ввести на другой платформе (Telegram ↔ Discord).",
                )

            if choice == "cancel":
                conn.execute("UPDATE sync_tokens SET consumed_at = ? WHERE token = ?", (ts, tok))
                conn.execute("COMMIT")
                return SyncRedeemResult(status="cancelled")

            src_cat = self._fetch_account_cat(conn, src_platform, src_scope, src_user)
            dst_cat = self._fetch_account_cat(conn, platform, scope_s, user_s)

            # Уже связаны друг с другом?
            if src_cat is not None and dst_cat is not None and int(src_cat["id"]) == int(dst_cat["id"]):
                conn.execute("UPDATE sync_tokens SET consumed_at = ? WHERE token = ?", (ts, tok))
                conn.execute("COMMIT")
                return SyncRedeemResult(status="already_same", cat=dst_cat, peer_name=src_name)

            # Кто-то из них уже связан с ДРУГИМ аккаунтом противоположной платформы?
            if (src_cat is not None and src_cat.get("synced_with") is not None) or (
                dst_cat is not None and dst_cat.get("synced_with") is not None
            ):
                conn.execute("COMMIT")
                return SyncRedeemResult(
                    status="already_linked_other",
                    reason="Один из аккаунтов уже синхронизирован с другим котом. Сначала отвяжи старую связь.",
                )

            # Кейс 1: оба уже имеют своих разных котов → спрашиваем выбор!
            if src_cat is not None and dst_cat is not None:
                tg_cat = src_cat if src_platform == "tg" else dst_cat
                ds_cat = src_cat if src_platform == "discord" else dst_cat
                if choice not in ("tg", "discord"):
                    conn.execute("COMMIT")
                    return SyncRedeemResult(
                        status="conflict",
                        token=tok,
                        tg_cat=tg_cat,
                        discord_cat=ds_cat,
                        peer_name=src_name,
                    )

                keep_cat = tg_cat if choice == "tg" else ds_cat
                drop_cat = ds_cat if choice == "tg" else tg_cat
                keep_id = int(keep_cat["id"])
                drop_id = int(drop_cat["id"])
                # Анти-дюп: если в любой из платформ сегодня уже растили хвост — замок остаётся.
                merged_day = max(str(tg_cat["day"]), str(ds_cat["day"]))
                conn.execute(
                    "UPDATE cats SET day = ?, updated_at = ? WHERE id = ?",
                    (merged_day, ts, keep_id),
                )
                # Перепривязываем аккаунт с drop_id на keep_id.
                if int(src_cat["id"]) == drop_id:
                    conn.execute(
                        "UPDATE cat_accounts SET cat_id = ?, display_name = ?, linked_at = ? "
                        "WHERE platform = ? AND scope_id = ? AND user_id = ?",
                        (keep_id, src_name, ts, src_platform, src_scope, src_user),
                    )
                else:
                    conn.execute(
                        "UPDATE cat_accounts SET cat_id = ?, display_name = ?, linked_at = ? "
                        "WHERE platform = ? AND scope_id = ? AND user_id = ?",
                        (keep_id, display_name, ts, platform, scope_s, user_s),
                    )
                conn.execute(
                    "DELETE FROM cats WHERE id = ? AND NOT EXISTS "
                    "(SELECT 1 FROM cat_accounts WHERE cat_id = ?)",
                    (drop_id, drop_id),
                )
                conn.execute("UPDATE sync_tokens SET consumed_at = ? WHERE token = ?", (ts, tok))
                merged = self._fetch_account_cat(conn, platform, scope_s, user_s)
                conn.execute("COMMIT")
                return SyncRedeemResult(status="linked", cat=merged, peer_name=src_name)

            # Кейс 2: кот есть только у создателя токена → подключаем активатора к нему
            if src_cat is not None and dst_cat is None:
                conn.execute(
                    """
                    INSERT INTO cat_accounts (platform, scope_id, user_id, cat_id, display_name, linked_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (platform, scope_s, user_s, int(src_cat["id"]), display_name, ts),
                )
                conn.execute("UPDATE sync_tokens SET consumed_at = ? WHERE token = ?", (ts, tok))
                linked = self._fetch_account_cat(conn, platform, scope_s, user_s)
                conn.execute("COMMIT")
                return SyncRedeemResult(status="linked", cat=linked, peer_name=src_name)

            # Кейс 3: кот есть только у активатора → подключаем создателя токена к нему
            if dst_cat is not None and src_cat is None:
                conn.execute(
                    """
                    INSERT INTO cat_accounts (platform, scope_id, user_id, cat_id, display_name, linked_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (src_platform, src_scope, src_user, int(dst_cat["id"]), src_name, ts),
                )
                conn.execute("UPDATE sync_tokens SET consumed_at = ? WHERE token = ?", (ts, tok))
                linked = self._fetch_account_cat(conn, platform, scope_s, user_s)
                conn.execute("COMMIT")
                return SyncRedeemResult(status="linked", cat=linked, peer_name=src_name)

            # Кейс 4: ни у кого ещё нет кота → создаём одного общего и привязываем обоих
            new_cat_row = self._insert_new_cat(
                conn, platform, scope_s, user_s, display_name, today_str, now_ts=ts
            )
            conn.execute(
                """
                INSERT INTO cat_accounts (platform, scope_id, user_id, cat_id, display_name, linked_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (src_platform, src_scope, src_user, int(new_cat_row["id"]), src_name, ts),
            )
            conn.execute("UPDATE sync_tokens SET consumed_at = ? WHERE token = ?", (ts, tok))
            linked = self._fetch_account_cat(conn, platform, scope_s, user_s)
            conn.execute("COMMIT")
            return SyncRedeemResult(status="linked", cat=linked, peer_name=src_name)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def unlink_account(
        self,
        platform: str,
        scope_id: str,
        user_id: str,
        *,
        now_ts: int | None = None,
    ) -> UnlinkResult:
        """Отвязывает аккаунт от общего кота, клонируя текущее состояние (вкл. `day`)."""
        scope_s, user_s = str(scope_id), str(user_id)
        ts = int(time.time()) if now_ts is None else now_ts
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT c.*, a.display_name
                FROM cat_accounts a
                JOIN cats c ON c.id = a.cat_id
                WHERE a.platform = ? AND a.scope_id = ? AND a.user_id = ?
                """,
                (platform, scope_s, user_s),
            ).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return UnlinkResult(status="not_linked")
            cat_id = int(row["id"])
            peer = self._find_peer(conn, cat_id, platform)
            if peer is None:
                conn.execute("COMMIT")
                return UnlinkResult(status="not_linked")

            former_peer = {
                "platform": str(peer["platform"]),
                "scope_id": str(peer["scope_id"]),
                "user_id": str(peer["user_id"]),
                "display_name": str(peer["display_name"]),
            }
            cur = conn.execute(
                """
                INSERT INTO cats (
                    tail, day, born, partial_since, wins, losses, won_cm, lost_cm,
                    look_head, look_face, look_coat, look_pattern, look_sky,
                    extra_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["tail"],
                    row["day"],
                    row["born"],
                    row["partial_since"],
                    row["wins"],
                    row["losses"],
                    row["won_cm"],
                    row["lost_cm"],
                    row["look_head"],
                    row["look_face"],
                    row["look_coat"],
                    row["look_pattern"],
                    row["look_sky"],
                    row["extra_json"],
                    ts,
                    ts,
                ),
            )
            new_cat_id = int(cur.lastrowid)
            conn.execute(
                "UPDATE cat_accounts SET cat_id = ?, linked_at = ? "
                "WHERE platform = ? AND scope_id = ? AND user_id = ?",
                (new_cat_id, ts, platform, scope_s, user_s),
            )
            cat_after = self._fetch_account_cat(conn, platform, scope_s, user_s)
            conn.execute("COMMIT")
            return UnlinkResult(status="ok", cat=cat_after, former_peer=former_peer)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # ─────────────────────────── test / admin helpers ───────────────────────────

    def put_cat_for_tests(
        self,
        platform: str,
        scope_id: str,
        user_id: str,
        cat: CatDict,
        today_str: str,
    ) -> CatDict:
        """Прямая вставка/обновление профиля кота (для тестов и ручной миграции)."""
        scope_s, user_s = str(scope_id), str(user_id)
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = self._fetch_account_cat(conn, platform, scope_s, user_s)
            ts = int(time.time())
            look_d = cat["look"]
            look = Look(**look_d) if isinstance(look_d, dict) else look_d
            extra = {k: v for k, v in cat.items() if k not in _CORE_KEYS}
            extra_json = json.dumps(extra, ensure_ascii=False) if extra else None
            wins = int(cat.get("wins", 0))
            losses = int(cat.get("losses", 0))
            won_cm = int(cat["won_cm"]) if "won_cm" in cat and cat["won_cm"] is not None else (0 if wins == 0 else None)
            lost_cm = int(cat["lost_cm"]) if "lost_cm" in cat and cat["lost_cm"] is not None else (0 if losses == 0 else None)
            if existing is not None:
                conn.execute(
                    """
                    UPDATE cats SET
                        tail = ?, day = ?, born = ?, partial_since = ?,
                        wins = ?, losses = ?, won_cm = ?, lost_cm = ?,
                        look_head = ?, look_face = ?, look_coat = ?, look_pattern = ?, look_sky = ?,
                        extra_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        max(MIN_TAIL, int(cat["tail"])),
                        str(cat.get("day", "")),
                        str(cat.get("born", today_str)),
                        cat.get("partial_since"),
                        wins,
                        losses,
                        won_cm,
                        lost_cm,
                        look.head,
                        look.face,
                        look.coat,
                        look.pattern,
                        look.sky,
                        extra_json,
                        ts,
                        int(existing["id"]),
                    ),
                )
                conn.execute(
                    "UPDATE cat_accounts SET display_name = ? "
                    "WHERE platform = ? AND scope_id = ? AND user_id = ?",
                    (str(cat.get("name", existing["name"])), platform, scope_s, user_s),
                )
                out = self._fetch_account_cat(conn, platform, scope_s, user_s)
            else:
                out = self._insert_new_cat(
                    conn,
                    platform,
                    scope_s,
                    user_s,
                    str(cat.get("name", "Кот")),
                    today_str,
                    tail=int(cat["tail"]),
                    day=str(cat.get("day", "")),
                    born=str(cat.get("born", today_str)),
                    partial_since=cat.get("partial_since"),
                    wins=wins,
                    losses=losses,
                    won_cm=won_cm,
                    lost_cm=lost_cm,
                    look=look,
                    extra=extra or None,
                    now_ts=ts,
                )
            conn.execute("COMMIT")
            assert out is not None
            return out
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
