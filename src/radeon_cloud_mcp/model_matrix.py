"""Per-model quirks matrix and chat-request normalization.

Source: radeon-cloud-docs models/overview + api/chat-completions (verified 2026-11-29).
The catalog changes over time: GET /v1/models is the source of truth for availability;
this matrix only encodes verified behavioural differences and safe defaults.

Universal safe shape (accepted by every chat model):
- a single `system` message at index 0, role spelled `system`
- reasoning_effort of `low` or `medium` (the intersection of verified tiers)
"""

from __future__ import annotations

from dataclasses import dataclass

from .errors import RadeonError
from .files import to_data_url

SAFE_TIERS = ("low", "medium")
ALL_TIERS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class ModelQuirks:
    tiers: tuple[str, ...] | None  # None = not applicable / not verified
    thinks_by_default: bool
    vision: bool
    system_first_only: bool
    developer_alias: bool
    thinking_toggle: bool = False  # chat_template_kwargs.enable_thinking instead
    notes: str = ""


MATRIX: dict[str, ModelQuirks] = {
    "DeepSeek-V4-Flash": ModelQuirks(ALL_TIERS, False, False, False, True),
    "DeepSeek-V4.1-Flash": ModelQuirks(ALL_TIERS, False, True, False, True),
    "Qwen3.8-27B": ModelQuirks(
        ("low", "medium", "xhigh"), True, True, True, False,
        notes="默认思考(xhigh)且消耗 max_tokens 预算；high/minimal/max 会 400。",
    ),
    "Qwen3.8-Flash-Next": ModelQuirks(
        ALL_TIERS, True, False, False, True,
        notes="默认思考，none 可关；≥128K token 长 prompt 每 key/账户并发限 1。",
    ),
    "Inkling-2-Mini": ModelQuirks(
        ALL_TIERS, True, True, False, True,
        notes="默认思考，仅 none 可关(minimal 仍思考)；≥64K 文本 prompt 并发限 1。",
    ),
    "GLM-5.3-Flash": ModelQuirks(
        ("low", "medium", "high"), True, False, False, False,
        notes="默认思考；xhigh 会 422。",
    ),
    "MiMo-V2.6-Flash": ModelQuirks(
        ALL_TIERS, True, True, False, True,
        notes="接受任意档位但无效果，无法关闭思考；reasoning_tokens 恒 0。",
    ),
    "MiniCPM5-2B": ModelQuirks(None, False, False, False, False, notes="直接回答，不分离思考。"),
    "MiniCPM-V-4.7-1B": ModelQuirks(
        None, False, True, True, False, thinking_toggle=True,
        notes="用 chat_template_kwargs.enable_thinking 开启思考；档位未验证。",
    ),
    "MiniCPM-V-4.7-35B-A3B": ModelQuirks(
        None, False, True, True, False, thinking_toggle=True,
        notes="用 chat_template_kwargs.enable_thinking 开启思考；档位未验证。",
    ),
    "Gemma-4-31B-IT": ModelQuirks(
        None, False, True, True, False, thinking_toggle=True,
        notes="用 chat_template_kwargs.enable_thinking 开启思考；档位未验证。",
    ),
}

DECISION_MODELS = ("Clef", "d3", "d3-flash")


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part.get("text", "") for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return "" if content is None else str(content)


def normalize_messages(messages: list[dict], model: str) -> tuple[list[dict], list[str]]:
    """Normalize to the universal safe shape; return (messages, warnings).

    - developer -> system (only some models accept developer)
    - merge all system messages into one at index 0 (some templates require first-only)
    """
    quirks = MATRIX.get(model)
    first_only = quirks.system_first_only if quirks else True
    dev_alias = quirks.developer_alias if quirks else False

    warnings: list[str] = []
    system_texts: list[str] = []
    rest: list[dict] = []
    saw_developer = False
    system_was_not_first = False

    for i, m in enumerate(messages):
        role = m.get("role")
        content = m.get("content")
        if role == "developer":
            saw_developer = True
            role = "system"
        if role == "system":
            if i != 0 or system_texts:
                system_was_not_first = True
            system_texts.append(_text_of(content))
        else:
            rest.append({**m, "role": role})

    if saw_developer and not dev_alias:
        warnings.append("developer 角色已归一化为 system（该模型不接受 developer）。")
    if len(system_texts) > 1:
        warnings.append("多条 system 消息已合并为一条并置于首位（通用安全形状）。")
    elif system_was_not_first and first_only:
        warnings.append("system 消息已移至首位（该模型要求 system 在最前）。")

    out: list[dict] = []
    if system_texts:
        out.append({"role": "system", "content": "\n\n".join(t for t in system_texts if t)})
    out.extend(rest)
    return out, warnings


def validate_reasoning_effort(model: str, effort: str | None) -> list[str]:
    """Raise on a tier the model is verified to reject; warn when unverified."""
    if effort is None:
        return []
    quirks = MATRIX.get(model)
    if quirks is None:
        return [f"模型 {model} 不在已验证矩阵中，reasoning_effort 原样透传，后端可能拒绝。"]
    if quirks.tiers is None:
        return [
            f"{model} 的 reasoning_effort 不适用/未验证"
            + ("；该模型用 chat_template_kwargs.enable_thinking 控制思考。" if quirks.thinking_toggle else "。")
        ]
    if effort not in quirks.tiers:
        raise RadeonError(
            f"模型 {model} 不接受 reasoning_effort={effort!r}",
            code="unsupported_reasoning_effort",
            hint=f"该模型可用档位：{', '.join(quirks.tiers)}；跨模型安全值：low/medium。{quirks.notes}",
        )
    return []


def attach_images(messages: list[dict], images: list[str]) -> list[dict]:
    """Append image_url parts (local paths become data URLs) to the last user message."""
    parts = [{"type": "image_url", "image_url": {"url": to_data_url(src)}} for src in images]
    out = [dict(m) for m in messages]
    for i in range(len(out) - 1, -1, -1):
        if out[i].get("role") == "user":
            content = out[i].get("content")
            if isinstance(content, str):
                content = [{"type": "text", "text": content}] if content else []
            elif not isinstance(content, list):
                content = []
            out[i]["content"] = [*content, *parts]
            return out
    out.append({"role": "user", "content": parts})
    return out


def thinking_budget_warning(model: str, max_tokens: int | None, content: str | None) -> str | None:
    quirks = MATRIX.get(model)
    if quirks and quirks.thinks_by_default and not content:
        return (
            f"{model} 默认思考且思考消耗 max_tokens 预算，content 为空可能是预算耗尽："
            "增大 max_tokens 或传 reasoning_effort=low。"
        )
    return None