"""Configuración de plataforma (solo superuser para escritura).

Marca/organización, SMTP y plantillas de correo, más la plantilla de
certificado (patrón existente). La lectura de marca (branding) está reservada
a usuarios autenticados; las páginas de tenant (login, registro, catálogo y
búsqueda) usan el logo del tenant, y Home/FAQ conservan la marca por defecto
de la plataforma.
"""

import logging
from datetime import datetime
from io import BytesIO
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import RedirectResponse, Response
from minio.error import S3Error
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies import get_current_user
from app.core.database import get_db, get_db_public, get_db_unscoped
from app.core.http_headers import content_disposition
from app.core.rate_limit import rate_limit
from app.core.settings import get_settings
from app.core.tenant import current_tenant_id
from app.models.enums import EmailTemplateKind
from app.models.user import User
from app.repositories.platform_settings_repository import platform_settings_repository
from app.repositories.tenant_repository import tenant_repository
from app.schemas.platform_settings import (
    BrandingRead,
    EmailSettingsRead,
    EmailSettingsUpdate,
    EmailTemplateRead,
    EmailTemplateUpdate,
    EmailTemplatesListRead,
    OrganizationUpdate,
    PaymentsSettingsRead,
    PaymentsSettingsUpdate,
    PublicBrandingRead,
    TestEmailRequest,
)
from app.services import mercadopago_oauth_service, security_audit_service
from app.services import config_access_service
from app.services.email_template_service import get_placeholders
from app.services.platform_settings_service import platform_settings_service
from app.services.tenant_service import public_origin
from app.services.certificate_pdf import _resolve_under_app, resolve_certificate_template
from app.utils.email import send_test_email
from app.utils.minio_client import get_minio_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/configuration", tags=["configuration"])

_TEMPLATE_OBJECT_NAME = "certificate_template.pdf"
_MAX_TEMPLATE_SIZE = 10 * 1024 * 1024  # 10 MB
_MAX_LOGO_SIZE = 2 * 1024 * 1024  # 2 MB


def _require_superuser(current: User) -> None:
    if current.role != "superuser":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo superusuarios pueden acceder a la configuración",
        )


def _require_template_kind(kind: str) -> str:
    if kind not in {k.value for k in EmailTemplateKind}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tipo de plantilla inválido",
        )
    return kind


def _template_object_name(settings) -> str:
    prefix = settings.minio_path_certificate_template.strip().strip("/")
    return f"{prefix}/{_TEMPLATE_OBJECT_NAME}" if prefix else _TEMPLATE_OBJECT_NAME


# ── Marca / organización (lectura autenticada, escritura superuser) ─────────


