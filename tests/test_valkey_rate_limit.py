"""Rate limiting distribuido: ventana fija y fallback en memoria."""

from __future__ import annotations

import pytest

from app.core.rate_limit import (
    LOGIN_EMAIL_LIMIT,
    build_key,
    clear_login_failures,
    hit,
    login_blocked,
    register_login_failure,
    reset_all,
)


def test_build_key_uses_project_prefix_and_environment():
    key = build_key("cache", 7, "branding")
    assert key.startswith("formativa-test:development:")
    assert key.endswith(":cache:7:branding")


async def test_memory_fixed_window_allows_then_blocks():
    reset_all()
    key = build_key("rl", "test", "-", "ip:1.2.3.4")

    first = await hit(key, 2, 60)
    second = await hit(key, 2, 60)
    third = await hit(key, 2, 60)

    assert first.allowed is True
    assert first.remaining == 1
    assert second.allowed is True
    assert third.allowed is False
    assert third.remaining == 0
    assert third.retry_after >= 1
    reset_all()


async def test_login_throttle_by_email_and_ip():
    reset_all()
    email = "Alumno@Example.com"
    ip = "203.0.113.9"

    for _ in range(LOGIN_EMAIL_LIMIT):
        await register_login_failure(email, ip)

    assert await login_blocked(email.lower(), ip) is True

    await clear_login_failures(email)
    assert await login_blocked(email.lower(), ip) is False
    reset_all()


async def test_login_lockout_returns_429(client):
    reset_all()
    payload = {"username": "nadie@example.com", "password": "incorrecta"}

    for _ in range(LOGIN_EMAIL_LIMIT):
        response = await client.post("/api/v1/auth/token", data=payload)
        assert response.status_code == 401

    blocked = await client.post("/api/v1/auth/token", data=payload)
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers
    reset_all()
