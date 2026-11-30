"""Servicio de configuración personalizable de la plataforma.

Todo queda resuelto por el tenant activo del contexto (``core.tenant``); con
fallback al tenant por defecto para operaciones no scoped (workers, seeds).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from io import BytesIO

from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import delete_prefix, get_or_set
from app.core.crypto import decrypt_secret, encrypt_secret, password_is_set
from app.core.settings import get_settings
from app.core.valkey import build_key
from app.models.platform_settings import (
    DEFAULT_DASHBOARD_MESSAGE,
    PlatformSettings,
)
from app.repositories.platform_settings_repository import platform_settings_repository
from app.services.email_template_service import build_logo_html
from app.services.email_template_service import EmailTemplateService

logger = logging.getLogger(__name__)

_OBJECT_NAME = "certify_logo.png"
_DARK_OBJECT_NAME = "certify_logo_dark.png"

_DEFAULT_SMTP_PORT = 587

_LOGO_SURFACES = {"auto", "none", "light"}


def _logo_is_dark(data: bytes) -> bool:
    """True si la "tinta" del logo es predominantemente oscura (poco visible sobre navy)."""
    try:
        img = Image.open(BytesIO(data)).convert("RGBA")
    except Exception:
        return False
    img.thumbnail((64, 64))
    raw = img.tobytes()
    total = 0.0
    count = 0
    for i in range(0, len(raw), 4):
        if raw[i + 3] < 16:  # alpha casi transparente
            continue
        total += 0.299 * raw[i] + 0.587 * raw[i + 1] + 0.114 * raw[i + 2]
        count += 1
    if count == 0:
        return False
    return (total / count) < 128


@dataclass(frozen=True)
class EmailConfig:
    """Configuración SMTP efectiva para enviar correos."""

    host: str
    port: int
    user: str = ""
    password: str = ""
    tls: bool = True
    from_email: str | None = None
    from_name: str | None = None


@dataclass
class EmailContext:
    """Todo lo necesario para renderizar y enviar un correo."""

    cfg: EmailConfig
    app_name: str
    organization_name: str | None
    templates: dict[str, object]
    logo_bytes: bytes | None = None
    logo_html: str = field(default="")


class PlatformSettingsService:
    async def _current_tenant_id(self, db: AsyncSession) -> int:
        from app.core.tenant import current_tenant_id, resolve_default_tenant_id

        tenant_id = current_tenant_id()
        if tenant_id is not None:
            return tenant_id
        return await resolve_default_tenant_id(db)

    def _cache_prefix(self, tenant_id: int) -> str:
        return build_key("cache", tenant_id, "cfg")

    async def invalidate_cache(self, tenant_id: int | None = None, db: AsyncSession | None = None) -> None:
        """Invalida branding/configuración cacheada del tenant."""
        if tenant_id is None:
            if db is None:
                return
            tenant_id = await self._current_tenant_id(db)
        await delete_prefix(self._cache_prefix(tenant_id))

    async def get_or_create(self, db: AsyncSession) -> PlatformSettings:
        tenant_id = await self._current_tenant_id(db)
        return await platform_settings_repository.get_or_create(db, tenant_id)

    # ── branding / organización ───────────────────────────────

    def _branding_payload(self, row: PlatformSettings) -> dict:
        settings = get_settings()
        app_name = settings.project_name
        organization = row.organization_name or app_name
        template = row.dashboard_message or DEFAULT_DASHBOARD_MESSAGE
        from app.services.email_template_service import render

        message = render(template, {"app_name": app_name, "organization": organization})
        minio_ready = bool(settings.minio_access_key and settings.minio_secret_key)
        return {
            "organization_name": row.organization_name,
            "dashboard_message": message,
            "has_custom_logo": bool(row.branding_logo_object_key and minio_ready),
            "has_dark_logo": bool(row.branding_logo_dark_object_key and minio_ready),
            "logo_surface": row.branding_logo_surface or "auto",
            "logo_is_dark": bool(row.branding_logo_is_dark),
            "contact_phone": row.contact_phone,
            "contact_email": row.contact_email,
        }

    async def get_branding(self, db: AsyncSession) -> dict:
        tenant_id = await self._current_tenant_id(db)

        async def load() -> dict:
            row = await self.get_or_create(db)
            return self._branding_payload(row)

        return await get_or_set(
            build_key("cache", tenant_id, "cfg", "branding"),
            get_settings().cache_ttl_settings,
            load,
        )

    async def get_public_branding(self, db: AsyncSession) -> dict:
        """Datos públicos de la organización (sin auth): nombre, contactos y si tiene logo."""
        tenant_id = await self._current_tenant_id(db)

        async def load() -> dict:
            row = await self.get_or_create(db)
            settings = get_settings()
            minio_ready = bool(settings.minio_access_key and settings.minio_secret_key)
            return {
                "organization_name": row.organization_name,
                "has_custom_logo": bool(row.branding_logo_object_key and minio_ready),
                "contact_phone": row.contact_phone,
                "contact_email": row.contact_email,
            }

        return await get_or_set(
            build_key("cache", tenant_id, "cfg", "public"),
            get_settings().cache_ttl_settings,
            load,
        )

    async def save_organization(
        self,
        db: AsyncSession,
        *,
        organization_name: str | None,
        dashboard_message: str | None,
        contact_phone: str | None = None,
        contact_email: str | None = None,
        logo_surface: str | None = None,
        updated_by: int | None = None,
    ) -> dict:
        row = await self.get_or_create(db)
        fields: dict[str, object] = {
            "organization_name": (organization_name or "").strip() or None,
            "dashboard_message": (dashboard_message or "").strip() or None,
            "contact_phone": (contact_phone or "").strip() or None,
            "contact_email": (contact_email or "").strip() or None,
            "updated_by": updated_by,
        }
        if logo_surface in _LOGO_SURFACES:
            fields["branding_logo_surface"] = logo_surface
        await platform_settings_repository.update(db, row, fields)
        await self.invalidate_cache(row.tenant_id)
        logger.info("Configuración de organización actualizada — by=%s", updated_by)
        return await self.get_branding(db)

    # ── correo / SMTP ─────────────────────────────────────────

    async def get_email_settings(self, db: AsyncSession) -> dict:
        row = await self.get_or_create(db)
        return {
            "smtp_enabled": bool(row.smtp_enabled),
            "smtp_host": row.smtp_host,
            "smtp_port": row.smtp_port,
            "smtp_user": row.smtp_user,
            "smtp_password_set": password_is_set(row.smtp_password_encrypted),
            "smtp_tls": bool(row.smtp_tls),
            "email_from": row.email_from,
            "email_from_name": row.email_from_name,
        }

    async def save_email_settings(
        self,
        db: AsyncSession,
        *,
        smtp_enabled: bool,
        smtp_host: str | None,
        smtp_port: int | None,
        smtp_user: str | None,
        smtp_password: str | None,
        clear_smtp_password: bool,
        smtp_tls: bool,
        email_from: str | None,
        email_from_name: str | None,
        updated_by: int | None = None,
    ) -> dict:
        row = await self.get_or_create(db)

        fields: dict[str, object] = {
            "smtp_enabled": bool(smtp_enabled),
            "smtp_host": (smtp_host or "").strip() or None,
            "smtp_port": smtp_port,
            "smtp_user": (smtp_user or "").strip() or None,
            "smtp_tls": bool(smtp_tls),
            "email_from": (email_from or "").strip() or None,
            "email_from_name": (email_from_name or "").strip() or None,
            "updated_by": updated_by,
        }

        if clear_smtp_password:
            fields["smtp_password_encrypted"] = None
        elif smtp_password:
            fields["smtp_password_encrypted"] = encrypt_secret(smtp_password)

        await platform_settings_repository.update(db, row, fields)
        await self.invalidate_cache(row.tenant_id)
        logger.info("Configuración SMTP actualizada — by=%s", updated_by)
        return await self.get_email_settings(db)

    async def resolve_email_config(self, db: AsyncSession) -> EmailConfig | None:
        row = await self.get_or_create(db)
        settings = get_settings()
        org_name = row.organization_name or settings.project_name

        if row.smtp_enabled and row.smtp_host:
            return EmailConfig(
                host=row.smtp_host,
                port=row.smtp_port or _DEFAULT_SMTP_PORT,
                user=row.smtp_user or "",
                password=decrypt_secret(row.smtp_password_encrypted) or "",
                tls=bool(row.smtp_tls),
                from_email=row.email_from or settings.email_from,
                from_name=row.email_from_name or org_name,
            )

        if settings.smtp_host:
            return EmailConfig(
                host=settings.smtp_host,
                port=settings.smtp_port or _DEFAULT_SMTP_PORT,
                user=settings.smtp_user or "",
                password=settings.smtp_password or "",
                tls=bool(settings.smtp_tls),
                from_email=settings.email_from,
                from_name=settings.project_name,
            )

        return None

    # ── ventas / Mercado Pago (marketplace split) ────────────

    async def get_payments_settings(self, db: AsyncSession) -> dict:
        from app.repositories.tenant_repository import tenant_repository
        from app.services import mercadopago_oauth_service

        row = await self.get_or_create(db)
        settings = get_settings()
        tenant = await tenant_repository.get_by_id(db, row.tenant_id)
        return {
            "mercadopago_enabled": bool(row.mercadopago_enabled),
            "mercadopago_marketplace_user_id": row.mercadopago_marketplace_user_id,
            "is_default_tenant": bool(
                tenant and tenant.slug == settings.default_tenant_slug
            ),
            "connected": bool(row.mercadopago_oauth_connected),
            "seller_user_id": row.mercadopago_seller_user_id,
            "seller_token_expires_at": row.mercadopago_seller_token_expires_at,
            "live_mode": row.mercadopago_oauth_live_mode,
            "oauth_configured": mercadopago_oauth_service.oauth_configured(),
            "commission_percent": settings.platform_commission_percent,
            "commission_fixed": settings.platform_commission_fixed,
            "currency": settings.payments_currency,
        }

    async def save_payments_settings(
        self,
        db: AsyncSession,
        *,
        mercadopago_enabled: bool,
        mercadopago_marketplace_user_id: str | None,
        updated_by: int | None = None,
    ) -> dict:
        row = await self.get_or_create(db)
        # El ID de vendedor lo gestiona OAuth; no se sobrescribe desde el formulario.
        await platform_settings_repository.update(
            db,
            row,
            {
                "mercadopago_enabled": bool(mercadopago_enabled),
                "updated_by": updated_by,
            },
        )
        logger.info("Configuración de pagos actualizada — by=%s", updated_by)
        await self.invalidate_cache(row.tenant_id)
        return await self.get_payments_settings(db)

    async def list_email_templates(self, db: AsyncSession) -> list[dict]:
        row = await self.get_or_create(db)
        effective = await EmailTemplateService().list_effective(db, row.id)
        return [
            {
                "kind": t.kind,
                "subject": t.subject,
                "body_html": t.body_html,
                "is_custom": t.is_custom,
            }
            for t in effective
        ]

    async def get_email_template(self, db: AsyncSession, kind: str) -> dict:
        row = await self.get_or_create(db)
        t = await EmailTemplateService().get_effective_template(db, row.id, kind)
        return {
            "kind": t.kind,
            "subject": t.subject,
            "body_html": t.body_html,
            "is_custom": t.is_custom,
        }

    async def save_email_template(
        self,
        db: AsyncSession,
        *,
        kind: str,
        subject: str,
        body_html: str,
        is_enabled: bool,
        updated_by: int | None = None,
    ) -> dict:
        from app.repositories.email_template_repository import email_template_repository
        from app.utils.email_templates import DEFAULT_TEMPLATES

        row = await self.get_or_create(db)
        await email_template_repository.upsert(
            db,
            platform_settings_id=row.id,
            kind=kind,
            subject=(subject or "").strip() or DEFAULT_TEMPLATES[kind]["subject"],
            body_html=body_html or DEFAULT_TEMPLATES[kind]["body_html"],
            is_enabled=is_enabled,
            updated_by=updated_by,
        )
        logger.info("Plantilla '%s' actualizada — by=%s", kind, updated_by)
        await self.invalidate_cache(row.tenant_id)
        return await self.get_email_template(db, kind)

    async def restore_email_template(
        self, db: AsyncSession, kind: str, *, updated_by: int | None = None
    ) -> dict:
        from app.repositories.email_template_repository import email_template_repository

        row = await self.get_or_create(db)
        await email_template_repository.delete_by_kind(db, row.id, kind)
        logger.info("Plantilla '%s' restaurada a default — by=%s", kind, updated_by)
        await self.invalidate_cache(row.tenant_id)
        return await self.get_email_template(db, kind)

    # ── contexto de envío (una sola sesión) ───────────────────

    async def get_email_context(self, db: AsyncSession) -> EmailContext | None:
        cfg = await self.resolve_email_config(db)
        if cfg is None:
            return None
        row = await self.get_or_create(db)
        settings = get_settings()
        effective = await EmailTemplateService().list_effective(db, row.id)
        templates = {t.kind: t for t in effective}
        logo_bytes = await self.get_logo_bytes(row)
        logo_html = build_logo_html(logo_bytes is not None, row.organization_name)
        return EmailContext(
            cfg=cfg,
            app_name=settings.project_name,
            organization_name=row.organization_name,
            templates=templates,
            logo_bytes=logo_bytes,
            logo_html=logo_html,
        )

    # ── logo (MinIO) ──────────────────────────────────────────

    def _logo_object_key(self, settings, variant: str = "normal") -> str:
        prefix = settings.minio_path_branding.strip().strip("/")
        name = _DARK_OBJECT_NAME if variant == "dark" else _OBJECT_NAME
        return f"{prefix}/{name}" if prefix else name

    async def get_logo_bytes(
        self, row: PlatformSettings | None = None, variant: str = "normal"
    ) -> bytes | None:
        from app.utils.minio_client import get_minio_client

        settings = get_settings()
        if not (settings.minio_access_key and settings.minio_secret_key):
            return None
        key_field = (
            "branding_logo_dark_object_key" if variant == "dark"
            else "branding_logo_object_key"
        )
        if row is not None and not getattr(row, key_field):
            return None
        key = self._logo_object_key(settings, variant)
        try:
            def _load() -> bytes:
                return get_minio_client(settings).download_bytes(key)

            return await asyncio.to_thread(_load)
        except Exception:
            logger.exception("No se pudo leer el logo de MinIO (%s)", key)
            return None

    async def save_logo(self, db: AsyncSession, data: bytes, *, updated_by: int | None = None) -> None:
        from app.utils.minio_client import get_minio_client

        settings = get_settings()
        if not (settings.minio_access_key and settings.minio_secret_key):
            raise ValueError("MinIO no configurado")

        key = self._logo_object_key(settings)

        def _go() -> None:
            client = get_minio_client(settings)
            client.ensure_bucket()
            client.upload_bytes(key, data, content_type="image/png")

        try:
            await asyncio.to_thread(_go)
        except Exception as exc:
            logger.exception("Error subiendo logo de marca")
            raise RuntimeError("No se pudo guardar el logo en MinIO") from exc

        row = await self.get_or_create(db)
        await platform_settings_repository.update(
            db,
            row,
            {
                "branding_logo_object_key": key,
                "branding_logo_is_dark": _logo_is_dark(data),
                "updated_by": updated_by,
            },
        )
        logger.info("Logo de marca actualizado — by=%s", updated_by)
        await self.invalidate_cache(row.tenant_id)

    async def save_dark_logo(
        self, db: AsyncSession, data: bytes, *, updated_by: int | None = None
    ) -> None:
        """Sube el logo para superficies oscuras (sidebar navy)."""
        from app.utils.minio_client import get_minio_client

        settings = get_settings()
        if not (settings.minio_access_key and settings.minio_secret_key):
            raise ValueError("MinIO no configurado")

        key = self._logo_object_key(settings, "dark")

        def _go() -> None:
            client = get_minio_client(settings)
            client.ensure_bucket()
            client.upload_bytes(key, data, content_type="image/png")

        try:
            await asyncio.to_thread(_go)
        except Exception as exc:
            logger.exception("Error subiendo logo oscuro")
            raise RuntimeError("No se pudo guardar el logo en MinIO") from exc

        row = await self.get_or_create(db)
        await platform_settings_repository.update(
            db, row, {"branding_logo_dark_object_key": key, "updated_by": updated_by}
        )
        logger.info("Logo oscuro de marca actualizado — by=%s", updated_by)
        await self.invalidate_cache(row.tenant_id)

    async def remove_logo(self, db: AsyncSession, *, updated_by: int | None = None) -> None:
        from app.utils.minio_client import get_minio_client

        settings = get_settings()
        row = await self.get_or_create(db)
        if settings.minio_access_key and settings.minio_secret_key:
            key = self._logo_object_key(settings)

            def _go() -> None:
                get_minio_client(settings).remove_object(key)

            try:
                await asyncio.to_thread(_go)
            except Exception:
                logger.exception("Error eliminando logo de marca")

        await platform_settings_repository.update(
            db,
            row,
            {"branding_logo_object_key": None, "updated_by": updated_by},
        )
        logger.info("Logo de marca restaurado a default — by=%s", updated_by)
        await self.invalidate_cache(row.tenant_id)

    async def remove_dark_logo(self, db: AsyncSession, *, updated_by: int | None = None) -> None:
        """Elimina el logo para superficies oscuras."""
        from app.utils.minio_client import get_minio_client

        settings = get_settings()
        row = await self.get_or_create(db)
        if settings.minio_access_key and settings.minio_secret_key:
            key = self._logo_object_key(settings, "dark")

            def _go() -> None:
                get_minio_client(settings).remove_object(key)

            try:
                await asyncio.to_thread(_go)
            except Exception:
                logger.exception("Error eliminando logo oscuro")

        await platform_settings_repository.update(
            db,
            row,
            {"branding_logo_dark_object_key": None, "updated_by": updated_by},
        )
        logger.info("Logo oscuro eliminado — by=%s", updated_by)
        await self.invalidate_cache(row.tenant_id)


platform_settings_service = PlatformSettingsService()