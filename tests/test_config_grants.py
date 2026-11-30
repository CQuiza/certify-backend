"""Candados temporales de configuración y notificaciones in-app."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select

from app.core.database import AsyncSessionLocal
from app.core.tenant import unscoped_ctx
from app.models.tenant import Tenant
from app.models.tenant_config_grant import TenantConfigGrant
from app.models.tenant_notification import TenantNotification


def hdr(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
async def _clean_grants_and_notifications():
    async with AsyncSessionLocal() as session:
        async with unscoped_ctx():
            await session.execute(delete(TenantNotification))
            await session.execute(delete(TenantConfigGrant))
            await session.commit()
    yield


async def _acme_id() -> int:
    async with AsyncSessionLocal() as session:
        async with unscoped_ctx():
            return (
                await session.execute(select(Tenant.id).where(Tenant.slug == "acme"))
            ).scalar_one()


async def _grant(client, superuser_token, tenant_id: int, section: str, hours: int = 2):
    return await client.post(
        f"/api/v1/admin/tenants/{tenant_id}/config-grants",
        headers=hdr(superuser_token),
        json={"section": section, "hours": hours, "note": "verificado por llamada"},
    )


@pytest.mark.asyncio
async def test_admin_cannot_edit_without_grant(
    client, superuser_token, tenant_b_admin_token, tenant_b_credentials
):
    acme_id = await _acme_id()
    resp = await client.put(
        "/api/v1/configuration/organization",
        headers=hdr(tenant_b_admin_token),
        json={"organization_name": "ACME sin permiso"},
    )
    assert resp.status_code == 403
    assert "bloqueada" in resp.json()["detail"]

    pay = await client.put(
        "/api/v1/configuration/payments",
        headers=hdr(tenant_b_admin_token),
        json={"mercadopago_enabled": True},
    )
    assert pay.status_code == 403

    perms = await client.get(
        "/api/v1/configuration/permissions", headers=hdr(tenant_b_admin_token)
    )
    assert perms.status_code == 200
    body = perms.json()
    assert body["role"] == "admin"
    assert body["sections"]["organization"]["editable"] is False
    assert body["sections"]["payments"]["editable"] is False


@pytest.mark.asyncio
async def test_superuser_grant_allows_admin_and_revoke_blocks(
    client, superuser_token, tenant_b_admin_token, tenant_b_credentials
):
    acme_id = await _acme_id()

    created = await _grant(client, superuser_token, acme_id, "organization", hours=2)
    assert created.status_code == 201, created.text
    grant_id = created.json()["id"]
    assert created.json()["active"] is True

    org = await client.put(
        "/api/v1/configuration/organization",
        headers=hdr(tenant_b_admin_token),
        json={"organization_name": "ACME Autorizado"},
    )
    assert org.status_code == 200, org.text
    assert org.json()["organization_name"] == "ACME Autorizado"

    perms = await client.get(
        "/api/v1/configuration/permissions", headers=hdr(tenant_b_admin_token)
    )
    assert perms.json()["sections"]["organization"]["editable"] is True
    assert perms.json()["sections"]["organization"]["expires_at"]

    revoked = await client.delete(
        f"/api/v1/admin/tenants/{acme_id}/config-grants/{grant_id}",
        headers=hdr(superuser_token),
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["active"] is False

    blocked = await client.put(
        "/api/v1/configuration/organization",
        headers=hdr(tenant_b_admin_token),
        json={"organization_name": "ACME Otra Vez"},
    )
    assert blocked.status_code == 403


@pytest.mark.asyncio
async def test_payments_grant_allows_oauth_start(
    client, superuser_token, tenant_b_admin_token, tenant_b_credentials, monkeypatch
):
    from app.core.settings import get_settings

    acme_id = await _acme_id()
    settings = get_settings()
    old_id, old_secret = (
        settings.mercadopago_client_id,
        settings.mercadopago_client_secret,
    )
    settings.mercadopago_client_id = "APP_TEST"
    settings.mercadopago_client_secret = "SECRET_TEST"
    try:
        denied = await client.get(
            "/api/v1/configuration/payments/oauth/start",
            headers=hdr(tenant_b_admin_token),
        )
        assert denied.status_code == 403

        created = await _grant(client, superuser_token, acme_id, "payments")
        assert created.status_code == 201, created.text

        allowed = await client.get(
            "/api/v1/configuration/payments/oauth/start",
            headers=hdr(tenant_b_admin_token),
        )
        assert allowed.status_code == 200, allowed.text
        assert "code_challenge=" in allowed.json()["authorization_url"]
    finally:
        settings.mercadopago_client_id = old_id
        settings.mercadopago_client_secret = old_secret


@pytest.mark.asyncio
async def test_expired_grant_blocks_edit(
    client, superuser_token, tenant_b_admin_token, tenant_b_credentials
):
    acme_id = await _acme_id()
    created = await _grant(client, superuser_token, acme_id, "organization")
    grant_id = created.json()["id"]

    async with AsyncSessionLocal() as session:
        async with unscoped_ctx():
            grant = await session.get(TenantConfigGrant, grant_id)
            assert grant is not None
            grant.expires_at = datetime.now(UTC) - timedelta(minutes=1)
            await session.commit()

    resp = await client.put(
        "/api/v1/configuration/organization",
        headers=hdr(tenant_b_admin_token),
        json={"organization_name": "ACME Vencido"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_grant_creates_in_app_notifications(
    client, superuser_token, tenant_b_admin_token, tenant_b_credentials
):
    acme_id = await _acme_id()
    created = await _grant(client, superuser_token, acme_id, "payments")
    assert created.status_code == 201

    listing = await client.get(
        "/api/v1/notifications", headers=hdr(tenant_b_admin_token)
    )
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["unread"] >= 1
    kinds = [item["kind"] for item in body["items"]]
    assert "config_grant_granted" in kinds
    first = body["items"][0]

    read = await client.post(
        f"/api/v1/notifications/{first['id']}/read",
        headers=hdr(tenant_b_admin_token),
    )
    assert read.status_code == 200
    assert read.json()["ok"] is True

    listing = await client.get(
        "/api/v1/notifications", headers=hdr(tenant_b_admin_token)
    )
    assert listing.json()["unread"] == 0


@pytest.mark.asyncio
async def test_superuser_always_editable_and_sections_scope(
    client, superuser_token, tenant_b_credentials
):
    acme_id = await _acme_id()
    org = await client.put(
        "/api/v1/configuration/organization",
        headers=hdr(superuser_token),
        json={"organization_name": "ACME Super"},
    )
    assert org.status_code == 200

    perms = await client.get(
        "/api/v1/configuration/permissions", headers=hdr(superuser_token)
    )
    assert perms.json()["role"] == "superuser"
    assert perms.json()["sections"]["payments"]["editable"] is True

    grants = await client.get(
        f"/api/v1/admin/tenants/{acme_id}/config-grants",
        headers=hdr(superuser_token),
    )
    assert grants.status_code == 200
