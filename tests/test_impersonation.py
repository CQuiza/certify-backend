"""Impersonación del superuser dentro de cualquier tenant ('Ver como')."""

import os

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.main import app
from app.models.tenant import Tenant


def hdr(token: str, acting: str | None = None) -> dict:
    h = {"Authorization": f"Bearer {token}"}
    if acting is not None:
        h["X-Acting-Tenant"] = acting
    return h


async def _acme_id() -> int:
    async with AsyncSessionLocal() as session:
        t = await session.execute(select(Tenant).where(Tenant.slug == "acme"))
        return t.scalar_one().id


@pytest.mark.asyncio
async def test_superuser_impersonates_tenant(client, superuser_token, tenant_b_credentials):
    acme_id = await _acme_id()

    imp = await client.post(
        f"/api/v1/admin/tenants/{acme_id}/impersonate", headers=hdr(superuser_token)
    )
    assert imp.status_code == 200, imp.text

    # Con el header X-Acting-Tenant, el scope será acme.
    acting_headers = hdr(superuser_token, str(acme_id))
    admins = await client.get("/api/v1/dashboard/admins", headers=acting_headers)
    assert admins.status_code == 200, admins.text
    emails = [a["email"] for a in admins.json()]
    assert "admin@acme.example" in emails
    assert "super@example.com" not in emails

    acting = await client.get("/api/v1/admin/tenants/acting", headers=acting_headers)
    assert acting.status_code == 200
    assert acting.json()["slug"] == "acme"


@pytest.mark.asyncio
async def test_non_superuser_cannot_impersonate(client, student_token, tenant_b_credentials):
    acme_id = await _acme_id()
    resp = await client.post(
        f"/api/v1/admin/tenants/{acme_id}/impersonate", headers=hdr(student_token)
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_stop_restores_default_scope(client, superuser_token, tenant_b_credentials):
    acme_id = await _acme_id()

    admins = await client.get(
        "/api/v1/dashboard/admins", headers=hdr(superuser_token, str(acme_id))
    )
    assert "admin@acme.example" in [a["email"] for a in admins.json()]

    stop = await client.post("/api/v1/admin/tenants/stop", headers=hdr(superuser_token, str(acme_id)))
    assert stop.status_code == 200

    # Sin header acting, el scope vuelve al tenant de la sesión (default).
    admins = await client.get("/api/v1/dashboard/admins", headers=hdr(superuser_token))
    emails = [a["email"] for a in admins.json()]
    assert "super@example.com" in emails


@pytest.mark.asyncio
async def test_acting_null_without_impersonation(client, superuser_token):
    acting = await client.get("/api/v1/admin/tenants/acting", headers=hdr(superuser_token))
    assert acting.status_code == 200
    assert acting.json()["tenant_id"] is None


@pytest.mark.asyncio
async def test_non_superuser_header_ignored(client, student_token, tenant_b_credentials):
    acme_id = await _acme_id()
    admins = await client.get("/api/v1/dashboard/admins", headers=hdr(student_token, str(acme_id)))
    # El estudiante ni siquiera tiene acceso al endpoint (403).
    assert admins.status_code == 403


@pytest.mark.asyncio
async def test_admin_cannot_list_acting(client, tenant_b_admin_token):
    resp = await client.get(
        "/api/v1/admin/tenants/acting", headers=hdr(tenant_b_admin_token)
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_impersonation_cookie_scopes_requests_without_header(
    client, superuser_token, tenant_b_credentials
):
    """La cookie es el mecanismo real del navegador: debe aplicarse sola.

    Regresión: antes solo se probaba ``X-Acting-Tenant`` y el flujo por cookie
    podía romperse sin que la suite lo detectara.
    """
    acme_id = await _acme_id()

    imp = await client.post(
        f"/api/v1/admin/tenants/{acme_id}/impersonate", headers=hdr(superuser_token)
    )
    assert imp.status_code == 200, imp.text
    assert client.cookies.get("acting_tenant") == str(acme_id)

    acting = await client.get("/api/v1/admin/tenants/acting", headers=hdr(superuser_token))
    assert acting.status_code == 200
    assert acting.json()["slug"] == "acme"

    admins = await client.get("/api/v1/dashboard/admins", headers=hdr(superuser_token))
    assert admins.status_code == 200, admins.text
    emails = [a["email"] for a in admins.json()]
    assert "admin@acme.example" in emails


@pytest.mark.asyncio
async def test_stop_impersonation_clears_cookie(
    client, superuser_token, tenant_b_credentials
):
    acme_id = await _acme_id()
    await client.post(
        f"/api/v1/admin/tenants/{acme_id}/impersonate", headers=hdr(superuser_token)
    )
    assert client.cookies.get("acting_tenant") == str(acme_id)

    stop = await client.post("/api/v1/admin/tenants/stop", headers=hdr(superuser_token))
    assert stop.status_code == 200

    acting = await client.get("/api/v1/admin/tenants/acting", headers=hdr(superuser_token))
    assert acting.status_code == 200
    assert acting.json() == {"tenant_id": None, "slug": None}


@pytest.mark.asyncio
async def test_superuser_can_login_on_tenant_subdomain(tenant_b_credentials):
    """El superusuario es global: puede autenticarse desde el subdominio de un tenant.

    Regresión: al redirigir la impersonación al subdominio, el SPA podía quedar
    en /login y el login del superusuario devolvía 401 porque el lookup estaba
    scopeado al tenant del host.
    """
    acme_id = await _acme_id()
    root_domain = os.environ["ROOT_DOMAIN"]

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=f"http://acme.{root_domain}"
    ) as ac:
        resp = await ac.post(
            "/api/v1/auth/token",
            data={
                "username": os.environ["SUPERUSER_EMAIL"],
                "password": os.environ["SUPERUSER_PASSWORD"],
            },
        )
        assert resp.status_code == 200, resp.text
        # Entra al tenant del host en modo impersonación (auditada).
        assert ac.cookies.get("acting_tenant") == str(acme_id)

        me = await ac.get("/api/v1/auth/me")
        assert me.status_code == 200, me.text
        assert me.json()["email"] == os.environ["SUPERUSER_EMAIL"]