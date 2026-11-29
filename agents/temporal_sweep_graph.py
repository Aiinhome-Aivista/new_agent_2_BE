"""
Temporal Sweep Graph (Proactive Background Sweep Graph)
======================================================
Consolidates proactive daily background sweeps (08:00 AM Stale Project Silence Sweep
and 09:00 AM Due Deliverables Follow-up Sweep) into a compiled LangGraph state machine.

Graph Topology:
  START
    │
    ▼
  init_sweep
    │
    ├─► [route_after_init]
    │     ├── (ALL / STALE_SILENCE) ──► scan_stale_silence
    │     ├── (DUE_DELIVERABLES)    ──► scan_due_deliverables
    │     └── (error)               ──► synthesize_report
    │
  scan_stale_silence
    │
    ├─► [route_after_stale]
    │     ├── (ALL)                 ──► scan_due_deliverables
    │     └── (STALE_SILENCE/error) ──► synthesize_report
    │
  scan_due_deliverables
    │
    ├─► [route_after_due_scan]
    │     ├── (has due items)       ──► dispatch_followups
    │     └── (empty due items)     ──► synthesize_report
    │
  dispatch_followups
    │
    ▼
  synthesize_report
    │
    ▼
   END
"""

import datetime
import json
import logging
import operator
import time
import uuid
from typing import TypedDict, Optional, List, Dict, Any, Literal, Annotated
from langgraph.graph import StateGraph, END

from core.database import get_db_connection

logger = logging.getLogger("temporal_sweep_graph")


class TemporalSweepState(TypedDict, total=False):
    sweep_id: str
    sweep_date: str
    sweep_type: Literal["ALL", "STALE_SILENCE", "DUE_DELIVERABLES", "UPCOMING_SLA"]
    project_id: Optional[int]
    stale_cadence_days: int
    start_time: float

    projects_scanned: int
    stale_projects: List[Dict[str, Any]]
    stale_alerts_generated: int

    due_items: List[Dict[str, Any]]
    items_processed: int
    followup_emails_sent: int

    execution_log: Annotated[List[str], operator.add]
    pipeline_error: Optional[str]
    summary_report: Dict[str, Any]


def node_init_sweep(state: TemporalSweepState) -> Dict[str, Any]:
    """
    Initializes the temporal sweep state, normalizes dates, and validates database connectivity.
    """
    sweep_id = state.get("sweep_id") or str(uuid.uuid4())[:8]
    start_time = time.time()
    raw_date = state.get("sweep_date")

    if not raw_date:
        sweep_date = datetime.date.today().isoformat()
    elif isinstance(raw_date, datetime.date):
        sweep_date = raw_date.isoformat()
    else:
        sweep_date = str(raw_date)[:10]

    sweep_type = state.get("sweep_type", "ALL")
    cadence = state.get("stale_cadence_days", 14)
    new_logs = [f"[{datetime.datetime.now(datetime.timezone.utc).isoformat()}] Sweep {sweep_id} initialized: date={sweep_date}, type={sweep_type}, cadence={cadence}d"]

    # Verify DB connectivity
    try:
        conn = get_db_connection()
        if not conn:
            err_msg = "Database connection failed during sweep initialization."
            new_logs.append(f"ERROR: {err_msg}")
            return {
                "sweep_id": sweep_id,
                "sweep_date": sweep_date,
                "sweep_type": sweep_type,
                "start_time": start_time,
                "pipeline_error": err_msg,
                "execution_log": new_logs,
            }
        conn.close()
    except Exception as e:
        err_msg = f"Database connectivity check error: {e}"
        new_logs.append(f"ERROR: {err_msg}")
        return {
            "sweep_id": sweep_id,
            "sweep_date": sweep_date,
            "sweep_type": sweep_type,
            "start_time": start_time,
            "pipeline_error": err_msg,
            "execution_log": new_logs,
        }

    return {
        "sweep_id": sweep_id,
        "sweep_date": sweep_date,
        "sweep_type": sweep_type,
        "stale_cadence_days": cadence,
        "start_time": start_time,
        "execution_log": new_logs,
        "pipeline_error": None,
        "projects_scanned": 0,
        "stale_projects": [],
        "stale_alerts_generated": 0,
        "due_items": [],
        "items_processed": 0,
        "followup_emails_sent": 0,
    }


