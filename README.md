# 🧠 LLM Semantic Cache

[![CI](https://github.com/kaipbergen/semantic-cache/actions/workflows/test.yml/badge.svg)](https://github.com/kaipbergen/semantic-cache/actions)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)

A production-grade semantic caching layer for LLM APIs that reduces response latency by **94%** and cuts API costs by **40%** using two-stage vector retrieval and cross-encoder reranking.

## 🎯 Project Highlights

Every LLM API call costs money and takes ~1 second. When users ask semantically similar questions, why pay twice? This system intercepts requests, finds semantically equivalent cached responses, and serves them in **58ms** instead of **1020ms**.

- **Two-stage retrieval** — fast FAISS bi-encoder search + precise cross-encoder reranking (industry-standard RAG pattern)
- **Adaptive thresholds** — different similarity cutoffs per query type (factual vs explanatory)
- **Persistent cache** — FAISS index + Redis survive Docker restarts via named volumes
- **60% cache hit rate** on real-world query benchmarks

## 🏗️ Architecture

```
User Request
      ↓
Query Normalization (lowercase, punctuation removal, abbreviation expansion)
      ↓
Bi-encoder Embedding (multi-qa-mpnet-base-dot-v1)
      ↓
FAISS Vector Search → top-5 candidates
      ↓
Adaptive Threshold Filter (0.76 factual / 0.82 definition / 0.90 exact)
      ↓
Cross-encoder Reranking (ms-marco-MiniLM-L-6-v2)
      ↓
Cache Hit?  → Redis → return (58ms avg)
Cache Miss? → Groq LLM → store → return (1020ms avg)
```

## 🔧 Tech Stack

| Component | Technology | Purpose |
|-----------|-----------|---------|
| API | FastAPI + AsyncGroq | Non-blocking REST endpoints |
| Bi-encoder | multi-qa-mpnet-base-dot-v1 | Fast semantic similarity (768-dim) |
| Cross-encoder | ms-marco-MiniLM-L-6-v2 | Precise reranking of top candidates |
| Vector index | FAISS IndexFlatIP | Cosine similarity search |
| Cache store | Redis 7 (AOF) | Persistent response storage with TTL |
| LLM backend | Groq (llama-3.1-8b-instant) | Fast inference fallback |
| Deploy | Docker Compose + named volumes | Persistent cache across restarts |

## 📊 Benchmark Results

```
Phase 1: Populate cache with 10 seed queries
Phase 2: Test 20 semantically similar queries

Cache Hit Rate:       60.0%
Avg Cached Latency:   58ms
Avg LLM Latency:      1020ms
Latency Reduction:    94.3%
Est. Cost Savings:    40%
```

## 🎓 Key Implementation Details

### 1️⃣ Two-Stage Retrieval
```
Stage 1 — Bi-encoder (fast):
  query → embedding → FAISS → top-5 candidates in ~5ms

Stage 2 — Cross-encoder (precise):
  (query, candidate) pairs → reranker → best match score
  Only runs on 5 candidates, not entire index
```

### 2️⃣ Adaptive Similarity Threshold
```python
def get_adaptive_threshold(prompt: str) -> float:
    if any(p in prompt for p in ["capital", "who invented", "speed of"]):
        return 0.90  # factual — high precision required
    if any(p in prompt for p in ["what is", "define"]):
        return 0.82  # definition — medium threshold
    if any(p in prompt for p in ["explain", "how does"]):
        return 0.76  # explanatory — paraphrases acceptable
    return 0.82
```

### 3️⃣ Cache Hit Example
```
Query 1: "What is machine learning?"     → LLM call (1006ms)
Query 2: "Explain machine learning"      → Cache HIT (68ms) ✅
Query 3: "Can you explain what ML is?"   → Cache HIT (57ms) ✅
Query 4: "Tell me about artificial intelligence" → Cache HIT (58ms) ✅
```

### 4️⃣ Persistent Cache
```yaml
volumes:
  faiss_data:   # FAISS index survives restarts
  redis_data:   # Redis AOF persistence
```

### 5️⃣ Reliability
- **Redis outage fails open**: if Redis is unreachable during a `/query` lookup or write, the cache
  treats it as a miss (`cache_reason: "redis_unavailable"`) and falls through to the LLM instead of
  erroring out. Direct cache-management endpoints (`/cache/*`, `/status/{job_id}`) still surface an
  error, since there's no meaningful fallback for an endpoint whose whole job is reading/writing
  the cache.
- **A corrupted or unreadable FAISS index/prompt_store on startup** is discarded in favor of an
  empty index rather than crashing the app, the same way a bi-encoder-model mismatch already was.

### 6️⃣ Historical Stats
`/stats` includes an `hourly` array (`HOURLY_STATS_RETENTION_HOURS`, default 24) of
`{hour, requests, cache_hits, cache_misses}` buckets, zero-filled for hours with no traffic, so a
dashboard can chart hit-rate trend over time instead of only the cumulative totals already in the
rest of the response.

### 7️⃣ Latency Percentiles
`/stats` reports `cached_latency_percentiles` and `llm_latency_percentiles` (`p50_ms`, `p95_ms`,
`p99_ms`), each computed from the most recent `LATENCY_SAMPLE_SIZE` (default 1000) requests on that
path. Averages hide tail latency - a handful of slow outliers can sit behind a perfectly reasonable
`avg_cached_latency_ms`; percentiles surface them.

### 8️⃣ Error Tracking
Setting `SENTRY_DSN` enables [Sentry](https://sentry.io) error tracking via its Starlette/FastAPI
auto-integration - unset (the default) and it's entirely disabled, no behavior change, no network
calls. `SENTRY_TRACES_SAMPLE_RATE` (default `0.0`) controls what fraction of requests also get
performance tracing.

## 🚀 Quick Start

```bash
git clone https://github.com/kaipbergen/semantic-cache
cd semantic-cache
cp .env.example .env
# Add GROQ_API_KEY to .env
docker-compose up --build
```

Open `http://localhost:8000/docs` for Swagger UI.

## 📋 API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/query` | Semantic cache lookup + LLM fallback |
| `POST` | `/query/batch` | Look up multiple prompts in one call |
| `POST` | `/cache/seed` | Insert a prompt→response pair directly, bypassing Kafka |
| `POST` | `/cache/seed/batch` | Bulk-insert many prompt→response pairs in one call |
| `GET` | `/cache/entries` | Paginated list of cached prompts and their TTLs |
| `GET` | `/cache/entries/{key}` | Full record (prompt, response, TTL) for one entry |
| `POST` | `/cache/entries/{key}/ttl` | Manually extend a specific entry's TTL |
| `DELETE` | `/cache` | Clear the entire cache |
| `DELETE` | `/cache/{key}` | Delete one entry (Redis value + its FAISS vector) |
| `GET` | `/status/{job_id}` | Poll result of a cache-miss job that timed out on `/query` |
| `GET` | `/stats` | Hit rate, latency breakdown + percentiles, cost savings, hourly trend |
| `GET` | `/metrics` | Prometheus metrics |
| `GET` | `/health` | Shallow health check |
| `GET` | `/health/deep` | Deep health check (Redis, FAISS index, Kafka broker) |

### Example request

```bash
curl -X POST http://localhost:8000/query \
  -H "Content-Type: application/json" \
  -d '{"prompt": "What is machine learning?"}'
```

See [`docs/API_EXAMPLES.md`](docs/API_EXAMPLES.md) for curl + Python examples of every endpoint,
or [`docs/examples/query_client.py`](docs/examples/query_client.py) for a minimal, runnable
Python client wrapping `/query` (handles the API key header and the `202`/job-polling fallback).

## 📈 Run Benchmarks

```bash
python3 -m venv venv && source venv/bin/activate
pip install httpx
python3 tests/benchmark.py
```

## 🔗 Related Projects

The Redis backend used in this project is implemented from scratch in [LiteKV](https://github.com/kaipbergen/litekv) — a C++17 distributed key-value store with epoll, AOF persistence, and master-replica replication.
