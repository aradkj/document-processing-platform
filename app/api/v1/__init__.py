"""API v1 router base.

This module provides the central APIRouter for version 1 of the platform.
Future domain modules (auth, documents, jobs, etc.) will mount their sub-routers here.
"""

from fastapi import APIRouter

from app.api.v1.admin import router as admin_router
from app.api.v1.ai import ai_search_router
from app.api.v1.ai import router as ai_router
from app.api.v1.auth import router as auth_router
from app.api.v1.documents import router as documents_router
from app.api.v1.folders import router as folders_router
from app.api.v1.processing import router as processing_router
from app.api.v1.shares import audit_router, document_shares_router, public_shares_router
from app.api.v1.tags import router as tags_router

api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(admin_router, prefix="/admin")
api_v1_router.include_router(auth_router, prefix="/auth")
api_v1_router.include_router(documents_router, prefix="/documents")
api_v1_router.include_router(document_shares_router, prefix="/documents")
api_v1_router.include_router(processing_router, prefix="/documents")
api_v1_router.include_router(ai_router, prefix="/documents")
api_v1_router.include_router(ai_search_router, prefix="/ai")
api_v1_router.include_router(folders_router, prefix="/folders")
api_v1_router.include_router(tags_router, prefix="/tags")
api_v1_router.include_router(public_shares_router, prefix="/shares")
api_v1_router.include_router(audit_router, prefix="/audit-events")

__all__ = ["api_v1_router"]
