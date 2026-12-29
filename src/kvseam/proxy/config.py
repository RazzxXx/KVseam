"""Configuration model for the KVSeam async fail-open proxy."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from kvseam.models import CapturedTurn


@dataclass(frozen=True, slots=True)
class ProxyConfig:
    """Runtime configuration for :func:`kvseam.proxy.app.create_proxy_app`."""

    upstream_url: str
    host: str = "127.0.0.1"
    port: int = 8787
    db_path: Path | str = Path("session.sqlite")
    session_id: str = "default"
    timeout_seconds: float = 300.0
    on_turn_captured: Callable[[CapturedTurn], None] | None = None
    heal: bool = False
    redact: bool = False
    heal_volatile_system: bool = False
    pin_cache_key: str | None = None
    max_capture_bytes: int = 4 * 1024 * 1024


__all__ = ["ProxyConfig"]
