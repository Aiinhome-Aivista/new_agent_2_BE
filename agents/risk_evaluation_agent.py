import json
import re
import random
from typing import Callable, Optional
from services.llm_service import LLMService
from services.project_knowledge_service import ProjectKnowledgeService
from services.risk_config_service import RiskConfigurationService
from services.risk_scoring_engine import RiskScoringEngine, set_scoring_reference_date, _find_execution_context
from agents.risk_evaluator_subagents import ActivityExtractorAgent, BatchActivityRiskAgent
from agents.tracker_audit_agent import TrackerAuditAgent
from agents.alerting_agent import AlertingAgent
from services.milestone_dependency_service import MilestoneDependencyService
from services.category_assignment_engine import CategoryAssignmentEngine

# ---------------------------------------------------------------------------
# DETERMINISTIC MATCHING HELPERS
# These run BEFORE any LLM call. If confidence is high enough, LLM is skipped.
# ---------------------------------------------------------------------------

def _normalize(text: str) -> str:
    """Normalize text for matching: lowercase, strip, remove common filler."""
    stop_words = {"the", "an", "of", "for", "in", "on", "to", "and", "or", "is", "was", "has", "have"}
    words = text.lower().strip().split()
    return " ".join(w for w in words if w not in stop_words)

# (re already imported at top)

def _strip_date_from_title(title: str) -> str:
    """
    Remove date suffixes from tracker titles.
    e.g. "UAT - 15 May 2026" → "UAT"
         "Go Live - 30 June 2026" → "Go Live"
    """
    # Remove " - DD Month YYYY" or " - Month YYYY" or " - YYYY-MM-DD" patterns
    cleaned = re.sub(r'\s*[-–]\s*\d{1,2}\s+\w+\s+\d{4}', '', title)
    cleaned = re.sub(r'\s*[-–]\s*\d{4}-\d{2}-\d{2}', '', cleaned)
    cleaned = re.sub(r'\s*[-–]\s*\w+\s+\d{4}', '', cleaned)
    return cleaned.strip()


def _resolve_tracker_title(activity_name: str, matched_baseline_item: str,
                           in_scope_items: list, all_baseline_items: list = None) -> tuple:
    """
    Implements the Tracker Title Priority rule by delegating to NormalizationService.
    Returns (canonical_title, is_confirmed_in_scope)
    """
    from services.normalization_service import NormalizationService
    return NormalizationService.resolve_canonical_entity(
        activity_name, matched_baseline_item, in_scope_items, all_baseline_items
    )


def _validate_matched_baseline_item(
    activity_name: str,
    matched_baseline_item: str,
    canonical_registry: list = None,
    scope_items: list = None
) -> str:
    """
    BUG 4 FIX: Validates and corrects matched_baseline_item from LLM Step 2C output.
    If the LLM picked a semantically related but lexically distant baseline item,
    corrects it to the proper match from the canonical registry/scope items.
    Generic: uses token overlap, not hardcoded names.
    """
    if not matched_baseline_item:
        return matched_baseline_item

    raw_candidates = (scope_items or []) + (canonical_registry or [])
    candidates = []
    for item in raw_candidates:
        if isinstance(item, dict):
            s_type = str(item.get("scope_type", "IN_SCOPE")).upper()
            cat = str(item.get("category", "")).upper()
            t_val = str(item.get("type", "")).upper()
            if s_type == "OUT_OF_SCOPE" or cat == "OUT_OF_SCOPE" or t_val == "OUT_OF_SCOPE":
                continue
        candidates.append(item)
    if not candidates:
        return matched_baseline_item

    def tokenize(s):
        return set(re.sub(r'[^a-z0-9\s]', '', (s or "").lower()).split())

    act_tokens = tokenize(activity_name)
    matched_tokens = tokenize(matched_baseline_item)

    # Jaccard overlap between activity and its assigned matched_baseline_item
    if act_tokens and matched_tokens:
        intersection = act_tokens & matched_tokens
        union = act_tokens | matched_tokens
        overlap = len(intersection) / len(union) if union else 0
    else:
        overlap = 0

    # Check if canonical registry / scope_items has a better (higher-overlap) match
    best_match = matched_baseline_item
    best_overlap = overlap

    for item in candidates:
        canonical_name = item.get("name") if isinstance(item, dict) else str(item)
        c_tokens = tokenize(canonical_name)
        if c_tokens:
            c_intersection = act_tokens & c_tokens
            c_union = act_tokens | c_tokens
            c_overlap = len(c_intersection) / len(c_union) if c_union else 0
            if c_overlap > best_overlap + 0.15:  # Meaningful improvement threshold
                best_overlap = c_overlap
                best_match = canonical_name

    if best_match != matched_baseline_item:
        print(f"  [MatchCorrection] '{activity_name}': corrected matched_baseline_item "
              f"'{matched_baseline_item}' -> '{best_match}' "
              f"(overlap improved {overlap:.2f} -> {best_overlap:.2f})")

    return best_match


PLANNING_VERBS = {'plan', 'plans', 'planned', 'planning', 'will be', 'schedule', 'scheduled', 'propose', 'proposed', 'target', 'targeting'}
NO_ACTION_SIGNALS = [
    'no action required', 'no action needed', 'informational only',
    'fyi only', 'on track no risk', 'no blocker', 'no blockers',
    'proceeding normally', 'status quo'
]

COMPLETION_NOUNS = {
    'completion', 'complete', 'completed', 'signoff', 'sign-off',
    'acceptance', 'approval', 'approved', 'delivery', 'closure',
    'handover', 'finalization', 'readiness', 'execution', 'passed', 'passing'
}


