"""Pagos de cursos con Mercado Pago (Checkout Pro)."""

import logging
import time
import uuid
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies import get_current_user
from app.core.database import get_db, get_db_unscoped
from app.core.rate_limit import rate_limit
from app.core.settings import get_settings
from app.core.valkey import build_key, get_valkey
from app.models.certificate import Certificate
from app.models.course import Course
from app.models.enums import CourseStatus
from app.models.payment import CourseOrder, CourseOrderItem
from app.models.user import User
from app.repositories.certificate_repository import certificate_repository
from app.repositories.course_repository import course_repository
from app.repositories.enrollment_repository import course_enrollment_repository
from app.repositories.pending_certificate_repository import pending_certificate_repository
from app.schemas.payment import CheckoutRequest, CheckoutResponse, OrderItemRead, OrderRead
from app.services.access import is_super_or_admin
from app.services import mercadopago_oauth_service
from app.services.payment_service import (
    PaymentsDisabledError,
    TenantPaymentsDisabledError,
    create_preference,
    get_payment,
    payments_configured,
    process_payment,
    reconcile_order,
    resolve_payment_from_notification,
    verify_webhook_signature,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/payments", tags=["payments"])


def _new_order_no() -> str:
    return f"ORD{int(time.time())}{uuid.uuid4().hex[:6].upper()}"


#: Ventana mínima entre reconciliaciones de un mismo pedido.
_RECONCILE_WINDOW_SECONDS = 15
#: Fallback sin Valkey (desarrollo/tests).
_reconcile_memory: dict[int, float] = {}


async def _claim_reconciliation(order_id: int) -> bool:
    """Reclama la reconciliación de un pedido para no consultar MP en cada polling."""
    client = get_valkey()
    if client is None:
        now = time.monotonic()
        if len(_reconcile_memory) > 1000:
            cutoff = now - _RECONCILE_WINDOW_SECONDS
            for key, seen_at in list(_reconcile_memory.items()):
                if seen_at < cutoff:
                    _reconcile_memory.pop(key, None)
        last = _reconcile_memory.get(order_id, 0.0)
        if now - last < _RECONCILE_WINDOW_SECONDS:
            return False
        _reconcile_memory[order_id] = now
        return True

    key = build_key("cache", "reconcile", "order", order_id)
    try:
        return bool(
            await client.set(key, "1", nx=True, ex=_RECONCILE_WINDOW_SECONDS)
        )
    except Exception:  # noqa: BLE001 — sin Valkey se reconcilia igual
        logger.debug("No se pudo reclamar la reconciliación — order=%s", order_id)
        return True


@router.post(
    "/checkout",
    response_model=CheckoutResponse,
    dependencies=[Depends(rate_limit("payments.checkout", 10, 60))],
)
async def checkout(
    body: CheckoutRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
):
    if current.role != "student":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Solo estudiantes pueden comprar cursos"
        )
    if not payments_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="El pago en línea no está disponible en este momento",
        )

    ids = list(dict.fromkeys(body.course_ids))
    rows = (
        await db.execute(select(Course).where(Course.id.in_(ids)))
    ).scalars().all()
    if len(rows) != len(ids):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Algún curso no existe")

    for course in rows:
        if course.status != CourseStatus.published.value or not course.is_for_sale or not course.price or course.price <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"El curso '{course.title}' no está disponible para compra",
            )
        if await course_enrollment_repository.get_by_user_course(db, current.id, course.id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Ya tienes acceso al curso '{course.title}'",
            )

    settings = get_settings()
    total = sum(course.price for course in rows)  # type: ignore[operator]
    order = CourseOrder(
        order_no=_new_order_no(),
        user_id=current.id,
        total=total,
        currency=settings.payments_currency,
        status="pending",
    )
    db.add(order)
    await db.flush()
    for course in rows:
        db.add(
            CourseOrderItem(
                order_id=order.id,
                course_id=course.id,
                unit_price=course.price,
                course_title=course.title,
            )
        )
    await db.flush()

    base = settings.base_url.rstrip("/")
    try:
        init_point, external_id = await create_preference(
            db, order, base, settings.api_v1_prefix
        )
    except TenantPaymentsDisabledError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except PaymentsDisabledError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    order.external_id = external_id
    await db.commit()
    logger.info("Checkout creado — order=%s user=%s total=%s", order.order_no, current.id, total)
    return CheckoutResponse(order_id=order.id, init_point=init_point)


