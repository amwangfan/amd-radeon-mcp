import pytest

from radeon_cloud_mcp.errors import RadeonError
from radeon_cloud_mcp.model_matrix import (
    attach_images,
    normalize_messages,
    thinking_budget_warning,
    validate_reasoning_effort,
)


def test_developer_normalized_for_strict_model():
    msgs = [{"role": "developer", "content": "s"}, {"role": "user", "content": "u"}]
    out, warnings = normalize_messages(msgs, "GLM-5.3-Flash")
    assert out[0]["role"] == "system" and out[0]["content"] == "s"
    assert any("developer" in w for w in warnings)


def test_developer_alias_model_no_warning():
    msgs = [{"role": "developer", "content": "s"}, {"role": "user", "content": "u"}]
    out, warnings = normalize_messages(msgs, "DeepSeek-V4-Flash")
    assert out[0]["role"] == "system"
    assert not warnings


def test_multiple_system_merged_and_moved():
    msgs = [
        {"role": "user", "content": "u1"},
        {"role": "system", "content": "s1"},
        {"role": "system", "content": "s2"},
    ]
    out, warnings = normalize_messages(msgs, "Qwen3.8-27B")
    assert out[0] == {"role": "system", "content": "s1\n\ns2"}
    assert len(out) == 2 and any("合并" in w for w in warnings)


def test_unknown_model_conservative():
    msgs = [{"role": "user", "content": "u"}, {"role": "system", "content": "s"}]
    out, _ = normalize_messages(msgs, "SomeNewModel")
    assert out[0]["role"] == "system"


def test_tier_validation():
    with pytest.raises(RadeonError) as ei:
        validate_reasoning_effort("Qwen3.8-27B", "high")
    assert ei.value.code == "unsupported_reasoning_effort"
    with pytest.raises(RadeonError):
        validate_reasoning_effort("GLM-5.3-Flash", "xhigh")
    assert validate_reasoning_effort("Qwen3.8-27B", "low") == []
    assert validate_reasoning_effort("DeepSeek-V4-Flash", "max") == []
    warns = validate_reasoning_effort("UnknownModel", "high")
    assert warns and "透传" in warns[0]
    warns = validate_reasoning_effort("Gemma-4-31B-IT", "low")
    assert warns and "chat_template_kwargs" in warns[0]


def test_attach_images_to_last_user():
    msgs = [{"role": "user", "content": "look"}, {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "this"}]
    out = attach_images(msgs, ["https://x/img.png"])
    parts = out[-1]["content"]
    assert parts[0] == {"type": "text", "text": "this"}
    assert parts[1]["image_url"]["url"] == "https://x/img.png"
    assert out[0]["content"] == "look"  # earlier messages untouched


def test_attach_images_no_user():
    out = attach_images([{"role": "system", "content": "s"}], ["data:image/png;base64,AAA"])
    assert out[-1]["role"] == "user"


def test_thinking_budget_warning():
    assert thinking_budget_warning("Qwen3.8-27B", 256, "")
    assert thinking_budget_warning("DeepSeek-V4-Flash", 256, "") is None