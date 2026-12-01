
import logging
import hashlib
import traceback
from typing import Any
from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException
from backend.auth_cookie import get_current_user
from backend.dependencies import supabase, duplicate_service
from backend.schemas import TicketCreateRequest, TicketSaveRequest, TicketUpdateRequest
from backend.sanitization import sanitize_ticket_data
from backend.services.redis_cache import redis_cache

# NOTE (Issue #3212 -> #3380): `TicketRecord` / `TICKETS_DB` previously
# imported from `backend.models` did not exist anywhere in this codebase.
# Issue #3212 temporarily stubbed them locally just to restore importability.
# Issue #3380 replaces that stub entirely: the legacy in-memory endpoints
# below (POST /tickets, PATCH /tickets/{id}) now persist to Supabase via the
# same tested helpers used elsewhere in the app, instead of mutating a
# process-local list that is not thread-safe and is wiped on every restart.
from backend.services.supabase_utils import (
    get_ticket as _supabase_get_ticket,
    create_ticket as _supabase_create_ticket,
    update_ticket as _supabase_update_ticket,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tickets", tags=["tickets"])


def _resolve_user_profile(supabase_client, user_id: str) -> dict:
    """Resolve the authenticated user's profile (tenant + role).

    Mirrors the profile lookup in POST /tickets/save: a missing profile is
    a 404, a lookup failure is a 503 — never silently treated as "no
    tenant". The profile is the only source for company_id and role.

    Uses a bounded list query (.limit(1)) instead of .single(): with the
    declared supabase-py 2.22.4, a zero-row .single() raises APIError
    (PGRST116), which the generic handler below would map to 503 before
    the missing-profile check could run. An empty list is the missing
    profile, unambiguously.
    """
    try:
        profile_res = (
            supabase_client.table("profiles")
            .select("company_id, company, role")
            .eq("id", user_id)
            .limit(1)
            .execute()
        )
        rows = profile_res.data or []
        if not rows:
            raise HTTPException(status_code=404, detail="User profile not found")
        return rows[0]
    except HTTPException:
        raise
    except Exception as profile_error:
        user_hash = hashlib.sha256(str(user_id).encode()).hexdigest()[:8]
        logger.error(f"Tenant resolution error for user {user_hash}: {profile_error}")
        raise HTTPException(status_code=503, detail="Failed to resolve tenant linkage") from profile_error


def _invalidate_ticket_list_cache(company_id: str | None) -> None:
    """Drop cached ticket-list responses after a ticket changes.

    Best-effort only: cache failures must never fail the update itself,
    so every call is wrapped in try/except.
    """
    try:
        redis_cache.delete_json(f"helpdesk:tickets:list:{company_id or 'all'}")
        if company_id:
            redis_cache.delete_json("helpdesk:tickets:list:all")
    except Exception as cache_error:
        logger.warning(f"Ticket list cache invalidation failed: {cache_error}")


def _rollback_ticket_insert(ticket_id, log) -> bool:
    """
    Compensating rollback (Issue #3212): supabase-py has no native multi-table
    transaction support, so a failure in a step AFTER the initial `tickets`
    row insert (categorization/duplicate indexing, or the initial system
    message) must be compensated for manually, or the ticket row is left as
    an orphaned, inconsistent record with no messages/indexing.
    """
    try:
        supabase.table("tickets").delete().eq("id", ticket_id).execute()
        log.warning(f"Rolled back ticket insert for ticket_id={ticket_id} after downstream failure.")
        return True
    except Exception as rollback_error:
        log.error(f"CRITICAL: Failed to roll back orphaned ticket_id={ticket_id}: {rollback_error}")
        return False
@router.get("")
async def get_tickets(company_id: str | None = None, user: dict = Depends(get_current_user)):
    """Fetch persistent tickets from Supabase."""
    if not supabase:
        raise HTTPException(status_code=500, detail="Database connection not initialized")

    cache_key = f"helpdesk:tickets:list:{company_id or 'all'}"
    if redis_cache.available:
        cached_data = redis_cache.get_json(cache_key)
        if cached_data is not None:
            return cached_data

    query = supabase.table("tickets").select("*").order("created_at", desc=True)
    if company_id:
        query = query.eq("company_id", company_id)
        
    res = query.execute()
    data = res.data
    
    if redis_cache.available:
        redis_cache.set_json(cache_key, data, ttl=300)
        
    return data

@router.post("/save")
async def save_ticket(request_body: TicketSaveRequest, user: dict = Depends(get_current_user)):
    """
    OFFICIAL PERSISTENCE: Saves the analyzed ticket to Supabase.
    This is called AFTER the user confirms the analysis results.
    """
    if not supabase:
        raise HTTPException(status_code=500, detail="Supabase connection not initialized.")

    logger = logging.getLogger(__name__)
    try:
        final_data = sanitize_ticket_data(request_body.dict())

        # Resolve tenant linkage from user profile with authorization validation.
        profile = {}
        if request_body.user_id:
            try:
                profile_res = (
                    supabase.table("profiles")
                    .select("company_id, company")
                    .eq("id", request_body.user_id)
                    .single()
                    .execute()
                )
                profile = profile_res.data or {}
                if not profile:
                    raise HTTPException(status_code=404, detail="User profile not found")
            except HTTPException:
                raise
            except Exception as profile_error:
                user_hash = hashlib.sha256(str(request_body.user_id).encode()).hexdigest()[:8]
                logger.error(f"Tenant resolution error for user {user_hash}: {profile_error}")
                raise HTTPException(status_code=503, detail="Failed to resolve tenant linkage") from profile_error

        # Validate tenant consistency and authorization.
        profile_company_id = profile.get("company_id")
        if final_data.get("company_id"):
            # User provided company_id: verify it matches their profile.
            if profile_company_id and final_data["company_id"] != profile_company_id:
                user_hash = hashlib.sha256(str(request_body.user_id).encode()).hexdigest()[:8]
                logger.warning(f"Tenant mismatch: user {user_hash} attempted {final_data['company_id']}, assigned to {profile_company_id}")
                raise HTTPException(status_code=403, detail="User not authorized for this tenant")
        elif profile_company_id:
            # Backfill company_id from profile.
            final_data["company_id"] = profile_company_id
        elif request_body.user_id:
            # User has no tenant assignment.
            raise HTTPException(status_code=400, detail="User has no tenant assignment")

        # Backfill company name if missing.
        if not final_data.get("company") and profile.get("company"):
            final_data["company"] = profile["company"]

        user_hash = hashlib.sha256(str(request_body.user_id).encode()).hexdigest()[:8]
        logger.info(f"Tenant linkage: user_hash={user_hash}, company_id={final_data.get('company_id')}")


        # ── Jaccard keyword duplicate gate (Issue #3228) ────────────────
        # Fast pre-filter: check for near-duplicate submissions using
        # keyword-based Jaccard similarity within a 24-hour window.
        try:
            from backend.services.jaccard_duplicate_filter import jaccard_filter
            dup_text = (
                (request_body.description or "").strip()
                + " "
                + (request_body.subject or "").strip()
            ).strip()
            if dup_text:
                dup_check = jaccard_filter.check_duplicate(dup_text)
                if dup_check.get("is_duplicate"):
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "message": "Duplicate ticket detected",
                            "duplicate_ticket_id": dup_check["duplicate_ticket_id"],
                            "similarity": dup_check["similarity"],
                        },
                    )
        except HTTPException:
            raise
        except Exception as jf_err:
            logger.warning(f"Jaccard filter check skipped: {jf_err}")
        # ── End Jaccard gate ──────────────────────────────────────────

        res = supabase.table("tickets").insert(final_data).execute()
        
        if not res.data:
            raise Exception("Failed to insert ticket into database.")
            
        ticket_id = res.data[0]["id"]

        # Everything below this point has already written the `tickets` row.
        # Issue #3212: if any of these subsequent steps fail, that row must
        # be rolled back (deleted) rather than left as an orphaned record
        # with no categorization index and no initial message.
        try:
            duplicate_indexed = True
            duplicate_index_warning = None
            description_text = (request_body.description or "").strip()
            subject_text = (request_body.subject or "").strip()
            duplicate_text = description_text or subject_text
            if duplicate_text:
                duplicate_service.add_ticket(str(ticket_id), duplicate_text)
                try:
                    from backend.services.jaccard_duplicate_filter import jaccard_filter
                    jaccard_filter.add_ticket(str(ticket_id), duplicate_text)
                except Exception as jf_add_err:
                    # Auxiliary/secondary duplicate signal - soft-fail on its own,
                    # unlike the primary duplicate_service call above.
                    logger.warning(f"Failed to add ticket to Jaccard filter: {jf_add_err}")
            else:
                duplicate_indexed = False
                duplicate_index_warning = "Duplicate index update skipped: no description or subject text was provided."
                print(f"[WARNING] {duplicate_index_warning}")

            # Add initial system diagnostic message
            msg = "Our Neural Engine has successfully triaged your issue and routed it to the designated team."
            if final_data["auto_resolve"]:
                msg = "AI Auto-Resolution active: A verified solution has been identified. Please review the attached resolution steps."

            supabase.table("ticket_messages").insert({
                "ticket_id": ticket_id,
                "sender_id": "00000000-0000-0000-0000-000000000000", # System ID
                "sender_name": "AI Assistant",
                "sender_role": "admin",
                "message": msg
            }).execute()

        except Exception as post_insert_error:
            logger.error(f"Post-insert step failed for ticket_id={ticket_id}: {post_insert_error}")
            _rollback_ticket_insert(ticket_id, logger)
            raise HTTPException(
                status_code=500,
                detail="Failed to fully create ticket; the operation was rolled back. Please try again."
            ) from post_insert_error

        response = {"status": "success", "ticket_id": ticket_id, "duplicate_indexed": duplicate_indexed}
        if duplicate_index_warning:
            response["duplicate_index_warning"] = duplicate_index_warning
        return response

    except HTTPException:
        raise
    except Exception as e:
        traceback.print_exc()
        logger.error("Failed to create ticket", exc_info=e)
        raise HTTPException(status_code=500, detail="Failed to create ticket. Please try again later.")

