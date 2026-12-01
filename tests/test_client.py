import httpx
import pytest

import radeon_cloud_mcp.client as client_mod
from radeon_cloud_mcp.errors import RadeonError

from conftest import CATALOG, chat_events, make_client, router, sse_response


async def test_retry_429_then_ok(config, monkeypatch):
    monkeypatch.setattr(client_mod.random, "uniform", lambda a, b: 0.0)
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(
                429, headers={"Retry-After": "0"},
                json={"detail": {"error": {"message": "slow down", "code": "token_rate_limit_exceeded"}}},
            )
        return httpx.Response(
            200, json={"ok": True}, headers={"X-RateLimit-Limit-User-RPM": "30"},
        )

    c = make_client(config, handler)
    resp = await c.request("GET", "/models")
    assert resp.status_code == 200 and len(calls) == 2
    assert calls[0].endswith("/radeon/api/v1/models")
    assert c._rpm_limit == 30 and c.last_quota["rpm_limit"] == 30
    await c.aclose()


async def test_400_not_retried_and_normalized(config):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(400, json={"error": {
            "message": "Requested model X not supported", "code": "model_not_supported"}})

    c = make_client(config, handler)
    with pytest.raises(RadeonError) as ei:
        await c.request("POST", "/chat/completions", json_body={})
    assert len(calls) == 1
    assert ei.value.status == 400 and ei.value.code == "model_not_supported"
    assert "list_models" in ei.value.hint
    await c.aclose()


async def test_detail_string_error(config):
    c = make_client(config, lambda r: httpx.Response(401, json={"detail": "Login required"}))
    with pytest.raises(RadeonError) as ei:
        await c.request("GET", "/models")
    assert ei.value.message == "Login required" and ei.value.status == 401
    await c.aclose()


async def test_503_retries_exhausted(config, monkeypatch):
    monkeypatch.setattr(client_mod.random, "uniform", lambda a, b: 0.0)
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503, headers={"Retry-After": "0"}, json={"error": {"message": "busy"}})

    c = make_client(config, handler)
    with pytest.raises(RadeonError) as ei:
        await c.request("GET", "/models", max_retries=2)
    assert len(calls) == 3 and ei.value.status == 503
    await c.aclose()


async def test_models_cache(config):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json=CATALOG)

    c = make_client(config, handler)
    await c.get_models()
    await c.get_models()
    assert len(calls) == 1
    await c.get_models(force=True)
    assert len(calls) == 2
    await c.aclose()


async def test_missing_key_setup_error(nokey_config):
    c = make_client(nokey_config, lambda r: httpx.Response(200, json={}))
    with pytest.raises(RadeonError) as ei:
        await c.request("GET", "/models")
    assert ei.value.code == "not_configured" and "RADEON_API_KEY" in str(ei.value)
    await c.aclose()


async def test_chat_stream_aggregation(config):
    events = chat_events(
        content=["Hel", "lo"], reasoning="thinking...",
        usage={"prompt_tokens": 5, "completion_tokens": 2,
               "completion_tokens_details": {"reasoning_tokens": 3}},
    )
    c = make_client(config, router({("POST", "/chat/completions"): sse_response(events)}))
    result = await c.chat_stream({"model": "M", "messages": []})
    choice = result["choices"][0]
    assert choice["message"]["content"] == "Hello"
    assert choice["message"]["reasoning"] == "thinking..."
    assert choice["finish_reason"] == "stop"
    assert result["usage"]["completion_tokens_details"]["reasoning_tokens"] == 3
    await c.aclose()


async def test_chat_stream_tool_calls_merged(config):
    events = [
        {"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "call_1", "function": {"name": "get_", "arguments": '{"a"'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "function": {"name": "weather", "arguments": ':1}'}}]}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        "[DONE]",
    ]
    c = make_client(config, router({("POST", "/chat/completions"): sse_response(events)}))
    result = await c.chat_stream({"model": "M", "messages": []})
    tc = result["choices"][0]["message"]["tool_calls"][0]
    assert tc["id"] == "call_1"
    assert tc["function"]["name"] == "get_weather"
    assert tc["function"]["arguments"] == '{"a":1}'
    await c.aclose()


async def test_chat_stream_error_status(config):
    c = make_client(config, router({
        ("POST", "/chat/completions"): httpx.Response(401, json={"detail": "Invalid bearer token"}),
    }))
    with pytest.raises(RadeonError) as ei:
        await c.chat_stream({"model": "M", "messages": []})
    assert ei.value.status == 401
    await c.aclose()


async def test_quota_headers_parsed(config):
    headers = {
        "X-RateLimit-Limit-User-RPM": "20",
        "X-RateLimit-Remaining-User-RPM": "17",
        "X-RateLimit-Remaining-User-Daily-USD": "8.15",
    }
    c = make_client(config, lambda r: httpx.Response(200, json={}, headers=headers))
    await c.request("GET", "/usage")
    assert c.last_quota["rpm_remaining"] == 17
    assert c.last_quota["daily_remaining_pts"] == 8.15
    await c.aclose()