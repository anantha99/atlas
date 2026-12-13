"""Optional local vector recall over hierarchical summaries and curated notes.

Vector recall is strictly a *secondary* retrieval layer fused with FTS5 via
Reciprocal Rank Fusion (RRF). It never replaces exact code/symbol lookups,
never acts as the source of truth, and always surfaces the authoritative
`summaries` status (`current` vs `stale` + `verified_commit`).

Zero-dependency default: a deterministic L2-normalized feature-hashing embedder
(`local-ngram-256`) over identifier subtokens, word n-grams, and character
n-grams so conceptual/morphological queries work completely offline with zero
external services. When an OpenAI-compatible embeddings API key is configured,
`make_api_embedder()` upgrades the vector store to neural embeddings.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
from array import array
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Sequence

from .notes import Note
from .store import Store

LOCAL_MODEL_NAME = "local-ngram-256"
LOCAL_DIMS = 256

_CAMEL_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|[0-9]+")
_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "are", "was",
    "were", "not", "but", "all", "any", "can", "has", "have", "had", "its",
    "use", "used", "using", "def", "class", "return", "none", "true", "false",
})


@dataclass
class Embedder:
    model: str
    dims: int
    embed_batch: Callable[[list[str]], list[list[float]]]

    def embed(self, text: str) -> list[float]:
        return self.embed_batch([text])[0]


def _tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in _WORD_RE.findall(text):
        for part in raw.split("_"):
            if not part:
                continue
            subs = _CAMEL_RE.findall(part) or [part]
            for s in subs:
                low = s.lower()
                if len(low) >= 2 and low not in _STOPWORDS:
                    tokens.append(low)
    return tokens


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 1e-12:
        return vec
    inv = 1.0 / norm
    return [x * inv for x in vec]


def _hash_feature(feature: str, dims: int) -> tuple[int, float]:
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    val = int.from_bytes(digest, "little")
    bucket = val % dims
    sign = 1.0 if ((val >> 63) & 1) == 0 else -1.0
    return bucket, sign


def embed_local(text: str, dims: int = LOCAL_DIMS) -> list[float]:
    """Deterministic zero-dependency L2-normalized dense vector over subtokens & char n-grams."""
    vec = [0.0] * dims
    tokens = _tokenize(text)
    if not tokens:
        return vec
    # Word unigrams (strongest weight)
    for tok in tokens:
        idx, sign = _hash_feature(f"w:{tok}", dims)
        vec[idx] += sign * 2.0
        # Stem-like prefix for morphological recall (e.g. charging <-> charge, idempotency <-> idempotent)
        if len(tok) >= 5:
            pidx, psign = _hash_feature(f"p:{tok[:5]}", dims)
            vec[pidx] += psign * 1.2
        # Character 3-grams and 4-grams inside longer words
        if len(tok) >= 4:
            padded = f"<{tok}>"
            for n in (3, 4):
                for i in range(len(padded) - n + 1):
                    cidx, csign = _hash_feature(f"c{n}:{padded[i:i+n]}", dims)
                    vec[cidx] += csign * 0.45
    # Word bigrams capture short phrases
    for a, b in zip(tokens, tokens[1:]):
        idx, sign = _hash_feature(f"bg:{a}_{b}", dims)
        vec[idx] += sign * 1.3
    return _l2_normalize(vec)


def make_local_embedder(dims: int = LOCAL_DIMS) -> Embedder:
    name = LOCAL_MODEL_NAME if dims == LOCAL_DIMS else f"local-ngram-{dims}"
    return Embedder(
        model=name,
        dims=dims,
        embed_batch=lambda texts: [embed_local(t, dims=dims) for t in texts],
    )


def make_api_embedder(
    *,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> Embedder:
    """Optional OpenAI-compatible embeddings client (falls back cleanly when not requested)."""
    from openai import OpenAI

    openrouter_key = os.environ.get("OPENROUTER_API_KEY") or ""
    if api_key:
        key, use_openrouter = api_key, False
    elif os.environ.get("ATLAS_EMBED_API_KEY"):
        key, use_openrouter = os.environ["ATLAS_EMBED_API_KEY"], False
    elif os.environ.get("ATLAS_SUMMARY_API_KEY"):
        key, use_openrouter = os.environ["ATLAS_SUMMARY_API_KEY"], False
    elif openrouter_key:
        key, use_openrouter = openrouter_key, True
    elif os.environ.get("OPENAI_API_KEY"):
        key, use_openrouter = os.environ["OPENAI_API_KEY"], False
    else:
        key, use_openrouter = "", False

    if not key:
        raise RuntimeError(
            "No API key found for neural embeddings "
            "(set ATLAS_EMBED_API_KEY, ATLAS_SUMMARY_API_KEY, OPENROUTER_API_KEY, or OPENAI_API_KEY)."
        )
    url = base_url or os.environ.get("ATLAS_EMBED_BASE_URL") or (
        "https://openrouter.ai/api/v1" if use_openrouter else None
    )
    default_model = "openai/text-embedding-3-small" if use_openrouter else "text-embedding-3-small"
    mdl = model or os.environ.get("ATLAS_EMBED_MODEL") or default_model
    client = OpenAI(api_key=key, base_url=url) if url else OpenAI(api_key=key)

    def _embed_batch(texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        out: list[list[float]] = []
        # Batch in chunks of 64 to stay well within provider limits.
        for start in range(0, len(texts), 64):
            chunk = [t[:6000] if t else " " for t in texts[start : start + 64]]
            resp = client.embeddings.create(model=mdl, input=chunk)
            for item in resp.data:
                out.append(_l2_normalize(list(item.embedding)))
        return out

    return Embedder(model=mdl, dims=0, embed_batch=_embed_batch)


def pack_vector(vec: Sequence[float]) -> bytes:
    arr = array("f", vec)
    return arr.tobytes()


def unpack_vector(blob: bytes) -> array:
    arr = array("f")
    arr.frombytes(blob)
    return arr


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    return float(sum(x * y for x, y in zip(a, b)))


def _text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _summary_embed_text(row: Any) -> str:
    return f"{row['title']} {row['target']} {row['summary']} {row['unknowns']}".strip()


def index_memory_vectors(
    store: Store,
    notes: Iterable[Note] = (),
    *,
    embedder: Embedder | None = None,
    force: bool = False,
) -> dict[str, int | str]:
    """Incrementally embed all summaries and curated notes into `summary_vectors`."""
    emb = embedder or make_local_embedder()
    items: list[tuple[str, str, str, str, str]] = []  # (kind, level, target, text, text_hash)
    live_keys: set[tuple[str, str, str]] = set()

    for row in store.list_summaries(limit=100000):
        kind, level, target = "summary", row["level"], row["target"]
        live_keys.add((kind, level, target))
        text = _summary_embed_text(row)
        th = _text_hash(text)
        items.append((kind, level, target, text, th))

    for note in notes:
        kind, level, target = "note", "note", note.rel_path
        live_keys.add((kind, level, target))
        applies = " ".join(note.applies_to)
        text = f"{note.title} {applies} {note.body}".strip()
        th = _text_hash(text)
        items.append((kind, level, target, text, th))

    to_embed: list[tuple[str, str, str, str, str]] = []
    unchanged = 0
    for item in items:
        kind, level, target, _text, th = item
        if not force:
            meta = store.get_vector_meta(kind, level, target)
            if meta is not None and meta["text_hash"] == th and meta["model"] == emb.model:
                unchanged += 1
                continue
        to_embed.append(item)

    if to_embed:
        vecs = emb.embed_batch([it[3] for it in to_embed])
        for (kind, level, target, _text, th), vec in zip(to_embed, vecs):
            store.upsert_vector(
                kind=kind,
                level=level,
                target=target,
                text_hash=th,
                model=emb.model,
                dims=len(vec),
                vector=pack_vector(vec),
            )

    removed = store.delete_orphaned_vectors(live_keys)
    store.commit()
    return {
        "model": emb.model,
        "embedded": len(to_embed),
        "unchanged": unchanged,
        "removed": removed,
    }


def hybrid_search_summaries(
    store: Store,
    query: str,
    *,
    level: str = "",
    limit: int = 10,
    embedder: Embedder | None = None,
    fts_weight: float = 1.0,
    vec_weight: float = 1.0,
    min_cosine: float = 0.08,
) -> list[dict[str, Any]]:
    """Fuse exact FTS5 summary search with vector similarity via Reciprocal Rank Fusion (RRF)."""
    q = query.strip()
    if not q:
        return []

    pool = max(limit * 3, 25)
    fts_rows = store.search_summaries(q, level=level, limit=pool)

    # Determine which vector model is stored and whether we can embed the query for it.
    emb = embedder
    if emb is None:
        stats = store.vector_stats()
        if stats["by_model"]:
            if LOCAL_MODEL_NAME in stats["by_model"]:
                emb = make_local_embedder()
            else:
                stored_model = max(stats["by_model"].items(), key=lambda kv: kv[1])[0]
                try:
                    emb = make_api_embedder(model=stored_model)
                except (RuntimeError, ImportError):
                    emb = None

    vec_hits: list[tuple[float, str, str]] = []
    if emb is not None:
        vec_rows = store.list_vectors(kind="summary", level=level, model=emb.model)
        if vec_rows:
            try:
                q_vec = emb.embed(q)
            except Exception:
                q_vec = None
            if q_vec is not None:
                current_hashes = {
                    (r["level"], r["target"]): _text_hash(_summary_embed_text(r))
                    for r in store.list_summaries(level=level, limit=100000)
                }
                for vr in vec_rows:
                    expected_hash = current_hashes.get((vr["level"], vr["target"]))
                    if expected_hash is None or vr["text_hash"] != expected_hash:
                        continue
                    sim = cosine_similarity(q_vec, unpack_vector(vr["vector"]))
                    if sim >= min_cosine:
                        vec_hits.append((sim, vr["level"], vr["target"]))
                vec_hits.sort(key=lambda x: x[0], reverse=True)
                vec_hits = vec_hits[:pool]

    rrf_k = 60.0
    scores: dict[tuple[str, str], float] = {}
    sources: dict[tuple[str, str], list[str]] = {}
    row_cache: dict[tuple[str, str], Any] = {}

    for rank, r in enumerate(fts_rows, start=1):
        key = (r["level"], r["target"])
        scores[key] = scores.get(key, 0.0) + fts_weight / (rrf_k + rank)
        sources.setdefault(key, []).append("fts")
        row_cache[key] = r

    for rank, (_sim, lvl, tgt) in enumerate(vec_hits, start=1):
        key = (lvl, tgt)
        scores[key] = scores.get(key, 0.0) + vec_weight / (rrf_k + rank)
        sources.setdefault(key, []).append("vector")

    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    out: list[dict[str, Any]] = []
    for (lvl, tgt), score in ranked:
        row = row_cache.get((lvl, tgt)) or store.get_summary(lvl, tgt)
        if row is None:
            continue
        item = dict(row)
        item["score"] = round(score, 6)
        item["match_sources"] = sources[(lvl, tgt)]
        out.append(item)
        if len(out) >= limit:
            break
    return out
