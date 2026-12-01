"""FastMCP server entry: registers Token Factory + instance tools.

Transports:
- stdio (default): ModelScope hosted deployment via uvx, and local DSH bundle.
- streamable-http: self-hosting / local debugging (--transport http --port 8000).

Credentials come from env (ModelScope service page) or ~/.config/radeon-cloud-mcp/auth.json.
"""

from __future__ import annotations

import argparse
import functools
from contextlib import asynccontextmanager

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .client import RadeonClient
from .config import Config
from .errors import RadeonError
from .tools_instance import InstanceTools
from .tools_tf import TokenFactoryTools

INSTRUCTIONS = """AMD Radeon Cloud MCP 服务（中国站 developer.amd.com.cn/radeon）。

两组工具：
1) GPU Notebook 实例（核心）：credits_status / catalog_list / instance_create /
   instance_status / instance_logs / instance_delete / instance_connect /
   instance_add_key / cli_health（以上经官方 rcc CLI）；instance_exec /
   instance_job / instance_transfer / instance_gpu_status（以上经 SSH 在实例内
   执行命令、跑后台训练任务、传文件）。
2) Token Factory 免费推理：list_models / model_load / chat / usage / ocr /
   speech / decide。

凭证：RADEON_API_KEY（rc-，推理）；RCC_TOKEN+RCC_URL（rcc_，实例管理；本地可用
rcc auth login 代替）；SSH 私钥（RADEON_SSH_IDENTITY 或 SSH_PRIVATE_KEY）。

注意：实例按小时扣 credits，不用即 instance_delete（需 confirm=true）；
持久数据放 /workspace（use_pvc=true），临时目录随实例销毁。
"""


def _as_tool_error(fn):
    """Surface our structured error text to the agent (SDK wraps plain exceptions
    into a generic 'Error executing tool' message otherwise)."""

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except RadeonError as exc:
            raise ToolError(str(exc)) from exc

    return wrapper


def create_server(
    config: Config | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> MCPServer:
    cfg = config or Config.load()
    client = RadeonClient(cfg, transport=transport)
    tf = TokenFactoryTools(cfg, client)
    inst = InstanceTools(cfg, client)

    @asynccontextmanager
    async def lifespan(_app: MCPServer):
        try:
            yield {}
        finally:
            await client.aclose()

    mcp = MCPServer("radeon-cloud-mcp", instructions=INSTRUCTIONS, lifespan=lifespan)
    tools = (
        tf.list_models, tf.model_load, tf.chat, tf.usage, tf.ocr, tf.speech, tf.decide,
        inst.credits_status, inst.catalog_list, inst.instance_create, inst.instance_status,
        inst.instance_logs, inst.instance_delete, inst.instance_connect, inst.instance_add_key,
        inst.cli_health, inst.instance_exec, inst.instance_job, inst.instance_transfer,
        inst.instance_gpu_status,
    )
    for tool in tools:
        mcp.tool()(_as_tool_error(tool))
    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="radeon-cloud-mcp",
        description="MCP server for AMD Radeon Cloud (GPU instances + Token Factory)",
    )
    parser.add_argument(
        "--transport", choices=["stdio", "http", "streamable-http"], default="stdio",
        help="stdio (default; ModelScope/DSH) or streamable-http (self-host)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host")
    parser.add_argument("--port", type=int, default=8000, help="HTTP bind port")
    args = parser.parse_args()

    mcp = create_server()
    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(transport="streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()