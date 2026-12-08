"""Wire the API key verifier of the MCP server and the HTTP API to the control database.

The factory never runs migrations, because the API owns the schema. A missing
``acl_api_keys`` table therefore surfaces as ``AuthStoreUnavailable`` on the
first request (denied) rather than as a startup crash. The connection uses the
role in ``HARBORRAG_CONTROL_DB_URL``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from harborrag_engine.security import ApiKeyVerificationService

if TYPE_CHECKING:
    from harborrag_runtime.config.settings import RuntimeSettings


def build_api_key_verification(settings: RuntimeSettings) -> ApiKeyVerificationService:
    """Return the key verifier: one indexed SELECT per request, misses kept for seconds.

    It has a small pool of its own, so authentication never queues behind the reader
    tools' connections, and a dead connection fails fast instead of hanging a request.

    Args:
        settings: Runtime settings naming the control database and the environment.

    Returns:
        The verifier for keys of ``settings.env``.
    """
    from harborrag_adapters.repositories.database.control_plane.engine import (
        create_control_plane_engine,
        create_session_factory,
    )
    from harborrag_adapters.repositories.database.control_plane.mcp_api_keys import (
        SqlApiKeyReader,
    )

    engine = create_control_plane_engine(
        settings.control_db_url.get_secret_value(),
        pool_size=2,
        max_overflow=3,
        pool_pre_ping=True,
    )
    reader = SqlApiKeyReader(create_session_factory(engine))
    return ApiKeyVerificationService(reader, environment=settings.env)