def _normalize_owner(raw_owner: str = None, is_out_of_scope: bool = False, entity_type: str = '') -> str:
    """
    Normalizes the owner of a tracker item (Item 49).
    Scope creep items (is_out_of_scope=True) ALWAYS return 'Customer'.
    Other owners are mapped to standard capitalized roles: 'Customer', 'Internal', 'Vendor', 'Third Party'.
    """
    if is_out_of_scope:
        return 'Customer'

    if not raw_owner:
        if str(entity_type).upper() in ('DEPENDENCY', 'BLOCKER'):
            return 'Customer'
        return 'Internal'

    s = str(raw_owner).strip().upper()
    if any(k in s for k in ('CUSTOMER', 'CLIENT', 'USER')):
        return 'Customer'
    if 'VENDOR' in s:
        return 'Vendor'
    if any(k in s for k in ('THIRD', 'THIRD_PARTY', 'EXTERNAL', 'PARTNER')):
        return 'Third Party'
    if any(k in s for k in ('INTERNAL', 'TEAM', 'DEV', 'DEVELOPER', 'ENGINEER')):
        return 'Internal'
    return 'Internal'


def _is_planning_or_no_action(name: str, sentence: str = "", status: str = "", blockers: list = None) -> bool:
    """
    Planning-only filter before tracker item creation (Item 46).
    Filters out items that describe future plans or informational notes
    where no action is required and no active blocker/delay exists.
    """
    text = f"{name or ''} {sentence or ''}".lower()
    
    # 1. Check explicit no-action signals
    for signal in NO_ACTION_SIGNALS:
        if signal in text:
            # If not blocked and not delayed, skip tracker creation
            if not blockers and status not in ('BLOCKED', 'DELAYED'):
                return True

    # 2. Check planning verbs if item is not blocked and has no delay/risk signal
    if not blockers and status in ('NOT_STARTED', 'IN_PROGRESS', 'UNKNOWN', ''):
        has_planning_verb = any(v in text for v in PLANNING_VERBS)
        if has_planning_verb:
            risk_words = ('delay', 'delayed', 'block', 'blocked', 'risk', 'issue', 'behind', 'slip', 'missed', 'escalat')
            if not any(rw in text for rw in risk_words):
                return True

    return False


def _is_fabricated_prereq_title(title: str) -> bool:
    """
    Fabricated-title guard for prereq extraction (Item 48).
    Rejects items matching the pattern <short_word> + <completion_noun>
    like 'SIT Completion', 'UAT Sign-off', 'QA Approval'.
    """
    if not title:
        return True
    import re
    words = re.findall(r'[a-zA-Z0-9]+', str(title).lower())
    if len(words) <= 2:
        if any(w in COMPLETION_NOUNS for w in words):
            return True
    return False


def _resolve_composite_subphases(
    resolved_title: str,
    resolution_evidence: str,
    db_cursor,
    project_id: int,
    document_id: int
) -> list:
    """
    BUG 3 FIX: When a composite milestone resolves (e.g., 'System Integration Testing (SIT), UAT, Production Deployment'),
    checks if any active tracker item is a named sub-phase of that milestone.
    A sub-phase is identified when its name or primary acronym is contained within the resolved title
    (case-insensitive, normalized). Generic: uses ''.join(w[0] for w in words) and word-boundary check (Item 47).

    Returns list of additionally resolved item titles.
    """
    if not resolved_title:
        return []
    resolved_title_lower = resolved_title.lower().strip()
    additionally_resolved = []

    try:
        db_cursor.execute(
            "SELECT id, title, reasoning FROM tracker_items WHERE project_id = %s AND status = 'OPEN'",
            (project_id,)
        )
        active_items = db_cursor.fetchall() or []
        for item in active_items:
            item_id = item['id'] if isinstance(item, dict) else item[0]
            item_name = item['title'] if isinstance(item, dict) else item[1]
            if not item_name:
                continue
            item_name_lower = item_name.lower().strip()
            
            # Check if this item's name is contained within the resolved composite title
            is_subphase = False
            if len(item_name_lower) > 5 and item_name_lower in resolved_title_lower:
                is_subphase = True
            else:
                import re
                # 1. Direct substring check without parentheticals
                clean_name = re.sub(r'\(.*?\)', '', item_name_lower).strip()
                if len(clean_name) > 5 and clean_name in resolved_title_lower:
                    is_subphase = True

                # 2. Dynamic acronym check (Item 47): computes ''.join(w[0] for w in words)
                if not is_subphase:
                    words = [w for w in re.findall(r'[a-zA-Z0-9]+', clean_name)
                             if w not in ('and', 'or', 'of', 'the', 'for', 'in', 'to', 'a', 'an', 'with')]
                    if len(words) >= 2:
                        acronym = ''.join(w[0] for w in words)
                        if len(acronym) >= 2 and re.search(r'\b' + re.escape(acronym) + r'\b', resolved_title_lower):
                            is_subphase = True

                # 3. Check acronyms from parentheses e.g. "(UAT)" -> "uat"
                if not is_subphase:
                    for paren_acronym in re.findall(r'\(([a-zA-Z0-9]{2,6})\)', item_name_lower):
                        if re.search(r'\b' + re.escape(paren_acronym) + r'\b', resolved_title_lower):
                            is_subphase = True
                            break

                # 4. Check if item_name is an acronym or contains key phase acronym
                if not is_subphase:
                    for token in re.findall(r'\b[a-zA-Z0-9]{2,6}\b', item_name_lower):
                        if token in ('uat', 'sit') and re.search(r'\b' + re.escape(token) + r'\b', resolved_title_lower):
                            is_subphase = True
                            break

            if is_subphase:
                TrackerAuditAgent.persist_tracker_item(
                    db_cursor, project_id, document_id, 'ACTIVITY',
                    False, 0, 'LOW', 'RESOLVED',
                    1.0, f"Auto-resolved: sub-phase of resolved composite milestone '{resolved_title}'.\n\nEvidence: {resolution_evidence}",
                    False,
                    title=item_name, reference_id=None,
                    status='RESOLVED', resolve_only=True
                )
                additionally_resolved.append(item_name)
                print(f"  [CompositeSubphaseSync] Auto-resolved sub-phase '{item_name}' (sub-phase of '{resolved_title}')")
    except Exception as e:
        print(f"  [CompositeSubphaseSync Error] {e}")

    return additionally_resolved


