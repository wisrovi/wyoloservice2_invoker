"""Live NVIDIA GPU telemetry, host capacity helpers, and invoker control signal handlers."""

import contextlib
import json
import os
import shutil
import signal
import subprocess  # nosec B404
import threading
from typing import Any

_ACTIVE_TASKS_LOCK = threading.Lock()
_ACTIVE_STATE: dict[str, int] = {"count": 0}


def increment_active_executor_tasks() -> int:
    """Increment the in-process counter of currently running executor tasks."""
    with _ACTIVE_TASKS_LOCK:
        _ACTIVE_STATE["count"] += 1
        return _ACTIVE_STATE["count"]


def decrement_active_executor_tasks() -> int:
    """Decrement the in-process counter of currently running executor tasks."""
    with _ACTIVE_TASKS_LOCK:
        _ACTIVE_STATE["count"] = max(0, _ACTIVE_STATE["count"] - 1)
        return _ACTIVE_STATE["count"]


def get_active_executor_tasks() -> int:
    """Return the current number of active executor tasks on this invoker."""
    with _ACTIVE_TASKS_LOCK:
        return _ACTIVE_STATE["count"]


def detect_host_memory_totals() -> tuple[str, str]:
    """Resolve physical RAM and swap totals from environment or /proc/meminfo."""
    proc_ram = ""
    proc_swap = ""
    if os.path.exists("/proc/meminfo"):
        with contextlib.suppress(OSError, ValueError), open("/proc/meminfo", encoding="utf-8") as mem_file:
            for line in mem_file:
                if line.startswith("MemTotal:"):
                    proc_ram = f"{max(1, round(int(line.split()[1]) / (1024 * 1024)))}g"
                elif line.startswith("SwapTotal:"):
                    proc_swap = f"{max(0, round(int(line.split()[1]) / (1024 * 1024)))}g"

    ram_total = os.getenv("WORKER_PHYSICAL_RAM_TOTAL") or proc_ram or os.getenv("WORKER_RAM_MEMORY", "16g")
    swap_total = os.getenv("WORKER_SWAP_TOTAL") or proc_swap or "0g"
    return str(ram_total), str(swap_total)


def decode_redis_hash(raw_hash: dict[Any, Any]) -> dict[str, str]:
    """Decode bytes keys and values from a Redis hash response into strings."""
    return {
        (k.decode("utf-8") if isinstance(k, bytes) else str(k)): (v.decode("utf-8") if isinstance(v, bytes) else str(v))
        for k, v in raw_hash.items()
    }


def update_disk_telemetry(redis_client: Any, res_key: str, check_path: str) -> bool:
    """Measure host disk space and update Redis resource hash."""
    try:
        du = shutil.disk_usage(check_path)
        free_gb = du.free / (1024**3)
        total_gb = du.total / (1024**3)
        free_pct = (du.free / du.total) * 100.0 if du.total > 0 else 0.0
        disk_warning = free_pct < 20.0 or free_gb < 15.0
        disk_critical = free_pct < 15.0 or free_gb < 10.0
        redis_client.hset(
            res_key,
            mapping={
                "disk_free_gb": f"{free_gb:.1f}",
                "disk_total_gb": f"{total_gb:.1f}",
                "disk_free_pct": f"{free_pct:.1f}",
                "disk_warning": "true" if disk_warning else "false",
            },
        )
        return disk_critical
    except Exception:  # pylint: disable=broad-exception-caught
        return False


def _clean_metric_token(token: str) -> str:
    """Normalize a single CSV metric field emitted by nvidia-smi."""
    cleaned = token.strip()
    if not cleaned or "N/A" in cleaned.upper() or "NOT SUPPORTED" in cleaned.upper():
        return "0"
    return cleaned


def update_live_gpu_telemetry(redis_client: Any, worker_ip: str, res_key: str) -> None:
    """Query nvidia-smi sensors and active compute processes and publish to Redis."""
    with contextlib.suppress(Exception):
        gpu_res = subprocess.run(  # nosec B603 B607
            [
                "nvidia-smi",
                "--query-gpu=temperature.gpu,power.draw,power.limit,utilization.gpu,memory.used",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        lines = [ln.strip() for ln in gpu_res.stdout.splitlines() if ln.strip()]
        if lines:
            parts = [p.strip() for p in lines[0].split(",")]
            if len(parts) >= 5:
                redis_client.hset(
                    res_key,
                    mapping={
                        "gpu_temp_c": _clean_metric_token(parts[0]),
                        "gpu_power_watts": _clean_metric_token(parts[1]),
                        "gpu_tdp_watts": _clean_metric_token(parts[2]),
                        "gpu_compute_util_pct": _clean_metric_token(parts[3]),
                        "gpu_memory_used": _clean_metric_token(parts[4]),
                    },
                )

    with contextlib.suppress(Exception):
        proc_res = subprocess.run(  # nosec B603 B607
            ["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        processes: list[dict[str, Any]] = []
        for raw_line in proc_res.stdout.splitlines():
            cols = [c.strip() for c in raw_line.split(",")] if raw_line.strip() else []
            if len(cols) >= 3:
                pid_val: int | str = int(cols[0]) if cols[0].isdigit() else cols[0]
                processes.append({"pid": pid_val, "process_name": cols[1], "used_memory": _clean_metric_token(cols[2])})
        redis_client.set(f"invoker:{worker_ip}:gpu_processes", json.dumps(processes), ex=60)


def handle_invoker_control_signals(redis_client: Any, worker_ip: str) -> None:
    """Poll and execute prune_signal and idle restart_signal commands from Redis."""
    prune_key = f"invoker:{worker_ip}:prune_signal"
    with contextlib.suppress(Exception):
        if redis_client.get(prune_key):
            redis_client.delete(prune_key)
            if os.path.exists("/var/run/docker.sock"):
                subprocess.run(  # nosec B603 B607
                    ["docker", "image", "prune", "-f"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )

    restart_key = f"invoker:{worker_ip}:restart_signal"
    with contextlib.suppress(Exception):
        if redis_client.get(restart_key):
            redis_client.delete(restart_key)
            if get_active_executor_tasks() == 0:
                print(f"[PAUSE MONITOR] Restart signal received on idle invoker {worker_ip}. Exiting cleanly.")
                os.kill(os.getpid(), signal.SIGTERM)
