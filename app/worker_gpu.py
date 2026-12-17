"""Worker Invoker Celery module and task dispatcher.

Bridges Celery queues to Docker/K8s container execution and WPipe state pipelines.
"""

import contextlib
import os
import threading
from typing import Any

import yaml
from celery import Task
from celery.exceptions import Reject
from celery.signals import worker_ready
from celery.worker.control import control_command
from celery_config import app
from pipelines import create_posttrain_pipeline, create_pretrain_pipeline, create_training_pipeline
from services.docker_pull_service import execute_force_docker_pull
from services.gpu_pause_monitor import check_gpu_health, pause_monitor_thread, register_startup_metadata
from services.gpu_task_executor import (
    acquire_concurrency_lock,
    display_welcome_banner,
    finalize_study_trial_telemetry,
    print_task_banner,
    record_active_study_telemetry,
)
from services.gpu_telemetry_ops import decrement_active_executor_tasks, increment_active_executor_tasks
from services.optuna_executor import run_optuna_study
from states.run_training import NodeEvictedError, resolve_training_timeouts
from utils.wredis_client import create_wredis_client

VERSION = "v2.3.11"
PRIVATE_QUEUE = os.getenv("WORKER_HOST", "unknown")
PUBLIC_SHARED_QUEUES = ("wyolo_gpu_queue", "gpus_high", "gpus_medium", "gpus_low", "gpus")


def _handle_node_eviction(task: Task, exc: NodeEvictedError) -> None:
    """Pause unhealthy node public queues and requeue shared-queue tasks after K8s eviction."""
    delivery = getattr(task.request, "delivery_info", None) or {}
    routing_key = str(delivery.get("routing_key") or "")
    hostname = getattr(task.request, "hostname", None)
    if routing_key in PUBLIC_SHARED_QUEUES:
        if hostname:
            for q_name in ("wyolo_gpu_queue", "gpus_high", "gpus_medium", "gpus_low"):
                with contextlib.suppress(Exception):
                    app.control.cancel_consumer(q_name, destination=[hostname])
        raise Reject(str(exc), requeue=True) from exc
    raise exc

CONFIG: dict[str, Any] = {}
if os.path.exists("config.yaml"):
    with open("config.yaml", encoding="utf-8") as f:
        cfg_data = yaml.safe_load(f)
        if isinstance(cfg_data, dict):
            CONFIG = cfg_data.get("worker", {})

pipe_pretrain = create_pretrain_pipeline(CONFIG)
pipe_train = create_training_pipeline(CONFIG)
pipe_posttrain = create_posttrain_pipeline(CONFIG)

display_welcome_banner(VERSION, PRIVATE_QUEUE)


def complete_train(training_config: dict[str, Any]) -> dict[str, Any]:
    """Execute complete workflow: EDA, Optuna training, and post-train analysis."""
    res: dict[str, Any] = {}
    eda_out = pipe_pretrain.run(training_config)
    if isinstance(eda_out, dict):
        res.update(eda_out)
    train_out = run_optuna_study(training_config, CONFIG, pipe_train)
    if isinstance(train_out, dict):
        res.update(train_out)
    training_config.update(res)
    post_out = pipe_posttrain.run(training_config)
    if isinstance(post_out, dict):
        res.update(post_out)
    return res


@app.task(name="tasks.train_on_gpu", bind=True)
def train_on_gpu(self: Task, training_config: dict[str, Any]) -> dict[str, Any]:
    """Execute distributed model training with Optuna optimization on GPU."""
    invoker_name = PRIVATE_QUEUE
    task_id = str(training_config.get("task_id") or self.request.id or "unknown")
    training_config["task_id"] = task_id
    study_id = training_config.get("study_id")
    user_id = str(training_config.get("user_id", "unknown"))

    healthy, msg = check_gpu_health()
    if not healthy:
        err = f"Host GPU is unhealthy on node {invoker_name}: {msg}"
        self.update_state(state="FAILURE", meta={"error": err, "invoker": invoker_name})
        raise RuntimeError(err)

    redis_ttl = int(resolve_training_timeouts(training_config, CONFIG)["timeout_seconds"]) * 2
    r_cli = create_wredis_client(app.conf.broker_url, socket_timeout=5.0)
    acquired, holder = acquire_concurrency_lock(r_cli, task_id, invoker_name, redis_ttl)
    if not acquired:
        return {"status": "skipped_duplicate", "invoker": invoker_name, "message": f"Running on {holder}"}

    self.update_state(state="RUNNING", meta={"status": "Starting Executor", "invoker": invoker_name})
    print_task_banner(task_id, user_id, study_id, invoker_name, VERSION)
    if study_id:
        record_active_study_telemetry(r_cli, str(study_id), task_id, invoker_name, redis_ttl)

    increment_active_executor_tasks()
    final_status = "failed"
    try:
        result = complete_train(training_config)
        final_status = "completed"
        if isinstance(result, dict) and "llm_report" in result:
            self.update_state(state="SUCCESS", meta={"status": "completed", "accuracy": result.get("accuracy", 0.0)})
        return result
    except NodeEvictedError as exc:
        _handle_node_eviction(self, exc)
    except Exception as exc:
        if "cancelled" in str(exc).lower() or "exit code 130" in str(exc).lower():
            final_status = "cancelled"
        raise
    finally:
        decrement_active_executor_tasks()
        finalize_study_trial_telemetry(r_cli, str(study_id) if study_id else None, final_status)


