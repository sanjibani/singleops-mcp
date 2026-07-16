"""Async HTTP client for the SingleOps Public API.

SingleOps is the leading US green-industry field-service platform (landscaping,
tree care, irrigation, lawn care, sod farms), built by Granum. Public REST API
at https://app.singleops.com/api/v1/. Auth uses a `user_email` + `user_token`
pair passed in the body for POST requests and as URL parameters for GET
requests. Contact support@singleops.com to provision an API user (API access
gated to MAX plan).

Built on industry-leading patterns (encode/httpx, stripe-python, authlib,
boto3):

- **Shared ``httpx.AsyncClient``** with connection pooling and transport-level
  retries for transient network failures.
- **Typed exception hierarchy** with structured fields (``error_code``,
  ``request_id``, ``retry_after``). See ``exceptions.py``.
- **Application-level retry** with exponential backoff + full jitter on 429
  and 5xx responses, honoring the ``Retry-After`` header.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import httpx
import structlog

from . import __version__
from .exceptions import (
    SingleopsAPIError,
    SingleopsAuthError,
    SingleopsConnectionError,
    SingleopsError,
    SingleopsNotFoundError,
    SingleopsRateLimitError,
)

log = structlog.get_logger(__name__)


# --- Configuration constants -----------------------------------------------

DEFAULT_BASE_URL = "https://app.singleops.com"
DEFAULT_TIMEOUT = 30.0
API_PATH_PREFIX = "/api/v1"

# Connection pool sizing — httpx best practice
DEFAULT_MAX_CONNECTIONS = 100
DEFAULT_MAX_KEEPALIVE_CONNECTIONS = 20
DEFAULT_KEEPALIVE_EXPIRY = 30.0

# Application-level retry (orthogonal to transport-level retries)
DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_RETRY_DELAY = 0.5
DEFAULT_MAX_RETRY_DELAY = 30.0

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


# --- HTTP status → exception dispatch ---------------------------------------


def _extract_request_id(response: httpx.Response) -> str | None:
    """Pull the upstream request id from common header locations."""
    rid = (
        response.headers.get("x-request-id")
        or response.headers.get("x-amzn-requestid")
        or response.headers.get("request-id")
    )
    return str(rid) if rid is not None else None


def _safe_json_or_text(response: httpx.Response) -> Any:
    """Parse response body as JSON; fall back to plain text on parse failure."""
    try:
        return response.json()
    except ValueError:
        return response.text


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Parse the ``Retry-After`` header (RFC 7231 §7.1.3) as a float seconds value."""
    with contextlib.suppress(ValueError, TypeError):
        ra_header = response.headers.get("retry-after")
        if ra_header:
            return float(ra_header)
    return None


def _msg_not_found(r: httpx.Response) -> str:
    return f"SingleOps resource not found: {r.url}"


def _msg_auth(r: httpx.Response) -> str:
    return (
        f"SingleOps rejected the request (HTTP {r.status_code}). "
        "Check SINGLEOPS_USER_EMAIL and SINGLEOPS_USER_TOKEN. "
        "API access requires the MAX plan; contact support@singleops.com."
    )


def _msg_rate_limit(_: httpx.Response) -> str:
    return "SingleOps rate limit hit (HTTP 429). Slow down."


def _msg_server_error(r: httpx.Response) -> str:
    return f"SingleOps server error (HTTP {r.status_code})"


_STATUS_DISPATCH: list[
    tuple[
        Callable[[int], bool],
        type[SingleopsError],
        Callable[[httpx.Response], str],
    ]
] = [
    (lambda c: c == 404, SingleopsNotFoundError, _msg_not_found),
    (lambda c: c in (401, 403), SingleopsAuthError, _msg_auth),
    (lambda c: c == 429, SingleopsRateLimitError, _msg_rate_limit),
    (lambda c: 500 <= c < 600, SingleopsAPIError, _msg_server_error),
]


# --- Internal helpers ------------------------------------------------------


def _retry_delay(attempt: int, retry_after: float | None = None) -> float:
    """Exponential backoff with full jitter, clamped to [0.5, 30] seconds."""
    if retry_after is not None:
        return min(float(retry_after), DEFAULT_MAX_RETRY_DELAY)
    delay = min(DEFAULT_BASE_RETRY_DELAY * (2**attempt), DEFAULT_MAX_RETRY_DELAY)
    return float(delay * random.uniform(0.5, 1.0))  # full jitter


