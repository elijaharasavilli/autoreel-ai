"""Small client for the Instagram API.

Works with both Meta setups:
- Unified login / Facebook login (graph.facebook.com), used by new apps
- Instagram login (graph.instagram.com), used by older apps

Flow for a Reel: create container (Instagram downloads the video from a
public URL) -> wait until it is FINISHED -> publish -> read the permalink.
"""

import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

FACEBOOK_HOST = "graph.facebook.com"
INSTAGRAM_HOST = "graph.instagram.com"
UPLOAD_HOST = "rupload.facebook.com"
TRANSIENT_CODES = {1, 2, 4, 17, 341, 9004, 2207001, 2207003, 2207020, 2207032}


class InstagramError(Exception):
    def __init__(self, message: str, code: int | None = None, transient: bool = False):
        super().__init__(message)
        self.code = code
        self.transient = transient  # True = worth trying again later


class InstagramClient:
    def __init__(
        self,
        access_token: str,
        version: str = "v25.0",
        timeout: float = 60,
        host: str = FACEBOOK_HOST,
    ) -> None:
        if not access_token:
            raise InstagramError("No Instagram access token. Connect your account first.")
        self.token = access_token
        self.version = version
        self.timeout = timeout
        self.host = host.removeprefix("https://").strip("/")

    @property
    def uses_instagram_login(self) -> bool:
        return self.host == INSTAGRAM_HOST

    def _call(self, method: str, path: str, params: dict | None = None, versioned=True) -> dict:
        root = f"https://{self.host}"
        base = f"{root}/{self.version}" if versioned else root
        url = f"{base}/{path.lstrip('/')}"
        data = None
        params = {k: v for k, v in (params or {}).items() if v is not None}
        if method in ("GET", "DELETE"):
            if params:
                url += "?" + urllib.parse.urlencode(params)
        else:
            data = urllib.parse.urlencode(params).encode("utf-8")
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            raise self._error_from(exc) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise InstagramError(f"Network problem: {exc}", transient=True) from exc

    @staticmethod
    def _error_from(exc: urllib.error.HTTPError) -> InstagramError:
        try:
            error = json.loads(exc.read().decode("utf-8", errors="replace")).get("error", {})
        except (ValueError, AttributeError):
            error = {}
        code = error.get("code")
        subcode = error.get("error_subcode")
        message = error.get("error_user_msg") or error.get("message") or f"HTTP {exc.code}"
        transient = bool(
            error.get("is_transient")
            or exc.code >= 500
            or code in TRANSIENT_CODES
            or subcode in TRANSIENT_CODES
        )
        return InstagramError(f"Instagram error {code or exc.code}: {message}", code, transient)

    # -- account
    def me(self) -> dict[str, Any]:
        """Instagram login only: returns user_id (Instagram account ID) and username."""
        return self._call("GET", "me", {"fields": "user_id,username"})

    def account_info(self, ig_id: str) -> dict[str, Any]:
        """Check an Instagram account ID works with this token."""
        return self._call("GET", ig_id, {"fields": "id,username"})

    def find_instagram_accounts(self) -> list[dict[str, Any]]:
        """Unified/Facebook login: Instagram accounts linked to the token's Pages, if any."""
        data = self._call(
            "GET", "me/accounts", {"fields": "instagram_business_account{id,username}"}
        ).get("data", [])
        return [
            p["instagram_business_account"] for p in data if p.get("instagram_business_account")
        ]

    def refresh_token(self) -> dict[str, Any]:
        """Long-lived tokens last 60 days; refreshing gives a new 60 days."""
        return self._call(
            "GET",
            "refresh_access_token",
            {"grant_type": "ig_refresh_token", "access_token": self.token},
            versioned=False,
        )

    def publishing_limit(self, ig_id: str) -> tuple[int, int]:
        data = self._call(
            "GET", f"{ig_id}/content_publishing_limit", {"fields": "quota_usage,config"}
        ).get("data", [{}])[0]
        total = (data.get("config") or {}).get("quota_total", 100)
        return int(data.get("quota_usage", 0)), int(total)

    # -- publishing
    def create_reel(
        self,
        ig_id: str,
        video_url: str,
        caption: str,
        share_to_feed: bool,
        cover_url: str | None = None,
        thumb_offset_ms: int | None = None,
    ) -> str:
        """cover_url: a JPEG shown as the Reel's cover. Without it, thumb_offset_ms picks a
        frame (so the cover is never the black first frame of a fade-in)."""
        result = self._call(
            "POST",
            f"{ig_id}/media",
            {
                "media_type": "REELS",
                "video_url": video_url,
                "caption": caption,
                "share_to_feed": "true" if share_to_feed else "false",
                "cover_url": cover_url,
                "thumb_offset": None if cover_url else thumb_offset_ms,
            },
        )
        return str(result["id"])

    def create_story(self, ig_id: str, video_url: str) -> str:
        """The same video as a Story (Stories have no caption)."""
        result = self._call(
            "POST", f"{ig_id}/media", {"media_type": "STORIES", "video_url": video_url}
        )
        return str(result["id"])

    # -- sending the file itself, without a public link
    @property
    def can_upload_files(self) -> bool:
        """Meta takes files directly only for the Facebook (unified) login."""
        return not self.uses_instagram_login

    def create_upload(
        self,
        ig_id: str,
        media_type: str,
        caption: str | None = None,
        share_to_feed: bool | None = None,
        thumb_offset_ms: int | None = None,
    ) -> str:
        """A container that waits for the file itself (see upload_file)."""
        feed = None if share_to_feed is None else ("true" if share_to_feed else "false")
        result = self._call(
            "POST",
            f"{ig_id}/media",
            {
                "media_type": media_type,
                "upload_type": "resumable",
                "caption": caption,
                "share_to_feed": feed,
                "thumb_offset": thumb_offset_ms,
            },
        )
        return str(result["id"])

    def upload_file(self, container_id: str, path: Path, timeout: float = 900) -> None:
        """Send a video file to a container made by create_upload."""
        size = Path(path).stat().st_size
        url = f"https://{UPLOAD_HOST}/ig-api-upload/{self.version}/{container_id}"
        try:
            with open(path, "rb") as body:
                request = urllib.request.Request(url, data=body, method="POST")
                request.add_header("Authorization", f"OAuth {self.token}")
                request.add_header("offset", "0")
                request.add_header("file_size", str(size))
                request.add_header("Content-Length", str(size))
                request.add_header("Content-Type", "application/octet-stream")
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    result = json.load(response)
        except urllib.error.HTTPError as exc:
            raise self._error_from(exc) from exc
        except (OSError, ValueError) as exc:
            raise InstagramError(f"Network problem: {exc}", transient=True) from exc
        if not result.get("success"):
            raise InstagramError(f"Instagram did not take the file: {result}", transient=True)

    def comment(self, media_id: str, message: str) -> str:
        return str(self._call("POST", f"{media_id}/comments", {"message": message})["id"])

    def delete(self, object_id: str) -> None:
        """Delete a Reel, Story or comment (needs Meta's media-deleting permission)."""
        result = self._call("DELETE", object_id)
        if isinstance(result, dict) and result.get("success") is False:
            raise InstagramError("Instagram did not confirm the deletion.")

    def container_status(self, container_id: str) -> tuple[str, str]:
        result = self._call("GET", container_id, {"fields": "status_code,status"})
        return result.get("status_code", "UNKNOWN"), result.get("status", "")

    def publish(self, ig_id: str, container_id: str) -> str:
        return str(
            self._call("POST", f"{ig_id}/media_publish", {"creation_id": container_id})["id"]
        )

    def media_info(self, media_id: str) -> dict[str, Any]:
        return self._call("GET", media_id, {"fields": "id,permalink,timestamp"})


