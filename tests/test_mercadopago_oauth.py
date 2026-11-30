"""OAuth 1:1 de Mercado Pago: conexión del vendedor y webhook por tenant."""

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core.crypto import decrypt_secret, encrypt_secret
from app.core.database import AsyncSessionLocal
from app.core.settings import get_settings
from app.core.tenant import tenant_ctx, unscoped_ctx
from app.models.course import Course
from app.models.payment import CourseOrder
from app.models.platform_settings import PlatformSettings
from app.models.tenant import Tenant
from app.models.user import User
from app.services import mercadopago_oauth_service as oauth
from app.services import payment_service as ps


def hdr(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _acme() -> Tenant:
    async with AsyncSessionLocal() as session:
        async with unscoped_ctx():
            return (
                await session.execute(select(Tenant).where(Tenant.slug == "acme"))
            ).scalar_one()


async def _connected_settings(tenant_id: int, token: str = "SELLER-TOKEN") -> int:
    async with AsyncSessionLocal() as session:
        async with unscoped_ctx():
            row = (
                await session.execute(
                    select(PlatformSettings).where(
                        PlatformSettings.tenant_id == tenant_id
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                row = PlatformSettings(tenant_id=tenant_id)
                session.add(row)
            row.mercadopago_enabled = True
            row.mercadopago_oauth_connected = True
            row.mercadopago_seller_user_id = "MP_SELLER_1"
            row.mercadopago_seller_access_token_encrypted = encrypt_secret(token)
            await session.commit()
            return row.id


def test_pkce_challenge_rfc7636():
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert (
        oauth._code_challenge(verifier)
        == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    )


@pytest.mark.asyncio
async def test_oauth_state_roundtrip_and_tamper():
    state = oauth.build_state(tenant_id=7, user_id=3)
    payload = oauth.parse_state(state)
    assert payload["tenant_id"] == 7
    assert payload["sub"] == "3"
    verifier = oauth.code_verifier_from_state(payload)
    assert verifier and 43 <= len(verifier) <= 128

    with pytest.raises(oauth.MercadoPagoOAuthError):
        oauth.parse_state("no-es-un-jwt")


@pytest.mark.asyncio
async def test_oauth_start_without_config_returns_503(
    client, superuser_token, tenant_b_credentials
):
    acme = await _acme()
    resp = await client.get(
        "/api/v1/configuration/payments/oauth/start",
        headers={**hdr(superuser_token), "X-Acting-Tenant": str(acme.id)},
    )
    assert resp.status_code == 503
    assert "OAuth de Mercado Pago no configurado" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_oauth_callback_stores_encrypted_tokens(
    client, superuser_token, tenant_b_credentials, monkeypatch
):
    acme = await _acme()
    settings = get_settings()
    old_id, old_secret = (
        settings.mercadopago_client_id,
        settings.mercadopago_client_secret,
    )
    settings.mercadopago_client_id = "APP_TEST"
    settings.mercadopago_client_secret = "SECRET_TEST"

    async def fake_exchange(code: str, code_verifier: str) -> dict:
        assert code == "CODE_OK"
        assert code_verifier and len(code_verifier) >= 43
        return {
            "access_token": "APP_USR-SELLER-TOKEN",
            "refresh_token": "TG-REFRESH",
            "expires_in": 21600,
            "user_id": 998877,
            "live_mode": False,
        }

    monkeypatch.setattr(oauth, "exchange_code", fake_exchange)

    try:
        start = await client.get(
            "/api/v1/configuration/payments/oauth/start",
            headers={**hdr(superuser_token), "X-Acting-Tenant": str(acme.id)},
        )
        assert start.status_code == 200, start.text
        assert "client_id=APP_TEST" in start.json()["authorization_url"]
        assert "code_challenge=" in start.json()["authorization_url"]
        assert "code_challenge_method=S256" in start.json()["authorization_url"]

        state = oauth.build_state(tenant_id=acme.id, user_id=1)
        callback = await client.get(
            "/api/v1/configuration/payments/oauth/callback",
            params={"code": "CODE_OK", "state": state},
        )
        assert callback.status_code in (302, 307), callback.text
        assert "mp=connected" in callback.headers["location"]

        async with AsyncSessionLocal() as session:
            async with unscoped_ctx():
                row = (
                    await session.execute(
                        select(PlatformSettings).where(
                            PlatformSettings.tenant_id == acme.id
                        )
                    )
                ).scalar_one()
                assert row.mercadopago_oauth_connected is True
                assert row.mercadopago_seller_user_id == "998877"
                assert (
                    decrypt_secret(row.mercadopago_seller_access_token_encrypted)
                    == "APP_USR-SELLER-TOKEN"
                )
                assert (
                    decrypt_secret(row.mercadopago_seller_refresh_token_encrypted)
                    == "TG-REFRESH"
                )

        config = await client.get(
            "/api/v1/configuration/payments",
            headers={**hdr(superuser_token), "X-Acting-Tenant": str(acme.id)},
        )
        assert config.status_code == 200
        body = config.json()
        assert body["connected"] is True
        assert body["seller_user_id"] == "998877"
        assert body["is_default_tenant"] is False
        assert body["oauth_configured"] is True
    finally:
        settings.mercadopago_client_id = old_id
        settings.mercadopago_client_secret = old_secret


@pytest.mark.asyncio
async def test_oauth_callback_invalid_state_redirects(
    client, tenant_b_credentials, monkeypatch
):
    resp = await client.get(
        "/api/v1/configuration/payments/oauth/callback",
        params={"code": "X", "state": "invalido"},
    )
    assert resp.status_code in (302, 307)
    assert "mp=error" in resp.headers["location"]


@pytest.mark.asyncio
async def test_disconnect_clears_tokens(
    client, superuser_token, tenant_b_credentials
):
    acme = await _acme()
    await _connected_settings(acme.id)

    resp = await client.delete(
        "/api/v1/configuration/payments/oauth",
        headers={**hdr(superuser_token), "X-Acting-Tenant": str(acme.id)},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["connected"] is False

    async with AsyncSessionLocal() as session:
        async with unscoped_ctx():
            row = (
                await session.execute(
                    select(PlatformSettings).where(
                        PlatformSettings.tenant_id == acme.id
                    )
                )
            ).scalar_one()
            assert row.mercadopago_oauth_connected is False
            assert row.mercadopago_seller_access_token_encrypted is None
            assert row.mercadopago_seller_user_id is None


@pytest.mark.asyncio
async def test_webhook_for_tenant_uses_seller_token(
    client, tenant_b_credentials, monkeypatch
):
    acme = await _acme()
    await _connected_settings(acme.id, token="TOKEN-ACME")

    async with AsyncSessionLocal() as session:
        async with tenant_ctx(acme.id):
            admin = (
                await session.execute(
                    select(User).where(User.email == "admin@acme.example")
                )
            ).scalar_one()
            course = Course(
                title="Curso Webhook Tenant",
                status="published",
                price=1000,
                is_for_sale=True,
            )
            session.add(course)
            await session.flush()
            order = CourseOrder(
                order_no="ORDTENANTWH",
                user_id=admin.id,
                total=1000,
                currency="COP",
                status="pending",
            )
            session.add(order)
            await session.commit()
            order_no = order.order_no

    seen: dict = {}

    async def fake_get_payment(payment_id: str, token: str | None = None):
        seen["token"] = token
        return {
            "id": payment_id,
            "status": "approved",
            "external_reference": order_no,
            "transaction_amount": 1000,
            "currency_id": "COP",
            "date_approved": "2026-11-30T10:00:00-04:00",
        }

    monkeypatch.setattr(ps, "get_payment", fake_get_payment)

    resp = await client.post(
        f"/api/v1/payments/webhook/{acme.id}",
        json={"action": "payment.created", "data": {"id": "PAY_TENANT"}},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "ok"
    assert seen["token"] == "TOKEN-ACME"

    async with AsyncSessionLocal() as session:
        async with tenant_ctx(acme.id):
            updated = (
                await session.execute(
                    select(CourseOrder).where(CourseOrder.order_no == order_no)
                )
            ).scalar_one()
            assert updated.status == "approved"


@pytest.mark.asyncio
async def test_webhook_for_tenant_without_connection_is_ignored(
    client, tenant_b_credentials
):
    acme = await _acme()
    resp = await client.post(
        f"/api/v1/payments/webhook/{acme.id}",
        json={"action": "payment.created", "data": {"id": "PAY_NO_TOKEN"}},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "ignored"
