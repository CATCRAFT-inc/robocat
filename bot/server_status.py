"""Глобальное состояние проекта.

Сервер Кошкокрафт закрыт с 25.10.2026. Судьба проекта неизвестна: его могут
открыть снова, но даты и обещаний нет. Live-фичи оставлены в коде, чтобы их
можно было вернуть, но выключены этим флагом.

При настроенном `MC_BRIDGE_URL` (и `MC_BRIDGE_SECRET`) сервер считается
открытым динамически — см. `is_server_closed()`.
"""

import os

SERVER_CLOSED = True

# Единственный ответ выключенных live-команд.
CLOSED_REPLY = ":("


def is_bridge_enabled() -> bool:
    """True, если заданы URL и секрет моста CatCraftCore."""
    return bool(os.getenv("MC_BRIDGE_URL", "").strip()) and bool(
        os.getenv("MC_BRIDGE_SECRET", "").strip()
    )


def is_server_closed(bridge=None) -> bool:
    """Динамическая проверка доступности сервера.

    Сохраняет совместимость со старыми тестами, которые патчат `SERVER_CLOSED`.
    Если передан активный `bridge` или настроены env моста — возвращает `False`.
    """
    if bridge is not None and getattr(bridge, "enabled", False):
        return False
    if is_bridge_enabled():
        return False
    return SERVER_CLOSED
