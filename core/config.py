import os
from typing import Any
from urllib.parse import urlparse, unquote
from pydantic_settings import BaseSettings
from pydantic import model_validator

class Settings(BaseSettings):
    APP_NAME: str = "Autonomous Contract Scope Evaluator"
    APP_ENV: str = "development"
    
    API_HOST: str = "0.0.0.0"
    API_PORT: int = 8080
    API_PREFIX: str = "/api"
    
    FRONTEND_ORIGIN: str = "*"
    
    # ── Database Provider Configuration ─────────────────────────────────────────
    DB_PROVIDER: str = "DEFAULT"
    
    DB_HOST: str = "localhost"
    DB_PORT: int = 3306
    DB_USER: str = "root"
    DB_PASSWORD: str = ""
    DB_NAME: str = "acse_db"

    AWS_RDS_HOST: str = ""
    AWS_RDS_PORT: int = 3306
    AWS_RDS_DATABASE: str = "acse_db"
    AWS_RDS_USER: str = ""
    AWS_RDS_PASSWORD: str = ""

    AZURE_DB_HOST: str = ""
    AZURE_DB_PORT: int = 3306
    AZURE_DB_DATABASE: str = "acse_db"
    AZURE_DB_USER: str = ""
    AZURE_DB_PASSWORD: str = ""
    DATABASE_URL: str = ""
    DB_URL: str = ""
    AZURE_DATABASE_URL: str = ""

    @model_validator(mode="before")
    @classmethod
    def fallback_blank_env_values(cls, values: Any) -> Any:
        """Allow blank numeric/boolean .env entries (e.g. DB_PORT=) to fall back to defaults."""
        if not isinstance(values, dict):
            return values
        cleaned = dict(values)
        for field_name, field_info in cls.model_fields.items():
            raw_val = cleaned.get(field_name)
            if isinstance(raw_val, str) and raw_val.strip() == "" and field_info.annotation in (int, float, bool):
                cleaned.pop(field_name)
        return cleaned

    @model_validator(mode="after")
    def parse_database_url(self):
        url = self.DATABASE_URL or self.DB_URL or self.AZURE_DATABASE_URL
        if url:
            try:
                if "+pymysql" in url:
                    clean_url = url.replace("+pymysql", "")
                else:
                    clean_url = url
                parsed = urlparse(clean_url)
                if parsed.hostname:
                    self.DB_HOST = parsed.hostname
                    if not self.AZURE_DB_HOST:
                        self.AZURE_DB_HOST = parsed.hostname
                if parsed.port:
                    self.DB_PORT = parsed.port
                    if not self.AZURE_DB_PORT:
                        self.AZURE_DB_PORT = parsed.port
                if parsed.username:
                    self.DB_USER = unquote(parsed.username)
                    if not self.AZURE_DB_USER:
                        self.AZURE_DB_USER = unquote(parsed.username)
                if parsed.password:
                    self.DB_PASSWORD = unquote(parsed.password)
                    if not self.AZURE_DB_PASSWORD:
                        self.AZURE_DB_PASSWORD = unquote(parsed.password)
                if parsed.path and len(parsed.path) > 1:
                    db_name = parsed.path.lstrip("/").split("?")[0]
                    self.DB_NAME = db_name
                    if not self.AZURE_DB_DATABASE:
                        self.AZURE_DB_DATABASE = db_name
            except Exception:
                pass
        return self
    
    JWT_SECRET_KEY: str = "replace_with_secure_secret"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRY_MINUTES: int = 480
    
    # ── LLM Configuration ─────────────────────────────────────────────────────
    LLM_PROVIDER: str = "gemini"  # Options: "gemini", "openai", "claude", "azure_openai", "ollama", "custom"
    
    # 1. Google Gemini Settings
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.1-flash-lite"
    
    # 2. OpenAI Settings (ChatGPT)
    OPENAI_API_KEY: str = ""
    OPENAI_MODEL: str = "gpt-4o-mini"
    OPENAI_BASE_URL: str = ""  # Optional custom OpenAI-compatible endpoint
    
    # 3. Anthropic Claude Settings
    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_MODEL: str = "claude-3-5-sonnet-20241022"
    
    # 4. Azure OpenAI Settings
    AZURE_OPENAI_API_KEY: str = ""
    AZURE_OPENAI_ENDPOINT: str = ""
    AZURE_OPENAI_DEPLOYMENT: str = "gpt-4o"
    AZURE_OPENAI_API_VERSION: str = "2024-02-01"
    
    # 5. Local / Ollama LLM (used when LLM_PROVIDER is "ollama" or "custom")
    LLM_API_URL: str = "http://localhost:11434"
    LLM_MODEL: str = "qwen2.5:3b"
    LLM_TIMEOUT: int = 300
    
    # ── Chunking Models (Optional LLM Semantic Chunking) ──────────────────────
    ENABLE_LLM_CHUNKING: bool = False
    CHUNKING_API_URL: str = ""  # Defaults to LLM_API_URL if blank
    CHUNKING_MODEL: str = "qwen2.5:1.5b"

    # ── Embedding Models ──────────────────────────────────────────────────────
    EMBEDDING_PROVIDER: str = "huggingface"  # Options: "huggingface" | "ollama" | "gemini" | "openai"
    EMBEDDING_MODEL: str = "sentence-transformers/all-MiniLM-L6-v2"
    OLLAMA_EMBEDDING_MODEL: str = "nomic-embed-text"  # Options: nomic-embed-text, qwen3-embedding:0.6b
    GEMINI_EMBEDDING_API_KEY: str = ""  # Optional override; falls back to GEMINI_API_KEY
    GEMINI_EMBEDDING_MODEL: str = "gemini-embedding-001"
    OPENAI_EMBEDDING_API_KEY: str = ""  # Optional override; falls back to OPENAI_API_KEY
    OPENAI_EMBEDDING_MODEL: str = "text-embedding-3-small"
    
    CHROMA_PATH: str = "data/chroma_db"
    UPLOAD_PATH: str = "data/uploads"
    
    # ── Vector Database Configuration ──────────────────────────────────────────
    VECTOR_DB_PROVIDER: str = "DEFAULT"  # Options: DEFAULT (ChromaDB), CHROMA, LOCAL, AZURE
    VECTOR_STORE_MODE: str = "chroma"
    
    # ── Azure AI Search / Azure Vector DB Settings ──────────────────────────────
    AZURE_SEARCH_ENDPOINT: str = ""
    AZURE_SEARCH_API_KEY: str = ""
    AZURE_SEARCH_INDEX_NAME: str = "acse-documents-index"
    AZURE_SEARCH_API_VERSION: str = "2024-07-01"
    
    # ── Storage Configuration ──────────────────────────────────────────────────
    CLOUD_PROVIDER: str = "DEFAULT"
    STORAGE_MODE: str = "local"  # Deprecated in favor of CLOUD_PROVIDER, keeping for fallback
    
    # ── AWS S3 Integration ────────────────────────────────────────────────────
    AWS_ACCESS_KEY_ID: str = ""
    AWS_SECRET_ACCESS_KEY: str = ""
    AWS_DEFAULT_REGION: str = "us-east-1"
    AWS_S3_BUCKET_NAME: str = ""
    AWS_S3_BASE_FOLDER: str = ""
    AWS_S3_AGENT_FOLDER: str = ""
    
    # ── Azure Blob Integration ────────────────────────────────────────────────
    AZURE_STORAGE_ACCOUNT: str = ""
    AZURE_STORAGE_CONNECTION_STRING: str = ""
    AZURE_CONTAINER_NAME: str = ""
    
    CHUNK_SIZE: int = 1000
    CHUNK_OVERLAP: int = 200
    
    DENSE_TOP_K: int = 10
    SPARSE_TOP_K: int = 10
    FUSION_TOP_K: int = 10
    RRF_K: int = 60
    RERANK_TOP_K: int = 8
    
    ENABLE_RERANKER: bool = True
    RERANKER_MODEL: str = "cross-encoder/ms-marco-MiniLM-L-6-v2"
    
    MAX_EPISODIC_EVENTS: int = 20
    CONTEXT_COMPACTION_ENABLED: bool = True
    CONTEXT_MAX_CHARACTERS: int = 20000
    
    SMTP_SERVER: str = ""
    SMTP_PORT: int = 587
    SMTP_EMAIL: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_USE_TLS: bool = True

    # ── Google Drive Integration ──────────────────────────────────────────────
    # Scheduler interval: runs every N hours (default 24 = once daily)
    # Set DRIVE_SYNC_INTERVAL_HOURS=0 and DRIVE_SYNC_INTERVAL_MINUTES=30 for every 30 min.
    DRIVE_SYNC_INTERVAL_HOURS: int = 24
    DRIVE_SYNC_INTERVAL_MINUTES: int = 0
    # Fernet key used to encrypt/decrypt stored credentials JSON.
    # Generate once with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    DRIVE_CREDENTIAL_ENCRYPTION_KEY: str = ""

    # ── Microsoft OneDrive Integration ────────────────────────────────────────
    ONEDRIVE_SYNC_INTERVAL_HOURS: int = 24
    ONEDRIVE_SYNC_INTERVAL_MINUTES: int = 0

    # ── Observability & Evaluation Settings ──────────────────────────────────
    OTEL_ENABLED: bool = True
    OTEL_SERVICE_NAME: str = "acse-evaluator"
    OTEL_EXPORTER_OTLP_ENDPOINT: str = ""  # Optional OTLP endpoint (Jaeger/Langfuse/SigNoz)
    EVAL_JUDGE_MODEL: str = "gemini-3.1-flash-lite"
    EVAL_AUTO_JUDGE_ONLINE: bool = False

    # ── LangSmith Tracing & Observability ─────────────────────────────────────
    LANGCHAIN_TRACING_V2: bool = False
    LANGCHAIN_ENDPOINT: str = "https://api.smith.langchain.com"
    LANGCHAIN_API_KEY: str = ""
    LANGCHAIN_PROJECT: str = "Agent-12"

    class Config:
        env_file = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
        extra = "ignore"

settings = Settings()

if settings.JWT_SECRET_KEY == "replace_with_secure_secret":
    raise ValueError("CRITICAL SECURITY ERROR: JWT_SECRET_KEY is using the default value. Please set a secure secret in your environment.")
