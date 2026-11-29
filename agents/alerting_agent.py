from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

from agents.hitl_decision_graph import run_hitl_decision_flow


class AlertingAgent:
    _COOLDOWN_CACHE: Dict[tuple, datetime] = {}

    @classmethod
    def dispatch_alert(
        cls,
        project_id: int,
        item_name: str,
        reasoning: str,
        stakeholders: list,
        db_cursor=None,
        cooldown_hours: int = 24,
        is_out_of_scope: bool = False,
        risk_score: int = 70,
        requires_hitl: bool = True,
    ) -> bool:
        """
        Acts as the Alerting Agent. Routes through the HitlDecisionGraph before
        dispatching external client alert emails for high-risk scope additions or scope creep.
        Enforces a 24-hour cooldown per (project_id, item_name) to prevent alert flooding.
        """
        now = datetime.now(timezone.utc)
        cooldown_key = (project_id, item_name.strip().lower())
        last_sent = cls._COOLDOWN_CACHE.get(cooldown_key)
        if last_sent:
            elapsed_hours = (now - last_sent).total_seconds() / 3600.0
            if elapsed_hours < cooldown_hours:
                print(f"  [AlertingAgent] Skipping email for '{item_name}': cooldown active ({elapsed_hours:.1f}h < {cooldown_hours}h)")
                return False

        cls._COOLDOWN_CACHE[cooldown_key] = now

        # Route through Human-in-the-Loop decision gate
        hitl_outcome = run_hitl_decision_flow(
            project_id=project_id,
            item_name=item_name,
            reasoning=reasoning,
            stakeholders=stakeholders,
            risk_score=risk_score,
            risk_level="HIGH" if risk_score >= 70 else "MEDIUM",
            is_out_of_scope=is_out_of_scope,
            requires_hitl=requires_hitl,
        )

        if hitl_outcome.get("status") == "PENDING_REVIEW":
            print(f"  [AlertingAgent] Item '{item_name}' held at HITL checkpoint #{hitl_outcome.get('checkpoint_id')}. Email deferred until human sign-off.")
            return False

        if hitl_outcome.get("status") == "REJECTED_SUPPRESSED":
            print(f"  [AlertingAgent] Alert for '{item_name}' was rejected/suppressed by human reviewer.")
            return False

        return hitl_outcome.get("emails_sent", 0) > 0
