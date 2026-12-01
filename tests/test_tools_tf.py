import base64
import json

import httpx
import pytest

from radeon_cloud_mcp.errors import RadeonError
from radeon_cloud_mcp.tools_tf import TokenFactoryTools

from conftest import CATALOG, chat_events, make_client, router, sse_response

PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def make_tf(config, routes):
    client = make_client(config, router(routes))
    return TokenFactoryTools(config, client), client


async def test_list_models(config):
    tf, client = make_tf(config, {("GET", "/models"): httpx.Response(200, json=CATALOG)})
    out = await tf.list_models()
    assert out["count"] == 2
    ds = next(m for m in out["models"] if m["id"] == "DeepSeek-V4-Flash")
    assert ds["pricing_pts_per_million_tokens"]["prompt"] == 0.14
    assert ds["thinks_by_default"] is False
    gemma = next(m for m in out["models"] if m["id"] == "Gemma-4-31B-IT")
    assert gemma["vision"] is True
    out2 = await tf.list_models(query="gemma")
    assert out2["count"] == 1
    await client.aclose()


async def test_chat_normalizes_and_streams(config):
    captured = {}

    def chat_handler(request):
        captured.update(json.loads(request.content))
        return sse_response(chat_events(content=["Hi"], reasoning="hmm"))

    tf, client = make_tf(config, {
        ("GET", "/models"): httpx.Response(200, json=CATALOG),
        ("POST", "/chat/completions"): chat_handler,
    })
    out = await tf.chat(
        model="DeepSeek-V4-Flash", prompt="hello", system="be brief", reasoning_effort="low",
    )
    assert out["content"] == "Hi" and out["reasoning"] == "hmm"
    assert captured["stream"] is True
    assert captured["messages"][0] == {"role": "system", "content": "be brief"}
    assert captured["reasoning_effort"] == "low"
    await client.aclose()


async def test_chat_developer_role_normalized(config):
    captured = {}

    def chat_handler(request):
        captured.update(json.loads(request.content))
        return sse_response(chat_events(content=["ok"]))

    tf, client = make_tf(config, {
        ("GET", "/models"): httpx.Response(200, json=CATALOG),
        ("POST", "/chat/completions"): chat_handler,
    })
    out = await tf.chat(
        model="GLM-5.3-Flash",
        messages=[{"role": "developer", "content": "s"}, {"role": "user", "content": "u"}],
    )
    assert captured["messages"][0]["role"] == "system"
    assert out["warnings"] and any("developer" in w for w in out["warnings"])
    await client.aclose()


async def test_chat_invalid_tier_fails_before_http(config):
    tf, client = make_tf(config, {})
    with pytest.raises(RadeonError) as ei:
        await tf.chat(model="Qwen3.8-27B", prompt="x", reasoning_effort="high")
    assert ei.value.code == "unsupported_reasoning_effort"
    await client.aclose()


async def test_chat_prompt_and_messages_exclusive(config):
    tf, client = make_tf(config, {})
    with pytest.raises(RadeonError) as ei:
        await tf.chat(model="M", prompt="x", messages=[{"role": "user", "content": "y"}])
    assert ei.value.code == "invalid_arguments"
    with pytest.raises(RadeonError):
        await tf.chat(model="M")
    await client.aclose()


async def test_chat_nonstream_when_catalog_says_no_streaming(config):
    catalog = {"data": [{"id": "NoStream", "providers": [{"streaming": False}]}]}
    captured = {}

    def chat_handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={
            "model": "NoStream",
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"total_tokens": 3},
        })

    tf, client = make_tf(config, {
        ("GET", "/models"): httpx.Response(200, json=catalog),
        ("POST", "/chat/completions"): chat_handler,
    })
    out = await tf.chat(model="NoStream", prompt="x")
    assert "stream" not in captured
    assert out["content"] == "ok"
    await client.aclose()


async def test_usage(config):
    sample = {"rpm_limit": 30, "daily_cost_remaining_usd": 8.1, "today": {"requests": 3}}
    tf, client = make_tf(config, {("GET", "/usage"): httpx.Response(200, json=sample)})
    out = await tf.usage()
    assert out["rpm_limit"] == 30 and "pts" in out["note"]
    await client.aclose()


