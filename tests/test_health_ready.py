"""Readiness: reporta el estado de las dependencias sin exigir las no configuradas."""

from __future__ import annotations


async def test_health_live(client):
    response = await client.get("/api/v1/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_health_ready_reports_checks(client):
    response = await client.get("/api/v1/health/ready", params={"fresh": "true"})
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["checks"]["database"]["ok"] is True
    # Valkey/MinIO no están configurados en la suite: se reportan como tales.
    assert body["checks"]["valkey"]["detail"] == "not-configured"
    assert body["checks"]["minio"]["detail"] == "not-configured"
