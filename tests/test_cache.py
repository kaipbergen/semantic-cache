import os

import faiss
import numpy as np
import redis

import app.cache as cache
from app.cache import CACHE_TTL_LONG, CACHE_TTL_SHORT, get_adaptive_threshold, get_ttl, normalize_query


def test_get_ttl_explain_keyword_gets_long_ttl():
    assert get_ttl("Explain quantum computing") == CACHE_TTL_LONG


def test_get_ttl_tell_me_about_keyword_gets_long_ttl():
    assert get_ttl("Tell me about black holes") == CACHE_TTL_LONG


def test_get_ttl_how_does_keyword_gets_long_ttl():
    assert get_ttl("How does a car engine work?") == CACHE_TTL_LONG


def test_get_ttl_prompt_without_keyword_gets_short_ttl():
    assert get_ttl("Who invented the telephone?") == CACHE_TTL_SHORT


def test_get_ttl_keyword_match_is_case_insensitive():
    assert get_ttl("EXPLAIN how gravity works") == CACHE_TTL_LONG


def test_get_adaptive_threshold_factual_question():
    assert get_adaptive_threshold("Who invented the telephone?") == 0.90


def test_get_adaptive_threshold_definition_question():
    assert get_adaptive_threshold("Define entropy") == 0.82


def test_get_adaptive_threshold_explanation_question():
    assert get_adaptive_threshold("Explain how neural networks work") == 0.76


def test_get_adaptive_threshold_how_does_is_explanation():
    assert get_adaptive_threshold("How does photosynthesis work?") == 0.76


def test_get_adaptive_threshold_unmatched_prompt_gets_default():
    assert get_adaptive_threshold("Random unrelated statement") == 0.82


def test_get_adaptive_threshold_factual_pattern_takes_precedence():
    # contains both "capital" (factual) and "what is" (definition) - factual wins
    assert get_adaptive_threshold("What is the capital of Kazakhstan?") == 0.90


def test_get_adaptive_threshold_is_case_insensitive():
    assert get_adaptive_threshold("WHO INVENTED the telephone?") == 0.90


def test_normalize_query_lowercases_and_strips_outer_whitespace():
    assert normalize_query("  Hello World  ") == "hello world"


def test_normalize_query_removes_punctuation():
    assert normalize_query("What's the capital of France?!") == "whats the capital of france"


def test_normalize_query_collapses_internal_whitespace():
    assert normalize_query("hello    world\tfoo\nbar") == "hello world foo bar"


def test_normalize_query_makes_casing_and_punctuation_equivalent():
    assert normalize_query("Hello, World!") == normalize_query("hello world")


def test_normalize_query_empty_string_stays_empty():
    assert normalize_query("") == ""


def test_normalize_query_only_punctuation_becomes_empty():
    assert normalize_query("???!!!") == ""


def test_normalize_query_strips_emoji_without_gluing_adjacent_words():
    assert normalize_query("hello👍world") == "hello world"


def test_normalize_query_strips_emoji_surrounded_by_spaces():
    assert normalize_query("I love pizza 🍕🍕🍕 so much!!!") == "i love pizza so much"


def test_normalize_query_strips_zwj_skin_tone_emoji_sequences():
    assert normalize_query("family 👨‍👩‍👧‍👦 emoji") == "family emoji"


def test_normalize_query_strips_non_ascii_punctuation():
    assert normalize_query("curly “quotes” and «guillemets»") == "curly quotes and guillemets"


def test_normalize_query_keeps_non_ascii_letters():
    assert normalize_query("café naïve") == "café naïve"


def test_isolated_cache_round_trip(isolated_cache):
    assert cache.index.ntotal == 0
    cache.store_cache("What is the capital of France?", "Paris")
    assert cache.index.ntotal == 1

    result, similarity, reason = cache.search_cache("What is the capital of France?")
    assert result == "Paris"
    assert similarity == 1.0
    assert reason == "hit"


def test_search_cache_reason_is_empty_cache_when_index_is_empty(isolated_cache):
    result, similarity, reason = cache.search_cache("anything")
    assert result is None
    assert similarity is None
    assert reason == "empty_cache"


