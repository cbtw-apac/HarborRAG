"""Test node IDs that are allowed to bypass ACL enforcement, each with its reason."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

BYPASS_TESTS: Mapping[str, str] = MappingProxyType({})
