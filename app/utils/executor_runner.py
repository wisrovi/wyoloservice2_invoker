"""Container execution dispatch and metric recovery logic for RunTraining step."""

import contextlib
import os
from typing import Any

from .env_loader import load_env_file
from .orchestrator import get_orchestrator
from .training_resources import (
    apply_redis_dynamic_resources,
    parse_memory_to_bytes,
    resolve_redis_broker_url,
)
from .training_timeouts import resolve_training_timeouts
from .wredis_client import create_wredis_client


def _resolve_trial_identifier(current_config: dict[str, Any], task_id: str | None) -> str:
    """Resolve trial identifier preserving zero-indexed trial numbers.

    Args:
        current_config (dict[str, Any]): Active trial training configuration.
        task_id (str | None): Fallback Celery task identifier.

    Returns:
        str: Resolved trial ID string.
    """
    raw_trial_id = current_config.get("trial_id")
    if raw_trial_id is not None and str(raw_trial_id) != "":
        return str(raw_trial_id)
    raw_trial_num = current_config.get("trial_number")
    if raw_trial_num is not None and str(raw_trial_num) != "":
        return str(raw_trial_num)
    return str(task_id or "0")


def prepare_executor_environment(
    config: dict[str, Any],
    current_config: dict[str, Any],
    invoker_name: str,
) -> tuple[dict[str, str], int, int, float]:
    """Prepare environment variables and calculate resource limits for executor container.

    Args:
        config (dict[str, Any]): Invoker settings dictionary.
        current_config (dict[str, Any]): Active trial training configuration.
        invoker_name (str): Identifier of invoker worker.

    Returns:
        tuple[dict[str, str], int, int, float]: Environment dict, shm bytes, mem bytes, cpu cores.
    """
    environments = os.environ.copy()
    environments.update(load_env_file("/app/config/control_host.env"))
    environments.update(load_env_file("/app/config/user.env"))

    environments.setdefault("CONTROL_HOST", "192.168.10.252")
    environments.setdefault("CIFS_USER", "wisrovi")
    environments.setdefault("CIFS_PASS", "wyoloservice")
    environments.setdefault("MAX_GPU", "30")
    environments.setdefault("WORKER_RAM_MEMORY", "6g")
    environments.setdefault("WORKER_CPU_CORES_AVAILABLE", "2.0")
    environments.setdefault("WORKER_SHM_MEMORY", "8g")

    apply_redis_dynamic_resources(environments, config, invoker_name)

    raw_device = (
        current_config.get("train", {}).get("device") if isinstance(current_config.get("train"), dict) else None
    )
    if raw_device is None:
        raw_device = current_config.get("device")
    target_gpu = (
        current_config.get("train", {}).get("gpu_id") if isinstance(current_config.get("train"), dict) else None
    )
    if target_gpu is None:
        target_gpu = raw_device if raw_device is not None else "0"
    environments["GPU_DEVICE_ID"] = str(target_gpu)

    raw_sweeper = current_config.get("sweeper")
    sweeper_cfg: dict[str, Any] = raw_sweeper if isinstance(raw_sweeper, dict) else {}
    cfg_task_id = str(current_config.get("task_id") or "")
    cfg_study_id = str(current_config.get("study_id") or sweeper_cfg.get("study_name") or "")
    environments["TASK_ID"] = cfg_task_id
    environments["STUDY_ID"] = cfg_study_id
    environments["TRIAL_ID"] = _resolve_trial_identifier(current_config, cfg_task_id)

    shm_bytes = parse_memory_to_bytes(environments.get("WORKER_SHM_MEMORY", "8g"))
    mem_bytes = parse_memory_to_bytes(environments.get("WORKER_RAM_MEMORY", "6g"))
    try:
        cpu_cores = float(environments.get("WORKER_CPU_CORES_AVAILABLE", "2.0"))
    except ValueError:
        cpu_cores = 2.0

    return environments, shm_bytes, mem_bytes, cpu_cores


def _create_executor_redis_client(environments: dict[str, str], config: dict[str, Any]) -> Any:
    """Instantiate a Redis client for live executor cancellation and telemetry.

    Args:
        environments (dict[str, str]): Executor environment dictionary.
        config (dict[str, Any]): Invoker settings dictionary.

    Returns:
        Any: Connected Redis client proxy, or None on initialization error.
    """
    redis_client: Any = None
    with contextlib.suppress(Exception):
        redis_url = (
            config.get("redis_url")
            or environments.get("REDIS_URL")
            or os.getenv("REDIS_URL")
            or resolve_redis_broker_url(environments, config)
        )
        redis_client = create_wredis_client(str(redis_url), socket_timeout=3.0)
    return redis_client


# pylint: disable=too-many-arguments,too-many-locals
def execute_container_and_wait(
    config: dict[str, Any],
    image_name: str,
    executor_name: str,
    study_id: str | None,
    task_id: str | None,
    current_config: dict[str, Any],
    invoker_name: str,
) -> int:
    """Spawn executor container via orchestrator and block until completion.

    Args:
        config (dict[str, Any]): Invoker settings dictionary.
        image_name (str): Docker image name.
        executor_name (str): Container name.
        study_id (str | None): Optuna study ID.
        task_id (str | None): Task ID.
        current_config (dict[str, Any]): Active training configuration.
        invoker_name (str): Worker node name.

    Returns:
        int: Process exit code.
    """
    results_dir = config.get("results_dir", "/home/wyolo/train_service_results")
    environments, shm_bytes, mem_bytes, cpu_cores = prepare_executor_environment(config, current_config, invoker_name)
    timeout_info = resolve_training_timeouts(current_config, config)

    raw_sweeper = current_config.get("sweeper")
    sweeper_cfg: dict[str, Any] = raw_sweeper if isinstance(raw_sweeper, dict) else {}
    resolved_study_id = str(study_id or current_config.get("study_id") or sweeper_cfg.get("study_name") or "")
    resolved_task_id = str(task_id or current_config.get("task_id") or "")
    environments["STUDY_ID"] = resolved_study_id
    environments["TASK_ID"] = resolved_task_id
    environments["TRIAL_ID"] = _resolve_trial_identifier(current_config, resolved_task_id)
    environments["RESULTS_DIR"] = results_dir

    yaml_path = config.get("yaml_path", "/wyolo/worker/request/train.yaml")
    volumes = {
        results_dir: {"bind": "/wyolo/worker/train_service_results", "mode": "rw"},
        "/home/wyolo/events": {"bind": "/wyolo/worker/events", "mode": "rw"},
        "/home/wyolo/request": {"bind": "/wyolo/worker/request", "mode": "rw"},
    }
    orchestrator = get_orchestrator(config)
    default_cmd = (
        'echo "[EXECUTOR] Starting mount..." && /usr/local/bin/mount-cifs.sh && '
        'echo "[EXECUTOR] Mount OK. Starting training..." && '
        f"python main.py --file {yaml_path}"
    )
    cmd = config.get("command", default_cmd)
    redis_client = _create_executor_redis_client(environments, config)

    return orchestrator.start_executor(
        image_name=image_name,
        executor_name=executor_name,
        environments=environments,
        volumes=volumes,
        command_str=cmd,
        shm_size_bytes=shm_bytes,
        mem_limit=mem_bytes,
        cpu_limit=cpu_cores,
        results_dir=results_dir,
        timeout_seconds=timeout_info["timeout_seconds"],
        invoker_name=invoker_name,
        redis_client=redis_client,
    )