def test_search_cache_reason_is_no_candidates_below_similarity_threshold(isolated_cache, monkeypatch):
    monkeypatch.setattr(cache, "get_adaptive_threshold", lambda prompt: 2.0)
    cache.store_cache("What is the capital of France?", "Paris")

    result, _, reason = cache.search_cache("What is the capital of France?")

    assert result is None
    assert reason == "no_candidates"


def test_search_cache_reason_is_below_threshold_when_cross_encoder_rejects(isolated_cache, monkeypatch):
    monkeypatch.setattr(cache, "CROSS_ENCODER_THRESHOLD", 1.5)
    cache.store_cache("What is the capital of France?", "Paris")

    result, _, reason = cache.search_cache("What is the capital of France?")

    assert result is None
    assert reason == "below_threshold"


def test_search_cache_reason_is_expired_when_redis_key_missing(isolated_cache):
    cache.store_cache("What is the capital of France?", "Paris")
    isolated_cache._store.pop("What is the capital of France?")

    result, _, reason = cache.search_cache("What is the capital of France?")

    assert result is None
    assert reason == "expired"


def test_store_cache_does_not_duplicate_existing_prompt_in_index(isolated_cache):
    cache.store_cache("What is the capital of France?", "Paris")
    cache.store_cache("What is the capital of France?", "Paris, France")
    assert cache.index.ntotal == 1
    assert cache.prompt_store == ["What is the capital of France?"]

    result, _, _ = cache.search_cache("What is the capital of France?")
    assert result == "Paris, France"


def test_search_cache_hit_refreshes_ttl(isolated_cache):
    cache.store_cache("Who invented the telephone?", "Alexander Graham Bell")
    isolated_cache._ttl["Who invented the telephone?"] = 1

    cache.search_cache("Who invented the telephone?")

    assert isolated_cache.ttl("Who invented the telephone?") == CACHE_TTL_SHORT


def test_search_cache_treats_redis_outage_as_cache_miss(isolated_cache, monkeypatch):
    cache.store_cache("What is the capital of France?", "Paris")

    def raise_connection_error(*args, **kwargs):
        raise redis.exceptions.ConnectionError("redis is down")

    monkeypatch.setattr(isolated_cache, "get", raise_connection_error)

    result, _, reason = cache.search_cache("What is the capital of France?")

    assert result is None
    assert reason == "redis_unavailable"


def test_search_cache_hit_survives_redis_error_on_ttl_refresh(isolated_cache, monkeypatch):
    cache.store_cache("What is the capital of France?", "Paris")

    def raise_connection_error(*args, **kwargs):
        raise redis.exceptions.ConnectionError("redis is down")

    monkeypatch.setattr(isolated_cache, "expire", raise_connection_error)

    result, _, reason = cache.search_cache("What is the capital of France?")

    assert result == "Paris"
    assert reason == "hit"


def test_store_cache_skips_write_when_redis_unavailable(isolated_cache, monkeypatch):
    def raise_connection_error(*args, **kwargs):
        raise redis.exceptions.ConnectionError("redis is down")

    monkeypatch.setattr(isolated_cache, "setex", raise_connection_error)

    cache.store_cache("What is the capital of France?", "Paris")

    assert cache.index.ntotal == 0
    assert cache.prompt_store == []


def test_store_cache_does_not_add_duplicate_index_entry_when_redis_unavailable(isolated_cache, monkeypatch):
    cache.store_cache("What is the capital of France?", "Paris")

    def raise_connection_error(*args, **kwargs):
        raise redis.exceptions.ConnectionError("redis is down")

    monkeypatch.setattr(isolated_cache, "setex", raise_connection_error)

    cache.store_cache("What is the capital of France?", "Paris, France")

    assert cache.index.ntotal == 1
    assert cache.prompt_store == ["What is the capital of France?"]


def test_save_index_writes_via_temp_file_and_rename(tmp_path, monkeypatch):
    index_path = str(tmp_path / "index.faiss")
    store_path = str(tmp_path / "prompt_store.pkl")
    monkeypatch.setattr(cache, "INDEX_PATH", index_path)
    monkeypatch.setattr(cache, "STORE_PATH", store_path)

    idx = faiss.IndexFlatIP(cache.dimension)
    cache._save_index(idx, ["hello"])

    assert os.path.exists(index_path)
    assert os.path.exists(store_path)
    assert not os.path.exists(index_path + ".tmp")
    assert not os.path.exists(store_path + ".tmp")

    loaded_idx = faiss.read_index(index_path)
    assert loaded_idx.ntotal == 0


