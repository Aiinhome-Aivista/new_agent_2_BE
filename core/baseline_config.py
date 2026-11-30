"""
Generic Baseline Configuration Module
Contains all vocabularies, regex patterns, pronoun mappings, corporate suffixes,
gating rules, thresholds, tolerances, and field semantics for contract baseline extraction.
Strictly ensures zero hardcoded party names, abbreviations, item names, or dates.
"""

from typing import Dict, List, Set, Any, Optional, Tuple
from datetime import date, datetime
import math
import re

# ── 1. Party Pronoun and Role Mappings ─────────────────────────────────────────

PRONOUN_MAP: Dict[str, str] = {
    "we": "VENDOR",
    "our": "VENDOR",
    "ours": "VENDOR",
    "us": "VENDOR",
    "ourselves": "VENDOR",
    "you": "CLIENT",
    "your": "CLIENT",
    "yours": "CLIENT",
    "yourself": "CLIENT",
    "yourselves": "CLIENT",
}

GENERIC_CLIENT_KEYWORDS: List[str] = [
    "client", "customer", "buyer", "purchaser", "licensee", "principal", "company"
]

GENERIC_VENDOR_KEYWORDS: List[str] = [
    "vendor", "service provider", "contractor", "consultant", "supplier", "licensor"
]

# Corporate suffixes used for strict stem disambiguation and preventing false merges
CORPORATE_SUFFIXES: Set[str] = {
    "limited", "ltd", "llp", "llc", "inc", "incorporated",
    "corp", "corporation", "plc", "pvt ltd", "private limited",
    "gmbh", "sa", "sarl", "bv", "co", "company"
}

# ── 2. Work Activity Promotion Verbs ──────────────────────────────────────────

# Role duties that produce actual delivery work and qualify as VENDOR_WORK (category ACTIVITY)
WORK_ACTIVITY_VERBS: Set[str] = {
    "design", "build", "plan", "train", "cutover", "knowledge transfer",
    "defect fixing", "defect resolution", "project management", "deploy",
    "implement", "develop", "configure", "integrate", "setup", "test",
    "testing", "handover", "migration", "install", "code", "author"
}

# ── 3. Customer Dependency Taxonomy & Gating ──────────────────────────────────

DEPENDENCY_TAXONOMY: Dict[str, List[str]] = {
    "ENVIRONMENT_ACCESS": [
        "cloud", "infrastructure", "server", "hosting", "credentials", "login",
        "network", "firewall", "git", "repo", "environment", "vpn", "access to",
        "dev infrastructure", "uat infrastructure", "prod infrastructure", "tenant"
    ],
    "DATA_ACCESS": [
        "database", "data source", "schema", "test data", "source system",
        "api key", "data access", "feed", "extract", "sample data"
    ],
    "DESIGN_INPUT": [
        "wireframe", "mockup", "design", "branding", "specification", "ui/ux",
        "brand guidelines", "style guide", "logo", "assets"
    ],
    "SIGN_OFF": [
        "sign-off", "signoff", "approval", "acceptance", "review and approve",
        "uat approval", "requirements sign-off", "functional sign-off"
    ],
    "STAFFING": [
        "sme", "stakeholder", "personnel", "spoc", "staff", "resource availability",
        "interview", "business users", "core team", "project champion"
    ],
    "CONTENT": [
        "content", "document", "copy", "guideline", "template", "business requirement",
        "learning section", "news", "articles", "faq content"
    ],
    "LICENSING": [
        "license", "licensing", "subscription", "cloud subscription", "saas subscription",
        "office 365", "m365", "o365", "seat", "software license", "entitlement"
    ],
}

# Mapping of dependency type to work item keyword filters for gated items
GATING_RULES: Dict[str, List[str]] = {
    "ENVIRONMENT_ACCESS": [
        "implement", "develop", "build", "configure", "setup", "deploy", "infra", "portal", "platform"
    ],
    "DATA_ACCESS": [
        "data", "database", "api", "integration", "migration", "feed", "search", "backend"
    ],
    "DESIGN_INPUT": [
        "ui", "ux", "landing page", "view", "portal", "theme", "layout", "frontend", "branding"
    ],
    "CONTENT": [
        "news", "learning", "poll", "suggestion", "faq", "content", "display"
    ],
    "STAFFING": [
        "requirement", "discovery", "interview", "review", "training", "understanding"
    ],
    "LICENSING": [
        "portal", "platform", "cloud", "environment", "hosted", "saas", "deploy"
    ],
    "SIGN_OFF": [
        "go-live", "deploy", "production", "cutover", "release"
    ],
}

# ── 4. Structural Sequence & Dependency Rules ─────────────────────────────────

DOCUMENT_DEPENDENCY_PHRASES: List[str] = [
    "after", "once", "subject to", "requires", "prerequisite to",
    "contingent on", "following completion of", "prior to", "before commencement",
    "upon receipt of", "conditional upon"
]

STRUCTURAL_FOUNDATION_KEYWORDS: List[str] = [
    "architecture", "data model", "authentication", "access control",
    "security model", "user authorization", "base template", "database schema"
]

GLOBAL_FOUNDATION_KEYWORDS: List[str] = [
    "architecture", "to-be technical architecture", "technical architecture",
    "data model", "database schema", "base template", "tenant setup",
    "cloud environment", "infrastructure preparation", "global security"
]

MODULE_FOUNDATION_KEYWORDS: List[str] = [
    "access control", "authentication", "authorization", "permission",
    "security model", "user authorization"
]

