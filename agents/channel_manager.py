"""Channel Manager — loads and validates a per-channel JSON config.

Part of BUILD STEP 1 (see DESIGN-CHATGPT-v2.md §1.1, §3).

One JSON file per channel lives in ``config/channels/``. Nothing about a
specific channel is hard-coded in the agents; this module is the single
place that reads a config, validates it, and resolves its relative paths
against the project root.

Usage:
    from agents.channel_manager import ChannelManager
    cm = ChannelManager()                       # project default location
    cfg = cm.load("gagan_fan_club")             # -> validated dict
    path = cfg["_paths"]["database_file"]       # absolute, resolved
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CHANNELS_DIR = PROJECT_ROOT / "config" / "channels"

#: channel_id value used until OAuth identifies the real channel.
CHANNEL_ID_PLACEHOLDER = "TO_BE_CONFIRMED"

# --- validation schema -------------------------------------------------------
# key -> (expected type(s), required?)
_TOP_LEVEL_SCHEMA: dict[str, tuple[tuple[type, ...], bool]] = {
    "channel_key": (str, True),
    "channel_name": (str, True),
    "channel_id": (str, True),
    "owner_account": (str, True),
    "languages": (list, True),
    "niche": (str, True),
    "topic_keywords": (list, True),
    "audience": (list, True),
    "automation": (dict, True),
    "seo": (dict, True),
    "oauth": (dict, True),
    "database_file": (str, False),
}

_AUTOMATION_SCHEMA: dict[str, tuple[tuple[type, ...], bool]] = {
    "poll_interval_minutes": (int, True),
    "process_unlisted": (bool, True),
    "process_private": (bool, True),
    "auto_apply": (bool, True),
    "auto_publish": (bool, True),
    "require_approval_for_title_change": (bool, True),
}

_SEO_SCHEMA: dict[str, tuple[tuple[type, ...], bool]] = {
    "max_tag_characters": (int, True),
    "max_title_characters": (int, True),
    "max_description_bytes": (int, True),
    "scoring_model": (str, True),
}

_OAUTH_SCHEMA: dict[str, tuple[tuple[type, ...], bool]] = {
    "client_secrets_file": (str, True),
    "token_file": (str, True),
    "scopes": (list, True),
}


class ConfigError(ValueError):
    """Raised when a channel config is missing, malformed or invalid."""


def _as_types(types) -> tuple[type, ...]:
    """Normalise a schema entry's type spec to a tuple of types."""
    return types if isinstance(types, tuple) else (types,)


def _check_section(cfg: dict, section: str, schema: dict) -> None:
    data = cfg.get(section)
    if not isinstance(data, dict):
        raise ConfigError(f"config section '{section}' must be an object")
    for key, (types, required) in schema.items():
        if key not in data:
            if required:
                raise ConfigError(f"config section '{section}' is missing key '{key}'")
            continue
        value = data[key]
        types_t = _as_types(types)
        # bool is a subclass of int in Python — keep them strictly separate.
        if isinstance(value, bool) and bool not in types_t:
            raise ConfigError(
                f"config '{section}.{key}' must be "
                f"{[t.__name__ for t in types_t]}, got bool"
            )
        if not isinstance(value, types_t):
            raise ConfigError(
                f"config '{section}.{key}' must be {[t.__name__ for t in types_t]}, "
                f"got {type(value).__name__}"
            )


