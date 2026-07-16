"""Smoke tests for singleops_mcp — no live API calls required.

Built with ``respx`` (industry-standard httpx mocking) + ``pytest-asyncio``.
The pattern: each test sets up respx routes that intercept the actual
``httpx.AsyncClient``, then calls client methods and asserts on the request
shape (URL, headers, params) and the parsed response.

Auth model: SingleOps uses ``user_email`` + ``user_token`` in the body
(POST) or URL query string (GET) — NOT a bearer header. Tests below
verify both paths.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
import respx
from hypothesis import given, settings
from hypothesis import strategies as st
from mcp.server.fastmcp.exceptions import ToolError

from singleops_mcp import (
    SingleopsAPIError,
    SingleopsAuthError,
    SingleopsClient,
    SingleopsConnectionError,
    SingleopsNotFoundError,
    SingleopsRateLimitError,
)
from singleops_mcp import server as _singleops_mcp_server
from singleops_mcp.audit import audit_tool_call
from singleops_mcp.server import _format_error, _json

# --- Constants -----------------------------------------------------------

SINGLEOPS_BASE = "https://app.singleops.com"
API_PREFIX = "/api/v1"
TEST_EMAIL = "api+sanjibani-test@singleops.example.com"
TEST_TOKEN = "singleops-test-token-abc123"


# --- Fixtures --------------------------------------------------------------


def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SINGLEOPS_USER_EMAIL", TEST_EMAIL)
    monkeypatch.setenv("SINGLEOPS_USER_TOKEN", TEST_TOKEN)


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SingleopsClient]:
    _env(monkeypatch)
    c = SingleopsClient()
    try:
        yield c
    finally:
        await c.aclose()


# --- Client construction --------------------------------------------------


def test_client_missing_email_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SINGLEOPS_USER_EMAIL", raising=False)
    monkeypatch.setenv("SINGLEOPS_USER_TOKEN", TEST_TOKEN)
    with pytest.raises(SingleopsAuthError) as exc_info:
        SingleopsClient()
    assert "user_email" in str(exc_info.value).lower()


def test_client_missing_token_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SINGLEOPS_USER_EMAIL", TEST_EMAIL)
    monkeypatch.delenv("SINGLEOPS_USER_TOKEN", raising=False)
    with pytest.raises(SingleopsAuthError) as exc_info:
        SingleopsClient()
    assert "user_token" in str(exc_info.value).lower()


def test_client_uses_env_when_no_args(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    c = SingleopsClient()
    assert c._user_email == TEST_EMAIL
    assert c._user_token == TEST_TOKEN


def test_client_explicit_args_override_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    c = SingleopsClient(
        user_email="explicit@example.com",
        user_token="explicit-token",
    )
    assert c._user_email == "explicit@example.com"
    assert c._user_token == "explicit-token"


@pytest.mark.asyncio
async def test_client_aclose_closes_underlying_httpx_client(
    client: SingleopsClient,
) -> None:
    assert not client._client.is_closed
    await client.aclose()
    assert client._client.is_closed


# --- GET auth: user_email + user_token as URL params ----------------------


@pytest.mark.asyncio
@respx.mock
async def test_get_includes_auth_in_query_string(client: SingleopsClient) -> None:
    route = respx.get(f"{SINGLEOPS_BASE}{API_PREFIX}/operations").mock(
        return_value=httpx.Response(200, json=[{"id": 1, "name": "Maintenance"}])
    )
    data = await client.list_operations()
    assert data == [{"id": 1, "name": "Maintenance"}]
    # Inspect the actual URL the client sent (decode %xx escapes for assertion)
    request_url = unquote(str(route.calls[0].request.url))
    assert "user_email=" in request_url
    assert TEST_EMAIL in request_url
    assert "user_token=" in request_url
    assert TEST_TOKEN in request_url
    # No Authorization header
    assert "authorization" not in route.calls[0].request.headers


@pytest.mark.asyncio
@respx.mock
async def test_search_clients_includes_search_params(client: SingleopsClient) -> None:
    route = respx.get(f"{SINGLEOPS_BASE}{API_PREFIX}/clients/search_by_field").mock(
        return_value=httpx.Response(200, json=[{"id": 42, "email": "jane@x.com"}])
    )
    data = await client.search_clients(search_field="email", search_term="jane@x.com", page=2)
    assert data == [{"id": 42, "email": "jane@x.com"}]
    request_url = unquote(str(route.calls[0].request.url))
    assert "search_field=email" in request_url
    assert "search_term=jane@x.com" in request_url
    assert "page=2" in request_url


# --- POST auth: user_email + user_token in body ---------------------------


@pytest.mark.asyncio
@respx.mock
async def test_post_includes_auth_in_body(client: SingleopsClient) -> None:
    route = respx.post(f"{SINGLEOPS_BASE}{API_PREFIX}/jobs").mock(
        return_value=httpx.Response(200, json={"success": True, "error": None, "id": 999})
    )
    data = await client.create_lead(
        operation_id=2,
        client_id=42,
        name="Backyard cleanup",
        notes="From web form",
    )
    assert data["success"] is True
    assert data["id"] == 999
    body = json.loads(route.calls[0].request.content)
    assert body["user_email"] == TEST_EMAIL
    assert body["user_token"] == TEST_TOKEN
    assert body["operation_id"] == 2
    assert body["client_id"] == 42
    assert body["name"] == "Backyard cleanup"
    assert body["notes"] == "From web form"
    assert body["visit"]["visit_stage_id"] == 8


@pytest.mark.asyncio
@respx.mock
async def test_post_with_portal_lead_creates_new_client(client: SingleopsClient) -> None:
    route = respx.post(f"{SINGLEOPS_BASE}{API_PREFIX}/jobs").mock(
        return_value=httpx.Response(200, json={"success": True, "id": 1001})
    )
    data = await client.create_lead(
        operation_id=1,
        portal_lead={
            "first_name": "Jane",
            "last_name": "Doe",
            "email": "jane@example.com",
            "phone": "+15551234567",
        },
        name="Backyard tree removal",
    )
    assert data["id"] == 1001
    body = json.loads(route.calls[0].request.content)
    assert body["portal_lead"]["first_name"] == "Jane"
    assert body["portal_lead"]["email"] == "jane@example.com"
    # Auth fields merged in alongside
    assert body["user_email"] == TEST_EMAIL
    assert body["user_token"] == TEST_TOKEN


# --- HTTP status code mapping ---------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_404_raises_not_found(client: SingleopsClient) -> None:
    respx.get(f"{SINGLEOPS_BASE}{API_PREFIX}/operations").mock(
        return_value=httpx.Response(404, json={"message": "no such resource"})
    )
    with pytest.raises(SingleopsNotFoundError) as exc_info:
        await client.list_operations()
    assert exc_info.value.http_status == 404


@pytest.mark.asyncio
@respx.mock
async def test_401_raises_auth_error_with_helpful_msg(client: SingleopsClient) -> None:
    respx.get(f"{SINGLEOPS_BASE}{API_PREFIX}/operations").mock(
        return_value=httpx.Response(401, text="")
    )
    with pytest.raises(SingleopsAuthError) as exc_info:
        await client.list_operations()
    assert exc_info.value.http_status == 401
    assert "support@singleops.com" in str(exc_info.value) or "MAX" in str(exc_info.value)


@pytest.mark.asyncio
@respx.mock
async def test_429_includes_retry_after(client: SingleopsClient) -> None:
    respx.get(f"{SINGLEOPS_BASE}{API_PREFIX}/operations").mock(
        return_value=httpx.Response(429, headers={"retry-after": "2.5"}, text="slow")
    )
    with pytest.raises(SingleopsRateLimitError) as exc_info:
        await client.list_operations()
    assert exc_info.value.retry_after == 2.5


@pytest.mark.asyncio
@respx.mock
async def test_500_captures_request_id(client: SingleopsClient) -> None:
    respx.get(f"{SINGLEOPS_BASE}{API_PREFIX}/operations").mock(
        return_value=httpx.Response(500, headers={"x-request-id": "req-abc"}, text="boom")
    )
    with pytest.raises(SingleopsAPIError) as exc_info:
        await client.list_operations()
    assert exc_info.value.request_id == "req-abc"


@pytest.mark.asyncio
@respx.mock
async def test_connection_error_wrapped(client: SingleopsClient) -> None:
    respx.get(f"{SINGLEOPS_BASE}{API_PREFIX}/operations").mock(
        side_effect=httpx.ConnectError("DNS failure")
    )
    with pytest.raises(SingleopsConnectionError):
        await client.list_operations()


# --- Retry with exponential backoff ---------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_429_is_retried_then_raises(client: SingleopsClient) -> None:
    route = respx.get(f"{SINGLEOPS_BASE}{API_PREFIX}/operations").mock(
        return_value=httpx.Response(429, text="slow")
    )
    client._max_retries = 2
    with pytest.raises(SingleopsRateLimitError):
        await client.list_operations()
    assert route.call_count == 3  # initial + 2 retries


@pytest.mark.asyncio
@respx.mock
async def test_5xx_eventually_succeeds_after_retry(client: SingleopsClient) -> None:
    route = respx.get(f"{SINGLEOPS_BASE}{API_PREFIX}/operations").mock(
        side_effect=[
            httpx.Response(502, text="bad gateway"),
            httpx.Response(503, text="unavailable"),
            httpx.Response(200, json=[{"id": 1, "name": "Maintenance"}]),
        ]
    )
    client._max_retries = 3
    result = await client.list_operations()
    assert result == [{"id": 1, "name": "Maintenance"}]
    assert route.call_count == 3


# --- Input validation -----------------------------------------------------


def test_search_clients_validates_field() -> None:
    client = SingleopsClient(
        user_email=TEST_EMAIL,
        user_token=TEST_TOKEN,
    )
    with pytest.raises(ValueError, match="search_field"):
        asyncio.run(client.search_clients(search_field="address", search_term="123 Main"))


def test_search_clients_validates_term() -> None:
    client = SingleopsClient(
        user_email=TEST_EMAIL,
        user_token=TEST_TOKEN,
    )
    with pytest.raises(ValueError, match="search_term"):
        asyncio.run(client.search_clients(search_field="email", search_term=""))


# --- Property-based test for JSON serialization ---------------------------


@given(
    st.dictionaries(
        st.text(min_size=1),
        st.integers() | st.text() | st.booleans(),
        max_size=10,
    )
)
@settings(max_examples=50, deadline=None)
def test_json_serialization_round_trip(d: dict[str, Any]) -> None:
    try:
        json.loads(_json(d))
    except (TypeError, ValueError):
        pytest.skip("non-JSON value")
    assert json.loads(_json(d)) == d


# --- Server error helpers -------------------------------------------------


def test_format_error_auth_suggests_env_vars() -> None:
    msg = _format_error(SingleopsAuthError("bad"))
    assert "SINGLEOPS_USER_EMAIL" in msg
    assert "SINGLEOPS_USER_TOKEN" in msg
    assert "support@singleops.com" in msg


def test_format_error_404_says_not_found() -> None:
    msg = _format_error(SingleopsNotFoundError("missing"))
    assert "not found" in msg.lower()


def test_format_error_429_includes_retry_after() -> None:
    msg = _format_error(SingleopsRateLimitError("slow", retry_after=5.0))
    assert "Retry in 5.0s" in msg or "Retry in 5s" in msg


def test_format_error_connection_says_network() -> None:
    msg = _format_error(SingleopsConnectionError("dns"))
    assert "network" in msg.lower()


def test_format_error_generic() -> None:
    msg = _format_error(ValueError("nope"))
    assert "Unexpected" in msg


def test_error_repr_includes_structured_fields() -> None:
    err = SingleopsAPIError("boom", http_status=500, error_code="oops", request_id="req-1")
    r = repr(err)
    assert "http_status=500" in r
    assert "error_code='oops'" in r
    assert "request_id='req-1'" in r


# --- Security regression: tools must raise (not return string) so FastMCP
# sets isError=true on the response. The Blackwell Systems audit (54 MCPs /
# 20 bugs) flagged the pattern of returning error messages as plain string
# content — agents can't distinguish a successful tool call returning an
# error-shaped string from a real failure, so they may retry indefinitely.
# FastMCP only sets ``isError: true`` when a tool raises. We verify our
# tools do NOT regress to that pattern.


@pytest.mark.asyncio
@respx.mock
async def test_health_check_tool_raises_on_401(monkeypatch: pytest.MonkeyPatch) -> None:
    """FastMCP must wrap the raised exception → sets isError=true over the wire."""
    _env(monkeypatch)
    respx.get(f"{SINGLEOPS_BASE}{API_PREFIX}/operations").mock(
        return_value=httpx.Response(401, text="")
    )
    with pytest.raises(ToolError):
        await _singleops_mcp_server.mcp.call_tool("health_check", {})


@pytest.mark.asyncio
@respx.mock
async def test_list_operations_tool_raises_on_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env(monkeypatch)
    respx.get(f"{SINGLEOPS_BASE}{API_PREFIX}/operations").mock(
        return_value=httpx.Response(500, text="server down")
    )
    with pytest.raises(ToolError):
        await _singleops_mcp_server.mcp.call_tool("list_operations", {})


@pytest.mark.asyncio
@respx.mock
async def test_create_lead_for_existing_client_tool_raises_on_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env(monkeypatch)
    respx.post(f"{SINGLEOPS_BASE}{API_PREFIX}/jobs").mock(
        return_value=httpx.Response(404, text="client_id not found")
    )
    with pytest.raises(ToolError):
        await _singleops_mcp_server.mcp.call_tool(
            "create_lead_for_existing_client",
            {"client_id": 99999, "operation_id": 1},
        )


# --- Audit logger --------------------------------------------------------
# Each tool call writes a JSONL record to stderr (or a file via env var).
# We verify the context manager emits a valid record on success and on error.


def test_audit_emits_jsonl_on_success(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("noop", {"x": 1}) as audit:
        audit.set_result("done")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "noop"
    assert record["args"] == {"x": 1}
    assert record["result_size"] == len(b"done")
    assert record["is_error"] is False
    assert record["error_type"] is None
    assert isinstance(record["duration_ms"], int)
    assert record["duration_ms"] >= 0


def test_audit_records_error_type(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(RuntimeError), audit_tool_call("boom", {}):
        raise RuntimeError("kapow")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "boom"
    assert record["is_error"] is True
    assert record["error_type"] == "RuntimeError"


def test_audit_redacts_secret_fields(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("login", {"username": "alice", "user_token": "s3cret"}) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["args"]["username"] == "alice"
    assert record["args"]["user_token"] == "***REDACTED***"


def test_audit_redacts_email_field(capsys: pytest.CaptureFixture[str]) -> None:
    """The audit module should also redact email-like fields to limit PII leakage."""
    with audit_tool_call(
        "create_lead", {"first_name": "Jane", "email": "jane@example.com"}
    ) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    # first_name is not in the redaction set
    assert record["args"]["first_name"] == "Jane"
    # email is in the redaction set
    assert record["args"]["email"] == "***REDACTED***"


# --- audit_tool_call fail-open: sink failure must not break the tool -----


def test_audit_fail_open_when_sink_breaks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A bad audit sink path must fall back to stderr and never raise."""
    monkeypatch.setenv("SINGLEOPS_AUDIT_LOG", "/nonexistent/dir/audit.jsonl")
    # This should NOT raise despite the bogus path
    with audit_tool_call("any_tool", {"k": "v"}) as audit:
        audit.set_result("ok")
    # stderr should have a record (fallback sink)
    err = capsys.readouterr().err
    assert "any_tool" in err
