import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import json
from core.database import get_db_connection
from repositories.baseline_repository import BaselineRepository

with get_db_connection() as conn:
    with conn.cursor() as cursor:
        cursor.execute("SHOW TABLES LIKE '%commit%'")
        print("Tables like commit:", cursor.fetchall())
        cursor.execute("SHOW TABLES LIKE '%milestone%'")
        print("Tables like milestone:", cursor.fetchall())
    data = BaselineRepository.get_latest_baseline_details(conn, 9)
    print("Baseline ID:", data.get("id") if data else None)
    print("Baseline keys:", list(data.keys()) if data else None)
    if data:
        print("work_items count:", len(data.get("work_items", [])))
        print("milestones count:", len(data.get("milestones", [])))
        print("payment_milestones count:", len(data.get("payment_milestones", [])))
        print("governance_obligations count:", len(data.get("governance_obligations", [])))
        print("contextual_records count:", len(data.get("contextual_records", [])))
        print("commitments count in baseline:", len(data.get("commitments", [])))
        for i, c in enumerate(data.get("commitments", [])):
            print(f"Commitment #{i+1}:", json.dumps(c, indent=2, default=str))
        if data.get("governance_obligations"):
            print("Sample governance obligation:", json.dumps(data["governance_obligations"][0], indent=2, default=str))
        if data.get("contextual_records"):
            print("Sample contextual record:", json.dumps(data["contextual_records"][0], indent=2, default=str))
        
        # Check recurring items
        rec_items = [it for it in data.get("scope_items", []) if it.get("is_recurring") or it.get("recurrence_cadence") or it.get("recurrence_frequency")]
        print("Recurring scope items count:", len(rec_items))
        if rec_items:
            print("Sample recurring item:", json.dumps(rec_items[0], indent=2, default=str))

        # Check all items for keywords like commitment, report, status, weekly, review
        commitments = [
            it for it in data.get("scope_items", [])
            if any(k in (it.get("name") or "").lower() or k in (it.get("description") or "").lower() 
                   for k in ["commit", "weekly", "status review", "cadence", "steering", "governance", "sla", "obligation"])
        ]
        print("Items matching commitment/cadence keywords:", len(commitments))
        for c in commitments[:10]:
            print(f"- ID: {c.get('id')}, Name: {c.get('name')}, Category: {c.get('category')}, Deadline: {c.get('deadline') or c.get('estimated_deadline')}, Rec: {c.get('is_recurring')}")
