"""Make a cover image (thumbnail) for each clip: a real frame plus big, readable text.

Without a cover, Instagram may show the first frame, which is black because
clips fade in. The cover is a 1080x1920 JPEG built from a frame ~25% into the clip.
"""

import re
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.media.tools import MediaError, find_tool, run_tool, short_error
from autoreel.models import Clip, PostMetadata, Render, Video
from autoreel.render.ffmpeg_render import video_filters
from autoreel.render.settings import RenderSettings, part_label, settings_from_config
from autoreel.series.service import get_series

FONT_CANDIDATES = [
    "arialbd.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "Arial Bold.ttf",
]


# Fonts with Telugu and Devanagari letters (Windows has Nirmala UI built in)
INDIC_FONT_CANDIDATES = [
    "C:/Windows/Fonts/NirmalaB.ttf",
    "NirmalaB.ttf",
    "C:/Windows/Fonts/Nirmala.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansTelugu-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf",
]


def needs_indic_font(text: str) -> bool:
    return any("\u0900" <= ch <= "\u0d7f" for ch in text)  # Devanagari ... Malayalam blocks


def load_font(size: int, text: str = "") -> ImageFont.ImageFont:
    names = (INDIC_FONT_CANDIDATES if needs_indic_font(text) else []) + FONT_CANDIDATES
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: float) -> list[str]:
    lines, current = [], ""
    for word in text.split():
        trial = f"{current} {word}".strip()
        if draw.textlength(trial, font=font) <= max_width or not current:
            current = trial
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def cover_path_for(video_output: Path) -> Path:
    return Path(video_output).with_suffix(".jpg")


