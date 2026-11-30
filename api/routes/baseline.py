# pyrefly: ignore [missing-import]
import sys
if sys.stdout and hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
if sys.stderr and hasattr(sys.stderr, 'reconfigure'):
    try:
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

# pyrefly: ignore [missing-import]
from fastapi import APIRouter, Depends, HTTPException, status, Body, Query
from pydantic import BaseModel
from typing import List, Optional, Dict, Any
import os
import re
import time
import json
import threading
import traceback
import mysql.connector

from core.database import get_db, get_db_connection
from core.helpers import safe_json_loads, safe_json_dumps, is_title_match, find_best_match
from api.dependencies.auth import get_current_user, require_roles, verify_project_access
from repositories.baseline_repository import BaselineRepository
from repositories.document_repository import DocumentRepository
from services.chroma_service import ChromaService
from services.embedding_service import EmbeddingService
from services.normalization_service import NormalizationService
from services.rag_service import RAGService
from services.baseline_logger import BaselineLogger
from services.risk_lifecycle_service import RiskLifecycleService

router = APIRouter()

# Primary extraction pipeline for contract baseline
DEEP_SCAN = "DEEP_SCAN"


def _supersede_previous_vector_versions(db_conn, project_id: int, current_document_id: int):
    """
    Automatic VectorDB version control.

    When a new EL/IFA document is processed for extraction, purge the Vector DB
    chunks (Chroma + BM25) of any previous, superseded EL/IFA documents for this
    project, so RAG does not return conflicting answers from stale versions.
    The old documents remain in the relational DB for history — only their
    vector chunks are removed.
    """
    try:
        prior_docs = BaselineRepository.get_other_elifa_documents(
            db_conn, project_id, current_document_id
        )
        for prior in prior_docs:
            try:
                RAGService.delete_document(project_id, prior["id"])
                print(
                    f"[VectorVersioning] Purged vector chunks for superseded "
                    f"{prior.get('document_type')} document id={prior['id']} "
                    f"('{prior.get('document_name')}')"
                )
            except Exception as del_err:
                print(
                    f"[VectorVersioning] Failed to purge vector chunks for "
                    f"document id={prior['id']}: {del_err}"
                )
    except Exception as e:
        # Non-fatal: extraction should still proceed even if cleanup fails.
        print(f"[VectorVersioning] Non-fatal error during vector version cleanup: {e}")


def run_baseline_pipeline(project_id: int, document_id: int, mode: str = DEEP_SCAN, execution_mode: str = 'INSPECTION'):
    """
    Coordinates the contract baseline ingestion workflow via the LangGraph BaselineIngestionGraph.
    Deconstructs the monolithic pipeline into 11 isolated, auditable state machine nodes:
      Node 1:  parse_document              (Step 1: Parse chunks, text extraction, Chroma vector index)
      Node 2:  detect_sections             (Step 2: Deterministic structural heading detection)
      Node 3:  extract_candidates          (Step 3: Map-Reduce DeepScan extraction & diagnostic artifact)
      Node 4:  scope_structuring           (Step 4: Scope item classification & structuring)
      Node 5:  safety_gate                 (Step 5: Scope baseline preparation & persistence safety gate)
      Node 6:  traceability_audit          (Step 6: Bidirectional source locators & coverage audit)
      Node 7:  contract_ambiguity          (Step 7: Ambiguity & contract gap analysis)
      Node 8:  milestones_and_dag          (Step 8: Project milestones & DAG dependency building)
      Node 9:  recurring_commitments       (Step 9: Recurring commitments detection & expansion)
      Node 10: contractual_risk           (Phase 1: Initial contractual risk assessment)
      Node 11: final_synthesis_and_persist (Step 10: Final EL synthesis, grouped artifacts & DB persistence)
    """
    # Establish a fresh connection for the thread
    thread_conn = get_db_connection()
    if not thread_conn:
        print("!!! Background baseline pipeline failed to connect to database !!!")
        return

    logger = BaselineLogger(project_id, document_id)

    def get_valid_db_conn():
        nonlocal thread_conn
        try:
            if thread_conn and thread_conn.is_connected():
                thread_conn.ping(reconnect=True, attempts=3, delay=1)
                return thread_conn
        except Exception:
            pass
        try:
            new_conn = get_db_connection()
            if new_conn:
                thread_conn = new_conn
                logger.log("Successfully refreshed MySQL connection.", level="INFO")
        except Exception as conn_err:
            logger.log(f"Failed to reconnect to database: {conn_err}", level="ERROR")
        return thread_conn

    def emit(step: str, progress: int):
        logger.log(f"[PROGRESS {progress}%] {step}")
        conn = get_valid_db_conn()
        if not conn:
            return
        try:
            with conn.cursor() as upd_cursor:
                upd_cursor.execute(
                    "UPDATE documents SET processing_progress = %s, processing_step = %s WHERE id = %s",
                    (progress, step, document_id)
                )
                conn.commit()
        except Exception as ex:
            logger.log(f"Failed to update baseline progress in DB for {step}: {ex}", level="WARN")

    try:
        # Mark as PROCESSING and set start time
        with thread_conn.cursor() as upd:
            upd.execute(
                "UPDATE documents SET processing_status = 'PROCESSING', processing_progress = 5, "
                "processing_step = 'Detecting Scope Sections', processing_started_at = NOW() WHERE id = %s",
                (document_id,)
            )
            thread_conn.commit()

        # Handle vector version control if not in inspection mode
        INSPECTION_MODE = os.getenv("BASELINE_INSPECTION_MODE", "true").lower() in ("true", "1", "yes")
        if not INSPECTION_MODE:
            logger.process("Purging VectorDB chunks of superseded EL/IFA documents for this project...")
            _supersede_previous_vector_versions(thread_conn, project_id, document_id)

        # Delegate execution to compiled LangGraph BaselineIngestionGraph
        from agents.baseline_ingestion_graph import get_baseline_ingestion_graph, BaselineIngestionState

        initial_state: BaselineIngestionState = {
            'project_id': project_id,
            'document_id': document_id,
            'mode': mode,
            'execution_mode': execution_mode,
            'db_conn': thread_conn,
            'logger': logger,
            'emit': emit,
            'pipeline_error': None,
            'is_completed': False,
        }

        graph = get_baseline_ingestion_graph()
        final_state = graph.invoke(initial_state)

        if final_state.get('pipeline_error'):
            raise RuntimeError(final_state['pipeline_error'])

    except Exception as e:
        tb_str = traceback.format_exc()
        logger.error("run_baseline_pipeline", str(e), tb_str)
        sys.stderr.write(
            f"\n{'!' * 80}\n"
            f"[CRITICAL ERROR] [BASELINE EXTRACTION FAILED]\n"
            f"Project ID: {project_id} | Document ID: {document_id}\n"
            f"Exception: {type(e).__name__}: {str(e)}\n"
            f"Traceback:\n{tb_str}"
            f"{'!' * 80}\n"
        )
        sys.stderr.flush()
        try:
            thread_conn.rollback()
        except Exception:
            pass
        try:
            err_conn = get_db_connection()
            if err_conn:
                with err_conn.cursor() as err_cursor:
                    err_cursor.execute(
                        "UPDATE documents SET processing_status = 'FAILED', processing_error = %s, processing_progress = 0, processing_step = 'Failed' WHERE id = %s",
                        (str(e)[:500], document_id)
                    )
                    err_conn.commit()
                err_conn.close()
        except Exception as db_ex:
            traceback.print_exc()
    finally:
        try:
            thread_conn.close()
        except Exception:
            pass


