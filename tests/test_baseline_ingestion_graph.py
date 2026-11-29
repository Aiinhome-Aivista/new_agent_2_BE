"""
Unit and Integration Tests for BaselineIngestionGraph in Agent 12.

Verifies:
1. StateGraph compilation, node registry, and topology (11 unified nodes).
2. BaselineIngestionState type integrity.
3. Routing step logic (next node vs. error short-circuit to END).
4. Section detection node execution.
5. Error recovery and graceful short-circuiting.
"""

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
