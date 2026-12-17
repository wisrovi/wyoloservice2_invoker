#!/bin/bash
# Runs pytest inside a Docker container enforcing 0 bytecode artifacts
echo "Running tests in Docker container..."
docker run --rm -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=/app/app:/app -v "$(pwd):/app" -w /app python:3.10-slim bash -c "pip install --no-cache-dir pytest requests pyyaml redis wredis==1.1.1 docker rich pydantic celery wpipe optuna && pytest tests/ app/tests/"