class ExtractRequest(BaseModel):
    # DEEP_SCAN Map-Reduce pipeline permanently active
    mode: Optional[str] = DEEP_SCAN
    # "INSPECTION" / "DRY_RUN" (read-only) or "PERSIST_DRAFT" (persists to DB)
    execution_mode: Optional[str] = "INSPECTION" 


@router.post("/extract")
def extract_baseline(
    project_id: int,
    document_id: int,
    payload: Optional[ExtractRequest] = Body(default=None),
    current_user: dict = Depends(require_roles(["ADMIN", "ENGAGEMENT_MANAGER"])),
    db: mysql.connector.connection.MySQLConnection = Depends(get_db)
):
    verify_project_access(project_id, current_user, db)

    # Always use DEEP_SCAN pipeline
    mode = DEEP_SCAN
    
    doc = BaselineRepository.get_document(db, document_id, project_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
        
    if doc["document_type"] not in ["EL", "IFA"]:
        raise HTTPException(status_code=400, detail="Only EL and IFA can be used for baseline extraction")
        
    # Prevent concurrent baseline extraction on the same project
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        "SELECT id FROM documents WHERE project_id = %s AND processing_status = 'PROCESSING' LIMIT 1",
        (project_id,)
    )
    active_proc = cursor.fetchone()
    cursor.close()
    if active_proc or doc.get("processing_status") == "PROCESSING":
        return {"success": True, "message": "Baseline extraction already in progress for this project", "data": {"baseline_id": None}}
        
    # Set status to PROCESSING synchronously to prevent race condition with frontend polling
    cursor = db.cursor()
    cursor.execute(
        "UPDATE documents SET processing_status = 'PROCESSING', processing_progress = 5, processing_step = 'Starting extraction...', processing_started_at = NOW() WHERE id = %s",
        (document_id,)
    )
    db.commit()
    cursor.close()

    exec_mode = (payload.execution_mode if payload and payload.execution_mode else "INSPECTION").upper()
    if exec_mode not in ("INSPECTION", "DRY_RUN", "PERSIST_DRAFT"):
        exec_mode = "INSPECTION"

    thread = threading.Thread(
        target=run_baseline_pipeline,
        args=(project_id, document_id, mode),
        kwargs={"execution_mode": exec_mode},
        daemon=True
    )
    thread.start()

    mode_label = "Deep Scan"
    return {"success": True, "message": f"Baseline extraction started ({mode_label})", "data": {"baseline_id": None, "mode": mode}}


@router.post("/persist-draft")
def persist_draft_baseline(
    project_id: int,
    document_id: Optional[int] = Query(None),
    current_user: dict = Depends(require_roles(["ADMIN", "ENGAGEMENT_MANAGER"])),
    db: mysql.connector.connection.MySQLConnection = Depends(get_db)
):
    verify_project_access(project_id, current_user, db)
    from services.final_baseline_service import FinalBaselineService
    
    if not document_id:
        cursor = db.cursor(dictionary=True)
        cursor.execute(
            "SELECT id FROM documents WHERE project_id = %s AND document_type IN ('EL', 'IFA') ORDER BY id DESC LIMIT 1",
            (project_id,)
        )
        d_row = cursor.fetchone()
        cursor.close()
        if d_row:
            document_id = d_row["id"]
    
    if not document_id:
        raise HTTPException(status_code=400, detail="Cannot determine document ID for baseline persistence")
        
    result = FinalBaselineService.persist_draft_baseline_to_db(db, project_id, document_id)
    if not result.get("success"):
        raise HTTPException(status_code=422, detail=result.get("message", "Draft baseline persistence failed"))
        
    return {
        "success": True,
        "message": f"Draft baseline v{result.get('version')} (ID #{result.get('baseline_id')}) persisted successfully to database.",
        "data": result
    }

@router.get("/")
def get_baseline(project_id: int, current_user: dict = Depends(get_current_user), db: mysql.connector.connection.MySQLConnection = Depends(get_db)):
    verify_project_access(project_id, current_user, db)
    data = BaselineRepository.get_latest_baseline_details(db, project_id)
    return {"success": True, "data": data}

@router.get("/versions")
def get_baseline_versions(project_id: int, current_user: dict = Depends(get_current_user), db: mysql.connector.connection.MySQLConnection = Depends(get_db)):
    verify_project_access(project_id, current_user, db)
    baselines = BaselineRepository.get_all_baseline_versions(db, project_id)
    return {"success": True, "data": baselines}

@router.post("/approve")
def approve_baseline(
    project_id: int,
    allow_override: bool = Query(False),
    current_user: dict = Depends(require_roles(["ENGAGEMENT_MANAGER", "ADMIN"])),
    db: mysql.connector.connection.MySQLConnection = Depends(get_db)
):
    verify_project_access(project_id, current_user, db)
    
    baseline = BaselineRepository.get_draft_baseline(db, project_id)
    if not baseline:
        raise HTTPException(status_code=404, detail="No draft baseline found")
        
    try:
        BaselineRepository.approve_baseline(db, baseline["id"], current_user["id"], allow_override=allow_override)
    except ValueError as val_err:
        raise HTTPException(status_code=422, detail=str(val_err))
        
    BaselineRepository.update_project_monitoring_status(db, project_id, 'ACTIVE')
    
    # Part B: Freeze immutable Project Plan snapshot upon PM approval
    frozen_plan_version = 1
    try:
        from services.project_plan_service import ProjectPlanService
        frozen_plan = ProjectPlanService.freeze_plan(
            db, project_id, baseline["id"], user_id=current_user.get("id")
        )
        frozen_plan_version = frozen_plan.get("version", 1)
    except Exception as plan_err:
        print(f"[BaselineApprove] Plan freeze warning (non-blocking): {plan_err}")

    db.commit()
    
    return {
        "success": True,
        "message": "Baseline approved. Project plan frozen and project is now ACTIVE.",
        "plan_version": frozen_plan_version,
    }

class ScopeItemCreate(BaseModel):
    name: str
    description: Optional[str] = None
    scope_type: str = "IN_SCOPE"
    evidence_text: Optional[str] = None
    confidence: Optional[float] = 1.0
    milestone: Optional[str] = None
    deadline_text: Optional[str] = None
    deadline: Optional[str] = None

class ScopeItemScheduleUpdate(BaseModel):
    milestone: Optional[str] = None
    deadline: Optional[str] = None
    deadline_text: Optional[str] = None
    dependencies: Optional[List[str]] = None

