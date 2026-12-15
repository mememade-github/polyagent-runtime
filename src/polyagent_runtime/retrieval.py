"""Rank permitted, current document spans without an external index."""

import math
import re
import unicodedata
from collections import Counter
from typing import Literal

from pydantic import Field, field_validator

from . import authorization
from . import workspace as ws


class Search(authorization.Record):
    text: str = Field(min_length=1, max_length=256)
    method: Literal["keyword", "vector", "hybrid"] = "hybrid"
    related: bool = False
    rerank: bool = False

    @field_validator("text")
    @classmethod
    def searchable(cls, value):
        if not _terms(_normalize(value)) or ws.SECRET.search(value) or "\0" in value:
            raise ValueError("invalid_search")
        return value


def _normalize(text):
    return unicodedata.normalize("NFKC", " ".join(text.split())).casefold()


def _terms(text):
    return Counter(re.findall(r"\w+", text))


def _vector(text, width=2):
    # Binary character bigrams prevent repeated boilerplate in a passage
    # from dominating its similarity to a short search phrase.
    return {text[i : i + width] for i in range(len(text) - width + 1)}


def _cosine(left, right):
    return len(left & right) / math.sqrt(len(left) * len(right)) if left and right else 0.0


def _spans(documents):
    for path, row in documents.items():
        value = row["content"]
        for start in range(0, len(value), 256):
            end = min(len(value), start + 320)
            yield (path, start, end), _normalize(value[start:end])
            if end == len(value):
                break


def _rank(scores):
    return {key: rank for rank, key in enumerate(sorted(scores, key=lambda k: (-scores[k], k)), 1)}


def rank(documents, query, catalog, limit):
    """Build a fresh access-scoped corpus. Only return references to the caller."""
    if not documents:
        return []
    phrase = _normalize(query.text)
    terms = _terms(phrase)
    width = min(2, len(phrase))
    needle = _vector(phrase, width)
    frequencies = Counter()
    length = count = 0
    if query.method != "vector":
        for _, value in _spans(documents):
            words = _terms(value)
            frequencies.update(sorted(terms.keys() & words.keys()))
            length += words.total()
            count += 1
    weights = {w: math.log1p((count - n + 0.5) / (n + 0.5)) for w, n in frequencies.items()}
    lexical = {}
    vector = {}
    relevance = {}
    for key, value in _spans(documents):
        if not value:
            continue
        words = _terms(value)
        if weights:
            norm = 1.5 * (0.25 + 0.75 * words.total() * count / length)
            score = sum(
                weight * 2.5 * words[w] / (words[w] + norm) for w, weight in weights.items()
            )
            if score:
                lexical[key] = score
        if query.method != "keyword":
            features = _vector(value, width)
            # One incidental pair in a long query should not surface an
            # unrelated document or displace an explicit relation.
            if 2 * len(needle & features) >= len(needle):
                vector[key] = _cosine(needle, features)
        if key in lexical or key in vector:
            relevance[key] = (
                (phrase in value, len(terms.keys() & words.keys())) if query.rerank else ()
            )
    # Fuse ranks rather than mixing incompatible score scales. Never assign
    # a position to a zero match. Keep one leading passage per document.
    a, b = _rank(lexical), _rank(vector)
    scores = {key: sum(1 / (60 + r[key]) for r in (a, b) if key in r) for key in relevance}
    ordered = sorted(relevance, key=lambda k: (*tuple(-x for x in relevance[k]), -scores[k], k))
    selected = {}

    def add(path, start, end, via):
        row = documents[path]
        selected[path] = {
            "path": path,
            "version": row["version"],
            "start": start,
            "end": end,
            "number": len(selected) + 1,
            "keyword_rank": a.get((path, start, end)),
            "vector_rank": b.get((path, start, end)),
            "via": via,
        }

    for path, start, end in ordered:
        if path not in selected:
            add(path, start, end, None)
        if len(selected) == limit:
            break
    if query.related:
        # Only one hop from an actual hit. Never cross the authorized set.
        for seed in list(selected):
            if seed not in catalog:
                continue
            for path in catalog[seed].links:
                if len(selected) < limit and path in documents and path not in selected:
                    add(
                        path, 0, min(len(documents[path]["content"]), 320), selected[seed]["number"]
                    )
    return list(selected.values())


def citations(answer, items, receipts):
    """Resolve literal quotations against the selected span of an approved receipt."""
    references = {item["number"]: item for item in items}
    results = []
    for token in answer.split("[[")[1:]:
        fragment, end, _ = token.partition("]]")
        key, bar, quote = fragment.partition("|")
        if not end or not bar or not re.fullmatch("[1-9][0-9]?", key) or not quote.strip():
            results.append({"status": "malformed"})
            continue
        n = int(key)
        item = references.get(n)
        if not item:
            results.append({"number": n, "status": "unknown"})
            continue
        doc = receipts.get((item["path"], item["version"]))
        if not doc:
            results.append({"number": n, "status": "unread"})
            continue
        start = doc["content"].find(quote, item["start"], item["end"])
        if start < 0:
            results.append({"number": n, "status": "mismatch"})
            continue
        results.append(
            {
                "status": "matched",
                "number": n,
                "path": item["path"],
                "version": item["version"],
                "start": start,
                "end": start + len(quote),
                "quote": quote,
            }
        )
    return results
