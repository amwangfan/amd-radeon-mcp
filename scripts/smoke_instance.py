"""Read-only live checks for the instance-management tool chain (requires rcc login).

Usage: .venv/bin/python scripts/smoke_instance.py
Runs: cli_health -> credits_status -> catalog_list -> instance_status.
Creates nothing; spends no credits.
"""

from __future__ import annotations

import asyncio
import json
import sys

from radeon_cloud_mcp.config import Config
from radeon_cloud_mcp.errors import RadeonError
from radeon_cloud_mcp.tools_instance import InstanceTools


def show(label: str, result: dict, limit: int = 1200) -> None:
    text = json.dumps(result, ensure_ascii=False, indent=1, default=str)
    print(f"\n== {label} ==")
    print(text[:limit] + ("..." if len(text) > limit else ""))


async def main() -> int:
    cfg = Config.load()
    tools = InstanceTools(cfg, client=None)
    failures = 0

    for label, coro in (
        ("cli_health", tools.cli_health()),
        ("credits_status", tools.credits_status()),
        ("catalog_list", tools.catalog_list()),
        ("instance_status", tools.instance_status()),
    ):
        try:
            show(label, await coro)
        except RadeonError as exc:
            failures += 1
            print(f"\n== {label} FAIL == {exc}")

    print("\nRESULT:", "ALL OK" if failures == 0 else f"{failures} check(s) failed")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))