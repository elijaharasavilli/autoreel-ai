"""Share ONE video file on a temporary public link, only while Instagram downloads it.

A tiny web server on this laptop serves the file at a secret random address,
and a free Cloudflare quick tunnel (cloudflared) gives it a public https link.
Both stop as soon as Instagram has finished processing the video.
"""

import mimetypes
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_TRYCLOUDFLARE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
CHUNK = 1024 * 1024


class TunnelError(Exception):
    pass


class SingleFileServer:
    """Serves exactly one file, supports Range requests (used by many downloaders)."""

    def __init__(self, file_path: Path) -> None:
        self.file_path = Path(file_path)
        self.secret = secrets.token_urlsafe(24)
        self.url_path = f"/{self.secret}/{self.file_path.name}"
        self._server: ThreadingHTTPServer | None = None

    def start(self) -> int:
        file_path, url_path = self.file_path, self.url_path
        size = file_path.stat().st_size
        content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:  # keep the console quiet
                pass

            def _send(self, with_body: bool) -> None:
                if self.path.split("?", 1)[0] != url_path:
                    self.send_error(404)
                    return
                start, end = 0, size - 1
                range_header = self.headers.get("Range", "")
                match = re.match(r"bytes=(\d*)-(\d*)", range_header)
                if match and (match.group(1) or match.group(2)):
                    if match.group(1):
                        start = int(match.group(1))
                        end = int(match.group(2)) if match.group(2) else size - 1
                    else:
                        start = max(size - int(match.group(2)), 0)
                    end = min(end, size - 1)
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                else:
                    self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                if not with_body:
                    return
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

            def do_GET(self) -> None:  # noqa: N802
                self._send(True)

            def do_HEAD(self) -> None:  # noqa: N802
                self._send(False)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self._server.server_address[1]

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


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

        def read_output() -> None:
            assert self.process and self.process.stdout
            for line in self.process.stdout:
                match = _TRYCLOUDFLARE.search(line)
                if match and not found:
                    found.append(match.group(0))

        threading.Thread(target=read_output, daemon=True).start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if found:
                return found[0]
            if self.process.poll() is not None:
                break
            time.sleep(0.5)
        self.stop()
        raise TunnelError("Could not start the Cloudflare tunnel (check your internet).")

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self.process = None


def wait_until_reachable(url: str, expected_size: int, timeout: float = 90) -> None:
    """New tunnel addresses need a few seconds before the internet can see them."""
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        try:
            request = urllib.request.Request(url, method="HEAD")
            with urllib.request.urlopen(request, timeout=15) as response:
                if int(response.headers.get("Content-Length", -1)) == expected_size:
                    return
                last_error = "wrong file size"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = str(exc)
        time.sleep(3)
    raise TunnelError(f"The public link did not work in time ({last_error}).")


@contextmanager
def public_url_for(file_path: Path, cloudflared: str = "cloudflared") -> Iterator[str]:
    """Yield a temporary public https URL for one file; everything stops afterwards."""
    server = SingleFileServer(file_path)
    port = server.start()
    tunnel = CloudflareTunnel(cloudflared)
    try:
        base = tunnel.start(f"http://127.0.0.1:{port}")
        url = base + server.url_path
        wait_until_reachable(url, Path(file_path).stat().st_size)
        yield url
    finally:
        tunnel.stop()
        server.stop()


@contextmanager
def local_url_for(file_path: Path) -> Iterator[str]:
    """Same as public_url_for but only on this computer (used by tests and dry runs)."""
    server = SingleFileServer(file_path)
    port = server.start()
    try:
        yield f"http://127.0.0.1:{port}{server.url_path}"
    finally:
        server.stop()
