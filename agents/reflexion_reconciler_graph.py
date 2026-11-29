"""
Reflexion Reconciler Graph (Actor-Critic Self-Correction Graph)
==============================================================
Orchestrates contract risk evaluation through a formal LangGraph Actor-Critic
reflexion loop.

Graph Topology:
  START
    │
    ▼
  actor_propose ◄────────────────┐
    │                            │
    ▼                            │ (Critic disputes & revision < max)
  critic_evaluate                │
    │                            │
    ▼ (conditional edge)         │
  [should_continue_reflexion] ───┘
    │ (Critic agreed OR max revisions reached)
    ▼
  finalize_result
    │
    ▼
   END
"""

import json
import operator
from typing import TypedDict, Optional, List, Dict, Any, Literal, Annotated
from langgraph.graph import StateGraph, END

from services.llm_service import LLMService
from agents.llm_schemas import ReconciliationRiskSchema, CriticFeedbackSchema
from core.prompts import (
    get_reconciliation_draft_prompt,
    get_critic_review_prompt,
    get_actor_revision_prompt,
)


class ReflexionReconcilerState(TypedDict, total=False):
    project_id: int
    item: Dict[str, Any]
    item_type: str
    item_desc: str
    item_evidence: str
    baseline_evidence: str
    plan_context: str
    procedural_rules: str

    actor_draft: Optional[Dict[str, Any]]
    critic_verdict: Optional[Dict[str, Any]]
    critique_history: Annotated[List[str], operator.add]
    revision_count: int
    max_revisions: int

    final_result: Optional[Dict[str, Any]]
    pipeline_error: Optional[str]


def node_actor_propose(state: ReflexionReconcilerState) -> Dict[str, Any]:
    """
    Actor Node: Proposes initial risk assessment or revises it based on Critic feedback.
    """
    revision_count = state.get("revision_count", 0)
    procedural_rules = state.get("procedural_rules", "")
    item_type = state.get("item_type", "ACTIVITY")
    item_desc = state.get("item_desc", "")
    item_evidence = state.get("item_evidence", "N/A")
    baseline_evidence = state.get("baseline_evidence", "No direct baseline evidence found.")
    plan_context = state.get("plan_context", "")

    if revision_count == 0 or not state.get("critic_verdict"):
        # Step 1: Initial Proposal
        prompt = get_reconciliation_draft_prompt(
            procedural_rules=procedural_rules,
            item_type=item_type,
            item_desc=item_desc,
            item_evidence=item_evidence,
            baseline_evidence=baseline_evidence,
            plan_context=plan_context,
        )
    else:
        # Step 1b: Reflection & Revision in response to Critic
        critic_verdict = state.get("critic_verdict", {})
        critique_summary = "\n".join([
            f"- Decision: {critic_verdict.get('decision', 'NEEDS_REVISION')}",
            f"- Points: {', '.join(critic_verdict.get('critique_points', []))}",
            f"- Suggested Score: {critic_verdict.get('suggested_risk_score')}",
            f"- Suggested Category: {critic_verdict.get('suggested_risk_category')}",
            f"- Suggested Out of Scope: {critic_verdict.get('suggested_out_of_scope')}",
        ])
        prev_draft_json = json.dumps(state.get("actor_draft", {}), indent=2)
        prompt = get_actor_revision_prompt(
            procedural_rules=procedural_rules,
            actor_draft=prev_draft_json,
            critique_feedback=critique_summary,
            item_type=item_type,
            item_desc=item_desc,
            item_evidence=item_evidence,
            baseline_evidence=baseline_evidence,
            plan_context=plan_context,
        )

    try:
        draft_res = LLMService.generate_structured(prompt, ReconciliationRiskSchema)
        draft = draft_res.model_dump() if isinstance(draft_res, ReconciliationRiskSchema) else draft_res
    except Exception as e:
        print(f"[ReflexionReconcilerGraph] Actor structured output error: {e}. Falling back to generate_json.")
        draft = LLMService.generate_json(prompt)

    if not isinstance(draft, dict):
        draft = {}

    new_revision_count = revision_count + 1 if state.get("critic_verdict") else revision_count
    return {"actor_draft": draft, "revision_count": new_revision_count}


def node_critic_evaluate(state: ReflexionReconcilerState) -> Dict[str, Any]:
    """
    Critic Node: Rigorously audits the Actor's proposed risk assessment against the contract baseline.
    """
    actor_draft = state.get("actor_draft", {})
    actor_draft_json = json.dumps(actor_draft, indent=2, default=str)
    procedural_rules = state.get("procedural_rules", "")
    item_type = state.get("item_type", "ACTIVITY")
    item_desc = state.get("item_desc", "")
    item_evidence = state.get("item_evidence", "N/A")
    baseline_evidence = state.get("baseline_evidence", "No direct baseline evidence found.")
    plan_context = state.get("plan_context", "")

    critic_prompt = get_critic_review_prompt(
        procedural_rules=procedural_rules,
        actor_draft=actor_draft_json,
        item_type=item_type,
        item_desc=item_desc,
        item_evidence=item_evidence,
        baseline_evidence=baseline_evidence,
        plan_context=plan_context,
    )

    try:
        verdict_res = LLMService.generate_structured(critic_prompt, CriticFeedbackSchema)
        verdict = verdict_res.model_dump() if isinstance(verdict_res, CriticFeedbackSchema) else verdict_res
    except Exception as e:
        print(f"[ReflexionReconcilerGraph] Critic structured output error: {e}. Falling back to rule-based verification.")
        # Deterministic fallback review
        risk_score = actor_draft.get("risk_score", 0)
        risk_level = actor_draft.get("risk_level", "LOW")
        points = []
        is_consistent = (
            (score <= 20 and risk_level == "LOW") or
            (21 <= score <= 40 and risk_level == "MEDIUM") or
            (41 <= score <= 70 and risk_level == "HIGH") or
            (score >= 71 and risk_level == "CRITICAL")
        ) if isinstance(risk_score, int) and (score := risk_score) is not None else False

        if not is_consistent:
            points.append(f"Risk score {risk_score} does not match risk level {risk_level}.")
        
        verdict = {
            "decision": "NEEDS_REVISION" if points else "AGREED",
            "critique_points": points,
            "suggested_risk_score": None,
            "suggested_risk_category": None,
            "suggested_out_of_scope": None,
            "confidence_in_critique": 0.85,
        }

    if not isinstance(verdict, dict):
        verdict = {"decision": "AGREED", "critique_points": []}

    new_critique_entries = []
    points = verdict.get("critique_points", [])
    if points:
        new_critique_entries.append(f"Turn {state.get('revision_count', 0) + 1}: {'; '.join(points)}")

    return {
        "critic_verdict": verdict,
        "critique_history": new_critique_entries,
    }


