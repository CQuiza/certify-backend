"""Integración real con Valkey (opcional).

Se ejecuta solo si ``TEST_REDIS_URL`` está definido, por ejemplo::

    TEST_REDIS_URL='redis://:PASSWORD@127.0.0.1:6379/0' pytest tests/test_valkey_integration.py

Usa el prefijo ``formativa-test`` y el entorno ``test`` para no colisionar con
claves de producción.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from app.core import cache, rate_limit
from app.core import valkey as vk

REDIS_URL = os.environ.get("TEST_REDIS_URL", "")

pytestmark = pytest.mark.skipif(
    not REDIS_URL, reason="Define TEST_REDIS_URL para probar Valkey real."
)


@pytest.fixture
async def valkey_conn(monkeypatch):
    fake = SimpleNamespace(
        redis_url=REDIS_URL,
        redis_prefix="formativa-test",
        environment="test",
        redis_max_connections=5,
        redis_socket_timeout=2.0,
    )
    monkeypatch.setattr(vk, "get_settings", lambda: fake)
    vk._client = None  # noqa: SLF001 — aísla el pool entre pruebas
    vk._pool = None  # noqa: SLF001
    try:
        assert await vk.ping_valkey() is True
        yield
    finally:
        await vk.close_valkey()


async def test_rate_limit_shared_counter(valkey_conn):
    key = vk.build_key("rl", "integration")
    await rate_limit.reset(key)

    first = await rate_limit.hit(key, 2, 60)
    second = await rate_limit.hit(key, 2, 60)
    third = await rate_limit.hit(key, 2, 60)

    assert [first.allowed, second.allowed, third.allowed] == [True, True, False]
    assert third.remaining == 0
    await rate_limit.reset(key)


async def test_cache_roundtrip_and_prefix_invalidation(valkey_conn):
    prefix = vk.build_key("cache", "integration")
    await cache.delete_prefix(prefix)

    await cache.set_json(f"{prefix}:one", {"value": 1}, 30)
    assert await cache.get_json(f"{prefix}:one") == {"value": 1}

    await cache.delete_prefix(prefix)
    assert await cache.get_json(f"{prefix}:one") is None


async def test_distributed_lock_excludes_second_owner(valkey_conn):
    from app.core.locks import DistributedLock

    name = vk.build_key("lock", "integration")

    first = DistributedLock(name, ttl=10, wait=0.1)
    second = DistributedLock(name, ttl=10, wait=0.1)
    assert await first.acquire() is True
    assert await second.acquire() is False

    await first.release()
    assert await second.acquire() is True
    await second.release()
