"""Unit tests for the Hybrid Orchestrator, K8s manifest builder, and Pod monitor."""

import os
from typing import Any
from unittest.mock import MagicMock, patch

from utils.k8s_manifest_builder import build_k8s_pod_manifest
from utils.orchestrator import (
    DockerOrchestrator,
    KubernetesOrchestrator,
    get_orchestrator,
    is_k8s_environment,
    sanitize_k8s_name,
)


def mock_k8s_get_side_effect(url: str, mock_logs: Any, mock_status: Any, **_kwargs: Any) -> Any:
    """Return mock logs or mock status based on request URL.

    Args:
        url (str): Target Kubernetes API endpoint URL.
        mock_logs (Any): Mock response for Pod log requests.
        mock_status (Any): Mock response for Pod status requests.
        **_kwargs (Any): Additional keyword arguments passed to requests.get.

    Returns:
        Any: Selected mock HTTP response object.
    """
    if "log" in url:
        return mock_logs
    return mock_status


# pylint: disable=too-many-arguments
def mock_k8s_dynamic_get(
    url: str,
    log_streams: list[Any],
    statuses: list[Any],
    fallback_stream: Any,
    fallback_status: Any,
    **_kwargs: Any,
) -> Any:
    """Return log streams or pod statuses dynamically from ordered lists.

    Args:
        url (str): Target Kubernetes API endpoint URL.
        log_streams (list[Any]): Queued mock log responses.
        statuses (list[Any]): Queued mock status responses.
        fallback_stream (Any): Default log response once queue is empty.
        fallback_status (Any): Default status response once queue is empty.
        **_kwargs (Any): Additional keyword arguments passed to requests.get.

    Returns:
        Any: Next mock response object.
    """
    if "log" in url:
        return log_streams.pop(0) if log_streams else fallback_stream
    return statuses.pop(0) if statuses else fallback_status