def _deterministic_match(activity_name: str, scope_items: list) -> tuple:
    """
    STEP 3: Deterministic Scope Matching.
    Tries exact → normalized → substring → token overlap in that order.
    Checks raw name, cleaned name, milestone name, and short title aliases.
    
    Returns (scope_item_dict, confidence_score 0-100, match_type)
    If no match found, returns (None, 0, None).
    """
    from services.entity_resolver import _clean_baseline_name, _extract_short_title_aliases
    act_norm = _normalize(activity_name)
    act_words = {re.sub(r'[^\w]', '', w) for w in act_norm.split() if re.sub(r'[^\w]', '', w)}

    best_match = None
    best_score = 0
    best_type = None

    for si in (scope_items or []):
        raw_name = si.get("name", "")
        cleaned_name = _clean_baseline_name(raw_name)
        si_norm = _normalize(raw_name)
        si_cleaned_norm = _normalize(cleaned_name)
        m_norm = _normalize(si.get("milestone_normalized") or si.get("milestone") or "")

        names_to_check = [si_norm]
        if si_cleaned_norm and si_cleaned_norm != si_norm:
            names_to_check.append(si_cleaned_norm)
        if m_norm and m_norm not in names_to_check:
            names_to_check.append(m_norm)
        for alias in _extract_short_title_aliases(cleaned_name):
            a_norm = _normalize(alias)
            if a_norm and a_norm not in names_to_check:
                names_to_check.append(a_norm)

        for target_name in names_to_check:
            # 1. Exact match (normalized)
            if act_norm == target_name:
                return si, 100, "exact"

            # 2. Substring match
            if (len(act_norm) >= 6 and act_norm in target_name) or (len(target_name) >= 6 and target_name in act_norm):
                score = 90
                if score > best_score:
                    best_match, best_score, best_type = si, score, "substring"
                continue

            # 3. Token overlap (Jaccard-style)
            t_words = {re.sub(r'[^\w]', '', w) for w in target_name.split() if re.sub(r'[^\w]', '', w)}
            if act_words and t_words:
                overlap = len(act_words & t_words)
                union = len(act_words | t_words)
                if union > 0:
                    jaccard = (overlap / union) * 100
                    # Match if strong overlap (3+ words, or 2+ words with >35% Jaccard)
                    if (overlap >= 3 or (overlap >= 2 and jaccard >= 35)) and jaccard > best_score:
                        best_match, best_score, best_type = si, max(int(jaccard), 75), "token_overlap"

    return best_match, best_score, best_type


# ---------------------------------------------------------------------------
# GAP 2: OCCURRENCE RESOLVER — match MoM completion to specific period occurrence
# ---------------------------------------------------------------------------

