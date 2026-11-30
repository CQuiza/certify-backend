"""Usuarios y credenciales."""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth_cache import invalidate_identity
from app.core.rate_limit import (
    clear_login_failures,
    login_blocked,
    register_login_failure,
)
from app.core.security import (
    generate_secure_password,
    get_password_hash,
    validate_password_strength,
    verify_password,
)
from app.core.token_guard import revoke_user_tokens
from app.models.enums import UserRole
from app.models.user import User
from app.repositories.user_repository import user_repository
from app.schemas.user import UserCreate, UserUpdate
from app.utils.email import send_credentials_with_audit

logger = logging.getLogger(__name__)

MAX_FAILED_ATTEMPTS = 5
LOCKOUT_MINUTES = 15


class LoginThrottled(PermissionError):
    """Demasiados intentos fallidos (rate limit distribuido o bloqueo de cuenta)."""


class UserService:
    async def _find_global_superuser(
        self, db: AsyncSession, email: str
    ) -> User | None:
        """Busca un superusuario fuera del scope de tenant.

        El superusuario es global (vive en el tenant ``default``), así que debe
        poder iniciar sesión desde el subdominio de cualquier organización. La
        consulta se hace sin filtro ORM y con bypass de RLS; después se deja el
        GUC de la transacción en el tenant del propio usuario para que el resto
        de la petición (reset de intentos, refresh session) sea consistente.
        """
        from app.core.database import set_rls_context
        from app.core.tenant import current_tenant_id, unscoped_ctx

        host_tenant_id = current_tenant_id()
        async with unscoped_ctx():
            await set_rls_context(db, None)
            candidate = await user_repository.get_by_email(db, email)

        if candidate is None or candidate.role != UserRole.superuser.value:
            await set_rls_context(db, host_tenant_id)
            return None

        await set_rls_context(db, candidate.tenant_id)
        return candidate

    async def authenticate(
        self,
        db: AsyncSession,
        email: str,
        password: str,
        *,
        ip: str = "",
        allow_global_superuser: bool = False,
    ) -> User | None:
        normalized = email.strip().lower()
        if await login_blocked(normalized, ip):
            logger.warning("Auth bloqueada — email=%s: demasiados intentos", email)
            raise LoginThrottled(
                "Demasiados intentos fallidos. Intenta de nuevo en 15 minutos."
            )

        user = await user_repository.get_by_email(db, email)
        if not user and allow_global_superuser:
            user = await self._find_global_superuser(db, email)
        if not user:
            await register_login_failure(normalized, ip)
            logger.warning("Auth fallida — email=%s: usuario no encontrado", email)
            return None

        if not user.is_active:
            logger.warning("Auth fallida — email=%s: usuario inactivo", email)
            raise PermissionError("Tu cuenta está desactivada. Contacta al administrador.")

        if user.locked_until and user.locked_until > datetime.now(UTC):
            remaining = user.locked_until - datetime.now(UTC)
            minutes = max(1, (remaining.seconds + 59) // 60)
            logger.warning("Auth bloqueada — email=%s: cuenta bloqueada hasta %s", email, user.locked_until)
            msg = (
                f"Cuenta bloqueada por intentos fallidos. "
                f"Intente de nuevo en {minutes} minuto{'s' if minutes != 1 else ''}."
            )
            raise LoginThrottled(msg)

        if not verify_password(password, user.password_hash):
            await register_login_failure(normalized, ip)
            user.failed_login_attempts += 1
            if user.failed_login_attempts >= MAX_FAILED_ATTEMPTS:
                user.locked_until = datetime.now(UTC) + timedelta(minutes=LOCKOUT_MINUTES)
                logger.warning("Cuenta bloqueada — email=%s: %s intentos fallidos", email, user.failed_login_attempts)
            db.add(user)
            await db.flush()
            logger.warning("Auth fallida — email=%s: contraseña incorrecta (intento %s)", email, user.failed_login_attempts)
            return None

        await clear_login_failures(normalized)
        user.failed_login_attempts = 0
        user.locked_until = None
        db.add(user)
        await db.flush()
        logger.info("Auth exitosa — email=%s, id=%s", email, user.id)
        return user

    async def create_user(self, db: AsyncSession, data: UserCreate, *,
                          background_tasks: object | None = None,
                          requesting_role: str | None = None) -> User:
        logger.info("Creando usuario — email=%s, role=%s, requested_by_role=%s",
                     data.email, data.role.value, requesting_role)
        if data.role == UserRole.superuser and requesting_role != UserRole.superuser.value:
            logger.warning("Intento de crear superuser sin permiso — email=%s", data.email)
            raise ValueError("Solo un superusuario puede crear otro superusuario")
        existing_email = await user_repository.get_by_email(db, data.email)
        if existing_email:
            logger.warning("Email duplicado — email=%s", data.email)
            raise ValueError("El correo ya está registrado")

        existing_identity = await user_repository.get_by_identity_number(db, data.identity_number)
        if existing_identity:
            logger.warning("Identidad duplicada — identity=%s", data.identity_number)
            raise ValueError("El número de identidad ya está registrado")

        existing_phone = await user_repository.get_by_phone_number(db, data.phone_number)
        if existing_phone:
            logger.warning("Teléfono duplicado — phone=%s", data.phone_number)
            raise ValueError("El número de teléfono ya está registrado")

        plain_password = data.password or generate_secure_password()
        if data.password:
            pw_errors = validate_password_strength(plain_password)
            if pw_errors:
                raise ValueError("; ".join(pw_errors))
        hashed = get_password_hash(plain_password)
        user = await user_repository.create(
            db,
            email=data.email,
            password_hash=hashed,
            name=data.name,
            first_last_name=data.first_last_name,
            second_last_name=data.second_last_name,
            role=data.role.value,
            identity_type=data.identity_type.value,
            identity_number=data.identity_number,
            phone_number=data.phone_number,
            birth_date=data.birth_date,
            is_active=data.is_active,
        )
        if background_tasks:
            background_tasks.add_task(
                send_credentials_with_audit,
                data.email, plain_password, user.name,
            )
        logger.info("Usuario creado — id=%s, email=%s, role=%s", user.id, user.email, user.role)
        return user

    async def update_user(self, db: AsyncSession, user: User, data: UserUpdate, *, requesting_role: str | None = None) -> User:
        payload = data.model_dump(exclude_unset=True)
        logger.info("Actualizando usuario — id=%s, email=%s, fields=%s",
                     user.id, user.email, set(payload))

        if user.role == UserRole.superuser.value and requesting_role != UserRole.superuser.value:
            logger.warning("Intento de modificar superuser sin permiso — target=%s", user.email)
            raise ValueError("Solo un superusuario puede modificar a otro superusuario")

        if "role" in payload:
            new_role = payload["role"]
            if isinstance(new_role, UserRole):
                new_role = new_role.value
            if new_role == UserRole.superuser.value and requesting_role != UserRole.superuser.value:
                logger.warning("Intento de asignar superuser sin permiso — target=%s", user.email)
                raise ValueError("Solo un superusuario puede asignar el rol superusuario")

        if "email" in payload and payload["email"] != user.email:
            existing = await user_repository.get_by_email(db, payload["email"])
            if existing:
                logger.warning("Email duplicado al actualizar — email=%s", payload["email"])
                raise ValueError("El correo ya está registrado")

        if "identity_number" in payload and payload["identity_number"] != user.identity_number:
            existing = await user_repository.get_by_identity_number(db, payload["identity_number"])
            if existing:
                logger.warning("Identidad duplicada al actualizar — identity=%s", payload["identity_number"])
                raise ValueError("El número de identidad ya está registrado")

        if "phone_number" in payload and payload["phone_number"] != user.phone_number:
            existing = await user_repository.get_by_phone_number(db, payload["phone_number"])
            if existing:
                logger.warning("Teléfono duplicado al actualizar — phone=%s", payload["phone_number"])
                raise ValueError("El número de teléfono ya está registrado")

        if "password" in payload:
            pw_errors = validate_password_strength(payload["password"])
            if pw_errors:
                raise ValueError("; ".join(pw_errors))
            payload["password_hash"] = get_password_hash(payload.pop("password"))
        if "role" in payload and payload["role"] is not None:
            payload["role"] = payload["role"].value
        if "identity_type" in payload and payload["identity_type"] is not None:
            payload["identity_type"] = payload["identity_type"].value
        updated = await user_repository.update(db, user, payload)
        await invalidate_identity(updated.id)
        if {"password_hash", "role", "is_active"} & set(payload):
            await revoke_user_tokens(updated.id)
        logger.info("Usuario actualizado — id=%s, email=%s", updated.id, updated.email)
        return updated

    async def delete_user(self, db: AsyncSession, user: User, *, deleted_by: int | None = None) -> None:
        """Elimina un usuario y sus relaciones, previa desasignación de cursos."""
        logger.info("Eliminando usuario — id=%s, email=%s, deleted_by=%s",
                     user.id, user.email, deleted_by)
        from sqlalchemy import select
        from sqlalchemy.exc import IntegrityError, OperationalError
        from sqlalchemy.orm import joinedload

        from app.models.certificate import Certificate
        from app.models.course import Course, CourseEnrollment
        from app.models.progress import UserProgress
        from app.models.user_audit import UserAudit

        # 1. Construir snapshot de toda la información del usuario antes de borrar
        user_data = {
            "id": user.id,
            "email": user.email,
            "name": user.name,
            "first_last_name": user.first_last_name,
            "second_last_name": user.second_last_name,
            "role": user.role,
            "identity_type": user.identity_type,
            "identity_number": user.identity_number,
            "phone_number": user.phone_number,
            "is_active": user.is_active,
            "created_at": user.created_at.isoformat() if user.created_at else None,
            "updated_at": user.updated_at.isoformat() if user.updated_at else None,
        }

        r = await db.execute(select(Certificate).where(Certificate.user_id == user.id))
        certificates = [
            {
                "id": c.id,
                "unique_id": str(c.unique_id),
                "certificate_type_id": c.certificate_type_id,
                "issued_at": c.issued_at.isoformat() if c.issued_at else None,
                "expires_at": c.expires_at.isoformat() if c.expires_at else None,
                "status": c.status,
                "qr_code_url": c.qr_code_url,
                "pdf_url": c.pdf_url,
                "created_at": c.created_at.isoformat() if c.created_at else None,
            }
            for c in r.scalars().all()
        ]

        r = await db.execute(
            select(CourseEnrollment)
            .where(CourseEnrollment.user_id == user.id)
            .options(joinedload(CourseEnrollment.course))
        )
        enrollments = [
            {
                "course_id": e.course_id,
                "course_title": e.course.title if e.course else None,
                "course_status": e.course.status if e.course else None,
                "enrolled_at": e.enrolled_at.isoformat() if e.enrolled_at else None,
            }
            for e in r.scalars().all()
        ]

        r = await db.execute(select(UserProgress).where(UserProgress.user_id == user.id))
        progress = [
            {
                "lesson_id": p.lesson_id,
                "completed": p.completed,
                "completed_at": p.completed_at.isoformat() if p.completed_at else None,
            }
            for p in r.scalars().all()
        ]

        r = await db.execute(select(Course).where(Course.teacher_id == user.id))
        courses_as_teacher = [
            {
                "id": c.id,
                "title": c.title,
                "status": c.status,
                "certificate_type_id": c.certificate_type_id,
            }
            for c in r.scalars().all()
        ]

        snapshot = {
            "user": user_data,
            "certificates": certificates,
            "enrollments": enrollments,
            "progress": progress,
            "courses_as_teacher": courses_as_teacher,
        }

        audit_entry = UserAudit(
            user_id=user.id,
            deleted_by=deleted_by,
            snapshot=snapshot,
        )
        db.add(audit_entry)
        await db.flush()

        # 2. Desasignar cursos y eliminar usuario
        try:
            await db.execute(
                text("UPDATE courses SET teacher_id = NULL WHERE teacher_id = :uid"),
                {"uid": user.id},
            )
            await db.flush()
            await user_repository.delete(db, user)
            await db.flush()
            await invalidate_identity(user.id)
            await revoke_user_tokens(user.id)
            logger.info("Usuario eliminado — id=%s, email=%s", user.id, user.email)
        except IntegrityError as e:
            await db.rollback()
            logger.error("IntegrityError al eliminar usuario %s: %s", user.id, e)
            raise RuntimeError(
                "No se puede eliminar el usuario porque tiene registros de auditoría "
                "o tipos de certificado asociados. "
                "Elimine primero los registros dependientes."
            ) from e
        except OperationalError as e:
            await db.rollback()
            logger.error("OperationalError al eliminar usuario %s: %s", user.id, e)
            raise RuntimeError(
                "Error de conexión con la base de datos. Intente nuevamente."
            ) from e


user_service = UserService()
