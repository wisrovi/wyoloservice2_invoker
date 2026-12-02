# mypy: ignore-errors
# pylint: disable=all
# ruff: noqa
"""Comprehensive unit tests for audited Invoker fixes (v2.3.9).

This test module validates:
1. Registration of `force_docker_pull` in Celery's remote control Panel (`@control_command`)
   so cluster-wide `app.control.broadcast("force_docker_pull", ...)` succeeds without KeyError,
   as well as task wrapper registration under `tasks.force_docker_pull`.
2. Dual task name registration for standalone EDA (`tasks.run_eda` and `run_eda`) and
   post-training LLM analysis (`tasks.run_llm_analizer` and `run_llm_analizer`).
3. Startup hardware metadata registration (`register_startup_metadata`) writing
   `invoker:{host}:version`, `invoker:{host}:celery_node_name` (7-day TTL), and
   `invoker:{host}:resources` while strictly preserving existing operator limits
   (`max_gpu_percent`, `max_ram`, `max_cpu_cores`, `shm_size_gb`, `pause_state`, `pause_until`).
4. Pause monitor Redis connection reuse across loop iterations, reconnection on error,
   and detection of `invoker:{ip}:pause` when `pause_state == "active"`.
5. Redis broker URL construction from `CONTROL_HOST` with default port `23437` in
   `training_resources.py`, and 7-day Celery visibility timeout (`604800s`).
"""

import json
import os
from unittest.mock import MagicMock, patch

import pytest


class FakeRedis:
    """In-memory Redis double supporting string, hash, and key existence operations."""

    def __init__(self) -> None:
        self.kv: dict[str, tuple[str, int | None]] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.kv:
            return False
        self.kv[key] = (value, ex)
        return True

    def get(self, key: str) -> bytes | None:
        if key not in self.kv:
            return None
        return self.kv[key][0].encode("utf-8")

    def delete(self, key: str) -> None:
        self.kv.pop(key, None)

    def exists(self, key: str) -> int:
        return 1 if key in self.kv else 0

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
    """Validates Celery @control_command registration, dual task names, and v2.3.9 version.

    Ensures:
    - VERSION is bumped to 'v2.3.9'.
    - 'force_docker_pull' is registered in celery.worker.control.Panel.data for broadcasts.
    - 'tasks.force_docker_pull', 'tasks.run_eda', 'run_eda', 'tasks.run_llm_analizer',
      and 'run_llm_analizer' are all registered in the Celery application task registry.
    - Celery visibility_timeout and result_expires are set to 604800 seconds (7 days).
    """
    from celery.worker.control import Panel
    import celery_config
    import worker_gpu

    assert worker_gpu.VERSION == "v2.3.9"  # nosec B101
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


def test_register_startup_metadata_preserves_existing_limits_and_initializes_missing():
    """Validates startup Redis metadata registration and preservation of operator limits.

    Verifies two boot scenarios:
    1. Fresh node boot: initializes default max_gpu_percent, max_ram, max_cpu_cores,
       shm_size_gb, and pause_state alongside physical hardware specs, version JSON,
       and 7-day celery_node_name TTL.
    2. Subsequent reboot after an admin tuned limits in Redis: refreshes physical specs
       and version while strictly preserving existing max_gpu_percent, max_ram,
       max_cpu_cores, shm_size_gb, pause_state, and pause_until.
    """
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
        # 1. Fresh registration
        register_startup_metadata(fake_app, "celery@gpu-node-07", "192.168.1.77", "v2.3.9")

        ver_raw, _ = fake_redis.kv["invoker:192.168.1.77:version"]
        ver_json = json.loads(ver_raw)
        assert ver_json["version"] == "v2.3.9"  # nosec B101
        assert ver_json["hostname"] == "gpu-node-07"  # nosec B101

        node_val, node_ttl = fake_redis.kv["invoker:192.168.1.77:celery_node_name"]
        assert node_val == "celery@gpu-node-07"  # nosec B101
        assert node_ttl == 86400 * 7  # nosec B101

        res = fake_redis.hashes["invoker:192.168.1.77:resources"]
        assert res["physical_gpu_model"] == "NVIDIA RTX 4090"  # nosec B101
        assert res["physical_ram_total"] == "64g"  # nosec B101
        assert res["physical_swap_total"] == "32g"  # nosec B101
        assert res["max_gpu_percent"] == "45"  # nosec B101
        assert res["max_ram"] == "12g"  # nosec B101
        assert res["max_cpu_cores"] == "4.0"  # nosec B101
        assert res["shm_size_gb"] == "8"  # nosec B101
        assert res["pause_state"] == "active"  # nosec B101

        # 2. Simulate operator customization in Redis followed by worker restart with upgraded RAM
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
            register_startup_metadata(fake_app, "celery@gpu-node-07", "192.168.1.77", "v2.3.9")

        res_after = fake_redis.hashes["invoker:192.168.1.77:resources"]
        assert res_after["physical_ram_total"] == "128g"  # nosec B101
        assert res_after["max_gpu_percent"] == "85"  # nosec B101
        assert res_after["max_ram"] == "32g"  # nosec B101
        assert res_after["max_cpu_cores"] == "10"  # nosec B101
        assert res_after["shm_size_gb"] == "6"  # nosec B101
        assert res_after["pause_state"] == "paused_perpetual"  # nosec B101
        assert res_after["pause_until"] == "1999999999"  # nosec B101


