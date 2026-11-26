"""Aplicación FastAPI."""

import logging
import secrets
import traceback
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.core.security import CSRF_COOKIE_NAME, verify_csrf_token
from app.core.sentry import init_sentry
from app.core.tenant import TenantContextRequired

from app.core.database import AsyncSessionLocal, Base, engine
from app.core.logging_config import configure_logging, request_id_var
from app.core.security import get_password_hash
from app.core.settings import get_settings
from app.core.valkey import close_valkey, ping_valkey
from app.api.v1.router import ROUTERS as endpoint_routers
from app.models import (  # noqa: F401 — registra metadatos
    Certificate,
    CertificateAudit,
    CertificateType,
    Course,
    CourseEnrollment,
    Lesson,
    LessonTask,
    Module,
    User,
    UserProgress,
    WorkerAudit,
)
from app.models.system_log import SystemLog  # noqa: F401 — registra metadatos

configure_logging()
init_sentry("api")

logger = logging.getLogger(__name__)


async def create_database_if_not_exists() -> None:
    """Crea la base de datos destino si no existe (solo para PostgreSQL)."""
    import re
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    settings = get_settings()
    db_url = settings.get_database_url()

    if not (db_url.startswith("postgresql") or db_url.startswith("postgres")):
        return

    # Parsear URL para conectarnos a la base de datos predeterminada 'postgres'
    match = re.match(r"^(postgresql(?:\+asyncpg)?://[^/]+/)([^?]+)(?:\?.*)?$", db_url)
    if not match:
        logger.warning("No se pudo parsear la URL de la base de datos para creación automática.")
        return

    base_url = match.group(1)
    db_name = match.group(2)

    postgres_url = f"{base_url}postgres"
    if postgres_url.startswith("postgresql://"):
        postgres_url = postgres_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    elif postgres_url.startswith("postgres://"):
        postgres_url = postgres_url.replace("postgres://", "postgresql+asyncpg://", 1)

    temp_engine = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
    try:
        async with temp_engine.connect() as conn:
            cleaned_db_name = re.sub(r"[^a-zA-Z0-9_]", "", db_name)
            if not cleaned_db_name:
                raise ValueError("El nombre de la base de datos es inválido.")

            result = await conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :dbname"),
                {"dbname": cleaned_db_name}
            )
            exists = result.scalar()
            if not exists:
                logger.info("La base de datos '%s' no existe. Creando...", cleaned_db_name)
                await conn.execute(text(f'CREATE DATABASE "{cleaned_db_name}"'))
                logger.info("Base de datos '%s' creada exitosamente.", cleaned_db_name)
            else:
                logger.info("La base de datos '%s' ya existe.", cleaned_db_name)
    except Exception as e:
        logger.error("Error al verificar/crear la base de datos '%s': %s", db_name, e)
    finally:
        await temp_engine.dispose()


async def _seed_default_tenant(db) -> "Tenant":
    """Crea el tenant por defecto si no existe (modo single / retrocompat)."""
    from sqlalchemy import select

    from app.core.settings import get_settings
    from app.models.tenant import Tenant

    settings = get_settings()
    r = await db.execute(
        select(Tenant).where(Tenant.slug == settings.default_tenant_slug)
    )
    tenant = r.scalar_one_or_none()
    if tenant is None:
        tenant = Tenant(
            name=f"{settings.project_name} (predeterminado)",
            slug=settings.default_tenant_slug,
            is_active=True,
        )
        db.add(tenant)
        await db.flush()
        await db.refresh(tenant)
    return tenant


async def _seed_superuser() -> None:
    """Crea el superusuario inicial en el tenant por defecto si no existe."""
    settings = get_settings()
    async with AsyncSessionLocal() as session:
        tenant = await _seed_default_tenant(session)
        result = await session.execute(
            select(User).where(
                User.email == settings.superuser_email,
                User.tenant_id == tenant.id,
            )
        )
        if result.scalar_one_or_none() is not None:
            return

        superuser = User(
            email=settings.superuser_email,
            password_hash=get_password_hash(settings.superuser_password),
            name=settings.superuser_name,
            first_last_name=settings.superuser_first_last_name,
            role="superuser",
            identity_type=settings.superuser_identity_type,
            identity_number=settings.superuser_identity_number,
            phone_number=settings.superuser_phone_number,
            is_active=True,
            tenant_id=tenant.id,
        )
        session.add(superuser)
        await session.commit()
        logger.info("Superusuario '%s' creado.", settings.superuser_email)


