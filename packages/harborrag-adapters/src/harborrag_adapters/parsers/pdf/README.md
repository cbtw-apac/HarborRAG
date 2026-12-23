# PDF parser family

`HarborPDFParser` turns a PDF into text and elements with one engine. This page is for
contributors working in this folder: what the family does around the engine, the engine
contract and how to add an engine. How users configure it is described in
[Parser configuration: PDFs](../../../../../../docs/users/configuration/parser-config.md#pdfs).

## What happens to a PDF

`HarborPageFamilyParser` in `parsers/common/pages.py` is the base class PDFs share with
images. For a PDF it runs these steps:

```text
empty input (0 bytes)            -> empty document, the engine does not run
size, page-count, password check -> refused before the engine reads the file
engine.read(data)                -> text and elements
min_content_chars                -> refused when the engine read too little
```

There is no second engine to fall back to: a failure of the engine fails the document.
The limits, such as 200 pages per PDF, are listed in
[Parser configuration: document limits](../../../../../../docs/users/configuration/parser-config.md#document-limits).

## Files

| File | What it holds |
| --- | --- |
| `parser.py` | `HarborPDFParser` |
| `config.py` | `PDFParserConfig`: `min_content_chars` and `max_pages` |
| `page_limit.py` | `check_pdf`, which opens the file with PDFium to count pages and spot a password |
| `normalization.py`, `utils.py` | Helpers of the LiteParse engine |
| `resources.py` | `materialized_pdf_path()`, which gives a path-based engine a file on disk |
| `engines/<engine>/` | One external integration each |
| `../common/ocr_server.py` | The `ocr-server` engine, which PDFs and images share |

## Engine contract

An engine extends `HarborPageEngine`, has a stable name and reads one file's bytes:

```python
class ExamplePDFEngine(HarborPageEngine):
    name = "example"

    def read(self, data: bytes) -> PageReading: ...
```

It raises `ParserUnavailableError` when its library or service is not set up on the
worker, `PageReaderDownError` when a service does not answer, and `ParseError` when it cannot
read this file. No message may quote the file: name the error's class only.

An engine whose reader answers in Markdown passes it to `markdown_elements()` in
`parsers/common/markdown.py`, which keeps headings, lists, tables and code apart.

## Add an engine

1. Add `engines/<engine>/config.py` and `engine.py`. The config rejects values the engine
   would misread, with the rules in `parsers/common/option_rules.py`. Import the engine's
   library only when a file is read.
2. Add the engine to `_PAGE_ENGINES` in `harborrag_runtime/config/parsers/providers.py`,
   so `config/ingestion/parsers.yaml` can name it.
3. Test the conversion of its output on recorded output, without the library.
