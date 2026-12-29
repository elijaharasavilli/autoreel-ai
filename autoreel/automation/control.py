"""Control AutoReel with buttons on Telegram: /menu.

Approvals (watch, approve, reject), the queue, and for every channel: videos a day, posting
times, story parts or best clips, approval by you or by itself, pause. Everything is saved at
once; the cloud server gets changes at the next check (every few minutes).
"""

import re
from dataclasses import dataclass
from datetime import time

from autoreel.automation.state import is_paused, load_state, update_state
from autoreel.automation.upload import Reply, answer_now, remove_waiting, waiting_card
from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.models import (
    Clip,
    ClipPlan,
    ClipStatus,
    PostStatus,
    ScheduledPost,
    Video,
    VideoOptions,
)
from autoreel.publish.account import (
    LANGUAGES,
    Account,
    account_for_video,
    get_account,
    list_accounts,
    post_account_keys,
    save_account,
)
from autoreel.publish.limits import posted_today
from autoreel.publish.scheduler import (
    ScheduleError,
    as_local,
    local_now,
    rearrange_waiting,
    schedule_clips,
)
from autoreel.series.service import get_series

HOME = ("◀ Menu", "m:home")
COMMANDS = [
    ("menu", "Buttons for everything"),
    ("approvals", "Watch and approve new parts"),
    ("settings", "Times, videos a day, pause for each channel"),
    ("waiting", "Videos waiting for your answer"),
    ("queue", "Posts coming up"),
    ("status", "Is everything running?"),
    ("postnow", "Post the next part now"),
    ("stats", "Views, likes and saves"),
    ("pause", "Stop everything"),
    ("resume", "Start again"),
    ("help", "All commands"),
]


@dataclass
class Answer:
    """What to do after a tap: show these messages, and maybe make a preview."""

    replies: list[Reply]
    preview: tuple[str, int] | None = None  # (video id, position of the part)


# ------------------------------------------------------------------ approvals
def _proposed(session, video_id: str) -> list[Clip]:
    plan = (
        session.query(ClipPlan)
        .filter_by(video_id=video_id)
        .order_by(ClipPlan.created_at.desc())
        .first()
    )
    clips = [c for c in plan.clips if c.status == ClipStatus.PROPOSED] if plan else []
    return sorted(clips, key=lambda c: (c.kind == "highlight", c.part_number or c.rank or 0))


def waiting_clips(video_id: str) -> list[Clip]:
    with session_scope() as session:
        clips = _proposed(session, video_id)
        session.expunge_all()
    return clips


def videos_to_approve(settings: Settings) -> list[tuple[str, int]]:
    """(video id, parts waiting for your yes), oldest first, without videos still being made."""
    busy = load_state(settings).get("pending_videos", {})
    found = []
    with session_scope() as session:
        for video in session.query(Video).order_by(Video.created_at).all():
            options = session.get(VideoOptions, video.id)
            if video.id in busy or (options and options.source_deleted):
                continue
            count = len(_proposed(session, video.id))
            if count:
                found.append((video.id, count))
    return found


def _video_name(video_id: str) -> str:
    series = get_series(video_id)
    if series:
        return series.name
    with session_scope() as session:
        video = session.get(Video, video_id)
        return video.original_filename if video else "Video"


def _what(clips: list[Clip]) -> str:
    return "best clip(s)" if clips and clips[0].kind == "highlight" else "part(s)"


def _clip_name(clip: Clip) -> str:
    title = re.sub(r"^part \d+:\s*", "", clip.title, flags=re.IGNORECASE)
    number = f"Part {clip.part_number}" if clip.kind == "sequential" else f"Clip {clip.rank}"
    return f"{number}: {title}"[:90]


def _length(clip: Clip) -> str:
    return f"{int(clip.duration // 60)}:{int(clip.duration % 60):02d}"


def approvals_card(settings: Settings) -> Reply:
    videos = videos_to_approve(settings)
    if not videos:
        return Reply("Nothing is waiting for your approval.", [[HOME]])
    rows = [[(f"{_video_name(vid)[:40]} ({count})", f"m:ap:{vid}")] for vid, count in videos[:20]]
    return Reply("Waiting for your approval. Tap one:", [*rows, [HOME]])


