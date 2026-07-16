"""singleops_mcp MCP server.

Exposes the SingleOps Public API as MCP tools so Claude / Cursor / any MCP
client can read divisions, look up clients, and create leads in a green
industry (landscaping, tree care, irrigation, lawn care, sod farms) workflow.

Quick start:
    pip install -e .
    export SINGLEOPS_USER_EMAIL=<api_user_email>
    export SINGLEOPS_USER_TOKEN=<api_user_token>
    singleops_mcp
"""

from __future__ import annotations

import json
import sys
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP

from .audit import audit_tool_call
from .client import SingleopsClient
from .exceptions import (
    SingleopsAPIError,
    SingleopsAuthError,
    SingleopsConnectionError,
    SingleopsError,
    SingleopsNotFoundError,
    SingleopsRateLimitError,
)

log = structlog.get_logger(__name__)


def _format_error(e: Exception) -> str:
    """Render any SingleOps error as a human-readable MCP tool response.

    NOTE: this function is intentionally NOT called from inside the
    tool bodies — see engineering-playbook §16 (MCP security: isError
    compliance). The bare ``raise`` pattern inside each tool ensures
    FastMCP sets ``isError=true`` on the wire response so AI agents
    can distinguish failures from successful returns of error strings.
    This helper is kept for ad-hoc callers (CLI debugging, tests).
    """
    if isinstance(e, SingleopsAuthError):
        return (
            "Authentication failed against SingleOps. "
            "Check SINGLEOPS_USER_EMAIL and SINGLEOPS_USER_TOKEN. "
            "API access requires the MAX plan — contact support@singleops.com. "
            f"Details: {e}"
        )
    if isinstance(e, SingleopsNotFoundError):
        return f"Resource not found: {e}"
    if isinstance(e, SingleopsRateLimitError):
        wait = f" Retry in {e.retry_after}s." if e.retry_after else ""
        return f"SingleOps rate limit hit.{wait} Slow down."
    if isinstance(e, SingleopsConnectionError):
        return f"Network failure talking to SingleOps: {e}"
    if isinstance(e, SingleopsAPIError):
        request_id = f" (request_id: {e.request_id})" if e.request_id else ""
        return f"SingleOps API error (HTTP {e.http_status}){request_id}: {e}"
    if isinstance(e, SingleopsError):
        return f"SingleOps error: {e}"
    return f"Unexpected error: {e!r}"


def _json(data: Any) -> str:
    return json.dumps(data, indent=2, default=str, ensure_ascii=False)


mcp = FastMCP(
    "singleops_mcp",
    instructions=(
        "Tools for SingleOps — the leading US green-industry field-service "
        "platform for landscaping, tree care, irrigation, lawn care, and sod "
        "farm companies (1,000+ customers; part of Granum). Read divisions "
        "(operations), look up clients, list custom input fields, and create "
        "leads against the SingleOps Public API at app.singleops.com. "
        "Auth: SINGLEOPS_USER_EMAIL (API user email) + SINGLEOPS_USER_TOKEN "
        "(API user secret) — both required. Provision an API user by emailing "
        "support@singleops.com; API access requires the MAX plan."
    ),
)


def _client() -> SingleopsClient:
    return SingleopsClient()


# --- Diagnostic ------------------------------------------------------------


@mcp.tool()
async def health_check() -> str:
    """Verify credentials work. If this fails, all other tools will too.

    Hits /operations as a low-cost liveness probe (a single small GET that
    exercises the auth + network path).
    """
    with audit_tool_call("health_check", {}) as audit:
        try:
            await _client().list_operations()
        except SingleopsError:
            audit.set_result("auth_or_network_failed")
            # Re-raise so FastMCP sets isError=true (engineering-playbook §16).
            raise
        out = _json({"status": "ok"})
        audit.set_result(out)
        return out


# --- Reference data --------------------------------------------------------


@mcp.tool()
async def list_operations() -> str:
    """List operations (divisions) configured in the account.

    Operations are the divisions a green-industry business runs under —
    e.g. "Maintenance", "Install", "Irrigation", "Tree Care", "Snow". Each
    lead (Job) must be assigned to exactly one operation, so this list is
    the entry point for any lead-creation flow.

    Returns the list of operation objects with id, name, and any division-
    specific metadata the account has configured.
    """
    with audit_tool_call("list_operations", {}) as audit:
        try:
            data = await _client().list_operations()
        except SingleopsError:
            raise
        out = _json(data)
        audit.set_result(out)
        return out


@mcp.tool()
async def list_custom_inputs() -> str:
    """List custom input fields configured for the account.

    Custom inputs are per-account fields that augment the default lead/job/
    client/item schema — e.g. "Lead Source", "Property Acreage", "Service
    Tier". Each entry has a key, label, type, and the entity it applies to.
    Cache this list; the lead-creation endpoint accepts custom field values
    keyed by the custom input's key.
    """
    with audit_tool_call("list_custom_inputs", {}) as audit:
        try:
            data = await _client().list_custom_inputs()
        except SingleopsError:
            raise
        out = _json(data)
        audit.set_result(out)
        return out


# --- Client search ---------------------------------------------------------


