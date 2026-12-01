import asyncio
import json

import pytest

import radeon_cloud_mcp.tools_instance as ti
from radeon_cloud_mcp.errors import RadeonError
from radeon_cloud_mcp.tools_instance import InstanceTools, _console_url


@pytest.fixture
def tools(config):
    return InstanceTools(config, client=None)


def patch_rcc(tools, monkeypatch, result=None, error=None):
    recorded = []

    async def fake(args, *, timeout=120.0, json_output=True):
        recorded.append({"args": args, "timeout": timeout, "json_output": json_output})
        if error:
            raise error
        return result if result is not None else {"exit_code": 0, "data": {"ok": True}, "stderr": None}

    monkeypatch.setattr(tools, "_rcc", fake)
    return recorded


async def test_delete_requires_confirm(tools, monkeypatch):
    recorded = patch_rcc(tools, monkeypatch)
    with pytest.raises(RadeonError) as ei:
        await tools.instance_delete()
    assert ei.value.code == "confirmation_required" and not recorded
    await tools.instance_delete(confirm=True)
    assert recorded[0]["args"] == ["instance", "delete", "--yes"]


async def test_create_args_and_idempotency(tools, monkeypatch):
    recorded = patch_rcc(tools, monkeypatch)
    out = await tools.instance_create(
        env="PyTorch · Stable", pod_type="one-click", resource_template="resource-16c55g1u",
        use_pvc=True, ssh=False, wait=False,
    )
    args = recorded[0]["args"]
    assert args[:2] == ["instance", "create"]
    assert "--use-pvc" in args and "--no-ssh" in args and "--no-wait" in args
    assert "--idempotency-key" in args
    key = args[args.index("--idempotency-key") + 1]
    assert key.startswith("mcp-") and out["idempotency_key"] == key
    assert recorded[0]["timeout"] == 90.0


async def test_create_wait_timeout_is_not_failure(tools, monkeypatch):
    patch_rcc(tools, monkeypatch, error=RadeonError("wait timed out", code="rcc_exit_5"))
    out = await tools.instance_create(env="e", pod_type="p", resource_template="r")
    assert out["local_wait_timed_out"] is True and out["idempotency_key"]
    assert "instance_status" in out["hint"]


async def test_create_default_waits_and_ssh_on(tools, monkeypatch):
    recorded = patch_rcc(tools, monkeypatch)
    await tools.instance_create(env="e", pod_type="p", resource_template="r")
    args = recorded[0]["args"]
    assert "--no-ssh" not in args and "--no-wait" not in args
    assert recorded[0]["timeout"] == 300.0


async def test_catalog_and_status_passthrough(tools, monkeypatch):
    recorded = patch_rcc(tools, monkeypatch, result={"exit_code": 0, "data": {"ready": True}, "stderr": None})
    out = await tools.instance_status()
    assert out["data"]["ready"] is True
    await tools.catalog_list(kind="environment")
    assert recorded[1]["args"] == ["catalog", "list", "--kind", "environment"]


async def test_connect_mode_validation(tools, monkeypatch):
    patch_rcc(tools, monkeypatch)
    with pytest.raises(RadeonError):
        await tools.instance_connect(mode="vnc")
    out = await tools.instance_connect(mode="jupyter")
    assert out["sensitive"]


async def test_exec_foreground(tools, monkeypatch):
    captured = {}

    async def fake_run(command, *, timeout=120.0):
        captured["command"] = command
        captured["timeout"] = timeout
        return {"exit_code": 0, "stdout": "ok", "stderr": ""}

    monkeypatch.setattr(tools.ssh, "run", fake_run)
    out = await tools.instance_exec("echo ok", workdir="/workspace", timeout_sec=9999)
    assert captured["command"] == "cd /workspace && echo ok"
    assert captured["timeout"] == 600.0  # clamped
    assert out["exit_code"] == 0 and out["stdout"] == "ok"


async def test_exec_background(tools, monkeypatch):
    async def fake_bg(command, *, log_file=None):
        return {"pid": 4242, "log_file": log_file or "/root/radeon-jobs/job.log",
                "pid_file": "x.pid", "exit_file": "x.exit"}

    monkeypatch.setattr(tools.ssh, "start_background", fake_bg)
    out = await tools.instance_exec("python train.py", background=True)
    assert out["background"] is True and out["pid"] == 4242
    assert "instance_job" in out["hint"]


async def test_exec_empty_command(tools):
    with pytest.raises(RadeonError):
        await tools.instance_exec("   ")


async def test_job_validation_and_dispatch(tools, monkeypatch):
    with pytest.raises(RadeonError):
        await tools.instance_job(action="restart", pid=10)
    with pytest.raises(RadeonError):
        await tools.instance_job(action="status", pid=0)
    with pytest.raises(RadeonError):
        await tools.instance_job(action="logs", pid=10)

    captured = {}

    async def fake_status(pid, *, exit_file=None):
        captured["status"] = (pid, exit_file)
        return {"pid": pid, "running": True}

    async def fake_logs(log_file, *, tail=100):
        captured["logs"] = (log_file, tail)
        return {"tail": "line"}

    async def fake_stop(pid):
        captured["stop"] = pid
        return {"result": "STOPPED"}

    monkeypatch.setattr(tools.ssh, "job_status", fake_status)
    monkeypatch.setattr(tools.ssh, "job_logs", fake_logs)
    monkeypatch.setattr(tools.ssh, "job_stop", fake_stop)
    await tools.instance_job(action="status", pid=10, log_file="/x.log")
    assert captured["status"] == (10, "/x.log.exit")
    await tools.instance_job(action="logs", pid=10, log_file="/x.log", tail=50)
    assert captured["logs"] == ("/x.log", 50)
    await tools.instance_job(action="stop", pid=10)
    assert captured["stop"] == 10


