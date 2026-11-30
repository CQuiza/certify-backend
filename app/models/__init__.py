"""Modelos ORM — importar para registrar metadatos."""

from app.core.database import Base
from app.models.assessment_option import AssessmentOption
from app.models.assessment_question import AssessmentQuestion
from app.models.certificate import Certificate
from app.models.certificate_audit import CertificateAudit
from app.models.certificate_type import CertificateType
from app.models.course import Course, CourseEnrollment
from app.models.email_audit import EmailAudit
from app.models.email_template import EmailTemplate
from app.models.enums import (
    CertificateAuditAction,
    CertificateStatus,
    CertificateTypeKind,
    CourseStatus,
    EmailTemplateKind,
    IdentityType,
    UserRole,
    ValidityUnit,
    WorkerStatus,
)
from app.models.lesson_file import LessonFile
from app.models.lesson_task import LessonTask
from app.models.task_submission import TaskSubmission
from app.models.lesson import Lesson
from app.models.module import Module
from app.models.module_assessment import ModuleAssessment
from app.models.pending_certificate import PendingCertificate
from app.models.platform_settings import PlatformSettings
from app.models.payment import CourseOrder, CourseOrderItem
from app.models.payment_webhook_event import PaymentWebhookEvent
from app.models.progress import UserProgress
from app.models.refresh_session import RefreshSession
from app.models.security_audit import SecurityAudit
from app.models.system_log import SystemLog
from app.models.tenant import Tenant
from app.models.tenant_config_grant import TenantConfigGrant
from app.models.tenant_notification import TenantNotification
from app.models.tenant_payment import TenantPayment
from app.models.user import User
from app.models.user_assessment_attempt import UserAssessmentAnswer, UserAssessmentAttempt
from app.models.user_audit import UserAudit
from app.models.user_consent import UserConsent
from app.models.worker_audit import WorkerAudit

__all__ = [
    "AssessmentOption",
    "AssessmentQuestion",
    "Base",
    "Certificate",
    "CertificateAudit",
    "CertificateType",
    "CertificateAuditAction",
    "CertificateStatus",
    "CertificateTypeKind",
    "Course",
    "CourseEnrollment",
    "CourseOrder",
    "CourseOrderItem",
    "CourseStatus",
    "EmailAudit",
    "EmailTemplate",
    "EmailTemplateKind",
    "IdentityType",
    "Lesson",
    "LessonFile",
    "LessonTask",
    "TaskSubmission",
    "Module",
    "ModuleAssessment",
    "PaymentWebhookEvent",
    "PendingCertificate",
    "PlatformSettings",
    "RefreshSession",
    "SecurityAudit",
    "SystemLog",
    "Tenant",
    "TenantConfigGrant",
    "TenantNotification",
    "User",
    "UserAssessmentAnswer",
    "UserAssessmentAttempt",
    "UserAudit",
    "UserConsent",
    "UserProgress",
    "UserRole",
    "ValidityUnit",
    "WorkerAudit",
    "WorkerStatus",
]
