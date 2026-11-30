"""Contexto de tenant y mixin de scoping.

El tenant activo se guarda en un ``ContextVar`` por request/tarea. La sesión
ORM aplica automáticamente ``with_loader_criteria`` sobre ``TenantScoped``,
de modo que toda consulta a tablas de negocio queda aislada por tenant sin
tocar cada repositorio.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import AsyncIterator

from sqlalchemy import ForeignKey, Integer
from sqlalchemy.orm import Mapped, mapped_column

#: Valores especiales del ContextVar.
_UNSET = object()
_UNSCOPED = -1
#: Request sin tenant resuelto: las consultas deben fallar, no caer al default.
_MISSING = object()

_tenant_var: ContextVar[object] = ContextVar("tenant_id", default=_UNSET)


class TenantContextRequired(RuntimeError):
    """Se intentó consultar datos de tenant sin un tenant resuelto."""


class TenantScoped:
    """Mixin declarativo: la tabla pertenece a un tenant.

    Agrega la columna ``tenant_id`` (FK a ``tenants.id``). Es la base sobre la
    que ``with_loader_criteria`` aplica el filtro automático.
    """

    tenant_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )


def is_tenant_context_set() -> bool:
    """True si el contexto ya fue resuelto (tenant o explícitamente unscoped)."""
    return _tenant_var.get() is not _UNSET


def current_tenant_id() -> int | None:
    """Tenant activo, o ``None`` si no aplica filtro (unscoped o sin resolver)."""
    value = _tenant_var.get()
    if value is _UNSET or value is _UNSCOPED or value is _MISSING:
        return None
    return int(value)  # type: ignore[arg-type]


def tenant_context_missing() -> bool:
    """True cuando el request llegó sin un tenant resuelto."""
    return _tenant_var.get() is _MISSING


def set_tenant_id(tenant_id: int) -> None:
    _tenant_var.set(int(tenant_id))


def reset_tenant_context(token) -> None:
    _tenant_var.reset(token)


def make_tenant_token(tenant_id: int | None):
    """Setea el contexto y devuelve el token para resetearlo."""
    return _tenant_var.set(_UNSCOPED if tenant_id is None else int(tenant_id))


def make_missing_tenant_token():
    """Marca el request como sin tenant; las consultas de tenant fallarán."""
    return _tenant_var.set(_MISSING)


#: Detalle estándar para bloquear a usuarios de una organización desactivada.
TENANT_INACTIVE_DETAIL = {
    "code": "tenant_inactive",
    "message": (
        "La organización está desactivada. Contacta al administrador de la plataforma."
    ),
}


async def is_tenant_active(tenant_id: int) -> bool:
    """True si el tenant existe y está activo (cacheado para no ir a BD siempre).

    La caché se invalida al crear o cambiar el estado de un tenant
    (``delete_prefix("cache:tenant")``). Sin Valkey se consulta la BD.
    """
    from sqlalchemy import select

    from app.core.cache import get_or_set
    from app.core.database import AsyncSessionLocal
    from app.core.settings import get_settings
    from app.core.valkey import build_key
    from app.models.tenant import Tenant

    async def load() -> dict:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(Tenant.is_active).where(Tenant.id == tenant_id).limit(1)
            )
            return {"active": bool(result.scalar_one_or_none())}

    data = await get_or_set(
        build_key("cache", "tenant", "active", tenant_id),
        get_settings().cache_ttl_tenant_active,
        load,
    )
    return bool(data.get("active")) if isinstance(data, dict) else False


@asynccontextmanager
async def tenant_ctx(tenant_id: int | None) -> AsyncIterator[None]:
    """Ejecuta un bloque con un tenant explícito (``None`` = unscoped)."""
    token = make_tenant_token(tenant_id)
    try:
        yield
    finally:
        _tenant_var.reset(token)


@asynccontextmanager
async def unscoped_ctx() -> AsyncIterator[None]:
    """Ejecuta un bloque sin filtro de tenant (operaciones globales)."""
    token = make_tenant_token(None)
    try:
        yield
    finally:
        _tenant_var.reset(token)


async def resolve_default_tenant_id(db) -> int:
    """Id del tenant por defecto (modo single / fallback)."""
    from sqlalchemy import select

    from app.core.settings import get_settings
    from app.models.tenant import Tenant

    settings = get_settings()
    result = await db.execute(
        select(Tenant.id).where(Tenant.slug == settings.default_tenant_slug)
    )
    tenant_id = result.scalar_one_or_none()
    if tenant_id is None:
        # Fallback: primer tenant activo.
        result = await db.execute(select(Tenant.id).order_by(Tenant.id).limit(1))
        tenant_id = result.scalar_one_or_none()
    if tenant_id is None:
        raise RuntimeError("No hay tenants configurados")
    return int(tenant_id)


async def ensure_current_tenant(db) -> int:
    """Garantiza un tenant activo en el contexto (por defecto si no se resolvió).

    Devuelve el tenant activo; ``-1`` para contexto explícitamente unscoped.
    """
    if is_tenant_context_set():
        cid = current_tenant_id()
        return -1 if cid is None else cid
    tenant_id = await resolve_default_tenant_id(db)
    set_tenant_id(tenant_id)
    return tenant_id