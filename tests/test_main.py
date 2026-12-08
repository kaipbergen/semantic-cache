import asyncio

import pytest
from fastapi import HTTPException


def test_query_rejects_empty_prompt(api_client):
    response = api_client.post("/query", json={"prompt": ""})
    assert response.status_code == 400


def test_query_rejects_whitespace_only_prompt(api_client):
    response = api_client.post("/query", json={"prompt": "   \t\n  "})
    assert response.status_code == 400


def test_query_rejects_prompt_over_max_length(api_client):
    import app.main as main_module

    response = api_client.post("/query", json={"prompt": "a" * (main_module.MAX_PROMPT_LENGTH + 1)})
    assert response.status_code == 413


def test_query_allows_prompt_at_max_length(api_client, monkeypatch):
    import app.main as main_module

    # Cache miss on an unresolved Kafka round trip would block for the full
    # RESPONSE_TIMEOUT_SECONDS; shrink it so the test only checks that the
    # length check itself didn't reject the request.
    monkeypatch.setattr(main_module, "RESPONSE_TIMEOUT_SECONDS", 0.05)
    response = api_client.post("/query", json={"prompt": "a" * main_module.MAX_PROMPT_LENGTH})
    assert response.status_code == 202


def test_seed_cache_then_query_is_a_hit(api_client):
    seed_response = api_client.post(
        "/cache/seed", json={"prompt": "What is the capital of France?", "response": "Paris"}
    )
    assert seed_response.status_code == 201

    query_response = api_client.post("/query", json={"prompt": "What is the capital of France?"})
    assert query_response.status_code == 200
    body = query_response.json()
    assert body["cached"] is True
    assert body["response"] == "Paris"
    assert body["similarity"] is not None
    assert body["latency_ms"] is not None
    assert body["cache_reason"] == "hit"

    entries = api_client.get("/cache/entries").json()
    assert entries["total"] == 1
    assert entries["entries"][0]["prompt"] == "What is the capital of France?"


def test_seed_cache_rejects_empty_prompt(api_client):
    response = api_client.post("/cache/seed", json={"prompt": "  ", "response": "Paris"})
    assert response.status_code == 400


def test_seed_cache_rejects_prompt_over_max_length(api_client):
    import app.main as main_module

    response = api_client.post(
        "/cache/seed",
        json={"prompt": "a" * (main_module.MAX_PROMPT_LENGTH + 1), "response": "x"},
    )
    assert response.status_code == 413


def test_seed_cache_batch_stores_all_entries(api_client):
    response = api_client.post(
        "/cache/seed/batch",
        json={
            "entries": [
                {"prompt": "What is the capital of France?", "response": "Paris"},
                {"prompt": "Explain gravity", "response": "It pulls things down"},
            ]
        },
    )
    assert response.status_code == 201
    assert response.json() == {"message": "Cache entries seeded", "count": 2}

    entries = api_client.get("/cache/entries").json()
    assert entries["total"] == 2


def test_seed_cache_batch_rejects_empty_entries_list(api_client):
    response = api_client.post("/cache/seed/batch", json={"entries": []})
    assert response.status_code == 400


def test_seed_cache_batch_rejects_batch_over_max_size(api_client):
    import app.main as main_module

    entries = [{"prompt": f"prompt {i}", "response": f"response {i}"} for i in range(main_module.MAX_BATCH_SIZE + 1)]
    response = api_client.post("/cache/seed/batch", json={"entries": entries})
    assert response.status_code == 413


def test_seed_cache_batch_rejects_entry_over_max_prompt_length(api_client):
    import app.main as main_module

    response = api_client.post(
        "/cache/seed/batch",
        json={"entries": [{"prompt": "a" * (main_module.MAX_PROMPT_LENGTH + 1), "response": "x"}]},
    )
    assert response.status_code == 413


def test_seed_cache_batch_is_all_or_nothing_on_invalid_entry(api_client):
    response = api_client.post(
        "/cache/seed/batch",
        json={
            "entries": [
                {"prompt": "valid prompt", "response": "valid response"},
                {"prompt": "   ", "response": "blank prompt"},
            ]
        },
    )
    assert response.status_code == 400

    entries = api_client.get("/cache/entries").json()
    assert entries["total"] == 0


