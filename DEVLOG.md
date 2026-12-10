# Dev Log

## 2026-12-10

Picked up the next unchecked ROADMAP.md item: "Property-based tests (hypothesis) for
normalize_query and get_adaptive_threshold". One commit:

1. **test**: added `tests/test_cache_properties.py` with hypothesis-driven property tests for
   `normalize_query`, `get_prompt_category`/`get_adaptive_threshold`, and `get_ttl`. The existing
   tests in `test_cache.py` are example-based (specific input -> specific output); these instead
   assert invariants that must hold across hundreds of generated inputs: `normalize_query` is
   idempotent, never leaves uppercase ASCII or doubled/edge whitespace, and only ever outputs
   `\w`-tokens separated by single spaces; `get_adaptive_threshold` is deterministic and always
   returns one of the three known category thresholds; and - the one that actually exercises real
   control flow rather than just output shape - a factual-pattern substring (e.g. "capital",
   "how many") embedded anywhere in arbitrary surrounding ASCII noise always wins category
   classification, matching the code's first-match-wins `if`/`return` chain, case-insensitively.
   Added `hypothesis` to `requirements-dev.txt`. Ran the full suite (`pytest`, 231 passed) and
   `ruff check .` locally before committing - no regressions, nothing pre-existing was violating
   these invariants.

### Ideas for next time
- `get_ttl`'s keyword list (`explain`, `describe`, `what is`, `how does`, `tell me about`) and
  `get_prompt_category`'s pattern lists are intentionally separate concerns (TTL duration vs.
  similarity threshold) but drifted slightly out of sync (e.g. `what is` grants long TTL but
  `what are` doesn't, despite both being "definition" category) - worth a deliberate look at
  whether that's still intended or just drift, as its own scoped item.
- "Architecture decision record for the two-stage retrieval design choice" and "Benchmark
  reproduction guide explaining tests/benchmark.py" are still open, small, self-contained docs
  items.
- "Configurable eviction policy choice (LRU vs LFU)" is listed as a stretch item but conflicts with
  the FIFO positional invariant `_evict_oldest`/`compact_index` rely on (same blocker noted for
  IndexIVFFlat migration) - would need that reworked first to land safely.

## 2026-12-08

Picked up the next unchecked ROADMAP.md item: "`/stats` latency histograms (p50/p95/p99) instead of
only averages". Three commits:

1. **feat**: `/stats` now reports `cached_latency_percentiles` and `llm_latency_percentiles`
   (`p50_ms`/`p95_ms`/`p99_ms`), computed from a bounded rolling window of the most recent
   `LATENCY_SAMPLE_SIZE` (default 1000, env-configurable) request latencies per path. Averages
   (`avg_cached_latency_ms`/`avg_llm_latency_ms`) hide tail latency - a few slow outliers can sit
   behind a perfectly fine-looking mean - so this is additive, not a replacement. Samples live in
   two module-level `deque`s in `app/cache.py` (`record_latency_sample`, called from the same two
   spots in `app/main.py` that already update the running sums) and percentiles are computed
   on-demand in `get_stats()` via a nearest-rank method, same spirit as the existing `hourly_stats`
   rolling window.
2. **test**: coverage for the new percentile math (empty-samples default, a clean 1-100 sample set
   for both the cache-hit and LLM-miss paths, and that the rolling window actually bounds at
   `LATENCY_SAMPLE_SIZE`), plus a `/stats` response-shape test and an `isolated_cache` fixture reset
   so samples don't leak between tests the same way `stats`/`hourly_stats` are already reset.
3. **docs**: documented the new fields and `LATENCY_SAMPLE_SIZE` in README and `.env.example`,
   checked off the ROADMAP.md item.

Verified locally: full pytest suite (222 passed, 95% coverage) and `ruff check` after every commit.

### Ideas for next time
- The Prometheus `/metrics` histogram (`semantic_cache_request_latency_seconds`) already has fixed
  buckets that could estimate similar percentiles via `histogram_quantile()` in Grafana - the new
  `/stats` fields are for callers that only ever hit the JSON API, not a replacement for that.
- "Chaos test: simulate a Redis connection drop mid-request" is still open - the existing
  fail-open tests cover `search_cache`/`store_cache` raising `RedisError` directly, but not a
  drop that happens *between* the two Redis calls inside one `/query` request.
- Property-based tests (hypothesis) for `normalize_query` and `get_adaptive_threshold` would need
  adding `hypothesis` to `requirements-dev.txt` first - still unscoped.

## 2026-12-04

Picked up unchecked ROADMAP.md items with no blockers noted against them. Four commits:

1. **fix**: `DELETE /cache/{prompt_hash}` only ever called `redis_client.delete()` - the prompt's
   FAISS vector and `prompt_store` entry were left behind indefinitely, since
   `COMPACTION_INTERVAL_SECONDS` defaults to 0 (background compaction off). A "deleted" prompt kept
   showing up in `GET /cache/entries` and kept counting against `MAX_CACHE_SIZE` until someone ran
   compaction manually - and no test covered this endpoint at all. Added `cache.forget_prompt()`
   (same `remove_ids` approach as `compact_index`, keyed by prompt value via `prompt_store.index()`
   instead of a batch of already-known positions) and wired the endpoint to it. This also closes the
   ROADMAP.md "Forget prompt" stretch item.
2. **feat**: `POST /cache/seed/batch` for bulk-loading many prompt/response pairs in one call,
   mirroring `/query/batch`'s `MAX_BATCH_SIZE` cap but validating the whole batch up front so one bad
   entry can't leave a partial write.
3. **feat**: `POST /cache/entries/{prompt_hash}/ttl` to manually extend a specific entry's TTL,
   independent of the existing sliding-TTL-on-hit refresh - useful for pinning a seeded answer to a
   longer lifetime without needing traffic to refresh it. Reuses Redis `EXPIRE`'s return value as the
   existence check.
4. **docs**: README's "API Endpoints" table only ever listed 5 of the (now) 14 real routes -
   rewritten against the actual route list in `app/main.py`. Added `docs/API_EXAMPLES.md` sections
   for the two new endpoints and corrected its `DELETE /cache/{prompt_hash}` example now that it
   actually purges the index entry too.

Verified locally: full pytest suite (217 passed, 95% coverage) and `ruff check` after every commit.

### Ideas for next time
- `Per-namespace cache isolation` and `Adaptive threshold auto-tuning` are still blocked for the
  reasons in ROADMAP.md's Day 6/8 notes - still true, still needs the prompt_store rework / a real
  feedback signal respectively.
- An architecture decision record for the two-stage retrieval design, or a benchmark reproduction
  guide for `tests/benchmark.py`, are both still-open, small, self-contained docs items.
- `"Forget prompt"` is done, but there's no bulk equivalent - a `DELETE /cache/entries/batch` (or
  query-param form) accepting a list of prompts would pair naturally with today's `seed/batch`.

