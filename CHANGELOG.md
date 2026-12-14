# Changelog - GPU Invoker (Hive)

## [2.3.11] - 2026-12-14
### Fixed
- **Kubernetes Node Eviction (`DiskPressure`) Handling & Auto-Requeue (`app/utils/k8s_monitor.py`, `app/states/run_training.py`, `app/worker_gpu.py`):**
  - Detected Kubernetes `Evicted` / `DiskPressure` pod status in `extract_pod_termination_info` and `wait_for_k8s_pod_completion`, returning exit code `138` instead of generic `1`.
  - Added `NodeEvictedError` in `states/run_training.py` with a clear host-infrastructure diagnostic message distinguishing node disk pressure from model/code failures.
  - Updated `worker_gpu.py` (`_handle_node_eviction`) to automatically cancel public shared-queue consumers (`wyolo_gpu_queue`, `gpus_high`, `gpus_medium`, `gpus_low`) on the evicted node and `Reject(requeue=True)` shared-queue tasks so healthy GPU nodes execute them seamlessly.
- **Preventive Disk Pressure Threshold (`app/services/gpu_telemetry_ops.py`):**
  - Aligned `disk_critical` threshold in `update_disk_telemetry` to `< 15%` free or `< 10 GB` free (matching kubelet `imagefs.available` eviction policy) so `pause_monitor_thread` pauses public queues before Kubernetes evicts pods.
- Bumped Invoker version to `v2.3.11`.

## [2.3.10] - 2026-12-02
### Fixed
- **`train_on_gpu_simple` Telemetry & Lifecycle Contract (`app/worker_gpu.py`, `app/services/gpu_task_executor.py`):**
  - Populated `training_config["task_id"]` from `self.request.id` when missing, recorded `study:{study_id}:active_trial`, `study:{study_id}:invoker`, `study:{study_id}:all_invokers`, and `study:{study_id}:config` (`"status": "running"`), and cleaned up `active_trial`, `cluster:active_tasks`, and terminal `study:{study_id}:config` status (`completed` / `cancelled` / `failed`) in `finally:`.
- **Executor `TASK_ID`/`TRIAL_ID`/`STUDY_ID` Injection, K8s `pod_name` & Live Logs/Epochs (`executor_runner.py`, `k8s_orchestrator.py`, `k8s_monitor.py`, `docker_monitor.py`, `orchestrator_monitoring.py`):**
  - Injected `TASK_ID`, `STUDY_ID`, and zero-safe `TRIAL_ID` into container/Pod environments and recorded created Kubernetes `pod_name` inside `study:{study_id}:active_trial`.
  - Extended `check_cancellation_signal` with `study:{study_id}:k8s_kill_signal` and `invoker:{worker_host}:kill_pod_signal`, persisted rolling ~150-line container/Pod logs to `study:{study_id}:logs`, and parsed Ultralytics epoch lines (`current_epoch` / `total_epochs`) into `active_trial` and `progress`.
- **Kubernetes-Aware `docker_pull_service.py` & Live `nvidia-smi` Telemetry (`docker_pull_service.py`, `gpu_pause_monitor.py`, `gpu_telemetry_ops.py`, `optuna_executor.py`):**
  - Detected `KUBERNETES_SERVICE_HOST` to skip redundant `/var/run/docker.sock` pulls, prune duplicate `worker_executor` images from `/var/lib/docker`, delete local `wyolo-executor-prepull-*` pods on `K8S_NODE_NAME` for RKE2 `containerd` refresh, and record `invoker:{worker_host}:image_status`.
  - Streamed live `nvidia-smi` thermal, power, utilization, VRAM, and compute processes (`invoker:{ip}:gpu_processes`), handled `prune_signal` and idle `restart_signal`, and updated `optuna_executor.py` defaults to `POSTGRES_DB=wyoloservice` and `DB_PASSWORD=postgres`.
- Bumped Invoker version to `v2.3.10`.

## [2.3.9] - 2026-12-01
### Fixed
- **Cluster Control Broadcast & Task Aliases (`app/worker_gpu.py`):**
  - Restored `@control_command` handler for `force_docker_pull` so `app.control.broadcast("force_docker_pull", ...)` executes cleanly across all invoker workers while keeping `tasks.force_docker_pull` task compatibility.
  - Registered standalone tasks under both `tasks.run_eda` / `run_eda` and `tasks.run_llm_analizer` / `run_llm_analizer`.
  - Restored startup hardware and version metadata registration (`register_startup_metadata`) in Redis upon `@worker_ready`, refreshing physical host capacities while preserving existing operator limits (`max_gpu_percent`, `max_ram`, `max_cpu_cores`, `shm_size_gb`, `pause_state`, `pause_until`).