@router.get("/branding", response_model=BrandingRead)
async def get_branding(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Marca visible para usuarios autenticados (dashboard, sidebar)."""
    return await platform_settings_service.get_branding(db)


@router.get("/public", response_model=PublicBrandingRead)
async def get_public_branding(
    db: Annotated[AsyncSession, Depends(get_db_public)],
) -> dict:
    """Datos públicos de la organización (nombre y contactos) para páginas públicas."""
    return await platform_settings_service.get_public_branding(db)


@router.get("/public/logo")
async def get_public_logo(
    db: Annotated[AsyncSession, Depends(get_db_public)],
) -> Response:
    """Sirve el logo del tenant (público) para páginas de tenant (login, register, catálogo, búsqueda)."""
    settings = get_settings()
    if not (settings.minio_access_key and settings.minio_secret_key):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sin logo")
    data = await platform_settings_service.get_logo_bytes()
    if not data:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sin logo")
    return Response(
        content=data,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.get("/branding/logo")
async def get_branding_logo(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> Response:
    """Sirve el logo personalizado (solo autenticado). 404 si no hay custom."""
    settings = get_settings()
    if not (settings.minio_access_key and settings.minio_secret_key):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sin logo")

    data = await platform_settings_service.get_logo_bytes()
    if not data:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sin logo")
    return Response(
        content=data,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.put("/organization", response_model=BrandingRead)
async def update_organization(
    body: OrganizationUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Actualiza nombre de organización y mensaje del dashboard."""
    await config_access_service.ensure_section_edit(db, current, "organization")
    return await platform_settings_service.save_organization(
        db,
        organization_name=body.organization_name,
        dashboard_message=body.dashboard_message,
        contact_phone=body.contact_phone,
        contact_email=str(body.contact_email) if body.contact_email else None,
        logo_surface=body.logo_surface,
        updated_by=current.id,
    )


# ── Correo saliente / SMTP ──────────────────────────────────────────────────


@router.get("/email", response_model=EmailSettingsRead)
async def get_email_settings(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Devuelve la configuración SMTP (la contraseña nunca se expone)."""
    _require_superuser(current)
    return await platform_settings_service.get_email_settings(db)


@router.put("/email", response_model=EmailSettingsRead)
async def update_email_settings(
    body: EmailSettingsUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Guarda la configuración SMTP (contraseña cifrada en BD)."""
    _require_superuser(current)
    return await platform_settings_service.save_email_settings(
        db,
        smtp_enabled=body.smtp_enabled,
        smtp_host=body.smtp_host,
        smtp_port=body.smtp_port,
        smtp_user=body.smtp_user,
        smtp_password=body.smtp_password,
        clear_smtp_password=body.clear_smtp_password,
        smtp_tls=body.smtp_tls,
        email_from=body.email_from,
        email_from_name=body.email_from_name,
        updated_by=current.id,
    )


@router.get("/permissions")
async def get_config_permissions(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Qué secciones puede editar el usuario actual y hasta cuándo."""
    if current.role not in ("superuser", "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Sin permiso",
        )
    if current.role == "superuser":
        return {
            "role": "superuser",
            "sections": {
                section: {"editable": True, "expires_at": None}
                for section in config_access_service.SECTIONS
            },
        }

    tenant_id = current_tenant_id()
    sections: dict = {}
    for section in config_access_service.SECTIONS:
        grant = (
            await config_access_service.active_grant(db, tenant_id, section)
            if tenant_id is not None
            else None
        )
        sections[section] = {
            "editable": grant is not None,
            "expires_at": grant.expires_at if grant else None,
        }
    return {"role": "admin", "sections": sections}


@router.get("/payments", response_model=PaymentsSettingsRead)
async def get_payments_settings(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Configuración de ventas (Mercado Pago marketplace) del tenant."""
    if current.role not in ("superuser", "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Sin permiso",
        )
    return await platform_settings_service.get_payments_settings(db)


@router.put("/payments", response_model=PaymentsSettingsRead)
async def update_payments_settings(
    body: PaymentsSettingsUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Activa la venta del tenant."""
    await config_access_service.ensure_section_edit(db, current, "payments")
    return await platform_settings_service.save_payments_settings(
        db,
        mercadopago_enabled=body.mercadopago_enabled,
        mercadopago_marketplace_user_id=body.mercadopago_marketplace_user_id,
        updated_by=current.id,
    )


@router.get("/payments/oauth/start")
async def start_payments_oauth(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Devuelve la URL de autorización de Mercado Pago para la organización actual."""
    await config_access_service.ensure_section_edit(db, current, "payments")
    tenant_id = current_tenant_id()
    if tenant_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No hay una organización en contexto",
        )
    tenant = await tenant_repository.get_by_id(db, tenant_id)
    if tenant is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Tenant no encontrado"
        )
    try:
        grant_id = None
        if current.role != "superuser":
            grant = await config_access_service.active_grant(
                db, tenant_id, "payments"
            )
            grant_id = grant.id if grant else None
        url = mercadopago_oauth_service.authorization_url(
            tenant_id=tenant_id, user_id=current.id, grant_id=grant_id
        )
    except mercadopago_oauth_service.MercadoPagoOAuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    return {"authorization_url": url}


@router.get("/payments/oauth/callback", include_in_schema=False)
async def payments_oauth_callback(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db_unscoped)],
    code: Annotated[str | None, Query()] = None,
    state: Annotated[str | None, Query()] = None,
    error: Annotated[str | None, Query()] = None,
) -> RedirectResponse:
    """Callback de OAuth: intercambia el código y guarda el token del vendedor.

    No exige sesión: el ``state`` firmado (10 min) identifica al tenant. El
    navegador vuelve a la configuración de la organización con el resultado.
    """
    settings = get_settings()
    fallback = settings.base_url.rstrip("/")
    try:
        payload = mercadopago_oauth_service.parse_state(state)
        tenant_id = int(payload["tenant_id"])
    except (mercadopago_oauth_service.MercadoPagoOAuthError, KeyError, TypeError, ValueError):
        logger.warning("OAuth callback con estado inválido")
        return RedirectResponse(
            f"{fallback}/configuration?mp=error", status_code=status.HTTP_302_FOUND
        )

    tenant = await tenant_repository.get_by_id(db, tenant_id)
    origin = (public_origin(tenant) if tenant else fallback).rstrip("/")

    if error or not code:
        logger.info(
            "Mercado Pago OAuth cancelado — tenant=%s error=%s", tenant_id, error
        )
        return RedirectResponse(
            f"{origin}/configuration?mp=cancelled", status_code=status.HTTP_302_FOUND
        )

    code_verifier = mercadopago_oauth_service.code_verifier_from_state(payload)
    if not code_verifier:
        logger.warning(
            "OAuth callback sin code_verifier PKCE — tenant=%s", tenant_id
        )
        return RedirectResponse(
            f"{origin}/configuration?mp=error", status_code=status.HTTP_302_FOUND
        )

    grant_id = payload.get("gid")
    if grant_id is not None:
        grant = await config_access_service.get_grant(db, tenant_id, int(grant_id))
        if grant is None or not config_access_service.is_active(grant):
            logger.warning(
                "OAuth callback con permiso vencido — tenant=%s grant=%s",
                tenant_id,
                grant_id,
            )
            return RedirectResponse(
                f"{origin}/configuration?mp=error", status_code=status.HTTP_302_FOUND
            )

    try:
        body = await mercadopago_oauth_service.exchange_code(code, code_verifier)
    except mercadopago_oauth_service.MercadoPagoOAuthError:
        logger.exception("OAuth callback: falló el intercambio de código — tenant=%s", tenant_id)
        return RedirectResponse(
            f"{origin}/configuration?mp=error", status_code=status.HTTP_302_FOUND
        )

    row = await platform_settings_repository.get_or_create(db, tenant_id)
    await mercadopago_oauth_service.store_tokens(db, row, body)
    await security_audit_service.record(
        db,
        actor=None,
        action="tenant_payment_oauth_connected",
        target_tenant_id=tenant_id,
        target_type="tenant",
        target_id=tenant_id,
        after={
            "seller_user_id": row.mercadopago_seller_user_id,
            "live_mode": row.mercadopago_oauth_live_mode,
            "by_user_id": payload.get("sub"),
        },
        request=request,
    )
    await db.commit()
    await platform_settings_service.invalidate_cache(tenant_id, db=db)
    logger.info(
        "OAuth Mercado Pago completado — tenant=%s seller=%s",
        tenant_id,
        row.mercadopago_seller_user_id,
    )
    return RedirectResponse(
        f"{origin}/configuration?mp=connected", status_code=status.HTTP_302_FOUND
    )