def approval_card(video_id: str, settings: Settings) -> Reply:
    clips = waiting_clips(video_id)
    if not clips:
        return approvals_card(settings)
    account = account_for_video(video_id, settings)
    lines = [
        f"{_video_name(video_id)}: {len(clips)} {_what(clips)} waiting for your yes",
        f"Channel: {account.name if account else 'not connected'}",
        "",
    ]
    for clip in clips[:8]:
        score = f", score {clip.engagement_score:.0f}" if clip.kind == "highlight" else ""
        lines.append(f"- {_clip_name(clip)} ({_length(clip)}{score})")
    if len(clips) > 8:
        lines.append(f"...and {len(clips) - 8} more")
    return Reply(
        "\n".join(lines),
        [
            [("▶ Watch", f"m:pv:{video_id}:0")],
            [("✅ Approve all", f"m:ok:{video_id}"), ("❌ Reject all", f"m:no:{video_id}")],
            [("◀ Approvals", "m:apps"), HOME],
        ],
    )


def preview_buttons(video_id: str, position: int) -> tuple[str, list[list[tuple[str, str]]]]:
    """Text and buttons under a preview."""
    clips = waiting_clips(video_id)
    if not clips:
        return "", [[HOME]]
    position = min(position, len(clips) - 1)
    clip = clips[position]
    move = []
    if position > 0:
        move.append(("◀ Before", f"m:pv:{video_id}:{position - 1}"))
    if position < len(clips) - 1:
        move.append(("Next ▶", f"m:pv:{video_id}:{position + 1}"))
    rows = [move] if move else []
    if clip.kind == "highlight":  # a story needs all its parts, best clips don't
        rows.append([("✖ Leave this clip out", f"m:sk:{clip.id}:{position}")])
    rows.append([("✅ Approve all", f"m:ok:{video_id}"), ("◀ Back", f"m:ap:{video_id}")])
    text = f"{_video_name(video_id)}\n{_clip_name(clip)} ({_length(clip)})\n"
    return text + "Quick preview: only the cut, without cover and frame.", rows


def approve(video_id: str, settings: Settings) -> Reply:
    """Approve every waiting part and give each one a free time."""
    with session_scope() as session:
        clips = _proposed(session, video_id)
        for clip in clips:
            clip.status = ClipStatus.APPROVED
        count, what = len(clips), _what(clips)
    if not count:
        return Reply("These were already approved or rejected.", [[HOME]])
    try:
        outcomes = schedule_clips(video_id, settings=settings)
    except ScheduleError as exc:
        return Reply(f"Approved {count} {what}, but not in the queue yet: {exc}", [[HOME]])
    times = sorted((o.when, o.title) for o in outcomes if o.post_id)
    text = f"✅ {_video_name(video_id)}: {count} {what} approved."
    if times:
        text += (
            f"\n{len(times)} in the queue.\nFirst: {times[0][0]:%a %d %b %H:%M}  {times[0][1]}"
            f"\nLast: {times[-1][0]:%a %d %b %H:%M}"
        )
    return Reply(text, [[("Queue", "m:q"), ("Approvals", "m:apps")], [HOME]])


def _set_rejected(clip_ids: list[str]) -> int:
    with session_scope() as session:
        clips = session.query(Clip).filter(Clip.id.in_(clip_ids)).all()
        clips = [c for c in clips if c.status == ClipStatus.PROPOSED]
        for clip in clips:
            clip.status = ClipStatus.REJECTED
        return len(clips)


# ------------------------------------------------------------------ queue
def _waiting_posts(account_key: str | None, settings: Settings) -> list[ScheduledPost]:
    keys = post_account_keys(settings)
    with session_scope() as session:
        posts = (
            session.query(ScheduledPost)
            .filter(ScheduledPost.status == PostStatus.SCHEDULED)
            .order_by(ScheduledPost.scheduled_at)
            .all()
        )
        session.expunge_all()
    return [p for p in posts if account_key is None or keys.get(p.video_id) == account_key]


def _failed_posts() -> list[str]:
    with session_scope() as session:
        rows = session.query(ScheduledPost).filter_by(status=PostStatus.FAILED).all()
        return [f"{p.title}: {(p.last_error or 'no reason saved')[:120]}" for p in rows]


def queue_card(settings: Settings) -> Reply:
    lines = []
    for account in list_accounts(settings):
        posts = _waiting_posts(account.key, settings)
        lines.append(f"{account.name}{' (paused)' if account.is_paused else ''}: {len(posts)}")
        lines += [f"- {as_local(p.scheduled_at):%a %d %b %H:%M}  {p.title}" for p in posts[:5]]
        lines.append("")
    return Reply("\n".join(lines).strip() or "Nothing scheduled.", [[HOME]])


