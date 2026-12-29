"""Gemini's vectors for the test set, kept in the repository: the free tier allows 1,000 a day, and the texts rarely change."""
import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from app import ai
from app.config import EMBEDDING_MODEL, EMBEDDING_SIZE

FILE = Path(__file__).parent / "vectors.npz"


@contextmanager
def saved_vectors(file: Path = FILE) -> Iterator[None]:
    """Inside this, Gemini is only asked about texts it hasn't seen. What it did answer is saved even if a run stops."""
    known = dict(np.load(file)) if file.exists() else {}
    before, ask = len(known), ai.embed

    def embed(texts: list[str]) -> list[list[float]]:
        keys = [
            hashlib.sha256(f"{EMBEDDING_MODEL} {EMBEDDING_SIZE} {text}".encode()).hexdigest() for text in texts
        ]
        if new := {key: text for key, text in zip(keys, texts, strict=True) if key not in known}:
            # The database stores this precision, so a saved vector gives the same results as a fresh one.
            known.update(zip(new, np.array(ask(list(new.values())), dtype=np.float32), strict=True))
        return [known[key].tolist() for key in keys]

    ai.embed = embed
    try:
        yield
    finally:
        ai.embed = ask
        if len(known) > before:
            np.savez(file, **known)
            print(f"Gemini made {len(known) - before} new vectors. Commit {file.name} to reuse them.", flush=True)
