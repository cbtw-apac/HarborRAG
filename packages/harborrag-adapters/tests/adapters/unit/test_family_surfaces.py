import json
import subprocess
import sys

import pytest

pytestmark = pytest.mark.unit

FAMILIES = ("chunking", "connectors", "models", "parsers", "repositories", "topology")

OPTIONAL_LIBRARIES = frozenset(
    {
        "PIL",
        "aiobotocore",
        "alembic",
        "asyncpg",
        "bs4",
        "cryptography",
        "defusedxml",
        "docling",
        "falkordb",
        "fitz",
        "greenlet",
        "langchain_core",
        "langchain_text_splitters",
        "langfuse",
        "litellm",
        "liteparse",
        "mineru",
        "odf",
        "olefile",
        "onnxruntime",
        "openpyxl",
        "opentelemetry",
        "paddleocr",
        "pptx",
        "pyarrow",
        "pymupdf",
        "pytesseract",
        "qdrant_client",
        "rapidocr",
        "redis",
        "sqlalchemy",
        "tree_sitter",
        "xlrd",
        "yaml",
    }
)

PROBE = """
import importlib, json, sys
family = importlib.import_module("harborrag_adapters." + sys.argv[1])
loaded = sorted({name.split(".")[0] for name in sys.modules})
unresolved = [name for name in family.__all__ if not hasattr(family, name)]
print(json.dumps({"loaded": loaded, "exports": list(family.__all__), "unresolved": unresolved}))
"""


@pytest.mark.parametrize("family", FAMILIES)
def test_family_surface_loads_no_optional_library_and_resolves_every_export(family: str) -> None:
    completed = subprocess.run(
        [sys.executable, "-c", PROBE, family], check=True, capture_output=True, text=True
    )
    probe = json.loads(completed.stdout)

    assert OPTIONAL_LIBRARIES.isdisjoint(probe["loaded"])
    assert probe["exports"] == sorted(probe["exports"])
    assert probe["unresolved"] == []