def test_list_cache_entries_returns_seeded_prompts_with_ttl(api_client):
    api_client.post("/cache/seed", json={"prompt": "What is the capital of France?", "response": "Paris"})
    api_client.post("/cache/seed", json={"prompt": "Explain gravity", "response": "It pulls things down"})

    response = api_client.get("/cache/entries")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    prompts = {entry["prompt"] for entry in body["entries"]}
    assert prompts == {"What is the capital of France?", "Explain gravity"}
    assert all(entry["ttl_seconds"] > 0 for entry in body["entries"])


def test_list_cache_entries_pagination(api_client):
    for i in range(5):
        api_client.post("/cache/seed", json={"prompt": f"prompt {i}", "response": f"response {i}"})

    response = api_client.get("/cache/entries", params={"limit": 2, "offset": 3})
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 5
    assert body["limit"] == 2
    assert body["offset"] == 3
    assert len(body["entries"]) == 2


def test_list_cache_entries_rejects_invalid_pagination(api_client):
    response = api_client.get("/cache/entries", params={"limit": 0})
    assert response.status_code == 400


def test_get_cache_entry_returns_full_record(api_client):
    import urllib.parse

    api_client.post("/cache/seed", json={"prompt": "What is the capital of France?", "response": "Paris"})

    response = api_client.get(
        f"/cache/entries/{urllib.parse.quote('What is the capital of France?', safe='')}"
    )
    assert response.status_code == 200
    body = response.json()
    assert body["prompt"] == "What is the capital of France?"
    assert body["response"] == "Paris"
    assert body["ttl_seconds"] > 0
    assert body["indexed"] is True


def test_get_cache_entry_returns_404_for_missing_prompt(api_client):
    response = api_client.get("/cache/entries/never seeded")
    assert response.status_code == 404


def test_extend_cache_entry_ttl_updates_expiration(api_client):
    api_client.post("/cache/seed", json={"prompt": "ping", "response": "pong"})

    response = api_client.post("/cache/entries/ping/ttl", json={"ttl_seconds": 999})
    assert response.status_code == 200
    assert response.json() == {"message": "TTL updated", "prompt": "ping", "ttl_seconds": 999}

    entry = api_client.get("/cache/entries/ping").json()
    assert entry["ttl_seconds"] == 999


def test_extend_cache_entry_ttl_returns_404_for_missing_prompt(api_client):
    response = api_client.post("/cache/entries/never seeded/ttl", json={"ttl_seconds": 999})
    assert response.status_code == 404


def test_extend_cache_entry_ttl_rejects_non_positive_value(api_client):
    api_client.post("/cache/seed", json={"prompt": "ping", "response": "pong"})

    response = api_client.post("/cache/entries/ping/ttl", json={"ttl_seconds": 0})
    assert response.status_code == 400


def test_delete_cache_entry_removes_it_from_listing_and_index(api_client, monkeypatch):
    import urllib.parse

    import app.main as main_module

    monkeypatch.setattr(main_module, "RESPONSE_TIMEOUT_SECONDS", 0.05)

    api_client.post("/cache/seed", json={"prompt": "What is the capital of France?", "response": "Paris"})
    api_client.post("/cache/seed", json={"prompt": "Explain gravity", "response": "It pulls things down"})

    response = api_client.delete(
        f"/cache/{urllib.parse.quote('What is the capital of France?', safe='')}"
    )
    assert response.status_code == 200
    assert response.json() == {"message": "Deleted cache entry", "key": "What is the capital of France?"}

    entries = api_client.get("/cache/entries").json()
    assert entries["total"] == 1
    assert entries["entries"][0]["prompt"] == "Explain gravity"

    # The deleted prompt should no longer surface as a cache hit either -
    # not just missing from the listing.
    query_response = api_client.post("/query", json={"prompt": "What is the capital of France?"})
    assert query_response.status_code == 202
    assert query_response.json()["cached"] is False


def test_delete_cache_entry_returns_404_for_missing_prompt(api_client):
    response = api_client.delete("/cache/never seeded")
    assert response.status_code == 404


def test_rate_limit_blocks_requests_once_bucket_is_exhausted(api_client, monkeypatch):
    import app.main as main_module

    monkeypatch.setattr(main_module, "RATE_LIMIT_CAPACITY", 2)
    monkeypatch.setattr(main_module, "RATE_LIMIT_REFILL_PER_SECOND", 0)
    monkeypatch.setattr(main_module, "rate_limit_buckets", {})

    api_client.post("/cache/seed", json={"prompt": "ping", "response": "pong"})

    first = api_client.post("/query", json={"prompt": "ping"})
    second = api_client.post("/query", json={"prompt": "ping"})
    third = api_client.post("/query", json={"prompt": "ping"})

    assert first.status_code == 200
    assert second.status_code == 200
    assert third.status_code == 429


