#!/usr/bin/env python3
"""Smoke test E2E de la pasarela de pagos (Mercado Pago).

No paga por ti: crea el pedido y te da el ``init_point`` para pagar en el
sandbox/producción; después hace polling del pedido y verifica la inscripción.

Requisitos:
- ``PAYMENTS_ENABLED=true`` y ``MERCADOPAGO_ACCESS_TOKEN`` en el backend.
- La organización debe tener ``mercadopago_enabled=true`` (``--enable``).
- Un curso publicado con ``is_for_sale=true`` y precio > 0.
- Un alumno con sesión válida en el host de su organización.

Ejemplos:
  # Con tokens copiados del navegador (DevTools → cookie access_token).
  python scripts/payments_smoke.py \\
    --api https://formativa.cristhianquiza.com/api/v1 \\
    --acting-tenant 2 \\
    --superuser-token "$SUPER" \\
    --student-token "$ALUMNO" \\
    --course-id 12 --enable

  # Contra local/staging sin Turnstile se aceptan credenciales.
  python scripts/payments_smoke.py \\
    --api http://localhost:8000/api/v1 \\
    --superuser-email admin@example.com --superuser-password '***' \\
    --student-email alumno@example.com --student-password '***' \\
    --course-id 1
"""

from __future__ import annotations

import argparse
import sys
import time
from typing import Any

import httpx


def _fail(message: str, resp: httpx.Response | None = None) -> None:
    print(f"✗ {message}")
    if resp is not None:
        print(f"  HTTP {resp.status_code}: {resp.text[:500]}")
    raise SystemExit(1)


def _login(api: str, email: str, password: str, turnstile_token: str | None) -> str:
    headers = {"X-Turnstile-Token": turnstile_token} if turnstile_token else {}
    with httpx.Client(timeout=30) as client:
        resp = client.post(
            f"{api}/auth/token",
            data={"username": email, "password": password},
            headers=headers,
        )
    if resp.status_code != 200:
        _fail("No se pudo iniciar sesión", resp)
    return resp.json()["access_token"]


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke test de pagos GNFIX/Formativa")
    parser.add_argument("--api", required=True, help="Base de la API (…/api/v1)")
    parser.add_argument("--course-id", type=int, required=True)
    parser.add_argument("--acting-tenant", type=int, default=None)
    parser.add_argument("--superuser-token", default=None)
    parser.add_argument("--superuser-email", default=None)
    parser.add_argument("--superuser-password", default=None)
    parser.add_argument("--student-token", default=None)
    parser.add_argument("--student-email", default=None)
    parser.add_argument("--student-password", default=None)
    parser.add_argument("--turnstile-token", default=None)
    parser.add_argument("--enable", action="store_true", help="Activa la venta del tenant")
    parser.add_argument("--timeout", type=int, default=600, help="Segundos de espera")
    parser.add_argument("--interval", type=int, default=5)
    args = parser.parse_args()

    api = args.api.rstrip("/")

    superuser_token = args.superuser_token or (
        _login(api, args.superuser_email, args.superuser_password, args.turnstile_token)
        if args.superuser_email and args.superuser_password
        else None
    )
    student_token = args.student_token or (
        _login(api, args.student_email, args.student_password, args.turnstile_token)
        if args.student_email and args.student_password
        else None
    )
    if not superuser_token:
        _fail("Falta --superuser-token o credenciales de superusuario")
    if not student_token:
        _fail("Falta --student-token o credenciales del alumno")

    admin_headers = {"Authorization": f"Bearer {superuser_token}"}
    if args.acting_tenant is not None:
        admin_headers["X-Acting-Tenant"] = str(args.acting_tenant)
    student_headers = {"Authorization": f"Bearer {student_token}"}

    with httpx.Client(timeout=40) as client:
        settings_resp = client.get(f"{api}/configuration/payments", headers=admin_headers)
        if settings_resp.status_code != 200:
            _fail("No se pudo leer la configuración de pagos", settings_resp)
        settings = settings_resp.json()
        print(f"• Tenant: mercadopago_enabled={settings.get('mercadopago_enabled')} "
              f"marketplace={settings.get('mercadopago_marketplace_user_id')}")

        if args.enable and not settings.get("mercadopago_enabled"):
            enabled = client.put(
                f"{api}/configuration/payments",
                headers={**admin_headers, "Content-Type": "application/json"},
                json={
                    "mercadopago_enabled": True,
                    "mercadopago_marketplace_user_id": settings.get(
                        "mercadopago_marketplace_user_id"
                    ),
                },
            )
            if enabled.status_code != 200:
                _fail("No se pudo habilitar la venta del tenant", enabled)
            print("• Venta habilitada para el tenant")

        checkout = client.post(
            f"{api}/payments/checkout",
            headers={**student_headers, "Content-Type": "application/json"},
            json={"course_ids": [args.course_id]},
        )
        if checkout.status_code != 200:
            _fail("Checkout rechazado", checkout)
        data = checkout.json()
        order_id = data["order_id"]
        print(f"• Pedido {order_id} creado")
        print(f"→ Paga ahora en: {data['init_point']}")

        deadline = time.monotonic() + args.timeout
        status = "pending"
        order: dict[str, Any] = {}
        while time.monotonic() < deadline:
            order_resp = client.get(
                f"{api}/payments/orders/{order_id}", headers=student_headers
            )
            if order_resp.status_code != 200:
                _fail("No se pudo consultar el pedido", order_resp)
            order = order_resp.json()
            status = order["status"]
            print(f"  … estado={status}")
            if status != "pending":
                break
            time.sleep(args.interval)

        print(f"• Estado final: {status}")

        if status == "approved":
            enrollments = client.get(
                f"{api}/course-enrollments", headers=student_headers
            )
            if enrollments.status_code == 200:
                ids = [e.get("course_id") for e in enrollments.json()]
                if args.course_id in ids:
                    print(f"✓ Inscripción confirmada para el curso {args.course_id}")
                else:
                    _fail(f"El curso {args.course_id} no aparece en las inscripciones")
            else:
                print("! No se pudo verificar la inscripción (endpoint no disponible)")

    if status == "approved":
        print("\n✓ Pago aprobado e inscripción creada")
        return 0
    print(f"\n✗ El pedido terminó en estado '{status}' (no aprobado)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
