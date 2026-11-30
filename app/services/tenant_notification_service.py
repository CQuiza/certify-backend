"""Notificaciones in-app por organización y usuario."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.settings import get_settings
from app.core.tenant import unscoped_ctx
from app.models.tenant_notification import TenantNotification
from app.models.user import User


async def notify_tenant_admins(
    db: AsyncSession,
    tenant_id: int,
    *,
    kind: str,
    title: str,
    body: str | None = None,
    link: str | None = None,
) -> list[User]:
    """Crea una notificación para cada admin activo de la organización."""
    bot_email = get_settings().system_bot_user_email
    async with unscoped_ctx():
        users = (
            await db.execute(
                select(User).where(
                    User.tenant_id == tenant_id,
                    User.role == "admin",
                    User.is_active.is_(True),
                    User.email != bot_email,
                )
            )
        ).scalars().all()
    for user in users:
        db.add(
            TenantNotification(
                tenant_id=tenant_id,
                user_id=user.id,
                kind=kind,
                title=title,
                body=body,
                link=link,
            )
        )
    if users:
        await db.flush()
    return list(users)


async def list_for_user(
    db: AsyncSession, user_id: int, limit: int = 50
) -> list[TenantNotification]:
    rows = (
        await db.execute(
            select(TenantNotification)
            .where(TenantNotification.user_id == user_id)
            .order_by(TenantNotification.id.desc())
            .limit(limit)
        )
    ).scalars().all()
    return list(rows)


async def unread_count(db: AsyncSession, user_id: int) -> int:
    result = await db.execute(
        select(func.count(TenantNotification.id)).where(
            TenantNotification.user_id == user_id,
            TenantNotification.read_at.is_(None),
        )
    )
    return int(result.scalar() or 0)


async def mark_read(db: AsyncSession, user_id: int, notification_id: int) -> bool:
    row = (
        await db.execute(
            select(TenantNotification).where(
                TenantNotification.id == notification_id,
                TenantNotification.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return False
    if row.read_at is None:
        row.read_at = datetime.now(UTC)
        db.add(row)
        await db.flush()
    return True


async def mark_all_read(db: AsyncSession, user_id: int) -> int:
    result = await db.execute(
        update(TenantNotification)
        .where(
            TenantNotification.user_id == user_id,
            TenantNotification.read_at.is_(None),
        )
        .values(read_at=datetime.now(UTC))
    )
    return int(result.rowcount or 0)
