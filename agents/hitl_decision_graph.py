"""
Human-in-the-Loop (HITL) Decision Graph
======================================
Orchestrates an interactive approval checkpoint gate for high-risk scope additions,
scope creep, and critical contract escalations before external client alert emails
are dispatched.

Topology:
  START
    │
    ▼
  evaluate_gate
    │
    ├─► [route_after_gate]
    │     ├── (No HITL needed)    ──► dispatch_automated ──┐
    │     └── (HITL required)     ──► handle_checkpoint    │
    │                                       │              │
    │                              [route_after_checkpoint]│
    │                                 ├── (PENDING) ───────┼──► finalize_trace ──► END
    │                                 ├── (APPROVED) ─────► dispatch_approved ────┤
    │                                 └── (REJECTED) ─────► suppress_alert ───────┘
"""

import datetime
import hashlib
import json
import logging
import operator
import uuid
from typing import TypedDict, Optional, List, Dict, Any, Literal, Annotated
from langgraph.graph import StateGraph, END

from core.database import get_db_connection
from services.alert_service import AlertService
from repositories.document_repository import DocumentRepository

logger = logging.getLogger("hitl_decision_graph")


class HitlDecisionState(TypedDict, total=False):
    project_id: int
    gate_id: str
    item_name: str
    reasoning: str
    risk_score: int
    risk_level: str
    is_out_of_scope: bool
    stakeholders: List[Dict[str, Any]]
    requires_hitl: bool

    # Human-in-the-Loop Decision
    decision: Optional[Literal["APPROVED", "REJECTED"]]
    decided_by: Optional[str]
    decision_comments: Optional[str]
    decided_at: Optional[str]

    # Execution Outcome
    status: Literal["AUTOMATED_DISPATCH", "PENDING_REVIEW", "APPROVED_DISPATCH", "REJECTED_SUPPRESSED", "FAILED"]
    emails_sent: int
    email_subject: Optional[str]
    execution_log: Annotated[List[str], operator.add]
    error: Optional[str]


