"""
Tests for ticket endpoints authentication and tenant isolation.
Covers: GET /tickets, POST /tickets/save, GET /tickets/{ticket_id},
        POST /tickets, PATCH /tickets/{ticket_id},
        GET /tickets/{ticket_id}/audit_logs
"""
import pytest
from unittest.mock import patch, MagicMock

# Mock supabase before importing main
import main
main.supabase = MagicMock()

from main import app, get_current_user
from fastapi.testclient import TestClient
from backend.csrf import CSRF_COOKIE_NAME, generate_csrf_token
from backend.routers import tickets as tickets_router

client = TestClient(app)

# The app enables CSRFTokenMiddleware for all non-safe methods, so every
# POST/PATCH in this file must send a matching csrf cookie + header or it
# fails with 403 before reaching the endpoint under test.
_CSRF_TOKEN = generate_csrf_token()
client.cookies.set(CSRF_COOKIE_NAME, _CSRF_TOKEN)
CSRF_HEADERS = {"X-CSRF-Token": _CSRF_TOKEN}
AUTH_HEADERS = {"Authorization": "Bearer test-token", "X-CSRF-Token": _CSRF_TOKEN}

# Mock user data
MOCK_USER = {
    "id": "test-user-id-123",
    "email": "test@example.com",
    "user_metadata": {
        "company_id": "test-company-id",
        "company": "Test Company",
        "role": "admin"
    }
}

MOCK_TICKET = {
    "id": "ticket-123",
    "ticket_id": "TKT-001",
    "subject": "Test Issue",
    "description": "Test description",
    "company_id": "test-company-id",
    "user_id": "test-user-id-123",
    "owner_id": "test-user-id-123",
    "status": "open",
    "created_at": "2026-06-01T00:00:00Z"
}


class MockChain:
    def __init__(self, table_name, profile_data, ticket_data, audit_logs_data, other_data):
        self.table_name = table_name
        self.profile_data = profile_data
        self.ticket_data = ticket_data
        self.audit_logs_data = audit_logs_data
        self.other_data = other_data
        self.is_single = False
        
        self.insert = MagicMock(return_value=self)
        self.update = MagicMock(return_value=self)
        self.select = MagicMock(return_value=self)
        self.eq = MagicMock(return_value=self)
        self.order = MagicMock(return_value=self)
        self.limit = MagicMock(return_value=self)
        self.offset = MagicMock(return_value=self)
        self.single = MagicMock(side_effect=self._single_side_effect)
        
    def _single_side_effect(self, *args, **kwargs):
        self.is_single = True
        return self
        
    def execute(self, *args, **kwargs):
        mock_res = MagicMock()
        if self.table_name == "profiles":
            # .single() callers (save_ticket) expect a dict; .limit(1)
            # callers (_resolve_user_profile) expect a list. Mirror the
            # real client: unwrap after .single(), wrap after .limit(1).
            # An empty dict is zero rows on either path.
            data = self.profile_data
            if self.is_single:
                if isinstance(data, list):
                    data = data[0] if data else {}
                elif isinstance(data, dict):
                    data = data if data else {}
            elif isinstance(data, dict):
                data = [data] if data else []
        elif self.table_name == "tickets":
            data = self.ticket_data
            if self.is_single and isinstance(data, list):
                data = data[0] if data else {}
            elif not self.is_single and isinstance(data, dict):
                data = [data]
        elif self.table_name == "audit_logs":
            data = self.audit_logs_data
        else:
            data = self.other_data
        mock_res.data = data
        return mock_res


def make_mock_supabase(profile_data=None, ticket_data=None, audit_logs_data=None, other_data=None):
    mock_client = MagicMock()
    chains = {}
    
    def table_side_effect(table_name):
        chain = MockChain(table_name, profile_data, ticket_data, audit_logs_data, other_data)
        chains[table_name] = chain
        return chain
        
    mock_client.table.side_effect = table_side_effect
    mock_client.chains = chains
    return mock_client


def mock_get_current_user():
    return MOCK_USER


