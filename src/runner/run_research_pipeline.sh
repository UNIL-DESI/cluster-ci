#!/bin/bash
set -e

# Preserve the worker's local-mode selection across installation env files.
readonly CLUSTER_CI_SUBMITTED_LOCAL="${IS_LOCAL:-0}"
if [ "$CLUSTER_CI_SUBMITTED_LOCAL" = "1" ] && [ "$CLUSTER_CI_MODE" != "executor" ]; then
    echo "Local jobs require executor mode; submit them with cluster-run --local." >&2
    exit 1
fi

if [ "$#" -lt 2 ]; then
    echo "Usage: $0 <owner/repo> <branch_name>"
    echo "Example: $0 hjamet/llm-as-recommender main"
    exit 1
fi

CLI_TARGET_REPO=$1
CLI_TARGET_BRANCH=$2
CLI_GH_TOKEN="${3:-$GH_TOKEN}"

# Log utilities defined early to support logs during early setup/delegation steps.
function log_info() {
    echo -e "[$(date +'%Y-%m-%d %H:%M:%S')] ℹ️  $1"
}

function log_warn() {
    echo -e "[$(date +'%Y-%m-%d %H:%M:%S')] ⚠️  $1"
}

function log_success() {
    echo -e "[$(date +'%Y-%m-%d %H:%M:%S')] ✅ $1"
}

function log_error() {
    echo -e "[$(date +'%Y-%m-%d %H:%M:%S')] ❌ $1"
}

# Capture the caller's commit hash and workspace directory before changing directory
if [ -z "$CALLER_COMMIT_SHA" ]; then
    if [ -n "$GITHUB_SHA" ]; then
        CALLER_COMMIT_SHA="$GITHUB_SHA"
    elif git rev-parse HEAD &>/dev/null; then
        CALLER_COMMIT_SHA=$(git rev-parse HEAD)
    fi
fi
export CALLER_COMMIT_SHA

CALLER_WORKSPACE_DIR="${GITHUB_WORKSPACE:-$(pwd)}"
export CALLER_WORKSPACE_DIR

if { [ "$CLI_TARGET_BRANCH" = "cluster-run" ] || [ "$CLI_TARGET_BRANCH" = "cluster-run-skip-code" ]; } && [ "$CLUSTER_CI_SUBMITTED_LOCAL" != "1" ]; then
    if [ "$CLI_TARGET_BRANCH" = "cluster-run-skip-code" ]; then
        log_info "Detected trigger tag cluster-run-skip-code. Enabling SKIP_CODE_INVALIDATION=1."
        export SKIP_CODE_INVALIDATION=1
    fi
    log_info "Detecting origin branch for tag cluster-run..."
    git fetch origin "+refs/heads/*:refs/remotes/origin/*" --quiet || true
    
    # 1. First priority: Real branches containing this commit (main, master, feature/..., dev)
    REAL_BRANCH=$(git branch -r --contains HEAD 2>/dev/null | grep -v 'origin/HEAD' | grep -v 'origin/cluster-run' | grep -v 'origin/cluster-draft/' | head -n 1 | sed -e 's/^[[:space:]]*origin\///' | xargs)
    
    if [ -n "$REAL_BRANCH" ]; then
        log_info "Resolved real target branch: $REAL_BRANCH"
        CLI_TARGET_BRANCH="$REAL_BRANCH"
    else
        # 2. Second priority: If only present on a draft branch (shadow run via CLI cluster-run)
        DRAFT_BRANCH=$(git branch -r --contains HEAD 2>/dev/null | grep -o 'origin/cluster-draft/[^ ]*' | head -n 1 | sed 's|origin/||')
        if [ -n "$DRAFT_BRANCH" ]; then
            log_info "Resolved draft branch: $DRAFT_BRANCH"
            CLI_TARGET_BRANCH="$DRAFT_BRANCH"
        else
            log_info "Fallback branch: main"
            CLI_TARGET_BRANCH="main"
        fi
    fi
fi

# Detect commit message tag [skip-code-invalidation]
if git log -1 --format=%B 2>/dev/null | grep -q "\[skip-code-invalidation\]"; then
    log_info "Detected [skip-code-invalidation] in commit message. Enabling SKIP_CODE_INVALIDATION=1."
    export SKIP_CODE_INVALIDATION=1
fi

# Detect commit message tag [priority=<level>] injected by `cluster-run --priority`
COMMIT_PRIORITY=$(git log -1 --format=%B 2>/dev/null | sed -n 's/.*\[priority=\([a-zA-Z0-9_-]*\)\].*/\1/p' | head -n 1)
if [ -n "$COMMIT_PRIORITY" ]; then
    log_info "Detected [priority=${COMMIT_PRIORITY}] in commit message."
fi

# Detect commit message tag [resilient] injected by `cluster-run --resilient`
if git log -1 --format=%B 2>/dev/null | grep -q "\[resilient\]"; then
    log_info "Detected [resilient] in commit message (client detach-safe mode)."
fi

# Go to cluster-ci project root
SCRIPT_PATH=$(readlink -f "${BASH_SOURCE[0]}")
BASE_DIR="$( cd "$( dirname "$SCRIPT_PATH" )/../.." >/dev/null 2>&1 && pwd )"
cd "$BASE_DIR"

# Injection des variables d'environnement globales (.env et .env.secrets)
if [ -f "$BASE_DIR/.env" ]; then
    set -a
    # shellcheck disable=SC1090
    source "$BASE_DIR/.env" || true
    set +a
fi
if [ -f "$BASE_DIR/.env.secrets" ]; then
    set -a
    # shellcheck disable=SC1090
    source "$BASE_DIR/.env.secrets" || true
    set +a
fi

TARGET_REPO=${CLI_TARGET_REPO:-$TARGET_REPO}
TARGET_BRANCH=${CLI_TARGET_BRANCH:-$TARGET_BRANCH}
if [ "$CLUSTER_CI_SUBMITTED_LOCAL" = "1" ]; then
    export IS_LOCAL=1
fi
if [ "$IS_LOCAL" = "1" ] && [ "$CLUSTER_CI_MODE" != "executor" ]; then
    echo "Local mode cannot use external log delegation." >&2
    exit 1
fi
if [ "$IS_LOCAL" = "1" ]; then
    export DVC_NO_ANALYTICS=1
fi

# Prioritize local GITHUB_PAT or GH_TOKEN from local environment files over the CLI token argument
if [ -n "$GITHUB_PAT" ]; then
    GH_TOKEN="$GITHUB_PAT"
elif [ -z "$GH_TOKEN" ]; then
    GH_TOKEN="$CLI_GH_TOKEN"
fi
export GH_TOKEN
export CLUSTER_TOKEN="${CLUSTER_TOKEN:-}"
JOB_ID=${JOB_ID:-"manual-$(date +%s)"}

# Robust Container Naming & Labeling (isolated per runner in parallel mode)
SAFE_JOB_ID=$(echo "$JOB_ID" | tr '/' '-')
if [ -n "$CLUSTER_CI_RUNNER_ID" ]; then
    SAFE_RUNNER_ID=$(echo "$CLUSTER_CI_RUNNER_ID" | tr '/' '-')
    MAIN_CONTAINER_NAME="cluster-job-${SAFE_RUNNER_ID}"
    VIEWER_CONTAINER_NAME="cluster-viewer-${SAFE_RUNNER_ID}"
else
    MAIN_CONTAINER_NAME="cluster-job-${SAFE_JOB_ID}"
    VIEWER_CONTAINER_NAME="cluster-viewer-${SAFE_JOB_ID}"
fi
COMMON_LABELS="--label cluster-ci-job=${JOB_ID} --label cluster-ci-repo=${TARGET_REPO}"
if [ -n "$CLUSTER_CI_RUNNER_ID" ]; then
    COMMON_LABELS="$COMMON_LABELS --label cluster-ci.runner-id=$CLUSTER_CI_RUNNER_ID"
fi

