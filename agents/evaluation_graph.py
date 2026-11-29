"""
LangGraph Orchestration — evaluation_graph.py

Defines EvaluationState (the typed pipeline state) and the compiled
evaluation graph singleton used by RiskEvaluationAgent.evaluate_document().

Fully decomposed 13-node architecture:
  Node 0:  validate_order          (Freshness check: TransitionValidator.validate_document_order)
  Node 1:  load_baseline           (Deterministic DB reads: baseline, config, dependency graph)
  Node 2:  extract_activities      (LLM Call #1: fact extraction via ActivityExtractorAgent)
  Node 3:  classify_pmo_activities (Deterministic PMO classification & single-pass activity persistence)
  Node 4:  detect_closure          (Deterministic router: checks 3-signal closure rule)
  Node 5:  handle_closure          (Deterministic conditional branch: closure cascade & audit)
  Node 6:  context_and_match       (Deterministic: canonical matching & active tracker dedup)
  Node 7:  batch_risk_evaluation   (LLM Call #2: ambiguous items via BatchActivityRiskAgent)
  Node 8:  deliverable_progress    (LLM Call #3: DeliverableTimelineEvaluationAgent)
  Node 9:  risk_scoring_and_dag    (Deterministic math: RiskScoringEngine + milestone DAG)
  Node 10: executive_aggregation   (LLM Call #4: RiskAggregationOutput executive summary)
  Node 11: persist_tracker_items   (Deterministic DB transaction: commits tracker items & syncs)
  Node 12: lifecycle_assessment    (Post-evaluation lifecycle: trends, status histories, notifications)

Routing Topology:
  START -> validate_order
    |-- [is_stale_document == True]  -> END
    +-- [is_stale_document == False] -> load_baseline -> extract_activities
                                     -> classify_pmo_activities -> detect_closure
      |-- [is_project_closed == True]  -> handle_closure -> END
      |-- [is_project_closed == False] -> context_and_match -> batch_risk_evaluation
                                       -> deliverable_progress -> risk_scoring_and_dag
                                       -> executive_aggregation -> persist_tracker_items
                                       -> lifecycle_assessment -> END
      +-- [pipeline_error]             -> END
"""

import json
import re
import random
import traceback
from datetime import datetime, date as date_type
from typing import TypedDict, Optional, Any, List, Dict, Callable

from langgraph.graph import StateGraph, END
from services.telemetry_service import telemetry
from services.langchain_service import LangChainService
from core.structured_logger import agent_logger


# ── Pipeline State ─────────────────────────────────────────────────────────────
# Single source of truth for everything the pipeline passes between nodes.

class EvaluationState(TypedDict, total=False):
    # ── Inputs (set before graph starts) ──────────────────────────────────────
    project_id: int
    document_id: int
    document_text: str
    db_cursor: Any
    activity_map: dict
    request_map: dict
    emit: Optional[Any]

    # ── Node 1: Baseline & Config (Deterministic DB reads) ───────────────────
    risk_params: Optional[dict]
    risk_thresholds: Optional[dict]
    impact_matrix: Optional[dict]
    alert_rules: Optional[dict]
    scope_items: Optional[list]
    all_baseline_items: Optional[list]
    dependency_graph: Optional[dict]
    dependency_context_block: Optional[str]
    document_date: Optional[Any]
    stakeholders: Optional[list]

    # ── Node 2: Fact Extraction (LLM Call #1) ────────────────────────────────
    extraction_result: Optional[dict]
    raw_activities: Optional[list]
    resolved_items: Optional[list]

    # ── Routing Flags ────────────────────────────────────────────────────────
    is_stale_document: bool
    is_project_closed: bool
    pipeline_error: Optional[str]

    # ── Node 5: Context & Canonical Matching (Deterministic) ─────────────────
    cleaned_activities: Optional[list]
    activities_with_contexts: Optional[list]

    # ── Node 6: Batch Risk Evaluation (LLM Call #2) ──────────────────────────
    milestone_progress_block: Optional[str]
    llm_risk_results: Optional[list]

    # ── Node 7: Deliverable Progress (LLM Call #3) ───────────────────────────
    pending_progress_records: Optional[list]

    # ── Node 8: Risk Scoring & DAG (Deterministic Math & Graph) ──────────────
    tracker_items: Optional[list]
    out_of_scope_activities: Optional[list]
    in_scope_activities: Optional[list]
    milestone_status_map: Optional[dict]

    # ── Node 9: Executive Aggregation (LLM Call #4) ──────────────────────────
    final_assessment: Optional[dict]
    sub_agent_results: Optional[dict]

    # ── Node 10 / Final Output ───────────────────────────────────────────────
    final_result: Optional[dict]


