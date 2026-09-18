import os
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_INSECURE_JWT_SECRET_DEFAULTS = frozenset({"", "your_secret_key"})

_PROJECT_ROOT = Path(__file__).parents[2]
_MODELS_DIR = _PROJECT_ROOT / "models"
# Llama 3.1 8B replaced Phi-4-mini after the latter fabricated evidence not in the
# source text (confirmed via greedy decoding). Shared across node2/node3/enrichment/
# classification -- one cached model, not several competing for VRAM -- so
# LlmJudgeNode's unload_slm() actually frees room before Gemma loads.
_DEFAULT_MODEL = str(_MODELS_DIR / "Meta-Llama-3.1-8B-Instruct-Q4_K_M.gguf")
_JUDGE_MODEL = str(_MODELS_DIR / "gemma-4-E4B-it-Q4_K_M.gguf")


class _Settings(BaseSettings):
    API_PORT: int = 8000
    HOST: list[str] = ["127.0.0.1", "localhost"]  # nosec

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    DATABASE_URL: str = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./data/classiflow.db")
    # Ceiling on how long a blocked SQLite writer waits, not expected latency.
    SQLITE_BUSY_TIMEOUT_SECONDS: int = int(os.getenv("SQLITE_BUSY_TIMEOUT_SECONDS", "30"))
    JWT_SECRET_KEY: str = os.getenv("JWT_SECRET_KEY", "your_secret_key")
    JWT_EXPIRE_MINUTES: int = int(os.getenv("JWT_EXPIRE_MINUTES", "30"))

    @field_validator("JWT_SECRET_KEY")
    @classmethod
    def _reject_insecure_jwt_secret(cls, value: str) -> str:
        if value in _INSECURE_JWT_SECRET_DEFAULTS:
            msg = (
                "JWT_SECRET_KEY must be set to a real secret (see .env.example) -- "
                "refusing to sign/verify tokens with the public placeholder default."
            )
            raise ValueError(msg)
        return value

    NODE2_MODEL_PATH: str = _DEFAULT_MODEL
    NODE3_MODEL_PATH: str = _DEFAULT_MODEL
    EMBEDDING_MODEL_PATH: str = str(_MODELS_DIR / "embeddings")
    OCR_LANG: str = os.getenv("OCR_LANG", "es")
    OCR_RENDER_DPI: int = int(os.getenv("OCR_RENDER_DPI", "200"))
    # Caps per-page rasterization cost -- byte size alone doesn't bound page count.
    OCR_MAX_PAGES: int = int(os.getenv("OCR_MAX_PAGES", "500"))
    # Caps files per /pipeline/ingest-bulk request.
    INGEST_MAX_BULK_FILES: int = int(os.getenv("INGEST_MAX_BULK_FILES", "50"))
    EXTRACTION_CONFIG_PATH: str = str(_PROJECT_ROOT / "config" / "extraction.yaml")
    ENRICHMENT_MODEL_PATH: str = _DEFAULT_MODEL
    ENRICHMENT_CONFIG_PATH: str = str(_PROJECT_ROOT / "config" / "enrichment.yaml")
    DOCUMENT_STORAGE_ROOT: str = str(_PROJECT_ROOT / "storage" / "documents")
    CLASSIFICATION_MODEL_PATH: str = _DEFAULT_MODEL
    CLASSIFICATION_CONFIG_PATH: str = str(_PROJECT_ROOT / "config" / "classification.yaml")
    JUDGE_MODEL_PATH: str = _JUDGE_MODEL
    # 1, not 2: parallel jobs would keep two ~4.9GB GGUFs resident, exceeding an 8GB card.
    MAX_CONCURRENT_JOBS: int = int(os.getenv("MAX_CONCURRENT_JOBS", "1"))
    SLM_TEMPERATURE: float = float(os.getenv("SLM_TEMPERATURE", "0.1"))
    SLM_TOP_P: float = float(os.getenv("SLM_TOP_P", "0.95"))
    SLM_SEED: int = int(os.getenv("SLM_SEED", "42"))
    # LangChain's LlamaCpp wrapper defaults to 256, too small for a structured JSON
    # response with a "reasoning" field -- silently truncates and fails JSON parsing.
    SLM_MAX_TOKENS: int = int(os.getenv("SLM_MAX_TOKENS", "512"))
    # 2048 was an arbitrary small cap, not a model limit; too small starves the prompt
    # window and the model can start hallucinating. 4096 gives headroom within 8GB VRAM.
    SLM_N_CTX: int = int(os.getenv("SLM_N_CTX", "4096"))

    # Knowledge base / chat (stage 5)
    CHROMA_PATH: str = os.getenv("CHROMA_PATH", str(_PROJECT_ROOT / "data" / "chroma"))
    CHROMA_COLLECTION: str = os.getenv("CHROMA_COLLECTION", "classiflow_docs")
    # Multilingual on purpose: the corpus is Spanish.
    EMBEDDING_MODEL: str = os.getenv("EMBEDDING_MODEL", "paraphrase-multilingual-MiniLM-L12-v2")
    CHUNK_SIZE: int = int(os.getenv("CHUNK_SIZE", "1000"))
    CHUNK_OVERLAP: int = int(os.getenv("CHUNK_OVERLAP", "250"))
    RETRIEVAL_TOP_K: int = int(os.getenv("RETRIEVAL_TOP_K", "10"))

    CHAT_MAX_TOKENS: int = int(os.getenv("CHAT_MAX_TOKENS", "2048"))
    CHAT_MODEL_PATH: str = _DEFAULT_MODEL
    # Retrieval passages + question don't fit the validation nodes' 2048.
    CHAT_MODEL_N_CTX: int = int(os.getenv("CHAT_MODEL_N_CTX", "3072"))

    # Conversation turns kept verbatim; must fit CHAT_MODEL_N_CTX alongside passages.
    RAW_WINDOW_SIZE: int = int(os.getenv("RAW_WINDOW_SIZE", "6"))
    # Folding one turn at a time costs ~10x the GPU for a marginally fresher summary.
    SUMMARY_BATCH_SIZE: int = int(os.getenv("SUMMARY_BATCH_SIZE", "10"))

    GOOGLE_CLIENT_ID: str = os.getenv("GOOGLE_CLIENT_ID", "")
    GOOGLE_CLIENT_SECRET: str = os.getenv("GOOGLE_CLIENT_SECRET", "")
    # Frontend's OAuth popup route, not this backend's /auth/callback -- Google needs
    # somewhere that can relay the token back via postMessage.
    GOOGLE_REDIRECT_URI: str = os.getenv("GOOGLE_REDIRECT_URI", "http://localhost:5173/oauth-popup")

    # No os.getenv() wrapper: pydantic-settings already reads env then .env.
    # Empty by default -- a clone with no .env never calls weave.init().
    WANDB_API_KEY: str = ""
    WANDB_PROJECT: str = "classiflow"
    # Consumed by weave itself via os.environ, not read by this app directly.
    WEAVE_TRACE_LANGCHAIN: str = "true"

    @property
    def database_url(self) -> str:
        return self.DATABASE_URL

    @property
    def jwt_secret_key(self) -> str:
        return self.JWT_SECRET_KEY

    @property
    def jwt_expire_minutes(self) -> int:
        return self.JWT_EXPIRE_MINUTES

    @property
    def node2_model_path(self) -> str:
        return self.NODE2_MODEL_PATH

    @property
    def node3_model_path(self) -> str:
        return self.NODE3_MODEL_PATH

    @property
    def embedding_model_path(self) -> str:
        return self.EMBEDDING_MODEL_PATH

    @property
    def ocr_lang(self) -> str:
        return self.OCR_LANG

    @property
    def ocr_render_dpi(self) -> int:
        return self.OCR_RENDER_DPI

    @property
    def ocr_max_pages(self) -> int:
        return self.OCR_MAX_PAGES

    @property
    def ingest_max_bulk_files(self) -> int:
        return self.INGEST_MAX_BULK_FILES

    @property
    def extraction_config_path(self) -> str:
        return self.EXTRACTION_CONFIG_PATH

    @property
    def enrichment_model_path(self) -> str:
        return self.ENRICHMENT_MODEL_PATH

    @property
    def enrichment_config_path(self) -> str:
        return self.ENRICHMENT_CONFIG_PATH

    @property
    def document_storage_root(self) -> str:
        return self.DOCUMENT_STORAGE_ROOT

    @property
    def classification_model_path(self) -> str:
        return self.CLASSIFICATION_MODEL_PATH

    @property
    def classification_config_path(self) -> str:
        return self.CLASSIFICATION_CONFIG_PATH

    @property
    def judge_model_path(self) -> str:
        return self.JUDGE_MODEL_PATH

    @property
    def max_concurrent_jobs(self) -> int:
        return self.MAX_CONCURRENT_JOBS

    @property
    def slm_temperature(self) -> float:
        return self.SLM_TEMPERATURE

    @property
    def slm_top_p(self) -> float:
        return self.SLM_TOP_P

    @property
    def slm_seed(self) -> int:
        return self.SLM_SEED

    @property
    def slm_max_tokens(self) -> int:
        return self.SLM_MAX_TOKENS

    @property
    def slm_n_ctx(self) -> int:
        return self.SLM_N_CTX

    @property
    def chroma_path(self) -> str:
        return self.CHROMA_PATH

    @property
    def chroma_collection(self) -> str:
        return self.CHROMA_COLLECTION

    @property
    def embedding_model(self) -> str:
        return self.EMBEDDING_MODEL

    @property
    def chunk_size(self) -> int:
        return self.CHUNK_SIZE

    @property
    def chunk_overlap(self) -> int:
        return self.CHUNK_OVERLAP

    @property
    def retrieval_top_k(self) -> int:
        return self.RETRIEVAL_TOP_K

    @property
    def chat_max_tokens(self) -> int:
        return self.CHAT_MAX_TOKENS

    @property
    def chat_model_path(self) -> str:
        return self.CHAT_MODEL_PATH

    @property
    def chat_model_n_ctx(self) -> int:
        return self.CHAT_MODEL_N_CTX

    @property
    def wandb_api_key(self) -> str:
        return self.WANDB_API_KEY

    @property
    def wandb_project(self) -> str:
        return self.WANDB_PROJECT

    @property
    def tracing_enabled(self) -> bool:
        # A configured key is the switch -- no key, no tracing.
        return bool(self.WANDB_API_KEY)


Settings = _Settings()

# Exposed for callers that resolve a project-root-relative path themselves
# (e.g. SecondOpinionNode resolving config.bert_model_path).
PROJECT_ROOT = _PROJECT_ROOT
