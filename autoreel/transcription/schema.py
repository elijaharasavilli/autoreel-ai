"""Data shapes for transcripts. Every time value is in seconds from the video start."""

from datetime import datetime

from pydantic import BaseModel


class Word(BaseModel):
    start: float
    end: float
    text: str  # may start with a space, exactly as the model wrote it
    probability: float = 1.0


class Segment(BaseModel):
    id: int
    start: float
    end: float
    text: str
    words: list[Word] = []
    avg_logprob: float = 0.0
    no_speech_prob: float = 0.0


class Sentence(BaseModel):
    id: int
    start: float
    end: float
    text: str
    words: list[Word] = []

    @property
    def duration(self) -> float:
        return self.end - self.start


class Transcript(BaseModel):
    video_id: str
    language: str
    language_probability: float
    model: str
    duration: float
    created_at: datetime
    processing_seconds: float = 0.0
    segments: list[Segment]
    sentences: list[Sentence]

    @property
    def text(self) -> str:
        return " ".join(s.text for s in self.sentences)

    @property
    def word_count(self) -> int:
        return sum(len(s.words) for s in self.sentences)
