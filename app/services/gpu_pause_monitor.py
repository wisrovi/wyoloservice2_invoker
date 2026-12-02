"""GPU health checking, startup metadata registration, and node pause monitoring."""

import contextlib
import json
import os
import shutil
import subprocess  # nosec B404
import time
from datetime import datetime
from typing import Any

from utils.wredis_client import create_wredis_client


def check_gpu_health() -> tuple[bool, str]:
    """Check GPU health and NVIDIA driver responsiveness via nvidia-smi.

    Returns:
        tuple[bool, str]: A tuple of (is_healthy, status_message).
    """
    try:
        res = subprocess.run(  # nosec B603 B607
            ["nvidia-smi", "--query-gpu=gpu_name,driver_version,temperature.gpu", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        output = res.stdout.strip()
        if not output:
            return False, "nvidia-smi returned empty output"
        return True, output.splitlines()[0]
    except subprocess.CalledProcessError as err:
        return False, f"nvidia-smi returned exit code {err.returncode}: {err.stderr.strip()}"
    except subprocess.TimeoutExpired:
        return False, "nvidia-smi timed out after 5 seconds"
    except FileNotFoundError:
        return True, "nvidia-smi not found (CPU or development mode)"
    except Exception as exc:  # pylint: disable=broad-exception-caught
        return False, f"Unexpected GPU healthcheck error: {exc}"


def _detect_host_memory_totals() -> tuple[str, str]:
    """Resolve physical RAM and swap totals from environment or /proc/meminfo.

    Returns:
        tuple[str, str]: Formatted (physical_ram_total, physical_swap_total) strings.
    """
    proc_ram = ""
    proc_swap = ""
    if os.path.exists("/proc/meminfo"):
        with contextlib.suppress(OSError, ValueError), open("/proc/meminfo", encoding="utf-8") as mem_file:
            for line in mem_file:
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    proc_ram = f"{max(1, round(kb / (1024 * 1024)))}g"
                elif line.startswith("SwapTotal:"):
                    kb = int(line.split()[1])
                    proc_swap = f"{max(0, round(kb / (1024 * 1024)))}g"

    ram_total = os.getenv("WORKER_PHYSICAL_RAM_TOTAL") or proc_ram or os.getenv("WORKER_RAM_MEMORY", "16g")
    swap_total = os.getenv("WORKER_SWAP_TOTAL") or proc_swap or "0g"
    return str(ram_total), str(swap_total)


def _decode_redis_hash(raw_hash: dict[Any, Any]) -> dict[str, str]:
    """Decode bytes keys and values from a Redis hash response into strings.

    Args:
        raw_hash (dict[Any, Any]): Raw mapping returned by hgetall.

    Returns:
        dict[str, str]: UTF-8 decoded string mapping.
    """
    return {
        (k.decode("utf-8") if isinstance(k, bytes) else str(k)): (v.decode("utf-8") if isinstance(v, bytes) else str(v))
        for k, v in raw_hash.items()
    }


def register_startup_metadata(
    app_inst: Any,
    node_name: str,
    private_queue_ip: str,
    version: str,
) -> None:
    """Register worker version, node identity, and physical resources in Redis.

    Refreshes physical host hardware specifications while preserving any pre-existing
    dynamic operator limits (max_gpu_percent, max_ram, max_cpu_cores, shm_size_gb,
    pause_state, pause_until) already stored in Redis.

    Args:
        app_inst (Any): Celery application instance.
        node_name (str): Celery worker node hostname.
        private_queue_ip (str): Worker host IP / private queue identifier.
        version (str): Current invoker software version string.
    """
    worker_host = private_queue_ip or os.getenv("WORKER_HOST", "unknown")
    try:
        redis_client = create_wredis_client(app_inst.conf.broker_url, socket_timeout=5.0)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        hostname = os.getenv("WORKER_HOSTNAME", node_name)
        gpu_model = os.getenv("WORKER_GPU_MODEL", "unknown")
        gpu_count = os.getenv("WORKER_GPU_COUNT", "1")
        gpu_memory = os.getenv("WORKER_GPU_MEMORY", "unknown")
        ram_total, swap_total = _detect_host_memory_totals()
        cpu_cores = os.getenv("WORKER_CPU_CORES", os.getenv("WORKER_CPU_CORES_AVAILABLE", "2"))

        version_payload = {
            "version": version,
            "node_name": node_name,
            "worker_host": worker_host,
            "hostname": hostname,
            "os": os.getenv("WORKER_OS", "linux"),
            "cpu_cores": cpu_cores,
            "gpu_count": gpu_count,
            "gpu_model": gpu_model,
            "gpu_memory": gpu_memory,
            "ram_total": ram_total,
            "swap_total": swap_total,
            "registered_at": now_str,
        }
        redis_client.set(f"invoker:{worker_host}:version", json.dumps(version_payload))
        redis_client.set(f"invoker:{worker_host}:celery_node_name", node_name, ex=86400 * 7)

        res_key = f"invoker:{worker_host}:resources"
        existing = _decode_redis_hash(redis_client.hgetall(res_key) or {})

        updates: dict[str, str] = {
            "hostname": hostname,
            "physical_gpu_model": gpu_model,
            "physical_gpu_count": gpu_count,
            "physical_gpu_memory_total": gpu_memory,
            "physical_ram_total": ram_total,
            "physical_swap_total": swap_total,
            "physical_cpu_cores": cpu_cores,
            "status": "online",
            "last_seen": now_str,
            "version": version,
        }

        raw_shm_default = os.getenv("WORKER_SHM_MEMORY", "8g").rstrip("gGbBmMkK") or "8"
        preserved_defaults = {
            "max_gpu_percent": os.getenv("MAX_GPU", "30"),
            "max_ram": os.getenv("WORKER_RAM_MEMORY", "6g"),
            "max_cpu_cores": os.getenv("WORKER_CPU_CORES_AVAILABLE", cpu_cores),
            "shm_size_gb": raw_shm_default,
            "pause_state": "active",
            "pause_until": "",
        }
        for field, default_val in preserved_defaults.items():
            if field not in existing or existing[field] == "":
                resolved_val = default_val
                if field == "pause_state":
                    raw_state = redis_client.get(f"invoker:{worker_host}:pause_state")
                    if raw_state:
                        resolved_val = raw_state.decode("utf-8") if isinstance(raw_state, bytes) else str(raw_state)
                elif field == "pause_until":
                    raw_until = redis_client.get(f"invoker:{worker_host}:pause_until")
                    if raw_until:
                        resolved_val = raw_until.decode("utf-8") if isinstance(raw_until, bytes) else str(raw_until)
                updates[field] = str(resolved_val)

        redis_client.hset(res_key, mapping=updates)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        print(f"[STARTUP METADATA] Warning: Failed to register startup metadata in Redis: {exc}")


def _update_disk_telemetry(redis_client: Any, res_key: str, check_path: str) -> bool:
    """Measure host disk space and update Redis resource hash.

    Args:
        redis_client (Any): Connected Redis client.
        res_key (str): Redis hash key for worker resources.
        check_path (str): Filesystem path to inspect.

    Returns:
        bool: True if disk free space is below critical threshold, False otherwise.
    """
    try:
        du = shutil.disk_usage(check_path)
        free_gb = du.free / (1024**3)
        total_gb = du.total / (1024**3)
        free_pct = (du.free / du.total) * 100.0 if du.total > 0 else 0.0
        disk_warning = free_pct < 10.0 or free_gb < 5.0
        disk_critical = free_pct < 5.0 or free_gb < 2.0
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


def _resolve_pause_state(redis_client: Any, private_queue_ip: str, now: float) -> tuple[str, bool]:
    """Resolve current node pause state and legacy pause flag from Redis.

    Args:
        redis_client (Any): Connected Redis client.
        private_queue_ip (str): Worker host IP identifier.
        now (float): Current UNIX timestamp.

    Returns:
        tuple[str, bool]: Effective state string and boolean indicating legacy pause key presence.
    """
    state_key = f"invoker:{private_queue_ip}:pause_state"
    until_key = f"invoker:{private_queue_ip}:pause_until"
    pause_flag_key = f"invoker:{private_queue_ip}:pause"

    state_bytes = redis_client.get(state_key)
    state = (
        state_bytes.decode("utf-8")
        if isinstance(state_bytes, bytes)
        else (str(state_bytes) if state_bytes else "active")
    )

    if state == "paused_temporal":
        until_bytes = redis_client.get(until_key)
        if until_bytes:
            until_str = until_bytes.decode("utf-8") if isinstance(until_bytes, bytes) else str(until_bytes)
            if now >= float(until_str):
                redis_client.set(state_key, "active")
                redis_client.delete(until_key)
                state = "active"
        else:
            redis_client.set(state_key, "active")
            state = "active"

    legacy_paused = bool(redis_client.exists(pause_flag_key)) if state == "active" else False
    return state, legacy_paused


def pause_monitor_thread(
    app_inst: Any,
    node_name: str,
    private_queue_ip: str,
    config: dict[str, Any],
    version: str,
) -> None:
    """Monitor pause state, GPU health, disk space, and publish heartbeats to Redis.

    Args:
        app_inst (Any): Celery application instance.
        node_name (str): Celery worker node name.
        private_queue_ip (str): Host IP bound to private queue.
        config (dict[str, Any]): Worker invoker configuration.
        version (str): Worker version string.
    """
    print(f"[PAUSE MONITOR] Starting monitor thread for node: {node_name} (IP: {private_queue_ip})")
    public_queues = ["gpus_high", "gpus_medium", "gpus_low", "wyolo_gpu_queue"]
    public_queues_active = True
    gpu_error_active = False

    results_dir = config.get("results_dir", "/home/wyolo/train_service_results")
    check_path = results_dir if os.path.exists(results_dir) else "/"
    res_key = f"invoker:{private_queue_ip}:resources"
    heartbeat_key = f"invoker:{private_queue_ip}:heartbeat"
    redis_client: Any = None

    while True:
        try:
            if redis_client is None:
                redis_client = create_wredis_client(app_inst.conf.broker_url, socket_timeout=5.0)

            now = time.time()
            state, legacy_paused = _resolve_pause_state(redis_client, private_queue_ip, now)
            effective_state = "paused" if legacy_paused else state

            gpu_healthy, gpu_msg = check_gpu_health()
            if not gpu_healthy:
                if not gpu_error_active:
                    redis_client.hset(res_key, "status", "gpu_unhealthy")
                    redis_client.hset(res_key, "gpu_error", gpu_msg)
                    gpu_error_active = True
            elif gpu_error_active:
                redis_client.hset(res_key, "status", "online")
                redis_client.hdel(res_key, "gpu_error")
                gpu_error_active = False

            disk_critical = _update_disk_telemetry(redis_client, res_key, check_path)

            heartbeat_payload = {
                "hostname": node_name,
                "ip": private_queue_ip,
                "version": version,
                "status": "gpu_unhealthy" if not gpu_healthy else effective_state,
                "timestamp": now,
            }
            redis_client.set(heartbeat_key, json.dumps(heartbeat_payload), ex=30)
            redis_client.set(f"invoker:{private_queue_ip}:celery_node_name", node_name, ex=86400 * 7)
            redis_client.hset(res_key, "last_seen", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

            should_pause = (
                state in ("paused_perpetual", "paused_temporal", "paused", "draining")
                or legacy_paused
                or not gpu_healthy
                or disk_critical
            )
            if should_pause and public_queues_active:
                for q_name in public_queues:
                    app_inst.control.cancel_consumer(q_name, destination=[node_name])
                public_queues_active = False
            elif not should_pause and not public_queues_active:
                for q_name in public_queues:
                    app_inst.control.add_consumer(q_name, destination=[node_name])
                public_queues_active = True
        except Exception as exc:  # pylint: disable=broad-exception-caught
            print(f"[PAUSE MONITOR] Error in monitor loop: {exc}")
            redis_client = None
        time.sleep(10)