@pytest.fixture(autouse=True)
def setup_dependency_override():
    """Override FastAPI dependency for all tests."""
    app.dependency_overrides[get_current_user] = mock_get_current_user
    yield
    app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture(autouse=True)
def setup_global_supabase_mock():
    """Globally mock the router's supabase client for every test.

    The ticket endpoints read `supabase` from backend.routers.tickets
    (bound at import from backend.dependencies), NOT from main.supabase,
    so the mock must be installed on the router module to take effect.
    """
    original_supabase = tickets_router.supabase
    tickets_router.supabase = make_mock_supabase(
        profile_data={"id": "test-user-id-123", "company_id": "test-company-id", "role": "admin"},
        ticket_data=MOCK_TICKET
    )
    yield tickets_router.supabase
    tickets_router.supabase = original_supabase


class TestGetTickets:
    """Tests for GET /tickets endpoint."""

    def test_get_tickets_requires_auth(self):
        """Test that /tickets requires authentication."""
        app.dependency_overrides.pop(get_current_user, None)
        response = client.get("/tickets")
        assert response.status_code == 401

    @patch("backend.routers.tickets.supabase")
    def test_get_tickets_with_auth(self, mock_supabase):
        """Test that /tickets returns tickets for authenticated user."""
        mock_client = make_mock_supabase(
            profile_data={"id": "test-user-id-123", "company_id": "test-company-id", "role": "admin"},
            ticket_data=[MOCK_TICKET]
        )
        mock_supabase.table.side_effect = mock_client.table.side_effect

        response = client.get("/tickets", headers=AUTH_HEADERS)
        assert response.status_code == 200
        assert len(response.json()) == 1
        assert response.json()[0]["id"] == "ticket-123"


class TestSaveTicket:
    """Tests for POST /tickets/save endpoint."""

    def test_save_ticket_requires_auth(self):
        """Test that /tickets/save requires authentication."""
        app.dependency_overrides.pop(get_current_user, None)
        response = client.post("/tickets/save", json={
            "user_id": "test-user-id-123",
            "subject": "Test",
            "description": "Test",
            "category": "general",
            "subcategory": "other",
            "priority": "low",
            "assigned_team": "support",
            "status": "open",
            "auto_resolve": False,
            "is_duplicate": False,
            "confidence": 0.9,
            "sla_breach_at": "2026-06-02T00:00:00Z",
            "metadata": {},
            "routing_confidence": 0.8
        }, headers=CSRF_HEADERS)
        assert response.status_code == 401

    @patch("backend.routers.tickets.supabase")
    def test_save_ticket_uses_auth_user_id(self, mock_supabase):
        """Test that /tickets/save rejects mismatched user_id with 403."""
        mock_client = make_mock_supabase(
            profile_data={"id": "test-user-id-123", "company_id": "test-company-id", "role": "admin"},
            ticket_data=MOCK_TICKET
        )
        mock_supabase.table.side_effect = mock_client.table.side_effect

        # Try to spoof user_id in body
        response = client.post("/tickets/save", json={
            "user_id": "spoofed-user-id",  # Mismatched user_id
            "subject": "Test",
            "description": "Test",
            "category": "general",
            "subcategory": "other",
            "priority": "low",
            "assigned_team": "support",
            "status": "open",
            "auto_resolve": False,
            "is_duplicate": False,
            "confidence": 0.9,
            "sla_breach_at": "2026-06-02T00:00:00Z",
            "metadata": {},
            "routing_confidence": 0.8
        }, headers=AUTH_HEADERS)

        # Should be rejected with 403 Forbidden
        assert response.status_code == 403


