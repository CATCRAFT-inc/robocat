import asyncio
import logging
import subprocess
import sys
from unittest.mock import AsyncMock

import aiohttp
import disnake
import pytest

from bot.bot import (
    DISCORD_DNS_CACHE_TTL,
    DISCORD_KEEPALIVE_DEFAULT_INTERVAL,
    DISCORD_KEEPALIVE_REQUEST_TIMEOUT,
    DISCORD_KEEPALIVE_TIMEOUT,
    DISCORD_KEEPALIVE_URL,
    MainGuildBot,
)
from bot.discord_config import Guilds


def _make_bot() -> MainGuildBot:
    intents = disnake.Intents.default()
    intents.message_content = True
    return MainGuildBot(
        main_guild_id=Guilds.main,
        command_prefix="!",
        intents=intents,
    )


class _FakeResponse:
    def __init__(self, body: bytes = b"{}"):
        self._body = body
        self.read_called = False
        self.exited = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.exited = True
        return False

    async def read(self) -> bytes:
        self.read_called = True
        return self._body


class _FakeSession:
    def __init__(self, side_effects=None):
        self.closed = False
        self.calls: list[tuple[str, aiohttp.ClientTimeout]] = []
        self.responses: list[_FakeResponse] = []
        self._side_effects = list(side_effects or [])

    def get(self, url: str, *, timeout: aiohttp.ClientTimeout):
        self.calls.append((url, timeout))
        if self._side_effects:
            effect = self._side_effects.pop(0)
            if isinstance(effect, BaseException):
                raise effect
            self.responses.append(effect)
            return effect
        resp = _FakeResponse()
        self.responses.append(resp)
        return resp