class SingleopsClient:
    """Async client for the SingleOps Public API.

    Auth: pass ``user_email`` (API user email) and ``user_token`` (API user
    secret token). The pair is sent in the request body for POST requests
    and as URL query parameters for GET requests, per the SingleOps API
    docs. Provision the API user by emailing support@singleops.com from the
    account owner; API access is gated to the MAX plan.
    """

    def __init__(
        self,
        user_email: str | None = None,
        user_token: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        user_email = user_email or os.environ.get("SINGLEOPS_USER_EMAIL")
        user_token = user_token or os.environ.get("SINGLEOPS_USER_TOKEN")

        if not user_email:
            raise SingleopsAuthError(
                "SingleOps credentials missing. Set SINGLEOPS_USER_EMAIL "
                "(the API user's email; contact support@singleops.com to provision)."
            )
        if not user_token:
            raise SingleopsAuthError(
                "SingleOps credentials missing. Set SINGLEOPS_USER_TOKEN "
                "(the API user's secret token issued by SingleOps support)."
            )

        assert user_email is not None
        assert user_token is not None
        self._user_email: str = user_email
        self._user_token: str = user_token
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries

        # Build shared httpx.AsyncClient with pooling + transport retries.
        transport = httpx.AsyncHTTPTransport(retries=3)
        limits = httpx.Limits(
            max_connections=DEFAULT_MAX_CONNECTIONS,
            max_keepalive_connections=DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=DEFAULT_KEEPALIVE_EXPIRY,
        )
        timeout_obj = httpx.Timeout(
            timeout,
            connect=10.0,
            read=timeout,
            write=10.0,
            pool=5.0,
        )
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout_obj,
            limits=limits,
            transport=transport,
            headers={
                "User-Agent": f"singleops-mcp/{__version__}",
                "Accept": "application/json",
            },
            follow_redirects=False,
        )

    # --- Context manager ------------------------------------------------------

    async def __aenter__(self) -> SingleopsClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Flush keepalive connections and release the httpx client."""
        await self._client.aclose()

    # --- Auth helpers ---------------------------------------------------------

    def _auth_params(self) -> dict[str, str]:
        """Auth params appended to GET URLs / POST bodies."""
        return {"user_email": self._user_email, "user_token": self._user_token}

    # --- Request execution ----------------------------------------------------

    def _build_get_url(
        self,
        path: str,
        params: dict[str, Any] | None,
    ) -> str:
        """Compose full URL for GET, including auth as URL params."""
        all_params: dict[str, Any] = {**self._auth_params(), **(params or {})}
        clean = {k: str(v) for k, v in all_params.items() if v is not None}
        query = urlencode(clean, doseq=True)
        suffix = f"?{query}" if query else ""
        return f"{API_PATH_PREFIX}{path}{suffix}"

    def _build_post_body(
        self,
        json: Any,
    ) -> dict[str, Any]:
        """For POST requests: merge auth into the body dict."""
        body: dict[str, Any] = {}
        if isinstance(json, dict):
            body.update(json)
        # Auth fields go alongside (or override if user supplied them)
        body.update(self._auth_params())
        return body

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        """Issue an authenticated request with retry on transient errors."""
        method_upper = method.upper()
        if method_upper == "GET":
            url_path = self._build_get_url(path, params)
            full_url = f"{self._base_url}{url_path}"
            body: dict[str, Any] | None = None
        else:
            # POST/PUT/PATCH/DELETE: auth goes in the body alongside the user payload.
            url_path = f"{API_PATH_PREFIX}{path}"
            full_url = f"{self._base_url}{url_path}"
            body = self._build_post_body(json)

        last_exc: SingleopsError | None = None
        for attempt in range(self._max_retries + 1):
            log.info("request.start", method=method_upper, path=url_path, attempt=attempt)
            t0 = time.monotonic()
            try:
                response = await self._client.request(
                    method_upper,
                    full_url,
                    json=body,
                )
            except httpx.HTTPError as exc:
                duration_ms = (time.monotonic() - t0) * 1000
                log.warning(
                    "request.connection_error",
                    method=method_upper,
                    path=url_path,
                    error=str(exc),
                    duration_ms=round(duration_ms, 1),
                )
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise SingleopsConnectionError(
                    f"Network failure calling SingleOps {method_upper} {url_path}: {exc}",
                ) from exc

            duration_ms = (time.monotonic() - t0) * 1000
            log.info(
                "request.end",
                method=method_upper,
                path=url_path,
                status=response.status_code,
                duration_ms=round(duration_ms, 1),
            )

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                delay = _retry_delay(attempt, _parse_retry_after(response))
                log.warning(
                    "request.retry",
                    method=method_upper,
                    path=url_path,
                    status=response.status_code,
                    attempt=attempt,
                    delay=round(delay, 2),
                )
                await asyncio.sleep(delay)
                continue

            if 200 <= response.status_code < 300:
                text = response.text
                if not text:
                    return None
                try:
                    return response.json()
                except ValueError:
                    return text

            try:
                self._raise_for_status(response)
            except SingleopsRateLimitError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    delay = _retry_delay(attempt, exc.retry_after)
                    log.warning("request.retry_after_429", delay=round(delay, 2))
                    await asyncio.sleep(delay)
                    continue
                raise
            except (
                SingleopsAPIError,
                SingleopsAuthError,
                SingleopsNotFoundError,
            ):
                raise
            except SingleopsError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Map a non-2xx response to the most specific typed exception.

        Uses the ``_STATUS_DISPATCH`` table (defined at module level). Adding
        a new status code = one row, no new branches.
        """
        request_id = _extract_request_id(response)
        body = _safe_json_or_text(response)
        retry_after = _parse_retry_after(response)

        for matcher, exc_cls, msg_fn in _STATUS_DISPATCH:
            if matcher(response.status_code):
                if exc_cls is SingleopsRateLimitError:
                    raise exc_cls(
                        msg_fn(response),
                        http_status=response.status_code,
                        request_id=request_id,
                        body=body,
                        retry_after=retry_after,
                    )
                raise exc_cls(
                    msg_fn(response),
                    http_status=response.status_code,
                    request_id=request_id,
                    body=body,
                )

        # Fallback for any 3xx or other non-2xx we haven't classified.
        raise SingleopsAPIError(
            f"SingleOps returned HTTP {response.status_code}",
            http_status=response.status_code,
            request_id=request_id,
            body=body,
        )

    # ----- Resource methods ---------------------------------------------------
    #
    # Endpoints documented at:
    #   https://docs.singleops.com/hc/en-us/articles/10379162996119-Lead-Entry-API
    #   https://docs.singleops.com/hc/en-us/articles/360050109894-SingleOps-API
    #

    async def list_operations(self) -> Any:
        """List operations (divisions: e.g. Maintenance, Install, Irrigation).

        GET /api/v1/operations
        Returns: list of operation objects with id, name, and division fields.
        """
        return await self._request("GET", "/operations")

    async def list_custom_inputs(self) -> Any:
        """List custom input fields configured for the account.

        GET /api/v1/custom_inputs
        Returns: list of custom-input definitions for leads, jobs, clients, items.
        """
        return await self._request("GET", "/custom_inputs")

    async def search_clients(
        self,
        search_field: str,
        search_term: str,
        page: int = 1,
    ) -> Any:
        """Search clients by email or phone (prefix match, up to 50 per page).

        GET /api/v1/clients/search_by_field?search_field=email|phone&search_term=...
        Returns: 0-50 matching clients; paginate with the `page` parameter.
        """
        if search_field not in {"email", "phone"}:
            raise ValueError("search_field must be 'email' or 'phone'")
        if not search_term:
            raise ValueError("search_term is required")
        if page < 1:
            raise ValueError("page must be >= 1")
        return await self._request(
            "GET",
            "/clients/search_by_field",
            params={
                "search_field": search_field,
                "search_term": search_term,
                "page": page,
            },
        )

    async def iter_search_clients(
        self,
        search_field: str,
        search_term: str,
        max_pages: int = 20,
    ) -> Any:
        """Async generator that auto-paginates client search results.

        Each yield is the raw page response. Stops when the page returns
        fewer than 50 results or `max_pages` is reached.
        """
        for page_num in range(1, max_pages + 1):
            result = await self.search_clients(
                search_field=search_field,
                search_term=search_term,
                page=page_num,
            )
            yield result
            # Heuristic: stop if result list has fewer than 50 entries.
            if isinstance(result, list) and len(result) < 50:
                return
            if isinstance(result, dict):
                items = result.get("results") or result.get("data") or []
                if isinstance(items, list) and len(items) < 50:
                    return

    async def create_lead(
        self,
        operation_id: int,
        *,
        client_id: int | None = None,
        portal_lead: dict[str, Any] | None = None,
        name: str | None = None,
        notes: str | None = None,
        visit_stage_id: int = 8,
        custom_fields: dict[str, Any] | None = None,
        bill_addr_1: str | None = None,
        bill_addr_2: str | None = None,
        bill_addr_city: str | None = None,
        bill_addr_state: str | None = None,
        bill_addr_postal_code: str | None = None,
        tags: list[str] | None = None,
        sales_rep_id: int | None = None,
        job_task_create: bool = False,
        task: dict[str, Any] | None = None,
    ) -> Any:
        """Create a new lead (Job) in SingleOps.

        POST /api/v1/jobs
        Two modes:
          1. Existing client: pass ``client_id``.
          2. New client: pass ``portal_lead`` dict with first_name, last_name,
             email, phone, mobile, address, etc.

        Returns dict like ``{"success": true, "error": null, "id": 123456}``.
        """
        body: dict[str, Any] = {
            "operation_id": operation_id,
            "visit": {"visit_stage_id": visit_stage_id},
        }
        if client_id is not None:
            body["client_id"] = client_id
        if portal_lead is not None:
            body["portal_lead"] = portal_lead
        if name is not None:
            body["name"] = name
        if notes is not None:
            body["notes"] = notes
        if custom_fields:
            for k, v in custom_fields.items():
                body[k] = v
        if bill_addr_1 is not None:
            body["bill_addr_1"] = bill_addr_1
        if bill_addr_2 is not None:
            body["bill_addr_2"] = bill_addr_2
        if bill_addr_city is not None:
            body["bill_addr_city"] = bill_addr_city
        if bill_addr_state is not None:
            body["bill_addr_state"] = bill_addr_state
        if bill_addr_postal_code is not None:
            body["bill_addr_postal_code"] = bill_addr_postal_code
        if tags:
            body["tags"] = tags
        if sales_rep_id is not None:
            body["sales_rep_id"] = sales_rep_id
        if job_task_create and task is not None:
            body["job_task_create"] = True
            body["task"] = task

        return await self._request("POST", "/jobs", json=body)
