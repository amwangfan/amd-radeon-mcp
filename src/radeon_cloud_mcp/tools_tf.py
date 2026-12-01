"""Phase 1 tools: Token Factory hosted inference (rc- API key).

Free trial / development service — not for production, no reselling (API terms).
Usage is metered in points (pts) against a daily cap resetting 00:00 Beijing time.
"""

from __future__ import annotations

import base64
from typing import Any

from .client import RadeonClient
from .config import Config
from .errors import RadeonError
from .files import AUDIO_SUFFIX, build_ocr_document, check_json_size, save_output, to_data_url
from .model_matrix import (
    DECISION_MODELS,
    MATRIX,
    attach_images,
    normalize_messages,
    thinking_budget_warning,
    validate_reasoning_effort,
)

OMNIVOICE_LICENSE_NOTE = (
    "OmniVoice 权重 CC-BY-NC：音频禁止商用。署名要求：Built with Higgs Materials licensed from "
    "Boson AI USA, Inc., Copyright Boson AI USA, Inc., All Rights Reserved and Meta Llama 3 "
    "licensed under the Meta Llama 3 Community License, Copyright Meta Platforms, Inc., "
    "All Right Reserved. Based on Meta Llama 3."
)
VOICES = (
    "auto", "female", "male", "female-low", "male-low",
    "female-british", "male-british", "female-american", "male-american",
)
AUDIO_FORMATS = ("wav", "mp3", "opus", "flac", "pcm")


def _pts_per_million(pricing: dict | None) -> dict | None:
    if not pricing:
        return None
    out = {}
    for key in ("prompt", "completion", "input_cache_read"):
        raw = pricing.get(key)
        if raw is None:
            continue
        try:
            out[key] = round(float(raw) * 1_000_000, 5)
        except (TypeError, ValueError):
            out[key] = raw
    return out or None