def node_scan_stale_silence(state: TemporalSweepState) -> Dict[str, Any]:
    """
    Executes the proactive silence sweep: scans active projects where elapsed time
    since the latest MoM / progress update exceeds stale_cadence_days.
    """
    new_logs = []
    sweep_date_str = state.get("sweep_date") or datetime.date.today().isoformat()
    cadence = state.get("stale_cadence_days", 14)
    project_id_filter = state.get("project_id")

    try:
        sweep_date = datetime.date.fromisoformat(sweep_date_str)
    except Exception:
        sweep_date = datetime.date.today()

    conn = get_db_connection()
    if not conn:
        err = "Could not obtain DB connection for stale projects scan."
        new_logs.append(f"ERROR: {err}")
        return {"pipeline_error": err, "execution_log": new_logs}

    stale_alerts: List[Dict[str, Any]] = []
    projects_scanned = 0

    try:
        cursor = conn.cursor(dictionary=True)
        from services.leading_indicator_engine import LeadingIndicatorEngine

        if project_id_filter:
            cursor.execute("""
                SELECT id, name, created_at
                FROM projects
                WHERE id = %s AND (status = 'ACTIVE' OR status IS NULL)
            """, (project_id_filter,))
        else:
            cursor.execute("""
                SELECT id, name, created_at
                FROM projects
                WHERE status = 'ACTIVE' OR status IS NULL
            """)
        projects = cursor.fetchall()
        projects_scanned = len(projects)

        # Execute silence evaluation via LeadingIndicatorEngine
        stale_alerts = LeadingIndicatorEngine.evaluate_stale_projects(
            db_cursor=cursor,
            server_date=sweep_date,
            stale_cadence_days=cadence,
        )
        conn.commit()
        cursor.close()

        new_logs.append(
            f"Stale silence sweep completed: {projects_scanned} project(s) scanned, "
            f"{len(stale_alerts)} stale project alert(s) generated."
        )
    except Exception as e:
        conn.rollback()
        err = f"Error during stale silence sweep: {e}"
        logger.error(err)
        new_logs.append(f"ERROR: {err}")
        return {"pipeline_error": err, "execution_log": new_logs, "projects_scanned": projects_scanned}
    finally:
        try:
            conn.close()
        except Exception:
            pass

    return {
        "projects_scanned": projects_scanned,
        "stale_projects": stale_alerts,
        "stale_alerts_generated": len(stale_alerts),
        "execution_log": new_logs,
    }


def node_scan_due_deliverables(state: TemporalSweepState) -> Dict[str, Any]:
    """
    Scans the database for active scope items scheduled for completion on sweep_date.
    """
    new_logs = []
    sweep_date = state.get("sweep_date") or datetime.date.today().isoformat()
    project_id_filter = state.get("project_id")

    conn = get_db_connection()
    if not conn:
        err = "Could not obtain DB connection for due deliverables scan."
        new_logs.append(f"ERROR: {err}")
        return {"pipeline_error": err, "execution_log": new_logs}

    due_items = []
    try:
        cursor = conn.cursor(dictionary=True)
        if project_id_filter:
            cursor.execute("""
                SELECT id, project_id, name, deadline, completion_status 
                FROM scope_items 
                WHERE deadline = %s AND completion_status = 'ACTIVE' AND project_id = %s
            """, (sweep_date, project_id_filter))
        else:
            cursor.execute("""
                SELECT id, project_id, name, deadline, completion_status 
                FROM scope_items 
                WHERE deadline = %s AND completion_status = 'ACTIVE'
            """, (sweep_date,))
        due_items = cursor.fetchall()
        cursor.close()

        new_logs.append(f"Due deliverables scan completed: Found {len(due_items)} active item(s) due on {sweep_date}.")
    except Exception as e:
        err = f"Error querying due deliverables: {e}"
        logger.error(err)
        new_logs.append(f"ERROR: {err}")
        return {"pipeline_error": err, "execution_log": new_logs}
    finally:
        try:
            conn.close()
        except Exception:
            pass

    return {
        "due_items": due_items,
        "execution_log": new_logs,
    }


