"""Everything that controls how a clip looks."""

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, Field

from autoreel.config import Settings, get_settings

Layout = Literal["blur", "crop", "fit"]
Theme = Literal["bold", "boxed", "minimal", "none"]
PartLabels = Literal["auto", "always", "never"]

# Bump this when the look of rendered clips changes, so old files are re-made.
RENDER_VERSION = 2


class RenderSettings(BaseModel):
    width: int = Field(1080, ge=144, le=4096)
    height: int = Field(1920, ge=256, le=4096)
    fps: int = Field(30, ge=10, le=60)
    crf: int = Field(21, ge=0, le=51)
    preset: str = "veryfast"
    layout: Layout = "blur"  # blur = blurred copy fills the empty space
    theme: Theme = "bold"
    font: str = "Arial"
    show_hook: bool = True  # hook text at the top for the first seconds
    hook_seconds: float = 3.5
    fades: bool = True
    cta_text: str = "Follow for more"  # end-of-clip call to action; empty = off
    cta_seconds: float = 2.5
    # auto: no label on Part 1, "Part 2"... on later parts, none if the series is long
    part_labels: PartLabels = "auto"
    max_labelled_parts: int = 5
    normalize_audio: bool = True  # even loudness (-14 LUFS, common for social apps)

    def fingerprint(self, *extra: object) -> str:
        """Short id of these settings plus the clip, to skip identical re-renders."""
        payload = json.dumps([RENDER_VERSION, self.model_dump(), *map(str, extra)], sort_keys=True)
        # a cache key, not security: same value as before, so no clip is rendered again
        digest = hashlib.sha1(payload.encode("utf-8"), usedforsecurity=False)
        return digest.hexdigest()[:12]


def settings_from_config(settings: Settings | None = None, **overrides) -> RenderSettings:
    s = settings or get_settings()
    values = {
        "width": s.render_width,
        "height": s.render_height,
        "fps": s.render_fps,
        "crf": s.render_crf,
        "preset": s.render_preset,
        "layout": s.render_layout,
        "theme": s.subtitle_theme,
        "font": s.subtitle_font,
        "cta_text": s.render_cta_text,
        "part_labels": s.render_part_labels,
    }
    values.update({k: v for k, v in overrides.items() if v is not None})
    return RenderSettings(**values)


def part_label(part_number: int | None, total_parts: int, rs: RenderSettings) -> str:
    """Decide the 'Part N' text shown at the top of a sequential clip."""
    if part_number is None or rs.part_labels == "never" or total_parts < 2:
        return ""
    if rs.part_labels == "always":
        return f"Part {part_number}"
    if total_parts > rs.max_labelled_parts or part_number == 1:
        return ""
    return f"Part {part_number}"
