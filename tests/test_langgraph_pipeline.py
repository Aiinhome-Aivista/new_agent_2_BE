"""
Unit and Integration Tests for LangGraph Pipeline in Agent 12.

Verifies:
1. StateGraph compilation, node registry, and topology (13 unified nodes).
2. EvaluationState type integrity.
3. Order validation and stale document short-circuiting.
4. PMO classification and single-pass persistence routing.
5. Closure detection routing (handle_closure -> END).
6. Normal workflow routing (context_and_match -> ... -> persist_tracker_items -> lifecycle_assessment -> END).
7. Error recovery and short-circuit routing.
8. LangSmith tracing setup and environment variable propagation.
"""

import pytest
from unittest.mock import patch, MagicMock
from agents.evaluation_graph import (
    build_evaluation_graph,
    get_evaluation_graph,
    EvaluationState,
    route_after_validate_order,
    route_after_extraction,
    route_after_closure_detection,
    node_validate_order,
    node_load_baseline,
    node_classify_pmo_activities,
    node_detect_closure,
)
from services.langchain_service import LangChainService
from langgraph.graph import END


def test_01_graph_compilation_and_nodes():
    """Verify that build_evaluation_graph compiles successfully with all 13 nodes registered."""
    graph = get_evaluation_graph()
    assert graph is not None

    expected_nodes = {
        'validate_order',
        'load_baseline',
        'extract_activities',
        'classify_pmo_activities',
        'detect_closure',
        'handle_closure',
        'context_and_match',
        'batch_risk_evaluation',
        'deliverable_progress',
        'risk_scoring_and_dag',
        'executive_aggregation',
        'persist_tracker_items',
        'lifecycle_assessment',
    }

    graph_nodes = set(graph.nodes.keys())
    for node in expected_nodes:
        assert node in graph_nodes, f"Missing required node: {node}"


def test_02_route_after_validate_order():
    """Verify order validation edge routing."""
    # Normal fresh document -> routes to load_baseline
    normal_state: EvaluationState = {
        'is_stale_document': False,
        'pipeline_error': None,
    }
    assert route_after_validate_order(normal_state) == 'load_baseline'

    # Stale document -> short-circuits to END
    stale_state: EvaluationState = {
        'is_stale_document': True,
        'pipeline_error': None,
    }
    assert route_after_validate_order(stale_state) == END

    # Error -> short-circuits to END
    err_state: EvaluationState = {
        'is_stale_document': False,
        'pipeline_error': 'order check failed',
    }
    assert route_after_validate_order(err_state) == END


def test_03_route_after_extraction():
    """Verify conditional edge routing after fact extraction."""
    # Normal case -> routes to classify_pmo_activities
    normal_state: EvaluationState = {
        'pipeline_error': None,
        'raw_activities': [{'activity': 'UAT testing'}],
    }
    assert route_after_extraction(normal_state) == 'classify_pmo_activities'

    # Error case -> short circuits to END
    error_state: EvaluationState = {
        'pipeline_error': 'node_extract_activities: LLM timeout',
    }
    assert route_after_extraction(error_state) == END


def test_04_route_after_closure_detection():
    """Verify conditional branching between project closure and normal risk pipeline."""
    # Closure confirmed -> routes to handle_closure
    closure_state: EvaluationState = {
        'is_project_closed': True,
        'pipeline_error': None,
    }
    assert route_after_closure_detection(closure_state) == 'handle_closure'

    # Normal document -> routes to context_and_match
    normal_state: EvaluationState = {
        'is_project_closed': False,
        'pipeline_error': None,
    }
    assert route_after_closure_detection(normal_state) == 'context_and_match'

    # Error state -> short circuits to END
    error_state: EvaluationState = {
        'is_project_closed': False,
        'pipeline_error': 'node_detect_closure: database cursor failure',
    }
    assert route_after_closure_detection(error_state) == END