class TestGetTicketById:
    """Tests for GET /tickets/{ticket_id} endpoint."""

    def test_get_ticket_by_id_requires_auth(self):
        """Test that /tickets/{ticket_id} requires authentication."""
        app.dependency_overrides.pop(get_current_user, None)
        response = client.get("/tickets/ticket-123")
        assert response.status_code == 401

    @patch("backend.routers.tickets.supabase")
    def test_get_ticket_by_id_tenant_isolation(self, mock_supabase):
        """Test that /tickets/{ticket_id} enforces tenant isolation."""
        # Mock user profile from test-company-id, but ticket belongs to other-company-id
        mock_client = make_mock_supabase(
            profile_data={"id": "test-user-id-123", "company_id": "test-company-id", "role": "admin"},
            ticket_data={**MOCK_TICKET, "company_id": "other-company-id"}
        )
        mock_supabase.table.side_effect = mock_client.table.side_effect

        response = client.get("/tickets/ticket-123", headers=AUTH_HEADERS)
        assert response.status_code == 403
        assert "not authorized for this tenant" in response.json()["detail"].lower()

    @patch("backend.routers.tickets.supabase")
    def test_get_ticket_by_id_same_company(self, mock_supabase):
        """Test that /tickets/{ticket_id} allows access to same company tickets."""
        mock_client = make_mock_supabase(
            profile_data={"id": "test-user-id-123", "company_id": "test-company-id", "role": "admin"},
            ticket_data=MOCK_TICKET
        )
        mock_supabase.table.side_effect = mock_client.table.side_effect

        response = client.get("/tickets/ticket-123", headers=AUTH_HEADERS)
        assert response.status_code == 200
        assert response.json()["id"] == "ticket-123"

    @patch("backend.routers.tickets.supabase")
    def test_get_ticket_by_id_null_tenant_denied(self, mock_supabase):
        """A ticket and a profile that both lack a tenant must not match.

        profiles.company_id and tickets.company_id are both nullable, so a
        plain None == None comparison would grant access. A missing tenant
        on either side is a 403.
        """
        mock_client = make_mock_supabase(
            profile_data={"id": "test-user-id-123", "company_id": None, "role": "admin"},
            ticket_data={**MOCK_TICKET, "company_id": None}
        )
        mock_supabase.table.side_effect = mock_client.table.side_effect

        response = client.get("/tickets/ticket-123", headers=AUTH_HEADERS)
        assert response.status_code == 403
        assert "not authorized for this tenant" in response.json()["detail"].lower()


class TestCreateTicketAuth:
    """Tests for POST /tickets endpoint authentication."""

    def test_create_ticket_requires_auth(self):
        """Test that POST /tickets requires authentication."""
        app.dependency_overrides.pop(get_current_user, None)
        response = client.post("/tickets", json={
            "user_id": "test-user-id-123",
            "subject": "Test",
            "description": "Test",
            "category": "general",
            "subcategory": "other",
            "priority": "low",
            "assigned_team": "support",
            "status": "open",
            "company_id": "test-company-id"
        }, headers=CSRF_HEADERS)
        assert response.status_code == 401

    def test_create_ticket_with_auth(self):
        """Test that POST /tickets works with authentication and binds owner/tenant.

        The client must NOT send user_id/company_id: they are rejected with
        422 (see TestCreateTicketValidation) and forced server-side from
        the authenticated user and their profile.
        """
        response = client.post("/tickets", json={
            "subject": "Test",
            "description": "Test",
            "category": "general",
            "subcategory": "other",
            "priority": "low",
            "assigned_team": "support",
            "status": "open"
        }, headers=AUTH_HEADERS)
        assert response.status_code in (200, 201)
        # Verify user_id/company_id were bound server-side, not from the body
        data = response.json()
        assert data.get("user_id") == "test-user-id-123", \
            f"Expected user_id to be authenticated user, got {data.get('user_id')}"
        assert data.get("company_id") == "test-company-id", \
            f"Expected company_id to be the user's tenant, got {data.get('company_id')}"
        # The response echoes MOCK_TICKET regardless of the insert payload,
        # so assert ownership on the payload actually sent to insert.
        insert_call = tickets_router.supabase.chains["tickets"].insert.call_args
        assert insert_call is not None, "expected an insert into tickets"
        insert_payload = insert_call.args[0]
        assert insert_payload.get("user_id") == "test-user-id-123", \
            f"Expected insert user_id to be authenticated user, got {insert_payload.get('user_id')}"
        assert insert_payload.get("company_id") == "test-company-id", \
            f"Expected insert company_id to be the user's tenant, got {insert_payload.get('company_id')}"