def test_http_exception_uses_structured_error_schema(api_client):
    response = api_client.post("/query", json={"prompt": ""})
    assert response.status_code == 400
    body = response.json()
    assert body == {"error": {"code": 400, "message": "prompt must not be empty"}}


def test_http_exception_404_uses_structured_error_schema(api_client):
    response = api_client.get("/status/nonexistent-job")
    assert response.status_code == 404
    body = response.json()
    assert body == {"error": {"code": 404, "message": "Job not found"}}


def test_health_reports_version_and_uptime(api_client):
    import app.main as main_module

    response = api_client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["version"] == main_module.APP_VERSION
    assert body["uptime_seconds"] >= 0


def test_response_includes_generated_x_request_id_header(api_client):
    response = api_client.get("/health")
    assert "X-Request-ID" in response.headers
    assert len(response.headers["X-Request-ID"]) > 0


def test_response_echoes_incoming_x_request_id_header(api_client):
    response = api_client.get("/health", headers={"X-Request-ID": "my-custom-id"})
    assert response.headers["X-Request-ID"] == "my-custom-id"


def test_query_rejects_out_of_range_timeout_override(api_client):
    import app.main as main_module

    response = api_client.post(
        "/query",
        json={"prompt": "ping"},
        params={"timeout": main_module.MAX_TIMEOUT_OVERRIDE_SECONDS + 1},
    )
    assert response.status_code == 400


def test_query_rejects_non_positive_timeout_override(api_client):
    response = api_client.post("/query", json={"prompt": "ping"}, params={"timeout": 0})
    assert response.status_code == 400


def test_cache_miss_resolves_via_kafka_response(api_client, monkeypatch):
    import json

    import app.main as main_module

    async def fake_send_and_wait(topic, value):
        data = json.loads(value.decode())
        correlation_id = data["correlation_id"]
        future = main_module.pending_requests.get(correlation_id)
        if future and not future.done():
            future.set_result(
                {"correlation_id": correlation_id, "prompt": data["prompt"], "response": "mocked llm answer"}
            )

    monkeypatch.setattr(main_module.producer, "send_and_wait", fake_send_and_wait)

    response = api_client.post("/query", json={"prompt": "uncached prompt xyz"})
    assert response.status_code == 200
    body = response.json()
    assert body["cached"] is False
    assert body["response"] == "mocked llm answer"
    assert body["latency_ms"] is not None


def test_cache_miss_logs_correlation_id_joinable_with_request_id(api_client, monkeypatch, capsys):
    import json

    import app.main as main_module

    async def fake_send_and_wait(topic, value):
        data = json.loads(value.decode())
        correlation_id = data["correlation_id"]
        future = main_module.pending_requests.get(correlation_id)
        if future and not future.done():
            future.set_result(
                {"correlation_id": correlation_id, "prompt": data["prompt"], "response": "mocked llm answer"}
            )

    monkeypatch.setattr(main_module.producer, "send_and_wait", fake_send_and_wait)

    response = api_client.post(
        "/query",
        json={"prompt": "trace me through kafka"},
        headers={"X-Request-ID": "http-request-id-123"},
    )
    assert response.status_code == 200

    captured = capsys.readouterr()
    log_lines = [json.loads(line) for line in captured.out.splitlines() if line.strip().startswith("{")]
    dispatch_logs = [line for line in log_lines if "dispatching to Kafka" in line["message"]]

    assert len(dispatch_logs) == 1
    entry = dispatch_logs[0]
    # Same contextvar-backed request_id as the rest of this HTTP request's
    # log lines, plus the distinct Kafka correlation_id as an extra field -
    # together they join this API log line to the worker's log lines for
    # the same logical request.
    assert entry["request_id"] == "http-request-id-123"
    assert entry["extra"]["correlation_id"]
    assert entry["extra"]["correlation_id"] != entry["request_id"]


