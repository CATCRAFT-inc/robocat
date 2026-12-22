import aiosqlite
import asyncio
from pathlib import Path

DB_PATH = Path(__file__).parent / "db.sqlite"


async def dbInit(db_path: Path = DB_PATH):
    async with aiosqlite.connect(db_path) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS flags (
                entity_type TEXT NOT NULL,
                entity_id   INTEGER NOT NULL,
                flag        TEXT NOT NULL,
                value       TEXT,
                expires_at  INTEGER,
                PRIMARY KEY (entity_type, entity_id, flag)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS stats (
                user_id         INTEGER PRIMARY KEY,
                bugs_submitted  INTEGER DEFAULT 0,
                bugs_fixed      INTEGER DEFAULT 0,
                ideas_submitted INTEGER DEFAULT 0,
                ideas_added     INTEGER DEFAULT 0
            )
        """)
        # Расход токенов по суткам: источник (mention/aichat/background) × модель.
        # Аддитивно — существующие данные не трогает, миграции не требует.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS token_usage (
                day               TEXT NOT NULL,
                source            TEXT NOT NULL,
                model             TEXT NOT NULL,
                requests          INTEGER NOT NULL DEFAULT 0,
                prompt_tokens     INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day, source, model)
            )
        """)
        # Агрегированные продуктовые события без пользовательских текстов и ID.
        # Сутки считаются по Москве; kind/name образуют ограниченный словарь
        # событий, поэтому таблица остаётся компактной даже на длинной дистанции.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS event_metrics (
                day   TEXT NOT NULL,
                kind  TEXT NOT NULL,
                name  TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day, kind, name)
            )
        """)
        # Очередь /news хранится в БД, чтобы отложенные публикации переживали
        # рестарт и деплой. publish_at/claimed_at — Unix-время (UTC), поэтому
        # timezone хостинга не влияет на момент отправки.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS scheduled_news (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id   INTEGER NOT NULL,
                author_id    INTEGER NOT NULL,
                title        TEXT NOT NULL,
                body         TEXT NOT NULL,
                ping_role_id INTEGER,
                publish_at   INTEGER NOT NULL,
                claimed_at   INTEGER,
                created_at   INTEGER NOT NULL
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_scheduled_news_due
            ON scheduled_news (publish_at, claimed_at)
        """)
        # Привязки Minecraft ↔ Discord для моста CatCraftCore (Stage 5 / 5.5).
        # Источник правды — robocat SQLite; verified-cache.json в Java лишь офлайн-кэш.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS mc_links (
                mc_uuid          TEXT PRIMARY KEY,
                mc_nick          TEXT NOT NULL,
                discord_id       INTEGER UNIQUE NOT NULL,
                discord_name     TEXT,
                status           TEXT NOT NULL DEFAULT 'approved',
                approved_by      INTEGER,
                linked_at        INTEGER NOT NULL,
                updated_at       INTEGER NOT NULL,
                is_premium       INTEGER NOT NULL DEFAULT 0,
                password_hash    TEXT,
                trusted_ip       TEXT,
                trusted_ip_until INTEGER NOT NULL DEFAULT 0
            )
        """)
        # Идемпотентная миграция существующих баз mc_links (Stage 5 → Stage 5.5).
        cur = await db.execute("PRAGMA table_info(mc_links)")
        existing_mc_cols = {row[1] for row in await cur.fetchall()}
        for col_name, col_def in (
            ("is_premium", "INTEGER NOT NULL DEFAULT 0"),
            ("password_hash", "TEXT"),
            ("trusted_ip", "TEXT"),
            ("trusted_ip_until", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col_name not in existing_mc_cols:
                await db.execute(f"ALTER TABLE mc_links ADD COLUMN {col_name} {col_def}")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS zbt_applications (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                mc_uuid      TEXT NOT NULL,
                mc_nick      TEXT NOT NULL,
                discord_id   INTEGER NOT NULL,
                answers_json TEXT NOT NULL,
                status       TEXT NOT NULL DEFAULT 'pending',
                message_id   INTEGER,
                channel_id   INTEGER,
                created_at   INTEGER NOT NULL,
                decided_by   INTEGER,
                decided_at   INTEGER
            )
        """)
        # Легаси-зачистка таймеров квоты. Факты памяти (fact:%) отсюда убраны:
        # это данные юзеров, dbInit не должен их стирать (issue #6, возврат 25.07).
        await db.execute("DELETE FROM flags WHERE flag = 'ai_locked'")
        await db.commit()
    print(f"DB initialised at {db_path}")


if __name__ == '__main__':
    asyncio.run(dbInit())
