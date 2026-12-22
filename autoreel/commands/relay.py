"""Commands for the cloud server (relay) and the public link (tunnel)."""

import argparse
from pathlib import Path

from autoreel.config import get_settings
from autoreel.publish.tunnel import TunnelError, public_url_for


def cmd_relay_setup(args: argparse.Namespace) -> int:
    from autoreel.relay.handover import push_config
    from autoreel.relay.transport import RelayError, transport_from_settings

    settings = get_settings()
    try:
        transport = transport_from_settings(settings)
        print(f"Connecting to {settings.relay_host} ...")
        out = transport.run(
            "python3 --version; command -v cloudflared >/dev/null && echo cloudflared-ok "
            "|| echo cloudflared-missing; systemctl is-active autoreel-relay 2>/dev/null || true"
        )
        print(out.strip())
        push_config(settings, transport)
    except RelayError as exc:
        print(f"[ERROR] {exc}")
        return 1
    print("Sent accounts and Telegram settings to the server (only you can read them there).")
    if "cloudflared-missing" in out:
        print("[WARN] cloudflared is not installed on the server: run the install script there.")
    print("Run this again whenever you add an account or change a token.")
    return 0


def cmd_relay_sync(args: argparse.Namespace) -> int:
    from autoreel.relay.handover import handover, sync_results
    from autoreel.relay.transport import RelayError

    try:
        synced = sync_results()
        for title in synced.published:
            print(f"[POSTED BY SERVER] {title}")
        for title in synced.failed:
            print(f"[FAILED ON SERVER] {title}")
        print("Sending parts due soon (rendering them first if needed)...")
        result = handover()
    except RelayError as exc:
        print(f"[ERROR] {exc}")
        return 1
    for title in result.sent:
        print(f"[SENT] {title}")
    for title in result.updated:
        print(f"[UPDATED] {title}")
    for title in result.cancelled:
        print(f"[CANCELLED] {title}")
    for title in result.waiting[:5]:
        print(f"[LATER] {title}")
    for error in result.errors:
        print(f"[ERROR] {error}")
    return 1 if result.errors else 0


def cmd_relay_status(args: argparse.Namespace) -> int:
    import json as _json

    from autoreel.relay.handover import relay_status_line
    from autoreel.relay.transport import RelayError, transport_from_settings

    settings = get_settings()
    if not settings.relay_host:
        print("No cloud server set up (AUTOREEL_RELAY_HOST is empty).")
        return 1
    print(relay_status_line(settings))
    try:
        text = transport_from_settings(settings).get_text("results.json")
    except RelayError as exc:
        print(f"[ERROR] {exc}")
        return 1
    if not text:
        print("The server has not posted anything yet.")
        return 0
    data = _json.loads(text)
    counts: dict[str, int] = {}
    for job in data.get("jobs", {}).values():
        counts[job.get("status", "?")] = counts.get(job.get("status", "?"), 0) + 1
    print(f"Server last active: {data.get('updated_at', '?')}")
    print("Posts on the server: " + ", ".join(f"{n} {k}" for k, n in sorted(counts.items())))
    return 0


def cmd_tunnel_test(args: argparse.Namespace) -> int:
    import urllib.request

    path = Path(args.file)
    if not path.exists():
        print(f"[ERROR] File not found: {path}")
        return 1
    print("Starting a temporary public link (10-30 seconds)...")
    try:
        with public_url_for(path, get_settings().cloudflared_path) as url:
            with urllib.request.urlopen(url, timeout=60) as response:
                size = len(response.read())
            print(f"Public link worked: downloaded {size} of {path.stat().st_size} bytes.")
    except (TunnelError, OSError) as exc:
        print(f"[ERROR] {exc}")
        return 1
    print("The link is closed again. Publishing will work the same way.")
    return 0
