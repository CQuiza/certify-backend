"""Rate limiting distribuido sobre Valkey.

Reemplaza el rate limiting en memoria de slowapi. Ventajas:
- Compartido entre todos los procesos y contenedores de la API.
- Clave por usuario autenticado o por IP (no por ``X-Forwarded-For`` sin
  validar), con el tenant para aislar organizaciones.
- Cabeceras estándar ``Retry-After`` / ``X-RateLimit-*``.

Sin ``REDIS_URL`` se usa un contador en memoria por proceso (suficiente para
desarrollo y pruebas).
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import time
from dataclasses import dataclass

from fastapi import HTTPException, Request, status

from app.core.security import decode_token
from app.core.settings import get_settings
from app.core.tenant import current_tenant_id
from app.core.valkey import build_key, get_valkey

logger = logging.getLogger(__name__)

DEFAULT_DETAIL = "Demasiadas solicitudes. Intenta de nuevo en unos minutos."

#: Fallos de login por cuenta (15 minutos).
LOGIN_EMAIL_LIMIT = 5
#: Fallos de login por IP (15 minutos).
LOGIN_IP_LIMIT = 20
#: Ventana de los contadores de login.
LOGIN_WINDOW_SECONDS = 900

_FIXED_WINDOW = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
local ttl = redis.call('TTL', KEYS[1])
return {current, ttl}
"""


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    reset_at: int
    retry_after: int


_memory: dict[str, tuple[float, int]] = {}
_memory_lock: asyncio.Lock | None = None
_fallback_warned = False


def _lock() -> asyncio.Lock:
    global _memory_lock
    if _memory_lock is None:
        _memory_lock = asyncio.Lock()
    return _memory_lock


def _build_result(count: int, limit: int, ttl: int, now: float) -> RateLimitResult:
    reset_at = int(now + max(0, ttl))
    return RateLimitResult(
        allowed=count <= limit,
        limit=limit,
        remaining=max(0, limit - count),
        reset_at=reset_at,
        retry_after=max(1, int(ttl)) if count > limit else 0,
    )


def _memory_hit(key: str, limit: int, window: int, *, increment: bool) -> RateLimitResult:
    now = time.time()
    if len(_memory) > 10_000:
        # Limpieza oportunista para que el fallback no crezca sin límite.
        expired = [k for k, (reset_at, _) in _memory.items() if reset_at <= now]
        for stale in expired:
            _memory.pop(stale, None)
    reset_at, count = _memory.get(key, (0.0, 0))
    if reset_at <= now:
        reset_at, count = now + window, 0
    if increment:
        count += 1
        _memory[key] = (reset_at, count)
    return _build_result(count, limit, int(max(0, reset_at - now)), now)


async def _check(key: str, limit: int, window: int, *, increment: bool) -> RateLimitResult:
    global _fallback_warned
    limit = max(1, int(limit))
    window = max(1, int(window))
    client = get_valkey()
    if client is None:
        async with _lock():
            return _memory_hit(key, limit, window, increment=increment)

    try:
        if increment:
            current, ttl = await client.eval(_FIXED_WINDOW, 1, key, window)
            count = int(current)
            ttl = int(ttl)
        else:
            raw = await client.get(key)
            count = int(raw) if raw else 0
            ttl = int(await client.ttl(key))
            if ttl < 0:
                ttl = window
    except Exception:  # noqa: BLE001 — Valkey caído: no tumbar la API
        if not _fallback_warned:
            logger.warning("Valkey no disponible para rate limit; usando memoria local")
            _fallback_warned = True
        async with _lock():
            return _memory_hit(key, limit, window, increment=increment)

    return _build_result(count, limit, max(0, ttl), time.time())


async def hit(key: str, limit: int, window: int) -> RateLimitResult:
    """Incrementa el contador y devuelve el estado."""
    return await _check(key, limit, window, increment=True)


async def peek(key: str, limit: int, window: int) -> RateLimitResult:
    """Consulta el contador sin incrementarlo."""
    return await _check(key, limit, window, increment=False)


async def reset(key: str) -> None:
    client = get_valkey()
    if client is None:
        async with _lock():
            _memory.pop(key, None)
        return
    try:
        await client.delete(key)
    except Exception:  # noqa: BLE001
        logger.warning("No se pudo reiniciar el contador %s", key, exc_info=True)


