"""SSH/SFTP access to GPU Notebook instances via asyncssh (pure Python).

Works in local mode (existing ~/.ssh key) and in ModelScope hosted containers
(SSH_PRIVATE_KEY env content written to a 600 temp file; no system ssh needed).

Connection info (ssh_host/ssh_port/ssh_username) comes from `rcc instance status`.
Host-key verification is OFF by default (known_hosts=None) for first-connect
convenience on ephemeral instances; set RADEON_SSH_KNOWN_HOSTS to enforce it.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

import asyncssh

from .config import Config
from .errors import RadeonError, setup_error

IDENTITY_CANDIDATES = ("~/.ssh/id_ed25519", "~/.ssh/id_ecdsa", "~/.ssh/id_rsa")
JOB_DIR = "/root/radeon-jobs"


class SSHManager:
    def __init__(self, config: Config, get_status: Callable[[], Awaitable[dict]]) -> None:
        self.config = config
        self._get_status = get_status
        self._info_cache: dict | None = None
        self._info_cached_at = 0.0
        self._temp_key_path: Path | None = None

    # -- identity -----------------------------------------------------------

    def resolve_identity(self) -> Path:
        if self.config.ssh_private_key:
            if self._temp_key_path is None or not self._temp_key_path.exists():
                fd, name = tempfile.mkstemp(prefix="radeon-mcp-ssh-", suffix=".key")
                with os.fdopen(fd, "w") as fh:
                    key = self.config.ssh_private_key
                    fh.write(key if key.endswith("\n") else key + "\n")
                os.chmod(name, 0o600)
                self._temp_key_path = Path(name)
            return self._temp_key_path
        if self.config.ssh_identity:
            path = Path(self.config.ssh_identity).expanduser()
            if not path.is_file():
                raise RadeonError(f"SSH 私钥不存在：{path}", code="ssh_identity_not_found")
            return path
        for candidate in IDENTITY_CANDIDATES:
            path = Path(candidate).expanduser()
            if path.is_file():
                return path
        raise setup_error(
            "实例操作工具不可用（无 SSH 私钥）",
            "RADEON_SSH_IDENTITY",
            "本地模式：指定私钥路径（默认尝试 ~/.ssh/id_ed25519 等），并先用 instance_add_key 上传公钥；"
            "托管模式：注入 SSH_PRIVATE_KEY（私钥内容）。",
        )

    # -- connection -----------------------------------------------------------

    async def connection_info(self, *, force: bool = False) -> dict:
        now = time.monotonic()
        if not force and self._info_cache and now - self._info_cached_at < 60.0:
            return self._info_cache
        status = await self._get_status()
        data = status if isinstance(status, dict) else {}
        host = data.get("ssh_host")
        port = data.get("ssh_port")
        if not host or not port:
            raise RadeonError(
                "实例未提供 SSH 连接信息（未 ready、未启用 SSH 或无实例）",
                code="ssh_unavailable",
                hint="先 instance_status 确认 ready；创建时保持 ssh=true 并已 instance_add_key。",
            )
        self._info_cache = {
            "host": host,
            "port": int(port),
            "username": data.get("ssh_username") or "root",
            "instance_id": data.get("instance_id"),
        }
        self._info_cached_at = now
        return self._info_cache

    async def connect(self) -> asyncssh.SSHClientConnection:
        info = await self.connection_info()
        identity = self.resolve_identity()
        known_hosts: Any = self.config.ssh_known_hosts or None
        try:
            return await asyncssh.connect(
                info["host"],
                port=info["port"],
                username=info["username"],
                client_keys=[str(identity)],
                known_hosts=known_hosts,
                connect_timeout=20,
            )
        except asyncssh.PermissionDenied as exc:
            raise RadeonError(
                "SSH 认证被拒绝", code="ssh_permission_denied",
                hint="公钥须在该实例创建之前已上传（instance_add_key）；确认私钥与上传的公钥配对。",
            ) from exc
        except (asyncssh.Error, OSError) as exc:
            raise RadeonError(
                f"SSH 连接失败：{exc}", code="ssh_connect_failed",
                hint="确认实例 ready 且 ssh_host/port 可达；连接信息变化时重试（缓存 60s）。",
            ) from exc

    # -- operations -----------------------------------------------------------

    async def run(self, command: str, *, timeout: float = 120.0) -> dict:
        conn = await self.connect()
        try:
            try:
                result = await conn.run(command, timeout=timeout, check=False)
            except (asyncssh.TimeoutError, asyncio.TimeoutError) as exc:
                raise RadeonError(
                    f"命令超过 {timeout:g}s 未完成", code="exec_timeout",
                    hint="长任务（训练等）用 instance_exec(background=true) 后台执行，再用 instance_job 跟进。",
                ) from exc
            except (asyncssh.Error, OSError) as exc:
                raise RadeonError(
                    f"远程执行失败：{exc}", code="ssh_exec_failed",
                    hint="确认实例仍在运行（instance_status）；连接信息变化时重试。",
                ) from exc
            return {
                "exit_code": result.exit_status,
                "stdout": result.stdout or "",
                "stderr": result.stderr or "",
            }
        finally:
            conn.close()
            await conn.wait_closed()

    async def start_background(self, command: str, *, log_file: str | None = None) -> dict:
        """Launch a detached job (setsid) with pid/exit-code/log files; return its pid."""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        log = log_file or f"{JOB_DIR}/job-{stamp}-{uuid.uuid4().hex[:8]}.log"
        pid_file = log + ".pid"
        exit_file = log + ".exit"
        job_dir = shlex.quote(str(Path(log).parent))
        inner = (
            f"echo $$ > {shlex.quote(pid_file)}\n"
            f"{command}\n"
            f"echo $? > {shlex.quote(exit_file)}\n"
        )
        pid_q = shlex.quote(pid_file)
        wrapped = (
            f"mkdir -p {job_dir}; "
            f"setsid sh -c {shlex.quote(inner)} > {shlex.quote(log)} 2>&1 < /dev/null & "
            f"i=0; while [ ! -s {pid_q} ] && [ $i -lt 12 ]; do sleep 0.25; i=$((i+1)); done; "
            f"cat {pid_q} 2>/dev/null"
        )
        result = await self.run(wrapped, timeout=30)
        lines = (result["stdout"] or "").strip().splitlines()
        pid = None
        for line in reversed(lines):
            if line.strip().isdigit():
                pid = int(line.strip())
                break
        if pid is None:
            raise RadeonError(
                "后台任务启动失败（未取得 PID）", code="background_start_failed",
                body={"stdout": result["stdout"], "stderr": result["stderr"]},
            )
        return {"pid": pid, "log_file": log, "pid_file": pid_file, "exit_file": exit_file}

    async def job_status(self, pid: int, *, exit_file: str | None = None) -> dict:
        checks = [f"if kill -0 {pid} 2>/dev/null; then echo RUNNING; else echo EXITED; fi"]
        if exit_file:
            checks.append(f"[ -f {shlex.quote(exit_file)} ] && cat {shlex.quote(exit_file)} || true")
        checks.append(f"ps -o pid,etime,stat,args -p {pid} 2>/dev/null || true")
        result = await self.run("\n".join(checks), timeout=30)
        lines = (result["stdout"] or "").strip().splitlines()
        running = bool(lines) and lines[0].strip() == "RUNNING"
        exit_code = None
        if len(lines) > 1 and lines[1].strip().lstrip("-").isdigit():
            exit_code = int(lines[1].strip())
        return {
            "pid": pid,
            "running": running,
            "exit_code": exit_code,
            "process": "\n".join(lines[2:]) if len(lines) > 2 else None,
        }

    async def job_logs(self, log_file: str, *, tail: int = 100) -> dict:
        result = await self.run(f"tail -n {int(tail)} {shlex.quote(log_file)}", timeout=30)
        return {"log_file": log_file, "tail": result["stdout"], "stderr": result["stderr"] or None}

    async def job_stop(self, pid: int) -> dict:
        cmd = (
            f"kill -TERM -{pid} 2>/dev/null || kill -TERM {pid} 2>/dev/null; "
            f"sleep 2; "
            f"if kill -0 {pid} 2>/dev/null; then kill -KILL -{pid} 2>/dev/null || kill -KILL {pid} 2>/dev/null; fi; "
            f"if kill -0 {pid} 2>/dev/null; then echo STILL_RUNNING; else echo STOPPED; fi"
        )
        result = await self.run(cmd, timeout=30)
        return {"pid": pid, "result": (result["stdout"] or "").strip()}

    async def transfer(self, direction: str, local_path: str, remote_path: str) -> dict:
        local = Path(local_path).expanduser()
        conn = await self.connect()
        try:
            async with conn.start_sftp_client() as sftp:
                if direction == "upload":
                    if not local.exists():
                        raise RadeonError(f"本地路径不存在：{local}", code="file_not_found")
                    await sftp.put(str(local), remote_path, recurse=True, preserve=True)
                    size = local.stat().st_size if local.is_file() else None
                else:
                    await sftp.get(remote_path, str(local), recurse=True, preserve=True)
                    size = local.stat().st_size if local.is_file() else None
            return {
                "direction": direction,
                "local_path": str(local),
                "remote_path": remote_path,
                "bytes": size,
            }
        except (asyncssh.Error, OSError) as exc:
            raise RadeonError(
                f"SFTP 传输失败：{exc}", code="sftp_error",
                hint="确认远程路径/权限与本地父目录存在；持久化数据放 /workspace（随实例销毁保留，需 use_pvc）。",
            ) from exc
        finally:
            conn.close()
            await conn.wait_closed()