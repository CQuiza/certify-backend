"""Caché de identidad para ``get_current_user``.

Cada petición autenticada cargaba el usuario y su consentimiento EULA (dos
consultas). Con esta caché de vida corta (45 s) se evita ese coste en el caso
normal; cualquier cambio relevante invalida la entrada.

Solo se cachean campos públicos del usuario (nunca ``password_hash``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from app.core.cache import delete as cache_delete
from app.core.cache import get_json, set_json
from app.core.settings import get_settings
from app.core.valkey import build_key
from app.models.user import User

logger = logging.getLogger(__name__)

_CACHED_FIELDS = (
    "id",
    "email",
    "name",
    "first_last_name",
    "second_last_name",
    "role",
    "identity_type",
    "identity_number",
    "phone_number",
    "birth_date",
    "created_at",
    "updated_at",
    "is_active",
    "tenant_id",
)


@dataclass(frozen=True)
class ConsentState:
    accepted_at: datetime | None


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, (datetime, date)) else value


def _identity_key(user_id: int) -> str:
    return build_key("cache", "auth", "user", user_id)


def serialize_user(user: User) -> dict[str, Any]:
    return {field: _iso(getattr(user, field, None)) for field in _CACHED_FIELDS}


def _deserialize_user(data: dict[str, Any]) -> User | None:
    try:
        payload = dict(data)
        for field in ("created_at", "updated_at"):
            if payload.get(field):
                payload[field] = datetime.fromisoformat(str(payload[field]))
        if payload.get("birth_date"):
            payload["birth_date"] = date.fromisoformat(str(payload["birth_date"]))
        return User(**payload)
    except Exception:  # noqa: BLE001 — entrada corrupta: se recarga de BD
        logger.warning("Entrada de caché de identidad inválida", exc_info=True)
        return None


async def get_cached_identity(
    user_id: int,
) -> tuple[User, ConsentState | None] | None:
    cached = await get_json(_identity_key(user_id))
    if not isinstance(cached, dict):
        return None
    user = _deserialize_user(cached.get("user") or {})
    if user is None:
        return None
    accepted_at = cached.get("consent_accepted_at")
    consent = (
        ConsentState(datetime.fromisoformat(str(accepted_at)))
        if accepted_at
        else None
    )
    return user, consent


async def set_cached_identity(user: User, consent: ConsentState | None) -> None:
    ttl = int(get_settings().cache_ttl_auth)
    if ttl <= 0:
        return
    await set_json(
        _identity_key(user.id),
        {
            "user": serialize_user(user),
            "consent_accepted_at": (
                consent.accepted_at.isoformat()
                if consent and consent.accepted_at
                else None
            ),
        },
        ttl,
    )


async def invalidate_identity(user_id: int | None) -> None:
    if user_id is not None:
        await cache_delete(_identity_key(user_id))


def consent_from_row(row: Any) -> ConsentState | None:
    """Adapta un ``UserConsent`` (o ``None``) al estado cacheable."""
    if row is None:
        return None
    accepted_at = getattr(row, "accepted_at", None)
    if isinstance(accepted_at, datetime) and accepted_at.tzinfo is None:
        accepted_at = accepted_at.replace(tzinfo=UTC)
    return ConsentState(accepted_at)
