import re
from services.llm_service import LLMService
from tools.mcp_tools import MCPTools

class ReconciliationAgent:
    @classmethod
    def evaluate_risk(cls, project_id: int, item: dict, item_type: str = "ACTIVITY") -> dict:
        """
        Hybrid Risk Engine: Evaluates an extracted item against the project baseline.
        
        Returns a structured risk assessment with:
        - risk_score: 0-100 integer
        - risk_level: LOW / MEDIUM / HIGH / CRITICAL
        - risk_category: SCOPE_CREEP / DELAY / MISSING_DELIVERABLE / DEPENDENCY / STAKEHOLDER / GENERAL
        - description: 2-3 sentence explanation of WHY this risk score was given
        - is_out_of_scope: boolean
        - requires_escalation: boolean
        - confidence: 0.0-1.0
        - reasoning: detailed AI reasoning with citations
        """
        # 1. Get Project Context
        context = MCPTools.get_project_context(project_id)
        
        # 2. Search Baseline Evidence with robust query fallback
        query = (
            item.get("activity_name")
            or item.get("request_name")
            or item.get("blocker_name")
            or item.get("action_name")
            or item.get("decision")
            or item.get("risk_name")
            or item.get("name")
            or item.get("title")
            or item.get("canonical_title")
            or item.get("activity")
            or ""
        )

        # Deduplication on (item_type, subject)
        clean_subject = query.strip().lower()
        if clean_subject:
            try:
                from core.database import get_db_connection
                _cnx = get_db_connection()
                if _cnx:
                    with _cnx.cursor(dictionary=True) as _cur:
                        _cur.execute("""
                            SELECT id, risk_score, risk_level, risk_category, reasoning, is_out_of_scope
                            FROM tracker_items
                            WHERE project_id = %s
                              AND item_type = %s
                              AND LOWER(title) = %s
                              AND status = 'OPEN'
                            LIMIT 1
                        """, (project_id, item_type, clean_subject))
                        existing = _cur.fetchone()
                        if existing:
                            _cnx.close()
                            return {
                                "risk_score": existing["risk_score"],
                                "risk_level": existing["risk_level"],
                                "risk_category": existing.get("risk_category") or "GENERAL",
                                "description": f"Deduplicated from active tracker item #{existing['id']}.",
                                "is_out_of_scope": bool(existing.get("is_out_of_scope")),
                                "requires_escalation": existing["risk_level"] in ("HIGH", "CRITICAL"),
                                "confidence": 0.95,
                                "reasoning": existing.get("reasoning") or "Matched existing active tracker item.",
                                "is_deduplicated": True,
                            }
                    _cnx.close()
            except Exception:
                pass

        evidence = MCPTools.search_baseline(project_id, query) if query else []
        
        evidence_text = "\n".join([
            f"- [Source: {e.get('metadata', {}).get('document_name', 'Unknown Document')}] {e['text']} (Score: {e.get('rerank_score', e.get('score', 0)):.2f})"
            for e in evidence
        ])

        # 2b. Fetch Structured Plan Context (Planned Dates, Work Items, Milestones, Client Dependencies)
        plan_context_text = ""
        try:
            from services.project_plan_service import ProjectPlanService
            plan_res = ProjectPlanService.get_latest_plan(None, project_id)
            plan = plan_res.get("plan") or {}
            plan_parts = []
            if plan.get("contract"):
                c = plan["contract"]
                plan_parts.append(f"Contract window: {c.get('start_date')} to {c.get('end_date')}")
            if plan.get("work_items"):
                q_words = set(query.lower().split())
                matching_wis = [
                    w for w in plan["work_items"]
                    if any(t in w.get("name", "").lower() for t in q_words if len(t) > 3)
                ]
                if matching_wis:
                    wi_lines = [
                        f"- {w.get('name')} (Planned: {w.get('planned_start')} to {w.get('planned_end')}, status: {w.get('status')})"
                        for w in matching_wis[:3]
                    ]
                    plan_parts.append("Matched Baseline Work Items:\n" + "\n".join(wi_lines))
            if plan.get("milestones"):
                ms_lines = [f"- {m.get('name')} (Target: {m.get('target_date')})" for m in plan["milestones"][:3]]
                plan_parts.append("Key Milestones:\n" + "\n".join(ms_lines))
            if plan.get("client_dependencies"):
                dep_lines = [f"- {d.get('name')} (Required by: {d.get('required_by')}, status: {d.get('status')})" for d in plan["client_dependencies"][:3]]
                plan_parts.append("Client Dependencies:\n" + "\n".join(dep_lines))
            if plan_parts:
                plan_context_text = "\n\n".join(plan_parts)
        except Exception:
            plan_context_text = ""
        # 3. Build item description for the LLM
        item_desc = ""
        if item_type == "ACTIVITY":
            item_desc = f"Activity: {item.get('activity_name') or item.get('name', 'Unknown')}\nDescription: {item.get('description', '')}\nStatus: {item.get('activity_status', 'UNKNOWN')}\nRequested By: {item.get('requested_by', 'N/A')}\nOwner: {item.get('owner', 'N/A')}"
        elif item_type == "NEW_REQUEST":
            item_desc = f"New Request: {item.get('request_name') or item.get('name', 'Unknown')}\nDescription: {item.get('description', '')}\nRequested By: {item.get('requested_by', 'N/A')}"
        elif item_type == "BLOCKER":
            item_desc = f"Blocker: {item.get('blocker_name') or item.get('name', 'Unknown')}\nDescription: {item.get('description', '')}\nAffected Activity: {item.get('affected_activity', 'N/A')}\nSeverity: {item.get('severity', 'N/A')}"
        elif item_type == "ACTION_ITEM":
            item_desc = f"Action Item: {item.get('action_name') or item.get('name', 'Unknown')}\nAssigned To: {item.get('assigned_to', 'N/A')}\nDue Date: {item.get('due_date', 'N/A')}\nStatus: {item.get('status', 'PENDING')}"
        elif item_type == "DECISION":
            item_desc = f"Decision: {item.get('decision') or item.get('name', 'Unknown')}\nDecided By: {item.get('decided_by', 'N/A')}\nImpact: {item.get('impact', 'N/A')}"
        elif item_type == "RISK_MENTIONED":
            item_desc = f"Risk: {item.get('risk_name') or item.get('name', 'Unknown')}\nDescription: {item.get('description', '')}\nLikelihood: {item.get('likelihood', 'N/A')}\nImpact: {item.get('impact', 'N/A')}"
        else:
            item_desc = str(item)

        # 4. Draft Phase (Reflexion step 1) with LangChain Structured Output
        from core.prompts import get_reconciliation_draft_prompt
        from agents.llm_schemas import ReconciliationRiskSchema
        draft_prompt = get_reconciliation_draft_prompt(
            procedural_rules=context.get("procedural_rules", ""),
            item_type=item_type,
            item_desc=item_desc,
            item_evidence=item.get("evidence_text", "N/A"),
            baseline_evidence=evidence_text if evidence_text.strip() else "No direct baseline evidence found for this item.",
            plan_context=plan_context_text,
        )
        try:
            draft_res = LLMService.generate_structured(draft_prompt, ReconciliationRiskSchema)
            draft = draft_res.model_dump() if isinstance(draft_res, ReconciliationRiskSchema) else draft_res
        except Exception as e:
            print(f"[ReconciliationAgent] Draft structured error: {e}. Falling back to generate_json.")
            draft = LLMService.generate_json(draft_prompt)
        
        # 5. Verify Phase (Reflexion step 2) — cross-check with rules using LangChain Structured Output
        from core.prompts import get_reconciliation_verify_prompt
        verify_prompt = get_reconciliation_verify_prompt(
            procedural_rules=context.get("procedural_rules", ""),
            draft=draft,
            baseline_evidence=evidence_text if evidence_text.strip() else "No baseline evidence found.",
            plan_context=plan_context_text,
        )
        try:
            verify_res = LLMService.generate_structured(verify_prompt, ReconciliationRiskSchema)
            finalized = verify_res.model_dump() if isinstance(verify_res, ReconciliationRiskSchema) else verify_res
        except Exception as e:
            print(f"[ReconciliationAgent] Verify structured error: {e}. Falling back to generate_json.")
            finalized = LLMService.generate_json(verify_prompt)
        
        # 6. Post-process: ensure valid risk format
        if not isinstance(finalized, dict):
            finalized = {}
        try:
            finalized["risk_score"] = max(0, min(100, int(finalized.get("risk_score", 0))))
        except Exception:
            finalized["risk_score"] = 0
        if not finalized.get("risk_level"):
            score = finalized["risk_score"]
            finalized["risk_level"] = "LOW" if score <= 20 else ("MEDIUM" if score <= 40 else ("HIGH" if score <= 70 else "CRITICAL"))
        
        return finalized