@router.post("/items")
def add_scope_item(
    project_id: int,
    item: ScopeItemCreate,
    current_user: dict = Depends(require_roles(["ADMIN", "ENGAGEMENT_MANAGER"])),
    db: mysql.connector.connection.MySQLConnection = Depends(get_db)
):
    verify_project_access(project_id, current_user, db)
    
    baseline = BaselineRepository.get_latest_baseline(db, project_id)
    if not baseline:
        baseline_id = BaselineRepository.create_simple_baseline(db, project_id, 'DRAFT')
        source_document_id = None
        db.commit()
    else:
        baseline_id = baseline["id"]
        source_document_id = baseline.get("source_document_id")
        
    scope_item_norm = NormalizationService.normalize_scope_item(item.name)
    milestone_norm = NormalizationService.normalize_milestone(item.milestone, scope_item_norm) if item.milestone else None
    deadline_norm = item.deadline if (item.deadline and re.match(r'^\d{4}-\d{2}-\d{2}', str(item.deadline))) else None
    deadline_txt = item.deadline_text or item.deadline or item.milestone
    
    item_id = BaselineRepository.create_scope_item(
        db=db,
        baseline_id=baseline_id,
        project_id=project_id,
        name=item.name,
        description=item.description or "",
        scope_type=item.scope_type,
        evidence_text=item.evidence_text or "Manually added item",
        confidence=item.confidence if item.confidence is not None else 1.0,
        source_document_id=source_document_id,
        deadline=deadline_norm,
        milestone=item.milestone,
        deadline_text=deadline_txt,
        scope_item_normalized=scope_item_norm,
        milestone_normalized=milestone_norm,
        deadline_original=deadline_txt,
        deadline_normalized=deadline_norm
    )
    
    # If milestone or deadline was specified for IN_SCOPE, register/link project_milestones
    if (item.milestone or deadline_norm) and item.scope_type == "IN_SCOPE":
        try:
            m_title = (item.milestone or item.name).strip()
            cursor = db.cursor(dictionary=True)
            cursor.execute("""
                SELECT id FROM project_milestones 
                WHERE project_id = %s AND baseline_id = %s AND LOWER(TRIM(name)) = LOWER(TRIM(%s))
            """, (project_id, baseline_id, m_title.lower()))
            existing_m = cursor.fetchone()
            if not existing_m:
                cursor.execute("""
                    SELECT COALESCE(MAX(sequence), 0) + 1 as next_seq FROM project_milestones
                    WHERE project_id = %s AND baseline_id = %s
                """, (project_id, baseline_id))
                seq_row = cursor.fetchone()
                next_seq = seq_row["next_seq"] if seq_row else 1
                cursor.execute("""
                    INSERT INTO project_milestones (project_id, baseline_id, name, sequence, status, planned_date)
                    VALUES (%s, %s, %s, %s, 'Planned', %s)
                """, (project_id, baseline_id, m_title, next_seq, deadline_norm))
                m_id = cursor.lastrowid
            else:
                m_id = existing_m["id"]
                if deadline_norm:
                    cursor.execute("UPDATE project_milestones SET planned_date = COALESCE(planned_date, %s) WHERE id = %s", (deadline_norm, m_id))
            
            cursor.execute("""
                INSERT INTO scope_milestone_mapping (scope_item_id, milestone_id, weight)
                VALUES (%s, %s, 1.0)
                ON DUPLICATE KEY UPDATE weight = VALUES(weight)
            """, (item_id, m_id))
            cursor.close()
        except Exception as e:
            print(f"Warning: Failed to create/link project milestone for manual scope item: {e}")
            
    db.commit()
    
    try:
        # Sync to Vector DB so it can be queried by agents
        text_to_embed = f"{item.name}: {item.description or ''}\nReasoning: {item.evidence_text or ''}"
        embeddings = EmbeddingService.encode_batch([text_to_embed])
        
        # Determine baseline_version (0 for draft)
        version_rec = BaselineRepository.get_latest_approved_baseline(db, project_id)
        version = version_rec["version"] if version_rec and "version" in version_rec else 0

        chunk = {
            "chunk_index": item_id,
            "text": text_to_embed,
            "page_number": 0,
            "scope_item_normalized": scope_item_norm,
            "scope_type": item.scope_type,
            "milestone_normalized": milestone_norm or "NULL",
            "deadline_original": deadline_txt or "NULL",
            "deadline_normalized": deadline_norm or "NULL",
            "baseline_version": version,
            "status": "APPROVED" if version > 0 else "DRAFT"
        }
        ChromaService.add_chunks(
            project_id=project_id,
            document_id=source_document_id or 0,
            document_name="Manual Addition",
            document_type="MANUAL_SCOPE",
            chunks=[chunk],
            embeddings=embeddings
        )
    except Exception as e:
        print(f"Warning: Failed to sync manual scope item to ChromaDB: {e}")
    
    created_item = BaselineRepository.get_scope_item(db, item_id)
    return {"success": True, "message": "Scope item added successfully", "data": created_item}

