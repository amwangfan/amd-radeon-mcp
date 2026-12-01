"""Raw JSON-RPC smoke for a ModelScope-hosted MCP endpoint (streamable HTTP).

Uses protocolVersion 2025-06-18 (the era the ModelScope gateway serves),
like mainstream MCP clients. mcp 2.x SDK Client defaults to a newer envelope
the gateway does not accept, so this script speaks raw HTTP.

Usage: .venv/bin/python scripts/smoke_hosted.py <url_file>
url_file: a file containing the hosted endpoint URL (treat as secret, chmod 600).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx


def parse_body(resp: httpx.Response) -> dict:
    ctype = resp.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
        raise ValueError(f"no data event in SSE: {resp.text[:200]}")
    return resp.json()


async def main() -> int:
    if len(sys.argv) < 2:
        print("usage: smoke_hosted.py <url_file>")
        return 2
    url = Path(sys.argv[1]).read_text().strip().strip('"').strip()
    print("endpoint:", url[:45] + "..." + url[-8:])

    failures = 0
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    async with httpx.AsyncClient(timeout=180, headers=headers) as http:
        async def rpc(method: str, params: dict | None = None, rid: int | None = None,
                      session: str | None = None) -> tuple[dict | None, str | None]:
            h = dict(headers)
            if session:
                h["mcp-session-id"] = session
            body = {"jsonrpc": "2.0", "method": method}
            if rid is not None:
                body["id"] = rid
            if params is not None:
                body["params"] = params
            resp = await http.post(url, json=body, headers=h)
            sid = resp.headers.get("mcp-session-id", session)
            if resp.status_code >= 400:
                raise RuntimeError(f"{method}: HTTP {resp.status_code} {resp.text[:200]}")
            if rid is None:
                return None, sid
            return parse_body(resp), sid

        init, sid = await rpc("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "hosted-smoke", "version": "0.1"},
        }, rid=1)
        print("[1] initialize OK:", init["result"]["serverInfo"], "| session:", (sid or "")[:8] + "...")
        await rpc("notifications/initialized", session=sid)

        tools, _ = await rpc("tools/list", {}, rid=2, session=sid)
        names = [t["name"] for t in tools["result"]["tools"]]
        print(f"[2] tools/list: {len(names)} tools")
        if len(names) != 20:
            failures += 1

        async def call(rid: int, name: str, args: dict) -> dict:
            r, _ = await rpc("tools/call", {"name": name, "arguments": args}, rid=rid, session=sid)
            return r["result"]

        r = await call(3, "list_models", {})
        text = r["content"][0]["text"]
        count = json.loads(text).get("count")
        print(f"[3] list_models: isError={r.get('isError')} count={count}")
        failures += 0 if not r.get("isError") and count else 1

        r = await call(4, "chat", {
            "model": "DeepSeek-V4-Flash",
            "prompt": "用一句话说明你正在通过 ModelScope 托管的 MCP 服务运行。",
            "reasoning_effort": "low", "max_tokens": 512,
        })
        text = r["content"][0]["text"]
        print(f"[4] chat: isError={r.get('isError')}")
        try:
            data = json.loads(text)
            print("    content:", (data.get("content") or "")[:200])
            print("    quota:", data.get("quota"))
        except ValueError:
            print("    text:", text[:300])
        failures += 1 if r.get("isError") else 0

        r = await call(5, "cli_health", {})
        text = r["content"][0]["text"]
        print(f"[5] cli_health (RCC_TOKEN cross-device): isError={r.get('isError')}")
        print("    ", text[:400].replace("\n", " "))
        failures += 1 if r.get("isError") else 0

        r = await call(6, "credits_status", {})
        text = r["content"][0]["text"]
        print(f"[6] credits_status: isError={r.get('isError')}")
        print("    ", text[:250].replace("\n", " "))
        failures += 1 if r.get("isError") else 0

    print("\nHOSTED SMOKE:", "ALL OK" if failures == 0 else f"{failures} step(s) failed")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))