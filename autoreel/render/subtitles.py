"""Build an ASS subtitle file: short captions with the spoken word highlighted.

ASS is the subtitle format FFmpeg (libass) burns into video. Sizes are in
pixels of the output video, because PlayResX/PlayResY match the output.
"""

from dataclasses import dataclass

from autoreel.render.settings import RenderSettings
from autoreel.transcription.schema import Word
from autoreel.transcription.sentences import SENTENCE_ENDINGS

MAX_WORDS_PER_CAPTION = 5
MAX_CAPTION_SECONDS = 2.5
MIN_EVENT_SECONDS = 0.05

# ASS colours are &HAABBGGRR (alpha, blue, green, red)
WHITE = "&H00FFFFFF"
BLACK = "&H00000000"
YELLOW = "&H0000FFFF"
SHADOW = "&H80000000"
BOX = "&H60000000"


@dataclass
class Caption:
    start: float
    end: float
    words: list[Word]


def escape(text: str) -> str:
    """ASS treats { } and backslashes as commands; neutralize them."""
    return (
        text.replace("\\", "\u29f5").replace("{", "(").replace("}", ")").replace("\n", " ").strip()
    )


def ass_time(seconds: float) -> str:
    cs = max(0, int(round(seconds * 100)))
    hours, rest = divmod(cs, 360000)
    minutes, rest = divmod(rest, 6000)
    secs, cs = divmod(rest, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def clip_words(words: list[Word], start: float, end: float) -> list[Word]:
    """Words inside the clip, with times moved so the clip starts at 0."""
    inside = [w for w in words if w.end > start + 0.02 and w.start < end - 0.02]
    return [
        w.model_copy(
            update={
                "start": max(w.start - start, 0.0),
                "end": min(w.end - start, end - start),
                "text": w.text.strip(),
            }
        )
        for w in inside
        if w.text.strip()
    ]


def group_captions(words: list[Word]) -> list[Caption]:
    captions: list[Caption] = []
    group: list[Word] = []
    for word in words:
        if group and (
            len(group) >= MAX_WORDS_PER_CAPTION
            or word.end - group[0].start > MAX_CAPTION_SECONDS
            or word.start - group[-1].end > 0.6
        ):
            captions.append(Caption(group[0].start, group[-1].end, group))
            group = []
        group.append(word)
        if word.text.endswith(SENTENCE_ENDINGS):
            captions.append(Caption(group[0].start, group[-1].end, group))
            group = []
    if group:
        captions.append(Caption(group[0].start, group[-1].end, group))

    # Close tiny gaps so captions do not flicker; never let them overlap.
    for current, following in zip(captions, captions[1:], strict=False):
        if following.start - current.end < 0.3:
            current.end = following.start
        current.end = min(current.end, following.start)
    return captions


def _style(name, rs, size, colours, border_style, outline, shadow, alignment, margin_v) -> str:
    primary, secondary, outline_colour, back = colours
    side = round(rs.width * 0.08)
    values = [
        name,
        rs.font,
        size,
        primary,
        secondary,
        outline_colour,
        back,
        -1,
        0,
        0,
        0,
        100,
        100,
        0,
        0,  # bold, italic, underline, strikeout, scale, spacing, angle
        border_style,
        outline,
        shadow,
        alignment,
        side,
        side,
        margin_v,
        1,
    ]
    return "Style: " + ",".join(str(v) for v in values)


def _styles(rs: RenderSettings) -> list[str]:
    h = rs.height
    size = round(h * 0.040)
    outline = max(2, round(h * 0.003))
    caption_margin = round(h * 0.30)  # above Instagram's bottom buttons and text
    hook_margin = round(h * 0.13)  # below the top bar

    fields = (
        "Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, "
        "Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"
    )
    if rs.theme == "boxed":  # white text on a dark see-through box
        caption = _style(
            "Caption", rs, size, (WHITE, WHITE, BOX, BOX), 3, outline * 3, 0, 2, caption_margin
        )
    else:  # bold and minimal: white text with a black outline
        caption = _style(
            "Caption",
            rs,
            size,
            (WHITE, WHITE, BLACK, SHADOW),
            1,
            outline,
            outline // 2,
            2,
            caption_margin,
        )
    hook = _style(
        "Hook",
        rs,
        round(h * 0.034),
        (BLACK, BLACK, WHITE, WHITE),
        3,
        round(h * 0.012),
        0,
        8,
        hook_margin,
    )
    cta = _style(  # end-of-clip "Follow for more", centred on screen
        "CTA",
        rs,
        round(h * 0.042),
        (BLACK, BLACK, WHITE, WHITE),
        3,
        round(h * 0.016),
        0,
        5,
        0,
    )
    return ["[V4+ Styles]", f"Format: {fields}", caption, hook, cta]


def _caption_events(caption: Caption, highlight: bool) -> list[tuple[float, float, str]]:
    plain = " ".join(escape(w.text) for w in caption.words)
    if not highlight:
        return [(caption.start, caption.end, plain)]
    events = []
    for i, word in enumerate(caption.words):
        start = caption.start if i == 0 else word.start
        end = caption.words[i + 1].start if i + 1 < len(caption.words) else caption.end
        if end - start < MIN_EVENT_SECONDS:
            continue
        parts = [
            f"{{\\1c{YELLOW}&}}{escape(w.text)}{{\\1c{WHITE}&}}" if k == i else escape(w.text)
            for k, w in enumerate(caption.words)
        ]
        events.append((start, end, " ".join(parts)))
    return events or [(caption.start, caption.end, plain)]


def build_ass(
    words: list[Word],
    clip_duration: float,
    rs: RenderSettings,
    hook: str = "",
    label: str = "",
) -> str | None:
    """Return the ASS file text, or None if there is nothing to show."""
    events: list[str] = []
    if rs.theme != "none":
        highlight = rs.theme in ("bold", "boxed")
        for caption in group_captions(words):
            for start, end, text in _caption_events(caption, highlight):
                events.append(
                    f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Caption,,0,0,0,,{text}"
                )

    top_text = " \u2022 ".join(escape(t) for t in (label, hook) if t)
    if rs.show_hook and top_text:
        hook_end = min(rs.hook_seconds, clip_duration)
        events.append(f"Dialogue: 1,{ass_time(0)},{ass_time(hook_end)},Hook,,0,0,0,,{top_text}")

    if rs.cta_text.strip() and clip_duration > rs.cta_seconds + 2:
        cta_start = clip_duration - rs.cta_seconds
        events.append(
            f"Dialogue: 2,{ass_time(cta_start)},{ass_time(clip_duration)},CTA,,0,0,0,,"
            f"{escape(rs.cta_text)}"
        )

    if not events:
        return None
    header = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {rs.width}",
        f"PlayResY: {rs.height}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
    ]
    body = [
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        *events,
    ]
    return "\n".join(header + _styles(rs) + body) + "\n"
