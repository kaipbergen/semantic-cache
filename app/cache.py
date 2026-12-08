import gzip
import json
import math
import os
import pickle
import re
import time
from collections import deque
from datetime import datetime, timezone

import faiss
import numpy as np
import redis
from dotenv import load_dotenv
from sentence_transformers import CrossEncoder, SentenceTransformer

from app.logging_config import configure_logging, get_logger
from app.metrics import CACHE_LOOKUP_TOTAL

load_dotenv()
configure_logging()
logger = get_logger(__name__)

SIMILARITY_THRESHOLD = float(os.getenv("SIMILARITY_THRESHOLD", 0.85))
CROSS_ENCODER_THRESHOLD = float(os.getenv("CROSS_ENCODER_THRESHOLD", 0.5))
CACHE_TTL_SHORT = int(os.getenv("CACHE_TTL_SHORT", 3600))
CACHE_TTL_LONG = int(os.getenv("CACHE_TTL_LONG", 86400))
MAX_CACHE_SIZE = int(os.getenv("MAX_CACHE_SIZE", 0))
HOURLY_STATS_RETENTION_HOURS = int(os.getenv("HOURLY_STATS_RETENTION_HOURS", 24))
LATENCY_SAMPLE_SIZE = int(os.getenv("LATENCY_SAMPLE_SIZE", 1000))
COMPRESSION_THRESHOLD_BYTES = int(os.getenv("COMPRESSION_THRESHOLD_BYTES", 1024))
INDEX_DIR = os.getenv("INDEX_DIR", "/app/faiss_index")
INDEX_PATH = os.path.join(INDEX_DIR, "index.faiss")
STORE_PATH = os.path.join(INDEX_DIR, "prompt_store.pkl")
INDEX_METADATA_PATH = os.path.join(INDEX_DIR, "index_metadata.json")

BI_ENCODER_MODEL = os.getenv("BI_ENCODER_MODEL", "multi-qa-mpnet-base-dot-v1")
CROSS_ENCODER_MODEL = os.getenv("CROSS_ENCODER_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2")

# Bi-encoder for fast retrieval
embedder = SentenceTransformer(BI_ENCODER_MODEL)
# Cross-encoder for precise reranking
reranker = CrossEncoder(CROSS_ENCODER_MODEL)

redis_client = redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379"))

dimension = 768
stats = {
    "total_requests": 0,
    "cache_hits": 0,
    "cache_misses": 0,
    "total_cached_latency_ms": 0.0,
    "total_llm_latency_ms": 0.0,
    "category_counts": {"factual": 0, "definition": 0, "explanation": 0, "default": 0},
}
# Rolling per-hour request/hit/miss counts, keyed by hour bucket (epoch
# seconds // 3600) so /stats can report a trend instead of only cumulative
# totals. Bounded to HOURLY_STATS_RETENTION_HOURS buckets - older ones are
# dropped on write, same as the compact_index bound on prompt_store growth.
hourly_stats: dict[int, dict] = {}

# Bounded rolling samples of individual request latencies, kept alongside the
# running sums in `stats` above so /stats can report percentiles (p50/p95/p99)
# instead of only an average - a few very slow requests can hide behind a
# fine-looking mean. Bounded to LATENCY_SAMPLE_SIZE most recent samples per
# path (cache hit vs LLM miss) rather than storing unbounded history.
cached_latency_samples: deque = deque(maxlen=LATENCY_SAMPLE_SIZE)
llm_latency_samples: deque = deque(maxlen=LATENCY_SAMPLE_SIZE)

def record_latency_sample(is_hit: bool, latency_ms: float):
    (cached_latency_samples if is_hit else llm_latency_samples).append(latency_ms)

def _percentile(sorted_samples: list[float], pct: float) -> float:
    if not sorted_samples:
        return 0.0
    rank = math.ceil(pct / 100 * len(sorted_samples))
    index = min(max(rank, 1), len(sorted_samples)) - 1
    return sorted_samples[index]

def _latency_percentiles(samples: deque) -> dict:
    sorted_samples = sorted(samples)
    return {
        "p50_ms": round(_percentile(sorted_samples, 50), 1),
        "p95_ms": round(_percentile(sorted_samples, 95), 1),
        "p99_ms": round(_percentile(sorted_samples, 99), 1),
    }

