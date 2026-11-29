"""
Unit and Integration Tests for ReflexionReconcilerGraph (Actor-Critic Self-Correction Loop) in Agent 12.

Verifies:
1. StateGraph compilation, node registry, and topology.
2. Actor Node initial proposal and revision generation.
3. Critic Node evaluation and structured feedback.
4. Conditional edge loopback (revise vs. finalize).
5. Finalizer deterministic calibration (score clamping, level mapping, escalation flags).
6. End-to-end graph execution via run_reflexion_reconciler.
7. ReconciliationAgent.evaluate_risk integration and resilient fallback.
"""

import pytest
from unittest.mock import patch, MagicMock
from agents.reflexion_reconciler_graph import (
    build_reflexion_reconciler_graph,
    get_reflexion_reconciler_graph,
    node_actor_propose,
    node_critic_evaluate,
    should_continue_reflexion,
    node_finalize_result,
    run_reflexion_reconciler,
    ReflexionReconcilerState,
)
from agents.llm_schemas import ReconciliationRiskSchema, CriticFeedbackSchema
from agents.reconciliation_agent import ReconciliationAgent


def test_01_graph_compilation_and_topology():
    """Verify that build_reflexion_reconciler_graph compiles with actor, critic, and finalize nodes."""
    graph = get_reflexion_reconciler_graph()
    assert graph is not None

    expected_nodes = {"actor_propose", "critic_evaluate", "finalize_result"}
    graph_nodes = set(graph.nodes.keys())
    for node in expected_nodes:
        assert node in graph_nodes, f"Missing required node in ReflexionReconcilerGraph: {node}"


def test_02_actor_initial_proposal():
    """Verify Actor node proposes initial draft risk evaluation."""
    mock_risk = ReconciliationRiskSchema(
        risk_score=70,
        risk_level="HIGH",
        risk_category="DEPENDENCY",
        is_out_of_scope=False,
        description="Dev and UAT infrastructure provisioning delay by client.",
        reasoning="Azure Cloud Dev environment not provisioned by client IT.",
        confidence=0.95,
        recommended_action="Escalate to GL IT Lead.",
        requires_escalation=True,
    )

    state: ReflexionReconcilerState = {
        "project_id": 9,
        "item": {"name": "Dev Environment"},
        "item_type": "ACTIVITY",
        "item_desc": "Dev & UAT Infrastructure Access Pending",
        "item_evidence": "GL IT has not yet provisioned Azure Dev environment",
        "baseline_evidence": "Client to provide Azure Dev environment by Jan 27",
        "plan_context": "Sprint 1 Infrastructure Setup",
        "procedural_rules": "Rule 1: Client blockers are high priority.",
        "actor_draft": None,
        "critic_verdict": None,
        "critique_history": [],
        "revision_count": 0,
        "max_revisions": 1,
    }

    with patch("services.llm_service.LLMService.generate_structured", return_value=mock_risk):
        result = node_actor_propose(state)
        assert "actor_draft" in result
        assert result["actor_draft"]["risk_score"] == 70
        assert result["actor_draft"]["risk_level"] == "HIGH"
        assert result["revision_count"] == 0


def test_03_critic_evaluate_and_consensus():
    """Verify Critic node confirms accurate assessment and routes to finalize."""
    mock_critic_verdict = CriticFeedbackSchema(
        decision="AGREED",
        critique_points=["Assessment correctly identifies client dependency as root cause."],
        suggested_risk_score=70,
        suggested_risk_category="DEPENDENCY",
        suggested_out_of_scope=False,
        confidence_in_critique=0.95,
    )

    state: ReflexionReconcilerState = {
        "actor_draft": {
            "risk_score": 70,
            "risk_level": "HIGH",
            "risk_category": "DEPENDENCY",
            "is_out_of_scope": False,
        },
        "critique_history": [],
        "revision_count": 0,
        "max_revisions": 1,
    }

    with patch("services.llm_service.LLMService.generate_structured", return_value=mock_critic_verdict):
        result = node_critic_evaluate(state)
        assert result["critic_verdict"]["decision"] == "AGREED"
        assert len(result["critique_history"]) == 1

        state["critic_verdict"] = result["critic_verdict"]
        route = should_continue_reflexion(state)
        assert route == "finalize"


