"""Save transcripts as JSON, TXT, SRT and VTT."""

from pathlib import Path

from autoreel.transcription.schema import Transcript

MAX_CAPTION_CHARS = 84  # about two short lines on a phone
MAX_CAPTION_SECONDS = 7.0


def format_timestamp(seconds: float, separator: str = ",") -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    hours, rest = divmod(total_ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, ms = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}{separator}{ms:03d}"


def caption_cues(transcript: Transcript) -> list[tuple[float, float, str]]:
    """Split sentences into short, readable captions that never overlap."""
    cues: list[tuple[float, float, str]] = []
    for sentence in transcript.sentences:
        group = []
        for word in sentence.words:
            if group:
                text = "".join(w.text for w in group + [word]).strip()
                if len(text) > MAX_CAPTION_CHARS or word.end - group[0].start > MAX_CAPTION_SECONDS:
                    cues.append((group[0].start, group[-1].end, "".join(w.text for w in group)))
                    group = []
            group.append(word)
        if group:
            cues.append((group[0].start, group[-1].end, "".join(w.text for w in group)))
        elif not sentence.words:
            cues.append((sentence.start, sentence.end, sentence.text))

    fixed: list[tuple[float, float, str]] = []
    for i, (start, end, text) in enumerate(cues):
        if i + 1 < len(cues):
            end = min(end, cues[i + 1][0])
        fixed.append((start, max(end, start + 0.1), " ".join(text.split())))
    return fixed


def to_srt(transcript: Transcript) -> str:
    blocks = [
        f"{i}\n{format_timestamp(start)} --> {format_timestamp(end)}\n{text}\n"
        for i, (start, end, text) in enumerate(caption_cues(transcript), 1)
    ]
    return "\n".join(blocks)


def to_vtt(transcript: Transcript) -> str:
    blocks = [
        f"{format_timestamp(start, '.')} --> {format_timestamp(end, '.')}\n{text}\n"
        for start, end, text in caption_cues(transcript)
    ]
    return "WEBVTT\n\n" + "\n".join(blocks)


def to_txt(transcript: Transcript) -> str:
    lines = [f"[{format_timestamp(s.start)[:8]}] {s.text}" for s in transcript.sentences]
    return "\n".join(lines) + "\n"


def _write(path: Path, text: str) -> None:
    partial = path.with_name(path.name + ".partial")
    partial.write_text(text, encoding="utf-8")
    partial.replace(path)


def write_all(transcript: Transcript, folder: Path) -> dict[str, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    files = {
        "json": folder / "transcript.json",
        "txt": folder / "transcript.txt",
        "srt": folder / "transcript.srt",
        "vtt": folder / "transcript.vtt",
    }
    _write(files["json"], transcript.model_dump_json(indent=2))
    _write(files["txt"], to_txt(transcript))
    _write(files["srt"], to_srt(transcript))
    _write(files["vtt"], to_vtt(transcript))
    return files
