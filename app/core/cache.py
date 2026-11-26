"""Caché JSON sobre Valkey con invalidación por prefijo.

Reglas:
- Las claves se construyen con :func:`app.core.valkey.build_key` (prefijo del
  proyecto + entorno + tenant cuando aplica).
- Sin Valkey no se cachea: se ejecuta el cargador directamente. Así las pruebas
  y el desarrollo nunca dependen del servicio externo.
- Los valores se serializan a JSON; los ``datetime``/``UUID`` se convierten a
  texto para que coincidan con la respuesta HTTP.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.locks import DistributedLock
from app.core.valkey import build_key, get_valkey

logger = logging.getLogger(__name__)

Loader = Callable[[], Awaitable[Any]]


async def get_json(key: str) -> Any | None:
    client = get_valkey()
    if client is None:
        return None
    try:
        raw = await client.get(key)
    except Exception:  # noqa: BLE001 — un fallo de caché no debe romper la petición
        logger.debug("No se pudo leer la caché %s: %s", key, exc.__class__.__name__)
        return None
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        logger.debug("Valor de caché corrupto en %s", key)
        return None


async def set_json(key: str, value: Any, ttl: int) -> None:
    client = get_valkey()
    if client is None:
        return
    try:
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
        await client.set(key, payload, ex=max(1, int(ttl)))
    except Exception:  # noqa: BLE001
        logger.debug("No se pudo escribir la caché %s: %s", key, exc.__class__.__name__)


async def delete(key: str) -> None:
    client = get_valkey()
    if client is None:
        return
    try:
        await client.delete(key)
    except Exception:  # noqa: BLE001
        logger.debug("No se pudo borrar la clave %s: %s", key, exc.__class__.__name__)


async def delete_prefix(prefix: str) -> None:
    """Borra todas las claves que empiezan por ``prefix`` (SCAN por lotes)."""
    client = get_valkey()
    if client is None:
        return
    batch: list[str] = []
    try:
        async for key in client.scan_iter(match=f"{prefix}*", count=200):
            batch.append(key)
            if len(batch) >= 200:
                await client.delete(*batch)
                batch.clear()
        if batch:
            await client.delete(*batch)
    except Exception:  # noqa: BLE001
        logger.debug("No se pudo invalidar el prefijo %s: %s", prefix, exc.__class__.__name__)


async def get_or_set(
    key: str,
    ttl: int,
    loader: Loader,
    *,
    single_flight: bool = True,
) -> Any:
    """Cache-aside: devuelve el valor cacheado o ejecuta ``loader`` una sola vez."""
    if ttl <= 0:
        return await loader()

    cached = await get_json(key)
    if cached is not None:
        return cached

    if not single_flight:
        value = await loader()
        await set_json(key, value, ttl)
        return value

    lock = DistributedLock(build_key("lock", "cache", key), ttl=10, wait=3)
    if not await lock.acquire():
        # Otro proceso está cargando el valor: se resuelve sin caché.
        return await loader()
    try:
        cached = await get_json(key)
        if cached is not None:
            return cached
        value = await loader()
        await set_json(key, value, ttl)
        return value
    finally:
        await lock.release()
