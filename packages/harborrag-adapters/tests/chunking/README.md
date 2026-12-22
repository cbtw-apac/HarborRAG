# Chunking tests

These tests cover the structure-aware refiners, the recursive refiner, the refiner routing table
and default factory, language detection, and the spans and boundaries each refiner produces. All
of them are in `unit/`.

Run them from the repository root:

```bash
uv run pytest packages/harborrag-adapters/tests/chunking
```

The tests inject splitter factories and parser loaders, so they do not need the package's
`chunking` extra. The syntax-tier code tests need `tree-sitter` and `tree-sitter-python`, which
the package's `test` extra installs; without them, those tests skip instead of failing.

None of these tests may download a model or call an external service.