def reset_all() -> None:
    """Limpia los contadores en memoria (solo pruebas)."""
    _memory.clear()


def _headers(result: RateLimitResult) -> dict[str, str]:
    headers = {
        "X-RateLimit-Limit": str(result.limit),
        "X-RateLimit-Remaining": str(result.remaining),
        "X-RateLimit-Reset": str(result.reset_at),
    }
    if result.retry_after:
        headers["Retry-After"] = str(result.retry_after)
    return headers


def _trusted(host: str, proxies: list[str]) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    for entry in proxies:
        try:
            if address in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            if host == entry:
                return True
    return False


def _is_private(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_private or address.is_loopback


def client_ip(request: Request) -> str:
    """IP del cliente; solo usa ``X-Forwarded-For`` si el proxy es de confianza."""
    peer = request.client.host if request.client else "unknown"
    proxies = get_settings().trusted_proxies or []
    forwarded = request.headers.get("x-forwarded-for", "")
    chain = [part.strip() for part in forwarded.split(",") if part.strip()]

    if proxies:
        # Recorre de derecha a izquierda saltando los proxies conocidos.
        for candidate in reversed(chain):
            if not _trusted(candidate, proxies):
                return candidate
        return peer

    # Sin allowlist explícita, solo se acepta X-Forwarded-For si la conexión
    # llega desde una red privada/loopback (gateway nginx del despliegue).
    if chain and _is_private(peer):
        return chain[-1]
    return peer


def user_id_from_request(request: Request) -> int | None:
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else None
    if not token:
        token = request.cookies.get("access_token")
    if not token:
        return None
    try:
        return int(decode_token(token).get("sub"))
    except Exception:  # noqa: BLE001 — token inválido: se limita por IP
        return None


def _subject(request: Request, per_user: bool) -> str:
    if per_user:
        user_id = user_id_from_request(request)
        if user_id is not None:
            return f"user:{user_id}"
    return f"ip:{client_ip(request)}"


def rate_limit(
    scope: str,
    limit: int,
    window: int,
    *,
    per_user: bool = True,
    detail: str = DEFAULT_DETAIL,
):
    """Dependencia de FastAPI que aplica un límite por usuario/IP y tenant."""

    async def dependency(request: Request) -> None:
        subject = _subject(request, per_user)
        # El tenant solo forma parte de la clave cuando el sujeto es un usuario
        # autenticado. Para límites por IP la clave debe ser estable aunque el
        # request llegue (o no) con token/tenant resuelto.
        tenant = (current_tenant_id() or "-") if subject.startswith("user:") else "-"
        key = build_key("rl", scope, tenant, subject)
        result = await hit(key, limit, window)
        if not result.allowed:
            logger.warning(
                "Rate limit excedido — scope=%s subject=%s limit=%s/%ss",
                scope,
                subject,
                limit,
                window,
            )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=detail,
                headers=_headers(result),
            )

    return dependency


# ── Contadores de login ────────────────────────────────────


def _email_hash(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()[:32]


def login_email_key(email: str) -> str:
    return build_key("rl", "login", "email", _email_hash(email))


def login_ip_key(ip: str) -> str:
    return build_key("rl", "login", "ip", ip)


async def login_blocked(email: str, ip: str) -> bool:
    """True si la cuenta o la IP ya agotaron sus intentos."""
    if not email:
        return False
    email_result = await peek(login_email_key(email), LOGIN_EMAIL_LIMIT, LOGIN_WINDOW_SECONDS)
    if not email_result.allowed or email_result.remaining == 0:
        return True
    if ip:
        ip_result = await peek(login_ip_key(ip), LOGIN_IP_LIMIT, LOGIN_WINDOW_SECONDS)
        if not ip_result.allowed or ip_result.remaining == 0:
            return True
    return False


async def register_login_failure(email: str, ip: str) -> None:
    if email:
        await hit(login_email_key(email), LOGIN_EMAIL_LIMIT, LOGIN_WINDOW_SECONDS)
    if ip:
        await hit(login_ip_key(ip), LOGIN_IP_LIMIT, LOGIN_WINDOW_SECONDS)


async def clear_login_failures(email: str) -> None:
    if email:
        await reset(login_email_key(email))
