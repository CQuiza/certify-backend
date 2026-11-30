"""Notificaciones in-app del usuario autenticado."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies import get_current_user
from app.core.database import get_db
from app.models.user import User
from app.services import tenant_notification_service

router = APIRouter(prefix="/notifications", tags=["notifications"])


class NotificationRead(BaseModel):
    id: int
    kind: str
    title: str
    body: str | None
    link: str | None
    read_at: datetime | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class NotificationsList(BaseModel):
    items: list[NotificationRead]
    unread: int


@router.get("", response_model=NotificationsList)
async def list_notifications(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> NotificationsList:
    rows = await tenant_notification_service.list_for_user(db, current.id, limit)
    unread = await tenant_notification_service.unread_count(db, current.id)
    return NotificationsList(
        items=[NotificationRead.model_validate(r) for r in rows], unread=unread
    )


@router.post("/read-all", status_code=status.HTTP_200_OK)
async def mark_all_notifications_read(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    updated = await tenant_notification_service.mark_all_read(db, current.id)
    return {"updated": updated}


@router.post("/{notification_id}/read", status_code=status.HTTP_200_OK)
async def mark_notification_read(
    notification_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    ok = await tenant_notification_service.mark_read(
        db, current.id, notification_id
    )
    return {"ok": ok}
