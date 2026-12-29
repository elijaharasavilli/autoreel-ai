"""The cloud server: posts the Reels the laptop sent, at their times, even while it sleeps.

Run on the server (from the autoreel-ai folder):
    python3 -m autoreel.relay.server --dir ~/autoreel-relay

It needs only Python 3.11+ and cloudflared; no AI, no FFmpeg, no database.
The laptop does all the heavy work (transcribing, captions, rendering) and
copies finished posts here over SSH. This program:

1. reads new or changed posts from incoming/
2. posts each one when its time comes: Reel + cover + Story + "Part N is out" comment,
   or, for YouTube channels, uploads the long part with its title and thumbnail
3. keeps the parts of a series in order (Part 5 waits until Part 4 is live)
4. writes results.json, which the laptop reads to update its own records
5. sends the usual Telegram messages, and deletes posted files after a few days
"""

import argparse
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from autoreel.publish.direct import NOTE, send_directly
from autoreel.publish.instagram import InstagramClient, InstagramError, wait_until_ready
from autoreel.publish.tunnel import TunnelError, public_urls_for
from autoreel.publish.youtube import YouTubeClient, YouTubeError, video_url

log = logging.getLogger("autoreel.relay")

CHECK_SECONDS = 30
MAX_ATTEMPTS = 3
TUNNEL_ATTEMPTS = 6  # the public link failing is never the video's fault: try longer
RETRY_DELAY = timedelta(minutes=15)
POLL_SECONDS = 30
MAX_WAIT_SECONDS = 15 * 60
KEEP_FILES = timedelta(days=2)
FINISHED = ("published", "failed", "cancelled")


def now_utc() -> datetime:
    return datetime.now(UTC)


