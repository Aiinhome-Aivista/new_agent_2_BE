"""
Unit and Integration Tests for TemporalSweepGraph in Agent 12.

Verifies:
1. StateGraph compilation, node registry, and topology.
2. Branch routing functions (route_after_init, route_after_stale, route_after_due_scan).
3. Stale silence scan node execution.
4. Due deliverables scan and follow-up dispatch nodes.
5. Full unified sweep end-to-end execution.
6. followup_scheduler backward-compatibility integration.
7. Resilient error handling and executive telemetry report synthesis.
"""

import datetime
from unittest.mock import patch, MagicMock
import pytest

from agents.temporal_sweep_graph import (
    build_temporal_sweep_graph,
    get_temporal_sweep_graph,
    node_init_sweep,
    node_scan_stale_silence,
    node_scan_due_deliverables,
    node_dispatch_followups,
    node_synthesize_report,
    route_after_init,
    route_after_stale,
    route_after_due_scan,
    run_temporal_sweep,
    TemporalSweepState,
)
from services.followup_scheduler import run_followup_checks, run_stale_project_sweep_job


def test_01_graph_compilation_and_topology():
    """Verify TemporalSweepGraph compiles with all required nodes."""
    graph = get_temporal_sweep_graph()
    assert graph is not None

    expected_nodes = {
        "init_sweep",
        "scan_stale_silence",
        "scan_due_deliverables",
        "dispatch_followups",
        "synthesize_report",
    }
    graph_nodes = set(graph.nodes.keys())
    for node in expected_nodes:
        assert node in graph_nodes, f"Missing required node in TemporalSweepGraph: {node}"


def test_02_route_branching_logic():
    """Verify conditional edge routing decisions for different sweep types and errors."""
    # route_after_init
    assert route_after_init({"sweep_type": "ALL", "pipeline_error": None}) == "scan_stale"
    assert route_after_init({"sweep_type": "STALE_SILENCE", "pipeline_error": None}) == "scan_stale"
    assert route_after_init({"sweep_type": "DUE_DELIVERABLES", "pipeline_error": None}) == "scan_due"
    assert route_after_init({"sweep_type": "ALL", "pipeline_error": "DB down"}) == "synthesize"

    # route_after_stale
    assert route_after_stale({"sweep_type": "ALL", "pipeline_error": None}) == "scan_due"
    assert route_after_stale({"sweep_type": "STALE_SILENCE", "pipeline_error": None}) == "synthesize"
    assert route_after_stale({"sweep_type": "ALL", "pipeline_error": "Stale scan failed"}) == "synthesize"

    # route_after_due_scan
    assert route_after_due_scan({"due_items": [{"id": 1}], "pipeline_error": None}) == "dispatch"
    assert route_after_due_scan({"due_items": [], "pipeline_error": None}) == "synthesize"
    assert route_after_due_scan({"due_items": [{"id": 1}], "pipeline_error": "Query failed"}) == "synthesize"


def test_03_node_init_sweep():
    """Verify initialization normalizes date and checks connectivity."""
    state: TemporalSweepState = {
        "sweep_date": "2027-01-29",
        "sweep_type": "ALL",
        "stale_cadence_days": 14,
    }

    mock_conn = MagicMock()
    with patch("agents.temporal_sweep_graph.get_db_connection", return_value=mock_conn):
        result = node_init_sweep(state)
        assert result["sweep_date"] == "2027-01-29"
        assert result["sweep_type"] == "ALL"
        assert result["stale_cadence_days"] == 14
        assert result["pipeline_error"] is None
        assert "execution_log" in result
        mock_conn.close.assert_called_once()


def test_04_node_scan_stale_silence():
    """Verify silence scan calls LeadingIndicatorEngine and captures alerts."""
    state: TemporalSweepState = {
        "sweep_date": "2027-01-29",
        "stale_cadence_days": 14,
        "execution_log": [],
    }

    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_conn.cursor.return_value = mock_cursor
    mock_cursor.fetchall.return_value = [{"id": 9, "name": "vConnect Portal", "created_at": datetime.datetime(2027, 1, 1)}]

    mock_alert = {
        "alert_type": "STALE_DATA",
        "project_id": 9,
        "title": "Stale Project Data: No Recent MoM Upload",
        "what": "No MoM processed for 16 calendar days.",
    }

    with patch("agents.temporal_sweep_graph.get_db_connection", return_value=mock_conn), \
         patch("services.leading_indicator_engine.LeadingIndicatorEngine.evaluate_stale_projects", return_value=[mock_alert]):
        result = node_scan_stale_silence(state)
        assert result["projects_scanned"] == 1
        assert result["stale_alerts_generated"] == 1
        assert len(result["stale_projects"]) == 1
        assert result["stale_projects"][0]["project_id"] == 9
        mock_conn.commit.assert_called_once()