def test_pause_monitor_reuses_redis_connection_and_respects_pause_key():
    """Validates Redis client reuse in pause_monitor_thread and legacy pause key detection.

    Verifies:
    1. When `invoker:{ip}:pause_state` is 'active' and `invoker:{ip}:pause` exists in Redis,
       the monitor treats the worker as paused and cancels public queue consumers.
    2. `redis.from_url` is called only once across multiple healthy iterations instead of
       opening a new connection every 10 seconds.
    """
    from services.gpu_pause_monitor import pause_monitor_thread

    fake_redis = FakeRedis()
    fake_redis.set("invoker:192.168.1.88:pause_state", "active")
    fake_redis.set("invoker:192.168.1.88:pause", "1")

    fake_app = MagicMock()
    fake_app.conf.broker_url = "redis://192.168.10.252:23437/0"

    sleep_calls = {"count": 0}

    def stop_after_two_ticks(_seconds: float) -> None:
        sleep_calls["count"] += 1
        if sleep_calls["count"] == 1:
            # Remove pause flag before tick 2 so consumer is re-added
            fake_redis.delete("invoker:192.168.1.88:pause")
        elif sleep_calls["count"] >= 2:
            raise KeyboardInterrupt("stop loop")

    with (
        patch("services.gpu_pause_monitor.create_wredis_client", return_value=fake_redis) as mock_from_url,
        patch("services.gpu_pause_monitor.check_gpu_health", return_value=(True, "RTX 4090")),
        patch("services.gpu_pause_monitor.time.sleep", side_effect=stop_after_two_ticks),
    ):
        with pytest.raises(KeyboardInterrupt):
            pause_monitor_thread(fake_app, "celery@node88", "192.168.1.88", {}, "v2.3.9")

    # Connection created once and reused across both iterations
    assert mock_from_url.call_count == 1  # nosec B101
    assert fake_app.control.cancel_consumer.call_count == 4  # nosec B101
    assert fake_app.control.add_consumer.call_count == 4  # nosec B101


def test_training_resources_builds_redis_url_from_control_host_without_redis_port():
    """Validates that apply_redis_dynamic_resources builds Redis URL when only CONTROL_HOST is set."""
    from utils.training_resources import apply_redis_dynamic_resources, resolve_redis_broker_url

    envs = {"CONTROL_HOST": "192.168.10.252", "WORKER_HOST": "192.168.1.68"}
    assert resolve_redis_broker_url(envs, {}) == "redis://192.168.10.252:23437/0"  # nosec B101

    fake_redis = FakeRedis()
    fake_redis.hset(
        "invoker:192.168.1.68:resources",
        mapping={"max_gpu_percent": "75", "max_ram": "20g", "max_cpu_cores": "6", "shm_size_gb": "4"},
    )
    with patch("utils.training_resources.create_wredis_client", return_value=fake_redis) as mock_from_url:
        apply_redis_dynamic_resources(envs, {}, "192.168.1.68")
        mock_from_url.assert_called_once_with("redis://192.168.10.252:23437/0", socket_timeout=3.0)

    assert envs["MAX_GPU"] == "75"  # nosec B101
    assert envs["WORKER_RAM_MEMORY"] == "20g"  # nosec B101
    assert envs["WORKER_CPU_CORES_AVAILABLE"] == "6"  # nosec B101
    assert envs["WORKER_SHM_MEMORY"] == "4g"  # nosec B101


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
