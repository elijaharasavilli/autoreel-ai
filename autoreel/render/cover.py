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

FONT_CANDIDATES = [
    "arialbd.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "Arial Bold.ttf",
]


def load_font(size: int) -> ImageFont.ImageFont:
    for name in FONT_CANDIDATES:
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


def draw_cover(image: Image.Image, text: str, label: str = "") -> Image.Image:
    """Dark gradient at the top, a small PART badge and big white text with an outline."""
    image = image.convert("RGB")
    width, height = image.size
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    shade = ImageDraw.Draw(overlay)
    fade_end = int(height * 0.50)
    for y in range(fade_end):
        alpha = int(210 * (1 - y / fade_end))
        shade.line([(0, y), (width, y)], fill=(0, 0, 0, alpha))
    image = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")

    draw = ImageDraw.Draw(image)
    margin = int(width * 0.08)
    y = int(height * 0.12)

    if label:
        badge_font = load_font(int(height * 0.028))
        pad = int(height * 0.012)
        text_w = draw.textlength(label.upper(), font=badge_font)
        box = (margin, y, margin + text_w + 2 * pad, y + badge_font.size + 2 * pad)
        draw.rounded_rectangle(box, radius=pad, fill=(124, 58, 237))  # brand purple
        draw.text((margin + pad, y + pad * 0.8), label.upper(), font=badge_font, fill="white")
        y = box[3] + int(height * 0.02)

    size = int(height * 0.062)
    font = load_font(size)
    lines = wrap_text(draw, text.upper(), font, width - 2 * margin)
    while len(lines) > 4 and size > int(height * 0.035):  # shrink long titles
        size = int(size * 0.88)
        font = load_font(size)
        lines = wrap_text(draw, text.upper(), font, width - 2 * margin)
    for line in lines[:4]:
        draw.text(
            (margin, y),
            line,
            font=font,
            fill="white",
            stroke_width=max(3, size // 14),
            stroke_fill="black",
        )
        y += int(size * 1.15)
    return image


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
        parts = session.query(Clip).filter_by(plan_id=clip.plan_id, kind="sequential").count()
        source = Path(video.stored_path)
        start, duration, part_number = clip.start, clip.duration, clip.part_number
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
    try:
        with Image.open(frame) as img:
            label = part_label(part_number, parts, rs)
            draw_cover(img, text, label).save(output, "JPEG", quality=90)
    finally:
        frame.unlink(missing_ok=True)
    return output
