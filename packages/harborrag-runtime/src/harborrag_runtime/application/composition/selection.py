"""Selection of the configured application and access services, free of API-only dependencies.

Runtime imports stay inside the functions so importing this module stays cheap.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from harborrag_core.observability.log_events import log_event

from ..ports import BaseAppService

if TYPE_CHECKING:
    from collections.abc import Callable

    from harborrag_core.schemas.ids import ApiKeyId
    from harborrag_runtime.composition.access import AccessAdminResources, AccessResources
    from harborrag_runtime.config.settings import RuntimeSettings

logger = logging.getLogger("harborrag.runtime.application.composition.selection")


def select_app_service() -> tuple[BaseAppService, str]:
    """Compose the app service for the API after checking the parser catalog.

    A missing catalog file is logged and left to ingestion to report, so an
    API without ingestion configuration still starts.

    Returns:
        The app service and the name of its composition mode.

    Raises:
        ParserConfigurationError: The parser catalog file exists but is invalid.
    """
    from harborrag_runtime.config import load_parser_catalog
    from harborrag_runtime.config.settings import RuntimeSettings

    settings = RuntimeSettings()
    if settings.parser_config_path.is_file():
        load_parser_catalog(settings.parser_config_path)
    else:
        log_event(
            logger,
            "composition.parser_catalog_missing",
            level=logging.WARNING,
            config_path=str(settings.parser_config_path),
            hint=(
                "Set HARBORRAG_PARSER_CONFIG_PATH to the parser catalog file; "
                "its startup check was skipped and ingestion reports the missing file."
            ),
        )
    return _app_service_from(settings), "production"


def select_access_resources() -> AccessResources:
    """Build the API's access service from environment settings, without connecting.

    Returns:
        Resources the caller starts with ``start``, which refuses a login that can write
        to the access tables, and closes with ``aclose``.

    Raises:
        HarborConfigurationError: The access database setting is missing, malformed or
            names a database the access store cannot use.
    """
    from harborrag_runtime.composition.access import open_access_resources
    from harborrag_runtime.config.settings import RuntimeSettings

    return open_access_resources(RuntimeSettings())


def select_access_admin_service(*, forget_key: Callable[[ApiKeyId], None]) -> AccessAdminResources:
    """Build the API's access admin service from environment settings, without connecting.

    It writes and reads through the control database owner login, never the read-only
    access login.

    Args:
        forget_key: Drops a revoked key's cached contexts in this process, such as the
            API's ``AccessService.forget_key``.

    Returns:
        Resources the caller closes with ``aclose``.
    """
    from harborrag_runtime.composition.access import open_access_admin
    from harborrag_runtime.config.settings import RuntimeSettings

    return open_access_admin(RuntimeSettings(), forget_key=forget_key)


def runtime_app_service(*, settings: RuntimeSettings | None = None) -> BaseAppService:
    """Compose the CLI service from validated settings, defaulting to the environment."""
    from harborrag_runtime.config.settings import RuntimeSettings

    return _app_service_from(settings if settings is not None else RuntimeSettings())


def get_app_service() -> BaseAppService:
    """Compose the API's app service without reporting its composition mode."""
    service, _ = select_app_service()
    return service


def _app_service_from(settings: RuntimeSettings) -> BaseAppService:
    """Build the production composition and the app service on top of it."""
    from harborrag_runtime.composition import CompositionRoot

    from .service import AppService

    composition = CompositionRoot.production(settings)
    return AppService(composition, settings)
