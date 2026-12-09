"""Celery GPU task orchestration and telemetry tracking service."""

import contextlib
import json
import os
import time
from datetime import datetime
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table


def display_welcome_banner(version: str, private_queue: str) -> None:
    """Display startup diagnostics and host binding banner.

    Args:
        version (str): Application release version.
        private_queue (str): Worker host private queue identifier.
    """
    console = Console()
    table = Table(show_header=False, box=None, padding=(0, 1))
    table.add_column("Icon", justify="center", style="bold")
    table.add_column("Label", justify="right", style="bold cyan")
    table.add_column("Value", justify="left")
    table.add_row("📌", "Version:", f"[bold green]{version}[/bold green]")
    table.add_row("🌐", "Host (PRIVATE_QUEUE):", f"[bold yellow]{private_queue}[/bold yellow]")
    table.add_row("⏰", "Started At:", f"[dim white]{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}[/dim white]")
    console.print(
        Panel(
            table,
            title="[bold bright_green]⚡ WORKER INVOKER INITIALIZED [/bold bright_green]",
            border_style="bright_green",
        )
    )


def acquire_concurrency_lock(redis_client: Any, task_id: str, invoker_name: str, redis_ttl: int) -> tuple[bool, str]:
    """Attempt to acquire a unique execution lock in Redis for task_id.

    Args:
        redis_client (Any): Connected Redis client.
        task_id (str): Unique task identifier.
        invoker_name (str): Current node identifier.
        redis_ttl (int): Lock lease duration in seconds.

    Returns:
        tuple[bool, str]: (is_acquired, current_holder_name).
    """
    lock_key = f"wyolo:task_lock:{task_id}"
    try:
        if redis_client.set(lock_key, invoker_name, nx=True, ex=redis_ttl):
            return True, invoker_name
        existing = redis_client.get(lock_key)
        holder = existing.decode() if isinstance(existing, bytes) else str(existing or "unknown")
        return False, holder
    except Exception:  # pylint: disable=broad-exception-caught
        return True, invoker_name


def _update_study_config_status(redis_client: Any, study_id: str, status: str) -> None:
    """Update the status field inside study:{study_id}:config JSON if present in Redis.

    Args:
        redis_client (Any): Connected Redis client.
        study_id (str): Study identifier.
        status (str): Lifecycle status ('running', 'completed', 'cancelled', 'failed').
    """
    cfg_key = f"study:{study_id}:config"
    with contextlib.suppress(Exception):
        raw_cfg = redis_client.get(cfg_key)
        if raw_cfg:
            cfg_str = raw_cfg.decode("utf-8") if isinstance(raw_cfg, bytes) else str(raw_cfg)
            cfg_data = json.loads(cfg_str)
            if isinstance(cfg_data, dict):
                cfg_data["status"] = status
                redis_client.set(cfg_key, json.dumps(cfg_data), ex=604800)


# pylint: disable=too-many-arguments
def record_active_study_telemetry(
    redis_client: Any,
    study_id: str,
    task_id: str,
    invoker_name: str,
    redis_ttl: int,
    trial_number: int = 0,
) -> None:
    """Record worker host telemetry and active trial metadata in Redis under study namespace.

    Args:
        redis_client (Any): Connected Redis client.
        study_id (str): Study identifier.
        task_id (str): Active trial task identifier.
        invoker_name (str): Current node identifier.
        redis_ttl (int): Telemetry TTL in seconds.
        trial_number (int): Zero-based Optuna trial index.
    """
    if not redis_client or not study_id:
        return
    try:
        now_ts = time.time()
        worker_host = os.getenv("WORKER_HOST", invoker_name)
        worker_hostname = os.getenv("WORKER_HOSTNAME", "unknown")
        invoker_details = {
            "invoker_queue": invoker_name,
            "worker_host": worker_host,
            "worker_hostname": worker_hostname,
            "timestamp": now_ts,
        }
        active_info = {
            "trial_id": task_id,
            "task_id": task_id,
            "invoker": invoker_name,
            "trial_number": trial_number,
            "started_at": now_ts,
            "start_time": now_ts,
            "details": invoker_details,
        }
        redis_client.set(f"study:{study_id}:active_trial", json.dumps(active_info), ex=max(86400, redis_ttl))
        redis_client.set(f"study:{study_id}:invoker_details", json.dumps(invoker_details), ex=max(86400, redis_ttl))
        redis_client.set(f"study:{study_id}:invoker", invoker_name, ex=604800)
        with contextlib.suppress(Exception):
            redis_client.sadd(f"study:{study_id}:all_invokers", invoker_name)
            redis_client.expire(f"study:{study_id}:all_invokers", 604800)
        _update_study_config_status(redis_client, study_id, "running")
    except Exception as exc:  # pylint: disable=broad-exception-caught
        print(f"Warning: Could not record active study telemetry in Redis: {exc}")


def finalize_study_trial_telemetry(redis_client: Any, study_id: str | None, final_status: str) -> None:
    """Clean up active_trial, active_tasks set entry, and update study config status in Redis.

    Args:
        redis_client (Any): Connected Redis client or None.
        study_id (str | None): Study identifier.
        final_status (str): Terminal status ('completed', 'cancelled', or 'failed').
    """
    if not redis_client or not study_id:
        return
    with contextlib.suppress(Exception):
        redis_client.delete(f"study:{study_id}:active_trial")
    with contextlib.suppress(Exception):
        redis_client.srem("cluster:active_tasks", str(study_id))
    _update_study_config_status(redis_client, str(study_id), final_status)


# pylint: disable=too-many-arguments
def print_task_banner(
    task_id: str,
    user_id: str,
    study_id: str | None,
    invoker_name: str,
    version: str,
) -> None:
    """Print visual task start banner on console.

    Args:
        task_id (str): Celery task ID.
        user_id (str): Submitting user ID.
        study_id (str | None): Optuna study ID.
        invoker_name (str): Worker node name.
        version (str): Worker version.
    """
    console = Console()
    table = Table(show_header=False, box=None)
    table.add_row("[bold cyan]Task ID:[/bold cyan]", str(task_id))
    table.add_row("[bold cyan]User ID:[/bold cyan]", str(user_id))
    table.add_row("[bold cyan]Study ID:[/bold cyan]", str(study_id))
    table.add_row("[bold cyan]Version:[/bold cyan]", str(version))
    console.print(
        Panel(
            table,
            title=f"[bold yellow]⚡ [INVOKER:{invoker_name}] Task Started[/bold yellow]",
            border_style="yellow",
            expand=False,
        )
    )