def _time(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _write_json(path: Path, data) -> None:
    tmp = path.with_name("." + path.name + ".part")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _retry_after(exc) -> float:
    """Seconds Telegram asks us to wait (its JSON says parameters.retry_after), at most a minute."""
    try:
        wait = json.loads(exc.read().decode("utf-8"))["parameters"]["retry_after"]
    except (ValueError, KeyError, TypeError, OSError):
        wait = 5
    return min(float(wait), 60.0)


class Telegram:
    """Just enough to send messages (the laptop keeps answering commands)."""

    def __init__(self, token: str = "", chat_id: str = "", sleep=time.sleep) -> None:
        self.token, self.chat_id, self.sleep = token, chat_id, sleep

    def send(self, text: str) -> None:
        if not self.token or not self.chat_id:
            return
        data = urllib.parse.urlencode(
            {"chat_id": self.chat_id, "text": text[:4000], "disable_web_page_preview": "true"}
        ).encode("utf-8")
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        for attempt in range(3):
            try:
                urllib.request.urlopen(url, data=data, timeout=30).read()
                return
            except urllib.error.HTTPError as exc:
                if exc.code != 429 or attempt == 2:  # only "too many requests" is worth waiting for
                    log.warning("Telegram message not sent: %s", exc)
                    return
                self.sleep(_retry_after(exc))
            except OSError as exc:
                if attempt == 2:
                    log.warning("Telegram message not sent: %s", exc)
                    return
                self.sleep(2 * (attempt + 1))


class RelayServer:
    def __init__(
        self,
        folder: Path,
        client_factory: Callable[[dict], object] | None = None,
        youtube_factory: Callable[[dict, dict], object] | None = None,
        url_provider=public_urls_for,
        telegram: Telegram | None = None,
        sleep=time.sleep,
        poll_seconds: float = POLL_SECONDS,
        max_wait: float = MAX_WAIT_SECONDS,
    ) -> None:
        self.folder = Path(folder).expanduser()
        for sub in ("incoming", "files"):
            (self.folder / sub).mkdir(parents=True, exist_ok=True)
        self.client_factory = client_factory
        self.youtube_factory = youtube_factory
        self.url_provider = url_provider
        self.telegram = telegram
        self.sleep = sleep
        self.poll_seconds = poll_seconds
        self.max_wait = max_wait

    # ------------------------------------------------------------ files
    @property
    def state_path(self) -> Path:
        return self.folder / "state.json"

    def config(self) -> dict:
        path = self.folder / "config.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def load_state(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        return {"jobs": {}}

    def save(self, state: dict) -> None:
        _write_json(self.state_path, state)
        results = {
            job_id: {
                k: job.get(k)
                for k in (
                    "status", "message", "revision", "media_id", "permalink", "published_at",
                    "story", "story_media_id", "comment", "comment_id", "comment_on_media",
                    "attempts", "title", "account",
                )
            }
            for job_id, job in state["jobs"].items()
        }  # fmt: skip
        _write_json(
            self.folder / "results.json",
            {"updated_at": now_utc().isoformat(), "jobs": results},
        )

    def _telegram(self, config: dict) -> Telegram:
        if self.telegram is not None:
            return self.telegram
        tg = config.get("telegram") or {}
        return Telegram(tg.get("token", ""), str(tg.get("chat_id", "")))

    def _client(self, account: dict):
        if self.client_factory:
            return self.client_factory(account)
        return InstagramClient(
            account["access_token"],
            self.config().get("api_version", "v25.0"),
            host=account.get("host", "graph.facebook.com"),
        )

    # ------------------------------------------------------------ steps
    def take_incoming(self, state: dict) -> int:
        """Apply new posts and changes sent by the laptop (newest revision wins)."""
        count = 0
        for path in sorted((self.folder / "incoming").glob("*.json")):
            if path.name.startswith("."):
                continue
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
                job_id = str(job["job_id"])
            except (ValueError, KeyError) as exc:
                log.warning("Bad job file %s: %s", path.name, exc)
                path.rename(path.with_suffix(".bad"))
                continue
            old = state["jobs"].get(job_id)
            if old is None or job.get("revision", 0) > old.get("revision", -1):
                merged = dict(old or {"status": "pending", "attempts": 0})
                merged.update(job)
                if old and old.get("status") in ("published",):
                    merged["status"] = old["status"]  # already live: nothing to change
                elif job.get("state") == "cancelled":
                    merged["status"] = "cancelled"
                    merged["message"] = "Cancelled from the laptop"
                elif old and old.get("status") in ("failed", "cancelled"):
                    merged.update(status="pending", attempts=0, message="")
                merged.pop("held_until", None)
                if old and job.get("scheduled_at") not in (None, old.get("scheduled_at")):
                    merged["next_try"] = None  # a new time from the laptop wins
                merged["received_at"] = now_utc().isoformat()
                state["jobs"][job_id] = merged
                count += 1
            path.unlink()
        return count

    def blocked_by(self, job: dict, state: dict) -> str | None:
        """Parts go out in order: wait while the previous part is not live yet."""
        before = job.get("after_job")
        if not before:
            return None
        previous = state["jobs"].get(before)
        if previous is None:
            return "Waiting for the previous part to arrive from the laptop"
        if previous.get("status") == "cancelled":
            return None  # you cancelled that part: this one may go out
        if previous.get("status") != "published":
            return f"Waiting for {previous.get('title') or 'the previous part'} to be posted first"
        return None

    @staticmethod
    def day_is_full(job: dict, state: dict, config: dict, now: datetime) -> int:
        """The channel's daily limit if it is reached today, else 0."""
        key = job.get("account", "")
        limit = ((config.get("accounts") or {}).get(key) or {}).get("max_per_day") or 0
        if not limit:
            return 0
        clock = timezone(timedelta(minutes=config.get("utc_offset_minutes", 0)))
        times = [
            j.get("published_at")
            for j in state["jobs"].values()
            if j.get("account") == key and j.get("status") == "published"
        ] + ((config.get("laptop_posts") or {}).get(key) or [])
        today = now.astimezone(clock).date()
        count = sum(1 for t in map(_time, times) if t and t.astimezone(clock).date() == today)
        return limit if count >= limit else 0

    @staticmethod
    def hold(job: dict, now: datetime, limit: int) -> None:
        """Try again on the next day, at the same time of day."""
        when = _time(job.get("scheduled_at")) or now
        while when <= now:
            when += timedelta(days=1)
        job.update(
            status="waiting",
            held_until=when.isoformat(),
            message=f"Waiting for the next day: the limit of {limit} a day is reached",
        )

    def due_jobs(self, state: dict, now: datetime) -> list[tuple[str, dict]]:
        due = []
        for job_id, job in state["jobs"].items():
            if job.get("status") in FINISHED or job.get("status") == "publishing":
                continue
            when = (
                _time(job.get("held_until"))
                or _time(job.get("next_try"))
                or _time(job.get("scheduled_at"))
            )
            if when and when <= now:
                due.append((job_id, job))
        return sorted(due, key=lambda item: item[1].get("scheduled_at", ""))

    def _wait_until_ready(self, client, container_id: str) -> None:
        wait_until_ready(client, container_id, self.sleep, self.poll_seconds, self.max_wait)

    def _job_files(self, job_id: str, job: dict) -> tuple[Path, Path | None, Path | None]:
        """(video, cover, story) as sent by the laptop; cover and story only if they exist."""
        files_dir = self.folder / "files" / job_id
        names = job.get("files") or {}
        found = [files_dir / names[k] if names.get(k) else None for k in ("cover", "story")]
        cover, story = (f if f and f.exists() else None for f in found)
        return files_dir / names.get("video", "video.mp4"), cover, story

    def _start(self, job: dict, state: dict, tg, message: str) -> None:
        job["status"] = "publishing"
        job["attempts"] = job.get("attempts", 0) + 1
        self.save(state)
        tg.send(message)

    @staticmethod
    def _published(job: dict, media_id: str, permalink: str | None) -> None:
        job.update(
            status="published",
            media_id=media_id,
            permalink=permalink,
            published_at=now_utc().isoformat(),
            message="Posted!",
            next_try=None,
        )

    @staticmethod
    def _failed(job: dict, exc: Exception, real_errors: tuple, tg, failed_text: str) -> None:
        """Decide: try again later, or give up (and say so on Telegram)."""
        transient = getattr(exc, "transient", False) or not isinstance(exc, real_errors)
        if getattr(exc, "processing", False) and job["attempts"] > 1:
            transient = False  # Instagram refused the same video twice
        message = str(exc)[:1000]
        limit = TUNNEL_ATTEMPTS if type(exc).__name__ == "TunnelError" else MAX_ATTEMPTS
        if transient and job["attempts"] < limit:
            job.update(
                status="pending",
                message=f"Will try again: {message}",
                next_try=(now_utc() + RETRY_DELAY * job["attempts"]).isoformat(),
            )
        else:
            job.update(status="failed", message=message)
            tg.send(f"{failed_text}\n{message[:300]}")

    def _upload_reel(self, client, ig_id: str, job: dict, files: list, config: dict):
        """Reel (and Story) through public links.

        Returns (Reel container, Story container, Story note).
        """
        _video, cover, story = files
        kwargs = (
            {"cloudflared": config.get("cloudflared", "cloudflared")}
            if self.url_provider is public_urls_for
            else {}
        )
        story_container, story_note = None, None
        with self.url_provider([f for f in files if f], **kwargs) as urls:
            container_id = client.create_reel(
                ig_id,
                urls[0],
                job.get("caption", ""),
                job.get("share_to_feed", True),
                cover_url=urls[1] if cover else None,
                thumb_offset_ms=1500,
            )
            job["container_id"] = container_id
            self._wait_until_ready(client, container_id)
            if story:
                try:  # a Story problem never stops the Reel
                    story_container = client.create_story(ig_id, urls[-1])
                    self._wait_until_ready(client, story_container)
                except InstagramError as exc:
                    story_container, story_note = None, f"not posted ({exc})"
        return container_id, story_container, story_note

    def _post_to_instagram(self, job: dict, state: dict, account: dict, files: list, config):
        """Everything after the claim. Returns the Story note."""
        ig_id = account["user_id"]
        client = self._client(account)
        used, total = client.publishing_limit(ig_id)
        if used >= total:
            raise InstagramError(f"Daily Instagram limit reached ({used}/{total}).", transient=True)
        job.pop("note", None)
        try:
            container_id, story_container, story_note = self._upload_reel(
                client, ig_id, job, files, config
            )
        except TunnelError as exc:
            container_id, story_container, story_note = send_directly(
                client, ig_id, files[0], job.get("caption", ""), job.get("share_to_feed", True),
                files[2], lambda container: self._wait_until_ready(client, container), exc,
            )  # fmt: skip
            job["container_id"], job["note"] = container_id, NOTE
        media_id = client.publish(ig_id, container_id)
        try:
            permalink = client.media_info(media_id).get("permalink")
        except InstagramError:
            permalink = None
        self._published(job, media_id, permalink)
        if story_container:
            try:
                job["story_media_id"] = client.publish(ig_id, story_container)
                story_note = "posted"
            except InstagramError as exc:
                story_note = f"not posted ({exc})"
        job["story"] = story_note
        job["comment"] = self._comment(client, job, state)
        return story_note

    def publish(self, job_id: str, job: dict, state: dict, config: dict) -> None:
        tg = self._telegram(config)
        tag = f"[{job['label']}] " if job.get("label") else ""
        account = (config.get("accounts") or {}).get(job.get("account", ""))
        if account is None:
            job.update(status="failed", message=f"Account '{job.get('account')}' is not set up "
                       "on the server. Run relay-setup on the laptop again.")  # fmt: skip
            tg.send(f"{tag}Could not post: {job.get('title')}\n{job['message']}")
            return
        if account.get("platform") == "youtube":
            self.publish_youtube(job_id, job, state, config, account, tg, tag)
            return
        video, cover, story = self._job_files(job_id, job)
        if not video.exists():
            job.update(status="failed", message="The video file is missing on the server")
            tg.send(f"{tag}Could not post: {job.get('title')}\n{job['message']}")
            return
        if not config.get("also_story", True):
            story = None
        self._start(
            job, state, tg, f"{tag}Publishing now: {job.get('title')} (usually 1-5 minutes)"
        )
        try:
            story_note = self._post_to_instagram(job, state, account, [video, cover, story], config)
            extra = f"\nStory: {story_note}" if story_note else ""
            extra += f"\nComment: {job['comment']}" if job.get("comment") else ""
            extra += f"\nNote: {job['note']}" if job.get("note") else ""
            tg.send(f"{tag}Posted: {job.get('title')}\n{job.get('permalink') or ''}{extra}")
        except Exception as exc:  # decide: try again later, or give up
            self._failed(
                job, exc, (InstagramError,), tg, f"{tag}Could not post: {job.get('title')}"
            )

    def _youtube(self, account: dict, config: dict):
        if self.youtube_factory:
            return self.youtube_factory(account, config)
        keys = config.get("youtube") or {}
        return YouTubeClient(
            keys.get("client_id", ""), keys.get("client_secret", ""), account["access_token"]
        )

    @staticmethod
    def _youtube_description(job: dict, state: dict) -> str:
        description = job.get("description", "")
        before = state["jobs"].get(job.get("after_job") or "") or {}
        previous_url = job.get("previous_url") or before.get("permalink")
        if previous_url and previous_url not in description:
            description = f"{description}\n\nPrevious part: {previous_url}".strip()
        return description

    @staticmethod
    def _thumbnail(client, video_id: str, cover: Path | None) -> str | None:
        if not cover:
            return None
        try:
            if client.set_thumbnail(video_id, cover):
                return "thumbnail set"
            return "thumbnail not set (verify the channel by phone)"
        except YouTubeError as exc:
            return f"thumbnail not set ({exc})"

    def publish_youtube(self, job_id, job, state, config, account, tg, tag) -> None:
        """Upload a long part to a YouTube channel (no tunnel, Story or comment)."""
        video, cover, _story = self._job_files(job_id, job)
        if not video.exists():
            job.update(status="failed", message="The video file is missing on the server")
            tg.send(f"{tag}Could not post on YouTube: {job.get('title')}\n{job['message']}")
            return
        self._start(job, state, tg, f"{tag}Uploading to YouTube now: {job.get('title')}")
        description = self._youtube_description(job, state)
        try:
            client = self._youtube(account, config)
            video_id = client.upload(
                video,
                job.get("yt_title") or job.get("title", ""),
                description,
                job.get("tags") or [],
                privacy=job.get("privacy", "private"),
                category_id=job.get("category_id", "24"),
                language=job.get("language", ""),
                sleep=self.sleep,
            )
            permalink = video_url(video_id)
            self._published(job, video_id, permalink)
            note = self._thumbnail(client, video_id, cover)
            if job.get("privacy", "private") != "public":
                note = (note + "; " if note else "") + f"uploaded as {job.get('privacy')}"
            extra = f"\n{note}" if note else ""
            tg.send(f"{tag}Posted on YouTube: {job.get('title')}\n{permalink}{extra}")
        except Exception as exc:
            failed = f"{tag}Could not post on YouTube: {job.get('title')}"
            self._failed(job, exc, (YouTubeError,), tg, failed)

    def _comment(self, client, job: dict, state: dict) -> str | None:
        """On the previous part: 'Part N is out now!' (text written by the laptop)."""
        text = job.get("comment_text")
        target = job.get("comment_on_media")
        before = state["jobs"].get(job.get("after_job") or "")
        if not target and before:
            target = before.get("media_id")
        if not text or not target:
            return None
        try:
            job["comment_id"] = client.comment(target, text)
            job["comment_on_media"] = target
            return "comment on the previous part: posted"
        except InstagramError as exc:
            return f"comment not posted ({exc})"

    def cleanup(self, state: dict, now: datetime) -> None:
        for job_id, job in state["jobs"].items():
            done = _time(job.get("published_at")) or _time(job.get("received_at"))
            if job.get("status") in FINISHED and done and now - done > KEEP_FILES:
                folder = self.folder / "files" / job_id
                if folder.exists():
                    for f in folder.iterdir():
                        f.unlink(missing_ok=True)
                    folder.rmdir()

    def run_once(self, now: datetime | None = None) -> list[str]:
        """One round. Returns the ids of jobs it tried to post."""
        now = now or now_utc()
        state = self.load_state()
        config = self.config()
        self.take_incoming(state)
        for job in state["jobs"].values():  # interrupted mid-way (server restart)
            if job.get("status") == "publishing":
                job["status"] = "pending"
        tried = []
        for job_id, job in self.due_jobs(state, now):
            reason = self.blocked_by(job, state)
            if reason:
                job.update(status="waiting", message=reason)
                continue
            account = (config.get("accounts") or {}).get(job.get("account", "")) or {}
            if config.get("paused") or account.get("paused"):
                continue
            limit = self.day_is_full(job, state, config, now)
            if limit:
                self.hold(job, now, limit)
                continue
            tried.append(job_id)
            self.publish(job_id, job, state, config)
            self.save(state)
        self.cleanup(state, now)
        self.save(state)
        return tried

    def forever(self) -> None:
        log.info("AutoReel cloud server started in %s", self.folder)
        while True:
            try:
                self.run_once()
            except Exception:  # never stop for one bad moment
                log.exception("Round failed; trying again shortly")
            self.sleep(CHECK_SECONDS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AutoReel cloud posting server")
    parser.add_argument("--dir", default="~/autoreel-relay")
    parser.add_argument("--once", action="store_true", help="one round, then stop")
    args = parser.parse_args(argv)
    folder = Path(args.dir).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(folder / "server.log"), logging.StreamHandler()],
    )
    server = RelayServer(folder)
    if args.once:
        print(server.run_once())
    else:
        server.forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