def _resolve_to_specific_occurrence(
    db_cursor,
    matched_scope_item: dict,
    resolved_item: dict,
    document_date,
    evidence_text: str = "",
) -> dict:
    """
    If the matched scope item is a recurring PARENT, find the specific
    child occurrence that this resolution belongs to.

    Matching priority:
    1. Period keyword in resolution evidence
       e.g. "January CSI done" -> Month 1 occurrence (deadline in January)
    2. "last month" / "this month" / "this quarter" -> relative calendar match
    3. Fallback -> earliest OPEN (non-COMPLETED) occurrence

    Returns the child occurrence dict to write progress against,
    or the original parent if no children exist.
    Generic: works for any cadence, no hardcoded item names.
    """
    import re
    from datetime import datetime, date as date_type
    try:
        # Only applies to recurring parents (parent_scope_item_id is NULL and is_recurring=True)
        if not matched_scope_item.get('is_recurring'):
            return matched_scope_item
        parent_id = matched_scope_item.get('id')
        if not parent_id:
            return matched_scope_item

        # Fetch all child occurrences ordered by deadline
        db_cursor.execute(
            "SELECT * FROM scope_items WHERE parent_scope_item_id = %s "
            "ORDER BY deadline ASC",
            (parent_id,)
        )
        occurrences = db_cursor.fetchall() or []
        if not occurrences:
            return matched_scope_item

        evidence = (
            evidence_text or
            (resolved_item.get('resolution_evidence') if isinstance(resolved_item, dict) else '') or
            (resolved_item.get('evidence_text') if isinstance(resolved_item, dict) else '') or
            (resolved_item.get('execution_summary') if isinstance(resolved_item, dict) else '') or
            (resolved_item.get('name') if isinstance(resolved_item, dict) else '') or ''
        ).lower()

        # Parse document date for "this month/quarter" matching
        try:
            doc_date = datetime.strptime(
                str(document_date)[:10], '%Y-%m-%d'
            ).date() if document_date else date_type.today()
        except Exception:
            doc_date = date_type.today()
            doc_date = date_type.today()

        # Priority 1: Month name in evidence (with word boundary protection)
        MONTH_NAMES = {
            'january': 1, 'february': 2, 'march': 3, 'april': 4,
            'may': 5, 'june': 6, 'july': 7, 'august': 8,
            'september': 9, 'october': 10, 'november': 11, 'december': 12,
            'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'jun': 6,
            'jul': 7, 'aug': 8, 'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12,
        }
        for month_name, month_num in MONTH_NAMES.items():
            if re.search(r'\b' + re.escape(month_name) + r'\b', evidence):
                for occ in occurrences:
                    occ_dict = occ if isinstance(occ, dict) else dict(occ)
                    occ_deadline = occ_dict.get('deadline') or occ_dict.get('deadline_normalized')
                    if occ_deadline:
                        try:
                            occ_date = datetime.strptime(
                                str(occ_deadline)[:10], '%Y-%m-%d'
                            ).date()
                            if occ_date.month == month_num:
                                print(f"  [RecurringMatch] Month match: "
                                      f"'{month_name}' -> occurrence due {occ_deadline}")
                                return occ_dict
                        except Exception:
                            continue

        # Priority 2: "last month" / "previous month" -> previous calendar month from doc_date
        if re.search(r'\blast\s+month\b|\bprevious\s+month\b|\bprior\s+month\b', evidence):
            target_month = 12 if doc_date.month == 1 else doc_date.month - 1
            target_year = doc_date.year - 1 if doc_date.month == 1 else doc_date.year
            for occ in occurrences:
                occ_dict = occ if isinstance(occ, dict) else dict(occ)
                occ_deadline = occ_dict.get('deadline') or occ_dict.get('deadline_normalized')
                if occ_deadline:
                    try:
                        occ_date = datetime.strptime(str(occ_deadline)[:10], '%Y-%m-%d').date()
                        if occ_date.year == target_year and occ_date.month == target_month:
                            print(f"  [RecurringMatch] 'Last month' match -> occurrence due {occ_deadline}")
                            return occ_dict
                    except Exception:
                        continue

        # Priority 3: "this month" / "current month" -> same month as doc
        if re.search(r'\bthis\s+month\b|\bcurrent\s+month\b|\bthis\s+quarter\b|\bcurrent\s+quarter\b', evidence):
            for occ in occurrences:
                occ_dict = occ if isinstance(occ, dict) else dict(occ)
                occ_deadline = occ_dict.get('deadline') or occ_dict.get('deadline_normalized')
                if occ_deadline:
                    try:
                        occ_date = datetime.strptime(
                            str(occ_deadline)[:10], '%Y-%m-%d'
                        ).date()
                        if occ_date.year == doc_date.year and occ_date.month == doc_date.month:
                            print(f"  [RecurringMatch] 'This month' match -> "
                                  f"occurrence due {occ_deadline}")
                            return occ_dict
                    except Exception:
                        continue

        # Priority 4: Fallback -> earliest non-COMPLETED occurrence
        for occ in occurrences:
            occ_dict = occ if isinstance(occ, dict) else dict(occ)
            if (occ_dict.get('completion_status') or '').upper() == 'COMPLETED':
                continue
            occ_id = occ_dict.get('id')
            if occ_id:
                db_cursor.execute(
                    "SELECT status_code FROM deliverable_progress "
                    "WHERE scope_item_id = %s ORDER BY id DESC LIMIT 1",
                    (occ_id,)
                )
                last_dp = db_cursor.fetchone()
                last_status = (last_dp.get('status_code') if isinstance(last_dp, dict)
                               else last_dp[0] if last_dp else None)
                if str(last_status).upper() != 'COMPLETED':
                    print(f"  [RecurringMatch] Fallback -> earliest open occurrence: "
                          f"'{occ_dict.get('name')}' (due={occ_dict.get('deadline')})")
                    return occ_dict

        # All occurrences completed — return parent
        return matched_scope_item
    except Exception as e:
        print(f"  [RecurringMatch] Warning: _resolve_to_specific_occurrence failed: {e}")
        return matched_scope_item


# ---------------------------------------------------------------------------
# FIX 6: DETERMINISTIC COMPLETION NORMALIZER (3-TIER CLASSIFIER)
# ---------------------------------------------------------------------------

