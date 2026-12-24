"""Shared HTTP behavior for Jira and Confluence REST clients.

Credentials are sent only to the configured origin. The single redirect hop a
download may follow is fetched without them.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from threading import Lock, get_ident, local
from typing import Any, Protocol, TypedDict, Unpack
from urllib.parse import urlparse

import requests

from harborrag_adapters.connectors.exceptions import (
    AuthenticationError,
    AuthorizationError,
    FetchError,
    ItemNotFoundError,
    RateLimitError,
    RefusedResponseError,
)
from harborrag_adapters.connectors.policies.http import (
    ResponseTooLargeError,
    read_capped_content,
    read_capped_json,
    require_same_origin_url,
    retry_delay_seconds,
    safe_response_error_detail,
    same_origin,
)
from harborrag_adapters.connectors.policies.network import (
    DestinationPolicy,
    guarded_session,
    redirect_location,
)
from harborrag_adapters.connectors.rate_limiting import (
    ConnectorRateLimiter,
    LocalIntervalRateLimiter,
    RateLimitIdentity,
)

_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_TRUSTED_MEDIA_REDIRECT_HOSTS = frozenset({"api.media.atlassian.com"})


class _RequestOptions(TypedDict, total=False):
    """Keyword arguments the Atlassian clients pass through to ``requests``."""

    params: Mapping[str, Any] | None
    json: Mapping[str, Any]
    headers: Mapping[str, str]
    stream: bool
    allow_redirects: bool


def _is_trusted_redirect(location: str, base_url: str) -> bool:
    """Return whether a redirect target is safe to follow.

    Cloud attachment downloads redirect once to Atlassian's media platform with a
    short-lived, file-scoped signed URL in the query string. That hop is safe to
    follow without our credentials. Any other HTTPS target must share the base
    URL's origin.
    """
    parsed = urlparse(location)
    if parsed.scheme.lower() != "https":
        return False
    if (parsed.hostname or "").lower() in _TRUSTED_MEDIA_REDIRECT_HOSTS:
        return True
    return same_origin(location, base_url)


class AtlassianHttpConfig(Protocol):
    """Configuration fields shared by the two Atlassian HTTP clients.

    Attributes:
        requests_per_minute: Request budget of each API lane, REST or attachment.
        request_timeout_seconds: Timeout for each HTTP request.
        max_retries: Retries after the first attempt for retryable responses.
        backoff_factor: Base delay in seconds for exponential retry backoff.
        max_attachment_size_bytes: Download size cap, or None for no cap.
    """

    requests_per_minute: int
    request_timeout_seconds: float
    max_retries: int
    backoff_factor: float
    max_attachment_size_bytes: int | None


@dataclass(frozen=True, slots=True)
class AtlassianClientContext:
    """Stable HTTP and rate-limit identity for one Atlassian client.

    Attributes:
        base_url: Configured site URL. Requests and redirects stay on its origin.
        provider_label: Product name used in error and log messages.
        logger: Logger for retry warnings.
        rate_limit_identity: Identity whose lanes the rate limiter throttles.
    """

    base_url: str
    provider_label: str
    logger: logging.Logger
    rate_limit_identity: RateLimitIdentity


class AtlassianRestClient[ConfigT: AtlassianHttpConfig]:
    """Rate-limited requests client with shared errors and download safety.

    Args:
        config: HTTP limits, retries and download cap of the connection.
        context: Base URL, labels, logger and rate-limit identity.
        rate_limiter: Shared rate limiter, else a local interval limiter.
        destination_policy: Hosts the client may reach and who observes its
            responses. Public addresses only when omitted.
    """

    def __init__(
        self,
        config: ConfigT,
        *,
        context: AtlassianClientContext,
        rate_limiter: ConnectorRateLimiter | None = None,
        destination_policy: DestinationPolicy | None = None,
    ) -> None:
        self.config = config
        self.base_url = context.base_url.rstrip("/")
        self._destination_policy = destination_policy or DestinationPolicy()
        self._connector = context.provider_label.casefold()
        self.session = guarded_session(self._destination_policy, connector=self._connector)
        self.session.headers.update({"Accept": "application/json"})
        self._redirect_session = guarded_session(
            self._destination_policy, connector=self._connector
        )
        self._owner_thread = get_ident()
        self._thread_sessions = local()
        self._sessions = {self.session, self._redirect_session}
        self._sessions_lock = Lock()
        self._provider_label = context.provider_label
        self._logger = context.logger
        self._rate_limit_identity = context.rate_limit_identity
        self._rate_limiter = rate_limiter or LocalIntervalRateLimiter()

    def _json_response(
        self,
        method: str,
        url: str,
        endpoint: str,
        **kwargs: Unpack[_RequestOptions],
    ) -> dict[str, Any]:
        """Send a request and require a JSON object response."""
        kwargs.setdefault("stream", True)
        response = self._request(method, url, **kwargs)
        try:
            payload = read_capped_json(response)
        except ResponseTooLargeError as exc:
            raise RefusedResponseError(
                f"{self._provider_label} response exceeded byte limit for {endpoint}"
            ) from exc
        except ValueError as exc:
            raise FetchError(
                f"{self._provider_label} returned non-JSON response for {endpoint}"
            ) from exc
        if not isinstance(payload, dict):
            raise FetchError(
                f"{self._provider_label} returned invalid JSON for {endpoint}: expected an object"
            )
        return payload

    def _download_bytes(
        self,
        url: str,
        *,
        label: str,
        max_bytes: int | None = None,
    ) -> bytes | None:
        """Download a capped body, following at most one trusted media redirect."""
        try:
            safe_url = require_same_origin_url(url, self.base_url, label=label)
        except ValueError as exc:
            raise RefusedResponseError(str(exc)) from exc
        response = self._request(
            "GET",
            safe_url,
            headers={"Accept": "*/*"},
            stream=True,
            allow_redirects=False,
        )
        if 300 <= response.status_code < 400:
            response = self._follow_trusted_redirect(response, label=label)
        try:
            configured_cap = self.config.max_attachment_size_bytes
            caps = tuple(cap for cap in (configured_cap, max_bytes) if cap is not None)
            content = read_capped_content(response, min(caps) if caps else None)
        except ResponseTooLargeError as exc:
            raise RefusedResponseError(str(exc)) from exc
        return content or None

    def _follow_trusted_redirect(
        self,
        response: requests.Response,
        *,
        label: str,
    ) -> requests.Response:
        """Follow a single validated redirect hop without forwarding our credentials.

        The Location comes from the configured origin, not from page content.
        Targets other than the same origin or Atlassian's media platform are
        refused. The trusted target is fetched anonymously, so the Confluence or
        Jira credentials never reach another origin.
        """
        location = redirect_location(response.headers.get("Location") or "")
        response.close()
        if not location or not _is_trusted_redirect(location, self.base_url):
            raise RefusedResponseError(f"{label} refused HTTP redirect {response.status_code}")
        try:
            follow_up = self._redirect_session.get(
                location,
                headers={"Accept": "*/*"},
                timeout=self.config.request_timeout_seconds,
                stream=True,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise FetchError(f"{label} redirect request failed: {type(exc).__name__}") from None
        if follow_up.status_code >= 400:
            detail = safe_response_error_detail(follow_up)
            raise FetchError(
                f"{label} redirect target failed with HTTP {follow_up.status_code}: {detail}"
            )
        if 300 <= follow_up.status_code < 400:
            raise RefusedResponseError(
                f"{label} refused chained HTTP redirect {follow_up.status_code}"
            )
        return follow_up

    def _request(
        self,
        method: str,
        url: str,
        **kwargs: Unpack[_RequestOptions],
    ) -> requests.Response:
        """Send one HTTP request with rate limiting and retry handling."""
        last_error: Exception | None = None
        for attempt in range(self.config.max_retries + 1):
            self._acquire(url)
            try:
                response = self._session_for_thread().request(
                    method,
                    url,
                    timeout=self.config.request_timeout_seconds,
                    **kwargs,
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt == self.config.max_retries:
                    raise FetchError(
                        f"{self._provider_label} request failed: {type(exc).__name__}"
                    ) from None
                self._sleep(attempt, exc)
                continue

            if response.status_code == 401:
                raise AuthenticationError(safe_response_error_detail(response), status_code=401)
            if response.status_code == 403:
                raise AuthorizationError(safe_response_error_detail(response), status_code=403)
            if response.status_code == 429 and attempt == self.config.max_retries:
                raise RateLimitError(safe_response_error_detail(response), status_code=429)
            if response.status_code not in _RETRYABLE_STATUS or attempt == self.config.max_retries:
                if response.status_code == 404:
                    detail = safe_response_error_detail(response)
                    raise ItemNotFoundError(
                        f"{self._provider_label} request failed with HTTP 404: {detail}",
                        status_code=404,
                        detail=detail,
                    )
                if response.status_code >= 400:
                    detail = safe_response_error_detail(response)
                    raise FetchError(
                        f"{self._provider_label} request failed with HTTP "
                        f"{response.status_code}: {detail}",
                        status_code=response.status_code,
                        detail=detail,
                    )
                return response

            last_error = FetchError(
                f"{self._provider_label} request returned HTTP {response.status_code}"
            )
            headers = response.headers
            response.close()
            self._sleep(attempt, last_error, headers)

        raise FetchError(f"{self._provider_label} request failed") from last_error

    def close(self) -> None:
        """Close the connector-owned HTTP connection pool."""
        with self._sessions_lock:
            sessions = tuple(self._sessions)
            self._sessions.clear()
        for session in sessions:
            session.close()

    def _session_for_thread(self) -> requests.Session:
        """Return an independently pooled session for concurrent descriptors."""
        if get_ident() == self._owner_thread:
            return self.session
        session: requests.Session | None = getattr(self._thread_sessions, "session", None)
        if session is not None:
            return session
        session = guarded_session(self._destination_policy, connector=self._connector)
        session.headers.update(self.session.headers)
        session.auth = self.session.auth
        session.cookies.update(self.session.cookies)
        session.verify = self.session.verify
        session.cert = self.session.cert
        session.proxies.update(self.session.proxies)
        with self._sessions_lock:
            self._sessions.add(session)
        self._thread_sessions.session = session
        return session

    def _acquire(self, url: str) -> None:
        """Throttle requests in the source API-family lane."""
        path = urlparse(url).path.lower()
        api_family = "rest" if "/rest/api/" in path or "/api/v2/" in path else "attachment"
        self._rate_limiter.acquire(
            self._rate_limit_identity.scope(api_family),
            requests_per_minute=self.config.requests_per_minute,
        )

    def _sleep(
        self,
        attempt: int,
        error: Exception,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Sleep before retrying, honoring provider retry headers."""
        fallback_delay = self.config.backoff_factor * (2**attempt)
        delay = retry_delay_seconds(headers, fallback_delay)
        self._logger.warning(
            "Retrying %s request after %s, attempt %d/%d",
            self._provider_label,
            type(error).__name__,
            attempt + 1,
            self.config.max_retries,
        )
        if delay > 0:
            time.sleep(delay)
