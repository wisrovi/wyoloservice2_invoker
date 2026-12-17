"""Kubernetes Pod specification and manifest builder utilities."""

import os
from typing import Any


# pylint: disable=too-many-arguments,too-many-locals
def build_k8s_pod_manifest(
    pod_name: str,
    namespace: str,
    node_name: str,
    image_name: str,
    command_str: str,
    environments: dict[str, str],
    volumes: dict[str, Any],
    shm_gb: int,
    mem_gb: int,
    cpu_limit: float,
    timeout_seconds: int,
    trial_id: str,
    gpu_str: str,
) -> dict[str, Any]:
    """Generate a validated Kubernetes Pod specification manifest.

    Caps `/dev/shm` tmpfs sizeLimit to at most 50% of the container RAM limit
    (`max(1, int(ram_limit_gib * 0.5))` GiB) so shared memory cannot starve
    container cgroup memory and trigger OOMKills.

    Args:
        pod_name (str): DNS-1123 label for the Pod.
        namespace (str): Target namespace.
        node_name (str): Pinned node name.
        image_name (str): Docker container image.
        command_str (str): Bash command string.
        environments (dict[str, str]): Runtime environment variables.
        volumes (dict[str, Any]): Mounted host directories.
        shm_gb (int): Requested shared memory size in gigabytes.
        mem_gb (int): Container memory limit in gigabytes.
        cpu_limit (float): Max CPU limit.
        timeout_seconds (int): Active deadline in seconds.
        trial_id (str): Trial identifier.
        gpu_str (str): GPU count string.

    Returns:
        dict[str, Any]: Complete Kubernetes Pod definition dictionary.
    """
    ram_limit_gib = max(1, int(mem_gb))
    max_safe_shm_gib = max(1, int(ram_limit_gib * 0.5))
    effective_shm_gib = max(1, min(int(shm_gb), max_safe_shm_gib))

    env_list = [{"name": str(k), "value": str(v)} for k, v in environments.items()]
    pod_volumes: list[dict[str, Any]] = [
        {"name": "dshm", "emptyDir": {"medium": "Memory", "sizeLimit": f"{effective_shm_gib}Gi"}}
    ]
    shm_mount_path = os.path.join(os.path.sep, "dev", "shm")
    volume_mounts: list[dict[str, Any]] = [{"name": "dshm", "mountPath": shm_mount_path}]

    for vol_idx, (host_path, mount_cfg) in enumerate(volumes.items()):
        v_name = f"vol-{vol_idx}"
        m_path = mount_cfg.get("bind", host_path) if isinstance(mount_cfg, dict) else host_path
        pod_volumes.append({"name": v_name, "hostPath": {"path": host_path, "type": "DirectoryOrCreate"}})
        volume_mounts.append({"name": v_name, "mountPath": m_path})

    limits: dict[str, Any] = {"memory": f"{ram_limit_gib}Gi"}
    requests: dict[str, Any] = {"memory": f"{min(2, ram_limit_gib)}Gi", "cpu": "1000m"}
    if cpu_limit > 0:
        limits["cpu"] = str(cpu_limit)
    clean_gpu = str(gpu_str).strip("\"'")
    if clean_gpu != "0":
        limits["nvidia.com/gpu"] = clean_gpu
        requests["nvidia.com/gpu"] = clean_gpu

    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name,
            "namespace": namespace,
            "labels": {"app": "wyolo-executor", "node": node_name, "trial_id": str(trial_id)},
        },
        "spec": {
            "nodeName": node_name,
            "restartPolicy": "Never",
            "activeDeadlineSeconds": max(1, int(timeout_seconds)),
            "tolerations": [
                {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"},
                {"key": "node.kubernetes.io/disk-pressure", "operator": "Exists"},
            ],
            "containers": [
                {
                    "name": "executor",
                    "image": image_name,
                    "imagePullPolicy": "IfNotPresent",
                    "command": ["/bin/bash", "-c", command_str],
                    "env": env_list,
                    "volumeMounts": volume_mounts,
                    "securityContext": {"privileged": True},
                    "resources": {"limits": limits, "requests": requests},
                }
            ],
            "volumes": pod_volumes,
        },
    }
