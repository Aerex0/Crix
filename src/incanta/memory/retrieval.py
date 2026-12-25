"""Lightweight BM25 retrieval for memory recall."""

from __future__ import annotations

import logging
import math
import re
from collections import Counter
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

