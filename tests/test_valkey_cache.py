"""Caché y guardas de token sin Valkey configurado (modo local)."""

from __future__ import annotations

from app.core.cache import get_json, get_or_set, set_json
from app.core.token_guard import deny_token, is_token_revoked, revoke_user_tokens
from app.core.valkey import build_key, is_enabled


async def test_valkey_disabled_in_tests():
    assert is_enabled() is False


async def test_cache_is_transparent_without_valkey():
    calls = 0

    async def load() -> dict:
        nonlocal calls
        calls += 1
        return {"organization_name": "Formativa"}

    key = build_key("cache", 1, "cfg", "branding")
    first = await get_or_set(key, 30, load)
    second = await get_or_set(key, 30, load)

    assert first == {"organization_name": "Formativa"}
    assert second == first
    # Sin Valkey cada llamada resuelve el valor (no hay caché compartida).
    assert calls == 2
    assert await get_json(key) is None
    await set_json(key, {"x": 1}, 30)  # no-op silencioso


async def test_token_revocation_fails_open_without_valkey():
    payload = {"sub": "12", "jti": "abc", "iat": 1, "exp": 9999999999}
    assert await is_token_revoked(payload) is False
    await deny_token(payload)
    await revoke_user_tokens(12)
    assert await is_token_revoked(payload) is False