def _normalize_completion_signals(extraction_result: dict,
                                  db_cursor=None, project_id: int = None,
                                  document_id: int = None) -> dict:
    """
    3-Tier completion signal classifier. Runs after Step 2A LLM extraction,
    before the main pipeline. No LLM call.

    TIER 1 — HIGH confidence: MoM uses explicit past-tense completion verbs.
              Action: auto-resolve immediately.

    TIER 2 — MEDIUM confidence: MoM context strongly implies completion
              but verb is informal or indirect (e.g. "live", "stable", "wrapped up").
              Action: call suggest_resolution() so PM sees a confirmation prompt.
              Item stays OPEN in the execution queue until PM confirms or dismisses.

    TIER 3 — LOW confidence: In-progress, partial, ambiguous, or no signal.
              Action: leave OPEN. Do not ask PM. No noise.

    All verb lists and patterns are generic — no project-specific keywords.
    Function signature adds 3 optional params (all default None) so existing
    callers with 1 argument still work without change.
    """
    import re

    # ── TIER 1: HIGH confidence verbs ────────────────────────────────────────
    # Explicit past-tense completion. MoM literally says it is done.
    HIGH_CONFIDENCE_VERBS = {
        "completed", "executed", "passed", "approved", "signed off",
        "delivered", "deployed", "finalized", "closed", "finished",
        "handed over", "accepted", "validated", "resolved", "implemented",
        "launched", "released", "final acceptance", "go-live",
        "commissioned", "signed", "certified", "authorized", "ratified",
    }

    # ── TIER 2: MEDIUM confidence verbs ──────────────────────────────────────
    # Contextually implies completion but less explicit. Needs PM confirmation.
    MEDIUM_CONFIDENCE_VERBS = {
        "done", "ready", "live", "working", "stable", "running",
        "shipped", "merged", "wrapped up", "wrapped", "concluded",
        "confirmed", "verified", "reviewed", "submitted", "conducted",
        "sent", "provided", "received", "shared", "published",
        "up and running", "in production", "went live",
    }

    # ── PATTERNS that downgrade HIGH → MEDIUM (partial completion) ───────────
    # e.g. "mostly done", "almost finalized", "90% completed"
    PARTIAL_COMPLETION_PATTERNS = [
        r'\bmost\s+of\b',
        r'\bsome\s+of\b',
        r'\bpartially?\b',
        r'\b\d+\s*%\b',
        r'\balmost\b',
        r'\bnearly\b',
        r'\bprimarily\b',
        r'\bstill\s+\w+ing\b',
        r'\binformal\w*\b',
        r'\bseems?\b',
        r'\bappears?\b',
    ]

    # ── PATTERNS that force LOW regardless of any verb found ─────────────────
    # e.g. "being finalized", "currently underway", "in progress"
    IN_PROGRESS_PATTERNS = [
        r'\bbeing\s+\w+',
        r'\bunder\s+\w+',
        r'\bcurrently\s+\w+ing\b',
        r'\bin\s+progress\b',
        r'\bunderway\b',
        r'\bongoing\b',
        r'\bscheduled\b',
        r'\bplanned\b',
    ]

    # ── PATTERNS that block all resolution (explicit negative context) ────────
    BLOCKING_CONTEXT_PATTERNS = [
        r'\bcannot\s+begin\s+until\b',
        r'\bcannot\s+start\s+until\b',
        r'\bwill\s+not\s+begin\s+until\b',
        r'\bwill\s+not\s+start\s+until\b',
        r'\bnot\s+.*\s+until\b',
        r'\bblocked\s+until\b',
        r'\bwaiting\s+until\b',
        r'\bdepends\s+on\b',
        r'\bpending\s+.*\s+completion\b',
        r'\bno\s+\w+\s+activities?\s+can\b',
        r'\bcannot\s+proceed\s+until\b',
    ]

    BLOCKER_SIGNALS = {
        "failed", "blocked", "critical", "major issue", "major problem",
        "not started", "pending", "rejected", "escalated", "halted",
        "stopped", "cancelled", "on hold", "overdue", "delayed", "deferred",
        "slip", "depends on", "depend on", "depending on",
        "cannot begin", "cannot start", "waiting for", "waiting on",
        "waits for", "waits on", "prerequisite", "pre-requisite",
        "subject to", "prior to",
    }

    def _sentence_lower(act):
        return (act.get("source_sentence") or act.get("statement")
                or act.get("activity") or "").lower()

    def _is_blocked(sentence: str) -> bool:
        for p in BLOCKING_CONTEXT_PATTERNS:
            if re.search(p, sentence):
                return True
        for sig in BLOCKER_SIGNALS:
            if re.search(r'\b' + re.escape(sig) + r'\b', sentence):
                return True
        return False

    def _classify_tier(sentence: str):
        """
        Returns ('HIGH'|'MEDIUM'|'LOW', matched_verb_or_reason).
        Generic: no project-specific logic anywhere.
        """
        if _is_blocked(sentence):
            return 'LOW', 'blocked_context'

        for p in IN_PROGRESS_PATTERNS:
            if re.search(p, sentence):
                return 'LOW', 'in_progress'

        is_partial = any(re.search(p, sentence) for p in PARTIAL_COMPLETION_PATTERNS)

        for verb in HIGH_CONFIDENCE_VERBS:
            if re.search(r'\b' + re.escape(verb) + r'\b', sentence):
                return ('MEDIUM', verb) if is_partial else ('HIGH', verb)

        for verb in MEDIUM_CONFIDENCE_VERBS:
            if re.search(r'\b' + re.escape(verb) + r'\b', sentence):
                return ('LOW', verb) if is_partial else ('MEDIUM', verb)

        return 'LOW', None

    # ── MAIN LOOP ─────────────────────────────────────────────────────────────
    raw_activities = (extraction_result.get("raw_activities")
                      or extraction_result.get("activities")
                      or extraction_result.get("extractions") or [])
    resolved_items = extraction_result.get("resolved_items", [])

    already_resolved = {
        r.get("name", "").lower().strip()
        for r in resolved_items if r.get("name")
    }

    promoted = []
    suggested = []
    remaining = []

    for act in raw_activities:
        name = act.get("statement") or act.get("activity") or ""
        sentence = _sentence_lower(act)
        name_lower = name.lower().strip()

        if name_lower in already_resolved or act.get("_early_exit_resolved"):
            remaining.append(act)
            continue

        tier, matched = _classify_tier(sentence)

        if tier == 'HIGH':
            # MoM explicitly says done — auto-resolve, same as current behavior
            resolved_items.append({
                "name": name,
                "resolution_evidence": act.get("source_sentence", sentence),
                "confidence": act.get("confidence", 0.9)
            })
            already_resolved.add(name_lower)
            promoted.append(name)
            print(f"  [CompletionNormalizer] HIGH -> AUTO-RESOLVED: "
                  f"'{name}' (verb='{matched}', sentence='{sentence[:80]}')")

            # Prerequisite fulfillment extraction (unchanged from original)
            prereq_match = re.search(
                r'\b(?:after receiving|following receipt of|upon receiving|'
                r'after obtaining|after securing|with the provision of|received|granted)'
                r'\s+([^.]+)', sentence, re.IGNORECASE)
            if prereq_match:
                prereq_raw = prereq_match.group(1).strip()
                parts = re.split(r'\s+and\s+|,\s*|\s*&\s*', prereq_raw)
                for p in parts:
                    p_clean = re.sub(r'^(?:the|all|necessary|required)\s+', '',
                                     p.strip(), flags=re.IGNORECASE).strip()
                    p_clean = re.sub(r'[.,;]+$', '', p_clean).strip()
                    if (len(p_clean) >= 3
                            and p_clean.lower() not in already_resolved
                            and not re.search(
                                r'\b(completed|done|finished|deployed|tested)\b',
                                p_clean.lower())):
                        p_title = p_clean.title()
                        resolved_items.append({
                            "name": p_title,
                            "resolution_evidence":
                                f"Fulfilled prerequisite: {act.get('source_sentence', sentence)}",
                            "confidence": 0.95
                        })
                        already_resolved.add(p_clean.lower())
                        promoted.append(p_title)
                        print(f"  [CompletionNormalizer] Prerequisite resolved: '{p_title}'")

        elif tier == 'MEDIUM':
            # MoM implies done but not explicit — ask PM to confirm
            remaining.append(act)  # stays OPEN until PM confirms
            suggested.append(name)
            print(f"  [CompletionNormalizer] MEDIUM -> SUGGEST to PM: "
                  f"'{name}' (verb='{matched}', sentence='{sentence[:80]}')")

            if db_cursor and project_id and document_id:
                try:
                    from agents.tracker_audit_agent import TrackerAuditAgent
                    TrackerAuditAgent.suggest_resolution(
                        db_cursor, project_id, document_id,
                        title=name,
                        reason=(f"MoM implies this may be complete "
                                f"('{matched}' detected) but wording is indirect. "
                                f"Please confirm."),
                        evidence=act.get("source_sentence", sentence),
                        suggestion_source="CompletionNormalizer_MEDIUM"
                    )
                except Exception as e:
                    print(f"  [CompletionNormalizer] Warning: suggest_resolution failed: {e}")

        else:
            # LOW — stay OPEN, no action, no noise
            remaining.append(act)

    if promoted:
        print(f"  [CompletionNormalizer] {len(promoted)} auto-resolved: {promoted}")
    if suggested:
        print(f"  [CompletionNormalizer] {len(suggested)} pending PM confirmation: {suggested}")

    extraction_result["raw_activities"] = remaining
    extraction_result["activities"] = remaining
    extraction_result["resolved_items"] = resolved_items
    return extraction_result


