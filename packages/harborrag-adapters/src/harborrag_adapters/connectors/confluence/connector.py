"""Confluence discovery and raw-document loading orchestration."""

from __future__ import annotations

import logging
from collections.abc import Iterator

from harborrag_adapters.connectors.attachments import (
    AttachmentDocumentLoader,
    AttachmentProcessor,
    AttachmentSourceGateway,
    AttachmentSourcePolicy,
    is_attachment_record,
)
from harborrag_adapters.connectors.base import BaseConnector
from harborrag_adapters.connectors.descriptors import ConnectorDocumentDescriptor
from harborrag_adapters.connectors.exceptions import DocumentProcessingError
from harborrag_adapters.connectors.policies.http import verify_credentials
from harborrag_adapters.connectors.policies.network import DestinationPolicy
from harborrag_adapters.connectors.rate_limiting import ConnectorRateLimiter
from harborrag_adapters.parsers import HarborParserRegistry
from harborrag_core.domain.raw_document import RawDocument
from harborrag_core.domain.source import SourceRecord
from harborrag_core.ingestion.connector_contracts import (
    ConnectorCapabilities,
    ConnectorPage,
    ConnectorQuery,
    ConnectorSkip,
)

from .client import ConfluenceClient, _RequestsConfluenceClient
from .config import ConfluenceSpaceConfig
from .content import ConfluenceContentAPI
from .discovery import DISCOVERY_DESCRIPTOR_KEY, ConfluenceDescriptorBuilder
from .mappers import (
    body_html_from_content,
    build_document_metadata,
    build_source_record,
    content_id_from_record,
    display_url,
)
from .policy import ConfluenceQueryPolicyMixin
from .relations import ConfluenceSourceRelationResolver
from .title_resolution import PageTitleResolver

logger = logging.getLogger("harborrag.adapters.connectors.confluence")


