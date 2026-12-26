"""Share ONE video file on a temporary public link, only while Instagram downloads it.

A tiny web server on this laptop serves the file at a secret random address,
and a free Cloudflare quick tunnel (cloudflared) gives it a public https link.
Both stop as soon as Instagram has finished processing the video.
"""

import http.client
import json
import mimetypes
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_TRYCLOUDFLARE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
_REGISTERED = re.compile(r"Registered tunnel connection", re.IGNORECASE)
CHUNK = 1024 * 1024
# Usually the link works after a few seconds. Since the middle of December 2026 Cloudflare
# sometimes needs many minutes to publish a new name (cloudflared issue #1835). A slow link
# is late, not broken, so keep the same one and wait. A new link would start from zero.
LINK_WAIT_SECONDS = 15 * 60
# Public DNS asked over https, by IP address, so this computer's own DNS cache is not used.
# (If the computer asks for a new tunnel name too early, its DNS remembers "no such name"
# for many minutes, and every check fails with "Name or service not known".)
FRESH_DNS = (
    "https://1.1.1.1/dns-query?name={host}&type=A",
    "https://8.8.8.8/resolve?name={host}&type=A",
)


class TunnelError(Exception):
    pass


def byte_range(header: str, size: int) -> tuple[int, int] | None:
    """The (first, last) byte a Range header asks for, or None for the whole file."""
    match = re.match(r"bytes=(\d*)-(\d*)", header or "")
    if not match or not (match.group(1) or match.group(2)):
        return None
    if match.group(1):
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else size - 1
    else:
        start, end = max(size - int(match.group(2)), 0), size - 1
    return start, min(end, size - 1)


