# mypy: ignore-errors
# pylint: disable=all
# ruff: noqa
"""Comprehensive unit tests for audited Invoker fixes (v2.3.9 - v2.3.10).

This test module validates:
1. Registration of `force_docker_pull` in Celery's remote control Panel (`@control_command`)
   and dual task aliases, plus version bump to `v2.3.10`.
2. `train_on_gpu_simple` lifecycle contract: `task_id` assignment, `study:{id}:active_trial`,
   `study:{id}:invoker`, `study:{id}:all_invokers`, `study:{id}:config` status transitions,
   and `finally:` cleanup of `active_trial` and `cluster:active_tasks`.
3. `TASK_ID`, `STUDY_ID`, and zero-safe `TRIAL_ID` injection into executor environments,
   recording K8s `pod_name` in `study:{id}:active_trial`, extended cancellation signals
   (`k8s_kill_signal`, `kill_pod_signal`), live log streaming (`study:{id}:logs`), and
   Ultralytics epoch parsing (`current_epoch` / `total_epochs`).
4. K8s-aware `execute_force_docker_pull` (`containerd` prepull pod deletion vs standalone Docker pull).
5. Live `nvidia-smi` GPU telemetry (`gpu_temp_c`, `gpu_power_watts`, `gpu_processes`),
   `prune_signal`, idle `restart_signal`, and `optuna_executor.py` PostgreSQL defaults.
"""

import json
import os
import signal
from unittest.mock import MagicMock, patch

import pytest


class FakeRedis:
    """In-memory Redis double supporting string, hash, set, and key existence operations."""

    def __init__(self) -> None:
        self.kv: dict[str, tuple[str, int | None]] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.sets: dict[str, set[str]] = {}

    def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.kv:
            return False
        self.kv[key] = (str(value), ex)
        return True

    def get(self, key: str) -> bytes | None:
        if key not in self.kv:
            return None
        return self.kv[key][0].encode("utf-8")

    def delete(self, key: str) -> None:
        self.kv.pop(key, None)

    def exists(self, key: str) -> int:
        return 1 if key in self.kv else 0

    def sadd(self, key: str, *values: str) -> int:
        bucket = self.sets.setdefault(key, set())
        before = len(bucket)
        for v in values:
            bucket.add(str(v))
        return len(bucket) - before

    def srem(self, key: str, *values: str) -> int:
        bucket = self.sets.setdefault(key, set())
        before = len(bucket)
        for v in values:
            bucket.discard(str(v))
        return before - len(bucket)

    def expire(self, key: str, ttl: int) -> bool:
        return True

    def hgetall(self, key: str) -> dict[bytes, bytes]:
        raw = self.hashes.get(key, {})
        return {k.encode("utf-8"): v.encode("utf-8") for k, v in raw.items()}

    def hset(
        self, key: str, field: str | None = None, value: str | None = None, mapping: dict[str, str] | None = None
    ) -> None:
        bucket = self.hashes.setdefault(key, {})
        if field is not None and value is not None:
            bucket[str(field)] = str(value)
        if mapping:
            for k, v in mapping.items():
                bucket[str(k)] = str(v)

    def hdel(self, key: str, field: str) -> None:
        if key in self.hashes:
            self.hashes[key].pop(field, None)


def test_worker_gpu_control_command_and_task_aliases():
    """Validates Celery @control_command registration, dual task names, and v2.3.10 version."""
    from celery.worker.control import Panel
    import celery_config
    import worker_gpu

    assert worker_gpu.VERSION == "v2.3.11"  # nosec B101
    assert "force_docker_pull" in Panel.data  # nosec B101
    assert "tasks.force_docker_pull" in celery_config.app.tasks  # nosec B101
    assert "tasks.run_eda" in celery_config.app.tasks  # nosec B101
    assert "run_eda" in celery_config.app.tasks  # nosec B101
    assert "tasks.run_llm_analizer" in celery_config.app.tasks  # nosec B101
    assert "run_llm_analizer" in celery_config.app.tasks  # nosec B101
    assert celery_config.app.conf.result_expires == 604800  # nosec B101
    assert celery_config.app.conf.broker_transport_options["visibility_timeout"] == 604800  # nosec B101

    with patch.object(worker_gpu, "execute_force_docker_pull", return_value={"status": "success"}) as mock_pull:
        out = Panel.data["force_docker_pull"](MagicMock(), image_name="wisrovi/train_service:worker_executor_v1.0.0")
        assert out == {"status": "success"}  # nosec B101
        mock_pull.assert_called_once_with("wisrovi/train_service:worker_executor_v1.0.0")