# Delegation mode: If not explicitly in executor mode,
# delegate the task to the scheduler via submit_job.py
if [ "$CLUSTER_CI_MODE" != "executor" ]; then
    if [ -z "$HEADNODE_URL" ]; then
        echo "Error: HEADNODE_URL is not set. In delegation mode, the GHA runner must know the scheduler address." >&2
        echo "   Please define HEADNODE_URL in the host environment or in .env." >&2
        exit 1
    fi
    echo "🌐 Delegation Mode enabled. Submitting job to scheduler..."

    # JIT Network Connectivity check (timeout: 3s)
    # Fail fast and gracefully without spawning ppng log pipes if the headnode is offline
    echo "Connecting to headnode at $HEADNODE_URL (checking connectivity)..."
    if ! python3 -c "import requests, sys; requests.get('$HEADNODE_URL/check_space', timeout=3)" &>/dev/null; then
        echo "Error: Connection to headnode at $HEADNODE_URL timed out or failed (limit: 3s)." >&2
        echo "   Please check that the headnode service is running and accessible." >&2
        exit 1
    fi
    
    # TRAP: Prevent bash from exiting instantly on GitHub Action cancellation (SIGTERM)
    # This ensures the python script receives the signal and completes its graceful cancellation HTTP call.
    LOG_FILE="/tmp/cluster_job_${CALLER_COMMIT_SHA}.log"
    rm -f "$LOG_FILE"
    touch "$LOG_FILE"
    chmod 600 "$LOG_FILE"

    # Start multi-PC resilient ppng.io log relay (serves both legacy channel and on-demand
    # control-channel sessions with exact byte-offset resume, outside VPN).
    RELAY_PID=""
    if [ -n "$CALLER_COMMIT_SHA" ]; then
        python3 -u "$BASE_DIR/src/runner/log_stream_relay.py" \
            --log-file "$LOG_FILE" \
            --channel-id "$CALLER_COMMIT_SHA" >/dev/null 2>&1 &
        RELAY_PID=$!
    fi

    cleanup_delegation() {
        echo "Cleaning up delegation resources..."
        if [ -n "$RELAY_PID" ] && kill -0 "$RELAY_PID" 2>/dev/null; then
            kill "$RELAY_PID" 2>/dev/null || true
            for _ in 1 2 3 4 5 6; do
                kill -0 "$RELAY_PID" 2>/dev/null || break
                sleep 0.5
            done
            kill -9 "$RELAY_PID" 2>/dev/null || true
        fi
        rm -f "$LOG_FILE" 2>/dev/null || true
    }
    trap 'echo "🛑 Bash received termination signal. Waiting for python to gracefully cancel the job..."; cleanup_delegation' TERM INT EXIT

    set +e
    SUBMIT_ARGS=("$TARGET_REPO" "$TARGET_BRANCH" "--repo-dir" "$CALLER_WORKSPACE_DIR")
    if [ -n "$COMMIT_PRIORITY" ]; then
        SUBMIT_ARGS+=("--priority" "$COMMIT_PRIORITY")
    fi
    # GH_TOKEN and CLUSTER_TOKEN are inherited via exported environment (never CLI args).
    python3 -u "$BASE_DIR/src/scheduler/submit_job.py" "${SUBMIT_ARGS[@]}" 2>&1 | stdbuf -oL -eL tee "$LOG_FILE"
    SUBMIT_RET=${PIPESTATUS[0]}
    set -e

    cleanup_delegation
    trap - TERM INT EXIT
    exit $SUBMIT_RET
fi

# Normal workspace and volume names stay unchanged.
WORKSPACE_KEY="$TARGET_REPO"
VIEWER_BIND_ADDRESS="0.0.0.0"
if [ "$IS_LOCAL" = "1" ]; then
    WORKSPACE_KEY="_local/$TARGET_REPO"
    VIEWER_BIND_ADDRESS="127.0.0.1"
fi
export WORKSPACE_KEY
REPO_WORK_DIR="repositories/$WORKSPACE_KEY"

# Graceful kill with timeout fallback to SIGKILL
_kill_with_timeout() {
    local pid=$1
    local grace=${2:-5}
    if [ -z "$pid" ]; then return 0; fi
    kill "$pid" 2>/dev/null || return 0
    local i=0
    while [ $i -lt $grace ] && kill -0 "$pid" 2>/dev/null; do
        sleep 1
        i=$((i + 1))
    done
    kill -9 "$pid" 2>/dev/null || true
}

echo "=========================================================================="
log_info "CLUSTER-CI: GitOps Runner Orchestration Start"
log_info "   Target Repo   : $TARGET_REPO"
log_info "   Target Branch : $TARGET_BRANCH"
log_info "   Run Folder    : $BASE_DIR/$REPO_WORK_DIR"
log_info "   Machine       : $(hostname)"
log_info "   IP Address    : $(hostname -I 2>/dev/null | awk '{print $1}' || echo 'unknown')"
log_info "   Total RAM     : $(free -g 2>/dev/null | awk '/Mem/{print $2}' || echo '?') GB"
log_info "   GPU           : $(nvidia-smi --query-gpu=gpu_name --format=csv,noheader 2>/dev/null | head -1 || echo 'none')"
log_info "   VRAM          : $(nvidia-smi --query-gpu=memory.total --format=csv,noheader 2>/dev/null | head -1 || echo 'N/A')"
echo "=========================================================================="

echo "===STAGE:setup:BEGIN==="

# 1. Creation / switch to repositories/
log_info "[Step 1/3] Initializing local cache..."
export GIT_CEILING_DIRECTORIES="$BASE_DIR/repositories"
mkdir -p "$BASE_DIR/repositories/$(dirname "$TARGET_REPO")"
cd "$BASE_DIR/repositories/$(dirname "$TARGET_REPO")"

# Extract just the final repo name for the folder (e.g., llm-as-recommender)
REPO_BASENAME=$(basename "$TARGET_REPO")

REPO_URL="https://github.com/${TARGET_REPO}.git"
if [ -n "$GH_TOKEN" ] && [ "$IS_LOCAL" != "1" ]; then
    # Silent https authentication via GIT_ASKPASS (never puts token in argv or .git/config)
    export CLUSTER_CI_GIT_TOKEN="$GH_TOKEN"
    export GIT_ASKPASS="$BASE_DIR/src/runner/git_askpass.sh"
    export GIT_TERMINAL_PROMPT=0
    chmod +x "$GIT_ASKPASS" 2>/dev/null || true
fi

# 1.5 JIT Garbage Collection & Metadata update
log_info "[Step 1.5/3] JIT Garbage Collection (GC) Management..."
if [ -n "$JOB_ID" ]; then
    SAFE_JOB_ID=$(echo "$JOB_ID" | tr -dc 'a-zA-Z0-9_-')
    log_info "Preventive purge of containers for job $SAFE_JOB_ID..."
    docker rm -f "cluster-job-$SAFE_JOB_ID" "cluster-viewer-$SAFE_JOB_ID" 2>/dev/null || true
fi
log_info "Scanning for zombie containers (JIT Zombie GC)..."
python3 "$BASE_DIR/src/runner/gc_orchestrator.py" run-zombie-gc
python3 "$BASE_DIR/src/runner/gc_orchestrator.py" update-running "$WORKSPACE_KEY"
python3 "$BASE_DIR/src/runner/gc_orchestrator.py" run-gc --current-project "$WORKSPACE_KEY"

function cleanup_job_resources() {
    log_info "Cleaning up job resources for ${JOB_ID}..."
    # Graceful stop then force remove
    docker stop "${MAIN_CONTAINER_NAME}" "${VIEWER_CONTAINER_NAME}" 2>/dev/null || true
    docker rm -f "${MAIN_CONTAINER_NAME}" "${VIEWER_CONTAINER_NAME}" 2>/dev/null || true
    rm -f "${HOST_GUARD_MARKER_FILE:-host_guard_killed.marker}" 2>/dev/null || true
    [ -n "${LOCAL_SOURCE_ARCHIVE:-}" ] && rm -f "$LOCAL_SOURCE_ARCHIVE" 2>/dev/null || true
    [ -n "${INIT_SCRIPT_HOST:-}" ] && rm -f "$INIT_SCRIPT_HOST" 2>/dev/null || true

    log_info "Updating metadata (idle status)..."
    if [ -n "$SAFE_JOB_ID" ]; then
        docker stop "cluster-viewer-$SAFE_JOB_ID" 2>/dev/null || true
        docker rm -f "cluster-viewer-$SAFE_JOB_ID" 2>/dev/null || true
        rm -f "/tmp/tmate_${SAFE_JOB_ID}.sock" "/tmp/tmate_${SAFE_JOB_ID}.conf" 2>/dev/null || true
    fi

    # Containers are identified above; never signal another job by process name.
    [ -n "$DVC_VIEWER_PID" ] && kill -9 "$DVC_VIEWER_PID" 2>/dev/null || true
    [ -n "$WATCHDOG_PID" ] && kill -9 "$WATCHDOG_PID" 2>/dev/null || true
    [ -n "$GPU_WATCHDOG_PID" ] && kill -9 "$GPU_WATCHDOG_PID" 2>/dev/null || true
    python3 "$BASE_DIR/src/runner/gc_orchestrator.py" update-idle "$WORKSPACE_KEY" "$BASE_DIR/$REPO_WORK_DIR"
    log_info "Running post-flight Maintenance GC (Lazy Transfer)..."
    env -u WORKSPACE_KEY -u TARGET_REPO -u JOB_ID python3 "$BASE_DIR/src/runner/gc_orchestrator.py" run-transfer-gc
}
# Trap EXIT, SIGINT, and SIGTERM to ensure cleanup
trap cleanup_job_resources EXIT SIGINT SIGTERM

# 2. Preventive Purge & Git State Management
log_info "[Step 2/3] Preventive purge of residual containers and processes..."
# 2.1 Cleanup containers for this specific job ID
# This ensures that if a previous attempt of the SAME job failed/crashed, we clean it up.
docker rm -f "${MAIN_CONTAINER_NAME}" "${VIEWER_CONTAINER_NAME}" 2>/dev/null || true

# Orphan cleanup uses job/container identity; co-resident viewers are not stale.

