"""Small YouTube client: sign in once, then upload videos with a title, description,
tags and thumbnail.

Only the Python standard library is used, so the cloud server (which has no extra
packages) can post to YouTube too.

How it signs in: you create a free "Desktop app" OAuth client in Google Cloud, put its
ID and secret in .env, and run `youtube-connect`. A browser window opens, you pick the
channel and press Allow, and AutoReel keeps a *refresh token* for that channel. Every
upload then gets a fresh short-lived access token from it.

Uploads use YouTube's resumable upload: the video goes up in pieces, and if the
connection drops, it carries on from the last piece instead of starting again.
"""

import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API_URL = "https://www.googleapis.com/youtube/v3"
UPLOAD_HOST = "www.googleapis.com"
UPLOAD_PATH = "/upload/youtube/v3/videos"
THUMBNAIL_PATH = "/upload/youtube/v3/thumbnails/set"
# "youtube" lets AutoReel upload, set thumbnails and (later) manage playlists.
SCOPES = ["https://www.googleapis.com/auth/youtube"]

CHUNK_BYTES = 16 * 1024 * 1024  # 16 MB pieces (YouTube needs multiples of 256 KB)
MAX_RETRIES = 8
MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024
TITLE_LIMIT = 100
DESCRIPTION_LIMIT = 4900  # YouTube allows 5000 bytes; keep a little room
TAGS_LIMIT = 450  # YouTube allows 500 characters for all tags together
PRIVACY = ("private", "unlisted", "public")
TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504}


class YouTubeError(Exception):
    def __init__(self, message: str, status: int | None = None, transient: bool = False):
        super().__init__(message)
        self.status = status
        self.transient = transient  # True = worth trying again later


# ------------------------------------------------------------------ text rules
def clean_text(text: str) -> str:
    """YouTube refuses titles and descriptions that contain < or >."""
    return (text or "").replace("<", "").replace(">", "").strip()


def video_title(text: str) -> str:
    title = " ".join(clean_text(text).split())
    if len(title) <= TITLE_LIMIT:
        return title or "Untitled"
    return title[: TITLE_LIMIT - 1].rstrip() + "…"


def video_description(text: str) -> str:
    text = clean_text(text)
    data = text.encode("utf-8")
    if len(data) <= DESCRIPTION_LIMIT:
        return text
    return data[:DESCRIPTION_LIMIT].decode("utf-8", "ignore").rstrip() + "…"


def tags_from(text: str, extra: list[str] | None = None) -> list[str]:
    """#hashtags in the text (and any extra words) as YouTube tags, within the size limit."""
    found = [t.lstrip("#") for t in re.findall(r"#\w+", text or "", flags=re.UNICODE)]
    tags, total = [], 0
    for tag in [*(extra or []), *found]:
        tag = clean_text(tag).strip().strip(",")
        if not tag or tag.lower() in (t.lower() for t in tags):
            continue
        size = len(tag) + (2 if " " in tag else 0) + (1 if tags else 0)
        if total + size > TAGS_LIMIT:
            break
        tags.append(tag)
        total += size
    return tags


def video_url(video_id: str) -> str:
    return f"https://youtu.be/{video_id}"


# ------------------------------------------------------------------ HTTP helpers
def _error_from(status: int, body: bytes) -> YouTubeError:
    reason, message = "", ""
    try:
        error = json.loads(body.decode("utf-8", "replace")).get("error", {})
        if isinstance(error, dict):
            message = error.get("message", "")
            details = error.get("errors") or [{}]
            reason = details[0].get("reason", "")
        else:  # OAuth errors look like {"error": "invalid_grant", ...}
            reason, message = str(error), ""
    except ValueError:
        message = body[:200].decode("utf-8", "replace")
    if reason == "invalid_grant":
        return YouTubeError(
            "YouTube sign-in has expired or was removed. Run youtube-connect again for this "
            "channel.",
            status,
        )
    if reason in ("quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded"):
        return YouTubeError(
            f"YouTube daily limit reached ({reason}). It resets at midnight Pacific time.",
            status,
            transient=True,
        )
    if reason == "youtubeSignupRequired":
        return YouTubeError("This Google account has no YouTube channel yet.", status)
    text = message or reason or f"HTTP {status}"
    return YouTubeError(f"YouTube: {text}", status, transient=status in TRANSIENT_STATUS)


