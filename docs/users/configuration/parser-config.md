# Parser Configuration

[`config/ingestion/parsers.yaml`](../../../config/ingestion/parsers.yaml) (path:
`HARBORRAG_PARSER_CONFIG_PATH`) chooses the parser engines that turn PDFs and images
into text. Other formats use built-in parsers with no configuration. The shipped file
uses LiteParse for both, with optional OCR (reading text from scanned pages and
pictures) through an external OCR server; alternatives stay in it as commented blocks.

> **Warning:** the file's bytes are part of every document's processing identity. Any
> edit to `config/ingestion/parsers.yaml` reprocesses every connection's documents on
> its next sync; see
> [What reprocesses on the next sync](runtime-settings.md#what-reprocesses-on-the-next-sync).
> The PDF engine, page limit and OCR options apply to every tenant, project and
> connection. Restart the API and worker after changing the mounted catalog.
> Rebuild and redeploy images that bundle the file.

## When the file is checked

The API and the ingestion worker load the file at startup and stop with a
configuration error if it is invalid. If it is missing, the worker does not start; the
API starts with a warning but cannot start an ingestion until the file exists.
`harborrag doctor` runs the same check (`parsers catalog`) without starting either.
Each runtime computes its processing identity from the same bytes it loads on the
first successful read. Editing the file or replacing a symlink leaves the loaded
catalog and its identity unchanged until restart.

Loading rejects a field, parser type, backend or setting the format does not have; a
setting the selected parser or backend does not support; a value a `pdf` or `image`
parser setting, or a LiteParse or MinerU engine setting, does not accept (Docling and
PaddleOCR settings are checked by name only); and two enabled definitions for the same
parser family. Errors name the definition, engine position, setting, accepted values
and value given:

```text
parser 'pdf-liteparse' engine 0 (liteparse) has an invalid setting: LiteParse num_workers must be an integer of at least 1 or null, got 0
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
`.doc` and `.ppt` engines need `olefile`, installed by the `parsers`, `document`,
`presentation` and `parsers-all` extras of `harborrag-adapters`.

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

The active LiteParse definition, excerpted (the shipped one sets a few more options).
Its one-item engine chain guarantees LiteParse; a built-in profile would create a
fallback chain that could pick another engine first.

```yaml
parsers:
  pdf-liteparse:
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
| `max_pages` | Refuses a longer PDF before any engine reads it. Default 200; `null` turns it off. A PDF whose pages cannot be counted (for example encrypted) goes to the engines, which report why it failed. |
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

A definition that names a built-in `profile` takes `ocr_server_url` in its own `settings`
and hands it to LiteParse in every profile that runs it (`liteparse`, `fast`, `balanced`
and `quality`). With an explicit `engines` chain, set it on the `liteparse` engine as
above; on the definition it fails the load.

```yaml
pdf-balanced:          # under parsers:
  parser: pdf
  enabled: true
  settings:
    profile: balanced
    ocr_server_url: ${HARBORRAG_OCR_SERVER_URL:-}
```

### Other PDF engines

A PDF definition can name an explicit backend chain, tried in order:

```yaml
pdf-layout:            # under parsers:
  parser: pdf
  enabled: true
  engines:
    - backend: pymupdf
    - backend: docling
      settings: {do_ocr: true, do_table_structure: true}
```

Backends: `pymupdf`, `docling`, `liteparse`, `mineru`, `paddleocr`. Backend settings
are strict, so switching `backend` means replacing its `settings` too. Instead of
`engines` (not both), a definition can name a built-in `settings.profile`: `liteparse` (the
default when neither is set: LiteParse, then PyMuPDF), `fast`, `balanced`, `ocr`,
`ocr_first`, `quality` or `scientific`.

### Use Docling for PDFs

Enable the `pdf-docling` definition in the catalog and disable `pdf-liteparse` to use
Docling alone. Install `harborrag-adapters[pdf-docling]` in the worker image. Restart
the API and worker with the same catalog and ingest a test PDF. The worker imports
Docling when it first builds the converter during parsing. A missing dependency can
therefore cause document failures even after a successful startup.

## Images

The shipped `image-liteparse` definition (`parser: image`) sets `ocr_engine: liteparse`,
`ocr_server_url: ${HARBORRAG_OCR_SERVER_URL:-}`, `lang: en` and `max_pixels: 25000000`.

| `ocr_engine` | Behaviour | Uses |
| --- | --- | --- |
| `liteparse` (default) | Same OCR server as scanned PDFs, else local Tesseract; no second inference runtime | `lang`, `ocr_server_url` |
| `rapidocr` | Local ONNX model, loaded lazily, one instance reused; needs the `image-rapidocr` extra | |
| `pytesseract` | External Tesseract binary; needs the `image-tesseract` extra | `lang`, `config`, `timeout` (seconds; `0` or `null` = no limit) |

Pillow decodes every image first, so `max_pixels` and decompression-bomb limits apply
before anything is uploaded. A setting only another engine uses is ignored. An unknown
`ocr_engine`, a negative `timeout` or a `max_pixels` below 1 fails the load.

## Document limits

| Document | Limit | Setting |
| --- | --- | --- |
| PDF | 200 pages | `max_pages` on the `pdf` parser |
| Image | 25 megapixels | `max_pixels` on the `image` parser |
| Spreadsheet (`xlsx`, `xls`, `csv`) | 50,000 rows or 200,000 cells per file | Fixed |
| Office and EPUB archives | 256 MiB unzipped, 5,000 members, 100:1 per member | Fixed |

A document over a limit fails with a parser error and is not retried.

## Environment and secrets

Backend secrets use `<field>_env`. MinerU can forward environment variables to its
subprocess (target: source):

```yaml
- backend: liteparse
  secrets:
    password_env: PDF_DOCUMENT_PASSWORD
- backend: mineru
  settings:
    backend: vlm-http-client
    server_url: http://127.0.0.1:30000
  environment:
    MINERU_VL_API_KEY: OPENAI_API_KEY
```

The referenced variable must be set and non-empty when the parser is built. The loader
does not read `.env` files: in a checkout the CLI loads `env/.env.parser`, and Compose
passes it to the worker (`env-example/.env.parser.example` lists optional values).
Any setting may use `${VARIABLE}` or `${VARIABLE:-default}`; an unset bare `${VARIABLE}`
fails the load. The API also loads the file but does not receive `env/.env.parser`
under Compose, so set bare references for the API too (for example in `env/.env.api`).
Do not put credentials in settings: settings named after a secret field are rejected;
use the `secrets` block.

## Load the file from Python

```python
from harborrag_runtime.config import load_parser_catalog
catalog = load_parser_catalog("config/ingestion/parsers.yaml")
pdf = catalog.build("pdf-liteparse", overrides={"min_content_chars": 100})
parser_registry = catalog.build_harbor_parser()
```

`load_parser_catalog()` allows one enabled definition per family (`docx` and `epub`
share `document`, `csv` and `excel` share `spreadsheet`, `html` and `markdown` share
markup). Loading validates the file; building resolves `secrets` and `environment` (an
unset variable fails there) and applies code overrides over YAML. A backend whose
library, executable, model, device or service is missing fails when it parses.