def test_get_stats_reports_index_size_and_dimension(isolated_cache):
    cache.store_cache("What is the capital of France?", "Paris")
    cache.store_cache("Who invented the telephone?", "Alexander Graham Bell")

    stats = cache.get_stats()

    assert stats["index_dimension"] == cache.dimension
    assert stats["total_cached_prompts"] == 2
    assert stats["index_vectors_bytes"] == 2 * cache.dimension * 4


def test_get_stats_reports_zero_index_bytes_when_empty(isolated_cache):
    stats = cache.get_stats()
    assert stats["index_vectors_bytes"] == 0


def test_latency_percentiles_default_to_zero_when_no_samples(isolated_cache):
    stats = cache.get_stats()
    assert stats["cached_latency_percentiles"] == {"p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0}
    assert stats["llm_latency_percentiles"] == {"p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0}


def test_get_stats_reports_cached_latency_percentiles(isolated_cache):
    for ms in range(1, 101):
        cache.record_latency_sample(is_hit=True, latency_ms=float(ms))

    stats = cache.get_stats()

    assert stats["cached_latency_percentiles"] == {"p50_ms": 50.0, "p95_ms": 95.0, "p99_ms": 99.0}
    assert stats["llm_latency_percentiles"] == {"p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0}


def test_get_stats_reports_llm_latency_percentiles(isolated_cache):
    for ms in range(1, 101):
        cache.record_latency_sample(is_hit=False, latency_ms=float(ms))

    stats = cache.get_stats()

    assert stats["llm_latency_percentiles"] == {"p50_ms": 50.0, "p95_ms": 95.0, "p99_ms": 99.0}
    assert stats["cached_latency_percentiles"] == {"p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0}


def test_latency_samples_are_bounded_to_sample_size(isolated_cache, monkeypatch):
    from collections import deque

    monkeypatch.setattr(cache, "cached_latency_samples", deque(maxlen=5))

    for ms in range(10):
        cache.record_latency_sample(is_hit=True, latency_ms=float(ms))

    assert list(cache.cached_latency_samples) == [5.0, 6.0, 7.0, 8.0, 9.0]


def test_get_stats_reports_redis_key_count(isolated_cache):
    cache.store_cache("What is the capital of France?", "Paris")
    cache.store_cache("Who invented the telephone?", "Alexander Graham Bell")

    stats = cache.get_stats()

    assert stats["redis_key_count"] == 2


def test_get_prompt_category_matches_adaptive_threshold_tiers():
    assert cache.get_prompt_category("Who invented the telephone?") == "factual"
    assert cache.get_prompt_category("Define entropy") == "definition"
    assert cache.get_prompt_category("Explain how neural networks work") == "explanation"
    assert cache.get_prompt_category("Random unrelated statement") == "default"


def test_get_stats_reports_category_breakdown(isolated_cache):
    cache.search_cache("Who invented the telephone?")
    cache.search_cache("Define entropy")
    cache.search_cache("Explain how neural networks work")
    cache.search_cache("Random unrelated statement")
    cache.search_cache("What year did the war end?")

    stats = cache.get_stats()

    assert stats["category_counts"] == {
        "factual": 2,
        "definition": 1,
        "explanation": 1,
        "default": 1,
    }


def test_hourly_stats_buckets_requests_by_current_hour(isolated_cache, monkeypatch):
    # 2026-01-01T10:00:00Z, an exact hour boundary for a predictable bucket key.
    monkeypatch.setattr(cache.time, "time", lambda: 1767261600.0)

    cache.search_cache("Who invented the telephone?")  # miss, empty cache
    cache.store_cache("Who invented the telephone?", "Alexander Graham Bell")
    cache.search_cache("Who invented the telephone?")  # hit

    hourly = cache.get_stats()["hourly"]
    current = hourly[-1]
    assert current["hour"] == "2026-01-01T10:00:00Z"
    assert current["requests"] == 2
    assert current["cache_hits"] == 1
    assert current["cache_misses"] == 1


def test_hourly_stats_snapshot_zero_fills_hours_without_traffic(isolated_cache, monkeypatch):
    monkeypatch.setattr(cache, "HOURLY_STATS_RETENTION_HOURS", 3)
    monkeypatch.setattr(cache.time, "time", lambda: 1767261600.0)

    cache.search_cache("Define entropy")

    hourly = cache.get_stats()["hourly"]
    assert [h["hour"] for h in hourly] == [
        "2026-01-01T08:00:00Z",
        "2026-01-01T09:00:00Z",
        "2026-01-01T10:00:00Z",
    ]
    assert hourly[0] == {"hour": "2026-01-01T08:00:00Z", "requests": 0, "cache_hits": 0, "cache_misses": 0}
    assert hourly[-1]["requests"] == 1


def test_hourly_stats_prunes_buckets_older_than_retention(isolated_cache, monkeypatch):
    monkeypatch.setattr(cache, "HOURLY_STATS_RETENTION_HOURS", 2)

    monkeypatch.setattr(cache.time, "time", lambda: 1767261600.0)  # hour bucket N
    cache.search_cache("Define entropy")

    monkeypatch.setattr(cache.time, "time", lambda: 1767261600.0 + 3 * 3600)  # N + 3, outside retention
    cache.search_cache("Explain gravity")

    # The N-hour bucket falls outside the 2-hour retention window once the
    # N+3 bucket is written, so it's dropped - only the current bucket remains.
    assert len(cache.hourly_stats) == 1
    hourly = cache.get_stats()["hourly"]
    assert [h["hour"] for h in hourly] == ["2026-01-01T12:00:00Z", "2026-01-01T13:00:00Z"]
    assert hourly[0]["requests"] == 0
    assert hourly[-1]["requests"] == 1


def test_isolated_cache_state_does_not_leak_between_tests(isolated_cache):
    assert cache.index.ntotal == 0
    assert cache.prompt_store == []
    assert cache.stats["total_requests"] == 0


def test_bi_encoder_model_env_var_overrides_default(monkeypatch):
    monkeypatch.setenv("BI_ENCODER_MODEL", "some-other-model")
    import importlib

    importlib.reload(cache)
    try:
        assert cache.BI_ENCODER_MODEL == "some-other-model"
    finally:
        monkeypatch.delenv("BI_ENCODER_MODEL", raising=False)
        importlib.reload(cache)


def test_store_cache_evicts_oldest_entry_when_over_max_cache_size(isolated_cache, monkeypatch):
    monkeypatch.setattr(cache, "MAX_CACHE_SIZE", 2)

    cache.store_cache("prompt one", "response one")
    cache.store_cache("prompt two", "response two")
    cache.store_cache("prompt three", "response three")

    assert cache.index.ntotal == 2
    assert cache.prompt_store == ["prompt two", "prompt three"]
    assert isolated_cache.get("prompt one") is None

    result, _, _ = cache.search_cache("prompt one")
    assert result is None

    result, _, _ = cache.search_cache("prompt three")
    assert result == "response three"


def test_store_cache_evicts_multiple_entries_when_far_over_max_cache_size(isolated_cache, monkeypatch):
    monkeypatch.setattr(cache, "MAX_CACHE_SIZE", 1)

    cache.store_cache("prompt one", "response one")
    cache.store_cache("prompt two", "response two")

    assert cache.index.ntotal == 1
    assert cache.prompt_store == ["prompt two"]


def test_store_cache_does_not_evict_when_max_cache_size_unset(isolated_cache):
    assert cache.MAX_CACHE_SIZE == 0
    for i in range(10):
        cache.store_cache(f"prompt {i}", f"response {i}")
    assert cache.index.ntotal == 10


def test_save_index_persists_bi_encoder_model_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "INDEX_PATH", str(tmp_path / "index.faiss"))
    monkeypatch.setattr(cache, "STORE_PATH", str(tmp_path / "prompt_store.pkl"))
    monkeypatch.setattr(cache, "INDEX_METADATA_PATH", str(tmp_path / "index_metadata.json"))

    cache._save_index(faiss.IndexFlatIP(cache.dimension), ["hello"])

    import json

    with open(tmp_path / "index_metadata.json") as f:
        metadata = json.load(f)
    assert metadata["bi_encoder_model"] == cache.BI_ENCODER_MODEL


def test_load_index_discards_stale_index_when_bi_encoder_model_changed(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "INDEX_PATH", str(tmp_path / "index.faiss"))
    monkeypatch.setattr(cache, "STORE_PATH", str(tmp_path / "prompt_store.pkl"))
    monkeypatch.setattr(cache, "INDEX_METADATA_PATH", str(tmp_path / "index_metadata.json"))

    idx = faiss.IndexFlatIP(cache.dimension)
    idx.add(np.ones((1, cache.dimension), dtype="float32"))
    cache._save_index(idx, ["hello"])

    monkeypatch.setattr(cache, "BI_ENCODER_MODEL", "a-different-bi-encoder-model")
    loaded_idx, loaded_store = cache._load_index()

    assert loaded_idx.ntotal == 0
    assert loaded_store == []


def test_load_index_keeps_index_when_bi_encoder_model_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "INDEX_PATH", str(tmp_path / "index.faiss"))
    monkeypatch.setattr(cache, "STORE_PATH", str(tmp_path / "prompt_store.pkl"))
    monkeypatch.setattr(cache, "INDEX_METADATA_PATH", str(tmp_path / "index_metadata.json"))

    idx = faiss.IndexFlatIP(cache.dimension)
    idx.add(np.ones((1, cache.dimension), dtype="float32"))
    cache._save_index(idx, ["hello"])

    loaded_idx, loaded_store = cache._load_index()

    assert loaded_idx.ntotal == 1
    assert loaded_store == ["hello"]


def test_load_index_with_no_metadata_file_loads_normally(tmp_path, monkeypatch):
    # Indexes persisted before this metadata file existed should still load.
    monkeypatch.setattr(cache, "INDEX_PATH", str(tmp_path / "index.faiss"))
    monkeypatch.setattr(cache, "STORE_PATH", str(tmp_path / "prompt_store.pkl"))
    monkeypatch.setattr(cache, "INDEX_METADATA_PATH", str(tmp_path / "index_metadata.json"))

    idx = faiss.IndexFlatIP(cache.dimension)
    idx.add(np.ones((1, cache.dimension), dtype="float32"))
    faiss.write_index(idx, str(tmp_path / "index.faiss"))
    import pickle

    with open(tmp_path / "prompt_store.pkl", "wb") as f:
        pickle.dump(["hello"], f)

    loaded_idx, loaded_store = cache._load_index()

    assert loaded_idx.ntotal == 1
    assert loaded_store == ["hello"]


def test_store_cache_keeps_small_payloads_uncompressed(isolated_cache):
    cache.store_cache("What is the capital of France?", "Paris")

    raw = isolated_cache.get("What is the capital of France?")
    assert raw[:2] != cache._GZIP_MAGIC

    result, _, _ = cache.search_cache("What is the capital of France?")
    assert result == "Paris"


def test_store_cache_compresses_large_payloads(isolated_cache, monkeypatch):
    monkeypatch.setattr(cache, "COMPRESSION_THRESHOLD_BYTES", 100)
    large_response = "x" * 5000

    cache.store_cache("Explain a very long topic", large_response)

    raw = isolated_cache.get("Explain a very long topic")
    assert raw[:2] == cache._GZIP_MAGIC
    assert len(raw) < len(large_response)

    result, _, _ = cache.search_cache("Explain a very long topic")
    assert result == large_response


def test_compression_threshold_env_var_overrides_default(monkeypatch):
    monkeypatch.setenv("COMPRESSION_THRESHOLD_BYTES", "2048")
    import importlib

    importlib.reload(cache)
    try:
        assert cache.COMPRESSION_THRESHOLD_BYTES == 2048
    finally:
        monkeypatch.delenv("COMPRESSION_THRESHOLD_BYTES", raising=False)
        importlib.reload(cache)


def test_cross_encoder_model_env_var_overrides_default(monkeypatch):
    monkeypatch.setenv("CROSS_ENCODER_MODEL", "some-other-reranker")
    import importlib

    importlib.reload(cache)
    try:
        assert cache.CROSS_ENCODER_MODEL == "some-other-reranker"
    finally:
        monkeypatch.delenv("CROSS_ENCODER_MODEL", raising=False)
        importlib.reload(cache)


def test_load_index_discards_index_when_size_mismatches_store(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "INDEX_PATH", str(tmp_path / "index.faiss"))
    monkeypatch.setattr(cache, "STORE_PATH", str(tmp_path / "prompt_store.pkl"))
    monkeypatch.setattr(cache, "INDEX_METADATA_PATH", str(tmp_path / "index_metadata.json"))

    idx = faiss.IndexFlatIP(cache.dimension)
    idx.add(np.ones((2, cache.dimension), dtype="float32"))
    cache._save_index(idx, ["only one prompt"])

    loaded_idx, loaded_store = cache._load_index()

    assert loaded_idx.ntotal == 0
    assert loaded_store == []


def test_load_index_discards_corrupted_index_file(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "INDEX_PATH", str(tmp_path / "index.faiss"))
    monkeypatch.setattr(cache, "STORE_PATH", str(tmp_path / "prompt_store.pkl"))
    monkeypatch.setattr(cache, "INDEX_METADATA_PATH", str(tmp_path / "index_metadata.json"))

    (tmp_path / "index.faiss").write_bytes(b"not a real faiss index")
    import pickle

    with open(tmp_path / "prompt_store.pkl", "wb") as f:
        pickle.dump(["hello"], f)

    loaded_idx, loaded_store = cache._load_index()

    assert loaded_idx.ntotal == 0
    assert loaded_store == []


def test_load_index_discards_corrupted_prompt_store_file(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "INDEX_PATH", str(tmp_path / "index.faiss"))
    monkeypatch.setattr(cache, "STORE_PATH", str(tmp_path / "prompt_store.pkl"))
    monkeypatch.setattr(cache, "INDEX_METADATA_PATH", str(tmp_path / "index_metadata.json"))

    idx = faiss.IndexFlatIP(cache.dimension)
    idx.add(np.ones((1, cache.dimension), dtype="float32"))
    faiss.write_index(idx, str(tmp_path / "index.faiss"))
    (tmp_path / "prompt_store.pkl").write_bytes(b"not a real pickle file")

    loaded_idx, loaded_store = cache._load_index()

    assert loaded_idx.ntotal == 0
    assert loaded_store == []


def test_forget_prompt_removes_redis_entry_and_index_vector(isolated_cache):
    cache.store_cache("prompt one", "response one")
    cache.store_cache("prompt two", "response two")

    removed = cache.forget_prompt("prompt one")

    assert removed is True
    assert cache.index.ntotal == 1
    assert cache.prompt_store == ["prompt two"]
    assert isolated_cache.get("prompt one") is None

    result, _, reason = cache.search_cache("prompt two")
    assert result == "response two"
    assert reason == "hit"


def test_forget_prompt_returns_false_for_unknown_prompt(isolated_cache):
    assert cache.forget_prompt("never cached") is False


def test_forget_prompt_deletes_redis_key_with_no_index_entry(isolated_cache, monkeypatch):
    # A prompt can end up in Redis without an index entry if the write raced
    # a reset, or was seeded directly into Redis - forget_prompt should still
    # clean up the Redis side even though prompt_store.index() finds nothing.
    isolated_cache.setex("orphan prompt", 3600, b'"orphan response"')

    removed = cache.forget_prompt("orphan prompt")

    assert removed is True
    assert isolated_cache.get("orphan prompt") is None


def test_compact_index_removes_expired_entries(isolated_cache):
    cache.store_cache("prompt one", "response one")
    cache.store_cache("prompt two", "response two")
    cache.store_cache("prompt three", "response three")
    isolated_cache.delete("prompt two")

    removed = cache.compact_index()

    assert removed == 1
    assert cache.index.ntotal == 2
    assert cache.prompt_store == ["prompt one", "prompt three"]

    result, _, _ = cache.search_cache("prompt one")
    assert result == "response one"
    result, _, _ = cache.search_cache("prompt three")
    assert result == "response three"


def test_compact_index_removes_multiple_non_contiguous_expired_entries(isolated_cache):
    for i in range(5):
        cache.store_cache(f"prompt {i}", f"response {i}")
    isolated_cache.delete("prompt 0")
    isolated_cache.delete("prompt 2")
    isolated_cache.delete("prompt 4")

    removed = cache.compact_index()

    assert removed == 3
    assert cache.index.ntotal == 2
    assert cache.prompt_store == ["prompt 1", "prompt 3"]


def test_compact_index_is_noop_when_nothing_expired(isolated_cache):
    cache.store_cache("prompt one", "response one")

    removed = cache.compact_index()

    assert removed == 0
    assert cache.index.ntotal == 1
    assert cache.prompt_store == ["prompt one"]