def _post_form(url: str, fields: dict, timeout: float = 60) -> dict:
    data = urllib.parse.urlencode(fields).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST")
    request.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise _error_from(exc.code, exc.read()) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise YouTubeError(f"Could not reach Google: {exc}", transient=True) from exc


# ------------------------------------------------------------------ signing in
def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge.decode().rstrip("=")


def _answer_server(state: str, answer: dict) -> HTTPServer:
    """A tiny local web server that catches Google's answer after you press Allow."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (name required by http.server)
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "code" not in query and "error" not in query:
                self.send_response(404)
                self.end_headers()
                return
            answer.update({k: v[0] for k, v in query.items()})
            ok = "code" in query and query.get("state", [""])[0] == state
            page = (
                "AutoReel is connected to YouTube. You can close this tab."
                if ok
                else "YouTube sign-in did not finish. You can close this tab and try again."
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(f"<h2>{page}</h2>".encode())

        def log_message(self, *args):  # keep the terminal quiet
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 1
    return server


def _sign_in_url(client_id: str, redirect: str, state: str, challenge: str) -> str:
    query = {
        "client_id": client_id,
        "redirect_uri": redirect,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",  # we need a refresh token
        "prompt": "consent select_account",  # always ask, so a refresh token is given
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return AUTH_URL + "?" + urllib.parse.urlencode(query)


def _wait_for_answer(server: HTTPServer, answer: dict, state: str, timeout: float) -> str:
    """Wait until you press Allow. Returns the one-time code."""
    deadline = time.monotonic() + timeout
    try:
        while not answer and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if not answer:
        raise YouTubeError("Waited 5 minutes for the YouTube sign-in. Please run it again.")
    if answer.get("error"):
        raise YouTubeError(f"YouTube sign-in was not allowed ({answer['error']}).")
    if answer.get("state") != state:
        raise YouTubeError("YouTube sign-in answer did not match. Please run it again.")
    return answer["code"]


def authorize_in_browser(
    client_id: str,
    client_secret: str,
    open_browser=webbrowser.open,
    timeout: float = 300,
    printer=print,
) -> dict:
    """Open Google's sign-in page and wait for you to press Allow.

    Returns Google's answer, which includes the refresh_token to keep.
    """
    if not client_id or not client_secret:
        raise YouTubeError(
            "Add AUTOREEL_YOUTUBE_CLIENT_ID and AUTOREEL_YOUTUBE_CLIENT_SECRET to .env first "
            "(see docs/YOUTUBE.md)."
        )
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)
    answer: dict = {}
    server = _answer_server(state, answer)
    redirect = f"http://127.0.0.1:{server.server_address[1]}"
    url = _sign_in_url(client_id, redirect, state, challenge)
    printer("A browser window will open. Choose the channel's Google account and press Allow.")
    printer(f"If it does not open, copy this link into your browser:\n{url}\n")
    open_browser(url)
    code = _wait_for_answer(server, answer, state, timeout)
    tokens = _post_form(
        TOKEN_URL,
        {
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        },
    )
    if not tokens.get("refresh_token"):
        raise YouTubeError(
            "Google did not give a refresh token. Remove AutoReel at "
            "myaccount.google.com/permissions, then run youtube-connect again."
        )
    return tokens


# ------------------------------------------------------------------ the client
def _range_end(headers: dict) -> int:
    """Bytes YouTube has kept so far, from its Range header ("bytes=0-3" means 4)."""
    ranges = {k.lower(): v for k, v in headers.items()}.get("range", "")
    return int(ranges.split("-")[-1]) + 1 if ranges else 0


def upload_metadata(
    title: str,
    description: str = "",
    tags: list[str] | None = None,
    privacy: str = "private",
    category_id: str = "24",
    language: str = "",
    made_for_kids: bool = False,
) -> dict:
    """Title, description, tags, language and privacy, as YouTube wants them."""
    snippet = {
        "title": video_title(title),
        "description": video_description(description),
        "tags": tags or [],
        "categoryId": str(category_id or "24"),
    }
    if language:
        snippet["defaultLanguage"] = language
        snippet["defaultAudioLanguage"] = language
    return {
        "snippet": snippet,
        "status": {
            "privacyStatus": privacy if privacy in PRIVACY else "private",
            "selfDeclaredMadeForKids": made_for_kids,
            "embeddable": True,
        },
    }


class YouTubeClient:
    def __init__(
        self, client_id: str, client_secret: str, refresh_token: str, timeout: float = 60
    ) -> None:
        if not refresh_token:
            raise YouTubeError("This YouTube channel is not connected. Run youtube-connect.")
        if not client_id or not client_secret:
            raise YouTubeError(
                "AUTOREEL_YOUTUBE_CLIENT_ID / AUTOREEL_YOUTUBE_CLIENT_SECRET are missing."
            )
        self.client_id, self.client_secret = client_id, client_secret
        self.refresh_token = refresh_token
        self.timeout = timeout
        self._access_token = ""
        self._expires = 0.0

    # ---------------------------------------------------------------- tokens
    def access_token(self) -> str:
        if self._access_token and time.time() < self._expires - 120:
            return self._access_token
        answer = _post_form(
            TOKEN_URL,
            {
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": self.refresh_token,
                "grant_type": "refresh_token",
            },
            self.timeout,
        )
        self._access_token = answer["access_token"]
        self._expires = time.time() + float(answer.get("expires_in", 3600))
        return self._access_token

    def _headers(self, extra: dict | None = None) -> dict:
        return {"Authorization": f"Bearer {self.access_token()}", **(extra or {})}

    def _api(self, method: str, path: str, params: dict | None = None, body=None) -> dict:
        url = f"{API_URL}/{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        for key, value in self._headers(
            {"Content-Type": "application/json"} if data else None
        ).items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise _error_from(exc.code, exc.read()) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise YouTubeError(f"Could not reach YouTube: {exc}", transient=True) from exc
        return json.loads(raw.decode("utf-8")) if raw else {}

    # ---------------------------------------------------------------- channel
    def my_channel(self) -> dict:
        """{"id", "title", "handle"} of the channel this sign-in belongs to."""
        answer = self._api("GET", "channels", {"part": "snippet", "mine": "true"})
        items = answer.get("items") or []
        if not items:
            raise YouTubeError("This Google account has no YouTube channel yet.")
        snippet = items[0].get("snippet", {})
        return {
            "id": items[0]["id"],
            "title": snippet.get("title", ""),
            "handle": (snippet.get("customUrl") or "").lstrip("@"),
        }

    # ---------------------------------------------------------------- upload
    def _connection(self) -> http.client.HTTPSConnection:
        return http.client.HTTPSConnection(UPLOAD_HOST, timeout=max(self.timeout, 120))

    def _start_upload(self, size: int, metadata: dict) -> str:
        """Ask YouTube for an upload address (the 'session URI')."""
        body = json.dumps(metadata).encode("utf-8")
        query = urllib.parse.urlencode({"uploadType": "resumable", "part": "snippet,status"})
        conn = self._connection()
        try:
            conn.request(
                "POST",
                f"{UPLOAD_PATH}?{query}",
                body=body,
                headers=self._headers(
                    {
                        "Content-Type": "application/json; charset=UTF-8",
                        "X-Upload-Content-Length": str(size),
                        "X-Upload-Content-Type": "video/mp4",
                    }
                ),
            )
            response = conn.getresponse()
            raw = response.read()
            if response.status != 200:
                raise _error_from(response.status, raw)
            location = response.getheader("Location")
        except (OSError, http.client.HTTPException) as exc:
            raise YouTubeError(f"Could not start the upload: {exc}", transient=True) from exc
        finally:
            conn.close()
        if not location:
            raise YouTubeError("YouTube did not give an upload address.", transient=True)
        return location

    def _send(self, session_url: str, headers: dict, body: bytes = b"") -> tuple[int, dict, bytes]:
        parts = urllib.parse.urlparse(session_url)
        path = parts.path + ("?" + parts.query if parts.query else "")
        conn = http.client.HTTPSConnection(parts.netloc, timeout=max(self.timeout, 300))
        try:
            conn.request("PUT", path, body=body, headers=self._headers(headers))
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def _uploaded_so_far(self, session_url: str, size: int) -> int:
        """After a broken connection: how many bytes YouTube already has."""
        status, headers, raw = self._send(
            session_url, {"Content-Length": "0", "Content-Range": f"bytes */{size}"}
        )
        if status in (200, 201):
            return size
        if status == 308:
            return _range_end(headers)
        raise _error_from(status, raw)

    def _piece(self, session_url: str, handle, sent: int, size: int, chunk_bytes: int):
        """Send the next piece. Returns (HTTP status, headers, body); -1 for a network problem."""
        handle.seek(sent)
        piece = handle.read(chunk_bytes)
        end = sent + len(piece) - 1
        try:
            return self._send(
                session_url,
                {
                    "Content-Length": str(len(piece)),
                    "Content-Type": "video/mp4",
                    "Content-Range": f"bytes {sent}-{end}/{size}",
                },
                piece,
            )
        except (OSError, http.client.HTTPException) as exc:
            return -1, {}, str(exc).encode()

    def _resume_point(self, session_url: str, size: int, sent: int) -> int:
        try:
            return self._uploaded_so_far(session_url, size)
        except (OSError, http.client.HTTPException, YouTubeError):
            return sent  # try the same piece again

    def upload(
        self,
        path: Path,
        title: str,
        description: str = "",
        tags: list[str] | None = None,
        **options,
    ) -> str:
        """Upload a video and return its YouTube video ID.

        options: privacy, category_id, language, made_for_kids (see upload_metadata),
        on_progress (called with 0..1), sleep, chunk_bytes.
        """
        path = Path(path)
        size = path.stat().st_size
        on_progress = options.pop("on_progress", None)
        sleep = options.pop("sleep", time.sleep)
        chunk_bytes = options.pop("chunk_bytes", CHUNK_BYTES)
        session_url = self._start_upload(size, upload_metadata(title, description, tags, **options))
        sent, failures = 0, 0
        with path.open("rb") as handle:
            while True:
                status, headers, raw = self._piece(session_url, handle, sent, size, chunk_bytes)
                if status in (200, 201):
                    if on_progress:
                        on_progress(1.0)
                    return json.loads(raw.decode("utf-8"))["id"]
                if status == 308:  # piece received, send the next one
                    before, sent = sent, _range_end(headers)
                    if sent > before:
                        failures = 0
                        if on_progress and size:
                            on_progress(sent / size)
                        continue
                    status, raw = -1, b"YouTube did not keep the last piece"  # retry it
                if status != -1 and status not in TRANSIENT_STATUS:
                    raise _error_from(status, raw)
                failures += 1  # network problem or a busy server: wait and carry on
                if failures > MAX_RETRIES:
                    raise YouTubeError(
                        f"The upload kept failing ({raw[:120].decode('utf-8', 'replace')}).",
                        transient=True,
                    )
                sleep(min(2**failures, 60))
                sent = self._resume_point(session_url, size, sent)

    def set_thumbnail(self, video_id: str, image: Path) -> bool:
        """Custom thumbnail. Needs a phone-verified channel; returns False if not allowed."""
        image = Path(image)
        if not image.exists() or image.stat().st_size > MAX_THUMBNAIL_BYTES:
            return False
        query = urllib.parse.urlencode({"videoId": video_id, "uploadType": "media"})
        conn = self._connection()
        try:
            conn.request(
                "POST",
                f"{THUMBNAIL_PATH}?{query}",
                body=image.read_bytes(),
                headers=self._headers({"Content-Type": "image/jpeg"}),
            )
            response = conn.getresponse()
            raw = response.read()
        except (OSError, http.client.HTTPException) as exc:
            raise YouTubeError(f"Thumbnail not set: {exc}", transient=True) from exc
        finally:
            conn.close()
        if response.status in (200, 201):
            return True
        if response.status == 403:
            return False  # channel not verified for custom thumbnails yet
        raise _error_from(response.status, raw)


def client_from_env() -> YouTubeClient:
    """For quick manual tests on the server."""
    return YouTubeClient(
        os.environ.get("AUTOREEL_YOUTUBE_CLIENT_ID", ""),
        os.environ.get("AUTOREEL_YOUTUBE_CLIENT_SECRET", ""),
        os.environ.get("AUTOREEL_YOUTUBE_REFRESH_TOKEN", ""),
    )
