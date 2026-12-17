"""Microsoft Graph client protocol and requests-based implementation."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

import requests

from harborrag_adapters.connectors.exceptions import (
    AuthenticationError,
    AuthorizationError,
    FetchError,
    RateLimitError,
    RefusedResponseError,
)
from harborrag_adapters.connectors.policies.http import (
    DEFAULT_MAX_RETRY_DELAY_SECONDS,
    ResponseTooLargeError,
    read_capped_content,
    read_capped_json,
    require_same_origin_url,
    retry_delay_seconds,
    safe_response_error_detail,
)
from harborrag_adapters.connectors.policies.network import DestinationPolicy, guarded_session
from harborrag_adapters.connectors.rate_limiting import (
    ConnectorRateLimiter,
    LocalIntervalRateLimiter,
    RateLimitIdentity,
)

from .config import SharePointAuthMode, SharePointSiteConfig
from .delegated import (
    DELEGATED_SCOPE,
    DelegatedTokenCache,
    default_token_cache_path,
    identity_url,
    login_hint,
)
from .permissions import reject_broad_delegated_scopes, reject_broad_permissions

logger = logging.getLogger("harborrag.adapters.connectors.sharepoint")
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class SharePointClient(Protocol):
    """Small Microsoft Graph API surface needed by ``SharePointConnector``."""

    def get_json(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return a decoded Microsoft Graph response object."""
        pass

    def get_bytes(self, endpoint: str) -> bytes:
        """Return bytes downloaded from a Microsoft Graph endpoint."""
        pass

    def close(self) -> None:
        """Release connector-owned HTTP resources."""
        pass


