"""
Unit and Integration Tests for BaselineIngestionGraph in Agent 12.

Verifies:
1. StateGraph compilation, node registry, and topology (11 unified nodes).
2. BaselineIngestionState type integrity.
3. Routing step logic (next node vs. error short-circuit to END).
4. Section detection node execution.
5. Error recovery and graceful short-circuiting.
"""

import os
import pytest
from unittest.mock import patch, MagicMock
from agents.baseline_ingestion_graph import (
    build_baseline_ingestion_graph,
    get_baseline_ingestion_graph,
    BaselineIngestionState,
    route_step,
    node_detect_sections,
)
from langgraph.graph import END


def test_01_baseline_graph_compilation_and_nodes():
    """Verify that build_baseline_ingestion_graph compiles successfully with all 11 nodes."""
    graph = get_baseline_ingestion_graph()
    assert graph is not None

    expected_nodes = {
        'parse_document',
        'detect_sections',
        'extract_candidates',
        'scope_structuring',
        'safety_gate',
        'traceability_audit',
        'contract_ambiguity',
        'milestones_and_dag',
        'recurring_commitments',
        'contractual_risk',
        'final_synthesis_and_persist',
    }

    graph_nodes = set(graph.nodes.keys())
    for node in expected_nodes:
        assert node in graph_nodes, f"Missing required node in BaselineIngestionGraph: {node}"


def test_02_route_step_logic():
    """Verify routing logic: advances to next node when healthy, short-circuits to END on error."""
    router = route_step('detect_sections')

    # Healthy state -> proceeds to target node
    healthy_state: BaselineIngestionState = {
        'pipeline_error': None,
    }
    assert router(healthy_state) == 'detect_sections'

    # Error state -> short-circuits to END
    error_state: BaselineIngestionState = {
        'pipeline_error': 'node_parse_document: Document download failed',
    }
    assert router(error_state) == END


def test_03_node_detect_sections():
    """Verify node_detect_sections executes structural heading detection."""
    mock_chunks = [
        {"chunk_index": 0, "text": "1. Project Scope and Deliverables\nThe vendor shall build a portal."},
        {"chunk_index": 1, "text": "2. Exclusions\nHardware procurement is out of scope."},
    ]

    mock_logger = MagicMock()

    state: BaselineIngestionState = {
        'project_id': 1,
        'document_id': 10,
        'chunks': mock_chunks,
        'logger': mock_logger,
        'emit': None,
        'pipeline_error': None,
    }

    updated_state = node_detect_sections(state)
    assert updated_state.get('pipeline_error') is None
    assert 'chunks_with_sections' in updated_state
    assert 'section_stats' in updated_state
    assert isinstance(updated_state['chunks_with_sections'], list)


def test_04_error_short_circuit_in_graph():
    """Verify that a fatal parsing error halts the graph cleanly at END."""
    graph = get_baseline_ingestion_graph()

    # Document ID -9999 will cause document fetch to fail and trigger pipeline_error
    failing_state: BaselineIngestionState = {
        'project_id': 9999,
        'document_id': -9999,
        'mode': 'DEEP_SCAN',
        'execution_mode': 'INSPECTION',
        'db_conn': None,
        'logger': MagicMock(),
        'emit': None,
        'pipeline_error': None,
        'is_completed': False,
    }

    final_state = graph.invoke(failing_state)
    assert final_state.get('pipeline_error') is not None
    assert "node_parse_document" in final_state['pipeline_error']
    assert final_state.get('is_completed') is False