async def test_model_load(config):
    sample = {"object": "list", "data": [{"id": "M", "utilization": 16.3, "state": "idle"}]}
    tf, client = make_tf(config, {("GET", "/models/utilization"): httpx.Response(200, json=sample)})
    out = await tf.model_load()
    assert out["data"]["data"][0]["state"] == "idle"
    await client.aclose()


async def test_ocr(config):
    captured = {}

    def ocr_handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={
            "pages": [{"index": 0, "markdown": "# Title", "images": []}],
            "usage_info": {"pages_processed": 1}, "model": "MinerU2.5-Pro",
        })

    tf, client = make_tf(config, {("POST", "/ocr"): ocr_handler})
    out = await tf.ocr(document="https://x/paper.pdf", pages="0-2")
    assert out["markdown"] == "# Title"
    assert out["usage_info"]["pages_processed"] == 1
    assert captured["document"] == {"type": "document_url", "document_url": "https://x/paper.pdf"}
    assert captured["pages"] == "0-2"
    await client.aclose()


async def test_ocr_images_saved(config):
    tf, client = make_tf(config, {("POST", "/ocr"): httpx.Response(200, json={
        "pages": [{"index": 0, "markdown": "m", "images": [{"base64": PNG_B64}]}],
        "usage_info": {"pages_processed": 1},
    })})
    out = await tf.ocr(document="https://x/a.pdf", include_images=True)
    assert out["saved_images"] and out["saved_images"][0]["file"]
    from pathlib import Path
    assert Path(out["saved_images"][0]["file"]).exists()
    await client.aclose()


async def test_speech_saves_file(config):
    tf, client = make_tf(config, {
        ("POST", "/audio/speech"): httpx.Response(
            200, content=b"FAKEMP3DATA", headers={"content-type": "audio/mpeg"}),
    })
    out = await tf.speech(input="你好", response_format="mp3")
    from pathlib import Path
    assert Path(out["file"]).read_bytes() == b"FAKEMP3DATA"
    assert out["bytes"] == 11 and "CC-BY-NC" in out["license_note"]
    out2 = await tf.speech(input="hi", return_base64=True)
    assert out2["data_url"].startswith("data:audio/mpeg;base64,")
    assert base64.b64decode(out2["data_url"].split(",", 1)[1]) == b"FAKEMP3DATA"
    await client.aclose()


async def test_speech_validation(config):
    tf, client = make_tf(config, {})
    with pytest.raises(RadeonError):
        await tf.speech(input="")
    with pytest.raises(RadeonError):
        await tf.speech(input="x" * 4097)
    with pytest.raises(RadeonError):
        await tf.speech(input="x", voice="alloy")
    with pytest.raises(RadeonError):
        await tf.speech(input="x", response_format="aac")
    with pytest.raises(RadeonError) as ei:
        await tf.speech(input="x", ref_audio="data:audio/wav;base64,AAA", voice="male")
    assert ei.value.code == "invalid_arguments"
    await client.aclose()


async def test_decide(config):
    captured = {}
    answers = {"urgent": {"type": "noul", "noul": 0.99, "probabilities": {"yes": 0.99, "no": 0.01},
                          "confidence": 0.99}}

    def handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"answers": answers, "usage": {"input_tokens": 10}, "model": "d3"})

    tf, client = make_tf(config, {("POST", "/systemone"): handler})
    questions = {"urgent": {"type": "noul", "instructions": "Is it urgent?"}}
    out = await tf.decide(state={"ticket": "x"}, questions=questions)
    assert out["answers"]["urgent"]["confidence"] == 0.99
    assert captured["model"] == "d3" and captured["state"] == {"ticket": "x"}
    await client.aclose()


async def test_decide_validation(config):
    tf, client = make_tf(config, {})
    with pytest.raises(RadeonError):
        await tf.decide(state="s", questions={}, model="d3")
    with pytest.raises(RadeonError):
        await tf.decide(state="s", questions={"q": {"type": "bogus", "instructions": "x"}})
    with pytest.raises(RadeonError):
        await tf.decide(state="s", questions={"q": {"type": "choice", "instructions": "x"}})
    with pytest.raises(RadeonError):
        await tf.decide(state="s", questions={"q": {"type": "noul", "instructions": "x"}}, model="gpt")
    await client.aclose()


async def test_nokey_setup_hint(nokey_config):
    tf, client = make_tf(nokey_config, {})
    with pytest.raises(RadeonError) as ei:
        await tf.list_models()
    assert ei.value.code == "not_configured"
    await client.aclose()