def test_04_actor_critic_reflexion_loop():
    """Verify Critic challenges inaccurate scope attribution, triggering Actor revision."""
    critic_challenge = CriticFeedbackSchema(
        decision="NEEDS_REVISION",
        critique_points=[
            "Actor penalized vendor for delay, but baseline RACI confirms client is responsible for Azure provisioning."
        ],
        suggested_risk_score=65,
        suggested_risk_category="DEPENDENCY",
        suggested_out_of_scope=False,
        confidence_in_critique=0.92,
    )

    state: ReflexionReconcilerState = {
        "actor_draft": {
            "risk_score": 40,
            "risk_level": "MEDIUM",
            "risk_category": "DELAY",
            "is_out_of_scope": False,
        },
        "critic_verdict": None,
        "critique_history": [],
        "revision_count": 0,
        "max_revisions": 1,
    }

    # Step A: Critic evaluates initial draft and challenges it
    with patch("services.llm_service.LLMService.generate_structured", return_value=critic_challenge):
        crit_res = node_critic_evaluate(state)
        assert crit_res["critic_verdict"]["decision"] == "NEEDS_REVISION"
        state["critic_verdict"] = crit_res["critic_verdict"]
        state["critique_history"] = crit_res["critique_history"]

    # Step B: Edge detects revision needed and within quota
    route = should_continue_reflexion(state)
    assert route == "revise"

    # Step C: Actor executes revision turn incorporating feedback
    revised_risk = ReconciliationRiskSchema(
        risk_score=65,
        risk_level="HIGH",
        risk_category="DEPENDENCY",
        is_out_of_scope=False,
        description="Client infrastructure blocker impacting project schedule.",
        reasoning="Revised after audit: GL IT has not provided Azure dev environment, blocking vendor progress.",
        confidence=0.95,
        recommended_action="Escalate immediately to GL Project Sponsor.",
        requires_escalation=True,
    )

    with patch("services.llm_service.LLMService.generate_structured", return_value=revised_risk):
        revised_res = node_actor_propose(state)
        assert revised_res["actor_draft"]["risk_score"] == 65
        assert revised_res["revision_count"] == 1
        state["actor_draft"] = revised_res["actor_draft"]
        state["revision_count"] = revised_res["revision_count"]

    # Step D: Critic agrees on revision
    critic_agree = CriticFeedbackSchema(
        decision="AGREED",
        critique_points=["Revision correctly re-attributed blocker to client."],
        suggested_risk_score=65,
        suggested_risk_category="DEPENDENCY",
        suggested_out_of_scope=False,
        confidence_in_critique=0.98,
    )
    with patch("services.llm_service.LLMService.generate_structured", return_value=critic_agree):
        crit_res2 = node_critic_evaluate(state)
        state["critic_verdict"] = crit_res2["critic_verdict"]

    route2 = should_continue_reflexion(state)
    assert route2 == "finalize"


def test_05_finalize_result_invariants():
    """Verify node_finalize_result enforces score clamping, level mapping, and escalation."""
    state: ReflexionReconcilerState = {
        "actor_draft": {
            "risk_score": 150,  # Out of range, should clamp to 100
            "risk_level": "LOW",  # Inconsistent, should correct to CRITICAL
            "is_out_of_scope": False,
            "requires_escalation": False,
        },
        "critic_verdict": {
            "decision": "AGREED",
            "critique_points": ["Valid"],
        },
        "critique_history": ["Turn 1: Reviewed"],
        "revision_count": 1,
    }

    res = node_finalize_result(state)
    final = res["final_result"]

    assert final["risk_score"] == 100
    assert final["risk_level"] == "CRITICAL"
    assert final["requires_escalation"] is True
    assert final["reflexion_revisions"] == 1
    assert final["critic_agreed"] is True
    assert len(final["critique_history"]) == 1


def test_06_run_reflexion_reconciler_e2e():
    """Verify run_reflexion_reconciler executes full graph and returns finalized dictionary."""
    mock_risk = ReconciliationRiskSchema(
        risk_score=35,
        risk_level="MEDIUM",
        risk_category="DELAY",
        is_out_of_scope=False,
        description="Awaiting client requirement list review sign-off.",
        reasoning="Requirement list submitted; awaiting client review.",
        confidence=0.88,
        recommended_action="Follow up with GL Project Manager.",
        requires_escalation=False,
    )
    mock_critic = CriticFeedbackSchema(
        decision="AGREED",
        critique_points=[],
        suggested_risk_score=35,
        suggested_risk_category="DELAY",
        suggested_out_of_scope=False,
        confidence_in_critique=0.9,
    )

    with patch("services.llm_service.LLMService.generate_structured", side_effect=[mock_risk, mock_critic]):
        result = run_reflexion_reconciler(
            project_id=9,
            item={"title": "Assessment - Requirement list"},
            item_type="ACTIVITY",
            procedural_rules="Assess progress against plan.",
            item_desc="Assessment - Requirement list",
            item_evidence="Submitted to GL for review.",
            baseline_evidence="Feedback within 3 working days.",
            plan_context="Assessment phase deliverables.",
            max_revisions=1,
        )

        assert isinstance(result, dict)
        assert result.get("risk_score") == 35
        assert result.get("risk_level") == "MEDIUM"
        assert result.get("critic_agreed") is True
        assert result.get("reflexion_revisions") == 0


def test_07_reconciliation_agent_evaluate_risk_integration():
    """Verify ReconciliationAgent.evaluate_risk invokes the graph and safely formats output."""
    mock_risk = ReconciliationRiskSchema(
        risk_score=25,
        risk_level="MEDIUM",
        risk_category="DELAY",
        is_out_of_scope=False,
        description="Architecture design underway at 60% completion.",
        reasoning="Architecture design is 60% complete.",
        confidence=0.9,
        recommended_action="Complete remaining 40% in next sprint.",
        requires_escalation=False,
    )
    mock_critic = CriticFeedbackSchema(
        decision="AGREED",
        critique_points=[],
        confidence_in_critique=0.9,
    )

    with patch("tools.mcp_tools.MCPTools.get_project_context", return_value={"procedural_rules": "Track design completion."}), \
         patch("tools.mcp_tools.MCPTools.search_baseline", return_value=[]), \
         patch("services.project_plan_service.ProjectPlanService.get_latest_plan", return_value={"plan": {}}), \
         patch("core.database.get_db_connection", return_value=None), \
         patch("services.llm_service.LLMService.generate_structured", side_effect=[mock_risk, mock_critic]):
        output = ReconciliationAgent.evaluate_risk(
            project_id=9,
            item={"deliverable": "TO-BE Technical Architecture", "name": "TO-BE Technical Architecture", "evidence_text": "60% complete"},
            item_type="DELIVERABLE",
        )

        assert isinstance(output, dict)
        assert output["risk_score"] == 25
        assert output["risk_level"] == "MEDIUM"
        assert output.get("critic_agreed") is True