# ── NODE 0: Validate Document Order — Freshness check ────────────────────────
def node_validate_order(state: EvaluationState) -> EvaluationState:
    """
    Node 0: Validate Document Order.
    Checks whether the document is stale or uploaded out-of-order.
    If stale, marks is_stale_document=True and sets a clean final_result so the graph short-circuits to END.
    """
    with telemetry.span("node_validate_order", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        try:
            from agents.execution_pipeline import TransitionValidator
            db_cursor = state.get('db_cursor')
            project_id = state.get('project_id')
            document_id = state.get('document_id')

            if db_cursor and project_id and document_id:
                is_valid = TransitionValidator.validate_document_order(db_cursor, project_id, document_id)
                if not is_valid:
                    print(f"[Graph] Stale document detected (ID {document_id}). Short-circuiting graph.")
                    state['is_stale_document'] = True
                    if state.get('emit'):
                        state['emit']("Stale Document Ignored", 100)
                    state['final_result'] = {
                        "overallRisk": "LOW",
                        "riskScore": 0,
                        "summary": "Document was uploaded out of order and has been ignored to prevent status regressions.",
                        "highestActionPriority": None,
                        "recommendations": [],
                        "subAgentResults": {},
                        "is_stale": True,
                    }
                    return state

            state['is_stale_document'] = False
        except Exception as e:
            state['is_stale_document'] = False
            agent_logger.warning(f"[Graph] Order validation non-blocking warning: {e}")
        return state


# ── NODE 1: Load baseline — DB reads, no LLM ──────────────────────────────────
def node_load_baseline(state: EvaluationState) -> EvaluationState:
    """
    Loads risk config, scope items, full baseline, dependency graph, doc date, stakeholders.
    Pure DB reads. No LLM call.
    """
    with telemetry.span("node_load_baseline", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        try:
            # Enable LangSmith native tracing if configured
            LangChainService.setup_langsmith_tracing()

            from services.risk_config_service import RiskConfigurationService
            from services.project_knowledge_service import ProjectKnowledgeService
            from services.milestone_dependency_service import MilestoneDependencyService

            db = state['db_cursor']
            pid = state['project_id']
            did = state.get('document_id')

            state['risk_params'] = RiskConfigurationService.get_parameters(db)
            state['risk_thresholds'] = RiskConfigurationService.get_thresholds(db)
            state['impact_matrix'] = RiskConfigurationService.get_impact_matrix(db)
            state['alert_rules'] = RiskConfigurationService.get_alert_rules(db)
            state['scope_items'] = ProjectKnowledgeService.get_approved_baseline(db, pid)
            state['all_baseline_items'] = ProjectKnowledgeService.get_full_baseline(db, pid)

            dep_graph = MilestoneDependencyService.build_rich_dependency_graph(db, pid)
            state['dependency_graph'] = dep_graph
            state['dependency_context_block'] = ProjectKnowledgeService.get_dependency_context_block(dep_graph)

            # Fetch document_date if available (prefer explicit meeting date from text, fall back to uploaded_at)
            doc_date = None
            try:
                doc_text = state.get('document_text') or ""
                m = re.search(
                    r'(?i)(?:meeting\s+date|date\s+of\s+meeting|status\s+date|meeting\s+held\s+on)[\s\S]{0,30}?(\d{4}-\d{2}-\d{2}|\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4}|[A-Za-z]+\s+\d{1,2},?\s+\d{4})',
                    doc_text
                )
                if m:
                    try:
                        from dateutil import parser as dt_parser
                        parsed_d = dt_parser.parse(m.group(1).strip(), fuzzy=True).date()
                        if 2000 <= parsed_d.year <= 2100:
                            doc_date = parsed_d
                    except Exception:
                        doc_date = None

                if not doc_date and db and did:
                    db.execute("SELECT uploaded_at FROM documents WHERE id = %s", (did,))
                    doc_row = db.fetchone()
                    if doc_row:
                        doc_date = (
                            doc_row.get('uploaded_at') if isinstance(doc_row, dict)
                            else doc_row[0] if doc_row else None
                        )
            except Exception:
                doc_date = None
            state['document_date'] = doc_date

            # Fetch stakeholders
            stakeholders = []
            try:
                if db and pid:
                    db.execute("SELECT email, role FROM stakeholders WHERE project_id = %s", (pid,))
                    stakeholders = db.fetchall() or []
            except Exception:
                stakeholders = []
            state['stakeholders'] = stakeholders

            if state.get('emit'):
                state['emit']("Loading Project Baseline", 10)

        except Exception as e:
            state['pipeline_error'] = f"node_load_baseline: {e}"
            agent_logger.error(f"[Graph] ERROR in node_load_baseline: {e}", exc_info=True)
            print(f"  [Graph] ERROR in node_load_baseline: {traceback.format_exc()}")
        return state


# ── NODE 2: Extract activities — LLM CALL #1 ──────────────────────────────────
def node_extract_activities(state: EvaluationState) -> EvaluationState:
    """
    Calls ActivityExtractorAgent (uses structured output via LLMService.generate_structured).
    Applies 3-tier completion normalizer.
    """
    with telemetry.span("node_extract_activities", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        try:
            from agents.risk_evaluator_subagents import ActivityExtractorAgent
            from agents.risk_evaluation_agent import _normalize_completion_signals

            if 'pre_extracted_activities' in (state.get('activity_map') or {}):
                extraction_result = state['activity_map']['pre_extracted_activities']
            else:
                db = state['db_cursor']
                pid = state['project_id']
                db.execute(
                    "SELECT id, title, risk_category, status FROM tracker_items "
                    "WHERE project_id = %s AND status = 'OPEN'", (pid,)
                )
                active_items = db.fetchall() or []
                active_tracker_block = "\n".join(
                    [f"- {it.get('title', '') if isinstance(it, dict) else it[1]}" for it in active_items]
                ) or "None"

                extraction_result = ActivityExtractorAgent.extract_activities(
                    document_text=state['document_text'],
                    active_tracker_block=active_tracker_block,
                )

            extraction_result = _normalize_completion_signals(
                extraction_result,
                db_cursor=state['db_cursor'],
                project_id=state['project_id'],
                document_id=state['document_id'],
            )

            state['extraction_result'] = extraction_result
            state['raw_activities'] = (
                extraction_result.get('raw_activities') or
                extraction_result.get('activities') or
                extraction_result.get('extractions') or []
            )
            state['resolved_items'] = extraction_result.get('resolved_items', [])

            if state.get('emit'):
                state['emit']("Extracting Activities", 35)

        except Exception as e:
            state['pipeline_error'] = f"node_extract_activities: {e}"
            agent_logger.error(f"[Graph] ERROR in node_extract_activities: {e}", exc_info=True)
            print(f"  [Graph] ERROR in node_extract_activities: {traceback.format_exc()}")
        return state


# ── NODE 3: Deterministic PMO Classification & Single-Pass Persistence ───────
def node_classify_pmo_activities(state: EvaluationState) -> EvaluationState:
    """
    Node 3: Deterministic PMO Classification & Single-Pass Activity Persistence.
    Applies PMOClassifier to categorize each extracted activity against baseline scope,
    then persists them into project_activities / new_requests for auditability.
    """
    with telemetry.span("node_classify_pmo_activities", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        try:
            from services.pmo_classifier import PMOClassifier
            from services.normalization_service import NormalizationService
            from agents.orchestrator_agent import OrchestratorAgent

            project_id = state.get('project_id')
            document_id = state.get('document_id')
            db_cursor = state.get('db_cursor')
            extraction_result = state.get('extraction_result') or {}

            # 1. Load baseline canonical names
            baseline_canonical_names = set()
            scope_items = state.get('scope_items')
            if scope_items:
                for r in scope_items:
                    name = r.get('name') if isinstance(r, dict) else r[0] if r else None
                    norm = r.get('scope_item_normalized') if isinstance(r, dict) else (r[1] if len(r) > 1 else None)
                    if name:
                        baseline_canonical_names.add(NormalizationService.normalize_scope_item(name))
                    if norm:
                        baseline_canonical_names.add(norm)
            elif db_cursor and project_id:
                try:
                    db_cursor.execute("SELECT name, scope_item_normalized FROM scope_items WHERE project_id = %s", (project_id,))
                    baseline_rows = db_cursor.fetchall() or []
                    for r in baseline_rows:
                        name = r.get('name') if isinstance(r, dict) else r[0] if r else None
                        norm = r.get('scope_item_normalized') if isinstance(r, dict) else (r[1] if len(r) > 1 else None)
                        if name:
                            baseline_canonical_names.add(NormalizationService.normalize_scope_item(name))
                        if norm:
                            baseline_canonical_names.add(norm)
                except Exception as b_err:
                    agent_logger.warning(f"[Graph] Could not fetch scope_items for classification: {b_err}")

            # 2. Apply deterministic classification
            items = extraction_result.get("activities", []) or extraction_result.get("extractions", []) or extraction_result.get("raw_activities", [])
            for item in items:
                if isinstance(item, dict):
                    item["classification_type"] = PMOClassifier.classify(item, baseline_canonical_names)

            # 3. Persist activities & new requests for audit trail if db_cursor available
            if db_cursor and project_id and document_id:
                try:
                    act_map, req_map = OrchestratorAgent._persist_ingested_data(
                        project_id, document_id, extraction_result, db_cursor
                    )
                    if not state.get('activity_map'):
                        state['activity_map'] = act_map
                    else:
                        state['activity_map'].update(act_map)

                    if not state.get('request_map'):
                        state['request_map'] = req_map
                    else:
                        state['request_map'].update(req_map)
                except Exception as p_err:
                    agent_logger.warning(f"[Graph] Activity persistence warning: {p_err}")

            if state.get('emit'):
                state['emit']("Deterministic Classification", 40)

        except Exception as e:
            state['pipeline_error'] = f"node_classify_pmo_activities: {e}"
            agent_logger.error(f"[Graph] ERROR in node_classify_pmo_activities: {e}", exc_info=True)
            print(f"  [Graph] ERROR in node_classify_pmo_activities: {traceback.format_exc()}")
        return state


# ── NODE 4: Closure detection — routing node, no LLM ──────────────────────────
def node_detect_closure(state: EvaluationState) -> EvaluationState:
    """
    Runs _detect_project_closure(). Sets state['is_project_closed'].
    Preserves flag if already set to True by caller.
    """
    with telemetry.span("node_detect_closure", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        try:
            if state.get('is_project_closed'):
                return state
            from agents.risk_evaluation_agent import _detect_project_closure
            state['is_project_closed'] = _detect_project_closure(
                state.get('extraction_result', {}),
                state['db_cursor'],
                state['project_id'],
            )
        except Exception as e:
            state['is_project_closed'] = False
            agent_logger.warning(f"[Graph] WARNING in node_detect_closure: {e}")
            print(f"  [Graph] WARNING in node_detect_closure: {e}")
        return state


# ── NODE 4: Handle project closure — deterministic branch ─────────────────────
def node_handle_closure(state: EvaluationState) -> EvaluationState:
    """
    Project closure confirmed:
    1. Mark all open tracker items as PENDING_CONFIRMATION for PM review (with audit log).
    2. Synchronize project_milestones to 'Completed'.
    3. Synchronize in-scope scope_items to 'COMPLETED'.
    4. Insert final evaluation record in risk_evaluations (score=0, level='LOW').
    5. Insert final deliverable_progress records for scheduled scope items.
    6. Construct clean final_result dictionary.
    """
    with telemetry.span("node_handle_closure", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        try:
            db_cursor = state['db_cursor']
            project_id = state['project_id']
            document_id = state['document_id']

            print("[Graph:Closure] Project closure detected. Suggesting resolution for open tracker items...")
            db_cursor.execute("""
                SELECT id, title, reasoning FROM tracker_items
                WHERE project_id = %s AND status = 'OPEN'
            """, (project_id,))
            open_items = db_cursor.fetchall() or []

            for item in open_items:
                item_id = item['id'] if isinstance(item, dict) else item[0]
                item_title = item['title'] if isinstance(item, dict) else item[1]
                item_reasoning = item.get('reasoning') if isinstance(item, dict) else (item[2] if len(item) > 2 else '')

                try:
                    r_parsed = json.loads(item_reasoning) if item_reasoning else {}
                    if not isinstance(r_parsed, dict):
                        r_parsed = {"text": str(item_reasoning)}
                except Exception:
                    r_parsed = {"text": str(item_reasoning or "")}

                r_parsed["pending_suggestion"] = {
                    "reason": "Project closure detected — please confirm resolution.",
                    "source": "ProjectClosure",
                    "document_id": document_id
                }
                new_reasoning = json.dumps(r_parsed)

                db_cursor.execute("""
                    UPDATE tracker_items
                    SET risk_status = 'PENDING_CONFIRMATION',
                        reasoning = %s
                    WHERE id = %s
                """, (new_reasoning, item_id))

                try:
                    audit_details = json.dumps({
                        "reason": "project_closure_pending_confirmation",
                        "signals_fired": "2+ of 3 closure signals",
                        "source_document_id": document_id
                    })
                    db_cursor.execute("""
                        INSERT INTO audit_logs
                        (project_id, agent_name, action, entity_type, entity_id, details_json)
                        VALUES (%s, 'ClosureDetector', 'SUGGESTED_RESOLUTION', 'TRACKER_ITEM', %s, %s)
                    """, (project_id, item_id, audit_details))
                except Exception as e:
                    print(f"  [Closure] Warning: Failed to insert audit log: {e}")

            # 2. Synchronize project milestones to Completed
            try:
                db_cursor.execute("""
                    UPDATE project_milestones
                    SET status = 'Completed'
                    WHERE project_id = %s
                """, (project_id,))
            except Exception as e:
                print(f"  [Closure] Warning: Failed to update project_milestones: {e}")

            # 3. Synchronize baseline scope_items to COMPLETED
            try:
                db_cursor.execute("""
                    UPDATE scope_items
                    SET completion_status = 'COMPLETED'
                    WHERE project_id = %s AND (scope_type = 'IN_SCOPE' OR scope_type IS NULL OR scope_type = '')
                """, (project_id,))
            except Exception as e:
                print(f"  [Closure] Warning: Failed to update scope_items: {e}")

            # 4. Insert final evaluation record in risk_evaluations
            closure_summary = "Project has been formally closed. All deliverables and milestones have been completed and verified."
            closure_recs = [
                "Conduct post-project retrospective.",
                "Archive project documentation.",
                "Confirm all change requests and deliverables are formally closed."
            ]
            try:
                insert_eval_sql = """
                    INSERT INTO risk_evaluations
                    (project_id, document_id, overall_risk_score, overall_risk_level, summary, recommendations, sub_agent_results)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                """
                db_cursor.execute(insert_eval_sql, (
                    project_id, document_id, 0, "LOW", closure_summary,
                    json.dumps(closure_recs), json.dumps({})
                ))
                risk_eval_id = db_cursor.lastrowid
            except Exception as e:
                print(f"  [Closure] Warning: Failed to insert risk_evaluations: {e}")
                risk_eval_id = None

            # 5. Insert final deliverable_progress for any scheduled scope items
            try:
                db_cursor.execute("""
                    SELECT version FROM scope_baselines 
                    WHERE project_id = %s AND status = 'APPROVED' 
                    ORDER BY id DESC LIMIT 1
                """, (project_id,))
                bv_row = db_cursor.fetchone()
                baseline_version = bv_row["version"] if bv_row and "version" in bv_row else 1

                db_cursor.execute("""
                    SELECT id, name FROM scope_items
                    WHERE project_id = %s AND (deadline IS NOT NULL OR estimated_deadline IS NOT NULL OR milestone IS NOT NULL)
                """, (project_id,))
                scheduled_items = db_cursor.fetchall() or []

                from repositories.baseline_repository import BaselineRepository
                for s_item in scheduled_items:
                    s_id = s_item["id"] if isinstance(s_item, dict) else s_item[0]
                    db_cursor.execute("""
                        SELECT status_code FROM deliverable_progress
                        WHERE scope_item_id = %s ORDER BY id DESC LIMIT 1
                    """, (s_id,))
                    last_dp = db_cursor.fetchone()
                    last_status = last_dp["status_code"] if last_dp and "status_code" in last_dp else (last_dp[0] if last_dp else None)

                    if last_status != "COMPLETED" and risk_eval_id:
                        BaselineRepository.insert_deliverable_progress(
                            db=db_cursor._connection,
                            project_id=project_id,
                            scope_item_id=s_id,
                            source_document_id=document_id,
                            risk_evaluation_id=risk_eval_id,
                            baseline_version=baseline_version,
                            status_code="COMPLETED",
                            progress_percentage=100,
                            execution_summary="Completed and verified as part of project formal closure.",
                            dependencies=[],
                            resolved_items=[],
                            confidence=1.0,
                            evidence_text="Knowledge transfer completed. Documentation handed over. Customer provided final acceptance. Project formally closed."
                        )
            except Exception as e:
                print(f"  [Closure] Warning: Failed to sync deliverable_progress on closure: {e}")

            if state.get('emit'):
                state['emit']("Completed", 100)

            state['final_result'] = {
                "overallRisk": "LOW",
                "riskScore": 0,
                "summary": closure_summary,
                "highestActionPriority": None,
                "recommendations": closure_recs,
                "subAgentResults": {}
            }

        except Exception as e:
            state['pipeline_error'] = f"node_handle_closure: {e}"
            agent_logger.error(f"[Graph] ERROR in node_handle_closure: {e}", exc_info=True)
            print(f"  [Graph] ERROR in node_handle_closure: {traceback.format_exc()}")
        return state


# ── NODE 5: Context & Canonical Matching — Deterministic ───────────────────────
def node_context_and_match(state: EvaluationState) -> EvaluationState:
    """
    Resolves canonical title, deduplicates activities, preserves execution status,
    and runs deterministic scope matching against scope baseline.
    """
    with telemetry.span("node_context_and_match", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        try:
            from agents.risk_evaluation_agent import (
                _resolve_tracker_title,
                _normalize,
                _deterministic_match,
                _is_fabricated_prereq_title,
            )
            from services.project_knowledge_service import ProjectKnowledgeService

            raw_activities = state.get('raw_activities') or []
            resolved_items = state.get('resolved_items') or []
            scope_items = state.get('scope_items') or []
            all_baseline_items = state.get('all_baseline_items') or []
            project_id = state['project_id']

            seen_canonical = set()
            cleaned_activities = []

            for item in raw_activities:
                name = str(item.get("activity") or item.get("statement") or "").strip()
                classification = str(item.get("classification_type", "RISK")).strip().upper()
                if not name:
                    continue

                if classification == "PROGRESS_UPDATE":
                    print(f"  [Gate] Dropping PROGRESS_UPDATE: {name}")
                    continue

                canonical_title, is_in_scope = _resolve_tracker_title(
                    name, None, scope_items, all_baseline_items
                )

                dedup_key = _normalize(canonical_title)
                if dedup_key in seen_canonical:
                    print(f"  [Dedup] Merged '{name}' -> already seen as '{canonical_title}'")
                    continue
                seen_canonical.add(dedup_key)

                resolved_names_set = {_normalize(r.get("name", "")) for r in resolved_items if r.get("name")}
                resolved_names_set |= {_normalize(r.get("canonical_name", "")) for r in resolved_items if r.get("canonical_name")}
                is_item_resolved = (
                    (_normalize(name) in resolved_names_set)
                    or (_normalize(canonical_title) in resolved_names_set)
                    or (str(item.get("verb", "")).lower() in ("completed", "done", "finished", "passed", "approved", "deployed", "executed"))
                )

                raw_exec_status = str(item.get("status") or item.get("execution_status") or "").strip().upper()
                if is_item_resolved:
                    raw_exec_status = "COMPLETED"
                    item_blocked_by = []
                else:
                    if not raw_exec_status or raw_exec_status in ("UNKNOWN", ""):
                        raw_exec_status = "NOT_STARTED"
                    raw_blocked_by = item.get("blocked_by", [])
                    item_blocked_by = [b for b in raw_blocked_by if not _is_fabricated_prereq_title(b)]

                cleaned_activities.append({
                    "activity": name,
                    "classification_type": classification,
                    "canonical_title": canonical_title,
                    "is_in_scope": is_in_scope,
                    "source_sentence": item.get("source_sentence", name),
                    "extraction_confidence": item.get("confidence", 100),
                    "blocked_by": item_blocked_by,
                    "blocks": item.get("blocks", []),
                    "execution_status": raw_exec_status,
                    "status": raw_exec_status,
                    "due_date": item.get("due_date"),
                })

            deterministic_confidence_threshold = 85
            ambiguous_activities = []
            for act_item in cleaned_activities:
                activity_name = act_item["activity"]
                canonical_title = act_item["canonical_title"]
                is_already_in_scope = act_item["is_in_scope"]
                source_sentence = act_item["source_sentence"]
                extraction_confidence = act_item["extraction_confidence"]

                matched_si, confidence, match_type = _deterministic_match(activity_name, scope_items)
                if confidence < deterministic_confidence_threshold:
                    matched_si2, confidence2, match_type2 = _deterministic_match(canonical_title, scope_items)
                    if confidence2 > confidence:
                        matched_si, confidence, match_type = matched_si2, confidence2, match_type2

                if confidence >= deterministic_confidence_threshold or is_already_in_scope:
                    resolved_name = matched_si["name"] if matched_si else canonical_title
                    final_title, _ = _resolve_tracker_title(activity_name, resolved_name, scope_items, all_baseline_items)
                    ambiguous_activities.append({
                        "activity": activity_name,
                        "classification_type": act_item["classification_type"],
                        "canonical_title": final_title,
                        "source_sentence": source_sentence,
                        "matched_si": matched_si,
                        "is_in_scope": True,
                        "confidence": confidence,
                        "extraction_confidence": extraction_confidence,
                        "blocked_by": act_item.get("blocked_by", []),
                        "blocks": act_item.get("blocks", []),
                        "execution_status": act_item.get("execution_status", "NOT_STARTED"),
                        "due_date": act_item.get("due_date"),
                    })
                else:
                    ambiguous_activities.append({
                        "activity": activity_name,
                        "classification_type": act_item["classification_type"],
                        "canonical_title": canonical_title,
                        "source_sentence": source_sentence,
                        "matched_si": matched_si,
                        "is_in_scope": is_already_in_scope or (matched_si is not None and matched_si.get("scope_type") == "IN_SCOPE"),
                        "confidence": confidence,
                        "extraction_confidence": extraction_confidence,
                        "blocked_by": act_item.get("blocked_by", []),
                        "blocks": act_item.get("blocks", []),
                        "execution_status": act_item.get("execution_status", "NOT_STARTED"),
                        "due_date": act_item.get("due_date"),
                    })

            activities_with_contexts = []
            for item in ambiguous_activities:
                activity_name = item["activity"]
                matched_si = item["matched_si"]
                context = ProjectKnowledgeService.get_activity_context(
                    project_id=project_id,
                    activity_name=activity_name,
                    matched_scope_item=matched_si
                )
                activities_with_contexts.append({
                    "activity": activity_name,
                    "classification_type": item["classification_type"],
                    "canonical_title": item.get("canonical_title"),
                    "source_sentence": item.get("source_sentence", activity_name),
                    "context": context,
                    "matched_si": matched_si,
                    "is_in_scope": item.get("is_in_scope", False) or bool(matched_si),
                    "extraction_confidence": item.get("extraction_confidence", 100),
                    "blocked_by": item.get("blocked_by", []),
                    "blocks": item.get("blocks", []),
                    "execution_status": item.get("execution_status", "NOT_STARTED"),
                    "due_date": item.get("due_date"),
                })

            state['cleaned_activities'] = cleaned_activities
            state['activities_with_contexts'] = activities_with_contexts

            if state.get('emit'):
                state['emit']("Resolving Activity Context", 45)

        except Exception as e:
            state['pipeline_error'] = f"node_context_and_match: {e}"
            agent_logger.error(f"[Graph] ERROR in node_context_and_match: {e}", exc_info=True)
            print(f"  [Graph] ERROR in node_context_and_match: {traceback.format_exc()}")
        return state


# ── NODE 6: Batch risk evaluation — LLM CALL #2 ───────────────────────────────
def node_batch_risk_evaluation(state: EvaluationState) -> EvaluationState:
    """
    Evaluates ambiguous activities with milestone progress context using BatchActivityRiskAgent.
    """
    with telemetry.span("node_batch_risk_evaluation", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        try:
            from services.project_knowledge_service import ProjectKnowledgeService
            from agents.risk_evaluator_subagents import BatchActivityRiskAgent
            from agents.risk_evaluation_agent import _validate_matched_baseline_item

            activities_with_contexts = state.get('activities_with_contexts') or []
            db_cursor = state['db_cursor']
            project_id = state['project_id']
            scope_items = state.get('scope_items') or []
            all_baseline_items = state.get('all_baseline_items') or []

            milestone_progress_block = ProjectKnowledgeService.calculate_milestone_progress(db_cursor, project_id)
            combined_context = milestone_progress_block
            if state.get('dependency_context_block'):
                combined_context += "\n\n" + state['dependency_context_block']

            llm_risk_results = []
            if activities_with_contexts:
                print(f"  [Graph:LLM] Batch-evaluating {len(activities_with_contexts)} ambiguous activities...")
                llm_risk_results = BatchActivityRiskAgent.evaluate_batch(activities_with_contexts, combined_context)

                for res in (llm_risk_results or []):
                    act_name = res.get("activity") or ""
                    m_base = res.get("matched_baseline_item")
                    if m_base:
                        res["matched_baseline_item"] = _validate_matched_baseline_item(
                            act_name, m_base, canonical_registry=all_baseline_items, scope_items=scope_items
                        )

            state['milestone_progress_block'] = milestone_progress_block
            state['llm_risk_results'] = llm_risk_results

            if state.get('emit'):
                state['emit']("Running In-Scope Evaluation Agent", 55)

        except Exception as e:
            state['pipeline_error'] = f"node_batch_risk_evaluation: {e}"
            agent_logger.error(f"[Graph] ERROR in node_batch_risk_evaluation: {e}", exc_info=True)
            print(f"  [Graph] ERROR in node_batch_risk_evaluation: {traceback.format_exc()}")
        return state


# ── NODE 7: Deliverable progress — LLM CALL #3 ─────────────────────────────────
def node_deliverable_progress(state: EvaluationState) -> EvaluationState:
    """
    Evaluates deliverable progress against baseline items from document text.
    """
    with telemetry.span("node_deliverable_progress", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        try:
            from agents.risk_evaluator_subagents import DeliverableTimelineEvaluationAgent

            scope_items = state.get('scope_items') or []
            document_text = state.get('document_text', '')

            progress_records = DeliverableTimelineEvaluationAgent.evaluate_progress(
                approved_baseline_items=scope_items,
                document_text=document_text,
                risk_eval_output=[]
            )
            state['pending_progress_records'] = progress_records or []

            if state.get('emit'):
                state['emit']("Evaluating Execution Prerequisites", 65)

        except Exception as e:
            state['pending_progress_records'] = []
            agent_logger.warning(f"[Graph] Deliverable progress evaluation error: {e}")
            print(f"  [Graph] Warning in deliverable progress evaluation: {e}")
        return state


# ── NODE 8: Risk scoring & DAG analysis — Deterministic math & graph ──────────
def node_risk_scoring_and_dag(state: EvaluationState) -> EvaluationState:
    """
    Milestone DAG, immutable snapshot, commitment monitoring, queue ordering,
    derived states, reconciliation, and RiskScoringEngine calculations.
    """
    with telemetry.span("node_risk_scoring_and_dag", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        try:
            from services.risk_scoring_engine import (
                RiskScoringEngine,
                set_scoring_reference_date,
                _find_execution_context,
            )
            from services.risk_ranking_engine import RiskRankingEngine
            from services.risk_config_service import RiskConfigurationService
            from services.milestone_dependency_service import MilestoneDependencyService
            from agents.risk_evaluation_agent import (
                _resolve_tracker_title,
                _normalize,
                _deterministic_match,
                _resolve_composite_subphases,
                RiskEvaluationAgent,
            )
            from agents.execution_pipeline import (
                MilestoneExecutionStateManager,
                ProjectStateSnapshot,
                DependencyExecutionStateResolver,
                DerivedExecutionState,
            )
            from services.commitment_monitoring_engine import CommitmentMonitoringEngine
            from services.execution_queue_builder import ExecutionQueueBuilder
            from services.risk_reconciliation_engine import RiskReconciliationEngine
            from services.validation_service import ValidationService
            from agents.tracker_audit_agent import TrackerAuditAgent

            db_cursor = state['db_cursor']
            project_id = state['project_id']
            document_id = state['document_id']
            scope_items = state.get('scope_items') or []
            all_baseline_items = state.get('all_baseline_items') or []
            llm_risk_results = list(state.get('llm_risk_results') or [])
            activities_with_contexts = list(state.get('activities_with_contexts') or [])
            resolved_items = state.get('resolved_items') or []
            risk_params = state.get('risk_params')
            impact_matrix = state.get('impact_matrix')
            document_date = state.get('document_date')

            # 1. Prepare Milestone mappings and graph
            db_cursor.execute(
                "SELECT id, name, planned_date, status FROM project_milestones WHERE project_id = %s",
                (project_id,)
            )
            milestone_details = {r['id']: r for r in db_cursor.fetchall()}

            db_cursor.execute(
                "SELECT m.id as milestone_id, s.name as scope_name FROM scope_items s "
                "JOIN scope_milestone_mapping mmap ON s.id = mmap.scope_item_id "
                "JOIN project_milestones m ON mmap.milestone_id = m.id WHERE s.project_id = %s",
                (project_id,)
            )
            scope_to_milestone_id = {r['scope_name'].lower(): r['milestone_id'] for r in db_cursor.fetchall()}
            milestone_id_to_name = {m['id']: m['name'] for m in milestone_details.values()}
            milestone_name_to_id = {_normalize(m['name']): m_id for m_id, m in milestone_details.items()}

            def get_milestone_id(canonical_title):
                c_norm = _normalize(canonical_title)
                for db_scope_name, m_id in scope_to_milestone_id.items():
                    db_norm = _normalize(db_scope_name)
                    if db_norm == c_norm or db_norm in c_norm or c_norm in db_norm:
                        return m_id
                for db_norm, m_id in milestone_name_to_id.items():
                    if db_norm == c_norm or db_norm in c_norm or c_norm in db_norm:
                        return m_id
                return None

            resolved_canonical_names = set()
            for r in resolved_items:
                r_n = r.get("name", "")
                r_c, _ = _resolve_tracker_title(r_n, None, scope_items, all_baseline_items)
                resolved_canonical_names.add(_normalize(r_n))
                if r_c:
                    resolved_canonical_names.add(_normalize(r_c))

            milestone_status_map = {}
            for i, result in enumerate(llm_risk_results):
                activity_name = result.get("activity", "Unknown")
                matched_baseline_name = result.get("matched_baseline_item")
                pre_resolved = activities_with_contexts[i].get("canonical_title") if i < len(activities_with_contexts) else None

                if not matched_baseline_name and i < len(activities_with_contexts):
                    si = activities_with_contexts[i].get("matched_si")
                    if si:
                        matched_baseline_name = si["name"]
                if not matched_baseline_name and pre_resolved:
                    matched_baseline_name = pre_resolved

                canonical_title, _ = _resolve_tracker_title(
                    activity_name, matched_baseline_name, scope_items, all_baseline_items
                )
                result["_canonical_title"] = canonical_title

                if _normalize(activity_name) in resolved_canonical_names or _normalize(canonical_title) in resolved_canonical_names or result.get("status", "").upper() == "COMPLETED":
                    result["status"] = "COMPLETED"
                    result["execution_status"] = "COMPLETED"
                    result["blocked_by"] = []

                m_id = get_milestone_id(canonical_title)
                if m_id:
                    new_status = result.get("status", "UNKNOWN").upper()
                    status_rank = {"COMPLETED": 4, "BLOCKED": 3, "IN_PROGRESS": 2, "PENDING": 1, "UNKNOWN": 0}
                    existing_status = milestone_status_map.get(m_id, "UNKNOWN")
                    if status_rank.get(new_status, 0) > status_rank.get(existing_status, 0):
                        milestone_status_map[m_id] = new_status

            # Milestone Execution State Manager
            MilestoneExecutionStateManager.update_milestones(db_cursor, project_id, milestone_status_map)

            # Project State Snapshot
            state_snapshot = ProjectStateSnapshot(db_cursor, project_id)

            # Commitment Monitoring Engine
            commitment_risks = CommitmentMonitoringEngine.evaluate(
                state_snapshot,
                llm_risk_results,
                all_baseline_items,
                project_id,
                resolved_items=resolved_items,
                db_cursor=db_cursor,
                document_id=document_id,
                document_date=document_date,
            )
            if commitment_risks:
                llm_risk_results.extend(commitment_risks)
                for cr in commitment_risks:
                    activities_with_contexts.append({
                        "activity": cr["activity"],
                        "canonical_title": cr["_canonical_title"],
                        "classification_type": "RISK",
                        "extraction_confidence": 100,
                        "is_in_scope": True,
                        "matched_si": {"name": cr["_canonical_title"]}
                    })

            # Dependency Execution State Resolver
            forward_graph, backward_graph = MilestoneDependencyService.build_dependency_graph(db_cursor, project_id)
            dep_analysis_results = DependencyExecutionStateResolver.analyze_static_graph(state_snapshot, backward_graph)

            for i, result in enumerate(llm_risk_results):
                canonical_title = result.get("_canonical_title", "")
                m_id = get_milestone_id(canonical_title)
                if m_id and canonical_title:
                    m_status = result.get("status", "UNKNOWN").upper().replace(" ", "_")
                    state_snapshot.milestone_statuses[m_id] = m_status

            dep_analysis_results = DependencyExecutionStateResolver.analyze_static_graph(state_snapshot, backward_graph)

            # PMO Execution Queue Builder
            execution_queue_order, node_metrics = ExecutionQueueBuilder.build_queue(state_snapshot, backward_graph, forward_graph)

            for m_id, metrics in node_metrics.items():
                if m_id not in dep_analysis_results:
                    dep_analysis_results[m_id] = {}
                dep_analysis_results[m_id].update({
                    "immediate_unlocks": metrics.get("immediate_unlocks", 0),
                    "cascade_count": metrics.get("cascade_nodes", 0),
                    "critical_path": metrics.get("critical_path", False),
                    "downstream_chain_length": metrics.get("critical_path_length", 0),
                    "longest_path": [state_snapshot.milestone_id_to_name.get(p, p) for p in metrics.get("longest_path", [])],
                    "execution_level": metrics.get("execution_level", 0),
                    "execution_index": metrics.get("execution_index", 0),
                    "days_remaining": metrics.get("days_remaining", 999),
                    "earliest_root_cause": metrics.get("is_root", False)
                })

            # Derived Execution State
            derived_states = DerivedExecutionState.compute_derived_status(state_snapshot, backward_graph)

            # Risk Reconciliation Engine
            db_cursor.execute("SELECT * FROM tracker_items WHERE project_id = %s AND status = 'OPEN'", (project_id,))
            columns = [col[0] for col in db_cursor.description]
            open_tracker_items = [dict(zip(columns, row)) for row in db_cursor.fetchall()]

            resolved_items_list = state.get("resolved_items", [])
            for resolved in resolved_items_list:
                r_name = resolved.get("name", "")
                canonical_title, _ = _resolve_tracker_title(r_name, None, scope_items, all_baseline_items)
                if canonical_title and canonical_title != r_name:
                    resolved["canonical_name"] = canonical_title

            current_reconciliation_state = {
                "derived_states": derived_states,
                "resolved_items": resolved_items_list
            }
            risks_to_resolve = RiskReconciliationEngine.reconcile_open_risks(open_tracker_items, current_reconciliation_state)

            for risk, reason, res_type in risks_to_resolve:
                TrackerAuditAgent.suggest_resolution(
                    db_cursor, project_id, document_id,
                    title=risk.get("title"),
                    reason=f"[Type: {res_type}] {reason}",
                    evidence=reason,
                    suggestion_source="RiskReconciliation"
                )

            # Reference date for scoring calculations
            today = date_type.today()
            if document_date:
                today = document_date.date() if hasattr(document_date, 'date') else document_date
            set_scoring_reference_date(today)
            category_priorities = RiskConfigurationService.get_category_priorities(db_cursor)

            # Candidate Generation
            all_activities = []
            for i, result in enumerate(llm_risk_results):
                activity_name = result.get("activity", "Unknown")
                canonical_title = result["_canonical_title"]

                execution_status = (
                    result.get("execution_status") or
                    result.get("status") or
                    "NOT_STARTED"
                ).upper().strip()
                if not execution_status or execution_status == "UNKNOWN":
                    execution_status = "NOT_STARTED"
                status = execution_status

                context_i = activities_with_contexts[i] if i < len(activities_with_contexts) else {}
                blocked_by = result.get("_resolved_blocked_by",
                             context_i.get("_resolved_blocked_by",
                             result.get("blocked_by", [])))
                evidence = result.get("evidence_text", "")

                matched_si = context_i.get("matched_si")
                is_confirmed_in_scope = context_i.get("is_in_scope", False)
                matched_baseline_item = result.get("matched_baseline_item", "") or ""

                if not matched_si and matched_baseline_item:
                    det_si, conf, _ = _deterministic_match(matched_baseline_item, scope_items)
                    if det_si:
                        matched_si = det_si
                        is_confirmed_in_scope = (det_si.get("scope_type", "IN_SCOPE") == "IN_SCOPE")

                if not is_confirmed_in_scope and canonical_title:
                    det_si, conf, _ = _deterministic_match(canonical_title, scope_items)
                    if det_si:
                        matched_si = matched_si or det_si
                        is_confirmed_in_scope = (det_si.get("scope_type", "IN_SCOPE") == "IN_SCOPE")

                if not is_confirmed_in_scope and activity_name:
                    det_si, conf, _ = _deterministic_match(activity_name, scope_items)
                    if det_si:
                        matched_si = matched_si or det_si
                        is_confirmed_in_scope = (det_si.get("scope_type", "IN_SCOPE") == "IN_SCOPE")

                entity_type = result.get("entity_type", "MILESTONE").upper()
                m_id = get_milestone_id(canonical_title)
                if not m_id and matched_baseline_item:
                    m_id = get_milestone_id(matched_baseline_item)
                if not m_id and activity_name:
                    m_id = get_milestone_id(activity_name)

                has_baseline_evidence = (
                    m_id is not None or
                    is_confirmed_in_scope or
                    bool(str(matched_baseline_item).strip())
                )

                if matched_si and matched_si.get("category"):
                    db_category = str(matched_si.get("category")).upper()
                    if db_category in ["MILESTONE", "DELIVERABLE", "FUNCTIONAL"]:
                        entity_type = "MILESTONE"
                    elif db_category in ["DEPENDENCY", "ACTION_ITEM", "RISK"]:
                        entity_type = db_category

                if has_baseline_evidence and entity_type not in ["DEPENDENCY", "ACTION_ITEM"]:
                    entity_type = "MILESTONE"

                llm_owner = (result.get("owner") or context_i.get("owner") or "INTERNAL").strip().upper()
                owner_display = {
                    "CUSTOMER": "Customer",
                    "VENDOR": "Vendor",
                    "THIRD_PARTY": "Third Party",
                    "INTERNAL": "Internal"
                }.get(llm_owner, "Internal")

                is_direct_blocker = False
                if m_id and m_id in derived_states:
                    d_state = derived_states[m_id]
                    derived_status = d_state["status"]
                    if derived_status == "BLOCKED" and status not in ["COMPLETED", "RESOLVED"]:
                        status = "BLOCKED"
                        blocked_by = d_state["blockers"]
                        is_direct_blocker = True

                classification_type = context_i.get("classification_type", "RISK")
                blocks = context_i.get("blocks", [])

                if classification_type == "DEPENDENCY" and not is_direct_blocker and len(blocks) == 0 and status not in ["COMPLETED", "RESOLVED"]:
                    existing_ref_id = get_milestone_id(canonical_title)
                    TrackerAuditAgent.persist_tracker_item(
                        db_cursor, project_id, document_id, "DEPENDENCY",
                        False, 0, 'LOW', 'GENERAL',
                        1.0, f"Captured as DEPENDENCY (Status: {status})", False,
                        title=canonical_title, reference_id=existing_ref_id, status='NOT_STARTED', risk_source='OBSERVED',
                        owner=owner_display
                    )
                    continue

                m_id_for_metrics = m_id
                v_node = f"VIRTUAL_{canonical_title}"
                if v_node in dep_analysis_results:
                    m_id_for_metrics = v_node

                dep_data = dep_analysis_results.get(m_id_for_metrics, {})
                cascade_count = dep_data.get("cascade_count", 0)
                earliest_root_cause = dep_data.get("earliest_root_cause", False)
                critical_path = dep_data.get("critical_path", False)
                downstream_chain_length = dep_data.get("downstream_chain_length", 0)
                distance_to_next_executable = dep_data.get("distance_to_next_executable", 999)
                longest_path = dep_data.get("longest_path", [])

                if cascade_count == 0 and len(blocks) > 0:
                    cascade_count = len(blocks)
                    earliest_root_cause = True
                    if "downstream_milestones" not in dep_data:
                        dep_data["downstream_milestones"] = blocks

                if status == "COMPLETED":
                    existing_ref_id = get_milestone_id(canonical_title)
                    TrackerAuditAgent.persist_tracker_item(
                        db_cursor, project_id, document_id, 'ACTIVITY',
                        False, 0, 'LOW', 'RESOLVED',
                        1.0, f"Milestone completed.\n\nEvidence: {evidence}", False,
                        title=canonical_title, reference_id=existing_ref_id, status='RESOLVED', resolve_only=True,
                        owner=owner_display
                    )
                    _resolve_composite_subphases(canonical_title, evidence, db_cursor, project_id, document_id)
                    continue

                risk_cat = "GENERAL"
                is_execution_blocker = False
                if entity_type == "ACTION_ITEM" and (cascade_count > 0 or earliest_root_cause):
                    is_execution_blocker = True
                    risk_cat = "EXECUTION_BLOCKER"

                is_scope_creep = False
                if entity_type in ["ACTION_ITEM", "DEPENDENCY", "TASK", "MILESTONE", "RISK"] and entity_type != "SCOPE_REQUEST":
                    is_scope_creep = False
                elif owner_display == "Customer" and entity_type != "SCOPE_REQUEST":
                    is_scope_creep = False
                elif matched_si and (str(matched_si.get("type", "")).upper() == "OUT_OF_SCOPE" or
                                     str(matched_si.get("category", "")).upper() == "OUT_OF_SCOPE" or
                                     str(matched_si.get("scope_type", "")).upper() == "OUT_OF_SCOPE"):
                    is_scope_creep = True
                    risk_cat = "SCOPE_CREEP"
                elif is_confirmed_in_scope or (matched_si and str(matched_si.get("scope_type", "")).upper() == "IN_SCOPE") or m_id is not None or has_baseline_evidence:
                    is_scope_creep = False
                elif entity_type in ["SCOPE_REQUEST"] and not has_baseline_evidence:
                    is_scope_creep = True
                    risk_cat = "SCOPE_CREEP"

                days_overdue = 0
                days_until_due = 9999
                date_m_id = m_id
                p_date_str = None
                if date_m_id and date_m_id in milestone_details:
                    p_date_str = milestone_details[date_m_id].get("planned_date")
                    if p_date_str:
                        try:
                            p_date = datetime.strptime(str(p_date_str).split(' ')[0], "%Y-%m-%d").date()
                            if today > p_date:
                                days_overdue = (today - p_date).days
                                days_until_due = 0
                            else:
                                days_until_due = (p_date - today).days
                                days_overdue = 0
                        except Exception:
                            pass

                if not p_date_str:
                    if result.get("planned_date"):
                        p_date_str = str(result["planned_date"])
                    elif matched_si and (matched_si.get("deadline") or matched_si.get("estimated_deadline")):
                        p_date_str = str(matched_si.get("deadline") or matched_si.get("estimated_deadline"))
                    elif result.get("due_date"):
                        p_date_str = str(result["due_date"])

                    if p_date_str:
                        try:
                            p_date = datetime.strptime(str(p_date_str).split(' ')[0], "%Y-%m-%d").date()
                            if today > p_date:
                                days_overdue = (today - p_date).days
                                days_until_due = 0
                            else:
                                days_until_due = (p_date - today).days
                                days_overdue = 0
                        except Exception:
                            pass

                direct_downstream = dep_data.get("direct_downstream_milestones", [])
                all_downstream = dep_data.get("downstream_milestones", [])
                immediate_unlocks = [milestone_id_to_name.get(m, str(m)) for m in direct_downstream]
                future_unlocks = [milestone_id_to_name.get(m, str(m)) for m in all_downstream if m not in direct_downstream]

                next_milestone_name = None
                next_milestone_date_str = None
                days_to_next_milestone = None
                earliest_date = None
                for dm in direct_downstream:
                    dm_date_str = milestone_details.get(dm, {}).get("planned_date")
                    if dm_date_str:
                        try:
                            dm_date = datetime.strptime(str(dm_date_str).split(' ')[0], "%Y-%m-%d").date()
                            if earliest_date is None or dm_date < earliest_date:
                                earliest_date = dm_date
                                next_milestone_name = milestone_id_to_name.get(dm, str(dm))
                                next_milestone_date_str = str(dm_date_str).split(' ')[0]
                        except Exception:
                            pass
                if earliest_date:
                    days_to_next_milestone = (earliest_date - today).days

                graph_next_date = dep_data.get("next_downstream_date")
                if graph_next_date:
                    next_milestone_name = dep_data.get("next_downstream_name")
                    next_milestone_date_str = str(graph_next_date)
                    days_to_next_milestone = (graph_next_date - today).days

                original_contract_sentence = ""
                c_norm = _normalize(canonical_title)
                for si in all_baseline_items:
                    si_norm = _normalize(si.get("name", ""))
                    if si_norm == c_norm or si_norm in c_norm or c_norm in si_norm:
                        original_contract_sentence = si.get("name", "")
                        break

                direct_blocking = dep_data.get("direct_downstream_milestones", [])
                direct_blocking_names = [milestone_id_to_name.get(m, str(m)) for m in direct_blocking]

                llm_confidence = context_i.get("extraction_confidence", 100)
                try:
                    llm_confidence = float(llm_confidence)
                    if llm_confidence <= 1.0:
                        llm_confidence *= 100
                except Exception:
                    llm_confidence = 100

                should_create_risk = False
                if status.upper() not in {"COMPLETED", "RESOLVED"} and llm_confidence >= 60:
                    should_create_risk = True

                all_activities.append({
                    "activity": canonical_title,
                    "canonical_title": canonical_title,
                    "entity_type": entity_type,
                    "status": status,
                    "blocked_by": blocked_by,
                    "blocks": blocks,
                    "is_root_cause": earliest_root_cause,
                    "cascade_count": cascade_count,
                    "days_overdue": days_overdue,
                    "days_until_due": days_until_due,
                    "is_scope_creep": is_scope_creep,
                    "risk_cat": risk_cat,
                    "immediate_unlocks": immediate_unlocks,
                    "future_unlocks": future_unlocks,
                    "next_milestone_name": next_milestone_name,
                    "next_milestone_date": next_milestone_date_str,
                    "days_to_next_milestone": days_to_next_milestone,
                    "original_contract_sentence": original_contract_sentence,
                    "reasoning": result.get("reasoning", ""),
                    "narratives": result.get("narratives", {}),
                    "direct_blocking_names": direct_blocking_names,
                    "downstream_names": [],
                    "evidence": evidence,
                    "progress": result.get("progress"),
                    "recommended_action": result.get("recommended_action"),
                    "p_date_str": p_date_str,
                    "llm_confidence": llm_confidence,
                    "should_create_risk": should_create_risk,
                    "critical_path": critical_path,
                    "downstream_chain_length": downstream_chain_length,
                    "distance_to_next_executable": distance_to_next_executable,
                    "is_execution_blocker": is_execution_blocker,
                    "longest_path": longest_path,
                    "m_id": m_id_for_metrics,
                    "due_date": context_i.get("due_date") or result.get("due_date"),
                    "owner": owner_display,
                    "dependency_owner": owner_display,
                })

            # Deduplication & Enrichment
            deduplicated_activities = {}
            for act in all_activities:
                title = act["canonical_title"]
                if title not in deduplicated_activities:
                    deduplicated_activities[title] = act
                else:
                    existing = deduplicated_activities[title]
                    if existing["status"] in ["COMPLETED", "RESOLVED"] and act["status"] not in ["COMPLETED", "RESOLVED"]:
                        deduplicated_activities[title] = act

            unique_activities = list(deduplicated_activities.values())
            enriched_activities = ValidationService.enrich_candidates(unique_activities, scope_items=all_baseline_items)

            try:
                band_config = RiskConfigurationService.get_band_config(db_cursor, project_id=project_id)
            except Exception:
                from services.risk_scoring_engine import _HARDCODED_BAND_FALLBACK
                band_config = _HARDCODED_BAND_FALLBACK

            open_items_for_context = [
                {
                    'title': a.get('canonical_title', ''),
                    'name': a.get('canonical_title', ''),
                    'deliverable': a.get('canonical_title', ''),
                    'blocked_by': a.get('blocked_by', []),
                    'blocking_names': a.get('downstream_names', []),
                    'direct_blocking_names': a.get('direct_blocking_names', []),
                    'progress': a.get('progress', 0),
                    'expected_date': str(a.get('p_date_str', '')) if a.get('p_date_str') else (str(a.get('due_date', '')) if a.get('due_date') else None),
                    'status': a.get('status', 'NOT_STARTED'),
                }
                for a in enriched_activities
                if a.get('status') not in ['COMPLETED', 'RESOLVED']
            ]
            execution_context = _find_execution_context(open_items_for_context, reference_date=today)

            tracker_items = []
            out_of_scope_activities = []
            in_scope_activities = []

            for item in enriched_activities:
                if item["status"] in ["COMPLETED", "RESOLVED"]:
                    continue
                if not item["should_create_risk"]:
                    if not item["is_scope_creep"]:
                        in_scope_activities.append({
                            "activity": item["canonical_title"],
                            "classification": "IN_SCOPE",
                            "deliverable": item["canonical_title"],
                            "confidence": 100,
                        })
                    continue

                cascade = item.get("blocked_work_count", 0)
                b_impact = "CRITICAL" if cascade >= 4 else "HIGH" if cascade >= 2 else "MEDIUM" if cascade == 1 else "LOW"

                score_result = RiskScoringEngine.calculate(
                    status=item["status"],
                    blocked_by=item["blocked_by"],
                    earliest_root_cause=item.get("is_root_cause", False),
                    cascade_depth=item.get("cascade_depth", 0),
                    blocked_work_count=item.get("blocked_work_count", 0),
                    execution_unlock_count=item.get("execution_unlock_count", 0),
                    critical_chain=item.get("critical_chain", False),
                    dependency_source=item.get("dependency_source", "ENGINEERING"),
                    days_overdue=item.get("days_overdue", 0),
                    days_until_due=item.get("days_until_due", 9999),
                    is_scope_creep=item.get("is_scope_creep", False),
                    confidence=item.get("llm_confidence", 1.0),
                    business_impact=b_impact,
                    params=risk_params,
                    impact_matrix=impact_matrix,
                    item_name=item["canonical_title"],
                    category=item["risk_cat"],
                    immediate_unlocks=item.get("immediate_unlocks", []),
                    future_unlocks=item.get("future_unlocks", []),
                    next_milestone_name=item.get("next_milestone_name", None),
                    next_milestone_date=item.get("next_milestone_date", None),
                    days_to_next_milestone=item.get("days_to_next_milestone", None),
                    critical_path=item.get("critical_path", False),
                    distance_to_next_executable=item.get("distance_to_next_executable", 999),
                    dependency_owner=item.get("dependency_owner", "Internal"),
                    graph_role=item.get("graph_role", "ISOLATED"),
                    due_date=item.get("due_date"),
                    cascade_count=item.get("cascade_count", 0),
                    execution_context=execution_context,
                    execution_status=item.get("execution_status", item.get("status", "NOT_STARTED")),
                    band_config=band_config,
                    progress_percent=item.get("progress", 0),
                    risk_params=risk_params,
                )

                exec_prio = score_result["execution_priority"]
                risk_sev = score_result["risk_severity"]
                breakdown = score_result["score_breakdown"]
                severity = score_result.get("severity", "MEDIUM")
                full_reasoning = item.get("reasoning") or f"Activity: {item['canonical_title']}"

                queue_order = 999
                m_id_for_metrics = item.get("m_id")
                if m_id_for_metrics in execution_queue_order:
                    queue_order = execution_queue_order.index(m_id_for_metrics)

                if item["is_scope_creep"]:
                    out_of_scope_activities.append({
                        "activity": item["canonical_title"],
                        "entity_type": item["entity_type"],
                        "classification": "OUT_OF_SCOPE" if severity in ["HIGH", "CRITICAL"] else "POSSIBLE_SCOPE_CREEP",
                        "reason": full_reasoning,
                        "similar_deliverable": item["canonical_title"],
                        "confidence": 100,
                        "risk_score": risk_sev,
                        "risk_level": severity,
                        "category": item["risk_cat"],
                        "current_status": item["status"],
                        "progress": item["progress"],
                        "is_root_cause": item["is_root_cause"],
                        "cascade_count": item["cascade_count"],
                        "blockers": item["blocked_by"],
                        "immediate_unlocks": item.get("immediate_unlocks", []),
                        "future_unlocks": item.get("future_unlocks", []),
                        "longest_path": item.get("longest_path", []),
                        "score_breakdown": breakdown,
                        "execution_priority": exec_prio,
                        "mom_evidence": item["evidence"],
                        "original_contract_sentence": item.get("original_contract_sentence", ""),
                        "owner": item.get("owner", "Customer"),
                        "dependency_owner": item.get("dependency_owner", "Customer"),
                    })
                else:
                    raw_exec_status = item.get("execution_status", item.get("status", "NOT_STARTED"))
                    readiness = item.get("readiness_status", "")
                    final_exec_status = readiness if readiness in ("BLOCKED_UNRESOLVED_DEPENDENCY", "WAITING_ON_EXTERNAL") else raw_exec_status

                    tracker_items.append({
                        "deliverable": item["canonical_title"],
                        "entity_type": item["entity_type"],
                        "expected_date": str(item["p_date_str"]) if item["p_date_str"] else "Unknown",
                        "execution_status": final_exec_status,
                        "current_status": final_exec_status,
                        "risk_status": "OPEN",
                        "progress": item["progress"],
                        "delay_days": item["days_overdue"],
                        "blockers": item["blocked_by"],
                        "confidence": item["llm_confidence"],
                        "execution_priority_score": exec_prio,
                        "risk_severity_score": risk_sev,
                        "dependency_status": item["risk_cat"],
                        "category": item["risk_cat"],
                        "graph_role": item.get("graph_role", "DOWNSTREAM_ACTIVITY"),
                        "canonical_id": item.get("_canonical_id", ""),
                        "risk_source": "DERIVED" if item["risk_cat"] in ["EXECUTION_BLOCKER", "ROOT_CAUSE", "TECHNICAL_DEPENDENCY"] else "OBSERVED",
                        "is_root_cause": item["is_root_cause"],
                        "m_id": item.get("m_id"),
                        "cascade_count": item["cascade_count"],
                        "days_overdue": item["days_overdue"],
                        "days_until_due": item["days_until_due"],
                        "risk": severity,
                        "risk_score": risk_sev,
                        "reasoning": full_reasoning,
                        "direct_blocking_names": item.get("direct_blocking_names", []),
                        "immediate_unlocks": item["immediate_unlocks"],
                        "future_unlocks": item["future_unlocks"],
                        "score_breakdown": breakdown,
                        "execution_priority": exec_prio,
                        "mom_evidence": item["evidence"],
                        "original_contract_sentence": item.get("original_contract_sentence", ""),
                        "recommended_action": item.get("recommended_action") or RiskEvaluationAgent._pm_decision(
                            priority=exec_prio,
                            owner=item.get("dependency_owner", item.get("owner", "Internal")),
                            is_root_cause=item.get("is_root_cause", False),
                            longest_path=item.get("longest_path", []),
                            risk_severity=risk_sev,
                            days_until_due=item.get("days_until_due", 9999),
                            cascade_count=item.get("cascade_count", 0)
                        ),
                        "business_phase": item.get("business_phase"),
                        "queue_order": queue_order,
                        "longest_path": item.get("longest_path", []),
                        "dependency_owner": item.get("dependency_owner"),
                        "owner": item.get("owner", "Internal"),
                    })

            # Deduplication helper
            def _dedup_items(items_list, key_field):
                merged = {}
                for it in items_list:
                    k = _normalize(it[key_field])
                    if k not in merged or it.get('risk_score', 0) > merged[k].get('risk_score', 0):
                        merged[k] = it
                return list(merged.values())

            out_of_scope_activities = _dedup_items(out_of_scope_activities, "activity")
            tracker_items = _dedup_items(tracker_items, "deliverable")

            # Parent > Child priority constraint enforcement
            item_by_name = {_normalize(ti.get("deliverable", "")): ti for ti in tracker_items}
            for ti in tracker_items:
                parent_score = ti.get("execution_priority_score", 0)
                for blocked_name in ti.get("direct_blocking_names", []):
                    child = item_by_name.get(_normalize(blocked_name))
                    if child and parent_score <= child.get("execution_priority_score", 0):
                        new_score = min(child.get("execution_priority_score", 0) + 1, 100)
                        ti["execution_priority_score"] = new_score
                        ti["execution_priority"] = new_score
                        parent_score = new_score

            timeline_deliverables = RiskRankingEngine.rank_risks(tracker_items, category_priorities)
            for rank_idx, it in enumerate(timeline_deliverables):
                it["priority_order"] = rank_idx + 1
                it["action_priority_score"] = it.get("execution_priority_score", 0)

            state['tracker_items'] = timeline_deliverables
            state['out_of_scope_activities'] = out_of_scope_activities
            state['in_scope_activities'] = in_scope_activities
            state['milestone_status_map'] = milestone_status_map

            if state.get('emit'):
                state['emit']("Calculating Execution Priorities", 75)

        except Exception as e:
            state['pipeline_error'] = f"node_risk_scoring_and_dag: {e}"
            agent_logger.error(f"[Graph] ERROR in node_risk_scoring_and_dag: {e}", exc_info=True)
            print(f"  [Graph] ERROR in node_risk_scoring_and_dag: {traceback.format_exc()}")
        return state


# ── NODE 9: Executive aggregation — LLM CALL #4 ────────────────────────────────
def node_executive_aggregation(state: EvaluationState) -> EvaluationState:
    """
    Synthesizes project executive summary via RiskAggregationOutput structured chain.
    """
    with telemetry.span("node_executive_aggregation", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        try:
            from core.prompts import get_risk_aggregation_prompt
            from services.llm_service import LLMService
            from agents.llm_schemas import RiskAggregationOutput
            from agents.risk_evaluation_agent import _extract_progress_pct, _count_resolved_in_run

            db_cursor = state['db_cursor']
            project_id = state['project_id']
            document_id = state['document_id']
            in_scope_activities = state.get('in_scope_activities') or []
            out_of_scope_activities = state.get('out_of_scope_activities') or []
            timeline_deliverables = state.get('tracker_items') or []

            milestone_pct = _extract_progress_pct(state.get("milestone_progress_block") or "")
            step2a_resolved_count = len(state.get("resolved_items") or [])
            resolved_count = max(
                _count_resolved_in_run(db_cursor, project_id, document_id),
                step2a_resolved_count
            )

            aggregation_prompt = get_risk_aggregation_prompt(
                in_scope_count=len(in_scope_activities),
                deterministic_count=0,
                out_of_scope_activities=out_of_scope_activities,
                timeline_deliverables=timeline_deliverables,
                milestone_progress_pct=milestone_pct,
                resolved_in_this_run=resolved_count
            )

            try:
                structured_agg = LLMService.generate_structured(aggregation_prompt, RiskAggregationOutput)
                if isinstance(structured_agg, RiskAggregationOutput):
                    final_assessment = structured_agg.model_dump(by_alias=True)
                elif isinstance(structured_agg, dict):
                    final_assessment = structured_agg
                else:
                    final_assessment = LLMService.generate_json(aggregation_prompt)
            except Exception as agg_err:
                print(f"Warning: Risk aggregation LLM call failed ({agg_err}). Using deterministic fallback.")
                max_score = max([it.get('risk_score', 0) for it in out_of_scope_activities + timeline_deliverables] or [0])
                overall_risk_lvl = "HIGH" if max_score >= 70 else "MEDIUM" if max_score >= 40 else "LOW"
                final_assessment = {
                    "overallRisk": overall_risk_lvl,
                    "riskScore": max_score,
                    "summary": f"Identified {len(out_of_scope_activities)} potential scope deviations and {len(timeline_deliverables)} timeline deliverable items.",
                    "recommendations": ["Review detected items against engagement baseline."],
                    "project_executive_summary": {
                        "status": "At Risk" if max_score >= 40 else "On Track",
                        "tracked_items": len(out_of_scope_activities) + len(timeline_deliverables),
                        "progress_percent": milestone_pct,
                        "resolved_items": resolved_count
                    }
                }

            sub_agent_results = {
                "in_scope": {"activities": in_scope_activities},
                "out_of_scope": {"activities": out_of_scope_activities},
                "timeline": {"deliverables": timeline_deliverables},
                "highestActionPriority": final_assessment.get("highestActionPriority"),
                "project_executive_summary": final_assessment.get("project_executive_summary")
            }

            state['final_assessment'] = final_assessment
            state['sub_agent_results'] = sub_agent_results

            if state.get('emit'):
                state['emit']("Calculating Risk Score", 85)

        except Exception as e:
            state['pipeline_error'] = f"node_executive_aggregation: {e}"
            agent_logger.error(f"[Graph] ERROR in node_executive_aggregation: {e}", exc_info=True)
            print(f"  [Graph] ERROR in node_executive_aggregation: {traceback.format_exc()}")
        return state


# ── NODE 10: Persist tracker items — Deterministic DB transaction ──────────────
def node_persist_tracker_items(state: EvaluationState) -> EvaluationState:
    """
    Persists evaluation record, deliverable progress, tracker items (OOS & timeline),
    suggested resolutions, syncs milestones/scope items, and triggers leading indicators.
    """
    with telemetry.span("node_persist_tracker_items", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        try:
            from services.risk_config_service import RiskConfigurationService
            from repositories.baseline_repository import BaselineRepository
            from agents.tracker_audit_agent import TrackerAuditAgent
            from agents.alerting_agent import AlertingAgent
            from services.risk_lifecycle_service import RiskLifecycleService
            from services.leading_indicator_engine import LeadingIndicatorEngine
            from agents.risk_evaluation_agent import (
                _resolve_to_specific_occurrence,
                _requires_escalation,
                _normalize_owner,
                _is_planning_or_no_action,
            )

            db_cursor = state['db_cursor']
            project_id = state['project_id']
            document_id = state['document_id']
            document_text = state['document_text']
            document_date = state.get('document_date')
            final_assessment = state.get('final_assessment') or {}
            sub_agent_results = state.get('sub_agent_results') or {}
            out_of_scope_activities = state.get('out_of_scope_activities') or []
            tracker_items = state.get('tracker_items') or []
            resolved_items = state.get('resolved_items') or []
            pending_progress_records = state.get('pending_progress_records') or []
            activity_map = state.get('activity_map') or {}
            alert_rules = state.get('alert_rules') or {}
            stakeholders = state.get('stakeholders') or []
            milestone_status_map = state.get('milestone_status_map') or {}
            activities_with_contexts = state.get('activities_with_contexts') or []

            overall_risk = final_assessment.get("overallRisk", "LOW")
            risk_score = final_assessment.get("riskScore", 0)
            summary = final_assessment.get("summary", "")
            recommendations = final_assessment.get("recommendations", [])
            highest_action_priority = final_assessment.get("highestActionPriority")

            # 1. Insert evaluation record
            insert_eval_sql = """
                INSERT INTO risk_evaluations
                (project_id, document_id, overall_risk_score, overall_risk_level, summary, recommendations, sub_agent_results)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """
            db_cursor.execute(insert_eval_sql, (
                project_id, document_id, risk_score, overall_risk, summary,
                json.dumps(recommendations), json.dumps(sub_agent_results)
            ))
            risk_eval_id = db_cursor.lastrowid

            # Determine baseline version
            db_cursor.execute(
                "SELECT version FROM scope_baselines WHERE project_id = %s AND status = 'APPROVED' ORDER BY id DESC LIMIT 1",
                (project_id,)
            )
            bv_row = db_cursor.fetchone()
            baseline_version = bv_row["version"] if bv_row and "version" in bv_row else 1

            # 2. Insert deliverable progress records
            for pr in pending_progress_records:
                try:
                    raw_scope_item_id = pr.get("scope_item_id")
                    final_scope_item_id = raw_scope_item_id
                    if raw_scope_item_id:
                        db_cursor.execute("SELECT * FROM scope_items WHERE id = %s", (raw_scope_item_id,))
                        matched_si = db_cursor.fetchone()
                        if matched_si:
                            matched_si_dict = matched_si if isinstance(matched_si, dict) else dict(matched_si)
                            pr_name = (pr.get("name") or pr.get("title") or "").lower()
                            matching_resolved = next(
                                (ri for ri in (resolved_items or []) if (ri.get("name") or "").lower() in pr_name or pr_name in (ri.get("name") or "").lower()),
                                {}
                            )
                            target_item = _resolve_to_specific_occurrence(
                                db_cursor=db_cursor,
                                matched_scope_item=matched_si_dict,
                                resolved_item=matching_resolved,
                                document_date=document_date,
                                evidence_text=pr.get("evidence_text") or pr.get("execution_summary") or "",
                            )
                            final_scope_item_id = target_item.get("id", raw_scope_item_id)

                    BaselineRepository.insert_deliverable_progress(
                        db=db_cursor._connection,
                        project_id=project_id,
                        scope_item_id=final_scope_item_id,
                        source_document_id=document_id,
                        risk_evaluation_id=risk_eval_id,
                        baseline_version=baseline_version,
                        status_code=pr.get("progress_status", "UNKNOWN"),
                        progress_percentage=pr.get("progress_percentage"),
                        execution_summary=pr.get("execution_summary", ""),
                        dependencies=pr.get("dependencies", []),
                        resolved_items=resolved_items,
                        confidence=pr.get("confidence", 1.0),
                        evidence_text=pr.get("evidence_text", "")
                    )
                except Exception as e:
                    print(f"  [Graph:Persist] Warning: Could not persist deliverable progress record: {e}")

            visibility_threshold = RiskConfigurationService.get_visibility_threshold()

            # 3. Persist Out-of-Scope risks
            for oos_item in out_of_scope_activities:
                oos_name = oos_item.get('activity', 'Unknown')
                card_title = oos_name
                oos_name_clean = oos_name.lower().strip()
                ref_id = None
                for name, act_id in activity_map.items():
                    if name in oos_name_clean or oos_name_clean in name:
                        ref_id = act_id
                        break

                item_risk_score = oos_item.get('risk_score', 50)
                item_risk_level = oos_item.get('risk_level', 'MEDIUM')
                confidence_val = oos_item.get('confidence', 70) / 100.0
                full_reasoning = oos_item.get('reason', f'Activity: {oos_name}')
                is_resolved = (item_risk_score == 0) or (oos_item.get('current_status') in ['COMPLETED', 'RESOLVED'])
                target_status = 'RESOLVED' if (is_resolved or item_risk_score < visibility_threshold) else 'OPEN'

                requires_esc = _requires_escalation(
                    risk_level=item_risk_level,
                    risk_severity=item_risk_score,
                    graph_role="SCOPE_CREEP",
                    execution_status=oos_item.get('execution_status', oos_item.get('current_status', 'OPEN')),
                    is_scope_creep=True
                )
                norm_owner = _normalize_owner(oos_item.get("owner"), is_out_of_scope=True, entity_type='SCOPE_CREEP')

                TrackerAuditAgent.persist_tracker_item(
                    db_cursor, project_id, document_id, 'ACTIVITY',
                    True, item_risk_score, item_risk_level, 'SCOPE_CREEP',
                    confidence_val, full_reasoning, requires_esc,
                    title=card_title, reference_id=ref_id,
                    status=target_status,
                    execution_priority_score=random.randint(1, 9),
                    risk_severity_score=item_risk_score,
                    owner=norm_owner,
                    graph_role="SCOPE_CREEP",
                    risk_status="RESOLVED" if target_status == "RESOLVED" else "OPEN"
                )

                oos_alert_rule = alert_rules.get(item_risk_level, {})
                if oos_alert_rule.get('send_email') and item_risk_score >= oos_alert_rule.get('min_score_threshold', 70):
                    AlertingAgent.dispatch_alert(
                        project_id, f"Scope Creep Risk: {card_title}",
                        full_reasoning, stakeholders, db_cursor=db_cursor,
                        is_out_of_scope=True, risk_score=item_risk_score, requires_hitl=True
                    )

            # 4. Persist Timeline Deliverable risks
            for deliv in tracker_items:
                deliv_name = deliv.get('deliverable', 'Unknown')
                card_title = deliv_name

                if _is_planning_or_no_action(
                    card_title,
                    deliv.get('mom_evidence') or deliv.get('reasoning', ''),
                    status=deliv.get('execution_status', deliv.get('current_status', '')),
                    blockers=deliv.get('blockers', [])
                ) and deliv.get('risk_score', 0) == 0 and not deliv.get('is_scope_creep'):
                    continue

                deliv_name_clean = deliv_name.lower().strip()
                ref_id = None
                for name, act_id in activity_map.items():
                    if name in deliv_name_clean or deliv_name_clean in name:
                        ref_id = act_id
                        break

                item_risk_score = deliv.get('risk_score', 40)
                item_risk_level = deliv.get('risk', 'MEDIUM')
                full_reasoning = deliv.get('reasoning', f"Deliverable: {deliv_name}")
                actual_risk_cat = deliv.get('dependency_status', 'DELAY')

                raw_entity_type = deliv.get('entity_type', 'ACTIVITY').upper()
                if raw_entity_type == 'MILESTONE':
                    item_type = 'ACTIVITY'
                elif raw_entity_type in ['SCOPE_REQUEST', 'SCOPE_CREEP', 'CHANGE_REQUEST']:
                    item_type = 'NEW_REQUEST'
                elif raw_entity_type == 'DEPENDENCY':
                    item_type = 'BLOCKER' if actual_risk_cat in ['WAITING_DEPENDENCY', 'EXECUTION_BLOCKER', 'ROOT_CAUSE_BLOCKER'] else 'ACTIVITY'
                elif raw_entity_type in ['ACTION_ITEM', 'DECISION', 'RISK_MENTIONED']:
                    item_type = raw_entity_type
                else:
                    item_type = 'ACTIVITY'

                is_resolved = (item_risk_score == 0) or (actual_risk_cat == 'RESOLVED') or (deliv.get('current_status') == 'COMPLETED')
                target_status = 'RESOLVED' if is_resolved else 'OPEN'

                requires_esc = _requires_escalation(
                    risk_level=item_risk_level,
                    risk_severity=deliv.get('risk_severity_score', item_risk_score),
                    graph_role=deliv.get('graph_role', 'ISOLATED'),
                    execution_status=deliv.get('execution_status', deliv.get('current_status', '')),
                    is_scope_creep=deliv.get('is_scope_creep', False)
                )

                norm_owner = _normalize_owner(
                    deliv.get("owner") or deliv.get("dependency_owner"),
                    is_out_of_scope=deliv.get('is_scope_creep', False),
                    entity_type=deliv.get('entity_type', '')
                )

                TrackerAuditAgent.persist_tracker_item(
                    db_cursor, project_id, document_id, item_type,
                    False, item_risk_score, item_risk_level, actual_risk_cat,
                    1.0, full_reasoning, requires_esc,
                    title=card_title, reference_id=ref_id,
                    priority_order=deliv.get('priority_order'),
                    status=target_status,
                    risk_source=deliv.get('risk_source', 'OBSERVED'),
                    recommended_action=deliv.get('recommended_action'),
                    execution_priority_score=deliv.get('execution_priority',
                        deliv.get('execution_priority_score',
                        deliv.get('action_priority_score', 0))),
                    execution_status=deliv.get('execution_status', deliv.get('current_status')),
                    risk_status=deliv.get('risk_status', 'OPEN'),
                    graph_role=deliv.get('graph_role', 'DOWNSTREAM_ACTIVITY'),
                    canonical_id=deliv.get('canonical_id', ''),
                    risk_severity_score=deliv.get('risk_severity_score',
                        deliv.get('risk_score', item_risk_score)),
                    owner=norm_owner,
                )

                if not is_resolved:
                    delay_alert_rule = alert_rules.get(item_risk_level, {})
                    if delay_alert_rule.get('send_email') and item_risk_score >= delay_alert_rule.get('min_score_threshold', 70):
                        AlertingAgent.dispatch_alert(
                            project_id, f"Delay Risk: {card_title}",
                            full_reasoning, stakeholders, db_cursor=db_cursor,
                            is_out_of_scope=False, risk_score=item_risk_score, requires_hitl=(item_risk_score >= 80)
                        )

            # 5. Risk resolution suggestions & milestone completions
            for resolved in resolved_items:
                res_name = resolved.get("name", "")
                res_evidence = resolved.get("resolution_evidence", "No evidence provided")
                res_confidence = resolved.get("confidence", 0)
                conf_val = (res_confidence * 100) if (isinstance(res_confidence, (int, float)) and res_confidence <= 1.0) else float(res_confidence or 0)
                if conf_val >= 80:
                    TrackerAuditAgent.suggest_resolution(
                        db_cursor, project_id, document_id,
                        title=res_name,
                        reason=f"LLM identified this as resolved with {conf_val:.0f}% confidence.",
                        evidence=res_evidence,
                        suggestion_source="LLMConfidence"
                    )

            completed_milestone_ids = [m_id for m_id, m_status in milestone_status_map.items() if m_status == "COMPLETED"]
            if completed_milestone_ids:
                format_strings = ','.join(['%s'] * len(completed_milestone_ids))
                db_cursor.execute(f"""
                    SELECT id, title, risk_category FROM tracker_items 
                    WHERE project_id = %s 
                    AND status = 'OPEN' 
                    AND reference_id IN ({format_strings})
                    AND risk_category IN ('ROOT_CAUSE', 'EXECUTION_BLOCKER', 'TECHNICAL_DEPENDENCY')
                """, (project_id, *completed_milestone_ids))
                completed_risks = db_cursor.fetchall() or []
                for r in completed_risks:
                    r_title = r['title'] if isinstance(r, dict) else r[1]
                    TrackerAuditAgent.persist_tracker_item(
                        db_cursor, project_id, document_id, 'ACTIVITY',
                        False, 0, 'LOW', 'RESOLVED',
                        1.0, "Execution milestone completed.", False,
                        title=r_title, reference_id=None,
                        status='RESOLVED', resolve_only=True
                    )

            # 6. Synchronize scope_items completion from MoM
            try:
                from core.helpers import is_title_match as _is_title_match
                from core.baseline_config import extract_months_from_text as _extract_months

                def _match_resolution_to_scope_item(resolved_item: dict, si: dict) -> bool:
                    res_name = resolved_item.get("name", "")
                    res_ev = resolved_item.get("resolution_evidence", "")
                    si_name = si["name"] if isinstance(si, dict) else si[1]
                    si_rec = bool(si.get("is_recurring") if isinstance(si, dict) else (si[3] if len(si) > 3 else False))
                    si_pid = si.get("parent_scope_item_id") if isinstance(si, dict) else (si[4] if len(si) > 4 else None)
                    si_dl = (si.get("deadline") or si.get("estimated_deadline")) if isinstance(si, dict) else (si[5] or (si[6] if len(si) > 6 else None))

                    if si_rec and si_pid is not None:
                        si_base = re.sub(r'\s*[—\-–]\s*[A-Za-z]{3,9}\s*\d{4}.*$', '', si_name).strip()
                        if not (_is_title_match(res_name, si_name) or _is_title_match(res_name, si_base)):
                            return False
                        occ_months = set()
                        if si_dl:
                            try:
                                d = si_dl if isinstance(si_dl, (date_type, datetime)) else datetime.strptime(str(si_dl)[:10], '%Y-%m-%d').date()
                                occ_months.add(d.month)
                            except Exception:
                                pass
                        occ_months |= _extract_months(si_name)
                        res_months = _extract_months(res_name) | _extract_months(res_ev)
                        if res_months:
                            return bool(occ_months & res_months)
                        return False

                    if si_rec and si_pid is None:
                        return False

                    return _is_title_match(res_name, si_name)

                db_cursor.execute(
                    "SELECT id, name, completion_status, is_recurring, parent_scope_item_id, deadline, estimated_deadline FROM scope_items WHERE project_id = %s",
                    (project_id,)
                )
                current_scope_items = db_cursor.fetchall() or []
                for resolved in resolved_items:
                    for si in current_scope_items:
                        si_id = si["id"] if isinstance(si, dict) else si[0]
                        si_status = si["completion_status"] if isinstance(si, dict) else si[2]
                        if si_status != 'COMPLETED' and _match_resolution_to_scope_item(resolved, si):
                            db_cursor.execute("UPDATE scope_items SET completion_status = 'COMPLETED' WHERE id = %s", (si_id,))

                # Prerequisite auto-resolution
                for si in current_scope_items:
                    si_id = si["id"] if isinstance(si, dict) else si[0]
                    si_status = si["completion_status"] if isinstance(si, dict) else si[2]
                    is_completed_now = (si_status == 'COMPLETED') or any(_match_resolution_to_scope_item(resolved, si) for resolved in resolved_items)
                    if is_completed_now:
                        db_cursor.execute(
                            "SELECT dependencies FROM deliverable_progress WHERE scope_item_id = %s ORDER BY id DESC LIMIT 1",
                            (si_id,)
                        )
                        dep_row = db_cursor.fetchone()
                        raw_deps = dep_row["dependencies"] if isinstance(dep_row, dict) else (dep_row[0] if dep_row else None)
                        if raw_deps:
                            try:
                                deps_list = json.loads(raw_deps) if isinstance(raw_deps, str) else (raw_deps or [])
                                for d in deps_list:
                                    d_name = d.get("name") if isinstance(d, dict) else str(d)
                                    if d_name:
                                        TrackerAuditAgent.persist_tracker_item(
                                            db_cursor, project_id, document_id, 'ACTIVITY',
                                            False, 0, 'LOW', 'RESOLVED',
                                            1.0, f"Prerequisite fulfilled: {d.get('evidence', 'Prerequisite fulfilled.') if isinstance(d, dict) else 'Prerequisite fulfilled.'}",
                                            False,
                                            title=d_name, reference_id=None,
                                            status='RESOLVED', resolve_only=True
                                        )
                            except Exception:
                                pass
            except Exception as e:
                print(f"  [Graph:Persist] Warning: Failed to sync scope_items completion from MoM: {e}")

            # 7. Recalculate graph and lifecycle
            try:
                RiskLifecycleService.rebuild_graph_and_recalculate(db_cursor, project_id, None)
            except Exception as e:
                print(f"  [Graph:Persist] Warning: Auto-recalc failed: {e}")

            # 8. Leading-Indicator Alert Engine
            leading_results = {}
            try:
                leading_results = LeadingIndicatorEngine.evaluate(
                    project_id=project_id,
                    document_id=document_id,
                    document_text=document_text,
                    document_date=document_date,
                    db_cursor=db_cursor,
                    extracted_activities=activities_with_contexts,
                    stakeholders=stakeholders,
                )
            except Exception as li_err:
                print(f"  [Graph:Persist] Warning: Leading indicator evaluation failed: {li_err}")

            if state.get('emit'):
                state['emit']("Persisting Tracker Items", 90)

            state['final_result'] = {
                "overallRisk": overall_risk,
                "riskScore": risk_score,
                "summary": summary,
                "highestActionPriority": highest_action_priority,
                "recommendations": recommendations,
                "subAgentResults": sub_agent_results,
                "leadingIndicators": leading_results,
            }

        except Exception as e:
            state['pipeline_error'] = f"node_persist_tracker_items: {e}"
            agent_logger.error(f"[Graph] ERROR in node_persist_tracker_items: {e}", exc_info=True)
            print(f"  [Graph] ERROR in node_persist_tracker_items: {traceback.format_exc()}")
        return state


# ── NODE 12: Lifecycle assessment — post-evaluation lifecycle engine ───────────
def node_lifecycle_assessment(state: EvaluationState) -> EvaluationState:
    """
    Node 12: Risk Assessment Lifecycle Engine.
    Executes post-evaluation lifecycle hooks (RiskLifecycleService.process_report_risk_assessment)
    to update project health trends, status histories, and emit completion.
    """
    with telemetry.span("node_lifecycle_assessment", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        try:
            from services.risk_lifecycle_service import RiskLifecycleService

            project_id = state.get('project_id')
            document_id = state.get('document_id')
            db_cursor = state.get('db_cursor')
            text = state.get('document_text', '')
            extraction_result = state.get('extraction_result') or {}

            d_name = f"Document_{document_id}"
            d_type = "STATUS_REPORT"

            if db_cursor and document_id:
                try:
                    db_cursor.execute("SELECT document_name, document_type FROM documents WHERE id = %s", (document_id,))
                    doc_row = db_cursor.fetchone()
                    if doc_row:
                        d_name = doc_row.get("document_name") if isinstance(doc_row, dict) else (doc_row[0] if doc_row else d_name)
                        d_type = doc_row.get("document_type") if isinstance(doc_row, dict) else (doc_row[1] if doc_row else d_type)
                except Exception as d_err:
                    agent_logger.warning(f"[Graph] Could not fetch doc metadata for lifecycle: {d_err}")

            if project_id and document_id:
                try:
                    RiskLifecycleService.process_report_risk_assessment(
                        project_id=project_id,
                        document_id=document_id,
                        doc_name=d_name,
                        doc_type=d_type,
                        report_text=text,
                        extractions=extraction_result,
                    )
                except Exception as lc_err:
                    agent_logger.warning(f"[Graph] RiskLifecycleService assessment non-blocking warning: {lc_err}")

            if state.get('emit'):
                state['emit']("Pipeline Complete", 100)

        except Exception as e:
            agent_logger.warning(f"[Graph] Non-blocking node_lifecycle_assessment warning: {e}")
        return state


# ── ROUTING FUNCTIONS ──────────────────────────────────────────────────────────

def route_after_validate_order(state: EvaluationState) -> str:
    """Skip to END if document is stale or error occurred, otherwise load baseline."""
    if state.get('is_stale_document') or state.get('pipeline_error'):
        return END
    return 'load_baseline'


def route_after_extraction(state: EvaluationState) -> str:
    """Skip to END if extraction failed, otherwise classify PMO activities."""
    if state.get('pipeline_error'):
        return END
    return 'classify_pmo_activities'


def route_after_closure_detection(state: EvaluationState) -> str:
    """
    Project closed  → handle_closure    → END
    Normal document → context_and_match → batch_risk_evaluation ...
    Error           → END
    """
    if state.get('pipeline_error'):
        return END
    if state.get('is_project_closed'):
        return 'handle_closure'
    return 'context_and_match'


# ── BUILD THE GRAPH ────────────────────────────────────────────────────────────

def build_evaluation_graph():
    """
    Builds and compiles the unified 13-node evaluation graph.
    Call once at module load; reuse the compiled graph singleton for every document.

    Graph topology:
      START -> validate_order
        |-- [is_stale_document == True]  -> END
        +-- [is_stale_document == False] -> load_baseline -> extract_activities
                                         -> classify_pmo_activities -> detect_closure
          |-- [is_project_closed == True]  -> handle_closure -> END
          |-- [is_project_closed == False] -> context_and_match -> batch_risk_evaluation
                                           -> deliverable_progress -> risk_scoring_and_dag
                                           -> executive_aggregation -> persist_tracker_items
                                           -> lifecycle_assessment -> END
          +-- [error]                      -> END
    """
    graph = StateGraph(EvaluationState)

    graph.add_node('validate_order',          node_validate_order)
    graph.add_node('load_baseline',           node_load_baseline)
    graph.add_node('extract_activities',      node_extract_activities)
    graph.add_node('classify_pmo_activities', node_classify_pmo_activities)
    graph.add_node('detect_closure',          node_detect_closure)
    graph.add_node('handle_closure',          node_handle_closure)
    graph.add_node('context_and_match',       node_context_and_match)
    graph.add_node('batch_risk_evaluation',   node_batch_risk_evaluation)
    graph.add_node('deliverable_progress',    node_deliverable_progress)
    graph.add_node('risk_scoring_and_dag',    node_risk_scoring_and_dag)
    graph.add_node('executive_aggregation',   node_executive_aggregation)
    graph.add_node('persist_tracker_items',   node_persist_tracker_items)
    graph.add_node('lifecycle_assessment',    node_lifecycle_assessment)

    graph.set_entry_point('validate_order')

    graph.add_conditional_edges(
        'validate_order',
        route_after_validate_order,
        {END: END, 'load_baseline': 'load_baseline'},
    )

    graph.add_edge('load_baseline', 'extract_activities')

    graph.add_conditional_edges(
        'extract_activities',
        route_after_extraction,
        {END: END, 'classify_pmo_activities': 'classify_pmo_activities'},
    )

    graph.add_edge('classify_pmo_activities', 'detect_closure')

    graph.add_conditional_edges(
        'detect_closure',
        route_after_closure_detection,
        {
            'handle_closure':    'handle_closure',
            'context_and_match': 'context_and_match',
            END: END,
        },
    )

    graph.add_edge('handle_closure', END)

    graph.add_edge('context_and_match',     'batch_risk_evaluation')
    graph.add_edge('batch_risk_evaluation', 'deliverable_progress')
    graph.add_edge('deliverable_progress',  'risk_scoring_and_dag')
    graph.add_edge('risk_scoring_and_dag',  'executive_aggregation')
    graph.add_edge('executive_aggregation', 'persist_tracker_items')
    graph.add_edge('persist_tracker_items', 'lifecycle_assessment')
    graph.add_edge('lifecycle_assessment',  END)

    return graph.compile()


# ── Module-level singleton ─────────────────────────────────────────────────────

_EVALUATION_GRAPH = None


def get_evaluation_graph():
    """Returns the compiled evaluation graph singleton."""
    global _EVALUATION_GRAPH
    if _EVALUATION_GRAPH is None:
        _EVALUATION_GRAPH = build_evaluation_graph()
    return _EVALUATION_GRAPH
