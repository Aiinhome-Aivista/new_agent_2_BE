import re
from datetime import datetime, date, timedelta
from services.llm_service import LLMService


# Regex for relative week deadline patterns (e.g. "Weeks 1–4", "Week 3", "9 Weeks", "3 weeks")
_WEEKS_RANGE_RE = re.compile(
    r'\b(?:weeks?\s*([0-9]+)\s*(?:[\u2013\u2014\u2012\-]\s*([0-9]+))?|([0-9]+)\s*weeks?)\b',
    re.IGNORECASE,
)


def resolve_relative_week_deadline(deadline_text: str, project_start: date, prior_cumulative_weeks: int = 0) -> tuple[str | None, int]:
    """
    Convert a relative week range or duration to an ISO date.

    Examples (project_start = 2026-10-08):
      "Weeks 1–4"  →  project_start + 4 weeks - 1 day = 2026-11-04 (cum = 4)
      "Week 3"     →  project_start + 3 weeks - 1 day = 2026-10-28 (cum = 3)
      "9 Weeks"    →  project_start + 9 weeks - 1 day = 2026-12-09 (cum = 9)
      Subsequent "3 Weeks" → project_start + (9 + 3) weeks - 1 day = 2026-12-30 (cum = 12)

    Returns (deadline_iso, new_cumulative_weeks).
    """
    if not deadline_text or not project_start:
        return None, prior_cumulative_weeks
    m = _WEEKS_RANGE_RE.search(deadline_text)
    if not m:
        return None, prior_cumulative_weeks
    if m.group(1):
        start_week = int(m.group(1))
        end_week = int(m.group(2)) if m.group(2) else start_week
        new_cum = end_week
    elif m.group(3):
        dur = int(m.group(3))
        new_cum = prior_cumulative_weeks + dur
    else:
        return None, prior_cumulative_weeks
    deadline = project_start + timedelta(weeks=new_cum) - timedelta(days=1)
    return deadline.isoformat(), new_cum

