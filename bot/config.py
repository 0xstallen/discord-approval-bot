"""Environment configuration for the approval bot."""
from __future__ import annotations

import os
from dataclasses import dataclass


def _id_set(raw: str | None) -> frozenset[int]:
    if not raw:
        return frozenset()
    return frozenset(int(x) for x in raw.replace(",", " ").split() if x.strip())


@dataclass(frozen=True)
class Config:
    token: str
    db_path: str
    manager_role_ids: frozenset[int]
    owner_role_ids: frozenset[int]
    log_channel_id: int | None
    reminder_interval_minutes: int = 15
    token_ttl_hours: int = 48

    @classmethod
    def from_env(cls) -> "Config":
        token = os.environ.get("DISCORD_TOKEN", "").strip()
        if not token:
            raise SystemExit("DISCORD_TOKEN is required")
        managers = _id_set(os.environ.get("MANAGER_ROLE_IDS"))
        owners = _id_set(os.environ.get("OWNER_ROLE_IDS"))
        if not managers or not owners:
            raise SystemExit("MANAGER_ROLE_IDS and OWNER_ROLE_IDS are required (comma-separated role IDs)")
        return cls(
            token=token,
            db_path=os.environ.get("DB_PATH", "workflow.db"),
            manager_role_ids=managers,
            owner_role_ids=owners,
            log_channel_id=int(os.environ["LOG_CHANNEL_ID"]) if os.environ.get("LOG_CHANNEL_ID") else None,
            reminder_interval_minutes=int(os.environ.get("REMINDER_INTERVAL_MINUTES", "15")),
            token_ttl_hours=int(os.environ.get("TOKEN_TTL_HOURS", "48")),
        )