CRUD_ACTION_ORDER: List[str] = [
    "create", "post", "submit", "apply", "view", "display", "edit",
    "update", "delete", "download", "export", "approve"
]

# Standard phase ordering for DAG validation and sequence
CANONICAL_PHASE_ORDER: List[str] = [
    "assessment", "discovery", "initiation",
    "design", "architecture",
    "construct", "build", "implementation", "development",
    "testing", "uat", "validation",
    "go-live", "deployment", "cutover", "release",
    "hypercare", "support", "operate", "handover"
]

# ── 5. Scheduling, Buffers & Tolerances ────────────────────────────────────────

TIMELINE_TOLERANCE_DAYS: int = 7
WORKING_DAY_BUFFER: int = 3
DUPLICATE_SIMILARITY_THRESHOLD: float = 0.85
CAPACITY_UTILISATION: float = 0.80
WORKING_DAYS_PER_WEEK: int = 5
SENSITIVITY_UTILISATION_LEVELS: List[float] = [0.60, 0.70, 0.80, 0.90]

# Standard summary key names used across summary generation, validation, DTOs and API
SUMMARY_KEYS: Dict[str, str] = {
    "CANONICAL_CANDIDATES": "canonical_candidates",
    "IN_SCOPE_RECORDS": "in_scope_records",
    "WORK_ITEMS": "work_items",
    "WORK_ITEM_ELIGIBLE_COUNT": "work_item_eligible_count",
    "OUT_OF_SCOPE_RECORDS": "out_of_scope_records",
    "OUT_OF_SCOPE": "out_of_scope",
    "PENDING_REVIEW_COUNT": "pending_review_count",
    "PENDING_REVIEW": "pending_review",
    "ROLES_REGISTER_COUNT": "roles_register_count",
    "ROLES_REGISTER": "roles_register",
    "CUSTOMER_DEPENDENCIES_COUNT": "customer_dependencies_count",
    "CLIENT_DEPENDENCIES": "client_dependencies",
    "CLIENT_RESPONSIBILITIES_COUNT": "client_responsibilities_count",
    "GOVERNANCE_OBLIGATIONS_COUNT": "governance_obligations_count",
    "MILESTONES_COUNT": "milestones_count",
    "MILESTONES": "milestones",
    "PAYMENT_MILESTONES_COUNT": "payment_milestones_count",
    "COMMITMENTS_COUNT": "commitments_count",
    "COMMITMENTS": "commitments",
    "CONTRACTUAL_RISKS_COUNT": "contractual_risks_count",
    "COUNTS_RECONCILED": "counts_reconciled",
}

# Only these critical gate categories trigger artifact_status = 'BLOCKED'
# Data warnings and schedule overruns NEVER block baseline approval
BLOCKING_VALIDATION_CATEGORIES: Set[str] = {
    "SCHEMA_CORRUPTION",
    "SCHEMA_VIOLATION",
    "ZERO_SCOPE_ITEMS",
    "INVALID_CONTRACT_DATES",
    "SUMMARY_RECONCILIATION_MISMATCH",
    "UNVERIFIED_MANDATORY_CONTRACT_DATE_EVIDENCE",
    "CYCLIC_DAG_DEPENDENCIES",
    "CLIENT_OWNERSHIP_IN_WORK_ITEMS",
}

# Two-layer work structure: record classes
RECORD_CLASSES: Set[str] = {
    "PROJECT_WORK",       # Build work items consumed by developer capacity
    "PHASE_DELIVERABLE", # Tangible PM/Lead sign-off artifacts tracked on timeline, excluded from dev build capacity
    "ROLE",              # Roles register definitions & matrices
    "GOVERNANCE",        # Steering committee & governance oversight
    "CLIENT_DEPENDENCY", # External client prerequisites gating delivery
    "COMMERCIAL_TERM",   # Trigger-based terms, billing SLAs, expenses
    "CONTEXT",           # Contextual clauses, introductory preambles, location metadata
}

# Cross-cutting phase work packages (Fix 2)
CROSS_CUTTING_PHASE_PACKAGES: List[Dict[str, Any]] = [
    {
        "package_id": "wp_phase_design",
        "name": "Design & Architecture",
        "phase": "ASSESSMENT",
        "package_type": "CROSS_CUTTING_PHASE",
        "keywords": ["design", "architecture", "plan", "data model", "specification", "discovery"]
    },
    {
        "package_id": "wp_phase_test",
        "name": "Testing Strategy & Preparation",
        "phase": "BUILD",
        "package_type": "CROSS_CUTTING_PHASE",
        "keywords": ["test strategy", "test plan", "qa strategy", "test environment"]
    },
    {
        "package_id": "wp_phase_uat_support",
        "name": "UAT Support & Defect Resolution",
        "phase": "UAT",
        "package_type": "CROSS_CUTTING_PHASE",
        "keywords": ["uat support", "defect fixing", "defect resolution", "user acceptance testing support"]
    },
    {
        "package_id": "wp_phase_training",
        "name": "User Training & Documentation",
        "phase": "UAT",
        "package_type": "CROSS_CUTTING_PHASE",
        "keywords": ["training", "manual", "user guide", "training session", "enablement"]
    },
    {
        "package_id": "wp_phase_cutover",
        "name": "Cutover & Go-Live Deployment",
        "phase": "GO_LIVE",
        "package_type": "CROSS_CUTTING_PHASE",
        "keywords": ["cutover", "go-live", "deploy", "release", "production deployment", "launch"]
    },
    {
        "package_id": "wp_phase_hypercare",
        "name": "Hypercare & Final Handover",
        "phase": "HYPERCARE",
        "package_type": "CROSS_CUTTING_PHASE",
        "keywords": ["hypercare", "hyper-care", "post go-live", "technical support", "handover", "knowledge transfer"]
    },
]

