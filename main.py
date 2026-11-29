import sys
import os
import builtins
import threading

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

# Silence non-essential internal debug prints across all backend modules
_original_builtin_print = builtins.print

def _clean_terminal_print(*args, **kwargs):
    if not args:
        return
    text = " ".join(str(a) for a in args)
    allowed_signatures = (
        "Database connected successfully",
        "Autonomous Contract Scope Evaluator started",
        "Backend API URL:",
        "Swagger Docs:",
        "Database connection error",
        "ERROR:",
        "CRITICAL:",
        "Traceback",
        "[LLM",
        "[BASELINE",
        ">> [BASELINE",
        "[*] STEP",
        "[✓] STEP",
        "[*] Step",
        "[✓] Step",
        "[*]",
        "[✓]",
        ">> [",
        "[INPUT]",
        "[OUTPUT]",
        "[PROCESS]",
        "[PROGRESS",
        "[INFO]",
        "[WARN]",
        "[WARNING]",
        "[ERROR]",
        "ERROR",
        "Error",
        "error",
        "FAILED",
        "Failed",
        "failed",
        "CRITICAL",
        "Exception",
        "Step 1",
        "Step 2",
        "Step 3",
        "Step 4",
        "Step 5",
        "Step 6",
        "Step 7",
        "Step 8",
        "Step 9",
        "Step 10",
        "STEP 1",
        "STEP 2",
        "STEP 3",
        "STEP 4",
        "STEP 5",
        "STEP 6",
        "STEP 7",
        "STEP 8",
        "STEP 9",
        "STEP 10",
        "[Scope",
        "[ScopeClassifier",
        "[ScopeSection",
        "[Chunk",
        "[SectionDetector",
        "[DeepScan",
        "[Milestone",
        "[Recurring",
        "[Document",
        "[BulletExtractor]",
        "[MilestoneRow]",
        "[FinalBaseline",
        "[RiskLifecycle",
        "[GroupedArtifact",
        "[Traceability",
        "[Ambiguity",
        "[SafetyGate",
        "[Synthesis",
        "[VectorVersioning]",
        "[ChromaDB",
        "[RAG",
        "[MapReduce",
        "[Deduplication",
        "[DraftBaseline]",
        "Inspection Complete",
        "Inspection Run",
    )
    if any(sig in text for sig in allowed_signatures):
        _original_builtin_print(*args, **kwargs)

builtins.print = _clean_terminal_print

from contextlib import asynccontextmanager
# pyrefly: ignore [missing-import]
from fastapi import FastAPI
# pyrefly: ignore [missing-import]
from fastapi.middleware.cors import CORSMiddleware
from core.config import settings
from core.response import APIStandardResponseMiddleware
from api.routes import auth, users, projects, stakeholders, documents, baseline, monitoring, tracker, dashboard, rag, project_registers, drive, onedrive


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 1. Database connection check
    try:
        from core.database import get_db_connection
        conn = get_db_connection()
        if conn and conn.is_connected():
            cursor = conn.cursor()
            cursor.execute("SELECT DATABASE()")
            db_row = cursor.fetchone()
            db_name = db_row[0] if db_row else settings.DB_NAME
            cursor.close()
            conn.close()
            print(f"✓ Database connected successfully [{db_name}]")
        else:
            print("⚠ Database connection failed.")
    except Exception as e:
        print(f"✗ Database connection error: {e}")

    try:
        from services.langchain_service import LangChainService
        LangChainService.setup_langsmith_tracing()
    except Exception:
        pass

    # 2. Silent initialization tasks
    try:
        from services.followup_scheduler import start_scheduler
        start_scheduler()
    except Exception:
        pass
        
    try:
        from init_db import run_tracker_migrations, run_performance_indexes
        run_tracker_migrations()
        run_performance_indexes()
    except Exception:
        pass

    try:
        from services.drive_inbox_service import ensure_drive_tables
        ensure_drive_tables()
    except Exception:
        pass

    try:
        from services.onedrive_inbox_service import ensure_onedrive_tables
        ensure_onedrive_tables()
    except Exception:
        pass

    # 2.b Reset orphaned processing documents left interrupted by previous shutdowns
    try:
        from core.database import get_db_connection
        conn = get_db_connection()
        if conn and conn.is_connected():
            cursor = conn.cursor()
            cursor.execute('''
                UPDATE documents 
                SET processing_status = 'FAILED', 
                    processing_error = 'Processing was interrupted by a backend restart. Please click re-process.'
                WHERE processing_status IN ('PROCESSING', 'PARSING')
            ''')
            conn.commit()
            cursor.close()
            conn.close()
    except Exception:
        pass

    # 3. Application Start & URL info
    api_port = getattr(settings, 'API_PORT', 8080)
    api_host = getattr(settings, 'API_HOST', '127.0.0.1')
    display_host = '127.0.0.1' if api_host in ('0.0.0.0', '') else api_host
    print(f"🚀 {settings.APP_NAME} started successfully.")
    print(f"🔗 Backend API URL: http://{display_host}:{api_port}{settings.API_PREFIX}")
    print(f"📖 Swagger Docs:    http://{display_host}:{api_port}{settings.API_PREFIX}/docs")

    yield

    # Clean shutdown on application exit
    try:
        from services.followup_scheduler import stop_scheduler
        stop_scheduler()
    except Exception:
        pass