def ensure_hitl_checkpoint_table(conn) -> None:
    """Ensures the hitl_alert_checkpoints table exists in MySQL."""
    if not conn:
        return
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS hitl_alert_checkpoints (
                id INT AUTO_INCREMENT PRIMARY KEY,
                project_id INT NOT NULL,
                checkpoint_id VARCHAR(64) NOT NULL UNIQUE,
                item_name VARCHAR(255) NOT NULL,
                reasoning TEXT NOT NULL,
                risk_score INT NOT NULL,
                risk_level VARCHAR(30) NOT NULL,
                is_out_of_scope TINYINT NOT NULL DEFAULT 0,
                stakeholders_json TEXT NULL,
                status VARCHAR(40) NOT NULL DEFAULT 'PENDING_REVIEW',
                decision VARCHAR(40) NULL,
                decided_by VARCHAR(100) NULL,
                decision_comments TEXT NULL,
                decided_at TIMESTAMP NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                INDEX idx_project_status (project_id, status)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """)
        conn.commit()
        cur.close()
    except Exception as e:
        logger.warning(f"Error ensuring hitl_alert_checkpoints table: {e}")


def _generate_checkpoint_id(project_id: int, item_name: str) -> str:
    """Generates a stable checkpoint ID for a project and item name."""
    clean_name = item_name.strip().lower()
    raw = f"{project_id}:{clean_name}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def node_evaluate_gate(state: HitlDecisionState) -> Dict[str, Any]:
    """
    Evaluates whether the item requires human review before client alerting.
    High-risk scope additions (out of scope, risk_score >= 70, or explicit flag) trigger the gate.
    """
    logs = list(state.get("execution_log", []))
    project_id = state.get("project_id", 0)
    item_name = state.get("item_name", "Unknown Scope Item")
    risk_score = state.get("risk_score", 0)
    is_out_of_scope = bool(state.get("is_out_of_scope", False))

    gate_id = state.get("gate_id") or _generate_checkpoint_id(project_id, item_name)

    # Trigger HITL if:
    # 1. explicitly requested via requires_hitl
    # 2. is out of scope (scope creep / change request)
    # 3. high or critical risk score (>= 70)
    explicit_flag = state.get("requires_hitl")
    if explicit_flag is not None:
        requires_hitl = bool(explicit_flag)
    else:
        requires_hitl = is_out_of_scope or (risk_score >= 70)

    new_logs = [
        f"Gate Evaluated for '{item_name}': out_of_scope={is_out_of_scope}, "
        f"risk_score={risk_score} -> requires_hitl={requires_hitl} (gate={gate_id})"
    ]

    return {
        "gate_id": gate_id,
        "requires_hitl": requires_hitl,
        "execution_log": new_logs,
    }


def route_after_gate(state: HitlDecisionState) -> str:
    """Routes to automated dispatch if no HITL required, else to checkpoint handler."""
    if not state.get("requires_hitl", False):
        return "dispatch_automated"
    return "handle_checkpoint"


def node_handle_checkpoint(state: HitlDecisionState) -> Dict[str, Any]:
    """
    Manages the persistent checkpoint state in the database.
    If no prior decision exists, creates/stages the PENDING_REVIEW checkpoint and halts email dispatch.
    """
    new_logs = []
    project_id = state.get("project_id", 0)
    checkpoint_id = state.get("gate_id", "")
    item_name = state.get("item_name", "")
    reasoning = state.get("reasoning", "")
    risk_score = state.get("risk_score", 0)
    risk_level = state.get("risk_level", "HIGH")
    is_out_of_scope = 1 if state.get("is_out_of_scope") else 0
    stakeholders = state.get("stakeholders", [])
    stakeholders_json = json.dumps(stakeholders)

    existing_decision = state.get("decision")

    conn = get_db_connection()
    if conn:
        try:
            ensure_hitl_checkpoint_table(conn)
            cur = conn.cursor(dictionary=True)
            # Check if record exists
            cur.execute("""
                SELECT checkpoint_id, status, decision, decided_by, decision_comments, decided_at
                FROM hitl_alert_checkpoints
                WHERE checkpoint_id = %s
            """, (checkpoint_id,))
            row = cur.fetchone()

            if not row:
                # Stage new pending checkpoint
                cur.execute("""
                    INSERT INTO hitl_alert_checkpoints
                    (project_id, checkpoint_id, item_name, reasoning, risk_score, risk_level, is_out_of_scope, stakeholders_json, status)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'PENDING_REVIEW')
                """, (project_id, checkpoint_id, item_name, reasoning, risk_score, risk_level, is_out_of_scope, stakeholders_json))
                conn.commit()
                new_logs.append(f"Checkpoint #{checkpoint_id} staged in DB as PENDING_REVIEW.")
            elif row and not existing_decision and row.get("decision"):
                # Pick up decision recorded in DB
                existing_decision = row["decision"]
                state["decision"] = existing_decision
                state["decided_by"] = row.get("decided_by")
                state["decision_comments"] = row.get("decision_comments")
                new_logs.append(f"Loaded existing decision '{existing_decision}' from DB for checkpoint #{checkpoint_id}.")

            cur.close()
        except Exception as e:
            logger.warning(f"DB error handling checkpoint #{checkpoint_id}: {e}")
            new_logs.append(f"WARNING: DB checkpoint record error: {e}")
        finally:
            try:
                conn.close()
            except Exception:
                pass

    if not existing_decision:
        new_logs.append(f"Item '{item_name}' suspended at checkpoint #{checkpoint_id}. Awaiting human sign-off.")
        return {
            "status": "PENDING_REVIEW",
            "emails_sent": 0,
            "execution_log": new_logs,
        }

    return {
        "decision": existing_decision,
        "execution_log": new_logs,
    }


def route_after_checkpoint(state: HitlDecisionState) -> str:
    """Routes based on human decision."""
    decision = state.get("decision")
    if decision == "APPROVED":
        return "dispatch_approved"
    elif decision == "REJECTED":
        return "suppress_alert"
    # Still pending human input: skip directly to finalize
    return "finalize_trace"


def _build_and_send_alert_email(
    project_id: int,
    item_name: str,
    reasoning: str,
    stakeholders: list,
    signoff_note: Optional[str] = None,
) -> int:
    """Composes and dispatches the alert email to stakeholders."""
    from services.llm_service import LLMService
    from core.prompts import get_alerting_prompt
    from agents.llm_schemas import EmailAlertSchema

    prompt = get_alerting_prompt(project_id, item_name, reasoning)
    try:
        struct_res = LLMService.generate_structured(prompt, EmailAlertSchema)
        response = struct_res.model_dump() if isinstance(struct_res, EmailAlertSchema) else struct_res
    except Exception:
        response = LLMService.generate_json(prompt)

    if not isinstance(response, dict):
        response = {}

    subject = response.get("subject", f"[ACSE ALERT] High Risk Item Detected - Project {project_id}")
    summary = response.get("summary", f"High risk item detected: {item_name}")
    root_cause = response.get("root_cause", "No detailed root cause provided.")
    suggested_fix = response.get("suggested_fix", "Please review this item in the ACSE Tracker.")

    # Deduplicate recipients
    recipients = {}
    for s in stakeholders:
        if s.get("email"):
            recipients[s["email"].strip().lower()] = s

    # Fetch assigned personas from DB
    conn = get_db_connection()
    if conn:
        try:
            cur = conn.cursor(dictionary=True)
            cur.execute("""
                SELECT u.email, u.role
                FROM users u
                JOIN project_users pu ON u.id = pu.user_id
                WHERE pu.project_id = %s
            """, (project_id,))
            for u in cur.fetchall():
                if u.get("email"):
                    recipients[u["email"].strip().lower()] = u
            cur.close()
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    approval_badge = ""
    if signoff_note:
        approval_badge = f"""
        <div style="background-color: #ecfdf5; border: 1px solid #a7f3d0; border-radius: 6px; padding: 12px 16px; margin-bottom: 20px; color: #065f46; font-size: 13px;">
            <strong>✓ Human Review Sign-Off:</strong> {signoff_note}
        </div>
        """

    html_body = f"""
    <div style="font-family: Arial, sans-serif; max-width: 800px; margin: 0 auto; border: 1px solid #e0e0e0; border-radius: 8px;">
        <div style="background-color: #fff0f0; padding: 15px 20px; border-bottom: 1px solid #ffcccc; border-top-left-radius: 8px; border-top-right-radius: 8px;">
            <h2 style="margin: 0; color: #d32f2f; font-size: 18px;">
                🚨 Escalation — Contract Scope Risk Alert
            </h2>
        </div>
        <div style="padding: 20px;">
            {approval_badge}
            <h1 style="margin: 10px 0; font-size: 22px; color: #1e293b;">{item_name}</h1>
            <p style="color: #64748b; font-size: 14px;">Project #{project_id} &middot; Verified Alert</p>
            
            <h3 style="color: #1e293b; margin-bottom: 8px;">Summary</h3>
            <div style="background-color: #f8fafc; padding: 15px; border-radius: 6px; border: 1px solid #e2e8f0; margin-bottom: 20px; color: #334155;">
                {summary}
            </div>

            <h3 style="color: #1e293b; margin-bottom: 8px;">Root Cause</h3>
            <div style="background-color: #f8fafc; padding: 15px; border-radius: 6px; border: 1px solid #e2e8f0; margin-bottom: 20px; color: #334155;">
                {root_cause}
            </div>

            <h3 style="color: #1e293b; margin-bottom: 8px;">Suggested Mitigation</h3>
            <div style="background-color: #f0fdf4; padding: 15px; border-radius: 6px; border: 1px solid #bbf7d0; margin-bottom: 20px; color: #166534;">
                {suggested_fix}
            </div>

            <h3 style="color: #1e293b; margin-bottom: 8px;">Evidence & Contract Citations</h3>
            <div style="background-color: #0f172a; padding: 15px; border-radius: 6px; color: #f8fafc; font-family: monospace; font-size: 13px; margin-bottom: 25px; white-space: pre-wrap;">{reasoning}</div>
        </div>
    </div>
    """

    sent_count = 0
    for email, rec in recipients.items():
        try:
            AlertService.send_email(
                to_email=rec["email"],
                subject=subject,
                body=f"Risk Alert: {item_name}\n\n{summary}\n\n{reasoning}",
                html_body=html_body,
                project_id=project_id,
            )
            sent_count += 1
        except Exception as e:
            logger.error(f"Failed sending alert email to {email}: {e}")

    return sent_count


def node_dispatch_automated(state: HitlDecisionState) -> Dict[str, Any]:
    """Automated dispatch node for low/medium risk items not requiring human sign-off."""
    project_id = state.get("project_id", 0)
    item_name = state.get("item_name", "")
    reasoning = state.get("reasoning", "")
    stakeholders = state.get("stakeholders", [])

    sent = _build_and_send_alert_email(project_id, item_name, reasoning, stakeholders)
    new_logs = [f"Automated alert dispatched to {sent} recipient(s) for '{item_name}'."]

    return {
        "status": "AUTOMATED_DISPATCH",
        "emails_sent": sent,
        "execution_log": new_logs,
    }


def node_dispatch_approved(state: HitlDecisionState) -> Dict[str, Any]:
    """Dispatches approved alert email after human sign-off and records audit trail."""
    project_id = state.get("project_id", 0)
    checkpoint_id = state.get("gate_id", "")
    item_name = state.get("item_name", "")
    reasoning = state.get("reasoning", "")
    stakeholders = state.get("stakeholders", [])
    decided_by = state.get("decided_by", "Engagement Manager")
    comments = state.get("decision_comments", "Approved for client escalation")

    signoff_note = f"Approved by {decided_by} on {datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}. Note: {comments}"
    sent = _build_and_send_alert_email(project_id, item_name, reasoning, stakeholders, signoff_note=signoff_note)

    # Update DB checkpoint record & log audit
    conn = get_db_connection()
    if conn:
        try:
            cur = conn.cursor()
            cur.execute("""
                UPDATE hitl_alert_checkpoints
                SET status = 'APPROVED', decision = 'APPROVED', decided_by = %s, decision_comments = %s, decided_at = NOW()
                WHERE checkpoint_id = %s
            """, (decided_by, comments, checkpoint_id))
            conn.commit()
            cur.close()

            DocumentRepository.log_audit(
                db=conn,
                project_id=project_id,
                agent_name="HitlDecisionGraph",
                action="APPROVE_SCOPE_ALERT",
                entity_type="HITL_CHECKPOINT",
                entity_id=0,
                details_json=json.dumps({
                    "checkpoint_id": checkpoint_id,
                    "item_name": item_name,
                    "decided_by": decided_by,
                    "emails_sent": sent,
                    "comments": comments,
                })
            )
        except Exception as e:
            logger.warning(f"Error updating checkpoint record: {e}")
        finally:
            try:
                conn.close()
            except Exception:
                pass

    new_logs = [f"HITL Approved: Alert dispatched to {sent} recipient(s) by {decided_by}."]
    return {
        "status": "APPROVED_DISPATCH",
        "emails_sent": sent,
        "execution_log": new_logs,
    }


def node_suppress_alert(state: HitlDecisionState) -> Dict[str, Any]:
    """Suppresses alert email dispatch following human rejection and records audit trail."""
    project_id = state.get("project_id", 0)
    checkpoint_id = state.get("gate_id", "")
    item_name = state.get("item_name", "")
    decided_by = state.get("decided_by", "Engagement Manager")
    comments = state.get("decision_comments", "Rejected/suppressed by reviewer")

    # Update DB checkpoint record & log audit
    conn = get_db_connection()
    if conn:
        try:
            cur = conn.cursor()
            cur.execute("""
                UPDATE hitl_alert_checkpoints
                SET status = 'REJECTED', decision = 'REJECTED', decided_by = %s, decision_comments = %s, decided_at = NOW()
                WHERE checkpoint_id = %s
            """, (decided_by, comments, checkpoint_id))
            conn.commit()
            cur.close()

            DocumentRepository.log_audit(
                db=conn,
                project_id=project_id,
                agent_name="HitlDecisionGraph",
                action="SUPPRESS_SCOPE_ALERT",
                entity_type="HITL_CHECKPOINT",
                entity_id=0,
                details_json=json.dumps({
                    "checkpoint_id": checkpoint_id,
                    "item_name": item_name,
                    "decided_by": decided_by,
                    "comments": comments,
                })
            )
        except Exception as e:
            logger.warning(f"Error updating suppressed checkpoint: {e}")
        finally:
            try:
                conn.close()
            except Exception:
                pass

    new_logs = [f"HITL Rejected: Alert email suppressed for '{item_name}' by {decided_by}. Reason: {comments}"]
    return {
        "status": "REJECTED_SUPPRESSED",
        "emails_sent": 0,
        "execution_log": new_logs,
    }


def node_finalize_trace(state: HitlDecisionState) -> Dict[str, Any]:
    """Finalizes execution trace log."""
    status = state.get("status", "PENDING_REVIEW")
    return {"execution_log": [f"HITL Decision flow ended with status: {status}"]}


def build_hitl_decision_graph():
    """Compiles the HitlDecisionGraph."""
    graph = StateGraph(HitlDecisionState)

    graph.add_node("evaluate_gate", node_evaluate_gate)
    graph.add_node("handle_checkpoint", node_handle_checkpoint)
    graph.add_node("dispatch_automated", node_dispatch_automated)
    graph.add_node("dispatch_approved", node_dispatch_approved)
    graph.add_node("suppress_alert", node_suppress_alert)
    graph.add_node("finalize_trace", node_finalize_trace)

    graph.set_entry_point("evaluate_gate")

    graph.add_conditional_edges(
        "evaluate_gate",
        route_after_gate,
        {
            "dispatch_automated": "dispatch_automated",
            "handle_checkpoint": "handle_checkpoint",
        }
    )

    graph.add_conditional_edges(
        "handle_checkpoint",
        route_after_checkpoint,
        {
            "dispatch_approved": "dispatch_approved",
            "suppress_alert": "suppress_alert",
            "finalize_trace": "finalize_trace",
        }
    )

    graph.add_edge("dispatch_automated", "finalize_trace")
    graph.add_edge("dispatch_approved", "finalize_trace")
    graph.add_edge("suppress_alert", "finalize_trace")
    graph.add_edge("finalize_trace", END)

    return graph.compile()


# Singleton compiled graph instance
_HITL_DECISION_GRAPH = None

def get_hitl_decision_graph():
    global _HITL_DECISION_GRAPH
    if _HITL_DECISION_GRAPH is None:
        _HITL_DECISION_GRAPH = build_hitl_decision_graph()
    return _HITL_DECISION_GRAPH


def run_hitl_decision_flow(
    project_id: int,
    item_name: str,
    reasoning: str,
    stakeholders: list,
    risk_score: int = 70,
    risk_level: str = "HIGH",
    is_out_of_scope: bool = False,
    requires_hitl: Optional[bool] = None,
    decision: Optional[Literal["APPROVED", "REJECTED"]] = None,
    decided_by: Optional[str] = None,
    comments: Optional[str] = None,
    checkpoint_id: Optional[str] = None,
    gate_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Executes the HitlDecisionGraph.
    If requires_hitl and no decision provided: stages as PENDING_REVIEW and halts email dispatch.
    If decision provided (APPROVED or REJECTED): processes sign-off and dispatches or suppresses.
    """
    graph = get_hitl_decision_graph()
    gid = checkpoint_id or gate_id or _generate_checkpoint_id(project_id, item_name)
    initial_state: HitlDecisionState = {
        "project_id": project_id,
        "gate_id": gid,
        "item_name": item_name,
        "reasoning": reasoning,
        "risk_score": risk_score,
        "risk_level": risk_level,
        "is_out_of_scope": is_out_of_scope,
        "stakeholders": stakeholders,
        "requires_hitl": requires_hitl if requires_hitl is not None else (is_out_of_scope or risk_score >= 70),
        "decision": decision,
        "decided_by": decided_by,
        "decision_comments": comments,
        "status": "PENDING_REVIEW",
        "emails_sent": 0,
        "execution_log": [],
    }

    final_state = graph.invoke(initial_state)
    return {
        "status": final_state.get("status"),
        "gate_id": final_state.get("gate_id"),
        "checkpoint_id": final_state.get("gate_id"),
        "emails_sent": final_state.get("emails_sent", 0),
        "decision": final_state.get("decision"),
        "requires_hitl": final_state.get("requires_hitl"),
        "execution_log": final_state.get("execution_log", []),
    }


