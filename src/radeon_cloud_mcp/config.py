"""Configuration: environment variables first, then a 600-permission JSON auth file.

Secrets never go into code, logs, or tool results. ModelScope hosted deployments
inject RADEON_API_KEY / RCC_TOKEN through the service detail page.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

DEFAULT_BASE_URL = "https://developer.amd.com.cn/radeon/api/v1"
DEFAULT_AUTH_FILE = Path.home() / ".config" / "radeon-cloud-mcp" / "auth.json"
DEFAULT_OUTPUT_DIRNAME = "radeon-output"


def mask_secret(value: str | None) -> str | None:
    """Mask a credential for safe display: keep prefix and last 4 chars only."""
    if not value:
        return None
    if len(value) <= 8:
        return value[:2] + "***"
    return f"{value[:4]}...{value[-4:]}"


@dataclass
class Config:
    api_key: str | None = None
    base_url: str = DEFAULT_BASE_URL
    rcc_token: str | None = None
    output_dir: Path = field(default_factory=lambda: Path.cwd() / DEFAULT_OUTPUT_DIRNAME)
    auth_file: Path = DEFAULT_AUTH_FILE
    request_timeout: float = 600.0
    max_concurrency: int = 8
    rpm_default: int = 20
    # SSH access to GPU instances (operation / training tools)
    ssh_identity: str | None = None      # path to a local private key (local mode)
    ssh_private_key: str | None = None   # raw private key content (hosted mode, via env)
    ssh_known_hosts: str | None = None   # known_hosts path; None disables host-key verification

    @classmethod
    def load(cls, environ: Mapping[str, str] | None = None) -> "Config":
        env = os.environ if environ is None else environ
        auth_path = Path(env.get("RADEON_MCP_AUTH_FILE") or str(DEFAULT_AUTH_FILE)).expanduser()
        file_data: dict = {}
        if auth_path.is_file():
            try:
                loaded = json.loads(auth_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    file_data = loaded
            except (OSError, ValueError):
                file_data = {}

        def pick(env_key: str, file_key: str, default: str | None = None) -> str | None:
            return env.get(env_key) or file_data.get(file_key) or default

        base_url = (pick("RADEON_BASE_URL", "base_url", DEFAULT_BASE_URL) or DEFAULT_BASE_URL).rstrip("/")
        output_dir = Path(
            pick("RADEON_OUTPUT_DIR", "output_dir", str(Path.cwd() / DEFAULT_OUTPUT_DIRNAME))
        ).expanduser()
        try:
            timeout = float(env.get("RADEON_REQUEST_TIMEOUT") or file_data.get("request_timeout") or 600.0)
        except (TypeError, ValueError):
            timeout = 600.0
        try:
            concurrency = int(env.get("RADEON_MAX_CONCURRENCY") or file_data.get("max_concurrency") or 8)
        except (TypeError, ValueError):
            concurrency = 8

        return cls(
            api_key=pick("RADEON_API_KEY", "api_key"),
            base_url=base_url,
            rcc_token=pick("RCC_TOKEN", "rcc_token"),
            output_dir=output_dir,
            auth_file=auth_path,
            request_timeout=timeout,
            max_concurrency=max(1, concurrency),
            ssh_identity=pick("RADEON_SSH_IDENTITY", "ssh_identity"),
            ssh_private_key=pick("SSH_PRIVATE_KEY", "ssh_private_key"),
            ssh_known_hosts=pick("RADEON_SSH_KNOWN_HOSTS", "ssh_known_hosts"),
        )

    def public_summary(self) -> dict:
        """Non-secret configuration summary, safe to return from tools."""
        return {
            "base_url": self.base_url,
            "api_key": mask_secret(self.api_key) or "(not configured)",
            "rcc_token": mask_secret(self.rcc_token) or "(not configured; rcc local login may still work)",
            "output_dir": str(self.output_dir),
        }