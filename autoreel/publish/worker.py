"""The background worker: checks the queue every minute and posts what is due.

Run with: python -m autoreel.cli worker
Keep it running (the dashboard can start it for you). If the laptop sleeps,
posts that were due are published when the worker runs again.
"""

import logging
import time

from autoreel.analytics.collector import collect_metrics
from autoreel.publish.account import get_client
from autoreel.publish.instagram import InstagramError
from autoreel.publish.publisher import run_due

log = logging.getLogger(__name__)


def worker_loop(interval: float = 60, once: bool = False, printer=print) -> None:
    printer("Publishing worker started. Press Ctrl+C to stop.")
    while True:
        try:
            client, account = get_client()
            results = run_due(client, account.user_id)
            stats = collect_metrics(client)  # skips Reels checked recently
            if stats.collected:
                printer(f"[STATS] Updated numbers for {stats.collected} Reel(s)")
            for r in results:
                link = f" -> {r.permalink}" if r.permalink else ""
                note = "" if r.status == "published" else f" {r.message}"
                printer(f"[{r.status.upper()}] {r.title}{link}{note}")
        except InstagramError as exc:
            printer(f"[WAIT] {exc}")
        except Exception as exc:  # never let one bad moment stop the worker
            log.exception("Worker error")
            printer(f"[ERROR] {exc} (will try again)")
        if once:
            return
        time.sleep(interval)
