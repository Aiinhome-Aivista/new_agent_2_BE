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


def test_05_node_scope_structuring_execution(tmp_path):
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
        'logs_dir': str(tmp_path),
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


def test_07_final_baseline_service_builds_cleanly_with_staffing_roles(tmp_path):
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

    res = FinalBaselineService.build_final_baseline(
        project_id=10,
        document_id=13,
        doc_name="demo_EL.docx",
        run_id="test_run_final",
        execution_mode="DRY_RUN",
        step_data=mock_step_data,
        logs_dir=str(tmp_path),
    )

    assert res is not None
    assert "readiness_status" in res
    assert "summary" in res
    assert res["summary"]["canonical_candidates"] >= 0


def test_08_no_logs_directory_or_files_created_by_default(capsys):
    """Verify BaselineLogger and Step4..Step10 create no logs/ folder or stdout log spam by default."""
    from services.baseline_logger import BaselineLogger, BaseStepInspectorLogger, disk_logs_enabled, disk_artifacts_enabled
    from services.step5_inspector import Step5Inspector
    from services.step6_tracer import Step6Tracer
    from services.step7_analyzer import Step7Analyzer
    from services.step8_inspector import Step8Inspector
    from services.step9_inspector import Step9Inspector
    from services.step10_inspector import Step10Inspector

    assert disk_logs_enabled() is False
    assert disk_artifacts_enabled() is False

    backend_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    default_logs_dir = os.path.join(backend_root, "logs")

    logger = BaselineLogger(999, 999)
    logger.banner("Quiet banner")
    logger.log("Quiet log")
    assert logger.log_dir == ""
    assert logger.run_log_path == ""

    step_logger = BaseStepInspectorLogger("step_check", 999, 999, "20261204_000000")
    step_logger.banner("Quiet step banner")
    step_logger.log("Quiet step log")
    assert step_logger.log_dir == ""

    s5 = Step5Inspector.execute_inspection(999, 999, "doc.docx", step4_artifact={"final_verdict": "STEP_4_VALIDATION_PASSED", "structured_records": []}, run_id="r1", timestamp_str="20261204_000000")
    s6 = Step6Tracer.execute_inspection(999, 999, "doc.docx", step5_artifact=s5["step5_artifact"], run_id="r1", timestamp_str="20261204_000000")
    s7 = Step7Analyzer.execute_inspection(999, 999, "doc.docx", step5_artifact=s5["step5_artifact"], step6_artifact=s6["step6_artifact"], run_id="r1", timestamp_str="20261204_000000")
    s8 = Step8Inspector.execute_inspection(999, 999, "doc.docx", step5_artifact=s5["step5_artifact"], run_id="r1", timestamp_str="20261204_000000")
    s9 = Step9Inspector.execute_inspection(999, 999, "doc.docx", step5_artifact=s5["step5_artifact"], step8_artifact=s8["step8_artifact"], run_id="r1", timestamp_str="20261204_000000")
    s10 = Step10Inspector.execute_synthesis(999, 999, "doc.docx", step5_artifact=s5["step5_artifact"], step8_artifact=s8["step8_artifact"], step9_artifact=s9["step9_artifact"], run_id="r1", timestamp_str="20261204_000000")

    captured = capsys.readouterr()
    assert captured.out == "", f"Expected silent stdout by default, got: {captured.out!r}"
    assert s10["step10_log_path"] == ""
    assert s10["step10_run_json_path"] == ""
    assert not os.path.exists(default_logs_dir), "Backend logs/ directory must NOT be created by default"


def test_09_project_plan_service_uses_relational_db_only():
    """Verify ProjectPlanService freezes and loads plans via DB without creating storage/ on disk."""
    import json
    from services.project_plan_service import ProjectPlanService

    backend_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    storage_dir = os.path.join(backend_root, "storage")
    assert not hasattr(ProjectPlanService, "PLAN_STORAGE_DIR")

    stored_rows = {}

    class FakeCursor:
        def __init__(self):
            self._last_row = None

        def execute(self, sql, params=None):
            q = " ".join(sql.split()).upper()
            if q.startswith("SELECT MAX(VERSION)"):
                pid = params[0]
                vers = [v for (p, v) in stored_rows if p == pid]
                self._last_row = {"max_v": max(vers) if vers else None}
            elif q.startswith("INSERT INTO PROJECT_PLANS"):
                pid, bid, ver, pjson = params
                stored_rows[(pid, ver)] = {
                    "version": ver,
                    "status": "APPROVED",
                    "is_provisional": False,
                    "plan_data": pjson,
                }
            elif "FROM PROJECT_PLANS WHERE PROJECT_ID = %S AND STATUS = 'APPROVED'" in q:
                pid = params[0]
                vers = sorted([v for (p, v) in stored_rows if p == pid], reverse=True)
                self._last_row = stored_rows[(pid, vers[0])] if vers else None
            else:
                self._last_row = None

        def fetchone(self):
            return self._last_row

    cur = FakeCursor()
    plan = ProjectPlanService.freeze_plan(
        cur,
        project_id=999,
        baseline_id=55,
        baseline_data={
            "contract": {"contract_start_date": "2027-01-22", "contract_end_date": "2027-04-30"},
            "work_items": [{"candidate_id": "wi_1", "name": "Build API"}],
            "customer_dependencies": [],
            "milestones": [],
            "commitments": {"consolidated": []},
        },
        user_id=1,
    )
    assert plan["version"] == 1
    assert (999, 1) in stored_rows

    loaded = ProjectPlanService.get_latest_plan(cur, project_id=999)
    assert loaded["status"] == "APPROVED"
    assert loaded["version"] == 1
    assert json.loads(stored_rows[(999, 1)]["plan_data"])["summary"]["total_work_items"] == 1
    assert not os.path.exists(storage_dir), "storage/ directory must NOT be created"


