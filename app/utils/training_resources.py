"""Resource limits resolution and memory parsing utilities for worker executor."""

import os
from typing import Any

from .wredis_client import create_wredis_client


def parse_memory_to_bytes(mem_str: str) -> int:
    """Convert human-readable memory string (e.g. '8g', '512m') into bytes.

    Args:
        mem_str (str): Memory string with unit suffix.

    Returns:
        int: Value in bytes.
    """
    mem_str = str(mem_str).strip().lower()
    units = {
        "b": 1,
        "k": 1024,
        "kb": 1024,
        "m": 1024**2,
        "mb": 1024**2,
        "g": 1024**3,
        "gb": 1024**3,
    }
    for unit, factor in sorted(units.items(), key=lambda x: -len(x[0])):
        if mem_str.endswith(unit):
            try:
                num = float(mem_str[: -len(unit)])
                return int(num * factor)
            except ValueError:
                pass
    try:
        return int(float(mem_str))
    except ValueError:
        return 6 * (1024**3)


def resolve_redis_broker_url(environments: dict[str, str], config: dict[str, Any]) -> str:
    """Resolve Redis connection URL from config, CONTROL_HOST, or REDIS_URL.

    Args:
        environments (dict[str, str]): Runtime environment variables mapping.
        config (dict[str, Any]): Invoker configuration dictionary.

    Returns:
        str: Validated Redis connection URL.
    """
    if config.get("redis_url"):
        return str(config["redis_url"])
    if environments.get("CONTROL_HOST"):
        port = environments.get("REDIS_PORT", "23437")
        db_idx = environments.get("REDIS_DB", "0")
        return f"redis://{environments['CONTROL_HOST']}:{port}/{db_idx}"
    return str(environments.get("REDIS_URL") or os.getenv("REDIS_URL", "redis://localhost:23437/0"))


def apply_redis_dynamic_resources(
    environments: dict[str, str],
    config: dict[str, Any],
    invoker_name: str,
) -> None:
    """Fetch and apply host resource limits from Redis broker if registered.

    Args:
        environments (dict[str, str]): Target environment mapping mutated in-place.
        config (dict[str, Any]): Invoker settings dictionary.
        invoker_name (str): Identifier of the executing worker invoker.
    """
    worker_ip = os.getenv("WORKER_HOST") or environments.get("WORKER_HOST")
    if not worker_ip:
        return

    try:
        redis_url = resolve_redis_broker_url(environments, config)
        r_cli = create_wredis_client(redis_url, socket_timeout=3.0)
        res_hash = r_cli.hgetall(f"invoker:{worker_ip}:resources")
        if not res_hash:
            return

        decoded = {
            (k.decode("utf-8") if isinstance(k, bytes) else str(k)): (
                v.decode("utf-8") if isinstance(v, bytes) else str(v)
            )
            for k, v in res_hash.items()
        }
        if decoded.get("max_gpu_percent"):
            raw_gpu = decoded["max_gpu_percent"]
            try:
                environments["MAX_GPU"] = str(int(float(raw_gpu)))
            except (ValueError, TypeError):
                environments["MAX_GPU"] = str(raw_gpu)
        if decoded.get("max_ram"):
            environments["WORKER_RAM_MEMORY"] = decoded["max_ram"]
        if decoded.get("max_cpu_cores"):
            environments["WORKER_CPU_CORES_AVAILABLE"] = decoded["max_cpu_cores"]
        if decoded.get("shm_size_gb"):
            raw_shm = decoded["shm_size_gb"]
            environments["WORKER_SHM_MEMORY"] = (
                f"{raw_shm}g" if not str(raw_shm).endswith(("g", "m", "k", "b")) else str(raw_shm)
            )
        print(
            f"--- [INVOKER:{invoker_name}] Applied dynamic resources from Redis: "
            f"MAX_GPU={environments.get('MAX_GPU')}%, RAM={environments.get('WORKER_RAM_MEMORY')}, "
            f"CPU={environments.get('WORKER_CPU_CORES_AVAILABLE')}, "
            f"SHM={environments.get('WORKER_SHM_MEMORY')} ---"
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        print(f"--- [INVOKER:{invoker_name}] Warning: Could not fetch limits from Redis: {exc} ---")
