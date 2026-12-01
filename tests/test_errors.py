from radeon_cloud_mcp.errors import RadeonError, hint_for, setup_error, unwrap_error


def test_openai_shape():
    code, msg = unwrap_error({"error": {"message": "bad key", "code": "invalid_api_key"}})
    assert code == "invalid_api_key" and msg == "bad key"


def test_platform_wrapped():
    body = {"detail": {"error": {"message": "rate limited", "code": "token_rate_limit_exceeded"}}}
    code, msg = unwrap_error(body)
    assert code == "token_rate_limit_exceeded" and msg == "rate limited"


def test_detail_string():
    code, msg = unwrap_error({"detail": "Login required"})
    assert code is None and msg == "Login required"


def test_anthropic_envelope():
    body = {"type": "error", "error": {"type": "authentication_error", "message": "no key"}}
    code, msg = unwrap_error(body)
    assert msg == "no key"


def test_plain_text_and_none():
    assert unwrap_error("boom")[1] == "boom"
    assert unwrap_error(None)[1] == "(empty error body)"


def test_hints():
    assert "list_models" in hint_for(400, None, "Requested model X not supported")
    assert "RADEON_API_KEY" in hint_for(401, None, "Unauthorized")
    assert "instance_delete" in hint_for(400, None, "Each user can only have one active instance")
    assert "retry_after" in hint_for(429, "rate_limit_exceeded", "Rate limit exceeded")


def test_error_str_and_setup():
    err = RadeonError("msg", status=429, code="x", retry_after=15, hint="wait")
    text = str(err)
    assert "HTTP 429" in text and "retry_after=15s" in text and "hint: wait" in text
    setup = setup_error("不可用", "RADEON_API_KEY")
    assert setup.code == "not_configured" and "RADEON_API_KEY" in str(setup)