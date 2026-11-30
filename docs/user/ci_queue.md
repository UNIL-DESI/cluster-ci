# CI Pipeline & Queue Scheduling Guide

When you run `cluster-run`, your job enters a queue and is automatically assigned to available GPU and CPU workers. This guide explains how jobs and DAG stages are scheduled, how multi-machine fairness is enforced, and what hardware admission rules apply.

---

## 1. Job Lifecycle

When you trigger a run using `cluster-run`, your job proceeds through the following lifecycle:

1.  **Submission**: Your code is pushed to GitHub, which notifies the headnode orchestrator.
2.  **Queue & Graph Analysis**: 
    * In classic mode, the job enters a FIFO queue.
    * In parallel mode (`PARALLEL_STAGES=true`), the scheduler analyzes `dvc.yaml` and Git history to determine ready vs skipped nodes.
3.  **Scheduling**: Every 5 seconds, the scheduler evaluates pending jobs/nodes against active worker capacities.
4.  **Execution**: Assigned workers boot execution containers, mount repository worktrees, pull required dependencies, and run either the full pipeline (`dvc repro`) or targeted stages (`dvc repro -s <node>`).
5.  **Results & Sync**: Metrics, plots, and `dvc.lock` updates are committed back to your branch, and heavy artifacts remain cached across workers.

---

## 2. Resource Admission Rules

Each worker node automatically reports its hardware telemetry to the headnode upon startup (CPU cores, RAM, VRAM per GPU, unified memory flag, architecture, and free disk space).

When scheduling a job or individual stage, the scheduler compares requested resources against worker specifications:

| Worker Architecture | Memory Admission Rule | GPU Allocation |
| :--- | :--- | :--- |
| **Unified Memory**<br>*(e.g. Grace Blackwell GB10, 128 GB)* | `ram_gb + vram_gb <= total_ram_gb - 8.0 GB`<br>*(Shared pool minus 8 GB OS reserve)* | Native unified GPU access |
| **Discrete GPU & RAM**<br>*(e.g. isipol09, 2× RTX 3090)* | `ram_gb <= available_ram_gb - 8.0 GB`<br>**and** `vram_gb <= sum(available_vram[gpu_ids])` | Specific GPUs isolated via `CUDA_VISIBLE_DEVICES` |
| **All Workers** | `cpus <= available_cpus`<br>`storage_gb <= available_disk_gb`<br>Docker image matches worker architecture | — |

<!-- v3: check against implementation: environment variables CUDA_VISIBLE_DEVICES and exact OS headroom formula -->

### Default Resource Allocation
If resources are not explicitly specified in `meta.cluster` or `.cluster-ci`:
* **RAM**: Defaults to **10 GB** (workers reserve 8 GB for OS operations).
* **VRAM**: Defaults to **0 GB** (runs on CPU or GPU nodes).
* **CPU**: Defaults to **4 cores**.
* **Storage**: Defaults to **0 GB** (no disk enforcement).

---

## 3. Scheduling Models: Classic vs Parallel DAG

Cluster-CI supports two scheduling modes depending on the `PARALLEL_STAGES` configuration in `.cluster-ci`:

### A. Classic Mode (`PARALLEL_STAGES=false` or omitted)
* **Single-Worker Assignment**: One job occupies at most one machine.
* **Sequential Repro**: The assigned worker runs `dvc repro` from start to finish.
* **Queue Discipline**: Governed by the unified multi-level scheduling order (priority, fair-share, and FIFO) with branch exclusivity.

### B. Parallel DAG Mode (`PARALLEL_STAGES=true`)
* **Multi-Worker Scaling**: A single job can scale across multiple machines (up to 8 workers) to run independent DAG branches concurrently.
* **Granular Stage Scheduling**: Stages are assigned individually as soon as their parents complete.
* **See the [Parallel DAG Execution Guide](parallel_execution.md) for architecture details.**

---

## 4. Unified 6-Level Scheduling Order

Cluster-CI evaluates all pending and ready execution nodes using a deterministic, 6-level hierarchical sort key (`src/scheduler/scheduling_order.py`):

1. **Executable Status**: `ready` nodes (status rank `0`) are evaluated before unready `pending` nodes (status rank `1`).
2. **Job Priority Level**: `high` priority (rank `0`) > `normal` priority (rank `1`) > `low` priority (rank `2`) > `extra_low` priority (rank `3`).
3. **User Machine Fairness**: A researcher currently holding **0 active physical machines** is prioritized over a researcher already occupying $\ge 1$ machines (`jobs.username` machine count).
4. **FIFO Arrival Order**: Older submissions are scheduled first based on submission timestamp (`jobs.created_at ASC`).
5. **Warm Container Affinity & DAG Depth**:
    * `direct_child` AND `same_image` (rank `0` — optimal warm cache and execution flow).
    * `same_image` (rank `1` — avoids container recreation and image switching).
    * `direct_child` (rank `2` — execution continuity).
    * Topological DAG depth priority (`-priority`).
