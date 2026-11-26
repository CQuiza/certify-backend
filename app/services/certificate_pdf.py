"""Generación de PDF y QR de certificados, marcas de agua."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime
from pathlib import Path

from app.core.settings import Settings, get_settings
from app.models.certificate import Certificate
from app.models.certificate_type import CertificateType
from app.models.user import User
from app.utils.certificate_editor import (
    CertificateEditor,
    CertificateEditorData,
    apply_revoked_watermark_pdf,
)
from app.utils.helpers import student_display_name
from app.utils.make_qr_code import MakeQRCode
from app.services.tenant_service import tenant_service

logger = logging.getLogger(__name__)

_APP_ROOT = Path(__file__).resolve().parent.parent


def _resolve_under_app(path_str: str) -> Path:
    p = Path(path_str)
    return p if p.is_absolute() else _APP_ROOT / p


_TEMPLATE_OBJECT_NAME = "certificate_template.pdf"


def resolve_certificate_template(settings: Settings) -> Path | bytes:
    """Devuelve la plantilla del certificado en uso.

    Prioridad: plantilla custom en MinIO (si existe); si no, la plantilla
    estática por defecto. Devuelve bytes (custom) o Path (default).
    """
    if settings.minio_access_key and settings.minio_secret_key:
        from app.utils.minio_client import get_minio_client

        try:
            client = get_minio_client(settings)
            prefix = settings.minio_path_certificate_template.strip().strip("/")
            object_name = f"{prefix}/{_TEMPLATE_OBJECT_NAME}" if prefix else _TEMPLATE_OBJECT_NAME
            return client.download_bytes(object_name)
        except Exception:
            logger.debug("No hay plantilla custom en MinIO; usando default.")
    return _resolve_under_app(settings.certificate_template_pdf)


def _issued_date(cert: Certificate) -> datetime:
    t = cert.issued_at
    if t is None:
        return datetime.now(UTC)
    if t.tzinfo is None:
        return t.replace(tzinfo=UTC)
    return t


class CertificatePdfService:
    """Genera PDF y QR de certificados. No sabe que MinIO existe."""

    def generate(
        self,
        student: User,
        certificate_type: CertificateType,
        issued_at: datetime,
        verify_url: str,
        settings: Settings,
        validity_years: int | None = None,
        hours: int | None = None,
    ) -> tuple[bytes, bytes]:
        """Construye PDF + QR y devuelve (pdf_bytes, qr_bytes)."""
        logger.info("Generando PDF — student=%s, ct=%s", student.email, certificate_type.name)
        box = max(4, min(14, settings.qr_size // 20))
        qr_io = MakeQRCode(box_size=box).to_bytesio(verify_url)

        tpl = resolve_certificate_template(settings)
        editor = CertificateEditor(tpl)
        overlay = CertificateEditorData(
            issued_on=issued_at.date(),
            student_full_name=student_display_name(student),
            identity_type=student.identity_type,
            identity_number=student.identity_number,
            certificate_type_kind=certificate_type.type,
            certificate_type_name=certificate_type.name,
            hours=hours if hours is not None else certificate_type.hours,
            validity_years=validity_years,
        )
        pdf_io = editor.build_merged_pdf(overlay, qr_io)
        pdf_bytes = pdf_io.getvalue()
        qr_io.seek(0)
        qr_bytes = qr_io.read()
        logger.info("PDF generado — size=%s, qr_size=%s", len(pdf_bytes), len(qr_bytes))
        return pdf_bytes, qr_bytes

    async def regenerate(self, db, cert: Certificate) -> bytes:
        """Re-genera PDF (bytes) para un certificado existente."""
        logger.info("Regenerando PDF — uid=%s", str(cert.unique_id))
        from app.repositories.certificate_type_repository import (
            certificate_type_repository,
        )
        from app.repositories.user_repository import user_repository

        student = await user_repository.get_by_id(db, cert.user_id)
        ct = await certificate_type_repository.get_by_id(db, cert.certificate_type_id)
        if not student or not ct:
            logger.error("No se puede regenerar PDF — uid=%s: falta student o ct", str(cert.unique_id))
            msg = "No se puede regenerar el PDF: falta estudiante o tipo de certificado."
            raise ValueError(msg)

        settings = get_settings()
        issued_at = _issued_date(cert)
        uid = str(cert.unique_id)
        base = await tenant_service.origin_for_tenant_id(db, student.tenant_id)
        api = settings.api_v1_prefix.rstrip("/")
        verify_url = f"{base}{api}/certificates/view/{uid}"
        hours = cert.hours if cert.hours is not None else ct.hours
        validity_years = None
        if cert.validity_years is not None:
            validity_years = cert.validity_years
        elif ct.validity_type == "years":
            validity_years = ct.validity_value
        pdf_bytes, _ = await asyncio.to_thread(
            self.generate,
            student,
            ct,
            issued_at,
            verify_url,
            settings,
            validity_years=validity_years,
            hours=hours,
        )
        logger.info("PDF regenerado — uid=%s, size=%s", str(cert.unique_id), len(pdf_bytes))
        return pdf_bytes

    @staticmethod
    def apply_watermark(pdf_bytes: bytes, text: str) -> bytes:
        """Aplica texto de marca de agua a un PDF en bytes."""
        return apply_revoked_watermark_pdf(pdf_bytes, watermark_text=text)