def test_import_bot_module_without_running_event_loop():
    """Импорт `bot.bot` обязан работать синхронно (без running loop для TCPConnector)."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import asyncio, os; "
                "os.environ['DISCORD_TOKEN']='x'; "
                "import bot.bot as m; "
                "assert m.bot.http.connector is None"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"


@pytest.mark.asyncio
async def test_ensure_http_connector_sets_keepalive_and_dns_ttl_on_live_session():
    test_bot = _make_bot()

    async def _fake_request(route):
        return {
            "id": "1234567890",
            "username": "robocat-test",
            "discriminator": "0001",
            "avatar": None,
            "bot": True,
        }

    test_bot.http.request = _fake_request
    try:
        await test_bot.login("dummy-token")
        session = test_bot.http._HTTPClient__session
        assert isinstance(session, aiohttp.ClientSession)
        assert isinstance(session.connector, aiohttp.TCPConnector)
        assert session.connector._keepalive_timeout == 75.0
        assert session.connector._keepalive_timeout == DISCORD_KEEPALIVE_TIMEOUT
        assert session.connector._cached_hosts._ttl == 300
        assert session.connector._cached_hosts._ttl == DISCORD_DNS_CACHE_TTL
    finally:
        await test_bot.close()

    assert test_bot.http.connector.closed is True


@pytest.mark.asyncio
async def test_ensure_http_connector_replaces_closed_connector():
    test_bot = _make_bot()
    first = test_bot._ensure_http_connector()
    await first.close()
    assert first.closed is True

    second = test_bot._ensure_http_connector()
    try:
        assert second is not first
        assert second.closed is False
        assert second._keepalive_timeout == 75.0
        assert second._cached_hosts._ttl == 300
    finally:
        await second.close()


@pytest.mark.asyncio
async def test_ping_reads_and_releases_response_on_bot_http_session():
    test_bot = _make_bot()
    fake_session = _FakeSession()
    test_bot.http._HTTPClient__session = fake_session

    ok = await test_bot._ping_discord_keepalive()

    assert ok is True
    assert len(fake_session.calls) == 1
    url, timeout = fake_session.calls[0]
    assert url == "https://discord.com/api/v10/gateway"
    assert url == DISCORD_KEEPALIVE_URL
    assert timeout.total == DISCORD_KEEPALIVE_REQUEST_TIMEOUT
    assert fake_session.responses[0].read_called is True
    assert fake_session.responses[0].exited is True
    assert test_bot._keepalive_failures == 0


@pytest.mark.asyncio
async def test_ping_warns_only_from_third_consecutive_failure_and_resets(caplog):
    test_bot = _make_bot()
    fake_session = _FakeSession(
        side_effects=[
            asyncio.TimeoutError("t1"),
            OSError("t2"),
            asyncio.TimeoutError("t3"),
            asyncio.TimeoutError("t4"),
            _FakeResponse(),  # success resets counter
            OSError("t5"),
        ]
    )
    test_bot.http._HTTPClient__session = fake_session

    with caplog.at_level(logging.DEBUG, logger="robocat.bot"):
        assert await test_bot._ping_discord_keepalive() is False
        assert await test_bot._ping_discord_keepalive() is False
        bot_warnings = [
            r for r in caplog.records
            if r.name == "robocat.bot" and r.levelno >= logging.WARNING
        ]
        assert bot_warnings == []

        assert await test_bot._ping_discord_keepalive() is False
        assert await test_bot._ping_discord_keepalive() is False
        warnings = [
            r for r in caplog.records
            if r.name == "robocat.bot" and r.levelno == logging.WARNING
        ]
        assert len(warnings) == 2
        assert "3 подряд" in warnings[0].getMessage()
        assert "4 подряд" in warnings[1].getMessage()

        # Успех сбрасывает счётчик — следующий одиночный сбой снова только debug.
        assert await test_bot._ping_discord_keepalive() is True
        assert test_bot._keepalive_failures == 0
        assert await test_bot._ping_discord_keepalive() is False
        assert test_bot._keepalive_failures == 1
        assert len([
            r for r in caplog.records
            if r.name == "robocat.bot" and r.levelno == logging.WARNING
        ]) == 2


@pytest.mark.asyncio
async def test_ping_skips_when_session_missing_or_closed(caplog):
    test_bot = _make_bot()
    with caplog.at_level(logging.WARNING, logger="robocat.bot"):
        assert await test_bot._ping_discord_keepalive() is False

        closed_session = _FakeSession()
        closed_session.closed = True
        test_bot.http._HTTPClient__session = closed_session
        assert await test_bot._ping_discord_keepalive() is False
        assert closed_session.calls == []

    assert test_bot._keepalive_failures == 0
    assert [r for r in caplog.records if r.name == "robocat.bot"] == []


@pytest.mark.asyncio
async def test_keepalive_disabled_when_env_zero_or_negative(monkeypatch):
    test_bot = _make_bot()
    monkeypatch.setenv("DISCORD_KEEPALIVE_SECONDS", "0")
    assert test_bot._start_keepalive_task() is None
    assert test_bot._keepalive_task is None

    monkeypatch.setenv("DISCORD_KEEPALIVE_SECONDS", "-5")
    assert test_bot._start_keepalive_task() is None
    assert test_bot._keepalive_task is None


def test_keepalive_interval_parsing(monkeypatch):
    from bot.bot import _get_discord_keepalive_interval

    monkeypatch.delenv("DISCORD_KEEPALIVE_SECONDS", raising=False)
    assert _get_discord_keepalive_interval() == DISCORD_KEEPALIVE_DEFAULT_INTERVAL

    monkeypatch.setenv("DISCORD_KEEPALIVE_SECONDS", "20")
    assert _get_discord_keepalive_interval() == 20.0

    monkeypatch.setenv("DISCORD_KEEPALIVE_SECONDS", "0")
    assert _get_discord_keepalive_interval() == 0.0

    monkeypatch.setenv("DISCORD_KEEPALIVE_SECONDS", "not-a-number")
    assert _get_discord_keepalive_interval() == DISCORD_KEEPALIVE_DEFAULT_INTERVAL

    monkeypatch.setenv("DISCORD_KEEPALIVE_SECONDS", "nan")
    assert _get_discord_keepalive_interval() == DISCORD_KEEPALIVE_DEFAULT_INTERVAL

    monkeypatch.setenv("DISCORD_KEEPALIVE_SECONDS", "inf")
    assert _get_discord_keepalive_interval() == DISCORD_KEEPALIVE_DEFAULT_INTERVAL


@pytest.mark.asyncio
async def test_start_is_idempotent_and_close_cancels_task(monkeypatch):
    test_bot = _make_bot()
    monkeypatch.setenv("DISCORD_KEEPALIVE_SECONDS", "60")

    first_task = test_bot._start_keepalive_task()
    second_task = test_bot._start_keepalive_task()

    assert first_task is not None
    assert second_task is first_task
    assert not first_task.done()

    await test_bot.close()

    assert first_task.cancelled() or first_task.done()
    assert test_bot._keepalive_task is None


@pytest.mark.asyncio
async def test_start_runs_keepalive_and_on_ready_does_not_duplicate(monkeypatch):
    import bot.bot as bot_module

    test_bot = _make_bot()
    fake_session = _FakeSession()
    monkeypatch.setenv("DISCORD_KEEPALIVE_SECONDS", "0.02")

    async def _fake_login(token):
        test_bot._ensure_http_connector()
        test_bot.http._HTTPClient__session = fake_session

    connect_called = asyncio.Event()

    async def _fake_connect(*, reconnect=True, ignore_session_start_limit=False):
        connect_called.set()
        await asyncio.sleep(0.08)

    monkeypatch.setattr(test_bot, "login", _fake_login)
    monkeypatch.setattr(test_bot, "connect", _fake_connect)

    start_task = asyncio.create_task(test_bot.start("dummy-token"))
    await asyncio.wait_for(connect_called.wait(), timeout=2.0)

    keepalive_task = test_bot._keepalive_task
    assert keepalive_task is not None
    assert test_bot._start_keepalive_task() is keepalive_task

    await start_task
    assert keepalive_task.cancelled() or keepalive_task.done()
    assert len(fake_session.calls) >= 1
    assert fake_session.calls[0][0] == DISCORD_KEEPALIVE_URL
    await test_bot.http.connector.close()

    # Повторный on_ready на модульном боте тоже не плодит дубликаты.
    monkeypatch.setenv("DISCORD_KEEPALIVE_SECONDS", "60")
    monkeypatch.setattr(bot_module, "_greeted", True)
    monkeypatch.setattr(bot_module, "_lag_watchdog_task", AsyncMock())
    monkeypatch.setattr(bot_module.bot._connection, "user", disnake.utils.MISSING)
    # on_ready логирует bot.user.id — подменим временно user
    class _StubUser:
        id = 1
        def __str__(self):
            return "robocat"

    monkeypatch.setattr(bot_module.bot._connection, "user", _StubUser())
    try:
        await bot_module.on_ready()
        t1 = bot_module.bot._keepalive_task
        await bot_module.on_ready()
        t2 = bot_module.bot._keepalive_task
        assert t1 is not None
        assert t2 is t1
    finally:
        await bot_module.bot._stop_keepalive_task()