class TestUpdateTicketAuth:
    """Tests for PATCH /tickets/{ticket_id} endpoint authentication."""

    def test_update_ticket_requires_auth(self):
        """Test that PATCH /tickets/{ticket_id} requires authentication."""
        app.dependency_overrides.pop(get_current_user, None)
        response = client.patch("/tickets/ticket-123", json={"status": "closed"}, headers=CSRF_HEADERS)
        assert response.status_code == 401

    @patch("backend.routers.tickets.supabase")
    def test_update_ticket_with_auth(self, mock_supabase):
        """Test that PATCH /tickets/{ticket_id} works with authentication."""
        mock_client = make_mock_supabase(
            profile_data={"id": "test-user-id-123", "company_id": "test-company-id", "role": "admin"},
            ticket_data=MOCK_TICKET
        )
        mock_supabase.table.side_effect = mock_client.table.side_effect

        # First create a ticket we own
        create_response = client.post("/tickets", json={
            "subject": "Test Update",
            "description": "Test",
            "category": "general",
            "subcategory": "other",
            "priority": "low",
            "assigned_team": "support",
            "status": "open"
        }, headers=AUTH_HEADERS)
        assert create_response.status_code in (200, 201)

        # Now update it
        response = client.patch("/tickets/ticket-123", json={"status": "closed"},
                                headers=AUTH_HEADERS)
        assert response.status_code in (200, 204)

    @patch("backend.routers.tickets.supabase")
    def test_update_ticket_rejects_non_owner(self, mock_supabase):
        """PATCH must reject authenticated users who do not own the ticket."""
        profile = {
            "id": "test-user-id-123",
            "company_id": "test-company-id",
            "company": "Test Company",
            "role": "user",
        }
        ticket = {
            "id": "ticket-123",
            "user_id": "other-user-id",
            "company_id": "test-company-id",
        }

        profile_query = MagicMock()
        profile_query.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(data=[profile])
        ticket_query = MagicMock()
        ticket_query.select.return_value.eq.return_value.single.return_value.execute.return_value = MagicMock(data=ticket)

        mock_supabase.table.side_effect = [ticket_query, profile_query]

        response = client.patch(
            "/tickets/ticket-123",
            json={"status": "closed"},
            headers=AUTH_HEADERS,
        )

        assert response.status_code == 403
        assert "not authorized" in response.json()["detail"]
        ticket_query.update.assert_not_called()

    def test_update_ticket_rejects_non_whitelisted_fields(self):
        """PATCH with ownership/routing fields is rejected with 422 (issue #4186).

        extra="forbid" means the endpoint no longer silently drops
        owner_id/assigned_team/ticket_id — the client is told the fields
        are not allowed. assigned_team is immutable via generic PATCH.
        """
        response = client.patch(
            "/tickets/ticket-123",
            json={
                "status": "closed",
                "owner_id": "attacker-user-id",
                "assigned_team": "Security",
                "ticket_id": "rewritten",
            },
            headers=AUTH_HEADERS,
        )
        assert response.status_code == 422

    @patch("backend.routers.tickets.supabase")
    def test_update_ticket_allows_only_whitelisted_fields(self, mock_supabase):
        """PATCH with only whitelisted fields updates exactly those fields."""
        profile = {
            "id": "test-user-id-123",
            "company_id": "test-company-id",
            "company": "Test Company",
            "role": "user",
        }
        ticket = {
            "id": "ticket-123",
            "user_id": "test-user-id-123",
            "company_id": "test-company-id",
        }
        updated = {**ticket, "status": "closed"}

        profile_query = MagicMock()
        profile_query.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(
            data=[profile]
        )
        ticket_query = MagicMock()
        ticket_query.select.return_value.eq.return_value.single.return_value.execute.return_value = MagicMock(data=ticket)
        ticket_query.update.return_value.eq.return_value.execute.return_value = MagicMock(data=[updated])

        mock_supabase.table.side_effect = [ticket_query, profile_query, ticket_query]

        response = client.patch(
            "/tickets/ticket-123",
            json={"status": "closed"},
            headers=AUTH_HEADERS,
        )

        assert response.status_code == 200
        ticket_query.update.assert_called_once_with({"status": "closed"})