class _RequestsGraphClient:
    """Authenticated, rate-limited Microsoft Graph client.

    Graph throttles per app registration and tenant, so every worker that
    shares them draws from one lane of the shared rate limiter.

    Args:
        config: SharePoint site settings, including credentials and retry limits.
        rate_limiter: Shared limiter for Graph requests. A local one is used
            when omitted.
        destination_policy: Hosts the client may reach and who observes its
            responses. Public addresses only when omitted.
    """

    def __init__(
        self,
        config: SharePointSiteConfig,
        *,
        rate_limiter: ConnectorRateLimiter | None = None,
        destination_policy: DestinationPolicy | None = None,
    ) -> None:
        self.config = config
        self.session = guarded_session(
            destination_policy or DestinationPolicy(), connector="sharepoint"
        )
        self.session.headers.update({"Accept": "application/json"})
        self._rate_limit_identity = RateLimitIdentity.from_http_source(
            connector_type="sharepoint",
            deployment_type=str(config.auth_mode),
            base_url=config.graph_api_url,
            credential_parts=(str(config.tenant_id or ""), str(config.client_id or "")),
        )
        self._rate_limiter = rate_limiter or LocalIntervalRateLimiter()
        self._token: str | None = None
        self._token_expires_at = 0.0

    def get_json(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """GET a Graph endpoint and decode its JSON body."""
        response = self._request("GET", self._api_url(endpoint), params=params)
        try:
            payload = read_capped_json(response)
        except ResponseTooLargeError as exc:
            raise RefusedResponseError(
                f"Microsoft Graph response exceeded byte limit for {endpoint}"
            ) from exc
        except ValueError as exc:
            raise FetchError(f"Microsoft Graph returned non-JSON for {endpoint}") from exc
        if not isinstance(payload, dict):
            raise FetchError(f"Microsoft Graph returned invalid JSON for {endpoint}")
        return payload

    def get_bytes(self, endpoint: str) -> bytes:
        """GET a Graph endpoint that returns file bytes, capped by size limit.

        Args:
            endpoint: The Graph path, relative to the API root.

        Returns:
            The response body.

        Raises:
            RefusedResponseError: The body is larger than the configured size limit.
            FetchError: The connection broke or the body ended early after the
                headers arrived. It is retryable and names no URL.
        """
        response = self._request("GET", self._api_url(endpoint), headers={"Accept": "*/*"})
        try:
            return read_capped_content(response, self.config.max_file_size_bytes)
        except ResponseTooLargeError as exc:
            raise RefusedResponseError(str(exc)) from exc
        except requests.RequestException as exc:
            raise FetchError(f"Microsoft Graph download failed: {type(exc).__name__}") from None

    def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> requests.Response:
        """Send one streamed Graph request with auth, shared rate limiting and retries.

        A 401 is retried once with a fresh token, since the cached one may have
        expired during a retry wait or been revoked early. A second 401 means the
        credentials are rejected.
        """
        last_error: Exception | None = None
        request_headers = dict(headers or {})
        refreshed = False

        for attempt in range(self.config.max_retries + 1):
            try:
                response = self._send(method, url, request_headers, params=params)
                if response.status_code == 401 and not refreshed and self._can_refresh_token():
                    refreshed = True
                    response.close()
                    self._discard_token()
                    response = self._send(method, url, request_headers, params=params)
            except requests.RequestException as exc:
                last_error = exc
                if attempt == self.config.max_retries:
                    raise FetchError(
                        f"Microsoft Graph request failed: {type(exc).__name__}"
                    ) from None
                self._sleep(attempt, exc)
                continue

            final_attempt = attempt == self.config.max_retries or self._retry_after_too_long(
                response
            )
            self._raise_for_final_status(response, final_attempt=final_attempt)
            if response.status_code not in _RETRYABLE_STATUS or final_attempt:
                return response

            last_error = FetchError(f"Microsoft Graph request returned HTTP {response.status_code}")
            retry_headers = response.headers
            response.close()
            self._sleep(attempt, last_error, retry_headers)

        raise FetchError("Microsoft Graph request failed") from last_error

    def _send(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        *,
        params: dict[str, Any] | None,
    ) -> requests.Response:
        """Send one streamed attempt, fetching the token again since a retry can outlive it."""
        headers["Authorization"] = f"Bearer {self._access_token()}"
        self._acquire()
        return self.session.request(
            method,
            url,
            headers=headers,
            params=params,
            stream=True,
            timeout=self.config.request_timeout_seconds,
        )

    @staticmethod
    def _retry_after_too_long(response: requests.Response) -> bool:
        """Whether Graph asks for a longer wait than one retry may sleep.

        Retrying before ``Retry-After`` only earns another throttle, so such a
        response ends the request at once with its typed error instead of
        retrying early. A listing then fails, so discovery is retried later
        rather than finishing with files unseen.
        """
        if response.status_code not in _RETRYABLE_STATUS:
            return False
        requested = retry_delay_seconds(response.headers, 0.0, max_delay=math.inf, jitter=False)
        if requested <= DEFAULT_MAX_RETRY_DELAY_SECONDS:
            return False
        logger.warning(
            "Microsoft Graph asked to retry after %.0fs, beyond the %.0fs retry wait; not retrying",
            requested,
            DEFAULT_MAX_RETRY_DELAY_SECONDS,
        )
        return True

    def _can_refresh_token(self) -> bool:
        """Whether a new token can be obtained; a configured one is used as-is."""
        return self.config.auth_mode != SharePointAuthMode.ACCESS_TOKEN

    def _discard_token(self) -> None:
        self._token = None
        self._token_expires_at = 0.0

    def _raise_for_final_status(self, response: requests.Response, *, final_attempt: bool) -> None:
        """Raise the typed error for a response that will not be retried.

        A 401 means the credentials are rejected, which is fatal for the run. A
        403 means the app lacks access to that resource, which callers handle
        per item, or as fatal when it is the configured site itself.
        """
        status = response.status_code
        if status == 401:
            raise AuthenticationError(self._graph_error_detail(response), status_code=401)
        if status == 403:
            raise AuthorizationError(self._graph_error_detail(response), status_code=403)
        if status in _RETRYABLE_STATUS and not final_attempt:
            return
        if status == 429:
            raise RateLimitError(self._graph_error_detail(response), status_code=429)
        if status >= 400:
            raise FetchError(
                f"Microsoft Graph request failed with HTTP "
                f"{status}: {self._graph_error_detail(response)}",
                status_code=status,
            )

    def _graph_error_detail(self, response: requests.Response) -> str:
        """Return a Graph error body without the bearer token the request carried."""
        return safe_response_error_detail(
            response, known_secrets=(self.config.access_token, self._token)
        )

    def _access_token(self) -> str:
        """Return the configured token, or a cached or new one for the auth mode.

        Client credentials request an app-only token. Device code redeems the
        signed-in user's cached refresh token and stores the rotated one. A
        rejected refresh adds the sign-in hint, because only signing in again
        recovers an expired or revoked refresh token.
        """
        if self.config.auth_mode == SharePointAuthMode.ACCESS_TOKEN and self.config.access_token:
            reject_broad_permissions(self.config.access_token)
            return self.config.access_token
        if self._token and time.monotonic() < self._token_expires_at - 60:
            return self._token

        cache = self._delegated_cache()
        form = self._token_form(cache)
        try:
            response = self._request_token(form)
        except AuthenticationError as exc:
            if cache is None:
                raise
            hint = login_hint(cache.harborrag_tenant_id)
            raise AuthenticationError(f"{exc}; {hint}", status_code=exc.status_code) from exc
        try:
            payload = read_capped_json(response)
        except (ValueError, ResponseTooLargeError) as exc:
            raise AuthenticationError("Microsoft identity returned non-JSON token") from exc

        if not isinstance(payload, dict):
            raise AuthenticationError("Microsoft identity returned invalid JSON token")
        token = payload.get("access_token")
        if not token:
            raise AuthenticationError("Microsoft identity token response missing token")
        reject_broad_permissions(str(token))
        if cache is not None:
            reject_broad_delegated_scopes(str(token))
            rotated = payload.get("refresh_token")
            if rotated:
                cache.save(str(rotated))
        self._token = str(token)
        self._token_expires_at = time.monotonic() + int(payload.get("expires_in") or 3599)
        return self._token

    def _token_form(self, cache: DelegatedTokenCache | None) -> dict[str, str]:
        """Return the OAuth token request body for client credentials or a refresh."""
        if cache is None:
            return {
                "client_id": str(self.config.client_id),
                "client_secret": str(self.config.client_secret),
                "grant_type": "client_credentials",
                "scope": "https://graph.microsoft.com/.default",
            }
        return {
            "client_id": str(self.config.client_id),
            "grant_type": "refresh_token",
            "refresh_token": cache.load_refresh_token(),
            "scope": DELEGATED_SCOPE,
        }

    def _delegated_cache(self) -> DelegatedTokenCache | None:
        """Return the refresh token cache for device code auth, else ``None``."""
        if self.config.auth_mode != SharePointAuthMode.DEVICE_CODE:
            return None
        path = Path(str(self.config.token_cache_path))
        return DelegatedTokenCache(
            path=path,
            tenant_id=str(self.config.tenant_id),
            client_id=str(self.config.client_id),
            harborrag_tenant_id=self._default_cache_tenant(path),
        )

    def _default_cache_tenant(self, path: Path) -> str | None:
        """Return the HarborRAG tenant when ``path`` is its default token file, else ``None``.

        Sign-in errors then name the tenant to sign in for; a custom
        ``token_cache_path`` is signed in with ``--token-cache-path`` instead.
        """
        tenant = self.config.harborrag_tenant_id
        if not tenant:
            return None
        try:
            default = default_token_cache_path(
                tenant, str(self.config.tenant_id), str(self.config.client_id)
            )
        except ValueError:
            return None
        return tenant if default == path else None

    def _request_token(self, form: dict[str, str]) -> requests.Response:
        """POST for an OAuth token, retrying transient failures and 429/5xx.

        A failed response raises with its HTTP status, and the message never
        contains the client secret or refresh token posted in ``form``.
        """
        token_url = identity_url(str(self.config.tenant_id), "token")
        posted_secrets = (
            form.get("client_secret"),
            form.get("refresh_token"),
            str(self.config.tenant_id),
        )
        last_error: Exception | None = None
        for attempt in range(self.config.max_retries + 1):
            try:
                response = self.session.post(
                    token_url,
                    data=form,
                    timeout=self.config.request_timeout_seconds,
                    stream=True,
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt == self.config.max_retries:
                    raise AuthenticationError("Microsoft identity request failed") from exc
                self._sleep(attempt, exc)
                continue

            retryable = response.status_code in _RETRYABLE_STATUS
            if not retryable and response.status_code < 400:
                return response
            if not retryable or attempt == self.config.max_retries:
                raise AuthenticationError(
                    safe_response_error_detail(response, known_secrets=posted_secrets),
                    status_code=response.status_code,
                )

            last_error = AuthenticationError(
                f"Microsoft identity token request returned HTTP {response.status_code}"
            )
            headers = response.headers
            response.close()
            self._sleep(attempt, last_error, headers)

        raise AuthenticationError("Microsoft identity request failed") from last_error

    def close(self) -> None:
        """Close the connector-owned HTTP connection pool and discard its token."""
        self._discard_token()
        self.session.close()

    def _api_url(self, endpoint: str) -> str:
        """Build a Graph API URL while rejecting cross-origin absolute URLs."""
        if endpoint.startswith(("http://", "https://")):
            try:
                return require_same_origin_url(
                    endpoint,
                    self.config.graph_api_url,
                    label="Microsoft Graph",
                )
            except ValueError as exc:
                raise RefusedResponseError(str(exc)) from exc
        return f"{self.config.graph_api_url}/{endpoint.lstrip('/')}"

    def _acquire(self) -> None:
        """Throttle requests through the shared limiter's Graph lane."""
        self._rate_limiter.acquire(
            self._rate_limit_identity.scope("graph"),
            requests_per_minute=self.config.requests_per_minute,
        )

    def _sleep(
        self, attempt: int, error: Exception, headers: Mapping[str, str] | None = None
    ) -> None:
        """Sleep before retrying, honoring provider retry headers when present."""
        fallback_delay = self.config.backoff_factor * (2**attempt)
        delay = retry_delay_seconds(headers, fallback_delay)
        logger.warning(
            "Retrying Microsoft Graph request after %s, attempt %d/%d",
            type(error).__name__,
            attempt + 1,
            self.config.max_retries,
        )
        if delay > 0:
            time.sleep(delay)
