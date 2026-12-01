"""Async HTTP client for the Token Factory API.

Cross-cutting behaviour (docs: api/rate-limits, api/errors, api/chat-completions):
- concurrency semaphore (default 8, the typical per-key allowance)
- client-side RPM pacing; limit learned from X-RateLimit-Limit-User-RPM headers
- retry only 429/502/503, honouring Retry-After plus jittered exponential backoff
- error envelopes normalized via errors.unwrap_error
- quota headers captured from every response
- chat can run non-streaming or internally stream-and-aggregate (the platform
  cuts non-streaming requests at ~10 min; streams may run ~30 min)
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections import deque
from typing import Any

import httpx

from .config import Config
from .errors import RadeonError, hint_for, setup_error, unwrap_error

RETRY_STATUSES = (429, 502, 503)
QUOTA_HEADERS = {
    "rpm_limit": "X-RateLimit-Limit-User-RPM",
    "rpm_remaining": "X-RateLimit-Remaining-User-RPM",
    "rpm_reset": "X-RateLimit-Reset",
    "daily_limit_pts": "X-RateLimit-Limit-User-Daily-USD",
    "daily_used_pts": "X-RateLimit-Used-User-Daily-USD",
    "daily_remaining_pts": "X-RateLimit-Remaining-User-Daily-USD",
    "daily_reset": "X-RateLimit-Reset-User-Daily-USD",
}


def _retry_after(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


def _safe_json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return resp.text


def _api_error(resp: httpx.Response) -> RadeonError:
    body = _safe_json(resp)
    code, message = unwrap_error(body)
    return RadeonError(
        message or f"HTTP {resp.status_code}",
        status=resp.status_code,
        code=code,
        retry_after=_retry_after(resp),
        hint=hint_for(resp.status_code, code, message or ""),
        body=body,
    )


class RadeonClient:
    def __init__(self, config: Config, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.config = config
        self._http = httpx.AsyncClient(
            base_url=config.base_url,
            headers={"Content-Type": "application/json"},
            timeout=httpx.Timeout(config.request_timeout, connect=15.0),
            transport=transport,
            follow_redirects=True,
        )
        self._sem = asyncio.Semaphore(config.max_concurrency)
        self._pace_lock = asyncio.Lock()
        self._recent: deque[float] = deque()
        self._rpm_limit = config.rpm_default
        self.last_quota: dict[str, Any] = {}
        self._models_cache: list[dict] | None = None
        self._models_cached_at = 0.0

    async def aclose(self) -> None:
        await self._http.aclose()

    # -- auth / pacing ----------------------------------------------------

    def _auth_headers(self) -> dict[str, str]:
        if not self.config.api_key:
            raise setup_error(
                "Token Factory 工具不可用",
                "RADEON_API_KEY",
                "key 在控制台 Token Factory 页「Your API key」卡片复制（rc- 开头）。",
            )
        return {"Authorization": f"Bearer {self.config.api_key}"}

    def _note_quota(self, resp: httpx.Response) -> None:
        quota: dict[str, Any] = {}
        for key, header in QUOTA_HEADERS.items():
            value = resp.headers.get(header)
            if value is not None:
                try:
                    quota[key] = float(value) if "." in value else int(value)
                except ValueError:
                    quota[key] = value
        if quota:
            self.last_quota = quota
            limit = quota.get("rpm_limit")
            if isinstance(limit, int) and limit > 0:
                self._rpm_limit = limit

    async def _pace(self) -> None:
        async with self._pace_lock:
            now = time.monotonic()
            while self._recent and now - self._recent[0] > 60.0:
                self._recent.popleft()
            if len(self._recent) >= self._rpm_limit:
                wait = 60.0 - (now - self._recent[0]) + 0.05
                await asyncio.sleep(max(0.0, wait))
                now = time.monotonic()
                while self._recent and now - self._recent[0] > 60.0:
                    self._recent.popleft()
            self._recent.append(time.monotonic())

    # -- core request -----------------------------------------------------

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: dict | None = None,
        max_retries: int = 4,
        timeout: float | None = None,
    ) -> httpx.Response:
        headers = self._auth_headers()
        attempt = 0
        while True:
            async with self._sem:
                await self._pace()
                try:
                    resp = await self._http.request(
                        method, path, json=json_body, params=params, headers=headers,
                        timeout=httpx.USE_CLIENT_DEFAULT if timeout is None else timeout,
                    )
                except httpx.HTTPError as exc:
                    raise RadeonError(
                        f"网络错误：{exc}", code="network_error",
                        hint="检查到 developer.amd.com.cn 的连通性；瞬时故障可重试。",
                    ) from exc
            self._note_quota(resp)
            if resp.status_code in RETRY_STATUSES and attempt < max_retries:
                ra = _retry_after(resp)
                wait = (ra if ra is not None else 5.0) + random.uniform(0, 1.5) * (2 ** attempt)
                await asyncio.sleep(min(wait, 120.0))
                attempt += 1
                continue
            if resp.status_code >= 400:
                raise _api_error(resp)
            return resp

    async def get_json(self, path: str, *, params: dict | None = None) -> Any:
        resp = await self.request("GET", path, params=params)
        return resp.json()

    async def post_json(self, path: str, payload: dict, *, timeout: float | None = None) -> Any:
        resp = await self.request("POST", path, json_body=payload, timeout=timeout)
        return resp.json()

    # -- catalog / quota ----------------------------------------------------

    async def get_models(self, *, force: bool = False) -> list[dict]:
        now = time.monotonic()
        if not force and self._models_cache is not None and now - self._models_cached_at < 300.0:
            return self._models_cache
        data = await self.get_json("/models")
        models = data.get("data") if isinstance(data, dict) else data
        self._models_cache = models or []
        self._models_cached_at = now
        return self._models_cache

    async def get_utilization(self, model: str | None = None) -> Any:
        path = "/models/utilization" + (f"/{model}" if model else "")
        return await self.get_json(path)

    async def get_usage(self, include_recent: bool = False) -> Any:
        params = {"include_recent": "true"} if include_recent else None
        return await self.get_json("/usage", params=params)

    # -- chat ---------------------------------------------------------------

    async def chat_nonstream(self, payload: dict) -> dict:
        resp = await self.request("POST", "/chat/completions", json_body=payload)
        result = resp.json()
        result["_quota"] = dict(self.last_quota)
        return result

    async def chat_stream(self, payload: dict, *, max_retries: int = 4) -> dict:
        """Stream internally and aggregate into a chat.completion-shaped dict.

        Avoids the ~10-minute non-streaming cutoff for long generations.
        Note: the gateway rebuilds request bodies, so stream_options may be
        dropped and usage can be absent in stream mode; treat usage as best-effort.
        """
        headers = self._auth_headers()
        body = {**payload, "stream": True}
        attempt = 0
        while True:
            retry_wait: float | None = None
            async with self._sem:
                await self._pace()
                try:
                    async with self._http.stream(
                        "POST", "/chat/completions", json=body, headers=headers
                    ) as resp:
                        self._note_quota(resp)
                        if resp.status_code in RETRY_STATUSES and attempt < max_retries:
                            await resp.aread()
                            ra = _retry_after(resp)
                            retry_wait = min(
                                (ra if ra is not None else 5.0) + random.uniform(0, 1.5) * (2 ** attempt),
                                120.0,
                            )
                        elif resp.status_code >= 400:
                            await resp.aread()
                            raise _api_error(resp)
                        else:
                            result = await self._aggregate_sse(resp)
                            result["_quota"] = dict(self.last_quota)
                            return result
                except httpx.HTTPError as exc:
                    raise RadeonError(
                        f"流式连接错误：{exc}", code="network_error",
                        hint="长生成可重试；持续失败检查网络或改用较小 max_tokens。",
                    ) from exc
            # backoff outside the semaphore so slots aren't held during sleep
            if retry_wait is None:
                raise RadeonError("流式请求未返回结果", code="stream_incomplete")
            await asyncio.sleep(retry_wait)
            attempt += 1

    @staticmethod
    async def _aggregate_sse(resp: httpx.Response) -> dict:
        content: list[str] = []
        reasoning: list[str] = []
        tool_calls: dict[int, dict] = {}
        finish_reason = None
        usage = None
        model = None
        completion_id = None
        async for line in resp.aiter_lines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            model = chunk.get("model") or model
            completion_id = chunk.get("id") or completion_id
            if chunk.get("usage"):
                usage = chunk["usage"]
            choices = chunk.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            delta = choice.get("delta") or {}
            if delta.get("content"):
                content.append(delta["content"])
            think = delta.get("reasoning") or delta.get("reasoning_content")
            if think:
                reasoning.append(think)
            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index", 0)
                slot = tool_calls.setdefault(
                    idx, {"id": None, "type": "function", "function": {"name": "", "arguments": ""}}
                )
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    slot["function"]["arguments"] += fn["arguments"]
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
        message: dict[str, Any] = {"role": "assistant", "content": "".join(content)}
        if reasoning:
            message["reasoning"] = "".join(reasoning)
        if tool_calls:
            message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
        return {
            "id": completion_id,
            "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            "usage": usage,
        }

    # -- special endpoints ----------------------------------------------------

    async def ocr(self, payload: dict) -> dict:
        return await self.post_json("/ocr", payload)

    async def speech(self, payload: dict) -> httpx.Response:
        return await self.request("POST", "/audio/speech", json_body=payload)

    async def decide(self, payload: dict) -> dict:
        return await self.post_json("/systemone", payload)