class TestCreateTicketValidation:
    """Tests for POST /tickets strict Pydantic validation (issue #4186)."""

    VALID_BODY = {
        "subject": "Test",
        "description": "Test description",
        "category": "general",
        "subcategory": "other",
        "priority": "low",
        "assigned_team": "support",
        "status": "open",
    }

    @pytest.mark.parametrize(
        "field", ["user_id", "company_id", "company", "id", "created_at", "owner_id", "ticket_id"]
    )
    def test_create_ticket_rejects_forbidden_fields(self, field):
        """Ownership/tenant/immutable fields cannot be sent by the client."""
        body = {**self.VALID_BODY, field: "forged-value"}
        response = client.post("/tickets", json=body, headers=AUTH_HEADERS)
        assert response.status_code == 422

    @pytest.mark.parametrize(
        "field", ["subject", "description", "category", "subcategory", "priority", "assigned_team"]
    )
    def test_create_ticket_rejects_missing_required_fields(self, field):
        """Required content fields cannot be omitted."""
        body = {k: v for k, v in self.VALID_BODY.items() if k != field}
        response = client.post("/tickets", json=body, headers=AUTH_HEADERS)
        assert response.status_code == 422

    def test_create_ticket_rejects_empty_body(self):
        """An empty POST body is a 422, not a silently created ticket."""
        response = client.post("/tickets", json={}, headers=AUTH_HEADERS)
        assert response.status_code == 422

    def test_create_ticket_rejects_wrong_types(self):
        """Non-string values for string fields are a 422 (no silent coercion)."""
        body = {**self.VALID_BODY, "priority": 5}
        response = client.post("/tickets", json=body, headers=AUTH_HEADERS)
        assert response.status_code == 422


class TestUpdateTicketValidation:
    """Tests for PATCH /tickets/{ticket_id} strict validation (issue #4186)."""

    @pytest.mark.parametrize(
        "field",
        ["user_id", "company_id", "company", "id", "created_at", "owner_id", "assigned_team", "ticket_id"],
    )
    def test_update_ticket_rejects_forbidden_fields(self, field):
        """Ownership/tenant/immutable fields cannot be patched."""
        body = {"status": "closed", field: "forged-value"}
        response = client.patch("/tickets/ticket-123", json=body, headers=AUTH_HEADERS)
        assert response.status_code == 422

    def test_update_ticket_rejects_empty_patch(self):
        """An empty PATCH body is a 422 — at least one field is required."""
        response = client.patch("/tickets/ticket-123", json={}, headers=AUTH_HEADERS)
        assert response.status_code == 422

    def test_update_ticket_rejects_wrong_types(self):
        """Non-string values for string fields are a 422 (no silent coercion)."""
        response = client.patch("/tickets/ticket-123", json={"priority": 5}, headers=AUTH_HEADERS)
        assert response.status_code == 422

    @pytest.mark.parametrize("field", ["status", "priority"])
    def test_update_ticket_rejects_explicit_null_status_priority(self, field):
        """Explicit null for status/priority is 422, not a misleading 404.

        Both columns are NOT NULL: a null would reach the DB, fail, and the
        update helper would return {} — which the endpoint reads as "ticket
        not found". Rejecting it at validation keeps the error honest.
        """
        response = client.patch("/tickets/ticket-123", json={field: None}, headers=AUTH_HEADERS)
        assert response.status_code == 422


