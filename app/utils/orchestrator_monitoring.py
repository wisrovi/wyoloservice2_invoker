"""Process monitoring, cancellation check, live log sync, and epoch parsing helpers."""

import contextlib
import json
import os
import re
from typing import Any

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
EPOCH_PROGRESS_RE = re.compile(r"(?:^|\s)(\d+)/(\d+)\s+\d+(?:\.\d+)?G")


def check_cancellation_signal(
    redis_client: Any,
    task_id: str | None,
    study_id: str | None,
    worker_ip: str | None,
) -> bool:
    """Check Redis broker for cancellation or kill keys targeting task, study, or host.

    Args:
        redis_client (Any): Connected Redis client instance.
        task_id (str | None): Celery task identifier.
        study_id (str | None): Optuna study identifier.
        worker_ip (str | None): Host node IP address.

    Returns:
        bool: True if cancellation or pod termination is requested, False otherwise.
    """
    if not redis_client:
        return False
    try:
        keys: list[str] = []
        if task_id:
            keys.extend([f"task:{task_id}:cancel", f"wyolo:task:{task_id}:cancel"])
        if study_id:
            keys.extend(
                [
                    f"study:{study_id}:cancel",
                    f"wyolo:study:{study_id}:cancel",
                    f"study:{study_id}:cancelled",
                    f"study:{study_id}:k8s_kill_signal",
                ]
            )
        if worker_ip:
            kill_pod_key = f"invoker:{worker_ip}:kill_pod_signal"
            if redis_client.get(kill_pod_key):
                with contextlib.suppress(Exception):
                    redis_client.delete(kill_pod_key)
                return True
            keys.append(f"invoker:{worker_ip}:cancel_active")
            drain_val = redis_client.get(f"invoker:{worker_ip}:drain")
            if drain_val:
                with contextlib.suppress(Exception):
                    raw_str = drain_val.decode() if isinstance(drain_val, bytes) else str(drain_val)
                    drain_data = json.loads(raw_str)
                    if drain_data.get("draining") and drain_data.get("evict", True):
                        return True
        return any(bool(redis_client.get(k)) for k in keys)
    except Exception:  # pylint: disable=broad-exception-caught
        return False


def parse_epoch_pair(logs: str) -> tuple[int, int] | None:
    """Parse latest (current_epoch, total_epochs) pair from Ultralytics training logs.

    Args:
        logs (str): Log output text.

    Returns:
        tuple[int, int] | None: Parsed (current_epoch, total_epochs) or None.
    """
    if not logs:
        return None
    clean_text = ANSI_ESCAPE_RE.sub("", logs)
    matches = EPOCH_PROGRESS_RE.findall(clean_text)
    if not matches:
        return None
    cur_str, tot_str = matches[-1]
    return int(cur_str), int(tot_str)


def extract_current_epoch(logs: str) -> str:
    """Extract current training epoch indicator from recent log output.

    Args:
        logs (str): Tail string of process logs.

    Returns:
        str: Current epoch indicator string (e.g. '15/50') or 'N/A'.
    """
    pair = parse_epoch_pair(logs)
    if pair is not None:
        return f"{pair[0]}/{pair[1]}"
    return "N/A"


def record_k8s_pod_in_active_trial(
    redis_client: Any,
    study_id: str | None,
    pod_name: str,
    environments: dict[str, str],
    invoker_name: str,
) -> None:
    """Update study:{study_id}:active_trial JSON in Redis with the spawned K8s pod_name.

    Args:
        redis_client (Any): Connected Redis client or None.
        study_id (str | None): Study identifier.
        pod_name (str): Created Kubernetes Pod name.
        environments (dict[str, str]): Executor environment dictionary.
        invoker_name (str): Worker invoker queue/host identifier.
    """
    if not redis_client or not study_id:
        return
    key = f"study:{study_id}:active_trial"
    with contextlib.suppress(Exception):
        raw = redis_client.get(key)
        data: dict[str, Any] = {}
        if raw:
            raw_str = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            parsed = json.loads(raw_str)
            if isinstance(parsed, dict):
                data = parsed
        data.setdefault("task_id", environments.get("TASK_ID", ""))
        data.setdefault("trial_id", environments.get("TASK_ID") or environments.get("TRIAL_ID", ""))
        data.setdefault("invoker", invoker_name)
        data["pod_name"] = pod_name
        redis_client.set(key, json.dumps(data), ex=86400)


def sync_live_logs_and_epoch(redis_client: Any, study_id: str | None, log_text: str) -> str:
    """Persist tail log lines and parsed Ultralytics epoch progress into Redis.

    Args:
        redis_client (Any): Connected Redis client or None.
        study_id (str | None): Active study identifier.
        log_text (str): Recent container or Pod stdout/stderr log text.

    Returns:
        str: Resolved epoch string ('cur/tot' or 'N/A').
    """
    epoch_pair = parse_epoch_pair(log_text)
    epoch_str = f"{epoch_pair[0]}/{epoch_pair[1]}" if epoch_pair is not None else "N/A"
    if not redis_client or not study_id:
        return epoch_str

    with contextlib.suppress(Exception):
        normalized = log_text.replace("\r\n", "\n").replace("\r", "\n")
        tail_lines = [ln for ln in normalized.splitlines() if ln.strip()][-150:]
        if tail_lines:
            redis_client.set(f"study:{study_id}:logs", json.dumps(tail_lines), ex=604800)

    if epoch_pair is not None:
        cur_ep, tot_ep = epoch_pair
        for suffix, ttl in (("active_trial", 86400), ("progress", 604800)):
            key = f"study:{study_id}:{suffix}"
            with contextlib.suppress(Exception):
                raw_val = redis_client.get(key)
                obj: dict[str, Any] = {}
                if raw_val:
                    txt = raw_val.decode("utf-8") if isinstance(raw_val, bytes) else str(raw_val)
                    loaded = json.loads(txt)
                    if isinstance(loaded, dict):
                        obj = loaded
                obj["current_epoch"] = cur_ep
                obj["total_epochs"] = tot_ep
                redis_client.set(key, json.dumps(obj), ex=ttl)
    return epoch_str


def write_telemetry_snapshot(results_dir: str, executor_name: str, payload: dict[str, Any], redis_client: Any) -> None:
    """Persist runtime stats to Redis and atomic telemetry file.

    Args:
        results_dir (str): Base output directory.
        executor_name (str): Instance name.
        payload (dict[str, Any]): Telemetry snapshot.
        redis_client (Any): Optional Redis client.
    """
    if redis_client:
        with contextlib.suppress(Exception):
            redis_client.set(f"executor:{executor_name}:stats", json.dumps(payload), ex=30)
    if results_dir:
        telemetry_file = os.path.join(results_dir, f"telemetry_{executor_name}.json")
        tmp_file = f"{telemetry_file}.tmp"
        with contextlib.suppress(Exception):
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=4)
            os.replace(tmp_file, telemetry_file)