@router.post(
    "/renew/{certificate_id}",
    response_model=CheckoutResponse,
    dependencies=[Depends(rate_limit("payments.renew", 10, 60))],
)
async def renew_checkout(
    certificate_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
    background_tasks: BackgroundTasks,
):
    """Solicita la renovación de un certificado vencido (autoservicio).

    Reasigna el curso + reinicia el progreso y crea la solicitud de renovación.
    Si el precio de renovación es 0 (explícito) se inicia gratis; si no, crea el
    pago en Mercado Pago por el valor del curso.
    """
    if current.role != "student":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Solo estudiantes")
    cert = await certificate_repository.get_by_id(db, certificate_id)
    if not cert or cert.user_id != current.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Certificado no encontrado")
    if cert.status != "expired":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Solo se pueden renovar certificados vencidos")
    if cert.course_id is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El certificado no tiene curso asociado")

    if await pending_certificate_repository.get_in_progress_renewal(db, cert.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ya tienes una renovación en curso para este certificado",
        )

    course = await course_repository.get_by_id(db, cert.course_id)
    if course is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Curso no encontrado")

    price = course.renewal_price if course.renewal_price is not None else course.price
    price = price or Decimal("0")

    if price == 0:
        from app.services.certificate_lifecycle import certificate_lifecycle

        await certificate_lifecycle.start_renewal(
            db, admin=current, cert=cert, background_tasks=background_tasks
        )
        await db.commit()
        logger.info("Renovación gratuita iniciada — cert=%s user=%s", cert.id, current.id)
        return CheckoutResponse(
            free=True,
            detail="Renovación iniciada. Vuelve a completar el curso para reactivar el certificado.",
        )

    if not payments_configured():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="El pago en línea no está disponible")

    settings = get_settings()
    order = CourseOrder(
        order_no=_new_order_no(),
        user_id=current.id,
        total=price,
        currency=settings.payments_currency,
        status="pending",
        kind="renewal",
        renewal_certificate_id=cert.id,
    )
    db.add(order)
    await db.flush()
    db.add(
        CourseOrderItem(
            order_id=order.id, course_id=course.id, unit_price=price, course_title=course.title
        )
    )
    await db.flush()

    base = settings.base_url.rstrip("/")
    try:
        init_point, external_id = await create_preference(db, order, base, settings.api_v1_prefix)
    except (TenantPaymentsDisabledError, PaymentsDisabledError) as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    order.external_id = external_id
    await db.commit()
    logger.info("Checkout renovación creado — order=%s cert=%s", order.order_no, cert.id)
    return CheckoutResponse(order_id=order.id, init_point=init_point)


@router.get("/orders/{order_id}", response_model=OrderRead)
async def get_order(
    order_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
):
    order = (
        await db.execute(select(CourseOrder).where(CourseOrder.id == order_id))
    ).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pedido no encontrado")
    if order.user_id != current.id and not is_super_or_admin(current):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permiso")

    items = (
        await db.execute(select(CourseOrderItem).where(CourseOrderItem.order_id == order.id))
    ).scalars().all()

    # Reconciliación: si el pedido está pending, el polling consulta a Mercado Pago
    # por external_reference (sin depender del webhook) y procesa la aprobación.
    # Se limita a una consulta cada 15 s por pedido para no agotar la cuota de MP.
    if (
        order.status == "pending"
        and payments_configured()
        and await _claim_reconciliation(order.id)
    ):
        try:
            await reconcile_order(db, order)
            await db.commit()
            await db.refresh(order)
        except Exception:
            logger.exception("Reconciliación fallida — order=%s", order.id)

    return OrderRead(
        id=order.id,
        order_no=order.order_no,
        total=order.total,
        currency=order.currency,
        status=order.status,
        created_at=order.created_at,
        paid_at=order.paid_at,
        items=[OrderItemRead.model_validate(i) for i in items],
    )


@router.post(
    "/webhook",
    dependencies=[Depends(rate_limit("payments.webhook", 600, 60, per_user=False))],
)
async def payment_webhook(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db_unscoped)],
):
    """Notificación de Mercado Pago (tenant por defecto / preferencias legacy)."""
    return await _handle_payment_webhook(request, db, tenant_id=None)


@router.post(
    "/webhook/{tenant_id}",
    dependencies=[Depends(rate_limit("payments.webhook", 600, 60, per_user=False))],
)
async def payment_webhook_tenant(
    tenant_id: int,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db_unscoped)],
):
    """Notificación de una organización: se consulta el pago con SU token OAuth."""
    return await _handle_payment_webhook(request, db, tenant_id=tenant_id)


async def _handle_payment_webhook(
    request: Request, db: AsyncSession, *, tenant_id: int | None
):
    """Procesa la notificación de Mercado Pago.

    La firma (x-signature) se valida cuando hay secreto configurado; la
    validación real es server-to-server: se consulta el estado del pago con el
    token del tenant y solo se procesa si su external_reference coincide con un
    pedido de esa organización.
    """
    try:
        raw = await request.body()
        import json

        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            form = await request.form()
            data = dict(form)

        resource_id = None
        action = None
        topic = request.query_params.get("topic") or (data.get("topic") if isinstance(data, dict) else None)
        if isinstance(data, dict):
            action = data.get("action")
            inner = data.get("data")
            if isinstance(inner, dict):
                resource_id = inner.get("id")
            if resource_id is None:
                resource_id = (
                    data.get("data.id")
                    or data.get("id")
                    or request.query_params.get("data.id")
                    or request.query_params.get("id")
                )
    except Exception:
        logger.exception("Webhook: error parseando notificación")
        return {"status": "ignored"}

    if not resource_id:
        return {"status": "ignored"}

    if not verify_webhook_signature(request, str(resource_id)):
        logger.warning("Webhook: firma inválida — id=%s", resource_id)
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"status": "invalid_signature"},
        )

    if tenant_id is None:
        token = get_settings().mercadopago_access_token
    else:
        token = await mercadopago_oauth_service.tenant_access_token(db, tenant_id)
        if not token:
            logger.warning(
                "Webhook: la organización %s no tiene Mercado Pago conectado", tenant_id
            )
            return {"status": "ignored"}

    try:
        payment = await resolve_payment_from_notification(
            str(resource_id), token=token, topic=topic, action=action
        )
    except Exception:
        logger.exception("Webhook: no se pudo resolver el payment — id=%s", resource_id)
        return {"status": "ignored"}

    if payment is None:
        return {"status": "ignored"}

    try:
        await process_payment(db, payment, expected_tenant_id=tenant_id)
        await db.commit()
    except Exception as exc:
        logger.exception("Webhook: error procesando payment=%s", payment.get("id"))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error procesando el pago",
        ) from exc
    return {"status": "ok"}
