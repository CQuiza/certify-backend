"""Una organización desactivada no puede seguir operando."""

import os

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.main import app
from app.models.tenant import Tenant


def hdr(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _tenant_id(slug: str) -> int:
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(Tenant.id).where(Tenant.slug == slug))
        return result.scalar_one()


async def _set_active(client, superuser_token, tenant_id: int, active: bool) -> None:
    resp = await client.patch(
        f"/api/v1/admin/tenants/{tenant_id}",
        headers=hdr(superuser_token),
        json={"is_active": active},
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_deactivated_tenant_admin_is_blocked(
    client, superuser_token, tenant_b_admin_token
):
    acme_id = await _tenant_id("acme")
    try:
        await _set_active(client, superuser_token, acme_id, False)

        me = await client.get("/api/v1/auth/me", headers=hdr(tenant_b_admin_token))
        assert me.status_code == 403, me.text
        assert me.json()["detail"]["code"] == "tenant_inactive"

        users = await client.get("/api/v1/users", headers=hdr(tenant_b_admin_token))
        assert users.status_code == 403, users.text
    finally:
        await _set_active(client, superuser_token, acme_id, True)


@pytest.mark.asyncio
async def test_deactivated_tenant_blocks_login(
    client, superuser_token, tenant_b_credentials
):
    _, email, password = tenant_b_credentials
    acme_id = await _tenant_id("acme")
    root_domain = os.environ["ROOT_DOMAIN"]
    try:
        await _set_active(client, superuser_token, acme_id, False)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=f"http://acme.{root_domain}"
        ) as ac:
            resp = await ac.post(
                "/api/v1/auth/token",
                data={"username": email, "password": password},
            )
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"]["code"] == "tenant_inactive"
    finally:
        await _set_active(client, superuser_token, acme_id, True)


@pytest.mark.asyncio
async def test_deactivated_tenant_revokes_refresh_sessions(
    client, superuser_token, tenant_b_credentials
):
    _, email, password = tenant_b_credentials
    acme_id = await _tenant_id("acme")
    root_domain = os.environ["ROOT_DOMAIN"]
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=f"http://acme.{root_domain}"
    ) as ac:
        login = await ac.post(
            "/api/v1/auth/token", data={"username": email, "password": password}
        )
        assert login.status_code == 200, login.text
        try:
            await _set_active(client, superuser_token, acme_id, False)
            refresh = await ac.post("/api/v1/auth/refresh")
            # La sesión fue revocada al desactivar (401) o el tenant la bloquea (403).
            assert refresh.status_code in (401, 403), refresh.text
        finally:
            await _set_active(client, superuser_token, acme_id, True)


@pytest.mark.asyncio
async def test_default_tenant_cannot_be_deactivated(client, superuser_token):
    default_id = await _tenant_id("default")
    resp = await client.patch(
        f"/api/v1/admin/tenants/{default_id}",
        headers=hdr(superuser_token),
        json={"is_active": False},
    )
    assert resp.status_code == 400, resp.text
    assert "por defecto" in resp.json()["detail"]