class ConfluenceConnector(ConfluenceQueryPolicyMixin, BaseConnector):
    """Connector for Confluence Cloud and Data Center REST APIs.

    Discovery returns page/blogpost records from CQL search. Loading fetches the expanded
    body and optional comments/attachments so parsing receives one complete document.
    """

    provider_name = "confluence"
    capabilities = ConnectorCapabilities(
        pagination=True,
        attachments=True,
        comments=True,
        labels=True,
        incremental_sync=True,
        full_sync=True,
        relationships=True,
        concurrent_describe=True,
    )

    def __init__(
        self,
        config: ConfluenceSpaceConfig,
        *,
        client: ConfluenceClient | None = None,
        parser: HarborParserRegistry | None = None,
        rate_limiter: ConnectorRateLimiter | None = None,
        destination_policy: DestinationPolicy | None = None,
    ) -> None:
        """Initialize provider APIs and shared attachment processing."""
        self.config = config
        self.base_url = config.base_url.rstrip("/")
        self.client = client or _RequestsConfluenceClient(
            config,
            rate_limiter=rate_limiter,
            destination_policy=destination_policy,
        )
        self._content = ConfluenceContentAPI(self.client, config)
        self._attachments = AttachmentProcessor(
            download_fn=self.client.download_bytes,
            base_url=self.base_url,
            parser=parser,
            custom_parsers=config.custom_parsers,
            process_attachment_callback=config.process_attachment_callback,
            max_attachment_size_bytes=config.max_attachment_size_bytes,
            fail_on_error=config.fail_on_error,
            logger_=logger,
            extension_filter=config.attachment_filter(),
        )
        self._attachment_sources = AttachmentSourceGateway(
            download_fn=self.client.download_bytes,
            policy=AttachmentSourcePolicy(
                base_url=self.base_url,
                process_callback=config.process_attachment_callback,
                max_size_bytes=config.max_attachment_size_bytes,
                fail_on_error=config.fail_on_error,
                extensions=config.attachment_filter(),
            ),
            logger_=logger,
        )
        self._attachment_loader = AttachmentDocumentLoader(self._attachment_sources)
        self._descriptors = ConfluenceDescriptorBuilder(
            content=self._content,
            attachments=self._attachment_sources,
            config=config,
            base_url=self.base_url,
        )
        self._relations = ConfluenceSourceRelationResolver()
        self._titles = PageTitleResolver(self._content)

    def bind_run_id(self, run_id: str) -> None:
        """Tag this connector's attachment skip warnings with the caller's run ID."""
        self._attachment_sources.skip_report.run_id = run_id

    @property
    def skipped(self) -> tuple[ConnectorSkip, ...]:
        """Report attachments discovery left out instead of admitting."""
        return self._attachment_sources.skip_report.skipped

    def close(self) -> None:
        """Release the client session when the connector owns one."""
        close = getattr(self.client, "close", None)
        if callable(close):
            close()

    def connect(self) -> None:
        """Verify Confluence credentials once before the first discovery request.

        See `verify_credentials` for how a 403 is remapped the same way a
        bare 401 already is, so a bad credential looks the same shape on
        Confluence and Jira.
        """
        verify_credentials(lambda: self.client.get_json("user/current"), provider="Confluence")

    def discover(self, query: ConnectorQuery | None = None) -> Iterator[SourceRecord]:
        """Search Confluence content or materialize explicitly requested IDs.

        Same label and live-doc filters as search. Skipping a page still walks its children, which
        are judged alone.

        Does not reset the attachment skip report: for explicit content IDs,
        ``discover_page`` replays this method once per page via
        ``BaseConnector``'s generic pagination fallback, including a trailing
        call that only probes whether another page exists. Resetting here
        would wipe out the skips ``describe()`` recorded for the page just
        returned. ``discover_page`` resets once instead, when ``cursor`` is
        ``None``. The trade-off: a caller that invokes ``discover()`` directly
        on a reused connector accumulates skips across calls.
        """
        self._ensure_connected()
        query = query or ConnectorQuery()
        content_ids = self._content_ids_from_query(query)
        yielded = 0
        mode = "explicit" if content_ids else "search"
        logger.info(
            "Confluence discovery started mode=%s limit=%s recursive=%s",
            mode,
            query.limit,
            query.recursive,
        )
        try:
            if content_ids:
                if query.limit is not None and query.limit <= 0:
                    return
                for content_id in self._content.with_children(content_ids, query):
                    record = self._record_for_id(content_id, query)
                    if not self._should_process_content(record.metadata[DISCOVERY_DESCRIPTOR_KEY]):
                        logger.debug("Confluence content filtered out content_id=%s", content_id)
                        continue
                    yielded += 1
                    yield record
                    if query.limit is not None and yielded >= query.limit:
                        return
                return

            cql = self._cql_from_query(query)
            for content in self._content.search(cql):
                content_id = str(content.get("id") or "<unknown>")
                self._validate_content(content, content_id)
                if not self._should_process_content(content):
                    continue
                record = build_source_record(
                    content,
                    base_url=self.base_url,
                    deployment_type=self.config.deployment,
                    default_space_key=self.config.space_key,
                )
                record.metadata[DISCOVERY_DESCRIPTOR_KEY] = content
                record = self._apply_query_policy(record, query)
                yielded += 1
                yield record
                if query.limit is not None and yielded >= query.limit:
                    return
        finally:
            logger.info(
                "Confluence discovery iterator closed mode=%s yielded=%d",
                mode,
                yielded,
            )

    def discover_page(
        self,
        query: ConnectorQuery | None,
        *,
        cursor: str | None,
        page_size: int,
    ) -> ConnectorPage:
        """Use Confluence's Cloud cursor or Data Center offset directly."""
        self._ensure_connected()
        if cursor is None:
            self._attachment_sources.skip_report.reset()
        query = query or ConnectorQuery()
        if self._content_ids_from_query(query):
            page = super().discover_page(query, cursor=cursor, page_size=page_size)
            logger.debug(
                "Confluence discovery page mode=explicit records=%d has_next=%s",
                len(page.records),
                page.next_cursor is not None,
            )
            return page
        cql = self._cql_from_query(query)
        output: list[SourceRecord] = []
        next_cursor = cursor
        while len(output) < page_size:
            content_page, next_cursor = self._content.search_page(
                cql,
                cursor=next_cursor,
                limit=page_size - len(output),
            )
            for content in content_page:
                content_id = str(content.get("id") or "<unknown>")
                self._validate_content(content, content_id)
                if not self._should_process_content(content):
                    continue
                record = build_source_record(
                    content,
                    base_url=self.base_url,
                    deployment_type=self.config.deployment,
                    default_space_key=self.config.space_key,
                )
                record.metadata[DISCOVERY_DESCRIPTOR_KEY] = content
                output.append(self._apply_query_policy(record, query))
            if next_cursor is None:
                break
        page = ConnectorPage(tuple(output), next_cursor)
        logger.debug(
            "Confluence discovery page mode=search records=%d has_next=%s",
            len(page.records),
            page.next_cursor is not None,
        )
        return page

    def load(self, record: SourceRecord) -> RawDocument:
        """Load one expanded Confluence content item as an HTML raw document."""
        if is_attachment_record(record):
            if (
                not self.config.include_attachments
                or record.metadata.get("include_attachments") is False
            ):
                raise DocumentProcessingError("Confluence attachment loading is disabled")
            document = self._attachment_loader.load(record)
            logger.info("Confluence attachment loaded source_id=%s", record.id)
            return document
        content_id = content_id_from_record(record)
        content = self._content.get_content(content_id)
        self._validate_content(content, content_id)

        if not self._should_process_content(content):
            raise DocumentProcessingError(
                f"Confluence content {content_id} does not match content filters"
            )
        include_comments = bool(
            self.config.include_comments and record.metadata.get("include_comments", True)
        )
        comments = self._content.fetch_comments(content_id) if include_comments else []
        attachments = []
        include_attachments = bool(
            self.config.include_attachments
            and record.metadata.get("include_attachments", True)
            and not record.metadata.get("defer_attachments", False)
        )
        if include_attachments:
            attachments = self._attachments.process(self._content.list_attachments(content_id))

        metadata = build_document_metadata(
            self._content.complete_children(content),
            comments=comments,
            attachments=attachments,
        )
        body_html = body_html_from_content(content)
        source_url = display_url(
            self.base_url,
            self.config.deployment,
            metadata.space_key,
            metadata.content_id,
            metadata.title,
        )

        metadata_payload = metadata.to_dict()
        metadata_payload["relations"] = self._relations.merge(
            list(record.metadata.get("relations") or ()),
            html=body_html,
            current_space=metadata.space_key,
            source_version=str(metadata.version),
            resolve_title=self._titles.page_id_for_title,
        )
        metadata_payload["attachment_names"] = list(record.metadata.get("attachment_names") or ())
        metadata_payload["url"] = source_url
        document = RawDocument(
            id=record.id,
            source=source_url,
            content=body_html,
            content_type="text/html",
            metadata=metadata_payload,
            raw=content,
        )
        logger.info(
            "Confluence content loaded content_id=%s comments=%d attachments=%d content_chars=%d",
            content_id,
            len(comments),
            len(attachments),
            len(body_html),
        )
        return document

    def describe(
        self,
        record: SourceRecord,
    ) -> ConnectorDocumentDescriptor:
        """Discover comment/attachment versions and structural relations."""
        descriptor = self._descriptors.describe(record)
        logger.info(
            "Confluence content described source_id=%s comments=%d attachments=%d "
            "relations=%d bound_records=%d",
            record.id,
            len(descriptor.admission.comments),
            len(descriptor.admission.attachments),
            len(descriptor.admission.relations),
            len(descriptor.bound_records),
        )
        return descriptor
