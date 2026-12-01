"""Phase 2 tools: GPU Notebook instance deployment, management, operation, training.

Lifecycle via the official `rcc` CLI (pip: amd-oneclick-sdk) with --output json;
in-instance operation/training via asyncssh (see ssh.py). Each account has ONE
current instance; no instance IDs are passed. Running instances spend credits
every hour (1 credit/GPU/hour) — destroy when done.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

from .client import RadeonClient
from .config import Config
from .errors import RadeonError, setup_error
from .ssh import SSHManager

CHINA_CONSOLE_URL = "https://developer.amd.com.cn/radeon"
EXIT_HINTS = {
    1: "服务/网络/协议错误：检查连通性后重试；详情见 stderr。",
    2: "用法/本地配置/认证错误：托管模式确认 RCC_TOKEN 与 RCC_URL 成对配置；本地模式运行 rcc auth login。",
    5: "本地等待超时，服务端操作可能仍在进行：用 instance_status / instance_logs 跟进，勿盲目重建。",
    130: "用户中断；服务端操作不受影响。",
}
OUTPUT_CAP = 100_000  # chars of stdout/stderr returned to the agent


def _cap(text: str | None) -> str | None:
    if text is None:
        return None
    if len(text) > OUTPUT_CAP:
        return text[:OUTPUT_CAP] + f"\n...[truncated, total {len(text)} chars]"
    return text


def _rcc_command() -> list[str]:
    """Resolve how to invoke rcc: PATH binary, venv sibling, or direct Python
    entry (hosted containers may not expose dependency scripts on PATH)."""
    found = shutil.which("rcc")
    if found:
        return [found]
    candidate = Path(sys.executable).with_name("rcc")
    if candidate.exists():
        return [str(candidate)]
    try:
        import amd_oneclick_sdk  # noqa: F401
        return [
            sys.executable, "-c",
            "import sys; from amd_oneclick_sdk.cli import main; sys.argv[0]='rcc'; sys.exit(main())",
        ]
    except ImportError:
        raise setup_error(
            "实例管理工具不可用（未找到 rcc CLI）",
            "RCC_TOKEN",
            "安装：pip install amd-oneclick-sdk；本地登录：rcc auth login（无浏览器机器用 --no-browser）。",
        )


def _console_url(base_url: str) -> str:
    if base_url.endswith("/api/v1"):
        return base_url[: -len("/api/v1")]
    return CHINA_CONSOLE_URL


class InstanceTools:
    def __init__(self, config: Config, client: RadeonClient, ssh: SSHManager | None = None) -> None:
        self.config = config
        self.client = client
        self.ssh = ssh or SSHManager(config, self._status_data)

    # -- rcc subprocess -------------------------------------------------------

    async def _rcc(self, args: list[str], *, timeout: float = 120.0, json_output: bool = True) -> dict:
        cmd = [*_rcc_command(), *(["--output", "json"] if json_output else []), *args]
        env = os.environ.copy()
        if self.config.rcc_token:
            env["RCC_TOKEN"] = self.config.rcc_token
            env.setdefault("RCC_URL", _console_url(self.config.base_url))
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
            )
        except OSError as exc:
            raise RadeonError(f"无法启动 rcc：{exc}", code="rcc_spawn_failed") from exc
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError):
            proc.kill()
            await proc.wait()
            raise RadeonError(
                f"rcc 本地等待超过 {timeout:g}s；服务端操作可能仍在进行",
                code="rcc_exit_5", hint=EXIT_HINTS[5],
            )
        rc = proc.returncode
        stdout = out.decode("utf-8", errors="replace")
        stderr = err.decode("utf-8", errors="replace")
        parsed: Any = None
        if json_output and stdout.strip():
            try:
                parsed = json.loads(stdout)
            except ValueError:
                parsed = None
        if rc != 0:
            detail = parsed if parsed is not None else (stdout.strip() or stderr.strip())
            raise RadeonError(
                f"rcc 失败 (exit {rc})：{str(detail)[:1500]}",
                code=f"rcc_exit_{rc}", hint=EXIT_HINTS.get(rc),
                body={"stderr": _cap(stderr.strip()) or None},
            )
        return {
            "exit_code": rc,
            "data": parsed if parsed is not None else stdout.strip(),
            "stderr": _cap(stderr.strip()) or None,
        }

    async def _status_data(self) -> dict:
        result = await self._rcc(["instance", "status"], timeout=60)
        data = result["data"]
        return data if isinstance(data, dict) else {}

    # -- account / catalog ------------------------------------------------------

    async def credits_status(self) -> dict:
        """账户一览：登录状态、credits 余额、当前实例。实例按小时扣 credits
        （1 credit/GPU/小时），余额耗尽实例会被删除——先保存工作到持久 /workspace。
        开发者积分兑换算力券见 README（1 积分=1 小时，每日≤20 积分）。"""
        return await self._rcc(["status"], timeout=60)

    async def catalog_list(self, kind: str | None = None, search: str | None = None) -> dict:
        """列出账户可用的环境镜像/资源池/资源规格（instance_create 的参数来源）。
        kind: environment | resource_pool | resource_template。可列出≠当前有空闲 GPU。"""
        args = ["catalog", "list"]
        if kind:
            args += ["--kind", kind]
        result = await self._rcc(args, timeout=60)
        if search and isinstance(result["data"], (list, dict)):
            needle = search.lower()
            items = result["data"] if isinstance(result["data"], list) else result["data"].get("items") or []
            if isinstance(items, list):
                result["data"] = [
                    item for item in items
                    if needle in json.dumps(item, ensure_ascii=False).lower()
                ]
        return result

    # -- lifecycle ---------------------------------------------------------------

    async def instance_create(
        self,
        env: str,
        pod_type: str,
        resource_template: str,
        use_pvc: bool = False,
        wait: bool = True,
        ssh: bool = True,
        idempotency_key: str | None = None,
    ) -> dict:
        """创建 GPU Notebook 实例（每账户同时仅 1 个）。参数来自 catalog_list：
        env=环境/镜像，pod_type=资源池，resource_template=规格。

        ⚠️ 实例按小时消耗 credits（ready 后 1–2 分钟内扣首小时），用完即删；
        不用时务必 instance_delete。use_pvc=true 挂载持久 /workspace（销毁后保留）。
        ssh=true（默认）需先 instance_add_key 上传公钥，之后才能用 instance_exec 等工具。
        wait=true 阻塞至 ready（通常 <1 分钟，大镜像数分钟）；本地等待超时不代表创建失败，
        用 instance_status 跟进。重试创建请带相同 idempotency_key（默认自动生成）。"""
        key = idempotency_key or f"mcp-{uuid.uuid4().hex}"
        args = [
            "instance", "create",
            "--env", env, "--pod-type", pod_type, "--resource-template", resource_template,
            "--idempotency-key", key,
        ]
        if use_pvc:
            args.append("--use-pvc")
        if not wait:
            args.append("--no-wait")
        if not ssh:
            args.append("--no-ssh")
        try:
            result = await self._rcc(args, timeout=300.0 if wait else 90.0)
        except RadeonError as exc:
            if exc.code == "rcc_exit_5":
                return {
                    "local_wait_timed_out": True,
                    "idempotency_key": key,
                    "hint": "创建请求已发出，服务端可能仍在调度：用 instance_status / instance_logs 跟进；"
                            "如需重试创建，带相同 idempotency_key。",
                }
            raise
        result["idempotency_key"] = key
        return result

    async def instance_status(self) -> dict:
        """当前实例状态：ready/status/message、instance_id、JupyterLab URL、SSH 连接信息、
        持久存储挂载情况。注意 rcc 退出码 0 不代表实例健康——以返回的 status/ready 为准。"""
        return await self._rcc(["instance", "status"], timeout=60)

    async def instance_logs(self) -> dict:
        """当前实例的启动调度事件与容器日志（创建卡住/失败时先看这里）。"""
        return await self._rcc(["instance", "logs"], timeout=60)

    async def instance_delete(self, confirm: bool = False) -> dict:
        """销毁当前实例（不可逆）。⚠️ 临时 workspace 的文件随实例删除；持久 /workspace 保留。
        必须显式传 confirm=true 才执行。销毁后轮询 instance_status 直到无运行实例
        （刚删除时可能仍显示 shutting down）。登出/停止 MCP 都不会停止计费，只有销毁会。"""
        if not confirm:
            raise RadeonError(
                "instance_delete 为破坏性操作：确认临时文件已保存后，传 confirm=true 重试",
                code="confirmation_required",
            )
        return await self._rcc(["instance", "delete", "--yes"], timeout=120)

    async def instance_connect(self, mode: str = "jupyter") -> dict:
        """获取连接方式。mode=jupyter：打印一次性 JupyterLab 链接（⚠️ 短时效、敏感，
        勿写入日志/公开分享）；mode=ssh：打印 SSH 命令。远程/托管模式下链接文本可直接使用。"""
        if mode not in ("jupyter", "ssh"):
            raise RadeonError("mode 必须是 jupyter 或 ssh", code="invalid_arguments")
        sub = "open" if mode == "jupyter" else "ssh"
        result = await self._rcc(["instance", sub, "--print"], timeout=60)
        result["sensitive"] = "Jupyter 链接一次性且短时效，视为秘密，勿公开。" if mode == "jupyter" else None
        return result

    async def instance_add_key(self, identity_file: str | None = None) -> dict:
        """上传 SSH 公钥到账户（仅本地模式有意义；首次用 SSH 前执行）。
        identity_file 为私钥路径（默认 ~/.ssh/id_ed25519，CLI 只上传公钥；无密钥时 CLI 会引导生成）。
        公钥只对上传之后创建的实例生效。托管模式请改用 SSH_PRIVATE_KEY 注入既有私钥。"""
        args = ["instance", "add-key"]
        if identity_file:
            args += ["--identity-file", str(Path(identity_file).expanduser())]
        return await self._rcc(args, timeout=120, json_output=False)

    async def cli_health(self) -> dict:
        """诊断 rcc 安装、登录态与服务连通（doctor + auth status）。
        托管模式验证 RCC_TOKEN/RCC_URL 是否可用的首选工具。"""
        report: dict[str, Any] = {}
        for name, args, as_json in (
            ("doctor", ["doctor"], False),
            ("auth_status", ["auth", "status"], True),
        ):
            try:
                report[name] = await self._rcc(args, timeout=60, json_output=as_json)
            except RadeonError as exc:
                report[name] = {"error": str(exc)}
        try:
            report["rcc_command"] = _rcc_command()
        except RadeonError as exc:
            report["rcc_command"] = str(exc)
        report["python_executable"] = sys.executable
        report["rcc_token_configured"] = bool(self.config.rcc_token)
        return report

    # -- in-instance operation / training ----------------------------------------

    async def instance_exec(
        self,
        command: str,
        timeout_sec: float = 120.0,
        background: bool = False,
        workdir: str | None = None,
        log_file: str | None = None,
    ) -> dict:
        """在实例内执行 shell 命令（SSH，root）。部署/操作/训练的核心工具。

        - 前台：返回 exit_code/stdout/stderr；timeout_sec 上限 600s。
        - background=true：setsid 脱离会话后台运行（训练等长任务），立即返回
          pid/log_file/exit_file；用 instance_job(action=status/logs/stop) 跟进。
        - workdir：先 cd 到该目录（持久数据在 /workspace）。
        示例：rocm-smi；pip install -r requirements.txt；
        background 训练：python train.py --epochs 10。"""
        if not command or not command.strip():
            raise RadeonError("command 不能为空", code="invalid_arguments")
        if workdir is not None:
            if not workdir.strip():
                raise RadeonError("workdir 不能为空字符串", code="invalid_arguments")
            full = f"cd {shlex.quote(workdir)} && {command}"
        else:
            full = command
        if background:
            job = await self.ssh.start_background(full, log_file=log_file)
            return {
                **job,
                "background": True,
                "hint": "用 instance_job(action='logs', pid=..., log_file=...) 查看进度；"
                        "action='status' 查运行状态/退出码；action='stop' 终止。",
            }
        timeout = max(1.0, min(float(timeout_sec), 600.0))
        result = await self.ssh.run(full, timeout=timeout)
        return {
            "exit_code": result["exit_code"],
            "stdout": _cap(result["stdout"]),
            "stderr": _cap(result["stderr"]),
        }

    async def instance_job(
        self,
        action: str,
        pid: int,
        log_file: str | None = None,
        tail: int = 100,
    ) -> dict:
        """管理 instance_exec(background=true) 启动的任务。
        action=status：运行中/已退出+退出码（需 log_file 读 .exit）+进程信息；
        action=logs：tail 日志（需 log_file）；action=stop：先 TERM 后 KILL（进程组）。"""
        if action not in ("status", "logs", "stop"):
            raise RadeonError("action 必须是 status/logs/stop", code="invalid_arguments")
        pid = int(pid)
        if pid <= 1:
            raise RadeonError("pid 非法", code="invalid_arguments")
        if action == "status":
            exit_file = (log_file + ".exit") if log_file else None
            return await self.ssh.job_status(pid, exit_file=exit_file)
        if action == "logs":
            if not log_file:
                raise RadeonError("logs 需要 log_file（instance_exec 后台返回中给出）", code="invalid_arguments")
            return await self.ssh.job_logs(log_file, tail=max(1, min(int(tail), 5000)))
        return await self.ssh.job_stop(pid)

    async def instance_transfer(self, direction: str, local_path: str, remote_path: str) -> dict:
        """SFTP 文件传输（支持目录递归）。direction=upload：本地→实例（训练脚本/数据）；
        download：实例→本地（ checkpoint/结果）。托管模式下 local_path 是容器内路径，
        远程用户建议改用 instance_exec 内 curl/wget 下载 URL。持久数据放 /workspace。"""
        if direction not in ("upload", "download"):
            raise RadeonError("direction 必须是 upload 或 download", code="invalid_arguments")
        return await self.ssh.transfer(direction, local_path, remote_path)

    async def instance_gpu_status(self) -> dict:
        """实例 GPU 状态（rocm-smi）：型号/利用率/显存/温度/功耗。训练前后检查 GPU 是否空闲。"""
        result = await self.ssh.run("rocm-smi", timeout=60)
        return {
            "exit_code": result["exit_code"],
            "rocm_smi": _cap(result["stdout"]),
            "stderr": _cap(result["stderr"]) or None,
        }