if [ "$IS_LOCAL" = "1" ]; then
    log_info "[LOCAL MODE] Bypassing Git operations. Preparing local source snapshot..."
    mkdir -p "$BASE_DIR/$REPO_WORK_DIR"
    cd "$BASE_DIR/$REPO_WORK_DIR"

    EXISTING_LOCAL_SOURCE="$BASE_DIR/$REPO_WORK_DIR/.cluster-ci-local/jobs/$JOB_ID/source"
    LOCAL_INIT_LOCK="/tmp/cluster-ci-local-init-${JOB_ID}.lock"

    if [ "$CLUSTER_CI_PARALLEL_MODE" = "1" ]; then
        exec 9>"$LOCAL_INIT_LOCK"
        flock 9
        if [ -d "$EXISTING_LOCAL_SOURCE/.git" ]; then
            log_info "[LOCAL MODE] Reusing already-extracted local snapshot at $EXISTING_LOCAL_SOURCE."
            LOCAL_SOURCE_DIR="$EXISTING_LOCAL_SOURCE"
        else
            LOCAL_SOURCE_ARCHIVE=$(mktemp /tmp/cluster-ci-src-XXXXXX.tar.gz)
            log_info "[LOCAL MODE] Downloading code archive from $HEADNODE_URL/api/jobs/$JOB_ID/download_code..."
            if [ -n "$CLUSTER_TOKEN" ]; then
                printf 'header = "Authorization: Bearer %s"\n' "$CLUSTER_TOKEN" | \
                curl -s -f --connect-timeout 30 --speed-limit 10240 --speed-time 180 \
                     -K - \
                     "$HEADNODE_URL/api/jobs/$JOB_ID/download_code" -o "$LOCAL_SOURCE_ARCHIVE"
            else
                curl -s -f --connect-timeout 30 --speed-limit 10240 --speed-time 180 \
                     "$HEADNODE_URL/api/jobs/$JOB_ID/download_code" -o "$LOCAL_SOURCE_ARCHIVE"
            fi
            LOCAL_SOURCE_DIR=$(python3 "$BASE_DIR/src/runner/local_workspace.py" \
                --archive "$LOCAL_SOURCE_ARCHIVE" --repo-dir "$(pwd)" --job-id "$JOB_ID")
            rm -f "$LOCAL_SOURCE_ARCHIVE"
            LOCAL_SOURCE_ARCHIVE=""
        fi
        flock -u 9
        exec 9>&-
        cd "$LOCAL_SOURCE_DIR"
        # A private real revision is used internally; the dashboard keeps its
        # local-* identity and no remote is configured on this snapshot repo.
        export CALLER_COMMIT_SHA=$(git rev-parse HEAD)
    else
        LOCAL_SOURCE_ARCHIVE=$(mktemp /tmp/cluster-ci-src-XXXXXX.tar.gz)
        log_info "[LOCAL MODE] Downloading code archive from $HEADNODE_URL/api/jobs/$JOB_ID/download_code..."
        if [ -n "$CLUSTER_TOKEN" ]; then
            printf 'header = "Authorization: Bearer %s"\n' "$CLUSTER_TOKEN" | \
            curl -s -f --connect-timeout 30 --speed-limit 10240 --speed-time 180 \
                 -K - \
                 "$HEADNODE_URL/api/jobs/$JOB_ID/download_code" -o "$LOCAL_SOURCE_ARCHIVE"
        else
            curl -s -f --connect-timeout 30 --speed-limit 10240 --speed-time 180 \
                 "$HEADNODE_URL/api/jobs/$JOB_ID/download_code" -o "$LOCAL_SOURCE_ARCHIVE"
        fi
        log_info "[LOCAL MODE] Extracting source archive..."
        tar -xzf "$LOCAL_SOURCE_ARCHIVE" -C .
        rm -f "$LOCAL_SOURCE_ARCHIVE"
        LOCAL_SOURCE_ARCHIVE=""
    fi

    # Initialize minimal git repo for DVC compatibility
    if [ ! -d ".git" ]; then
        log_info "[LOCAL MODE] Initializing temporary Git repository for DVC compatibility..."
        git init -q
        git config core.hooksPath /dev/null
        git config commit.gpgSign false
        git add -A
        git -c user.name="cluster-ci-local" -c user.email="local@cluster.invalid" commit -q -m "Local snapshot" --allow-empty
    fi

    # Write a pseudo commit hash for traceability
    echo "local-$(date +%s)-${JOB_ID:0:8}" > .cluster-ci-commit

    log_success "[LOCAL MODE] Source code extracted and local Git initialized."
