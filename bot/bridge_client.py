"""Асинхронный клиент моста CatCraftCore (discordbridge) ↔ robocat (mc_bridge) v1.

Строго следует контракту HMAC-SHA256:
- Заголовки: `X-CatCraft-Timestamp`, `X-CatCraft-Signature`
- Подпись: lowercase hex HMAC-SHA256(secret, "<ts>\\n<METHOD>\\n<path_with_query>\\n<raw_body>")
- Для WebSocket handshake: METHOD = GET, path_with_query = "/ws/v1/events", raw_body = ""
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp

logger = logging.getLogger("robocat.bridge_client")

WS_EVENTS_PATH = "/ws/v1/events"
HEADER_TIMESTAMP = "X-CatCraft-Timestamp"
HEADER_SIGNATURE = "X-CatCraft-Signature"
TIMESTAMP_MAX_SKEW = 60
HEARTBEAT_INTERVAL = 20.0
RECONNECT_MIN_DELAY = 2.0
RECONNECT_MAX_DELAY = 30.0
EVENT_DEDUP_LIMIT = 500


class BridgeError(RuntimeError):
    """Ошибка ответа или протокола моста CatCraftCore."""

    def __init__(self, error: str, message: str = "", status: int | None = None):
        self.error = error
        self.message = message or error
        self.status = status
        super().__init__(f"{error}: {self.message}" if message else error)


def sign_request(
    secret: str,
    timestamp: str | int,
    method: str,
    path_with_query: str,
    raw_body: bytes | str = b"",
) -> str:
    """Вычислить lowercase hex HMAC-SHA256 подпись по контракту v1."""
    body_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    prefix = f"{timestamp}\n{method.upper()}\n{path_with_query}\n".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), prefix + body_bytes, hashlib.sha256).hexdigest()


def auth_headers(
    secret: str,
    method: str,
    path_with_query: str,
    raw_body: bytes | str = b"",
    *,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Сформировать заголовки аутентификации HMAC-SHA256."""
    ts = str(int(time.time()) if timestamp is None else int(timestamp))
    return {
        HEADER_TIMESTAMP: ts,
        HEADER_SIGNATURE: sign_request(secret, ts, method, path_with_query, raw_body),
    }


def verify_signature(
    secret: str,
    timestamp: str | None,
    signature: str | None,
    method: str,
    path_with_query: str,
    raw_body: bytes | str = b"",
    *,
    now: float | None = None,
    max_skew_seconds: int = TIMESTAMP_MAX_SKEW,
) -> bool:
    """Проверить подпись и окно допустимого времени (±60с по умолчанию)."""
    if not secret or not timestamp or not signature:
        return False
    try:
        ts_int = int(timestamp)
    except (TypeError, ValueError):
        return False
    current = time.time() if now is None else now
    if abs(current - ts_int) > max_skew_seconds:
        return False
    expected = sign_request(secret, ts_int, method, path_with_query, raw_body)
    return hmac.compare_digest(expected, signature.strip().lower())


def _http_to_ws_url(base_url: str, path: str = WS_EVENTS_PATH) -> str:
    if base_url.startswith("https://"):
        ws_base = "wss://" + base_url[len("https://"):]
    elif base_url.startswith("http://"):
        ws_base = "ws://" + base_url[len("http://"):]
    else:
        ws_base = base_url
    return ws_base.rstrip("/") + path


EventHandler = Callable[[dict[str, Any]], Awaitable[None]]
StateProvider = Callable[
    [],
    Awaitable[
        tuple[list[str], dict[str, str]]
        | tuple[list[str], dict[str, str], dict[str, dict[str, Any]]]
    ],
]