class MilestoneDeadlineExtractor:
    
    # Robust date regex that matches common prefixes including valid through, through, until
    DATE_PATTERNS = [
        r"(?i)(?:completed\s+by|before|after|scheduled\s+for|due\s+on|delivery\s+date|target\s+date|completion\s+date(?:\s+of)?|acceptance\s+date|valid\s+through|valid\s+to|through|until|\bby\b|\bon\b)\s+([0-9]{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+[0-9]{4}|[0-9]{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+[0-9]{1,2}(?:,\s+[0-9]{4})?|[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4}|Q[1-4]\s+[0-9]{4}|End of \s*(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*)"
    ]

    MILESTONE_KEYWORDS = ["UAT", "Deployment", "Go Live", "Training", "Knowledge Transfer"]

    @classmethod
    def extract(cls, candidates: list[dict], project_start: date = None) -> list[dict]:
        """
        Enriches scope items with milestone and deadline information.
        Must run AFTER deduplication.

        B4 FIX: project_start is used to resolve relative week deadlines
        like "Weeks 1–4" → absolute date. Defaults to today if not provided.
        """
        _proj_start = project_start or date.today()
        cumulative_weeks = 0
        llm_batch = []
        for candidate in candidates:
            # 0. Preserve existing timeline metadata if already extracted from table or prior step
            if candidate.get("deadline_text"):
                existing_dt = candidate.get("deadline_text", "")
                if not candidate.get("deadline") and _WEEKS_RANGE_RE.search(existing_dt):
                    res_date, cumulative_weeks = resolve_relative_week_deadline(existing_dt, _proj_start, cumulative_weeks)
                    candidate["deadline"] = res_date
                    candidate["extraction_method"] = candidate.get("extraction_method") or "Deterministic_WeekOffset"
                    candidate["extraction_confidence"] = candidate.get("extraction_confidence") or 0.85
                else:
                    candidate["deadline"] = candidate.get("deadline") or cls._normalize_date(existing_dt)
                    candidate["extraction_method"] = candidate.get("extraction_method") or "Deterministic"
                    candidate["extraction_confidence"] = candidate.get("extraction_confidence") or 0.95
                candidate["milestone"] = candidate.get("milestone") or candidate.get("name")
                continue

            evidence = candidate.get("evidence_text", "")
            desc = candidate.get("description", "")
            combined_text = f"{desc} {evidence}"

            # Default values (Issue 7: NO SCHEDULE INFORMATION)
            candidate["milestone"] = None
            candidate["deadline_text"] = None
            candidate["deadline"] = None
            candidate["extraction_method"] = None
            candidate["extraction_confidence"] = None

            # 1. Deterministic Extraction (Issue 3 & 6: Inline Deadlines)
            found_date_text = None
            found_milestone = None
            candidate_name_lower = candidate.get("name", "").lower()

            # Check for relative week range / duration (e.g. "Weeks 1–4", "9 Weeks")
            week_m = _WEEKS_RANGE_RE.search(candidate.get("name", "")) or _WEEKS_RANGE_RE.search(combined_text)
            if week_m:
                found_date_text = week_m.group(0).strip()
                candidate["deadline_text"] = found_date_text
                res_date, cumulative_weeks = resolve_relative_week_deadline(found_date_text, _proj_start, cumulative_weeks)
                candidate["deadline"] = res_date
                candidate["milestone"] = candidate.get("milestone") or candidate.get("name")
                candidate["extraction_method"] = "Deterministic_WeekOffset"
                candidate["extraction_confidence"] = 0.90
                continue
            
            sentences = re.split(r'\.\s+', combined_text)
            for sentence in sentences:
                has_item = candidate_name_lower in sentence.lower()
                has_mk = any(mk.lower() in sentence.lower() for mk in cls.MILESTONE_KEYWORDS)
                
                # If we have multiple sentences and this one is totally unrelated, skip it
                if len(sentences) > 1 and not (has_item or has_mk or " | " in sentence):
                    continue
                    
                for pattern in cls.DATE_PATTERNS:
                    match = re.search(pattern, sentence)
                    if match:
                        found_date_text = match.group(1).strip()
                        if has_item:
                            found_milestone = candidate.get("name")
                        else:
                            for mk in cls.MILESTONE_KEYWORDS:
                                if mk.lower() in sentence.lower():
                                    found_milestone = mk
                                    break
                        if not found_milestone:
                            found_milestone = candidate.get("name")
                        break
                if found_date_text:
                    break

            if found_date_text:
                candidate["deadline_text"] = found_date_text
                candidate["deadline"] = cls._normalize_date(found_date_text)
                candidate["milestone"] = found_milestone
                candidate["extraction_method"] = "Deterministic"
                candidate["extraction_confidence"] = 0.95
                continue
                
            # If we suspect there is scheduling info but regex failed, use LLM.
            keywords = ["completed by", "before", "after", "scheduled for", "due on", "delivery date", "target date", "completion date", "acceptance date"]
            needs_llm = (
                candidate.get("is_pure_milestone", False) or 
                candidate.get("category") == "MILESTONE" or
                any(kw in combined_text.lower() for kw in keywords) or 
                any(mk.lower() in combined_text.lower() for mk in cls.MILESTONE_KEYWORDS) or
                cls._normalize_date(combined_text) is not None
            )
            
            if needs_llm:
                llm_batch.append({
                    "candidate": candidate,
                    "item_name": candidate["name"],
                    "evidence": combined_text
                })

        # Process LLM queries in batches of 10
        import json
        BATCH_SIZE = 10
        for i in range(0, len(llm_batch), BATCH_SIZE):
            batch_slice = llm_batch[i:i+BATCH_SIZE]
            print(f"[LLM] Extracting milestones for batch of {len(batch_slice)} candidates...")
            
            items_for_prompt = []
            for idx, item in enumerate(batch_slice):
                items_for_prompt.append({
                    "id": str(idx),
                    "item_name": item["item_name"],
                    "evidence": item["evidence"]
                })
                
            from core.prompts import get_batch_deadline_extraction_prompt
            from agents.llm_schemas import BatchDeadlineOutput
            prompt = get_batch_deadline_extraction_prompt(items_for_prompt)
            try:
                try:
                    struct_res = LLMService.generate_structured(prompt, BatchDeadlineOutput, fallback_key="items")
                    if isinstance(struct_res, BatchDeadlineOutput):
                        batch_results = [it.model_dump() for it in struct_res.items]
                    elif isinstance(struct_res, dict):
                        batch_results = struct_res.get("items", [])
                    elif isinstance(struct_res, list):
                        batch_results = struct_res
                    else:
                        batch_results = LLMService.generate_json(prompt)
                except Exception:
                    batch_results = LLMService.generate_json(prompt)

                if not isinstance(batch_results, list):
                    batch_results = [batch_results]

                result_map = {str(res.get("id", "")): res for res in batch_results}
                for idx, item in enumerate(batch_slice):
                    candidate_ref = item["candidate"]
                    res = result_map.get(str(idx), {})
                    if res.get("has_schedule"):
                        candidate_ref["deadline_text"] = res.get("deadline_text")
                        dl_text = candidate_ref.get("deadline_text") or ""
                        if _WEEKS_RANGE_RE.search(dl_text):
                            res_date, cumulative_weeks = resolve_relative_week_deadline(dl_text, _proj_start, cumulative_weeks)
                            candidate_ref["deadline"] = res_date
                        else:
                            candidate_ref["deadline"] = cls._normalize_date(dl_text)
                        candidate_ref["milestone"] = res.get("milestone")
                        candidate_ref["milestone_status"] = res.get("milestone_status", "Planned")
                        candidate_ref["extraction_method"] = "LLM"
                        candidate_ref["extraction_confidence"] = 0.85
                    else:
                        candidate_ref["extraction_method"] = "LLM"
                        candidate_ref["extraction_confidence"] = 0.90
            except Exception as e:
                print(f"Failed to extract milestones for batch {i}: {e}")
                for item in batch_slice:
                    candidate_ref = item["candidate"]
                    candidate_ref["extraction_method"] = "LLM_FAILED"
                    candidate_ref["extraction_confidence"] = 0.0

        return candidates

    @classmethod
    def _normalize_date(cls, text: str) -> str | None:
        """
        Attempts to normalize date strings to YYYY-MM-DD.
        Never guess missing year, but if only day/month provided we might not be able to parse.
        Prompt says: "Never guess missing year. Never invent a normalized date."
        So if it's "15 Apr", standard datetime parsing might append current year. We should be careful.
        Actually, dateparser or similar is best, but we'll use a safe approach.
        """
        if not text:
            return None
            
        # Common strict formats
        # 15/04/2026 or 15-04-2026
        match = re.search(r"(\d{1,2})[\/\-](\d{1,2})[\/\-](\d{4})", text)
        if match:
            day, month, year = match.groups()
            return f"{year}-{int(month):02d}-{int(day):02d}"
            
        # YYYY-MM-DD
        match = re.search(r"(\d{4})[\/\-](\d{1,2})[\/\-](\d{1,2})", text)
        if match:
            year, month, day = match.groups()
            return f"{year}-{int(month):02d}-{int(day):02d}"

        # 15 April 2026 or 15 Apr 2026
        match = re.search(r"(?i)(\d{1,2})\s+([a-z]+)\s+(\d{4})", text)
        if match:
            months = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december",
                      "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
            day, month_str, year = match.groups()
            month_str_lower = month_str.lower()
            month_idx = -1
            
            # Check full months
            for i, m in enumerate(months[:12]):
                if m.startswith(month_str_lower):
                    month_idx = i + 1
                    break
                    
            if month_idx == -1:
                # Check short months
                for i, m in enumerate(months[12:]):
                    if month_str_lower.startswith(m):
                        month_idx = i + 1
                        break
                        
            if month_idx != -1:
                return f"{year}-{month_idx:02d}-{int(day):02d}"

        # December 30, 2026 or Dec 30, 2026 or December 30 2026
        match = re.search(r"(?i)\b([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", text)
        if match:
            months = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december",
                      "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
            month_str, day, year = match.groups()
            month_str_lower = month_str.lower()
            month_idx = -1
            for i, m in enumerate(months[:12]):
                if m.startswith(month_str_lower):
                    month_idx = i + 1
                    break
            if month_idx == -1:
                for i, m in enumerate(months[12:]):
                    if month_str_lower.startswith(m):
                        month_idx = i + 1
                        break
            if month_idx != -1:
                return f"{year}-{month_idx:02d}-{int(day):02d}"

        return None

    @classmethod
    def _extract_via_llm(cls, item_name: str, evidence: str) -> dict:
        from core.prompts import get_single_deadline_extraction_prompt
        prompt = get_single_deadline_extraction_prompt(item_name, evidence)
        try:
            res = LLMService.generate_json(prompt)
            return res
        except Exception:
            return {"has_schedule": False}
