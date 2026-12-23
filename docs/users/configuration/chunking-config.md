# Chunking Configuration

[`config/ingestion/chunking.yaml`](../../../config/ingestion/chunking.yaml) controls how
HarborRAG splits documents into chunks before embedding them: chunk sizes, which profile
each source uses, and how a piece that is still too large is split.

The file is optional. The runtime reads it from `HARBORRAG_CHUNKING_CONFIG_PATH`. When
the file is missing and that path was not set explicitly, built-in defaults apply (the
same values as the checked-in file). An explicitly set path that does not exist is an
error. To cap chunk size for one tenant, project or connection without editing the file,
use the `chunking.max_tokens`
[runtime setting](runtime-settings.md#settings-and-their-levels).

> **Changing any value re-chunks and re-embeds** each document the next time it is
> ingested: every value except `refiner.require_code_grammars` is part of the processing
> identity. The API and the workers must read the same file, or they disagree on that
> identity. `harborrag doctor` validates
> the file in its `chunking policy` check.

## File layout

```yaml
version: 1
configuration_version: canonical-source-policies   # bump to force a re-chunk
create_route_chunks: true                           # document/section route chunks

refiner:
  strategy: structure            # structure | recursive
  require_code_grammars: true

default_profile: canonical
profiles:
  canonical:
    strategy: canonical
    limits: {minimum_tokens: 120, target_tokens: 700, maximum_tokens: 1100, overlap_tokens: 0}
  jira:
    strategy: jira
    limits: {minimum_tokens: 80, target_tokens: 600, maximum_tokens: 1000, overlap_tokens: 40}
  confluence:
    strategy: confluence
    limits: {minimum_tokens: 120, target_tokens: 750, maximum_tokens: 1200, overlap_tokens: 0}

source_profiles:       # connector type -> profile
  confluence: confluence
  jira: jira
```

- A section you leave out keeps its default.
- `profiles` and `source_profiles` replace the defaults as a whole: list every profile
  you still use.
- Unknown keys, duplicate keys and inconsistent limits are rejected at load time.

## Profile keys

A profile is a named set of chunking rules. Each source type uses the profile
`source_profiles` maps it to, or `default_profile`. A unit is one structural piece of a
parsed document: a paragraph, table, list or code block.

| Profile key | Meaning |
| --- | --- |
| `strategy` | Chunk strategy that builds units: `canonical`, `jira` or `confluence` |
| `limits.minimum_tokens` | Smaller chunks merge with a compatible neighbour |
| `limits.target_tokens` | Size the packer aims for |
| `limits.maximum_tokens` | Hard limit. A larger unit goes to the refiner |
| `limits.soft_maximum_tokens` | Packing ceiling (default `maximum_tokens`) |
| `limits.overlap_tokens` | Text repeated from the previous split. Default `0`; must stay below `target_tokens`. Code, JSON, log and table units never overlap |
| `merge_small_peers` | Join small adjacent units of one section (default `true`) |
| `preserve_sections` | Carry the heading path on every chunk (default `true`) |
| `repeat_table_headers` | Repeat column headers on every table part (default `true`) |

## Refiner

The refiner splits only a unit still above `maximum_tokens` after segmentation. Each
split maps back to an exact range of the source text. Set `refiner.strategy` to:

- `structure` (default): routes each unit to a strategy that understands it (below).
- `recursive`: the LangChain recursive character splitter, installed with
  `pip install "harborrag-adapters[chunking]"`. It splits at blank lines, line breaks,
  sentence punctuation and spaces, ignoring code and Markdown structure.

| Unit (`structure`) | Split at |
| --- | --- |
| Code block or code symbol | Syntax boundaries (tree-sitter). Comments and decorators stay with the definition they introduce |
| Table, table row, list, JSON path, or explicit separators | Line breaks |
| Prose containing Markdown structure | Headings, fence and quote edges, list items, then prose cuts |
| Other prose | Paragraphs, then sentence ends (abbreviations and decimals are not cut), then lines, clauses and words |

A piece of a long method keeps the signatures around it (for example `class Foo:` /
`def run(self):`) in its `enclosing_scope` metadata; they lead its embedding and search
text, so the piece is found by the method's name. Markdown code fences pass their
language (```` ```python ````) to the splitter,
and source files (`.py`, `.ts`, `.go`, `.yaml`, ...) are parsed as code that keeps its
indentation. A document picks this up when it is parsed again; a connector-free reindex
reuses the stored parse.

## Code splitting needs the tree-sitter grammars

Syntax-aware code splitting needs one tree-sitter grammar package per language. The
worker images, the CLI image, `harborrag[local]`, `harborrag-app[production]` and
`harborrag-runtime[production]` install them. Elsewhere, run
`pip install "harborrag-adapters[chunking-code]"`.

| Setting | Missing or wrong-version grammar |
| --- | --- |
| `require_code_grammars: true` (default) | Ingestion stops at startup; `harborrag doctor` fails its `chunking policy` check |
| `require_code_grammars: false` | `harborrag doctor` only warns. The gap is logged and code splits at definition keywords, blank lines and line breaks |

The processing identity names the grammar set without checking what is installed, so
keep `true` to get identical code splits on every process. With `false`, workers with
and without grammars chunk code differently under the same identity, and installing the
grammars later does not re-chunk what is already stored.
