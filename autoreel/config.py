"""Application settings, loaded from environment variables and the .env file."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """All configurable values live here. Override any of them in .env."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_prefix="AUTOREEL_",
        extra="ignore",
    )

    data_dir: Path = PROJECT_ROOT / "data"
    database_url: str | None = None

    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "qwen3.5:2b"
    embedding_model: str = "nomic-embed-text"  # optional, improves topic detection
    llm_timeout_seconds: float = 240.0

    # Clip duration rules in seconds (Mode A/B/C all respect these)
    clip_min_seconds: float = 30.0
    clip_preferred_seconds: float = 60.0
    clip_max_seconds: float = 90.0
    clip_hard_max_seconds: float = 180.0  # platform limit, never exceeded by planning

    whisper_model: str = "small"
    whisper_compute_type: str = "int8"
    whisper_device: str = "cpu"  # "cpu", "cuda" or "auto"
    whisper_beam_size: int = 5  # lower = faster, higher = more accurate
    whisper_cpu_threads: int = 0  # 0 = let the library decide

    log_level: str = "INFO"

    # Folders derived from data_dir
    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"

    @property
    def outputs_dir(self) -> Path:
        return self.data_dir / "outputs"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def db_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{(self.data_dir / 'autoreel.db').as_posix()}"

    def ensure_dirs(self) -> None:
        """Create every data folder if it does not exist yet."""
        for folder in (
            self.data_dir,
            self.uploads_dir,
            self.work_dir,
            self.outputs_dir,
            self.logs_dir,
        ):
            folder.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    """Return one shared Settings object for the whole app."""
    return Settings()