@router.patch("/items/{item_id}/schedule")
def schedule_scope_item(
    project_id: int,
    item_id: int,
    data: ScopeItemScheduleUpdate,
    current_user: dict = Depends(require_roles(["ADMIN", "ENGAGEMENT_MANAGER", "PROJECT_LEAD"])),
    db: mysql.connector.connection.MySQLConnection = Depends(get_db)
):
    verify_project_access(project_id, current_user, db)
    
    cursor = db.cursor(dictionary=True)
    cursor.execute("SELECT * FROM scope_items WHERE id = %s AND project_id = %s", (item_id, project_id))
    scope_item = cursor.fetchone()
    if not scope_item:
        cursor.close()
        raise HTTPException(status_code=404, detail="Scope item not found")
        
    baseline_id = scope_item["baseline_id"]
    # Parse date to ISO format YYYY-MM-DD
    deadline_norm = None
    if data.deadline:
        s = str(data.deadline).strip()
        if re.match(r'^\d{4}-\d{2}-\d{2}', s):
            deadline_norm = s[:10]
        else:
            m = re.match(r'^(\d{1,2})[-/](\d{1,2})[-/](\d{4})', s)
            if m:
                d, mth, y = m.groups()
                deadline_norm = f"{y}-{int(mth):02d}-{int(d):02d}"

    milestone_val = data.milestone.strip() if data.milestone else (scope_item.get("milestone") or scope_item["name"])
    scope_item_norm = scope_item.get("scope_item_normalized") or NormalizationService.normalize_scope_item(scope_item["name"])
    milestone_norm = NormalizationService.normalize_milestone(milestone_val, scope_item_norm)
    deadline_text_val = data.deadline_text or data.deadline or milestone_val
    
    cursor.execute("""
        UPDATE scope_items 
        SET milestone = %s,
            milestone_normalized = %s,
            deadline = %s,
            deadline_normalized = %s,
            deadline_text = %s,
            deadline_original = %s
        WHERE id = %s AND project_id = %s
    """, (milestone_val, milestone_norm, deadline_norm, deadline_norm, deadline_text_val, deadline_text_val, item_id, project_id))
    
    # Sync or create corresponding project_milestones
    if milestone_val and scope_item["scope_type"] == "IN_SCOPE":
        cursor.execute("""
            SELECT id FROM project_milestones 
            WHERE project_id = %s AND baseline_id = %s AND LOWER(TRIM(name)) = LOWER(TRIM(%s))
        """, (project_id, baseline_id, milestone_val.lower()))
        existing_m = cursor.fetchone()
        if existing_m:
            if deadline_norm:
                cursor.execute("""
                    UPDATE project_milestones 
                    SET planned_date = %s
                    WHERE id = %s
                """, (deadline_norm, existing_m["id"]))
            m_id = existing_m["id"]
        else:
            cursor.execute("""
                SELECT COALESCE(MAX(sequence), 0) + 1 as next_seq FROM project_milestones
                WHERE project_id = %s AND baseline_id = %s
            """, (project_id, baseline_id))
            seq_row = cursor.fetchone()
            next_seq = seq_row["next_seq"] if seq_row else 1
            cursor.execute("""
                INSERT INTO project_milestones (project_id, baseline_id, name, sequence, status, planned_date)
                VALUES (%s, %s, %s, %s, 'Planned', %s)
            """, (project_id, baseline_id, milestone_val, next_seq, deadline_norm))
            m_id = cursor.lastrowid
            
        cursor.execute("""
            INSERT INTO scope_milestone_mapping (scope_item_id, milestone_id, weight)
            VALUES (%s, %s, 1.0)
            ON DUPLICATE KEY UPDATE weight = VALUES(weight)
        """, (item_id, m_id))

    # If dependencies were provided, store them in deliverable_progress
    if data.dependencies is not None:
        deps_json = json.dumps(data.dependencies)
        cursor.execute("""
            SELECT id FROM deliverable_progress WHERE scope_item_id = %s ORDER BY id DESC LIMIT 1
        """, (item_id,))
        prog_row = cursor.fetchone()
        if prog_row:
            cursor.execute("UPDATE deliverable_progress SET dependencies = %s WHERE id = %s", (deps_json, prog_row["id"]))
        else:
            cursor.execute("SELECT version FROM scope_baselines WHERE id = %s", (baseline_id,))
            b_row = cursor.fetchone()
            b_ver = b_row["version"] if b_row and b_row["version"] else 1
            cursor.execute("""
                INSERT INTO deliverable_progress (
                    scope_item_id, project_id, status_code, dependencies, 
                    progress_percentage, baseline_version, progress_source, risk_evaluation_id
                )
                VALUES (%s, %s, 'NOT_STARTED', %s, 0, %s, 'USER', NULL)
            """, (item_id, project_id, deps_json, b_ver))

    db.commit()
    cursor.close()
    
    updated_item = BaselineRepository.get_scope_item(db, item_id)
    return {"success": True, "message": "Deliverable scheduled on timeline successfully", "data": updated_item}

@router.delete("/items/{item_id}")
def delete_scope_item(
    project_id: int,
    item_id: int,
    current_user: dict = Depends(require_roles(["ADMIN", "ENGAGEMENT_MANAGER"])),
    db: mysql.connector.connection.MySQLConnection = Depends(get_db)
):
    verify_project_access(project_id, current_user, db)
    
    item = BaselineRepository.check_scope_item_exists_in_project(db, item_id, project_id)
    if not item:
        raise HTTPException(status_code=404, detail="Scope item not found")
        
    BaselineRepository.delete_scope_item(db, item_id, project_id)
    db.commit()
    
    return {"success": True, "message": "Scope item deleted successfully"}


class ScopeItemReviewResolve(BaseModel):
    action: str # "EXCLUDE" | "ACCEPT" | "DELETE"
    notes: Optional[str] = None


@router.patch("/items/{item_id}/review")
def resolve_scope_item_review(
    project_id: int,
    item_id: int,
    payload: ScopeItemReviewResolve,
    current_user: dict = Depends(require_roles(["ADMIN", "ENGAGEMENT_MANAGER"])),
    db: mysql.connector.connection.MySQLConnection = Depends(get_db)
):
    verify_project_access(project_id, current_user, db)
    item = BaselineRepository.check_scope_item_exists_in_project(db, item_id, project_id)
    if not item:
        raise HTTPException(status_code=404, detail="Scope item not found")

    action = payload.action.upper()
    cursor = db.cursor()
    if action == "EXCLUDE":
        cursor.execute(
            "UPDATE scope_items SET scope_type = 'OUT_OF_SCOPE', category = 'OUT_OF_SCOPE', "
            "record_category = 'OUT_OF_SCOPE' WHERE id = %s AND project_id = %s",
            (item_id, project_id)
        )
    elif action == "ACCEPT":
        cursor.execute(
            "UPDATE scope_items SET scope_type = 'IN_SCOPE', category = 'FUNCTIONAL', "
            "record_category = 'PROJECT_WORK' WHERE id = %s AND project_id = %s",
            (item_id, project_id)
        )
    elif action == "DELETE":
        BaselineRepository.delete_scope_item(db, item_id, project_id)
    else:
        cursor.close()
        raise HTTPException(status_code=400, detail="Invalid action. Allowed: 'EXCLUDE', 'ACCEPT', 'DELETE'")
    db.commit()
    cursor.close()
    return {"success": True, "message": f"Scope item resolved as {action}"}


@router.post("/review-gate/resolve-all")
def resolve_all_review_items(
    project_id: int,
    action: str = Query("EXCLUDE"),
    current_user: dict = Depends(require_roles(["ADMIN", "ENGAGEMENT_MANAGER"])),
    db: mysql.connector.connection.MySQLConnection = Depends(get_db)
):
    verify_project_access(project_id, current_user, db)
    action = action.upper()
    cursor = db.cursor()
    if action == "EXCLUDE":
        cursor.execute(
            "UPDATE scope_items SET scope_type = 'OUT_OF_SCOPE', category = 'OUT_OF_SCOPE', "
            "record_category = 'OUT_OF_SCOPE' "
            "WHERE project_id = %s AND scope_type = 'UNCERTAIN'",
            (project_id,)
        )
    elif action == "ACCEPT":
        cursor.execute(
            "UPDATE scope_items SET scope_type = 'IN_SCOPE', category = 'FUNCTIONAL', "
            "record_category = 'PROJECT_WORK' "
            "WHERE project_id = %s AND scope_type = 'UNCERTAIN'",
            (project_id,)
        )
    elif action == "DELETE":
        cursor.execute(
            "DELETE FROM scope_items "
            "WHERE project_id = %s AND scope_type = 'UNCERTAIN'",
            (project_id,)
        )
    else:
        cursor.close()
        raise HTTPException(status_code=400, detail="Invalid action. Allowed: 'EXCLUDE', 'ACCEPT', 'DELETE'")
    affected = cursor.rowcount
    db.commit()
    cursor.close()
    return {"success": True, "message": f"Resolved {affected} pending review item(s) as {action}"}

_is_title_match = is_title_match

def _rebuild_graph_and_recalculate(cursor, project_id: int, completed_title: Optional[str] = None) -> None:
    """Delegates graph rebuild & execution priority recalculation to centralized RiskLifecycleService."""
    return RiskLifecycleService.rebuild_graph_and_recalculate(cursor, project_id, completed_title)


