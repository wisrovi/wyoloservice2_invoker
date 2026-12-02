"""Unit tests for RunTraining state step, OOMKilled reporting, and Redis wiring."""

import json
import os
import shutil
import sys
import tempfile
import time
from typing import Any
from unittest.mock import MagicMock, patch

if "optuna" not in sys.modules:
    sys.modules["optuna"] = MagicMock()

import pytest
from states.run_training import DEFAULT_TRAIN_IMAGE, RunTraining
from utils.executor_runner import execute_container_and_wait


def mock_create_results_file(temp_results_dir: str) -> int:
    """Simulate executor writing completed results on finish and exiting with 0.

    Args:
        temp_results_dir (str): Temporary results directory path.

    Returns:
        int: Zero process exit code.
    """
    results_path = os.path.join(temp_results_dir, "results.json")
    with open(results_path, "w", encoding="utf-8") as f:
        json.dump({"accuracy": 0.95, "status": "completed"}, f)
    return 0


def mock_write_stale_file(temp_results_dir: str) -> int:
    """Simulate executor leaving a stale results.json with an older modification time.

    Args:
        temp_results_dir (str): Temporary results directory path.

    Returns:
        int: Zero process exit code.
    """
    results_path = os.path.join(temp_results_dir, "results.json")
    with open(results_path, "w", encoding="utf-8") as f:
        json.dump({"accuracy": 0.50}, f)
    past_time = time.time() - 60.0
    os.utime(results_path, (past_time, past_time))
    return 0


def mock_write_provisional_file(temp_results_dir: str) -> int:
    """Simulate executor writing provisional metrics without completing training.

    Args:
        temp_results_dir (str): Temporary results directory path.

    Returns:
        int: Zero process exit code.
    """
    results_path = os.path.join(temp_results_dir, "results.json")
    with open(results_path, "w", encoding="utf-8") as f:
        json.dump({"accuracy": 0.0, "status": "provisional"}, f)
    return 0


class TestRunTraining:
    """Unit tests for the RunTraining pipeline step and executor runner."""

    @pytest.fixture
    def temp_results_dir(self) -> Any:
        """Create and clean up a temporary directory for trial results."""
        temp_dir = tempfile.mkdtemp()
        yield temp_dir
        if os.path.exists(temp_dir):
            shutil.rmtree(temp_dir)

    @pytest.fixture
    def config(self, temp_results_dir: str) -> dict[str, Any]:
        """Provide a basic configuration mapping for RunTraining."""
        return {
            "executor_image": "test_image:latest",
            "results_dir": temp_results_dir,
            "yaml_path": os.path.join(temp_results_dir, "config_train.yaml"),
        }

    @pytest.fixture
    def training_config(self) -> dict[str, Any]:
        """Provide a basic trial hyperparameter configuration."""
        return {"lr": 0.01, "epochs": 10}

    def test_default_train_image_tag(self) -> None:
        """Validate that DEFAULT_TRAIN_IMAGE matches the immutable DockerHub cluster tag."""
        assert DEFAULT_TRAIN_IMAGE == "wisrovi/train_service:worker_executor_v1.0.0"  # nosec B101

    @patch.object(RunTraining, "docker_run")
    def test_call_success(
        self,
        mock_docker_run: Any,
        config: dict[str, Any],
        training_config: dict[str, Any],
        temp_results_dir: str,
    ) -> None:
        """Validate a successful training trial execution returning accuracy metrics."""
        mock_docker_run.side_effect = lambda *_a, **_kw: mock_create_results_file(temp_results_dir)
        run_training = RunTraining(config)
        result = run_training(training_config)

        assert result["status"] == "done"  # nosec B101
        assert result["accuracy"] == 0.95  # nosec B101
        assert mock_docker_run.called  # nosec B101

    @patch.object(RunTraining, "docker_run")
    def test_call_results_not_found(
        self,
        mock_docker_run: Any,
        config: dict[str, Any],
        training_config: dict[str, Any],
    ) -> None:
        """Validate that FileNotFoundError is raised if executor exits 0 without results.json."""
        mock_docker_run.return_value = 0
        run_training = RunTraining(config)
        with pytest.raises(FileNotFoundError, match=r"Executor finished but 'results\.json' was not found"):
            run_training(training_config)

    @patch("states.run_training.execute_container_and_wait", return_value=137)
    def test_call_oomkilled_raises_clear_runtime_error(
        self,
        mock_exec: Any,
        config: dict[str, Any],
        training_config: dict[str, Any],
    ) -> None:
        """Validate that exit code 137 raises an explicit OOMKilled RuntimeError instead of FileNotFoundError."""
        run_training = RunTraining(config)
        with pytest.raises(
            RuntimeError,
            match=r"Executor terminated by OOMKilled \(exit code 137\): container exceeded RAM limit\.",
        ):
            run_training(training_config)
        assert mock_exec.called  # nosec B101

    @patch("utils.executor_runner.get_orchestrator")
    @patch("utils.executor_runner.create_wredis_client")
    def test_executor_runner_passes_live_redis_client(
        self,
        mock_redis_from_url: Any,
        mock_get_orch: Any,
        temp_results_dir: str,
    ) -> None:
        """Validate that execute_container_and_wait wires a real Redis client into start_executor."""
        fake_redis = MagicMock()
        mock_redis_from_url.return_value = fake_redis
        fake_orch = MagicMock()
        fake_orch.start_executor.return_value = 0
        mock_get_orch.return_value = fake_orch

        code = execute_container_and_wait(
            config={"results_dir": temp_results_dir},
            image_name="wisrovi/train_service:worker_executor_v1.0.0",
            executor_name="wyolo_executor_test",
            study_id="study-123",
            task_id="task-456",
            current_config={"train": {"epochs": 1}},
            invoker_name="192.168.1.50",
        )
        assert code == 0  # nosec B101
        passed_redis = fake_orch.start_executor.call_args.kwargs["redis_client"]
        assert passed_redis is fake_redis  # nosec B101

    @patch.object(RunTraining, "docker_run")
    def test_call_stale_results_rejected(
        self,
        mock_docker_run: Any,
        config: dict[str, Any],
        training_config: dict[str, Any],
        temp_results_dir: str,
    ) -> None:
        """Validate that a stale results.json from previous executions is rejected."""
        mock_docker_run.side_effect = lambda *_a, **_kw: mock_write_stale_file(temp_results_dir)
        run_training = RunTraining(config)
        with pytest.raises(RuntimeError, match=r"Stale results\.json detected"):
            run_training(training_config)

    @patch.object(RunTraining, "docker_run")
    def test_call_provisional_status_rejected(
        self,
        mock_docker_run: Any,
        config: dict[str, Any],
        training_config: dict[str, Any],
        temp_results_dir: str,
    ) -> None:
        """Validate that provisional or failed status results are rejected."""
        mock_docker_run.side_effect = lambda *_a, **_kw: mock_write_provisional_file(temp_results_dir)
        run_training = RunTraining(config)
        with pytest.raises(RuntimeError, match="Executor produced non-completed status"):
            run_training(training_config)