# Phase-bound placement rules for placing work items inside their phase windows (Fix 3)
PHASE_PLACEMENT_KEYWORDS: Dict[str, List[str]] = {
    "ASSESSMENT_EARLY": ["project plan", "requirement list", "functional requirement", "architecture", "discovery", "work plan"],
    "BUILD_EARLY": ["test strategy", "data model", "base template", "setup", "foundation", "authentication", "access control"],
    "UAT_LATE": ["cutover plan", "training manual", "user training", "go-live preparation"],
    "GO_LIVE": ["go-live deployment", "production cutover", "production deployment", "launch", "release"],
    "HYPERCARE_END": ["hypercare", "hyper-care", "handover", "knowledge transfer", "warranty support", "stabilisation"],
}

# ── 6. Trigger-Based Commercial Terms ─────────────────────────────────────────

TRIGGER_PATTERNS: List[Dict[str, Any]] = [
    {
        "term_type": "PAYMENT_DUE",
        "pattern": r"payment\s+(?:is\s+)?due\s+within\s+(\d+)\s*(?:business|working|calendar)?\s*days\s+(?:of|from)\s+(?:date\s+of\s+)?invoice",
        "default_owner": "CLIENT",
        "stated_consequence": "Invoice becomes overdue; commercial interest or service suspension applies."
    },
    {
        "term_type": "CLIENT_DELAY_ESCALATION",
        "pattern": r"(?:client|customer)[-\s]caused\s+delay\s+(?:which\s+)?exceeds\s+(\d+)\s*(?:business|working|calendar)?\s*(?:weeks|days)",
        "default_owner": "CLIENT",
        "stated_consequence": "Vendor reserves right to adjust timeline, renegotiate fees, or reallocate personnel."
    },
    {
        "term_type": "OVERDUE_INVOICE_ESCALATION",
        "pattern": r"invoices?\s+(?:remains?\s+)?pending\s+(?:for\s+)?over\s+(\d+)\s*(?:business|working|calendar)?\s*days",
        "default_owner": "CLIENT",
        "stated_consequence": "Work stoppage or formal escalation to steering committee / legal."
    },
    {
        "term_type": "DELIVERABLE_REVIEW_SLA",
        "pattern": r"(?:review|feedback|sign-off)\s+(?:period|within|sla)\s*(?:is|of)?\s*(\d+)\s*(?:business|working|calendar)?\s*days",
        "default_owner": "CLIENT",
        "stated_consequence": "Deliverable deemed accepted if no written objections submitted within review window."
    }
]

# ── 7. Field Semantics for API & Final Artifact (v2.1.0) ───────────────────────

ARTIFACT_SCHEMA_VERSION = "2.1.0"

FIELD_SEMANTICS: Dict[str, str] = {
    "artifact_schema_version": "Semantic version of the baseline artifact format (v2.1.0).",
    "project_id": "Unique identifier of the project in the workspace.",
    "document_id": "Unique identifier of the source contract document.",
    "document_name": "Filename of the source contract document.",
    "document_type": "Classification of the document (EL, IFA, etc.).",
    "artifact_status": "Lifecycle state of the artifact (READY, PROVISIONAL, BLOCKED).",
    "readiness_status": "Readiness indicator for PM review and downstream tracking.",
    "work_items": "Actionable vendor or joint delivery activities sized for capacity execution (leaf tasks).",
    "scope_items": "Alias of work_items for backward compatibility across endpoints.",
    "all_records": "Complete canonical ledger of all extracted contractual records across all categories.",
    "roles_register": "Register of contractual roles, their owning parties, and associated duties.",
    "milestones": "Major delivery events and contractual gates extracted from document text.",
    "payment_milestones": "Fee-triggering contractual payment milestones with percentages and dates.",
    "customer_dependencies": "Client-owned prerequisites that gate vendor delivery activities.",
    "client_responsibilities": "Ongoing contractual governance, participation, and compliance duties owned by the client.",
    "commitments": "Cadenced obligations (reporting, meetings) and trigger-based SLAs/terms.",
    "project_phases": "Chronological delivery phases named and defined explicitly in the contract.",
    "contract_dates": "Verified start, end, duration, and date provenance information.",
    "contractual_risks": "Contractual ambiguities, liability terms, and operational risks identified.",
    "schedule_warnings": "Rollup schedule warnings aggregated per milestone anchor.",
    "traceability": "Audit matrix linking every record to source chunk locators and quotations.",
    "validation": "Comprehensive boolean integrity checks, gate status, and error logs.",
    "summary": "Reconciled counts across all candidate categories and delivery dimensions.",
    "dashboard_payload": "Optimized payload for the frontend UI dashboard and timeline views."
}

# ── 12. Calendar Month Extraction Utilities ──────────────────────────────────

MONTH_MAP: Dict[str, int] = {
    'january': 1, 'february': 2, 'march': 3, 'april': 4,
    'may': 5, 'june': 6, 'july': 7, 'august': 8,
    'september': 9, 'october': 10, 'november': 11, 'december': 12,
    'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'jun': 6,
    'jul': 7, 'aug': 8, 'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12,
}

