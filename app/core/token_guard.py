"""Revocación de access tokens JWT con Valkey.

Dos mecanismos complementarios:

- **Denylist por ``jti``**: al hacer logout se marca el token concreto. El TTL
  es el tiempo de vida restante del token.
- **Corte por usuario**: al cambiar contraseña, rol o desactivar la cuenta se
  guarda un instante de corte; cualquier token emitido antes se rechaza. El TTL
  es el de un access token, tras el cual todos los tokens son nuevos.

Sin Valkey ambos mecanismos se omiten (fail-open): una caída de Valkey no debe
dejar a todos los usuarios fuera de la plataforma. El refresh token sigue
revocándose en PostgreSQL.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from app.core.settings import get_settings
from app.core.valkey import build_key, get_valkey

logger = logging.getLogger(__name__)


def _token_ttl() -> int:
    return max(60, int(get_settings().access_token_expire_minutes) * 60 + 60)


def _deny_key(jti: str) -> str:
    return build_key("jwt", "deny", jti)


def _cutoff_key(user_id: int | str) -> str:
    return build_key("jwt", "cutoff", user_id)


def _as_int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


async def deny_token(payload: dict) -> None:
    """Invalida un access token concreto (logout)."""
    client = get_valkey()
    jti = payload.get("jti")
    if client is None or not jti:
        return
    ttl = _token_ttl()
    exp = _as_int(payload.get("exp"))
    if exp is not None:
        ttl = max(1, exp - int(datetime.now(UTC).timestamp()))
    try:
        await client.set(_deny_key(str(jti)), "1", ex=ttl)
    except Exception:  # noqa: BLE001
        logger.debug("No se pudo invalidar el token %s: %s", jti, exc.__class__.__name__)


async def is_token_revoked(payload: dict) -> bool:
    """True si el token está en la denylist o es anterior al corte del usuario."""
    client = get_valkey()
    if client is None:
        return False

    sub = _as_int(payload.get("sub"))
    jti = payload.get("jti")
    iat = _as_int(payload.get("iat"))
    try:
        if jti and await client.exists(_deny_key(str(jti))):
            return True
        if sub is not None and iat is not None:
            raw_cutoff = await client.get(_cutoff_key(sub))
            if raw_cutoff is not None:
                cutoff = _as_int(raw_cutoff)
                if cutoff is not None and iat < cutoff:
                    return True
    except Exception:  # noqa: BLE001 — fail-open ante caída de Valkey
        logger.debug("No se pudo comprobar la revocación del token: %s", exc.__class__.__name__)
        return False
    return False


async def revoke_user_tokens(user_id: int) -> None:
    """Invalida todos los access tokens emitidos hasta ahora para el usuario."""
    client = get_valkey()
    if client is None:
        return
    cutoff = int(datetime.now(UTC).timestamp())
    try:
        await client.set(_cutoff_key(user_id), str(cutoff), ex=_token_ttl())
    except Exception:  # noqa: BLE001
        logger.debug("No se pudo fijar el corte de tokens del usuario %s: %s", user_id, exc.__class__.__name__)
