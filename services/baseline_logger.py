import sys
if sys.stdout and hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
if sys.stderr and hasattr(sys.stderr, 'reconfigure'):
    try:
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

import os
import sys
import time
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional


def disk_logs_enabled() -> bool:
    """Disk log persistence is permanently disabled."""
    return False


def disk_artifacts_enabled() -> bool:
    """Disk step-artifact JSON persistence is permanently disabled."""
    return False


def resolve_logs_dir(logs_dir: Optional[str] = None) -> str:
    """No-op directory resolver; never creates `logs/` on disk."""
    return ""


def _step_prints_enabled() -> bool:
    """Return True only when verbose terminal step prints are explicitly opted in."""
    return os.getenv("ENABLE_STEP_PRINTS", "false").lower() in ("true", "1", "yes")


def _write_stdout(text: str) -> None:
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except Exception:
        try:
            enc = getattr(sys.stdout, "encoding", None) or "utf-8"
            safe_text = text.encode(enc, errors="replace").decode(enc)
            sys.stdout.write(safe_text + "\n")
            sys.stdout.flush()
        except Exception:
            pass


class BaselineLogger:
    """
    Structured Step Progress Logger for Baseline Extraction (Steps 1-3).
    Runs silently in-memory by default (zero disk files, zero terminal log spam).
    Set ENABLE_STEP_PRINTS=true only when debugging step output in terminal.
    """

    def __init__(self, project_id: int, document_id: int, log_dir: Optional[str] = None):
        self.project_id = project_id
        self.document_id = document_id
        self.timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.log_dir = ""
        self.unified_log_path = ""
        self.run_log_path = ""
        self.run_timestamp_log_path = ""
        self.step1_log_path = ""
        self.step2_log_path = ""
        self.step3_log_path = ""
        self.current_step = None
        self._lock = threading.Lock()

    def _format_timestamp(self) -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def raw_log(self, text: str):
        if _step_prints_enabled():
            _write_stdout(text)

    def log(self, message: str, level: str = "INFO"):
        if level.upper() in ("ERROR", "CRITICAL"):
            ts = self._format_timestamp()
            sys.stderr.write(f"[{ts}] [{level.upper()}] {message}\n")
            sys.stderr.flush()
            return
        if not _step_prints_enabled():
            return
        ts = self._format_timestamp()
        self.raw_log(f"[{ts}] [{level}] {message}")

    def banner(self, title: str):
        sep = "=" * 80
        self.raw_log(f"\n{sep}")
        self.raw_log(f"  {title}")
        self.raw_log(f"{sep}")

    def step_start(self, step_num: Any, step_title: str):
        self.current_step = step_num
        sep = "-" * 80
        ts = self._format_timestamp()
        self.raw_log(f"\n{sep}")
        self.raw_log(f"[*] STEP {step_num}: {step_title.upper()} | Started: {ts}")
        self.raw_log(f"{sep}")

    def step_end(self, step_num: Any, step_title: str, duration_sec: float):
        ts = self._format_timestamp()
        self.raw_log(f"[✓] STEP {step_num} COMPLETED in {duration_sec:.2f}s | {ts}\n")

    def input(self, label: str, details: Any = None):
        ts = self._format_timestamp()
        if details is not None:
            self.raw_log(f"[{ts}] [INPUT]  --> {label}: {details}")
        else:
            self.raw_log(f"[{ts}] [INPUT]  --> {label}")

    def process(self, description: str):
        ts = self._format_timestamp()
        self.raw_log(f"[{ts}] [PROCESS] {description}")

    def output(self, label: str, details: Any = None):
        ts = self._format_timestamp()
        if details is not None:
            self.raw_log(f"[{ts}] [OUTPUT] <-- {label}: {details}")
        else:
            self.raw_log(f"[{ts}] [OUTPUT] <-- {label}")

    def item(self, idx: int, name: str, details: Optional[Dict[str, Any]] = None):
        detail_str = ""
        if details:
            parts = [f"{k}={v}" for k, v in details.items() if v is not None]
            if parts:
                detail_str = " | " + " | ".join(parts)
        self.raw_log(f"    [{idx:02d}] {name}{detail_str}")

    def error(self, context: str, error_msg: str, traceback_str: Optional[str] = None):
        ts = self._format_timestamp()
        err_line = f"[{ts}] [ERROR] Baseline Extraction failed at {context}: {error_msg}"
        sys.stderr.write(err_line + "\n")
        if traceback_str and _step_prints_enabled():
            sys.stderr.write(traceback_str + "\n")
        sys.stderr.flush()

    def get_log_paths(self) -> Dict[str, str]:
        return {
            "unified_log": self.unified_log_path,
            "run_log": self.run_log_path
        }


class BaseStepInspectorLogger:
    """
    Base progress logger for Step 4-10 stages.
    Silent by default (no disk files, no verbose terminal step prints).
    """
    def __init__(self, step_prefix: str, project_id: int, document_id: int, timestamp_str: str, log_dir: Optional[str] = None):
        self.step_prefix = step_prefix
        self.project_id = project_id
        self.document_id = document_id
        self.timestamp_str = timestamp_str
        self.log_dir = ""
        self.run_log_path = ""
        self.active_log_path = ""
        self._lock = threading.Lock()

    def _format_timestamp(self) -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def raw_log(self, text: str):
        if _step_prints_enabled():
            _write_stdout(text)

    def log(self, message: str, level: str = "INFO"):
        if level.upper() in ("ERROR", "CRITICAL"):
            ts = self._format_timestamp()
            sys.stderr.write(f"[{ts}] [{level.upper()}] {message}\n")
            sys.stderr.flush()
            return
        if not _step_prints_enabled():
            return
        prefix = f"[{self._format_timestamp()}] [{level.upper()}] "
        self.raw_log(f"{prefix}{message}")

    def banner(self, title: str):
        border = "=" * 80
        self.raw_log(f"\n{border}\n  {title}\n{border}")

    def section(self, title: str):
        border = "-" * 80
        self.raw_log(f"\n{border}\n[*] {title} | {self._format_timestamp()}\n{border}")

    def input(self, label: str, value: Any):
        self.raw_log(f"[{self._format_timestamp()}] [INPUT]  --> {label}: {value}")

    def process(self, description: str):
        self.raw_log(f"[{self._format_timestamp()}] [PROCESS] {description}")

    def output(self, label: str, value: Any):
        if isinstance(value, dict):
            self.raw_log(f"[{self._format_timestamp()}] [OUTPUT] <-- {label}:")
            for k, v in value.items():
                self.raw_log(f"    - {k}: {v}")
        elif isinstance(value, list):
            self.raw_log(f"[{self._format_timestamp()}] [OUTPUT] <-- {label} ({len(value)} items):")
            for item in value:
                self.raw_log(f"    - {item}")
        else:
            self.raw_log(f"[{self._format_timestamp()}] [OUTPUT] <-- {label}: {value}")

    def item(self, index: int, name: str, details: Dict[str, Any]):
        details_str = " | ".join(f"{k}={v}" for k, v in details.items())
        self.raw_log(f"    [{index:03d}] {name} | {details_str}")

    def quality_check(self, check_name: str, status: str, details: str):
        self.raw_log(f"    [{status}] {check_name}: {details}")

    def error(self, context: str, error_msg: str, traceback_str: Optional[str] = None):
        ts = self._format_timestamp()
        sys.stderr.write(f"[{ts}] [ERROR] Problem in {self.__class__.__name__} at {context}: {error_msg}\n")
        if traceback_str and _step_prints_enabled():
            sys.stderr.write(traceback_str + "\n")
        sys.stderr.flush()

