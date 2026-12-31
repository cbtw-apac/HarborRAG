# Parser Configuration

[`config/ingestion/parsers.yaml`](../../../config/ingestion/parsers.yaml) (path:
`HARBORRAG_PARSER_CONFIG_PATH`) chooses the engine that turns PDFs and images into text.
Other formats use built-in parsers with no configuration. The shipped file uses LiteParse
for both, with optional OCR (reading text from scanned pages and pictures) through an
external OCR server.

> **Warning:** the file's bytes are part of every document's processing identity. Any
> edit to `config/ingestion/parsers.yaml` reprocesses every connection's documents on
> its next sync; see
> [What reprocesses on the next sync](runtime-settings.md#what-reprocesses-on-the-next-sync).
> The PDF and image engines, page limit and OCR options apply to every tenant, project and
> connection. Restart the API and worker after changing the mounted catalog.
> Rebuild and redeploy images that bundle the file.

## When the file is checked

The API and the ingestion worker load the file at startup and stop with a
configuration error if it is invalid. If it is missing, the worker does not start; the
API starts with a warning but cannot start an ingestion until the file exists.
`harborrag doctor` runs the same check (`parsers catalog`) without starting either.
Loading rejects a field, parser type or backend HarborRAG does not have; a setting the
parser or its engine does not have, or a value it does not accept; a `pdf` or `image`
definition without exactly one engine; and two enabled definitions for the same parser
family. Errors name the definition, engine, setting, accepted values and value given:

Each runtime computes its processing identity from the same bytes it loads on the
first successful read. Editing the file or replacing a symlink leaves the loaded
catalog and its identity unchanged until restart.

```text
parser 'pdf' engine (liteparse) has an invalid setting: LiteParse num_workers must be an integer of at least 1 or null, got 0
```

## Formats HarborRAG reads

`HarborParser` routes each file by suffix and media type. Its default stack reads
PPTX/PPTM, legacy PPT, DOCX, legacy DOC, ODT, Excel (including legacy XLS), CSV/TSV,
images, HTML/XHTML, EPUB, JSON/JSONL/NDJSON, Markdown/MDX, PDFs, and plain text, source
and config formats. An enabled definition in `parsers.yaml` replaces only the engine
for its own formats: a `docx` definition replaces the DOCX engine while DOC, ODT and
EPUB keep theirs; a `pdf` definition replaces the whole PDF parser.

### Legacy Microsoft Office binary formats

Pre-2007 binary (OLE) files are read without LibreOffice or another converter. The
`.doc` and `.ppt` engines need `olefile`, installed by the `parsers`, `document` and
`presentation` extras of `harborrag-adapters`.

| Format | Suffixes / MIME type | Engine | What is extracted |
| --- | --- | --- | --- |
| Word 97-2003 | `.doc` / `application/msword` | `doc` (olefile) | Body paragraphs and tables, headers/footers, text boxes, footnotes, endnotes, comments; field codes are replaced by their displayed result |
| PowerPoint 97-2003 | `.ppt`, `.pps` / `application/vnd.ms-powerpoint` | `ppt` (olefile) | One element per slide, plus speaker notes; master-slide placeholder prompts are skipped |
| Excel 97-2003 | `.xls` / `application/vnd.ms-excel` | `excel` (xlrd) | One table per sheet |

Limits: Word 6.0/95 files are rejected (re-save as `.docx`), as are password-protected
or obfuscated files. Legacy 8-bit Vietnamese font text (TCVN3/ABC, VNI) is extracted as
stored (Latin-1 look-alikes), not converted to Unicode. Content decides the parser: a
`.doc`/`.ppt` that is really DOCX/PPTX goes to that engine; one that is really RTF,
HTML or MHTML is rejected. `.doc` table cells ignore table formatting, so empty cells
can shift a column. Templates (`.dot`, `.pot`) route here only by media type. With media
type `text/plain` those suffixes reach the plain-text parser (Graphviz, gettext); otherwise
they are unsupported.

## PDFs

The shipped definition, excerpted (the file sets a few more options). `engines` holds
exactly one engine; `liteparse` is the only one there is.

```yaml
parsers:
  pdf:
    parser: pdf
    enabled: true
    settings:
      min_content_chars: 20
      max_pages: 200
    engines:
      - backend: liteparse
        settings:
          output_format: markdown
          ocr_enabled: true
          ocr_language: en
          ocr_server_url: ${HARBORRAG_OCR_SERVER_URL:-}
          dpi: 150
          num_workers: 3
          strip_code_fences: true
```

| Setting | Meaning |
| --- | --- |
| `min_content_chars` | Fails a PDF when the engine reads fewer characters than this. Default 20. |
| `max_pages` | Refuses a longer PDF before the engine reads it. Default 200; `null` turns it off. |
| `strip_code_fences` | Drops the Markdown code-fence lines LiteParse adds around blocks it reads as preformatted (often ordinary prose on forms and scans). No text is lost; `false` keeps them. |
| `output_format` | `markdown`, `text` or `json`. |
| `image_mode` | `placeholder`, `embed` or `off` (`none` means `off`). |
| `dpi`, `num_workers` | At least 1. |
| `extra_options` | Passed to LiteParse unchecked; LiteParse rejects unknown ones at its first PDF. Cannot repeat a setting that has its own key. |

HarborRAG checks `output_format` and `image_mode` itself, because LiteParse silently
replaces unknown values with its default. YAML reads unquoted `yes`, `no`, `on`, `off`
as booleans: `image_mode: off` still works, but quote others, such as language `'no'`.

### OCR server

`ocr_server_url` points at a self-hosted OCR service that LiteParse calls for scanned
pages. It comes from `HARBORRAG_OCR_SERVER_URL` (in `env/.env.parser` in a checkout).
When unset or empty, LiteParse OCRs locally with Tesseract. The repository's Compose
files do not start an OCR server.

- Worker in a container: use a Docker DNS name and container port, not `localhost` (the
  worker itself). With the server on the external `harborrag-data-network` as
  `ppocr-server`: `HARBORRAG_OCR_SERVER_URL=http://ppocr-server:8888/ocr`
- Parser on the host: `HARBORRAG_OCR_SERVER_URL=http://localhost:8888/ocr`

A PDF that needs a password is refused.

## Images

The shipped `image` definition runs the same engine on a picture:

```yaml
image:                 # under parsers:
  parser: image
  enabled: true
  settings:
    max_pixels: 25000000
  engines:
    - backend: liteparse
      settings:
        ocr_language: en
        ocr_server_url: ${HARBORRAG_OCR_SERVER_URL:-}
```

HarborRAG reads each image's header first, so `max_pixels` and Pillow's own limit on
oversized images apply before anything is uploaded. An image without text becomes an empty
document. `enabled: false` in the parser's `settings` turns every image into one.

## Document limits

| Document | Limit | Setting |
| --- | --- | --- |
| PDF | 200 pages | `max_pages` on the `pdf` parser |
| Image | 25 megapixels | `max_pixels` on the `image` parser |
| Spreadsheet (`xlsx`, `xls`, `csv`) | 50,000 rows or 200,000 cells per file | Fixed |
| Office and EPUB archives | 256 MiB unzipped, 5,000 members, 100:1 per member | Fixed |

A document over a limit fails with a parser error and is not retried.

## Environment variables

Any setting may use `${VARIABLE}` or `${VARIABLE:-default}`; an unset bare `${VARIABLE}`
fails the load. The loader does not read `.env` files: in a checkout the CLI loads
`env/.env.parser`, and Compose passes it to the worker
(`env-example/.env.parser.example` lists the values).
The API also loads the file but does not receive `env/.env.parser` under Compose, so set
bare references for the API too (for example in `env/.env.api`). Do not write a credential
into the file; put the URL that holds it in a variable.

## Load the file from Python

```python
from harborrag_runtime.config import load_parser_catalog
catalog = load_parser_catalog("config/ingestion/parsers.yaml")
pdf = catalog.build("pdf", overrides={"min_content_chars": 100})
parser_registry = catalog.build_registry()
```

`load_parser_catalog()` allows one enabled definition per family (`docx` and `epub`
share `document`, `csv` and `excel` share `spreadsheet`, `html` and `markdown` share
markup). Loading validates the file; building applies code overrides over YAML. An engine
whose library is missing fails when it parses.
