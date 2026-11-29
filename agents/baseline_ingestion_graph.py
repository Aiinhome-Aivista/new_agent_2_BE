"""
LangGraph Orchestration — baseline_ingestion_graph.py

Defines BaselineIngestionState (the typed contract baseline state) and the compiled
baseline ingestion graph singleton used by run_baseline_pipeline().

Decomposed 11-node architecture:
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

Routing Topology:
  START -> parse_document -> detect_sections -> extract_candidates
        -> scope_structuring -> safety_gate -> traceability_audit
        -> contract_ambiguity -> milestones_and_dag -> recurring_commitments
        -> contractual_risk -> final_synthesis_and_persist -> END
        +-- [pipeline_error] -> END
"""

import os
import sys
import json
import time
import uuid
import shutil
import tempfile
import traceback
from datetime import datetime, timezone
from typing import TypedDict, Optional, Any, List, Dict, Callable

from langgraph.graph import StateGraph, END
from services.telemetry_service import telemetry
from services.langchain_service import LangChainService
from core.structured_logger import agent_logger


# ── Pipeline State ─────────────────────────────────────────────────────────────

class BaselineIngestionState(TypedDict, total=False):
    # Inputs
    project_id: int
    document_id: int
    mode: str
    execution_mode: str
    db_conn: Any
    logger: Any
    emit: Optional[Any]

    # Run metadata & paths
    run_id: str
    timestamp_str: str
    logs_dir: str
    is_inspection_mode: bool
    step5_mode: str

    # Document metadata
    doc: Optional[dict]
    doc_name: str
    doc_type: str
    storage_key: str

    # Node 1: Document Parsing & Text Extraction (Step 1)
    chunks: Optional[list]
    total_chars: int
    step1_time: float
    step1_3_run_log: Optional[str]

    # Node 2: Scope Section Detection (Step 2)
    chunks_with_sections: Optional[list]
    section_stats: Optional[dict]
    step2_time: float

    # Node 3: Candidate Scope Extraction (Step 3)
    raw_candidates: Optional[list]
    coverage_audit: Optional[dict]
    diagnostic_artifact: Optional[dict]
    step3_time: float

    # Node 4: Scope Classification & Structuring (Step 4)
    step4_results: Optional[dict]
    step4_time: float

    # Node 5: Baseline Preparation & Safety Gate (Step 5)
    step5_results: Optional[dict]
    step5_time: float

    # Node 6: Traceability & Coverage Audit (Step 6)
    step6_results: Optional[dict]
    step6_time: float

    # Node 7: Ambiguity & Contract Gap Analysis (Step 7)
    step7_results: Optional[dict]
    step7_time: float

    # Node 8: Project Milestones & DAG Dependencies (Step 8)
    step8_results: Optional[dict]
    step8_time: float

    # Node 9: Recurring Commitments Detection & Expansion (Step 9)
    step9_results: Optional[dict]
    step9_time: float

    # Node 10: Initial Contractual Risk Assessment (Risk Lifecycle)
    initial_risk_assessment: Optional[dict]
    risk_time: float

    # Node 11: Final Synthesis, Artifacts Consolidation & Persistence (Step 10)
    step10_results: Optional[dict]
    step10_time: float
    step_data_map: Optional[dict]
    grouped_results: Optional[dict]
    final_artifact: Optional[dict]
    final_save_report: Optional[dict]
    persist_report: Optional[dict]

    # Status / Output
    pipeline_error: Optional[str]
    is_completed: bool


