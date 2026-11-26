"""Salud del servicio: liveness y readiness.

- ``/health/live``: el proceso responde (no toca dependencias).
- ``/health/ready``: comprueba base de datos, Valkey, RabbitMQ y MinIO.
- ``/health``: alias de liveness (compatibilidad con el despliegue actual).
- ``/health/workers``: ping a los workers de Celery (diagnóstico, no readiness).
"""

import asyncio
import logging
import time
from typing import Annotated, Any, Awaitable, Callable

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import text

from app.core.database import engine
from app.core.settings import get_settings
from app.core.valkey import is_enabled as valkey_enabled
from app.core.valkey import ping_valkey
from app.workers.celery_config import celery_app

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])

_READY_CACHE_SECONDS = 3.0
_ready_cache: dict[str, Any] = {"at": 0.0, "payload": None, "ok": True}


@router.get("/health", summary="Estado del API")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/live", summary="Liveness del API")
async def health_live() -> dict[str, str]:
    return {"status": "ok"}


async def _timed(name: str, fn: Callable[[], Awaitable[None]], timeout: float = 3.0) -> dict:
    started = time.perf_counter()
    try:
        await asyncio.wait_for(fn(), timeout=timeout)
        return {
            "ok": True,
            "detail": "ok",
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        }
    except asyncio.TimeoutError:
        return {
            "ok": False,
            "detail": "timeout",
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        }
    except Exception as exc:  # noqa: BLE001 — el health reporta, no propaga
        logger.warning("Health check '%s' falló: %s", name, exc)
        return {
            "ok": False,
            "detail": exc.__class__.__name__,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        }


async def _check_database() -> None:
    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))


async def _check_rabbitmq() -> None:
    from kombu import Connection

    settings = get_settings()

    def _ping() -> None:
        with Connection(settings.rabbitmq_url, connect_timeout=2) as connection:
            connection.connect()

    await asyncio.to_thread(_ping)


async def _check_minio() -> None:
    from app.utils.minio_client import get_minio_client

    settings = get_settings()

    def _ping() -> None:
        client = get_minio_client(settings)
        client.client.bucket_exists(client.bucket)

    await asyncio.to_thread(_ping)


async def _run_checks() -> tuple[bool, dict]:
    settings = get_settings()

    checks: dict[str, dict] = {}
    required: dict[str, bool] = {"database": True}

    checks["database"] = await _timed("database", _check_database)

    if valkey_enabled():
        checks["valkey"] = await _timed("valkey", _async_ping_valkey)
        required["valkey"] = True
    else:
        checks["valkey"] = {"ok": False, "detail": "not-configured", "latency_ms": 0.0}

    checks["rabbitmq"] = await _timed("rabbitmq", _check_rabbitmq)
    required["rabbitmq"] = bool(settings.rabbitmq_required)

    if settings.minio_access_key and settings.minio_secret_key:
        checks["minio"] = await _timed("minio", _check_minio)
        required["minio"] = True
    else:
        checks["minio"] = {"ok": False, "detail": "not-configured", "latency_ms": 0.0}

    ok = all(
        item["ok"] for name, item in checks.items() if required.get(name, False)
    )
    degraded = any(not item["ok"] and item["detail"] != "not-configured" for item in checks.values())
    payload = {
        "status": "ok" if ok and not degraded else ("degraded" if ok else "error"),
        "environment": settings.environment,
        "checks": checks,
    }
    return ok, payload


async def _async_ping_valkey() -> None:
    if not await ping_valkey():
        raise RuntimeError("Valkey no responde")


@router.get("/health/ready", summary="Readiness (DB, Valkey, RabbitMQ, MinIO)")
async def health_ready(
    fresh: Annotated[bool, Query()] = False,
) -> Any:
    now = time.monotonic()
    if (
        not fresh
        and _ready_cache["payload"] is not None
        and now - float(_ready_cache["at"]) < _READY_CACHE_SECONDS
    ):
        payload = _ready_cache["payload"]
        ok = bool(_ready_cache["ok"])
    else:
        ok, payload = await _run_checks()
        _ready_cache.update({"at": now, "payload": payload, "ok": ok})

    if not ok:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=payload,
        )
    return payload


@router.get("/health/workers", summary="Estado de los workers de Celery")
async def health_workers() -> dict:
    try:
        def _ping():
            inspector = celery_app.control.inspect(timeout=1.0)
            return inspector.ping()

        ping_res = await asyncio.to_thread(_ping)

        if not ping_res:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="No celery workers are responding",
            )

        workers_status = {}
        for worker, status_info in ping_res.items():
            workers_status[worker] = (
                status_info.get("ok", "unknown")
                if isinstance(status_info, dict)
                else "unknown"
            )

        return {"status": "healthy", "workers": workers_status}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Error checking worker health: {str(e)}",
        )