@router.get("/{ticket_id}")
async def get_ticket_by_id(ticket_id: str, user: dict = Depends(get_current_user)) -> dict[str, Any]:
    """Fetch single persistent ticket, enforcing tenant isolation.

    A ticket from another tenant is a 403, not a 404, so cross-tenant
    access is explicit. (The tenant check lives here because the test
    suite for this router expects it; POST/PATCH below use the same rule.)
    """
    if not supabase:
        raise HTTPException(status_code=500, detail="Database connection not initialized")

    ticket = _supabase_get_ticket(supabase, ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    user_id = user.get("id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")
    profile = _resolve_user_profile(supabase, user_id)
    # profiles.company_id and tickets.company_id are both nullable, so a
    # missing tenant on either side must be a 403 — None == None would
    # otherwise grant access to a tenantless ticket.
    tenant_id = profile.get("company_id")
    if not tenant_id or ticket.get("company_id") != tenant_id:
        raise HTTPException(status_code=403, detail="User not authorized for this tenant")
    return ticket


@router.post("")
async def create_ticket(request: TicketCreateRequest, user: dict = Depends(get_current_user)) -> dict[str, Any]:
    """
    Persist a new ticket (Issue #3380, strict validation in #4186).

    Previously appended to an in-memory `TICKETS_DB` list - not thread-safe,
    and every ticket created through this endpoint was silently lost on the
    next restart/redeploy. Now delegates to the same tested Supabase
    persistence layer (backend.services.supabase_utils) used elsewhere.

    The request body is a strict Pydantic model: unknown fields are
    rejected with 422, and ownership/tenant fields (user_id, company_id,
    company) cannot be sent by the client at all — they are forced from
    the authenticated user and their profile, exactly like POST
    /tickets/save. Field names match the actual `tickets` table columns.
    """
    if not supabase:
        raise HTTPException(status_code=500, detail="Database connection not initialized")

    user_id = user.get("id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")
    profile = _resolve_user_profile(supabase, user_id)
    profile_company_id = profile.get("company_id")
    if not profile_company_id:
        raise HTTPException(status_code=400, detail="User has no tenant assignment")

    payload = request.model_dump()
    payload["user_id"] = user_id
    payload["company_id"] = profile_company_id
    if profile.get("company"):
        payload["company"] = profile["company"]

    sanitized = sanitize_ticket_data(payload)
    created = _supabase_create_ticket(supabase, sanitized)
    if not created:
        raise HTTPException(status_code=500, detail="Failed to create ticket.")
    return created


@router.patch("/{ticket_id}")
async def update_ticket(ticket_id: str, request: TicketUpdateRequest, user: dict = Depends(get_current_user)) -> dict[str, Any]:
    """
    Partially update a ticket's fields (Issue #3380, strict validation
    and authorization in #4186).

    Previously mutated an in-memory `TICKETS_DB` list - now persists via
    Supabase directly, matching the real `tickets` table used everywhere
    else in the app.

    Only the whitelisted fields in TicketUpdateRequest can be updated;
    anything else (id, created_at, user_id, company_id, assigned_team,
    ...) is rejected with 422. Checks run in this order: 422 validation
    (by FastAPI, before this handler), 404 ticket, 404/503 profile,
    403 tenant, 403 owner/admin (same-company admins may update any
    ticket in their tenant; other users only their own).
    """
    if not supabase:
        raise HTTPException(status_code=500, detail="Database connection not initialized")

    ticket = _supabase_get_ticket(supabase, ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    user_id = user.get("id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")
    profile = _resolve_user_profile(supabase, user_id)
    # profiles.company_id and tickets.company_id are both nullable, so a
    # missing tenant on either side must be a 403 — None == None would
    # otherwise grant access to a tenantless ticket.
    tenant_id = profile.get("company_id")
    if not tenant_id or ticket.get("company_id") != tenant_id:
        raise HTTPException(status_code=403, detail="User not authorized for this tenant")

    role = str(profile.get("role") or "").lower()
    ticket_owner = ticket.get("user_id") or ticket.get("owner_id")
    if role != "admin" and ticket_owner != user_id:
        raise HTTPException(status_code=403, detail="User not authorized to update this ticket")

    sanitized_updates = sanitize_ticket_data(request.model_dump(exclude_unset=True))
    updated = _supabase_update_ticket(supabase, ticket_id, sanitized_updates)
    if not updated:
        raise HTTPException(status_code=404, detail="Ticket not found")
    _invalidate_ticket_list_cache(ticket.get("company_id"))
    return updated