def test_train_on_gpu_simple_telemetry_and_finally_cleanup():
    """Validates train_on_gpu_simple records study telemetry on start and cleans up in finally."""
    import worker_gpu

    fake_redis = FakeRedis()
    fake_redis.sadd("cluster:active_tasks", "study-simple-01")
    fake_redis.set("study:study-simple-01:config", json.dumps({"study_id": "study-simple-01", "status": "queued"}))

    captured_during_run: dict[str, str] = {}

    def fake_pipe_run(cfg: dict) -> dict:
        captured_during_run["task_id"] = cfg["task_id"]
        captured_during_run["active_trial"] = fake_redis.kv["study:study-simple-01:active_trial"][0]
        captured_during_run["config_running"] = fake_redis.kv["study:study-simple-01:config"][0]
        return {"status": "done", "accuracy": 0.92}

    with (
        patch.object(worker_gpu, "PRIVATE_QUEUE", "192.168.10.68"),
        patch.object(worker_gpu, "check_gpu_health", return_value=(True, "RTX 4090")),
        patch.object(worker_gpu, "create_wredis_client", return_value=fake_redis),
        patch.object(worker_gpu.pipe_train, "run", side_effect=fake_pipe_run),
    ):
        worker_gpu.train_on_gpu_simple.push_request(id="celery-req-777")
        try:
            res = worker_gpu.train_on_gpu_simple.run({"study_id": "study-simple-01", "trial_number": 2})
        finally:
            worker_gpu.train_on_gpu_simple.pop_request()

    assert res["accuracy"] == 0.92  # nosec B101
    assert captured_during_run["task_id"] == "celery-req-777"  # nosec B101
    active_obj = json.loads(captured_during_run["active_trial"])
    assert active_obj["trial_id"] == "celery-req-777"  # nosec B101
    assert active_obj["task_id"] == "celery-req-777"  # nosec B101
    assert active_obj["trial_number"] == 2  # nosec B101
    assert json.loads(captured_during_run["config_running"])["status"] == "running"  # nosec B101
    assert fake_redis.kv["study:study-simple-01:invoker"][0] == "192.168.10.68"  # nosec B101
    assert "192.168.10.68" in fake_redis.sets["study:study-simple-01:all_invokers"]  # nosec B101
    assert "study:study-simple-01:active_trial" not in fake_redis.kv  # nosec B101
    assert "study-simple-01" not in fake_redis.sets["cluster:active_tasks"]  # nosec B101
    assert json.loads(fake_redis.kv["study:study-simple-01:config"][0])["status"] == "completed"  # nosec B101


def test_monitoring_kill_signals_live_logs_and_epoch_parsing():
    """Validates k8s_kill_signal, kill_pod_signal, live logs persistence, and epoch progress parsing."""
    from utils.orchestrator_monitoring import (
        check_cancellation_signal,
        record_k8s_pod_in_active_trial,
        sync_live_logs_and_epoch,
    )

    fake_redis = FakeRedis()
    fake_redis.set("study:s1:k8s_kill_signal", "1")
    assert check_cancellation_signal(fake_redis, "t1", "s1", "10.0.0.2") is True  # nosec B101
    fake_redis.delete("study:s1:k8s_kill_signal")

    fake_redis.set("invoker:10.0.0.2:kill_pod_signal", "1")
    assert check_cancellation_signal(fake_redis, "t1", "s1", "10.0.0.2") is True  # nosec B101
    assert "invoker:10.0.0.2:kill_pod_signal" not in fake_redis.kv  # nosec B101

    record_k8s_pod_in_active_trial(fake_redis, "s1", "wyolo-executor-pod-01", {"TASK_ID": "t1"}, "10.0.0.2")
    fake_redis.set("study:s1:progress", json.dumps({"completed_trials": 0, "total_trials": 3}))

    sample_logs = "Starting YOLO...\n      14/50      3.8G      0.812      1.023      0.901\nValidating..."
    ep = sync_live_logs_and_epoch(fake_redis, "s1", sample_logs)
    assert ep == "14/50"  # nosec B101

    saved_logs = json.loads(fake_redis.kv["study:s1:logs"][0])
    assert len(saved_logs) == 3  # nosec B101
    active_trial = json.loads(fake_redis.kv["study:s1:active_trial"][0])
    assert active_trial["pod_name"] == "wyolo-executor-pod-01"  # nosec B101
    assert active_trial["current_epoch"] == 14  # nosec B101
    assert active_trial["total_epochs"] == 50  # nosec B101
    progress = json.loads(fake_redis.kv["study:s1:progress"][0])
    assert progress["current_epoch"] == 14  # nosec B101
    assert progress["total_epochs"] == 50  # nosec B101


