"""Shared fixtures/helpers: mock HTTP transport, catalog sample, SSE builder."""

from __future__ import annotations

import json

import httpx
import pytest

from radeon_cloud_mcp.client import RadeonClient
from radeon_cloud_mcp.config import Config

KEY = "rc-" + "a" * 48
BASE = "https://developer.amd.com.cn/radeon/api/v1"

CATALOG = {
    "data": [
        {
            "id": "DeepSeek-V4-Flash",
            "name": "DeepSeek-V4-Flash",
            "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
            "providers": [{"streaming": True, "tools": True}],
            "pricing": {"prompt": "0.00000014", "completion": "0.00000028"},
            "context_length": 1048576,
            "stability": "stable",
            "free": True,
        },
        {
            "id": "Gemma-4-31B-IT",
            "name": "Gemma 4 31B",
            "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]},
            "providers": [{"streaming": True}],
            "pricing": {"prompt": "0.000000035"},
            "context_length": 262144,
            "free": True,
        },
    ]
}


@pytest.fixture
def config(tmp_path):
    return Config(
        api_key=KEY, base_url=BASE, output_dir=tmp_path / "out",
        rpm_default=1000, request_timeout=30,
    )


@pytest.fixture
def nokey_config(tmp_path):
    return Config(api_key=None, base_url=BASE, output_dir=tmp_path / "out", rpm_default=1000)


def make_client(config, handler) -> RadeonClient:
    return RadeonClient(config, transport=httpx.MockTransport(handler))


def router(routes: dict):
    """routes: {(method, path_suffix): httpx.Response | callable(request)}"""
    def handler(request: httpx.Request) -> httpx.Response:
        for (method, suffix), resp in routes.items():
            if request.method == method and request.url.path.endswith(suffix):
                return resp(request) if callable(resp) else resp
        return httpx.Response(404, json={"error": {"message": f"no mock route: {request.url.path}"}})
    return handler


def sse_body(events: list[dict | str]) -> bytes:
    lines = []
    for event in events:
        data = event if isinstance(event, str) else json.dumps(event, ensure_ascii=False)
        lines.append(f"data: {data}\n\n")
    return "".join(lines).encode()


def sse_response(events: list[dict | str], headers: dict | None = None) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "text/event-stream", **(headers or {})},
        content=sse_body(events),
    )


def chat_events(content="Hello", reasoning=None, finish="stop", usage=None, tool_calls=None):
    events = []
    if reasoning:
        events.append({"id": "c1", "model": "M", "choices": [{"index": 0, "delta": {"reasoning": reasoning}}]})
    for piece in content:
        events.append({"id": "c1", "model": "M", "choices": [{"index": 0, "delta": {"content": piece}}]})
    if tool_calls:
        events.append({"id": "c1", "model": "M", "choices": [{"index": 0, "delta": {"tool_calls": tool_calls}}]})
    last = {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}
    if usage:
        last["usage"] = usage
    events.append(last)
    events.append("[DONE]")
    return events