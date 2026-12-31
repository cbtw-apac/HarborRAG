# Parser Configuration

[`config/ingestion/parsers.yaml`](../../../config/ingestion/parsers.yaml) (path:
`HARBORRAG_PARSER_CONFIG_PATH`) chooses the engine that turns PDFs and images into text.
Other formats use built-in parsers with no configuration. The shipped file uses LiteParse
for both, with optional OCR (reading text from scanned pages and pictures) through an
external OCR server. The alternative is a [page reader](#page-reader), which keeps headings
and tables.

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

`HarborParser` routes each file by suffix and media type to one parser family:

| Family | Formats |
| --- | --- |
| Word processing and ebooks | `.docx`, `.docm`, `.doc`, `.odt`, `.rtf`, `.epub` |
| Spreadsheets | `.xlsx`, `.xlsm`, `.xlsb`, `.xls`, `.xltx`, `.xltm`, `.ods`, `.csv`, `.tsv` |
| Presentations | `.pptx`, `.pptm`, `.ppsx`, `.ppsm`, `.ppt`, `.pps`, `.odp` |
| Markup | HTML, XHTML, Markdown, MDX |
| Structured data | `.json`, `.jsonl`, `.ndjson` |
| Pages | PDF and images |
| Text | Plain text, source code and configuration files |

A connection without `allowed_extensions` reads the common ones of these; list the others,
such as `rtf` or `ods`, in its [file type filter](../connections.md#file-type-filters).

An enabled definition in `parsers.yaml` replaces only the engine for its own formats: a
`docx` definition replaces the engine for Word, OpenDocument and RTF files while EPUB keeps
its own; a `pdf` definition replaces the whole PDF parser.

### Office files

[AnyDoc](https://pypi.org/project/firecrawl-anydoc/) reads Word, Excel, PowerPoint,
OpenDocument and RTF files on the worker itself. It needs no LibreOffice and sends nothing
over the network. Headings, lists, tables, footnotes and speaker notes stay apart, and a
workbook with several sheets names each one above its table.

What to expect:

- The content decides how a file is read, not its name. A `.doc` that is really a `.docx` or
  an RTF file is read; one that is really HTML or a PDF is refused.
- The page headers and footers of a `.docx` file are read once, before and after its text.
  Those of the other formats are left out, and so are text inside embedded pictures, the
  comments of a Word file, and the text boxes of a `.doc` or RTF file.
- A formula cell holds the result the workbook was saved with.
- Headings of an RTF file, and the title of a `.doc` or `.odt` file, are plain text. Tables of
  a `.ppt` file are read cell by cell. Save such a file as `.docx` or `.pptx` for better
  results.
- Password-protected files are refused, and so are Word 6.0 and Word 95 files. Save them again
  without a password or in a current format.
- Word and PowerPoint templates (`.dot`, `.pot`) are read only when the source reports an
  Office media type, because Graphviz and gettext files share those suffixes.

Each file is read in a process of its own that may use 2 GB of memory and two minutes. A file
that needs more is refused, and the worker carries on. The other limits are in
[Document limits](../connections.md#document-limits).

## PDFs

`engines` holds exactly one engine: `liteparse`, or `ocr-server` for a
[page reader](#page-reader). The shipped definition, excerpted (the file sets a few more
options):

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

## Page reader

The `ocr-server` engine sends the whole PDF or image to a page reader, a web service that
answers in Markdown. Headings, lists and tables stay apart, so search results name the right
section. The repository has one, built on [Myna-OCR](https://huggingface.co/greasebird/myna-ocr):
it runs on the CPU and reads text and scans. It reads the page header, footer and number of the
first page only, because they repeat on the others. To use it, replace the one entry of
`engines`, in the `pdf` definition, the `image` definition or both:

```yaml
engines:
  - backend: ocr-server
    settings:
      url: ${HARBORRAG_PAGE_READER_URL:-http://page-reader:8080/read}
      reader: myna-ocr-1.0.0
```

| Setting | Meaning |
| --- | --- |
| `url` | Where files are sent. Use `https://` for a reader on another host. Empty means no reader is set up, and each PDF or image fails with `parser_unavailable`. |
| `reader` | The name and version the service must report. Another one is refused, because two versions read the same file differently. Change it when you upgrade the reader; the edit reads every document again. |

Files go to `url` and nowhere else: a redirect and the proxy variables of the environment are
ignored. No other engine takes over when the reader is down. The run waits and tries again
under the [document retry policy](../../../deploy/temporal/README.md), and a document that
runs out of attempts fails with `page_reader_down`; the next sync reads it again. An issue or
page whose attachment meets a reader that is down is fetched again as a whole.

### Run the page reader

From the repository root, without Docker:

```bash
uv run --no-project --with-requirements deploy/page-reader/requirements.txt \
  deploy/page-reader/myna_reader.py --port 8090
```

The first start downloads about 70 MB of models. Send it a file to try it:

```bash
curl --data-binary @report.pdf http://127.0.0.1:8090/read
```

`--processes` sets how many files it reads at once, 2 by default, each with about 0.6 GB of
memory. One process read a 29-page paper in 7 seconds, and a poor scan of it in 37. The service
has no login, so keep it on a private network.

### Use another reader

Any service works that takes the file as the body of a `POST` and answers with
`{"reader": "<name-version>", "pages": [{"page": 1, "markdown": "..."}]}`. It answers 413, 415
or 422 for a file it refuses, and 429 or 5xx when HarborRAG should try again later. Tables may
be Markdown or HTML.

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
