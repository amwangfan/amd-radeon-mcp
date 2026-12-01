"""Direct unit tests for ssh.py (audit F6): identity resolution, background
wrapper construction, pid/exit parsing, connection-info caching, error mapping."""

import asyncio
import os
import stat
from pathlib import Path

import asyncssh
import pytest

import radeon_cloud_mcp.ssh as ssh_mod
from radeon_cloud_mcp.config import Config
from radeon_cloud_mcp.errors import RadeonError
from radeon_cloud_mcp.ssh import SSHManager


def make_manager(config, status=None):
    async def get_status():
        return status if status is not None else {
            "ssh_host": "h.example", "ssh_port": 32014, "ssh_username": "root",
            "instance_id": "i-1",
        }
    return SSHManager(config, get_status)


# -- identity ---------------------------------------------------------------


def test_identity_from_private_key_content(config, tmp_path):
    config.ssh_private_key = "-----BEGIN OPENSSH PRIVATE KEY-----\nFAKE\n-----END OPENSSH PRIVATE KEY-----"
    mgr = make_manager(config)
    path = mgr.resolve_identity()
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text().endswith("\n")
    # second call reuses the same temp file
    assert mgr.resolve_identity() == path


def test_identity_from_path(config, tmp_path):
    key = tmp_path / "mykey"
    key.write_text("fake")
    config.ssh_identity = str(key)
    mgr = make_manager(config)
    assert mgr.resolve_identity() == key


def test_identity_missing(config, tmp_path, monkeypatch):
    config.ssh_identity = str(tmp_path / "nope")
    mgr = make_manager(config)
    with pytest.raises(RadeonError) as ei:
        mgr.resolve_identity()
    assert ei.value.code == "ssh_identity_not_found"


def test_identity_no_candidates(config, monkeypatch):
    monkeypatch.setattr(ssh_mod, "IDENTITY_CANDIDATES", ())
    mgr = make_manager(config)
    with pytest.raises(RadeonError) as ei:
        mgr.resolve_identity()
    assert ei.value.code == "not_configured"


# -- connection info -----------------------------------------------------------


async def test_connection_info_and_cache(config):
    calls = []

    async def get_status():
        calls.append(1)
        return {"ssh_host": "h", "ssh_port": 22, "ssh_username": "root"}

    mgr = SSHManager(config, get_status)
    info = await mgr.connection_info()
    assert info["host"] == "h" and info["port"] == 22
    await mgr.connection_info()
    assert len(calls) == 1
    await mgr.connection_info(force=True)
    assert len(calls) == 2


async def test_connection_info_unavailable(config):
    mgr = make_manager(config, status={"ready": False})
    with pytest.raises(RadeonError) as ei:
        await mgr.connection_info()
    assert ei.value.code == "ssh_unavailable"


# -- background job ---------------------------------------------------------------


async def test_start_background_wrapper(config, monkeypatch):
    mgr = make_manager(config)
    captured = {}

    async def fake_run(command, *, timeout=120.0):
        captured["command"] = command
        captured["timeout"] = timeout
        return {"exit_code": 0, "stdout": "4242\n", "stderr": ""}

    monkeypatch.setattr(mgr, "run", fake_run)
    job = await mgr.start_background("python train.py --epochs 10")
    assert job["pid"] == 4242
    assert job["log_file"].startswith("/root/radeon-jobs/job-")
    cmd = captured["command"]
    assert "setsid sh -c" in cmd
    assert "python train.py --epochs 10" in cmd
    assert ".pid" in cmd and ".exit" in cmd
    assert "while [ ! -s" in cmd  # pid polling, not a single sleep
    assert captured["timeout"] == 30


async def test_start_background_custom_log(config, monkeypatch):
    mgr = make_manager(config)

    async def fake_run(command, *, timeout=120.0):
        return {"exit_code": 0, "stdout": "7\n", "stderr": ""}

    monkeypatch.setattr(mgr, "run", fake_run)
    job = await mgr.start_background("x", log_file="/workspace/logs/train.log")
    assert job["log_file"] == "/workspace/logs/train.log"
    assert job["exit_file"] == "/workspace/logs/train.log.exit"


