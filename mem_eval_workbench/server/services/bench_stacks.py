"""Bench container-stack isolation, snapshot/restore, port checks, and ES cleanup.

Stack names and commands are deployment facts fixed by the plan: the five
resident Agent Memory containers are restored with
``docker compose -p agent-memory-evaluation -f
/opt/agent-memory/evaluation/environment/docker-compose.yml up -d``; bench
only ever deletes its own ES template ``bench_perf_no_replica``.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_json
from mem_eval_workbench.bench.executor_process import parse_ready_port
from mem_eval_workbench.server.services import bench_runtime as runtime

AM_PROJECT = "agent-memory-evaluation"
AM_COMPOSE = "/opt/agent-memory/evaluation/environment/docker-compose.yml"
MEM0_PROJECT = "memkit-bench-mem0"
MEMOS_PROJECT = "memkit-bench-memos"
MEM0_COMPOSE_REL = Path("deploy/bench/compose/mem0.yml")
MEMOS_COMPOSE_REL = Path("deploy/bench/compose/memos.yml")

STACKS = ("agent_memory", "mem0", "memos")
STACK_PREFIXES: dict[str, str] = {
    "agent_memory": f"{AM_PROJECT}-",
    "mem0": "memkit-bench-mem0-",
    "memos": "memkit-bench-memos-",
}
SYSTEM_STACK: dict[str, str] = {
    "agent_memory": "agent_memory",
    "mem0": "mem0",
    "hy_memory": "",
    "memos": "memos",
}
STACK_PORTS: dict[str, tuple[int, ...]] = {
    "agent_memory": (6379, 9200, 19530),
    "mem0": (6333,),
    "memos": (8000, 6335),
}
STACK_HTTP_READY: dict[str, tuple[str, ...]] = {
    "mem0": ("http://127.0.0.1:6333/collections",),
    "memos": ("http://127.0.0.1:8000/health", "http://127.0.0.1:6335/collections"),
}
BENCH_ES_URL = os.environ.get("BENCH_ES_URL", "http://127.0.0.1:9200")
BENCH_TEMPLATE = "bench_perf_no_replica"


def docker_ps() -> list[dict[str, str]]:
    """Running containers as ``[{name, status}]`` using the mandated format."""
    result = runtime.run_cmd(["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"], timeout=30.0)
    if result.returncode != 0:
        raise RuntimeError(f"docker ps 失败: {result.stderr.strip()}")
    rows: list[dict[str, str]] = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        name, _, status = line.partition("\t")
        rows.append({"name": name.strip(), "status": status.strip()})
    return rows


def docker_names(*, all_containers: bool = False) -> list[str]:
    """Container names currently known to docker (``-a`` includes stopped)."""
    argv = ["docker", "ps"]
    if all_containers:
        argv.append("-a")
    argv += ["--format", "{{.Names}}"]
    result = runtime.run_cmd(argv, timeout=30.0)
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def stack_running(stack: str, rows: Sequence[Mapping[str, str]]) -> bool:
    """True when any running container carries ``stack``'s fixed name prefix."""
    prefix = STACK_PREFIXES[stack]
    for row in rows:
        name = str(row.get("name", ""))
        status = str(row.get("status", ""))
        if name.startswith(prefix) and status.startswith("Up"):
            return True
    return False