def failed_card() -> Reply:
    failed = _failed_posts()
    if not failed:
        return Reply("No failed posts.", [[HOME]])
    text = "Could not be posted:\n" + "\n".join(f"- {line}" for line in failed[:10])
    return Reply(text, [[("🔁 Try all again", "m:retry")], [HOME]])


# ------------------------------------------------------------------ channels
def channels_card(settings: Settings) -> Reply:
    accounts = list_accounts(settings)
    if not accounts:
        return Reply("No channel is connected yet.", [[HOME]])
    rows = []
    for a in accounts:
        paused = "⏸ " if a.is_paused else ""
        rows.append([(f"{paused}{a.name}: {a.daily_max(settings)} a day", f"m:c:{a.key}")])
    return Reply("Tap a channel to change it:", [*rows, [HOME]])


def _numbers(chosen: int, highest: int, prefix: str, unit: str) -> list[tuple[str, str]]:
    return [
        (f"{'● ' if n == chosen else ''}{n}{unit}", f"{prefix}:{n}") for n in range(1, highest + 1)
    ]


def channel_card(key: str, settings: Settings, note: str = "") -> Reply:
    account = get_account(key, settings)
    if account is None:
        return channels_card(settings)
    limit, story = account.daily_max(settings), account.series_daily_max(settings)
    times = account.times(settings).replace(" ", "").replace(",", ", ")
    waiting = _waiting_posts(key, settings)
    ask = account.approval(settings) == "ask"
    clips = account.style == "clips"
    lines = [
        f"{account.name} ({LANGUAGES.get(account.language, account.language)})",
        f"Posting: {'PAUSED' if account.is_paused else 'on'}",
        f"Videos a day: at most {limit} ({posted_today(key, settings)} posted today)",
        f"From one story: at most {min(story, limit)} a day",
        f"Times: {times}",
        f"New videos become: {'best clips' if clips else 'story parts'}",
        f"Approval: {'I ask you first' if ask else 'by itself'}",
        f"Waiting: {len(waiting)}",
    ]
    if waiting:
        lines.append(f"Next: {as_local(waiting[0].scheduled_at):%a %d %b %H:%M}")
    if len(times.split(", ")) < limit:
        lines.append(f"Note: {limit} a day needs {limit} times. Now there are fewer.")
    if note:
        lines += ["", note]
    top = settings.publish_hard_max_per_day
    rows = [
        _numbers(limit, top, f"m:d:{key}", "/day"),
        _numbers(min(story, limit), limit, f"m:s:{key}", "/story"),
        [("⏰ Change times", f"m:t:{key}"), ("🔄 New times for waiting", f"m:n:{key}")],
        [("▶ Resume" if account.is_paused else "⏸ Pause", f"m:p:{key}"),
         ("Approve by itself" if ask else "Ask me first", f"m:a:{key}")],
    ]  # fmt: skip
    if not account.is_youtube:
        rows.append([("Make story parts" if clips else "Make best clips", f"m:y:{key}")])
    rows.append([("◀ Channels", "m:cs"), HOME])
    return Reply("\n".join(lines), rows)


def _change(key: str, settings: Settings, change) -> Account | None:
    account = get_account(key, settings)
    if account is not None:
        account.extra = dict(account.extra or {})
        change(account)
        save_account(account, settings)
    return account


APPLY = "Saved. To move the parts already waiting, tap 🔄 New times for waiting."


def _new_times(key: str, settings: Settings) -> str:
    results = rearrange_waiting(settings=settings, start_at=local_now(), only_account=key)
    if not results:
        return "No part is waiting on this channel."
    title, when = results[0]
    return f"{len(results)} part(s) got new times. Next: {title}, {when:%a %d %b %H:%M}."


def _toggle_pause(key: str, settings: Settings) -> str:
    account = get_account(key, settings)
    if account is None:
        return ""
    if account.is_paused:
        # Fresh times first: otherwise every part that was due meanwhile goes out in a row.
        note = _new_times(key, settings)
        _change(key, settings, lambda a: a.extra.pop("paused", None))
        return f"This channel posts again. {note}"
    _change(key, settings, lambda a: a.extra.update(paused=True))
    from autoreel.relay.handover import push_pause_state

    return "Paused. The other channels go on." + push_pause_state(settings)


