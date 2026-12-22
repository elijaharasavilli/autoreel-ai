"""Command line interface. Run:  python -m autoreel.cli --help"""

import os
import sys

# Hide a harmless Hugging Face warning about symlinks on Windows.
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

from autoreel.cli_parser import build_parser
from autoreel.database import init_db
from autoreel.logging_setup import setup_logging
from autoreel.media.tools import MediaError

__all__ = ["build_parser", "main"]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging()
    init_db()
    try:
        return args.func(args)
    except MediaError as exc:
        print(f"[ERROR] {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
