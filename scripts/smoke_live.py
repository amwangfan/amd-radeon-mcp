"""Live smoke test against Radeon Cloud Token Factory (China site).

Requires RADEON_API_KEY via env or ~/.config/radeon-cloud-mcp/auth.json.
Usage:
    .venv/bin/python scripts/smoke_live.py [model_id]

Steps: list_models -> usage -> model_load -> chat (reasoning_effort=low).
Prints masked config only; never prints the key.
"""

from __future__ import annotations

import asyncio
import sys

from radeon_cloud_mcp.client import RadeonClient
from radeon_cloud_mcp.config import Config
from radeon_cloud_mcp.errors import RadeonError
from radeon_cloud_mcp.tools_tf import TokenFactoryTools


async def main() -> int:
    cfg = Config.load()
    print("config:", cfg.public_summary())
    if not cfg.api_key:
        print("FAIL: RADEON_API_KEY 未配置（env 或 auth.json）")
        return 2

    client = RadeonClient(cfg)
    tf = TokenFactoryTools(cfg, client)
    failures = 0
    try:
        try:
            models = await tf.list_models()
            print(f"\n[1] list_models OK: {models['count']} 个模型")
            for m in models["models"]:
                print(f"    - {m['id']}  ctx={m['context_length']}  vision={m['vision']}  "
                      f"thinks_default={m['thinks_by_default']}")
        except RadeonError as exc:
            failures += 1
            print("[1] list_models FAIL:", exc)

        try:
            usage = await tf.usage()
            print(f"\n[2] usage OK: rpm_limit={usage.get('rpm_limit')} "
                  f"daily_remaining_pts={usage.get('daily_cost_remaining_usd')} "
                  f"reset={usage.get('daily_reset_at')}")
        except RadeonError as exc:
            failures += 1
            print("[2] usage FAIL:", exc)

        try:
            load = await tf.model_load()
            data = load.get("data") or {}
            entries = data.get("data") if isinstance(data, dict) else data
            states = {e.get("id"): e.get("state") for e in (entries or [])}
            print(f"\n[3] model_load OK: {len(states)} 个模型负载状态（示例）")
            for mid, state in list(states.items())[:8]:
                print(f"    - {mid}: {state}")
        except RadeonError as exc:
            failures += 1
            print("[3] model_load FAIL:", exc)

        model = sys.argv[1] if len(sys.argv) > 1 else "DeepSeek-V4-Flash"
        try:
            chat = await tf.chat(
                model=model,
                prompt="用一句话介绍 ROCm。",
                system="你是简洁的助手。",
                reasoning_effort="low",
                max_tokens=1024,
            )
            content = (chat.get("content") or "").strip()
            print(f"\n[4] chat OK ({model}): finish={chat.get('finish_reason')}")
            print("    content:", content[:300] or "(empty)")
            reasoning = (chat.get("reasoning") or "").strip()
            if reasoning:
                print("    reasoning:", reasoning[:150], "...")
            print("    usage:", chat.get("usage"))
            print("    quota:", chat.get("quota"))
            if chat.get("warnings"):
                print("    warnings:", chat["warnings"])
            if not content:
                failures += 1
                print("    WARN: content 为空")
        except RadeonError as exc:
            failures += 1
            print(f"[4] chat FAIL ({model}):", exc)
    finally:
        await client.aclose()

    print("\nRESULT:", "ALL OK" if failures == 0 else f"{failures} step(s) failed")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))