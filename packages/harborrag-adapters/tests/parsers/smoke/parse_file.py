"""Parse one real document with the parsers `config/ingestion/parsers.yaml` enables."""

from __future__ import annotations

import argparse
from pathlib import Path

from harborrag_core.domain.parser import ParseInput
from harborrag_runtime.config import load_parser_catalog

REPO_ROOT = Path(__file__).resolve().parents[5]
DEFAULT_CONFIG = REPO_ROOT / "config" / "ingestion" / "parsers.yaml"


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Parse one real local document without pytest or test doubles."
    )
    parser.add_argument("path", type=Path, help="Real document to parse")
    parser.add_argument(
        "--config", type=Path, default=DEFAULT_CONFIG, help="Parser catalog to parse with"
    )
    return parser.parse_args()


def main() -> int:
    """Parse the file named on the command line.

    Returns:
        0 when text came out, 1 when parsing failed, 2 when the file is missing.
    """
    args = _arguments()
    path = args.path.expanduser().resolve()
    if not path.is_file():
        print(f"[parsers] not configured: real input file does not exist: {path}")
        return 2

    try:
        document = load_parser_catalog(args.config).build_registry().parse(ParseInput(path=path))
        if not document.content.strip():
            raise AssertionError("parser returned empty extracted content")
    except Exception as exc:  # noqa: BLE001 - smoke runner returns a stable exit code
        detail = str(exc).replace("\r", " ").replace("\n", " ")[:500]
        print(f"[parsers] failed: {type(exc).__name__}: {detail}")
        return 1

    print(
        "[parsers] passed "
        f"parser={document.parser_name!r} chars={len(document.content)} "
        f"elements={len(document.elements or [])} warnings={len(document.warnings or [])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