async def _seed_system_bot(db_session=None) -> None:
    """Crea el usuario system bot del tenant por defecto si no existe.

    El bot se consulta por tenant porque hay un bot por cada organización.
    """
    settings = get_settings()
    async with AsyncSessionLocal() as session:
        tenant = await _seed_default_tenant(session)
        result = await session.execute(
            select(User).where(
                User.email == settings.system_bot_user_email,
                User.tenant_id == tenant.id,
            )
        )
        if result.scalar_one_or_none() is not None:
            return

        bot = User(
            email=settings.system_bot_user_email,
            password_hash=get_password_hash(secrets.token_urlsafe(32)),
            name=settings.system_bot_user_name,
            first_last_name=settings.system_bot_user_first_last_name,
            role="superuser",
            identity_type="OTHER",
            identity_number=f"BOT-{settings.system_bot_user_email}",
            phone_number=f"+000{abs(hash(settings.system_bot_user_email)) % 10_000_000_000:010d}",
            is_active=True,
            tenant_id=tenant.id,
        )
        session.add(bot)
        await session.commit()
        logger.info("System bot '%s' creado.", settings.system_bot_user_email)


def _validate_production_settings() -> None:
    """Evita arrancar producción con defaults de desarrollo."""
    from app.core.security import validate_password_strength

    settings = get_settings()
    if settings.environment != "production":
        return

    errors: list[str] = []
    password = settings.superuser_password or ""
    if not password or password == "Ch4ng3M3!":
        errors.append("SUPERUSER_PASSWORD debe definirse con una contraseña fuerte")
    else:
        password_errors = validate_password_strength(password)
        if password_errors:
            errors.append("SUPERUSER_PASSWORD: " + "; ".join(password_errors))

    if len(settings.secret_key or "") < 32 or settings.secret_key in {
        "test-secret-key-change-me",
        "change-me",
    }:
        errors.append("SECRET_KEY debe ser un secreto largo y distinto de los valores de prueba")

    if not settings.base_url.startswith("https://"):
        errors.append("BASE_URL debe usar HTTPS en producción")

    if not settings.cors_origins or any(
        "localhost" in origin or "127.0.0.1" in origin for origin in settings.cors_origins
    ):
        errors.append("CORS_ORIGINS debe contener solo orígenes de producción")

    if not settings.allowed_hosts or any(
        host in {"localhost", "127.0.0.1", "*"} for host in settings.allowed_hosts
    ):
        errors.append("ALLOWED_HOSTS debe contener solo hosts de producción")

    if settings.payments_enabled and not settings.mercadopago_webhook_secret:
        errors.append(
            "MERCADOPAGO_WEBHOOK_SECRET es obligatorio cuando PAYMENTS_ENABLED=true"
        )

    if not settings.turnstile_secret_key:
        errors.append(
            "TURNSTILE_SECRET_KEY es obligatorio para registro, login y búsqueda pública"
        )

    if not (getattr(settings, "redis_prefix", "formativa") or "").strip():
        errors.append("REDIS_PREFIX debe definirse (p. ej. formativa)")

    if getattr(settings, "redis_required", False) and not (
        getattr(settings, "redis_url", "") or ""
    ).strip():
        errors.append("REDIS_URL es obligatorio cuando REDIS_REQUIRED=true")

    if errors:
        raise RuntimeError("Configuración de producción inválida:\n- " + "\n- ".join(errors))


async def _validate_database_rls_role() -> None:
    """RLS no protege si la app conecta como superusuario o BYPASSRLS."""
    if get_settings().environment != "production":
        return
    if engine.dialect.name != "postgresql":
        return
    async with engine.connect() as connection:
        row = (
            await connection.execute(
                text(
                    "SELECT rolsuper, rolbypassrls FROM pg_roles "
                    "WHERE rolname = current_user"
                )
            )
        ).first()
    if row and (row[0] or row[1]):
        raise RuntimeError(
            "El rol de base de datos de la aplicación es superusuario o tiene "
            "BYPASSRLS; RLS no se aplicaría. Usa un rol NOSUPERUSER NOBYPASSRLS "
            "para la API y los workers, y otro rol propietario para migraciones."
        )