def node_dispatch_followups(state: TemporalSweepState) -> Dict[str, Any]:
    """
    Dispatches reminder notifications and logs audit history for due deliverables.
    """
    new_logs = []
    due_items = state.get("due_items", [])
    sweep_date = state.get("sweep_date") or datetime.date.today().isoformat()

    conn = get_db_connection()
    if not conn:
        err = "Could not obtain DB connection for dispatching followups."
        new_logs.append(f"ERROR: {err}")
        return {"pipeline_error": err, "execution_log": new_logs}

    items_processed = 0
    total_emails_sent = 0

    try:
        cursor = conn.cursor(dictionary=True)
        from services.followup_scheduler import process_followup_for_item

        for item in due_items:
            try:
                emails_sent = process_followup_for_item(conn, cursor, item, sweep_date)
                if emails_sent > 0:
                    conn.commit()
                    items_processed += 1
                    total_emails_sent += emails_sent
            except Exception as item_err:
                conn.rollback()
                logger.error(f"Failed processing followup for item {item.get('id')}: {item_err}")
                new_logs.append(f"WARNING: Item {item.get('id')} failed follow-up: {item_err}")

        cursor.close()
        new_logs.append(f"Follow-up dispatch complete: {items_processed}/{len(due_items)} item(s) processed, {total_emails_sent} email(s) sent.")
    except Exception as e:
        err = f"Error during follow-up dispatch execution: {e}"
        logger.error(err)
        new_logs.append(f"ERROR: {err}")
        return {"pipeline_error": err, "execution_log": new_logs}
    finally:
        try:
            conn.close()
        except Exception:
            pass

    return {
        "items_processed": items_processed,
        "followup_emails_sent": total_emails_sent,
        "execution_log": new_logs,
    }


def node_synthesize_report(state: TemporalSweepState) -> Dict[str, Any]:
    """
    Synthesizes executive telemetry report, logs execution metrics, and packages output.
    """
    sweep_id = state.get("sweep_id", "unknown")
    sweep_date = state.get("sweep_date", datetime.date.today().isoformat())
    sweep_type = state.get("sweep_type", "ALL")
    start_time = state.get("start_time", time.time())
    duration_sec = round(max(0.001, time.time() - start_time), 3)

    pipeline_error = state.get("pipeline_error")
    is_success = pipeline_error is None

    due_items = state.get("due_items", [])
    items_processed = state.get("items_processed", 0)
    emails_sent = state.get("followup_emails_sent", 0)
    projects_scanned = state.get("projects_scanned", 0)
    stale_alerts_generated = state.get("stale_alerts_generated", 0)

    final_log_entry = (
        f"Sweep {sweep_id} finished: success={is_success}, duration={duration_sec}s, "
        f"projects={projects_scanned}, stale_alerts={stale_alerts_generated}, "
        f"due_items={len(due_items)}, emails={emails_sent}"
    )

    full_logs = list(state.get("execution_log", [])) + [final_log_entry]

    summary_report: Dict[str, Any] = {
        "success": is_success,
        "sweep_id": sweep_id,
        "sweep_date": sweep_date,
        "target_date": sweep_date,
        "sweep_type": sweep_type,
        "duration_seconds": duration_sec,
        "projects_scanned": projects_scanned,
        "stale_projects_alerted": stale_alerts_generated,
        "due_items_found": len(due_items),
        "items_processed": items_processed,
        "emails_sent": emails_sent,
        "execution_log": full_logs,
        "error": pipeline_error,
    }

    return {
        "summary_report": summary_report,
        "execution_log": [final_log_entry],
    }


