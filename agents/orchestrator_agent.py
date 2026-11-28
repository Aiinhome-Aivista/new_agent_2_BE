from agents.status_ingestion_agent import StatusIngestionAgent
from services.document_processing_pipeline import DocumentProcessingPipeline
from typing import Callable, Optional
import datetime
import re


class OrchestratorAgent:
    @classmethod
    def run_workflow(cls, project_id: int, document_id: int, text: str, db_cursor,
                     emit: Optional[Callable[[str, int], None]] = None):
        """
        Coordinates the document monitoring workflow.
        Follows the Plan-and-Execute pattern:
        1. Delegates parsing to StatusIngestionAgent.
        2. Manages state by inserting basic activities and requests into the database.
        3. Delegates advanced risk evaluation to RiskEvaluationAgent.

        emit(step_name, progress_percent) — optional SSE callback.
        If provided, progress events are streamed to the client in real time.
        If not provided, runs silently (backward compatible with /process endpoint).
        """
        def _emit(step: str, pct: int):
            if emit:
                emit(step, pct)

        # ── Step 0: Validate Document Order ─────────────────────────────────────
        from agents.execution_pipeline import TransitionValidator
        if not TransitionValidator.validate_document_order(db_cursor, project_id, document_id):
            print(f"Stale document detected (ID {document_id}). Aborting workflow to prevent regressions.")
            _emit("Stale Document Ignored", 100)
            return

        # ── Unified Single-Pass Document Pipeline ──────────────────────────────
        # Replaces the legacy duplicate StatusIngestionAgent pass. Fact extraction,
        # activity persistence, deterministic classification, and risk evaluation
        # are performed in a single optimized pass.
        try:
            DocumentProcessingPipeline.process_document(
                project_id=project_id,
                document_id=document_id,
                text=text,
                db_cursor=db_cursor,
                emit=emit
            )
        except Exception as e:
            print(f"Warning: Multi-Agent risk evaluation failed. Termination handled gracefully. Error: {e}")
            raise e

    @classmethod
    def _persist_ingested_data(cls, project_id: int, document_id: int, extracted_data: dict, db_cursor):
        """
        Helper function to persist the ingested activities and requests.
        Returns maps mapping lowered clean names to database IDs.
        """
        activity_map = {}
        request_map = {}

        # --- 0. Clean up old data for this document ---
        db_cursor.execute("DELETE FROM project_activities WHERE document_id = %s", (document_id,))
        db_cursor.execute("DELETE FROM tracker_items WHERE source_document_id = %s", (document_id,))
        db_cursor.execute("DELETE FROM new_requests WHERE document_id = %s", (document_id,))
        
        # --- 1. Process Activities ---
        activity_items = extracted_data.get("activities", []) or extracted_data.get("extractions", []) or extracted_data.get("raw_activities", [])
        for item in activity_items:
            name = str(item.get("activity_name") or item.get("activity") or item.get("statement") or "Unknown").strip()
            if not name or name.lower() == "unknown":
                continue
            desc = str(item.get("description") or item.get("source_sentence") or item.get("evidence_text") or "").strip()
            raw_deadline = item.get("mentioned_deadline") or item.get("due_date")
            raw_status = item.get("activity_status") or item.get("status") or item.get("execution_status")
            raw_owner = item.get("owner") or item.get("requested_by")
            raw_evidence = str(item.get("evidence_text") or item.get("source_sentence") or "").strip()
            raw_confidence = item.get("confidence")

            cleaned_deadline = str(raw_deadline).strip() if raw_deadline and str(raw_deadline).upper() not in ["N/A", "NONE", "NULL", "UNKNOWN", ""] else None
            cleaned_progress = float(item["progress_percentage"]) if item.get("progress_percentage") is not None else None
            cleaned_status = str(raw_status).upper().strip().replace(' ', '_') if raw_status else "UNKNOWN"
            cleaned_confidence = float(raw_confidence) if raw_confidence is not None else 0.8
            
            sql = """INSERT INTO project_activities 
                     (project_id, document_id, activity_name, description, activity_status, progress_percentage, requested_by, owner, mentioned_deadline, source_page, source_section, evidence_text, confidence)
                     VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""
            db_cursor.execute(sql, (
                project_id, document_id, name, desc,
                cleaned_status, cleaned_progress, item.get("requested_by"),
                raw_owner, cleaned_deadline, item.get("source_page"),
                item.get("source_section"), raw_evidence, cleaned_confidence
            ))
            activity_id = db_cursor.lastrowid
            activity_map[name.lower().strip()] = activity_id

            # If classification type indicates a new request / scope change, also persist in new_requests
            if str(item.get("classification_type", "")).upper() in ("SCOPE_CHANGE", "NEW_REQUEST"):
                req_sql = """INSERT INTO new_requests
                             (project_id, document_id, request_name, requested_by, request_status, source_page, evidence_text)
                             VALUES (%s, %s, %s, %s, 'DETECTED', %s, %s)"""
                db_cursor.execute(req_sql, (
                    project_id, document_id, name, raw_owner,
                    item.get("source_page"), raw_evidence
                ))
                request_map[name.lower().strip()] = db_cursor.lastrowid

        # --- 2. Process Dedicated New Requests (if present) ---
        for item in extracted_data.get("new_requests", []):
            name = item.get("request_name", "Unknown")
            if name.lower().strip() not in request_map:
                sql = """INSERT INTO new_requests
                         (project_id, document_id, request_name, requested_by, request_status, source_page, evidence_text)
                         VALUES (%s, %s, %s, %s, 'DETECTED', %s, %s)"""
                db_cursor.execute(sql, (
                    project_id, document_id, name, item.get("requested_by"),
                    item.get("source_page"), item.get("evidence_text", "")
                ))
                request_id = db_cursor.lastrowid
                request_map[name.lower().strip()] = request_id

        return activity_map, request_map