class _FileHandler(BaseHTTPRequestHandler):
    """Serves the files of one FileServer (whole, or the byte range asked for)."""

    files: dict = {}

    def log_message(self, *_args) -> None:  # keep the console quiet
        pass

    def _headers(self, file_path: Path) -> tuple[int, int]:
        size = file_path.stat().st_size
        content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        wanted = byte_range(self.headers.get("Range", ""), size)
        if wanted:
            start, end = wanted
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            start, end = 0, size - 1
            self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        return start, end

    def _body(self, file_path: Path, start: int, end: int) -> None:
        with open(file_path, "rb") as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = f.read(min(CHUNK, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (ConnectionError, OSError):
                    return
                remaining -= len(chunk)

    def _send(self, with_body: bool) -> None:
        file_path = self.files.get(self.path.split("?", 1)[0])
        if file_path is None or not file_path.exists():
            self.send_error(404)
            return
        start, end = self._headers(file_path)
        if with_body:
            self._body(file_path, start, end)

    def do_GET(self) -> None:  # noqa: N802
        self._send(True)

    def do_HEAD(self) -> None:  # noqa: N802
        self._send(False)


class FileServer:
    """Serves only the given files, each at a secret random address. Supports Range requests."""

    def __init__(self, file_paths: list[Path]) -> None:
        self.secret = secrets.token_urlsafe(24)
        self.files = {f"/{self.secret}/{Path(f).name}": Path(f) for f in file_paths}
        self._server: ThreadingHTTPServer | None = None

    def url_path_for(self, file_path: Path) -> str:
        return f"/{self.secret}/{Path(file_path).name}"

    def start(self) -> int:
        handler = type("Handler", (_FileHandler,), {"files": self.files})
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self._server.server_address[1]

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


class SingleFileServer(FileServer):
    """FileServer for one file (kept for simple use)."""

    def __init__(self, file_path: Path) -> None:
        super().__init__([Path(file_path)])
        self.file_path = Path(file_path)
        self.url_path = self.url_path_for(file_path)


class CloudflareTunnel:
    def __init__(self, cloudflared: str = "cloudflared") -> None:
        self.cloudflared = cloudflared
        self.process: subprocess.Popen | None = None

    def start(self, local_url: str, timeout: float = 60) -> str:
        exe = shutil.which(self.cloudflared)
        if exe is None:
            raise TunnelError(
                "cloudflared is not installed. Run: winget install --id Cloudflare.cloudflared"
            )
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.process = subprocess.Popen(
            [exe, "tunnel", "--no-autoupdate", "--url", local_url],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=flags,
        )
        found: list[str] = []
        registered = threading.Event()

        def read_output() -> None:
            assert self.process and self.process.stdout
            for line in self.process.stdout:
                match = _TRYCLOUDFLARE.search(line)
                if match and not found:
                    found.append(match.group(0))
                if _REGISTERED.search(line):
                    registered.set()

        threading.Thread(target=read_output, daemon=True).start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if found:
                # The name is printed before Cloudflare has set it up: wait until the
                # tunnel is connected, so nobody asks for the name too early.
                registered.wait(timeout=max(0.0, min(30.0, deadline - time.monotonic())))
                time.sleep(3)
                return found[0]
            if self.process.poll() is not None:
                break
            time.sleep(0.5)
        self.stop()
        raise TunnelError("Could not start the Cloudflare tunnel (check your internet).")

    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self.process = None


def fresh_addresses(host: str, timeout: float = 10) -> list[str]:
    """IPv4 addresses of `host` from public DNS (not this computer's cache). [] if none yet."""
    reached = False
    for template in FRESH_DNS:
        request = urllib.request.Request(
            template.format(host=host), headers={"Accept": "application/dns-json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            continue  # this DNS service is not reachable: try the next one
        reached = True
        found = [a["data"] for a in data.get("Answer", []) if a.get("type") == 1 and a.get("data")]
        if found:
            return found  # else: ask the next one, this one may remember an old "no such name"
    if reached:
        return []
    raise OSError("public DNS is not reachable")


def head_via_address(url: str, address: str, timeout: float = 15) -> int:
    """HEAD request to `url`, connecting to `address` directly. Returns Content-Length."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    context = ssl.create_default_context()
    raw = socket.create_connection((address, parts.port or 443), timeout=timeout)
    conn = http.client.HTTPSConnection(host, parts.port or 443, timeout=timeout, context=context)
    conn.sock = context.wrap_socket(raw, server_hostname=host)
    try:
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        conn.request("HEAD", path, headers={"Host": host, "User-Agent": "AutoReel"})
        response = conn.getresponse()
        if response.status >= 400:
            raise OSError(f"HTTP {response.status}")
        return int(response.headers.get("Content-Length", -1))
    finally:
        conn.close()


def _head_normal(url: str) -> int:
    request = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(request, timeout=15) as response:
        return int(response.headers.get("Content-Length", -1))


def check_once(url: str) -> int:
    """Content-Length of `url`, found the way Instagram will find it (public DNS)."""
    host = urllib.parse.urlsplit(url).hostname or ""
    try:
        addresses = fresh_addresses(host)
    except OSError:
        return _head_normal(url)  # public DNS blocked here: fall back to the normal way
    if not addresses:
        raise OSError("the new link is not in public DNS yet")
    return head_via_address(url, addresses[0])


def wait_until_reachable(
    url: str,
    expected_size: int,
    timeout: float = LINK_WAIT_SECONDS,
    check: Callable[[str], int] | None = None,
    alive: Callable[[], bool] | None = None,
) -> None:
    """Wait until the internet can see a new tunnel address (seconds, sometimes minutes).

    `alive` says if the tunnel program still runs: without it, waiting makes no sense."""
    check = check or check_once
    started = time.monotonic()
    deadline = started + timeout
    last_error = ""
    while time.monotonic() < deadline:
        try:
            if check(url) == expected_size:
                return
            last_error = "wrong file size"
        except (OSError, http.client.HTTPException) as exc:  # URLError, SSLError, timeouts too
            last_error = str(exc)
        if alive and not alive():
            raise TunnelError("The Cloudflare tunnel stopped by itself.")
        time.sleep(3 if time.monotonic() - started < 60 else 10)
    raise TunnelError(f"The public link did not work in time ({last_error}).")


@contextmanager
def public_urls_for(
    file_paths: list[Path], cloudflared: str = "cloudflared"
) -> Iterator[list[str]]:
    """Temporary public https URLs for the given files; everything stops afterwards."""
    file_paths = [Path(f) for f in file_paths]
    server = FileServer(file_paths)
    port = server.start()
    tunnel = CloudflareTunnel(cloudflared)
    try:
        base = tunnel.start(f"http://127.0.0.1:{port}")
        urls = [base + server.url_path_for(f) for f in file_paths]
        for url, path in zip(urls, file_paths, strict=True):
            wait_until_reachable(url, path.stat().st_size, alive=tunnel.running)
        yield urls
    finally:
        tunnel.stop()
        server.stop()


@contextmanager
def public_url_for(file_path: Path, cloudflared: str = "cloudflared") -> Iterator[str]:
    with public_urls_for([Path(file_path)], cloudflared) as urls:
        yield urls[0]


@contextmanager
def local_urls_for(file_paths: list[Path], **_ignored) -> Iterator[list[str]]:
    """Same as public_urls_for but only on this computer (tests and dry runs)."""
    file_paths = [Path(f) for f in file_paths]
    server = FileServer(file_paths)
    port = server.start()
    try:
        yield [f"http://127.0.0.1:{port}{server.url_path_for(f)}" for f in file_paths]
    finally:
        server.stop()


@contextmanager
def local_url_for(file_path: Path) -> Iterator[str]:
    with local_urls_for([Path(file_path)]) as urls:
        yield urls[0]
