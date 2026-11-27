"""Small client for the Instagram API with Instagram Login (graph.instagram.com).

Flow for a Reel: create container (Instagram downloads the video from a
public URL) -> wait until it is FINISHED -> publish -> read the permalink.
"""

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

BASE_URL = "https://graph.instagram.com"
TRANSIENT_CODES = {1, 2, 4, 17, 341, 9004, 2207001, 2207003, 2207020, 2207032}


class InstagramError(Exception):
    def __init__(self, message: str, code: int | None = None, transient: bool = False):
        super().__init__(message)
        self.code = code
        self.transient = transient  # True = worth trying again later


class InstagramClient:
    def __init__(self, access_token: str, version: str = "v25.0", timeout: float = 60) -> None:
        if not access_token:
            raise InstagramError("No Instagram access token. Connect your account first.")
        self.token = access_token
        self.version = version
        self.timeout = timeout

    def _call(self, method: str, path: str, params: dict | None = None, versioned=True) -> dict:
        base = f"{BASE_URL}/{self.version}" if versioned else BASE_URL
        url = f"{base}/{path.lstrip('/')}"
        data = None
        params = {k: v for k, v in (params or {}).items() if v is not None}
        if method == "GET":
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
        """Returns user_id (the Instagram professional account ID) and username."""
        return self._call("GET", "me", {"fields": "user_id,username"})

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
    def create_reel(self, ig_id: str, video_url: str, caption: str, share_to_feed: bool) -> str:
        result = self._call(
            "POST",
            f"{ig_id}/media",
            {
                "media_type": "REELS",
                "video_url": video_url,
                "caption": caption,
                "share_to_feed": "true" if share_to_feed else "false",
            },
        )
        return str(result["id"])

    def container_status(self, container_id: str) -> tuple[str, str]:
        result = self._call("GET", container_id, {"fields": "status_code,status"})
        return result.get("status_code", "UNKNOWN"), result.get("status", "")

    def publish(self, ig_id: str, container_id: str) -> str:
        return str(
            self._call("POST", f"{ig_id}/media_publish", {"creation_id": container_id})["id"]
        )

    def media_info(self, media_id: str) -> dict[str, Any]:
        return self._call("GET", media_id, {"fields": "id,permalink,timestamp"})
