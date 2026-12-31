"""Smoke check a real local-files connection. See `run.py --connector local`."""

from __future__ import annotations

from pathlib import Path

from bootstrap import (
    ConnectorConfigurationError,
    build_connector,
    build_harbor_parser,
    load_env,
    print_failure,
    print_parsed,
    render_metadata_section,
    save_output,
)

from harborrag_adapters.connectors.local.mappers import path_from_record
from harborrag_core.domain.parser import ParseInput
from harborrag_core.ingestion.connector_contracts import ConnectorQuery

_IMAGE_SUFFIXES = frozenset({"png", "jpg", "jpeg", "tif", "tiff", "bmp", "gif", "webp", "svg"})

LOCAL_METADATA_FIELDS: list[tuple[str, str]] = [
    ("Parser", "parser_name"),
    ("Parser version", "parser_version"),
    ("Page engine", "page_engine"),
    ("Page count", "page_count"),
    ("OCR enabled", "liteparse_ocr_enabled"),
    ("Output format", "liteparse_output_format"),
    ("Target pages", "liteparse_target_pages"),
    ("Warnings", "warning_count"),
]
"""Rows of the saved report. `render_metadata_section` drops the ones a document has no value for."""


def _local_metadata(parsed) -> dict:
    """Flatten `ParsedDocument` fields that live outside `.metadata` into it."""
    metadata = dict(parsed.metadata or {})
    metadata.setdefault("parser_name", parsed.parser_name)
    metadata.setdefault("parser_version", parsed.parser_version)
    metadata["warning_count"] = len(parsed.warnings or [])
    return metadata


def _local_links(parsed) -> list[dict]:
    """Collect anchor href/title/text captured by the HTML parser as element metadata.

    `parsed.content` is fully flattened text, so this is the only place link
    destinations still exist; rendering drops them silently otherwise.
    """
    links: list[dict] = []
    for element in parsed.elements:
        links.extend(element.metadata.get("links") or [])
    return links


def _render_local_output(
    path: Path,
    parsed,
    *,
    markdown: bool,
) -> str:
    """Render one locally parsed document for saving."""
    if not markdown:
        return parsed.content
    lines = [
        f"# {path.name}",
        "",
        f"- **source**: `{path}`",
        f"- **parser**: `{parsed.parser_name}`",
        "",
        *render_metadata_section(_local_metadata(parsed), LOCAL_METADATA_FIELDS),
    ]
    if path.suffix.lower().lstrip(".") in _IMAGE_SUFFIXES:
        lines += [f"![{path.name}]({path.as_uri()})", ""]
    lines.append(parsed.content)
    links = _local_links(parsed)
    if links:
        lines += ["", "## Links", ""]
        for link in links:
            title = link.get("title")
            suffix = f" — {title}" if title else ""
            lines.append(f"- [{link['text']}]({link['href']}){suffix}")
    return "\n".join(lines)


def _is_source_blank(path: Path) -> bool:
    """A source file that is itself empty or whitespace-only can't be expected
    to yield extracted content; treat that as a valid empty parse rather than
    a parser failure, matching how the Confluence/Jira smoke checks never
    fail on a page/issue with blank body text.
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return False
    if not raw:
        return True
    try:
        return not raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return False


def _accepts_empty_content(path: Path) -> bool:
    """A parse can legitimately yield no text either because the source
    itself is blank (see `_is_source_blank`) or, for images, because OCR
    found no text to extract -- a normal outcome for a photo or diagram
    with no text in it, not a parser failure. Image bytes are never valid
    UTF-8, so `_is_source_blank` alone always reports them as non-blank.
    """
    if path.suffix.lower().lstrip(".") in _IMAGE_SUFFIXES:
        return True
    return _is_source_blank(path)


def _print_skips(skipped) -> None:
    """Report files discovery deliberately dropped, so none is silently omitted.

    Skips are informational, not smoke failures: a file the configured
    `max_file_size_bytes` excludes is correct behavior, and it must still be
    named with its reason rather than vanishing from the output.
    """
    if not skipped:
        return
    print(f"[local] skipped {len(skipped)} path(s)")
    for skip in skipped:
        print(f"  - {skip.path}: {skip.detail} [{skip.reason}]")


def _discover_records(connector, limit: int) -> list | None:
    """Discover records for `run_local`, printing status/skips as it goes.

    Returns `None` (having already printed why) when discovery failed or
    nothing was found, so the caller can return 1 without repeating these
    same failure/empty-result checks inline.
    """
    try:
        records = list(connector.discover(ConnectorQuery(limit=limit)))
    except Exception as exc:  # noqa: BLE001 - smoke runner returns a stable exit code
        print_failure("local", exc)
        return None
    print(f"\n[local] discovered {len(records)} record(s)")
    for record in records:
        print(f"  - {record.id} ({record.source_type})")
    _print_skips(connector.skipped)
    if not records:
        print("[local] no records discovered")
        return None
    return records


def run_local(
    *,
    connection_id: str | None = None,
    limit: int = 5,
    output: str | None = None,
    output_dir: Path | None = None,
) -> int:
    load_env()
    identifier = connection_id or "local"
    try:
        connector = build_connector(
            identifier,
            include_attachments=False,
            expected_provider="local",
        )
    except ConnectorConfigurationError as exc:
        print(f"[local] not configured: {exc}")
        return 2

    records = _discover_records(connector, limit)
    if records is None:
        return 1

    harbor_parser = build_harbor_parser()
    overall_ok = True
    for record in records:
        record_path = path_from_record(record)
        path = (
            record_path if record_path.is_absolute() else connector.provider.root_path / record_path
        )
        try:
            document = connector.load(record)
            parsed = harbor_parser.parse(
                ParseInput(
                    content=document.content,
                    filename=path.name,
                    content_type=document.content_type,
                    metadata=dict(document.metadata or {}),
                )
            )
        except Exception as exc:  # noqa: BLE001
            print_failure("local", exc)
            overall_ok = False
            continue
        if not parsed.content.strip():
            if _accepts_empty_content(path):
                print(f"[local] note: source file is empty or blank for {path}")
            else:
                print(f"[local] failed: parser returned empty extracted content for {path}")
                overall_ok = False
                continue

        print_parsed("local", parsed, source=str(path))
        if output:
            text = _render_local_output(path, parsed, markdown=(output == "md"))
            save_output("local", path.name, text, output=output, output_dir=output_dir)

    return 0 if overall_ok else 1


def main() -> int:
    return run_local()


if __name__ == "__main__":
    raise SystemExit(main())