6. **Tie-Breaker**: Lexicographical node name (`node_name ASC`).

---

## 5. Multi-Machine Fair-Share & Preemption Engine

In parallel mode, Cluster-CI enforces an equitable resource-sharing algorithm across researchers.

### Home Worker (Guaranteed Machine)
* When a parallel job starts, the scheduler assigns it a **Home Worker** (primary machine) in FIFO arrival order.
* **Strict Invariant**: The home worker is **never revoked** while the job has active or pending work.
* If all current stages are blocked waiting for inputs, the home worker waits (`action: "wait"`) and keeps its container ready.

### Additional Workers (Opportunistic Bursting)
* If additional workers are idle and a job has multiple ready stages in its DAG, the job can acquire extra workers.
* Up to 8 workers can execute stages for the same job simultaneously.

### Fair-Share Rebalancing at Node Boundaries
To prevent one large pipeline from monopolizing the entire cluster, machines are dynamically rebalanced at stage completion boundaries:

```mermaid
flowchart TD
    A["Stage finishes on Additional Worker"] --> B["Commit & Push stage outputs"]
    B --> C{"Competing job needs a worker?"}
    C -->|"No"| D["Pick next ready stage of current job"]
    C -->|"Yes"| E{"Anti-Ping-Pong Check (Rule A1):<br/>machines(competitor) + 1 < machines(current)<br/>AND no idle worker available?"}
    E -->|"Yes"| F["Yield Worker to competitor<br/>(action: 'yield')"]
    E -->|"No"| D
```

1. **Anti-Ping-Pong Rule (Rule A1)**:
   An additional worker is yielded to a competing job only if:
   * The competitor has an admissible ready node;
   * `machines(competitor) + 1 < machines(current)` (i.e. `machines(competitor) < machines(current) - 1`);
   * No other idle worker in the cluster can accommodate the competitor.
   
   *Example*: If Job A holds 2 machines and Job B holds 1 machine, Job A does **not** yield (because 1 + 1 is not < 2). If Job A holds 2 machines and Job B holds 0 machines, Job A yields its additional machine to Job B.

2. **Classic Job Priority (Rule A2)**:
   A classic sequential job waiting in the queue counts as a competitor with 0 machines requesting 1 machine. Additional workers from parallel jobs are yielded to classic jobs at stage boundaries.

3. **No Ready Node Behavior (Rule A3)**:
   * **Home Worker**: If no node is ready, it waits (`action: "wait"`).
   * **Additional Worker**: If no node is ready, it yields immediately (`action: "yield"`), ensuring no idle workers are hoarded.

### Targeted Priority Preemption Engine (`high`, `normal`, `low`, `extra_low`)
To guarantee fast turnaround for interactive and urgent experiments while still filling idle GPU time with long checkpointed runs, Cluster-CI implements a 4-level priority and targeted preemption engine (`src/scheduler/scheduler_loop.py`):

| Priority | Queue Rank | Default Runtime Limit | Can Preempt | Can Be Preempted By | Ideal Use Case |
| :--- | :---: | :---: | :--- | :--- | :--- |
| **`high`** | `0` | `24 h` *(max 24 h)* | `extra_low` (first), `low` | *(Immune)* | Urgent deadlines, short validation runs. |
| **`normal`** *(default)* | `1` | `24 h` *(max 24 h)* | `extra_low` only | *(Immune)* | Standard research pipelines and iterative development. |
| **`low`** | `2` | `48 h` *(max 48 h)* | *(None)* | Any `high` job *(when no other worker is free; immune after 5 preemptions)* | Overnight sweeps and secondary experiments. |
| **`extra_low`** | `3` | **Unlimited** *(optional explicit cap)* | *(None)* | Any `normal` or `high` job *(when no other worker is free; always preemptible)* | Very long, resilient background jobs with regular checkpoints (`persist: true`). |

