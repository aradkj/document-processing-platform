"""Database domain models package."""

from app.db.models.ai_execution import AIExecution, AILifecycleStatus, AITaskType
from app.db.models.audit_event import AuditEvent, AuditOutcome
from app.db.models.document import Document, DocumentScanStatus
from app.db.models.document_embedding import DocumentEmbedding
from app.db.models.document_ocr_result import DocumentOCRResult
from app.db.models.document_processing import (
    DocumentProcessing,
    ProcessingLifecycleStatus,
)
from app.db.models.document_search_index import DocumentSearchIndex
from app.db.models.document_share import DocumentShare, SharePermission
from app.db.models.document_tag import DocumentTag
from app.db.models.email_verification_token import EmailVerificationToken
from app.db.models.folder import Folder
from app.db.models.password_reset_token import PasswordResetToken
from app.db.models.permission import Permission
from app.db.models.processing_job import (
    ProcessingJob,
    ProcessingJobStatus,
    ProcessingJobType,
)
from app.db.models.rate_limit_bucket import RateLimitBucket
from app.db.models.refresh_token import RefreshToken
from app.db.models.role import Role
from app.db.models.role_permission import RolePermission
from app.db.models.tag import Tag
from app.db.models.user import User
from app.db.models.user_role import UserRole
from app.db.models.worker_heartbeat import WorkerHeartbeat, WorkerHeartbeatStatus

__all__ = [
    "AIExecution",
    "AILifecycleStatus",
    "AITaskType",
    "AuditEvent",
    "AuditOutcome",
    "Document",
    "DocumentEmbedding",
    "DocumentOCRResult",
    "DocumentProcessing",
    "DocumentScanStatus",
    "DocumentSearchIndex",
    "DocumentShare",
    "DocumentTag",
    "EmailVerificationToken",
    "Folder",
    "PasswordResetToken",
    "Permission",
    "ProcessingJob",
    "ProcessingJobStatus",
    "ProcessingJobType",
    "ProcessingLifecycleStatus",
    "RateLimitBucket",
    "RefreshToken",
    "Role",
    "RolePermission",
    "SharePermission",
    "Tag",
    "User",
    "UserRole",
    "WorkerHeartbeat",
    "WorkerHeartbeatStatus",
]
