# Parser smoke check

`parse_file.py` parses one real local document with the parsers
`config/ingestion/parsers.yaml` configures, without pytest or test doubles. A pass shows
that the file can be read, the engine runs, and the extracted text is not empty.

Read the shared [safety rules and exit codes](../../README.md#real-system-smoke-tests) before you
use sensitive documents.

## Before you start

- Run every command from the repository root, in the workspace environment from
  [CONTRIBUTING](../../../../../CONTRIBUTING.md#development-setup). Do not narrow the sync to
  one package, because `uv sync` then removes the rest of the workspace from the environment.
- `parse_file.py` loads no dotenv file. Export the variables `parsers.yaml` references first;
  `env-example/.env.parser.example` lists them.
- Use representative, non-sensitive files, with at least one of each format you support.

## Parse a file

```bash
uv run python packages/harborrag-adapters/tests/parsers/smoke/parse_file.py path/to/report.pdf
```

The parser registry picks the parser from the file type. To try other settings, copy
`parsers.yaml`, edit the copy and name it with `--config path/to/parsers.yaml`.

A pass prints one line, for example:

```text
[parsers] passed parser='pdf' chars=68 elements=1 warnings=0
```

The script never prints or saves the extracted text.

| Code | Meaning |
| --- | --- |
| `0` | Parsing succeeded and returned text |
| `1` | The parser failed, or it returned no text |
| `2` | The input file does not exist, or the options are a usage error |

## Troubleshooting

- No parser matches the file: check that its suffix is a supported format.
- `ParserUnavailableError`: the engine's library is not installed, or its service is not
  configured. The message names what is missing.
- A scanned PDF returns no text: check the engine's OCR settings in `parsers.yaml`.