def test_cache_miss_llm_error_returns_502(api_client, monkeypatch):
    import json

    import app.main as main_module

    async def fake_send_and_wait(topic, value):
        data = json.loads(value.decode())
        correlation_id = data["correlation_id"]
        future = main_module.pending_requests.get(correlation_id)
        if future and not future.done():
            future.set_result({"correlation_id": correlation_id, "error": "llm call failed"})

    monkeypatch.setattr(main_module.producer, "send_and_wait", fake_send_and_wait)

    response = api_client.post("/query", json={"prompt": "another uncached prompt"})
    assert response.status_code == 502
    assert response.json() == {"error": {"code": 502, "message": "llm call failed"}}


def test_slow_llm_call_logs_warning_above_threshold(api_client, monkeypatch, capsys):
    import json

    import app.main as main_module

    monkeypatch.setattr(main_module, "SLOW_QUERY_THRESHOLD_MS", 0)

    async def fake_send_and_wait(topic, value):
        data = json.loads(value.decode())
        correlation_id = data["correlation_id"]
        future = main_module.pending_requests.get(correlation_id)
        if future and not future.done():
            future.set_result(
                {"correlation_id": correlation_id, "prompt": data["prompt"], "response": "slow answer"}
            )

    monkeypatch.setattr(main_module.producer, "send_and_wait", fake_send_and_wait)

    response = api_client.post("/query", json={"prompt": "slow uncached prompt"})
    assert response.status_code == 200

    captured = capsys.readouterr()
    log_lines = [json.loads(line) for line in captured.out.splitlines() if line.strip().startswith("{")]
    slow_query_logs = [line for line in log_lines if "Slow LLM call" in line["message"]]
    assert len(slow_query_logs) == 1
    assert slow_query_logs[0]["level"] == "WARNING"
    assert slow_query_logs[0]["extra"]["prompt"] == "slow uncached prompt"
    assert slow_query_logs[0]["request_id"]


def test_slow_llm_call_log_sanitizes_control_chars_in_prompt(api_client, monkeypatch, capsys):
    import json

    import app.main as main_module

    monkeypatch.setattr(main_module, "SLOW_QUERY_THRESHOLD_MS", 0)
    malicious_prompt = "hello\x1b[31m\ninjected line"

    async def fake_send_and_wait(topic, value):
        data = json.loads(value.decode())
        correlation_id = data["correlation_id"]
        future = main_module.pending_requests.get(correlation_id)
        if future and not future.done():
            future.set_result(
                {"correlation_id": correlation_id, "prompt": data["prompt"], "response": "slow answer"}
            )

    monkeypatch.setattr(main_module.producer, "send_and_wait", fake_send_and_wait)

    response = api_client.post("/query", json={"prompt": malicious_prompt})
    assert response.status_code == 200

    captured = capsys.readouterr()
    log_lines = [json.loads(line) for line in captured.out.splitlines() if line.strip().startswith("{")]
    slow_query_logs = [line for line in log_lines if "Slow LLM call" in line["message"]]
    assert len(slow_query_logs) == 1
    logged_prompt = slow_query_logs[0]["extra"]["prompt"]
    assert "\x1b" not in logged_prompt
    assert "\n" not in logged_prompt
    assert logged_prompt == "hello\\x1b[31m\\x0ainjected line"


def test_fast_llm_call_does_not_log_slow_query_warning(api_client, monkeypatch, capsys):
    import json

    import app.main as main_module

    monkeypatch.setattr(main_module, "SLOW_QUERY_THRESHOLD_MS", 60_000)

    async def fake_send_and_wait(topic, value):
        data = json.loads(value.decode())
        correlation_id = data["correlation_id"]
        future = main_module.pending_requests.get(correlation_id)
        if future and not future.done():
            future.set_result(
                {"correlation_id": correlation_id, "prompt": data["prompt"], "response": "fast answer"}
            )

    monkeypatch.setattr(main_module.producer, "send_and_wait", fake_send_and_wait)

    response = api_client.post("/query", json={"prompt": "fast uncached prompt"})
    assert response.status_code == 200

    captured = capsys.readouterr()
    assert "[slow-query]" not in captured.out


def test_query_honors_timeout_override_on_cache_miss(api_client):
    import time

    start = time.time()
    response = api_client.post("/query", json={"prompt": "uncached prompt"}, params={"timeout": 0.05})
    elapsed = time.time() - start

    assert response.status_code == 202
    assert elapsed < 1.0