def test_docker_pull_service_k8s_containerd_vs_standalone_docker():
    """Validates K8s containerd prepull refresh without docker.pull vs standalone Docker pull."""
    from services.docker_pull_service import execute_force_docker_pull

    fake_redis = FakeRedis()
    mock_get = MagicMock(status_code=200)
    mock_get.json.return_value = {
        "items": [
            {"metadata": {"name": "wyolo-executor-prepull-abc"}, "spec": {"nodeName": "rke2-node-1"}},
            {"metadata": {"name": "wyolo-executor-prepull-other"}, "spec": {"nodeName": "rke2-node-2"}},
        ]
    }
    with (
        patch.dict(
            os.environ,
            {
                "KUBERNETES_SERVICE_HOST": "10.43.0.1",
                "K8S_NODE_NAME": "rke2-node-1",
                "WORKER_HOST": "192.168.10.68",
            },
            clear=False,
        ),
        patch("services.docker_pull_service.create_wredis_client", return_value=fake_redis),
        patch("services.docker_pull_service.os.path.exists", return_value=False),
        patch("services.docker_pull_service.requests.get", return_value=mock_get),
        patch("services.docker_pull_service.requests.delete") as mock_del,
    ):
        k8s_res = execute_force_docker_pull("wisrovi/train_service:worker_executor_v1.0.0")

    assert k8s_res["status"] == "success"  # nosec B101
    assert k8s_res["runtime"] == "containerd"  # nosec B101
    assert k8s_res["deleted_prepull_pods"] == ["wyolo-executor-prepull-abc"]  # nosec B101
    assert mock_del.call_count == 1  # nosec B101
    img_status = json.loads(fake_redis.kv["invoker:192.168.10.68:image_status"][0])
    assert img_status["runtime"] == "containerd"  # nosec B101
    assert img_status["status"] == "synchronized"  # nosec B101

    mock_client = MagicMock()
    mock_img = MagicMock()
    mock_img.short_id = "sha256:abcdef1234"
    mock_img.attrs = {"RepoDigests": ["wisrovi/train_service@sha256:abcdef1234567890"]}
    mock_client.images.pull.return_value = mock_img

    env_standalone = dict(os.environ)
    env_standalone.pop("KUBERNETES_SERVICE_HOST", None)
    env_standalone["WORKER_HOST"] = "192.168.10.99"
    with (
        patch.dict(os.environ, env_standalone, clear=True),
        patch("services.docker_pull_service.create_wredis_client", return_value=fake_redis),
        patch("docker.from_env", return_value=mock_client),
    ):
        dk_res = execute_force_docker_pull("wisrovi/train_service:worker_executor_v1.0.0")

    assert dk_res["runtime"] == "docker"  # nosec B101
    assert dk_res["short_id"] == "sha256:abcdef1234"  # nosec B101
    mock_client.images.prune.assert_called_once_with(filters={"dangling": True})


def test_register_startup_metadata_preserves_existing_limits_and_initializes_missing():
    """Validates startup Redis metadata registration and preservation of operator limits."""
    from services.gpu_pause_monitor import register_startup_metadata

    fake_redis = FakeRedis()
    fake_app = MagicMock()
    fake_app.conf.broker_url = "redis://192.168.10.252:23437/0"

    env_vars = {
        "WORKER_HOSTNAME": "gpu-node-07",
        "WORKER_GPU_MODEL": "NVIDIA RTX 4090",
        "WORKER_GPU_COUNT": "2",
        "WORKER_GPU_MEMORY": "24576MiB",
        "WORKER_PHYSICAL_RAM_TOTAL": "64g",
        "WORKER_SWAP_TOTAL": "32g",
        "WORKER_CPU_CORES": "16",
        "WORKER_CPU_CORES_AVAILABLE": "4.0",
        "WORKER_RAM_MEMORY": "12g",
        "MAX_GPU": "45",
        "WORKER_SHM_MEMORY": "8g",
    }

    with (
        patch.dict(os.environ, env_vars, clear=False),
        patch("services.gpu_pause_monitor.create_wredis_client", return_value=fake_redis),
    ):
        register_startup_metadata(fake_app, "celery@gpu-node-07", "192.168.1.77", "v2.3.10")

        ver_raw, _ = fake_redis.kv["invoker:192.168.1.77:version"]
        ver_json = json.loads(ver_raw)
        assert ver_json["version"] == "v2.3.10"  # nosec B101
        assert ver_json["hostname"] == "gpu-node-07"  # nosec B101

        node_val, node_ttl = fake_redis.kv["invoker:192.168.1.77:celery_node_name"]
        assert node_val == "celery@gpu-node-07"  # nosec B101
        assert node_ttl == 86400 * 7  # nosec B101

        res = fake_redis.hashes["invoker:192.168.1.77:resources"]
        assert res["physical_gpu_model"] == "NVIDIA RTX 4090"  # nosec B101
        assert res["max_gpu_percent"] == "45"  # nosec B101

        fake_redis.hset(
            "invoker:192.168.1.77:resources",
            mapping={
                "max_gpu_percent": "85",
                "max_ram": "32g",
                "max_cpu_cores": "10",
                "shm_size_gb": "6",
                "pause_state": "paused_perpetual",
                "pause_until": "1999999999",
            },
        )
        with patch.dict(os.environ, {"WORKER_PHYSICAL_RAM_TOTAL": "128g"}, clear=False):
            register_startup_metadata(fake_app, "celery@gpu-node-07", "192.168.1.77", "v2.3.10")

        res_after = fake_redis.hashes["invoker:192.168.1.77:resources"]
        assert res_after["physical_ram_total"] == "128g"  # nosec B101
        assert res_after["max_gpu_percent"] == "85"  # nosec B101
        assert res_after["pause_state"] == "paused_perpetual"  # nosec B101