@router.delete("/payments/oauth", response_model=PaymentsSettingsRead)
async def disconnect_payments_oauth(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Desconecta la cuenta de Mercado Pago de la organización actual."""
    await config_access_service.ensure_section_edit(db, current, "payments")
    row = await platform_settings_service.get_or_create(db)
    previous_seller = row.mercadopago_seller_user_id
    await mercadopago_oauth_service.disconnect(db, row)
    await security_audit_service.record(
        db,
        actor=current,
        action="tenant_payment_oauth_disconnected",
        target_tenant_id=row.tenant_id,
        target_type="tenant",
        target_id=row.tenant_id,
        before={"seller_user_id": previous_seller},
        request=request,
    )
    await db.commit()
    await platform_settings_service.invalidate_cache(row.tenant_id, db=db)
    return await platform_settings_service.get_payments_settings(db)


@router.post(
    "/email/test",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(rate_limit("configuration.email_test", 5, 60))],
)
async def send_test_email_endpoint(
    request: Request,
    body: TestEmailRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Envía un correo de prueba con la configuración SMTP efectiva."""
    _require_superuser(current)
    try:
        await send_test_email(str(body.email_to))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"No se pudo enviar el correo de prueba: {e}",
        ) from e
    return {"detail": "Correo de prueba enviado"}


