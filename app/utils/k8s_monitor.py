"""Kubernetes Pod monitoring, wait polling, live log sync, and deletion utilities."""

import contextlib
import os
import time
from typing import Any

import requests  # pylint: disable=import-error

from .orchestrator_base import get_gpu_utilization
from .orchestrator_monitoring import (
    check_cancellation_signal,
    sync_live_logs_and_epoch,
    write_telemetry_snapshot,
)


def delete_k8s_pod_safely(
    base_url: str,
    namespace: str,
    pod_name: str,
    headers: dict[str, str],
    ca_cert: Any,
) -> None:
    """Safely delete any pre-existing or completed pod with the specified name.

    Args:
        base_url (str): Kubernetes API base URI.
        namespace (str): Target namespace.
        pod_name (str): Pod name to delete.
        headers (dict[str, str]): HTTP authorization headers.
        ca_cert (Any): Cluster CA bundle path or False.
    """
    with contextlib.suppress(Exception):
        url = f"{base_url}/api/v1/namespaces/{namespace}/pods/{pod_name}?gracePeriodSeconds=0"
        requests.delete(url, headers=headers, verify=ca_cert, timeout=10)


def extract_pod_termination_info(status_obj: dict[str, Any]) -> tuple[int | None, str]:
    """Extract container exit code and termination reason (e.g. OOMKilled) from Pod status.

    Args:
        status_obj (dict[str, Any]): Kubernetes Pod status dictionary.

    Returns:
        tuple[int | None, str]: Resolved (exit_code, reason) or (None, '') if still running.
    """
    container_statuses = status_obj.get("containerStatuses") or []
    for cs in container_statuses:
        if not isinstance(cs, dict):
            continue
        state = cs.get("state") or {}
        last_state = cs.get("lastState") or {}
        terminated = state.get("terminated") or last_state.get("terminated")
        if isinstance(terminated, dict) and ("exitCode" in terminated or "reason" in terminated):
            reason = str(terminated.get("reason") or "")
            raw_code = terminated.get("exitCode")
            exit_code = int(raw_code) if raw_code is not None else 137 if reason == "OOMKilled" else 1
            if reason == "OOMKilled" and exit_code == 0:
                exit_code = 137
            return exit_code, reason

    pod_reason = str(status_obj.get("reason") or "")
    pod_message = str(status_obj.get("message") or "")
    if pod_reason == "Evicted" or "DiskPressure" in pod_message:
        return 138, f"Evicted:{pod_message}" if pod_message else "Evicted"
    if "OOMKilled" in pod_reason or "OOMKilled" in pod_message:
        return 137, "OOMKilled"
    return None, ""


# pylint: disable=too-many-arguments,too-many-locals,broad-exception-caught
def wait_for_k8s_pod_completion(
    base_url: str,
    namespace: str,
    pod_name: str,
    executor_name: str,
    results_dir: str,
    timeout_seconds: int,
    environments: dict[str, str],
    redis_client: Any,
    headers: dict[str, str],
    ca_cert: Any,
) -> int:
    """Poll Kubernetes Pod phase until Succeeded, Failed, OOMKilled, cancelled, or timed out.

    Args:
        base_url (str): Kubernetes API base URI.
        namespace (str): Namespace name.
        pod_name (str): Pod name.
        executor_name (str): Instance name.
        results_dir (str): Base output directory.
        timeout_seconds (int): Watchdog timeout.
        environments (dict[str, str]): Environment variables.
        redis_client (Any): Connected Redis client.
        headers (dict[str, str]): Request headers.
        ca_cert (Any): CA bundle path or False.

    Returns:
        int: Process exit code (0 for success, 137 for OOMKilled, 130 for cancelled).

    Raises:
        RuntimeError: If the pod execution times out.
    """
    url = f"{base_url}/api/v1/namespaces/{namespace}/pods/{pod_name}"
    task_id = environments.get("TASK_ID")
    study_id = environments.get("STUDY_ID")
    worker_ip = environments.get("WORKER_HOST") or os.getenv("WORKER_HOST")
    start = time.time()

    while time.time() - start < timeout_seconds:
        if check_cancellation_signal(redis_client, task_id, study_id, worker_ip):
            delete_k8s_pod_safely(base_url, namespace, pod_name, headers, ca_cert)
            return 130
        with contextlib.suppress(Exception):
            resp = requests.get(url, headers=headers, verify=ca_cert, timeout=5)
            if resp.status_code == 404 and time.time() - start > 20:
                print(f"[INVOKER] Pod {pod_name} not found after 20s. Aborting wait.", flush=True)
                return 1
            if resp.status_code == 200:
                status_obj = resp.json().get("status", {})
                phase = status_obj.get("phase", "Running")
                term_code, term_reason = extract_pod_termination_info(status_obj)
                epoch_str = "N/A"
                if phase == "Running" and redis_client and study_id:
                    with contextlib.suppress(Exception):
                        tail_resp = requests.get(f"{url}/log?tailLines=150", headers=headers, verify=ca_cert, timeout=5)
                        if tail_resp.status_code == 200 and tail_resp.text:
                            epoch_str = sync_live_logs_and_epoch(redis_client, study_id, tail_resp.text)

                payload = {
                    "status": phase.lower(),
                    "gpu": get_gpu_utilization("0"),
                    "epoch": epoch_str,
                    "timestamp": time.time(),
                }
                write_telemetry_snapshot(results_dir, executor_name, payload, redis_client)

                if phase in ("Succeeded", "Failed") or term_code is not None:
                    try:
                        pod_log = requests.get(f"{url}/log", headers=headers, verify=ca_cert, timeout=10).text
                        sync_live_logs_and_epoch(redis_client, study_id, pod_log)
                        print(f"[INVOKER] Pod {pod_name} ({phase}) Logs:\n{pod_log}", flush=True)
                    except Exception as log_err:
                        print(f"[INVOKER] Could not fetch pod logs: {log_err}", flush=True)
                    finally:
                        delete_k8s_pod_safely(base_url, namespace, pod_name, headers, ca_cert)

                    if term_reason == "OOMKilled" or term_code == 137:
                        print(
                            f"[INVOKER] ERROR: Pod {pod_name} terminated due to OOMKilled (exit code 137).",
                            flush=True,
                        )
                        return 137
                    if term_code == 138 or term_reason.startswith("Evicted"):
                        print(
                            f"[INVOKER] ERROR: Pod {pod_name} evicted by host node ({term_reason}).",
                            flush=True,
                        )
                        return 138
                    if term_code is not None:
                        return 1 if (phase == "Failed" and term_code == 0) else term_code
                    return 0 if phase == "Succeeded" else 1
        time.sleep(3)

    delete_k8s_pod_safely(base_url, namespace, pod_name, headers, ca_cert)
    raise RuntimeError(f"Pod execution timed out after {timeout_seconds} seconds")
