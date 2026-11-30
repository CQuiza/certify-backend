"""Esquemas de configuración personalizable de la plataforma."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.models.enums import EmailTemplateKind

_EMAIL_TEMPLATE_KINDS = {k.value for k in EmailTemplateKind}


class BrandingRead(BaseModel):
    """Marca visible: qué se muestra en dashboard/sidebar (autenticado)."""

    organization_name: str | None
    dashboard_message: str
    has_custom_logo: bool
    has_dark_logo: bool = False
    logo_surface: str = "auto"
    logo_is_dark: bool = False
    contact_phone: str | None = None
    contact_email: str | None = None


class PublicBrandingRead(BaseModel):
    """Datos públicos de la organización (sin autenticación)."""

    organization_name: str | None = None
    has_custom_logo: bool = False
    contact_phone: str | None = None
    contact_email: str | None = None


class OrganizationUpdate(BaseModel):
    """Update de organización/marca (superuser)."""

    organization_name: str | None = Field(default=None, max_length=255)
    dashboard_message: str | None = Field(default=None, max_length=5000)
    contact_phone: str | None = Field(default=None, max_length=30)
    contact_email: EmailStr | None = None
    logo_surface: str | None = Field(default=None, pattern="^(auto|none|light)$")


class EmailSettingsRead(BaseModel):
    """Config SMTP expuesta; la contraseña jamás se devuelve."""

    smtp_enabled: bool
    smtp_host: str | None
    smtp_port: int | None
    smtp_user: str | None
    smtp_password_set: bool
    smtp_tls: bool
    email_from: EmailStr | None
    email_from_name: str | None


class EmailSettingsUpdate(BaseModel):
    """Update de SMTP. ``smtp_password`` no vacío = setear; ``clear_smtp_password`` = borrar."""

    smtp_enabled: bool = False
    smtp_host: str | None = Field(default=None, max_length=255)
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_user: str | None = Field(default=None, max_length=255)
    smtp_password: str | None = Field(default=None, max_length=255)
    clear_smtp_password: bool = False
    smtp_tls: bool = True
    email_from: EmailStr | None = None
    email_from_name: str | None = Field(default=None, max_length=255)

    @field_validator("smtp_password")
    @classmethod
    def _strip_password(cls, v: str | None) -> str | None:
        if v is not None:
            v = v.strip()
            return v or None
        return v


class EmailTemplateRead(BaseModel):
    kind: str
    subject: str
    body_html: str
    is_custom: bool

    model_config = ConfigDict(from_attributes=True)


class EmailTemplateUpdate(BaseModel):
    subject: str = Field(..., max_length=255)
    body_html: str = Field(..., max_length=20000)
    is_enabled: bool = True


class EmailTemplatesListRead(BaseModel):
    items: list[EmailTemplateRead]
    placeholders: dict[str, str]


class TestEmailRequest(BaseModel):
    email_to: EmailStr


class PaymentsSettingsRead(BaseModel):
    mercadopago_enabled: bool
    mercadopago_marketplace_user_id: str | None
    is_default_tenant: bool = False
    connected: bool = False
    seller_user_id: str | None = None
    seller_token_expires_at: datetime | None = None
    live_mode: bool | None = None
    oauth_configured: bool = False
    commission_percent: float = 0.0
    commission_fixed: str = "0"
    currency: str = "COP"


class PaymentsSettingsUpdate(BaseModel):
    mercadopago_enabled: bool = False
    mercadopago_marketplace_user_id: str | None = Field(default=None, max_length=50)