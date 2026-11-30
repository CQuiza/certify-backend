"""Endurecimiento de la pasarela: firma, monto/moneda, recompra y aislamiento."""

import hashlib
import hmac
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.core.tenant import tenant_ctx, unscoped_ctx
from app.models.course import CourseEnrollment
from app.models.payment import CourseOrder
from app.models.tenant import Tenant
from app.models.user import User
from app.services import payment_service as ps


def hdr(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _create_for_sale_course(
    client, superuser_token, title: str, price: int = 50000
) -> int:
    resp = await client.post(
        "/api/v1/courses",
        headers=hdr(superuser_token),
        json={
            "title": title,
            "description": "x",
            "status": "published",
            "price": price,
            "is_for_sale": True,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _checkout(client, monkeypatch, student_token, course_id: int) -> int:
    """Crea el pedido sin llamar a Mercado Pago (preferencia simulada)."""
    import app.api.v1.endpoints.payments as payments_mod

    monkeypatch.setattr(payments_mod, "payments_configured", lambda: True)
    monkeypatch.setattr(ps, "payments_configured", lambda: True)

    async def fake_preference(db, order, base_url, api_prefix):
        return "https://init.mp/fake", "PREF_TEST"

    monkeypatch.setattr(payments_mod, "create_preference", fake_preference)

    resp = await client.post(
        "/api/v1/payments/checkout",
        headers=hdr(student_token),
        json={"course_ids": [course_id]},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["order_id"]


async def _order_row(order_id: int) -> CourseOrder:
    async with AsyncSessionLocal() as session:
        async with unscoped_ctx():
            row = await session.get(CourseOrder, order_id)
            assert row is not None
            return row


async def _enrollments(course_id: int) -> list[CourseEnrollment]:
    async with AsyncSessionLocal() as session:
        async with unscoped_ctx():
            rows = await session.execute(
                select(CourseEnrollment).where(CourseEnrollment.course_id == course_id)
            )
            return list(rows.scalars().all())


async def _acme_id() -> int:
    async with AsyncSessionLocal() as session:
        async with unscoped_ctx():
            result = await session.execute(select(Tenant).where(Tenant.slug == "acme"))
            return result.scalar_one().id


async def _post_webhook(client, payment_id: str, headers: dict | None = None):
    return await client.post(
        "/api/v1/payments/webhook",
        json={"action": "payment.created", "data": {"id": payment_id}},
        headers=headers or {},
    )


@pytest.mark.asyncio
async def test_webhook_rejects_amount_mismatch(
    client, superuser_token, student_token, monkeypatch
):
    """Un pago aprobado por un monto distinto no debe entregar el curso."""
    course_id = await _create_for_sale_course(client, superuser_token, "Curso Monto")
    order_id = await _checkout(client, monkeypatch, student_token, course_id)
    order_no = (await _order_row(order_id)).order_no

    async def fake_get_payment(payment_id: str, token: str | None = None):
        return {
            "id": payment_id,
            "status": "approved",
            "external_reference": order_no,
            "transaction_amount": 100,
            "currency_id": "COP",
            "date_approved": "2026-10-13T12:00:00-04:00",
        }

    monkeypatch.setattr(ps, "get_payment", fake_get_payment)

    resp = await _post_webhook(client, "PAY_LOW")
    assert resp.status_code == 200, resp.text
    assert (await _order_row(order_id)).status == "pending"
    assert await _enrollments(course_id) == []


@pytest.mark.asyncio
async def test_webhook_rejects_currency_mismatch(
    client, superuser_token, student_token, monkeypatch
):
    course_id = await _create_for_sale_course(client, superuser_token, "Curso Moneda")
    order_id = await _checkout(client, monkeypatch, student_token, course_id)
    order_no = (await _order_row(order_id)).order_no

    async def fake_get_payment(payment_id: str, token: str | None = None):
        return {
            "id": payment_id,
            "status": "approved",
            "external_reference": order_no,
            "transaction_amount": 50000,
            "currency_id": "USD",
            "date_approved": "2026-10-13T12:00:00-04:00",
        }

    monkeypatch.setattr(ps, "get_payment", fake_get_payment)

    resp = await _post_webhook(client, "PAY_USD")
    assert resp.status_code == 200, resp.text
    assert (await _order_row(order_id)).status == "pending"
    assert await _enrollments(course_id) == []


@pytest.mark.asyncio
async def test_webhook_approves_when_amount_matches(
    client, superuser_token, student_token, monkeypatch
):
    course_id = await _create_for_sale_course(client, superuser_token, "Curso Correcto")
    order_id = await _checkout(client, monkeypatch, student_token, course_id)
    order_no = (await _order_row(order_id)).order_no

    async def fake_get_payment(payment_id: str, token: str | None = None):
        return {
            "id": payment_id,
            "status": "approved",
            "external_reference": order_no,
            "transaction_amount": 50000,
            "currency_id": "COP",
            "date_approved": "2026-10-13T12:00:00-04:00",
        }

    monkeypatch.setattr(ps, "get_payment", fake_get_payment)

    resp = await _post_webhook(client, "PAY_OK")
    assert resp.status_code == 200, resp.text
    assert (await _order_row(order_id)).status == "approved"
    assert len(await _enrollments(course_id)) == 1


@pytest.mark.asyncio
async def test_checkout_blocks_course_already_owned(
    client, superuser_token, student_token, monkeypatch
):
    """No se debe poder pagar dos veces el mismo curso."""
    course_id = await _create_for_sale_course(client, superuser_token, "Curso Recompra")
    order_id = await _checkout(client, monkeypatch, student_token, course_id)
    order_no = (await _order_row(order_id)).order_no

    async def fake_get_payment(payment_id: str, token: str | None = None):
        return {
            "id": payment_id,
            "status": "approved",
            "external_reference": order_no,
            "transaction_amount": 50000,
            "currency_id": "COP",
            "date_approved": "2026-10-13T12:00:00-04:00",
        }

    monkeypatch.setattr(ps, "get_payment", fake_get_payment)
    assert (await _post_webhook(client, "PAY_DUP")).status_code == 200
    assert len(await _enrollments(course_id)) == 1

    again = await client.post(
        "/api/v1/payments/checkout",
        headers=hdr(student_token),
        json={"course_ids": [course_id]},
    )
    assert again.status_code == 409, again.text
    assert "Ya tienes acceso" in again.json()["detail"]


@pytest.mark.asyncio
async def test_webhook_rejects_bad_signature_when_secret_configured(
    client, monkeypatch
):
    """En producción (con secreto) una firma inválida no debe procesarse."""
    monkeypatch.setattr(
        ps,
        "get_settings",
        lambda: SimpleNamespace(
            mercadopago_webhook_secret="webhook-secret",
            environment="production",
        ),
    )

    resp = await _post_webhook(
        client, "PAY_SIGNED", headers={"x-signature": "ts=1,v1=invalid"}
    )
    assert resp.status_code == 401
    assert resp.json()["status"] == "invalid_signature"


@pytest.mark.asyncio
async def test_webhook_accepts_valid_signature(
    client, superuser_token, student_token, monkeypatch
):
    secret = "webhook-secret"
    request_id = "req-1"
    ts = "1700000000"
    course_id = await _create_for_sale_course(client, superuser_token, "Curso Firma")
    order_id = await _checkout(client, monkeypatch, student_token, course_id)
    order_no = (await _order_row(order_id)).order_no
    payment_id = "PAY_SIGNED_OK"

    digest = hmac.new(
        secret.encode(),
        f"id:{payment_id};request-id:{request_id};ts:{ts};".encode(),
        hashlib.sha256,
    ).hexdigest()

    monkeypatch.setattr(
        ps,
        "get_settings",
        lambda: SimpleNamespace(
            mercadopago_webhook_secret=secret,
            environment="production",
        ),
    )

    async def fake_get_payment(pid: str, token: str | None = None):
        return {
            "id": pid,
            "status": "approved",
            "external_reference": order_no,
            "transaction_amount": 50000,
            "currency_id": "COP",
            "date_approved": "2026-10-13T12:00:00-04:00",
        }

    monkeypatch.setattr(ps, "get_payment", fake_get_payment)

    resp = await _post_webhook(
        client,
        payment_id,
        headers={
            "x-signature": f"ts={ts},v1={digest}",
            "x-request-id": request_id,
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "ok"
    assert (await _order_row(order_id)).status == "approved"


@pytest.mark.asyncio
async def test_webhook_marks_order_refunded_without_downgrading(
    client, superuser_token, student_token, monkeypatch
):
    """Un reembolso/contracargo marca el pedido y no lo devuelve a pending."""
    course_id = await _create_for_sale_course(client, superuser_token, "Curso Reembolso")
    order_id = await _checkout(client, monkeypatch, student_token, course_id)
    order_no = (await _order_row(order_id)).order_no

    async def fake_get_payment(payment_id: str, token: str | None = None):
        status = "approved" if payment_id == "PAY_BUY" else "refunded"
        return {
            "id": payment_id,
            "status": status,
            "external_reference": order_no,
            "transaction_amount": 50000,
            "currency_id": "COP",
            "date_approved": "2026-10-13T12:00:00-04:00",
        }

    monkeypatch.setattr(ps, "get_payment", fake_get_payment)

    assert (await _post_webhook(client, "PAY_BUY")).status_code == 200
    assert (await _order_row(order_id)).status == "approved"

    refund = await _post_webhook(client, "PAY_REFUND")
    assert refund.status_code == 200, refund.text
    assert (await _order_row(order_id)).status == "refunded"

    async def fake_in_process(payment_id: str):
        return {
            "id": payment_id,
            "status": "in_process",
            "external_reference": order_no,
            "transaction_amount": 50000,
            "currency_id": "COP",
        }

    monkeypatch.setattr(ps, "get_payment", fake_in_process)
    assert (await _post_webhook(client, "PAY_LATER")).status_code == 200
    # Una notificación posterior no degrada un pedido ya reembolsado.
    assert (await _order_row(order_id)).status == "refunded"


@pytest.mark.asyncio
async def test_webhook_accepts_id_in_query(
    client, superuser_token, student_token, monkeypatch
):
    """IPN/notificaciones que traen el id en query (?id=...&topic=payment)."""
    course_id = await _create_for_sale_course(client, superuser_token, "Curso IPN")
    order_id = await _checkout(client, monkeypatch, student_token, course_id)
    order_no = (await _order_row(order_id)).order_no

    async def fake_get_payment(payment_id: str, token: str | None = None):
        return {
            "id": payment_id,
            "status": "approved",
            "external_reference": order_no,
            "transaction_amount": 50000,
            "currency_id": "COP",
            "date_approved": "2026-10-13T12:00:00-04:00",
        }

    monkeypatch.setattr(ps, "get_payment", fake_get_payment)

    resp = await client.post(
        "/api/v1/payments/webhook",
        params={"id": "PAY_IPN", "topic": "payment"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "ok"
    assert (await _order_row(order_id)).status == "approved"


@pytest.mark.asyncio
async def test_reconcile_is_throttled(
    client, superuser_token, student_token, monkeypatch
):
    """El polling cada 5 s no debe consultar Mercado Pago en cada petición."""
    import app.api.v1.endpoints.payments as payments_mod

    course_id = await _create_for_sale_course(client, superuser_token, "Curso Polling")
    order_id = await _checkout(client, monkeypatch, student_token, course_id)
    order_no = (await _order_row(order_id)).order_no

    monkeypatch.setattr(payments_mod, "payments_configured", lambda: True)
    monkeypatch.setattr(ps, "payments_configured", lambda: True)

    calls: list[str] = []

    async def fake_search(external_reference: str, token: str | None = None):
        calls.append(external_reference)
        return []

    monkeypatch.setattr(ps, "search_payments_by_external_reference", fake_search)

    url = f"/api/v1/payments/orders/{order_id}"
    first = await client.get(url, headers=hdr(student_token))
    second = await client.get(url, headers=hdr(student_token))
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert calls == [order_no]


@pytest.mark.asyncio
async def test_student_cannot_read_order_from_other_tenant(
    client, student_token, tenant_b_credentials
):
    acme_id = await _acme_id()

    async with AsyncSessionLocal() as session:
        async with tenant_ctx(acme_id):
            admin = (
                await session.execute(
                    select(User).where(User.email == "admin@acme.example")
                )
            ).scalar_one()
            order = CourseOrder(
                order_no="ORDFORA1",
                user_id=admin.id,
                total=1000,
                currency="COP",
                status="pending",
            )
            session.add(order)
            await session.flush()
            order_id = order.id
            await session.commit()

    try:
        resp = await client.get(
            f"/api/v1/payments/orders/{order_id}", headers=hdr(student_token)
        )
        assert resp.status_code == 404, resp.text
    finally:
        async with AsyncSessionLocal() as session:
            async with tenant_ctx(acme_id):
                row = await session.get(CourseOrder, order_id)
                if row is not None:
                    await session.delete(row)
                    await session.commit()