async def test_start_background_no_pid(config, monkeypatch):
    mgr = make_manager(config)

    async def fake_run(command, *, timeout=120.0):
        return {"exit_code": 0, "stdout": "", "stderr": "boom"}

    monkeypatch.setattr(mgr, "run", fake_run)
    with pytest.raises(RadeonError) as ei:
        await mgr.start_background("x")
    assert ei.value.code == "background_start_failed"


async def test_job_status_parsing(config, monkeypatch):
    mgr = make_manager(config)

    async def fake_run(command, *, timeout=120.0):
        assert "kill -0 4242" in command
        return {"exit_code": 0, "stdout": "RUNNING\n0\n  PID ELAPSED STAT ARGS\n 4242 01:02 S python\n", "stderr": ""}

    monkeypatch.setattr(mgr, "run", fake_run)
    out = await mgr.job_status(4242, exit_file="/x.log.exit")
    assert out["running"] is True and out["exit_code"] == 0
    assert "4242" in out["process"]


async def test_job_status_exited(config, monkeypatch):
    mgr = make_manager(config)

    async def fake_run(command, *, timeout=120.0):
        return {"exit_code": 0, "stdout": "EXITED\n1\n", "stderr": ""}

    monkeypatch.setattr(mgr, "run", fake_run)
    out = await mgr.job_status(99)
    assert out["running"] is False and out["exit_code"] == 1


async def test_job_logs_quoting(config, monkeypatch):
    mgr = make_manager(config)
    captured = {}

    async def fake_run(command, *, timeout=120.0):
        captured["command"] = command
        return {"exit_code": 0, "stdout": "line1\nline2", "stderr": ""}

    monkeypatch.setattr(mgr, "run", fake_run)
    out = await mgr.job_logs("/root/radeon-jobs/my log.log", tail=50)
    assert "tail -n 50" in captured["command"]
    assert "'/root/radeon-jobs/my log.log'" in captured["command"]
    assert out["tail"] == "line1\nline2"


async def test_job_stop(config, monkeypatch):
    mgr = make_manager(config)

    async def fake_run(command, *, timeout=120.0):
        assert "kill -TERM -4242" in command and "kill -KILL -4242" in command
        return {"exit_code": 0, "stdout": "STOPPED\n", "stderr": ""}

    monkeypatch.setattr(mgr, "run", fake_run)
    out = await mgr.job_stop(4242)
    assert out["result"] == "STOPPED"


# -- run() error mapping ---------------------------------------------------------------


class FakeConn:
    def __init__(self, exc=None, result=None):
        self._exc = exc
        self._result = result
        self.closed = False

    async def run(self, command, timeout=None, check=False):
        if self._exc:
            raise self._exc
        return self._result

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


async def test_run_timeout_maps_to_exec_timeout(config, monkeypatch):
    mgr = make_manager(config)
    conn = FakeConn(exc=asyncssh.TimeoutError(None, "sleep 999", None, None, None, None, "", ""))

    async def fake_connect():
        return conn

    monkeypatch.setattr(mgr, "connect", fake_connect)
    with pytest.raises(RadeonError) as ei:
        await mgr.run("sleep 999", timeout=1)
    assert ei.value.code == "exec_timeout" and conn.closed


async def test_run_channel_error_mapped(config, monkeypatch):
    mgr = make_manager(config)
    conn = FakeConn(exc=asyncssh.ChannelOpenError(2, "closed"))

    async def fake_connect():
        return conn

    monkeypatch.setattr(mgr, "connect", fake_connect)
    with pytest.raises(RadeonError) as ei:
        await mgr.run("ls")
    assert ei.value.code == "ssh_exec_failed" and conn.closed