else
    # Serialize GitOps repo clone/fetch/checkout/reset across concurrent runners of the same repo on this host.
    GIT_SYNC_LOCK_KEY=$(printf '%s' "$TARGET_REPO" | tr -c 'a-zA-Z0-9_.-' '_')
    GIT_SYNC_LOCK="/tmp/cluster-ci-git-init-${GIT_SYNC_LOCK_KEY}.lock"
    exec 8>"$GIT_SYNC_LOCK"
    flock 8

    if [ ! -d "$REPO_BASENAME/.git" ]; then
        if [ -d "$REPO_BASENAME" ]; then
            log_warn "[Step 2.1/3] Removing incomplete repository directory '$REPO_BASENAME' lacking .git before cloning..."
            rm -rf "$REPO_BASENAME"
        fi
        log_info "[Step 2.1/3] First repository fetch. Cloning in progress..."
        git -c credential.helper= clone "$REPO_URL" "$REPO_BASENAME"
    else
        log_info "[Step 2.1/3] Existing repository found. Updating..."
    fi

    cd "$REPO_BASENAME"
    if [ ! -d ".git" ]; then
        log_error "Fatal: '$(pwd)' does not contain a .git directory! Refusing to mutate parent Git metadata."
        exit 1
    fi

    # Normalize remote URL to token-free HTTPS (auth is provided via GIT_ASKPASS env)
    git remote set-url origin "$REPO_URL"

    # Force fetching latest references (explicitly specify branch mapping to origin/branch
    # as GitHub Actions conditional fetch sometimes omits it)
    if [ "$TARGET_BRANCH" = "cluster-run" ]; then
        log_info "Triggered by tag 'cluster-run'. Fetching tag reference and origin branches..."
        for i in {1..5}; do
            if git -c credential.helper= fetch origin "+refs/tags/cluster-run:refs/tags/cluster-run"; then
                git -c credential.helper= fetch origin "+refs/heads/*:refs/remotes/origin/*" --quiet || true
                break
            fi
            log_warn "Failed to fetch tag cluster-run (attempt $i/5). Retrying in 5 seconds..."
            sleep 5
        done

        # Switch and hard reset to ensure clean Git tree
        # Preventive cleanup: remove stale lock files left by a killed git process (OOM, crash, etc.)
        rm -f .git/index.lock .git/refs/heads/*.lock .git/HEAD.lock 2>/dev/null || true
        log_info "Checking out tag cluster-run..."
        git checkout -f "refs/tags/cluster-run"
        git reset --hard "refs/tags/cluster-run"

        # Detect the origin branch associated with this commit
        log_info "Detecting origin branch associated with tag cluster-run..."
        REAL_BRANCH=$(git branch -r --contains HEAD 2>/dev/null | grep -v 'origin/HEAD' | grep -v 'origin/cluster-run' | grep -v 'origin/cluster-draft/' | head -n 1 | sed -e 's/^[[:space:]]*origin\///' | xargs)
        if [ -n "$REAL_BRANCH" ]; then
            log_info "Detected real branch: $REAL_BRANCH"
            TARGET_BRANCH="$REAL_BRANCH"
            git checkout -f -B "$TARGET_BRANCH" "origin/$TARGET_BRANCH"
            git reset --hard "origin/$TARGET_BRANCH"
        else
            DRAFT_BRANCH=$(git branch -r --contains HEAD 2>/dev/null | grep -o 'origin/cluster-draft/[^ ]*' | head -n 1 | sed 's|origin/||')
            if [ -n "$DRAFT_BRANCH" ]; then
                log_info "Detected draft branch: $DRAFT_BRANCH"
                TARGET_BRANCH="$DRAFT_BRANCH"
                git checkout -f -B "$TARGET_BRANCH" "origin/$TARGET_BRANCH"
                git reset --hard "origin/$TARGET_BRANCH"
            else
                log_info "Fallback branch: main"
                TARGET_BRANCH="main"
                git checkout -f -B "$TARGET_BRANCH" "origin/$TARGET_BRANCH" 2>/dev/null || git checkout -f "refs/tags/cluster-run"
            fi
        fi
    else
        log_info "Synchronizing remote reference origin/$TARGET_BRANCH..."
        for i in {1..5}; do
            if git -c credential.helper= fetch origin "+refs/heads/$TARGET_BRANCH:refs/remotes/origin/$TARGET_BRANCH"; then
                break
            fi
            log_warn "Failed to fetch origin/$TARGET_BRANCH (attempt $i/5). Retrying in 5 seconds..."
            sleep 5
        done

        # Security validation: does the branch exist on remote?
        if ! git rev-parse --verify "origin/$TARGET_BRANCH" >/dev/null 2>&1; then
            log_error "Branch origin/$TARGET_BRANCH does not exist or was not found."
            exit 1
        fi

        # Switch and hard reset to ensure clean Git tree
        # Preventive cleanup: remove stale lock files left by a killed git process (OOM, crash, etc.)
        rm -f .git/index.lock .git/refs/heads/*.lock .git/HEAD.lock 2>/dev/null || true
        log_info "Forced branch checkout and re-synchronization..."
        git checkout -f -B "$TARGET_BRANCH" "origin/$TARGET_BRANCH"
        git reset --hard "origin/$TARGET_BRANCH"
    fi

    # Register current commit hash for traceability
    git rev-parse HEAD > .cluster-ci-commit

    flock -u 8
    exec 8>&-

    log_success "Git tree synchronized. Artifacts (.dvc/cache etc.) preserved for reuse."
fi

# 3. Launch Dockerized Execution
log_info "[Step 3/3] Preparing Dockerized execution..."

if [ ! -f ".cluster-ci" ]; then
    log_error ".cluster-ci file not found at repository root. Execution aborted."
    exit 1
fi

# Extract RAM limit from .cluster-ci (--ram 16 or REQUIRED_RAM=16GB)
RAM_LIMIT=$(grep -oE -e 'REQUIRED_RAM=[0-9.]+' .cluster-ci | cut -d= -f2 | head -n 1)
[ -z "$RAM_LIMIT" ] && RAM_LIMIT=$(grep -oE -e '--ram [0-9.]+' .cluster-ci | awk '{print $2}' | head -n 1)
[ -z "$RAM_LIMIT" ] && RAM_LIMIT="2"
log_info "RAM limit detected (placement constraint): ${RAM_LIMIT}GB"

# Extract VRAM limit from .cluster-ci (REQUIRED_VRAM=70GB) BEFORE invoking host_guard
VRAM_LIMIT=$(grep -oE -e 'REQUIRED_VRAM=[0-9.]+' .cluster-ci | cut -d= -f2 | head -n 1)
[ -z "$VRAM_LIMIT" ] && VRAM_LIMIT="0"

# Docker cgroups memory enforcement: the container is hard-limited to REQUIRED_RAM (or RAM+VRAM on unified memory).
# If user code exceeds this, Docker OOM-kills the container process — NOT the host.
# --memory-swap equal to --memory disables swap (prevents silent degradation).
# Cluster-CI v3 (W11) - Utilisation dynamique de host_guard pour tous les conteneurs
HOST_RAM_TOTAL=$(free -m 2>/dev/null | awk '/Mem:/{print $2/1024}' || echo "64.0")
DOCKER_RESOURCE_FLAGS=$(PYTHONPATH="${BASE_DIR}:${PYTHONPATH}" python3 -m src.runner.host_guard \
    --host-profile "{\"hostname\":\"$(hostname)\",\"role\":\"${CLUSTER_CI_ROLE:-worker}\",\"total_ram_gb\":$HOST_RAM_TOTAL}" \
    --ram-gb "$RAM_LIMIT" \
    --vram-gb "$VRAM_LIMIT" \
    --cpus "${REQUIRED_CPUS:-4}" 2>/dev/null || echo "--memory=${RAM_LIMIT}g --memory-swap=${RAM_LIMIT}g --memory-swappiness=0 --oom-score-adj=500 --cpus=${REQUIRED_CPUS:-4} --pids-limit=4096 --shm-size=2g")
DOCKER_MEMORY_FLAG="$DOCKER_RESOURCE_FLAGS"
log_info "Docker resource flags (host_guard enforced): $DOCKER_RESOURCE_FLAGS"

# On unified memory systems, ALWAYS enable the watchdog even if REQUIRED_VRAM=0.
# Use REQUIRED_RAM as the VRAM limit since RAM and VRAM share the same pool.
if [ "$VRAM_LIMIT" = "0" ]; then
    # Check if this is a unified memory system
    NVIDIA_MEM_TEST=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>/dev/null | head -1 | tr -d '[:space:]')
    if ! echo "$NVIDIA_MEM_TEST" | grep -qE '^[0-9]+$'; then
        VRAM_LIMIT="$RAM_LIMIT"
        log_info "Unified memory detected: auto-enabling GPU watchdog with VRAM limit = RAM limit (${VRAM_LIMIT}GB)"
    fi
fi

if [ "$VRAM_LIMIT" != "0" ]; then
    log_info "VRAM limit detected: ${VRAM_LIMIT}GB (GPU watchdog will enforce)"
else
    log_info "No VRAM limit declared. GPU watchdog disabled."
fi


# Configuration Docker — Architecture-aware image selection
HOST_ARCH=$(uname -m)
if [ "$HOST_ARCH" = "x86_64" ] || [ "$HOST_ARCH" = "amd64" ]; then
    DOCKER_PLATFORM="linux/amd64"
    DOCKER_IMAGE=${DOCKER_IMAGE_AMD64:-${DOCKER_BASE_IMAGE:-"nvcr.io/nvidia/pytorch:26.05-py3"}}

    # Surcharges projets dans .cluster-ci
    PROJECT_IMAGE_AMD64=$(grep -oE 'DOCKER_IMAGE_AMD64=[^ ]+' .cluster-ci 2>/dev/null | cut -d= -f2 | tr -d '"' | tr -d "'" | head -n 1)
    PROJECT_IMAGE_GLOBAL=$(grep -oE 'DOCKER_IMAGE=[^ ]+' .cluster-ci 2>/dev/null | cut -d= -f2 | tr -d '"' | tr -d "'" | head -n 1)
    PROJECT_DOCKER_IMAGE=${PROJECT_IMAGE_AMD64:-$PROJECT_IMAGE_GLOBAL}

    PROJECT_PLATFORM_AMD64=$(grep -oE 'DOCKER_PLATFORM_AMD64=[^ ]+' .cluster-ci 2>/dev/null | cut -d= -f2 | tr -d '"' | tr -d "'" | head -n 1)
    PROJECT_PLATFORM_GLOBAL=$(grep -oE 'DOCKER_PLATFORM=[^ ]+' .cluster-ci 2>/dev/null | cut -d= -f2 | tr -d '"' | tr -d "'" | head -n 1)
    PROJECT_DOCKER_PLATFORM=${PROJECT_PLATFORM_AMD64:-$PROJECT_PLATFORM_GLOBAL}

    PROJECT_FLAGS_AMD64=$(grep -oE 'DOCKER_FLAGS_AMD64=[^#\n]+' .cluster-ci 2>/dev/null | cut -d= -f2- | tr -d '"' | tr -d "'" | xargs)
    PROJECT_FLAGS_GLOBAL=$(grep -oE 'DOCKER_FLAGS=[^#\n]+' .cluster-ci 2>/dev/null | cut -d= -f2- | tr -d '"' | tr -d "'" | xargs)
    PROJECT_DOCKER_FLAGS=${PROJECT_FLAGS_AMD64:-$PROJECT_FLAGS_GLOBAL}

elif [ "$HOST_ARCH" = "aarch64" ] || [ "$HOST_ARCH" = "arm64" ]; then
    DOCKER_PLATFORM="linux/arm64"
    DOCKER_IMAGE=${DOCKER_IMAGE_ARM64:-${DOCKER_BASE_IMAGE:-"nvcr.io/nvidia/pytorch:26.05-py3"}}

    # Surcharges projets dans .cluster-ci
    PROJECT_IMAGE_ARM64=$(grep -oE 'DOCKER_IMAGE_ARM64=[^ ]+' .cluster-ci 2>/dev/null | cut -d= -f2 | tr -d '"' | tr -d "'" | head -n 1)
    PROJECT_IMAGE_GLOBAL=$(grep -oE 'DOCKER_IMAGE=[^ ]+' .cluster-ci 2>/dev/null | cut -d= -f2 | tr -d '"' | tr -d "'" | head -n 1)
    PROJECT_DOCKER_IMAGE=${PROJECT_IMAGE_ARM64:-$PROJECT_IMAGE_GLOBAL}

    PROJECT_PLATFORM_ARM64=$(grep -oE 'DOCKER_PLATFORM_ARM64=[^ ]+' .cluster-ci 2>/dev/null | cut -d= -f2 | tr -d '"' | tr -d "'" | head -n 1)
    PROJECT_PLATFORM_GLOBAL=$(grep -oE 'DOCKER_PLATFORM=[^ ]+' .cluster-ci 2>/dev/null | cut -d= -f2 | tr -d '"' | tr -d "'" | head -n 1)
    PROJECT_DOCKER_PLATFORM=${PROJECT_PLATFORM_ARM64:-$PROJECT_PLATFORM_GLOBAL}

    PROJECT_FLAGS_ARM64=$(grep -oE 'DOCKER_FLAGS_ARM64=[^#\n]+' .cluster-ci 2>/dev/null | cut -d= -f2- | tr -d '"' | tr -d "'" | xargs)
    PROJECT_FLAGS_GLOBAL=$(grep -oE 'DOCKER_FLAGS=[^#\n]+' .cluster-ci 2>/dev/null | cut -d= -f2- | tr -d '"' | tr -d "'" | xargs)
    PROJECT_DOCKER_FLAGS=${PROJECT_FLAGS_ARM64:-$PROJECT_FLAGS_GLOBAL}

else
    log_warn "Unknown architecture: $HOST_ARCH. Falling back to default image."
    DOCKER_PLATFORM=""
    DOCKER_IMAGE=${DOCKER_BASE_IMAGE:-"nvcr.io/nvidia/pytorch:26.05-py3"}
    PROJECT_DOCKER_IMAGE=$(grep -oE 'DOCKER_IMAGE=[^ ]+' .cluster-ci 2>/dev/null | cut -d= -f2 | tr -d '"' | tr -d "'" | head -n 1)
    PROJECT_DOCKER_PLATFORM=$(grep -oE 'DOCKER_PLATFORM=[^ ]+' .cluster-ci 2>/dev/null | cut -d= -f2 | tr -d '"' | tr -d "'" | head -n 1)
    PROJECT_DOCKER_FLAGS=$(grep -oE 'DOCKER_FLAGS=[^#\n]+' .cluster-ci 2>/dev/null | cut -d= -f2- | tr -d '"' | tr -d "'" | xargs)
fi

if [ -n "$PROJECT_DOCKER_IMAGE" ]; then
    log_info "Project-level Docker image override: $PROJECT_DOCKER_IMAGE (was: $DOCKER_IMAGE)"
    DOCKER_IMAGE="$PROJECT_DOCKER_IMAGE"
fi

if [ -n "$PROJECT_DOCKER_PLATFORM" ]; then
    log_info "Project-level Docker platform override: $PROJECT_DOCKER_PLATFORM (was: $DOCKER_PLATFORM)"
    DOCKER_PLATFORM="$PROJECT_DOCKER_PLATFORM"
fi

PLATFORM_FLAG=""
if [ -n "$DOCKER_PLATFORM" ]; then
    PLATFORM_FLAG="--platform $DOCKER_PLATFORM"
fi
log_info "Host architecture: $HOST_ARCH → Docker platform: ${DOCKER_PLATFORM:-auto}"
ENV_FILE_FLAG=""
if [ -f "$BASE_DIR/.env.secrets" ]; then
    ENV_FILE_FLAG="--env-file $BASE_DIR/.env.secrets"
fi

if [ -n "$CLUSTER_CI_SECRETS_FILE" ] && [ -f "$CLUSTER_CI_SECRETS_FILE" ]; then
    log_info "Injecting secure job secrets from $CLUSTER_CI_SECRETS_FILE"
    ENV_FILE_FLAG="$ENV_FILE_FLAG --env-file $CLUSTER_CI_SECRETS_FILE"
    # Job secrets are Docker env-file data, not shell code. Only this explicit
    # host-side setting is needed; never let job variables override local mode,
    # cluster destinations, credentials or runner identity in the parent process.
    # Other job variables still reach containers through --env-file above.
    while IFS='=' read -r job_env_key job_env_value || [ -n "$job_env_key" ]; do
        if [ "$job_env_key" = "SKIP_CODE_INVALIDATION" ]; then
            case "$job_env_value" in
                0|1) export SKIP_CODE_INVALIDATION="$job_env_value" ;;
                *) log_error "SKIP_CODE_INVALIDATION must be 0 or 1"; exit 1 ;;
            esac
        fi
    done < "$CLUSTER_CI_SECRETS_FILE"
fi

# Create a volume for the user's home to avoid redownloading dvc every time and to keep uv/pip caches
HOME_CACHE_VOLUME="cluster-ci-home-$(echo "$WORKSPACE_KEY" | tr '/' '-')"
if ! docker volume inspect "$HOME_CACHE_VOLUME" >/dev/null 2>&1; then
    docker volume create "$HOME_CACHE_VOLUME" >/dev/null
fi

# Ensure a clean state
docker rm -f "${MAIN_CONTAINER_NAME}" 2>/dev/null || true

# Launch the persistent main container
DOCKER_PORT_MAPPING=""

log_info "Searching for a free port for web interface..."
# Use EXPOSED_PORT if defined in .cluster-ci, otherwise find a free port
EXPOSED_PORT=$(grep -oE -e 'EXPOSED_PORT=[0-9]+' .cluster-ci | cut -d= -f2 | head -n 1)
if [ -n "$EXPOSED_PORT" ]; then
    # Validate: reject reserved ports that would collide with cluster-ci services
    if [ "$EXPOSED_PORT" -lt 1024 ] || [ "$EXPOSED_PORT" -eq 5000 ] || [ "$EXPOSED_PORT" -eq 6000 ]; then
        log_error "EXPOSED_PORT=$EXPOSED_PORT is reserved (ports <1024, 5000=scheduler, 6000=worker agent)."
        log_error "Please choose a port >= 1024 and not 5000 or 6000 in your .cluster-ci file."
        exit 1
    fi
    VIEWER_PORT=$EXPOSED_PORT
    log_info "Using explicit EXPOSED_PORT from .cluster-ci: $VIEWER_PORT"
    DOCKER_PORT_MAPPING="-p $VIEWER_BIND_ADDRESS:$VIEWER_PORT:$VIEWER_PORT"
    log_info "Main container will expose port $VIEWER_PORT (Web Application mode)"
else
    VIEWER_PORT=$(python3 -c 'import socket; s=socket.socket(); s.bind(("", 0)); print(s.getsockname()[1]); s.close()')
    log_info "No EXPOSED_PORT found. Dynamic port selected for dvc-viewer: $VIEWER_PORT"
    DOCKER_PORT_MAPPING=""
fi
echo "$VIEWER_PORT" > .cluster-ci-viewer-port

# GPU flag determination (A16: device-specific reservation only)
DOCKER_GPU_FLAG=()
GPU_REQ_IDS=""
if [ -n "$CLUSTER_CI_GPU_IDS" ]; then
    GPU_REQ_IDS="$CLUSTER_CI_GPU_IDS"
elif [ "${CLUSTER_CI_GPU_REQUIRED:-0}" = "1" ] || [ "${VRAM_LIMIT:-0}" != "0" ]; then
    GPU_REQ_IDS="0"
fi
if [ -n "$GPU_REQ_IDS" ]; then
    if [ "${CLUSTER_CI_CDI_ENABLED:-0}" = "1" ]; then
        IFS=',' read -ra _GPU_ID_ARR <<< "$GPU_REQ_IDS"
        for _gid in "${_GPU_ID_ARR[@]}"; do
            _gid=$(echo "$_gid" | xargs)
            [ -n "$_gid" ] && DOCKER_GPU_FLAG+=(--device "nvidia.com/gpu=${_gid}")
        done
    else
        DOCKER_GPU_FLAG=(--gpus "\"device=${GPU_REQ_IDS}\"")
    fi
fi

ollama_cache="${OLLAMA_CACHE_DIR:-}"
if [ -z "$ollama_cache" ]; then
    if [ -d "/home/henri/ollama_poc" ]; then
        ollama_cache="/home/henri/ollama_poc"
    else
        ollama_cache="$HOME/.ollama_cache"
    fi
fi

DOCKER_GIT_AUTH_FLAGS=()
if [ "$IS_LOCAL" != "1" ] && [ -n "$GH_TOKEN" ]; then
    export GH_TOKEN
    export CLUSTER_CI_GIT_TOKEN="$GH_TOKEN"
    DOCKER_GIT_AUTH_FLAGS=(-e GH_TOKEN -e CLUSTER_CI_GIT_TOKEN -e GIT_ASKPASS=/cluster-ci/src/runner/git_askpass.sh -e GIT_TERMINAL_PROMPT=0)
fi

docker run -d \
    --init \
    $PLATFORM_FLAG \
    --name "${MAIN_CONTAINER_NAME}" \
    $COMMON_LABELS \
    $DOCKER_PORT_MAPPING \
    $PROJECT_DOCKER_FLAGS \
    $DOCKER_MEMORY_FLAG \
    "${DOCKER_GPU_FLAG[@]}" \
    --entrypoint "tail" \
    -v "$(pwd):/workspace" \
    -v "$HOME_CACHE_VOLUME:/home/user" \
    -v "${ollama_cache}:/home/user/.ollama" \
    -v "$BASE_DIR:/cluster-ci:ro" \
    -v /etc/passwd:/etc/passwd:ro \
    -v /etc/group:/etc/group:ro \
    -w /workspace \
    --ulimit memlock=-1 \
    --ulimit stack=67108864 \
    --ipc=host \
    --user "$(id -u):$(id -g)" \
    -e HOME=/home/user \
    -e UV_CACHE_DIR=/home/user/.cache/uv \
    $ENV_FILE_FLAG \
    -e HEADNODE_URL="$HEADNODE_URL" \
    -e JOB_ID="$JOB_ID" \
    -e CLUSTER_TOKEN \
    "${DOCKER_GIT_AUTH_FLAGS[@]}" \
    -e CLUSTER_CI_MODE=executor \
    -e IS_LOCAL="$IS_LOCAL" \
    -e DVC_NO_ANALYTICS="${DVC_NO_ANALYTICS:-}" \
    -e CLUSTER_CI_GPU_REQUIRED="$CLUSTER_CI_GPU_REQUIRED" \
    -e CLUSTER_CI_VRAM_LIMIT_GB="$VRAM_LIMIT" \
    -e PYTHONSTARTUP=/cluster-ci/src/runner/gpu_memory_guard.py \
    "$DOCKER_IMAGE" -f /dev/null >/dev/null

# Ensure the volume and workspace are owned by the current user (must be run as root)
# Also create a .pth file in system site-packages so Python discovers pip --prefix packages.
# This MUST run as root because system site-packages is read-only for normal users.
# pip --prefix /home/user/.local installs to /home/user/.local/local/lib/python3.X/dist-packages/
# The .pth is ephemeral (lost on container rebuild) so we recreate it every time.
# We use a temp script to avoid all escaping issues with docker exec.
INIT_SCRIPT_HOST="/tmp/_cluster_ci_init_${SAFE_RUNNER_ID:-${SAFE_JOB_ID:-$$}}_$$.sh"
cat > "$INIT_SCRIPT_HOST" << 'INIT_SCRIPT'
#!/bin/bash
chown -R "$1" /home/user
[ -d /opt/Automodel ] && chmod -R a+rX /opt/Automodel 2>/dev/null || true
[ -d /opt/venv ] && chmod -R a+rX /opt/venv 2>/dev/null || true
SITE=$(python3 -c "import site; print(site.getsitepackages()[0])" 2>/dev/null)
if [ -n "$SITE" ]; then
    python3 /cluster-ci/src/runner/runtime_env.py --research-pythonpath /home/user/.local > "$SITE/cluster-ci-prefix.pth"
fi
# Fix NVSHMEM symbol errors on single-GPU systems.
# libtorch_nvshmem.so expects nvshmem symbols to already be in the process
# (not via NEEDED deps). We compile a stub and register it in /etc/ld.so.preload
# so the dynamic linker preloads it for EVERY process (like system-wide LD_PRELOAD).
GPU_COUNT=$(nvidia-smi -L 2>/dev/null | wc -l)
TORCH_NVSHMEM=$(find /usr/local/lib -name "libtorch_nvshmem.so" 2>/dev/null | head -1)
if [ "${GPU_COUNT:-0}" -le 1 ] && [ -n "$TORCH_NVSHMEM" ]; then
    echo "🔧 [Cluster-CI] Creating NVSHMEM stub for single-GPU system..."
    cat > /tmp/_nvshmem_stub.c << 'STUBEOF'
void nvshmem_selected_device_transport() {}
void nvshmem_init() {}
void nvshmem_finalize() {}
void nvshmem_my_pe() {}
void nvshmem_n_pes() {}
void nvshmem_malloc() {}
void nvshmem_free() {}
void nvshmem_barrier_all() {}
STUBEOF
    cat > /tmp/_nvshmem_stub.ver << 'STUBEOF'
NVSHMEM { global: *; };
STUBEOF
    STUB_PATH="/usr/local/lib/libnvshmem_stub.so"
    if gcc -shared -o "$STUB_PATH" /tmp/_nvshmem_stub.c \
         -Wl,--version-script=/tmp/_nvshmem_stub.ver 2>/dev/null; then
        # Register in /etc/ld.so.preload for system-wide preloading
        echo "$STUB_PATH" >> /etc/ld.so.preload
        ldconfig 2>/dev/null || true
        echo "  ✓ NVSHMEM stub compiled and registered in /etc/ld.so.preload"
    else
        echo "  ⚠ gcc failed, stub not created"
    fi
fi
INIT_SCRIPT
docker cp "$INIT_SCRIPT_HOST" "${MAIN_CONTAINER_NAME}":/tmp/_cluster_ci_init.sh
rm -f "$INIT_SCRIPT_HOST"
INIT_SCRIPT_HOST=""
docker exec --user root "${MAIN_CONTAINER_NAME}" bash /tmp/_cluster_ci_init.sh "$(id -u):$(id -g)"

# Detect Docker image change: if the cached image marker differs from the
# current image, purge stale tool binaries to force a clean reinstall.
MARKER_CMD="cat /home/user/.cluster-ci-image-marker 2>/dev/null || echo 'none'"
CACHED_IMAGE=$(docker exec "${MAIN_CONTAINER_NAME}" bash -c "$MARKER_CMD")
if [ "$CACHED_IMAGE" != "$DOCKER_IMAGE" ]; then
    log_info "Docker image changed ($CACHED_IMAGE → $DOCKER_IMAGE). Purging stale tool cache..."
    docker exec --user "$(id -u):$(id -g)" "${MAIN_CONTAINER_NAME}" \
        bash -c "rm -rf /home/user/.local /home/user/.cache/uv /home/user/.cluster-ci-deps-hash 2>/dev/null; echo '$DOCKER_IMAGE' > /home/user/.cluster-ci-image-marker"
fi

function docker_exec() {
docker exec \
        -e HEADNODE_URL="$HEADNODE_URL" \
        -e JOB_ID="$JOB_ID" \
        -e CLUSTER_TOKEN \
        -e CLUSTER_CI_MODE=executor \
        -e IS_LOCAL="$IS_LOCAL" \
        -e DVC_NO_ANALYTICS="${DVC_NO_ANALYTICS:-}" \
        -e CLUSTER_CI_GPU_REQUIRED="$CLUSTER_CI_GPU_REQUIRED" \
        "${MAIN_CONTAINER_NAME}" bash -c "source /cluster-ci/src/runner/runtime_tools_env.sh && export PATH=/home/user/shims:\$PATH:/home/user/.local/bin && $1"
}

log_info "Image used: $DOCKER_IMAGE"

log_info "GPU Hardware Validation..."
# We check CUDA but only fail if CLUSTER_CI_GPU_REQUIRED is set to 1.
# This prevents breaking CPU-only environments (local debug, etc.) while keeping
# enforcement on production workers if desired.
GPU_REQ_CMD="import torch, os;
avail=torch.cuda.is_available();
print(f'CUDA available: {avail}');
if avail:
    props=torch.cuda.get_device_properties(0);
    free,total=torch.cuda.mem_get_info(0);
    print(f'GPU Device: {props.name}');
    print(f'GPU Memory (CUDA reports): {total/(1024**3):.1f} GB total, {free/(1024**3):.1f} GB free');
    print(f'Compute Capability: {props.major}.{props.minor}');
required=os.environ.get('CLUSTER_CI_GPU_REQUIRED', '0') == '1';
if required and not avail:
    print('❌ Error: GPU required but not found!');
    exit(1)"
docker_exec "python3 -c \"$GPU_REQ_CMD\""

log_info "Preparing smart environment shims (uv/poetry)..."
docker exec --user "$(id -u):$(id -g)" "${MAIN_CONTAINER_NAME}" bash -c 'SHIM_DIR=/home/user/shims && mkdir -p $SHIM_DIR &&

# UV Shim
cat > $SHIM_DIR/uv << '"'"'SHIMEOF'"'"'
#!/bin/bash
if [ "$1" = "run" ]; then
    shift
    # Collect --with packages and strip uv-specific flags
    WITH_PKGS=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --with) WITH_PKGS="$WITH_PKGS $2"; shift 2 ;;
            --python) shift 2 ;;
            --no-project|--no-sync) shift ;;
            *) break ;;
        esac
    done
    if [ -n "$WITH_PKGS" ]; then
        pip install --quiet --break-system-packages $WITH_PKGS 2>/dev/null || true
    fi
    echo "🚀 [Cluster-CI Shim] Intercepting uv run, executing natively: $@"
    exec "$@"
elif [ "$1" = "sync" ]; then
    echo "ℹ️  [Cluster-CI Shim] Ignoring uv sync, dependencies are pre-installed in system."
    exit 0
else
    # Fallback to real uv — strip shim dir from PATH to avoid infinite recursion
    source /cluster-ci/src/runner/runtime_tools_env.sh
    if [ -x "$CLUSTER_CI_TOOLS_ROOT/bin/uv" ]; then
        exec "$CLUSTER_CI_TOOLS_ROOT/bin/uv" "$@"
    elif [ -x "/home/user/.local/bin/uv" ]; then
        exec /home/user/.local/bin/uv "$@"
    else
        REAL_UV=$(PATH=${PATH#/home/user/shims:} command -v uv 2>/dev/null || true)
        if [ -n "$REAL_UV" ] && [ "$REAL_UV" != "/home/user/shims/uv" ]; then
            exec "$REAL_UV" "$@"
        else
            echo "❌ [Cluster-CI Shim] uv not found. Install it first." >&2
            exit 1
        fi
    fi
fi
SHIMEOF
chmod +x $SHIM_DIR/uv &&

# Poetry Shim
cat > $SHIM_DIR/poetry << '"'"'SHIMEOF'"'"'
#!/bin/bash
if [ "$1" = "run" ]; then
    shift
    echo "🚀 [Cluster-CI Shim] Intercepting poetry run, executing natively: $@"
    exec "$@"
elif [ "$1" = "install" ] || [ "$1" = "sync" ]; then
    echo "ℹ️  [Cluster-CI Shim] Ignoring poetry install, dependencies are pre-installed."
    exit 0
else
    if [ -x "/home/user/.local/bin/poetry" ]; then
        exec /home/user/.local/bin/poetry "$@"
    else
        REAL_POETRY=$(PATH=${PATH#/home/user/shims:} command -v poetry 2>/dev/null || true)
        if [ -n "$REAL_POETRY" ]; then
            exec "$REAL_POETRY" "$@"
        else
            echo "❌ [Cluster-CI Shim] poetry not found. Install it first." >&2
            exit 1
        fi
    fi
fi
SHIMEOF
chmod +x $SHIM_DIR/poetry'

log_info "Installing base dependencies in persistent volume..."
# Bootstrap commands MUST bypass shims — use a raw docker run without /home/user/shims in PATH.
# Shims are only for user pipeline execution, not for installing the tools themselves.
docker exec "${MAIN_CONTAINER_NAME}" bash /cluster-ci/src/runner/bootstrap_runtime_tools.sh

log_info "Reading DVC parameters from .cluster-ci..."

if [ "$CLUSTER_CI_PARALLEL_MODE" = "1" ]; then
    log_info "=========================================================================="
    log_info "🚀 CLUSTER-CI v3: Delegating to Branch Executor (parallel_mode=1)..."
    log_info "   Runner ID: ${CLUSTER_CI_RUNNER_ID:-runner-${SAFE_JOB_ID}-$$}"
    log_info "   Job ID   : ${CLUSTER_CI_JOB_ID:-$JOB_ID}"
    log_info "   Headnode : $HEADNODE_URL"
    log_info "=========================================================================="

    set +e
    # CLUSTER_TOKEN is inherited from exported environment (never CLI argv).
    PYTHONPATH="${BASE_DIR}:${PYTHONPATH}" python3 -u "$BASE_DIR/src/runner/branch_executor.py" \
        --headnode-url "$HEADNODE_URL" \
        --job-id "${CLUSTER_CI_JOB_ID:-$JOB_ID}" \
        --runner-id "${CLUSTER_CI_RUNNER_ID:-runner-${SAFE_JOB_ID}-$$}" \
        --worker-id "${CLUSTER_CI_WORKER_ID:-${WORKER_ID:-$(hostname)}}" \
        --repo-dir "$(pwd)" \
        --target-repo "$TARGET_REPO" \
        --target-branch "$TARGET_BRANCH" \
        --current-container "${MAIN_CONTAINER_NAME}" \
        --current-image "${DOCKER_IMAGE}" \
        --ram-limit "${RAM_LIMIT:-10}" \
        --vram-limit "${VRAM_LIMIT:-0}"
    EXEC_RET=$?
    set -e
    log_info "Branch Executor finished with exit code $EXEC_RET."
    exit $EXEC_RET
fi

# Check if STAGES is defined in .cluster-ci
if grep -q "^STAGES=" .cluster-ci; then
    STAGES_RAW_VAL=$(grep "^STAGES=" .cluster-ci | cut -d= -f2- | tr -d '"' | tr -d "'" | xargs)
else
    STAGES_RAW_VAL=""
fi

# Clean comments and remove internal flags like --ram
RAW_ARGS=$(grep -v '^\s*#' .cluster-ci | sed 's/--ram [0-9.]*//g')