# ---------------------------------------------------------------------------
# FIX 4: DETERMINISTIC PROJECT CLOSURE DETECTOR
# ---------------------------------------------------------------------------

def _detect_project_closure(extraction_result: dict, db_cursor, project_id: int) -> bool:
    """
    FIX 4: Deterministically detects project closure from Step 2A output.
    Returns True if the project should be considered closed.

    Uses THREE independent signals. If ANY TWO of the three fire simultaneously, closure is confirmed:
      Signal 1 — HIGH_COMPLETION_RATIO (>= 0.40 AND no substantial active work):
        resolved_count / total_scope >= 0.40 AND active_work_count == 0
      Signal 2 — TERMINAL_MILESTONE_RESOLVED:
        Fuzzy match against actual project closure/go-live terminal milestones.
      Signal 3 — ZERO_ACTIVE_WORK:
        active_work_count == 0 AND completed_count >= 2.
    """
    signals_fired = 0
    signal_reasons = []

    raw_activities = extraction_result.get("raw_activities") or extraction_result.get("activities") or []
    resolved_items = extraction_result.get("resolved_items", [])
    resolved_set = {
        r.get("name", "").lower().strip() for r in resolved_items if r.get("name")
    }

    # Active activities are any extracted items NOT already in resolved_items
    active_activities = [
        act for act in raw_activities
        if (act.get("statement") or act.get("activity") or "").lower().strip() not in resolved_set
    ]
    active_count = len(active_activities)
    completed_count = len(resolved_items)

    # --- Signal 1: HIGH_COMPLETION_RATIO ---
    try:
        resolved_count = len(resolved_items)

        db_cursor.execute("""
            SELECT COUNT(*) as cnt
            FROM scope_items si
            JOIN scope_baselines sb ON si.baseline_id = sb.id
            WHERE si.project_id = %s
              AND sb.status = 'APPROVED'
              AND si.scope_type = 'IN_SCOPE'
        """, (project_id,))
        row = db_cursor.fetchone()
        total_scope = (
            row['cnt'] if isinstance(row, dict) else row[0]
        ) if row else 0

        if total_scope > 0 and active_count == 0:
            ratio = resolved_count / total_scope
            if ratio >= 0.40:
                signals_fired += 1
                signal_reasons.append(
                    f"Signal1: {resolved_count}/{total_scope} scope items resolved ({ratio:.0%}) with 0 active work"
                )
    except Exception as e:
        print(f"  [ClosureDetector] Signal 1 error: {e}")

    # --- Signal 2: TERMINAL_MILESTONE_RESOLVED ---
    try:
        import re

        TERMINAL_MILESTONE_KEYWORDS = [
            "go-live", "go live", "golive",
            "production deployment", "production go", "deploy to production",
            "knowledge transfer", "handover", "hand-over", "client handover",
            "project closure", "closure", "final acceptance", "warranty", "sign-off", "sign off"
        ]

        def _norm_closure(s):
            return re.sub(r'[^\w\s]', '', str(s).lower().strip())

        def _token_overlap(a, b):
            ta = set(_norm_closure(a).split())
            tb = set(_norm_closure(b).split())
            if not ta or not tb:
                return 0.0
            return len(ta & tb) / max(len(ta), len(tb))

        # Find terminal milestones: must match terminal keywords
        db_cursor.execute("""
            SELECT pm.name
            FROM project_milestones pm
            WHERE pm.project_id = %s
        """, (project_id,))
        rows = db_cursor.fetchall() or []
        all_milestone_names = [
            (r['name'] if isinstance(r, dict) else r[0])
            for r in rows
        ]

        terminal_names = [
            name for name in all_milestone_names
            if any(k in name.lower() for k in TERMINAL_MILESTONE_KEYWORDS)
        ]

        resolved_names_check = [
            r.get("name", "") for r in resolved_items if r.get("name")
        ]

        for t_name in terminal_names:
            for r_name in resolved_names_check:
                if _token_overlap(t_name, r_name) >= 0.6:
                    signals_fired += 1
                    signal_reasons.append(
                        f"Signal2: Terminal milestone '{t_name}' resolved via '{r_name}'"
                    )
                    break
            if signals_fired >= 2:
                break
    except Exception as e:
        print(f"  [ClosureDetector] Signal 2 error: {e}")

    # --- Signal 3: ZERO_ACTIVE_WORK ---
    try:
        if active_count == 0 and completed_count >= 2:
            signals_fired += 1
            signal_reasons.append(
                f"Signal3: No active work detected, {completed_count} completions found"
            )
    except Exception as e:
        print(f"  [ClosureDetector] Signal 3 error: {e}")

    is_closed = signals_fired >= 2
    if is_closed:
        print(
            f"[ClosureDetector] PROJECT CLOSURE CONFIRMED ({signals_fired}/3 signals): "
            f"{'; '.join(signal_reasons)}"
        )
    else:
        print(
            f"[ClosureDetector] No closure detected ({signals_fired}/3 signals) [active_count={active_count}, completed_count={completed_count}]"
        )

    return is_closed


