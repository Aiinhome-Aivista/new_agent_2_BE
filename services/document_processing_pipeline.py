from typing import Callable, Optional
from agents.risk_evaluation_agent import RiskEvaluationAgent


class DocumentProcessingPipeline:
    @classmethod
    def process_document(cls, project_id: int, document_id: int, text: str, db_cursor, emit: Optional[Callable[[str, int], None]] = None):
        """
        The orchestrated Enterprise PMO pipeline:
        Consolidated directly into the LangGraph EvaluationGraph singleton.
        Executes end-to-end:
          - Node 0: Validate Document Order
          - Node 1: Baseline & Config Loading
          - Node 2: Activity Fact Extraction (LLM)
          - Node 3: PMO Classification & Activity Persistence
          - Node 4: Project Closure Detection
          - Node 5: Closure Cascade (if closed)
          - Node 6: Context Building & Canonical Matching
          - Node 7: Batch Risk Evaluation (LLM)
          - Node 8: Deliverable Progress Evaluation (LLM)
          - Node 9: Risk Scoring & Milestone DAG Math
          - Node 10: Executive Summary Aggregation (LLM)
          - Node 11: Tracker Item DB Persistence
          - Node 12: Risk Assessment Lifecycle Engine
        """
        return RiskEvaluationAgent.evaluate_document(
            project_id=project_id,
            document_id=document_id,
            document_text=text,
            db_cursor=db_cursor,
            emit=emit,
        )