class ScopeItemCompletionUpdate(BaseModel):
    completion_status: Optional[str] = None
    deadline: Optional[str] = None
    completion_notes: Optional[str] = None
    resolve_prerequisite_ids: Optional[List[int]] = None
    resolve_prerequisite_names: Optional[List[str]] = None
    resolve_upstream_scope_item_ids: Optional[List[int]] = None

@router.patch("/items/{item_id}/completion")
def update_scope_item_completion(
    project_id: int,
    item_id: int,
    data: ScopeItemCompletionUpdate,
    current_user: dict = Depends(require_roles(["ADMIN", "ENGAGEMENT_MANAGER", "PROJECT_LEAD"])),
    db: mysql.connector.connection.MySQLConnection = Depends(get_db)
):
    verify_project_access(project_id, current_user, db)
    
    item = BaselineRepository.check_scope_item_exists_in_project(db, item_id, project_id)
    if not item:
        raise HTTPException(status_code=404, detail="Scope item not found")
        
    if data.completion_status is not None and data.completion_status not in ["ACTIVE", "COMPLETED", "CANCELLED"]:
        raise HTTPException(status_code=400, detail="Invalid completion status")

    cursor = db.cursor(dictionary=True)
    
    # Fetch old state for the audit log
    cursor.execute("""
        SELECT id, baseline_id, name, scope_item_normalized, milestone, milestone_normalized, completion_status, deadline 
        FROM scope_items 
        WHERE id = %s AND project_id = %s
    """, (item_id, project_id))
    old_item = cursor.fetchone()
    
    if not old_item:
        cursor.close()
        raise HTTPException(status_code=404, detail="Scope item not found")

    item_name = old_item["name"]
    normalized_name = old_item.get("scope_item_normalized") or item_name
    milestone_name = old_item.get("milestone_normalized") or old_item.get("milestone") or item_name
    baseline_id = old_item["baseline_id"]
    resolution_text = (data.completion_notes or "").strip() or f"Marked {data.completion_status} by {current_user.get('email', 'User')}"

    print("\n" + "=" * 60)
    print(f"[DELIVERABLE COMPLETION] Status Update Triggered for Project {project_id}")
    print(f"Deliverable ID: {item_id} | Name: '{item_name}'")
    print(f"Target Status: {data.completion_status} | Deadline: {data.deadline}")
    print(f"Notes / Reason: {resolution_text}")
    print("-" * 60)

    # 1. Perform repository update for the main scope item
    BaselineRepository.update_scope_item_details(
        db, 
        item_id, 
        project_id, 
        data.completion_status, 
        data.deadline
    )

    # 2. Update matching project_milestones record
    if data.completion_status:
        target_m_status = "COMPLETED" if data.completion_status == "COMPLETED" else ("CANCELLED" if data.completion_status == "CANCELLED" else "In Progress")
        cursor.execute("""
            UPDATE project_milestones 
            SET status = %s 
            WHERE project_id = %s AND baseline_id = %s 
              AND (LOWER(TRIM(name)) = LOWER(TRIM(%s)) 
                   OR LOWER(TRIM(name)) = LOWER(TRIM(%s)) 
                   OR LOWER(TRIM(name)) = LOWER(TRIM(%s)))
        """, (target_m_status, project_id, baseline_id, item_name, normalized_name, milestone_name))
        print(f"[PM MILESTONES] Updated matching milestone to status: '{target_m_status}'")

    # 2.5. Update deliverable_progress table so latest_progress stays in sync
    if data.completion_status == "COMPLETED":
        cursor.execute("""
            UPDATE deliverable_progress 
            SET status_code = 'COMPLETED', progress_percentage = 100.0,
                execution_summary = %s
            WHERE project_id = %s AND scope_item_id = %s
        """, (resolution_text, project_id, item_id))
        print(f"[DELIVERABLE PROGRESS] Synchronized deliverable_progress to COMPLETED (100%)")
    elif data.completion_status == "ACTIVE":
        cursor.execute("""
            UPDATE deliverable_progress 
            SET status_code = 'IN_PROGRESS', progress_percentage = 70.0
            WHERE project_id = %s AND scope_item_id = %s
        """, (project_id, item_id))
        print(f"[DELIVERABLE PROGRESS] Reverted deliverable_progress to IN_PROGRESS")

    # 3. Update matching tracker_items for this activity if it exists
    cursor.execute("SELECT id, title, status FROM tracker_items WHERE project_id = %s", (project_id,))
    existing_tracker_rows = cursor.fetchall() or []
    
    if data.completion_status == "COMPLETED":
        for tr in existing_tracker_rows:
            if _is_title_match(tr["title"], item_name) or _is_title_match(tr["title"], normalized_name) or _is_title_match(tr["title"], milestone_name):
                cursor.execute("""
                    UPDATE tracker_items 
                    SET status = 'RESOLVED', execution_status = 'RESOLVED', risk_status = 'RESOLVED',
                        execution_priority_score = 0, risk_score = 0,
                        resolution = %s, resolved_by = %s, resolved_at = NOW() 
                    WHERE id = %s
                """, (resolution_text, current_user.get("id"), tr["id"]))
                print(f"[RISK TRACKER] Resolved activity tracker item #{tr['id']} '{tr['title']}' matching '{item_name}'")
    elif data.completion_status == "ACTIVE":
        for tr in existing_tracker_rows:
            if _is_title_match(tr["title"], item_name) or _is_title_match(tr["title"], normalized_name) or _is_title_match(tr["title"], milestone_name):
                cursor.execute("""
                    UPDATE tracker_items 
                    SET status = 'OPEN', execution_status = 'IN_PROGRESS', risk_status = 'OPEN',
                        resolution = NULL, resolved_by = NULL, resolved_at = NULL 
                    WHERE id = %s
                """, (tr["id"],))
                print(f"[RISK TRACKER] Reopened activity tracker item #{tr['id']} '{tr['title']}' matching '{item_name}'")

    # 4. Resolve selected prerequisite blocker IDs and matching blocker titles in tracker_items
    resolved_prereqs_count = 0
    if data.completion_status == "COMPLETED":
        if data.resolve_prerequisite_ids:
            for prereq_id in data.resolve_prerequisite_ids:
                cursor.execute("""
                    UPDATE tracker_items 
                    SET status = 'RESOLVED', 
                        execution_status = 'RESOLVED',
                        risk_status = 'RESOLVED',
                        execution_priority_score = 0,
                        risk_score = 0,
                        resolution = %s, 
                        resolved_by = %s, 
                        resolved_at = NOW() 
                    WHERE id = %s AND project_id = %s
                """, (f"Prerequisite resolved with deliverable completion: {resolution_text}", current_user.get("id"), prereq_id, project_id))
                resolved_prereqs_count += cursor.rowcount
        
        if data.resolve_prerequisite_names:
            for p_name in data.resolve_prerequisite_names:
                cursor.execute("""
                    UPDATE tracker_items 
                    SET status = 'RESOLVED', 
                        execution_status = 'RESOLVED',
                        risk_status = 'RESOLVED',
                        execution_priority_score = 0,
                        risk_score = 0,
                        resolution = %s, 
                        resolved_by = %s, 
                        resolved_at = NOW() 
                    WHERE project_id = %s AND status = 'OPEN'
                      AND (LOWER(TRIM(title)) = LOWER(TRIM(%s)) OR LOWER(TRIM(title)) LIKE LOWER(CONCAT('%%', %s, '%%')))
                """, (f"Prerequisite resolved with deliverable completion: {resolution_text}", current_user.get("id"), project_id, p_name, p_name))
                resolved_prereqs_count += cursor.rowcount
        
        if resolved_prereqs_count > 0:
            print(f"[RISK TRACKER] Resolved {resolved_prereqs_count} user-selected prerequisite blockers")

    # 5. Resolve selected upstream scope items if requested
    resolved_upstreams_count = 0
    if data.resolve_upstream_scope_item_ids and data.completion_status == "COMPLETED":
        for up_item_id in data.resolve_upstream_scope_item_ids:
            cursor.execute("""
                UPDATE scope_items 
                SET completion_status = 'COMPLETED' 
                WHERE id = %s AND project_id = %s
            """, (up_item_id, project_id))
            cursor.execute("""
                SELECT name, milestone_normalized FROM scope_items WHERE id = %s
            """, (up_item_id,))
            up_row = cursor.fetchone()
            if up_row:
                cursor.execute("""
                    UPDATE project_milestones 
                    SET status = 'COMPLETED' 
                    WHERE project_id = %s AND baseline_id = %s 
                      AND (LOWER(TRIM(name)) = LOWER(TRIM(%s)) OR LOWER(TRIM(name)) = LOWER(TRIM(%s)))
                """, (project_id, baseline_id, up_row["name"], up_row.get("milestone_normalized") or up_row["name"]))
            resolved_upstreams_count += 1
        print(f"[UPSTREAM] Resolved {resolved_upstreams_count} upstream deliverables")

    # 6. Dynamic Graph Propagation across milestone_dependencies
    cursor.execute("""
        SELECT md.parent_milestone_id, md.child_milestone_id, 
               pm_p.status as parent_status, pm_c.status as child_status,
               pm_c.id as child_id, pm_c.name as child_name
        FROM milestone_dependencies md
        JOIN project_milestones pm_p ON md.parent_milestone_id = pm_p.id
        JOIN project_milestones pm_c ON md.child_milestone_id = pm_c.id
        WHERE md.project_id = %s
    """, (project_id,))
    dep_rows = cursor.fetchall()
    
    if dep_rows:
        child_parents = {}
        child_current_status = {}
        child_names = {}
        for row in dep_rows:
            cid = row["child_id"]
            if cid not in child_parents:
                child_parents[cid] = []
                child_current_status[cid] = (row["child_status"] or "Planned").upper()
                child_names[cid] = row["child_name"]
            child_parents[cid].append((row["parent_status"] or "Planned").upper())
            
        for cid, parent_statuses in child_parents.items():
            curr_st = child_current_status[cid]
            if curr_st in ["COMPLETED", "CANCELLED"]:
                continue
                
            all_parents_done = all(pst in ["COMPLETED", "CANCELLED"] for pst in parent_statuses)
            if all_parents_done and curr_st == "BLOCKED":
                cursor.execute("UPDATE project_milestones SET status = 'Planned' WHERE id = %s", (cid,))
                print(f"[GRAPH PROPAGATION] Unblocked milestone '{child_names[cid]}' (All parents completed)")
            elif not all_parents_done and curr_st not in ["BLOCKED", "COMPLETED", "CANCELLED"]:
                cursor.execute("UPDATE project_milestones SET status = 'BLOCKED' WHERE id = %s", (cid,))
                print(f"[GRAPH PROPAGATION] Blocked milestone '{child_names[cid]}' (Parent incomplete)")

    # 6.5. Dynamic Risk Tracker Recalculation using Graph Engine & RiskScoringEngine
    # GRAPH_RECALC FIX: Rebuild runtime dependency graph and re-score open items with RiskScoringEngine
    _rebuild_graph_and_recalculate(cursor, project_id, completed_title=item_name if data.completion_status == "COMPLETED" else None)

    # 7. Log audit event
    details = {
        "item_id": item_id,
        "item_name": item_name,
        "old_status": old_item["completion_status"],
        "new_status": data.completion_status or old_item["completion_status"],
        "notes": resolution_text,
        "resolved_prereqs_count": resolved_prereqs_count,
        "resolved_upstreams_count": resolved_upstreams_count,
        "old_deadline": str(old_item["deadline"]) if old_item["deadline"] else None,
        "new_deadline": data.deadline or (str(old_item["deadline"]) if old_item["deadline"] else None)
    }
    DocumentRepository.log_audit(
        db=db,
        project_id=project_id,
        agent_name="Web UI",
        action="UPDATE_SCOPE_ITEM_COMPLETION",
        entity_type="SCOPE_ITEM",
        entity_id=item_id,
        details_json=json.dumps(details)
    )

    db.commit()
    cursor.close()
    print("=" * 60 + "\n")
    
    return {
        "success": True, 
        "message": f"Scope item updated to {data.completion_status or 'new values'} successfully",
        "resolved_prerequisites": resolved_prereqs_count,
        "resolved_upstreams": resolved_upstreams_count
    }