def test_status_polling_returns_done_after_worker_completes(api_client, monkeypatch):
    import json

    import app.main as main_module

    monkeypatch.setattr(main_module, "RESPONSE_TIMEOUT_SECONDS", 0.05)
    response = api_client.post("/query", json={"prompt": "slow uncached prompt"})
    assert response.status_code == 202
    job_id = response.json()["job_id"]

    processing = api_client.get(f"/status/{job_id}")
    assert processing.status_code == 200
    assert processing.json() == {"status": "processing"}

    # Simulates app/consumer.py writing the final status once the LLM call
    # returns - the worker process is the actual writer in production, but
    # its effect on this shared Redis key is what /status polls for.
    main_module.redis_client.setex(
        f"status:{job_id}", 300, json.dumps({"status": "done", "response": "the answer"})
    )

    done = api_client.get(f"/status/{job_id}")
    assert done.status_code == 200
    assert done.json() == {"status": "done", "response": "the answer"}


def test_status_polling_returns_error_after_worker_fails(api_client, monkeypatch):
    import json

    import app.main as main_module

    monkeypatch.setattr(main_module, "RESPONSE_TIMEOUT_SECONDS", 0.05)
    response = api_client.post("/query", json={"prompt": "another slow uncached prompt"})
    assert response.status_code == 202
    job_id = response.json()["job_id"]

    main_module.redis_client.setex(
        f"status:{job_id}", 300, json.dumps({"status": "error", "error": "llm call failed"})
    )

    errored = api_client.get(f"/status/{job_id}")
    assert errored.status_code == 200
    assert errored.json() == {"status": "error", "error": "llm call failed"}


def test_health_deep_reports_healthy_when_all_checks_pass(api_client):
    response = api_client.get("/health/deep")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["checks"]["redis"] is True
    assert body["checks"]["faiss_index"] is True
    assert body["checks"]["kafka"] is True


def test_health_deep_reports_unhealthy_when_redis_ping_fails(api_client, monkeypatch):
    import app.main as main_module

    def failing_ping():
        raise ConnectionError("redis down")

    monkeypatch.setattr(main_module.redis_client, "ping", failing_ping)

    response = api_client.get("/health/deep")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "unhealthy"
    assert body["checks"]["redis"] is False


def test_api_key_not_required_when_unset(api_client):
    response = api_client.get("/health")
    assert response.status_code == 200


def test_api_key_rejects_missing_key_when_configured(api_client, monkeypatch):
    import app.main as main_module

    monkeypatch.setattr(main_module, "API_KEY", "secret123")
    response = api_client.get("/stats")
    assert response.status_code == 401
    assert response.json() == {"error": {"code": 401, "message": "Invalid or missing API key"}}


def test_api_key_rejects_wrong_key_when_configured(api_client, monkeypatch):
    import app.main as main_module

    monkeypatch.setattr(main_module, "API_KEY", "secret123")
    response = api_client.get("/stats", headers={"X-API-Key": "wrong"})
    assert response.status_code == 401


def test_api_key_allows_correct_key_when_configured(api_client, monkeypatch):
    import app.main as main_module

    monkeypatch.setattr(main_module, "API_KEY", "secret123")
    response = api_client.get("/stats", headers={"X-API-Key": "secret123"})
    assert response.status_code == 200


def test_api_key_exempts_health_endpoint_even_when_configured(api_client, monkeypatch):
    import app.main as main_module

    monkeypatch.setattr(main_module, "API_KEY", "secret123")
    response = api_client.get("/health")
    assert response.status_code == 200