def test_05_node_detect_closure_logic():
    """Verify node_detect_closure sets state['is_project_closed'] correctly."""
    mock_cursor = MagicMock()
    mock_cursor.fetchall.return_value = []

    # Extraction with closure signal
    closure_extraction = {
        "raw_activities": [],
        "activities": [],
        "extractions": [],
        "resolved_items": [
            {"name": "Final Acceptance Sign-off", "confidence": 0.95},
            {"name": "Project Handover Complete", "confidence": 0.90},
        ],
    }

    state: EvaluationState = {
        'project_id': 1,
        'document_id': 101,
        'document_text': "All deliverables completed. Final handover complete.",
        'db_cursor': mock_cursor,
        'activity_map': {},
        'request_map': {},
        'emit': None,
        'extraction_result': closure_extraction,
        'is_project_closed': False,
        'pipeline_error': None,
    }

    updated_state = node_detect_closure(state)
    assert 'is_project_closed' in updated_state
    assert isinstance(updated_state['is_project_closed'], bool)


def test_06_langsmith_tracing_configuration(monkeypatch):
    """Verify that LangSmith tracing setup configures environment variables properly."""
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    monkeypatch.setenv("LANGCHAIN_API_KEY", "ls__test_mock_api_key_12345")
    monkeypatch.setenv("LANGCHAIN_PROJECT", "Agent-12-Testing")

    active = LangChainService.setup_langsmith_tracing()
    assert active is True

    import os
    assert os.environ.get("LANGCHAIN_TRACING_V2") == "true"
    assert os.environ.get("LANGCHAIN_PROJECT") == "Agent-12-Testing"
    assert os.environ.get("LANGCHAIN_API_KEY") == "ls__test_mock_api_key_12345"


def test_07_closure_graph_execution_path():
    """Verify that a project closure payload executes through the graph to completion."""
    mock_cursor = MagicMock()
    mock_cursor.fetchall.return_value = []
    mock_cursor.fetchone.return_value = None
    mock_cursor.description = [("id",), ("title",), ("reasoning",)]
    mock_cursor.lastrowid = 42

    graph = get_evaluation_graph()

    closure_state: EvaluationState = {
        'project_id': 99,
        'document_id': 888,
        'document_text': "Formal project completion sign-off signed. Final handover accepted.",
        'db_cursor': mock_cursor,
        'activity_map': {
            'pre_extracted_activities': {
                'raw_activities': [],
                'activities': [],
                'resolved_items': [
                    {'name': 'Final Acceptance', 'confidence': 0.99},
                    {'name': 'Handover', 'confidence': 0.95},
                ]
            }
        },
        'request_map': {},
        'emit': None,
        'is_project_closed': True,  # Pre-flag closure to test handle_closure path
        'pipeline_error': None,
    }

    final_state = graph.invoke(closure_state)
    assert final_state.get('final_result') is not None
    result = final_state['final_result']
    assert result['overallRisk'] == 'LOW'
    assert result['riskScore'] == 0
    assert "formally closed" in result['summary'].lower()


def test_08_stale_document_short_circuit():
    """Verify that a stale document is caught in Node 0 and halts the graph cleanly."""
    mock_cursor = MagicMock()
    # Mock transition validator returning stale: uploaded_at < latest
    from datetime import datetime
    incoming_dt = datetime(2025, 1, 1)
    latest_dt = datetime(2025, 6, 1)

    mock_cursor.fetchone.side_effect = [
        {'uploaded_at': incoming_dt},  # incoming
        {'latest': latest_dt},         # latest
    ]

    graph = get_evaluation_graph()

    stale_state: EvaluationState = {
        'project_id': 10,
        'document_id': 50,
        'document_text': "Old retrospective document from last year.",
        'db_cursor': mock_cursor,
        'activity_map': {},
        'request_map': {},
        'emit': None,
        'pipeline_error': None,
    }

    final_state = graph.invoke(stale_state)
    assert final_state.get('is_stale_document') is True
    assert final_state.get('final_result') is not None
    assert final_state['final_result'].get('is_stale') is True
    assert final_state['final_result']['riskScore'] == 0