def test_pause_monitor_reuses_redis_and_handles_live_telemetry_and_signals():
    """Validates Redis reuse, live nvidia-smi telemetry, prune_signal, and idle restart_signal."""
    from services.gpu_pause_monitor import pause_monitor_thread
    from services.gpu_telemetry_ops import handle_invoker_control_signals, update_live_gpu_telemetry

    fake_redis = FakeRedis()
    fake_redis.set("invoker:192.168.1.88:pause_state", "active")
    fake_redis.set("invoker:192.168.1.88:pause", "1")
    fake_redis.set("invoker:192.168.1.88:prune_signal", "1")
    fake_redis.set("invoker:192.168.1.88:restart_signal", "1")

    def fake_smi(cmd: list[str], **_kw):
        out = MagicMock()
        if "--query-gpu=" in cmd[1]:
            out.stdout = "61, 142.5, 450.0, 88, 12040\n"
        else:
            out.stdout = "4321, python, 8192\n"
        return out

    with patch("services.gpu_telemetry_ops.subprocess.run", side_effect=fake_smi):
        update_live_gpu_telemetry(fake_redis, "192.168.1.88", "invoker:192.168.1.88:resources")

    res_hash = fake_redis.hashes["invoker:192.168.1.88:resources"]
    assert res_hash["gpu_temp_c"] == "61"  # nosec B101
    assert res_hash["gpu_power_watts"] == "142.5"  # nosec B101
    assert res_hash["gpu_tdp_watts"] == "450.0"  # nosec B101
    assert res_hash["gpu_compute_util_pct"] == "88"  # nosec B101
    assert res_hash["gpu_memory_used"] == "12040"  # nosec B101
    procs = json.loads(fake_redis.kv["invoker:192.168.1.88:gpu_processes"][0])
    assert procs == [{"pid": 4321, "process_name": "python", "used_memory": "8192"}]  # nosec B101

    with (
        patch("services.gpu_telemetry_ops.os.path.exists", return_value=True),
        patch("services.gpu_telemetry_ops.subprocess.run") as mock_prune,
        patch("services.gpu_telemetry_ops.os.kill") as mock_kill,
    ):
        handle_invoker_control_signals(fake_redis, "192.168.1.88")
        mock_prune.assert_called_once()
        mock_kill.assert_called_once_with(os.getpid(), signal.SIGTERM)
        assert "invoker:192.168.1.88:prune_signal" not in fake_redis.kv  # nosec B101
        assert "invoker:192.168.1.88:restart_signal" not in fake_redis.kv  # nosec B101

    fake_app = MagicMock()
    fake_app.conf.broker_url = "redis://192.168.10.252:23437/0"
    sleep_calls = {"count": 0}

    def stop_after_two_ticks(_seconds: float) -> None:
        sleep_calls["count"] += 1
        if sleep_calls["count"] == 1:
            fake_redis.delete("invoker:192.168.1.88:pause")
        elif sleep_calls["count"] >= 2:
            raise KeyboardInterrupt("stop loop")

    with (
        patch("services.gpu_pause_monitor.create_wredis_client", return_value=fake_redis) as mock_from_url,
        patch("services.gpu_pause_monitor.check_gpu_health", return_value=(True, "RTX 4090")),
        patch("services.gpu_pause_monitor.update_live_gpu_telemetry"),
        patch("services.gpu_pause_monitor.update_disk_telemetry", return_value=False),
        patch("services.gpu_pause_monitor.time.sleep", side_effect=stop_after_two_ticks),
    ):
        with pytest.raises(KeyboardInterrupt):
            pause_monitor_thread(fake_app, "celery@node88", "192.168.1.88", {}, "v2.3.10")

    assert mock_from_url.call_count == 1  # nosec B101
    assert fake_app.control.cancel_consumer.call_count == 4  # nosec B101
    assert fake_app.control.add_consumer.call_count == 4  # nosec B101


