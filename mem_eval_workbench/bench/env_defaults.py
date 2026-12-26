"""Environment-configurable bench defaults shared by CLI, executor, and server.

Run products default to ``/opt/mem-eval-workbench/bench-runs`` (override with
``BENCH_RUN_ROOT`` or ``RUN_ROOT``) and the shared gateway defaults to
``http://127.0.0.1:8101/v1`` (override with ``BENCH_GATEWAY_URL``, or
``GATEWAY_PORT`` for the port only). Both the workbench HTTP trigger surface
and the executor/CLI resolve through here so their paths and ports cannot drift.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from urllib.parse import urlsplit

DEFAULT_RUN_ROOT = "/opt/mem-eval-workbench/bench-runs"
DEFAULT_GATEWAY_HOST = "127.0.0.1"
DEFAULT_GATEWAY_PORT = 8101
DEFAULT_GATEWAY_URL = f"http://{DEFAULT_GATEWAY_HOST}:{DEFAULT_GATEWAY_PORT}/v1"


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def configured_run_root(env: Mapping[str, str] | None = None) -> str:
    """Run-products root: ``BENCH_RUN_ROOT``, then ``RUN_ROOT``, else default."""
    source = _env(env)
    raw = (source.get("BENCH_RUN_ROOT") or source.get("RUN_ROOT") or "").strip()
    return raw or DEFAULT_RUN_ROOT


def configured_gateway_url(env: Mapping[str, str] | None = None) -> str:
    """Gateway base URL: ``BENCH_GATEWAY_URL``, else host:``GATEWAY_PORT``/v1."""
    source = _env(env)
    explicit = (source.get("BENCH_GATEWAY_URL") or "").strip()
    if explicit:
        return explicit
    port = (source.get("GATEWAY_PORT") or "").strip() or str(DEFAULT_GATEWAY_PORT)
    return f"http://{DEFAULT_GATEWAY_HOST}:{port}/v1"


def configured_gateway_port(env: Mapping[str, str] | None = None) -> int:
    """Port matching :func:`configured_gateway_url` (gateway start / port checks)."""
    source = _env(env)
    explicit = (source.get("BENCH_GATEWAY_URL") or "").strip()
    if explicit:
        host_port = urlsplit(explicit).netloc.rsplit("@", 1)[-1]
        if ":" in host_port and not host_port.endswith("]"):
            raw_port = host_port.rsplit(":", 1)[1]
            if raw_port:
                return int(raw_port)
    raw = (source.get("GATEWAY_PORT") or "").strip()
    return int(raw) if raw else DEFAULT_GATEWAY_PORT


__all__ = [
    "DEFAULT_GATEWAY_HOST",
    "DEFAULT_GATEWAY_PORT",
    "DEFAULT_GATEWAY_URL",
    "DEFAULT_RUN_ROOT",
    "configured_gateway_port",
    "configured_gateway_url",
    "configured_run_root",
]