async def test_transfer_validation_and_dispatch(tools, monkeypatch):
    with pytest.raises(RadeonError):
        await tools.instance_transfer(direction="sideways", local_path="a", remote_path="b")

    async def fake_transfer(direction, local_path, remote_path):
        return {"direction": direction, "local_path": local_path, "remote_path": remote_path}

    monkeypatch.setattr(tools.ssh, "transfer", fake_transfer)
    out = await tools.instance_transfer("upload", "/tmp/a", "/workspace/a")
    assert out["direction"] == "upload"


async def test_gpu_status(tools, monkeypatch):
    async def fake_run(command, *, timeout=120.0):
        assert command == "rocm-smi"
        return {"exit_code": 0, "stdout": "GPU table", "stderr": ""}

    monkeypatch.setattr(tools.ssh, "run", fake_run)
    out = await tools.instance_gpu_status()
    assert out["rocm_smi"] == "GPU table"


# -- _rcc subprocess layer ------------------------------------------------------


class FakeProc:
    def __init__(self, rc, out=b"", err=b"", delay=0.0):
        self.returncode = rc
        self._out, self._err, self._delay = out, err, delay
        self.killed = False

    async def communicate(self):
        if self._delay:
            await asyncio.sleep(self._delay)
        return self._out, self._err

    def kill(self):
        self.killed = True

    async def wait(self):
        return self.returncode


def patch_subprocess(monkeypatch, proc):
    captured = {}

    async def fake_exec(*cmd, stdout=None, stderr=None, env=None):
        captured["cmd"] = cmd
        captured["env"] = env
        return proc

    monkeypatch.setattr(ti.shutil, "which", lambda name: "/fake/rcc" if name == "rcc" else None)
    monkeypatch.setattr(ti.asyncio, "create_subprocess_exec", fake_exec)
    return captured


async def test_rcc_json_success(config, monkeypatch):
    tools = InstanceTools(config, client=None)
    captured = patch_subprocess(monkeypatch, FakeProc(0, b'{"ready":true}', b"progress"))
    out = await tools._rcc(["instance", "status"])
    assert out["data"] == {"ready": True}
    assert captured["cmd"][0] == "/fake/rcc"
    assert captured["cmd"][1:3] == ("--output", "json")


async def test_rcc_exit_code_error(config, monkeypatch):
    tools = InstanceTools(config, client=None)
    patch_subprocess(monkeypatch, FakeProc(2, b"", b"not logged in"))
    with pytest.raises(RadeonError) as ei:
        await tools._rcc(["instance", "status"])
    assert ei.value.code == "rcc_exit_2" and "rcc auth login" in ei.value.hint


async def test_rcc_local_timeout_maps_exit5(config, monkeypatch):
    tools = InstanceTools(config, client=None)
    proc = FakeProc(0, delay=0.2)
    patch_subprocess(monkeypatch, proc)
    with pytest.raises(RadeonError) as ei:
        await tools._rcc(["instance", "create"], timeout=0.01)
    assert ei.value.code == "rcc_exit_5" and proc.killed


async def test_rcc_token_env_pairing(config, monkeypatch):
    config.rcc_token = "rcc_testtoken"
    tools = InstanceTools(config, client=None)
    captured = patch_subprocess(monkeypatch, FakeProc(0, b"{}"))
    await tools._rcc(["status"])
    env = captured["env"]
    assert env["RCC_TOKEN"] == "rcc_testtoken"
    assert env["RCC_URL"] == "https://developer.amd.com.cn/radeon"


def test_console_url_derivation():
    assert _console_url("https://developer.amd.com.cn/radeon/api/v1") == "https://developer.amd.com.cn/radeon"
    assert _console_url("https://other.example/api/v1") == "https://other.example"
    assert _console_url("https://x/no-api") == "https://developer.amd.com.cn/radeon"


def test_rcc_command_python_fallback(monkeypatch):
    monkeypatch.setattr(ti.shutil, "which", lambda name: None)
    monkeypatch.setattr(ti.Path, "exists", lambda self: False)
    cmd = ti._rcc_command()
    assert cmd[0] == ti.sys.executable and cmd[1] == "-c"
    assert "amd_oneclick_sdk.cli" in cmd[2]


def test_rcc_command_missing_sdk(monkeypatch):
    import builtins
    monkeypatch.setattr(ti.shutil, "which", lambda name: None)
    monkeypatch.setattr(ti.Path, "exists", lambda self: False)
    real_import = builtins.__import__

    def fake_import(name, *a, **k):
        if name == "amd_oneclick_sdk":
            raise ImportError("no sdk")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(RadeonError) as ei:
        ti._rcc_command()
    assert ei.value.code == "not_configured"


async def test_cli_health_collects_errors(tools, monkeypatch):
    async def fake(args, *, timeout=120.0, json_output=True):
        if args == ["doctor"]:
            raise RadeonError("doctor failed", code="rcc_exit_1")
        return {"exit_code": 0, "data": {"logged_in": True}, "stderr": None}

    monkeypatch.setattr(tools, "_rcc", fake)
    monkeypatch.setattr(ti.shutil, "which", lambda name: "/fake/rcc")
    out = await tools.cli_health()
    assert "error" in out["doctor"] and out["auth_status"]["data"]["logged_in"] is True