def test_training_resources_and_optuna_executor_db_defaults():
    """Validates Redis URL fallback, TRIAL_ID=0 preservation, and optuna_executor POSTGRES_DB defaults."""
    from services import optuna_executor
    from utils.executor_runner import prepare_executor_environment
    from utils.training_resources import resolve_redis_broker_url

    envs = {"CONTROL_HOST": "192.168.10.252", "WORKER_HOST": "192.168.1.68"}
    assert resolve_redis_broker_url(envs, {}) == "redis://192.168.10.252:23437/0"  # nosec B101

    with patch("utils.executor_runner.apply_redis_dynamic_resources"):
        prep_env, _, _, _ = prepare_executor_environment(
            {},
            {"task_id": "t-001", "study_id": "s-001", "trial_number": 0},
            "192.168.1.68",
        )
    assert prep_env["TASK_ID"] == "t-001"  # nosec B101
    assert prep_env["STUDY_ID"] == "s-001"  # nosec B101
    assert prep_env["TRIAL_ID"] == "0"  # nosec B101

    fake_study = MagicMock()
    fake_study.best_params = {"lr0": 0.01}
    fake_study.best_value = 0.89
    env_clean = {"CONTROL_HOST": "192.168.10.252"}
    with (
        patch.dict(os.environ, env_clean, clear=True),
        patch("services.optuna_executor.optuna.create_study", return_value=fake_study) as mock_create,
    ):
        res = optuna_executor.run_optuna_study({"n_trials": 1}, {}, MagicMock())
        storage_arg = mock_create.call_args.kwargs["storage"]
        assert storage_arg == "postgresql://postgres:postgres@192.168.10.252:23436/wyoloservice"  # nosec B101
        assert res["accuracy"] == 0.89  # nosec B101


def test_wredis_client_factory_instantiates_redis_hash_manager():
    """Validates that create_wredis_client delegates connection creation to wredis.hash.RedisHashManager."""
    from utils.wredis_client import create_wredis_client

    mock_hm = MagicMock()
    mock_hm.redis_client.connection_pool.connection_kwargs = {}
    with patch("utils.wredis_client.RedisHashManager", return_value=mock_hm) as mock_cls:
        client = create_wredis_client("redis://192.168.10.252:23437/2", socket_timeout=4.0)
        mock_cls.assert_called_once_with(host="192.168.10.252", port=23437, db=2, verbose=False)
        assert client is mock_hm.redis_client  # nosec B101
        assert mock_hm.redis_client.connection_pool.connection_kwargs["socket_timeout"] == 4.0  # nosec B101


def test_evicted_pod_detection_and_disk_critical_threshold(monkeypatch):
    """Validates K8s Evicted/DiskPressure exit code 138, NodeEvictedError, and 15% disk_critical threshold."""
    from types import SimpleNamespace

    from services.gpu_telemetry_ops import update_disk_telemetry
    from states.run_training import NodeEvictedError, _raise_for_executor_exit_code
    from utils.k8s_monitor import extract_pod_termination_info

    code, reason = extract_pod_termination_info(
        {"phase": "Failed", "reason": "Evicted", "message": "The node had condition: [DiskPressure]."}
    )
    assert code == 138  # nosec B101
    assert "Evicted" in reason  # nosec B101

    with pytest.raises(NodeEvictedError, match="DiskPressure"):
        _raise_for_executor_exit_code(138)

    fake_redis = MagicMock()
    monkeypatch.setattr(
        "services.gpu_telemetry_ops.shutil.disk_usage",
        lambda _path: SimpleNamespace(total=100 * 1024**3, used=90 * 1024**3, free=10 * 1024**3),
    )
    assert update_disk_telemetry(fake_redis, "invoker:192.168.3.75:resources", "/") is True  # nosec B101
