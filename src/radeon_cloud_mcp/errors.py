"""Error normalization across Radeon Cloud's three error envelopes.

Shapes (see docs api/errors):
- gateway OpenAI:      {"error": {"message", "type", "code", ...}}
- platform wrapped:    {"detail": {"error": {...}}}  or  {"detail": "text"}
- Anthropic envelope:  {"type": "error", "error": {"type", "message"}}
- model service/vLLM:  verbatim backend body (usually OpenAI-shaped)

Read body.error first, then body.detail.error, then body.detail as message.
HTTP status and Retry-After are reliable in every case.
"""

from __future__ import annotations

import json
from typing import Any


class RadeonError(Exception):
    """Structured error that renders as agent-actionable text for MCP isError results."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        retry_after: float | None = None,
        hint: str | None = None,
        body: Any = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.retry_after = retry_after
        self.hint = hint
        self.body = body

    def __str__(self) -> str:
        parts = [self.message]
        if self.status is not None:
            parts.append(f"HTTP {self.status}")
        if self.code:
            parts.append(f"code={self.code}")
        if self.retry_after is not None:
            parts.append(f"retry_after={self.retry_after:g}s")
        if self.hint:
            parts.append(f"hint: {self.hint}")
        return " | ".join(parts)


def unwrap_error(body: Any) -> tuple[str | None, str]:
    """Return (code, message) from any of the known error envelopes."""
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            return err.get("code"), str(err.get("message") or json.dumps(err, ensure_ascii=False))
        if isinstance(err, str):
            return None, err
        detail = body.get("detail")
        if isinstance(detail, dict):
            inner = detail.get("error")
            if isinstance(inner, dict):
                return inner.get("code"), str(
                    inner.get("message") or json.dumps(inner, ensure_ascii=False)
                )
            return detail.get("code"), str(
                detail.get("message") or json.dumps(detail, ensure_ascii=False)
            )
        if isinstance(detail, str):
            return None, detail
        if body.get("message"):
            return body.get("code"), str(body["message"])
        return body.get("code"), json.dumps(body, ensure_ascii=False)
    if body is None:
        return None, "(empty error body)"
    return None, str(body)


def hint_for(status: int | None, code: str | None, message: str) -> str | None:
    msg = (message or "").lower()
    if status == 401:
        return "检查 RADEON_API_KEY（rc- 开头，48 位 hex）；key 可能已轮换或未配置。实例管理需 RCC_TOKEN（rcc_ 开头）。"
    if status == 403 and code == "account_not_verified":
        return "账号仍在审核中，无法调用；审核通过后再试。"
    if status == 400 and "not supported" in msg and "model" in msg:
        return "模型不在当前目录（目录会变动）：调用 list_models 重新解析可用模型。"
    if status == 400 and "one active instance" in msg:
        return "每账户同时只能有 1 个实例：先 instance_delete 再创建。"
    if status == 400 and "insufficient credits" in msg:
        return "credits 不足：用开发者积分兑换算力券（见 README 激励计划部分）。"
    if status == 429 and "daily usage limit" in msg:
        return "今日 pts 配额已耗尽，等待 daily_reset_at（北京时间 00:00）重置；可用 usage 工具查询。"
    if status == 429:
        return "限流：遵守 retry_after 后重试；客户端已自动退避，仍失败说明持续超限，降低调用频率。"
    if status in (502, 503):
        return "平台/后端瞬时不可用或容量饱和：稍后重试；持续数分钟则为平台故障。"
    if status == 404:
        return "路径/资源不存在：确认模型名或端点；Token Factory 未提供该路径时返回 404。"
    return None


def setup_error(what: str, env_var: str, extra: str = "") -> RadeonError:
    hint = (
        f"配置 {env_var} 环境变量（ModelScope 托管：服务详情页填入；本地：export 或写入 "
        f"~/.config/radeon-cloud-mcp/auth.json，权限 600）。{extra}"
    ).strip()
    return RadeonError(f"{what}：缺少凭证 {env_var}", code="not_configured", hint=hint)