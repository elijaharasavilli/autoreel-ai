"""Sentence vectors for measuring how related sentences are.

Best: an Ollama embedding model (nomic-embed-text, about 275 MB).
Fallback: TF-IDF word statistics, which needs nothing extra.
"""

import logging
import math
import re
from collections import Counter

import numpy as np

from autoreel.config import Settings, get_settings
from autoreel.llm.ollama import LLMError, OllamaClient

log = logging.getLogger(__name__)

STOPWORDS = set(
    """a an the and or but if so of to in on at by for with from as is are was were be been
    being am i you he she it we they me him her us them my your his its our their this that
    these those there here what which who whom whose when where why how not no yes do does did
    doing have has had having will would can could should shall may might must just very too
    also than then into out up down over under again once about all any both each few more
    most other some such only own same s t don now like get got go going know think really
    um uh okay ok yeah right well oh let lets let's""".split()
)
_WORD = re.compile(r"\w+", re.UNICODE)


def _stem(word: str) -> str:
    """Very light English stemming so 'cooked', 'cooking' and 'cook' match."""
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def keywords(text: str) -> list[str]:
    """Readable content words (not stemmed), for topic labels."""
    return [w for w in _WORD.findall(text.lower()) if w not in STOPWORDS and len(w) > 2]


def tokenize(text: str) -> list[str]:
    return [_stem(w) for w in _WORD.findall(text.lower()) if w not in STOPWORDS and len(w) > 1]


def _normalize(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return matrix / norms


class TfidfEmbedder:
    name = "tfidf"

    def embed(self, texts: list[str]) -> np.ndarray:
        docs = [tokenize(t) for t in texts]
        doc_freq = Counter(word for doc in docs for word in set(doc))
        vocab = {word: i for i, word in enumerate(sorted(doc_freq))}
        matrix = np.zeros((len(texts), max(len(vocab), 1)), dtype=np.float32)
        total = len(texts)
        for row, doc in enumerate(docs):
            for word, count in Counter(doc).items():
                # Softened IDF: rare words count a bit more, but topic words that
                # repeat across a section must still link those sentences together.
                idf = math.sqrt(math.log((1 + total) / (1 + doc_freq[word])) + 1.0)
                matrix[row, vocab[word]] = (1 + math.log(count)) * idf
        return _normalize(matrix)


class OllamaEmbedder:
    def __init__(self, client: OllamaClient, model: str) -> None:
        self.client = client
        self.model = model
        self.name = f"ollama/{model}"

    def embed(self, texts: list[str], batch_size: int = 32) -> np.ndarray:
        vectors: list[list[float]] = []
        for i in range(0, len(texts), batch_size):
            vectors.extend(self.client.embed(texts[i : i + batch_size], self.model))
        return _normalize(np.asarray(vectors, dtype=np.float32))


def get_embedder(settings: Settings | None = None):
    settings = settings or get_settings()
    client = OllamaClient(settings)
    if client.has_model(settings.embedding_model):
        return OllamaEmbedder(client, settings.embedding_model)
    log.info("Embedding model not found in Ollama; using TF-IDF fallback")
    return TfidfEmbedder()


def safe_embed(embedder, texts: list[str]) -> tuple[np.ndarray, str]:
    """Embed with the chosen backend; fall back to TF-IDF if Ollama fails mid-way."""
    try:
        return embedder.embed(texts), embedder.name
    except LLMError as exc:
        log.warning("Embedding failed (%s); using TF-IDF fallback", exc)
        fallback = TfidfEmbedder()
        return fallback.embed(texts), fallback.name