class TokenFactoryTools:
    """Bound methods are registered as MCP tools by server.create_server."""

    def __init__(self, config: Config, client: RadeonClient) -> None:
        self.config = config
        self.client = client

    async def list_models(
        self, query: str | None = None, vision_only: bool = False, refresh: bool = False
    ) -> dict:
        """列出 Token Factory 当前模型目录：id（chat 的 model 参数）、上下文长度、模态、
        思考默认行为与可用档位、pts 价格。目录会变动，调用前以此为准（缓存 5 分钟，
        refresh=true 强制刷新）。免费；计入每分钟限流但不占并发。"""
        models = await self.client.get_models(force=refresh)
        rows = []
        for m in models:
            mid = m.get("id") or ""
            if query:
                q = query.lower()
                if q not in mid.lower() and q not in str(m.get("name") or "").lower():
                    continue
            quirks = MATRIX.get(mid)
            arch = m.get("architecture") or {}
            vision = quirks.vision if quirks else ("image" in (arch.get("input_modalities") or []))
            if vision_only and not vision:
                continue
            providers = m.get("providers") or [{}]
            rows.append({
                "id": mid,
                "name": m.get("name"),
                "context_length": m.get("context_length"),
                "input_modalities": arch.get("input_modalities"),
                "output_modalities": arch.get("output_modalities"),
                "vision": vision,
                "thinks_by_default": quirks.thinks_by_default if quirks else None,
                "reasoning_tiers": list(quirks.tiers) if quirks and quirks.tiers else None,
                "streaming": providers[0].get("streaming"),
                "tools": providers[0].get("tools"),
                "pricing_pts_per_million_tokens": _pts_per_million(m.get("pricing")),
                "stability": m.get("stability"),
                "free": m.get("free"),
                "notes": quirks.notes if quirks else None,
            })
        return {
            "count": len(rows),
            "models": rows,
            "note": "价格为 pts/百万 token（OmniVoice 按输入字符、MinerU2.5-Pro 按页计费）；"
                    "pts 是每日配额点数，非货币、与 credits 无关。model 参数必须用 id 原文。",
        }

    async def model_load(self, model: str | None = None) -> dict:
        """查询 Token Factory 模型实时负载（utilization 0-100，state: idle/busy/full/unknown）。
        仅中国站有数据；约 10s 刷新。负载仅供展示：full 仍可能接受请求，idle 也可能因
        自身配额返回 429。model 省略时返回全部模型。"""
        data = await self.client.get_utilization(model)
        return {
            "data": data,
            "note": "utilization=null 表示无数据（unknown），不代表空闲；OCR/TTS/决策模型不报告负载。",
        }

    async def chat(
        self,
        model: str,
        prompt: str | None = None,
        messages: list[dict] | None = None,
        system: str | None = None,
        images: list[str] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        reasoning_effort: str | None = None,
        response_format: dict | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | dict | None = None,
    ) -> dict:
        """调用 Token Factory 聊天模型（OpenAI 兼容；内部流式聚合，防 10 分钟非流式掐断）。

        输入二选一：prompt（+可选 system）便捷形式，或完整 messages（role: system/user/assistant/tool）。
        images 为 URL/data URL/本地路径列表，附加到最后一个 user 消息（仅视觉模型支持，见 list_models）。
        reasoning_effort 跨模型安全值 low/medium（high 在 Qwen3.8-27B 上 400，xhigh 在 GLM-5.3-Flash 上 422）；
        思考文本在返回的 reasoning 字段。部分模型默认思考且消耗 max_tokens 预算，预算过小会得到空 content。
        支持 response_format={"type":"json_object"} 与 tools/tool_choice。
        注意：stop/seed/logprobs/top_k 等参数会被网关静默丢弃。免费但计入每日 pts 配额；禁止生产用途。"""
        if (prompt is None) == (messages is None):
            raise RadeonError("prompt 与 messages 必须二选一", code="invalid_arguments")
        if messages is not None and not messages:
            raise RadeonError("messages 不能为空列表", code="invalid_arguments")
        msgs: list[dict] = list(messages) if messages else [{"role": "user", "content": prompt}]
        if system:
            msgs = [{"role": "system", "content": system}, *msgs]
        if images:
            msgs = attach_images(msgs, images)
        msgs, warnings = normalize_messages(msgs, model)
        warnings.extend(validate_reasoning_effort(model, reasoning_effort))

        payload: dict[str, Any] = {"model": model, "messages": msgs}
        for key, value in (
            ("temperature", temperature), ("max_tokens", max_tokens), ("top_p", top_p),
            ("reasoning_effort", reasoning_effort), ("response_format", response_format),
            ("tools", tools), ("tool_choice", tool_choice),
        ):
            if value is not None:
                payload[key] = value

        stream = True
        try:
            catalog = await self.client.get_models()
            entry = next((m for m in catalog if m.get("id") == model), None)
            if entry:
                providers = entry.get("providers") or []
                if providers and not any(p.get("streaming") for p in providers):
                    stream = False
        except RadeonError:
            pass  # catalog unavailable: default to streaming

        if stream:
            result = await self.client.chat_stream(payload)
        else:
            result = await self.client.chat_nonstream(payload)

        choice = (result.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        content = message.get("content")
        budget_warning = thinking_budget_warning(model, max_tokens, content)
        if budget_warning:
            warnings.append(budget_warning)
        return {
            "model": result.get("model") or model,
            "content": content,
            "reasoning": message.get("reasoning"),
            "tool_calls": message.get("tool_calls"),
            "finish_reason": choice.get("finish_reason"),
            "usage": result.get("usage"),
            "quota": result.get("_quota") or None,
            "warnings": warnings or None,
        }

    async def usage(self, include_recent: bool = False) -> dict:
        """查询 Token Factory 配额与用量：rpm_limit、每日 pts 上限/已用/剩余、重置时间
        （北京时间 00:00）、today/last_30_days/all_time/by_model。字段名带 _usd 但实为
        pts 点数，非货币、与 GPU credits 无关。大批量调用前先查剩余配额。"""
        data = await self.client.get_usage(include_recent)
        if isinstance(data, dict):
            data = {**data, "note": "cost/*_usd 字段单位为 Token Factory pts（每日配额点数），非货币。"}
        return data

    async def ocr(
        self,
        document: str,
        pages: str | list[int] | None = None,
        include_images: bool = False,
        image_limit: int | None = None,
    ) -> dict:
        """MinerU2.5-Pro 文档 OCR：PDF/图片 → 逐页 Markdown。document 为 http(s) URL、
        data URL 或本地文件路径（托管模式请用 URL）。pages 为页码列表 [0,1,2] 或范围 "0-5"。
        include_images=true 时提取插图并落盘到输出目录（返回路径，不内联 base64）。
        按页计费（pts）；长文档整篇解析完才返回，耗时较长。"""
        payload: dict[str, Any] = {
            "model": "MinerU2.5-Pro",
            "document": build_ocr_document(document),
        }
        if pages is not None:
            payload["pages"] = pages
        if include_images:
            payload["include_image_base64"] = True
        if image_limit is not None:
            payload["image_limit"] = image_limit
        result = await self.client.ocr(payload)
        pages_out = result.get("pages") or []
        saved_images: list[dict] = []
        clean_pages = []
        for page in pages_out:
            images = page.get("images") or []
            kept = []
            for img in images:
                raw = img.get("base64") or img.get("data") if isinstance(img, dict) else img
                if isinstance(raw, str) and raw:
                    data = raw.split(",", 1)[1] if raw.startswith("data:") else raw
                    try:
                        blob = base64.b64decode(data)
                    except ValueError:
                        kept.append(img)
                        continue
                    path = save_output(blob, ".png", self.config.output_dir, "ocr-image")
                    saved_images.append({"page": page.get("index"), "file": str(path)})
                else:
                    kept.append(img)
            clean_pages.append({
                "index": page.get("index"),
                "markdown": page.get("markdown"),
                "dimensions": page.get("dimensions"),
                "images": kept if not include_images else [],
            })
        return {
            "markdown": "\n\n".join(p.get("markdown") or "" for p in pages_out),
            "pages": clean_pages,
            "saved_images": saved_images or None,
            "usage_info": result.get("usage_info"),
            "model": result.get("model"),
        }

    async def speech(
        self,
        input: str,
        voice: str | None = None,
        instructions: str | None = None,
        response_format: str = "mp3",
        speed: float | None = None,
        language: str | None = None,
        ref_audio: str | None = None,
        ref_text: str | None = None,
        seed: int | None = None,
        return_base64: bool = False,
    ) -> dict:
        """OmniVoice 文本转语音：input ≤4096 字符 → 音频文件（24kHz 单声道）。

        voice 预设：auto/female/male/female-low/male-low/female-british/male-british/
        female-american/male-american；或 instructions 文字描述音色（优先于 voice）。
        ref_audio（本地路径/data URL，≤30s 参考音频）+ ref_text 可克隆音色，
        不能与 voice/instructions 同用。response_format: wav/mp3/opus/flac/pcm（默认 mp3）。
        音频落盘返回路径；远程客户端可 return_base64=true 获取 data URL（体积较大）。
        注意：权重 CC-BY-NC，音频禁止商用，需署名（见返回 license_note）。按输入字符计费。"""
        if not input or len(input) > 4096:
            raise RadeonError("input 必须为 1–4096 字符", code="invalid_arguments")
        if response_format not in AUDIO_FORMATS:
            raise RadeonError(f"response_format 必须是 {AUDIO_FORMATS} 之一", code="invalid_arguments")
        if voice is not None and voice not in VOICES:
            raise RadeonError(f"voice 必须是预设之一：{VOICES}", code="invalid_arguments")
        if ref_audio and (voice or instructions):
            raise RadeonError("ref_audio 不能与 voice/instructions 同时使用", code="invalid_arguments")
        payload: dict[str, Any] = {"model": "OmniVoice", "input": input, "response_format": response_format}
        for key, value in (
            ("voice", voice), ("instructions", instructions), ("speed", speed),
            ("language", language), ("ref_text", ref_text), ("seed", seed),
        ):
            if value is not None:
                payload[key] = value
        warnings = []
        if ref_audio:
            payload["ref_audio"] = to_data_url(ref_audio)
            if not ref_text:
                warnings.append("未提供 ref_text：平台会先转录参考音频，显著变慢。")
        check_json_size(payload)
        resp = await self.client.speech(payload)
        audio = resp.content
        ctype = resp.headers.get("content-type", f"audio/{response_format}")
        path = save_output(audio, AUDIO_SUFFIX.get(response_format, ".bin"), self.config.output_dir, "speech")
        out: dict[str, Any] = {
            "file": str(path),
            "bytes": len(audio),
            "content_type": ctype,
            "format": response_format,
            "license_note": OMNIVOICE_LICENSE_NOTE,
            "warnings": warnings or None,
        }
        if return_base64:
            out["data_url"] = f"data:{ctype};base64,{base64.b64encode(audio).decode()}"
        return out

    async def decide(
        self,
        state: str | dict,
        questions: dict,
        model: str = "d3",
        images: list[str] | None = None,
        videos: list[str] | None = None,
    ) -> dict:
        """决策模型（Clef/d3/d3-flash，d3-flash 更快）：描述情境 state（文本或 JSON）+
        命名问题 questions → 每个选项的概率。不生成文本。

        questions 三种题型：
        - choice: {"type":"choice","instructions":"问题","criteria":{"选项名":"含义",...}}
        - noul（是否）: {"type":"noul","instructions":"问题"}
        - score: {"type":"score","instructions":"问题","criteria":["低","中","高"]}（有序，最低在前）
        images/videos 为 data URL/本地路径列表（请求体 <5MB，单题 ≤32768 token）。
        自动决策请看 probabilities/confidence，而非仅 top 答案（0.55 与 0.99 都是"是"，
        但只有后者适合自动执行）。按输入 token 计费。"""
        if model not in DECISION_MODELS:
            raise RadeonError(f"model 必须是 {DECISION_MODELS} 之一", code="invalid_arguments")
        if not isinstance(questions, dict) or not questions:
            raise RadeonError("questions 必须是非空对象（问题名 → 问题定义）", code="invalid_arguments")
        for name, q in questions.items():
            if not isinstance(q, dict) or q.get("type") not in ("choice", "noul", "score"):
                raise RadeonError(
                    f"问题 {name!r} 无效：type 必须是 choice/noul/score", code="invalid_arguments"
                )
            if not q.get("instructions"):
                raise RadeonError(f"问题 {name!r} 缺少 instructions", code="invalid_arguments")
            if q["type"] == "choice" and not isinstance(q.get("criteria"), dict):
                raise RadeonError(f"choice 问题 {name!r} 的 criteria 必须是对象", code="invalid_arguments")
            if q["type"] == "score" and not isinstance(q.get("criteria"), list):
                raise RadeonError(f"score 问题 {name!r} 的 criteria 必须是有序数组", code="invalid_arguments")
        payload: dict[str, Any] = {"model": model, "state": state, "questions": questions}
        if images:
            payload["images"] = [to_data_url(src) for src in images]
        if videos:
            payload["videos"] = [to_data_url(src) for src in videos]
        check_json_size(payload)
        result = await self.client.decide(payload)
        return {
            "model": result.get("model"),
            "answers": result.get("answers"),
            "usage": result.get("usage"),
            "diagnostics": result.get("diagnostics"),
            "note": "confidence 为所选答案的概率；低置信度结果不要直接自动执行。",
        }