"""Locks distribuidos sobre Valkey.

Se usan para evitar trabajo duplicado entre procesos: emisión de certificados,
procesamiento de pagos, caché con *single flight* y tareas de mantenimiento.
Sin Valkey configurado se usa un lock en memoria (suficiente para desarrollo y
pruebas, donde hay un solo proceso).
"""

from __future__ import annotations

import asyncio
import logging
import time
from uuid import uuid4

from app.core.valkey import get_valkey

logger = logging.getLogger(__name__)

_RELEASE_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""

_memory_locks: dict[str, asyncio.Lock] = {}


def _memory_lock(name: str) -> asyncio.Lock:
    lock = _memory_locks.get(name)
    if lock is None:
        lock = asyncio.Lock()
        _memory_locks[name] = lock
    return lock


class DistributedLock:
    """Lock con expiración (``SET NX PX``) y liberación segura.

    Uso::

        lock = DistributedLock(build_key("lock", "cert", user_id), ttl=60)
        if not await lock.acquire():
            return 0
        try:
            ...
        finally:
            await lock.release()
    """

    def __init__(
        self,
        name: str,
        *,
        ttl: float = 30.0,
        wait: float = 5.0,
        poll: float = 0.05,
    ) -> None:
        self.name = name
        self.ttl = max(1.0, float(ttl))
        self.wait = max(0.0, float(wait))
        self.poll = max(0.01, float(poll))
        self._token: str | None = None
        self._acquired = False
        self._memory: asyncio.Lock | None = None

    async def acquire(self) -> bool:
        if self._acquired:
            return True

        client = get_valkey()
        if client is None:
            lock = _memory_lock(self.name)
            try:
                if self.wait > 0:
                    await asyncio.wait_for(lock.acquire(), timeout=self.wait)
                else:
                    if lock.locked():
                        return False
                    await lock.acquire()
            except (asyncio.TimeoutError, TimeoutError):
                return False
            self._memory = lock
            self._acquired = True
            return True

        token = uuid4().hex
        deadline = time.monotonic() + self.wait
        while True:
            try:
                ok = await client.set(self.name, token, nx=True, px=int(self.ttl * 1000))
            except Exception:  # noqa: BLE001 — Valkey caído: no bloquear el proceso
                logger.debug("Valkey no disponible para lock %s: %s", self.name, exc.__class__.__name__)
                return False
            if ok:
                self._token = token
                self._acquired = True
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(self.poll)

    async def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        if self._memory is not None:
            lock, self._memory = self._memory, None
            if lock.locked():
                lock.release()
            return
        token, self._token = self._token, None
        if token is None:
            return
        client = get_valkey()
        if client is None:
            return
        try:
            await client.eval(_RELEASE_SCRIPT, 1, self.name, token)
        except Exception:  # noqa: BLE001 — el TTL termina liberando la clave
            logger.debug("No se pudo liberar el lock %s: %s", self.name, exc.__class__.__name__)

    async def __aenter__(self) -> bool:
        return await self.acquire()

    async def __aexit__(self, *_exc: object) -> None:
        await self.release()
