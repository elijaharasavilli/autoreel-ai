"""The background worker: checks the queue every minute and posts what is due.

Run with: python -m autoreel.cli worker
Keep it running (the dashboard can start it for you). If the laptop sleeps,
posts that were due are published when the worker runs again.
"""

import logging
import time

from autoreel.analytics.collector import collect_metrics
from autoreel.publish.account import get_client, list_accounts
from autoreel.publish.instagram import InstagramError
from autoreel.publish.publisher import run_due

log = logging.getLogger(__name__)


def worker_loop(interval: float = 60, once: bool = False, printer=print) -> None:
    printer("Publishing worker started. Press Ctrl+C to stop.")
    while True:
        try:
            accounts = list_accounts()
            if not accounts:
                raise InstagramError("Instagram is not connected. Run: ig-connect")
            for account in accounts:  # each account posts with its own token
                try:
                    client, account = get_client(account=account)
                    results = run_due(client, account.user_id, account_key=account.key)
                    stats = collect_metrics(client, account_key=account.key)
                except InstagramError as exc:
                    printer(f"[WAIT] {account.name}: {exc}")
                    continue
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