class TestOrchestrator:
    """Test suite validating Docker and Kubernetes orchestrator components."""

    def test_sanitize_k8s_name(self) -> None:
        """Validate DNS-1123 name sanitization for Kubernetes resources."""
        assert sanitize_k8s_name("Trial_01_User@Host") == "trial-01-user-host"  # nosec B101
        assert sanitize_k8s_name("---Invalid---Start---") == "invalid-start"  # nosec B101
        assert sanitize_k8s_name("") == "wyolo-task"  # nosec B101
        long_name = "a" * 100
        assert len(sanitize_k8s_name(long_name)) == 63  # nosec B101

    @patch.dict(os.environ, {"ORCHESTRATOR": "k8s"}, clear=False)
    def test_is_k8s_environment_via_env(self) -> None:
        """Validate detection of Kubernetes mode via ORCHESTRATOR environment variable."""
        assert is_k8s_environment() is True  # nosec B101

    @patch.dict(os.environ, {"ORCHESTRATOR": "docker"}, clear=False)
    def test_is_docker_environment_via_env(self) -> None:
        """Validate detection of Docker mode via ORCHESTRATOR=docker."""
        assert is_k8s_environment() is False  # nosec B101

    @patch.dict(os.environ, {"ORCHESTRATOR": "k8s"}, clear=False)
    def test_get_orchestrator_k8s(self) -> None:
        """Validate that get_orchestrator returns KubernetesOrchestrator when in K8s mode."""
        orch = get_orchestrator({})
        assert isinstance(orch, KubernetesOrchestrator)  # nosec B101

    @patch.dict(os.environ, {"ORCHESTRATOR": "docker"}, clear=False)
    @patch("docker.from_env")
    def test_get_orchestrator_docker(self, mock_docker_from_env: Any) -> None:
        """Validate that get_orchestrator returns DockerOrchestrator when in Docker mode."""
        mock_docker_from_env.return_value = MagicMock()
        orch = get_orchestrator({})
        assert isinstance(orch, DockerOrchestrator)  # nosec B101

    def test_k8s_manifest_shm_capped_to_half_ram(self) -> None:
        """Validate that /dev/shm sizeLimit never exceeds 50% of container RAM limit.

        Ensures /dev/shm tmpfs cannot starve cgroup memory and trigger OOMKills when
        requested shared memory is larger than half the container's RAM allocation.
        """
        manifest_6g = build_k8s_pod_manifest(
            pod_name="wyolo-test-pod",
            namespace="train-service",
            node_name="node-01",
            image_name="wisrovi/train_service:worker_executor_v1.0.0",
            command_str="echo ok",
            environments={},
            volumes={},
            shm_gb=8,
            mem_gb=6,
            cpu_limit=2.0,
            timeout_seconds=600,
            trial_id="trial-1",
            gpu_str="1",
        )
        dshm_vol = manifest_6g["spec"]["volumes"][0]
        assert dshm_vol["emptyDir"]["sizeLimit"] == "3Gi"  # nosec B101

        manifest_1g = build_k8s_pod_manifest(
            pod_name="wyolo-tiny-pod",
            namespace="train-service",
            node_name="node-01",
            image_name="wisrovi/train_service:worker_executor_v1.0.0",
            command_str="echo ok",
            environments={},
            volumes={},
            shm_gb=4,
            mem_gb=1,
            cpu_limit=1.0,
            timeout_seconds=600,
            trial_id="trial-2",
            gpu_str="0",
        )
        assert manifest_1g["spec"]["volumes"][0]["emptyDir"]["sizeLimit"] == "1Gi"  # nosec B101

    @patch.dict(os.environ, {"ORCHESTRATOR": "k8s", "WORKER_HOSTNAME": "node-test-01"}, clear=False)
    @patch("requests.post")
    @patch("requests.get")
    @patch("requests.delete")
    def test_k8s_orchestrator_start_executor_sanitizes_unique_id(
        self,
        mock_del: Any,
        mock_get: Any,
        mock_post: Any,
        tmp_path: Any,
    ) -> None:
        """Validate Kubernetes Pod creation, DNS-1123 unique_id sanitization, and SHM cap."""
        mock_post.return_value = MagicMock(status_code=201)
        mock_get_status = MagicMock(status_code=200)
        mock_get_status.json.return_value = {
            "status": {
                "phase": "Succeeded",
                "containerStatuses": [{"state": {"terminated": {"exitCode": 0}}}],
            }
        }
        mock_get_logs = MagicMock(status_code=200, text="Epoch 10/10 1.2G")
        mock_get.side_effect = lambda url, **kw: mock_k8s_get_side_effect(url, mock_get_logs, mock_get_status, **kw)
        mock_del.return_value = MagicMock(status_code=200)

        orch = KubernetesOrchestrator()
        exit_code = orch.start_executor(
            image_name="test_image:v1.0.0",
            executor_name="test-trial-01",
            environments={"TRIAL_ID": "Trial_01@Invalid#Chars"},
            volumes={},
            command_str="echo test",
            shm_size_bytes=8 * 1024**3,
            mem_limit=6 * 1024**3,
            cpu_limit=4.0,
            results_dir=str(tmp_path),
            timeout_seconds=60,
            invoker_name="test-invoker",
            redis_client=None,
        )

        assert exit_code == 0  # nosec B101
        assert mock_post.called  # nosec B101
        posted_manifest = mock_post.call_args.kwargs["json"]
        pod_name = posted_manifest["metadata"]["name"]
        assert pod_name == sanitize_k8s_name(pod_name)  # nosec B101
        assert "_" not in pod_name  # nosec B101
        assert "@" not in pod_name  # nosec B101
        assert posted_manifest["spec"]["volumes"][0]["emptyDir"]["sizeLimit"] == "3Gi"  # nosec B101

    @patch.dict(os.environ, {"ORCHESTRATOR": "k8s", "WORKER_HOSTNAME": "node-test-01"}, clear=False)
    @patch("requests.post")
    @patch("requests.get")
    @patch("requests.delete")
    def test_k8s_orchestrator_terminal_state_and_log_reconnect(
        self,
        mock_del: Any,
        mock_get: Any,
        mock_post: Any,
        tmp_path: Any,
    ) -> None:
        """Validate that K8s orchestrator polls until terminal state and deletes pod."""
        mock_post.return_value = MagicMock(status_code=201)
        mock_del.return_value = MagicMock(status_code=200)

        status_running = MagicMock(status_code=200)
        status_running.json.return_value = {
            "status": {
                "phase": "Running",
                "containerStatuses": [{"state": {"running": {"startedAt": "2026-10-20T08:00:00Z"}}}],
            }
        }
        status_succeeded = MagicMock(status_code=200)
        status_succeeded.json.return_value = {
            "status": {
                "phase": "Succeeded",
                "containerStatuses": [{"state": {"terminated": {"exitCode": 0}}}],
            }
        }
        stream_ok = MagicMock(status_code=200, text="[INFO] Epoch 10/10 Finished")
        statuses = [status_running, status_succeeded]

        mock_get.side_effect = lambda url, **kw: mock_k8s_dynamic_get(
            url, [stream_ok], statuses, stream_ok, status_succeeded, **kw
        )

        orch = KubernetesOrchestrator()
        exit_code = orch.start_executor(
            image_name="test_image:v1.0.0",
            executor_name="test-trial-02",
            environments={"TRIAL_ID": "2"},
            volumes={},
            command_str="echo test",
            shm_size_bytes=8 * 1024**3,
            mem_limit=32 * 1024**3,
            cpu_limit=4.0,
            results_dir=str(tmp_path),
            timeout_seconds=60,
            invoker_name="test-invoker",
            redis_client=None,
        )

        assert exit_code == 0  # nosec B101
        assert mock_del.called  # nosec B101

    @patch.dict(os.environ, {"ORCHESTRATOR": "k8s", "WORKER_HOSTNAME": "node-test-01"}, clear=False)
    @patch("requests.post")
    @patch("requests.get")
    @patch("requests.delete")
    def test_k8s_orchestrator_oomkilled_returns_137(
        self,
        mock_del: Any,
        mock_get: Any,
        mock_post: Any,
        tmp_path: Any,
    ) -> None:
        """Validate that K8s orchestrator detects OOMKilled (exit code 137) and cleans up Pod."""
        mock_post.return_value = MagicMock(status_code=201)
        mock_del.return_value = MagicMock(status_code=200)

        status_oom = MagicMock(status_code=200)
        status_oom.json.return_value = {
            "status": {
                "phase": "Failed",
                "message": "OOMKilled container",
                "containerStatuses": [{"state": {"terminated": {"exitCode": 137, "reason": "OOMKilled"}}}],
            }
        }
        mock_logs = MagicMock(status_code=200, text="[ERROR] Killed")
        mock_get.side_effect = lambda url, **kw: mock_k8s_get_side_effect(url, mock_logs, status_oom, **kw)

        orch = KubernetesOrchestrator()
        exit_code = orch.start_executor(
            image_name="test_image:v1.0.0",
            executor_name="test-trial-oom",
            environments={"TRIAL_ID": "3"},
            volumes={},
            command_str="echo fail",
            shm_size_bytes=8 * 1024**3,
            mem_limit=16 * 1024**3,
            cpu_limit=4.0,
            results_dir=str(tmp_path),
            timeout_seconds=60,
            invoker_name="test-invoker",
            redis_client=None,
        )

        assert exit_code == 137  # nosec B101
        assert mock_del.called  # nosec B101