app = FastAPI(
    title=settings.APP_NAME,
    openapi_url=f"{settings.API_PREFIX}/openapi.json",
    docs_url=f"{settings.API_PREFIX}/docs",
    redoc_url=f"{settings.API_PREFIX}/redoc",
    lifespan=lifespan,
)

# Register API Response Standardizer Middleware
app.add_middleware(APIStandardResponseMiddleware)

# CORS configuration
raw_origins = [o.strip() for o in settings.FRONTEND_ORIGIN.split(",") if o.strip()] if settings.FRONTEND_ORIGIN else ["*"]
allow_origins = ["*"] if "*" in raw_origins else list(set(raw_origins + [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
    "http://localhost:5175",
    "http://127.0.0.1:5175",
    "http://localhost:8080",
    "http://127.0.0.1:8080"
]))

app.add_middleware(
    CORSMiddleware,
    allow_origins=allow_origins,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:[0-9]+)?$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routers
app.include_router(auth.router, prefix=f"{settings.API_PREFIX}/auth", tags=["auth"])
app.include_router(users.router, prefix=f"{settings.API_PREFIX}/users", tags=["users"])
app.include_router(projects.router, prefix=f"{settings.API_PREFIX}/projects", tags=["projects"])
app.include_router(stakeholders.router, prefix=f"{settings.API_PREFIX}/projects/{{project_id}}/stakeholders", tags=["stakeholders"])
app.include_router(documents.router, prefix=f"{settings.API_PREFIX}/projects/{{project_id}}/documents", tags=["documents"])
app.include_router(baseline.router, prefix=f"{settings.API_PREFIX}/projects/{{project_id}}/baseline", tags=["baseline"])
app.include_router(monitoring.router, prefix=f"{settings.API_PREFIX}/projects/{{project_id}}/monitoring", tags=["monitoring"])
app.include_router(tracker.router, prefix=f"{settings.API_PREFIX}/projects/{{project_id}}/tracker", tags=["tracker"])
app.include_router(rag.router, prefix=f"{settings.API_PREFIX}/projects/{{project_id}}/rag", tags=["rag"])
app.include_router(dashboard.router, prefix=f"{settings.API_PREFIX}/dashboard", tags=["dashboard"])
app.include_router(project_registers.router, prefix=f"{settings.API_PREFIX}")
app.include_router(drive.router, prefix=f"{settings.API_PREFIX}/drive", tags=["drive"])
app.include_router(onedrive.router, prefix=f"{settings.API_PREFIX}/onedrive", tags=["onedrive"])

@app.get("/")
def root():
    return {"message": "Welcome to Autonomous Contract Scope Evaluator (ACSE) API"}


if __name__ == "__main__":
    import uvicorn
    import sys
    import os

    # On Windows, Uvicorn's reload supervisor can hang waiting for watchfiles Rust thread.
    # Register a native Windows Console Ctrl Handler to force-exit immediately on Ctrl+C / Ctrl+Break.
    if sys.platform == "win32":
        try:
            import ctypes
            @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_ulong)
            def _win32_ctrl_handler(ctrl_type):
                if ctrl_type in (0, 1):  # CTRL_C_EVENT (0) or CTRL_BREAK_EVENT (1)
                    os._exit(0)
                return False
            _global_ctrl_handler = _win32_ctrl_handler  # prevent garbage collection
            ctypes.windll.kernel32.SetConsoleCtrlHandler(_global_ctrl_handler, True)
        except Exception:
            pass

    try:
        backend_dir = os.path.dirname(os.path.abspath(__file__))
        watch_dirs = [
            os.path.join(backend_dir, d)
            for d in ["api", "services", "repositories", "core", "agents", "models"]
            if os.path.isdir(os.path.join(backend_dir, d))
        ]
        uvicorn.run(
            "main:app",
            host=settings.API_HOST or "0.0.0.0",
            port=int(settings.API_PORT or 8080),
            reload=True,
            reload_dirs=watch_dirs,
            reload_excludes=["data/*", "*.log", "data/**/*", ".git/*", "logs/*", "logs/**/*", "tests/*", "tests/**/*", "chroma_db/*", "chroma_db/**/*", "*.md", "*.json", "*.tmp"]
        )
    except KeyboardInterrupt:
        sys.exit(0)