def validate_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Validate a raw config dict. Returns the dict unchanged on success.

    Raises ConfigError with a precise message on the first problem found.
    """
    if not isinstance(cfg, dict):
        raise ConfigError("channel config must be a JSON object")

    for key, (types, required) in _TOP_LEVEL_SCHEMA.items():
        if key not in cfg:
            if required:
                raise ConfigError(f"config is missing required key '{key}'")
            continue
        value = cfg[key]
        types_t = _as_types(types)
        if isinstance(value, bool) and bool not in types_t:
            raise ConfigError(f"config key '{key}' must not be a bool")
        if not isinstance(value, types_t):
            raise ConfigError(
                f"config key '{key}' must be {[t.__name__ for t in types_t]}, "
                f"got {type(value).__name__}"
            )

    for key in ("languages", "topic_keywords", "audience"):
        if not cfg[key] or not all(isinstance(x, str) and x for x in cfg[key]):
            raise ConfigError(f"config key '{key}' must be a non-empty list of strings")

    _check_section(cfg, "automation", _AUTOMATION_SCHEMA)
    _check_section(cfg, "seo", _SEO_SCHEMA)
    _check_section(cfg, "oauth", _OAUTH_SCHEMA)

    auto = cfg["automation"]
    if auto["poll_interval_minutes"] < 1:
        raise ConfigError("automation.poll_interval_minutes must be >= 1")
    # Safety (DESIGN §4/§5): this agent never publishes. Refuse a config that
    # asks for auto-publish so the mistake is caught at load time, not at 3am.
    if auto["auto_publish"] is not False:
        raise ConfigError(
            "automation.auto_publish must be false — this agent NEVER changes "
            "video visibility (DESIGN-CHATGPT-v2.md §5 rule 3)"
        )

    seo = cfg["seo"]
    if seo["max_tag_characters"] > 500:
        raise ConfigError("seo.max_tag_characters must be <= 500 (YouTube tag limit)")
    if seo["max_title_characters"] > 100:
        raise ConfigError("seo.max_title_characters must be <= 100 (YouTube title limit)")
    if seo["max_description_bytes"] > 5000:
        raise ConfigError("seo.max_description_bytes must be <= 5000 (YouTube limit)")

    scopes = cfg["oauth"]["scopes"]
    if not scopes or not all(isinstance(s, str) and s.startswith("https://") for s in scopes):
        raise ConfigError("oauth.scopes must be a non-empty list of scope URLs")

    return cfg


class ChannelManager:
    """Loads channel configs from a channels directory."""

    def __init__(self, channels_dir: Path | str | None = None,
                 project_root: Path | str | None = None) -> None:
        self.project_root = Path(project_root) if project_root else PROJECT_ROOT
        self.channels_dir = (
            Path(channels_dir) if channels_dir else DEFAULT_CHANNELS_DIR
        )

    # -- discovery ------------------------------------------------------------
    def list_channels(self) -> list[str]:
        """Channel keys of all config files present."""
        if not self.channels_dir.is_dir():
            return []
        return sorted(p.stem for p in self.channels_dir.glob("*.json"))

    def config_path(self, channel_key: str) -> Path:
        return self.channels_dir / f"{channel_key}.json"

    # -- loading --------------------------------------------------------------
    def load(self, channel_key: str) -> dict[str, Any]:
        """Load + validate one channel config and resolve its paths.

        The returned dict gains a ``_paths`` entry with absolute paths for
        ``database_file``, ``client_secrets_file`` and ``token_file``
        (relative config values are resolved against the project root).
        """
        path = self.config_path(channel_key)
        if not path.is_file():
            raise ConfigError(f"no config file for channel '{channel_key}': {path}")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"config file {path} is not valid JSON: {exc}") from exc

        cfg = validate_config(raw)
        if cfg["channel_key"] != channel_key:
            raise ConfigError(
                f"config file name '{channel_key}' does not match "
                f"channel_key '{cfg['channel_key']}' inside the file"
            )

        def _resolve(value: str) -> str:
            p = Path(value).expanduser()
            return str(p if p.is_absolute() else (self.project_root / p))

        cfg["_paths"] = {
            "database_file": _resolve(cfg.get("database_file", "database/viral_seo.db")),
            "client_secrets_file": _resolve(cfg["oauth"]["client_secrets_file"]),
            "token_file": _resolve(cfg["oauth"]["token_file"]),
            "config_file": str(path),
        }
        return cfg

    # -- helpers ---------------------------------------------------------------
    @staticmethod
    def channel_id_confirmed(cfg: dict[str, Any]) -> bool:
        """True once OAuth has replaced the placeholder with the real ID."""
        return cfg.get("channel_id") not in (None, "", CHANNEL_ID_PLACEHOLDER)

    def set_channel_id(self, channel_key: str, channel_id: str) -> dict[str, Any]:
        """Persist a confirmed channel ID back into the config file.

        Called by the OAuth flow after ``channels.list(mine=true)`` identifies
        the channel — the ID is learned from the API, never typed from memory.
        """
        if not channel_id or channel_id == CHANNEL_ID_PLACEHOLDER:
            raise ConfigError("refusing to persist an empty/placeholder channel_id")
        path = self.config_path(channel_key)
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["channel_id"] = channel_id
        path.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
        return self.load(channel_key)


if __name__ == "__main__":  # tiny manual smoke check
    cm = ChannelManager()
    for key in cm.list_channels():
        c = cm.load(key)
        print(f"{key}: {c['channel_name']} "
              f"(channel_id confirmed: {cm.channel_id_confirmed(c)})")