# ---------------------------------------------------------------------------
# ISSUE 3 & 4: STEP 2G PROGRESS & RESOLVED COUNT HELPERS
# ---------------------------------------------------------------------------

def _extract_progress_pct(milestone_block: str) -> int:
    """
    Extracts the integer percentage from the milestone progress string
    produced by calculate_milestone_progress.

    Example input: "Milestone Progress: 27% (Completed weight: 3.0 / 11.0)"
    Example output: 27
    """
    import re
    if not milestone_block:
        return 0
    match = re.search(r'(\d+(?:\.\d+)?)\s*%', milestone_block)
    if match:
        try:
            return int(float(match.group(1)))
        except ValueError:
            return 0
    return 0


def _count_resolved_in_run(db_cursor, project_id: int, document_id: int) -> int:
    """
    Counts tracker items resolved during processing of this specific document.
    """
    try:
        db_cursor.execute("""
            SELECT COUNT(*) as cnt
            FROM tracker_items
            WHERE project_id = %s
              AND status = 'RESOLVED'
              AND source_document_id = %s
        """, (project_id, document_id))
        row = db_cursor.fetchone()
        cnt = (row['cnt'] if isinstance(row, dict) else row[0]) if row else 0

        # Also count items resolved via reconciliation in this run (resolved_at within last 60 seconds)
        db_cursor.execute("""
            SELECT COUNT(*) as cnt
            FROM tracker_items
            WHERE project_id = %s
              AND status = 'RESOLVED'
              AND resolved_at >= NOW() - INTERVAL 60 SECOND
        """, (project_id,))
        row2 = db_cursor.fetchone()
        cnt2 = (row2['cnt'] if isinstance(row2, dict) else row2[0]) if row2 else 0

        return max(cnt, cnt2)
    except Exception as e:
        print(f"  [Warning] Could not count resolved items: {e}")
        return 0


def _requires_escalation(
    risk_level: str,
    risk_severity: int,
    graph_role: str,
    execution_status: str,
    is_scope_creep: bool = False
) -> bool:
    """
    Deterministically decides if a tracker item requires PM escalation.
    Escalation = PM must take action NOW.

    Generic: uses only risk metadata fields, no hardcoded item names, project names, or document references.

    Returns True (requires escalation) when ANY of:
      - risk_level is CRITICAL (threshold: critical risk level)
      - risk_severity >= 85 (contractually dangerous)
      - graph_role is ROOT_CAUSE (top of blocker chain)
      - execution_status is WAITING_ON_CUSTOMER or WAITING_ON_EXTERNAL (external action required — PM must act)
      - is_scope_creep is True (contractual violation — PM must decide)

    Returns False (no escalation needed) when:
      - Item is IN_PROGRESS with no blockers and no deadline pressure (routine tracking)
      - Item is ISOLATED with risk_severity < 70
      - Item is TERMINAL_ACTIVITY with no active blockers
    """
    # Escalate on CRITICAL severity (threshold: critical risk level)
    if str(risk_level).upper() == "CRITICAL":
        return True

    # Escalate on high contractual risk (threshold: 85+ severity points)
    if risk_severity >= 85:
        return True

    # Escalate on root cause (top of blocker chain, must unblock downstream)
    if str(graph_role).upper() == "ROOT_CAUSE":
        return True

    # Escalate on external/customer-owned blockers (PM intervention needed with external stakeholders)
    if str(execution_status).upper() in ("WAITING_ON_CUSTOMER", "WAITING_ON_EXTERNAL"):
        return True

    # Escalate on scope creep (contractual addition/violation)
    if is_scope_creep:
        return True

    # Everything else does not require immediate escalation
    return False


# ---------------------------------------------------------------------------
# RISK EVALUATION AGENT
# ---------------------------------------------------------------------------

