"""Corporate wredis client factory for Worker Invoker Redis connections."""

from typing import Any
from urllib.parse import urlparse

from wredis.hash import RedisHashManager  # pylint: disable=import-error


def create_wredis_client(redis_url: str, socket_timeout: float | None = 3.0) -> Any:
    """Create a configured Redis client from a broker URL via corporate wredis.

    Args:
        redis_url (str): Redis broker URL (e.g. 'redis://192.168.10.252:23437/0').
        socket_timeout (float | None): Optional socket and connect timeout in seconds.

    Returns:
        Any: Underlying Redis client managed by wredis.hash.RedisHashManager.
    """
    parsed = urlparse(str(redis_url or "redis://localhost:23437/0"))
    host = parsed.hostname or "localhost"
    port = int(parsed.port or 23437)
    raw_path = (parsed.path or "/0").lstrip("/")
    db_idx = int(raw_path) if raw_path.isdigit() else 0

    hm = RedisHashManager(host=host, port=port, db=db_idx, verbose=False)
    if socket_timeout is not None and hasattr(hm.redis_client, "connection_pool"):
        conn_kwargs = getattr(hm.redis_client.connection_pool, "connection_kwargs", None)
        if isinstance(conn_kwargs, dict):
            conn_kwargs["socket_timeout"] = socket_timeout
            conn_kwargs["socket_connect_timeout"] = socket_timeout
            if parsed.password:
                conn_kwargs["password"] = parsed.password
            hm.redis_client.connection_pool.reset()
    return hm.redis_client
