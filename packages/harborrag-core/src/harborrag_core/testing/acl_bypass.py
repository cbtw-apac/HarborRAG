"""Each access-control bypass attempt and the tests that prove it is refused.

A change that renames, moves or deletes a mapped test updates its row here, because
``tests/test_acl_bypass_coverage.py`` fails on a row with no test, a node ID that names no
test, or a test outside the ``acl`` group. Node IDs are repository-relative and carry no
``[param]`` suffix, so one ID covers every case of a parametrized test.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BypassRow:
    """One bypass attempt, the answer it must get, and the tests that prove it.

    Attributes:
        story: The requirement the row comes from, in plain words rather than a tracker key.
        bypass: The bypass attempt, worded as the requirement words it.
        expected: The answer the attempt must get, such as "Not found".
        tests: Repository-relative pytest node IDs, with no ``[param]`` suffix.
    """

    story: str
    bypass: str
    expected: str
    tests: tuple[str, ...]


_RELEASE_GATES = "release gates"
_HTTP_LEAK_MATRIX = "HTTP leak matrix in CI"
_MCP_PARITY = "MCP parity"

BYPASS_TESTS: tuple[BypassRow, ...] = (
    BypassRow(
        story=_RELEASE_GATES,
        bypass="Caller names another tenant",
        expected="Not found",
        tests=(
            "packages/harborrag-engine/tests/security/test_access_service_requests.py::test_check_request_out_of_scope_targets_raise_identical_not_found",
            "packages/harborrag-app/tests/test_api_acl_key_check.py::test_bypass_forged_tenant_header_is_not_found",
        ),
    ),
    BypassRow(
        story=_RELEASE_GATES,
        bypass="Caller names an ungranted project or source",
        expected="Not found",
        tests=(
            "packages/harborrag-engine/tests/security/test_access_service_requests.py::test_check_request_out_of_scope_targets_raise_identical_not_found",
            "packages/harborrag-runtime/tests/acl/test_canary_search.py::test_narrowing_to_employees_is_not_found_and_a_source_filter_only_narrows",
        ),
    ),
    BypassRow(
        story=_RELEASE_GATES,
        bypass="Read by ID outside the grants",
        expected="Not found",
        tests=(
            "packages/harborrag-runtime/tests/acl/test_canary_reads.py::test_by_id_out_of_grant_equals_missing",
        ),
    ),
    BypassRow(
        story=_RELEASE_GATES,
        bypass="Graph search",
        expected="Refused",
        tests=(
            "packages/harborrag-engine/tests/retrieval/test_graph_closed.py::test_graph_surfaces_refused_before_the_store",
            "packages/harborrag-runtime/tests/acl/test_graph_port_access_contract.py::test_graph_read_without_scope_is_refused_before_any_query",
        ),
    ),
    BypassRow(
        story=_RELEASE_GATES,
        bypass="Another caller's cached answer",
        expected="Never returned",
        tests=(
            "packages/harborrag-runtime/tests/acl/test_canary_caches.py::test_hr_then_eng_same_query_shares_no_result",
            "packages/harborrag-engine/tests/test_reference_store_callers.py::test_reference_never_resolves_for_another_caller",
        ),
    ),
    BypassRow(
        story=_RELEASE_GATES,
        bypass="PostgreSQL unavailable",
        expected="Unavailable, no results",
        tests=(
            "packages/harborrag-adapters/tests/acl/test_permission_reader_outage.py::test_lookups_fail_fast_when_the_store_refuses",
            "packages/harborrag-adapters/tests/acl/test_permission_reader_outage.py::test_mid_session_cut_fails_unavailable_then_recovers_after_restore",
            "packages/harborrag-app/tests/acl_e2e/test_http_fail_closed.py::test_every_protected_operation_fails_closed_when_postgres_is_cut",
        ),
    ),
    BypassRow(
        story=_RELEASE_GATES,
        bypass="Stale data in Qdrant",
        expected="Dropped by the final check, alert raised",
        tests=(
            "packages/harborrag-runtime/tests/acl/test_canary_search.py::test_superseded_employees_version_dropped_and_counted_once",
            "packages/harborrag-runtime/tests/acl/test_canary_search.py::test_drift_point_dropped_as_out_of_scope_and_invisible",
            "tests/test_access_observability_assets.py::test_access_alerts_watch_the_translated_names_and_reasons",
            "tests/test_access_observability_assets.py::test_access_alert_rules_pass_promtool",
        ),
    ),
    BypassRow(
        story=_RELEASE_GATES,
        bypass="Grant revoked between two requests",
        expected="Gone within 60 seconds",
        tests=(
            "packages/harborrag-engine/tests/security/test_access_service.py::test_revoked_grant_invisible_after_ttl",
            "packages/harborrag-adapters/tests/acl/test_access_service_over_sql.py::test_revoked_grant_invisible_after_ttl_over_sql",
            "packages/harborrag-runtime/tests/acl/test_canary_reset_world.py::test_revoked_hr_employees_grant_drops_employees_without_touching_vectors",
        ),
    ),
    BypassRow(
        story=_RELEASE_GATES,
        bypass="Restricted text in logs or traces",
        expected="Zero canary hits",
        tests=(
            "packages/harborrag-app/tests/acl_e2e/test_http_telemetry_no_leak.py::test_bypass_restricted_text_absent_from_logs_and_traces",
        ),
    ),
    BypassRow(
        story=_RELEASE_GATES,
        bypass="Identity in a request field or tool argument",
        expected="Ignored or refused",
        tests=(
            "packages/harborrag-app/tests/test_api_acl_key_check.py::test_bypass_identity_in_request_fields_is_ignored",
            "packages/harborrag-app/tests/test_api_acl_search.py::test_bypass_identity_in_search_body_is_refused",
            "tests/acl/test_http_mcp_parity.py::test_forged_identity_arguments_are_refused",
        ),
    ),
    BypassRow(
        story=_RELEASE_GATES,
        bypass="User filter tries to widen",
        expected="No extra results",
        tests=(
            "packages/harborrag-runtime/tests/acl/test_canary_search.py::test_user_should_cannot_widen_access",
            "packages/harborrag-adapters/tests/repositories/unit/test_vector_qdrant/test_access_mapping.py::test_user_filter_with_should_stays_a_nested_filter",
        ),
    ),
    BypassRow(
        story=_RELEASE_GATES,
        bypass="Adapter call without a filter",
        expected="Rejected",
        tests=(
            "packages/harborrag-runtime/tests/acl/test_vector_port_access_contract.py::test_missing_scope_is_refused_and_the_store_untouched",
            "packages/harborrag-runtime/tests/acl/test_graph_port_access_contract.py::test_graph_read_without_scope_is_refused_before_any_query",
        ),
    ),
    BypassRow(
        story=_HTTP_LEAK_MATRIX,
        bypass="Forged tenant in a query parameter",
        expected="404",
        tests=(
            "packages/harborrag-app/tests/test_api_acl_key_check.py::test_bypass_forged_tenant_query_is_not_found",
        ),
    ),
    BypassRow(
        story=_HTTP_LEAK_MATRIX,
        bypass="Forged tenant in `X-Tenant-Id`",
        expected="404",
        tests=(
            "packages/harborrag-app/tests/test_api_acl_key_check.py::test_bypass_forged_tenant_header_is_not_found",
        ),
    ),
    BypassRow(
        story=_HTTP_LEAK_MATRIX,
        bypass="Narrowing to an ungranted project or source",
        expected="404, identical",
        tests=(
            "packages/harborrag-app/tests/test_api_acl_search.py::test_bypass_search_narrowing_outside_grants_is_identical_404",
        ),
    ),
    BypassRow(
        story=_HTTP_LEAK_MATRIX,
        bypass="Another tenant's project",
        expected="404, identical to an unknown project",
        tests=(
            "packages/harborrag-app/tests/test_api_acl_search.py::test_bypass_search_narrowing_outside_grants_is_identical_404",
        ),
    ),
    BypassRow(
        story=_HTTP_LEAK_MATRIX,
        bypass="Another tenant's document",
        expected="404, identical to an unknown ID",
        tests=(
            "packages/harborrag-app/tests/test_api_acl_reads.py::test_bypass_evidence_by_id_outside_grants_matches_unknown",
        ),
    ),
    BypassRow(
        story=_HTTP_LEAK_MATRIX,
        bypass="Read by ID outside the grants",
        expected="404, identical to missing",
        tests=(
            "packages/harborrag-app/tests/test_api_acl_reads.py::test_bypass_evidence_by_id_outside_grants_matches_unknown",
        ),
    ),
    BypassRow(
        story=_HTTP_LEAK_MATRIX,
        bypass="Identity in a request field",
        expected="Ignored (query, header) or 422 (body)",
        tests=(
            "packages/harborrag-app/tests/test_api_acl_key_check.py::test_bypass_identity_in_request_fields_is_ignored",
            "packages/harborrag-app/tests/test_api_acl_search.py::test_bypass_identity_in_search_body_is_refused",
        ),
    ),
    BypassRow(
        story=_HTTP_LEAK_MATRIX,
        bypass="Closed routes",
        expected="No closed route remains; graph search answers 403",
        tests=(
            "packages/harborrag-app/tests/test_api_acl_route_registry.py::test_no_operation_is_closed_after_the_acl_reopening",
            "packages/harborrag-app/tests/test_api_acl_search.py::test_bypass_chat_graph_search_is_403_graph_search_closed",
            "packages/harborrag-app/tests/test_api_acl_search.py::test_bypass_search_facet_filter_is_403_graph_search_closed",
            "packages/harborrag-app/tests/acl_e2e/test_http_leak_matrix.py::test_closed_graph_search_answers_403_to_every_key",
        ),
    ),
    BypassRow(
        story=_HTTP_LEAK_MATRIX,
        bypass="Reader key on an admin route",
        expected="403, nothing written",
        tests=(
            "packages/harborrag-app/tests/test_api_acl_key_check.py::test_bypass_reader_key_on_admin_route_is_forbidden_nothing_written",
            "packages/harborrag-app/tests/test_api_acl_admin.py::test_bypass_reader_key_on_admin_route_is_forbidden_nothing_written",
        ),
    ),
    BypassRow(
        story=_HTTP_LEAK_MATRIX,
        bypass="Bad, expired or revoked key",
        expected="401, identical",
        tests=(
            "packages/harborrag-app/tests/test_api_acl_key_check.py::test_bypass_bad_expired_revoked_key_is_identical_401",
        ),
    ),
    BypassRow(
        story=_HTTP_LEAK_MATRIX,
        bypass="Object-storage URLs",
        expected="None",
        tests=(
            "packages/harborrag-app/tests/test_api_acl_reads.py::test_bypass_no_object_storage_url_in_any_response",
        ),
    ),
    BypassRow(
        story=_HTTP_LEAK_MATRIX,
        bypass="Permission store down",
        expected="503, no results",
        tests=(
            "packages/harborrag-app/tests/test_api_acl_key_check.py::test_bypass_permission_store_down_is_503_no_results",
            "packages/harborrag-app/tests/test_api_acl_search.py::test_bypass_search_permission_store_down_is_503_no_results",
        ),
    ),
    BypassRow(
        story=_HTTP_LEAK_MATRIX,
        bypass="Another caller's cached answer",
        expected="Never replayed",
        tests=(
            "packages/harborrag-app/tests/test_api_acl_reads.py::test_bypass_other_callers_cached_answer_never_returned",
        ),
    ),
    BypassRow(
        story=_HTTP_LEAK_MATRIX,
        bypass="End to end over HTTP, on every PR",
        expected="Every cell passes",
        tests=(
            "packages/harborrag-app/tests/acl_e2e/test_http_leak_matrix.py::test_leak_matrix",
            "packages/harborrag-app/tests/acl_e2e/test_http_demo_checklist.py::test_demo_revoke_hr_employees_grant_drops_employees_within_ttl_no_reembed_one_audit_row",
            "packages/harborrag-app/tests/acl_e2e/test_http_fail_closed.py::test_demo_postgres_stopped_every_key_503_never_unfiltered",
        ),
    ),
    BypassRow(
        story=_MCP_PARITY,
        bypass="Forged tenant or group IDs in tool arguments",
        expected="Not found or refused",
        tests=(
            "tests/acl/test_http_mcp_parity.py::test_forged_tenant_argument_is_not_found",
            "tests/acl/test_http_mcp_parity.py::test_forged_identity_arguments_are_refused",
            "packages/harborrag-mcp-server/tests/test_acl_tool_calls.py::test_tenant_b_as_tool_argument_is_not_found_and_reads_nothing",
            "packages/harborrag-mcp-server/tests/test_acl_tool_calls.py::test_forged_tenant_never_reaches_the_mismatch_message",
            "packages/harborrag-mcp-server/tests/test_acl_tool_calls.py::test_identity_arguments_are_refused_before_the_tool_runs",
        ),
    ),
    BypassRow(
        story=_MCP_PARITY,
        bypass="Migrated all-tenants key",
        expected="Not found",
        tests=(
            "tests/acl/test_http_mcp_parity_changes.py::test_migrated_all_tenants_key_cannot_reach_another_tenant",
            "packages/harborrag-mcp-server/tests/test_acl_tool_calls.py::test_migrated_all_tenants_key_naming_another_tenant_is_not_found",
        ),
    ),
    BypassRow(
        story=_MCP_PARITY,
        bypass="Invalid, expired or revoked keys",
        expected="Rejected, identical",
        tests=(
            "tests/acl/test_http_mcp_parity_changes.py::test_bad_keys_are_refused_identically",
            "tests/acl/test_http_mcp_parity_changes.py::test_expired_key_is_refused_like_a_missing_one",
            "packages/harborrag-mcp-server/tests/test_acl_key_check.py::test_missing_invalid_expired_and_revoked_keys_get_identical_401",
        ),
    ),
    BypassRow(
        story=_MCP_PARITY,
        bypass="Permission store down",
        expected="Unavailable, no results",
        tests=(
            "tests/acl/test_http_mcp_parity_changes.py::test_store_down_reports_unavailable_on_mcp_for_every_key",
            "packages/harborrag-mcp-server/tests/test_acl_tool_calls.py::test_store_outage_fails_tool_calls_as_unavailable",
            "packages/harborrag-mcp-server/tests/test_acl_tools_canary.py::test_final_check_outage_fails_the_whole_call_as_unavailable",
        ),
    ),
)
"""Every bypass row. One row may need several tests."""