# Routing Edges
def route_after_init(state: TemporalSweepState) -> str:
    """Determines the first branch based on sweep_type."""
    if state.get("pipeline_error"):
        return "synthesize"
    
    sweep_type = state.get("sweep_type", "ALL")
    if sweep_type in ("ALL", "STALE_SILENCE"):
        return "scan_stale"
    return "scan_due"


def route_after_stale(state: TemporalSweepState) -> str:
    """Routes after stale silence check."""
    if state.get("pipeline_error") or state.get("sweep_type") == "STALE_SILENCE":
        return "synthesize"
    return "scan_due"


def route_after_due_scan(state: TemporalSweepState) -> str:
    """Routes to dispatch follow-ups if due items were found."""
    if state.get("pipeline_error"):
        return "synthesize"
    
    due_items = state.get("due_items", [])
    if due_items:
        return "dispatch"
    return "synthesize"


def build_temporal_sweep_graph():
    """Compiles the TemporalSweepGraph StateGraph."""
    graph = StateGraph(TemporalSweepState)

    graph.add_node("init_sweep", node_init_sweep)
    graph.add_node("scan_stale_silence", node_scan_stale_silence)
    graph.add_node("scan_due_deliverables", node_scan_due_deliverables)
    graph.add_node("dispatch_followups", node_dispatch_followups)
    graph.add_node("synthesize_report", node_synthesize_report)

    graph.set_entry_point("init_sweep")

    graph.add_conditional_edges(
        "init_sweep",
        route_after_init,
        {
            "scan_stale": "scan_stale_silence",
            "scan_due": "scan_due_deliverables",
            "synthesize": "synthesize_report",
        }
    )

    graph.add_conditional_edges(
        "scan_stale_silence",
        route_after_stale,
        {
            "scan_due": "scan_due_deliverables",
            "synthesize": "synthesize_report",
        }
    )

    graph.add_conditional_edges(
        "scan_due_deliverables",
        route_after_due_scan,
        {
            "dispatch": "dispatch_followups",
            "synthesize": "synthesize_report",
        }
    )

    graph.add_edge("dispatch_followups", "synthesize_report")
    graph.add_edge("synthesize_report", END)

    return graph.compile()


# Singleton compiled graph instance
_TEMPORAL_SWEEP_GRAPH = None

def get_temporal_sweep_graph():
    global _TEMPORAL_SWEEP_GRAPH
    if _TEMPORAL_SWEEP_GRAPH is None:
        _TEMPORAL_SWEEP_GRAPH = build_temporal_sweep_graph()
    return _TEMPORAL_SWEEP_GRAPH


def run_temporal_sweep(
    sweep_date: Optional[str] = None,
    sweep_type: Literal["ALL", "STALE_SILENCE", "DUE_DELIVERABLES", "UPCOMING_SLA"] = "ALL",
    project_id: Optional[int] = None,
    stale_cadence_days: int = 14,
) -> Dict[str, Any]:
    """
    Executes the compiled TemporalSweepGraph and returns the comprehensive telemetry summary.
    """
    graph = get_temporal_sweep_graph()
    initial_state: TemporalSweepState = {
        "sweep_id": str(uuid.uuid4())[:8],
        "sweep_date": sweep_date or datetime.date.today().isoformat(),
        "sweep_type": sweep_type,
        "project_id": project_id,
        "stale_cadence_days": stale_cadence_days,
        "execution_log": [],
        "pipeline_error": None,
    }

    final_state = graph.invoke(initial_state)
    return final_state.get("summary_report") or {}
