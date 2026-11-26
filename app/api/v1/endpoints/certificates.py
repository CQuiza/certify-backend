"""Certificados emitidos."""

import asyncio
import hashlib
import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import Response
from minio.error import S3Error
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies import get_current_user
from app.core.cache import get_json, set_json
from app.core.database import get_db, get_db_public
from app.core.rate_limit import rate_limit
from app.core.settings import get_settings
from app.core.valkey import build_key
from app.models.enums import CertificateStatus, UserRole
from app.models.user import User
from app.repositories.certificate_repository import certificate_repository
from app.repositories.course_repository import course_repository
from app.repositories.pending_certificate_repository import pending_certificate_repository
from app.repositories.user_repository import user_repository
from app.schemas.certificate import (
    CertificateBatchIssueRequest,
    CertificateBatchIssueResponse,
    CertificateIssueRequest,
    CertificateListResponse,
    CertificateRead,
    CertificateRenewRequest,
    CertificateUpdate,
    PublicCertificateItem,
    PublicCertificateSearchResult,
)
from app.schemas.pending_certificate import PendingCertificateCreate, PendingCertificateRead
from app.services import turnstile_service
from app.services.access import is_super_or_admin
from app.services.certificate_lifecycle import certificate_lifecycle
from app.utils.minio_client import get_minio_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/certificates", tags=["certificates"])


async def _enrich_student_certificates(db, rows) -> list:
    """Agrega datos de renovación (curso, precio, si es renovable) a los certificados."""
    course_ids = {c.course_id for c in rows if c.course_id}
    courses: dict[int, object] = {}
    if course_ids:
        for course in await course_repository.list_by_ids(db, list(course_ids)):
            courses[course.id] = course
    renewing = await pending_certificate_repository.renewal_in_progress_certificate_ids(
        db, [c.id for c in rows]
    )
    items = []
    for c in rows:
        item = CertificateRead.model_validate(c)
        course = courses.get(c.course_id) if c.course_id else None
        if course is not None:
            item.renewal_course_title = course.title
            item.renewal_price = (
                course.renewal_price if course.renewal_price is not None else course.price
            )
            item.can_renew = c.status == "expired" and c.id not in renewing
        items.append(item)
    return items


@router.get("", response_model=CertificateListResponse)
async def list_certificates(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
    user_id: Annotated[int | None, Query()] = None,
    skip: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    search: Annotated[str | None, Query()] = None,
) -> CertificateListResponse:
    if current.role == UserRole.student.value:
        total = await certificate_repository.count_by_user(db, current.id, search=search)
        rows = await certificate_repository.list_by_user(db, current.id, skip=skip, limit=limit, search=search)
        items = await _enrich_student_certificates(db, rows)
        return CertificateListResponse(items=items, total=total)
    uid = user_id
    if uid is None:
        if not is_super_or_admin(current):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Indique user_id o sea admin",
            )
        total = await certificate_repository.count(db, search=search, join_user=True)
        rows = await certificate_repository.list(db, skip=skip, limit=limit, search=search)
        return CertificateListResponse(items=list(rows), total=total)
    if uid != current.id and not is_super_or_admin(current):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permiso")
    total = await certificate_repository.count_by_user(db, uid, search=search)
    rows = await certificate_repository.list_by_user(db, uid, skip=skip, limit=limit, search=search)
    return CertificateListResponse(items=list(rows), total=total)


@router.get(
    "/view/{certificate_uuid}",
    dependencies=[Depends(rate_limit("certificates.pdf", 30, 60, per_user=False))],
)
async def view_certificate_pdf_public(request: Request, certificate_uuid: UUID) -> Response:
    """Sirve el PDF desde MinIO para visualización en el front (público, solo UUID)."""
    logger.info("Solicitando PDF público — uuid=%s", certificate_uuid)
    settings = get_settings()
    if not (settings.minio_access_key and settings.minio_secret_key):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Almacenamiento de certificados no configurado.",
        )
    prefix = settings.minio_path_pdf.strip().strip("/")
    key = f"{prefix}/{certificate_uuid}.pdf" if prefix else f"{certificate_uuid}.pdf"

    def load() -> bytes:
        return get_minio_client(settings).download_bytes(key)

    try:
        data = await asyncio.to_thread(load)
    except S3Error as e:
        code = str(getattr(e, "code", "") or "").lower()
        if code in ("nosuchkey", "notfound"):
            logger.warning("PDF no encontrado — uuid=%s", certificate_uuid)
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Certificado no encontrado",
            )
        logger.error("S3Error al servir PDF — uuid=%s: %s", certificate_uuid, e)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(e),
        )
    except Exception as e:
        logger.error("Error al servir PDF — uuid=%s: %s", certificate_uuid, e)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(e),
        )
    logger.info("PDF servido — uuid=%s, size=%s", certificate_uuid, len(data))
    return Response(
        content=data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{certificate_uuid}.pdf"',
        },
    )


