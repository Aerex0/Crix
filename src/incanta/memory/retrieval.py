"""Lightweight retrieval: BM25 (always) + optional embeddings (hybrid).

Embeddings use any OpenAI-compatible ``/embeddings`` endpoint, configured with
``[memory.embeddings]`` (model, base_url, api_key_env). Vectors are cached in
``<data_dir>/memory/.embeddings.json`` keyed by text hash.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
from collections import Counter
from pathlib import Path
from typing import Sequence

log = logging.getLogger("incanta.memory")

STOPWORDS = set(
    "a an the and or but if of to in on at for with by from is are was were be been am i me my you your "
    "it its this that these those what which who whom do does did have has had not no so as about into "
    "than then there their they them we our us he she his her can could would should will just please "
    "incanta remember recall".split()
)


def tokenize(text: str) -> list[str]:
    toks = re.findall(r"[a-z0-9][a-z0-9_\-']*", text.lower())
    out = []
    for t in toks:
        t = t.strip("'-")
        if len(t) < 2 or t in STOPWORDS:
            continue
        # tiny stemmer: plural / -ing / -ed
        if len(t) > 5 and t.endswith("ing"):
            t = t[:-3]
        elif len(t) > 4 and t.endswith("ed"):
            t = t[:-2]
        elif len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        out.append(t)
    return out


class BM25:
    def __init__(self, docs: Sequence[str], k1: float = 1.5, b: float = 0.75) -> None:
        self.docs = list(docs)
        self.toks = [tokenize(d) for d in self.docs]
        self.k1, self.b = k1, b
        self.avgdl = (sum(len(t) for t in self.toks) / len(self.toks)) if self.toks else 0.0
        df: Counter[str] = Counter()
        for t in self.toks:
            df.update(set(t))
        n = len(self.toks)
        self.idf = {term: math.log(1 + (n - f + 0.5) / (f + 0.5)) for term, f in df.items()}
        self.tf = [Counter(t) for t in self.toks]

    def scores(self, query: str) -> list[float]:
        q = tokenize(query)
        out = []
        for i, tf in enumerate(self.tf):
            dl = len(self.toks[i]) or 1
            s = 0.0
            for term in q:
                f = tf.get(term)
                if not f:
                    continue
                s += self.idf.get(term, 0.0) * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * dl / (self.avgdl or 1)))
            out.append(s)
        return out

    def top(self, query: str, k: int = 5, min_score: float = 0.0) -> list[tuple[int, float]]:
        scored = [(i, s) for i, s in enumerate(self.scores(query)) if s > min_score]
        scored.sort(key=lambda x: -x[1])
        return scored[:k]


# ---------------------------------------------------------------------------
# Optional embeddings
# ---------------------------------------------------------------------------


def embeddings_enabled() -> bool:
    from incanta.config import get_config

    return bool(get_config().get("memory.embeddings.model", ""))


class EmbeddingIndex:
    def __init__(self, cache_path: Path) -> None:
        from incanta.config import get_config

        cfg = get_config()
        self.model = cfg.get("memory.embeddings.model", "")
        self.base_url = cfg.get("memory.embeddings.base_url", "") or "http://localhost:11434/v1"
        key_env = cfg.get("memory.embeddings.api_key_env", "")
        self.api_key = (os.environ.get(key_env, "") if key_env else "") or "not-needed"
        self.cache_path = cache_path
        try:
            self.cache: dict[str, list[float]] = json.loads(cache_path.read_text())
        except Exception:  # noqa: BLE001
            self.cache = {}

    @staticmethod
    def _key(text: str) -> str:
        return hashlib.sha1(text.encode()).hexdigest()[:16]

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        import httpx

        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(
                self.base_url.rstrip("/") + "/embeddings",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={"model": self.model, "input": texts},
            )
            r.raise_for_status()
            data = r.json()["data"]
            return [d["embedding"] for d in sorted(data, key=lambda d: d.get("index", 0))]

    async def vectors(self, texts: list[str]) -> list[list[float]]:
        missing = [t for t in texts if self._key(t) not in self.cache]
        for i in range(0, len(missing), 64):
            batch = missing[i : i + 64]
            for t, v in zip(batch, await self._embed(batch)):
                self.cache[self._key(t)] = v
        if missing:
            try:
                self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                self.cache_path.write_text(json.dumps(self.cache))
            except OSError:
                pass
        return [self.cache[self._key(t)] for t in texts]

    async def scores(self, query: str, docs: list[str]) -> list[float]:
        qv = (await self._embed([query]))[0]
        dvs = await self.vectors(docs)
        return [_cos(qv, d) for d in dvs]


def _cos(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)
