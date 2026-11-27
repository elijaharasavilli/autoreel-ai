"""Logging to the console and to a rotating file in data/logs."""

import logging
from logging.handlers import RotatingFileHandler

from autoreel.config import Settings, get_settings

_configured = False


def setup_logging(settings: Settings | None = None) -> None:
    global _configured
    if _configured:
        return

    settings = settings or get_settings()
    settings.ensure_dirs()

    formatter = logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")

    console = logging.StreamHandler()
    console.setFormatter(formatter)

    log_file = RotatingFileHandler(
        settings.logs_dir / "autoreel.log",
        maxBytes=5_000_000,
        backupCount=3,
        encoding="utf-8",
    )
    log_file.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(settings.log_level.upper())
    root.addHandler(console)
    root.addHandler(log_file)

    # Libraries that are too chatty at INFO level
    for noisy in ("httpx", "httpx2", "httpcore", "huggingface_hub", "faster_whisper", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    _configured = True