class TestUpdateTicketTenantMatrix:
    """Tenant/owner authorization matrix for PATCH /tickets/{ticket_id} (issue #4186).

    Order of checks: 404 ticket -> 404/503 profile -> 403 tenant ->
    403 owner/admin -> update. Each test pins one cell of the matrix.
    """

    @staticmethod
    def _mock_queries(mock_supabase, profile, ticket, updated=None):
        profile_query = MagicMock()
        profile_query.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(
            data=[profile]
        )
        ticket_query = MagicMock()
        ticket_query.select.return_value.eq.return_value.single.return_value.execute.return_value = MagicMock(
            data=ticket
        )
        if updated is not None:
            ticket_query.update.return_value.eq.return_value.execute.return_value = MagicMock(data=[updated])
        mock_supabase.table.side_effect = [ticket_query, profile_query, ticket_query]
        return ticket_query, profile_query

    @patch("backend.routers.tickets.supabase")
    def test_update_cross_company_denied_update_never_called(self, mock_supabase):
        """Cross-tenant PATCH is 403 and the update never runs — even for admins."""
        profile = {"id": "test-user-id-123", "company_id": "test-company-id", "role": "admin"}
        ticket = {"id": "ticket-123", "user_id": "test-user-id-123", "company_id": "other-company-id"}
        ticket_query, _ = self._mock_queries(mock_supabase, profile, ticket)

        response = client.patch("/tickets/ticket-123", json={"status": "closed"}, headers=AUTH_HEADERS)

        assert response.status_code == 403
        assert "not authorized for this tenant" in response.json()["detail"]
        ticket_query.update.assert_not_called()

    @patch("backend.routers.tickets.supabase")
    def test_update_same_company_owner_allowed(self, mock_supabase):
        """A standard user may update their own ticket in their own tenant."""
        profile = {"id": "test-user-id-123", "company_id": "test-company-id", "role": "user"}
        ticket = {"id": "ticket-123", "user_id": "test-user-id-123", "company_id": "test-company-id"}
        updated = {**ticket, "status": "closed"}
        ticket_query, _ = self._mock_queries(mock_supabase, profile, ticket, updated=updated)

        response = client.patch("/tickets/ticket-123", json={"status": "closed"}, headers=AUTH_HEADERS)

        assert response.status_code == 200
        ticket_query.update.assert_called_once_with({"status": "closed"})

    @patch("backend.routers.tickets.supabase")
    def test_update_same_company_admin_allowed(self, mock_supabase):
        """A same-company admin may update a ticket they do not own."""
        profile = {"id": "test-user-id-123", "company_id": "test-company-id", "role": "admin"}
        ticket = {"id": "ticket-123", "user_id": "other-user-id", "company_id": "test-company-id"}
        updated = {**ticket, "status": "closed"}
        ticket_query, _ = self._mock_queries(mock_supabase, profile, ticket, updated=updated)

        response = client.patch("/tickets/ticket-123", json={"status": "closed"}, headers=AUTH_HEADERS)

        assert response.status_code == 200
        ticket_query.update.assert_called_once_with({"status": "closed"})

    @patch("backend.routers.tickets.supabase")
    def test_update_missing_ticket_returns_404_before_403(self, mock_supabase):
        """A missing ticket is 404 even when the tenant would also mismatch."""
        profile = {"id": "test-user-id-123", "company_id": "other-company-id", "role": "admin"}
        ticket_query = MagicMock()
        ticket_query.select.return_value.eq.return_value.single.return_value.execute.return_value = MagicMock(
            data=None
        )
        profile_query = MagicMock()
        profile_query.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(
            data=[profile]
        )
        mock_supabase.table.side_effect = [ticket_query, profile_query]

        response = client.patch("/tickets/ticket-123", json={"status": "closed"}, headers=AUTH_HEADERS)

        assert response.status_code == 404
        assert "Ticket not found" in response.json()["detail"]
        ticket_query.update.assert_not_called()

    @patch("backend.routers.tickets.supabase")
    def test_update_missing_profile_returns_404(self, mock_supabase):
        """PATCH with no user profile is 404 (profile is the tenant source).

        The profile lookup is a bounded list query: a zero-row result is an
        empty list, not a `.single()` APIError, so it maps to 404 here
        rather than the generic 503 lookup-failure path.
        """
        ticket = {"id": "ticket-123", "user_id": "test-user-id-123", "company_id": "test-company-id"}
        ticket_query = MagicMock()
        ticket_query.select.return_value.eq.return_value.single.return_value.execute.return_value = MagicMock(
            data=ticket
        )
        profile_query = MagicMock()
        profile_query.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(
            data=[]
        )
        mock_supabase.table.side_effect = [ticket_query, profile_query]

        response = client.patch("/tickets/ticket-123", json={"status": "closed"}, headers=AUTH_HEADERS)

        assert response.status_code == 404
        assert "User profile not found" in response.json()["detail"]
        ticket_query.update.assert_not_called()

    @patch("backend.routers.tickets.supabase")
    def test_update_profile_lookup_failure_returns_503(self, mock_supabase):
        """A genuine profile-lookup failure is 503, not 404 or 403."""
        ticket = {"id": "ticket-123", "user_id": "test-user-id-123", "company_id": "test-company-id"}
        ticket_query = MagicMock()
        ticket_query.select.return_value.eq.return_value.single.return_value.execute.return_value = MagicMock(
            data=ticket
        )
        profile_query = MagicMock()
        profile_query.select.return_value.eq.return_value.limit.return_value.execute.side_effect = Exception(
            "connection failed"
        )
        mock_supabase.table.side_effect = [ticket_query, profile_query]

        response = client.patch("/tickets/ticket-123", json={"status": "closed"}, headers=AUTH_HEADERS)

        assert response.status_code == 503
        assert "Failed to resolve tenant linkage" in response.json()["detail"]
        ticket_query.update.assert_not_called()

    @patch("backend.routers.tickets.supabase")
    def test_update_null_tenant_denied(self, mock_supabase):
        """PATCH is 403 when neither the profile nor the ticket has a tenant."""
        profile = {"id": "test-user-id-123", "company_id": None, "role": "admin"}
        ticket = {"id": "ticket-123", "user_id": "test-user-id-123", "company_id": None}
        ticket_query, _ = self._mock_queries(mock_supabase, profile, ticket)

        response = client.patch("/tickets/ticket-123", json={"status": "closed"}, headers=AUTH_HEADERS)

        assert response.status_code == 403
        assert "not authorized for this tenant" in response.json()["detail"]
        ticket_query.update.assert_not_called()

    @patch("backend.routers.tickets.supabase")
    def test_update_profile_without_tenant_denied(self, mock_supabase):
        """PATCH is 403 when the profile has no tenant, even if the ticket does."""
        profile = {"id": "test-user-id-123", "company_id": None, "role": "admin"}
        ticket = {"id": "ticket-123", "user_id": "test-user-id-123", "company_id": "test-company-id"}
        ticket_query, _ = self._mock_queries(mock_supabase, profile, ticket)

        response = client.patch("/tickets/ticket-123", json={"status": "closed"}, headers=AUTH_HEADERS)

        assert response.status_code == 403
        assert "not authorized for this tenant" in response.json()["detail"]
        ticket_query.update.assert_not_called()

    @patch("backend.routers.tickets.supabase")
    def test_update_omitted_fields_unchanged(self, mock_supabase):
        """Fields omitted from a PATCH are not sent to the update at all."""
        profile = {"id": "test-user-id-123", "company_id": "test-company-id", "role": "user"}
        ticket = {"id": "ticket-123", "user_id": "test-user-id-123", "company_id": "test-company-id"}
        updated = {**ticket, "description": "Updated description"}
        ticket_query, _ = self._mock_queries(mock_supabase, profile, ticket, updated=updated)

        response = client.patch(
            "/tickets/ticket-123",
            json={"description": "Updated description"},
            headers=AUTH_HEADERS,
        )

        assert response.status_code == 200
        ticket_query.update.assert_called_once_with({"description": "Updated description"})