# Extract arguments without '='
DVC_REGULAR_ARGS=$(echo "$RAW_ARGS" | grep -v '=' | tr '\n' ' ' | xargs)

# Extract STAGES=... value
STAGES_ARGS=$(echo "$RAW_ARGS" | grep -oE '^STAGES=.*' | cut -d= -f2- | tr -d '"' | tr -d "'" | tr ',' ' ' | xargs 2>/dev/null || echo "")

if [ "$STAGES_ARGS" = "all" ] || [ -z "$STAGES_ARGS" ]; then
    log_info "Executing the full pipeline by default (STAGES=all or empty/missing)."
    DVC_ARGS=$(echo "$DVC_REGULAR_ARGS" | xargs)
else
    log_info "Specific stages execution requested."
    DVC_ARGS=$(echo "$DVC_REGULAR_ARGS $STAGES_ARGS" | xargs)
    log_info "Arguments detected: $DVC_ARGS"
fi

log_info "Preventive cleanup of DVC lock file..."
docker_exec "rm -f .dvc/tmp/lock"

if [ "$IS_LOCAL" != "1" ] && [ -n "$DVC_REMOTE_P2P_URL" ]; then
    log_info "Data Plane: Configuring dynamic P2P remote to $DVC_REMOTE_P2P_URL..."
    PEER_REMOTE_URL="$DVC_REMOTE_P2P_URL/$TARGET_REPO/.dvc/cache/files/md5"

    docker_exec "dvc remote add -f peer_remote '$PEER_REMOTE_URL' --local"

    log_info "Fetching data from peer (best-effort P2P pull)..."
    rm -f /tmp/p2p_pull.log
    if docker_exec "dvc pull --force --allow-missing -r peer_remote" 2>/tmp/p2p_pull.log; then
        log_success "P2P transfer successful."
    else
        log_warn "P2P pull incomplete or failed."
        # Only attempt fallback if a default remote is actually configured
        if docker_exec "dvc remote list 2>/dev/null | head -1 | grep -q ."; then
            log_info "Attempting fallback pull from default remote..."
            if docker_exec "dvc pull --force --allow-missing" >>/tmp/p2p_pull.log 2>&1; then
                log_success "Fallback pull from default remote successful."
            else
                log_warn "Fallback pull also failed or incomplete. Details of the error:"
                if [ -s /tmp/p2p_pull.log ]; then
                    log_warn "--- DVC Pull Error Diagnostic Log ---"
                    tail -n 20 /tmp/p2p_pull.log | while read -r line; do
                        log_warn "  $line"
                    done
                    log_warn "-------------------------------------"
                else
                    log_warn "No detailed error log available."
                fi
            fi
        else
            log_info "No default DVC remote configured. Skipping fallback pull."
        fi
        log_info "dvc repro will regenerate missing stages (best-effort)."
    fi
