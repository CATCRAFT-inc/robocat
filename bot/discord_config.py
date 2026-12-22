"""Reloadable Discord IDs.

`data/discord.local.yml` is deliberately untracked: production operators edit
it and apply the complete candidate with `/config-reload`.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

import yaml
from disnake.ext import commands

logger = logging.getLogger("robocat.discord_config")

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_PATH = ROOT / "data" / "discord.example.yml"
LOCAL_PATH = ROOT / "data" / "discord.local.yml"

# Опциональные секции: могут отсутствовать в старом `discord.local.yml`,
# и тогда безопасно добираются из `discord.example.yml` даже при строгом reload.
_OPTIONAL_SECTIONS = frozenset({"mc_bridge"})

_DERIVED = {
    # Второй потребитель — ВК-гейт; расширение набора включит и перепост в ВК.
    ("channels", "news_reaction_channels"): ("announcements", "newspaper"),
    (
        "channels",
        "digest_channels",
    ): ("announcements", "newspaper", "media_news", "informator"),
    (
        "roles",
        "premium_ai",
    ): ("owner", "st_admin", "admin", "developer", "moderator", "kotikplus", "booster"),
}


class ConfigError(RuntimeError):
    """The Discord ID file is missing, malformed, or unsafe to activate."""


@dataclass(frozen=True)
class DiscordSnapshot:
    sections: Mapping[str, Mapping[str, Any]]
    source: Path


def _read_yaml(path: Path) -> dict:
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Не удалось прочитать {path}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ConfigError(f"{path}: корнем YAML должен быть объект")
    return loaded


def _schema() -> dict[str, frozenset[str]]:
    data = _read_yaml(EXAMPLE_PATH)
    schema: dict[str, frozenset[str]] = {}
    for section, values in data.items():
        if not isinstance(section, str) or not isinstance(values, dict):
            raise ConfigError(f"{EXAMPLE_PATH}: некорректная секция {section!r}")
        schema[section] = frozenset(values)
    return schema


_SCHEMA = _schema()
_EXAMPLE = _read_yaml(EXAMPLE_PATH)
_CANONICAL_MAIN_GUILD_ID = _EXAMPLE["guilds"]["main"]


def _validate_discord_id(path: Path, section: str, name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{path}: {section}.{name} должен быть целым Discord ID")
    if not 10**16 <= value < 10**20:
        raise ConfigError(f"{path}: {section}.{name} не похож на Discord ID")
    return value


def _validate_mc_bridge(path: Path, values: dict[str, Any]) -> Mapping[str, Any]:
    validated: dict[str, Any] = {}
    for name, value in values.items():
        if name == "nickname_sync":
            if not isinstance(value, bool):
                raise ConfigError(f"{path}: mc_bridge.{name} должен быть bool")
            validated[name] = value
        elif name == "nickname_format":
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(f"{path}: mc_bridge.{name} должен быть непустой строкой")
            validated[name] = value
        elif name == "roles":
            if not isinstance(value, dict):
                raise ConfigError(f"{path}: mc_bridge.roles должен быть объектом")
            roles_map: dict[str, str] = {}
            for group_name, role_key in value.items():
                if not isinstance(group_name, str) or not group_name.strip():
                    raise ConfigError(f"{path}: mc_bridge.roles содержит пустое имя группы")
                if not isinstance(role_key, str) or role_key not in _SCHEMA["roles"]:
                    raise ConfigError(
                        f"{path}: mc_bridge.roles.{group_name} ссылается на неизвестную роль {role_key!r}"
                    )
                roles_map[group_name] = role_key
            validated[name] = MappingProxyType(roles_map)
        else:
            validated[name] = _validate_discord_id(path, "mc_bridge", name, value)
    return MappingProxyType(validated)


def _validate(path: Path, *, backfill: bool = False) -> DiscordSnapshot:
    """Проверить конфиг. При `backfill=True` (путь СТАРТА) недостающие секции/ключи
    добираются из example.yml с предупреждением — новый ключ в схеме не должен
    ронять прод, где локальный конфиг ещё не обновлён. `reload_config` строг
    (`backfill=False`): оператору, применяющему кандидат, ошибку надо показать.

    Опциональные секции из `_OPTIONAL_SECTIONS` (например, `mc_bridge`)
    дополняются дефолтами из example.yml всегда, чтобы не ломать существующие
    `discord.local.yml`.
    """
    data = _read_yaml(path)
    actual_sections = frozenset(data)
    expected_sections = frozenset(_SCHEMA)
    unknown_sections = sorted(actual_sections - expected_sections)
    if unknown_sections:
        raise ConfigError(f"{path}: неизвестные секции {unknown_sections}")
    missing_sections = sorted(expected_sections - actual_sections - _OPTIONAL_SECTIONS)
    if missing_sections and not backfill:
        raise ConfigError(f"{path}: отсутствуют секции {missing_sections}")

    frozen: dict[str, Mapping[str, Any]] = {}
    for section, expected_keys in _SCHEMA.items():
        is_optional = section in _OPTIONAL_SECTIONS
        values = data.get(section)
        if values is None and (backfill or is_optional):
            values = {}
        if not isinstance(values, dict):
            raise ConfigError(f"{path}: секция {section!r} должна быть объектом")
        actual_keys = frozenset(values)
        unknown = sorted(actual_keys - expected_keys)
        if unknown:
            raise ConfigError(f"{path}: секция {section!r}: неизвестные ключи {unknown}")
        missing = sorted(expected_keys - actual_keys)
        if missing and not (backfill or is_optional):
            raise ConfigError(f"{path}: секция {section!r}: отсутствуют ключи {missing}")
        if missing:
            values = dict(values)
            for name in missing:
                values[name] = _EXAMPLE[section][name]
            logger.warning(
                "%s: секция %r — ключи %s взяты из example.yml (локальный конфиг устарел)",
                path, section, missing,
            )
        if section == "mc_bridge":
            frozen[section] = _validate_mc_bridge(path, values)
            continue
        validated: dict[str, int] = {}
        for name, value in values.items():
            validated[name] = _validate_discord_id(path, section, name, value)
        frozen[section] = MappingProxyType(validated)
    if frozen["guilds"]["main"] != _CANONICAL_MAIN_GUILD_ID:
        raise ConfigError(
            f"{path}: guilds.main должен быть {_CANONICAL_MAIN_GUILD_ID}"
        )
    return DiscordSnapshot(MappingProxyType(frozen), path)


def _initial_path() -> Path:
    if not LOCAL_PATH.exists():
        try:
            shutil.copyfile(EXAMPLE_PATH, LOCAL_PATH)
        except OSError as exc:
            raise ConfigError(f"Не удалось создать {LOCAL_PATH}: {exc}") from exc
    return LOCAL_PATH


_current = _validate(_initial_path(), backfill=True)


def snapshot() -> DiscordSnapshot:
    return _current


def reload_config(path: Path | None = None) -> DiscordSnapshot:
    """Validate a complete candidate, then atomically make it current."""

    global _current
    candidate = _validate(Path(path) if path is not None else LOCAL_PATH)
    _current = candidate
    return candidate


class _Namespace:
    __slots__ = ("_section",)

    def __init__(self, section: str):
        self._section = section

    def __getattr__(self, name: str):
        derived = _DERIVED.get((self._section, name))
        if derived is not None:
            values = [getattr(self, item) for item in derived]
            return frozenset(values) if self._section == "roles" else tuple(values)
        try:
            return _current.sections[self._section][name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __dir__(self):
        names = set(_current.sections[self._section])
        names.update(name for section, name in _DERIVED if section == self._section)
        return sorted(names)


Guilds = _Namespace("guilds")
Channels = _Namespace("channels")
Roles = _Namespace("roles")
Users = _Namespace("users")
Bots = _Namespace("bots")
ForumTags = _Namespace("forum_tags")
Emojis = _Namespace("emojis")
McBridge = _Namespace("mc_bridge")


def has_config_roles(*role_names: str):
    """A command check that resolves configured roles at invocation time."""

    unknown = set(role_names) - _SCHEMA["roles"]
    if unknown:
        raise ValueError(f"Неизвестные роли в конфиге: {sorted(unknown)}")

    async def predicate(ctx) -> bool:
        author = getattr(ctx, "author", None) or getattr(ctx, "user", None)
        configured = {getattr(Roles, name) for name in role_names}
        return any(getattr(role, "id", None) in configured for role in getattr(author, "roles", ()))

    return commands.check(predicate)
