from __future__ import annotations

import pytest

from harborrag_adapters.models.runtime import require_set_variables

pytestmark = pytest.mark.unit


def test_blank_variable_scan_skips_defaults_and_names_every_blank_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEMO_SET", "value")
    monkeypatch.setenv("DEMO_BLANK_B", " ")
    monkeypatch.setenv("DEMO_BLANK_A", "")
    monkeypatch.delenv("DEMO_DEFAULTED", raising=False)
    values = {
        "set": "${DEMO_SET}",
        "defaulted": "${DEMO_DEFAULTED:-}",
        "nested": [{"key": "Bearer ${DEMO_BLANK_B}"}, ("${DEMO_BLANK_A}",)],
    }

    with pytest.raises(ValueError, match="^DEMO_BLANK_A, DEMO_BLANK_B is blank$"):
        require_set_variables(values)
    require_set_variables({"set": "${DEMO_SET}", "defaulted": "${DEMO_DEFAULTED:-}"})