* **Trigger Condition**: A `high` or `normal` priority node is in `ready` state (or classic `pending`), and **no other eligible worker machine has available capacity** to run it without preemption.
* **Target Victim Selection**:
    1. **Priority Matrix**: `high` requesters evict running `extra_low` stages first and `low` stages second; `normal` requesters evict running `extra_low` stages only (`low`, `normal`, and `high` remain completely immune to `normal` jobs).
    2. **Same-User & Cross-User Scope + Anti-Starvation**:
        * Any distinct higher-priority job (`job_id` different — a job never preempts itself) may preempt eligible lower-priority victims, **including jobs owned by the same researcher**.
        * For `low` victims: anti-starvation immunity once $N_{\text{preempt}} \ge 5$.
        * For `extra_low` victims: **no preemption cap**, making `extra_low` ideal for multi-day checkpointed workloads that yield cleanly whenever higher-priority work arrives.
    3. **Minimizing Lost Compute**: Within the same victim priority level, the scheduler picks the most recently started job (`started_at DESC`), preserving long-running computation.
    4. **Hardware Admissibility**: The physical machine released by the victim must satisfy the hardware requirements of the requesting node.
* **Graceful Eviction & Checkpoint Preservation Protocol**:
    1. The scheduler invokes `POST /api/worker/preempt_runner/<runner_id>`.
    2. The worker agent sends `SIGTERM` (`docker stop -t 25` inside a **35-second graceful termination window**) so training scripts can flush their latest checkpoint (`src/scheduler/worker_agent.py`, `src/runner/branch_executor.py`), followed by `SIGKILL` if still unresponsive.
    3. **Cross-Worker Checkpoint Handoff (`persist: true`)**:
        * In `--local` mode, all declared stage outputs are archived and uploaded to the Headnode (`_local_results/<job_id>`).
        * In GitOps mode, any stage outputs declared with `persist: true` in `dvc.yaml` are archived and uploaded to the token-protected Headnode LAN (`_preempt_checkpoints/<job_id>`, never pushed to GitHub or DVC remote), automatically restored when the stage resumes (even on another worker), and purged upon job completion.
    4. The preempted stage is immediately and transparently requeued to `ready` status with `preempt_count += 1`, `preempted_by = "<job_id>:<node_name>"`, and timestamp `preempted_at`.
    5. **Zero Penalty & Timer Reset Guarantee**: Preemption is not an error; it incurs no failure status, leaves `retry_count` and `attempt` intact, **pauses the runtime watchdog while waiting in queue**, and **resets the runtime timer when execution resumes**.

---

## 6. Worker Selection & Data Locality

When multiple eligible workers can execute a ready stage, the scheduler selects the worker with highest priority:
1. **Continuation Priority**: Prefers assigning a child stage to the worker that just finished its parent (reusing the warm container and local cache).
2. **Data Locality Score**: Ranks workers based on existing local DVC cached files (`dep_paths`).
3. **Cluster Topology Penalty**: Applies a slight penalty (-1) to the headnode to reserve it for scheduling and lightweight management.

---

## 7. Runtime Limits & Auto-Cancellation

### Timeout Watchdog (Priority-Aware & Preemption-Resetting)
`MAX_RUNTIME_HOURS` in `.cluster-ci` is **optional** (omit it by default so priority-based defaults apply):
* **`high` / `normal`**: defaults to **24 h** (explicit `MAX_RUNTIME_HOURS` allowed up to `24`).
* **`low`**: defaults to **48 h** (explicit `MAX_RUNTIME_HOURS` allowed up to `48`).
* **`extra_low`**: **unlimited by default** (explicit `MAX_RUNTIME_HOURS` is respected if set, with no upper ceiling; `unlimited` / `none` / `0` also disable the cap).
* **Preemption Pause & Reset**: Time spent waiting in the queue after preemption is never billed against `MAX_RUNTIME_HOURS`, and the watchdog clock resets automatically when the preempted job/stage resumes.
* **Unlimited GitOps Past GitHub Actions Runner Timeout**: For long `low` (>24 h) and unlimited `extra_low` GitOps jobs, `.github/workflows/cluster-ci.yml` uses `timeout-minutes: 7200` (5 days), and 5 minutes before any GHA timeout (including on legacy 24 h workflow files) `submit_job.py` automatically hands off the live `ppng.io` log relay to the Headnode and detaches GHA cleanly so the cluster job runs indefinitely without interruption.

### Dashboard Cancellation
You can cancel an active job from the [Dashboard](dashboard.md) by clicking **Stop**. All assigned workers release their containers and reclaim GPU memory within seconds.

### Auto-Cancellation on New Submissions
Cluster-CI prevents resource waste by automatically canceling superseded runs (`src/headnode/headnode_service.py:914-975`):

* **Draft Branches (`cluster-draft/*`)**: Enforces **cross-repository single-run semantics** per researcher. Pushing a new draft commit automatically cancels any older active executions (pending, assigned, running) owned by that user across all repositories.
* **Local Drafts (`local-draft/*`)**: Automatically cancels older active local runs owned by the same user.
* **Standard Branches (`main`, `feature/*`)**: Pushing a new commit cancels older **pending** jobs on the same `(repo, branch)` pair. Running jobs are allowed to complete undisturbed.

