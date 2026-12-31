# Parser families

A parser turns a file, such as a PDF or a spreadsheet, into text and structured
elements that HarborRAG can chunk. This page is for contributors working in this
folder: how parsers are organized into families, how a file is routed to one, and
where a new family or engine goes. Which formats HarborRAG reads and how to configure
the parsers is described for users in
[Parser configuration](../../../../../docs/users/configuration/parser-config.md).

## Families and engines

A *family* owns the files of one kind, such as PDFs or spreadsheets. An *engine* reads them.
The registry picks the family from a file's name and media type, and the family picks the
engine.

```text
parsers/
├── registry.py       # file name and media type -> family
├── factory.py        # the registry with its default families
├── families.py       # the families read on the worker: document, spreadsheet, presentation, ...
├── pdf.py            # the PDF family: settings, page limit, password check
├── image.py          # the image family: settings, pixel limit
├── errors.py         # why a file was not read
├── engines/          # one file per engine, such as anydoc.py, html.py and ocr_server.py
└── common/           # what families and engines share: contracts, input, limits, Markdown
```

| Family | Files | Engine |
| --- | --- | --- |
| `document` | Word, OpenDocument text, RTF | `engines/anydoc.py` |
| `document` | EPUB | `engines/epub.py` |
| `spreadsheet` | Excel, OpenDocument sheets | `engines/anydoc.py` |
| `spreadsheet` | CSV, TSV | `engines/csv.py` |
| `presentation` | PowerPoint, OpenDocument slides | `engines/anydoc.py` |
| `markup` | HTML | `engines/html.py` |
| `markup` | Markdown | `engines/markdown.py` |
| `structured` | JSON, JSON Lines | `engines/json.py` |
| `text` | Plain text, source code, configuration | `engines/plain_text.py` |
| `pdf`, `image` | PDFs, images | `engines/ocr_server.py`, the page reader's client |

The registry never routes to an engine, and engines never import one another.

AnyDoc runs in a process of its own, `engines/anydoc_child.py`. A crafted file of a few hundred
kilobytes can make it write gigabytes of text, and Python cannot stop a library call.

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
printed `document docx 13`: the `document` family read 13 elements with its engine for Word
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

Inside a family, the suffix picks the engine first, then the media type. The PDF and image
families hold exactly one engine each, the page reader named in
`config/ingestion/parsers.yaml`.

## PDFs and images

`HarborPageFamilyParser` in `common/pages.py` checks a file before its engine sees it:

```text
empty input (0 bytes)                    -> empty document, the engine does not run
size, and pages and password, or pixels  -> refused before the engine reads the file
engine.read(data)                        -> text and elements
min_content_chars, PDFs only             -> refused when the engine read too little
```

No other engine takes over: when the engine fails, the document fails. The limits are listed in
[Parser configuration: document limits](../../../../../docs/users/configuration/parser-config.md#document-limits).

## Optional dependencies

The text, Markdown and JSON parsers need no extra. The other families need the
`parsers` extra or one of the narrower family extras; the list is in
[Installation: add parser and PDF extras](../../../../../docs/getting-started/installation.md#add-parser-and-pdf-extras).
Engine imports stay lazy, so a family can be built while an engine it does not use is
missing its dependency.

## Add an engine

The checklist for a new parser is in
[Extending HarborRAG: parsers](../../../../../docs/developers/extending/README.md#parsers).
Put the engine in `engines/<engine>.py`, with its config class if it has settings, and import its
library only when a file is read.

For a format read on the worker, extend `HarborParserEngine`. List the engine's `suffixes` and
`content_types`, and pass it to its family in `factory.py`.

For PDFs or images, extend `HarborPageEngine`, which reads the bytes of one file:

```python
class ExampleEngine(HarborPageEngine):
    name = "example"

    def read(self, data: bytes) -> PageReading: ...
```

Add it to `_PAGE_ENGINES` in `harborrag_runtime/config/parsers/providers.py`, so that
`config/ingestion/parsers.yaml` can name it.

An engine:

- raises `ParserUnavailableError` when its library or service is not set up on the worker,
  `PageReaderDownError` when a service does not answer, and `ParseError` when it cannot read
  this file;
- names the class of an error and never quotes the file, because messages reach logs;
- checks its settings with the rules in `common/option_rules.py`;
- passes Markdown to `markdown_elements()` in `common/markdown.py`, which keeps headings, lists,
  tables and code apart.

Test the conversion of its output on recorded output, without the library.

A new family extends `HarborSingleEngineFamilyParser` in `families.py`, and the default registry
in `factory.py` lists it. Move code into `common/` only once two families or engines use it.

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