@router.post("/followup/trigger")
def trigger_followup_reminders(
    project_id: int,
    target_date: Optional[str] = Query(None, description="ISO Date format YYYY-MM-DD to check deliverables due on that day"),
    current_user: dict = Depends(require_roles(["ADMIN", "ENGAGEMENT_MANAGER", "PROJECT_LEAD"])),
    db: mysql.connector.connection.MySQLConnection = Depends(get_db)
):
    verify_project_access(project_id, current_user, db)
    
    from services.followup_scheduler import run_followup_checks
    
    res = run_followup_checks(target_date)
    return res


@router.post("/sweep/trigger")
def trigger_temporal_sweep(
    project_id: int,
    sweep_type: str = Query("ALL", description="Type of sweep to execute: ALL, STALE_SILENCE, or DUE_DELIVERABLES"),
    target_date: Optional[str] = Query(None, description="ISO Date format YYYY-MM-DD for sweep"),
    current_user: dict = Depends(require_roles(["ADMIN", "ENGAGEMENT_MANAGER", "PROJECT_LEAD"])),
    db: mysql.connector.connection.MySQLConnection = Depends(get_db)
):
    verify_project_access(project_id, current_user, db)
    from agents.temporal_sweep_graph import run_temporal_sweep
    return run_temporal_sweep(sweep_date=target_date, sweep_type=sweep_type, project_id=project_id)



@router.get("/step10-analysis")
def get_step10_analysis(
    project_id: int,
    current_user: dict = Depends(get_current_user),
    db: mysql.connector.connection.MySQLConnection = Depends(get_db)
):
    verify_project_access(project_id, current_user, db)
    from services.final_baseline_service import FinalBaselineService
    res = FinalBaselineService.load_validated_final_baseline(project_id=project_id)
    if res.get("status") in ("SUCCESS", "BLOCKED"):
        return {"success": True, "data": res.get("artifact") or res.get("dashboard_payload")}
    return {
        "success": True,
        "data": {
            "status": res.get("status", "NOT_GENERATED"),
            "message": res.get("message", "Step 10 analysis has not been generated yet for this project."),
            "dashboard_payload": None,
        }
    }