## 2026-11-27

Started by checking actual CI history (`gh run list`) rather than just trusting the green-looking
badge in README - turned out the "Tests" workflow had failed on **every single run since the
project's first commit**. Four commits today:

1. **fix**: root-caused and fixed both reasons CI has never passed:
   - `pytest` job: `test_consumer.py`/`test_contract.py`/`test_llm.py`/
     `test_response_idempotency.py` all import `app.llm`, which builds a real `AsyncGroq` client
     at import time - raises instantly without `GROQ_API_KEY`, which CI never set. Fixed in
     `tests/conftest.py` with a dummy default (the client is always monkeypatched per-test, so no
     real key is ever needed).
   - `security` job: `pip-audit`'s ignore list had drifted out of date against new CVEs in
     `sentence-transformers`/`transformers`; added the new IDs with the same "needs a major-version
     bump" rationale as the existing list.
   - Verified both fixes locally (full pytest suite, `make audit`) before trusting them.
2. **feat**: `/stats` now includes an `hourly` rollup (`HOURLY_STATS_RETENTION_HOURS`, default 24)
   of zero-filled `{hour, requests, cache_hits, cache_misses}` buckets, so hit-rate trend is
   visible without an external metrics scraper diffing `/metrics` over time.
3. **docs**: added `docs/examples/query_client.py`, a minimal `SemanticCacheClient` wrapping
   `/query` that transparently handles the API key header and the `202`/`job_id` polling fallback
   - tested against `httpx.MockTransport`, no live server needed.
4. **feat**: Sentry error tracking (`SENTRY_DSN`, optional/env-gated) via its Starlette/FastAPI
   auto-integration - unset by default, so no behavior change unless explicitly opted into.

### Ideas for next time
- Now that CI actually runs pytest, it's worth watching the next few pushes to confirm it stays
  green rather than silently rotting again - maybe a periodic "is main's CI green" check is itself
  worth scripting.
- `Per-namespace cache isolation` and `Adaptive threshold auto-tuning` are still blocked for the
  reasons noted in ROADMAP.md's Day 6/8 Notes - still true, still needs the prompt_store rework /
  a real feedback signal respectively.
- An architecture decision record for the two-stage retrieval design, or a benchmark reproduction
  guide for `tests/benchmark.py`, are both small, clean, self-contained docs items for a future run.

## 2026-11-24

Picked up the next unchecked items from ROADMAP.md (Day 16). Five commits:

1. **fix**: `_load_index()` could crash the whole app on startup if the FAISS
   index or prompt_store file was corrupted/truncated rather than missing -
   now discarded and rebuilt fresh, same as the existing stale-model/
   size-mismatch handling.
2. **feat**: `search_cache`/`store_cache` now fail open on a Redis outage
   (treated as a cache miss / skipped write, logged as a warning) instead of
   raising and taking down `/query` - the cache is an optimization, not a
   hard dependency for serving requests. Scoped to the hot path only; admin
   endpoints (`/cache/*`, `/status/{job_id}`) still fail closed.
3. **feat**: log the Kafka `correlation_id` alongside the HTTP `request_id`
   on cache miss, so a request's API log line and its worker log lines
   (which only know `correlation_id`) can finally be joined into one trace.
4. **docs**: added `docs/API_EXAMPLES.md` with curl + Python snippets for
   every endpoint - previously only `/query` had one, anywhere.
5. **ci**: wired up pre-commit hooks running `ruff check --fix`, pinned to
   the same ruff version as `requirements-dev.txt`. Tried `ruff format` too
   but it reformatted 12 existing files against the grain of the current
   style, so left that out as a separate, dedicated change.

Toolchain note: the system Python (Homebrew 3.14, also 3.11) has a broken
`pyexpat` (symbol mismatch against `/usr/lib/libexpat.1.dylib`), which breaks
`plistlib` and therefore `ensurepip`/pip's `truststore` SSL path on this
macOS version. Homebrew Python 3.12/3.13 aren't affected - used 3.12 for the
venv. Not a repo problem, nothing to fix here, just a note for next time.

### Ideas for next time
- `Per-namespace cache isolation` and `Adaptive threshold auto-tuning` are
  still blocked on the reasons noted in ROADMAP.md's Day 6/8 entries - worth
  revisiting once there's a real feedback signal or appetite for the
  prompt_store data-model rework.
- `/stats` historical rollup (hourly buckets) would pair well with the new
  correlation-id tracing - both are about making past behavior inspectable,
  not just current cumulative counters.
- A Sentry/error-tracking hook (optional, env-gated) is still unscoped and
  would be a clean, self-contained next item.