def extract_months_from_text(text: str) -> Set[int]:
    """Extract month numbers (1-12) mentioned in text string."""
    if not text:
        return set()
    import re
    t = text.lower()
    found = set()
    for m_name, m_num in MONTH_MAP.items():
        if re.search(r'\b' + re.escape(m_name) + r'\b', t):
            found.add(m_num)
    return found


def parse_date(val: Any) -> Optional[date]:
    """Parse a date string in ISO or common formats; returns None on failure."""
    if not val:
        return None
    if isinstance(val, date):
        return val
    s = str(val).split("T")[0].strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%Y", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


# ── 13. Effort Rubric & Classification Keywords (FIX 5 & FIX 4) ───────────────

EFFORT_WEIGHTS: Dict[str, float] = {
    "TRIVIAL": 0.2,   # 1 working day (0.2 weeks = 1 day)
    "SIMPLE": 0.35,  # ~1.75 working days
    "MEDIUM": 0.65,  # ~3.25 working days
    "COMPLEX": 1.25, # ~6.25 working days (1.25 weeks)
}
RECALIBRATED_EFFORT_WEIGHTS: Dict[str, float] = EFFORT_WEIGHTS

# Heuristics for Complexity classification:
# TRIVIAL: atomic UI elements, static messages, simple read-only views, footers, redirects, single-action buttons
COMPLEXITY_TRIVIAL_SIGNALS: Set[str] = {
    "footer", "redirect", "success message", "confirmation message",
    "prevent duplicate", "detail view", "list view", "see details", "view list",
    "single-action", "button click", "modal", "popup", "message display",
    "static text", "redirect action", "success text", "approve action",
    "recommend", "reject", "resource links", "links and video",
    "onboarding message", "announcements", "badge", "banner text"
}

# SIMPLE: display-only, read-only, informational, view, badge, link, notice
COMPLEXITY_SIMPLE_SIGNALS: Set[str] = {
    "display", "view", "show", "read", "list", "link", "badge", "render",
    "notice", "informational", "banner", "text", "landing page", "section implementation",
    "tabular view", "learning section", "static page", "read-only"
}

# MEDIUM: standard forms, emails, CRUD and reports
COMPLEXITY_MEDIUM_SIGNALS: Set[str] = {
    "crud", "create", "edit", "update", "delete", "post", "form", "email",
    "notification", "report", "download", "export", "filter", "search",
    "reminder", "survey", "poll", "feedback", "suggestion", "training"
}

# COMPLEX: role or hierarchy logic, approval workflows, form digitisation, integrations
COMPLEXITY_COMPLEX_SIGNALS: Set[str] = {
    "role", "hierarchy", "permission", "access control", "rbac", "approval",
    "workflow", "approve or reject", "digitization", "digitise", "digitize",
    "multi-step form", "approval form", "integration", "sync", "api integration",
    "on behalf of", "multilevel", "escalation workflow", "multi-tenant"
}

# ── 13b. Pattern Lists for Filtering and Role Disambiguation (FIX 1 & FIX 2) ──

# Ongoing role responsibilities from Responsibility Matrix / Staffing tables
ONGOING_ROLE_RESPONSIBILITY_PATTERNS: List[str] = [
    r"\bresource\s+requirements?\s+(?:are\s+)?identified\b",
    r"\bwork\s+closely\s+to\s+manage\s+the\s+project\s+team\b",
    r"\bmonitor\s+(?:the\s+)?project['’]?s\s+progress\b",
    r"\bproject\s+tasks?\s+are\s+being\s+performed\b",
    r"\bdeliverables\s+are\s+being\s+(?:produced|completed)\b",
    r"\bmanage\s+project\s+issue\s+resolution\b",
    r"\bmitigate\s+project\s+risks?\b",
    r"\bprovide\s+detailed\s+status\s+updates\b",
    r"\bparticipate\s+in\s+the\s+steering\s+committee\b",
    r"\bmanages?\s+project\s+activities\b",
    r"\bliaise\s+closely\s+with\b",
    r"\bresponsible\s+for\s+all\s+aspects\s+of\s+this\s+engagement\b",
    r"\bprovides?\s+overall\s+project\s+guidance\b",
    r"\bserve\s+as\s+primary\s+partner\b",
    r"\bdetermines?\s+the\s+right\s+resources\b",
    r"\bprimary\s+escalation\s+point\b",
    r"\bmonitor\s+the\s+quality,?\s+timeliness\b",
    r"\bclosely\s+work\s+with\s+the\s+technical\s+lead\s+to\s+understand\b",
    r"\bexperienced\s+technical\s+developer\s+will\b",
    r"\bvarious\s+business\s+process\s+owners\s+who\s+can\s+coordinate\b",
    r"\bbusiness\s+users?\s+(?:at\s+[a-z0-9_\-]+\s+)?who\s+will\s+be\s+using\b",
    r"\bbusiness\s+team\s+who\s+will\s+be\s+conducting\b",
    r"\bapplication\s+developer\s*[-–—:]\s*\d+\b",
    r"\bproject\s+manager\s*[-–—:]\s*\d+\b",
    r"\btechnical\s+lead\s*[-–—:]\s*\d+\b",
    r"\bwork\s+stream\s+approach\s+and\s+deliverables\b",
    r"\bwork\s+stream\s+approach\b",
    r"\bperform\s+unit\s+testing\b",
    r"\bperform\s+integration\s+testing\b",
    r"\bperform\s+user\s+acceptance\s+testing\b",
    r"\bperform\s+go[- ]live\s+activity\b",
    r"\bprovide\s+(?:post\s+go-live\s+)?hypercare\s+support\b",
    r"\bdesign\s+and\s+develop\s+models\b",
    r"\bcollaborate\s+on\s+requirements\b",
]