fi

if [ "${SKIP_CODE_INVALIDATION:-0}" = "1" ]; then
    log_info "Skip-code mode active: Realigning dvc.lock for code-only changes..."
    docker_exec "python3 -u /cluster-ci/src/runner/dvc_realign.py --repo-dir . --commit" || log_warning "dvc_realign completed with warnings."
    log_info "Skipping dvc-viewer hash (code changes preserved without stage invalidation)."
else
    log_info "AST analysis via dvc-viewer..."
    docker_exec "dvc-viewer hash"
fi

if [ -n "$EXPOSED_PORT" ]; then
    log_info "Skipping secondary dvc-viewer container (Main container handles web application on port $VIEWER_PORT)."
else
    log_info "Launching live dvc-viewer server on port $VIEWER_PORT..."
    # Pour le viewer en background, on expose le port
    # IMPORTANT: On utilise --pid=container:${MAIN_CONTAINER_NAME} pour voir les processus du job principal
    docker rm -f "$VIEWER_CONTAINER_NAME" 2>/dev/null || true
    docker run --rm \
        $PLATFORM_FLAG \
        --name "$VIEWER_CONTAINER_NAME" \
        $COMMON_LABELS \
        --pid=container:${MAIN_CONTAINER_NAME} \
        --entrypoint "" \
        -v "$BASE_DIR/src/runner/runtime_tools_env.sh:/cluster-ci/src/runner/runtime_tools_env.sh:ro" \
        -v "$(pwd):/workspace" -w /workspace \
        -v "$HOME_CACHE_VOLUME:/home/user" \
        -p "$VIEWER_BIND_ADDRESS:$VIEWER_PORT:$VIEWER_PORT" \
        --ulimit memlock=-1 \
        --ulimit stack=67108864 \
        --ipc=host \
        --user "$(id -u):$(id -g)" -e HOME=/home/user \
        -e CLUSTER_CI_MODE=executor \
        $ENV_FILE_FLAG \
        -e DVC_NO_ANALYTICS="${DVC_NO_ANALYTICS:-}" \
        $DOCKER_IMAGE \
        bash -c "source /cluster-ci/src/runner/runtime_tools_env.sh && export PATH=/home/user/shims:\$PATH:/home/user/.local/bin && dvc-viewer --port $VIEWER_PORT" > "dvc-viewer.log" 2>&1 &