def test_05_node_scope_structuring_execution():
    """Verify node_scope_structuring correctly calls Step4Inspector with step3_artifact and raw_candidates."""
    from agents.baseline_ingestion_graph import node_scope_structuring
    from services.step4_inspector import Step4Inspector

    mock_candidates = [
        {
            "candidate_id": "cand_001",
            "name": "Design User Authentication Module",
            "description": "Vendor shall design OAuth2 flow",
            "section": "Project Scope and Deliverables",
            "scope_type": "DELIVERABLE",
            "source_locator": "chunk_0",
            "chunk_index": 0,
            "provenance_status": "VERIFIED",
            "verification_status": "VERIFIED",
            "evidence_text": "Vendor shall design OAuth2 flow",
            "evidence_snippet": "Vendor shall design OAuth2 flow",
            "evidence_offset_start": 0,
            "evidence_offset_end": 31,
        }
    ]

    mock_logger = MagicMock()
    mock_emit = MagicMock()

    state: BaselineIngestionState = {
        'project_id': 10,
        'document_id': 13,
        'doc_name': 'demo_EL.docx',
        'raw_candidates': mock_candidates,
        'diagnostic_artifact': {
            'step3_candidate_extraction': {
                'total_canonical_candidates': 1,
                'candidates': mock_candidates,
            }
        },
        'run_id': 'test_run_123',
        'timestamp_str': '20261130_000000',
        'logs_dir': os.path.join(os.path.dirname(__file__), '..', 'logs'),
        'logger': mock_logger,
        'emit': mock_emit,
        'pipeline_error': None,
    }

    updated_state = node_scope_structuring(state)
    assert updated_state.get('pipeline_error') is None, f"Unexpected error: {updated_state.get('pipeline_error')}"
    assert 'step4_results' in updated_state
    assert updated_state['step4_results']['verdict'] in ("STEP_4_VALIDATION_PASSED", "STEP_4_VALIDATION_PASSED_WITH_WARNINGS")


def test_06_step4_inspector_accepts_step3_artifact_and_arbitrary_kwargs():
    """Verify Step4Inspector.execute_inspection handles step3_artifact, missing raw_candidates, and **kwargs gracefully."""
    from services.step4_inspector import Step4Inspector

    mock_candidates = [
        {
            "candidate_id": "cand_002",
            "name": "Weekly Progress Status Reports",
            "description": "Provide weekly progress reports to steering committee",
            "section": "Governance",
            "scope_type": "DELIVERABLE",
            "source_locator": "chunk_1",
            "chunk_index": 1,
            "provenance_status": "VERIFIED",
            "verification_status": "VERIFIED",
            "evidence_text": "Provide weekly progress reports",
            "evidence_snippet": "Provide weekly progress reports",
        }
    ]

    res = Step4Inspector.execute_inspection(
        project_id=10,
        document_id=13,
        doc_name="demo_EL.docx",
        step3_artifact={"step3_candidate_extraction": {"candidates": mock_candidates}},
        run_id="test_run_456",
        timestamp_str="20261130_000000",
        unexpected_future_kwarg="should_not_crash",
    )

    assert res is not None
    assert "step4_artifact" in res
    assert res["total_candidates"] == 1


def test_07_final_baseline_service_builds_cleanly_with_staffing_roles():
    """Verify FinalBaselineService.build_final_baseline handles staffing roles and regex patterns without NameError."""
    from services.final_baseline_service import FinalBaselineService

    mock_step_data = {
        4: {'json_data': {'structured_records': [{'candidate_id': 'c1', 'name': 'Project Manager', 'description': 'Client PM role', 'role': 'CLIENT'}]}},
        5: {'json_data': {'proposed_scope_items_preview': []}},
        6: {'json_data': {'traceability_matrix': []}},
        7: {'json_data': {'findings': []}},
        8: {'json_data': {'dependencies_preview': [{'candidate_id': 'd1', 'name': 'Integration Manager', 'description': 'Oversee integration'}]}},
        9: {'json_data': {'recurring_commitments': []}},
        10: {'json_data': {}},
    }

    logs_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "logs"))
    res = FinalBaselineService.build_final_baseline(
        project_id=10,
        document_id=13,
        doc_name="demo_EL.docx",
        run_id="test_run_final",
        execution_mode="DRY_RUN",
        step_data=mock_step_data,
        logs_dir=logs_dir,
    )

    assert res is not None
    assert "readiness_status" in res
    assert "summary" in res
    assert res["summary"]["canonical_candidates"] >= 0