@router.get(
    "/view/{certificate_uuid}/qr",
    dependencies=[Depends(rate_limit("certificates.qr", 30, 60, per_user=False))],
)
async def view_certificate_qr_public(request: Request, certificate_uuid: UUID) -> Response:
    """Sirve el PNG del QR desde MinIO (público)."""
    logger.info("Solicitando QR público — uuid=%s", certificate_uuid)
    settings = get_settings()
    if not (settings.minio_access_key and settings.minio_secret_key):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Almacenamiento de certificados no configurado.",
        )
    prefix = settings.minio_path_qr.strip().strip("/")
    key = f"{prefix}/{certificate_uuid}.png" if prefix else f"{certificate_uuid}.png"

    def load() -> bytes:
        return get_minio_client(settings).download_bytes(key)

    try:
        data = await asyncio.to_thread(load)
    except S3Error as e:
        code = str(getattr(e, "code", "") or "").lower()
        if code in ("nosuchkey", "notfound"):
            logger.warning("QR no encontrado — uuid=%s", certificate_uuid)
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Código QR no encontrado",
            )
        logger.error("S3Error al servir QR — uuid=%s: %s", certificate_uuid, e)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(e),
        )
    except Exception as e:
        logger.error("Error al servir QR — uuid=%s: %s", certificate_uuid, e)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(e),
        )
    logger.info("QR servido — uuid=%s", certificate_uuid)
    return Response(
        content=data,
        media_type="image/png",
        headers={
            "Cache-Control": "public, max-age=86400",
        },
    )


@router.get("/pending", response_model=list[PendingCertificateRead])
async def list_pending_certificates(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
    user_id: Annotated[int | None, Query()] = None,
) -> object:
    """Lista solicitudes en proceso. Admin: todas (o filtradas por user_id).
    Estudiante: solo las propias."""
    if current.role == UserRole.student.value:
        return list(await pending_certificate_repository.list_by_user(db, current.id))
    if not is_super_or_admin(current):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permiso")
    if user_id is not None:
        return list(await pending_certificate_repository.list_by_user(db, user_id))
    return list(await pending_certificate_repository.list_by_user(db))


@router.post("/pending", response_model=PendingCertificateRead, status_code=status.HTTP_201_CREATED)
async def create_pending_certificate(
    body: PendingCertificateCreate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> object:
    """Registra un certificado en proceso para (estudiante, curso). Se emitirá
    automáticamente cuando el estudiante complete el curso al 100%."""
    if not is_super_or_admin(current):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Solo administradores")

    student = await user_repository.get_by_id(db, body.user_id)
    if not student or student.role != UserRole.student.value:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El usuario destino debe ser estudiante")

    from app.models.course import Course, CourseEnrollment
    from sqlalchemy import select
    from app.repositories.enrollment_repository import course_enrollment_repository

    r = await db.execute(select(Course).where(Course.id == body.course_id))
    course = r.scalar_one_or_none()
    if not course:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Curso no encontrado")

    if not course.certificate_type_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El curso no tiene tipo de certificado asociado",
        )

    # En modo "en proceso" el certificado aún no existe: la solicitud concede
    # acceso al curso. Si el estudiante no está inscrito, se le asigna
    # automáticamente para que pueda completarlo y se emita el certificado.
    enrolled = await course_enrollment_repository.get_by_user_course(
        db, body.user_id, body.course_id
    )
    if enrolled is None:
        await course_enrollment_repository.create(
            db, user_id=body.user_id, course_id=body.course_id
        )

    existing = await pending_certificate_repository.get_by_user_and_course(db, body.user_id, body.course_id)
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Ya existe un certificado en proceso para este estudiante y curso")

    pc = await pending_certificate_repository.create(
        db,
        user_id=body.user_id,
        course_id=body.course_id,
        certificate_type_id=course.certificate_type_id,
        created_by=current.id,
        issued_at_override=body.issued_at,
        validity_extension=body.validity_extension,
        hours=body.hours,
    )
    await db.commit()
    return pc