def extract_frame(source: Path, at_seconds: float, rs: RenderSettings, output: Path) -> None:
    """One vertical frame with the same layout as the clip, but no subtitles or fades."""
    plain = rs.model_copy(update={"fades": False})
    graph = video_filters(plain, 10.0, with_subtitles=False)
    try:
        result = run_tool(
            [
                find_tool("ffmpeg"),
                "-y",
                "-v",
                "error",
                "-ss",
                f"{at_seconds:.3f}",
                "-i",
                str(source),
                "-filter_complex",
                graph,
                "-map",
                "[v]",
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(output),
            ],
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaError("Taking a frame for the cover took too long") from exc
    if result.returncode != 0 or not output.exists():
        raise MediaError(f"Could not take a frame for the cover: {short_error(result.stderr)}")


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    color = color.lstrip("#")
    try:
        return tuple(int(color[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError:
        return (124, 58, 237)


def _shade_and_bars(image: Image.Image, rgb: tuple) -> Image.Image:
    """A soft dark band in the middle (so white text is always readable) and colour bars."""
    width, height = image.size
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    shade = ImageDraw.Draw(overlay)
    top, bottom = int(height * 0.30), int(height * 0.70)
    for y in range(top, bottom):
        middle = (top + bottom) / 2
        strength = 1 - abs(y - middle) / ((bottom - top) / 2)
        shade.line([(0, y), (width, y)], fill=(0, 0, 0, int(150 * strength)))
    # colored bars at the very top and bottom (series color)
    bar = int(height * 0.025)
    shade.rectangle([0, 0, width, bar], fill=(*rgb, 255))
    shade.rectangle([0, height - bar, width, height], fill=(*rgb, 255))
    return Image.alpha_composite(image.convert("RGBA"), overlay)


def _title_lines(draw, text: str, width: int, height: int) -> tuple[list[str], object, int]:
    """At most 3 lines, with the font made smaller for long names. Returns (lines, font, size)."""
    margin = int(width * 0.08)
    size = int(height * 0.066)
    font = load_font(size, text)
    lines = wrap_text(draw, text.upper(), font, width - 2 * margin)
    while len(lines) > 3 and size > int(height * 0.035):  # shrink long names
        size = int(size * 0.88)
        font = load_font(size, text)
        lines = wrap_text(draw, text.upper(), font, width - 2 * margin)
    return lines[:3], font, size


def _badge(draw, label: str, y: int, size: tuple, rgb: tuple) -> None:
    """The rounded "PART 3" badge, centred at height y."""
    width, height = size
    badge_font = load_font(int(height * 0.040))
    pad = int(height * 0.014)
    badge_h = badge_font.size + 2 * pad
    text_w = draw.textlength(label.upper(), font=badge_font)
    x0 = (width - text_w) / 2 - pad * 1.6
    box = (x0, y, x0 + text_w + pad * 3.2, y + badge_h)
    draw.rounded_rectangle(box, radius=badge_h // 2, fill=(*rgb, 255))
    draw.text(
        (width / 2, y + badge_h / 2),
        label.upper(),
        font=badge_font,
        fill="white",
        anchor="mm",
        stroke_width=2,
        stroke_fill=(0, 0, 0),
    )


def draw_cover(
    image: Image.Image, text: str, label: str = "", color: str = "#7C3AED"
) -> Image.Image:
    """A frame from the clip with a bright, centred title block.

    The block sits in the middle of the picture because Instagram's profile grid
    only shows the centre (3:4) of a vertical cover. `label` is the badge, e.g. "PART 3".
    """
    image = image.convert("RGB")
    width, height = image.size
    rgb = _hex_to_rgb(color)
    image = _shade_and_bars(image, rgb)
    draw = ImageDraw.Draw(image)
    lines, font, size = _title_lines(draw, text, width, height)
    line_h = int(size * 1.15)

    badge_h = load_font(int(height * 0.040)).size + 2 * int(height * 0.014) if label else 0
    block_h = badge_h + (int(height * 0.02) if label else 0) + line_h * len(lines)
    y = int(height * 0.50 - block_h / 2)
    if label:
        _badge(draw, label, y, (width, height), rgb)
        y += badge_h + int(height * 0.02)
    for line in lines:
        draw.text(
            (width / 2, y),
            line,
            font=font,
            fill="white",
            anchor="ma",
            stroke_width=max(3, size // 12),
            stroke_fill=(0, 0, 0),
        )
        y += line_h
    return image.convert("RGB")


def cover_text_for(clip: Clip, post: PostMetadata | None) -> str:
    """Your cover text if set, otherwise the title. 'Part N:' is shown as a badge instead."""
    text = post.thumbnail_text.strip() if post and post.thumbnail_text.strip() else clip.title
    text = re.sub(r"^part \d+:\s*", "", text, flags=re.IGNORECASE).strip()
    return text or clip.hook


def make_cover(
    clip_id: str,
    output: Path | None = None,
    settings: Settings | None = None,
    rs: RenderSettings | None = None,
) -> Path:
    """Create (or refresh) the cover image for a clip and return its path."""
    settings = settings or get_settings()
    with session_scope() as session:
        clip = session.get(Clip, clip_id)
        if clip is None:
            raise MediaError(f"No clip {clip_id}")
        video = session.get(Video, clip.video_id)
        render = (
            session.query(Render)
            .filter_by(clip_id=clip_id, status="done")
            .order_by(Render.created_at.desc())
            .first()
        )
        post = session.query(PostMetadata).filter_by(clip_id=clip_id).first()
        from autoreel.series.service import chain_total_parts

        parts = chain_total_parts(session, clip)
        source = Path(video.stored_path)
        start, duration, part_number = clip.start, clip.duration, clip.part_number
        video_id = clip.video_id
        text = cover_text_for(clip, post)
        if rs is None:  # use the same look as the rendered clip
            saved = render.settings if render and render.settings else None
            rs = RenderSettings(**saved) if saved else settings_from_config(settings)
        if output is None:
            if render:
                output = cover_path_for(Path(render.output_path))
            else:
                output = settings.outputs_dir / clip.video_id / f"cover_{clip_id[:6]}.jpg"

    output.parent.mkdir(parents=True, exist_ok=True)
    frame = output.with_name(output.stem + ".frame.jpg")
    at = start + min(max(duration * 0.25, 1.0), max(duration - 0.5, 0.0))
    extract_frame(source, at, rs, frame)
    series = get_series(video_id)
    try:
        with Image.open(frame) as img:
            if series and part_number:  # "SAND FALLING" with a "PART 3" badge
                cover = draw_cover(img, series.name, f"Part {part_number}", series.color)
            else:
                cover = draw_cover(img, text, part_label(part_number, parts, rs))
            cover.save(output, "JPEG", quality=90)
    finally:
        frame.unlink(missing_ok=True)
    return output
