"""Repository-wide pytest setup, loaded before every package's own conftest."""

from __future__ import annotations

import os
import sys
from collections.abc import Generator

import pytest

ACL_STRICT_ENV = "HARBORRAG_ACL_STRICT"
"""Set to ``1`` in the ``acl-gates`` job so a skipped ACL test fails the run."""

_ACL_MARKER = "acl"
_STRICT_ON = "1"
_STRICT_KEY = pytest.StashKey[bool]()
"""Whether ``ACL_STRICT_ENV`` was on when the session was configured."""


def _import_langchain_without_transformers() -> None:
    """Import ``langchain_core`` while ``transformers`` is hidden from it.

    ``langchain_core.language_models.base`` tries ``from transformers import
    GPT2TokenizerFast`` at import time, only to count tokens when a model does
    not, and ``transformers`` imports ``torch`` on the way in. With the Docling
    extras installed that put about 550 MB into every pytest worker that touches
    a LangChain model, which no test uses. Hiding the module makes the import
    raise ImportError, which LangChain records once and handles; the block is
    lifted straight after, so Docling and anything else can still import
    ``transformers`` normally.
    """
    if "transformers" in sys.modules:
        return
    sys.modules["transformers"] = None  # type: ignore[assignment]
    try:
        import langchain_core.language_models.base  # noqa: F401
    except ImportError:
        pass  # LangChain is optional for some installs; nothing to pre-import.
    finally:
        if sys.modules.get("transformers", ...) is None:
            del sys.modules["transformers"]


_import_langchain_without_transformers()


def fail_skipped_acl_test(item: pytest.Item, report: pytest.TestReport, *, strict: bool) -> None:
    """Turn a skipped ``acl`` report into a failure when ``strict`` is set.

    Applies to the setup and call phases. An xfail stays as it is, because it is
    declared in code and reviewed. Module-level skips never reach this hook, so
    ACL fixtures skip inside fixtures.

    Args:
        item: The test the report belongs to.
        report: The report to change in place.
        strict: Whether ``HARBORRAG_ACL_STRICT=1`` is in force.
    """
    if not strict or report.outcome != "skipped" or hasattr(report, "wasxfail"):
        return
    if report.when not in {"setup", "call"} or item.get_closest_marker(_ACL_MARKER) is None:
        return
    reason = report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
    report.outcome = "failed"
    report.longrepr = (
        f"acl test skipped under {ACL_STRICT_ENV}=1: {reason.removeprefix('Skipped: ')}"
    )


def pytest_configure(config: pytest.Config) -> None:
    """Read ``HARBORRAG_ACL_STRICT`` once, before a fixture can clear it."""
    config.stash[_STRICT_KEY] = os.environ.get(ACL_STRICT_ENV) == _STRICT_ON


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item,
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Apply ``fail_skipped_acl_test`` to each report when strict mode is on."""
    report = yield
    fail_skipped_acl_test(item, report, strict=item.config.stash.get(_STRICT_KEY, False))
    return report