def _current_hour_bucket() -> int:
    return int(time.time() // 3600)

def _record_hourly(is_hit: bool):
    hour = _current_hour_bucket()
    bucket = hourly_stats.setdefault(hour, {"requests": 0, "cache_hits": 0, "cache_misses": 0})
    bucket["requests"] += 1
    bucket["cache_hits" if is_hit else "cache_misses"] += 1
    cutoff = hour - HOURLY_STATS_RETENTION_HOURS + 1
    for stale_hour in [h for h in hourly_stats if h < cutoff]:
        del hourly_stats[stale_hour]

def _hourly_stats_snapshot() -> list[dict]:
    """Last HOURLY_STATS_RETENTION_HOURS hours, oldest first, zero-filled for
    hours with no traffic so callers can chart a fixed-width window."""
    current_hour = _current_hour_bucket()
    snapshot = []
    for offset in range(HOURLY_STATS_RETENTION_HOURS - 1, -1, -1):
        hour = current_hour - offset
        bucket = hourly_stats.get(hour, {"requests": 0, "cache_hits": 0, "cache_misses": 0})
        snapshot.append(
            {
                "hour": datetime.fromtimestamp(hour * 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H:00:00Z"),
                "requests": bucket["requests"],
                "cache_hits": bucket["cache_hits"],
                "cache_misses": bucket["cache_misses"],
            }
        )
    return snapshot

def _load_index():
    os.makedirs(os.path.dirname(INDEX_PATH), exist_ok=True)
    if os.path.exists(INDEX_PATH) and os.path.exists(STORE_PATH):
        stored_model = None
        if os.path.exists(INDEX_METADATA_PATH):
            with open(INDEX_METADATA_PATH) as f:
                stored_model = json.load(f).get("bi_encoder_model")
        if stored_model is not None and stored_model != BI_ENCODER_MODEL:
            # Vectors on disk were produced by a different bi-encoder and are
            # not comparable to embeddings from the current one (different
            # geometry, possibly different dimension) - start fresh rather
            # than serving similarity scores computed against stale vectors.
            logger.warning(
                "Index was built with bi-encoder '%s', current is '%s' - discarding stale index",
                stored_model,
                BI_ENCODER_MODEL,
            )
            return faiss.IndexFlatIP(dimension), []
        try:
            idx = faiss.read_index(INDEX_PATH)
            with open(STORE_PATH, "rb") as f:
                store = pickle.load(f)
        except Exception:
            # A crash mid-write, a truncated copy, or plain bit rot can leave
            # either file unreadable: faiss.read_index raises RuntimeError on
            # a malformed index, and a truncated/corrupted pickle can raise
            # any of several exceptions (UnpicklingError, EOFError, ...). Any
            # of these would otherwise crash the app on startup, so catch
            # broadly and start fresh rather than crash-loop.
            logger.warning(
                "Failed to load FAISS index/prompt_store (corrupted or unreadable) - discarding and starting fresh",
                exc_info=True,
            )
            return faiss.IndexFlatIP(dimension), []
        if idx.ntotal != len(store):
            # A crash or partial write between the index and store files can
            # leave their entry counts out of sync, which corrupts the
            # positional correspondence search_cache/compact_index rely on -
            # safer to start fresh than to serve mismatched prompts.
            logger.warning(
                "Index/prompt_store size mismatch (%d vs %d entries) - discarding corrupted index",
                idx.ntotal,
                len(store),
            )
            return faiss.IndexFlatIP(dimension), []
        logger.info("Loaded FAISS index with %d entries", idx.ntotal)
        return idx, store
    return faiss.IndexFlatIP(dimension), []

def _save_index(idx, store):
    os.makedirs(os.path.dirname(INDEX_PATH), exist_ok=True)

    index_tmp_path = INDEX_PATH + ".tmp"
    faiss.write_index(idx, index_tmp_path)
    os.replace(index_tmp_path, INDEX_PATH)

    store_tmp_path = STORE_PATH + ".tmp"
    with open(store_tmp_path, "wb") as f:
        pickle.dump(store, f)
    os.replace(store_tmp_path, STORE_PATH)

    metadata_tmp_path = INDEX_METADATA_PATH + ".tmp"
    with open(metadata_tmp_path, "w") as f:
        json.dump({"bi_encoder_model": BI_ENCODER_MODEL}, f)
    os.replace(metadata_tmp_path, INDEX_METADATA_PATH)

index, prompt_store = _load_index()

# Emoji and other pictographic symbols are stripped as whole runs and replaced
# with a space (rather than deleted like regular punctuation below), so
# "hello👍world" normalizes to "hello world" instead of gluing the
# surrounding words together.
_EMOJI_RE = re.compile(
    "["
    "\U0001F1E6-\U0001F1FF"
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U00002B00-\U00002BFF"
    "\U0000FE0F"
    "\U0000200D"
    "]+"
)

def normalize_query(text: str) -> str:
    text = text.lower().strip()
    text = _EMOJI_RE.sub(' ', text)
    text = re.sub(r'[^\w\s]', '', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text

def get_embedding(text: str) -> np.ndarray:
    normalized = normalize_query(text)
    emb = embedder.encode([normalized], normalize_embeddings=True)
    return emb.astype("float32")

def get_ttl(prompt: str) -> int:
    long_keywords = ["explain", "describe", "what is", "how does", "tell me about"]
    if any(kw in prompt.lower() for kw in long_keywords):
        return CACHE_TTL_LONG
    return CACHE_TTL_SHORT

_CATEGORY_THRESHOLDS = {
    "factual": 0.90,
    "definition": 0.82,
    "explanation": 0.76,
    "default": 0.82,
}

def get_prompt_category(prompt: str) -> str:
    prompt_lower = prompt.lower()

    # Factual questions - high precision needed
    factual_patterns = ["capital", "who invented", "when was", "how many", "what year", "speed of"]
    if any(p in prompt_lower for p in factual_patterns):
        return "factual"

    # Definition questions - medium threshold
    definition_patterns = ["what is", "what are", "define", "meaning of"]
    if any(p in prompt_lower for p in definition_patterns):
        return "definition"

    # Explanation questions - lower threshold
    explanation_patterns = ["explain", "describe", "tell me about", "how does", "how do"]
    if any(p in prompt_lower for p in explanation_patterns):
        return "explanation"

    return "default"

def get_adaptive_threshold(prompt: str) -> float:
    return _CATEGORY_THRESHOLDS[get_prompt_category(prompt)]

def search_cache(prompt: str):
    """Returns (response, similarity, reason). `reason` explains a miss
    ("empty_cache", "no_candidates", "expired", "below_threshold",
    "redis_unavailable") or marks a hit ("hit")."""
    result = _search_cache_impl(prompt)
    CACHE_LOOKUP_TOTAL.labels(reason=result[2]).inc()
    _record_hourly(is_hit=result[2] == "hit")
    return result

def _search_cache_impl(prompt: str):
    stats["total_requests"] += 1
    stats["category_counts"][get_prompt_category(prompt)] += 1
    if index.ntotal == 0:
        stats["cache_misses"] += 1
        return None, None, "empty_cache"

    emb = get_embedding(prompt)
    k = min(5, index.ntotal)
    distances, indices_result = index.search(emb, k=k)

    threshold = get_adaptive_threshold(prompt)

    candidates = []
    for dist, idx in zip(distances[0], indices_result[0]):
        if dist >= threshold and idx < len(prompt_store):
            candidates.append((prompt_store[idx], float(dist)))

    if not candidates:
        stats["cache_misses"] += 1
        return None, float(distances[0][0]) if len(distances[0]) > 0 else None, "no_candidates"

    # Cross-encoder reranking
    pairs = [[prompt, candidate[0]] for candidate in candidates]
    scores = reranker.predict(pairs)

    best_idx = int(np.argmax(scores))
    best_score = float(scores[best_idx])
    best_prompt = candidates[best_idx][0]

    if best_score >= CROSS_ENCODER_THRESHOLD:
        try:
            cached_response = redis_client.get(best_prompt)
        except redis.RedisError:
            # Fail open: a cache lookup is an optimization, not the source of
            # truth, so a Redis outage should fall through to a fresh LLM
            # call (via the caller's miss path) rather than take down /query.
            logger.warning("Redis unavailable during cache lookup, treating as a cache miss", exc_info=True)
            stats["cache_misses"] += 1
            return None, candidates[best_idx][1], "redis_unavailable"
        if cached_response:
            try:
                redis_client.expire(best_prompt, get_ttl(best_prompt))
            except redis.RedisError:
                # The value was already read successfully, so still serve it
                # as a hit - losing the sliding-TTL refresh just means this
                # entry expires on its original schedule instead.
                logger.warning("Redis unavailable while refreshing TTL on cache hit", exc_info=True)
            stats["cache_hits"] += 1
            return _decode_payload(cached_response), candidates[best_idx][1], "hit"
        stats["cache_misses"] += 1
        return None, candidates[best_idx][1], "expired"

    stats["cache_misses"] += 1
    return None, float(distances[0][0]), "below_threshold"

_GZIP_MAGIC = b"\x1f\x8b"

def _encode_payload(response) -> bytes:
    raw = json.dumps(response).encode("utf-8")
    if len(raw) > COMPRESSION_THRESHOLD_BYTES:
        return gzip.compress(raw)
    return raw

def _decode_payload(raw):
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if raw[:2] == _GZIP_MAGIC:
        raw = gzip.decompress(raw)
    return json.loads(raw)

def _evict_oldest(count: int):
    """Evict the `count` oldest entries. Insertion order is preserved as
    position 0..ntotal-1 in both `index` and `prompt_store`, and removing a
    prefix range keeps that correspondence intact (remaining entries shift
    down uniformly in both structures)."""
    if count <= 0:
        return
    index.remove_ids(faiss.IDSelectorRange(0, count))
    evicted = prompt_store[:count]
    del prompt_store[:count]
    for evicted_prompt in evicted:
        redis_client.delete(evicted_prompt)

def forget_prompt(prompt: str) -> bool:
    """Purge a single prompt entirely: its Redis entry, its FAISS vector, and
    its prompt_store record. Unlike `_evict_oldest` (a known prefix range) or
    `compact_index` (bulk, already-expired entries), this looks up one prompt
    by value, since its position in `prompt_store` isn't known ahead of time.
    Returns True if anything was deleted, False if the prompt wasn't cached."""
    redis_deleted = bool(redis_client.delete(prompt))
    try:
        position = prompt_store.index(prompt)
    except ValueError:
        return redis_deleted
    index.remove_ids(faiss.IDSelectorBatch(np.array([position], dtype=np.int64)))
    del prompt_store[position]
    _save_index(index, prompt_store)
    return True

def compact_index() -> int:
    """Drop entries whose Redis key has expired (TTL entry gone) from the
    index and prompt_store, keeping both in sync. Returns count removed."""
    expired_positions = [i for i, prompt in enumerate(prompt_store) if redis_client.ttl(prompt) == -2]
    if not expired_positions:
        return 0
    index.remove_ids(faiss.IDSelectorBatch(np.array(expired_positions, dtype=np.int64)))
    for i in reversed(expired_positions):
        del prompt_store[i]
    _save_index(index, prompt_store)
    return len(expired_positions)

def store_cache(prompt: str, response: str):
    ttl = get_ttl(prompt)
    is_new_prompt = prompt not in prompt_store
    emb = get_embedding(prompt) if is_new_prompt else None
    try:
        redis_client.setex(prompt, ttl, _encode_payload(response))
    except redis.RedisError:
        # Fail open: the response was already served to the caller via the
        # LLM-miss path, so losing this write just means no cache hit for
        # this prompt until Redis recovers. Skip adding to the FAISS index
        # too - an index entry with no backing Redis value would only ever
        # report "expired" on lookup until compaction clears it out.
        logger.warning("Redis unavailable, skipping cache write for prompt", exc_info=True)
        return
    if not is_new_prompt:
        return
    index.add(emb)
    prompt_store.append(prompt)
    if MAX_CACHE_SIZE > 0 and len(prompt_store) > MAX_CACHE_SIZE:
        _evict_oldest(len(prompt_store) - MAX_CACHE_SIZE)
    _save_index(index, prompt_store)

def get_stats() -> dict:
    total = stats["total_requests"]
    hits = stats["cache_hits"]
    misses = stats["cache_misses"]
    hit_rate = (hits / total * 100) if total > 0 else 0
    avg_cached_latency = stats["total_cached_latency_ms"] / hits if hits > 0 else 0
    avg_llm_latency = stats["total_llm_latency_ms"] / misses if misses > 0 else 0
    latency_reduction = (
        ((avg_llm_latency - avg_cached_latency) / avg_llm_latency * 100)
        if avg_llm_latency > 0 else 0
    )
    return {
        "total_requests": total,
        "cache_hits": hits,
        "cache_misses": misses,
        "hit_rate_percent": round(hit_rate, 1),
        "avg_cached_latency_ms": round(avg_cached_latency, 1),
        "avg_llm_latency_ms": round(avg_llm_latency, 1),
        "latency_reduction_percent": round(latency_reduction, 1),
        "estimated_cost_savings_percent": round(hit_rate, 1),
        "total_cached_prompts": index.ntotal,
        "index_dimension": dimension,
        "index_vectors_bytes": index.ntotal * dimension * 4,
        "redis_key_count": redis_client.dbsize(),
        "category_counts": dict(stats["category_counts"]),
        "cached_latency_percentiles": _latency_percentiles(cached_latency_samples),
        "llm_latency_percentiles": _latency_percentiles(llm_latency_samples),
        "hourly": _hourly_stats_snapshot(),
    }
