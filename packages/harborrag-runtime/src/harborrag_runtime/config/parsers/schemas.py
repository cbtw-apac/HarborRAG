"""Parser catalog: the named parser definitions of ``parsers.yaml`` and how they build.

Definitions here are already validated; reading and checking the YAML belongs to
``parsing`` and ``loader``, and provider constructors to ``providers``. ``repr``
hides every setting, because an engine URL may hold a credential.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from harborrag_adapters.parsers import (
    HarborPageEngine,
    HarborParser,
    HarborParserEngine,
    HarborParserFactory,
    HarborParserRegistry,
    HarborSingleEngineFamilyParser,
)
from harborrag_core.domain.parser import ParsedDocument, ParseInput
from harborrag_runtime.config.errors import ParserConfigurationError
from harborrag_runtime.config.parsers.providers import page_engine_spec, parser_factory


@dataclass(frozen=True, slots=True)
class PageEngineDefinition:
    """The engine that reads the files of a ``pdf`` or ``image`` definition.

    Attributes:
        backend: Engine name, such as ``ocr-server``.
        settings: Engine options from YAML.
    """

    backend: str
    settings: Mapping[str, object] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        """Copy the settings into a read-only mapping."""
        object.__setattr__(self, "settings", MappingProxyType(dict(self.settings)))

    def build(self, parser: str) -> HarborPageEngine:
        """Build the engine.

        Args:
            parser: Parser type the engine reads for, ``pdf`` or ``image``.

        Returns:
            A new engine.

        Raises:
            ParserConfigurationError: The parser type has no such engine.
        """
        spec = page_engine_spec(parser, self.backend)
        if spec is None:
            raise ParserConfigurationError(f"Unsupported {parser} backend {self.backend!r}")
        return spec.build(self.settings)


@dataclass(frozen=True, slots=True)
class ParserDefinition:
    """One named parser construction recipe loaded from YAML.

    Attributes:
        name: Application-level definition name, the YAML key.
        parser: Stable parser type, such as ``pdf``, ``image`` or ``docx``.
        enabled: Whether the registry uses this definition.
        settings: Parser constructor options from YAML.
        engine: Engine of a ``pdf`` or ``image`` definition; None for other types.
    """

    name: str
    parser: str
    enabled: bool = True
    settings: Mapping[str, object] = field(default_factory=dict, repr=False)
    engine: PageEngineDefinition | None = None

    def __post_init__(self) -> None:
        """Copy parser settings into a read-only mapping."""
        object.__setattr__(self, "settings", MappingProxyType(dict(self.settings)))

    def build(self, *, overrides: Mapping[str, object] | None = None) -> HarborParser:
        """Build the parser after merging YAML settings and code overrides.

        Args:
            overrides: Parser settings that take precedence over the YAML ones.

        Returns:
            A new parser family of this definition's parser type.

        Raises:
            ParserConfigurationError: The parser type or its engine is unsupported,
                or one of them rejects its settings.
        """
        factory = parser_factory(self.parser)
        if factory is None:
            raise ParserConfigurationError(
                f"Parser {self.name!r} uses unsupported parser {self.parser!r}"
            )
        values = {**self.settings, **(overrides or {})}
        try:
            if self.engine is not None:
                values["engine"] = self.engine.build(self.parser)
            return factory(**values)
        except (TypeError, ValueError) as exc:
            raise ParserConfigurationError(
                f"Parser {self.name!r} ({self.parser}) is invalid: {exc}"
            ) from exc


@dataclass(frozen=True, slots=True)
class ParserCatalog:
    """A versioned, immutable collection of named parser definitions.

    Attributes:
        parsers: Definitions by name, in YAML order.
        source_path: File the catalog was loaded from.
        version: Configuration format version of that file.
    """

    parsers: Mapping[str, ParserDefinition]
    source_path: Path
    version: int

    def __post_init__(self) -> None:
        """Copy the parser map into a read-only view."""
        object.__setattr__(self, "parsers", MappingProxyType(dict(self.parsers)))

    def get(self, name: str) -> ParserDefinition:
        """Return one parser definition by application-level name.

        Args:
            name: Definition name, the YAML key.

        Returns:
            The definition, enabled or not.

        Raises:
            ParserConfigurationError: No definition has this name.
        """
        try:
            return self.parsers[name]
        except KeyError as exc:
            raise ParserConfigurationError(f"Unknown configured parser: {name!r}") from exc

    def names(self, *, enabled_only: bool = False) -> list[str]:
        """Return definition names in alphabetical order.

        Args:
            enabled_only: Leave out disabled definitions.

        Returns:
            The definition names.
        """
        return sorted(
            name
            for name, definition in self.parsers.items()
            if definition.enabled or not enabled_only
        )

    def build(self, name: str, *, overrides: Mapping[str, object] | None = None) -> HarborParser:
        """Build one configured parser by application-level name.

        Passes on the ``ParserConfigurationError`` of ``get`` for an unknown
        name and of ``ParserDefinition.build`` for a definition that fails to build.

        Args:
            name: Definition name, the YAML key.
            overrides: Settings that take precedence over the YAML ones.

        Returns:
            A new parser family of that definition's parser type.
        """
        return self.get(name).build(overrides=overrides)

    def build_registry(
        self,
        *,
        max_pages: int | None = None,
        ocr_enabled: bool | None = None,
    ) -> HarborParserRegistry:
        """Build the default parser registry with the enabled definitions in place.

        A definition takes over only the formats its engines read: a ``docx``
        definition replaces the engine for Word, OpenDocument and RTF files and keeps
        the ``epub`` engine of the document family. A ``pdf`` or ``image`` definition
        replaces the whole family. Families no definition configures keep their
        default engines, with the overrides below applied.

        Args:
            max_pages: ``capture.max_pdf_pages`` override of the PDF family.
            ocr_enabled: ``parsing.ocr.enabled`` override of the image family.

        Returns:
            A new registry of default and configured families.

        Raises:
            ParserConfigurationError: Two enabled definitions configure the same
                family, or a definition fails to build.
        """
        configured: dict[str, tuple[str, HarborParser]] = {}
        for definition in self._registry_definitions():
            parser = definition.build(
                overrides=_run_overrides(definition, max_pages=max_pages, ocr_enabled=ocr_enabled)
            )
            existing = configured.get(parser.parser_name)
            if existing is not None:
                raise ParserConfigurationError(
                    f"Enabled parser definitions {existing[0]!r} and "
                    f"{definition.name!r} both configure family {parser.parser_name!r}"
                )
            configured[parser.parser_name] = (definition.name, parser)

        parser_families: list[HarborParser] = []
        for default in HarborParserFactory().create_registry().families():
            replacement = configured.get(default.parser_name)
            parser_families.append(
                default if replacement is None else _merge_family(default, replacement[1])
            )
        return HarborParserFactory().create_registry(families=parser_families)

    def reads_images(self) -> bool:
        """Return whether ``build_registry`` reads the text in images unless a run says otherwise."""
        return all(
            definition.settings.get("enabled", True) is True
            for definition in self._registry_definitions()
            if definition.parser == "image"
        )

    def _registry_definitions(self) -> list[ParserDefinition]:
        """Return the enabled definitions, and the default ones of ``pdf`` and ``image``.

        A default stands in when no enabled definition configures its type, so run
        overrides reach that family too.
        """
        enabled = [item for item in self.parsers.values() if item.enabled]
        configured = {item.parser for item in enabled}
        return enabled + [item for item in _DEFAULT_DEFINITIONS if item.parser not in configured]


_DEFAULT_DEFINITIONS = (
    ParserDefinition("default-pdf", "pdf", engine=PageEngineDefinition("ocr-server")),
    ParserDefinition("default-image", "image", engine=PageEngineDefinition("ocr-server")),
)
"""The families the default registry builds for files a page engine reads."""


def _run_overrides(
    definition: ParserDefinition, *, max_pages: int | None, ocr_enabled: bool | None
) -> dict[str, object]:
    """Return the run's values under the setting names of the definition's parser."""
    if definition.parser == "pdf" and max_pages is not None:
        return {"max_pages": max_pages}
    if definition.parser == "image" and ocr_enabled is not None:
        return {"enabled": ocr_enabled}
    return {}


def _merge_family(default: HarborParser, configured: HarborParser) -> HarborParser:
    """Return ``configured`` plus the default engines of the formats it does not read.

    Single-engine families are rebuilt from their engines, configured ones
    first; any other family, such as PDF, is replaced whole.
    """
    if not (
        isinstance(default, HarborSingleEngineFamilyParser)
        and isinstance(configured, HarborSingleEngineFamilyParser)
    ):
        return configured
    kept = tuple(
        engine for engine in default.engines if not _routes_any_format_of(configured, engine)
    )
    return type(configured)(configured.engines + kept)


def _routes_any_format_of(
    family: HarborSingleEngineFamilyParser,
    engine: HarborParserEngine[ParseInput, ParsedDocument],
) -> bool:
    """Tell whether ``family`` already routes one of the engine's suffixes or media types."""
    return not (
        family.extensions.isdisjoint(engine.suffixes)
        and family.mime_types.isdisjoint(engine.content_types)
    )
