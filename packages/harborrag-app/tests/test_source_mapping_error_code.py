"""A refused source mapping answers 422 ``source_mapping_invalid`` with its gap."""

import pytest

from harborrag_app.operations.errors import code_for, error_body, status_for
from harborrag_core.contracts.errors import MappingGap, SourceMappingError

pytestmark = [pytest.mark.unit, pytest.mark.acl]


def test_source_mapping_error_answers_422_source_mapping_invalid() -> None:
    """Kills the ``CATALOG`` entry missing, which answers ``validation_error``."""
    error = SourceMappingError(MappingGap.PROJECT_IN_OTHER_TENANT)

    assert status_for(error) == 422
    assert code_for(error, 422) == "source_mapping_invalid"
    assert error_body(error).details == {"gap": "project_in_other_tenant"}
