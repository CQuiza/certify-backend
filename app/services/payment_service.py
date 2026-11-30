"""Integración con Mercado Pago (Checkout Pro) para compra de cursos.

- Creación de preferencia (hosted) por pedido.
- Validación de la firma del webhook y consulta del estado real del pago.
- Al aprobar: inscribe al estudiante, crea el certificado "en proceso" y
  notifica por correo. Todo dentro del tenant del pedido.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import set_rls_context
from app.core.settings import get_settings
from app.core.tenant import tenant_ctx, unscoped_ctx
from app.models.payment import CourseOrder
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.repositories.tenant_repository import tenant_repository
from app.services import mercadopago_oauth_service

logger = logging.getLogger(__name__)

_MP_API = "https://api.mercadopago.com"


async def _record_webhook_event(
    db: AsyncSession, *, payment_id: str, order_id: int | None
) -> None:
    """Registra el evento de webhook sin abortar la transacción si ya existe.

    La restricción única sobre ``payment_id`` protege contra webhooks
    concurrentes; el savepoint evita que un duplicado invalide el resto del
    trabajo (inscripción, certificado pendiente, correo).
    """
    try:
        async with db.begin_nested():
            db.add(
                PaymentWebhookEvent(
                    payment_id=payment_id,
                    order_id=order_id,
                    status="approved",
                    processed_at=datetime.now(UTC),
                )
            )
            await db.flush()
    except IntegrityError:
        logger.info("Evento de webhook duplicado ignorado — payment=%s", payment_id)


class PaymentsDisabledError(RuntimeError):
    pass


class TenantPaymentsDisabledError(RuntimeError):
    pass


def payments_configured() -> bool:
    settings = get_settings()
    return bool(settings.payments_enabled and settings.mercadopago_access_token)


def _platform_commission(order_total: float) -> float:
    """Comisión global de la plataforma (split): % + monto fijo."""
    settings = get_settings()
    percent = float(settings.platform_commission_percent or 0.0)
    fixed = float(settings.platform_commission_fixed or 0.0)
    return round(order_total * percent / 100.0, 2) + fixed


def _auth_headers(token: str | None = None) -> dict[str, str]:
    settings = get_settings()
    return {"Authorization": f"Bearer {token or settings.mercadopago_access_token}"}


async def _tenant_access_token(db, tenant_id: int) -> str | None:
    """Token para cobrar en el tenant: plataforma para ``default``, OAuth si no."""
    settings = get_settings()
    tenant = await tenant_repository.get_by_id(db, tenant_id)
    if tenant is not None and tenant.slug == settings.default_tenant_slug:
        return settings.mercadopago_access_token
    return await mercadopago_oauth_service.tenant_access_token(db, tenant_id)


async def create_preference(db: AsyncSession, order: CourseOrder, base_url: str, api_prefix: str) -> tuple[str, str]:
    """Crea la preferencia de Checkout Pro y devuelve (init_point, preference_id).

    - Tenant ``default``: cobra con el token de la plataforma, sin split.
    - Cualquier otro: cobra con el token OAuth del vendedor y retiene la comisión
      de la plataforma con ``marketplace_fee`` (Split Payments 1:1).
    """
    from sqlalchemy import select

    from app.models.payment import CourseOrderItem
    from app.models.platform_settings import PlatformSettings

    settings = get_settings()
    if not payments_configured():
        raise PaymentsDisabledError("Pagos no configurados")

    tenant_settings = (
        await db.execute(select(PlatformSettings).where(PlatformSettings.tenant_id == order.tenant_id))
    ).scalar_one_or_none()
    if tenant_settings is None or not tenant_settings.mercadopago_enabled:
        raise TenantPaymentsDisabledError(
            "El pago en línea no está habilitado para esta organización"
        )

    tenant = await tenant_repository.get_by_id(db, order.tenant_id)
    is_default = bool(tenant and tenant.slug == settings.default_tenant_slug)

    if is_default:
        access_token = settings.mercadopago_access_token
    else:
        access_token = await mercadopago_oauth_service.tenant_access_token(
            db, order.tenant_id
        )
        if not access_token:
            raise TenantPaymentsDisabledError(
                "La organización debe conectar Mercado Pago para vender cursos"
            )

    rows = (
        await db.execute(
            select(CourseOrderItem).where(CourseOrderItem.order_id == order.id)
        )
    ).scalars().all()

    items = []
    for item in rows:
        items.append(
            {
                "title": item.course_title,
                "quantity": 1,
                "unit_price": float(item.unit_price),
                "currency_id": settings.payments_currency,
            }
        )

    back = settings.base_url.rstrip("/")
    # Las back_urls deben volver al host del tenant (SPA con su sesión/tenant),
    # no al host raíz. La notification_url incluye el tenant para resolver su token.
    try:
        from app.services.tenant_service import tenant_service

        origin = (await tenant_service.origin_for_tenant_id(db, order.tenant_id)).rstrip("/")
    except Exception:
        logger.exception("No se pudo resolver el origen del tenant; usando BASE_URL")
        origin = back

    brand = (
        (tenant_settings.organization_name if tenant_settings else None)
        or (tenant.name if tenant else None)
        or settings.project_name
    )

    payload: dict = {
        "items": items,
        "external_reference": order.order_no,
        "auto_return": "approved",
        "notification_url": f"{back}{api_prefix}/payments/webhook/{order.tenant_id}",
        "back_urls": {
            "success": f"{origin}/payments/order/{order.id}?status=success",
            "pending": f"{origin}/payments/order/{order.id}?status=pending",
            "failure": f"{origin}/payments/order/{order.id}?status=failure",
        },
        "statement_descriptor": str(brand)[:22],
    }

    if not is_default:
        total = float(order.total)
        fee = _platform_commission(total)
        if fee >= total:
            raise RuntimeError(
                "La comisión de la plataforma debe ser menor al total del pedido"
            )
        if fee > 0:
            # Checkout Pro: la comisión del marketplace se envía como marketplace_fee.
            payload["marketplace_fee"] = fee

    headers = {
        **_auth_headers(access_token),
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(f"{_MP_API}/checkout/preferences", json=payload, headers=headers)
    if resp.status_code >= 300:
        logger.error("MP create_preference falló — status=%s body=%s", resp.status_code, resp.text[:300])
        raise RuntimeError(f"Error al crear el pago en Mercado Pago ({resp.status_code})")
    data = resp.json()
    if settings.environment == "production":
        init_point = data.get("init_point") or data.get("sandbox_init_point")
    else:
        init_point = data.get("sandbox_init_point") or data.get("init_point")
    if not init_point:
        raise RuntimeError("Mercado Pago no devolvió init_point")
    return str(init_point), str(data.get("id"))


async def get_payment(payment_id: str, token: str | None = None) -> dict:
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(
            f"{_MP_API}/v1/payments/{payment_id}", headers=_auth_headers(token)
        )
    if resp.status_code >= 300:
        logger.error("MP get_payment falló — status=%s", resp.status_code)
        raise RuntimeError("Error consultando el pago en Mercado Pago")
    return resp.json()


async def get_merchant_order(merchant_order_id: str, token: str | None = None) -> dict:
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(
            f"{_MP_API}/v1/merchant_orders/{merchant_order_id}",
            headers=_auth_headers(token),
        )
    if resp.status_code >= 300:
        logger.error("MP get_merchant_order falló — status=%s", resp.status_code)
        raise RuntimeError("Error consultando la orden de Mercado Pago")
    return resp.json()


async def resolve_payment_from_notification(
    data_id: str,
    token: str | None = None,
    topic: str | None = None,
    action: str | None = None,
) -> dict | None:
    """Resuelve el payment id real a partir de la notificación.

    - Eventos `payment`/`payment.created` → data.id es el payment.
    - Eventos de `merchant_order` → data.id es una merchant_order; se deriva el
      primer payment de su lista.
    """
    is_merchant = bool(
        (topic and "merchant_order" in topic.lower())
        or (action and "merchant_order" in action.lower())
    )
    if is_merchant:
        merchant_order = await get_merchant_order(data_id, token)
        payments = merchant_order.get("payments") or []
        real = next((p.get("id") for p in payments if p.get("id")), None)
        if real:
            return await get_payment(str(real), token)
        return None

    try:
        return await get_payment(data_id, token)
    except RuntimeError:
        # Puede ser una merchant_order aunque el tema no lo indique.
        try:
            merchant_order = await get_merchant_order(data_id, token)
        except RuntimeError:
            return None
        payments = merchant_order.get("payments") or []
        real = next((p.get("id") for p in payments if p.get("id")), None)
        if real:
            return await get_payment(str(real), token)
        return None


async def search_payments_by_external_reference(
    external_reference: str, token: str | None = None
) -> list[dict]:
    params = {"external_reference": external_reference}
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(
            f"{_MP_API}/v1/payments/search",
            params=params,
            headers=_auth_headers(token),
        )
    if resp.status_code >= 300:
        logger.error("MP payments/search falló — status=%s", resp.status_code)
        raise RuntimeError("Error buscando el pago en Mercado Pago")
    return resp.json().get("results") or []


async def reconcile_order(db: AsyncSession, order: CourseOrder) -> CourseOrder:
    """Si el pedido está pending, busca el pago por external_reference y procesa (directo sin webhook)."""
    if order.status != "pending":
        return order
    if not payments_configured():
        return order
    token = await _tenant_access_token(db, order.tenant_id)
    if token is None:
        logger.warning(
            "Reconciliación sin token — order=%s tenant=%s", order.order_no, order.tenant_id
        )
        return order
    try:
        payments = await search_payments_by_external_reference(order.order_no, token)
    except RuntimeError:
        return order
    for payment in payments:
        if str(payment.get("status") or "").lower() == "approved":
            processed = await process_payment(
                db, payment, expected_tenant_id=order.tenant_id
            )
            if processed is not None:
                order = processed
            break
    return order


def verify_webhook_signature(request, data_id: str | None = None) -> bool:
    """Verifica x-signature (MP v2: ts, v1).

    Sin secreto solo se acepta fuera de producción. En producción el arranque
    exige MERCADOPAGO_WEBHOOK_SECRET.
    """
    settings = get_settings()
    secret = settings.mercadopago_webhook_secret
    if not secret:
        return settings.environment != "production"

    x_signature = request.headers.get("x-signature", "")
    request_id = request.headers.get("x-request-id", "")
    data_id = data_id or request.query_params.get("data.id") or request.query_params.get("id")

    params: dict[str, str] = {}
    for part in x_signature.replace(" ", "").replace(",", "&").split("&"):
        if "=" in part:
            k, v = part.split("=", 1)
            params[k] = v

    ts = params.get("ts")
    v1 = params.get("v1")
    if not (ts and v1 and data_id):
        return False

    manifest = f"id:{data_id};request-id:{request_id};ts:{ts};"
    digest = hmac.new(secret.encode("utf-8"), manifest.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest, v1)


def _payment_matches_order(order: CourseOrder, payment: dict) -> bool:
    """Verifica que el pago aprobado corresponda al monto y moneda del pedido.

    El estado del pago se consulta server-to-server, pero el monto no debe
    darse por cierto: si Mercado Pago aprueba un importe distinto (o el pedido
    fue manipulado) no se puede entregar el curso. Sin ``transaction_amount``
    no hay forma de verificarlo, así que se rechaza.
    """
    raw_amount = payment.get("transaction_amount")
    if raw_amount is None:
        return False
    try:
        amount = Decimal(str(raw_amount))
    except (InvalidOperation, ValueError):
        return False

    try:
        expected = Decimal(str(order.total))
    except (InvalidOperation, ValueError):
        return False
    if abs(amount - expected) > Decimal("0.01"):
        return False

    currency = payment.get("currency_id")
    if currency and str(currency).upper() != str(order.currency).upper():
        return False
    return True


async def process_payment(
    db: AsyncSession, payment: dict, *, expected_tenant_id: int | None = None
) -> CourseOrder | None:
    """Marca el pedido según el estado real y materializa la compra si fue aprobado."""
    external_reference = str(payment.get("external_reference") or "")
    status = str(payment.get("status") or "").lower()
    payment_id = str(payment.get("id") or "")
    if not external_reference or not payment_id:
        return None

    from sqlalchemy import select

    from app.models.course import Course
    from app.models.payment import CourseOrderItem
    from app.models.user import User
    from app.repositories.enrollment_repository import course_enrollment_repository
    from app.repositories.pending_certificate_repository import pending_certificate_repository

    # El webhook es público (llega por el host de la plataforma), así que el
    # pedido se busca SIN scope de tenant (order_no es único global); luego se
    # procesa dentro del tenant del propio pedido.
    async with unscoped_ctx():
        result = await db.execute(
            select(CourseOrder)
            .where(CourseOrder.order_no == external_reference)
            .with_for_update()
        )
        order = result.scalar_one_or_none()
        if order is None:
            logger.warning("Webhook: pedido %s no encontrado", external_reference)
            return None

        if expected_tenant_id is not None and order.tenant_id != expected_tenant_id:
            logger.warning(
                "Webhook: pedido %s no pertenece al tenant %s (es %s)",
                external_reference,
                expected_tenant_id,
                order.tenant_id,
            )
            return None

        if status == "approved" and not _payment_matches_order(order, payment):
            logger.warning(
                "Webhook: monto/moneda no coincide — order=%s pago=%s amount=%s currency=%s",
                order.order_no,
                payment_id,
                payment.get("transaction_amount"),
                payment.get("currency_id"),
            )
            return order

        if status == "approved":
            existing = (
                await db.execute(
                    select(PaymentWebhookEvent).where(
                        PaymentWebhookEvent.payment_id == payment_id
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return order
            if order.status == "approved":
                await _record_webhook_event(
                    db, payment_id=payment_id, order_id=order.id
                )
                return order

    async with tenant_ctx(order.tenant_id):
        await set_rls_context(db, order.tenant_id)
        if status == "approved":
            order.status = "approved"
            order.external_id = str(payment.get("id"))
            order.paid_at = (
                __import__("datetime").datetime.fromisoformat(payment["date_approved"].replace("Z", "+00:00"))
                if payment.get("date_approved")
                else None
            )

            items = (
                await db.execute(
                    select(CourseOrderItem).where(CourseOrderItem.order_id == order.id)
                )
            ).scalars().all()

            if order.kind == "renewal" and order.renewal_certificate_id:
                from app.models.certificate import Certificate
                from app.services.certificate_lifecycle import reset_course_progress

                cert = (
                    await db.execute(
                        select(Certificate).where(Certificate.id == order.renewal_certificate_id)
                    )
                ).scalar_one_or_none()
                for item in items:
                    course = (
                        await db.execute(select(Course).where(Course.id == item.course_id))
                    ).scalar_one_or_none()
                    if course is None:
                        continue
                    existing = await course_enrollment_repository.get_by_user_course(
                        db, order.user_id, course.id
                    )
                    if existing is None:
                        await course_enrollment_repository.create(
                            db, user_id=order.user_id, course_id=course.id
                        )
                    # Reiniciar progreso: debe volver a superar el curso.
                    await reset_course_progress(db, user_id=order.user_id, course_id=course.id)
                    # Solicitud de renovación (al 100% renueva el mismo certificado).
                    pc = await pending_certificate_repository.get_by_user_and_course(
                        db, order.user_id, course.id
                    )
                    renewal_fields = {
                        "status": "in_progress",
                        "renewal_of_certificate_id": cert.id if cert else None,
                        "certificate_type_id": cert.certificate_type_id if cert else course.certificate_type_id,
                        "created_by": order.user_id,
                        "issued_certificate_id": None,
                        "issued_at": None,
                    }
                    if pc is None:
                        pc = await pending_certificate_repository.create(
                            db,
                            user_id=order.user_id,
                            course_id=course.id,
                            certificate_type_id=cert.certificate_type_id if cert else course.certificate_type_id,
                            created_by=order.user_id,
                        )
                    await pending_certificate_repository.update(db, pc, renewal_fields)
            else:
                for item in items:
                    course = (
                        await db.execute(select(Course).where(Course.id == item.course_id))
                    ).scalar_one_or_none()
                    if course is None:
                        continue
                    existing = await course_enrollment_repository.get_by_user_course(
                        db, order.user_id, course.id
                    )
                    if existing is None:
                        await course_enrollment_repository.create(
                            db, user_id=order.user_id, course_id=course.id
                        )
                    if course.certificate_type_id:
                        pc = await pending_certificate_repository.get_by_user_and_course(
                            db, order.user_id, course.id
                        )
                        if pc is None:
                            await pending_certificate_repository.create(
                                db,
                                user_id=order.user_id,
                                course_id=course.id,
                                certificate_type_id=course.certificate_type_id,
                                created_by=order.user_id,
                            )

            user = (
                await db.execute(select(User).where(User.id == order.user_id))
            ).scalar_one_or_none()
            if user:
                from app.utils.email import send_purchase_confirmation_email

                titles = [i.course_title for i in items]
                await send_purchase_confirmation_email(
                    user.email,
                    user.name,
                    titles,
                    float(order.total),
                    tenant_id=order.tenant_id,
                )
            logger.info("Pedido aprobado — order=%s", order.order_no)
            await _record_webhook_event(db, payment_id=payment_id, order_id=order.id)
        elif status in ("refunded", "charged_back"):
            # Reembolso/contracargo: el dinero vuelve al cliente. Se marca el
            # pedido y se deja acceso vigente para revisión manual (revocar
            # inscripción/certificado es una decisión de negocio).
            order.status = "refunded"
            logger.warning(
                "Pedido %s marcado como reembolsado — payment=%s status=%s",
                order.order_no,
                payment_id,
                status,
            )
        elif status in ("cancelled", "rejected"):
            if order.status == "pending":
                order.status = "cancelled" if status == "cancelled" else "failed"
                logger.info("Pedido %s — %s", order.order_no, order.status)
            else:
                logger.info(
                    "Pedido %s ya está %s; se ignora el estado %s",
                    order.order_no,
                    order.status,
                    status,
                )
        else:
            # in_process / pending / authorized: nunca degradar un pedido ya
            # aprobado o reembolsado (MP reenvía notificaciones).
            if order.status == "pending":
                order.external_id = payment_id
                logger.info("Pedido %s en proceso — payment=%s", order.order_no, payment_id)
            else:
                logger.info(
                    "Pedido %s ya está %s; se ignora el estado %s",
                    order.order_no,
                    order.status,
                    status,
                )
        await db.flush()
        await db.refresh(order)
        return order
