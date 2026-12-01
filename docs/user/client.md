# Command-Line Client & Execution Guide

The `cluster-run` CLI is the central tool for submitting and monitoring computing jobs on Cluster-CI. This guide details how to install the client and how to use it.

---

## 1. Client Installation

### Prerequisites
Before running the installer, ensure you have:
*   A local Git repository hosting your project.
*   **Python 3.10+** installed locally.
*   **GitHub CLI (`gh`)** installed and authenticated (`gh auth login`).
*   **Astral `uv`** package manager installed (the installer will attempt to fetch it automatically if missing).

### Installation Command
Open your terminal at the root of your local repository and run:

=== "Linux / macOS"
    ```bash
    curl -sSL https://raw.githubusercontent.com/UNIL-DESI/cluster-ci/main/install.sh | bash
    ```

=== "Windows"
    Windows users must run the installation command inside a **Git Bash** terminal:
    ```bash
    curl -sSL https://raw.githubusercontent.com/UNIL-DESI/cluster-ci/main/install.sh | bash
    ```

### What the Installation Script Does
1.  **Validation**: Verifies your local Git repository and detects a working Python interpreter.
2.  **Dependencies Setup**: Ensures `gh` and `uv` are available.
3.  **Workflow Injection**: Injects `.github/workflows/cluster-ci.yml` for remote execution.
4.  **Repository Settings**: Creates the [`.cluster-ci` configuration file](configuration.md) and updates `AGENTS.md` with Cluster-CI instructions.
5.  **Pre-flight Scanner Hook**: Installs a Git pre-commit hook that validates your `pyproject.toml` before each commit.
6.  **CLI Installation**:
    - Installs both `cluster-run` and `cluster-update` to `$HOME/.local/bin/`.
    - **Windows**: Creates `cluster-run.cmd` and `cluster-update.cmd` so you can invoke them directly from PowerShell or CMD.
    - Appends the binary path to your shell configuration (`.bashrc` / `.zshrc`) or Windows environment variables.

*After installing, restart your terminal or run `source ~/.bashrc` (or equivalent) to reload your PATH.*

---

## 2. Two Execution Modes: Interactive CLI vs. Disconnected Background Runs

Researchers can launch cluster workloads using two primary execution modes depending on task duration and workflow needs:

### Mode 1: Interactive CLI Execution (`cluster-run` & `cluster-run --resilient`)
The standard workflow for iterative development, prototyping, and long-running monitored runs:

```bash
# Standard mode (Ctrl+C or terminal close cancels the run and frees cluster resources)
cluster-run

# Resilient mode (job survives Ctrl+C, terminal close, or PC shutdown; resume from any PC without VPN)
cluster-run --resilient
```

*   **Shadow Commits**: Packages all modified and untracked files into a temporary shadow commit without touching your local branch or Git history.
*   **Real-Time Log Streaming (No VPN Required)**: Streams stdout/stderr from worker containers directly to your terminal over the multi-PC `ppng.io` live log tunnel (`log_stream_relay.py`).
*   **Opt-In Resilience (`--resilient`)**:
    *   **Default (no flag)**: Pressing `Ctrl+C` or closing your terminal cleanly stops the remote job and frees resources (ideal for quick tests and debugging).
    *   **With `--resilient`**: Closing your terminal, pressing `Ctrl+C`, or shutting down your PC **detaches safely without stopping the cluster job** (supported in both GitOps and `--local` modes). You can resume live logs from **any PC (no VPN required)** with `cluster-run attach` (or `cluster-run resume`), and inspect or stop jobs interactively via `cluster-run jobs` or `cluster-run cancel`.
*   **Automatic Result Synchronization**: Automatically pulls back updated metrics (`metrics:`), evaluation plots (`plots:`), and lock files directly into your workspace every 10 seconds and upon completion.

### Mode 2: Disconnected Background Execution via Git Tag / Commits
Ideal for reproducible, committed pipelines and long-running trainings that take several hours or days:

```bash
# Push commit and trigger tag on current branch
git push origin <branch>
git tag -f cluster-run && git push -f origin cluster-run

# Or skip invalidating unchanged stages for code-only modifications
git tag -f cluster-run-skip-code && git push -f origin cluster-run-skip-code
```

*   **Fire-and-Forget**: Once the tag is pushed to GitHub, you can safely disconnect your computer, close the terminal, or shut down your machine. Computation continues uninterrupted on the cluster workers.
*   **Real-Time Live Logs Without VPN**: Commit/tag runs expose the exact same multi-PC `ppng.io` live log relay as `cluster-run --resilient` (including automatic Headnode relay handoff if the GHA workflow times out or is replaced). Watch live logs anytime from **any PC without VPN**:
    ```bash
    # Interactive job manager (select [a N] to watch live logs, [s N] to sync, Ctrl+C to detach safely)
    cluster-run jobs

    # Or attach directly to the active commit/tag run (auto-detects run & real branch)
    cluster-run attach
    cluster-run view [run_id]
    ```
*   **Web Dashboard Monitoring**: Track execution progress, stage DAG status, worker GPU/RAM utilization, and real-time logs via the **[Web Dashboard](http://130.223.73.209:5000/)** (accessible via UNIL campus network or VPN).
*   **Result Retrieval**: Live `cluster-run attach` automatically pulls updated metrics, plots, and `dvc.lock` from the real branch every 10 s and on completion. You can also synchronize manually anytime with:
    ```bash
    git pull --rebase origin <branch>
    # Or via CLI (resolves the real commit branch automatically):
    cluster-run sync [run_id]
    ```

---

## 3. How `cluster-run` Works

When you run `cluster-run`, the CLI:

1.  **Packages your code** — Creates a temporary "shadow commit" containing all your modified and untracked files, without touching your local branch or Git history.
2.  **Pushes to GitHub** — The shadow commit is pushed to a remote branch (`cluster-draft/<username>`), triggering the CI pipeline.
3.  **Streams logs** — You see real-time output from the cluster worker directly in your terminal.
4.  **Pulls results** — When the job completes, metrics and plots are automatically synced back to your local workspace.

Your local working tree and branch status remain **completely untouched** throughout this process.

---

## 4. Real-Time Log Streaming & Multi-Machine Multiplexing

Cluster-CI streams logs from the executing container back to your terminal in real-time, including across multiple PCs without VPN.

*   **Primary live channel (GitOps / no VPN — both shadow & commit/tag runs)**: Multi-PC live streaming over `ppng.io` powered by `src/runner/log_stream_relay.py` (control channel `cluster-ci-ctl-<sha>` negotiating dedicated per-client session streams `cluster-ci-log-<sha>-<sid>` with exact byte-offset heartbeats `♥ <offset>`, plus automatic backward-compatible fallback on `cluster-ci-log-<sha>`). Works identically for `cluster-run`, `cluster-run --resilient`, and normal Git commit/tag runs (`git tag -f cluster-run`), and seamlessly hands off to a Headnode-hosted relay if GHA reaches its timeout or a non-draft workflow is replaced. GitHub Actions only exposes logs *after* a job finishes, so `gh run view --log` is used exclusively for archived completed runs (`cluster-run view <completed_id>`), never for live streaming.
*   **Channel Security & Privacy Note**: On private GitHub repositories, the 160-bit commit SHA (`headSha`) is accessible only to authenticated repository collaborators and `ppng.io` acts purely as an ephemeral in-memory pipe (zero server-side log storage). On public repositories, GitHub Actions logs are already public upon completion. For confidential or sensitive datasets/logs, always use `cluster-run --local`, which strictly forbids GitHub and `ppng.io` traffic.
*   **Direct Headnode channel (`--local` / UNIL LAN)**: Queries `GET /job_logs/{job_id}?offset=` directly on the Headnode (strictly zero external upload or `ppng.io` traffic in `--local` mode).
*   **Progress bars**: `tqdm` progress bars update in-place without generating log spam.
*   **Multi-machine multiplexing (`[node@machine]`)**: Delivered in `feat/v3` (`format_multi_machine_log_line` in `src/cluster/cluster_run.py` and `src/scheduler/submit_job.py`), logs emitted across concurrent nodes are dynamically tagged with `[<stage>@<worker>]`:
    ```text
    [prepare_data@HEC45801] Loading raw features...
    [train_variant@HEC45803] Epoch 1/10 - loss: 0.421
    [evaluate@HEC45801] Test accuracy: 0.942
    ```
*   **Resilient endpoint fallback**: Local/Headnode log polling requests query `GET /job_logs/{job_id}` in priority. If the route returns HTTP 404, the client automatically displays a warning and falls back to `GET /api/jobs/{job_id}/logs`:
    ```text
    ⚠️ Avertissement : Route /job_logs/<job_id> introuvable (HTTP 404), bascule de repli vers /api/jobs/<job_id>/logs.
    ```

---

## 5. Command Reference & CLI Syntax

The `cluster-run` CLI accepts the following arguments according to its command-line specification:

```text
cluster-run [command] [run_id] [--resilient] [--local] [--job-id ID] [--branch BRANCH] [--priority {high,normal,low,extra_low}] [--skip-code-invalidation]
```

| Argument / Flag | Type / Values | Description |
| :--- | :--- | :--- |
| `command` | `jobs`, `attach`, `resume`, `cancel`, `queue`, `list`, `view`, `sync` *(optional)* | Action to perform. If omitted, triggers a new execution run. |
| `run_id` | `string` *(optional)* | Target GitHub Actions run ID or Headnode job ID (full UUID or short prefix) for `attach`/`resume`, `view`, or `cancel`. |
| `--resilient` | flag | Opt-in resilient mode: keeps the cluster job running if `Ctrl+C` is pressed, the terminal closes, or the PC shuts down. Resume from any PC with `cluster-run attach` (no VPN required) and manage/cancel via `cluster-run jobs` or `cluster-run cancel`. Works in both GitOps and `--local` modes. |
| `--job-id ID` | `string` *(optional)* | Explicit Headnode job ID (full UUID or prefix) for `cancel` or `attach`, working across any branch (`main`, `cluster-draft/*`, `--local`). |
| `--branch BRANCH` | `string` *(optional)* | Branch override (e.g. `main`) when resolving a job in `cancel`, `attach`, or `sync`. |
| `--local` | flag | Submit local workspace directly on Headnode without pushing to GitHub or creating shadow commits (never uses GitHub or `ppng.io`). |
| `--priority {high,normal,low,extra_low}` | `high`, `normal`, `low`, `extra_low` | Overrides the scheduling priority of the run (default: `normal`). Injects `[priority=<val>]` in the shadow commit. |
| `--skip-code-invalidation`<br>*(alias `--skip-code`)* | flag | Realigns `dvc.lock` for code-only modifications without recomputing stages if data inputs are unchanged. |

### `cluster-run` & `cluster-run --resilient`
Triggers a shadow run of your workspace via GitHub Actions.
```bash
# Default: Ctrl+C / terminal close stops the run and frees cluster resources
cluster-run

# Resilient: job survives Ctrl+C, terminal close, and PC shutdown
cluster-run --resilient
```
*   Performs pre-flight checks, packages the shadow commit (`[resilient]` tag when `--resilient` is enabled), and pushes to the cluster draft branch.
*   Streams logs in real-time over the multi-PC `ppng.io` tunnel (no VPN required).
*   Automatically pulls back updated metrics and plots on completion.
*   If an active `[resilient]` run by your user is already running for this repository, interactive `cluster-run` prompts you to attach (`[a]`, default), launch a new run (`[n]`), or cancel it (`[c]`) instead of silently overwriting it.

### `cluster-run jobs` (Interactive Job Management Menu)
Inspect active and recent jobs, watch live logs, sync results, or cancel runs interactively — works both **without VPN** (GitOps: `[resilient]`, `[commit/tag]`, and `shadow` runs) and **on UNIL LAN / `--local`** (`cluster-run --local jobs`).
```bash
cluster-run jobs
cluster-run --local jobs
```
*   Displays a numbered table of active (`🟢 in_progress` / `🟡 queued`) and recent runs, tagging `[resilient]`, `[commit/tag]` (normal Git tag / `workflow_dispatch`), and `shadow` runs clearly.
*   Interactive menu actions: `[a N]` watch live logs / attach (`Ctrl+C` returns to the menu without stopping the job), `[k N]` kill/cancel with confirmation (works off VPN for shadow/resilient runs; on non-draft commit/tag branches off VPN, cancelling GHA detaches monitoring while preserving the worker job), `[s N]` sync metrics/plots from the resolved branch (real branch for `[commit/tag]`, `cluster-draft/<user>` for shadow runs), `[r]` refresh, `[q]` quit.
*   In non-interactive terminals (scripts/agents), prints the formatted table and exits immediately.

### `cluster-run attach` / `cluster-run resume`
Re-attach to an active run from **the same PC or another PC (no VPN required)** to stream live logs and auto-sync results upon completion — works for **both** `cluster-run --resilient` runs **and** normal Git commit/tag runs (`git tag -f cluster-run`).
```bash
# Auto-detect the active run for this repository (no VPN required)
cluster-run attach
cluster-run resume

# Attach to a specific GHA run ID (no VPN) or Headnode job ID (VPN / --local)
cluster-run attach 46231141007
cluster-run attach 82b9aa7b
cluster-run --local attach
```
*   **Multi-PC Live Logs Without VPN**: Uses the `ppng.io` control channel (`cluster-ci-ctl-<sha>`) to spin up a dedicated live stream with accumulated log history + real-time tail (multiple PCs can even watch the same run simultaneously). If the GHA workflow already exited after handing off the live relay to the Headnode (`[CLUSTER-CI] GHA_DETACHED_CONTINUING_ON_CLUSTER`), `attach` / `view` automatically detects the active Headnode relay and resumes live streaming.
*   **Automatic Real-Branch Sync**: Automatically resolves the real branch (e.g. `main`, `feature/...`) for `[commit/tag]` runs and `cluster-draft/<user>` for shadow runs when syncing metrics/plots.
*   **Safe Detach**: Pressing `Ctrl+C` inside `attach`/`resume` simply detaches the local terminal; it **never** stops or interrupts the job executing on the cluster.

### `cluster-run --priority {high,normal,low,extra_low}`
Defines the queue priority level for the entire run.
```bash
cluster-run --priority high
cluster-run --priority extra_low
```
*   **`high`**: Highest queue rank; can preempt running `extra_low` (first) and `low` jobs if no worker is free.
*   **`normal`** *(default)*: Standard queue rank; can preempt running `extra_low` jobs only.
*   **`low`**: Lower queue rank; preemptible by any `high` job if no other worker is free (immune after 5 preemptions).
*   **`extra_low`**: Lowest queue rank (always runs after `high`, `normal`, and `low`); always preemptible by any `normal` or `high` job — ideal for very long, resilient workloads with periodic checkpoints.

### `cluster-run --skip-code-invalidation` (or `--skip-code`)
Allows code modifications (comments, docstrings, non-algorithmic edits) without triggering full DAG recomputation when data dependencies are identical.
```bash
cluster-run --skip-code-invalidation
```
*   Pushes the `cluster-run-skip-code` Git tag and sets `SKIP_CODE_INVALIDATION=1`.
*   Forces DVC to accept existing cached outputs without invalidating dependent stages.

### `cluster-run --local` (Direct Headnode Execution for Sensitive Data)
Triggers a direct local run on the Headnode without pushing to GitHub or creating shadow commits.
```bash
cluster-run --local
```
*   Ingests current directory directly from the Headnode local filesystem (`130.223.73.209`).
*   Performs fail-fast validation (`HTTP 400`) before job placement.
*   Runs inside isolated Docker container with real-time local log streaming and direct metrics sync.
*   **Zero GitHub Upload**: Ideal for sensitive, confidential, or IP-restricted datasets.
*   For setup and access requirements, see the **[Sensitive Data & Local Execution Guide](sensitive_data.md)**.

### `cluster-run queue`
Inspect live cluster workers, active allocations, and the ordered pending queue directly from the Headnode (works from any directory and in `--local` mode).
```bash
cluster-run queue
```
*   Displays each worker's GPU/RAM status and currently running job/holder, followed by all pending jobs with their short `job_id` prefix and priority.

### `cluster-run list`
List recent runs.
```bash
cluster-run list
```
*   Displays the run ID, status (Completed, In-Progress, Queued), priority, and completion time.

### `cluster-run view`
View logs for a run.
```bash
cluster-run view [run_id]
```
*   If `run_id` is omitted, it targets your last triggered run.

### `cluster-run cancel`
Terminate a running or pending job on the cluster across any branch (`cluster-draft/*`, `main`, `--local`).
```bash
cluster-run cancel [run_id]
cluster-run cancel --job-id 82b9aa7b   # or simply: cluster-run cancel 82b9aa7b
cluster-run cancel --branch main
```
*   Accepts a GitHub Actions `run_id` **or** a Headnode `job_id` (full UUID or short hex prefix from `cluster-run queue`).
*   Automatically resolves `HEADNODE_URL` and `CLUSTER_TOKEN` from environment variables, the current `.env`, `~/.cluster-ci/.env`, or the installed `cluster-ci` `.env`, sends `POST /api/jobs/{id}/stop`, and cancels any matching GHA run.

### `cluster-run sync`
Manually synchronize remote results.
```bash
cluster-run sync
```
*   Fetches the latest metrics, plots, and `dvc.lock` from the remote branch and applies them to your local directory.
*   Useful if log streaming was interrupted or if you want to pull results from an older run.

### Graceful Interruption (`Ctrl+C`) vs. Resilient Detach (`--resilient`)
*   **Default (`cluster-run` / `cluster-run --local`)**: Pressing `Ctrl+C` sends an interrupt signal (`SIGINT`). The client immediately stops the remote job (`POST /api/jobs/{id}/stop` and/or `gh run cancel`), syncs any partial results, clears `.cluster-ci-run.json`, and exits with code `130`.
*   **Resilient (`cluster-run --resilient` / `cluster-run --local --resilient`)**: Pressing `Ctrl+C`, closing the terminal, or shutting down your PC **detaches cleanly (exit code `0`) without cancelling the cluster job**. Use `cluster-run attach` from any PC to resume live logs, or `cluster-run jobs` / `cluster-run cancel` to stop it manually.

---

## 6. Safety Features

### Orphaned Run Recovery
If your terminal crashes or you force-kill a **standard** (non-resilient) `cluster-run`, the next time you run `cluster-run`, the CLI detects the dead PID in `.cluster-ci-run.json` and automatically sends a termination request, freeing cluster resources. Runs launched with **`--resilient`** are explicitly exempt from orphan cancellation: if a resilient run finishes while your PC is offline, the next `cluster-run` automatically syncs its completed results and cleans up the state file.

### Line-Ending Protection
When sharing code between Windows and Linux, line-ending differences can corrupt binary files (models, images). The `cluster-run` CLI automatically configures `.gitattributes` to prevent this:
```text
*.pt binary
*.pkl binary
*.png binary
*.csv text eol=lf
*.yaml text eol=lf
```

### Pre-commit Validation
The installation injects a Git pre-commit hook that validates your `pyproject.toml` before each commit:

*   **Python version**: Ensures `requires-python` accepts Python 3.12 (the cluster's runtime version).
*   **PyTorch pinning**: Blocks strict version pins (`torch==2.1.2`) that conflict with the cluster's pre-installed CUDA-optimized PyTorch. Use `torch>=2.0` or leave unpinned.
*   **ARM64 compatibility**: Simulates dependency resolution for the cluster's ARM64 architecture to catch build failures early.