- **Live Cancellation, Cgroup `/dev/shm` OOM Protection & Exit Code 137 Diagnostics:**
  - Passed an active Redis client into `orchestrator.start_executor(...)` in `executor_runner.py` enabling live task/study cancellation and telemetry snapshots.
  - Sanitized Kubernetes Pod `unique_id` via `sanitize_k8s_name` and capped `/dev/shm` `sizeLimit` to `max(1, int(ram_limit_gib * 0.5))` GiB so shared memory tmpfs never starves container cgroup RAM limits.
  - Detected `OOMKilled` / exit code `137` in `k8s_monitor.py` and `run_training.py`, deleting terminated pods after log capture and raising an explicit `RuntimeError` instead of a misleading missing `results.json` error.
  - Aligned `DEFAULT_TRAIN_IMAGE` to `wisrovi/train_service:worker_executor_v1.0.0`.
- **Redis Connection Reuse & Dynamic Resource URL:**
  - Reused a single Redis client instance across iterations in `pause_monitor_thread` (reconnecting on error), honored `invoker:{ip}:pause` when `pause_state == "active"`, and resolved `redis_url` from `CONTROL_HOST` with default port `23437` in `training_resources.py`.
  - Migrated all direct `redis` client imports across Invoker services, utilities, and CLI helpers to corporate `wredis` (`wredis==1.1.1` / `RedisHashManager`).
- Bumped Invoker version to `v2.3.9`.

## [2.3.8] - 2026-11-16
### Fixed
- **Host Results Extras Isolation:** In `RunTraining`, automatically wipe stale host directories in `extras/` within `results_dir` before starting container trials to avoid residual artifacts from prior studies persisting across runs.
- Bumped Invoker version to `v2.3.8`.

## [2.3.7] - 2026-11-06
### Fixed
- **Kubernetes Pod Lifecycle & Monitoring:**
  - Guaranteed unique pod naming (`{pod_base}-{unique_id}`) preventing HTTP 409 Conflict with terminating pods.
  - Pod log retrieval prior to safe pod deletion on both Succeeded and Failed states for full execution observability.
  - Streamlined container start command eliminating nested shell wrappers and enabling transparent background execution.

### Version Update
- Bumped Invoker version to `v2.3.7`.

## [2.3.6] - 2026-11-03
### Added
- **Simplified Training Configuration Delivery:** Verified that `RunTraining` cleanly serializes and delivers minimal YAML configurations (where `batch` is omitted for AutoBatch and `style`/`task` is preserved) to the Docker executor volume (`config_train.yaml` and `config.json`).
- **Unit Testing:** Added `tests/test_invoker_minimal_config.py` verifying file generation, timeout defaults, and task metadata serialization.

### Version Update
- Bumped Invoker version to `v2.3.6` and `RunTraining` state version to `1.1.3`.

## [2.3.5] - 2026-10-29
### Fixed
- **Physical RAM vs Allocated RAM Disambiguation & SWAP Telemetry:**
  - Fixed an issue where `physical_ram_total` was registering `allocated_ram` (the safe cap of 60% host RAM) instead of the true total physical RAM of the machine.
  - Added detection of true physical RAM (`MemTotal`) and SWAP (`SwapTotal`) from host `/proc/meminfo` or `psutil`.
  - Added `physical_swap_total` field registration in Redis hash `invoker:<worker_host>:resources`.

## [2.3.4] - 2026-10-29
### Added
- **Default Natural Resource Bounds (30% GPU, 6GB RAM, 2 CPU cores, 8GB SHM):**
  - Configured baseline natural limits in `run_training.py` (`MAX_GPU=30`, `WORKER_RAM_MEMORY=6g`, `WORKER_CPU_CORES_AVAILABLE=2.0`, `WORKER_SHM_MEMORY=8g`) ensuring that newly started or unconfigured invokers never consume beyond these boundaries, safeguarding developer desktop responsiveness during active work.

