"""
Unit and Integration Tests for HitlDecisionGraph (Human-in-the-Loop Approval Checkpoints) in Agent 12.

Verifies:
1. StateGraph compilation, node registry, and topology.
2. Conditional routing edges (route_after_gate, route_after_checkpoint).
3. Automated dispatch path for low/medium risk items not requiring sign-off.
4. Interactive interrupt & staging for high-risk scope additions (out of scope or score >= 70).
5. Human APPROVED decision flow: dispatches alert email with sign-off attribution and logs audit.
6. Human REJECTED decision flow: suppresses alert email and logs audit rejection.
7. AlertingAgent integration: ensures high-risk scope additions are held at checkpoint.
8. submit_hitl_decision helper function: resumes graph from stored database state.
"""

import pytest
from unittest.mock import patch, MagicMock
from agents.hitl_decision_graph import (
    build_hitl_decision_graph,
    get_hitl_decision_graph,
    node_evaluate_gate,
    node_handle_checkpoint,
    route_after_gate,
    route_after_checkpoint,
    run_hitl_decision_flow,
    submit_hitl_decision,
    get_hitl_checkpoints,
    HitlDecisionState,
)
from agents.alerting_agent import AlertingAgent


def test_01_graph_compilation_and_topology():
    """Verify that build_hitl_decision_graph compiles with all required nodes."""
    graph = get_hitl_decision_graph()
    assert graph is not None

    expected_nodes = {
        "evaluate_gate",
        "handle_checkpoint",
        "dispatch_automated",
        "dispatch_approved",
        "suppress_alert",
        "finalize_trace",
    }
    graph_nodes = set(graph.nodes.keys())
    for node in expected_nodes:
        assert node in graph_nodes, f"Missing required node in HitlDecisionGraph: {node}"


def test_02_route_branching_logic():
    """Verify conditional edge routing decisions for gate evaluation and human decisions."""
    # route_after_gate
    assert route_after_gate({"requires_hitl": False}) == "dispatch_automated"
    assert route_after_gate({"requires_hitl": True}) == "handle_checkpoint"

    # route_after_checkpoint
    assert route_after_checkpoint({"decision": "APPROVED"}) == "dispatch_approved"
    assert route_after_checkpoint({"decision": "REJECTED"}) == "suppress_alert"
    assert route_after_checkpoint({"decision": None}) == "finalize_trace"


def test_03_automated_dispatch_for_low_risk_items():
    """Verify low/medium risk items not out-of-scope bypass HITL gate and dispatch automatically."""
    mock_conn = MagicMock()
    with patch("agents.hitl_decision_graph.get_db_connection", return_value=mock_conn), \
         patch("agents.hitl_decision_graph._build_and_send_alert_email", return_value=1):

        result = run_hitl_decision_flow(
            project_id=9,
            item_name="Minor CSS Adjustment",
            reasoning="Minor styling tweak",
            stakeholders=[{"email": "lead@example.com", "role": "LEAD"}],
            risk_score=25,
            risk_level="LOW",
            is_out_of_scope=False,
            requires_hitl=False,
        )

        assert result["status"] == "AUTOMATED_DISPATCH"
        assert result["emails_sent"] == 1
        assert result["requires_hitl"] is False


def test_04_high_risk_scope_addition_interrupts_and_stages_checkpoint():
    """Verify high-risk scope additions trigger HITL gate, stage checkpoint, and halt email dispatch."""
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value = mock_cur
    mock_cur.fetchone.return_value = None  # new checkpoint

    with patch("agents.hitl_decision_graph.get_db_connection", return_value=mock_conn):
        result = run_hitl_decision_flow(
            project_id=9,
            item_name="Unapproved Mobile Application Module",
            reasoning="Client requested native iOS/Android build not in contract scope.",
            stakeholders=[{"email": "sponsor@client.com", "role": "SPONSOR"}],
            risk_score=85,
            risk_level="CRITICAL",
            is_out_of_scope=True,
            decision=None,  # No decision yet
        )

        assert result["status"] == "PENDING_REVIEW"
        assert result["emails_sent"] == 0
        assert result["requires_hitl"] is True
        assert result["checkpoint_id"] is not None
        mock_conn.commit.assert_called()