REEL_METRICS = [
    "views",
    "reach",
    "likes",
    "comments",
    "saved",
    "shares",
    "total_interactions",
    "ig_reels_avg_watch_time",
    "ig_reels_video_view_total_time",
]


def _metric_value(item: dict[str, Any]) -> int | None:
    values = item.get("values") or []
    if values and isinstance(values[0], dict):
        value = values[0].get("value")
    else:
        value = (item.get("total_value") or {}).get("value")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def media_insights(client: "InstagramClient", media_id: str) -> dict[str, int | None]:
    """Ask for all Reel metrics; if Meta rejects the list, ask one by one and skip failures.

    Meta marks several Reel metrics as 'in development', so names can change.
    """
    try:
        data = client._call("GET", f"{media_id}/insights", {"metric": ",".join(REEL_METRICS)})
        return {i.get("name"): _metric_value(i) for i in data.get("data", [])}
    except InstagramError as exc:
        if exc.transient:
            raise
    results: dict[str, int | None] = {}
    for metric in REEL_METRICS:
        try:
            data = client._call("GET", f"{media_id}/insights", {"metric": metric})
        except InstagramError as exc:
            if exc.transient:
                raise
            continue  # metric not available for this media or API version
        for item in data.get("data", []):
            results[item.get("name")] = _metric_value(item)
    return results


def wait_until_ready(
    client, container_id: str, sleep, poll_seconds: float, max_wait: float
) -> None:
    """Wait until Instagram has processed an uploaded video (used by the laptop and the server)."""
    waited = 0.0
    while True:
        code, detail = client.container_status(container_id)
        if code in ("FINISHED", "PUBLISHED"):
            return
        if code in ("ERROR", "EXPIRED"):
            error = InstagramError(
                f"Instagram could not process the video ({code}: {detail})", transient=True
            )
            error.processing = True  # often a hiccup on Instagram's side: try once more
            raise error
        if waited >= max_wait:
            raise InstagramError("Instagram is still processing the video.", transient=True)
        sleep(poll_seconds)
        waited += poll_seconds