async def _normalize_logo(file: UploadFile) -> bytes:
    """Lee, valida y normaliza un logo subido a PNG (RGBA, ≤512px)."""
    data = await file.read()
    if not data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Archivo vacío")
    if len(data) > _MAX_LOGO_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_TOO_LARGE,
            detail="El logo supera 2 MB",
        )
    try:
        img = Image.open(BytesIO(data))
        img.verify()
        img = Image.open(BytesIO(data))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El archivo no es una imagen válida",
        ) from exc

    img = img.convert("RGBA")
    img.thumbnail((512, 512))
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@router.post("/email/logo", status_code=status.HTTP_200_OK)
async def upload_branding_logo(
    file: UploadFile,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Sube el logo de la organización (PNG/JPG/WebP). Se normaliza a PNG."""
    await config_access_service.ensure_section_edit(db, current, "organization")
    png = await _normalize_logo(file)
    try:
        await platform_settings_service.save_logo(db, png, updated_by=current.id)
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e)) from e
    logger.info("Logo de marca actualizado por %s", current.email)
    return {"detail": "Logo actualizado correctamente"}


@router.delete("/email/logo", status_code=status.HTTP_200_OK)
async def restore_branding_logo(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Elimina el logo personalizado; se vuelve a la marca por defecto."""
    await config_access_service.ensure_section_edit(db, current, "organization")
    await platform_settings_service.remove_logo(db, updated_by=current.id)
    return {"detail": "Se restauró la marca por defecto"}


@router.get("/branding/logo/dark")
async def get_dark_branding_logo(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> Response:
    """Sirve el logo para superficies oscuras (sidebar navy). 404 si no existe."""
    settings = get_settings()
    if not (settings.minio_access_key and settings.minio_secret_key):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sin logo")
    data = await platform_settings_service.get_logo_bytes(variant="dark")
    if not data:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sin logo")
    return Response(
        content=data,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.post("/email/logo/dark", status_code=status.HTTP_200_OK)
async def upload_dark_branding_logo(
    file: UploadFile,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Sube el logo para fondos oscuros (PNG/JPG/WebP). Se normaliza a PNG."""
    await config_access_service.ensure_section_edit(db, current, "organization")
    png = await _normalize_logo(file)
    try:
        await platform_settings_service.save_dark_logo(db, png, updated_by=current.id)
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e)) from e
    logger.info("Logo oscuro de marca actualizado por %s", current.email)
    return {"detail": "Logo para fondos oscuros actualizado"}


@router.delete("/email/logo/dark", status_code=status.HTTP_200_OK)
async def restore_dark_branding_logo(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Elimina el logo para fondos oscuros."""
    await config_access_service.ensure_section_edit(db, current, "organization")
    await platform_settings_service.remove_dark_logo(db, updated_by=current.id)
    return {"detail": "Logo para fondos oscuros eliminado"}


# ── Plantillas de correo ────────────────────────────────────────────────────


@router.get("/email/templates", response_model=EmailTemplatesListRead)
async def list_email_templates(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Lista plantillas efectivas y placeholders disponibles."""
    _require_superuser(current)
    items = await platform_settings_service.list_email_templates(db)
    return {
        "items": items,
        "placeholders": get_placeholders(),
    }


@router.get("/email/templates/{kind}", response_model=EmailTemplateRead)
async def get_email_template(
    kind: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    _require_superuser(current)
    _require_template_kind(kind)
    return await platform_settings_service.get_email_template(db, kind)


@router.put("/email/templates/{kind}", response_model=EmailTemplateRead)
async def update_email_template(
    kind: str,
    body: EmailTemplateUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Guarda asunto/cuerpo de una plantilla de correo."""
    _require_superuser(current)
    _require_template_kind(kind)
    return await platform_settings_service.save_email_template(
        db,
        kind=kind,
        subject=body.subject,
        body_html=body.body_html,
        is_enabled=body.is_enabled,
        updated_by=current.id,
    )


@router.delete("/email/templates/{kind}", response_model=EmailTemplateRead)
async def restore_email_template(
    kind: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Restaura una plantilla a su default."""
    _require_superuser(current)
    _require_template_kind(kind)
    return await platform_settings_service.restore_email_template(
        db, kind, updated_by=current.id
    )


# ── Plantilla de certificado (patrón existente) ─────────────────────────────


@router.get("/certificate-template")
async def get_certificate_template_info(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Devuelve si hay una plantilla custom y sus metadatos."""
    _require_superuser(current)
    settings = get_settings()

    if settings.minio_access_key and settings.minio_secret_key:
        try:
            client = get_minio_client(settings)
            stat = client.client.stat_object(
                client.bucket, _template_object_name(settings)
            )
            return {
                "is_custom": True,
                "filename": _TEMPLATE_OBJECT_NAME,
                "size_bytes": stat.size,
                "updated_at": (
                    stat.last_modified.isoformat()
                    if isinstance(stat.last_modified, datetime)
                    else None
                ),
            }
        except S3Error as e:
            if e.code not in ("NoSuchKey", "NotFound"):
                logger.warning("Error stat plantilla custom — %s", e)
        except Exception:
            logger.exception("Error consultando plantilla custom en MinIO")

    default = _resolve_under_app(settings.certificate_template_pdf)
    return {
        "is_custom": False,
        "filename": default.name,
        "size_bytes": default.stat().st_size if default.is_file() else None,
        "updated_at": None,
    }


@router.get("/certificate-template/preview")
async def preview_certificate_template(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> Response:
    """Sirve la plantilla del certificado EN USO (exacta, sin overlay)."""
    _require_superuser(current)
    settings = get_settings()

    template = resolve_certificate_template(settings)
    if isinstance(template, bytes):
        data = template
    else:
        if not template.is_file():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No existe la plantilla por defecto",
            )
        data = template.read_bytes()

    return Response(
        content=data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": content_disposition(_TEMPLATE_OBJECT_NAME, "inline"),
        },
    )


@router.post("/certificate-template")
async def upload_certificate_template(
    file: UploadFile,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Sube una nueva plantilla PDF de certificado (reemplaza la custom)."""
    _require_superuser(current)

    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Solo se permiten archivos PDF",
        )

    data = await file.read()
    if not data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El archivo está vacío",
        )
    if len(data) > _MAX_TEMPLATE_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_TOO_LARGE,
            detail=f"El archivo supera el límite de {_MAX_TEMPLATE_SIZE // (1024 * 1024)} MB",
        )
    if not data.lstrip().startswith(b"%PDF"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El archivo no es un PDF válido",
        )

    settings = get_settings()
    try:
        client = get_minio_client(settings)
        client.ensure_bucket()
        client.upload_bytes(
            _template_object_name(settings),
            data,
            content_type="application/pdf",
        )
    except Exception as e:
        logger.exception("Error subiendo plantilla de certificado")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Error al guardar la plantilla: {e}",
        )

    logger.info("Plantilla de certificado actualizada por %s", current.email)
    return {"detail": "Plantilla de certificado actualizada correctamente"}


@router.delete("/certificate-template")
async def restore_default_template(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Elimina la plantilla custom; se vuelve a usar la por defecto."""
    _require_superuser(current)
    settings = get_settings()

    if not (settings.minio_access_key and settings.minio_secret_key):
        return {"detail": "Ya se usa la plantilla por defecto"}

    try:
        client = get_minio_client(settings)
        client.remove_object(_template_object_name(settings))
    except Exception:
        logger.exception("Error eliminando plantilla custom de MinIO")

    logger.info("Plantilla de certificado restaurada a la default por %s", current.email)
    return {"detail": "Se restauró la plantilla por defecto"}