@router.delete("/pending/{pending_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_pending_certificate(
    pending_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> None:
    """Cancela una solicitud de certificado en proceso."""
    if not is_super_or_admin(current):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Solo administradores")
    pc = await pending_certificate_repository.get_by_id(db, pending_id)
    if not pc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Solicitud no encontrada")
    if pc.status == "issued":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="La solicitud ya fue emitida")
    await db.delete(pc)
    await db.commit()


@router.post("/pending/{pending_id}/force-issue", response_model=CertificateRead)
async def force_issue_pending_certificate(
    pending_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
    background_tasks: BackgroundTasks,
) -> object:
    """Emitir manualmente una solicitud en proceso sin esperar el 100%."""
    if not is_super_or_admin(current):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Solo administradores")
    pc = await pending_certificate_repository.get_by_id(db, pending_id)
    if not pc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Solicitud no encontrada")
    if pc.status == "issued":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="La solicitud ya fue emitida")
    if pc.certificate_type_id is None and not pc.renewal_of_certificate_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El curso no tiene tipo de certificado asociado")
    try:
        cert = await certificate_lifecycle.materialize_pending(
            db, admin=current, pc=pc, background_tasks=background_tasks
        )
        await db.commit()
        return cert
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))


@router.get("/{certificate_id}", response_model=CertificateRead)
async def get_certificate(
    certificate_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> object:
    cert = await certificate_repository.get_by_id(db, certificate_id)
    if not cert:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Certificado no encontrado"
        )
    if current.role == UserRole.student.value:
        if cert.user_id != current.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Sin permiso"
            )
        return cert
    if not is_super_or_admin(current) and cert.user_id != current.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permiso")
    return cert


@router.post("", response_model=CertificateRead, status_code=status.HTTP_201_CREATED)
async def create_certificate(
    body: CertificateIssueRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
    background_tasks: BackgroundTasks,
) -> object:
    try:
        return await certificate_lifecycle.issue_certificate(
            db,
            admin=current,
            user_id=body.user_id,
            certificate_type_id=body.certificate_type_id,
            issued_at=body.issued_at,
            validity_extension=body.validity_extension,
            hours=body.hours,
            background_tasks=background_tasks,
        )
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))


@router.post("/batch", response_model=CertificateBatchIssueResponse, status_code=status.HTTP_201_CREATED)
async def batch_issue_certificates(
    body: CertificateBatchIssueRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
    background_tasks: BackgroundTasks,
) -> dict:
    if not is_super_or_admin(current):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Solo administradores")
    issued: list[CertificateRead] = []
    errors: list[dict] = []
    for ct_id in body.certificate_type_ids:
        try:
            cert = await certificate_lifecycle.issue_certificate(
                db,
                admin=current,
                user_id=body.user_id,
                certificate_type_id=ct_id,
                issued_at=body.issued_at,
                validity_extension=body.validity_extension,
                hours=body.hours,
                background_tasks=background_tasks,
            )
            issued.append(CertificateRead.model_validate(cert))
        except (PermissionError, ValueError, RuntimeError) as e:
            errors.append({"certificate_type_id": ct_id, "error": str(e)})
    await db.commit()
    return CertificateBatchIssueResponse(issued=issued, errors=errors).model_dump()


@router.post("/{certificate_id}/renew", response_model=PendingCertificateRead)
async def renew_certificate(
    certificate_id: int,
    body: CertificateRenewRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
    background_tasks: BackgroundTasks,
) -> object:
    """Inicia la renovación (admin): reasigna el curso, reinicia progreso y deja
    una solicitud en proceso marcada como renovación (se renueva al 100% o se
    puede forzar anticipadamente)."""
    if not is_super_or_admin(current):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Solo administradores")
    cert = await certificate_repository.get_by_id(db, certificate_id)
    if not cert:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Certificado no encontrado"
        )
    try:
        pc = await certificate_lifecycle.start_renewal(
            db,
            admin=current,
            cert=cert,
            issued_at=body.issued_at,
            validity_extension=body.validity_extension,
            hours=body.hours,
            background_tasks=background_tasks,
        )
        await db.commit()
        return pc
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))