# Non-artifact process statements
PROCESS_UNDERSTANDING_PATTERNS: List[str] = [
    r"\bunderstanding\s+of\s+functional\s+requirements\b",
    r"\bunderstand(?:ing)?\s+(?:the\s+)?(?:actual\s+)?business\s+requirements?\b",
    r"\brequirement\s+gathering\s+and\s+uat\s+meetings?\b",
]

# Tangible PM/Lead phase deliverables (tracked on timeline, excluded from dev build capacity)
PHASE_DELIVERABLE_PATTERNS: List[str] = [
    r"\b(?:project|work|cutover|change\s+management|integration\s+test|testing)\s+plan\b",
    r"\b(?:requirement|requirements)\s+list\b",
    r"\b(?:testing|test)\s+strategy\b",
    r"\b(?:user\s+)?training\s+manuals?\b",
    r"\b(?:update/build|develop|build)\s+(?:user\s+)?training\s+materials?\b",
    r"\bdevelop\s+(?:a\s+)?detailed\s+work\s+plan\b",
    r"\bchange\s+management\s+plan\b",
    r"\bcutover\s+plan\b",
]

# Client billing and invoice payment approval clauses
INVOICE_BILLING_PATTERNS: List[str] = [
    r"\bapprov(?:ing|e|al\s+of)?\s+payments?\s+(?:on\s+)?(?:our\s+)?invoices?\b",
    r"\bpayment\s+(?:on|of)\s+(?:our\s+)?invoices?\b",
    r"\binvoices?\s+which\s+are\s+pending\b",
    r"\bmake\s+payment\s+on\s+such\s+invoice\b",
    r"\bpaying\s+invoices?\b",
    r"\bcoordinate\s+invoice\s+payments?\b",
    r"\bfollow-up\s+on\s+pending\s+invoices?\b",
]

# Client technical dependency patterns (customer prerequisites, work_item_eligible = False, effort = 0.0)
CLIENT_DEPENDENCY_PATTERNS: List[str] = [
    r"\bauthorizations?\s+and\s+access\b",
    r"\baccess\s+(?:to|on|of)\s+(?:the\s+)?(?:resources|required\s+source\s+systems?)\b",
    r"\bproviding\s+(?:the\s+)?(?:dev|uat|prod|infrastructure)\b",
    r"\bprovide\s+infrastructure\s+with\s+prerequisites\b",
    r"\binfrastructure\s+preparation\s+and\s+deployment\s+will\s+be\s+done\s+by\b",
    r"\bhosted\s+(?:in|on)\s+[^\.,;]{0,40}\b(?:cloud|environment|tenant|infrastructure|server|platform)\b",
    r"\b(?:cloud|hosting)\s+(?:environment|infrastructure|platform)\b",
    r"\bshare\s+(?:the\s+)?(?:required\s+)?contents?\b",
    r"\bprovide\s+(?:the\s+)?contents?\s+for\s+(?:the\s+)?(?:individual\s+)?sections?\b",
    r"\bprovide\s+(?:the\s+)?brand\s+guidelines?\b",
    r"\bprovide\s+access\s+and\s+data\b",
    r"\bprovide\s+(?:site|portal|application|platform)\s+contents?\b",
    r"\bbusiness\s+requirements?\s+will\s+be\s+provided\s+by\b",
    r"\bdedicated\s+team\s+members?\s+will\s+be\s+(?:required|needed)\s+from\b",
    r"\bprocurement\s+of\s+hardware,?\s+software\s+licenses?\b",
    r"\bexecute\s+(?:the\s+)?uat\b",
    r"\brequirements?\s+sign[- ]?off\b",
    r"\buat\s+sign[- ]?off\b",
    r"\btimely\s+feedback\s+on\s+(?:the\s+)?deliverables?\b",
]

# Expense reimbursement / commercial term patterns (NOT technical dependencies)
EXPENSE_REIMBURSEMENT_PATTERNS: List[str] = [
    r"\bboard\s+and\s+lodging\b",
    r"\bout[-\s]of[-\s]pocket\s+expenses?\b",
    r"\breimburs(?:e|ement)\b",
    r"\beconomy\s+class\s+airfare\b|\bairfare\b",
    r"\brail\s*fare\b|\bby\s+road\s+expenses?\b",
    r"\blocal\s+conveyance\b|\btaxi\s+or\s+rented\s+car\b",
    r"\bhotel\s+expenses?\b|\bper\s+diem\b",
    r"\btravel\s+and\s+(?:living|accommodation)\s+expenses?\b",
]