def compose_invocation(
    stack: str,
    action: str,
    *,
    kit_root: Path,
    memos_data_dir: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Build the exact compose argv/env for ``stack``; AM project/path are fixed."""
    if stack == "agent_memory":
        base = ["docker", "compose", "-p", AM_PROJECT, "-f", AM_COMPOSE]
    elif stack == "mem0":
        base = [
            "docker",
            "compose",
            "-p",
            MEM0_PROJECT,
            "-f",
            str(Path(kit_root) / MEM0_COMPOSE_REL),
        ]
    elif stack == "memos":
        base = [
            "docker",
            "compose",
            "-p",
            MEMOS_PROJECT,
            "-f",
            str(Path(kit_root) / MEMOS_COMPOSE_REL),
        ]
    else:
        raise ValueError(f"未知容器栈: {stack!r}")
    verbs = {"up": ["up", "-d"], "stop": ["stop"], "down": ["down"]}
    if action not in verbs:
        raise ValueError(f"未知 compose 动作: {action!r}")
    env = dict(os.environ)
    if stack == "memos":
        data_dir = (memos_data_dir or "").strip()
        if not data_dir:
            raise ValueError("memos 栈需要 BENCH_MEMOS_DATA_DIR")
        env["BENCH_MEMOS_DATA_DIR"] = data_dir
    return [*base, *verbs[action]], env


def run_compose(
    stack: str,
    action: str,
    *,
    kit_root: Path,
    memos_data_dir: str | None = None,
) -> None:
    """Execute one compose action; non-zero exit raises RuntimeError."""
    argv, env = compose_invocation(stack, action, kit_root=kit_root, memos_data_dir=memos_data_dir)
    result = runtime.run_cmd(argv, env=env, timeout=600.0)
    if result.returncode != 0:
        detail = result.stderr.strip()[:400] or result.stdout.strip()[:400]
        raise RuntimeError(f"docker compose {stack} {action} 失败: {detail}")


def _inspect_memos_data_dir() -> str:
    result = runtime.run_cmd(
        ["docker", "inspect", "-f", "{{json .Mounts}}", "memkit-bench-memos-api"],
        timeout=30.0,
    )
    if result.returncode != 0:
        return ""
    try:
        mounts = json.loads(result.stdout.strip())
    except ValueError:
        return ""
    if not isinstance(mounts, list):
        return ""
    for mount in mounts:
        if not isinstance(mount, dict):
            continue
        source = str(mount.get("Source") or "")
        dest = str(mount.get("Destination") or "")
        if source and (dest == "/app/data" or "memos-data" in source):
            return source
    return ""


def capture_containers(run_dir: Path) -> dict[str, Any]:
    """Persist pre-run container rows + per-stack running state snapshot."""
    rows = docker_ps()
    stacks = {stack: stack_running(stack, rows) for stack in STACKS}
    memos_dir = _inspect_memos_data_dir() if stacks["memos"] else ""
    snapshot: dict[str, Any] = {
        "captured_at": runtime.now_iso(),
        "containers": rows,
        "stacks_running": stacks,
        "memos_data_dir": memos_dir,
    }
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(run_dir / runtime.CONTAINER_SNAPSHOT_FILENAME, snapshot)
    return snapshot


def read_snapshot(run_dir: Path) -> dict[str, Any]:
    """Read ``container-state-before.json``; missing/invalid is fatal."""
    path = Path(run_dir) / runtime.CONTAINER_SNAPSHOT_FILENAME
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"读取容器状态快照失败: {path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise RuntimeError(f"容器状态快照格式无效: {path}")
    return doc


def restore_containers(run_dir: Path, *, kit_root: Path) -> list[str]:
    """Restore every stack to its pre-run running/absent state."""
    run_dir = Path(run_dir)
    snapshot = read_snapshot(run_dir)
    pre_raw = snapshot.get("stacks_running")
    pre_map = pre_raw if isinstance(pre_raw, Mapping) else {}
    run_memos_dir = str(run_dir / "memos-data")
    snap_memos_dir = str(snapshot.get("memos_data_dir") or "")
    env_memos_dir = os.environ.get("BENCH_MEMOS_DATA_DIR", "")
    current = docker_ps()
    now = {stack: stack_running(stack, current) for stack in STACKS}
    all_names = docker_names(all_containers=True)
    actions: list[str] = []
    for stack in STACKS:
        pre_up = bool(pre_map.get(stack))
        if pre_up and not now[stack]:
            if stack == "memos":
                memos_dir: str | None = snap_memos_dir or env_memos_dir or run_memos_dir
            else:
                memos_dir = None
            run_compose(stack, "up", kit_root=kit_root, memos_data_dir=memos_dir)
            actions.append(f"up:{stack}")
        elif not pre_up:
            prefix = STACK_PREFIXES[stack]
            exists = now[stack] or any(name.startswith(prefix) for name in all_names)
            if exists:
                if stack == "memos":
                    down_dir: str | None = run_memos_dir or env_memos_dir
                else:
                    down_dir = None
                run_compose(stack, "down", kit_root=kit_root, memos_data_dir=down_dir)
                actions.append(f"down:{stack}")
    return actions


def wait_ports(ports: Sequence[int], *, timeout: float = 300.0) -> None:
    """Poll until every port accepts connections or raise after ``timeout``."""
    pending = [int(port) for port in ports]
    deadline = runtime.monotonic() + timeout
    while pending:
        pending = [port for port in pending if not runtime.port_is_open(port)]
        if not pending:
            return
        if runtime.monotonic() >= deadline:
            raise RuntimeError(f"栈端口未就绪: {pending}")
        runtime.sleep(1.0)


def wait_http(urls: Sequence[str], *, timeout: float = 300.0) -> None:
    """Poll until every URL returns HTTP 2xx or raise after ``timeout``."""
    pending = [str(url) for url in urls]
    deadline = runtime.monotonic() + timeout
    while pending:
        still_pending: list[str] = []
        for url in pending:
            try:
                with urllib.request.urlopen(url, timeout=5.0) as response:
                    ok = 200 <= int(response.status) < 300
            except OSError:
                ok = False
            if not ok:
                still_pending.append(url)
        pending = still_pending
        if not pending:
            return
        if runtime.monotonic() >= deadline:
            raise RuntimeError(f"栈 HTTP 未就绪: {pending}")
        runtime.sleep(1.0)


def isolate_for_object(
    system: str,
    run_dir: Path,
    *,
    kit_root: Path,
    wait_timeout: float = 300.0,
) -> list[str]:
    """Stop other object stacks, then ensure this object's stack is up and ready."""
    run_dir = Path(run_dir)
    target = SYSTEM_STACK.get(system, "")
    try:
        snapshot = read_snapshot(run_dir)
    except RuntimeError:
        snapshot = {}
    pre_map = snapshot.get("stacks_running")
    pre_memos = bool(pre_map.get("memos")) if isinstance(pre_map, Mapping) else False
    pre_memos_dir = str(snapshot.get("memos_data_dir") or "")
    run_memos_dir = str(run_dir / "memos-data")
    memos_stop_dir = (pre_memos_dir or run_memos_dir) if pre_memos else run_memos_dir
    rows = docker_ps()
    actions: list[str] = []
    for stack in STACKS:
        if stack == target:
            continue
        if stack_running(stack, rows):
            run_compose(
                stack,
                "stop",
                kit_root=kit_root,
                memos_data_dir=memos_stop_dir if stack == "memos" else None,
            )
            actions.append(f"stop:{stack}")
    if not target:
        return actions
    if not stack_running(target, rows):
        if target == "memos":
            Path(run_memos_dir).mkdir(parents=True, exist_ok=True)
        run_compose(
            target,
            "up",
            kit_root=kit_root,
            memos_data_dir=run_memos_dir if target == "memos" else None,
        )
        actions.append(f"up:{target}")
        wait_ports(STACK_PORTS[target], timeout=wait_timeout)
        ready_urls = STACK_HTTP_READY.get(target)
        if ready_urls:
            wait_http(ready_urls, timeout=wait_timeout)
        actions.append(f"ready:{target}")
    return actions


def discover_backend_ports(run_dir: Path) -> list[int]:
    """Backend listen ports found in environment.json and backend.log files."""
    run_dir = Path(run_dir)
    ports: set[int] = set()
    env_files = [run_dir / "environment.json", *run_dir.glob("*/environment.json")]
    for path in env_files:
        if not path.is_file():
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        backend = doc.get("backend") if isinstance(doc, dict) else None
        port = backend.get("port") if isinstance(backend, dict) else None
        if isinstance(port, int) and 0 < port < 65536:
            ports.add(port)
    logs = [run_dir / "backend.log", *run_dir.glob("*/backend.log")]
    for path in logs:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line in text.splitlines():
            port = parse_ready_port(line)
            if port is not None:
                ports.add(port)
    return sorted(ports)


def verify_ports_released(
    run_dir: Path,
    *,
    gateway_owned: bool,
    gateway_port: int = runtime.GATEWAY_PORT,
) -> list[int]:
    """Assert the owned gateway port and all run backend ports are closed."""
    ports: list[int] = [gateway_port] if gateway_owned else []
    ports.extend(discover_backend_ports(run_dir))
    checked = sorted(set(ports))
    still_open = [port for port in checked if runtime.port_is_open(port)]
    if still_open:
        raise RuntimeError(f"端口未释放: {still_open}")
    return checked


def delete_bench_template(es_url: str | None = None, *, timeout: float = 90.0) -> bool:
    """DELETE only the bench-owned ES template ``bench_perf_no_replica``."""
    base = (es_url or BENCH_ES_URL).rstrip("/")
    url = f"{base}/_template/{BENCH_TEMPLATE}"
    request = urllib.request.Request(url, method="DELETE")
    deadline = runtime.monotonic() + timeout
    while True:
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return 200 <= int(response.status) < 300
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False
            raise RuntimeError(f"删除 ES 模板失败: HTTP {exc.code}") from exc
        except OSError as exc:
            if runtime.monotonic() >= deadline:
                raise RuntimeError(f"删除 ES 模板失败: {exc}") from exc
            runtime.sleep(2.0)
