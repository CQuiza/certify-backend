"""Usuarios."""

import logging
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status

logger = logging.getLogger(__name__)
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies import get_current_user
from app.core.database import get_db
from app.core.auth_cache import invalidate_identity
from app.core.security import get_password_hash, validate_password_strength, verify_password
from app.core.token_guard import revoke_user_tokens
from app.models.enums import UserRole
from app.models.user import User
from app.repositories.user_repository import user_repository
from app.schemas.user import (
    ChangePasswordRequest,
    UserCreate,
    UserListResponse,
    UserRead,
    UserUpdate,
    UserUpdateResponse,
    UserWithCertificatesListResponse,
    UserWithCertificatesRead,
)
from app.services.access import is_super_or_admin
from app.services import refresh_session_service, security_audit_service
from app.services.certificate_lifecycle import certificate_lifecycle
from app.services.user_service import user_service

router = APIRouter(prefix="/users", tags=["users"])


@router.get("", response_model=UserListResponse)
async def list_users(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
    skip: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=10000)] = 100,
    role: UserRole | None = None,
    search: Annotated[str | None, Query()] = None,
) -> UserListResponse:
    if not is_super_or_admin(current):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permiso")
    if role == UserRole.superuser and current.role != UserRole.superuser.value:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Solo superusuarios pueden listar superusuarios")
    exclude_superuser = current.role != UserRole.superuser.value
    total = await user_repository.count(db, role=role, exclude_superuser=exclude_superuser, search=search)
    rows = await user_repository.list(db, skip=skip, limit=limit, role=role, exclude_superuser=exclude_superuser, search=search)
    return UserListResponse(items=list(rows), total=total)


@router.get("/certified", response_model=UserWithCertificatesListResponse)
async def list_certified_students(
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
    skip: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=10000)] = 100,
    search: Annotated[str | None, Query()] = None,
) -> UserWithCertificatesListResponse:
    if not is_super_or_admin(current):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permiso")
    total = await user_repository.count_certified_students(db, search=search)
    rows = await user_repository.list_certified_students(db, skip=skip, limit=limit, search=search)
    return UserWithCertificatesListResponse(items=list(rows), total=total)


@router.get("/{user_id}", response_model=UserRead)

async def get_user(
    user_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> User:
    if not is_super_or_admin(current) and current.id != user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permiso")
    u = await user_repository.get_by_id(db, user_id)
    if not u:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Usuario no encontrado")
    return u


@router.post("", response_model=UserRead, status_code=status.HTTP_201_CREATED)
async def create_user(
    body: UserCreate,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
    background_tasks: BackgroundTasks,
) -> User:
    if not is_super_or_admin(current):
        logger.warning("Intento de crear usuario sin permiso — by=%s", current.email)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permiso")
    if body.role == UserRole.superuser and current.role != UserRole.superuser.value:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Solo un superusuario puede crear otro superusuario")
    try:
        u = await user_service.create_user(db, body, background_tasks=background_tasks, requesting_role=current.role)
        if body.role.value in {"superuser", "admin"}:
            await security_audit_service.record(
                db,
                actor=current,
                action="privileged_user_created",
                target_tenant_id=u.tenant_id,
                target_type="user",
                target_id=u.id,
                after={"email": u.email, "role": u.role},
                request=request,
            )
        logger.info("Usuario creado vía API — id=%s, email=%s, by=%s", u.id, u.email, current.email)
        return u
    except ValueError as e:
        logger.warning("Error creando usuario — email=%s, error=%s", body.email, e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.patch("/{user_id}", response_model=UserUpdateResponse)
async def update_user(
    user_id: int,
    body: UserUpdate,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> User:
    if not is_super_or_admin(current):
        logger.warning("Intento de actualizar usuario sin permiso — target=%s, by=%s", user_id, current.email)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permiso")
    if current.id == user_id and body.role is not None and not is_super_or_admin(current):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No puede cambiar su propio rol")
    if body.role == UserRole.superuser and current.role != UserRole.superuser.value:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Solo un superusuario puede asignar el rol superusuario")
    u = await user_repository.get_by_id(db, user_id)
    if not u:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Usuario no encontrado")
    if u.role == UserRole.superuser.value and current.role != UserRole.superuser.value:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Solo un superusuario puede modificar a otro superusuario")
    previous_role = u.role
    previous_email = u.email
    updated = await user_service.update_user(db, u, body, requesting_role=current.role)

    certificates_regenerated = 0
    changed = set(body.model_dump(exclude_unset=True))
    if "role" in changed and previous_role != updated.role:
        await security_audit_service.record(
            db,
            actor=current,
            action="user_role_changed",
            target_tenant_id=updated.tenant_id,
            target_type="user",
            target_id=updated.id,
            before={"role": previous_role, "email": previous_email},
            after={"role": updated.role, "email": updated.email},
            request=request,
        )
    if "password" in changed:
        await refresh_session_service.revoke_all_for_user(
            db, updated.id, reason="password_changed_by_admin"
        )
        await security_audit_service.record(
            db,
            actor=current,
            action="user_password_changed_by_admin",
            target_tenant_id=updated.tenant_id,
            target_type="user",
            target_id=updated.id,
            after={"email": updated.email},
            request=request,
        )
    identity_fields = {"name", "first_last_name", "second_last_name", "identity_number", "identity_type"}
    if changed & identity_fields:
        certificates_regenerated = await certificate_lifecycle.reproduce_active_for_student(
            db, student_id=updated.id, admin=current
        )

    await db.commit()
    response = UserUpdateResponse.model_validate(updated)
    response.certificates_regenerated = certificates_regenerated
    logger.info("Usuario actualizado — id=%s, by=%s, certs_reproduced=%s", updated.id, current.email, certificates_regenerated)
    return response


@router.post("/change-password", response_model=dict)
async def change_password(
    body: ChangePasswordRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    user = await user_repository.get_by_id(db, current.id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Usuario no encontrado")
    if not verify_password(body.current_password, user.password_hash):
        logger.warning("Cambio password fallido — id=%s: contraseña actual incorrecta", user.id)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Contraseña actual incorrecta")
    pw_errors = validate_password_strength(body.new_password)
    if pw_errors:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="; ".join(pw_errors))
    new_hash = get_password_hash(body.new_password)
    await user_repository.update(db, user, {"password_hash": new_hash})
    await refresh_session_service.revoke_all_for_user(
        db, user.id, reason="password_changed"
    )
    await invalidate_identity(user.id)
    await revoke_user_tokens(user.id)
    logger.info("Password cambiada exitosamente — id=%s", user.id)
    return {"message": "Contraseña actualizada correctamente"}


@router.delete("/{user_id}", status_code=status.HTTP_200_OK)
async def delete_user(
    user_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current: Annotated[User, Depends(get_current_user)],
) -> dict:
    if not is_super_or_admin(current):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permiso para eliminar usuarios. Solo administradores.",
        )
    u = await user_repository.get_by_id(db, user_id)
    if not u:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Usuario no encontrado. El usuario que intentas eliminar no existe.",
        )
    if u.role == UserRole.superuser.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No se puede eliminar un superusuario.",
        )
    if current.id == user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No puedes eliminarte a ti mismo.",
        )
    try:
        await user_service.delete_user(db, u, deleted_by=current.id)
        logger.info("Usuario %s (id=%s) eliminado por %s", u.email, u.id, current.email)
        return {"message": f"Usuario {u.email} eliminado exitosamente."}
    except RuntimeError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        )
    except Exception as e:
        logger.exception("Error inesperado al eliminar usuario %s", user_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error interno del servidor al eliminar el usuario. Intente nuevamente.",
        )