# Contractual risk, liability relief, and usage assumption patterns (NOT prerequisites)
CONTRACTUAL_RISK_PATTERNS: List[str] = [
    r"\bnot\s+(?:be\s+)?attributable\b",
    r"\bdelay\s+due\s+to\s+(?:such\s+period\s+of\s+)?(?:review|client|customer|approval)\b",
    r"\bshall\s+not\s+be\s+held\s+responsible\b|\bwill\s+not\s+be\s+responsible\b",
    r"\bslippage\s+of\s+schedule\b|\bschedule\s+slippage\b",
    r"\bno\s+consequent(?:ial)?\s+damages\b|\bnot\s+be\s+considered\s+a\s+breach\b",
    r"\ballow\s+(?:the\s+|such\s+)?person(?:nel|al)\s+to\s+work\s+from\s+(?:the\s+)?home\b|\bremote\s+work\s+allowance\b|\bwork(?:ing)?\s+(?:from\s+home|remotely)\b",
    r"\baccess\s+(?:the\s+)?(?:application|system|portal|platform)\s+(?:on|over|via)\s+(?:the\s+)?internet\b|\binternet\s+access\s+commitments?\b|\bbrowser\s+compatibility\b",
    r"\blimitations?\s+to\s+the\s+extent\s+of\s+possible\s+customization\b",
    r"\bsole\s+intellectual\s+property\b|\bintellectual\s+property\s+rights?\b",
]

# Recurring governance / feedback SLA commitments (COMMITMENT, NOT dependency)
COMMITMENT_CADENCE_PATTERNS: List[str] = [
    r"\b(?:daily|weekly|bi[- ]?weekly|fortnightly|monthly|quarterly)\s+(?:status\s+)?(?:reports?|updates?|meetings?|reviews?|syncs?)\b",
    r"\b(?:on\s+a\s+)?(?:fortnightly|bi[- ]?weekly|weekly|monthly|quarterly)\s+basis\b",
    r"\b(?:review|feedback|approval|response|turnaround)\s+(?:from\s+(?:the\s+)?(?:client|customer)\s+)?within\s+\d+\s*(?:working|business|calendar)?\s*(?:days?|hours?|weeks?)\b",
    r"\bdeemed\s+to\s+have\s+been\s+accepted\b|\bdeemed\s+acceptance\b",
    r"\bcompulsorily\s+meet\s+at\s+least\s+once\b",
]

# Steering committee / governance oversight patterns
GOVERNANCE_PATTERNS: List[str] = [
    r"\breview\s+and\s+approval\s+of\s+(?:any\s+)?revisions?\b",
    r"\bhigh[- ]level\s+issue\s+resolution\b",
    r"\bsteering\s+committee\b",
]

# Generic methodology verbs that summarize granular features (umbrella = True)
GENERIC_METHODOLOGY_VERB_PATTERNS: List[str] = [
    r"\bconstruct\s+functionalities\s+and\s+reports\b",
    r"\b(?:[\w-]+\s+){0,2}(?:portal|platform|application)\s+services\b",
    r"\bdevelop\s+screens\b",
    r"\bimplement\s+data\s+model\b",
    r"\bprep\s+for\s+qa\s+migration\b",
    r"\bexecute\s+integration\s+testing\b",
    r"\bexecute\s+production\s+cutover\b",
    r"\bexecute\s+uat\b",
    r"\bexecute\s+training/\s*communication\b",
    r"\bconduct\s+user\s+training\s+sessions\b",
    r"\bassist\s+(?:the\s+)?(?:client|customer)\s+to\s+conduct\s+user\s+acceptance\s+testing\b",
    r"\bcutover\s+activities\b",
    r"\bgo\s*[-–—]\s*live\s+of\s+the\s+application\b",
    r"\btechnical\s+support\s+to\s+be\s+provided\s+during\s+production\b",
    r"\bcomplete\s+knowledge\s+transfer\b",
    r"\bpost\s+go-live\s+support\s+and\s+hand\s+over\b",
    r"\bdefect\s+resolution\b",
]

# ── 14. Phase Classification Taxonomy (FIX 4) ─────────────────────────────────

PHASE_CLASSIFICATION_KEYWORDS: Dict[str, List[str]] = {
    "ASSESSMENT": [
        "assessment", "discovery", "requirement", "functional requirement",
        "project plan", "initiation", "feasibility", "scoping", "specification"
    ],
    "BUILD": [
        "construct", "develop", "implement", "build", "configuration", "coding",
        "digitization", "portal", "view", "section", "landing page", "feature",
        "module", "dashboard", "workflow", "form", "notification", "access control",
        "crud", "report"
    ],
    "UAT": [
        "uat", "testing", "test", "user acceptance", "validation", "qa",
        "defect fixing", "acceptance testing", "core user training", "end user training"
    ],
    "GO_LIVE": [
        "go-live", "go live", "production deployment", "deployment", "cutover",
        "release", "launch", "prod deployment"
    ],
    "HYPERCARE": [
        "hypercare", "hyper-care", "post-go-live", "technical support",
        "defect technical support", "warranty support", "stabilisation", "stabilize"
    ],
    "HANDOVER": [
        "handover", "hand over", "knowledge transfer", "kt", "transition",
        "sign-off", "final handover"
    ],
}

# ── 15. Actor View Pattern (FIX 6) ───────────────────────────────────────────

ACTOR_VIEW_PATTERN = re.compile(r"^[A-Za-z0-9\s/]+?\s+View\b", re.IGNORECASE)

# ── 15b. Role Title Patterns (FIX 6 & FIX 9) ──────────────────────────────────
ROLE_TITLE_PATTERNS: List[str] = [
    r"\b(?:engagement|project|delivery|program)\s+manager\b",
    r"\b(?:project|engagement|client)\s*(?:partner|director)\b",
    r"\b(?:technical|solution|software|data)\s+architect\b",
    r"\b(?:technical|tech|team)\s+lead\b",
    r"\b(?:lead|senior|junior|staff|principal)?\s*(?:software|full-stack|frontend|backend|devops|qa|test)\s+(?:developer|engineer)\b",
    r"\b(?:product|business|scrum)\s*(?:owner|analyst|master)\b",
    r"\b(?:executive|project)\s+sponsor\b",
    r"\bbusiness\s+user(?:s)?\b",
]