def test_cors_preflight_request_is_allowed(api_client):
    response = api_client.options(
        "/query",
        headers={
            "Origin": "https://example.com",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "*"


def test_cors_headers_present_on_actual_response(api_client):
    response = api_client.get("/health", headers={"Origin": "https://example.com"})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "*"


def test_cors_allowed_origins_env_var_is_parsed_into_a_list(monkeypatch):
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://a.com, https://b.com")
    import importlib

    import app.main as main_module

    importlib.reload(main_module)
    try:
        assert main_module.CORS_ALLOWED_ORIGINS == ["https://a.com", "https://b.com"]
    finally:
        monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
        importlib.reload(main_module)


def test_bypass_cache_skips_hit_and_falls_through_to_llm_path(api_client, monkeypatch):
    import app.main as main_module

    monkeypatch.setattr(main_module, "RESPONSE_TIMEOUT_SECONDS", 0.05)
    api_client.post(
        "/cache/seed", json={"prompt": "What is the capital of France?", "response": "Paris"}
    )

    response = api_client.post(
        "/query", json={"prompt": "What is the capital of France?"}, params={"bypass_cache": "true"}
    )
    assert response.status_code == 202
    body = response.json()
    assert body["cached"] is False


def test_bypass_cache_false_still_returns_cache_hit(api_client):
    api_client.post(
        "/cache/seed", json={"prompt": "What is the capital of France?", "response": "Paris"}
    )

    response = api_client.post(
        "/query", json={"prompt": "What is the capital of France?"}, params={"bypass_cache": "false"}
    )
    assert response.status_code == 200
    assert response.json()["cached"] is True


def test_clear_cache_resets_index_and_redis_together(api_client, monkeypatch):
    import app.main as main_module

    api_client.post("/cache/seed", json={"prompt": "What is the capital of France?", "response": "Paris"})
    api_client.post("/cache/seed", json={"prompt": "Explain gravity", "response": "It pulls things down"})

    entries_before = api_client.get("/cache/entries").json()
    assert entries_before["total"] == 2

    response = api_client.delete("/cache")
    assert response.status_code == 200
    assert response.json() == {"message": "Cache cleared", "deleted": "all"}

    entries_after = api_client.get("/cache/entries").json()
    assert entries_after["total"] == 0

    stats_after = api_client.get("/stats").json()
    assert stats_after["total_cached_prompts"] == 0

    monkeypatch.setattr(main_module, "RESPONSE_TIMEOUT_SECONDS", 0.05)
    query_response = api_client.post("/query", json={"prompt": "What is the capital of France?"})
    assert query_response.status_code == 202
    assert query_response.json()["cached"] is False


def test_query_batch_returns_hit_and_miss_results(api_client):
    api_client.post(
        "/cache/seed", json={"prompt": "What is the capital of France?", "response": "Paris"}
    )

    response = api_client.post(
        "/query/batch",
        json={"prompts": ["What is the capital of France?", "completely unrelated text xyz"]},
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body) == 2
    assert body[0]["prompt"] == "What is the capital of France?"
    assert body[0]["cached"] is True
    assert body[0]["response"] == "Paris"
    assert body[1]["prompt"] == "completely unrelated text xyz"
    assert body[1]["cached"] is False
    assert body[1]["response"] is None


def test_query_batch_rejects_empty_prompt_list(api_client):
    response = api_client.post("/query/batch", json={"prompts": []})
    assert response.status_code == 400


def test_query_batch_rejects_blank_prompt_in_list(api_client):
    response = api_client.post("/query/batch", json={"prompts": ["valid", "   "]})
    assert response.status_code == 400


def test_query_batch_rejects_prompt_over_max_length(api_client):
    import app.main as main_module

    response = api_client.post(
        "/query/batch",
        json={"prompts": ["valid", "a" * (main_module.MAX_PROMPT_LENGTH + 1)]},
    )
    assert response.status_code == 413


def test_query_batch_rejects_over_max_batch_size(api_client, monkeypatch):
    import app.main as main_module

    monkeypatch.setattr(main_module, "MAX_BATCH_SIZE", 2)
    response = api_client.post("/query/batch", json={"prompts": ["a", "b", "c"]})
    assert response.status_code == 413


def test_query_rejects_with_503_when_pending_requests_is_saturated(api_client, monkeypatch):
    import app.main as main_module

    monkeypatch.setattr(main_module, "MAX_PENDING_REQUESTS", 1)
    monkeypatch.setitem(main_module.pending_requests, "already-pending", asyncio.get_event_loop().create_future())

    response = api_client.post("/query", json={"prompt": "uncached prompt under load"})
    assert response.status_code == 503
    assert response.json() == {
        "error": {"code": 503, "message": "Server is at capacity, please retry shortly"}
    }


def test_query_allowed_again_once_pending_requests_drops_below_limit(api_client, monkeypatch):
    import app.main as main_module

    monkeypatch.setattr(main_module, "MAX_PENDING_REQUESTS", 1)

    async def fake_send_and_wait(topic, value):
        import json

        data = json.loads(value.decode())
        correlation_id = data["correlation_id"]
        # Mirror handle_response_message: pop before resolving, since that's
        # what actually removes the entry from pending_requests in production.
        future = main_module.pending_requests.pop(correlation_id, None)
        if future and not future.done():
            future.set_result(
                {"correlation_id": correlation_id, "prompt": data["prompt"], "response": "answer"}
            )

    monkeypatch.setattr(main_module.producer, "send_and_wait", fake_send_and_wait)

    response = api_client.post("/query", json={"prompt": "uncached prompt below limit"})
    assert response.status_code == 200
    assert main_module.pending_requests == {}


def test_stats_includes_consumer_lag(api_client):
    response = api_client.get("/stats")
    assert response.status_code == 200
    assert response.json()["consumer_lag"] == {"total_lag": 0, "per_partition": {}}


def test_stats_includes_hourly_rollup(api_client):
    response = api_client.get("/stats")
    assert response.status_code == 200
    hourly = response.json()["hourly"]
    assert len(hourly) == 24
    assert all({"hour", "requests", "cache_hits", "cache_misses"} <= h.keys() for h in hourly)


def test_stats_includes_latency_percentiles(api_client):
    response = api_client.get("/stats")
    assert response.status_code == 200
    body = response.json()
    for key in ("cached_latency_percentiles", "llm_latency_percentiles"):
        assert body[key].keys() == {"p50_ms", "p95_ms", "p99_ms"}


def test_stats_reports_none_consumer_lag_when_kafka_call_fails(api_client, monkeypatch):
    import app.main as main_module

    async def failing_get_consumer_lag(group_id, topic, bootstrap_servers=None):
        raise ConnectionError("kafka unreachable")

    monkeypatch.setattr(main_module, "get_consumer_lag", failing_get_consumer_lag)

    response = api_client.get("/stats")
    assert response.status_code == 200
    assert response.json()["consumer_lag"] is None


def test_rate_limit_is_tracked_per_client_ip(monkeypatch):
    import app.main as main_module

    monkeypatch.setattr(main_module, "RATE_LIMIT_CAPACITY", 1)
    monkeypatch.setattr(main_module, "RATE_LIMIT_REFILL_PER_SECOND", 0)
    monkeypatch.setattr(main_module, "rate_limit_buckets", {})

    main_module.check_rate_limit("1.1.1.1")
    with pytest.raises(HTTPException):
        main_module.check_rate_limit("1.1.1.1")

    # A different client IP has its own bucket and is unaffected.
    main_module.check_rate_limit("2.2.2.2")


def test_prune_once_removes_expired_entries(isolated_cache):
    import app.cache as cache
    import app.main as main_module

    cache.store_cache("prompt one", "response one")
    cache.store_cache("prompt two", "response two")
    isolated_cache.delete("prompt one")

    removed = main_module._prune_once()

    assert removed == 1
    assert cache.prompt_store == ["prompt two"]


def test_prune_once_returns_zero_when_nothing_expired(isolated_cache):
    import app.cache as cache
    import app.main as main_module

    cache.store_cache("prompt one", "response one")

    removed = main_module._prune_once()

    assert removed == 0
    assert cache.prompt_store == ["prompt one"]


@pytest.mark.asyncio
async def test_prune_expired_entries_loop_prunes_on_each_tick(isolated_cache, monkeypatch):
    import app.cache as cache
    import app.main as main_module

    cache.store_cache("prompt one", "response one")
    isolated_cache.delete("prompt one")

    sleep_calls = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)
        if len(sleep_calls) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(main_module, "COMPACTION_INTERVAL_SECONDS", 30)
    monkeypatch.setattr(main_module.asyncio, "sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await main_module.prune_expired_entries()

    assert sleep_calls == [30, 30]
    assert cache.prompt_store == []


def test_init_error_tracking_is_noop_when_dsn_unset(monkeypatch):
    import app.main as main_module

    monkeypatch.setattr(main_module, "SENTRY_DSN", None)
    calls = []
    monkeypatch.setattr(main_module.sentry_sdk, "init", lambda **kwargs: calls.append(kwargs))

    main_module.init_error_tracking()

    assert calls == []


def test_init_error_tracking_initializes_sentry_when_dsn_set(monkeypatch):
    import app.main as main_module

    monkeypatch.setattr(main_module, "SENTRY_DSN", "https://examplePublicKey@o0.ingest.sentry.io/0")
    monkeypatch.setattr(main_module, "SENTRY_TRACES_SAMPLE_RATE", 0.25)
    calls = []
    monkeypatch.setattr(main_module.sentry_sdk, "init", lambda **kwargs: calls.append(kwargs))

    main_module.init_error_tracking()

    assert calls == [
        {"dsn": "https://examplePublicKey@o0.ingest.sentry.io/0", "traces_sample_rate": 0.25}
    ]