def parse_clock_times(text: str) -> list[time]:
    """'18:00, 7.30 pm, 9pm' -> [18:00, 19:30, 21:00]. ValueError says what is wrong."""
    found = []
    for part in re.split(r"[,;\n]+", text):
        part = part.strip().lower()
        if not part:
            continue
        match = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?", part)
        if match is None or (match[2] is None and match[3] is None):
            raise ValueError(f"I don't understand '{part}'.")
        hour, minute = int(match[1]), int(match[2] or 0)
        if match[3]:
            if not 1 <= hour <= 12:
                raise ValueError(f"'{part}' is not a time.")
            hour = hour % 12 + (12 if match[3] == "pm" else 0)
        if hour > 23 or minute > 59:
            raise ValueError(f"'{part}' is not a time.")
        found.append(time(hour, minute))
    if not found:
        raise ValueError("No times found.")
    return sorted(set(found))


def _ask_times(key: str, settings: Settings) -> Reply:
    account = get_account(key, settings)
    if account is None:
        return channels_card(settings)
    update_state(settings, asking={"times": key})
    return Reply(
        f"{account.name} posts at {account.times(settings)}.\n"
        "Type the new times, for example: 18:00, 19:30, 21:00, 22:30\n"
        "(6 pm, 7.30 pm also works)",
        [[("✖ Keep the old times", f"m:c:{key}")]],
    )


def on_text(text: str, settings: Settings | None = None) -> list[Reply] | None:
    """The times you typed. None = this text is not for us."""
    settings = settings or get_settings()
    asking = load_state(settings).get("asking") or {}
    key = asking.get("times")
    if not key:
        return None
    if text.strip().startswith("/"):  # you moved on to something else
        update_state(settings, asking=None)
        return None
    try:
        times = parse_clock_times(text)
    except ValueError as exc:
        return [Reply(f"{exc} Write them like this: 18:00, 19:30, 21:00",
                      [[("✖ Keep the old times", f"m:c:{key}")]])]  # fmt: skip
    update_state(settings, asking=None)
    written = ",".join(f"{t:%H:%M}" for t in times)
    _change(key, settings, lambda a: setattr(a, "publish_times", written))
    return [channel_card(key, settings, APPLY)]


# ------------------------------------------------------------------ menu
def home_card(settings: Settings) -> Reply:
    approvals = len(videos_to_approve(settings))
    waiting = len(load_state(settings).get("drops", []))
    failed = len(_failed_posts())
    paused = is_paused(settings)
    lines = [f"AutoReel: {'PAUSED' if paused else 'running'}"]
    for a in list_accounts(settings):
        done, limit = posted_today(a.key, settings), a.daily_max(settings)
        state = " (paused)" if a.is_paused else ""
        lines.append(f"{a.name}: {done} of {limit} posted today{state}")

    def label(text: str, count: int) -> str:
        return f"{text} ({count})" if count else text

    return Reply(
        "\n".join(lines),
        [
            [(label("✅ Approvals", approvals), "m:apps"), ("📅 Queue", "m:q")],
            [("⚙ Channels and times", "m:cs"), (label("📥 Waiting", waiting), "m:w")],
            [(label("⚠ Failed", failed), "m:f"), ("📊 Stats", "m:st")],
            [("▶ Resume all" if paused else "⏸ Pause all", "m:all")],
        ],
    )


def command(text: str, settings: Settings) -> list[Reply] | None:
    """The commands that answer with buttons. None = a normal command."""
    word = text.strip().split()[0].split("@")[0].lower() if text.strip() else ""
    cards = {
        "/start": home_card,
        "/menu": home_card,
        "/approvals": approvals_card,
        "/settings": channels_card,
        "/channels": channels_card,
        "/waiting": waiting_card,
    }
    return [cards[word](settings)] if word in cards else None


def _pause_all(settings: Settings) -> list[Reply]:
    from autoreel.relay.handover import push_pause_state

    update_state(settings, paused=not is_paused(settings))
    push_pause_state(settings)
    return [home_card(settings)]


def _retry(settings: Settings) -> list[Reply]:
    from autoreel.publish.queue_fix import retry_failed

    titles = retry_failed()
    text = f"Trying again ({len(titles)}):\n" + "\n".join(f"- {t}" for t in titles[:15])
    return [Reply(text if titles else "No failed posts.", [[HOME]])]