@router.patch("/{certificate_id}", response_model=CertificateRead)
async def update_certificate(
    certificate_id: int,
    body: CertificateUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> object:
    if not is_super_or_admin(current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Solo administradores"
        )
    cert = await certificate_repository.get_by_id(db, certificate_id)
    if not cert:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Certificado no encontrado"
        )
    payload = body.model_dump(exclude_unset=True)
    new_status = payload.pop("status", None)

    try:
        if new_status == CertificateStatus.revoked:
            return await certificate_lifecycle.revoke_certificate(
                db, admin=current, cert=cert
            )
        elif new_status == CertificateStatus.active:
            return await certificate_lifecycle.activate_certificate(
                db, admin=current, cert=cert
            )
        elif payload:
            return await certificate_lifecycle.update_certificate_fields(
                db, admin=current, cert=cert, fields=payload
            )
        return cert
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))


@router.delete("/{certificate_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_certificate(
    certificate_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> None:
    if not is_super_or_admin(current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Solo administradores"
        )
    cert = await certificate_repository.get_by_id(db, certificate_id)
    if not cert:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Certificado no encontrado"
        )
    try:
        await certificate_lifecycle.delete_certificate(db, admin=current, cert=cert)
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))


@router.get(
    "/search-by-identity/{identity_number}",
    response_model=list[PublicCertificateSearchResult],
    dependencies=[
        Depends(rate_limit("certificates.search", 5, 60, per_user=False))
    ],
)
async def search_certificates_by_identity(
    request: Request,
    identity_number: str,
    db: Annotated[AsyncSession, Depends(get_db_public)],
    turnstile_token: Annotated[str | None, Header(alias="X-Turnstile-Token")] = None,
) -> list[PublicCertificateSearchResult]:
    """Público: verificación mínima por número de identidad.

    Devuelve solo los datos necesarios para verificar legitimidad: nombre,
    identidad, curso, estado y vigencia. No expone IDs internos, precios ni
    metadata de renovación.
    """
    if not await turnstile_service.verify_token(turnstile_token, "search"):
        logger.warning("Búsqueda rechazada: verificación CAPTCHA fallida")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No se encontraron certificados para esta identidad",
        )

    settings = get_settings()
    identity_hash = hashlib.sha256(identity_number.strip().encode()).hexdigest()[:32]
    cache_key = build_key("cert", "pub", identity_hash)
    cached = await get_json(cache_key)
    if isinstance(cached, dict):
        if cached.get("found"):
            return cached.get("items") or []
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No se encontraron certificados para esta identidad",
        )

    user = await user_repository.get_by_identity_number(db, identity_number)
    if not user:
        await set_json(cache_key, {"found": False}, settings.cache_ttl_negative)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No se encontraron certificados para esta identidad",
        )

    from sqlalchemy import select

    from app.models.certificate import Certificate
    from app.models.certificate_type import CertificateType
    from app.models.course import Course

    stmt = (
        select(Certificate, Course.title, CertificateType.name)
        .outerjoin(Course, Certificate.course_id == Course.id)
        .outerjoin(CertificateType, Certificate.certificate_type_id == CertificateType.id)
        .where(
            Certificate.user_id == user.id,
            Certificate.status.in_(
                [CertificateStatus.active.value, CertificateStatus.expired.value]
            ),
        )
        .order_by(Certificate.issued_at.desc())
    )
    rows = (await db.execute(stmt)).all()
    certificates = [
        PublicCertificateItem(
            course_title=course_title or certificate_type_name,
            status=certificate.status,
            issued_at=certificate.issued_at,
            expires_at=certificate.expires_at,
            pdf_url=certificate.pdf_url,
        )
        for certificate, course_title, certificate_type_name in rows
    ]
    if not certificates:
        await set_json(cache_key, {"found": False}, settings.cache_ttl_negative)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No se encontraron certificados para esta identidad",
        )
    result = [
        PublicCertificateSearchResult(
            user_name=user.name,
            identity_number=user.identity_number,
            certificates=certificates,
        )
    ]
    await set_json(
        cache_key,
        {
            "found": True,
            "items": [item.model_dump(mode="json") for item in result],
        },
        settings.cache_ttl_public,
    )
    return result