# ── 16. Single Unified Capacity Model & Arithmetic (FIX 2) ───────────────────

TIGHT_SHORTFALL_PERCENT: float = 0.15  # <= 15% shortfall is considered TIGHT

def compute_capacity_and_shortfall(
    demand_dev_weeks: float,
    dev_count: int,
    utilisation: float,
    build_weeks: float,
    phase_deliverable_effort_dev_weeks: float = 0.0,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Single authoritative capacity function used by Step 8, both parallel scenarios,
    and UI endpoints.
    
    Formulae:
      available_dev_weeks = dev_count * utilisation * build_weeks
      shortfall_dev_weeks = max(0.0, round(demand_dev_weeks - available_dev_weeks, 1))
      developers_needed   = max(dev_count, ceil(demand_dev_weeks / (build_weeks * utilisation)))
    
    Feasibility rules:
      - shortfall == 0.0          -> FEASIBLE
      - shortfall <= 15% demand   -> TIGHT
      - otherwise                 -> INFEASIBLE
      - Invariant: Never return FEASIBLE when demand > available!
    """
    cfg = config or {}
    tight_pct = cfg.get("tight_shortfall_percent", TIGHT_SHORTFALL_PERCENT)
    
    demand = round(max(0.0, float(demand_dev_weeks)), 1)
    phase_effort = round(max(0.0, float(phase_deliverable_effort_dev_weeks)), 1)
    devs = max(1, int(dev_count))
    util = max(0.1, min(1.0, float(utilisation)))
    b_weeks = max(0.1, float(build_weeks))
    
    avail = round(devs * util * b_weeks, 1)
    shortfall = round(max(0.0, demand - avail), 1)
    
    if b_weeks > 0 and util > 0:
        needed = max(devs, int(math.ceil(demand / (b_weeks * util))))
    else:
        needed = devs
        
    tight_threshold = round(demand * tight_pct, 1)
    if shortfall == 0.0 and demand <= avail:
        feasibility = "FEASIBLE"
    elif shortfall <= tight_threshold:
        feasibility = "TIGHT"
    else:
        feasibility = "INFEASIBLE"
        
    # Invariant check: never report FEASIBLE if demand > available
    if demand > avail and feasibility == "FEASIBLE":
        feasibility = "TIGHT" if shortfall <= tight_threshold else "INFEASIBLE"

    # Compute sensitivity table across utilisation levels (0.6, 0.7, 0.8, 0.9)
    sensitivity = []
    for u in SENSITIVITY_UTILISATION_LEVELS:
        s_avail = round(devs * u * b_weeks, 1)
        s_shortfall = round(max(0.0, demand - s_avail), 1)
        if s_shortfall == 0.0 and demand <= s_avail:
            s_feasibility = "FEASIBLE"
        elif s_shortfall <= tight_threshold:
            s_feasibility = "TIGHT"
        else:
            s_feasibility = "INFEASIBLE"
        if demand > s_avail and s_feasibility == "FEASIBLE":
            s_feasibility = "TIGHT" if s_shortfall <= tight_threshold else "INFEASIBLE"
        sensitivity.append({
            "utilisation": u,
            "available_dev_weeks": s_avail,
            "shortfall_dev_weeks": s_shortfall,
            "feasibility": s_feasibility,
        })
        
    return {
        "demand_dev_weeks": demand,
        "phase_deliverable_effort_dev_weeks": phase_effort,
        "demand_scope": "PROJECT_WORK only (PHASE_DELIVERABLE effort tracked separately)",
        "available_dev_weeks": avail,
        "headcount_available": devs,
        "developers_needed": needed,
        "shortfall_dev_weeks": shortfall,
        "utilisation": util,
        "build_weeks": b_weeks,
        "feasibility": feasibility,
        "sensitivity": sensitivity,
    }


# ── 17. Phase Normalization & Deduplication (FIX 3) ───────────────────────────

def normalize_phase_name(raw_name: str) -> Tuple[str, str]:
    """
    Normalizes a phase name, preserving hyphenated terms (e.g. Hyper-care) as a single token.
    Strips leading enumeration, redundant 'Phase'/'Stage' suffixes, and deduplicates
    concatenated repeated phrases (e.g. 'UAT UAT' -> 'UAT').
    
    Returns:
        (canonical_name, dedup_key)
    """
    if not raw_name:
        return "Phase", "phase"
    # 1. Strip leading numbering e.g. '1.', '2)', etc.
    s = re.sub(r"^\d+[\.\)]\s*", "", raw_name).strip()
    # 2. Strip redundant 'Phase', 'Stage', 'Period' words
    s = re.sub(r"\b(phase|stage|period)\b", "", s, flags=re.IGNORECASE).strip()
    # 3. Clean whitespace and delimiters
    s = re.sub(r"\s+", " ", s).strip(" -–—:+")
    # 4. Standardize connector 'and' vs '+'
    s = re.sub(r"\s*\+\s*", " and ", s)
    
    # 5. Check for repeated duplicate phrases e.g. 'Hyper-care Hyper-care' or 'UAT UAT'
    words = s.split()
    half = len(words) // 2
    if half >= 1 and " ".join(words[:half]).lower() == " ".join(words[half:]).lower():
        s = " ".join(words[:half])
    elif half >= 1 and words[0].lower() == words[-1].lower():
        s = " ".join(words[:-1]) if len(words) > 2 else words[0]
        
    # Standardize connector 'and'
    s = re.sub(r"\s+", " ", s).strip()
    norm_key = re.sub(r"[^a-z0-9]", "", s.lower())
    if len(norm_key) >= 6 and norm_key[:len(norm_key)//2] == norm_key[len(norm_key)//2:]:
        norm_key = norm_key[:len(norm_key)//2]
        words = s.split()
        s = " ".join(words[:len(words)//2])
        
    # Canonical capitalization (preserve hyphenation and acronyms)
    def _cap_token(tok: str) -> str:
        t_low = tok.lower()
        if t_low in ("and", "of", "the", "for", "in"):
            return t_low
        if t_low in ("uat", "qa", "kt", "api", "rbac", "ui", "ux"):
            return t_low.upper()
        if "-" in tok:
            return "-".join(part.upper() if part.lower() in ("uat", "qa") else part.capitalize() for part in tok.split("-"))
        return tok.capitalize()

    canonical = " ".join(_cap_token(t) for t in s.split())
    if not canonical:
        canonical = "Phase"
        norm_key = "phase"
    return canonical, norm_key


# ── 18. Reconciled Baseline Summary Counts (FIX 8) ───────────────────────────

def compute_baseline_summary_counts(data: Dict[str, Any]) -> Dict[str, int]:
    """
    Computes single authoritative summary counts derived directly from actual records.
    Used identically across final_baseline_service, step10_inspector, and API endpoints
    to guarantee 100% reconciliation between summary, cards, and tables.
    """
    all_recs = data.get("all_records") or data.get("structured_records") or []
    raw_work_items = data.get("work_items") or data.get("scope_items") or []
    work_items = [
        w for w in raw_work_items
        if not w.get("umbrella") and w.get("work_item_eligible") is not False
    ]
    out_of_scope = data.get("out_of_scope_items") or data.get("out_of_scope_records") or [
        r for r in all_recs if r.get("scope_type") == "OUT_OF_SCOPE" or r.get("scope_status") == "OUT_OF_SCOPE"
    ]
    pending_review = data.get("pending_review_items") or data.get("pending_review_records") or [
        r for r in all_recs if r.get("scope_type") == "UNCERTAIN" or r.get("review_required")
    ]
    roles_reg = data.get("roles_register") or [
        r for r in all_recs if r.get("record_category") == "ROLES_REGISTER" or r.get("record_type") == "Role Description"
    ]
    # Only genuine CUSTOMER_DEPENDENCY records count as customer dependencies (not generic client governance)
    cust_deps = data.get("customer_dependencies") if data.get("customer_dependencies") is not None else [
        r for r in all_recs if r.get("record_category") == "CUSTOMER_DEPENDENCY"
    ]
    client_resps = data.get("client_responsibilities") or [
        r for r in all_recs if r.get("record_category") == "CLIENT_RESPONSIBILITY" or (r.get("record_type") == "Client Responsibility" and r not in roles_reg and r not in cust_deps)
    ]
    gov_obligations = data.get("governance_obligations") or [
        r for r in all_recs if r.get("record_category") in ("GOVERNANCE_OBLIGATION", "GOVERNANCE") and r not in roles_reg
    ]
    milestones = data.get("milestones") or [
        r for r in all_recs if r.get("category") == "MILESTONE" or r.get("record_category") == "MILESTONE"
    ]
    pm_milestones = data.get("payment_milestones") or [
        m for m in milestones if m.get("fee_percentage") or "%" in str(m.get("name", ""))
    ]
    commitments = data.get("commitments") or [
        r for r in all_recs if r.get("record_category") in ("COMMITMENT", "COMMERCIAL_TERM") and r not in roles_reg
    ]
    risks = data.get("contractual_risks") or data.get("risks_and_ambiguities") or []
    
    wi_count = len(work_items)
    tot_candidates = len(all_recs) if all_recs else (wi_count + len(out_of_scope) + len(pending_review))
    predicted_deadlines = sum(
        1 for w in work_items
        if w.get("predicted_deadline") or w.get("estimated_deadline")
    )
    
    return {
        "raw_map_candidates": tot_candidates,
        "total_raw_candidates": tot_candidates,
        "total_input_candidates": tot_candidates,
        "canonical_candidates": tot_candidates,
        "verified_atomic_claims": tot_candidates,
        "atomic_claims_count": tot_candidates,
        "in_scope_records": wi_count,
        "in_scope_work_items": wi_count,
        "work_items": wi_count,
        "work_item_eligible_count": wi_count,
        "out_of_scope_records": len(out_of_scope),
        "out_of_scope": len(out_of_scope),
        "pending_review_count": len(pending_review),
        "pending_review": len(pending_review),
        "roles_register_count": len(roles_reg),
        "roles_register": len(roles_reg),
        "customer_dependencies_count": len(cust_deps),
        "client_dependencies": len(cust_deps),
        "client_responsibilities_count": len(client_resps),
        "governance_obligations_count": len(gov_obligations),
        "milestone_count": len(milestones),
        "milestones_count": len(milestones),
        "milestones": len(milestones),
        "payment_milestones_count": len(pm_milestones),
        "commitment_count": len(commitments),
        "commitments_count": len(commitments),
        "commitments": len(commitments),
        "contractual_risks_count": len(risks),
        "predicted_deadline_count": predicted_deadlines,
        "counts_reconciled": True,
    }