class BridgeClient:
    """Асинхронный HTTP + WebSocket клиент моста CatCraftCore."""

    def __init__(
        self,
        base_url: str,
        secret: str,
        *,
        event_handler: EventHandler | None = None,
        state_provider: StateProvider | None = None,
        session: aiohttp.ClientSession | None = None,
        timeout: float = 10.0,
        heartbeat_interval: float = HEARTBEAT_INTERVAL,
        reconnect_min: float = RECONNECT_MIN_DELAY,
        reconnect_max: float = RECONNECT_MAX_DELAY,
    ):
        self.base_url = (base_url or "").strip().rstrip("/")
        self.secret = (secret or "").strip()
        self.event_handler = event_handler
        self.state_provider = state_provider
        self._external_session = session is not None
        self._session = session
        self.timeout = timeout
        self.heartbeat_interval = heartbeat_interval
        self.reconnect_min = reconnect_min
        self.reconnect_max = reconnect_max

        self._ws_task: asyncio.Task | None = None
        self._stopping = False
        self._connected = False
        self._seen_ids: set[str] = set()
        self._seen_order: deque[str] = deque()

    @classmethod
    def from_env(
        cls,
        *,
        event_handler: EventHandler | None = None,
        state_provider: StateProvider | None = None,
    ) -> BridgeClient:
        return cls(
            os.getenv("MC_BRIDGE_URL", ""),
            os.getenv("MC_BRIDGE_SECRET", ""),
            event_handler=event_handler,
            state_provider=state_provider,
        )

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self.secret)

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def ws_url(self) -> str:
        return _http_to_ws_url(self.base_url, WS_EVENTS_PATH)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout)
            )
            self._external_session = False
        return self._session

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self.enabled:
            raise BridgeError("bridge_disabled", "MC_BRIDGE_URL или MC_BRIDGE_SECRET не заданы")

        raw_body = b""
        if payload is not None:
            raw_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        headers = auth_headers(self.secret, method, path, raw_body)
        if payload is not None:
            headers["Content-Type"] = "application/json"

        session = await self._get_session()
        url = f"{self.base_url}{path}"
        request_kwargs: dict[str, Any] = {"headers": headers}
        if payload is not None:
            request_kwargs["data"] = raw_body

        async with session.request(method, url, **request_kwargs) as resp:
            raw_text = await resp.text()
            if resp.status == 401:
                raise BridgeError("unauthorized", raw_text or "Invalid HMAC signature", status=401)
            try:
                data = json.loads(raw_text) if raw_text else {}
            except json.JSONDecodeError as exc:
                raise BridgeError(
                    "invalid_json",
                    f"HTTP {resp.status}: невалидный JSON от моста",
                    status=resp.status,
                ) from exc
            if not isinstance(data, dict):
                raise BridgeError("invalid_response", "Ожидался JSON-объект", status=resp.status)
            if resp.status >= 400 or data.get("ok") is False:
                raise BridgeError(
                    str(data.get("error") or f"http_{resp.status}"),
                    str(data.get("message") or raw_text[:200]),
                    status=resp.status,
                )
            return data

    # ───────────────────────── HTTP API v1 ─────────────────────────

    async def get_status(self) -> dict[str, Any]:
        return await self._request("GET", "/api/v1/status")

    async def claim_code(
        self,
        code: str,
        discord_id: int | str,
        discord_name: str,
        mode: str = "zbt_application",
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/auth/claim",
            {
                "code": str(code),
                "discord_id": str(discord_id),
                "discord_name": discord_name,
                "mode": mode,
            },
        )

    async def approve(
        self,
        mc_uuid: str,
        mc_nick: str,
        discord_id: int | str,
        discord_name: str,
        message: str = "Заявка одобрена! Добро пожаловать на Кошкокрафт!",
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/auth/approve",
            {
                "mc_uuid": mc_uuid,
                "mc_nick": mc_nick,
                "discord_id": str(discord_id),
                "discord_name": discord_name,
                "message": message,
            },
        )

    async def revoke(self, mc_uuid: str, reason: str = "") -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/auth/revoke",
            {"mc_uuid": mc_uuid, "reason": reason},
        )

    async def sync_state(
        self,
        approved_uuids: list[str],
        links: dict[str, str],
        auth_profiles: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        normalized_links = {str(k): str(v) for k, v in links.items()}
        payload: dict[str, Any] = {
            "approved_uuids": list(approved_uuids),
            "links": normalized_links,
        }
        if auth_profiles is not None:
            payload["auth_profiles"] = auth_profiles
        return await self._request(
            "POST",
            "/api/v1/auth/sync-state",
            payload,
        )

    async def confirm_login(
        self,
        mc_uuid: str,
        challenge_id: str,
        ip: str,
        trusted_ip_until: int,
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/auth/confirm-login",
            {
                "mc_uuid": mc_uuid,
                "challenge_id": challenge_id,
                "ip": ip,
                "trusted_ip_until": int(trusted_ip_until),
            },
        )

    async def deny_login(
        self,
        mc_uuid: str,
        challenge_id: str,
        reason: str = "Вход отклонён владельцем аккаунта в Discord",
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/auth/deny-login",
            {
                "mc_uuid": mc_uuid,
                "challenge_id": challenge_id,
                "reason": reason,
            },
        )

    async def set_profile(
        self,
        mc_uuid: str,
        *,
        is_premium: bool,
        has_password: bool,
        trusted_ip: str | None = None,
        trusted_ip_until: int = 0,
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/auth/set-profile",
            {
                "mc_uuid": mc_uuid,
                "is_premium": bool(is_premium),
                "has_password": bool(has_password),
                "trusted_ip": trusted_ip,
                "trusted_ip_until": int(trusted_ip_until or 0),
            },
        )

    async def send_password_result(
        self,
        request_id: str,
        mc_uuid: str,
        *,
        ok: bool,
        error: str | None = None,
        trusted_ip_until: int = 0,
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/auth/password-result",
            {
                "request_id": request_id,
                "mc_uuid": mc_uuid,
                "ok": bool(ok),
                "error": error,
                "trusted_ip_until": int(trusted_ip_until or 0),
            },
        )

    async def notify_player(
        self,
        mc_uuid: str,
        message: str,
        sound: str = "entity.experience_orb.pickup",
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/player/notify",
            {"mc_uuid": mc_uuid, "message": message, "sound": sound},
        )

    async def exec_command(
        self,
        command: str,
        actor_discord_id: int | str,
        actor_name: str,
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/command",
            {
                "command": command,
                "actor_discord_id": str(actor_discord_id),
                "actor_name": actor_name,
            },
        )

    # ───────────────────────── WebSocket v1 ─────────────────────────

    def _remember_event_id(self, event_id: Any) -> bool:
        """Вернёт True, если событие уже обрабатывалось (защита от реплея буфера)."""
        if not event_id:
            return False
        key = str(event_id)
        if key in self._seen_ids:
            return True
        self._seen_ids.add(key)
        self._seen_order.append(key)
        while len(self._seen_order) > EVENT_DEDUP_LIMIT:
            dropped = self._seen_order.popleft()
            self._seen_ids.discard(dropped)
        return False

    async def _send_envelope(self, ws: aiohttp.ClientWebSocketResponse, event_type: str) -> None:
        await ws.send_json({
            "id": str(uuid.uuid4()),
            "type": event_type,
            "ts": int(time.time()),
            "payload": {},
        })

    async def _heartbeat_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while not ws.closed and not self._stopping:
            await asyncio.sleep(self.heartbeat_interval)
            if ws.closed or self._stopping:
                break
            await self._send_envelope(ws, "ping")

    async def _run_sync_on_connect(self) -> None:
        if self.state_provider is None:
            return
        try:
            state = await self.state_provider()
            if len(state) == 3:
                approved_uuids, links, auth_profiles = state
                await self.sync_state(approved_uuids, links, auth_profiles)
            else:
                approved_uuids, links = state
                await self.sync_state(approved_uuids, links)
            logger.info("MC bridge: sync-state выполнен (%d одобренных)", len(approved_uuids))
        except Exception:
            logger.warning("MC bridge: не удалось выполнить sync-state при подключении", exc_info=True)

    async def _ws_once(self) -> None:
        session = await self._get_session()
        headers = auth_headers(self.secret, "GET", WS_EVENTS_PATH, b"")
        async with session.ws_connect(self.ws_url, headers=headers, heartbeat=None) as ws:
            self._connected = True
            logger.info("MC bridge: WebSocket подключён к %s", self.ws_url)
            hb_task = asyncio.create_task(self._heartbeat_loop(ws))
            try:
                await self._run_sync_on_connect()
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        try:
                            event = json.loads(msg.data)
                        except json.JSONDecodeError:
                            logger.warning("MC bridge: получено не-JSON WS-сообщение")
                            continue
                        if not isinstance(event, dict):
                            continue
                        ev_type = event.get("type")
                        if ev_type == "ping":
                            await self._send_envelope(ws, "pong")
                            continue
                        if ev_type == "pong":
                            continue
                        if self._remember_event_id(event.get("id")):
                            continue
                        if self.event_handler is not None:
                            try:
                                await self.event_handler(event)
                            except Exception:
                                logger.exception("MC bridge: ошибка обработки события %r", ev_type)
                    elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                        break
            finally:
                self._connected = False
                hb_task.cancel()
                await asyncio.gather(hb_task, return_exceptions=True)

    async def _ws_loop(self) -> None:
        delay = self.reconnect_min
        while not self._stopping:
            connected_ok = False
            try:
                await self._ws_once()
                connected_ok = True
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning(
                    "MC bridge: WebSocket недоступен (%s), повтор через %.1fс",
                    type(exc).__name__,
                    delay,
                )
            if self._stopping:
                break
            sleep_for = self.reconnect_min if connected_ok else delay
            delay = self.reconnect_min if connected_ok else min(delay * 2, self.reconnect_max)
            try:
                await asyncio.sleep(sleep_for)
            except asyncio.CancelledError:
                break

    def start(self) -> None:
        """Запустить фоновую задачу WebSocket (мягкий no-op, если мост не настроен)."""
        if not self.enabled:
            logger.info("MC bridge: URL или SECRET не заданы — мост не запущен")
            return
        if self._ws_task is not None and not self._ws_task.done():
            return
        self._stopping = False
        self._ws_task = asyncio.create_task(self._ws_loop())

    async def close(self) -> None:
        """Аккуратно остановить WebSocket и закрыть собственную aiohttp-сессию."""
        self._stopping = True
        self._connected = False
        if self._ws_task is not None:
            self._ws_task.cancel()
            await asyncio.gather(self._ws_task, return_exceptions=True)
            self._ws_task = None
        if self._session is not None and not self._external_session and not self._session.closed:
            await self._session.close()
            self._session = None