def test_05_resume_approved_decision_dispatches_email_and_audits():
    """Verify resuming with APPROVED decision sends notification with sign-off badge and logs audit."""
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value = mock_cur
    mock_cur.fetchone.return_value = {
        "checkpoint_id": "cp_test_01",
        "status": "PENDING_REVIEW",
        "decision": None,
    }

    with patch("agents.hitl_decision_graph.get_db_connection", return_value=mock_conn), \
         patch("agents.hitl_decision_graph._build_and_send_alert_email", return_value=2), \
         patch("repositories.document_repository.DocumentRepository.log_audit") as mock_audit:

        result = run_hitl_decision_flow(
            project_id=9,
            item_name="Unapproved Mobile Application Module",
            reasoning="Client requested native iOS/Android build not in contract scope.",
            stakeholders=[{"email": "sponsor@client.com", "role": "SPONSOR"}],
            risk_score=85,
            risk_level="CRITICAL",
            is_out_of_scope=True,
            decision="APPROVED",
            decided_by="Jane Doe (Engagement Manager)",
            comments="Approved after executive steering committee alignment.",
            checkpoint_id="cp_test_01",
        )

        assert result["status"] == "APPROVED_DISPATCH"
        assert result["emails_sent"] == 2
        assert result["decision"] == "APPROVED"
        mock_audit.assert_called_once()


def test_06_resume_rejected_decision_suppresses_email_and_audits():
    """Verify resuming with REJECTED decision suppresses email dispatch and logs suppression audit."""
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value = mock_cur
    mock_cur.fetchone.return_value = {
        "checkpoint_id": "cp_test_02",
        "status": "PENDING_REVIEW",
        "decision": None,
    }

    with patch("agents.hitl_decision_graph.get_db_connection", return_value=mock_conn), \
         patch("agents.hitl_decision_graph._build_and_send_alert_email") as mock_email, \
         patch("repositories.document_repository.DocumentRepository.log_audit") as mock_audit:

        result = run_hitl_decision_flow(
            project_id=9,
            item_name="Unapproved Mobile Application Module",
            reasoning="Client requested native iOS/Android build not in contract scope.",
            stakeholders=[{"email": "sponsor@client.com", "role": "SPONSOR"}],
            risk_score=85,
            risk_level="CRITICAL",
            is_out_of_scope=True,
            decision="REJECTED",
            decided_by="John Smith (Project Lead)",
            comments="Rejected as out-of-scope; to be handled as formal Change Order #3.",
            checkpoint_id="cp_test_02",
        )

        assert result["status"] == "REJECTED_SUPPRESSED"
        assert result["emails_sent"] == 0
        assert result["decision"] == "REJECTED"
        mock_email.assert_not_called()
        mock_audit.assert_called_once()


def test_07_alerting_agent_integration_suspends_email_on_high_risk():
    """Verify AlertingAgent.dispatch_alert delegates to HITL gate and halts email for unreviewed scope creep."""
    AlertingAgent._COOLDOWN_CACHE.clear()

    mock_hitl_pending = {
        "status": "PENDING_REVIEW",
        "checkpoint_id": "cp_scope_001",
        "emails_sent": 0,
        "requires_hitl": True,
    }

    with patch("agents.hitl_decision_graph.run_hitl_decision_flow", return_value=mock_hitl_pending):
        dispatched = AlertingAgent.dispatch_alert(
            project_id=9,
            item_name="Custom Payment Gateway Integration",
            reasoning="Payment gateway is outside baseline deliverables.",
            stakeholders=[{"email": "client@example.com"}],
            is_out_of_scope=True,
            risk_score=80,
            requires_hitl=True,
        )

        # Must return False because email was held at checkpoint
        assert dispatched is False


def test_08_submit_hitl_decision_helper():
    """Verify submit_hitl_decision loads stored checkpoint from DB and resumes execution."""
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value = mock_cur
    mock_cur.fetchone.return_value = {
        "project_id": 9,
        "checkpoint_id": "cp_abc_123",
        "item_name": "Cloud Storage Migration",
        "reasoning": "Storage migration scope addition.",
        "risk_score": 75,
        "risk_level": "HIGH",
        "is_out_of_scope": 1,
        "stakeholders_json": '[{"email": "pm@example.com", "role": "PM"}]',
        "status": "PENDING_REVIEW",
    }

    mock_resume_result = {
        "status": "APPROVED_DISPATCH",
        "checkpoint_id": "cp_abc_123",
        "emails_sent": 1,
        "decision": "APPROVED",
        "requires_hitl": True,
    }

    with patch("agents.hitl_decision_graph.get_db_connection", return_value=mock_conn), \
         patch("agents.hitl_decision_graph.run_hitl_decision_flow", return_value=mock_resume_result):

        outcome = submit_hitl_decision(
            checkpoint_id="cp_abc_123",
            decision="APPROVED",
            decided_by="Engagement Director",
            comments="Approved for dispatch",
        )

        assert outcome["success"] is True
        assert outcome["decision"] == "APPROVED"
        assert outcome["status"] == "APPROVED_DISPATCH"
        assert outcome["emails_sent"] == 1