## [2.3.3] - 2026-10-28
### Fixed
- **Host Desktop Freeze & Resource Starvation Prevention:**
  - Enforced idle process priority (`nice -n 19 ionice -c 3`) on the training executor command, guaranteeing that the Linux kernel CFS scheduler immediately yields CPU cycles to interactive developer applications (X11, Wayland, IDEs, browser).
  - Enforced defensive OpenMP, MKL, OpenBLAS, and PyTorch CPU thread caps (`OMP_NUM_THREADS`, `MKL_NUM_THREADS`, `OPENBLAS_NUM_THREADS`, `TORCH_NUM_THREADS <= 4`) to prevent CPU thread explosion and 100% host CPU lockups.
  - Dynamically reserved at least 35-40% of host RAM (minimum 4-6GB) strictly for the host operating system and developer desktop apps, capping executor RAM to at most 60% of total physical RAM to eliminate swap thrashing.
  - Replaced hardcoded 16GB minimum `/dev/shm` tmpfs allocation with bounded size (`max(2Gi, min(8Gi, 35% RAM))`), preventing unswappable kernel memory exhaustion on <= 24GB workstations.
  - Removed `priorityClassName: system-node-critical` from Kubernetes executor Pod manifests to prevent preemption and starvation of interactive host and system processes.

### Version Update
- Bumped Invoker version to `v2.3.3` and `RunTraining` state version to `1.1.2`.

## [2.2.0] - 2026-10-22
### Added
- **Node-Level Drain & Eviction Monitoring:**
  - Added checks in `DockerOrchestrator` and `KubernetesOrchestrator` (`check_docker_cancellation` and `check_k8s_cancellation`) for `invoker:{worker_ip}:cancel_active` and `invoker:{worker_ip}:drain` (with `evict: true`).
  - When an invoker node is marked for draining with eviction by the cluster controller, active executor containers and pods are immediately terminated (`container.kill()`), terminating the training trial in seconds and freeing up GPUs.
  - Added support for `:cancelled` key alongside `:cancel`.
- **Drain Mode Celery Queue Suppression:**
  - Updated `setup_pause_monitor` in `worker_gpu.py` to recognize `"draining"` state and automatically suppress public Celery queue consumers (`gpus_high`, `gpus_medium`, `gpus_low`, `wyolo_gpu_queue`).

### Version Update
- Synchronized Invoker version to `v2.2.0` matching the global `train_service2` ecosystem.

## [2.1.0] - 2026-10-21
### Added
- **Real-Time Task Cancellation & Abort:**
  - Integrated live cancellation listeners in `DockerOrchestrator` and `KubernetesOrchestrator` checking `wyolo:task:{task_id}:cancel`, `study:{study_id}:cancel`, and `task:{task_id}:cancel` in Redis.
  - Aborts running Docker executor containers (`container.kill()`) and cleans up Kubernetes Pods immediately, freeing GPU memory in seconds.
  - Generates `status: "cancelled"` in `results.json` upon operator-triggered abort.
- **Dynamic & Multi-GPU Assignment:**
  - Added `get_optimal_gpu_device` helper that automatically selects the GPU with highest free VRAM via `nvidia-smi` when not explicitly specified, eliminating OOM collisions.
  - Added support for explicit GPU indexing (`gpu_id: "1"`), multi-GPU device list (`device_ids: ["0", "1"]`), and `gpu_id: "all"` for distributed data-parallel (DDP) training.
- **Real Hardware & GPU Telemetry:**
  - Added real GPU utilization reporting via `nvidia-smi` into Redis stats and `telemetry.json` across both Docker and Kubernetes orchestration modes.
  - Integrated Kubernetes Metrics Server API queries (`/apis/metrics.k8s.io/v1beta1/...`) to extract real pod CPU and memory usage in K8s environments.
- **Pre-Flight GPU Health Checks:**
  - Implemented `check_gpu_health()` utilizing `nvidia-smi` to test driver responsiveness and detect hardware PCIe bus / Xid errors before launching training tasks.
  - Integrated automated public queue pause when GPU errors are detected to avoid burning valid queue tasks.
- **Node Heartbeat TTL & Storage Guard:**
  - Added lightweight Redis heartbeat (`invoker:{worker_host}:heartbeat`) with 30-second TTL updated every 10 seconds for real-time node liveness detection.
  - Added continuous disk space guard on `/home/wyolo` and results volumes, pausing public consumers if disk capacity drops below critical thresholds (< 5%).
- **Startup Orphan Container Sweeper:**
  - Added automated cleanup sweeping stale or orphaned `wyolo_executor_*` and `wyolo_eda_runner_*` containers and Pods when the invoker worker boots up.
- **Queue Alignment & Legacy Drain:**
  - Added `wyolo_gpu_queue` to default Celery queue consumers in Docker Compose and dynamic pause monitor to ensure stranded legacy tasks are drained.

### Version Update
- Synchronized Invoker version to `v2.1.0` matching the global `train_service2` ecosystem.

