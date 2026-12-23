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
        backend: Engine name, such as ``liteparse``.
        settings: Engine options from YAML.
    """

    backend: str
    settings: Mapping[str, object] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        """Copy the settings into a read-only mapping."""
        object.__setattr__(self, "settings", MappingProxyType(dict(self.settings)))

    def build(self, parser: str, overrides: Mapping[str, object]) -> HarborPageEngine:
        """Build the engine.

        Args:
            parser: Parser type the engine reads for, ``pdf`` or ``image``.
            overrides: Options that take precedence over the YAML ones.

        Returns:
            A new engine.

        Raises:
            ParserConfigurationError: The parser type has no such engine.
        """
        spec = page_engine_spec(parser, self.backend)
        if spec is None:
            raise ParserConfigurationError(f"Unsupported {parser} backend {self.backend!r}")
        return spec.build({**self.settings, **overrides})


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

    def build(
        self,
        *,
        overrides: Mapping[str, object] | None = None,
        engine_overrides: Mapping[str, object] | None = None,
    ) -> HarborParser:
        """Build the parser after merging YAML settings and code overrides.

        Args:
            overrides: Parser settings that take precedence over the YAML ones.
            engine_overrides: Engine settings that take precedence over the YAML ones.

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
                values["engine"] = self.engine.build(self.parser, engine_overrides or {})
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
        ocr_languages: tuple[str, ...] | None = None,
    ) -> HarborParserRegistry:
        """Build the default parser registry with the enabled definitions in place.

        A definition takes over only the formats its engines read: a ``docx``
        definition replaces the engine for Word, OpenDocument and RTF files and keeps
        the ``epub`` engine of the document family. A ``pdf`` or ``image`` definition
        replaces the whole family. Families no definition configures keep their
        default engines, with the overrides below applied.

        Args:
            max_pages: ``capture.max_pdf_pages`` override of the PDF family.
            ocr_enabled: ``parsing.ocr.enabled`` override of the PDF engine and of
                the image family.
            ocr_languages: ``parsing.ocr.languages`` override of both engines. The
                PDF engine takes the first language, the image engine takes them
                joined with ``+``.

        Returns:
            A new registry of default and configured families.

        Raises:
            ParserConfigurationError: Two enabled definitions configure the same
                family, or a definition fails to build.
        """
        configured: dict[str, tuple[str, HarborParser]] = {}
        for definition in self._registry_definitions():
            overrides = _ocr_overrides(
                definition, ocr_enabled=ocr_enabled, ocr_languages=ocr_languages
            )
            if definition.parser == "pdf" and max_pages is not None:
                overrides.parser["max_pages"] = max_pages
            parser = definition.build(
                overrides=overrides.parser,
                engine_overrides=overrides.engine,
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

    def ocr_overrides_change_parsing(
        self, *, ocr_enabled: bool | None, ocr_languages: tuple[str, ...] | None
    ) -> bool:
        """Return whether ``parsing.ocr.*`` overrides change a parser ``build_registry`` builds.

        Compares the overrides with the YAML settings of the same definitions. A
        missing on/off switch counts as on, the default of every engine here. A
        missing language counts as different, because the engines default to
        different codes.

        Args:
            ocr_enabled: ``parsing.ocr.enabled`` override, or ``None``.
            ocr_languages: ``parsing.ocr.languages`` override, or ``None``.

        Returns:
            True when some built parser would run with a different OCR setting.
        """
        for definition in self._registry_definitions():
            overrides = _ocr_overrides(
                definition, ocr_enabled=ocr_enabled, ocr_languages=ocr_languages
            )
            engine_settings = definition.engine.settings if definition.engine else {}
            if _overrides_change(definition.settings, overrides.parser) or _overrides_change(
                engine_settings, overrides.engine
            ):
                return True
        return False

    def _registry_definitions(self) -> list[ParserDefinition]:
        """Return the enabled definitions, and the default ones of ``pdf`` and ``image``.

        A default stands in when no enabled definition configures its type, so run
        overrides reach that family too.
        """
        enabled = [item for item in self.parsers.values() if item.enabled]
        configured = {item.parser for item in enabled}
        return enabled + [item for item in _DEFAULT_DEFINITIONS if item.parser not in configured]


_DEFAULT_DEFINITIONS = (
    ParserDefinition("default-pdf", "pdf", engine=PageEngineDefinition("liteparse")),
    ParserDefinition("default-image", "image", engine=PageEngineDefinition("liteparse")),
)
"""The families the default registry builds for files a page engine reads."""

_ON_SWITCHES = frozenset({"enabled", "ocr_enabled"})
"""Settings that count as on when the YAML leaves them out."""

_UNSET = object()
"""Stands in for a setting the YAML leaves out, so it never equals an override."""


@dataclass(frozen=True, slots=True)
class _Overrides:
    """Settings of one run that take precedence over a definition's YAML.

    Args:
        parser: Overrides of the parser family's own settings.
        engine: Overrides of its engine's settings.
    """

    parser: dict[str, object] = field(default_factory=dict)
    engine: dict[str, object] = field(default_factory=dict)


def _ocr_overrides(
    definition: ParserDefinition,
    *,
    ocr_enabled: bool | None,
    ocr_languages: tuple[str, ...] | None,
) -> _Overrides:
    """Return the ``parsing.ocr.*`` overrides in the names a definition's settings have."""
    overrides = _Overrides()
    if definition.parser == "image":
        if ocr_enabled is not None:
            overrides.parser["enabled"] = ocr_enabled
        if ocr_languages:
            overrides.engine["ocr_language"] = "+".join(ocr_languages)
    elif definition.parser == "pdf":
        if ocr_enabled is not None:
            overrides.engine["ocr_enabled"] = ocr_enabled
        if ocr_languages:
            overrides.engine["ocr_language"] = ocr_languages[0]
    accepted = _engine_setting_names(definition)
    return _Overrides(
        parser=overrides.parser,
        engine={name: value for name, value in overrides.engine.items() if name in accepted},
    )


def _engine_setting_names(definition: ParserDefinition) -> set[str]:
    """Return the settings a definition's engine has. A page reader has no OCR switches."""
    if definition.engine is None:
        return set()
    spec = page_engine_spec(definition.parser, definition.engine.backend)
    return spec.setting_names() if spec else set()


def _overrides_change(settings: Mapping[str, object], overrides: Mapping[str, object]) -> bool:
    """Return whether ``overrides`` set a value ``settings`` does not already hold."""
    return any(
        settings.get(key, True if key in _ON_SWITCHES else _UNSET) != value
        for key, value in overrides.items()
    )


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
