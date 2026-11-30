import os
import sys

# Ensure backend root is on sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.scope_section_detector import ScopeSectionDetector
from services.deep_scan_extractor import DeepScanExtractor
from services.step4_inspector import Step4Inspector
from services.step5_inspector import Step5Inspector
from services.scope_deduplicator import ScopeDeduplicator
from services.work_package_service import WorkPackageService
from services.final_baseline_service import FinalBaselineService


class TestExtractionQualityFixesP1ToP4:
    """Regression suite covering structural pre-filtering, classification boundaries,
    review-gate hygiene, and phase/semantic deduplication (P1-P4)."""

    # ── P1: Structural & Appendix / Role Matrix Pre-Filter ──────────────────

    def test_p1_long_role_table_cell_does_not_trigger_section_heading(self):
        long_role_row = (
            "| Project Director | • Manage project execution, change requests, and timely "
            "sign-offs on deliverables from stakeholders to keep implementation on track |"
        )
        is_heading, section_name, _conf = ScopeSectionDetector.is_structural_heading(long_role_row)
        assert is_heading is False

    def test_p1_appendix_role_matrix_filtered_while_contract_metadata_preserved(self):
        role_seg = {
            "chunk_index": 26,
            "section": "Appendix 1: Roles and Responsibilities",
            "in_appendix": True,
            "text": "| Technical Lead | Implement technical architecture and Change Management Plan |",
        }
        assert DeepScanExtractor._is_appendix_or_role_table_segment(role_seg) is True

        contract_date_seg = {
            "chunk_index": 1,
            "section": "Engagement Period",
            "in_appendix": False,
            "text": "The engagement expires on 30th April 2027. Responsibility: GL to provide approvals.",
        }
        assert DeepScanExtractor._is_appendix_or_role_table_segment(contract_date_seg) is False

    def test_p1_step4_keeps_role_matrix_and_client_content_out_of_work_items(self):
        role_cand = Step4Inspector.structure_candidate({
            "candidate_id": "c_role_1",
            "name": "Technical Lead - Change Management Plan",
            "description": "Manage change management plan deliverables and release gates.",
            "evidence_snippet": "Technical Lead - Manage Change Management Plan",
            "section": "Roles and Responsibilities",
            "source_locator": "chunk_28",
            "scope_status": "IN_SCOPE",
            "record_type": "DELIVERABLE",
        })
        assert role_cand["work_item_eligible"] is False

        client_content_cand = Step4Inspector.structure_candidate({
            "candidate_id": "c_content_1",
            "name": "Implementation - Site section contents",
            "description": "Provide the contents for the individual sections in the site as applicable.",
            "evidence_snippet": "Provide the contents for the individual sections in the site as applicable.",
            "candidate_type": "Clause",
            "section": "Methodology",
            "source_locator": "chunk_23",
            "scope_status": "IN_SCOPE",
        })
        assert client_content_cand["work_item_eligible"] is False
        assert client_content_cand["record_category"] in ("CUSTOMER_DEPENDENCY", "CLIENT_RESPONSIBILITY")

        uat_assist_cand = Step4Inspector.structure_candidate({
            "candidate_id": "c_uat_assist",
            "name": "Go-Live - UAT assistance and sign off",
            "description": "Assists client to conduct UAT and obtain UAT sign off",
            "evidence_snippet": "Assists client to conduct UAT and obtain UAT sign off",
            "candidate_type": "Clause",
            "section": "Deliverables",
            "source_locator": "chunk_10",
            "scope_status": "IN_SCOPE",
        })
        assert uat_assist_cand["record_category"] != "CUSTOMER_DEPENDENCY"
        assert uat_assist_cand["work_item_eligible"] is True

    # ── P2: Dependency vs Expense / Risk / Commitment / Routine Separation ──

    def test_p2_step4_separates_expenses_risks_slas_from_customer_dependencies(self):
        expense = Step4Inspector.structure_candidate({
            "candidate_id": "c_exp",
            "name": "Board and lodging expenses",
            "description": "Client shall reimburse actual travel, local conveyance, and board and lodging expenses.",
            "evidence_snippet": "Client shall reimburse board and lodging and local conveyance expenses.",
            "section": "Dependencies",
            "source_locator": "chunk_12",
            "scope_status": "IN_SCOPE",
        })
        assert expense["record_category"] == "COMMERCIAL_TERM"
        assert expense["record_category"] != "CUSTOMER_DEPENDENCY"

        risk = Step4Inspector.structure_candidate({
            "candidate_id": "c_risk",
            "name": "Delay due to client review",
            "description": "Any delay due to Client review shall not be attributable to Vendor.",
            "evidence_snippet": "Delay due to client review shall not be attributable to Vendor.",
            "section": "Dependencies",
            "source_locator": "chunk_14",
            "scope_status": "IN_SCOPE",
        })
        assert risk["record_category"] == "ASSUMPTION"
        assert risk["record_category"] != "CUSTOMER_DEPENDENCY"

        sla = Step4Inspector.structure_candidate({
            "candidate_id": "c_sla",
            "name": "Weekly status reports",
            "description": "Project Manager will share weekly status reports every Friday.",
            "evidence_snippet": "Share weekly status reports with Steering Committee.",
            "section": "Governance",
            "source_locator": "chunk_24",
            "scope_status": "IN_SCOPE",
        })
        assert sla["record_category"] in ("COMMITMENT", "GOVERNANCE")
        assert sla["record_category"] != "CUSTOMER_DEPENDENCY"

    def test_p2_final_baseline_filters_non_prerequisites_and_dedups_core_deps(self, tmp_path):
        s4_records = [
            {
                "candidate_id": "d_host_1",
                "name": "Cloud Hosting",
                "description": "Client will provide cloud hosting environment.",
                "record_type": "DEPENDENCY",
                "record_category": "CUSTOMER_DEPENDENCY",
                "scope_type": "IN_SCOPE",
                "scope_status": "IN_SCOPE",
                "role": "EXTERNAL_PREREQUISITE",
                "work_item_eligible": False,
                "source_locator": "chunk_7",
            },
            {
                "candidate_id": "d_host_2",
                "name": "Azure Cloud and SharePoint Hosting",
                "description": "Hosted in Microsoft Azure Cloud and SharePoint tenant.",
                "record_type": "DEPENDENCY",
                "record_category": "CUSTOMER_DEPENDENCY",
                "scope_type": "IN_SCOPE",
                "scope_status": "IN_SCOPE",
                "role": "EXTERNAL_PREREQUISITE",
                "work_item_eligible": False,
                "source_locator": "chunk_18",
            },
            {
                "candidate_id": "d_uat_1",
                "name": "Execute UAT and sign-off",
                "description": "Client to execute UAT and provide formal sign-off.",
                "record_type": "DEPENDENCY",
                "record_category": "CUSTOMER_DEPENDENCY",
                "scope_type": "IN_SCOPE",
                "scope_status": "IN_SCOPE",
                "role": "EXTERNAL_PREREQUISITE",
                "work_item_eligible": False,
                "source_locator": "chunk_8",
            },
            {
                "candidate_id": "d_uat_2",
                "name": "UAT Sign-off",
                "description": "UAT sign-off required prior to production cutover.",
                "record_type": "DEPENDENCY",
                "record_category": "CUSTOMER_DEPENDENCY",
                "scope_type": "IN_SCOPE",
                "scope_status": "IN_SCOPE",
                "role": "EXTERNAL_PREREQUISITE",
                "work_item_eligible": False,
                "source_locator": "chunk_16",
            },
            {
                "candidate_id": "d_expense",
                "name": "Board and lodging expenses",
                "description": "Reimburse board and lodging and local conveyance.",
                "record_type": "DEPENDENCY",
                "record_category": "CUSTOMER_DEPENDENCY",
                "scope_type": "CLIENT_DEPENDENCY",
                "role": "CLIENT_DUTY",
                "work_item_eligible": False,
                "source_locator": "chunk_12",
            },
            {
                "candidate_id": "d_invoice",
                "name": "Coordinate timely invoice payments",
                "description": "Follow up on pending invoices for timely payment.",
                "record_type": "DEPENDENCY",
                "record_category": "CUSTOMER_DEPENDENCY",
                "scope_type": "CLIENT_DEPENDENCY",
                "role": "CLIENT_DUTY",
                "work_item_eligible": False,
                "source_locator": "chunk_33",
            },
        ]
        s4 = {"project_id": 91, "document_id": 910, "final_verdict": "PASSED", "structured_records": s4_records}
        s5 = {
            "project_id": 91,
            "document_id": 910,
            "proposed_scope_items": [],
            "pending_review_records": [],
            "merge_reconciliation": [],
        }
        s8 = {
            "project_id": 91,
            "document_id": 910,
            "milestones_preview": [],
            "project_phases": [],
            "dependencies_preview": [],
            "dag_acyclic": True,
        }
        s9 = {
            "project_id": 91,
            "document_id": 910,
            "customer_dependencies": s4_records,
            "consolidated_commitments": [],
            "client_responsibilities": [],
        }
        s10 = {"project_id": 91, "document_id": 910}

        final = FinalBaselineService.build_final_baseline(
            project_id=91,
            document_id=910,
            doc_name="test_el.docx",
            run_id="t_p2",
            execution_mode="DRY_RUN",
            step_data={4: s4, 5: s5, 8: s8, 9: s9, 10: s10},
            logs_dir=str(tmp_path),
        )
        dep_names = [d["name"] for d in final["customer_dependencies"]]
        assert len(dep_names) == 2
        assert "Azure Cloud and SharePoint Hosting" in dep_names
        assert "Execute UAT and sign-off" in dep_names
        assert not any("board and lodging" in n.lower() for n in dep_names)
        assert not any("invoice" in n.lower() for n in dep_names)

    # ── P3: Review-Gate Hygiene (Factual Metadata Not Flagged Pending) ─────

    def test_p3_hygiene_does_not_flag_factual_metadata_as_pending_review(self):
        records = [
            {
                "candidate_id": "m_term",
                "name": "Engagement Term",
                "description": "Effective 22nd January 2027 through 30th April 2027.",
                "record_category": "CONTEXTUAL_INFORMATION",
                "scope_type": "IN_SCOPE",
                "work_item_eligible": False,
                "source_locator": "chunk_1",
            },
            {
                "candidate_id": "m_scope",
                "name": "Organizational Scope - Google Limited",
                "description": "Google Limited entity Bangalore.",
                "record_category": "CONTEXTUAL_INFORMATION",
                "scope_type": "IN_SCOPE",
                "work_item_eligible": False,
                "source_locator": "chunk_1",
            },
            {
                "candidate_id": "m_onsite",
                "name": "Onsite Location - Google Limited Bangalore",
                "description": "Bangalore office.",
                "record_category": "CONTEXTUAL_INFORMATION",
                "scope_type": "IN_SCOPE",
                "work_item_eligible": False,
                "source_locator": "chunk_1",
            },
            {
                "candidate_id": "w_valid",
                "name": "Design - Testing strategy",
                "description": "Define unit, integration, and acceptance testing strategy.",
                "record_category": "PHASE_DELIVERABLE",
                "scope_type": "IN_SCOPE",
                "work_item_eligible": True,
                "source_locator": "chunk_22",
            },
            {
                "candidate_id": "p_legal",
                "name": "Delay from travel restrictions",
                "description": "Liability exemption if travel restrictions occur.",
                "record_category": "LEGAL_CONTINGENCY",
                "scope_type": "UNCERTAIN",
                "work_item_eligible": False,
                "review_required": True,
                "review_reason": "Contractual travel restriction contingency clause requiring legal/commercial review",
                "source_locator": "chunk_19",
            },
        ]

        cleaned, pr_additions, _roles = WorkPackageService.apply_hygiene(records, [])
        pr_ids = {p.get("candidate_id") for p in pr_additions}
        assert "m_term" not in pr_ids
        assert "m_scope" not in pr_ids
        assert "m_onsite" not in pr_ids
        assert "w_valid" not in pr_ids
        by_id = {r["candidate_id"]: r for r in cleaned}
        assert by_id["m_term"].get("scope_type") != "PENDING_REVIEW"
        assert by_id["m_scope"].get("scope_type") != "PENDING_REVIEW"
        assert by_id["w_valid"].get("scope_type") != "PENDING_REVIEW"

    # ── P4: Lower Dedup Threshold (0.82) + Semantic / Phase Safety Guards ──

    def test_p4_consolidates_phase_training_and_preserves_distinct_capabilities(self):
        # 1. Consolidate training items across Construct & Implementation phases
        training_items = [
            {
                "candidate_id": "t1",
                "name": "Construct - User training",
                "description": "Conduct user training sessions.",
                "record_type": "Deliverable",
                "scope_status": "IN_SCOPE",
            },
            {
                "candidate_id": "t2",
                "name": "Construct - Update/build training materials",
                "description": "Prepare and update training materials.",
                "record_type": "Deliverable",
                "scope_status": "IN_SCOPE",
            },
            {
                "candidate_id": "t3",
                "name": "Implementation - Develop user training manuals",
                "description": "Develop user training manuals.",
                "record_type": "Vendor Responsibility",
                "scope_status": "IN_SCOPE",
            },
        ]
        consolidated, merges = ScopeDeduplicator.deduplicate(training_items)
        assert len(consolidated) == 1
        assert len(merges) == 2

        # 2. Must NOT false-merge distinct capabilities / test levels / locations at 0.82
        distinct_pairs = [
            (
                {"candidate_id": "a1", "name": "Admin View - See Applicants List", "record_type": "REQUIREMENT", "scope_status": "IN_SCOPE"},
                {"candidate_id": "a2", "name": "Admin View - See applicant details", "record_type": "REQUIREMENT", "scope_status": "IN_SCOPE"},
            ),
            (
                {"candidate_id": "b1", "name": "vConnect Employee Info Section", "record_type": "REQUIREMENT", "scope_status": "IN_SCOPE"},
                {"candidate_id": "b2", "name": "vConnect Employee Learning Section", "record_type": "REQUIREMENT", "scope_status": "IN_SCOPE"},
            ),
            (
                {"candidate_id": "c1", "name": "Construct - Unit testing", "record_type": "DELIVERABLE", "scope_status": "IN_SCOPE"},
                {"candidate_id": "c2", "name": "Construct - Integration testing", "record_type": "DELIVERABLE", "scope_status": "IN_SCOPE"},
            ),
            (
                {"candidate_id": "d1", "name": "Onsite Project Lead", "record_type": "REQUIREMENT", "scope_status": "IN_SCOPE"},
                {"candidate_id": "d2", "name": "Offshore Project Lead", "record_type": "REQUIREMENT", "scope_status": "IN_SCOPE"},
            ),
        ]
        for left, right in distinct_pairs:
            can_m, _reason, _score = ScopeDeduplicator.can_merge(left, right, similarity_threshold=0.82)
            assert can_m is False, f"False merge between {left['name']!r} and {right['name']!r}"

    def test_cross_domain_generic_sow_works_without_demo_el_terms(self, tmp_path):
        """Verify all P1-P4 mechanisms operate generically on an unrelated FinTech Cloud SOW."""
        from services.party_resolver import PartyResolver

        preamble = (
            'This Letter of Engagement confirms that Northstar Cloud Systems LLP ("we" / "NCS") '
            'has been engaged by Meridian Bank PLC ("you" / "MB") for the Meridian Treasury & Claims '
            'Platform implementation effective from 1st June 2027 and valid till 15th December 2027.'
        )
        try:
            reg = PartyResolver.extract_parties_from_preamble(preamble)
            assert "meridian bank plc" in (reg.client_name or "").lower()
            assert "mb" in reg.client_aliases

            # 1. P1 generic acronym preservation ("Responsibility: MB") & Appendix role skip
            mb_prereq_seg = {
                "chunk_index": 3,
                "section": "Dependencies",
                "section_source": "Responsibility: MB",
                "in_appendix": False,
                "text": "MB shall provide source systems and data access before build start.",
            }
            assert DeepScanExtractor._is_appendix_or_role_table_segment(mb_prereq_seg) is False

            role_seg = {
                "chunk_index": 18,
                "section": "Appendix B: Roles & Responsibilities",
                "in_appendix": True,
                "text": "| Project Director | Responsible for all aspects of this engagement and project tasks are being performed. |",
            }
            assert DeepScanExtractor._is_appendix_or_role_table_segment(role_seg) is True

            # 2. P2 generic separation on FinTech / ERP items
            biweekly = Step4Inspector.structure_candidate({
                "candidate_id": "f_cad",
                "name": "Bi-weekly stakeholder updates",
                "description": "NCS Project Manager will provide bi-weekly status updates on a fortnightly basis.",
                "evidence_snippet": "Provide bi-weekly status updates on a fortnightly basis.",
                "section": "Governance",
                "source_locator": "chunk_5",
                "scope_status": "IN_SCOPE",
            })
            assert biweekly["record_category"] in ("COMMITMENT", "GOVERNANCE")

            per_diem = Step4Inspector.structure_candidate({
                "candidate_id": "f_exp",
                "name": "Travel and hotel per diem",
                "description": "MB will reimburse travel and living expenses including per diem and hotel expenses.",
                "evidence_snippet": "Reimburse travel and living expenses including per diem and hotel expenses.",
                "section": "Dependencies",
                "source_locator": "chunk_6",
                "scope_status": "IN_SCOPE",
            })
            assert per_diem["record_category"] == "COMMERCIAL_TERM"

            # 3. P4 generic module discriminator + multi-cloud preservation + cross-phase dedup
            can_merge_mods, _, _ = ScopeDeduplicator.can_merge(
                {"candidate_id": "m1", "name": "Claims - Execute UAT", "record_type": "Deliverable", "scope_status": "IN_SCOPE"},
                {"candidate_id": "m2", "name": "Treasury - Execute UAT", "record_type": "Deliverable", "scope_status": "IN_SCOPE"},
            )
            assert can_merge_mods is False

            can_merge_clouds, _, _ = ScopeDeduplicator.can_merge(
                {"candidate_id": "cl1", "name": "AWS Cloud Hosting", "record_type": "DEPENDENCY", "record_category": "CUSTOMER_DEPENDENCY", "scope_status": "IN_SCOPE"},
                {"candidate_id": "cl2", "name": "GCP Cloud Hosting", "record_type": "DEPENDENCY", "record_category": "CUSTOMER_DEPENDENCY", "scope_status": "IN_SCOPE"},
            )
            assert can_merge_clouds is False

            # Generic Cloud Hosting + AWS Cloud Hosting merge cleanly when only one names the provider
            s4_recs = [
                {
                    "candidate_id": "d_gen_host",
                    "name": "Cloud Hosting",
                    "description": "Client will provide cloud environment.",
                    "record_type": "DEPENDENCY",
                    "record_category": "CUSTOMER_DEPENDENCY",
                    "scope_type": "IN_SCOPE",
                    "scope_status": "IN_SCOPE",
                    "role": "EXTERNAL_PREREQUISITE",
                    "source_locator": "chunk_4",
                },
                {
                    "candidate_id": "d_aws",
                    "name": "AWS Cloud Hosting",
                    "description": "Hosted in AWS cloud environment.",
                    "record_type": "DEPENDENCY",
                    "record_category": "CUSTOMER_DEPENDENCY",
                    "scope_type": "IN_SCOPE",
                    "scope_status": "IN_SCOPE",
                    "role": "EXTERNAL_PREREQUISITE",
                    "source_locator": "chunk_7",
                },
                {
                    "candidate_id": "d_gcp",
                    "name": "GCP Cloud Hosting",
                    "description": "Hosted in GCP cloud tenant.",
                    "record_type": "DEPENDENCY",
                    "record_category": "CUSTOMER_DEPENDENCY",
                    "scope_type": "IN_SCOPE",
                    "scope_status": "IN_SCOPE",
                    "role": "EXTERNAL_PREREQUISITE",
                    "source_locator": "chunk_8",
                },
                per_diem,
                biweekly,
            ]
            final = FinalBaselineService.build_final_baseline(
                project_id=92,
                document_id=920,
                doc_name="meridian_fintech_sow.docx",
                run_id="t_generic",
                execution_mode="DRY_RUN",
                step_data={
                    4: {"project_id": 92, "document_id": 920, "final_verdict": "PASSED", "structured_records": s4_recs},
                    5: {"project_id": 92, "document_id": 920, "proposed_scope_items": [], "pending_review_records": [], "merge_reconciliation": []},
                    8: {"project_id": 92, "document_id": 920, "milestones_preview": [], "project_phases": [], "dependencies_preview": [], "dag_acyclic": True},
                    9: {"project_id": 92, "document_id": 920, "customer_dependencies": s4_recs, "consolidated_commitments": [], "client_responsibilities": []},
                    10: {"project_id": 92, "document_id": 920},
                },
                logs_dir=str(tmp_path),
            )
            dep_names = [d["name"] for d in final["customer_dependencies"]]
            assert dep_names == ["AWS Cloud Hosting", "GCP Cloud Hosting"]
        finally:
            PartyResolver.register_parties({})
