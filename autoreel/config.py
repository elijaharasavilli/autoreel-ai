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
    clip_min_seconds: float = 90.0  # 1.5 minutes
    clip_preferred_seconds: float = 120.0  # 2 minutes
    clip_max_seconds: float = 180.0  # 3 minutes
    clip_hard_max_seconds: float = 180.0  # platform limit, never exceeded by planning
    split_style: str = "suspense"  # "suspense" (cliffhanger endings) or "topic" (calm breaks)

    # Best clips: the strongest short moments of a video, not a story in parts
    best_clip_min_seconds: float = 20.0
    best_clip_preferred_seconds: float = 35.0
    best_clip_max_seconds: float = 60.0

    # Rendering (vertical video output)
    render_width: int = 1080
    render_height: int = 1920
    render_fps: int = 30
    render_crf: int = 21  # lower = better quality, bigger file (18-24 is sensible)
    render_preset: str = "veryfast"  # slower presets = smaller files, more CPU time
    render_layout: str = "blur"  # blur, crop or fit
    subtitle_theme: str = "bold"  # bold, boxed, minimal or none
    subtitle_font: str = "Arial"
    render_cta_text: str = "Follow for more"  # shown at the end of every clip; "" = off
    render_part_labels: str = "auto"  # auto, always or never

    # Instagram captions
    caption_call_to_action: str = "Follow for more!"
    caption_max_hashtags: int = 8  # Instagram allows 30; fewer, relevant tags look less spammy

    # Instagram publishing (Instagram API with Instagram Login)
    instagram_access_token: str = ""  # keep secret: only in .env, never on GitHub
    instagram_api_version: str = "v25.0"
    # New Meta apps use "Unified login" (graph.facebook.com, system-user token).
    # Older apps with Instagram login use graph.instagram.com.
    instagram_api_host: str = "graph.facebook.com"
    instagram_account_id: str = ""  # Instagram account ID (from Meta Business settings)
    publish_times: str = "10:00,13:00,18:00,21:00"  # daily posting times (this computer's clock)
    publish_max_per_day: int = 4
    publish_hard_max_per_day: int = 4  # no channel can ever post more than this in a day
    publish_per_series_per_day: int = 2  # each series gets this many posts a day
    publish_next_part_comment: bool = True  # comment "Part N is out" on the previous part
    cleanup_after_days: float = 3.0  # delete posted clip files after this many days (-1 = never)
    cleanup_source_after_days: float = 3.0  # delete the full video this long after its last part
    learn_from_analytics: bool = True  # use your best posts to write better captions
    render_ahead_hours: float = 48.0  # render scheduled parts this long before posting
    publish_share_to_feed: bool = True
    publish_also_story: bool = True  # also post every Reel's video as a Story
    cloudflared_path: str = "cloudflared"

    # YouTube (optional): long parts posted to YouTube channels (see docs/YOUTUBE.md)
    youtube_client_id: str = ""  # Google Cloud OAuth client, type "Desktop app"
    youtube_client_secret: str = ""  # keep secret: only in .env, never on GitHub
    youtube_privacy: str = "private"  # private, unlisted or public (public needs Google's audit)
    youtube_category_id: str = "24"  # 24 = Entertainment, 1 = Film & Animation, 22 = People
    youtube_publish_times: str = "18:30"  # default posting times for new YouTube channels
    youtube_max_per_day: int = 1
    youtube_clip_min_seconds: float = 1080.0  # 18 minutes
    youtube_clip_preferred_seconds: float = 1200.0  # 20 minutes
    youtube_clip_max_seconds: float = 1320.0  # 22 minutes
    youtube_max_long_side: int = 1920  # bigger videos are scaled down to this (keeps shape)

    # Analytics
    analytics_interval_hours: float = 6.0  # how often the worker collects Instagram numbers

    # Autopilot (runs by itself in the background)
    autopilot_mode: str = "review"  # "review": stop for your approval | "full": approve + post
    autopilot_clip_mode: str = "sequential"  # mode for videos dropped in the inbox
    autopilot_max_clips_per_video: int = 5  # full mode: best N clips are approved
    autopilot_min_score: float = 45.0  # full mode: clips below this score wait for you
    weekly_report_day: str = "sunday"
    weekly_report_time: str = "20:00"
    telegram_bot_token: str = ""  # from @BotFather; keep secret like the Instagram token
    # Videos sent to the bot: up to 20 MB works as is. Bigger videos (up to 2 GB) need these
    # two values from my.telegram.org (see docs/TELEGRAM_UPLOAD.md). Keep them secret.
    telegram_api_id: str = ""  # digits only, e.g. 1234567
    telegram_api_hash: str = ""

    # Cloud server (optional): posts even when this laptop is asleep or off
    relay_host: str = ""  # e.g. ubuntu@140.238.10.20 ; empty = no cloud server
    relay_ssh_key: str = ""  # path to the server's private key file
    relay_dir: str = "autoreel-relay"  # folder on the server (in its home folder)
    relay_handover_hours: float = 72.0  # send parts due within this many hours
    relay_check_minutes: float = 5.0  # how often to send new parts and read results

    @property
    def inbox_dir(self) -> Path:
        return self.data_dir / "inbox"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    @property
    def secrets_dir(self) -> Path:
        return self.data_dir / "secrets"

    whisper_model: str = "small"
    whisper_compute_type: str = "int8"
    whisper_device: str = "cpu"  # "cpu", "cuda" or "auto"
    whisper_beam_size: int = 5  # lower = faster, higher = more accurate
    whisper_cpu_threads: int = 0  # 0 = let the library decide
    # A punctuated example sentence nudges Whisper to write full stops and commas.
    whisper_initial_prompt: str = "Hello, and welcome. Here is the story, told clearly."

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
            self.data_dir / "inbox",
            self.data_dir / "reports",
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