class RiskEvaluationAgent:
    """
    Implements the Activity-Centric risk evaluation flow from risk-tracker-improve-1.md.
    
    Total LLM calls: 3 max (regardless of document size or activity count)
      - Call 1: Activity Extraction
      - Call 2: Batch Risk Evaluation (ambiguous activities only, 0 if all matched)  
      - Call 3: Risk Aggregation
    
    Deterministically-matched activities SKIP the LLM entirely.
    """

    # Confidence threshold above which LLM evaluation is skipped
    DETERMINISTIC_CONFIDENCE_THRESHOLD = 85

    @classmethod
    def _pm_decision(
        cls,
        priority: int,
        owner: str = "Internal",
        is_root_cause: bool = False,
        longest_path: list = None,
        risk_severity: int = 0,
        days_until_due: int = 9999,
        cascade_count: int = 0
    ) -> str:
        """
        Generates PM recommended action based on combined execution priority,
        risk severity, approaching deadlines, and dependency ownership.

        Generic: constructed from runtime values without hardcoded project names.
        """
        chain = " -> ".join([str(x) for x in longest_path]) if longest_path else ""

        # URGENCY OVERRIDE RULES (High severity + imminent deadline)
        # Rule 1: High severity (85+) and deadline within 14 days
        # Rule 2: Medium-High severity (70+) and critical deadline within 7 days
        is_urgent_deadline = (
            (risk_severity >= 85 and days_until_due <= 14) or
            (risk_severity >= 70 and days_until_due <= 7)
        )

        if is_urgent_deadline:
            urgency_parts = []
            if days_until_due <= 7:
                urgency_parts.append(f"Deadline critical: {days_until_due} days remaining.")
            elif days_until_due <= 14:
                urgency_parts.append(f"Approaching deadline: {days_until_due} days remaining.")

            if owner == "Customer":
                urgency_parts.append("Escalate to customer immediately and request ETA.")
            elif owner == "Vendor":
                urgency_parts.append("Review vendor SLA and enforce delivery commitment.")
            else:
                urgency_parts.append("Assign internal resource immediately to unblock.")

            if cascade_count >= 2:
                urgency_parts.append(f"Resolving this unblocks {cascade_count} downstream activities.")

            if urgency_parts:
                return " ".join(urgency_parts)

        # Fallback to priority-band based recommendation
        if is_root_cause and priority >= 80:
            if owner == "Customer": 
                rec = "Escalate to customer immediately. Request ETA. Current project execution is blocked."
            elif owner == "Vendor": 
                rec = "Escalate to vendor immediately. Current project execution is blocked."
            else: 
                rec = "Assign internal engineering resource ASAP. Current project execution is blocked."
                
            rec += " Target completion dates may slip if unresolved."
                
            if chain:
                rec += f"\nExpected unlock: {chain}"
            return rec
            
        if priority >= 80:
            if owner == "Customer": return "Escalate to customer today. Target completion dates may slip if unresolved."
            elif owner == "Vendor": return "Review vendor SLA and follow up. Target completion dates may slip if unresolved."
            else: return "Assign internal engineering resource ASAP. Target completion dates may slip if unresolved."
        elif priority >= 60:
            return "Monitor and align resources for upcoming sprint"
        else:
            return "Track execution progress"

    # ── PUBLIC ENTRY POINT ─────────────────────────────────────────────────────
    # Called by all API routes. Uses the LangGraph evaluation graph singleton.
    @classmethod
    def evaluate_document(cls, project_id: int, document_id: int, document_text: str, db_cursor,
                          activity_map: dict = None, request_map: dict = None,
                          emit: Optional[Callable[[str, int], None]] = None) -> dict:
        """
        Public entry point for document risk evaluation.

        Runs via the LangGraph evaluation graph (evaluation_graph.py):
          validate_order -> load_baseline -> extract_activities -> classify_pmo_activities -> detect_closure
            |-- [closed] -> handle_closure -> END
            +-- [normal] -> context_and_match -> batch_risk_evaluation
                         -> deliverable_progress -> risk_scoring_and_dag
                         -> executive_aggregation -> persist_tracker_items
                         -> lifecycle_assessment -> END

        StateGraph single source of truth (EvaluationState) orchestrates all
        LLM calls, deterministic matching, DAG math, and DB transactions.
        """
        from agents.evaluation_graph import get_evaluation_graph, EvaluationState
        from services.telemetry_service import telemetry
        from core.structured_logger import agent_logger

        exec_trace = telemetry.start_trace(project_id=project_id, document_id=document_id)
        try:
            graph = get_evaluation_graph()
            initial_state: EvaluationState = {
                'project_id':    project_id,
                'document_id':   document_id,
                'document_text': document_text,
                'db_cursor':     db_cursor,
                'activity_map':  activity_map or {},
                'request_map':   request_map or {},
                'emit':          emit,
                # Intermediate results — all start as None/empty
                'risk_params':             None,
                'risk_thresholds':         None,
                'scope_items':             None,
                'all_baseline_items':      None,
                'dependency_graph':        None,
                'dependency_context_block': None,
                'extraction_result':       None,
                'raw_activities':          None,
                'resolved_items':          None,
                # Routing flags
                'is_project_closed': False,
                'pipeline_error':    None,
                # Final output
                'final_result': None,
            }

            final_state = graph.invoke(initial_state)

            if final_state.get('pipeline_error'):
                agent_logger.error(f"[Graph] Pipeline error in EvaluationGraph: {final_state['pipeline_error']}")
                print(f"  [Graph] Pipeline error in EvaluationGraph: {final_state['pipeline_error']}")
                raise RuntimeError(final_state['pipeline_error'])

            result = final_state.get('final_result')
            if result is None:
                raise RuntimeError("Graph returned no final_result")

            exec_trace.finish(status="OK")
            return result

        except Exception as e:
            exec_trace.finish(status="ERROR", error=str(e))
            agent_logger.error(f"[evaluate_document] Graph execution failed ({e})", exc_info=True)
            print(f"  [evaluate_document] Graph execution failed ({e})")
            raise