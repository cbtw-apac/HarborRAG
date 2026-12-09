"""The skip of engine retrieval tests that drive a graph lane, which stays closed under ACL."""

from __future__ import annotations

import pytest

from harborrag_engine.testing.retrieval_fakes import GRAPH_LANES_CLOSED_REASON

GRAPH_LANES_CLOSED = pytest.mark.skip(reason=GRAPH_LANES_CLOSED_REASON)
"""Skip a test until graph reads carry the caller's scope."""