class TestGetTicketAuditLogsAuth:
    """Tests for GET /tickets/{ticket_id}/audit_logs endpoint authentication and authorization."""

    def test_get_audit_logs_requires_auth(self):
        """Test that GET /tickets/{ticket_id}/audit_logs requires authentication."""
        app.dependency_overrides.pop(get_current_user, None)
        response = client.get("/tickets/ticket-123/audit_logs?company_id=test-company-id")
        assert response.status_code == 401

    @patch("backend.routers.tickets.supabase")
    def test_get_audit_logs_tenant_isolation(self, mock_supabase):
        """Test that /tickets/{ticket_id}/audit_logs enforces tenant isolation."""
        user_profile = {"id": "test-user-id-123", "company_id": "test-company-id", "role": "admin"}
        other_ticket = {"id": "ticket-123", "user_id": "other-user-id", "company_id": "other-company-id"}
        
        mock_client = make_mock_supabase(
            profile_data=user_profile,
            ticket_data=other_ticket
        )
        mock_supabase.table.side_effect = mock_client.table.side_effect

        response = client.get("/tickets/ticket-123/audit_logs?company_id=other-company-id", headers=AUTH_HEADERS)
        assert response.status_code == 403

    @patch("backend.routers.tickets.supabase")
    def test_get_audit_logs_standard_user_not_owner(self, mock_supabase):
        """Test that a standard user cannot view audit logs of a ticket they do not own."""
        user_profile = {"id": "test-user-id-123", "company_id": "test-company-id", "role": "user"}
        other_ticket = {"id": "ticket-123", "user_id": "other-user-id", "company_id": "test-company-id"}

        mock_client = make_mock_supabase(
            profile_data=user_profile,
            ticket_data=other_ticket
        )
        mock_supabase.table.side_effect = mock_client.table.side_effect

        response = client.get("/tickets/ticket-123/audit_logs?company_id=test-company-id", headers=AUTH_HEADERS)
        assert response.status_code == 403

    @patch("backend.routers.tickets.supabase")
    def test_get_audit_logs_standard_user_owner(self, mock_supabase):
        """Test that a standard user can view audit logs of a ticket they own."""
        user_profile = {"id": "test-user-id-123", "company_id": "test-company-id", "role": "user"}
        own_ticket = {"id": "ticket-123", "user_id": "test-user-id-123", "company_id": "test-company-id"}
        audit_logs = [{
            "id": "log-1",
            "ticket_id": "ticket-123",
            "company_id": "test-company-id",
            "action": "created",
            "created_at": "2026-06-01T00:00:00Z"
        }]

        mock_client = make_mock_supabase(
            profile_data=user_profile,
            ticket_data=own_ticket,
            audit_logs_data=audit_logs
        )
        mock_supabase.table.side_effect = mock_client.table.side_effect

        response = client.get("/tickets/ticket-123/audit_logs?company_id=test-company-id", headers=AUTH_HEADERS)
        assert response.status_code == 200
        assert len(response.json()) == 1

    @patch("backend.routers.tickets.supabase")
    def test_get_audit_logs_admin_user_not_owner(self, mock_supabase):
        """Test that an admin user can view audit logs of a ticket in their company they do not own."""
        user_profile = {"id": "test-user-id-123", "company_id": "test-company-id", "role": "admin"}
        company_ticket = {"id": "ticket-123", "user_id": "other-user-id", "company_id": "test-company-id"}
        audit_logs = [{
            "id": "log-1",
            "ticket_id": "ticket-123",
            "company_id": "test-company-id",
            "action": "created",
            "created_at": "2026-06-01T00:00:00Z"
        }]

        mock_client = make_mock_supabase(
            profile_data=user_profile,
            ticket_data=company_ticket,
            audit_logs_data=audit_logs
        )
        mock_supabase.table.side_effect = mock_client.table.side_effect

        response = client.get("/tickets/ticket-123/audit_logs?company_id=test-company-id", headers=AUTH_HEADERS)
        assert response.status_code == 200
        assert len(response.json()) == 1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