def should_continue_reflexion(state: ReflexionReconcilerState) -> str:
    """
    Conditional Edge: Checks if consensus was reached or maximum revisions exceeded.
    """
    critic_verdict = state.get("critic_verdict", {})
    decision = critic_verdict.get("decision", "AGREED")
    revisions = state.get("revision_count", 0)
    max_revisions = state.get("max_revisions", 1)

    if decision == "AGREED" or revisions >= max_revisions:
        return "finalize"
    
    return "revise"


def node_finalize_result(state: ReflexionReconcilerState) -> Dict[str, Any]:
    """
    Finalize Node: Validates schema, enforces deterministic boundaries, and packages evidence audit trail.
    """
    draft = dict(state.get("actor_draft", {}))
    critic = state.get("critic_verdict", {})
    critique_history = state.get("critique_history", [])

    # 1. Enforce numeric risk score in [0, 100]
    try:
        raw_score = draft.get("risk_score")
        if raw_score is None and critic.get("suggested_risk_score") is not None:
            raw_score = critic["suggested_risk_score"]
        risk_score = max(0, min(100, int(raw_score or 0)))
    except Exception:
        risk_score = 0
    draft["risk_score"] = risk_score

    # 2. Enforce strict risk_level mapping
    if risk_score <= 20:
        draft["risk_level"] = "LOW"
    elif risk_score <= 40:
        draft["risk_level"] = "MEDIUM"
    elif risk_score <= 70:
        draft["risk_level"] = "HIGH"
    else:
        draft["risk_level"] = "CRITICAL"

    # 3. Escalation flag
    draft["requires_escalation"] = bool(
        draft.get("requires_escalation") or draft["risk_level"] in ("HIGH", "CRITICAL")
    )

    # 4. Out of scope flag
    if draft.get("is_out_of_scope") is None and critic.get("suggested_out_of_scope") is not None:
        draft["is_out_of_scope"] = critic["suggested_out_of_scope"]
    draft["is_out_of_scope"] = bool(draft.get("is_out_of_scope", False))

    # 5. Reflexion metadata
    draft["reflexion_revisions"] = state.get("revision_count", 0)
    draft["critic_agreed"] = critic.get("decision") == "AGREED"
    draft["critic_points"] = critic.get("critique_points", [])
    draft["critique_history"] = critique_history

    return {"final_result": draft}


def build_reflexion_reconciler_graph():
    """Compiles the ReflexionReconcilerGraph."""
    graph = StateGraph(ReflexionReconcilerState)

    graph.add_node("actor_propose", node_actor_propose)
    graph.add_node("critic_evaluate", node_critic_evaluate)
    graph.add_node("finalize_result", node_finalize_result)

    graph.set_entry_point("actor_propose")
    graph.add_edge("actor_propose", "critic_evaluate")

    graph.add_conditional_edges(
        "critic_evaluate",
        should_continue_reflexion,
        {
            "revise": "actor_propose",
            "finalize": "finalize_result",
        }
    )
    graph.add_edge("finalize_result", END)

    return graph.compile()


# Singleton compiled graph instance
_REFLEXION_RECONCILER_GRAPH = None

def get_reflexion_reconciler_graph():
    global _REFLEXION_RECONCILER_GRAPH
    if _REFLEXION_RECONCILER_GRAPH is None:
        _REFLEXION_RECONCILER_GRAPH = build_reflexion_reconciler_graph()
    return _REFLEXION_RECONCILER_GRAPH


def run_reflexion_reconciler(
    project_id: int,
    item: Dict[str, Any],
    item_type: str = "ACTIVITY",
    procedural_rules: str = "",
    item_desc: str = "",
    item_evidence: str = "N/A",
    baseline_evidence: str = "",
    plan_context: str = "",
    max_revisions: int = 1,
) -> Dict[str, Any]:
    """
    Executes the compiled ReflexionReconcilerGraph for an item against project baseline.
    """
    graph = get_reflexion_reconciler_graph()
    initial_state: ReflexionReconcilerState = {
        "project_id": project_id,
        "item": item,
        "item_type": item_type,
        "item_desc": item_desc,
        "item_evidence": item_evidence,
        "baseline_evidence": baseline_evidence,
        "plan_context": plan_context,
        "procedural_rules": procedural_rules,
        "actor_draft": None,
        "critic_verdict": None,
        "critique_history": [],
        "revision_count": 0,
        "max_revisions": max_revisions,
        "final_result": None,
        "pipeline_error": None,
    }

    final_state = graph.invoke(initial_state)
    return final_state.get("final_result") or {}
