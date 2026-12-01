from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Optional, List, Dict, Any
class TicketRequest(BaseModel):
    text: str
    image_base64: str = ""
    image_text: str = "" # Keep for backward compatibility
    user_id: str | None = None
    company: str | None = None
    image_url: str | None = None
    confidence_threshold: float = 0.20
    duplicate_sensitivity: float = 0.85

class TicketSaveRequest(BaseModel):
    user_id: str
    subject: str
    description: str
    category: str
    subcategory: str
    priority: str
    assigned_team: str
    status: str
    auto_resolve: bool
    is_duplicate: bool
    confidence: float
    image_url: str | None = None
    company: str | None = None
    company_id: str | None = None
    sla_breach_at: str
    metadata: dict
    entities: list = []
    solution_steps: list = []
    ocr_text: str = ""
    needs_review: bool = False
    routing_confidence: float


# ─── Ticket create/update schemas (issue #4186) ────────────────────────────
# POST /tickets and PATCH /tickets/{id} previously took raw dicts with no
# validation and no tenant checks. These strict models replace them.
# `extra="forbid"` rejects any field not listed here, so clients cannot
# smuggle immutable/ownership fields (id, created_at, user_id, company_id,
# company, owner_id, assigned_team, ...) into either endpoint.
# Deliberately NO Literal enums for status/priority: no closed value set
# was verified against the frontend or the DB, so plain str with length
# bounds is used instead of hard-coding a list that could reject valid
# values.
class TicketCreateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    subject: str = Field(min_length=1, max_length=500)
    description: str = Field(min_length=1, max_length=10000)
    category: str = Field(min_length=1, max_length=100)
    subcategory: str = Field(min_length=1, max_length=100)
    priority: str = Field(min_length=1, max_length=32)
    assigned_team: str = Field(min_length=1, max_length=100)
    status: str = Field(default="open", min_length=1, max_length=32)
    auto_resolve: bool = False
    needs_review: bool = False
    image_url: str | None = Field(default=None, max_length=2048)
    metadata: dict = Field(default_factory=dict)


class TicketUpdateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    subject: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = Field(default=None, min_length=1, max_length=10000)
    category: str | None = Field(default=None, min_length=1, max_length=100)
    subcategory: str | None = Field(default=None, min_length=1, max_length=100)
    priority: str | None = Field(default=None, min_length=1, max_length=32)
    status: str | None = Field(default=None, min_length=1, max_length=32)
    auto_resolve: bool | None = None
    needs_review: bool | None = None

    @model_validator(mode="after")
    def _require_at_least_one_field(self) -> "TicketUpdateRequest":
        # status and priority are NOT NULL columns: an explicitly supplied
        # null would reach the DB, fail, and surface as a misleading 404
        # ("Ticket not found" for an existing ticket) via the update
        # helper's empty-dict return. Omitted fields are fine — they keep
        # their current values and never appear in model_fields_set.
        for name in ("status", "priority"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} must not be null")
        if not self.model_fields_set:
            raise ValueError("At least one field must be provided for update")
        return self


class DuplicateInfo(BaseModel):
    is_duplicate: bool
    duplicate_ticket_id: str | None = None
    similarity: float = 0.0


class EntityInfo(BaseModel):
    text: str
    label: str
    confidence: float


class TicketResponse(BaseModel):
    id: str | int | None = None
    ticket_id: str | None = None
    summary: str
    category: str
    subcategory: str
    priority: str
    auto_resolve: bool
    assigned_team: str
    entities: list[EntityInfo]
    duplicate_ticket: DuplicateInfo
    confidence: float
    needs_review: bool = False
    reasoning: str = ""
    decision_factors: list[str] = []
    image_description: str = ""
    ocr_text: str = ""
    image_url: str | None = None
    highlights: list[str] = []
    timeline: dict = {} # Map of step_name: timestamp
    env_metadata: dict = {} # IP, Hostname, Browser/OS
    sla_breach_at: str | None = None
    version: str = "2.1.0-Neural-Diagnostic"
    rag_suggestions: list = []
    rag_recommendations: list = []
    # Translation fields
    detected_language: str | None = None
    original_text: str | None = None
    translated_text: str | None = None
    translation_confidence: float | None = None


# ─── AI troubleshooting / bug-report schemas ───────────────────────────────
# Canonical definitions (moved here from backend/main.py so the routers can
# share them via backend.models without importing the monolith).
class TroubleshootRequest(BaseModel):
    text: str
    category: str
    history: list[dict] = Field(default_factory=list)


class TroubleshootResponse(BaseModel):
    step_text: str
    options: list[str]
    is_final: bool


class BugReportAnalysisRequest(BaseModel):
    bug_title: str
    description: str
    steps_to_reproduce: str = ""
    console_errors: list[str] = Field(default_factory=list)


class BugReportAnalysisResponse(BaseModel):
    probable_cause: str


# ─── Health / readiness schemas ────────────────────────────────────────────
# Canonical definitions (moved here from backend/main.py so the health router
# can share them via backend.schemas without importing the monolith).
class HealthResponse(BaseModel):
    status: str
    classifier_loaded: bool
    ner_loaded: bool


class ReadinessResponse(BaseModel):
    status: str
    checks: dict[str, bool]


# ─── Profile update schema (closes #2894) ──────────────────────────────────
# `extra="forbid"` rejects unknown fields, so a client cannot smuggle
# `role`, `status`, `company_id`, `email`, etc. into the PATCH body.
# Fields are all Optional so PATCH can update a subset; the handler uses
# `exclude_unset=True` to only persist what was actually sent.
class ProfileUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    full_name: Optional[str] = Field(default=None, max_length=200)
    avatar_url: Optional[str] = Field(default=None, max_length=2048)
    bio: Optional[str] = Field(default=None, max_length=1000)
    phone: Optional[str] = Field(default=None, max_length=32)
    timezone: Optional[str] = Field(default=None, max_length=64)
    locale: Optional[str] = Field(default=None, max_length=16)

    @field_validator("avatar_url")
    @classmethod
    def _validate_avatar_url(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = v.strip()
        if not v:
            return None
        if not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("avatar_url must be an http(s) URL")
        return v


class TicketRecord(BaseModel):
    ticket_id: str
    owner_id: str
    company_id: str | None = None
    subject: str
    description: str
    category: str
    subcategory: str
    priority: str
    assigned_team: str
    status: str
    auto_resolve: bool
    is_duplicate: bool
    confidence: float
    sla_breach_at: str
    routing_confidence: float
    metadata: dict = {}


TICKETS_DB: list[TicketRecord] = []

