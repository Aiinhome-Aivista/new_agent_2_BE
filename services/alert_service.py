import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any
from core.config import settings

class AlertService:
    _IN_MEMORY_COOLDOWN: Dict[tuple, datetime] = {}

    @classmethod
    def _ensure_tables(cls, conn=None):
        """Ensures the alerts table exists in MySQL for persistent cooldown tracking."""
        should_close = False
        if conn is None:
            try:
                from core.database import get_db_connection
                conn = get_db_connection()
                should_close = True
            except Exception:
                return
        if not conn:
            return
        try:
            cur = conn.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS alerts (
                    id BIGINT PRIMARY KEY AUTO_INCREMENT,
                    project_id BIGINT NOT NULL,
                    alert_type VARCHAR(100) NOT NULL DEFAULT 'EMAIL',
                    subject VARCHAR(255) NOT NULL,
                    recipient VARCHAR(255) NULL,
                    content TEXT NULL,
                    sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_alerts_project_sub (project_id, subject, sent_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)
            conn.commit()
            cur.close()
        except Exception as e:
            print(f"[AlertService] Warning creating alerts table: {e}")
        finally:
            if should_close:
                try:
                    conn.close()
                except Exception:
                    pass

    @classmethod
    def is_email_on_cooldown(
        cls,
        project_id: int,
        subject: str,
        cooldown_hours: int = 24,
        conn=None,
    ) -> bool:
        """
        Durable database cooldown check querying the MySQL `alerts` table.
        Falls back to in-memory dictionary if database is unreachable.
        """
        sub_norm = subject.strip().lower()
        now = datetime.now(timezone.utc)

        # 1. Database check
        should_close = False
        if conn is None:
            try:
                from core.database import get_db_connection
                conn = get_db_connection()
                should_close = True
            except Exception:
                conn = None

        if conn:
            try:
                cls._ensure_tables(conn)
                cur = conn.cursor(dictionary=True)
                cur.execute("""
                    SELECT MAX(COALESCE(sent_at, created_at)) as last_sent
                    FROM alerts
                    WHERE project_id = %s
                      AND LOWER(title) = %s
                """, (project_id, sub_norm))
                row = cur.fetchone()
                cur.close()
                if row and row.get("last_sent"):
                    last_dt = row["last_sent"]
                    if hasattr(last_dt, "tzinfo") and last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=timezone.utc)
                    elapsed = (now - last_dt).total_seconds() / 3600.0
                    if elapsed < cooldown_hours:
                        return True
            except Exception as dbe:
                print(f"[AlertService] DB cooldown check fallback: {dbe}")
            finally:
                if should_close:
                    try:
                        conn.close()
                    except Exception:
                        pass

        # 2. In-memory fallback
        mem_key = (project_id, sub_norm)
        last_mem = cls._IN_MEMORY_COOLDOWN.get(mem_key)
        if last_mem:
            if hasattr(last_mem, "tzinfo") and last_mem.tzinfo is None:
                last_mem = last_mem.replace(tzinfo=timezone.utc)
            elapsed = (now - last_mem).total_seconds() / 3600.0
            if elapsed < cooldown_hours:
                return True

        return False

    @classmethod
    def record_alert(
        cls,
        project_id: int,
        subject: str,
        recipient: Optional[str] = None,
        content: Optional[str] = None,
        alert_type: str = "EMAIL",
        conn=None,
    ) -> None:
        """Persists sent alert into MySQL `alerts` table and updates in-memory cache."""
        sub_norm = subject.strip().lower()
        now = datetime.now(timezone.utc)
        cls._IN_MEMORY_COOLDOWN[(project_id, sub_norm)] = now

        should_close = False
        if conn is None:
            try:
                from core.database import get_db_connection
                conn = get_db_connection()
                should_close = True
            except Exception:
                conn = None

        if conn:
            try:
                cls._ensure_tables(conn)
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO alerts (project_id, finding_id, alert_type, severity, title, message, recipient_email, status, sent_at)
                    VALUES (%s, NULL, %s, 'HIGH', %s, %s, %s, 'SENT', NOW())
                """, (project_id, alert_type, sub_norm, content or "", recipient or ""))
                conn.commit()
                cur.close()
            except Exception as e:
                print(f"[AlertService] Failed to record alert to DB: {e}")
            finally:
                if should_close:
                    try:
                        conn.close()
                    except Exception:
                        pass

    @classmethod
    def send_email(cls, to_email: str, subject: str, body: str, html_body: str = None, project_id: int = 0):
        cls.record_alert(project_id=project_id, subject=subject, recipient=to_email, content=body)

        if not settings.SMTP_SERVER:
            # Dummy output if SMTP is not configured
            print(f"--- DUMMY EMAIL ---")
            print(f"To: {to_email}")
            print(f"Subject: {subject}")
            print(f"Body: {body}")
            print(f"-------------------")
            return
            
        try:
            msg = MIMEMultipart()
            msg['From'] = settings.SMTP_EMAIL or "acse@support.com"
            msg['To'] = to_email
            msg['Subject'] = subject
            
            if html_body:
                msg.attach(MIMEText(html_body, 'html'))
            else:
                msg.attach(MIMEText(body, 'plain'))
            
            server = smtplib.SMTP(settings.SMTP_SERVER, settings.SMTP_PORT)
            if settings.SMTP_EMAIL and settings.SMTP_PASSWORD:
                server.starttls()
                server.login(settings.SMTP_EMAIL, settings.SMTP_PASSWORD)
                
            server.send_message(msg)
            server.quit()
        except Exception as e:
            print(f"Failed to send email: {e}")
            
    @classmethod
    def alert_high_risk(cls, project_id: int, item_name: str, reasoning: str, stakeholders: list):
        subject = f"[ACSE ALERT] High Risk Item Detected - Project {project_id}"
        if cls.is_email_on_cooldown(project_id, subject):
            return

        body = f"""
A high-risk out-of-scope item was detected by ACSE.

Item: {item_name}
Reasoning: {reasoning}

Please review this item in the ACSE Tracker.
"""
        for stakeholder in stakeholders:
            if stakeholder.get('role') in ['ENGAGEMENT_MANAGER', 'PROJECT_LEAD']:
                cls.send_email(stakeholder.get('email', ''), subject, body, project_id=project_id)