@app.task(name="tasks.train_on_gpu_simple", bind=True)
def train_on_gpu_simple(self: Task, training_config: dict[str, Any]) -> dict[str, Any]:
    """Execute single training run with full study telemetry and lifecycle cleanup."""
    healthy, msg = check_gpu_health()
    if not healthy:
        raise RuntimeError(f"GPU unhealthy: {msg}")

    task_id = str(training_config.get("task_id") or self.request.id or "unknown")
    training_config["task_id"] = task_id
    raw_sweeper = training_config.get("sweeper")
    sweeper_cfg: dict[str, Any] = raw_sweeper if isinstance(raw_sweeper, dict) else {}
    study_id = training_config.get("study_id") or sweeper_cfg.get("study_name")
    raw_trial_num = training_config.get("trial_number", 0)
    trial_number = int(raw_trial_num) if isinstance(raw_trial_num, (int, float)) else 0

    r_cli: Any = None
    with contextlib.suppress(Exception):
        r_cli = create_wredis_client(app.conf.broker_url, socket_timeout=5.0)

    if study_id and r_cli is not None:
        record_active_study_telemetry(r_cli, str(study_id), task_id, PRIVATE_QUEUE, 86400, trial_number)

    increment_active_executor_tasks()
    final_status = "failed"
    try:
        res = pipe_train.run(training_config)
        if isinstance(res, dict) and str(res.get("status", "")).lower() == "cancelled":
            final_status = "cancelled"
        else:
            final_status = "completed"
        return res
    except NodeEvictedError as exc:
        _handle_node_eviction(self, exc)
    except Exception as exc:
        if "cancelled" in str(exc).lower() or "exit code 130" in str(exc).lower():
            final_status = "cancelled"
        raise
    finally:
        decrement_active_executor_tasks()
        finalize_study_trial_telemetry(r_cli, str(study_id) if study_id else None, final_status)


@control_command(
    args=[("image_name", str)],
    signature="Forces the worker to execute a docker pull on the specified image.",
)
def force_docker_pull(state: Any, image_name: str = "") -> dict[str, Any]:
    """Force container image synchronization on this worker via Celery remote control."""
    _ = state
    return execute_force_docker_pull(image_name)


@app.task(name="tasks.force_docker_pull")
def force_docker_pull_task(image_name: str) -> dict[str, Any]:
    """Task wrapper to trigger container image synchronization via Celery queue."""
    return execute_force_docker_pull(image_name)


@app.task(name="tasks.run_eda")
def run_eda(config: dict[str, Any]) -> dict[str, Any]:
    """Run exploratory data analysis under primary tasks namespace."""
    return pipe_pretrain.run(config)


@app.task(name="run_eda")
def run_eda_alias(config: dict[str, Any]) -> dict[str, Any]:
    """Run exploratory data analysis under legacy alias task name."""
    return pipe_pretrain.run(config)


@app.task(name="tasks.run_llm_analizer")
def run_llm_analizer(config: dict[str, Any]) -> dict[str, Any]:
    """Run post-training LLM analysis under primary tasks namespace."""
    return pipe_posttrain.run(config)


@app.task(name="run_llm_analizer")
def run_llm_analizer_alias(config: dict[str, Any]) -> dict[str, Any]:
    """Run post-training LLM analysis under legacy alias task name."""
    return pipe_posttrain.run(config)


@worker_ready.connect
def setup_pause_monitor(sender: Any = None, **kwargs: Any) -> None:
    """Register startup hardware metadata and launch background GPU/disk monitor."""
    _ = kwargs
    node_name = str(sender.hostname if sender else PRIVATE_QUEUE)
    register_startup_metadata(app, node_name, PRIVATE_QUEUE, VERSION)
    threading.Thread(
        target=pause_monitor_thread,
        args=(app, node_name, PRIVATE_QUEUE, CONFIG, VERSION),
        daemon=True,
    ).start()