@router.get("/final")
def get_final_baseline(
    project_id: int,
    document_id: Optional[int] = Query(None),
    run_id: Optional[str] = Query(None),
    include_audit: bool = Query(False),
    current_user: dict = Depends(get_current_user),
    db: mysql.connector.connection.MySQLConnection = Depends(get_db)
):
    verify_project_access(project_id, current_user, db)
    from services.final_baseline_service import FinalBaselineService
    res = FinalBaselineService.load_validated_final_baseline(
        project_id=project_id,
        document_id=document_id,
        run_id=run_id
    )
    if res.get("status") == "NOT_GENERATED":
        return {
            "success": False,
            "status": "NOT_GENERATED",
            "message": res.get("message", "Final baseline artifact not found or not ready yet."),
            "data": None
        }
    if res.get("status") == "BLOCKED":
        return {
            "success": False,
            "status": "BLOCKED",
            "message": res.get("message", "Baseline failed mandatory validation gates."),
            "validation_errors": res.get("validation_errors", []),
            "data": res.get("artifact")
        }
    if res.get("status") == "FAILED":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=res.get("message", "Baseline artifact corrupted or unparseable.")
        )
    artifact = res.get("artifact") or {}
    try:
        from services.final_baseline_service import FinalBaselineService
        db_readback = FinalBaselineService.readback_and_verify_persisted_baseline(db, project_id, artifact=artifact)
        if db_readback.get("is_valid"):
            artifact["database_persistence"] = {
                "is_persisted": True,
                "baseline_id": db_readback.get("baseline_id"),
                "version": db_readback.get("version"),
                "status": db_readback.get("status"),
                "total_scope_items": db_readback.get("total_scope_items"),
                "milestones_count": db_readback.get("milestones_count"),
                "dag_dependencies_count": db_readback.get("dag_dependencies_count"),
                "reconciled_with_artifact": db_readback.get("reconciled_with_artifact"),
            }
        else:
            artifact["database_persistence"] = {
                "is_persisted": False,
                "message": db_readback.get("message", "Not persisted or incomplete in database.")
            }
    except Exception as dbe:
        artifact["database_persistence"] = {
            "is_persisted": False,
            "error": str(dbe)
        }

    if not include_audit:
        from core.dtos import to_lean_baseline_ui_dto
        data_to_return = to_lean_baseline_ui_dto(artifact, project_id=project_id)
    else:
        data_to_return = artifact

    return {
        "success": True,
        "status": "READY",
        "data": data_to_return
    }


@router.get("/registers")
def get_baseline_registers(
    project_id: int,
    tab: str = Query("roles", regex="^(roles|governance|client_responsibilities|risks)$"),
    current_user: dict = Depends(get_current_user),
    db: mysql.connector.connection.MySQLConnection = Depends(get_db)
):
    verify_project_access(project_id, current_user, db)
    from services.final_baseline_service import FinalBaselineService
    res = FinalBaselineService.load_validated_final_baseline(project_id=project_id)
    artifact = res.get("artifact") or {}

    if tab == "roles":
        raw_roles = artifact.get("roles_register") or []
        grouped_roles: Dict[str, List[Dict[str, Any]]] = {}
        for r in raw_roles:
            role_name = r.get("role_title") or r.get("name") or "Team Member"
            grouped_roles.setdefault(role_name, []).append({
                "candidate_id": r.get("candidate_id"),
                "duty": r.get("duty") or r.get("description") or r.get("name"),
                "party": r.get("party") or r.get("responsibility_owner") or "VENDOR",
                "source_locator": r.get("source_locator"),
                "source_quotation": r.get("source_quotation") or r.get("evidence_text"),
            })
        return {
            "success": True,
            "tab": "roles",
            "count": len(raw_roles),
            "grouped_roles": grouped_roles,
            "roles": raw_roles
        }
    elif tab == "governance":
        gov_items = artifact.get("governance_obligations") or []
        return {
            "success": True,
            "tab": "governance",
            "count": len(gov_items),
            "data": gov_items
        }
    elif tab == "client_responsibilities":
        cr_items = artifact.get("client_responsibilities") or []
        return {
            "success": True,
            "tab": "client_responsibilities",
            "count": len(cr_items),
            "data": cr_items
        }
    elif tab == "risks":
        risk_items = artifact.get("contractual_risks") or []
        return {
            "success": True,
            "tab": "risks",
            "count": len(risk_items),
            "data": risk_items
        }
    return {"success": False, "message": f"Unknown tab: {tab}"}


# ─────────────────────────────────────────────────────────────────────────────
# HITL: Resolve Timeline Contradiction
# POST /api/projects/{project_id}/baseline/hitl-resolve
# POST /api/projects/{project_id}/baseline/timeline-decision
# Body: { "resolution": "CONTRACT_ANCHORED" | "DURATION_ANCHORED" | "PROVISIONAL_STRICT" }
# ─────────────────────────────────────────────────────────────────────────────

class HitlResolutionPayload(BaseModel):
    resolution: str  # "CONTRACT_ANCHORED" | "DURATION_ANCHORED" | "PROVISIONAL_STRICT" (or legacy aliases)
    notes: Optional[str] = None