## [1.9.5] - 2026-10-06
### Added
- **Hybrid Orchestration Architecture (`orchestrator.py`):**
  - Dual orchestration engine supporting both standalone Docker environments and native Kubernetes clusters.
  - Automatically detects cluster execution via `ORCHESTRATOR` or in-cluster ServiceAccount token.
  - When in Kubernetes mode, spawns ephemeral Pods pinned to the local node (`nodeName: WORKER_HOSTNAME`) via native REST API, streaming logs in real time.
  - Fully integrated with Dozzle web UI (`http://localhost:8888`), allowing browser-based one-click deletion/stopping of training tasks without terminal access.
  - Refactored `EDA` and `RunTraining` states to use `get_orchestrator()`.

### Version Update
- Bumped invoker version to `v1.9.5`.

## [1.9.4] - 2026-08-25
### Fixed
- **LLM analyzer model:** replaced dead `opencode/deepseek-v4-flash-free` with `opencode/nemotron-3.5-lightning-free` in `training_report_analyzer.py`. Model is now configurable via `LLM_MODEL` env var.

### Version Update
- Bumped invoker version to `v1.9.4`.

## [1.9.3] - 2026-08-25
### Fixed
- **Optuna study naming:** `optuna_search` now resolves the study name from `sweeper.study_name` (falling back to top-level `study_name`, then the dated default). Previously the user-provided name was ignored because it was read from the wrong nesting level, so every run created a new `study_YYYYMMDD_<hash>` study and Optuna lost its cross-run warm-start history.

## [1.9.2] - 2026-08-24
### Fixed
- **Optuna storage DB:** `optuna_search` now connects to the dedicated `optuna_db` instead of the shared `wyoloservice` PostgreSQL database. MLflow's Alembic migrations on the shared DB overwrite the generic `alembic_version` table, causing every `create_study` to fail with "The runtime optuna version 4.8.0 is no longer compatible with the table schema". Aligns the invoker with the manager's existing convention.
- **Gradio launcher DB:** default study-listing URL in `UI/gradio_launcher/db.py` moved to `optuna_db`.
- **EDA path translation:** `/datasets/...` paths are now translated to `/wyolo/control_server/datasets/...` before running `DatasetAnalyzer` inside the temporary executor container (which has no root `/datasets`), fixing `FileNotFoundError` during EDA.

### Version Update
- Bumped invoker version to `v1.9.2`.

## [1.7.5] - 2026-08-03
### Fixed
- Corrected python command list structure inside the docker container call in `EDA` to avoid syntax errors with single quotes.

### Gradio UI Launcher Changes:
#### [v1.1.0] - 2026-08-04
- **Redis Templates Refactor:** Moved shared templates to `invoker:shared_templates` hash in central Redis, and local saved config template to `invoker:<ip>:template_invoker`.
- **Destination Queue Prominence:** Added a prominent, highly styled target queue banner at the top of the UI to display the resolved private worker queue (derived from host's IP/hostname).
- **Execution Mode Clarifications:** Added markdown text explaining the exact functional difference between Simple Training (direct) and Full Pipeline execution modes.
- **Glassmorphic Cockpit Style:** Styled the UI with a beautiful, high-contrast dark theme.
- **Standalone UI deployment:** Added `Dockerfile`, `docker-compose.yaml`, and `Makefile` under the `UI/` folder.

## [1.7.4] - 2026-08-03
### Added
- Implemented Option A (Temporary Container execution) for the `EDA` state dataset analysis.

## [1.7.3] - 2026-08-03
### Changed
- Configured `TrainingReportAnalyzer` to explicitly use `opencode/deepseek-v4-flash-free` LLM model.
- Added diagnostics stdout/stderr logging outputs for OpenCode execution.

## [1.7.2] - 2026-08-03
### Added
- Integrated Dataset Imbalance and Type Detector (`DatasetAnalyzer`) in `EDA` state.
- Integrated OpenCode AI report generation (`TrainingReportAnalyzer`) in `LlmAnalizer` state.
- Added background thread resource utilization telemetry monitoring (CPU, RAM, GPU, current epoch).
- Restructured Gradio UI to include Live Telemetry metrics and Task Status check panel.

## [1.7.1] - 2026-08-03
### Fixed
- Fixed default executor container timeout inconsistency, changing the container wait timeout from 1 hour to 12 hours (43200 seconds) and adding the `executor_timeout_seconds` configuration option in config.yaml.

## [1.1.0] - 2026-05-27
### Added
- Robust Samba (CIFS) mounting logic with auto-retry.
- Improved Docker resource cleaning after trial failure.
- New marketing landing page.