def test_05_node_scan_due_deliverables():
    """Verify due deliverables scan finds active scope items matching deadline."""
    state: TemporalSweepState = {
        "sweep_date": "2027-01-29",
        "execution_log": [],
    }

    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_conn.cursor.return_value = mock_cursor
    mock_cursor.fetchall.return_value = [
        {"id": 101, "project_id": 9, "name": "Draft Project Plan", "deadline": "2027-01-29", "completion_status": "ACTIVE"},
        {"id": 102, "project_id": 9, "name": "Requirement List", "deadline": "2027-01-29", "completion_status": "ACTIVE"},
    ]

    with patch("agents.temporal_sweep_graph.get_db_connection", return_value=mock_conn):
        result = node_scan_due_deliverables(state)
        assert len(result["due_items"]) == 2
        assert result["due_items"][0]["name"] == "Draft Project Plan"


def test_06_node_dispatch_followups():
    """Verify dispatch follow-ups invokes process_followup_for_item and records metrics."""
    state: TemporalSweepState = {
        "sweep_date": "2027-01-29",
        "due_items": [
            {"id": 101, "project_id": 9, "name": "Draft Project Plan", "deadline": "2027-01-29"},
            {"id": 102, "project_id": 9, "name": "Requirement List", "deadline": "2027-01-29"},
        ],
        "execution_log": [],
    }

    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_conn.cursor.return_value = mock_cursor

    with patch("agents.temporal_sweep_graph.get_db_connection", return_value=mock_conn), \
         patch("services.followup_scheduler.process_followup_for_item", side_effect=[1, 1]):
        result = node_dispatch_followups(state)
        assert result["items_processed"] == 2
        assert result["followup_emails_sent"] == 2


def test_07_full_unified_sweep_e2e():
    """Verify run_temporal_sweep executes the full graph and returns a structured telemetry report."""
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_conn.cursor.return_value = mock_cursor
    mock_cursor.fetchall.side_effect = [
        [{"id": 9, "name": "vConnect Portal", "created_at": datetime.datetime(2027, 1, 1)}],  # active projects
        [{"id": 101, "project_id": 9, "name": "Draft Project Plan", "deadline": "2027-01-29", "completion_status": "ACTIVE"}],  # due items
    ]

    mock_alert = {
        "alert_type": "STALE_DATA",
        "project_id": 9,
        "title": "Stale Project Data: No Recent MoM Upload",
    }

    with patch("agents.temporal_sweep_graph.get_db_connection", return_value=mock_conn), \
         patch("services.leading_indicator_engine.LeadingIndicatorEngine.evaluate_stale_projects", return_value=[mock_alert]), \
         patch("services.followup_scheduler.process_followup_for_item", return_value=1):

        report = run_temporal_sweep(
            sweep_date="2027-01-29",
            sweep_type="ALL",
            stale_cadence_days=14,
        )

        assert report["success"] is True
        assert report["sweep_date"] == "2027-01-29"
        assert report["sweep_type"] == "ALL"
        assert report["projects_scanned"] == 1
        assert report["stale_projects_alerted"] == 1
        assert report["due_items_found"] == 1
        assert report["items_processed"] == 1
        assert report["emails_sent"] == 1
        assert len(report["execution_log"]) > 0


def test_08_followup_scheduler_backward_compatibility():
    """Verify run_followup_checks uses the graph and preserves legacy response contract."""
    mock_report = {
        "success": True,
        "sweep_id": "test1234",
        "sweep_date": "2027-01-29",
        "target_date": "2027-01-29",
        "due_items_found": 3,
        "items_processed": 3,
        "emails_sent": 3,
        "duration_seconds": 0.45,
    }

    with patch("agents.temporal_sweep_graph.run_temporal_sweep", return_value=mock_report):
        res = run_followup_checks("2027-01-29")
        assert res["success"] is True
        assert res["target_date"] == "2027-01-29"
        assert res["due_items_found"] == 3
        assert res["items_processed"] == 3
        assert res["emails_sent"] == 3


def test_09_resilient_error_handling_synthesizes_error():
    """Verify DB failure during init short-circuits to report synthesis with error flagged."""
    state: TemporalSweepState = {
        "sweep_date": "2027-01-29",
        "sweep_type": "ALL",
    }

    with patch("agents.temporal_sweep_graph.get_db_connection", return_value=None):
        init_res = node_init_sweep(state)
        assert init_res["pipeline_error"] is not None

        route = route_after_init(init_res)
        assert route == "synthesize"

        report_res = node_synthesize_report(init_res)
        assert report_res["summary_report"]["success"] is False
        assert report_res["summary_report"]["error"] == "Database connection failed during sweep initialization."