# ── NODE 1: Document Parsing & Text Extraction ───────────────────────────────
def node_parse_document(state: BaselineIngestionState) -> BaselineIngestionState:
    """
    Node 1 (Step 1): Document Parsing & Text Extraction.
    Downloads document from storage, parses into structured chunks via Docling/MarkItDown,
    and indexes chunks in ChromaDB vector store.
    """
    with telemetry.span("node_parse_document", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        t_step1 = time.time()
        logger = state.get('logger')
        try:
            # Enable LangSmith native tracing
            LangChainService.setup_langsmith_tracing()

            from repositories.baseline_repository import BaselineRepository
            from services.storage_service import StorageService
            from services.document_service import DocumentService
            from services.chroma_service import ChromaService
            from services.rag_service import RAGService

            project_id = state['project_id']
            document_id = state['document_id']
            mode = state.get('mode', 'DEEP_SCAN')
            db_conn = state.get('db_conn')

            # Fetch document record
            doc = BaselineRepository.get_document(db_conn, document_id, project_id) if db_conn else None
            if not doc:
                raise RuntimeError(f"Document {document_id} for project {project_id} not found in database.")

            doc_name = doc.get('document_name', doc.get('storage_key', 'Unknown'))
            doc_type = doc.get('document_type', 'EL')
            storage_key = doc.get('storage_key', 'Unknown')
            state['doc'] = doc
            state['doc_name'] = doc_name
            state['doc_type'] = doc_type
            state['storage_key'] = storage_key

            # Setup run ID, timestamp, logs directory
            timestamp_str = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            run_id = f"run_{timestamp_str}_{uuid.uuid4().hex[:6]}"
            logs_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "logs"))
            try:
                os.makedirs(logs_dir, exist_ok=True)
            except Exception:
                pass

            state['run_id'] = run_id
            state['timestamp_str'] = timestamp_str
            state['logs_dir'] = logs_dir

            inspection_mode = os.getenv("BASELINE_INSPECTION_MODE", "true").lower() in ("true", "1", "yes")
            state['is_inspection_mode'] = inspection_mode
            state['step5_mode'] = os.getenv("STEP5_EXECUTION_MODE", "DRY_RUN")

            if logger:
                logger.banner(">> [BASELINE EXTRACTION PIPELINE: LANGGRAPH] Starting Scope Extraction")
                logger.input("Project ID", project_id)
                logger.input("Document ID", document_id)
                logger.input("Document Name", doc_name)
                logger.input("Document Type", doc_type)
                logger.input("Extraction Mode", mode)
                logger.input("Storage Key", storage_key)
                logger.step_start(1, "Document Parsing & Text Extraction")

            # Parse document via temporary download
            ext = os.path.splitext(storage_key)[1].lower() or ".docx"
            temp_path = os.path.join(tempfile.gettempdir(), f"temp_{uuid.uuid4()}{ext}")
            try:
                StorageService.download_to_temp_file(storage_key, temp_path)
                chunks = DocumentService.parse_document(temp_path, ext)
            finally:
                if os.path.exists(temp_path):
                    try:
                        os.remove(temp_path)
                    except Exception:
                        pass

            total_chars = sum(len(c.get("text", "")) for c in chunks)
            state['chunks'] = chunks
            state['total_chars'] = total_chars

            # Ensure ChromaDB vector indexing
            try:
                coll = ChromaService.get_collection()
                if coll:
                    existing = coll.get(
                        where={"$and": [{"project_id": {"$eq": project_id}}, {"document_id": {"$eq": document_id}}]},
                        limit=1,
                    )
                    if not (existing.get("ids") or []):
                        RAGService.index_document(project_id, document_id, doc_name, doc_type, chunks)
            except Exception as idx_err:
                if logger:
                    logger.log(f"Notice: Non-fatal vector indexing check: {idx_err}", level="WARN")

            step1_time = time.time() - t_step1
            state['step1_time'] = step1_time
            if logger:
                logger.output("Total Chunks Created", len(chunks))
                logger.output("Total Characters Extracted", total_chars)
                logger.step_end(1, "Document Parsing & Text Extraction", step1_time)

            if state.get('emit'):
                state['emit']("Document Parsed & Chunks Created", 15)

        except Exception as e:
            state['pipeline_error'] = f"node_parse_document: {e}"
            agent_logger.error(f"[BaselineGraph] ERROR in node_parse_document: {e}", exc_info=True)
            if logger:
                logger.error("Step 1: Document Parsing & Text Extraction", str(e), traceback.format_exc())
        return state


