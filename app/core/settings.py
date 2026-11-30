"""Configuración de la aplicación con pydantic-settings."""

from email.policy import default
from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Variables de entorno tipadas."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Base de datos
    database_url: str | None = Field(default=None, alias="DATABASE_URL")
    postgres_user: str | None = Field(default=None, alias="POSTGRES_USER")
    postgres_password: str | None = Field(default=None, alias="POSTGRES_PASSWORD")
    postgres_db: str | None = Field(default=None, alias="POSTGRES_DB")
    postgres_host: str = Field(default="localhost", alias="POSTGRES_HOST")
    postgres_port: int = Field(default=5432, alias="POSTGRES_PORT")

    # JWT / OAuth2
    secret_key: str = Field(alias="SECRET_KEY")
    algorithm: str = Field(default="HS256", alias="ALGORITHM")
    access_token_expire_minutes: int = Field(
        default=30, alias="ACCESS_TOKEN_EXPIRE_MINUTES"
    )

    # Contraseñas
    bcrypt_rounds: int = Field(default=12, alias="BCRYPT_ROUNDS")

    # Archivos / URLs públicas
    storage_path: str = Field(default="./storage", alias="STORAGE_PATH")
    base_url: str = Field(default="http://localhost:8000", alias="BASE_URL")
    qr_size: int = Field(default=200, alias="QR_SIZE")
    pdf_template_path: str = Field(
        default="./templates/certificate.html", alias="PDF_TEMPLATE_PATH"
    )
    certificate_template_pdf: str = Field(
        default="templates/certificate_template.pdf",
        alias="CERTIFICATE_TEMPLATE_PDF",
    )
    certificate_reference_pdf: str = Field(
        default="templates/certificate_reference.pdf",
        alias="CERTIFICATE_REFERENCE_PDF",
    )
    certificate_revoked_watermark_text: str = Field(
        default="REVOCADO",
        alias="CERTIFICATE_REVOKED_WATERMARK_TEXT",
    )

    # Email (opcional)
    smtp_host: str | None = Field(default=None, alias="SMTP_HOST")
    smtp_port: int | None = Field(default=None, alias="SMTP_PORT")
    smtp_user: str | None = Field(default=None, alias="SMTP_USER")
    smtp_password: str | None = Field(default=None, alias="SMTP_PASSWORD")
    smtp_tls: bool = Field(default=True, alias="SMTP_TLS")
    email_from: str | None = Field(default=None, alias="EMAIL_FROM")

    check_expired_interval_hours: int = Field(
        default=24, alias="CHECK_EXPIRED_INTERVAL_HOURS"
    )

    # MinIO (p. ej. API local vía túnel SSH hacia la VPS)
    minio_endpoint: str = Field(default="127.0.0.1:9000", alias="MINIO_ENDPOINT")
    minio_access_key: str | None = Field(default=None, alias="MINIO_ACCESS_KEY")
    minio_secret_key: str | None = Field(default=None, alias="MINIO_SECRET_KEY")
    minio_bucket: str = Field(default="certify", alias="MINIO_BUCKET")
    minio_path_pdf: str = Field(default="certifications/pdf", alias="MINIO_PATH_PDF")
    minio_path_qr: str = Field(default="certifications/qr", alias="MINIO_PATH_QR")
    minio_path_backup_db: str = Field(
        default="backup/database", alias="MINIO_PATH_BACKUP_DB"
    )
    minio_path_backup_cert: str = Field(
        default="backup/certificates", alias="MINIO_PATH_BACKUP_CERT"
    )
    minio_path_tasks: str = Field(
        default="tasks/files", alias="MINIO_PATH_TASKS"
    )
    minio_path_lesson_files: str = Field(
        default="lessons/files", alias="MINIO_PATH_LESSON_FILES"
    )
    minio_path_task_submissions: str = Field(
        default="tasks/submissions", alias="MINIO_PATH_TASK_SUBMISSIONS"
    )
    minio_path_certificate_template: str = Field(
        default="certificate/template", alias="MINIO_PATH_CERTIFICATE_TEMPLATE"
    )
    minio_path_branding: str = Field(
        default="platform/branding", alias="MINIO_PATH_BRANDING"
    )
    minio_path_course_images: str = Field(
        default="courses/images", alias="MINIO_PATH_COURSE_IMAGES"
    )
    minio_secure: bool = Field(default=False, alias="MINIO_SECURE")
    minio_region: str = Field(default="", alias="MINIO_REGION")
    media_public_base_url: str | None = Field(
        default=None, alias="MEDIA_PUBLIC_BASE_URL"
    )

    environment: Literal["development", "staging", "production"] = Field(
        default="development",
        alias="ENVIRONMENT",
    )
    sentry_dsn: str = Field(default="", alias="SENTRY_DSN")
    sentry_environment: str = Field(default="", alias="SENTRY_ENVIRONMENT")
    sentry_release: str = Field(default="", alias="SENTRY_RELEASE")
    sentry_traces_sample_rate: float = Field(
        default=0.1, alias="SENTRY_TRACES_SAMPLE_RATE"
    )
    turnstile_secret_key: str = Field(default="", alias="TURNSTILE_SECRET_KEY")
    debug: bool = Field(default=False, alias="DEBUG")
    auto_create_tables: bool = Field(default=False, alias="AUTO_CREATE_TABLES")

    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:3000"])

    allowed_hosts: list[str] = Field(default_factory=lambda: ["localhost", "127.0.0.1"], alias="ALLOWED_HOSTS")

    api_v1_prefix: str = Field(default="/api/v1", alias="API_V1_PREFIX")

    project_name: str = Field(default="Formativa", alias="PROJECT_NAME")

    # Superusuario inicial (seed)
    superuser_email: str = Field(default="admin@formativa.local", alias="SUPERUSER_EMAIL")
    superuser_password: str = Field(default="Ch4ng3M3!", alias="SUPERUSER_PASSWORD")
    superuser_name: str = Field(default="Admin", alias="SUPERUSER_NAME")
    superuser_first_last_name: str = Field(
        default="Formativa", alias="SUPERUSER_FIRST_LAST_NAME"
    )
    superuser_identity_type: str = Field(default="CC", alias="SUPERUSER_IDENTITY_TYPE")
    superuser_identity_number: str = Field(
        default="0000000000", alias="SUPERUSER_IDENTITY_NUMBER"
    )
    superuser_phone_number: str = Field(
        default="+570000000000", alias="SUPERUSER_PHONE_NUMBER"
    )

    system_bot_user_email: str = Field(
        default="system@formativa.com", alias="SYSTEM_BOT_USER_EMAIL"
    )
    system_bot_user_name: str = Field(
        default="System", alias="SYSTEM_BOT_USER_NAME"
    )
    system_bot_user_first_last_name: str = Field(
        default="Bot", alias="SYSTEM_BOT_USER_FIRST_LAST_NAME"
    )

    task_max_upload_size_mb: int = Field(
        default=50, alias="TASK_MAX_UPLOAD_SIZE_MB"
    )
    lesson_file_max_upload_size_mb: int = Field(
        default=50, alias="LESSON_FILE_MAX_UPLOAD_SIZE_MB"
    )

    rabbitmq_url: str = Field(
        default="amqp://user:pass@host:5672//", alias="RABBITMQ_URL"
    )
    #: Si es true, /health/ready falla cuando RabbitMQ no responde.
    rabbitmq_required: bool = Field(default=False, alias="RABBITMQ_REQUIRED")

    # Valkey / Redis compartido (rate limiting, caché, locks y revocación JWT).
    # El servicio es compartido por varios proyectos: REDIS_PREFIX namespacea
    # todas las claves con el nombre del proyecto.
    redis_url: str = Field(default="", alias="REDIS_URL")
    redis_prefix: str = Field(default="formativa", alias="REDIS_PREFIX")
    redis_required: bool = Field(default=False, alias="REDIS_REQUIRED")
    redis_max_connections: int = Field(default=20, alias="REDIS_MAX_CONNECTIONS")
    redis_socket_timeout: float = Field(default=1.5, alias="REDIS_SOCKET_TIMEOUT")
    #: Proxies de confianza (IP o CIDR) para leer X-Forwarded-For con seguridad.
    trusted_proxies: list[str] = Field(default_factory=list, alias="TRUSTED_PROXIES")

    # TTL de caché (segundos). 0 desactiva la caché correspondiente.
    cache_ttl_auth: int = Field(default=45, alias="CACHE_TTL_AUTH")
    cache_ttl_tenant: int = Field(default=300, alias="CACHE_TTL_TENANT")
    cache_ttl_tenant_active: int = Field(default=60, alias="CACHE_TTL_TENANT_ACTIVE")
    cache_ttl_settings: int = Field(default=300, alias="CACHE_TTL_SETTINGS")
    cache_ttl_catalog: int = Field(default=120, alias="CACHE_TTL_CATALOG")
    cache_ttl_stats: int = Field(default=45, alias="CACHE_TTL_STATS")
    cache_ttl_report: int = Field(default=300, alias="CACHE_TTL_REPORT")
    cache_ttl_public: int = Field(default=300, alias="CACHE_TTL_PUBLIC")
    cache_ttl_negative: int = Field(default=30, alias="CACHE_TTL_NEGATIVE")
    cache_ttl_monitoring: int = Field(default=10, alias="CACHE_TTL_MONITORING")

    # Multitenancy
    root_domain: str = Field(default="", alias="ROOT_DOMAIN")
    default_tenant_slug: str = Field(default="default", alias="DEFAULT_TENANT_SLUG")
    # Rol de base de datos de la aplicación; se usa en migraciones nuevas para grants.
    app_db_role: str = Field(default="", alias="APP_DB_ROLE")

    # Mercado Pago (compra de cursos)
    mercadopago_access_token: str = Field(default="", alias="MERCADOPAGO_ACCESS_TOKEN")
    mercadopago_public_key: str = Field(default="", alias="MERCADOPAGO_PUBLIC_KEY")
    mercadopago_webhook_secret: str = Field(default="", alias="MERCADOPAGO_WEBHOOK_SECRET")
    # App de marketplace (OAuth por organización).
    mercadopago_client_id: str = Field(default="", alias="MERCADOPAGO_CLIENT_ID")
    mercadopago_client_secret: str = Field(default="", alias="MERCADOPAGO_CLIENT_SECRET")
    mercadopago_auth_base: str = Field(
        default="https://auth.mercadopago.com.co", alias="MERCADOPAGO_AUTH_BASE"
    )
    mercadopago_oauth_redirect_uri: str = Field(
        default="", alias="MERCADOPAGO_OAUTH_REDIRECT_URI"
    )
    payments_enabled: bool = Field(default=False, alias="PAYMENTS_ENABLED")
    payments_currency: str = Field(default="COP", alias="PAYMENTS_CURRENCY")
    # Comisión de la plataforma por venta (split automático de Mercado Pago).
    platform_commission_percent: float = Field(default=0.0, alias="PLATFORM_COMMISSION_PERCENT")
    platform_commission_fixed: str = Field(default="0", alias="PLATFORM_COMMISSION_FIXED")

    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors(cls, v: object) -> object:
        if v is None or v == "":
            return ["http://localhost:3000"]
        if isinstance(v, str):
            s = v.strip()
            if s.startswith("["):
                import json

                return json.loads(s)
            return [p.strip() for p in s.split(",") if p.strip()]
        return v

    @field_validator("allowed_hosts", mode="before")
    @classmethod
    def parse_allowed_hosts(cls, v: object) -> object:
        if v is None or v == "":
            return ["localhost", "127.0.0.1"]
        if isinstance(v, str):
            s = v.strip()
            if s.startswith("["):
                import json

                return json.loads(s)
            return [p.strip() for p in s.split(",") if p.strip()]
        return v

    @field_validator("trusted_proxies", mode="before")
    @classmethod
    def parse_trusted_proxies(cls, v: object) -> object:
        if v is None or v == "":
            return []
        if isinstance(v, str):
            s = v.strip()
            if s.startswith("["):
                import json

                return json.loads(s)
            return [p.strip() for p in s.split(",") if p.strip()]
        return v

    @property
    def cookie_domain(self) -> str | None:
        """Dominio de cookies (SSO entre subdominios) o None (single-host).

        Un dominio de una sola etiqueta (``localhost``, ``testserver``) no es
        válido para el atributo ``Domain`` de una cookie: el navegador la
        descarta y la sesión/impersonación falla en silencio. En ese caso se
        omite el dominio y la cookie queda atada al host.
        """
        domain = (self.root_domain or "").strip()
        if not domain or "." not in domain:
            return None
        return domain

    def get_database_url(self) -> str:
        """URL de conexión (postgresql://...) construida o explícita."""
        if self.database_url:
            return self.database_url
        if (
            self.postgres_user
            and self.postgres_password is not None
            and self.postgres_db
        ):
            return (
                f"postgresql://{self.postgres_user}:{self.postgres_password}"
                f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
            )
        raise ValueError(
            "Defina DATABASE_URL o POSTGRES_USER, POSTGRES_PASSWORD y POSTGRES_DB",
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
