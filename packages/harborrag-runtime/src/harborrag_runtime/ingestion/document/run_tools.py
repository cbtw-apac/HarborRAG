"""Parser, chunker and representation-encoder selection for one run's pinned settings."""

from __future__ import annotations

from collections.abc import Callable

from harborrag_core.contracts.errors import HarborConfigurationError
from harborrag_core.ingestion.run_contracts import RunSettings
from harborrag_engine.ingestion import BaseChunker
from harborrag_engine.ingestion.chunking import ChunkingConfig
from harborrag_engine.ingestion.chunking.config import cap_chunking_config, pin_chunking_overlap
from harborrag_engine.ingestion.release.dependencies import DocumentParserPort
from harborrag_engine.ingestion.representations.reuse import RepresentationReuseService
from harborrag_runtime.config.chunking import ChunkingSettings
from harborrag_runtime.config.parsers import ParserCatalog


class RunTools:
    """Boot parser, chunker and encoder, plus per-run variants built once per override."""

    def __init__(  # noqa: PLR0913 - the boot parser, chunker and encoder, plus their builders
        self,
        *,
        parser: DocumentParserPort,
        chunker: BaseChunker,
        chunking: ChunkingSettings,
        parsers: ParserCatalog,
        build_chunker: Callable[[ChunkingConfig], BaseChunker],
        representations: RepresentationReuseService | None = None,
        build_representations: Callable[[int], RepresentationReuseService] | None = None,
    ) -> None:
        self._parser = parser
        self._chunker = chunker
        self._chunking = chunking
        self._parsers = parsers
        self._build_chunker = build_chunker
        self._representations = representations
        self._build_representations = build_representations
        self._parsers_by_override: dict[
            tuple[int | None, bool | None, tuple[str, ...] | None], DocumentParserPort
        ] = {}
        self._chunkers: dict[tuple[int | None, int | None], BaseChunker] = {}
        self._representation_encoders: dict[int, RepresentationReuseService] = {}

    def parser_for(self, run: RunSettings | None) -> DocumentParserPort:
        """Return the parser a run parses with.

        Args:
            run: Pinned settings, or ``None`` for the boot parser.

        Returns:
            The boot parser, or a registry built with the run's
            ``capture.max_pdf_pages`` and ``parsing.ocr.*`` values.
        """
        if run is None:
            return self._parser
        overrides = (run.max_pdf_pages, run.ocr_enabled, run.ocr_languages)
        if overrides == (None, None, None):
            return self._parser
        cached = self._parsers_by_override.get(overrides)
        if cached is None:
            cached = self._parsers.build_registry(
                max_pages=run.max_pdf_pages,
                ocr_enabled=run.ocr_enabled,
                ocr_languages=run.ocr_languages,
            )
            self._parsers_by_override[overrides] = cached
        return cached

    def chunker_for(self, run: RunSettings | None) -> BaseChunker:
        """Return the chunker a run chunks with.

        Args:
            run: Pinned settings, or ``None`` for the boot chunker.

        Returns:
            The boot chunker, or one built from the capped and/or overlap-pinned
            configuration.
        """
        cap = run.chunk_max_tokens if run is not None else None
        overlap = run.chunk_overlap_tokens if run is not None else None
        if cap is None and overlap is None:
            return self._chunker
        config = self._chunking.config
        if cap is not None:
            config = cap_chunking_config(config, cap)
        if overlap is not None:
            config = pin_chunking_overlap(config, overlap)
        if config is self._chunking.config:
            return self._chunker
        cache_key = (cap, overlap)
        cached = self._chunkers.get(cache_key)
        if cached is None:
            cached = self._build_chunker(config)
            self._chunkers[cache_key] = cached
        return cached

    def representations_for(self, run: RunSettings | None) -> RepresentationReuseService:
        """Return the encoder a run embeds with.

        Args:
            run: Pinned settings, or ``None`` for the boot encoder.

        Returns:
            The boot encoder, or one built with the pinned ``embedding.batch_size``.

        Raises:
            HarborConfigurationError: This ``RunTools`` was built without an encoder.
        """
        if self._representations is None or self._build_representations is None:
            raise HarborConfigurationError("RunTools was built without an embedding encoder")
        batch_size = run.embedding_batch_size if run is not None else None
        if batch_size is None:
            return self._representations
        cached = self._representation_encoders.get(batch_size)
        if cached is None:
            cached = self._build_representations(batch_size)
            self._representation_encoders[batch_size] = cached
        return cached
