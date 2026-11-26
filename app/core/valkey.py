"""Acceso compartido a Valkey (compatible con Redis).

Valkey se usa para rate limiting distribuido, caché, locks e invalidación de
tokens. El servicio es compartido por varios proyectos (nexo, geohub,
formativa), por lo que **todas** las claves se construyen con
:func:`build_key` y llevan el prefijo del proyecto (``REDIS_PREFIX``) y el
entorno.

Si ``REDIS_URL`` está vacío la aplicación sigue funcionando: cada módulo
degrada a su alternativa local (memoria o base de datos).
"""

from __future__ import annotations

import logging

from redis.asyncio import ConnectionPool, Redis
from redis.backoff import ExponentialBackoff
from redis.retry import Retry

from app.core.settings import get_settings

logger = logging.getLogger(__name__)

_pool: ConnectionPool | None = None
_client: Redis | None = None


def is_enabled() -> bool:
    """True si hay un ``REDIS_URL`` configurado."""
    return bool((get_settings().redis_url or "").strip())


def build_key(*parts: object) -> str:
    """Construye una clave con el prefijo del proyecto y el entorno.

    Ejemplo: ``build_key("rl", "login", 1, "ip:1.2.3.4")`` →
    ``formativa:production:rl:login:1:ip:1.2.3.4``.
    """
    settings = get_settings()
    prefix = (settings.redis_prefix or "formativa").strip().strip(":")
    environment = (settings.environment or "development").strip()
    clean: list[str] = []
    for part in parts:
        if part is None:
            continue
        value = str(part).strip()
        if not value:
            continue
        clean.append(value.replace(":", "_").replace(" ", "_"))
    return ":".join([prefix, environment, *clean])


def get_valkey() -> Redis | None:
    """Cliente async compartido (o ``None`` si Valkey no está configurado)."""
    global _pool, _client
    if not is_enabled():
        return None
    if _client is None:
        settings = get_settings()
        timeout = float(settings.redis_socket_timeout or 1.5)
        _pool = ConnectionPool.from_url(
            settings.redis_url.strip(),
            decode_responses=True,
            max_connections=int(settings.redis_max_connections or 20),
            socket_timeout=timeout,
            socket_connect_timeout=timeout,
            health_check_interval=30,
            retry_on_timeout=False,
            # Sin reintentos: si Valkey no responde, se degrada de inmediato
            # en lugar de sumar segundos de espera a cada petición.
            retry=Retry(ExponentialBackoff(base=0.05, cap=0.2), retries=0),
        )
        _client = Redis(connection_pool=_pool)
    return _client


async def close_valkey() -> None:
    """Cierra el cliente y el pool (llamado en el apagado de la app)."""
    global _pool, _client
    client, pool = _client, _pool
    _client = None
    _pool = None
    if client is not None:
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001 — el cierre nunca debe fallar el apagado
            logger.debug("Error cerrando el cliente Valkey", exc_info=True)
    if pool is not None:
        try:
            await pool.disconnect()
        except Exception:  # noqa: BLE001
            logger.debug("Error cerrando el pool Valkey", exc_info=True)


async def ping_valkey() -> bool:
    """Comprueba la conectividad; ``False`` si no está configurado o no responde."""
    client = get_valkey()
    if client is None:
        return False
    try:
        return bool(await client.ping())
    except Exception:  # noqa: BLE001 — health no debe propagar la excepción
        logger.warning("Valkey no responde al PING")
        return False