def get_hitl_checkpoints(project_id: int, status_filter: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieves checkpoints for a project."""
    conn = get_db_connection()
    if not conn:
        return []
    try:
        ensure_hitl_checkpoint_table(conn)
        cur = conn.cursor(dictionary=True)
        if status_filter and status_filter.upper() != "ALL":
            cur.execute("""
                SELECT checkpoint_id, item_name, reasoning, risk_score, risk_level, is_out_of_scope,
                       status, decision, decided_by, decision_comments, decided_at, created_at
                FROM hitl_alert_checkpoints
                WHERE project_id = %s AND status = %s
                ORDER BY created_at DESC
            """, (project_id, status_filter.upper()))
        else:
            cur.execute("""
                SELECT checkpoint_id, item_name, reasoning, risk_score, risk_level, is_out_of_scope,
                       status, decision, decided_by, decision_comments, decided_at, created_at
                FROM hitl_alert_checkpoints
                WHERE project_id = %s
                ORDER BY created_at DESC
            """, (project_id,))
        rows = cur.fetchall()
        cur.close()
        return rows
    except Exception as e:
        logger.warning(f"Error fetching checkpoints: {e}")
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


def submit_hitl_decision(
    checkpoint_id: str,
    decision: Literal["APPROVED", "REJECTED"],
    decided_by: str,
    comments: Optional[str] = None,
) -> Dict[str, Any]:
    """Submits a human decision on an existing checkpoint, resuming the graph to dispatch or suppress."""
    conn = get_db_connection()
    if not conn:
        return {"success": False, "error": "Database unavailable"}
    
    row = None
    try:
        ensure_hitl_checkpoint_table(conn)
        cur = conn.cursor(dictionary=True)
        cur.execute("""
            SELECT project_id, checkpoint_id, item_name, reasoning, risk_score, risk_level,
                   is_out_of_scope, stakeholders_json, status
            FROM hitl_alert_checkpoints
            WHERE checkpoint_id = %s
        """, (checkpoint_id,))
        row = cur.fetchone()
        cur.close()
    except Exception as e:
        return {"success": False, "error": str(e)}
    finally:
        try:
            conn.close()
        except Exception:
            pass

    if not row:
        return {"success": False, "error": f"Checkpoint {checkpoint_id} not found."}

    stakeholders = []
    if row.get("stakeholders_json"):
        try:
            stakeholders = json.loads(row["stakeholders_json"])
        except Exception:
            stakeholders = []

    # Resume graph execution with human decision
    outcome = run_hitl_decision_flow(
        project_id=row["project_id"],
        item_name=row["item_name"],
        reasoning=row["reasoning"],
        stakeholders=stakeholders,
        risk_score=row["risk_score"],
        risk_level=row["risk_level"],
        is_out_of_scope=bool(row["is_out_of_scope"]),
        requires_hitl=True,
        decision=decision,
        decided_by=decided_by,
        comments=comments,
        checkpoint_id=checkpoint_id,
    )

    return {
        "success": True,
        "checkpoint_id": checkpoint_id,
        "decision": decision,
        "status": outcome.get("status"),
        "emails_sent": outcome.get("emails_sent", 0),
        "decided_by": decided_by,
    }