def _stats(settings: Settings) -> list[Reply]:
    from autoreel.automation.bot_commands import stats_text

    return [Reply(stats_text(), [[HOME]])]


def _tap_general(action: str, settings: Settings) -> list[Reply] | None:
    if action == "wall":
        ask = "Remove every waiting video from this list? Files on the laptop are not touched."
        return [Reply(ask, [[("Yes, remove all", "m:wallyes"), ("No", "m:w")]])]
    if action == "wallyes":
        remove_waiting(None, settings)
        return [waiting_card(settings)]
    simple = {
        "home": lambda s: [home_card(s)],
        "apps": lambda s: [approvals_card(s)],
        "q": lambda s: [queue_card(s)],
        "cs": lambda s: [channels_card(s)],
        "w": lambda s: [waiting_card(s)],
        "f": lambda s: [failed_card()],
        "retry": _retry,
        "st": _stats,
        "all": _pause_all,
    }
    return simple[action](settings) if action in simple else None


def _tap_approval(action: str, target: str, value: str, settings: Settings) -> Answer | None:
    if action == "ap":
        return Answer([approval_card(target, settings)])
    if action == "ok":
        return Answer([approve(target, settings)])
    if action == "no":
        ask = f"Reject every waiting part of {_video_name(target)}? They will not be posted."
        rows = [[("Yes, reject", f"m:noyes:{target}"), ("No", f"m:ap:{target}")]]
        return Answer([Reply(ask, rows)])
    if action == "noyes":
        count = _set_rejected([c.id for c in waiting_clips(target)])
        text = f"Rejected {count}. Changed your mind? Approve them in the dashboard."
        return Answer([Reply(text, [[("Approvals", "m:apps"), HOME]])])
    if action == "pv":
        return Answer([], preview=(target, int(value or 0)))
    if action == "sk":
        with session_scope() as session:
            clip = session.get(Clip, target)
            video_id = clip.video_id if clip else ""
        _set_rejected([target])
        left = len(waiting_clips(video_id)) if video_id else 0
        if not left:
            return Answer([approvals_card(settings)])
        return Answer([], preview=(video_id, min(int(value or 0), left - 1)))
    return None


def _tap_channel(action: str, key: str, value: str, settings: Settings) -> list[Reply] | None:
    note = ""
    top = settings.publish_hard_max_per_day
    if action == "d" and value.isdigit():
        number = max(1, min(int(value), top))
        _change(key, settings, lambda a: setattr(a, "max_per_day", number))
        note = APPLY
    elif action == "s" and value.isdigit():
        number = max(1, min(int(value), top))
        _change(key, settings, lambda a: setattr(a, "per_series_per_day", number))
        note = APPLY
    elif action == "t":
        return [_ask_times(key, settings)]
    elif action == "n":
        note = _new_times(key, settings)
    elif action == "p":
        note = _toggle_pause(key, settings)
    elif action == "a":
        account = get_account(key, settings)
        new = "auto" if account and account.approval(settings) == "ask" else "ask"
        _change(key, settings, lambda a: a.extra.update(approval=new))
        note = "Saved. It counts for videos you add from now on."
    elif action == "y":
        account = get_account(key, settings)
        new = "clips" if account and account.style == "story" else "story"
        _change(key, settings, lambda a: a.extra.update(style=new))
        note = "Saved. It counts for videos you add from now on."
    elif action != "c":
        return None
    return [channel_card(key, settings, note)]


def on_button(data: str, settings: Settings | None = None) -> Answer:
    """A tapped menu button: 'm:<action>:<target>:<value>'."""
    settings = settings or get_settings()
    if load_state(settings).get("asking"):
        update_state(settings, asking=None)  # any tap ends "type the new times"
    _, action, target, value, *_ = [*data.split(":"), "", "", ""]
    if action == "wq":
        return Answer(answer_now(target, settings))
    if action == "wx":
        remove_waiting(target, settings)
        return Answer([waiting_card(settings)])
    answer = _tap_approval(action, target, value, settings)
    if answer is not None:
        return answer
    replies = _tap_general(action, settings) or _tap_channel(action, target, value, settings)
    return Answer(replies or [home_card(settings)])


__all__ = ["COMMANDS", "Answer", "approval_card", "command", "home_card", "on_button", "on_text"]
