"""End-to-end stdio JSON-RPC smoke: spawn the server as an MCP client would.

Verifies initialize -> tools/list -> tools/call (live list_models with configured
key) -> structured isError rendering (instance_delete confirm gate).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

SERVER = str(Path(__file__).resolve().parent.parent / ".venv/bin/radeon-cloud-mcp")


async def main() -> int:
    proc = await asyncio.create_subprocess_exec(
        SERVER, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def send(obj: dict) -> None:
        proc.stdin.write((json.dumps(obj) + "\n").encode())
        await proc.stdin.drain()

    async def recv(timeout: float = 60.0) -> dict:
        line = await asyncio.wait_for(proc.stdout.readline(), timeout)
        if not line:
            err = await proc.stderr.read()
            raise RuntimeError(f"server closed stdout; stderr: {err.decode()[-2000:]}")
        return json.loads(line)

    try:
        await send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "smoke-stdio", "version": "0.1"},
        }})
        init = await recv()
        info = init["result"]["serverInfo"]
        print(f"[1] initialize OK: {info.get('name')} {info.get('version', '')}")

        await send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        await send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = await recv()
        names = [t["name"] for t in tools["result"]["tools"]]
        print(f"[2] tools/list OK: {len(names)} tools")
        assert len(names) == 20, names

        await send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "list_models", "arguments": {}}})
        r = await recv()
        result = r["result"]
        text = result["content"][0]["text"]
        print(f"[3] tools/call list_models: isError={result.get('isError')}")
        payload = json.loads(text)
        print(f"    live catalog: {payload.get('count')} models")
        assert not result.get("isError") and payload.get("count", 0) > 0

        await send({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
            "name": "instance_delete", "arguments": {}}})
        r = await recv()
        result = r["result"]
        text = result["content"][0]["text"]
        print(f"[4] confirm gate: isError={result.get('isError')}")
        print(f"    message: {text[:160]}")
        assert result.get("isError") and "confirm=true" in text

        print("\nSTDIO SMOKE: ALL OK")
        return 0
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 10)
        except asyncio.TimeoutError:
            proc.kill()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))