fi

log_info "Pre-flight Validation..."
# Run the validation script using uv to ensure dependencies (tomlkit) are present
docker_exec "uv run --with tomlkit python3 /cluster-ci/src/runner/validate_pyproject.py --ci"

log_info "DVC-Git-Helper: Injecting cache: false for metrics and plots..."
docker_exec "uv run --with ruamel.yaml python3 /cluster-ci/src/runner/dvc_git_helper.py inject"

log_info "Workspace Sanitizer: Purging stale outputs, running dvc checkout, and verifying lock hashes..."
docker_exec "python3 /cluster-ci/src/runner/workspace_sanitizer.py /workspace" || {
    log_error "Workspace sanitization or DVC integrity check failed! Aborting pipeline."
    exit 1
}

echo "===STAGE:setup:END==="
echo "===STAGE:dvc_repro:BEGIN==="

# Purge any lingering host guard marker from previous runs
rm -f "${HOST_GUARD_MARKER_FILE:-host_guard_killed.marker}" 2>/dev/null || true

log_info "Starting DVC Watchdog (background)..."
bash "$BASE_DIR/src/runner/dvc_watchdog.sh" "${MAIN_CONTAINER_NAME}" > dvc_watchdog.log 2>&1 &
WATCHDOG_PID=$!

# GPU VRAM / Host Memory Watchdog:
# On Unified Memory (GB10), Docker --memory enforces per-container RAM+VRAM, so pass 0 for soft VRAM
# limit to avoid false-killing stages due to host-wide OS/sibling memory while keeping 12GiB Host Reserve active.
GPU_WATCHDOG_PID=""
IS_UNIFIED_HOST=$(python3 -c 'import sys; from src.runner.host_guard import executor_host_profile, is_unified_memory_host; print("1" if is_unified_memory_host(executor_host_profile()) else "0")' 2>/dev/null || echo "0")
if [ "$IS_UNIFIED_HOST" = "1" ]; then
    log_info "Starting Unified Memory Host Reserve Watchdog (container ceiling enforced via cgroup)..."
    bash "$BASE_DIR/src/runner/gpu_watchdog.sh" "${MAIN_CONTAINER_NAME}" "0" > >(tee -a gpu_watchdog.log) 2>&1 &
    GPU_WATCHDOG_PID=$!