@router.post("/timeline-decision")
@router.post("/hitl-resolve")
def resolve_hitl_timeline_contradiction(
    project_id: int,
    payload: HitlResolutionPayload,
    current_user: dict = Depends(require_roles(["ENGAGEMENT_MANAGER", "ADMIN"])),
    db: mysql.connector.connection.MySQLConnection = Depends(get_db)
):
    """
    Human-in-the-Loop: Engagement Manager resolves a detected timeline contradiction.

    Option A — CONTRACT_ANCHORED (ENFORCE_MILESTONE_DATES):
        Accept the billing dates as authoritative; phase durations are compressed to fit.
        Warning: TIMELINE_COMPRESSED recorded. Capacity shortfall noted.

    Option B — DURATION_ANCHORED (ENFORCE_PHASE_DURATIONS):
        Accept the phase durations as authoritative. 5 developers fit comfortably.
        Warning: CONTRACT_AMENDMENT_RECOMMENDED recorded.
        Contract facts and billing dates in database remain strictly IMMUTABLE.
        Planning assumption is recorded recommending a contract amendment.

    Option C — PROVISIONAL_STRICT:
        Proceed provisionally without altering planning baseline or contract dates.
        Execution monitoring tracks progress against stricter milestone dates.

    All options clear the HITL block and return the project to BASELINE_PENDING_REVIEW.
    """
    import json as _json
    verify_project_access(project_id, current_user, db)

    # Normalize aliases
    norm_resolution = payload.resolution.upper()
    if norm_resolution == "ENFORCE_MILESTONE_DATES":
        norm_resolution = "CONTRACT_ANCHORED"
    elif norm_resolution == "ENFORCE_PHASE_DURATIONS":
        norm_resolution = "DURATION_ANCHORED"

    allowed = {"CONTRACT_ANCHORED", "DURATION_ANCHORED", "PROVISIONAL_STRICT"}
    if norm_resolution not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid resolution. Must be one of: {sorted(allowed)} (or legacy aliases)"
        )

    cur = db.cursor(dictionary=True)

    # Load the latest draft baseline
    cur.execute(
        "SELECT id, hitl_conflict, status FROM scope_baselines "
        "WHERE project_id = %s ORDER BY id DESC LIMIT 1",
        (project_id,)
    )
    baseline = cur.fetchone()
    if not baseline:
        # Check if a validated final baseline artifact exists; if so, persist draft baseline first
        from services.final_baseline_service import FinalBaselineService
        art_res = FinalBaselineService.load_validated_final_baseline(project_id=project_id)
        if art_res.get("status") in ("READY", "SUCCESS", "PROVISIONAL", "BLOCKED") and art_res.get("artifact"):
            doc_id = art_res.get("artifact", {}).get("document_id")
            if not doc_id:
                cur.execute(
                    "SELECT id FROM documents WHERE project_id = %s AND document_type IN ('EL', 'IFA') ORDER BY id DESC LIMIT 1",
                    (project_id,)
                )
                d_row = cur.fetchone()
                doc_id = d_row["id"] if d_row else None
            if doc_id:
                persist_res = FinalBaselineService.persist_draft_baseline_to_db(db, project_id, doc_id)
                if persist_res.get("baseline_id"):
                    cur.execute(
                        "SELECT id, hitl_conflict, status FROM scope_baselines WHERE id = %s",
                        (persist_res["baseline_id"],)
                    )
                    baseline = cur.fetchone()

    if not baseline:
        cur.close()
        raise HTTPException(status_code=404, detail="No baseline found for this project.")
    if baseline["status"] != "DRAFT":
        cur.close()
        raise HTTPException(status_code=409, detail="Only DRAFT baselines can be resolved via HITL.")

    baseline_id = baseline["id"]

    # Parse existing hitl_conflict
    hc_raw = baseline.get("hitl_conflict")
    hitl_conflict = {}
    if hc_raw:
        try:
            hitl_conflict = _json.loads(hc_raw) if isinstance(hc_raw, str) else hc_raw
        except Exception:
            hitl_conflict = {}

    # Record resolution in hitl_conflict
    hitl_conflict["resolution"] = norm_resolution
    hitl_conflict["resolved_by"] = current_user.get("id")
    hitl_conflict["resolved_at"] = __import__("datetime").datetime.utcnow().isoformat()
    hitl_conflict["resolution_notes"] = payload.notes or ""
    hitl_conflict["has_contradiction"] = False  # Cleared by human decision

    if norm_resolution == "CONTRACT_ANCHORED":
        warning_tag = "TIMELINE_COMPRESSED"
        resolution_label = "Contract-Anchored (milestone dates enforced; phases compressed to fit window)"
        hitl_conflict["planning_assumption"] = "Milestone dates strictly enforced; developer capacity must be expanded or scope compressed."
    elif norm_resolution == "DURATION_ANCHORED":
        warning_tag = "CONTRACT_AMENDMENT_RECOMMENDED"
        resolution_label = "Duration-Anchored (stated phase durations enforced; 5 developers fit; contract amendment recommended)"
        hitl_conflict["planning_assumption"] = "Contract amendment recommended; contract billing terms unchanged."
    else:  # PROVISIONAL_STRICT
        warning_tag = "PROVISIONAL_STRICT_MONITORING"
        resolution_label = "Proceed Provisionally (stricter milestone alerts active during execution)"
        hitl_conflict["planning_assumption"] = "Proceeding provisionally; alerts track against stricter milestone dates."

    hitl_conflict["warning_tag"] = warning_tag

    # ── FIX 1: Apply human decision to baseline artifact and update plan ──
    from services.final_baseline_service import FinalBaselineService
    from services.timeline_contradiction_detector import apply_timeline_scenario
    from services.project_plan_service import ProjectPlanService

    updated_art = None
    try:
        art_res = FinalBaselineService.load_validated_final_baseline(project_id=project_id)
        if art_res.get("status") in ("READY", "SUCCESS", "PROVISIONAL", "BLOCKED") and art_res.get("artifact"):
            raw_art = art_res["artifact"]
            updated_art = apply_timeline_scenario(
                artifact=raw_art,
                resolution=norm_resolution,
                notes=payload.notes or "",
                user_id=current_user.get("id"),
            )
            updated_art["requires_hitl"] = False
            FinalBaselineService.save_atomic_and_verify(updated_art)
    except Exception as art_err:
        print(f"[HITL Resolve] Artifact update warning: {art_err}")

    # Update scope_items with the chosen scenario's predicted dates
    if updated_art:
        wis = updated_art.get("work_items") or updated_art.get("scope_items") or []
        for wi in wis:
            p_start = wi.get("planned_start") or wi.get("predicted_start_date") or wi.get("start_date")
            p_end = wi.get("planned_end") or wi.get("predicted_deadline") or wi.get("estimated_deadline") or wi.get("deadline")
            prov = wi.get("date_provenance") or "PHASE_WINDOW"
            try:
                cur.execute(
                    """
                    UPDATE scope_items 
                    SET estimated_start_date = %s,
                        estimated_deadline = %s,
                        date_provenance = %s
                    WHERE baseline_id = %s AND (id = %s OR name = %s)
                    """,
                    (
                        str(p_start)[:10] if p_start else None,
                        str(p_end)[:10] if p_end else None,
                        prov,
                        baseline_id,
                        wi.get("id") or 0,
                        wi.get("name") or "",
                    )
                )
            except Exception:
                pass

        # Create new plan version in project_plans table
        try:
            ProjectPlanService._ensure_tables(db)
            cur.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 AS next_ver FROM project_plans WHERE project_id = %s",
                (project_id,)
            )
            ver_row = cur.fetchone()
            next_ver = ver_row["next_ver"] if ver_row else 1
            cur.execute(
                """
                INSERT INTO project_plans (project_id, baseline_id, version, status, is_provisional, plan_data)
                VALUES (%s, %s, %s, 'PROVISIONAL', 1, %s)
                """,
                (project_id, baseline_id, next_ver, _json.dumps(updated_art, default=str))
            )
        except Exception as plan_ex:
            print(f"[HITL Resolve] project_plans insert warning: {plan_ex}")

    # Persist resolution and clear HITL block
    cur.execute(
        "UPDATE scope_baselines SET hitl_conflict = %s WHERE id = %s",
        (_json.dumps(hitl_conflict, default=str), baseline_id)
    )
    cur.execute(
        "UPDATE projects SET monitoring_status = 'BASELINE_PENDING_REVIEW' WHERE id = %s",
        (project_id,)
    )
    db.commit()
    cur.close()

    return {
        "success": True,
        "message": (
            f"Timeline conflict resolved: {resolution_label}. "
            f"Warning '{warning_tag}' recorded. "
            f"Project is now BASELINE_PENDING_REVIEW — you may approve the baseline."
        ),
        "resolution": norm_resolution,
        "warning_tag": warning_tag,
        "planning_assumption": hitl_conflict.get("planning_assumption"),
        "baseline_id": baseline_id,
    }

