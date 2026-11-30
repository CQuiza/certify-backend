"""OAuth 1:1 de Mercado Pago para que cada organización cobre en su cuenta.

Flujo (Split Payments 1:1):
1. La organización autoriza la aplicación de la plataforma.
2. Intercambiamos el ``code`` por un access/refresh token **del vendedor**.
3. Guardamos los tokens cifrados y creamos preferencias/pagos con su token,
   reteniendo la comisión con ``marketplace_fee`` (Checkout Pro) o
   ``application_fee`` (Checkout API).
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from jose import JWTError, jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import decrypt_secret, encrypt_secret
from app.core.settings import get_settings
from app.models.platform_settings import PlatformSettings

logger = logging.getLogger(__name__)

_AUTH_PATH = "/authorization"
_TOKEN_URL = "https://api.mercadopago.com/oauth/token"
_STATE_PURPOSE = "mp_oauth"
_STATE_TTL_MINUTES = 10
_REFRESH_MARGIN = timedelta(minutes=5)
_TIMEOUT = 20.0


class MercadoPagoOAuthError(RuntimeError):
    """No se pudo completar/renovar la autorización de Mercado Pago."""


def oauth_configured() -> bool:
    settings = get_settings()
    return bool(settings.mercadopago_client_id and settings.mercadopago_client_secret)


def redirect_uri() -> str:
    settings = get_settings()
    if settings.mercadopago_oauth_redirect_uri.strip():
        return settings.mercadopago_oauth_redirect_uri.strip()
    return (
        f"{settings.base_url.rstrip('/')}{settings.api_v1_prefix}"
        "/configuration/payments/oauth/callback"
    )


def build_state(
    *,
    tenant_id: int,
    user_id: int | None,
    code_verifier: str | None = None,
    grant_id: int | None = None,
) -> str:
    settings = get_settings()
    now = datetime.now(UTC)
    verifier = code_verifier or _generate_code_verifier()
    payload = {
        "purpose": _STATE_PURPOSE,
        "tenant_id": int(tenant_id),
        "sub": str(user_id) if user_id is not None else None,
        # PKCE: el verifier viaja cifrado (Fernet) dentro del state firmado.
        "cv": encrypt_secret(verifier),
        # Si el flujo lo inicia un admin, se ata al grant que lo autorizó.
        "gid": int(grant_id) if grant_id is not None else None,
        "iat": now,
        "exp": now + timedelta(minutes=_STATE_TTL_MINUTES),
    }
    return jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)


def _generate_code_verifier() -> str:
    """Verifier PKCE (43–128 chars, charset unreserved)."""
    return secrets.token_urlsafe(64)


def _code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def code_verifier_from_state(payload: dict[str, Any]) -> str | None:
    return decrypt_secret(payload.get("cv"))



def parse_state(state: str | None) -> dict[str, Any]:
    if not state:
        raise MercadoPagoOAuthError("Estado OAuth ausente")
    settings = get_settings()
    try:
        payload = jwt.decode(state, settings.secret_key, algorithms=[settings.algorithm])
    except JWTError as exc:
        raise MercadoPagoOAuthError("Estado OAuth inválido o expirado") from exc
    if payload.get("purpose") != _STATE_PURPOSE:
        raise MercadoPagoOAuthError("Estado OAuth inválido")
    try:
        int(payload.get("tenant_id"))
    except (TypeError, ValueError) as exc:
        raise MercadoPagoOAuthError("Estado OAuth sin organización") from exc
    return payload


def authorization_url(
    *, tenant_id: int, user_id: int | None, grant_id: int | None = None
) -> str:
    if not oauth_configured():
        raise MercadoPagoOAuthError(
            "OAuth de Mercado Pago no configurado (MERCADOPAGO_CLIENT_ID/SECRET)"
        )
    settings = get_settings()
    verifier = _generate_code_verifier()
    params = urlencode(
        {
            "client_id": settings.mercadopago_client_id,
            "response_type": "code",
            "platform_id": "mp",
            "state": build_state(
                tenant_id=tenant_id,
                user_id=user_id,
                code_verifier=verifier,
                grant_id=grant_id,
            ),
            "redirect_uri": redirect_uri(),
            "code_challenge": _code_challenge(verifier),
            "code_challenge_method": "S256",
        }
    )
    return f"{settings.mercadopago_auth_base.rstrip('/')}{_AUTH_PATH}?{params}"


async def _post_token(data: dict[str, str]) -> dict[str, Any]:
    settings = get_settings()
    payload = {
        "client_id": settings.mercadopago_client_id,
        "client_secret": settings.mercadopago_client_secret,
        **data,
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.post(
                _TOKEN_URL,
                data=payload,
                headers={"Accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        raise MercadoPagoOAuthError("No se pudo contactar a Mercado Pago") from exc

    if resp.status_code >= 300:
        logger.error(
            "MP oauth/token falló — status=%s body=%s",
            resp.status_code,
            resp.text[:300],
        )
        raise MercadoPagoOAuthError(
            "Mercado Pago rechazó la autorización. Revisa la configuración de la app."
        )
    body = resp.json()
    if not body.get("access_token"):
        raise MercadoPagoOAuthError("Mercado Pago no devolvió access_token")
    return body


async def exchange_code(code: str, code_verifier: str) -> dict[str, Any]:
    return await _post_token(
        {
            "grant_type": "authorization_code",
            "code": code.strip(),
            "redirect_uri": redirect_uri(),
            "code_verifier": code_verifier,
        }
    )


async def refresh_tokens(refresh_token: str) -> dict[str, Any]:
    return await _post_token(
        {"grant_type": "refresh_token", "refresh_token": refresh_token}
    )


def _expires_at(expires_in: Any) -> datetime | None:
    try:
        seconds = int(expires_in)
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    return datetime.now(UTC) + timedelta(seconds=max(60, seconds - 60))


async def store_tokens(
    db: AsyncSession, row: PlatformSettings, body: dict[str, Any]
) -> None:
    """Guarda (cifrados) los tokens del vendedor y marca la conexión."""
    access = body.get("access_token")
    refresh = body.get("refresh_token")
    if not access:
        raise MercadoPagoOAuthError("Mercado Pago no devolvió access_token")

    row.mercadopago_seller_user_id = str(body.get("user_id") or "") or None
    row.mercadopago_marketplace_user_id = row.mercadopago_seller_user_id
    row.mercadopago_seller_access_token_encrypted = encrypt_secret(str(access))
    row.mercadopago_seller_refresh_token_encrypted = (
        encrypt_secret(str(refresh)) if refresh else None
    )
    row.mercadopago_seller_token_expires_at = _expires_at(body.get("expires_in"))
    row.mercadopago_oauth_connected = True
    row.mercadopago_oauth_connected_at = datetime.now(UTC)
    row.mercadopago_oauth_live_mode = (
        bool(body["live_mode"]) if body.get("live_mode") is not None else None
    )
    db.add(row)
    await db.flush()
    logger.info(
        "Mercado Pago conectado — tenant=%s seller=%s live=%s",
        row.tenant_id,
        row.mercadopago_seller_user_id,
        row.mercadopago_oauth_live_mode,
    )


def _mark_disconnected(row: PlatformSettings) -> None:
    row.mercadopago_oauth_connected = False
    row.mercadopago_seller_access_token_encrypted = None
    row.mercadopago_seller_refresh_token_encrypted = None
    row.mercadopago_seller_token_expires_at = None
    row.mercadopago_oauth_live_mode = None


async def disconnect(db: AsyncSession, row: PlatformSettings) -> None:
    _mark_disconnected(row)
    row.mercadopago_seller_user_id = None
    row.mercadopago_marketplace_user_id = None
    row.mercadopago_oauth_connected_at = None
    db.add(row)
    await db.flush()


async def tenant_access_token(
    db: AsyncSession, tenant_id: int
) -> str | None:
    """Token del vendedor (renovado si hace falta) o ``None`` si no está conectado."""
    result = await db.execute(
        select(PlatformSettings)
        .where(PlatformSettings.tenant_id == tenant_id)
        .limit(1)
    )
    row = result.scalar_one_or_none()
    if row is None or not row.mercadopago_oauth_connected:
        return None

    token = decrypt_secret(row.mercadopago_seller_access_token_encrypted)
    if not token:
        _mark_disconnected(row)
        db.add(row)
        await db.flush()
        return None

    expires = row.mercadopago_seller_token_expires_at
    if expires is not None:
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if expires <= datetime.now(UTC) + _REFRESH_MARGIN:
            refresh = decrypt_secret(row.mercadopago_seller_refresh_token_encrypted)
            if not refresh:
                _mark_disconnected(row)
                db.add(row)
                await db.flush()
                return None
            try:
                body = await refresh_tokens(refresh)
                await store_tokens(db, row, body)
                token = str(body["access_token"])
                logger.info("Token Mercado Pago renovado — tenant=%s", tenant_id)
            except MercadoPagoOAuthError:
                logger.warning(
                    "No se pudo renovar Mercado Pago — tenant=%s; se marca desconectado",
                    tenant_id,
                )
                _mark_disconnected(row)
                db.add(row)
                await db.flush()
                return None
    return token