elif [ "$VRAM_LIMIT" != "0" ]; then
    log_info "Starting GPU VRAM Watchdog (limit: ${VRAM_LIMIT}GB)..."
    bash "$BASE_DIR/src/runner/gpu_watchdog.sh" "${MAIN_CONTAINER_NAME}" "$VRAM_LIMIT" > >(tee -a gpu_watchdog.log) 2>&1 &
    GPU_WATCHDOG_PID=$!
fi

log_info "Launching: dvc repro $DVC_ARGS via Docker"
# Smart dependency installation: only re-install if pyproject.toml/uv.lock changed.
# The smart_install.sh script hashes dependency files and caches the result in the
# persistent Docker volume. Skips entirely if nothing changed → saves ~3GB bandwidth.
if [ -f "pyproject.toml" ]; then
    EXEC_CMD="bash /cluster-ci/src/runner/smart_install.sh && python3 -u /cluster-ci/src/runner/dvc_iterative_repro.py $DVC_ARGS"
else
    EXEC_CMD="python3 -u /cluster-ci/src/runner/dvc_iterative_repro.py $DVC_ARGS"
fi

log_info "🚀 Live Terminal Streaming enabled. Piping logs to server..."
set +e
docker_exec "${EXEC_CMD}" 2>&1 | stdbuf -oL -eL tee tmate_execution.log
EXEC_RET=${PIPESTATUS[0]}
set -e

echo "===STAGE:dvc_repro:END==="
echo "===STAGE:sync:BEGIN==="

if [ -n "$WATCHDOG_PID" ]; then
    log_info "Stopping DVC Watchdog..."
    _kill_with_timeout "$WATCHDOG_PID" 5
fi
if [ -n "$GPU_WATCHDOG_PID" ]; then
    log_info "Stopping GPU Watchdog..."
    _kill_with_timeout "$GPU_WATCHDOG_PID" 5
    # Scope pkill strictly to this container's watchdog so packed sibling jobs (and timeout itself) are never matched
    timeout 5 pkill -9 -f "[g]pu_watchdog.sh ${MAIN_CONTAINER_NAME}" 2>/dev/null || true
fi

if [ -n "$EXEC_RET" ] && [ "$EXEC_RET" -ne 0 ]; then
    OOM_KILLED=$(timeout 10 docker inspect "${MAIN_CONTAINER_NAME}" --format '{{.State.OOMKilled}}' 2>/dev/null || echo "false")
    MARKER_FILE="${HOST_GUARD_MARKER_FILE:-host_guard_killed.marker}"
    HOST_GUARD_KILLED=false
    KILL_REASON=""
    if [ -f "$MARKER_FILE" ]; then
        HOST_GUARD_KILLED=true
        KILL_REASON=$(grep -oE '"reason": "[^"]+"' "$MARKER_FILE" 2>/dev/null | head -1 | cut -d'"' -f4)
        rm -f "$MARKER_FILE" 2>/dev/null || true
    elif [ -f gpu_watchdog.log ] && grep -qi "killed by host memory guard" gpu_watchdog.log 2>/dev/null; then
        HOST_GUARD_KILLED=true
    fi

    GPU_WATCHDOG_KILLED=false
    if [ -f gpu_watchdog.log ] && grep -q "VRAM limit exceeded" gpu_watchdog.log 2>/dev/null; then
        GPU_WATCHDOG_KILLED=true
    fi

    if [ "$HOST_GUARD_KILLED" = "true" ]; then
        EXEC_RET=137
        log_error "❌ Error: Job terminated by Host Memory Guard: ${KILL_REASON:-Host memory pressure reserve breached (MemAvailable < reserve)}."
    elif [ "$GPU_WATCHDOG_KILLED" = "true" ]; then
        EXEC_RET=137
        log_error "❌ Error: Job exceeded allocated REQUIRED_VRAM limit (${VRAM_LIMIT} GB) and was preemptively stopped by GPU Watchdog to protect the worker. Please decrease VRAM consumption or increase REQUIRED_VRAM in .cluster-ci"
    elif [ $EXEC_RET -eq 137 ] || [ "$OOM_KILLED" = "true" ]; then
        EXEC_RET=137
        log_error "❌ Error: node ${STAGE_NAME:-pipeline} killed due to out-of-memory (ram_gb=${RAM_LIMIT} GB ceiling); remedy: increase meta.cluster.ram_gb in dvc.yaml or REQUIRED_RAM in .cluster-ci"
    else
        log_error "Execution interrupted or failed (Exit code: $EXEC_RET). Forcing DVC sync before exiting..."
    fi
fi

log_info "DVC-Git-Helper: Syncing metrics and plots to Git..."
timeout 130 docker exec "${MAIN_CONTAINER_NAME}" bash -c "source /cluster-ci/src/runner/runtime_tools_env.sh && export PATH=/home/user/shims:\$PATH:/home/user/.local/bin && timeout -k 10 120 uv run --no-project --with ruamel.yaml python3 /cluster-ci/src/runner/dvc_git_helper.py sync" || log_warn "DVC-Git-Helper sync timed out or failed."

if [ "$IS_LOCAL" = "1" ]; then
    log_info "Local mode: returning declared DVC outputs to the headnode..."
    if ! timeout 610 docker exec "${MAIN_CONTAINER_NAME}" bash -c "source /cluster-ci/src/runner/runtime_tools_env.sh && export PATH=/home/user/shims:\$PATH:/home/user/.local/bin && timeout -k 10 600 uv run --no-project --with ruamel.yaml python3 /cluster-ci/src/runner/dvc_git_helper.py sync-local-results"; then
        log_error "Local result archive synchronization failed."
        if [ "$EXEC_RET" -eq 0 ]; then
            EXEC_RET=74
        fi
    fi
fi

# Note: Synchronous dvc push has been removed to avoid saturating network bandwidth.
# Lazy GC (in gc_orchestrator.py) now handles asynchronous backups when worker disk space falls below 100 GB.

echo "=========================================================================="
log_success "CLUSTER-CI: GitOps execution completed successfully."
echo "=========================================================================="

echo "===STAGE:sync:END==="

# Truncate log to max 2000 lines (erases beginning to keep the end)
if [ -f "$LOG_FILE" ]; then
    tail -n 2000 "$LOG_FILE" > "${LOG_FILE}.tmp"
    mv "${LOG_FILE}.tmp" "$LOG_FILE"
fi

if [ -n "$GITHUB_STEP_SUMMARY" ]; then
    log_info "Generating GitHub Step Summary (Markdown Report)..."
    echo "# 🧪 Cluster-CI Run Report" >> "$GITHUB_STEP_SUMMARY"
    echo "## 📊 DVC Metrics" >> "$GITHUB_STEP_SUMMARY"
    timeout 30 docker_exec "dvc metrics diff --md" >> "$GITHUB_STEP_SUMMARY" 2>/dev/null || echo "No metric changes or error." >> "$GITHUB_STEP_SUMMARY"
    
    echo "## 📈 DVC Plots" >> "$GITHUB_STEP_SUMMARY"
    timeout 30 docker_exec "dvc plots diff --md" >> "$GITHUB_STEP_SUMMARY" 2>/dev/null || echo "No plot changes or error." >> "$GITHUB_STEP_SUMMARY"
fi

if [ $EXEC_RET -ne 0 ]; then
    if [ $EXEC_RET -eq 137 ]; then
        # Already logged above (RAM or VRAM OOM), just exit
        true
    else
        log_error "Exiting with error code $EXEC_RET due to previous failure."
    fi
    exit $EXEC_RET
fi