# ── NODE 2: Scope Section Detection ──────────────────────────────────────────
def node_detect_sections(state: BaselineIngestionState) -> BaselineIngestionState:
    """
    Node 2 (Step 2): Scope Section Detection.
    Executes deterministic structural heading detection on chunk boundaries.
    """
    with telemetry.span("node_detect_sections", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        t_step2 = time.time()
        logger = state.get('logger')
        try:
            from services.scope_section_detector import ScopeSectionDetector

            chunks = state.get('chunks') or []
            if logger:
                logger.step_start(2, "Scope Section Detection")
                logger.input("Input Chunks Count", len(chunks))

            chunks_with_sections, section_stats = ScopeSectionDetector.detect_sections_with_stats(chunks)
            step2_time = time.time() - t_step2

            state['chunks_with_sections'] = chunks_with_sections
            state['section_stats'] = section_stats
            state['step2_time'] = step2_time

            if logger:
                logger.output("Categories Defined in Taxonomy", section_stats.get("categories_defined", 0))
                logger.output("Distinct Categories Detected in Document", section_stats.get("categories_detected", 0))
                logger.output("Total Sectioned Segments Created", len(chunks_with_sections))
                logger.step_end(2, "Scope Section Detection", step2_time)

            if state.get('emit'):
                state['emit']("Detecting Scope Sections", 25)

        except Exception as e:
            state['pipeline_error'] = f"node_detect_sections: {e}"
            agent_logger.error(f"[BaselineGraph] ERROR in node_detect_sections: {e}", exc_info=True)
            if logger:
                logger.error("Step 2: Scope Section Detection", str(e), traceback.format_exc())
        return state


# ── NODE 3: Candidate Scope Extraction (Map-Reduce DeepScan) ─────────────────
def node_extract_candidates(state: BaselineIngestionState) -> BaselineIngestionState:
    """
    Node 3 (Step 3): Candidate Scope Extraction.
    Executes DEEP_SCAN Map-Reduce with Heatmap and Action/Entity Protection.
    Builds diagnostic baseline inspection artifact.
    """
    with telemetry.span("node_extract_candidates", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        t_step3 = time.time()
        logger = state.get('logger')
        try:
            from services.deep_scan_extractor import DeepScanExtractor

            project_id = state['project_id']
            document_id = state['document_id']
            doc_type = state.get('doc_type', 'EL')
            chunks = state.get('chunks') or []
            chunks_with_sections = state.get('chunks_with_sections') or []
            section_stats = state.get('section_stats') or {}
            mode = state.get('mode', 'DEEP_SCAN')

            if logger:
                logger.step_start(3, "Candidate Scope Extraction")
                logger.input("Sectioned Chunks Count", len(chunks_with_sections))
                logger.input("Extraction Mode", mode)

            raw_candidates, coverage_audit = DeepScanExtractor.extract_candidates_with_coverage(
                project_id=project_id,
                document_id=document_id,
                document_type=doc_type,
                parsed_chunks=chunks,
                sectioned_chunks=chunks_with_sections,
                logger=logger,
            )
            step3_time = time.time() - t_step3

            state['raw_candidates'] = raw_candidates
            state['coverage_audit'] = coverage_audit
            state['step3_time'] = step3_time

            # Build diagnostic artifact
            timestamp_str = state.get('timestamp_str', '')
            logs_dir = state.get('logs_dir', '')
            total_chars = state.get('total_chars', 0)
            doc_name = state.get('doc_name', 'demo_EL.docx')

            diagnostic_artifact = {
                "project_id": project_id,
                "document_id": document_id,
                "document_name": doc_name,
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "extraction_mode": mode,
                "step1_document_parsing": {
                    "total_chunks_extracted": len(chunks),
                    "total_characters_extracted": total_chars,
                    "sample_preview": chunks[0].get("text", "")[:200] if chunks else "",
                },
                "step2_section_detection": {
                    "categories_defined": section_stats.get("categories_defined", 16),
                    "categories_detected": section_stats.get("categories_detected", len(section_stats.get("detected_sections", []))),
                    "detected_sections": section_stats.get("detected_sections", []),
                    "unmapped_headings": section_stats.get("unmapped_headings", []),
                    "total_segments": len(chunks_with_sections),
                },
                "step3_candidate_extraction": {
                    "total_canonical_candidates": len(raw_candidates),
                    "candidates": raw_candidates,
                    "coverage_audit": coverage_audit,
                },
            }
            state['diagnostic_artifact'] = diagnostic_artifact

            # Save inspection artifact JSON
            if logs_dir:
                try:
                    insp_path = os.path.join(logs_dir, f"baseline_inspection_p{project_id}_d{document_id}_{timestamp_str}.json")
                    with open(insp_path, "w", encoding="utf-8") as f:
                        json.dump(diagnostic_artifact, f, indent=2, default=str)
                except Exception as art_err:
                    agent_logger.warning(f"[BaselineGraph] Could not write diagnostic JSON: {art_err}")

            if logger:
                logger.output("Canonical Candidates Extracted", len(raw_candidates))
                logger.step_end(3, "Candidate Scope Extraction", step3_time)

            if state.get('emit'):
                state['emit']("Extracting Scope Candidates", 40)

        except Exception as e:
            state['pipeline_error'] = f"node_extract_candidates: {e}"
            agent_logger.error(f"[BaselineGraph] ERROR in node_extract_candidates: {e}", exc_info=True)
            if logger:
                logger.error("Step 3: Candidate Scope Extraction", str(e), traceback.format_exc())
        return state


# ── NODE 4: Scope Classification & Structuring ───────────────────────────────
def node_scope_structuring(state: BaselineIngestionState) -> BaselineIngestionState:
    """
    Node 4 (Step 4): Scope Item Classification & Structuring.
    Invokes Step4Inspector to classify candidates as DELIVERABLE, EXCLUSION, ASSUMPTION, SLA.
    """
    with telemetry.span("node_scope_structuring", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        t_step4 = time.time()
        logger = state.get('logger')
        try:
            from services.step4_inspector import Step4Inspector

            project_id = state['project_id']
            document_id = state['document_id']
            doc_name = state.get('doc_name', 'demo_EL.docx')
            diagnostic_artifact = state.get('diagnostic_artifact') or {}
            raw_candidates = state.get('raw_candidates') or diagnostic_artifact.get('step3_candidate_extraction', {}).get('candidates', [])
            run_id = state.get('run_id', '')
            timestamp_str = state.get('timestamp_str', '')
            logs_dir = state.get('logs_dir', '')

            if logger:
                logger.step_start(4, "Scope Item Classification & Structuring")

            step3_json_path = os.path.join(logs_dir, f"baseline_inspection_p{project_id}_d{document_id}_{timestamp_str}.json") if logs_dir else ""
            step3_log_path = os.path.join(logs_dir, f"baseline_p{project_id}_d{document_id}_{timestamp_str}.log") if logs_dir else ""

            step4_results = Step4Inspector.execute_inspection(
                project_id=project_id,
                document_id=document_id,
                doc_name=doc_name,
                raw_candidates=raw_candidates,
                step3_artifact=diagnostic_artifact,
                step3_json_path=step3_json_path,
                step3_log_path=step3_log_path,
                run_id=run_id,
                timestamp_str=timestamp_str,
                logs_dir=logs_dir,
            )
            step4_time = time.time() - t_step4

            state['step4_results'] = step4_results
            state['step4_time'] = step4_time

            if logger:
                logger.output("Step 4 Classified Items Breakdown", step4_results.get("scope_breakdown", {}))
                logger.step_end(4, "Scope Item Classification & Structuring", step4_time)

            if state.get('emit'):
                state['emit']("Classifying Scope Items", 55)

        except Exception as e:
            state['pipeline_error'] = f"node_scope_structuring: {e}"
            agent_logger.error(f"[BaselineGraph] ERROR in node_scope_structuring: {e}", exc_info=True)
            if logger:
                logger.error("Step 4: Scope Classification & Structuring", str(e), traceback.format_exc())
        return state


# ── NODE 5: Baseline Preparation & Safety Gate ───────────────────────────────
def node_safety_gate(state: BaselineIngestionState) -> BaselineIngestionState:
    """
    Node 5 (Step 5): Scope Baseline Preparation & Persistence Safety Gate.
    Validates scope boundaries, exclusions, dependencies, and safety gates.
    """
    with telemetry.span("node_safety_gate", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        t_step5 = time.time()
        logger = state.get('logger')
        try:
            from services.step5_inspector import Step5Inspector

            project_id = state['project_id']
            document_id = state['document_id']
            doc_name = state.get('doc_name', 'demo_EL.docx')
            step4_results = state.get('step4_results') or {}
            run_id = state.get('run_id', '')
            timestamp_str = state.get('timestamp_str', '')
            logs_dir = state.get('logs_dir', '')
            step5_mode = state.get('step5_mode', 'DRY_RUN')
            db_conn = state.get('db_conn')

            if logger:
                logger.step_start(5, "Scope Baseline Preparation & Persistence Safety Gate")

            step5_results = Step5Inspector.execute_inspection(
                project_id=project_id,
                document_id=document_id,
                doc_name=doc_name,
                step4_artifact=step4_results.get("step4_artifact") or {},
                step4_json_path=step4_results.get("step4_run_json_path"),
                step4_log_path=step4_results.get("step4_log_path"),
                run_id=run_id,
                timestamp_str=timestamp_str,
                logs_dir=logs_dir,
                mode=step5_mode,
                db_conn=None if step5_mode == "DRY_RUN" else db_conn,
            )
            step5_time = time.time() - t_step5

            state['step5_results'] = step5_results
            state['step5_time'] = step5_time

            if logger:
                logger.output("Step 5 Safety Gate Verdict", step5_results.get("verdict", "N/A"))
                logger.step_end(5, "Scope Baseline Preparation & Persistence Safety Gate", step5_time)

            if state.get('emit'):
                state['emit']("Preparing Baseline & Safety Gate", 70)

        except Exception as e:
            state['pipeline_error'] = f"node_safety_gate: {e}"
            agent_logger.error(f"[BaselineGraph] ERROR in node_safety_gate: {e}", exc_info=True)
            if logger:
                logger.error("Step 5: Baseline Preparation & Safety Gate", str(e), traceback.format_exc())
        return state


# ── NODE 6: Traceability & Coverage Audit ─────────────────────────────────────
def node_traceability_audit(state: BaselineIngestionState) -> BaselineIngestionState:
    """
    Node 6 (Step 6): Traceability & Coverage Audit.
    Verifies bidirectional source locators, verbatim quotes, and chunk coverage.
    """
    with telemetry.span("node_traceability_audit", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        t_step6 = time.time()
        logger = state.get('logger')
        try:
            from services.step6_tracer import Step6Tracer

            project_id = state['project_id']
            document_id = state['document_id']
            doc_name = state.get('doc_name', 'demo_EL.docx')
            diagnostic_artifact = state.get('diagnostic_artifact') or {}
            step4_results = state.get('step4_results') or {}
            step5_results = state.get('step5_results') or {}
            run_id = state.get('run_id', '')
            timestamp_str = state.get('timestamp_str', '')
            logs_dir = state.get('logs_dir', '')

            if logger:
                logger.step_start(6, "Traceability & Coverage Audit")

            step6_results = Step6Tracer.execute_inspection(
                project_id=project_id,
                document_id=document_id,
                doc_name=doc_name,
                step3_artifact=diagnostic_artifact,
                step4_artifact=step4_results.get("step4_artifact") or {},
                step5_artifact=step5_results.get("step5_artifact") or {},
                run_id=run_id,
                timestamp_str=timestamp_str,
                logs_dir=logs_dir,
            )
            step6_time = time.time() - t_step6

            state['step6_results'] = step6_results
            state['step6_time'] = step6_time

            if logger:
                logger.output("Step 6 Traceability Score", step6_results.get("verdict", "N/A"))
                logger.step_end(6, "Traceability & Coverage Audit", step6_time)

            if state.get('emit'):
                state['emit']("Auditing Traceability & Coverage", 78)

        except Exception as e:
            state['pipeline_error'] = f"node_traceability_audit: {e}"
            agent_logger.error(f"[BaselineGraph] ERROR in node_traceability_audit: {e}", exc_info=True)
            if logger:
                logger.error("Step 6: Traceability & Coverage Audit", str(e), traceback.format_exc())
        return state


# ── NODE 7: Ambiguity & Contract Gap Analysis ─────────────────────────────────
def node_contract_ambiguity(state: BaselineIngestionState) -> BaselineIngestionState:
    """
    Node 7 (Step 7): Ambiguity & Contract Gap Analysis.
    Detects ambiguous terminology, unassigned SLAs, missing ownership, and gaps.
    """
    with telemetry.span("node_contract_ambiguity", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        t_step7 = time.time()
        logger = state.get('logger')
        try:
            from services.step7_analyzer import Step7Analyzer

            project_id = state['project_id']
            document_id = state['document_id']
            doc_name = state.get('doc_name', 'demo_EL.docx')
            diagnostic_artifact = state.get('diagnostic_artifact') or {}
            step4_results = state.get('step4_results') or {}
            step5_results = state.get('step5_results') or {}
            step6_results = state.get('step6_results') or {}
            run_id = state.get('run_id', '')
            timestamp_str = state.get('timestamp_str', '')
            logs_dir = state.get('logs_dir', '')

            if logger:
                logger.step_start(7, "Ambiguity & Gap Analysis")

            step7_results = Step7Analyzer.execute_inspection(
                project_id=project_id,
                document_id=document_id,
                doc_name=doc_name,
                step3_artifact=diagnostic_artifact,
                step4_artifact=step4_results.get("step4_artifact") or {},
                step5_artifact=step5_results.get("step5_artifact") or {},
                step6_artifact=step6_results.get("step6_artifact") or {},
                run_id=run_id,
                timestamp_str=timestamp_str,
                logs_dir=logs_dir,
            )
            step7_time = time.time() - t_step7

            state['step7_results'] = step7_results
            state['step7_time'] = step7_time

            if logger:
                logger.output("Step 7 Ambiguities Analyzed", step7_results.get("verdict", "N/A"))
                logger.step_end(7, "Ambiguity & Gap Analysis", step7_time)

            if state.get('emit'):
                state['emit']("Analyzing Ambiguities & Gaps", 82)

        except Exception as e:
            state['pipeline_error'] = f"node_contract_ambiguity: {e}"
            agent_logger.error(f"[BaselineGraph] ERROR in node_contract_ambiguity: {e}", exc_info=True)
            if logger:
                logger.error("Step 7: Ambiguity & Gap Analysis", str(e), traceback.format_exc())
        return state


# ── NODE 8: Project Milestones & DAG Dependencies ─────────────────────────────
def node_milestones_and_dag(state: BaselineIngestionState) -> BaselineIngestionState:
    """
    Node 8 (Step 8): Project Milestones & DAG Dependencies.
    Extracts milestone anchors, builds dependencies, and runs acyclic DAG cycle validation.
    """
    with telemetry.span("node_milestones_and_dag", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        t_step8 = time.time()
        logger = state.get('logger')
        try:
            from services.step8_inspector import Step8Inspector

            project_id = state['project_id']
            document_id = state['document_id']
            doc_name = state.get('doc_name', 'demo_EL.docx')
            step4_results = state.get('step4_results') or {}
            step5_results = state.get('step5_results') or {}
            step6_results = state.get('step6_results') or {}
            step7_results = state.get('step7_results') or {}
            run_id = state.get('run_id', '')
            timestamp_str = state.get('timestamp_str', '')
            logs_dir = state.get('logs_dir', '')
            step5_mode = state.get('step5_mode', 'DRY_RUN')

            if logger:
                logger.step_start(8, "Project Milestones & DAG Dependencies")

            step8_results = Step8Inspector.execute_inspection(
                project_id=project_id,
                document_id=document_id,
                doc_name=doc_name,
                step4_artifact=step4_results.get("step4_artifact") or {},
                step5_artifact=step5_results.get("step5_artifact") or {},
                step6_artifact=step6_results.get("step6_artifact") or {},
                step7_artifact=step7_results.get("step7_artifact") or {},
                run_id=run_id,
                timestamp_str=timestamp_str,
                logs_dir=logs_dir,
                mode=step5_mode,
            )
            step8_time = time.time() - t_step8

            state['step8_results'] = step8_results
            state['step8_time'] = step8_time

            if logger:
                logger.output("Step 8 Milestones & DAG Status", step8_results.get("verdict", "N/A"))
                logger.step_end(8, "Project Milestones & DAG Dependencies", step8_time)

            if state.get('emit'):
                state['emit']("Building Milestone Dependencies", 88)

        except Exception as e:
            state['pipeline_error'] = f"node_milestones_and_dag: {e}"
            agent_logger.error(f"[BaselineGraph] ERROR in node_milestones_and_dag: {e}", exc_info=True)
            if logger:
                logger.error("Step 8: Milestones & DAG Dependencies", str(e), traceback.format_exc())
        return state


# ── NODE 9: Recurring Commitments Detection & Expansion ───────────────────────
def node_recurring_commitments(state: BaselineIngestionState) -> BaselineIngestionState:
    """
    Node 9 (Step 9): Recurring Commitments Detection & Expansion.
    Detects reporting cadences, governance meetings, SLAs, and recurring obligations.
    """
    with telemetry.span("node_recurring_commitments", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        t_step9 = time.time()
        logger = state.get('logger')
        try:
            from services.step9_inspector import Step9Inspector

            project_id = state['project_id']
            document_id = state['document_id']
            doc_name = state.get('doc_name', 'demo_EL.docx')
            step4_results = state.get('step4_results') or {}
            step5_results = state.get('step5_results') or {}
            step8_results = state.get('step8_results') or {}
            run_id = state.get('run_id', '')
            timestamp_str = state.get('timestamp_str', '')
            logs_dir = state.get('logs_dir', '')
            step5_mode = state.get('step5_mode', 'DRY_RUN')

            if logger:
                logger.step_start(9, "Recurring Commitments Detection & Expansion")

            step9_results = Step9Inspector.execute_inspection(
                project_id=project_id,
                document_id=document_id,
                doc_name=doc_name,
                step4_artifact=step4_results.get("step4_artifact") or {},
                step5_artifact=step5_results.get("step5_artifact") or {},
                step8_artifact=step8_results.get("step8_artifact") or {},
                run_id=run_id,
                timestamp_str=timestamp_str,
                logs_dir=logs_dir,
                mode=step5_mode,
            )
            step9_time = time.time() - t_step9

            state['step9_results'] = step9_results
            state['step9_time'] = step9_time

            if logger:
                logger.output("Step 9 Recurring Commitments Status", step9_results.get("verdict", "N/A"))
                logger.step_end(9, "Recurring Commitments Detection & Expansion", step9_time)

            if state.get('emit'):
                state['emit']("Detecting Recurring Commitments", 92)

        except Exception as e:
            state['pipeline_error'] = f"node_recurring_commitments: {e}"
            agent_logger.error(f"[BaselineGraph] ERROR in node_recurring_commitments: {e}", exc_info=True)
            if logger:
                logger.error("Step 9: Recurring Commitments Detection", str(e), traceback.format_exc())
        return state


# ── NODE 10: Phase 1 Initial Contractual Risk Assessment ──────────────────────
def node_contractual_risk(state: BaselineIngestionState) -> BaselineIngestionState:
    """
    Node 10 (Risk Lifecycle): Initial Contractual Risk Assessment.
    Evaluates baseline ambiguities, milestone tight tolerances, and contractual exposure.
    """
    with telemetry.span("node_contractual_risk", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        t_risk = time.time()
        logger = state.get('logger')
        try:
            from services.risk_lifecycle_service import RiskLifecycleService

            project_id = state['project_id']
            document_id = state['document_id']
            doc_name = state.get('doc_name', 'demo_EL.docx')
            step4_results = state.get('step4_results') or {}
            step7_results = state.get('step7_results') or {}
            step9_results = state.get('step9_results') or {}
            run_id = state.get('run_id', '')
            logs_dir = state.get('logs_dir', '')

            if logger:
                logger.step_start("Risk Lifecycle", "Phase 1: Initial Contractual Risk Assessment")

            initial_risk_assessment = RiskLifecycleService.generate_initial_contractual_assessment(
                project_id=project_id,
                document_id=document_id,
                doc_name=doc_name,
                step4_artifact=step4_results.get("step4_artifact") or {},
                step7_artifact=step7_results.get("step7_artifact") or {},
                step9_artifact=step9_results.get("step9_artifact") or {},
                run_id=run_id,
                logs_dir=logs_dir,
            )
            risk_time = time.time() - t_risk

            state['initial_risk_assessment'] = initial_risk_assessment
            state['risk_time'] = risk_time

            if logger:
                logger.output("Contractual Risks Detected", len(initial_risk_assessment.get("risk_items", [])))
                logger.step_end("Risk Lifecycle", "Phase 1: Initial Contractual Risk Assessment", risk_time)

            if state.get('emit'):
                state['emit']("Evaluating Contractual Risk", 95)

        except Exception as e:
            state['pipeline_error'] = f"node_contractual_risk: {e}"
            agent_logger.error(f"[BaselineGraph] ERROR in node_contractual_risk: {e}", exc_info=True)
            if logger:
                logger.error("Risk Assessment Lifecycle", str(e), traceback.format_exc())
        return state


# ── NODE 11: Final EL Synthesis, Grouped Artifacts & Persistence ──────────────
def node_final_synthesis_and_persist(state: BaselineIngestionState) -> BaselineIngestionState:
    """
    Node 11 (Step 10 + Consolidation): Final EL Analysis, Dashboard Synthesis & DB Persistence.
    Consolidates Steps 1-10 into authoritative baseline JSON, audits grouped logs/JSONs,
    and atomically persists draft baseline to database if PERSIST_DRAFT mode is active.
    """
    with telemetry.span("node_final_synthesis_and_persist", {"project_id": state.get('project_id'), "document_id": state.get('document_id')}):
        t_step10 = time.time()
        logger = state.get('logger')
        try:
            from services.step10_inspector import Step10Inspector
            from services.grouped_artifact_service import GroupedArtifactService
            from services.final_baseline_service import FinalBaselineService
            from repositories.baseline_repository import BaselineRepository

            project_id = state['project_id']
            document_id = state['document_id']
            doc_name = state.get('doc_name', 'demo_EL.docx')
            run_id = state.get('run_id', '')
            timestamp_str = state.get('timestamp_str', '')
            logs_dir = state.get('logs_dir', '')
            step5_mode = state.get('step5_mode', 'DRY_RUN')
            execution_mode = str(state.get('execution_mode', 'INSPECTION')).upper()
            is_inspection_mode = state.get('is_inspection_mode', True)
            db_conn = state.get('db_conn')

            step4_results = state.get('step4_results') or {}
            step5_results = state.get('step5_results') or {}
            step6_results = state.get('step6_results') or {}
            step7_results = state.get('step7_results') or {}
            step8_results = state.get('step8_results') or {}
            step9_results = state.get('step9_results') or {}
            initial_risk_assessment = state.get('initial_risk_assessment') or {}
            diagnostic_artifact = state.get('diagnostic_artifact') or {}

            if logger:
                logger.step_start(10, "Final EL Analysis & Dashboard Synthesis")

            step10_results = Step10Inspector.execute_synthesis(
                project_id=project_id,
                document_id=document_id,
                doc_name=doc_name,
                step4_artifact=step4_results.get("step4_artifact") or {},
                step5_artifact=step5_results.get("step5_artifact") or {},
                step6_artifact=step6_results.get("step6_artifact") or {},
                step7_artifact=step7_results.get("step7_artifact") or {},
                step8_artifact=step8_results.get("step8_artifact") or {},
                step9_artifact=step9_results.get("step9_artifact") or {},
                initial_risk_assessment=initial_risk_assessment,
                run_id=run_id,
                timestamp_str=timestamp_str,
                logs_dir=logs_dir,
                mode=step5_mode,
            )
            step10_time = time.time() - t_step10
            state['step10_results'] = step10_results
            state['step10_time'] = step10_time

            # Build step_data_map
            step1_3_run_log = os.path.join(logs_dir, f"baseline_p{project_id}_d{document_id}_{timestamp_str}.log")
            if not os.path.exists(step1_3_run_log) and hasattr(logger, "run_log_path") and os.path.exists(logger.run_log_path):
                try:
                    shutil.copyfile(logger.run_log_path, step1_3_run_log)
                except Exception:
                    pass

            step_data_map = {
                1: {
                    "name": "Step 1: Document Parsing & Text Extraction",
                    "status": "COMPLETED",
                    "log_path": step1_3_run_log if os.path.exists(step1_3_run_log) else getattr(logger, "run_log_path", None),
                    "json_data": diagnostic_artifact.get("step1_document_parsing", {}),
                    "source_artifact": f"baseline_inspection_p{project_id}_d{document_id}_{timestamp_str}.json",
                    "duration": state.get('step1_time', 0.0),
                },
                2: {
                    "name": "Step 2: Scope Section Detection",
                    "status": "COMPLETED",
                    "log_path": step1_3_run_log if os.path.exists(step1_3_run_log) else getattr(logger, "run_log_path", None),
                    "json_data": diagnostic_artifact.get("step2_section_detection", {}),
                    "source_artifact": f"baseline_inspection_p{project_id}_d{document_id}_{timestamp_str}.json",
                    "duration": state.get('step2_time', 0.0),
                },
                3: {
                    "name": "Step 3: Candidate Scope Extraction",
                    "status": "COMPLETED",
                    "log_path": step1_3_run_log if os.path.exists(step1_3_run_log) else getattr(logger, "run_log_path", None),
                    "json_data": diagnostic_artifact.get("step3_candidate_extraction", {}),
                    "source_artifact": f"baseline_inspection_p{project_id}_d{document_id}_{timestamp_str}.json",
                    "duration": state.get('step3_time', 0.0),
                },
                4: {
                    "name": "Step 4: Scope Classification & Structuring",
                    "status": step4_results.get("status", "COMPLETED"),
                    "log_path": step4_results.get("step4_log_path"),
                    "json_data": step4_results.get("step4_artifact", {}),
                    "source_artifact": os.path.basename(step4_results.get("step4_run_json_path", "")),
                    "duration": state.get('step4_time', 0.0),
                },
                5: {
                    "name": "Step 5: Scope Baseline Preparation & Safety Gate",
                    "status": step5_results.get("status", "COMPLETED"),
                    "log_path": step5_results.get("step5_log_path"),
                    "json_data": step5_results.get("step5_artifact", {}),
                    "source_artifact": os.path.basename(step5_results.get("step5_run_json_path", "")),
                    "duration": state.get('step5_time', 0.0),
                },
                6: {
                    "name": "Step 6: Traceability & Coverage Audit",
                    "status": step6_results.get("status", "COMPLETED"),
                    "log_path": step6_results.get("step6_log_path"),
                    "json_data": step6_results.get("step6_artifact", {}),
                    "source_artifact": os.path.basename(step6_results.get("step6_run_json_path", "")),
                    "duration": state.get('step6_time', 0.0),
                },
                7: {
                    "name": "Step 7: Ambiguity & Gap Analysis",
                    "status": step7_results.get("status", "COMPLETED"),
                    "log_path": step7_results.get("step7_log_path"),
                    "json_data": step7_results.get("step7_artifact", {}),
                    "source_artifact": os.path.basename(step7_results.get("step7_run_json_path", "")),
                    "duration": state.get('step7_time', 0.0),
                },
                8: {
                    "name": "Step 8: Project Milestones & DAG Dependency Building",
                    "status": step8_results.get("status", "COMPLETED"),
                    "log_path": step8_results.get("step8_log_path"),
                    "json_data": step8_results.get("step8_artifact", {}),
                    "source_artifact": os.path.basename(step8_results.get("step8_run_json_path", "")),
                    "duration": state.get('step8_time', 0.0),
                },
                9: {
                    "name": "Step 9: Recurring Commitments Detection & Expansion",
                    "status": step9_results.get("status", "COMPLETED"),
                    "log_path": step9_results.get("step9_log_path"),
                    "json_data": step9_results.get("step9_artifact", {}),
                    "source_artifact": os.path.basename(step9_results.get("step9_run_json_path", "")),
                    "duration": state.get('step9_time', 0.0),
                },
                10: {
                    "name": "Step 10: Final EL Analysis and Dashboard Synthesis",
                    "status": step10_results.get("status", "COMPLETED"),
                    "log_path": step10_results.get("step10_log_path"),
                    "json_data": step10_results.get("step10_artifact", {}),
                    "source_artifact": os.path.basename(step10_results.get("step10_run_json_path", "")),
                    "duration": step10_time,
                },
            }
            state['step_data_map'] = step_data_map

            # Consolidate grouped artifacts (3 logs & 3 JSONs)
            grouped_results = GroupedArtifactService.consolidate(
                project_id=project_id,
                document_id=document_id,
                doc_name=doc_name,
                run_id=run_id,
                timestamp_str=timestamp_str,
                logs_dir=logs_dir,
                step_data=step_data_map,
            )
            state['grouped_results'] = grouped_results

            # Build and save authoritative final baseline
            final_artifact = FinalBaselineService.build_final_baseline(
                project_id=project_id,
                document_id=document_id,
                doc_name=doc_name,
                run_id=run_id,
                execution_mode="PERSIST_DRAFT" if execution_mode == "PERSIST_DRAFT" else ("INSPECTION" if is_inspection_mode else "DRY_RUN"),
                step_data=step_data_map,
                logs_dir=logs_dir,
            )
            final_save_report = FinalBaselineService.save_atomic_and_verify(final_artifact)
            state['final_artifact'] = final_artifact
            state['final_save_report'] = final_save_report

            # If PERSIST_DRAFT mode, persist to database
            if execution_mode == "PERSIST_DRAFT" and db_conn:
                try:
                    persist_report = FinalBaselineService.persist_draft_baseline_to_db(db_conn, project_id, document_id)
                    state['persist_report'] = persist_report
                    BaselineRepository.update_project_monitoring_status(db_conn, project_id, 'BASELINE_PENDING_REVIEW')
                    if logger:
                        logger.banner("DRAFT BASELINE DATABASE PERSISTENCE SUCCESSFUL")
                        logger.output("Draft Baseline DB Persistence", f"ID: {persist_report.get('baseline_id')} (v{persist_report.get('version')}) - {persist_report.get('total_records_persisted')} records")
                except Exception as p_err:
                    if logger:
                        logger.log(f"Error during draft baseline database persistence: {p_err}", level="WARN")

            # Update document status in DB to COMPLETED
            if db_conn:
                try:
                    with db_conn.cursor() as cur:
                        step_label = 'Completed (Draft Persisted)' if execution_mode == 'PERSIST_DRAFT' else 'Inspection Complete (Steps 1-10)'
                        cur.execute(
                            "UPDATE documents SET processing_status = 'COMPLETED', processing_progress = 100, "
                            "processing_step = %s, processing_error = NULL WHERE id = %s",
                            (step_label, document_id),
                        )
                        db_conn.commit()
                except Exception as db_err:
                    if logger:
                        logger.log(f"Notice updating document inspection status: {db_err}", level="WARN")

            completion_msg = "Draft Persisted to Database" if execution_mode == "PERSIST_DRAFT" else "Inspection Complete (Steps 1-10)"
            if state.get('emit'):
                state['emit'](completion_msg, 100)

            state['is_completed'] = True

            if logger:
                logger.banner(f"PIPELINE RUN {run_id} COMPLETE: AUTHORITATIVE FINAL BASELINE GENERATED")
                logger.step_end(10, "Final EL Analysis & Dashboard Synthesis", step10_time)

        except Exception as e:
            state['pipeline_error'] = f"node_final_synthesis_and_persist: {e}"
            agent_logger.error(f"[BaselineGraph] ERROR in node_final_synthesis_and_persist: {e}", exc_info=True)
            if logger:
                logger.error("Step 10: Final EL Analysis Synthesis", str(e), traceback.format_exc())
        return state


# ── ROUTING FUNCTIONS ──────────────────────────────────────────────────────────

def route_step(next_node: str):
    """Creates a routing conditional edge that halts on pipeline_error or routes to next_node."""
    def _route(state: BaselineIngestionState) -> str:
        if state.get('pipeline_error'):
            return END
        return next_node
    return _route


# ── BUILD THE GRAPH ────────────────────────────────────────────────────────────

def build_baseline_ingestion_graph():
    """
    Builds and compiles the 11-node Baseline Ingestion Graph.
    Call once at module load; reuse the compiled graph singleton for every contract baseline extraction.
    """
    graph = StateGraph(BaselineIngestionState)

    graph.add_node('parse_document',              node_parse_document)
    graph.add_node('detect_sections',             node_detect_sections)
    graph.add_node('extract_candidates',          node_extract_candidates)
    graph.add_node('scope_structuring',           node_scope_structuring)
    graph.add_node('safety_gate',                 node_safety_gate)
    graph.add_node('traceability_audit',          node_traceability_audit)
    graph.add_node('contract_ambiguity',          node_contract_ambiguity)
    graph.add_node('milestones_and_dag',          node_milestones_and_dag)
    graph.add_node('recurring_commitments',       node_recurring_commitments)
    graph.add_node('contractual_risk',           node_contractual_risk)
    graph.add_node('final_synthesis_and_persist', node_final_synthesis_and_persist)

    graph.set_entry_point('parse_document')

    graph.add_conditional_edges('parse_document',              route_step('detect_sections'),             {END: END, 'detect_sections': 'detect_sections'})
    graph.add_conditional_edges('detect_sections',             route_step('extract_candidates'),          {END: END, 'extract_candidates': 'extract_candidates'})
    graph.add_conditional_edges('extract_candidates',          route_step('scope_structuring'),           {END: END, 'scope_structuring': 'scope_structuring'})
    graph.add_conditional_edges('scope_structuring',           route_step('safety_gate'),                 {END: END, 'safety_gate': 'safety_gate'})
    graph.add_conditional_edges('safety_gate',                 route_step('traceability_audit'),          {END: END, 'traceability_audit': 'traceability_audit'})
    graph.add_conditional_edges('traceability_audit',          route_step('contract_ambiguity'),          {END: END, 'contract_ambiguity': 'contract_ambiguity'})
    graph.add_conditional_edges('contract_ambiguity',          route_step('milestones_and_dag'),          {END: END, 'milestones_and_dag': 'milestones_and_dag'})
    graph.add_conditional_edges('milestones_and_dag',          route_step('recurring_commitments'),       {END: END, 'recurring_commitments': 'recurring_commitments'})
    graph.add_conditional_edges('recurring_commitments',       route_step('contractual_risk'),           {END: END, 'contractual_risk': 'contractual_risk'})
    graph.add_conditional_edges('contractual_risk',           route_step('final_synthesis_and_persist'), {END: END, 'final_synthesis_and_persist': 'final_synthesis_and_persist'})
    graph.add_edge('final_synthesis_and_persist', END)

    return graph.compile()


# ── Module-level singleton ─────────────────────────────────────────────────────

_BASELINE_INGESTION_GRAPH = None


def get_baseline_ingestion_graph():
    """Returns the compiled BaselineIngestionGraph singleton."""
    global _BASELINE_INGESTION_GRAPH
    if _BASELINE_INGESTION_GRAPH is None:
        _BASELINE_INGESTION_GRAPH = build_baseline_ingestion_graph()
    return _BASELINE_INGESTION_GRAPH
