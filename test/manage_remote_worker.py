#!/usr/bin/env python3
"""Script to pause or resume public queue consumption on a specific invoker node remotely.

This script does NOT need to run inside the worker container or on the worker host.
It only requires network access to the central Redis broker.
"""

import argparse
import os
import sys
import time
from typing import Any

from celery import Celery  # pylint: disable=import-error

from wredis.hash import RedisHashManager  # pylint: disable=import-error

DEFAULT_REDIS_HOST = "192.168.10.252"
DEFAULT_REDIS_PORT = 23437
DEFAULT_REDIS_DB = 0


def get_celery_app(redis_host: str, redis_port: int, redis_db: int) -> Any:
    """Initialize the Celery application connected to the cluster Redis broker.

    Args:
        redis_host (str): Redis server hostname or IP.
        redis_port (int): Redis server port.
        redis_db (int): Redis logical database index.

    Returns:
        Any: Configured Celery application instance.
    """
    redis_url = f"redis://{redis_host}:{redis_port}/{redis_db}"
    return Celery("ml_cluster", broker=redis_url, backend=redis_url)


def _update_redis_pause_state(
    worker_ip: str,
    action: str,
    redis_host: str,
    redis_port: int,
    redis_db: int,
    mode: str,
    hours: float,
) -> None:
    """Persist pause or resume state keys in Redis via corporate wredis.

    Args:
        worker_ip (str): Target worker host IP address.
        action (str): Requested action ('pause' or 'resume').
        redis_host (str): Redis host address.
        redis_port (int): Redis port number.
        redis_db (int): Redis database index.
        mode (str): Pause mode ('temporal' or 'perpetual').
        hours (float): Duration in hours for temporal pause.
    """
    try:
        redis_client = RedisHashManager(
            host=redis_host,
            port=redis_port,
            db=redis_db,
            verbose=False,
        ).redis_client
        state_key = f"invoker:{worker_ip}:pause_state"
        until_key = f"invoker:{worker_ip}:pause_until"

        if action != "pause":
            redis_client.set(state_key, "active")
            redis_client.delete(until_key)
            print("   [Redis] Set state to 'active' (resumed)")
        elif mode == "temporal":
            pause_until = time.time() + (hours * 3600)
            redis_client.set(state_key, "paused_temporal")
            redis_client.set(until_key, str(pause_until))
            print(f"   [Redis] Set state to 'paused_temporal' until timestamp {pause_until}")
        else:
            redis_client.set(state_key, "paused_perpetual")
            redis_client.delete(until_key)
            print("   [Redis] Set state to 'paused_perpetual'")
    except Exception as exc:  # pylint: disable=broad-exception-caught
        print(f"Warning: Could not update pause state in Redis: {exc}")


def _report_consumer_responses(results: list[tuple[str, Any]]) -> bool:
    """Print per-queue Celery remote control responses and return overall status.

    Args:
        results (list[tuple[str, Any]]): List of (queue_name, celery_response) pairs.

    Returns:
        bool: True if persisted or acknowledged, False otherwise.
    """
    print("\nResults:")
    success = False
    for queue, response in results:
        if not response:
            print(f"   - Queue '{queue}': No response from node (state saved in Redis)")
            success = True
            continue
        for item in response:
            if isinstance(item, dict):
                for node, status in item.items():
                    print(f"   - Queue '{queue}' on {node}: {status.get('ok', status)}")
                    success = True
            else:
                print(f"   - Queue '{queue}': {item}")
                success = True
    return success


# pylint: disable=too-many-arguments
def manage_worker(
    worker_ip: str,
    action: str,
    redis_host: str,
    redis_port: int,
    redis_db: int,
    mode: str = "temporal",
    hours: float = 4.0,
) -> None:
    """Send cancel_consumer or add_consumer commands to a worker and update Redis state.

    Args:
        worker_ip (str): Target worker IP address.
        action (str): Control action ('pause' or 'resume').
        redis_host (str): Redis broker host.
        redis_port (int): Redis broker port.
        redis_db (int): Redis database index.
        mode (str): Pause mode ('temporal' or 'perpetual').
        hours (float): Hours to pause when mode is 'temporal'.
    """
    app = get_celery_app(redis_host, redis_port, redis_db)
    node_name = f"celery@wyolo_invoker_{worker_ip}"
    public_queues = ["gpus_high", "gpus_medium", "gpus_low"]

    duration_suffix = f", Duration: {hours} hours" if mode == "temporal" else ""
    action_desc = (
        f"PAUSE (Private Only - Mode: {mode.upper()}{duration_suffix})"
        if action == "pause"
        else "RESUME (Listen to All)"
    )
    print("=" * 60)
    print(f"Remote Queue Controller | Broker: redis://{redis_host}:{redis_port}/{redis_db}")
    print(f"Target Node: {node_name} | Action: {action_desc}")
    print("=" * 60)

    _update_redis_pause_state(worker_ip, action, redis_host, redis_port, redis_db, mode, hours)

    results: list[tuple[str, Any]] = []
    for queue in public_queues:
        if action == "pause":
            resp = app.control.cancel_consumer(queue, destination=[node_name], reply=True, timeout=2.0)
        else:
            resp = app.control.add_consumer(queue, destination=[node_name], reply=True, timeout=2.0)
        results.append((queue, resp))

    if not _report_consumer_responses(results):
        print("Failed: Could not process request. Check connection.")
        sys.exit(1)

    print("-" * 60)
    if action == "pause":
        mode_label = f"Temporal: {hours}h" if mode == "temporal" else "Perpetual"
        print(f"Success: Node '{node_name}' is OUT of public circulation ({mode_label}).")
    else:
        print(f"Success: Node '{node_name}' is BACK in public circulation.")


def main() -> None:
    """Parse CLI arguments and invoke remote worker queue management."""
    parser = argparse.ArgumentParser(
        description="Remotely pause or resume public queue consumption for a specific invoker node."
    )
    parser.add_argument("--ip", required=True, help="IP address of the target invoker worker")
    parser.add_argument("--action", choices=["pause", "resume"], required=True, help="Action to perform")
    parser.add_argument("--mode", choices=["temporal", "perpetual"], default="temporal", help="Pause mode")
    parser.add_argument("--hours", type=float, default=4.0, help="Hours for temporal pause (default: 4.0)")
    parser.add_argument(
        "--redis-host",
        default=os.getenv("CONTROL_HOST", DEFAULT_REDIS_HOST),
        help="Redis host address",
    )
    parser.add_argument("--redis-port", type=int, default=DEFAULT_REDIS_PORT, help="Redis port")
    parser.add_argument("--redis-db", type=int, default=DEFAULT_REDIS_DB, help="Redis database index")

    args = parser.parse_args()
    manage_worker(
        worker_ip=args.ip,
        action=args.action,
        redis_host=args.redis_host,
        redis_port=args.redis_port,
        redis_db=args.redis_db,
        mode=args.mode,
        hours=args.hours,
    )


if __name__ == "__main__":
    main()
