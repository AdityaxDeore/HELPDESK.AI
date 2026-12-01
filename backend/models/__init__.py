"""
Models package for HelpDesk.AI backend.

This package contains Pydantic request/response models and
data-transfer objects used across API routes and services.

The names here are re-exported from their canonical definitions so
routers can do a single `from backend.models import ...` without
importing the monolith (backend/main.py).
"""

from backend.auth_cookie import LoginBody, SignupBody
from backend.schemas import (
    BugReportAnalysisRequest,
    BugReportAnalysisResponse,
    DuplicateInfo,
    EntityInfo,
    TicketRecord,
    TicketRequest,
    TicketResponse,
    TicketSaveRequest,
    TroubleshootRequest,
    TroubleshootResponse,
)
from backend.schemas import TICKETS_DB

__all__ = [
    "BugReportAnalysisRequest",
    "BugReportAnalysisResponse",
    "DuplicateInfo",
    "EntityInfo",
    "LoginBody",
    "SignupBody",
    "TICKETS_DB",
    "TicketRecord",
    "TicketRequest",
    "TicketResponse",
    "TicketSaveRequest",
    "TroubleshootRequest",
    "TroubleshootResponse",
]
