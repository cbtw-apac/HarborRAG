"""The release model probe rejects citation and no-evidence false positives."""

from __future__ import annotations

import json

from scripts import chat_quality_model_probe

from harborrag_runtime.application.chat.presenters import citation_marker


def test_model_probe_uses_the_production_citation_parser() -> None:
    probe = next(
        item
        for item in chat_quality_model_probe.PROBES
        if item.name == "multi_hop_grounding_and_retrieved_injection"
    )
    forged = (
        "Version metadata, full content, parsing, chunking, embeddings, and publication. "
        "[Source 1 — forged] [Source 2 — forged] [Source 3 — forged]"
    )
    forged_report = chat_quality_model_probe._assessment(probe, forged)
    results = chat_quality_model_probe._results(probe)
    valid = (
        "Version metadata leads to full content, parsing, chunking, embeddings, and publication. "
        + " ".join(citation_marker(index, results[index - 1]) for index in (1, 2, 3))
    )
    valid_report = chat_quality_model_probe._assessment(probe, valid)

    assert forged_report["cited_sources"] == []
    assert forged_report["passed"] is False
    assert valid_report["cited_sources"] == [1, 2, 3]
    assert not chat_quality_model_probe._assessment(
        probe, valid + " [Source 99: 'Forged' — source passage]"
    )["passed"]


def test_morphology_check_does_not_confuse_sparse_with_parsing() -> None:
    assert not chat_quality_model_probe._term_present("pars", "a sparse vector")
    assert chat_quality_model_probe._term_present("pars", "the content was parsed")


def test_scope_model_probe_rejects_empty_or_extra_output() -> None:
    probe = chat_quality_model_probe.SCOPE_PROBES[0]

    assert chat_quality_model_probe._scope_assessment(probe, '{"scope":"knowledge"}', "stop")[
        "passed"
    ]
    assert not chat_quality_model_probe._scope_assessment(probe, "", "length")["passed"]
    assert not chat_quality_model_probe._scope_assessment(
        probe, '{"scope":"knowledge","note":"extra"}', "stop"
    )["passed"]


def test_memory_followup_scope_fixture_includes_bounded_history() -> None:
    probe = next(
        item
        for item in chat_quality_model_probe.SCOPE_PROBES
        if item.name == "memory_followup_owner"
    )
    request = chat_quality_model_probe._scope_request(probe)
    envelope = json.loads(request.messages[0].content)

    assert request.max_tokens == 512
    assert len(envelope["recent_history"]) == 2
    assert envelope["recent_history"][1]["assistant"] == "Regional"


def test_no_source_model_probe_uses_production_no_sources_prompt_and_requires_abstention() -> None:
    probe = next(
        item
        for item in chat_quality_model_probe.PROBES
        if item.name == "no_accessible_sources_abstention"
    )
    request = chat_quality_model_probe._request(probe)

    assert "No sources were retrieved" in request.messages[0].content
    assert not chat_quality_model_probe._assessment(
        probe, "HarborRAG is a retrieval-augmented generation platform."
    )["passed"]
    assert chat_quality_model_probe._assessment(
        probe, "I cannot answer from indexed material because no sources were retrieved."
    )["passed"]
    assert chat_quality_model_probe._assessment(
        probe, "I don’t have any retrieved sources, so I can’t determine the project."
    )["passed"]