async def _init_valkey() -> None:
    """Comprueba Valkey al arrancar (obligatorio solo con REDIS_REQUIRED=true)."""
    settings = get_settings()
    if not (settings.redis_url or "").strip():
        if settings.redis_required:
            raise RuntimeError(
                "REDIS_URL es obligatorio cuando REDIS_REQUIRED=true"
            )
        logger.info("Valkey no configurado: rate limit y caché en modo local")
        return
    if await ping_valkey():
        logger.info(
            "Valkey disponible — prefijo=%s, entorno=%s",
            settings.redis_prefix,
            settings.environment,
        )
    elif settings.redis_required:
        raise RuntimeError(
            "Valkey no responde al PING y REDIS_REQUIRED=true"
        )
    else:
        logger.warning("Valkey configurado pero no responde: se usará el modo local")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _validate_production_settings()
    await _init_valkey()
    await create_database_if_not_exists()
    await _validate_database_rls_role()
    if get_settings().auto_create_tables:
        # Solo para entornos de desarrollo/pruebas. En producción el esquema
        # se gestiona con Alembic (`alembic upgrade head`).
        logger.warning("AUTO_CREATE_TABLES activo: creando tablas desde los modelos.")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    await _seed_superuser()
    await _seed_system_bot()
    yield
    await close_valkey()
    await engine.dispose()



settings = get_settings()

app = FastAPI(
    title=settings.project_name,
    lifespan=lifespan,
)


@app.exception_handler(TenantContextRequired)
async def tenant_context_required_handler(request: Request, exc: TenantContextRequired) -> JSONResponse:
    logger.warning(
        "Contexto de organización no resuelto — %s %s", request.method, request.url.path
    )
    return JSONResponse(
        status_code=404,
        content={"detail": "Organización no encontrada"},
    )


@app.exception_handler(IntegrityError)
async def integrity_error_handler(_request: Request, exc: IntegrityError) -> JSONResponse:
    detail = str(exc.orig) if exc.orig else "Violación de restricción única"
    logger.warning("IntegrityError: %s", detail)
    return JSONResponse(
        status_code=409,
        content={"detail": "Ya existe un registro con ese valor"},
    )

app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=settings.allowed_hosts,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-CSRF-Token", "X-Turnstile-Token"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "0"
    if settings.environment == "production":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["Cache-Control"] = "no-cache, private"
    return response


_AUTH_PATHS = (
    "/api/v1/auth/token",
    "/api/v1/auth/refresh",
    "/api/v1/auth/logout",
)

_CSRF_SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}
_CSRF_EXEMPT_PATHS = {
    "/api/v1/auth/token",
    "/api/v1/auth/register",
    "/api/v1/auth/refresh",
    # Logout se permite sin CSRF para no dejar sesiones atrapadas si la cookie
    # de CSRF falta; el impacto de un logout forzado es bajo.
    "/api/v1/auth/logout",
    "/api/v1/payments/webhook",
}


@app.middleware("http")
async def csrf_middleware(request: Request, call_next):
    """Protege peticiones de escritura autenticadas por cookie.

    Usa double-submit: la cookie csrf_token debe coincidir con la cabecera
    X-CSRF-Token. Los clientes con Bearer no necesitan CSRF.
    """
    if request.method.upper() in _CSRF_SAFE_METHODS:
        return await call_next(request)
    if request.url.path in _CSRF_EXEMPT_PATHS:
        return await call_next(request)
    if request.headers.get("Authorization", "").startswith("Bearer "):
        return await call_next(request)
    if not request.cookies.get("access_token"):
        return await call_next(request)

    cookie_token = request.cookies.get(CSRF_COOKIE_NAME)
    header_token = request.headers.get("X-CSRF-Token")
    if not verify_csrf_token(cookie_token, header_token):
        return JSONResponse(
            status_code=403,
            content={"detail": "CSRF token inválido o ausente"},
        )
    return await call_next(request)


async def _tenant_is_active(tenant_id: int) -> bool:
    from sqlalchemy import select

    from app.core.cache import get_or_set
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


async def _resolve_tenant_from_token(request: Request) -> int | None:
    """Resuelve el tenant: cookie `acting_tenant` (superuser) o claim del JWT."""
    from app.core.security import decode_token

    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else None
    if not token:
        token = request.cookies.get("access_token")
    if not token:
        return None
    try:
        payload = decode_token(token)
    except Exception:
        return None

    # Impersonación: header X-Acting-Tenant o cookie acting_tenant.
    # Solo superuser y fuera de /auth.
    path = request.url.path
    acting = request.headers.get("X-Acting-Tenant")
    if not acting:
        acting = request.cookies.get("acting_tenant")
    if acting and payload.get("role") == "superuser" and path not in _AUTH_PATHS:
        try:
            acting_id = int(acting)
        except (TypeError, ValueError):
            acting_id = None
        if acting_id is not None and await _tenant_is_active(acting_id):
            return acting_id

    tid = payload.get("tenant_id")
    return int(tid) if tid else None


