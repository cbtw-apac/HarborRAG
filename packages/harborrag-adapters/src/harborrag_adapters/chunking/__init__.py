"""Structure-aware text refiners implementing core ``TextRefiner``.

Engine segments canonical documents and calls a refiner only for a unit that
is still above its hard token limit. ``build_text_refiner`` returns the
routing refiner that picks a code, document, text or separator strategy for
that unit; each strategy only proposes cut positions and the shared base
enforces limits, coverage, and source spans.

Importing this package needs no optional dependency: tree-sitter grammars
(``chunking-code``) and LangChain (``chunking``) are loaded only when used.
Runtime imports refiners only from this package.
"""

from harborrag_adapters._shared.text.languages import guess_language, normalize_language

from .code_structure import CodeStructureRefiner
from .document_structure import DocumentStructureRefiner
from .factory import (
    GrammarSetMismatch,
    build_text_refiner,
    grammar_set_problems,
    text_refiner_fingerprint,
)
from .recursive import RecursiveTextRefiner
from .router import RoutingTextRefiner
from .separators import SeparatorRefiner
from .text_structure import TextStructureRefiner

__all__ = [
    "CodeStructureRefiner",
    "DocumentStructureRefiner",
    "GrammarSetMismatch",
    "RecursiveTextRefiner",
    "RoutingTextRefiner",
    "SeparatorRefiner",
    "TextStructureRefiner",
    "build_text_refiner",
    "grammar_set_problems",
    "guess_language",
    "normalize_language",
    "text_refiner_fingerprint",
]
