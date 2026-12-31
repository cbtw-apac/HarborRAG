# Parser families

A parser turns a file, such as a PDF or a spreadsheet, into text and structured
elements that HarborRAG can chunk. This page is for contributors working in this
folder: how parsers are organized into families, how a file is routed to one, and
where a new family or engine goes. Which formats HarborRAG reads and how to configure
the parsers is described for users in
[Parser configuration](../../../../../docs/users/configuration/parser-config.md).

## Families and engines

Parsers are grouped by document family. The root registry decides which family owns an
input; the family owns its engines, its routing between them and normalization.

```text
parsers/
├── registry.py              # MIME type and extension -> parser family
├── factory.py               # builds the registry and its families
├── common/                  # contracts, the Markdown step, AnyDoc and the page reader's client
├── pdf/                     # PDFs
├── document/                # Word, OpenDocument text, RTF and EPUB
├── spreadsheet/             # Excel, OpenDocument and delimited data
├── presentation/            # PowerPoint and OpenDocument presentations
├── markup/                  # HTML and Markdown
├── structured/              # JSON, JSONL and NDJSON
├── text/                    # plain text, source code and config files
└── image/                   # images
```

For PDFs the layers look like this:

```text
HarborParserRegistry
    -> HarborPDFParser
        -> OcrServerEngine
```

Engines are never MIME or extension routes in the root registry. They stay inside their
family and never import one another. The PDF family is described in
[PDF parser family](pdf/README.md).

Office files have one engine per family on top of `common/anydoc.py`, which names what is
shared: the checks before a file is read, the child process AnyDoc runs in
(`common/anydoc_child.py`), and the Markdown step after it. A family's engine only lists its
formats and its limits. The child process is there because a crafted file of a few hundred
kilobytes can make AnyDoc write gigabytes of text, and Python cannot stop a library call.

## Parse a file

`HarborParser` in `common/base.py` is the contract every family implements. A caller
submits a `ParseRequest` and gets the same `ParseResult` shape from every family:

```python
import asyncio

from harborrag_adapters.parsers import HarborParserFactory, ParseRequest


async def main() -> None:
    registry = HarborParserFactory().create_registry()
    parser = registry.resolve(filename="report.docx", mime_type=None)
    result = await parser.parse(
        ParseRequest(
            source_uri="report.docx",
            filename="report.docx",
        )
    )
    print(result.parser_name, result.engine_name, len(result.elements))


asyncio.run(main())
```

Run in the repository's workspace environment from a folder that holds a `report.docx`, it
printed `document docx 12`: the `document` family read 12 elements with its engine for Word
files.

The default registry has no page reader set up, so it refuses PDFs and images. To read them,
build the registry from a catalog: `load_parser_catalog(path).build_registry()` in
`harborrag_runtime.config`.

`ParseResult` holds the normalized `elements` and `text`, the `parser_name` (family)
and `engine_name`, `warnings` and `metadata`. `registry.parse_request(request)` resolves
and parses in one call.

Ingestion uses the synchronous `registry.parse(...)` instead. It accepts a `RawDocument`,
a `ParseInput`, bytes or a `Path`, and returns a core `ParsedDocument`; the engine's
document-release capture stage (the runtime supplies the parser) and the connectors'
attachment processing call it.

## Routing

The registry indexes only complete family parsers.

- When the MIME type and the extension point at the same family, that family is used.
- A known extension wins over a generic transport type such as
  `application/octet-stream`.
- An unknown extension with a generic MIME type is unsupported: a `.srt` file reported
  as `text/plain` is not parsed as plain text.
- When the MIME type and the extension point at two different specific families, the
  parse fails instead of guessing.
- `register_extension()` and `register_mime_type()` accept builders for an application
  that needs its own construction.
- `HarborParserFactory.create_registry(families=...)` registers the families it is given,
  or the default ones.

Inside a family, a second routing layer picks the engine by format. The PDF and image
families hold exactly one engine each, the page reader named in
`config/ingestion/parsers.yaml`.

## Optional dependencies

The text, Markdown and JSON parsers need no extra. The other families need the
`parsers` extra or one of the narrower family extras; the list is in
[Installation: add parser and PDF extras](../../../../../docs/getting-started/installation.md#add-parser-and-pdf-extras).
Engine imports stay lazy, so a family can be built while an engine it does not use is
missing its dependency.

## Add a family or an engine

The checklist for a new parser is in
[Extending HarborRAG: parsers](../../../../../docs/developers/extending/README.md#parsers).
Inside this folder:

- A new family implements `HarborParser` in `<family>/parser.py`, declares its MIME
  types and extensions. The factory then registers it.
- A new engine goes under `<family>/engines/<engine>/`: `config.py` holds its settings,
  and `engine.py` integrates only that engine and converts its output. The family
  receives the engine as a constructor argument.
- An engine's `config.py` checks its option values with the rules in
  `common/option_rules.py`, so the YAML catalog loader can run the checks without
  importing the engine's library.
- Move behaviour into `common/` only once at least two families use it. The PDF page
  check and DOM cleanup stay in their family.

## Logging and tests

Parsers log under `harborrag.adapters.parsers`. A family logs engine selection and
failures, never the extracted document text. A file name can name a person, so parser
logs label an input by a digest instead of its file name or path: the first 12 hex
characters of the SHA-256 of its file name, or of its path when it has no file name,
plus its suffix and size. To match a log line to a file you suspect, hash its name the
same way:

```bash
printf '%s' 'technical-report.pdf' | sha256sum | cut -c1-12
```

Tests live in `packages/harborrag-adapters/tests/parsers/`, in `unit/`, `failure/`,
`security/`, `performance/` and `smoke/`.