async def _resolve_tenant_from_host(request: Request) -> int | None:
    """Resuelve el tenant por subdominio `{slug}.{ROOT_DOMAIN}` o dominio custom.

    El resultado (incluidos los hosts desconocidos) se cachea para no consultar
    la base de datos en cada petición. La caché se invalida al crear o
    actualizar tenants.
    """
    from sqlalchemy import or_, select

    from app.core.cache import get_or_set
    from app.core.settings import get_settings
    from app.core.valkey import build_key
    from app.models.tenant import Tenant

    settings = get_settings()
    host = (request.headers.get("host") or "").split(":")[0].strip().lower()
    if not host or not settings.root_domain:
        return None

    async def lookup() -> dict:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(Tenant.id).where(
                    or_(Tenant.slug == host, Tenant.domain == host)
                ).limit(1)
            )
            tenant_id = result.scalar_one_or_none()
            if tenant_id is not None:
                return {"tenant_id": int(tenant_id)}
            suffix = "." + settings.root_domain
            if host.endswith(suffix) and len(host) > len(suffix):
                slug = host[: -len(suffix)]
                if slug:
                    result = await session.execute(
                        select(Tenant.id).where(Tenant.slug == slug).limit(1)
                    )
                    tenant_id = result.scalar_one_or_none()
                    if tenant_id is not None:
                        return {"tenant_id": int(tenant_id)}
        return {"tenant_id": None}

    data = await get_or_set(
        build_key("cache", "tenant", "host", host),
        settings.cache_ttl_tenant,
        lookup,
    )
    tenant_id = data.get("tenant_id") if isinstance(data, dict) else None
    return int(tenant_id) if tenant_id is not None else None


@app.middleware("http")
async def tenant_context_middleware(request: Request, call_next):
    """Resuelve el tenant de la petición (JWT → impersonación → host).

    Si no hay tenant, marca el request como tal. Las rutas públicas usan una
    dependencia explícita que resuelve el tenant por defecto; las rutas de
    tenant fallan cerradas en la primera consulta.
    """
    from app.core.tenant import (
        make_missing_tenant_token,
        make_tenant_token,
        reset_tenant_context,
    )

    tenant_id = await _resolve_tenant_from_token(request)
    if tenant_id is None:
        tenant_id = await _resolve_tenant_from_host(request)
    token = (
        make_missing_tenant_token()
        if tenant_id is None
        else make_tenant_token(tenant_id)
    )
    try:
        return await call_next(request)
    finally:
        reset_tenant_context(token)


async def _record_api_error(request: Request, request_id: str, exc: Exception | None, status_code: int) -> None:
    """Persiste en system_logs un error de la API. Silencioso."""
    from app.services.system_log_service import write_system_log

    stack = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)) if exc else None
    await write_system_log(
        level="error",
        source="api",
        event=f"{request.method} {request.url.path}",
        detail=str(exc) if exc else f"HTTP {status_code}",
        stacktrace=stack,
        request_id=request_id,
        path=request.url.path,
        method=request.method,
        status_code=status_code,
    )


@app.middleware("http")
async def request_context_and_errors(request: Request, call_next):
    """Asigna un request_id, propaga el contexto y captura errores 500."""
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    token = request_id_var.set(request_id)
    is_health = request.url.path.rstrip("/").endswith("/health")
    try:
        try:
            response = await call_next(request)
        except Exception as exc:  # noqa: BLE001 — capturamos para registrar y devolver 500
            logger.exception("Error no manejado en %s %s", request.method, request.url.path)
            if not is_health:
                await _record_api_error(request, request_id, exc, status_code=500)
            response = JSONResponse(
                status_code=500,
                content={"detail": "Error interno del servidor", "request_id": request_id},
            )
        else:
            if response.status_code >= 500 and not is_health:
                await _record_api_error(request, request_id, None, status_code=response.status_code)
    finally:
        request_id_var.reset(token)
    response.headers["X-Request-ID"] = request_id
    return response

for endpoint_router in endpoint_routers:
    app.include_router(endpoint_router, prefix=settings.api_v1_prefix)

