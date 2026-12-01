import json

import httpx

from radeon_cloud_mcp.server import create_server

from conftest import CATALOG, router

EXPECTED_TOOLS = {
    "list_models", "model_load", "chat", "usage", "ocr", "speech", "decide",
    "credits_status", "catalog_list", "instance_create", "instance_status",
    "instance_logs", "instance_delete", "instance_connect", "instance_add_key",
    "cli_health", "instance_exec", "instance_job", "instance_transfer",
    "instance_gpu_status",
}


async def test_tool_listing_and_schemas(config):
    mcp = create_server(config, transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    assert names == EXPECTED_TOOLS
    by_name = {t.name: t for t in tools}
    chat_schema = by_name["chat"].input_schema
    assert "model" in chat_schema["properties"]
    assert chat_schema.get("required") == ["model"]
    decide_schema = by_name["decide"].input_schema
    assert "state" in decide_schema["properties"]
    delete_schema = by_name["instance_delete"].input_schema
    assert "confirm" in delete_schema["properties"]


async def test_call_list_models_via_server(config):
    mcp = create_server(
        config,
        transport=httpx.MockTransport(router({("GET", "/models"): httpx.Response(200, json=CATALOG)})),
    )
    result = await mcp.call_tool("list_models", {})
    assert not getattr(result, "isError", False)
    structured = getattr(result, "structuredContent", None) or getattr(result, "structured_content", None)
    if structured is None:
        text = "".join(block.text for block in result.content if hasattr(block, "text"))
        structured = json.loads(text)
    assert structured["count"] == 2


async def test_call_missing_key_is_error(nokey_config):
    mcp = create_server(nokey_config, transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    try:
        result = await mcp.call_tool("list_models", {})
        assert getattr(result, "isError", False)
        text = "".join(block.text for block in result.content if hasattr(block, "text"))
        assert "RADEON_API_KEY" in text
    except Exception as exc:  # SDK may surface tool errors as exceptions
        assert "RADEON_API_KEY" in str(exc)


async def test_call_validation_error(config):
    mcp = create_server(config, transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    try:
        result = await mcp.call_tool("instance_delete", {})
        text = "".join(block.text for block in result.content if hasattr(block, "text"))
        assert getattr(result, "isError", False) or "confirm" in text
    except Exception as exc:
        assert "confirm" in str(exc)