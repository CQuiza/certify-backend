"""Candados temporales de edición de configuración por sección."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenant import current_tenant_id
from app.models.tenant_config_grant import TenantConfigGrant
from app.models.user import User

logger = logging.getLogger(__name__)

#: Secciones que el admin del tenant puede editar si soporte abre un grant.
SECTIONS = ("organization", "payments")

SECTION_LABELS = {
    "organization": "Organización",
    "payments": "Pagos",
}

MAX_GRANT_HOURS = 24 * 30
DEFAULT_GRANT_HOURS = 24


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def validate_section(section: str) -> str:
    if section not in SECTIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Sección inválida: {section}",
        )
    return section


async def active_grant(
    db: AsyncSession, tenant_id: int, section: str
) -> TenantConfigGrant | None:
    """Grant vigente (no revocado y sin vencer) o ``None``."""
    rows = (
        await db.execute(
            select(TenantConfigGrant)
            .where(
                TenantConfigGrant.tenant_id == tenant_id,
                TenantConfigGrant.section == section,
                TenantConfigGrant.revoked_at.is_(None),
            )
            .order_by(TenantConfigGrant.id.desc())
        )
    ).scalars().all()
    now = datetime.now(UTC)
    for row in rows:
        expires = _aware(row.expires_at)
        if expires is None or expires > now:
            return row
    return None


async def can_edit(db: AsyncSession, user: User, section: str) -> bool:
    """El superusuario siempre; el admin solo con un grant vigente de su tenant."""
    if user.role == "superuser":
        return True
    if user.role != "admin":
        return False
    tenant_id = current_tenant_id()
    if tenant_id is None:
        return False
    return await active_grant(db, tenant_id, section) is not None


async def ensure_section_edit(db: AsyncSession, user: User, section: str) -> None:
    if user.role == "superuser":
        return
    if user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo administradores de la organización",
        )
    if not await can_edit(db, user, section):
        label = SECTION_LABELS.get(section, section)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"La edición de {label} está bloqueada. Contacta a soporte para "
                "habilitarla temporalmente."
            ),
        )


async def create_grant(
    db: AsyncSession,
    *,
    tenant_id: int,
    section: str,
    granted_by: int | None,
    hours: int = DEFAULT_GRANT_HOURS,
    note: str | None = None,
) -> TenantConfigGrant:
    validate_section(section)
    if hours < 1 or hours > MAX_GRANT_HOURS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"La duración debe estar entre 1 y {MAX_GRANT_HOURS} horas",
        )
    now = datetime.now(UTC)
    grant = TenantConfigGrant(
        tenant_id=tenant_id,
        section=section,
        granted_by=granted_by,
        granted_at=now,
        expires_at=now + timedelta(hours=hours),
        note=(note or "").strip() or None,
    )
    db.add(grant)
    await db.flush()
    await db.refresh(grant)
    logger.info(
        "Config grant creado — tenant=%s section=%s hasta=%s by=%s",
        tenant_id,
        section,
        grant.expires_at,
        granted_by,
    )
    return grant


async def revoke_grant(
    db: AsyncSession, grant: TenantConfigGrant, revoked_by: int | None
) -> TenantConfigGrant:
    if grant.revoked_at is None:
        grant.revoked_at = datetime.now(UTC)
        grant.revoked_by = revoked_by
        db.add(grant)
        await db.flush()
        await db.refresh(grant)
        logger.info(
            "Config grant revocado — tenant=%s section=%s by=%s",
            grant.tenant_id,
            grant.section,
            revoked_by,
        )
    return grant


async def list_grants(
    db: AsyncSession, tenant_id: int, limit: int = 50
) -> list[TenantConfigGrant]:
    rows = (
        await db.execute(
            select(TenantConfigGrant)
            .where(TenantConfigGrant.tenant_id == tenant_id)
            .order_by(TenantConfigGrant.id.desc())
            .limit(limit)
        )
    ).scalars().all()
    return list(rows)


async def get_grant(
    db: AsyncSession, tenant_id: int, grant_id: int
) -> TenantConfigGrant | None:
    return (
        await db.execute(
            select(TenantConfigGrant).where(
                TenantConfigGrant.id == grant_id,
                TenantConfigGrant.tenant_id == tenant_id,
            )
        )
    ).scalar_one_or_none()


def is_active(grant: TenantConfigGrant) -> bool:
    if grant.revoked_at is not None:
        return False
    expires = _aware(grant.expires_at)
    return expires is None or expires > datetime.now(UTC)