@mcp.tool()
async def search_clients_by_email(email: str, page: int = 1) -> str:
    """Find clients by email address (prefix match, up to 50 per page).

    Use this before creating a lead to check whether the prospect already
    exists in the SingleOps account. Returns 0-50 matching clients;
    paginate with the `page` parameter when the count approaches 50.

    Common pattern: search the prospect's email; if found, reuse
    `client_id` when creating the lead instead of supplying a `portal_lead`
    block.
    """
    with audit_tool_call("search_clients_by_email", {"email": email, "page": page}) as audit:
        try:
            data = await _client().search_clients(
                search_field="email",
                search_term=email,
                page=page,
            )
        except SingleopsError:
            raise
        out = _json(data)
        audit.set_result(out)
        return out


@mcp.tool()
async def search_clients_by_phone(phone: str, page: int = 1) -> str:
    """Find clients by phone number (prefix match, up to 50 per page).

    Use this when a prospect's email is unknown (e.g. a phone call comes
    in) to find their existing record before creating a new lead.
    Sometimes clients have multiple phone numbers or extensions, so the
    prefix match lets the search catch those variations.
    """
    with audit_tool_call("search_clients_by_phone", {"phone": phone, "page": page}) as audit:
        try:
            data = await _client().search_clients(
                search_field="phone",
                search_term=phone,
                page=page,
            )
        except SingleopsError:
            raise
        out = _json(data)
        audit.set_result(out)
        return out


# --- Lead creation ---------------------------------------------------------


@mcp.tool()
async def create_lead_for_existing_client(
    client_id: int,
    operation_id: int,
    name: str | None = None,
    notes: str | None = None,
    visit_stage_id: int = 8,
    sales_rep_id: int | None = None,
    tags: list[str] | None = None,
) -> str:
    """Create a lead (Job) for an existing client already in SingleOps.

    Use after `search_clients_by_email` / `search_clients_by_phone` to
    attach a new lead to an existing client record. The lead moves
    through the SingleOps Job workflow (Lead -> Proposal -> Schedule ->
    Complete -> Invoice).

    `client_id` is the SingleOps client.id (NOT email, NOT name). Look it
    up with one of the search tools first.

    `operation_id` is the SingleOps operation.id for the division the work
    belongs to (look it up with `list_operations`).

    `visit_stage_id` defaults to 8 (the standard "Lead" stage) but can be
    set to whatever stage IDs your account has configured.
    """
    with audit_tool_call(
        "create_lead_for_existing_client",
        {
            "client_id": client_id,
            "operation_id": operation_id,
            "name": name,
            "notes": notes,
            "visit_stage_id": visit_stage_id,
            "sales_rep_id": sales_rep_id,
            "tags": tags,
        },
    ) as audit:
        try:
            data = await _client().create_lead(
                client_id=client_id,
                operation_id=operation_id,
                name=name,
                notes=notes,
                visit_stage_id=visit_stage_id,
                sales_rep_id=sales_rep_id,
                tags=tags,
            )
        except SingleopsError:
            raise
        out = _json(data)
        audit.set_result(out)
        return out


@mcp.tool()
async def create_lead_with_new_client(
    first_name: str,
    last_name: str,
    operation_id: int,
    email: str | None = None,
    phone: str | None = None,
    mobile: str | None = None,
    company_name: str | None = None,
    address: str | None = None,
    bill_addr_1: str | None = None,
    bill_addr_2: str | None = None,
    bill_addr_city: str | None = None,
    bill_addr_state: str | None = None,
    bill_addr_postal_code: str | None = None,
    name: str | None = None,
    notes: str | None = None,
    visit_stage_id: int = 8,
    sales_rep_id: int | None = None,
    tags: list[str] | None = None,
) -> str:
    """Create a lead (Job) for a brand-new client, in a single call.

    Use this when the prospect is NOT yet in SingleOps. The new client
    profile is created under the "portal_lead" object inside the same
    request — the lead is attached to that new client automatically.

    At minimum pass first_name + last_name. Providing email or phone is
    strongly recommended so SingleOps can later deduplicate if the same
    person contacts you again.
    """
    portal_lead: dict[str, Any] = {
        "first_name": first_name,
        "last_name": last_name,
    }
    if email is not None:
        portal_lead["email"] = email
    if phone is not None:
        portal_lead["phone"] = phone
    if mobile is not None:
        portal_lead["mobile"] = mobile
    if company_name is not None:
        portal_lead["company_name"] = company_name
    if address is not None:
        portal_lead["address"] = address

    with audit_tool_call(
        "create_lead_with_new_client",
        {
            "first_name": first_name,
            "last_name": last_name,
            "operation_id": operation_id,
            "email": email,
            "phone": phone,
            "operation_id_redacted": operation_id,  # do not double-log
        },
    ) as audit:
        try:
            data = await _client().create_lead(
                operation_id=operation_id,
                portal_lead=portal_lead,
                name=name,
                notes=notes,
                visit_stage_id=visit_stage_id,
                bill_addr_1=bill_addr_1,
                bill_addr_2=bill_addr_2,
                bill_addr_city=bill_addr_city,
                bill_addr_state=bill_addr_state,
                bill_addr_postal_code=bill_addr_postal_code,
                sales_rep_id=sales_rep_id,
                tags=tags,
            )
        except SingleopsError:
            raise
        out = _json(data)
        audit.set_result(out)
        return out


def main() -> None:
    try:
        mcp.run()
    except SingleopsAuthError as e:
        log.error("server.auth_failed_on_start", error=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
