"""Docker and Kubernetes containerd image synchronization service for cluster broadcasts."""

import contextlib
import json
import os
from datetime import datetime, timezone
from typing import Any

import requests  # pylint: disable=import-error
from utils.wredis_client import create_wredis_client

DEFAULT_EXECUTOR_IMAGE = "wisrovi/train_service:worker_executor_v1.0.0"


def _persist_image_status(worker_host: str, payload: dict[str, Any]) -> None:
    """Write image synchronization telemetry to Redis under invoker namespace.

    Args:
        worker_host (str): Worker host IP address or queue identifier.
        payload (dict[str, Any]): Image status metadata dictionary.
    """
    if not worker_host or worker_host == "unknown":
        return
    with contextlib.suppress(Exception):
        control_host = os.getenv("CONTROL_HOST", "192.168.10.252")
        redis_port = os.getenv("REDIS_PORT", "23437")
        redis_url = os.getenv("REDIS_URL") or f"redis://{control_host}:{redis_port}/0"
        r_cli = create_wredis_client(redis_url, socket_timeout=3.0)
        r_cli.set(f"invoker:{worker_host}:image_status", json.dumps(payload), ex=604800)


def _delete_k8s_prepull_pods(target_node: str) -> list[str]:
    """Delete local wyolo-executor-prepull-* pods on target node via K8s ServiceAccount API.

    Args:
        target_node (str): Kubernetes node name hosting this invoker.

    Returns:
        list[str]: Names of prepull pods deleted to trigger containerd refresh.
    """
    deleted: list[str] = []
    with contextlib.suppress(Exception):
        token_path = "/var/run/secrets/kubernetes.io/serviceaccount/token"  # nosec B105
        if os.path.exists(token_path):
            with open(token_path, encoding="utf-8") as tf:
                bearer = tf.read().strip()
        else:
            bearer = os.getenv("K8S_TOKEN", "")

        ca_path = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
        ca_cert: Any = ca_path if os.path.exists(ca_path) else False
        ns_path = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
        if os.path.exists(ns_path):
            with open(ns_path, encoding="utf-8") as nf:
                namespace = nf.read().strip()
        else:
            namespace = os.getenv("K8S_NAMESPACE", "train-service")

        host = os.getenv("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc")
        port = os.getenv("KUBERNETES_SERVICE_PORT", "443")
        base_url = f"https://{host}:{port}/api/v1/namespaces/{namespace}/pods"
        headers = {"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"}

        resp = requests.get(base_url, headers=headers, verify=ca_cert, timeout=10)
        if resp.status_code == 200:
            for pod in resp.json().get("items", []):
                pod_name = str(pod.get("metadata", {}).get("name", ""))
                pod_node = str(pod.get("spec", {}).get("nodeName", ""))
                if pod_name.startswith("wyolo-executor-prepull-") and (not target_node or pod_node == target_node):
                    requests.delete(
                        f"{base_url}/{pod_name}?gracePeriodSeconds=0",
                        headers=headers,
                        verify=ca_cert,
                        timeout=10,
                    )
                    deleted.append(pod_name)
    return deleted


def _cleanup_duplicate_docker_executor_image(image_name: str) -> bool:
    """Safely untag/remove unused duplicate worker_executor image from /var/lib/docker on K8s nodes.

    Args:
        image_name (str): Target container image tag.

    Returns:
        bool: True if duplicate Docker image was removed, False otherwise.
    """
    if not os.path.exists("/var/run/docker.sock") or "worker_executor" not in image_name:
        return False
    with contextlib.suppress(Exception):
        import docker  # type: ignore

        client = docker.from_env()
        client.images.remove(image=image_name, force=False)
        client.images.prune(filters={"dangling": True})
        return True
    return False


def execute_force_docker_pull(image_name: str = "") -> dict[str, Any]:
    """Synchronize worker executor image across RKE2 containerd or standalone Docker hosts.

    Args:
        image_name (str): Target container image tag.

    Returns:
        dict[str, Any]: Image synchronization summary including runtime, digest, and worker node.
    """
    resolved_image = image_name or DEFAULT_EXECUTOR_IMAGE
    worker_ip = os.getenv("WORKER_HOST", "unknown")
    node_name = os.getenv("WORKER_NAME", worker_ip)
    now_iso = datetime.now(timezone.utc).isoformat()

    if os.getenv("KUBERNETES_SERVICE_HOST"):
        k8s_node = os.getenv("K8S_NODE_NAME") or os.getenv("WORKER_HOSTNAME") or ""
        print(f"--- [K8S IMAGE SYNC] Node {k8s_node or node_name} refreshing containerd for {resolved_image} ---")
        removed_dup = _cleanup_duplicate_docker_executor_image(resolved_image)
        deleted_pods = _delete_k8s_prepull_pods(k8s_node)
        status_payload: dict[str, Any] = {
            "status": "synchronized",
            "runtime": "containerd",
            "image": resolved_image,
            "worker": node_name,
            "ip": worker_ip,
            "removed_docker_duplicate": removed_dup,
            "deleted_prepull_pods": deleted_pods,
            "updated_at": now_iso,
        }
        _persist_image_status(worker_ip, status_payload)
        return {
            "status": "success",
            "runtime": "containerd",
            "worker": node_name,
            "ip": worker_ip,
            "image": resolved_image,
            "deleted_prepull_pods": deleted_pods,
        }

    print(f"--- [PULL BROADCAST] Worker {node_name} ({worker_ip}) pulling image: {resolved_image} ---")
    try:
        import docker  # type: ignore

        client = docker.from_env()
        pulled = client.images.pull(resolved_image)
        with contextlib.suppress(Exception):
            client.images.prune(filters={"dangling": True})

        img_obj = pulled[0] if isinstance(pulled, list) and pulled else pulled
        short_id = ""
        digest = ""
        with contextlib.suppress(AttributeError, TypeError, KeyError):
            short_id = str(img_obj.short_id or "")
            digests = img_obj.attrs.get("RepoDigests") or []
            if digests:
                digest = str(digests[0])

        status_payload = {
            "status": "synchronized",
            "runtime": "docker",
            "image": resolved_image,
            "short_id": short_id,
            "digest": digest,
            "worker": node_name,
            "ip": worker_ip,
            "updated_at": now_iso,
        }
        _persist_image_status(worker_ip, status_payload)
        return {
            "status": "success",
            "runtime": "docker",
            "worker": node_name,
            "ip": worker_ip,
            "image": resolved_image,
            "short_id": short_id,
            "digest": digest,
        }
    except Exception as exc:  # pylint: disable=broad-exception-caught
        err_msg = str(exc)
        print(f"[PULL BROADCAST ERROR] Failed on {node_name}: {err_msg}", flush=True)
        _persist_image_status(
            worker_ip,
            {"status": "error", "runtime": "docker", "image": resolved_image, "error": err_msg, "updated_at": now_iso},
        )
        return {"status": "error", "worker": node_name, "ip": worker_ip, "image": resolved_image, "error": err_msg}
