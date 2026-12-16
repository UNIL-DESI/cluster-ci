import socket
import os
import sys

_repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _repo_root not in sys.path:
    sys.path.insert(0, _repo_root)
_planner_dir = os.path.join(_repo_root, "src", "planner")
if _planner_dir not in sys.path:
    sys.path.insert(0, _planner_dir)

# Force IPv4 to prevent infinite hangs on broken IPv6 networks (common on headless servers)
old_getaddrinfo = socket.getaddrinfo
def new_getaddrinfo(*args, **kwargs):
    responses = old_getaddrinfo(*args, **kwargs)
    return [response for response in responses if response[0] == socket.AF_INET]
socket.getaddrinfo = new_getaddrinfo
# Set a global timeout for all socket operations to prevent infinite hangs
socket.setdefaulttimeout(20.0)
from flask import abort, Flask, request, jsonify, send_from_directory, Response, stream_with_context, session, url_for, redirect, render_template, send_file
try:
    from persistence import (
        init_db, get_db_conn, init_job_nodes_from_plan, update_dag_ready_states,
        mark_node_status, handle_missing_deps, record_runner_heartbeat,
        check_runner_heartbeat_timeouts, get_job_node, get_all_job_nodes,
        get_aggregated_job_status, handle_node_failure_or_retry
    )
    from defaults import (
        DEFAULT_DOCKER_IMAGE, DEFAULT_CPUS, DEFAULT_RAM_GB, DEFAULT_VRAM_GB,
        DEFAULT_STORAGE_GB, ALLOW_PACKING, OS_HEADROOM_GB,
        RUNNER_HEARTBEAT_TIMEOUT_S, MAX_WORKERS_PER_JOB, ALLOWED_RESOURCE_KEYS,
        resolve_max_runtime_hours
    )
    from scheduler_loop import (
        validate_plan, handle_next_node, is_unified_memory, is_worker_admissible_for_node,
        get_worker_total_gpus, get_worker_allocated_resources, classic_job_resources
    )
    from scheduling_order import (
        format_waiting_time, scheduling_node_sort_key, get_user_machine_counts,
        is_worker_eligible_for_node, scheduler_node_sort_key
    )
except ImportError:
    from src.scheduler.persistence import (
        init_db, get_db_conn, init_job_nodes_from_plan, update_dag_ready_states,
        mark_node_status, handle_missing_deps, record_runner_heartbeat,
        check_runner_heartbeat_timeouts, get_job_node, get_all_job_nodes,
        get_aggregated_job_status, handle_node_failure_or_retry
    )
    from src.scheduler.defaults import (
        DEFAULT_DOCKER_IMAGE, DEFAULT_CPUS, DEFAULT_RAM_GB, DEFAULT_VRAM_GB,
        DEFAULT_STORAGE_GB, ALLOW_PACKING, OS_HEADROOM_GB,
        RUNNER_HEARTBEAT_TIMEOUT_S, MAX_WORKERS_PER_JOB, ALLOWED_RESOURCE_KEYS,
        resolve_max_runtime_hours
    )
    from src.scheduler.scheduler_loop import (
        validate_plan, handle_next_node, is_unified_memory, is_worker_admissible_for_node,
        get_worker_total_gpus, get_worker_allocated_resources, classic_job_resources
    )
    from src.scheduler.scheduling_order import (
        format_waiting_time, scheduling_node_sort_key, get_user_machine_counts,
        is_worker_eligible_for_node, scheduler_node_sort_key
    )
try:
    from redaction import redact_secrets
    from service_url import validate_service_url
    from leaderboard import compute_leaderboard
except ImportError:
    from src.scheduler.redaction import redact_secrets
    from src.scheduler.service_url import validate_service_url
    from src.scheduler.leaderboard import compute_leaderboard
try:
    from runner.host_guard import (
        DEFAULT_PLACEMENT_PRIORITY, HEADNODE_PLACEMENT_PRIORITY
    )
except ImportError:
    from src.runner.host_guard import (
        DEFAULT_PLACEMENT_PRIORITY, HEADNODE_PLACEMENT_PRIORITY
    )
try:
    from runner.runtime_env import resolve_venv_executable
except ImportError:
    from src.runner.runtime_env import resolve_venv_executable
from authlib.integrations.flask_client import OAuth
import uuid
import datetime
import os
import shutil
import requests
import subprocess
import sys
import time
import threading
import concurrent.futures
import re
import json
import yaml
import hashlib
import hmac
import tempfile
import io
import base64
import zipfile
from urllib.parse import urlparse, urlencode
from dotenv import load_dotenv
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()

get_executable = resolve_venv_executable


def dvc_cmd() -> str:
    """Lazily resolves the dvc executable path or raises explicit FileNotFoundError."""
    return resolve_venv_executable("dvc")


def __getattr__(name: str):
    if name == "DVC_CMD":
        return dvc_cmd()
    if name == "UV_CMD":
        return resolve_venv_executable("uv")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 500 * 1024 * 1024  # Per-request guard; local transfers use smaller chunks.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
# Derive a stable secret_key from CLUSTER_TOKEN so sessions survive service restarts.
# os.urandom(24) would invalidate all sessions on every restart.
_token = os.environ.get("CLUSTER_TOKEN", "")
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or hashlib.sha256(f"flask-session-{_token}".encode()).digest()

oauth = OAuth(app)
oauth.register(
    name='github',
    client_id=os.environ.get('GITHUB_CLIENT_ID'),
    client_secret=os.environ.get('GITHUB_CLIENT_SECRET'),
    access_token_url='https://github.com/login/oauth/access_token',
    access_token_params=None,
    authorize_url='https://github.com/login/oauth/authorize',
    authorize_params=None,
    api_base_url='https://api.github.com/',
    client_kwargs={'scope': 'repo,user:email', 'timeout': 10.0},
)

FREE_SPACE_THRESHOLD_GB = 100
CLUSTER_TOKEN = os.environ.get("CLUSTER_TOKEN")
MAINTENANCE_MODE = False

def check_token():
    if not CLUSTER_TOKEN:
        return True # Default to no auth if not set
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        return False
    token = auth_header.split(" ")[1]
    return token == CLUSTER_TOKEN

def local_token_valid():
    return bool(CLUSTER_TOKEN) and hmac.compare_digest(
        request.headers.get('Authorization', '').encode(), f'Bearer {CLUSTER_TOKEN}'.encode()
    )


def local_session_proof():
    key = app.secret_key
    if isinstance(key, str):
        key = key.encode()
    return hmac.new(key, f'local-files:{CLUSTER_TOKEN}'.encode(), hashlib.sha256).hexdigest()


def local_files_authorized():
    return local_token_valid() or bool(CLUSTER_TOKEN and 'user' in session and hmac.compare_digest(
        str(session.get('local_files', '')).encode(), local_session_proof().encode()
    ))


def require_local_files():
    if local_files_authorized():
        return None
    if 'user' in session and request.accept_mimetypes.accept_html:
        return render_template('local_access.html'), 401
    return jsonify({"error": "Cluster token required for local files"}), 401


@app.route('/local-access', methods=['GET', 'POST'])
def local_access():
    if 'user' not in session:
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        token = request.form.get('cluster_token', '')
        if CLUSTER_TOKEN and hmac.compare_digest(token.encode(), CLUSTER_TOKEN.encode()):
            session['local_files'] = local_session_proof()
            return redirect(url_for('dashboard'))
        return render_template('local_access.html', error=True), 401
    return render_template('local_access.html')


def _git_auth_env(pat=None):
    """Build subprocess env for Git HTTPS auth via GIT_ASKPASS (never puts token in argv or .git/config)."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    token = pat or os.environ.get("GITHUB_PAT") or os.environ.get("GH_TOKEN")
    if token:
        askpass = os.path.join(_repo_root, "src", "runner", "git_askpass.sh")
        if os.path.isfile(askpass):
            env["CLUSTER_CI_GIT_TOKEN"] = token
            env["GIT_ASKPASS"] = askpass
    return env


def is_local_revision(repo, rev):
    if rev and (rev.startswith('local-') or rev.startswith('local-draft/')):
        return True
    with get_db_conn() as conn:
        row = conn.execute(
            'SELECT is_local FROM jobs WHERE repo = ? AND (commit_hash = ? OR branch = ?) ORDER BY created_at DESC LIMIT 1',
            (repo, rev, rev),
        ).fetchone()
    return bool(row and row['is_local'])


def local_worker(repo):
    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT w.service_url FROM jobs j JOIN workers w ON j.worker_id = w.worker_id "
            "WHERE j.repo = ? AND j.is_local = 1 AND w.status = 'online' ORDER BY j.created_at DESC LIMIT 1",
            (repo,),
        ).fetchone()
    return row['service_url'] if row else None


def local_worker_get(repo, endpoint, **params):
    worker = local_worker(repo)
    if not worker:
        return jsonify({"error": "Local workspace worker unavailable"}), 404
    target = worker + endpoint + '?' + urlencode(dict(repo=repo, local='1', **params))
    return proxy_request(target, local_worker_api=True)


@app.before_request
def require_token():
    # Runner control can return secrets and mutate job state. Unlike public
    # dashboard metadata, it must also fail closed if no token is configured.
    if request.endpoint in {'api_next_node', 'api_runner_heartbeat'} and not local_token_valid():
        return jsonify({"error": "Unauthorized"}), 401
    # Only protect API endpoints that workers or users use to modify state
    protected_endpoints = ['register_worker', 'submit_job', 'submit_maintenance_job', 'update_job_status', 'worker_poll', 'notify_cleanup', 'maintenance_on', 'maintenance_off', 'download_code', 'sync_results', 'get_job_results', 'create_local_transfer', 'upload_local_transfer_chunk', 'complete_local_transfer', 'delete_local_transfer']
    local_transfers = {'download_code', 'sync_results', 'get_job_results', 'get_local_node_results', 'get_preempt_checkpoint', 'create_local_transfer',
                       'upload_local_transfer_chunk', 'complete_local_transfer', 'delete_local_transfer'}
    if request.endpoint in local_transfers and not local_token_valid():
        return jsonify({"error": "Unauthorized"}), 401
    if request.endpoint in protected_endpoints:
        if not check_token():
            return jsonify({"error": "Unauthorized"}), 401


def cleanup_preempt_checkpoints(job_id):
    """Remove temporary GitOps preemption checkpoints after terminal job completion/failure."""
    cp_dir = _preempt_checkpoint_dir(job_id)
    if cp_dir and os.path.isdir(cp_dir):
        try:
            shutil.rmtree(cp_dir)
            app.logger.info(f"🧹 Cleaned up preemption checkpoints for job {job_id}")
        except Exception as e:
            app.logger.warning(f"Failed to cleanup preemption checkpoints for {job_id}: {e}")


def cleanup_local_archive(job_id_or_path):
    """Clean up uploaded local source code archive and preemption checkpoints after job completion or failure."""
    try:
        if isinstance(job_id_or_path, str) and os.path.exists(job_id_or_path) and job_id_or_path.endswith('.tar.gz'):
            os.remove(job_id_or_path)
            app.logger.info(f"🧹 Cleaned up local source archive: {job_id_or_path}")
        else:
            cleanup_preempt_checkpoints(job_id_or_path)
            with get_db_conn() as conn:
                cursor = conn.cursor()
                cursor.execute('SELECT local_archive_path FROM jobs WHERE job_id = ?', (job_id_or_path,))
                row = cursor.fetchone()
                if row and row['local_archive_path'] and os.path.exists(row['local_archive_path']):
                    os.remove(row['local_archive_path'])
                    app.logger.info(f"🧹 Cleaned up local source archive for job {job_id_or_path}: {row['local_archive_path']}")
    except Exception as e:
        app.logger.warning(f"Failed to cleanup local archive for {job_id_or_path}: {e}")


LOCAL_TRANSFER_CHUNK_SIZE = 32 * 1024 * 1024
LOCAL_TRANSFER_MAX_AGE_SECONDS = 24 * 60 * 60
LOCAL_RESULTS_MAX_AGE_SECONDS = 24 * 60 * 60
LOCAL_RESULT_PROTECTED_NAMES = {
    ".git",
    ".env",
    ".cluster-ci",
    ".cluster-ci-run.json",
    ".cluster-ci-logs",
}


def _transfer_root():
    return os.path.join(REPOS_DIR, "_local_transfers")


def _transfer_paths(transfer_id):
    try:
        normalized_id = str(uuid.UUID(transfer_id))
    except (ValueError, AttributeError):
        return None
    directory = os.path.join(_transfer_root(), normalized_id)
    return {
        "id": normalized_id,
        "directory": directory,
        "metadata": os.path.join(directory, "metadata.json"),
        "payload": os.path.join(directory, "payload.part"),
        "chunks": os.path.join(directory, "chunks"),
    }


def _write_transfer_metadata(paths, metadata):
    temp_path = paths["metadata"] + ".tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(metadata, handle, sort_keys=True)
    os.chmod(temp_path, 0o600)
    os.replace(temp_path, paths["metadata"])


def _load_transfer(transfer_id):
    paths = _transfer_paths(transfer_id)
    if not paths or not os.path.isfile(paths["metadata"]):
        return None, None
    try:
        with open(paths["metadata"], "r", encoding="utf-8") as handle:
            return paths, json.load(handle)
    except (OSError, ValueError):
        return None, None


def _cleanup_stale_local_transfers():
    root = _transfer_root()
    if not os.path.isdir(root):
        return
    cutoff = time.time() - LOCAL_TRANSFER_MAX_AGE_SECONDS
    for name in os.listdir(root):
        path = os.path.join(root, name)
        try:
            if os.path.isdir(path) and os.path.getmtime(path) < cutoff:
                shutil.rmtree(path)
        except OSError:
            continue


def _cleanup_stale_local_uploads():
    root = os.path.join(REPOS_DIR, "_local_uploads")
    if not os.path.isdir(root):
        return
    cutoff = time.time() - LOCAL_TRANSFER_MAX_AGE_SECONDS
    for name in os.listdir(root):
        path = os.path.join(root, name)
        try:
            if not os.path.isfile(path) or os.path.getmtime(path) >= cutoff:
                continue
            job_id = name.removesuffix('.tar.gz')
            with get_db_conn() as conn:
                job = conn.execute('SELECT status FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
            if job and job['status'] in ('pending', 'assigned', 'running'):
                continue
            os.remove(path)
        except OSError:
            continue


def _cleanup_stale_local_results():
    root = os.path.join(REPOS_DIR, "_local_results")
    if not os.path.isdir(root):
        return
    cutoff = time.time() - LOCAL_RESULTS_MAX_AGE_SECONDS
    for name in os.listdir(root):
        path = os.path.join(root, name)
        try:
            job_id = name.removesuffix('.zip')
            with get_db_conn() as conn:
                job = conn.execute('SELECT status FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
            if job and job['status'] in ('pending', 'assigned', 'running'):
                continue  # Active DAG handoff/checkpoints must not expire by age.
            if os.path.getmtime(path) >= cutoff:
                continue
            if os.path.isdir(path):
                shutil.rmtree(path)
            elif os.path.isfile(path):
                os.remove(path)
        except OSError:
            continue


def _cleanup_stale_preempt_checkpoints():
    root = os.path.join(REPOS_DIR, "_preempt_checkpoints")
    if not os.path.isdir(root):
        return
    cutoff = time.time() - LOCAL_RESULTS_MAX_AGE_SECONDS
    for name in os.listdir(root):
        path = os.path.join(root, name)
        try:
            with get_db_conn() as conn:
                job = conn.execute('SELECT status FROM jobs WHERE job_id = ?', (name,)).fetchone()
            if job and job['status'] in ('pending', 'assigned', 'running'):
                continue  # Active GitOps preemption checkpoints must not expire while job runs.
            if os.path.getmtime(path) >= cutoff:
                continue
            if os.path.isdir(path):
                shutil.rmtree(path)
            elif os.path.isfile(path):
                os.remove(path)
        except OSError:
            continue


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


@app.route('/api/local_transfers', methods=['POST'])
def create_local_transfer():
    data = request.get_json(silent=True) or {}
    purpose = data.get("purpose")
    if purpose not in ("source", "results", "node_results", "preempt_checkpoint"):
        return jsonify({"error": "Invalid transfer purpose"}), 400
    try:
        total_size = int(data.get("total_size"))
    except (TypeError, ValueError):
        return jsonify({"error": "total_size must be an integer"}), 400
    expected_sha256 = str(data.get("sha256") or "").lower()
    if total_size <= 0 or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
        return jsonify({"error": "A positive total_size and SHA-256 are required"}), 400

    job_id = data.get("job_id")
    if purpose in ('results', 'node_results') and not _local_results_paths(job_id)[0]:
        return jsonify({"error": "A valid job_id is required for result transfers"}), 400
    node_name = data.get('node_name')
    if purpose == 'node_results' and not _local_node_results_path(job_id, node_name):
        return jsonify({"error": "A local DAG node is required"}), 400
    if purpose == 'preempt_checkpoint' and not _preempt_checkpoint_node_path(job_id, node_name):
        return jsonify({"error": "A non-local DAG node is required for preemption checkpoints"}), 400

    _cleanup_stale_local_transfers()
    _cleanup_stale_local_results()
    _cleanup_stale_preempt_checkpoints()
    transfer_id = str(uuid.uuid4())
    paths = _transfer_paths(transfer_id)
    os.makedirs(paths["chunks"], mode=0o700)
    metadata = {
        "transfer_id": transfer_id,
        "purpose": purpose,
        "job_id": job_id if purpose != "source" else None,
        "node_name": node_name if purpose in ('node_results', 'preempt_checkpoint') else None,
        "total_size": total_size,
        "sha256": expected_sha256,
        "chunk_size": LOCAL_TRANSFER_CHUNK_SIZE,
        "created_at": time.time(),
        "completed": False,
    }
    _write_transfer_metadata(paths, metadata)
    with open(paths["payload"], "wb") as payload:
        payload.truncate(total_size)
    os.chmod(paths["payload"], 0o600)
    return jsonify({"transfer_id": transfer_id, "chunk_size": LOCAL_TRANSFER_CHUNK_SIZE}), 201


@app.route('/api/local_transfers/<transfer_id>/chunks/<int:chunk_index>', methods=['PUT'])
def upload_local_transfer_chunk(transfer_id, chunk_index):
    paths, metadata = _load_transfer(transfer_id)
    if not paths or metadata.get("completed"):
        return jsonify({"error": "Transfer not found or already completed"}), 404

    total_size = metadata["total_size"]
    chunk_size = metadata["chunk_size"]
    chunk_count = (total_size + chunk_size - 1) // chunk_size
    if chunk_index < 0 or chunk_index >= chunk_count:
        return jsonify({"error": "Chunk index out of range"}), 400
    expected_size = min(chunk_size, total_size - chunk_index * chunk_size)
    expected_hash = request.headers.get("X-Chunk-SHA256", "").lower()
    if not re.fullmatch(r"[a-f0-9]{64}", expected_hash):
        return jsonify({"error": "X-Chunk-SHA256 is required"}), 400

    fd, temp_path = tempfile.mkstemp(prefix=f".{chunk_index}.", dir=paths["chunks"])
    received = 0
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as destination:
            while True:
                block = request.stream.read(1024 * 1024)
                if not block:
                    break
                received += len(block)
                if received > expected_size:
                    return jsonify({"error": "Chunk exceeds expected size"}), 400
                digest.update(block)
                destination.write(block)
        if received != expected_size or digest.hexdigest() != expected_hash:
            return jsonify({"error": "Chunk size or SHA-256 mismatch"}), 400

        with open(paths["payload"], "r+b") as payload, open(temp_path, "rb") as source:
            payload.seek(chunk_index * chunk_size)
            shutil.copyfileobj(source, payload, length=1024 * 1024)
            payload.flush()
            os.fsync(payload.fileno())

        marker_path = os.path.join(paths["chunks"], f"{chunk_index:08d}.json")
        marker_temp = marker_path + ".tmp"
        with open(marker_temp, "w", encoding="utf-8") as marker:
            json.dump({"size": received, "sha256": expected_hash}, marker)
        os.replace(marker_temp, marker_path)
        os.utime(paths["directory"], None)
        return jsonify({"status": "ok", "chunk_index": chunk_index})
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


@app.route('/api/local_transfers/<transfer_id>/complete', methods=['POST'])
def complete_local_transfer(transfer_id):
    paths, metadata = _load_transfer(transfer_id)
    if not paths or metadata.get("completed"):
        return jsonify({"error": "Transfer not found or already completed"}), 404

    total_size = metadata["total_size"]
    chunk_size = metadata["chunk_size"]
    chunk_count = (total_size + chunk_size - 1) // chunk_size
    for chunk_index in range(chunk_count):
        marker_path = os.path.join(paths["chunks"], f"{chunk_index:08d}.json")
        if not os.path.isfile(marker_path):
            return jsonify({"error": f"Missing chunk {chunk_index}"}), 409

    if os.path.getsize(paths["payload"]) != total_size or _sha256_file(paths["payload"]) != metadata["sha256"]:
        return jsonify({"error": "Completed transfer failed size or SHA-256 verification"}), 400

    if metadata["purpose"] == "source":
        completed_path = os.path.join(paths["directory"], "source.tar.gz")
        os.replace(paths["payload"], completed_path)
        metadata["completed"] = True
        metadata["completed_path"] = completed_path
        _write_transfer_metadata(paths, metadata)
        shutil.rmtree(paths["chunks"], ignore_errors=True)
        return jsonify({"status": "ok", "transfer_id": transfer_id})

    if not zipfile.is_zipfile(paths["payload"]):
        return jsonify({"error": "Result transfer is not a valid ZIP archive"}), 400
    with zipfile.ZipFile(paths["payload"], "r") as archive:
        members = archive.infolist()
        for member in members:
            if not _safe_result_name(member.filename):
                return jsonify({"error": f"Unsafe archive member: {member.filename}"}), 400
            unix_mode = (member.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                return jsonify({"error": f"Symlink archive member is not allowed: {member.filename}"}), 400

    if metadata['purpose'] == 'node_results':
        result_zip_path = _local_node_results_path(metadata['job_id'], metadata['node_name'])
        if not result_zip_path:
            return jsonify({'error': 'Local node no longer exists'}), 404
    elif metadata['purpose'] == 'preempt_checkpoint':
        result_zip_path = _preempt_checkpoint_node_path(metadata['job_id'], metadata['node_name'])
        if not result_zip_path:
            return jsonify({'error': 'GitOps DAG node no longer exists'}), 404
    else:
        _, result_zip_path = _local_results_paths(metadata["job_id"])
    os.makedirs(os.path.dirname(result_zip_path), exist_ok=True)
    os.replace(paths["payload"], result_zip_path)
    if metadata['purpose'] == 'node_results':
        _, combined = _local_results_paths(metadata['job_id'])
        if os.path.exists(combined):
            os.unlink(combined)
    shutil.rmtree(paths["directory"], ignore_errors=True)
    return jsonify({"status": "ok", "archived_files": len(members)})


@app.route('/api/local_transfers/<transfer_id>', methods=['DELETE'])
def delete_local_transfer(transfer_id):
    paths = _transfer_paths(transfer_id)
    if not paths:
        return jsonify({"error": "Invalid transfer ID"}), 400
    shutil.rmtree(paths["directory"], ignore_errors=True)
    return jsonify({"status": "ok"})


def _consume_source_transfer(transfer_id, archive_destination):
    paths, metadata = _load_transfer(transfer_id)
    if (
        not paths
        or metadata.get("purpose") != "source"
        or not metadata.get("completed")
        or not os.path.isfile(metadata.get("completed_path", ""))
    ):
        return False
    os.replace(metadata["completed_path"], archive_destination)
    shutil.rmtree(paths["directory"], ignore_errors=True)
    return True

@app.route('/maintenance/on', methods=['POST'])
def maintenance_on():
    global MAINTENANCE_MODE
    MAINTENANCE_MODE = True
    return jsonify({"status": "ok", "maintenance": True})

@app.route('/maintenance/off', methods=['POST'])
def maintenance_off():
    global MAINTENANCE_MODE
    MAINTENANCE_MODE = False
    return jsonify({"status": "ok", "maintenance": False})

@app.route('/submit_maintenance_job', methods=['POST'])
def submit_maintenance_job():
    if request.is_json:
        data = request.get_json() or {}
    else:
        data = request.form.to_dict() if request.form else {}

    target_repo = data.get('target_repo') or data.get('repo') or 'UNIL-DESI/cluster-ci'
    branch = data.get('branch') or 'main'
    username = data.get('username')
    if not username and 'user' in session:
        username = session.get('user', {}).get('login')
    if not username:
        username = 'admin'

    description = data.get('description') or 'Cluster Maintenance Barrier & Node Update'
    max_runtime_hours = float(data.get('max_runtime_hours', 1.0))
    env_vars = data.get('env_vars') or {}
    if isinstance(env_vars, str):
        try:
            env_vars = json.loads(env_vars)
        except Exception:
            env_vars = {'description': env_vars}
    if isinstance(env_vars, dict):
        env_vars.setdefault('description', description)
        env_vars['is_maintenance'] = True
        env_vars['job_type'] = 'maintenance'

    job_id = str(uuid.uuid4())

    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO jobs (
                job_id, repo, branch, commit_hash, ram_required_gb, vram_required_gb,
                max_runtime_hours, exposed_port, custom_web_app, gh_run_id,
                required_hashes, gh_token, env_vars, username, allowed_workers,
                status, is_local, job_type, is_maintenance
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, 'maintenance', 1)
        ''', (
            job_id, target_repo, branch, None, 0.0, 0.0,
            max_runtime_hours, None, 0, None,
            json.dumps([]), None, json.dumps(env_vars), username, None
        ))
        conn.commit()

    app.logger.info(f"🛠️ [MAINTENANCE] Queued maintenance job {job_id} for {target_repo}@{branch} by {username}")
    return jsonify({
        "job_id": job_id,
        "status": "pending",
        "job_type": "maintenance",
        "is_maintenance": 1,
        "repo": target_repo,
        "branch": branch,
        "message": "Maintenance barrier queued successfully"
    }), 201

@app.route('/register_worker', methods=['POST'])
@app.route('/heartbeat', methods=['POST'])
@app.route('/api/worker/heartbeat', methods=['POST'])
def register_worker():
    data = request.json or {}
    worker_id = data.get('worker_id')
    hostname = data.get('hostname')
    service_url = data.get('service_url')
    if service_url:
        try:
            validate_service_url(service_url)
        except ValueError as e:
            app.logger.error(f"Rejected worker registration {worker_id!r}: {e}")
            return jsonify({"error": f"Invalid service_url: {e}"}), 400
    total_ram_gb = data.get('total_ram_gb')
    total_storage_gb = data.get('total_storage_gb')
    available_storage_gb = data.get('available_storage_gb')
    total_vram_gb = data.get('total_vram_gb')
    gpu_count = data.get('gpu_count')
    gpu_name = data.get('gpu_name')
    available_vram_gb = data.get('available_vram_gb', 0)

    # W4 Capacités & Docker images (A13)
    cpus = data.get('cpus') or 4
    ram_gb = data.get('ram_gb')
    if ram_gb is None and total_ram_gb is not None:
        ram_gb = total_ram_gb
    vram_per_gpu = data.get('vram_per_gpu')
    if isinstance(vram_per_gpu, (list, dict)):
        vram_per_gpu = json.dumps(vram_per_gpu)
    unified_memory = 1 if data.get('unified_memory') else 0
    arch = data.get('arch') or 'x86_64'
    disk_free_gb = data.get('disk_free_gb')
    if disk_free_gb is None:
        disk_free_gb = available_storage_gb if available_storage_gb is not None else (total_storage_gb or 0.0)
    role = data.get('role') or 'worker'
    docker_images = data.get('docker_images')
    if isinstance(docker_images, (dict, list)):
        docker_images = json.dumps(docker_images)

    # Détermination de la priorité de placement (A13)
    prio = data.get('placement_priority')
    if prio is None:
        prio = data.get('priority')
    if prio is not None:
        try:
            prio = int(prio)
        except (ValueError, TypeError):
            prio = None
    if prio is None:
        is_hn = (
            data.get('is_headnode') is True
            or str(role).strip().lower() in ('headnode', 'headnode_worker', 'master')
        )
        prio = HEADNODE_PLACEMENT_PRIORITY if is_hn else DEFAULT_PLACEMENT_PRIORITY

    available_ram_gb = data.get('available_ram_gb')
    if available_ram_gb is None:
        available_ram_gb = total_ram_gb

    with get_db_conn() as conn:
        cursor = conn.cursor()
        # available_ram_gb is dynamically derived in /workers, while the DB column tracks
        # latest reported physical availability so raw DB inspections never stay stale/negative.
        cursor.execute('''
            INSERT INTO workers (
                worker_id, hostname, service_url,
                total_ram_gb, available_ram_gb, total_storage_gb, available_storage_gb,
                total_vram_gb, gpu_count, gpu_name, available_vram_gb,
                cpus, ram_gb, vram_per_gpu, unified_memory, arch, disk_free_gb, role, placement_priority, docker_images,
                last_seen, status
            )
            VALUES (
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, '{}'),
                CURRENT_TIMESTAMP, 'online'
            )
            ON CONFLICT(worker_id) DO UPDATE SET
                hostname = excluded.hostname,
                service_url = excluded.service_url,
                total_ram_gb = excluded.total_ram_gb,
                available_ram_gb = excluded.available_ram_gb,
                total_storage_gb = excluded.total_storage_gb,
                available_storage_gb = excluded.available_storage_gb,
                total_vram_gb = excluded.total_vram_gb,
                gpu_count = excluded.gpu_count,
                gpu_name = excluded.gpu_name,
                available_vram_gb = excluded.available_vram_gb,
                cpus = COALESCE(excluded.cpus, workers.cpus),
                ram_gb = COALESCE(excluded.ram_gb, workers.ram_gb),
                vram_per_gpu = COALESCE(excluded.vram_per_gpu, workers.vram_per_gpu),
                unified_memory = COALESCE(excluded.unified_memory, workers.unified_memory),
                arch = COALESCE(excluded.arch, workers.arch),
                disk_free_gb = COALESCE(excluded.disk_free_gb, workers.disk_free_gb),
                role = COALESCE(excluded.role, workers.role),
                placement_priority = COALESCE(excluded.placement_priority, workers.placement_priority),
                docker_images = COALESCE(excluded.docker_images, workers.docker_images, '{}'),
                last_seen = CURRENT_TIMESTAMP,
                status = 'online'
        ''', (
            worker_id, hostname, service_url,
            total_ram_gb, available_ram_gb, total_storage_gb, available_storage_gb,
            total_vram_gb, gpu_count, gpu_name, available_vram_gb,
            cpus, ram_gb, vram_per_gpu, unified_memory, arch, disk_free_gb, role, prio, docker_images
        ))
        
        # If a worker re-registers (is_startup=True), it restarted. During a zero-disruption
        # hot-reload (`cluster-update --hot`), the worker re-adopts live executors BEFORE its
        # first heartbeat and reports them in `active_runners`. Never fail or requeue those
        # surviving runners/jobs, or the scheduler will spawn duplicate attempts!
        is_startup = data.get('is_startup', False)
        if is_startup:
            adopted_runners = data.get('active_runners') or []
            adopted_runner_ids = sorted({
                str(r.get('runner_id'))
                for r in adopted_runners
                if isinstance(r, dict) and r.get('runner_id')
            })
            adopted_job_ids = sorted({
                str(r.get('job_id'))
                for r in adopted_runners
                if isinstance(r, dict) and r.get('job_id')
            })
            if adopted_runner_ids or adopted_job_ids:
                app.logger.info(
                    f"🔄 [HOT-RELOAD] Worker {hostname} ({worker_id}) re-registered with "
                    f"{len(adopted_runner_ids)} surviving runner(s) / {len(adopted_job_ids)} job(s); preserving live DB state."
                )

            if adopted_job_ids:
                job_ph = ",".join(["?"] * len(adopted_job_ids))
                cursor.execute(f'''
                    UPDATE jobs
                    SET status = 'failed', exit_code = COALESCE(exit_code, -98)
                    WHERE worker_id = ? AND status = 'running' AND (parallel_mode = 0 OR parallel_mode IS NULL)
                    AND job_id NOT IN ({job_ph})
                ''', (worker_id, *adopted_job_ids))
            else:
                cursor.execute('''
                    UPDATE jobs
                    SET status = 'failed', exit_code = COALESCE(exit_code, -98)
                    WHERE worker_id = ? AND status = 'running' AND (parallel_mode = 0 OR parallel_mode IS NULL)
                ''', (worker_id,))

            if adopted_runner_ids:
                run_ph = ",".join(["?"] * len(adopted_runner_ids))
                cursor.execute(f'''
                    UPDATE job_nodes
                    SET status = 'ready', worker_id = NULL, runner_id = NULL, gpu_ids = '[]', gpu_indices = '[]'
                    WHERE worker_id = ? AND status IN ('running', 'preempting')
                    AND (runner_id IS NULL OR runner_id NOT IN ({run_ph}))
                    AND job_id IN (SELECT job_id FROM jobs WHERE status IN ('pending', 'assigned', 'running'))
                ''', (worker_id, *adopted_runner_ids))
            else:
                cursor.execute('''
                    UPDATE job_nodes
                    SET status = 'ready', worker_id = NULL, runner_id = NULL, gpu_ids = '[]', gpu_indices = '[]'
                    WHERE worker_id = ? AND status IN ('running', 'preempting')
                    AND job_id IN (SELECT job_id FROM jobs WHERE status IN ('pending', 'assigned', 'running'))
                ''', (worker_id,))

            cursor.execute('''
                UPDATE job_nodes
                SET status = 'blocked', worker_id = NULL, runner_id = NULL, gpu_ids = '[]', gpu_indices = '[]'
                WHERE status IN ('ready', 'pending', 'running', 'preempting')
                AND job_id IN (SELECT job_id FROM jobs WHERE status IN ('failed', 'completed'))
            ''')

            if adopted_job_ids:
                job_ph = ",".join(["?"] * len(adopted_job_ids))
                cursor.execute(f'''
                    UPDATE jobs
                    SET status = 'pending', worker_id = NULL,
                        home_worker = CASE WHEN home_worker = ? THEN NULL ELSE home_worker END,
                        active_workers = CASE WHEN home_worker = ? THEN '[]' ELSE active_workers END
                    WHERE worker_id = ? AND status = 'assigned'
                    AND job_id NOT IN ({job_ph})
                ''', (worker_id, worker_id, worker_id, *adopted_job_ids))
                cursor.execute(f'''
                    UPDATE workers SET assigned_job_id = NULL
                    WHERE worker_id = ? AND (assigned_job_id IS NULL OR assigned_job_id NOT IN ({job_ph}))
                ''', (worker_id, *adopted_job_ids))
            else:
                cursor.execute('''
                    UPDATE jobs
                    SET status = 'pending', worker_id = NULL,
                        home_worker = CASE WHEN home_worker = ? THEN NULL ELSE home_worker END,
                        active_workers = CASE WHEN home_worker = ? THEN '[]' ELSE active_workers END
                    WHERE worker_id = ? AND status = 'assigned'
                ''', (worker_id, worker_id, worker_id))
                cursor.execute('UPDATE workers SET assigned_job_id = NULL WHERE worker_id = ?', (worker_id,))
        
        conn.commit()

    return jsonify({"status": "ok"})

def cancel_job_cleanly(job_id, exit_code=-15, reason="unspecified"):
    """
    Cancels a job cleanly:
    - If pending: updates DB status to failed, exit_code = exit_code.
    - If assigned or running: contacts worker to kill containers, cancels GH Action (best effort), updates DB status to failed.
    """
    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT j.*, w.service_url
            FROM jobs j
            LEFT JOIN workers w ON j.worker_id = w.worker_id
            WHERE j.job_id = ?
        ''', (job_id,))
        job = cursor.fetchone()

    if not job:
        app.logger.warning(f"🔍 cancel_job_cleanly({job_id}): job not found in DB. reason={reason}")
        return False

    job = dict(job)  # Convert sqlite3.Row to dict for .get() support

    status = job['status']
    job_repo = job.get('repo', '?')
    job_branch = job.get('branch', '?')
    job_user = job.get('username', '?')
    app.logger.info(f"🛑 cancel_job_cleanly({job_id}): status={status}, repo={job_repo}, branch={job_branch}, user={job_user}, exit_code={exit_code}, reason={reason}")

    if status not in ['pending', 'assigned', 'running']:
        app.logger.info(f"🛑 cancel_job_cleanly({job_id}): skipped — status '{status}' is not cancellable")
        return False

    # 1. Worker cancellation if active on worker(s)
    worker_urls = set()
    if job.get('parallel_mode'):
        try:
            active_ids = json.loads(job.get('active_workers') or '[]')
        except Exception:
            active_ids = []
        if job.get('home_worker') and job['home_worker'] not in active_ids:
            active_ids.append(job['home_worker'])
        if active_ids:
            with get_db_conn() as conn:
                cursor = conn.cursor()
                placeholders = ','.join(['?'] * len(active_ids))
                cursor.execute(f'SELECT service_url FROM workers WHERE worker_id IN ({placeholders})', active_ids)
                for row in cursor.fetchall():
                    if row['service_url']:
                        worker_urls.add(row['service_url'])
    elif status in ['assigned', 'running'] and job.get('service_url'):
        worker_urls.add(job['service_url'])

    for s_url in worker_urls:
        try:
            app.logger.info(f"🛑 cancel_job_cleanly({job_id}): sending /cancel to worker {s_url}")
            requests.post(f"{s_url}/cancel/{job_id}", timeout=10)
        except Exception as e:
            app.logger.error(f"Failed to send cancel to worker {s_url} for job {job_id}: {e}")

    # Si job en parallel_mode, basculer tous les nœuds non terminés à 'blocked'
    if job.get('parallel_mode'):
        with get_db_conn() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                UPDATE job_nodes
                SET status = 'blocked', gpu_ids = '[]', gpu_indices = '[]'
                WHERE job_id = ? AND status NOT IN ('done', 'skipped')
            ''', (job_id,))
            cursor.execute('DELETE FROM runner_heartbeats WHERE job_id = ?', (job_id,))
            cursor.execute('UPDATE workers SET assigned_job_id = NULL WHERE assigned_job_id = ?', (job_id,))
            conn.commit()

    # 2. GHA cancellation (best effort)
    if job.get('gh_run_id'):
        try:
            repo = job['repo']
            run_id = job['gh_run_id']
            gh_token = job.get('gh_token') or os.environ.get("GITHUB_PAT")
            if gh_token:
                headers = {
                    "Authorization": f"token {gh_token}",
                    "Accept": "application/vnd.github.v3+json"
                }
                gh_url = f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/cancel"
                app.logger.info(f"🛑 cancel_job_cleanly({job_id}): cancelling GHA run {run_id} for {repo}")
                requests.post(gh_url, headers=headers, timeout=5)
        except Exception as e:
            app.logger.error(f"Failed to cancel GH Action for job {job_id}: {e}")

    # 3. Update DB
    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            UPDATE jobs
            SET status = 'failed', exit_code = ?, finished_at = CURRENT_TIMESTAMP, gpu_ids = '[]'
            WHERE job_id = ?
        ''', (exit_code, job_id))
        conn.commit()

    _stop_detached_log_relay(job_id)
    cleanup_local_archive(job_id)
    app.logger.info(f"🛑 cancel_job_cleanly({job_id}): done — job marked as failed")
    return True

@app.route('/submit_job', methods=['POST'])
def submit_job():
    if MAINTENANCE_MODE:
        return jsonify({"error": "Service Unavailable: Maintenance Mode Active"}), 503

    if request.is_json:
        data = request.get_json() or {}
    else:
        data = request.form.to_dict() if request.form else {}

    is_local_val = data.get('is_local', False)
    is_local = bool(is_local_val and str(is_local_val).lower() in ['true', '1'])

    repo = data.get('repo')
    branch = data.get('branch')
    username = data.get('username')
    commit_hash = data.get('commit_hash')
    ram_required_gb = data.get('ram_required_gb', 0)
    max_runtime_hours = data.get('max_runtime_hours')
    exposed_port = data.get('exposed_port')
    vram_required_gb = data.get('vram_required_gb', 0)
    custom_web_app = data.get('custom_web_app', False)
    if isinstance(custom_web_app, str):
        custom_web_app = custom_web_app.lower() in ['true', '1']
    job_type = data.get('job_type', 'compute')
    is_maintenance_val = data.get('is_maintenance', False)
    is_maintenance = 1 if (is_maintenance_val and str(is_maintenance_val).lower() in ['true', '1']) or job_type == 'maintenance' else 0
    if is_maintenance:
        job_type = 'maintenance'
    allowed_workers = data.get('allowed_workers')  # List of hostnames to restrict execution
    if isinstance(allowed_workers, str):
        try:
            allowed_workers = json.loads(allowed_workers)
        except Exception:
            allowed_workers = [w.strip() for w in allowed_workers.split(',') if w.strip()]
    gh_run_id = data.get('gh_run_id')
    gh_token = data.get('gh_token')
    env_vars = data.get('env_vars') # Dictionary of secrets
    if isinstance(env_vars, str):
        try:
            env_vars = json.loads(env_vars)
        except Exception:
            env_vars = None

    skip_code_val = data.get('skip_code_invalidation')
    if skip_code_val and str(skip_code_val).lower() in ['true', '1']:
        if not isinstance(env_vars, dict):
            env_vars = {}
        env_vars["SKIP_CODE_INVALIDATION"] = "1"

    plan = data.get('plan')
    parallel_mode_flag = data.get('parallel_mode')
    parallel_stages_flag = str(data.get('PARALLEL_STAGES', '')).lower() in ['true', '1']
    parallel_mode = 1 if (plan or parallel_mode_flag or parallel_stages_flag) else 0

    if plan:
        try:
            validate_plan(plan)
        except ValueError as val_err:
            app.logger.error(f"❌ Rejet de soumission: plan invalide pour {repo}@{branch}: {val_err}")
            return jsonify({"error": f"Invalid execution plan: {val_err}"}), 400

    job_id = str(uuid.uuid4())
    local_archive_path = None

    if is_local:
        # Local job mode: assign local-draft/{username} branch and save source archive
        if username:
            branch = f"local-draft/{username}"
        elif not branch or not branch.startswith("local-draft/"):
            branch = "local-draft/anonymous"

        gh_run_id = None  # No GitHub Action associated with local jobs

        # Process source archive upload
        LOCAL_UPLOADS_DIR = os.path.join(REPOS_DIR, "_local_uploads")
        os.makedirs(LOCAL_UPLOADS_DIR, exist_ok=True)
        archive_dest = os.path.join(LOCAL_UPLOADS_DIR, f"{job_id}.tar.gz")

        source_transfer_id = data.get('source_transfer_id')
        if not source_transfer_id or not _consume_source_transfer(source_transfer_id, archive_dest):
            return jsonify({"error": "A completed source_transfer_id is required for local jobs"}), 400
        local_archive_path = archive_dest

        required_hashes = []
    else:
        # Standard GHA / Git mode: reuse pre-extracted dvc.lock MD5 hashes from submit_job when provided
        # (avoids cloning 100+ MB repositories synchronously inside /submit_job). Fallback: blobless sparse clone.
        supplied_hashes = data.get("required_hashes")
        if isinstance(supplied_hashes, list) and all(isinstance(h, str) for h in supplied_hashes):
            required_hashes = list(set(supplied_hashes))
        else:
            required_hashes = []
            repo_url = f"https://github.com/{repo}.git"

            # Prioritize token from submit_job (gh_token) over local GITHUB_PAT
            pat = gh_token or os.environ.get("GITHUB_PAT")
            git_env = _git_auth_env(pat)

            tmp_dir = tempfile.mkdtemp()
            try:
                # Blobless sparse shallow clone to fetch ONLY dvc.lock (avoids downloading all repo blobs)
                subprocess.run(
                    ["git", "-c", "credential.helper=", "clone", "--depth", "1", "--filter=blob:none", "--sparse", "--branch", branch, repo_url, tmp_dir],
                    check=True, capture_output=True, timeout=30, env=git_env
                )
                res = subprocess.run(
                    ["git", "-c", "credential.helper=", "sparse-checkout", "set", "--no-cone", "/dvc.lock"],
                    cwd=tmp_dir, capture_output=True, timeout=10, env=git_env
                )
                if res.returncode == 0:
                    lock_path = os.path.join(tmp_dir, "dvc.lock")
                    if os.path.exists(lock_path):
                        with open(lock_path, 'r', encoding='utf-8', errors='ignore') as f:
                            content = f.read()
                            # Extract MD5 hashes
                            required_hashes = list(set(re.findall(r'md5:\s*([a-f0-9]{32})', content)))
            except Exception as e:
                app.logger.error(f"Metadata extraction failed for {repo}@{branch}: {e}")
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

    # 1. AUTO-CANCELLATION: Automatically cancel active jobs according to branch category
    # - Draft branches (cluster-draft/* or local-draft/*): Cancel active draft jobs
    #   for the same USERNAME — one active draft run per user at a time.
    # - Non-draft branches (main, feature/*, etc.): Only cancel PENDING jobs on the same repo+branch.
    jobs_to_cancel = []
    cancel_reasons = {}  # job_id -> reason string for tracing
    app.logger.info(f"📋 [AUTO-CANCEL] New submission: repo={repo}, branch={branch}, user={username}, is_local={is_local}")

    if branch:
        try:
            with get_db_conn() as conn:
                cursor = conn.cursor()
                if branch.startswith("local-draft/"):
                    if username:
                        cursor.execute('''
                            SELECT job_id, repo, branch, username, status FROM jobs
                            WHERE username = ? AND branch LIKE 'local-draft/%'
                            AND status IN ('pending', 'assigned', 'running')
                        ''', (username,))
                        active_jobs = cursor.fetchall()
                        app.logger.info(f"📋 [AUTO-CANCEL] Local draft mode: found {len(active_jobs)} active local draft job(s) for user={username}")
                        for aj in active_jobs:
                            aj_id = aj['job_id']
                            aj_repo = aj['repo'] or '?'
                            aj_status = aj['status']
                            jobs_to_cancel.append(aj_id)
                            cancel_reasons[aj_id] = f"local_draft:same_user (user={username}, repo={aj_repo}, status={aj_status})"
                elif branch.startswith("cluster-draft/"):
                    if username:
                        cursor.execute('''
                            SELECT job_id, repo, branch, username, status FROM jobs
                            WHERE username = ? AND branch LIKE 'cluster-draft/%'
                            AND status IN ('pending', 'assigned', 'running')
                        ''', (username,))
                        active_jobs = cursor.fetchall()
                        app.logger.info(f"📋 [AUTO-CANCEL] Cluster draft mode: found {len(active_jobs)} active draft job(s) for user={username} (cross-repo)")
                        for aj in active_jobs:
                            aj_id = aj['job_id']
                            aj_repo = aj['repo'] or '?'
                            aj_status = aj['status']
                            jobs_to_cancel.append(aj_id)
                            cancel_reasons[aj_id] = f"draft:same_user_cross_repo (user={username}, repo={aj_repo}, status={aj_status})"
                    else:
                        app.logger.warning("📋 [AUTO-CANCEL] Draft branch submitted without username — cannot perform cross-repo cancellation")
                else:
                    if username:
                        cursor.execute('''
                            SELECT job_id, branch, username, status FROM jobs
                            WHERE repo = ? AND branch = ? AND status = 'pending' AND username = ?
                        ''', (repo, branch, username))
                    else:
                        cursor.execute('''
                            SELECT job_id, branch, username, status FROM jobs
                            WHERE repo = ? AND branch = ? AND status = 'pending'
                        ''', (repo, branch))
                    active_jobs = cursor.fetchall()
                    app.logger.info(f"📋 [AUTO-CANCEL] Branch mode: found {len(active_jobs)} pending job(s) for {repo}@{branch}")
                    for aj in active_jobs:
                        aj_id = aj['job_id']
                        aj_status = aj['status']
                        jobs_to_cancel.append(aj_id)
                        cancel_reasons[aj_id] = f"branch:replace_pending (repo={repo}, branch={branch})"
        except Exception as e:
            app.logger.error(f"Error identifying active jobs to cancel: {e}")

    # Cancel identified jobs cleanly outside the active insertion transaction to prevent SQLite locks
    if jobs_to_cancel:
        cancel_details = ', '.join(f"{jid} ({cancel_reasons.get(jid, '?')})" for jid in jobs_to_cancel)
        app.logger.info(f"📋 [AUTO-CANCEL] Cancelling {len(jobs_to_cancel)} job(s): {cancel_details}")
    else:
        app.logger.info(f"📋 [AUTO-CANCEL] No jobs to cancel")
    for j_id in jobs_to_cancel:
        try:
            cancel_job_cleanly(j_id, exit_code=-15, reason=cancel_reasons.get(j_id, "auto-cancel"))
        except Exception as e:
            app.logger.error(f"Failed to auto-cancel job {j_id}: {e}")

    # Inject cancelled job IDs into env_vars for log notification
    if jobs_to_cancel:
        if not env_vars:
            env_vars = {}
        env_vars["CLUSTER_CANCELLED_RUNS"] = ",".join(jobs_to_cancel)

    raw_prio = data.get("priority") or data.get("scheduling_priority") or "normal"
    if isinstance(raw_prio, str):
        scheduling_priority = raw_prio.strip().lower()
    else:
        scheduling_priority = "normal"
    if scheduling_priority not in ("high", "normal", "low", "extra_low"):
        return jsonify({"error": f"Invalid priority: {raw_prio}. Must be 'high', 'normal', 'low', or 'extra_low'"}), 400

    if not is_maintenance:
        try:
            max_runtime_hours = resolve_max_runtime_hours(max_runtime_hours, scheduling_priority)
        except ValueError as rt_err:
            return jsonify({"error": str(rt_err)}), 400

    # 2. Insert new job
    plan_json_str = json.dumps(plan) if plan else None
    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO jobs (
                job_id, repo, branch, commit_hash, ram_required_gb, vram_required_gb,
                max_runtime_hours, exposed_port, custom_web_app, gh_run_id, required_hashes,
                gh_token, env_vars, username, allowed_workers, status, is_local,
                local_archive_path, job_type, is_maintenance, parallel_mode, plan_json, active_workers,
                scheduling_priority
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            job_id, repo, branch, commit_hash, ram_required_gb, vram_required_gb,
            max_runtime_hours, exposed_port, 1 if custom_web_app else 0, gh_run_id,
            json.dumps(required_hashes), gh_token, json.dumps(env_vars) if env_vars else None,
            username, json.dumps(allowed_workers) if allowed_workers else None,
            1 if is_local else 0, local_archive_path, job_type, is_maintenance,
            parallel_mode, plan_json_str, "[]",
            scheduling_priority
        ))
        conn.commit()

    if plan:
        if "defaults" not in plan or not isinstance(plan["defaults"], dict):
            plan["defaults"] = {}
        if not plan["defaults"].get("priority"):
            plan["defaults"]["priority"] = scheduling_priority
        if scheduling_priority != "normal":
            for n in plan.get("nodes", []):
                if n.get("scheduling_priority") in (None, "normal") and n.get("resources", {}).get("priority") in (None, "normal"):
                    n["scheduling_priority"] = scheduling_priority

        # Filtrage sous-DAG STAGES (Bug 11 / Lot F)
        stages_filter = None
        if env_vars and isinstance(env_vars, dict) and env_vars.get("STAGES"):
            stages_filter = env_vars["STAGES"]
        elif data.get("stages"):
            stages_filter = data["stages"]
        elif data.get("STAGES"):
            stages_filter = data["STAGES"]
        elif data.get("target_stages"):
            stages_filter = data["target_stages"]

        if stages_filter:
            try:
                from src.planner.stage_plan import filter_plan_to_stages
            except ImportError:
                from stage_plan import filter_plan_to_stages
            plan = filter_plan_to_stages(plan, stages_filter, mark_skipped=True)

        init_job_nodes_from_plan(job_id, plan)

    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT status FROM jobs WHERE job_id = ?', (job_id,))
        job_row = cursor.fetchone()
        submitted_status = job_row['status'] if job_row and 'status' in job_row.keys() else 'pending'

    return jsonify({
        "job_id": job_id,
        "status": submitted_status,
        "scheduling_priority": scheduling_priority,
        "required_hashes_count": len(required_hashes),
        "is_local": 1 if is_local else 0,
        "job_type": job_type,
        "is_maintenance": is_maintenance,
        "parallel_mode": parallel_mode,
        "nodes_count": len(plan.get("nodes", [])) if plan else 0
    })

@app.route('/workers', methods=['GET'])
@app.route('/list_workers', methods=['GET'])
def list_workers():
    with get_db_conn() as conn:
        cursor = conn.cursor()
        # available_ram_gb is now a derived state: Total - 2GB (OS margin) - Sum of RAM required by active jobs
        cursor.execute('''
            SELECT
                worker_id, hostname, service_url, total_ram_gb,
                (total_ram_gb - 2.0 - (
                    SELECT COALESCE(SUM(ram_required_gb), 0)
                    FROM jobs
                    WHERE worker_id = workers.worker_id AND status IN ('running', 'assigned')
                )) as available_ram_gb,
                total_storage_gb, available_storage_gb, total_vram_gb, available_vram_gb, gpu_count, gpu_name, last_seen, status,
                cpus, ram_gb, vram_per_gpu, unified_memory, arch, disk_free_gb, docker_images, role
            FROM workers
        ''')
        workers = [dict(row) for row in cursor.fetchall()]
        for w in workers:
            if w.get('docker_images') and isinstance(w['docker_images'], str):
                try:
                    w['docker_images'] = json.loads(w['docker_images'])
                except Exception as e:
                    app.logger.warning(f"Could not parse docker_images JSON for worker {w.get('worker_id')}: {e}")
            if w.get('vram_per_gpu') and isinstance(w['vram_per_gpu'], str):
                try:
                    w['vram_per_gpu'] = json.loads(w['vram_per_gpu'])
                except Exception as e:
                    app.logger.warning(f"Could not parse vram_per_gpu JSON for worker {w.get('worker_id')}: {e}")
            alloc = get_worker_allocated_resources(conn, w['worker_id'])
            w['gpus_total'] = get_worker_total_gpus(w)
            w['gpus_allocated'] = len(alloc.get('allocated_gpu_ids', []))
            w['gpu_holders'] = alloc.get('gpu_holders', {})
    return jsonify(workers)

@app.route('/scheduler_status', methods=['GET'])
def scheduler_status():
    """
    Exposes a detailed public view of the cluster scheduler state:
    - Active workers with their current running/assigned jobs.
    - Pending jobs queue with resource requirements and waiting times.
    """
    with get_db_conn() as conn:
        cursor = conn.cursor()
        
        # 1. Fetch all workers and dynamically attach any active job currently running or assigned
        cursor.execute('''
            SELECT worker_id, hostname, service_url, total_ram_gb, total_vram_gb, gpu_count, gpu_name, status, last_seen, vram_per_gpu, unified_memory
            FROM workers
        ''')
        workers_list = [dict(row) for row in cursor.fetchall()]
        
        for w in workers_list:
            if w.get('vram_per_gpu') and isinstance(w['vram_per_gpu'], str):
                try:
                    w['vram_per_gpu'] = json.loads(w['vram_per_gpu'])
                except Exception:
                    pass
            alloc = get_worker_allocated_resources(conn, w['worker_id'])
            w['gpus_total'] = get_worker_total_gpus(w)
            w['gpus_allocated'] = len(alloc.get('allocated_gpu_ids', []))
            w['gpu_holders'] = alloc.get('gpu_holders', {})
            cursor.execute('''
                SELECT job_id, repo, branch, username, ram_required_gb, max_runtime_hours, status, created_at, started_at, runtime_anchor_at, scheduling_priority, is_local, job_type, is_maintenance
                FROM jobs
                WHERE worker_id = ? AND status IN ('running', 'assigned')
                LIMIT 1
            ''', (w['worker_id'],))
            job = cursor.fetchone()
            if job:
                w['active_job'] = dict(job)
            else:
                w['active_job'] = None
                
        # 2. Fetch the pending queue ordered by priority (maintenance first, then FIFO)
        cursor.execute('''
            SELECT job_id, repo, branch, username, ram_required_gb, max_runtime_hours, scheduling_priority, status, created_at, is_local, job_type, is_maintenance
            FROM jobs
            WHERE status = 'pending'
            ORDER BY (CASE WHEN job_type = 'maintenance' OR is_maintenance = 1 THEN 0 ELSE 1 END) ASC, created_at ASC
        ''')
        pending_queue = [dict(row) for row in cursor.fetchall()]
        
    return jsonify(redact_secrets({
        "workers": workers_list,
        "queue": pending_queue
    }))

@app.route('/job_status/<job_id>', methods=['GET'])
def job_status(job_id):
    with get_db_conn() as conn:
        if job_id == "_legacy_check":
            from src.runner.registry_recovery import project_has_active_jobs
            repo_q = request.args.get("repo", "")
            is_local_q = request.args.get("is_local", "0") == "1"
            has_active = project_has_active_jobs(conn, repo_q, is_local_q) if repo_q else True
            return jsonify({
                "job_id": "_legacy_check",
                "status": "completed",
                "project_has_active_jobs": bool(has_active),
            })

        cursor = conn.cursor()
        cursor.execute('''
            SELECT j.*, w.service_url as worker_service_url
            FROM jobs j
            LEFT JOIN workers w ON j.worker_id = w.worker_id
            WHERE j.job_id = ?
        ''', (job_id,))
        job = cursor.fetchone()
        if not job:
            return jsonify({"error": "Job not found"}), 404

        job_dict = dict(job)
        from src.runner.registry_recovery import project_has_active_jobs
        job_dict['project_has_active_jobs'] = project_has_active_jobs(
            conn, job_dict['repo'], bool(job_dict.get('is_local'))) if job_dict.get('repo') else True
        cursor.execute('SELECT COUNT(*) AS cnt FROM job_nodes WHERE job_id = ?', (job_id,))
        count_row = cursor.fetchone()
        has_dag_nodes = bool(count_row and count_row["cnt"] > 0)
        if job_dict.get("parallel_mode") == 1 or has_dag_nodes:
            raw_job_status = job_dict.get("status")
            agg_status = get_aggregated_job_status(job_id)
            if agg_status:
                job_dict["status"] = agg_status
            cursor.execute('''
                SELECT n.node_name, n.status, n.worker_id, w.hostname as worker_hostname, n.runner_id, n.image, n.priority,
                       n.duration_s, n.exit_code, n.error_message, n.stale, n.stale_reason,
                       n.attempt, n.retry_count, n.failure_reason, n.cas_transfers,
                       n.preempt_count, n.preempted_by, n.preempted_at
                FROM job_nodes n
                LEFT JOIN workers w ON n.worker_id = w.worker_id
                WHERE n.job_id = ?
                ORDER BY n.priority DESC, n.node_name ASC
            ''', (job_id,))
            raw_nodes = cursor.fetchall()
            nodes_list = []
            for r in raw_nodes:
                nd = dict(r)
                nd["name"] = nd["node_name"]
                nd["machine"] = nd.get("worker_hostname") or nd["worker_id"]
                nd["worker_hostname"] = nd.get("worker_hostname")
                nd["duration"] = nd["duration_s"]
                nd["attempt"] = nd.get("attempt") or 0
                nd["attempts"] = nd.get("attempt") or 0
                nd["retry_count"] = nd.get("retry_count") or 0
                nd["preempt_count"] = nd.get("preempt_count") or 0
                nd["preempted_by"] = nd.get("preempted_by")
                nd["preempted_at"] = nd.get("preempted_at")
                raw_cas = nd.get("cas_transfers")
                if raw_cas and isinstance(raw_cas, str):
                    try:
                        nd["cas_transfers"] = json.loads(raw_cas)
                    except Exception:
                        nd["cas_transfers"] = []
                elif not raw_cas:
                    nd["cas_transfers"] = []
                nodes_list.append(nd)
            job_dict["nodes"] = nodes_list
            job_dict["waiting_for_worker"] = bool(
                job_dict.get("started_at") is None
                and raw_job_status in ("pending", "assigned")
                and job_dict.get("status") not in ("completed", "failed")
                and not any(n["status"] in ("running", "done", "failed") for n in nodes_list)
            )
            job_dict["nodes_summary"] = [
                {
                    "name": n["name"],
                    "status": n["status"],
                    "machine": n["machine"],
                    "duration": n["duration"],
                    "attempt": n.get("attempt", 0),
                    "attempts": n.get("attempts", 0),
                    "retry_count": n.get("retry_count", 0),
                    "preempt_count": n.get("preempt_count", 0),
                    "failure_reason": n.get("failure_reason"),
                }
                for n in nodes_list
            ]
            try:
                headnode_base = request.host_url.rstrip('/') if request else ""
                if headnode_base:
                    job_dict["worker_service_url"] = headnode_base
            except Exception:
                pass
            if not job_dict.get("error_message"):
                for n in nodes_list:
                    if n.get("error_message"):
                        job_dict["error_message"] = n["error_message"]
                        break
        else:
            if job_dict.get("status") == "failed" and job_dict.get("exit_code") == 137:
                if not job_dict.get("error_message"):
                    job_dict["error_message"] = "OOMKilled: Job exceeded memory limit and was killed by system OOM Killer (Exit code 137)"

        return jsonify(redact_secrets(job_dict))

@app.route('/api/jobs/<job_id>/download_code', methods=['GET'])
def download_code(job_id):
    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT local_archive_path, is_local FROM jobs WHERE job_id = ?', (job_id,))
        job = cursor.fetchone()
    if not job or not job['is_local']:
        return jsonify({"error": "Not a local job"}), 404
    archive_path = job['local_archive_path']
    if not archive_path or not os.path.exists(archive_path):
        return jsonify({"error": "Archive not found"}), 404
    return send_file(
        archive_path,
        mimetype='application/gzip',
        as_attachment=True,
        download_name=f"{job_id}.tar.gz"
    )

def _local_results_paths(job_id):
    try:
        normalized_job_id = str(uuid.UUID(job_id))
    except (ValueError, AttributeError):
        return None, None
    local_results_dir = os.path.join(REPOS_DIR, "_local_results")
    return (
        os.path.join(local_results_dir, normalized_job_id),
        os.path.join(local_results_dir, f"{normalized_job_id}.zip"),
    )


def _safe_result_name(file_name):
    normalized = str(file_name or '').replace('\\', '/')
    raw_parts = [part for part in normalized.split('/') if part not in ('', '.')]
    if not normalized or normalized.startswith('/') or '..' in raw_parts:
        return None
    clean_name = os.path.normpath(normalized).replace('\\', '/')
    if clean_name in ('', '.') or clean_name == '..' or clean_name.startswith('../'):
        return None
    first_part = clean_name.split('/', 1)[0]
    if first_part in LOCAL_RESULT_PROTECTED_NAMES or first_part.startswith('.env.'):
        return None
    return clean_name


def _local_node_results_path(job_id, node_name):
    directory, _ = _local_results_paths(job_id)
    if not directory or not isinstance(node_name, str):
        return None
    with get_db_conn() as conn:
        node = conn.execute('SELECT j.is_local FROM job_nodes n JOIN jobs j ON j.job_id=n.job_id '
                            'WHERE n.job_id=? AND n.node_name=?', (job_id, node_name)).fetchone()
    if not node or not node['is_local']:
        return None
    return os.path.join(directory, '.nodes', hashlib.sha256(node_name.encode()).hexdigest() + '.zip')


def _preempt_checkpoint_dir(job_id):
    try:
        normalized_job_id = str(uuid.UUID(str(job_id)))
    except (ValueError, AttributeError):
        return None
    return os.path.join(REPOS_DIR, "_preempt_checkpoints", normalized_job_id)


def _preempt_checkpoint_node_path(job_id, node_name):
    directory = _preempt_checkpoint_dir(job_id)
    if not directory or not isinstance(node_name, str):
        return None
    with get_db_conn() as conn:
        node = conn.execute('SELECT j.is_local FROM job_nodes n JOIN jobs j ON j.job_id=n.job_id '
                            'WHERE n.job_id=? AND n.node_name=?', (job_id, node_name)).fetchone()
    if not node or node['is_local']:
        return None
    return os.path.join(directory, hashlib.sha256(node_name.encode()).hexdigest() + '.zip')


@app.route('/api/jobs/<job_id>/preempt_checkpoints/<path:node_name>', methods=['GET'])
def get_preempt_checkpoint(job_id, node_name):
    path = _preempt_checkpoint_node_path(job_id, node_name)
    if not path or not os.path.isfile(path):
        return jsonify({'error': 'Preemption checkpoint unavailable'}), 404
    os.utime(os.path.dirname(path), None)
    return send_file(path, mimetype='application/zip')


@app.route('/api/jobs/<job_id>/node_results/<path:node_name>', methods=['GET'])
def get_local_node_results(job_id, node_name):
    path = _local_node_results_path(job_id, node_name)
    if not path or not os.path.isfile(path):
        return jsonify({'error': 'Local node results unavailable'}), 404
    os.utime(os.path.dirname(os.path.dirname(path)), None)
    return send_file(path, mimetype='application/zip')


@app.route('/api/jobs/<job_id>/sync_results', methods=['POST'])
def sync_results(job_id):
    job_results_dir, _ = _local_results_paths(job_id)
    if not job_results_dir:
        return jsonify({"error": "Invalid job ID"}), 400
    os.makedirs(job_results_dir, exist_ok=True)

    if request.files:
        count = 0
        for key, file_obj in request.files.items(multi=True):
            file_name = file_obj.filename or key
            clean_name = _safe_result_name(file_name)
            if not clean_name:
                continue
            dest_path = os.path.join(job_results_dir, clean_name)
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            file_obj.save(dest_path)
            count += 1
        return jsonify({"status": "ok", "synced_files": count})
    elif request.is_json:
        data = request.get_json() or {}
        files_dict = data.get("files", {})
        count = 0
        for rel_path, b64_content in files_dict.items():
            clean_name = _safe_result_name(rel_path)
            if not clean_name:
                continue
            dest_path = os.path.join(job_results_dir, clean_name)
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with open(dest_path, "wb") as f:
                f.write(base64.b64decode(b64_content))
            count += 1
        return jsonify({"status": "ok", "synced_files": count})
    else:
        return jsonify({"error": "No files or json payload provided"}), 400


@app.route('/api/jobs/<job_id>/results', methods=['GET', 'DELETE'])
def get_job_results(job_id):
    job_results_dir, zip_file_path = _local_results_paths(job_id)
    if not job_results_dir:
        return jsonify({"error": "Invalid job ID"}), 400

    if request.method == 'DELETE':
        if os.path.exists(zip_file_path):
            os.remove(zip_file_path)
        if os.path.isdir(job_results_dir):
            shutil.rmtree(job_results_dir)
        return jsonify({"status": "ok"})

    nodes_dir = os.path.join(job_results_dir, '.nodes')
    if os.path.isdir(nodes_dir):
        # Assemble on disk, streaming large checkpoints instead of nesting ZIP
        # files or holding their contents in memory. One archive per DAG node
        # prevents concurrent producers from replacing one another's results.
        import yaml
        fd, temporary = tempfile.mkstemp(suffix='.zip', dir=os.path.dirname(zip_file_path))
        os.close(fd)
        locks = {'schema': '2.0', 'stages': {}}
        try:
            with zipfile.ZipFile(temporary, 'w', zipfile.ZIP_DEFLATED, compresslevel=1) as combined:
                written = set()
                for name in sorted(os.listdir(nodes_dir)):
                    if not name.endswith('.zip'):
                        continue
                    with zipfile.ZipFile(os.path.join(nodes_dir, name)) as node_zip:
                        node_lock = yaml.safe_load(node_zip.read('dvc.lock')) or {}
                        locks['stages'].update(node_lock.get('stages') or {})
                        for item in node_zip.infolist():
                            if item.filename == 'dvc.lock' or item.is_dir():
                                continue
                            if item.filename in written:
                                raise ValueError('DAG nodes declare overlapping result paths')
                            written.add(item.filename)
                            with node_zip.open(item) as source, combined.open(item.filename, 'w', force_zip64=True) as target:
                                shutil.copyfileobj(source, target, 1024 * 1024)
                combined.writestr('dvc.lock', yaml.safe_dump(locks))
            os.replace(temporary, zip_file_path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    if os.path.exists(zip_file_path):
        os.utime(zip_file_path, None)
        return send_file(
            zip_file_path,
            mimetype='application/zip',
            as_attachment=True,
            download_name=f"results_{job_id[:8]}.zip"
        )
    elif os.path.exists(job_results_dir) and os.listdir(job_results_dir):
        memory_file = io.BytesIO()
        with zipfile.ZipFile(memory_file, 'w', zipfile.ZIP_DEFLATED) as zf:
            for root, _, files in os.walk(job_results_dir):
                for file in files:
                    full_path = os.path.join(root, file)
                    rel_path = os.path.relpath(full_path, job_results_dir)
                    zf.write(full_path, rel_path)
        memory_file.seek(0)
        return send_file(
            memory_file,
            mimetype='application/zip',
            as_attachment=True,
            download_name=f"results_{job_id[:8]}.zip"
        )
    else:
        return jsonify({"error": "No results found for this job"}), 404

@app.route('/worker_poll/<worker_id>', methods=['GET'])
def worker_poll(worker_id):
    """
    Interrogation périodique par un worker pour obtenir une tâche assignée.

    ========================================================================
    CONTRAT OFFICIEL CLUSTER-CI v3 (à destination de W2 / W4 / W8) :
    ========================================================================
    Lorsqu'un worker interroge GET /worker_poll/<worker_id> :
    
    1. Si un job est assigné en mode parallèle (parallel_mode == 1) :
       Le headnode renvoie un objet JSON avec les champs suivants :
       {
           "status": "assigned",
           "job_id": "<job_id_uuid>",
           "parallel_mode": 1,
           "is_local": 0 | 1,
           "role": "executor",
           "repo": "<owner/repo>",
           "branch": "<branch_name>",
           "commit_hash": "<commit_hash>",
           "gh_token": "<gh_token>",
           "env_vars": "<json_string_env_vars>",
           "home_worker": "<home_worker_id>",
           "is_home_worker": true | false,
           "default_image": "nvcr.io/nvidia/pytorch:26.05-py3"
       }
       Le worker_agent (W4) lance run_research_pipeline.sh (W2) avec
       CLUSTER_CI_PARALLEL_MODE=1. L'exécuteur démarre ensuite sa boucle en
       appelant POST /api/jobs/<job_id>/next_node avec {"node": null, "status": null}.

    2. Si un job est assigné en mode classique (parallel_mode == 0) :
       Renvoie la ligne jobs complète au format dictionnaire JSON (100% rétrocompatible).

    3. Si aucun job n'est assigné :
       { "status": "no_job" }
    ========================================================================
    """
    active_jobs_param = request.args.get("active_jobs", "")
    active_jobs_from_worker = set(j.strip() for j in active_jobs_param.split(",") if j.strip())
    active_job_counts_param = request.args.get("active_job_counts", "")
    active_job_counts = {}
    for entry in active_job_counts_param.split(","):
        if ":" in entry:
            jid_part, cnt_part = entry.rsplit(":", 1)
            jid_part = jid_part.strip()
            if jid_part and cnt_part.strip().isdigit():
                active_job_counts[jid_part] = int(cnt_part.strip())

    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM workers WHERE worker_id = ?", (worker_id,))
        worker_row_obj = cursor.fetchone()
        worker_row = dict(worker_row_obj) if worker_row_obj else None
        worker_alloc = get_worker_allocated_resources(conn, worker_id) if worker_row else None
        cursor.execute('''
            SELECT j.* FROM jobs j
            WHERE (
                j.worker_id = ?
                OR j.job_id = (SELECT assigned_job_id FROM workers WHERE worker_id = ?)
                OR j.active_workers LIKE ?
            )
            AND j.status IN ('assigned', 'running')
            ORDER BY (CASE 
                WHEN j.job_id = (SELECT assigned_job_id FROM workers WHERE worker_id = ?) THEN 0
                WHEN j.scheduling_priority = 'high' THEN 1
                WHEN j.scheduling_priority = 'normal' OR j.scheduling_priority IS NULL THEN 2
                WHEN j.scheduling_priority = 'low' THEN 3
                WHEN j.scheduling_priority = 'extra_low' THEN 4
                ELSE 2
            END) ASC, j.created_at ASC
        ''', (worker_id, worker_id, f'%"{worker_id}"%', worker_id))
        jobs = cursor.fetchall()

        selected_job = None
        for job_row in jobs:
            job_dict = dict(job_row)
            if job_dict.get('preempting'):
                continue
            j_id = job_dict["job_id"]
            is_parallel = (job_dict.get("parallel_mode") == 1)
            if j_id in active_jobs_from_worker:
                if not is_parallel:
                    continue
                # Prevent runner fork-bombing: never spawn an extra runner for the same job
                # on this worker if at least one runner for this job is still bootstrapping
                # (e.g. downloading a local archive) or idle in action='wait'.
                active_runners_for_job = active_job_counts.get(j_id, 1)
                cursor.execute(
                    "SELECT COUNT(*) FROM job_nodes WHERE job_id = ? AND worker_id = ? AND status = 'running'",
                    (j_id, worker_id)
                )
                running_on_worker = cursor.fetchone()[0]
                if active_runners_for_job > running_on_worker:
                    continue
                # Also verify there is at least one ready node actually admissible on this worker now.
                cursor.execute("SELECT resources FROM job_nodes WHERE job_id = ? AND status = 'ready'", (j_id,))
                ready_rows = cursor.fetchall()
                if not ready_rows:
                    continue
                if worker_row is not None:
                    has_admissible_ready = False
                    for rr in ready_rows:
                        n_res = json.loads(rr["resources"]) if rr["resources"] else {}
                        n_res.setdefault("job_id", j_id)
                        if is_worker_admissible_for_node(worker_row, n_res, allocated=worker_alloc):
                            has_admissible_ready = True
                            break
                    if not has_admissible_ready:
                        continue
            selected_job = job_dict
            break

        if selected_job:
            if selected_job.get("parallel_mode") == 1:
                return jsonify({
                    "status": "assigned",
                    "job_id": selected_job["job_id"],
                    "parallel_mode": 1,
                    # The worker selects local archive startup and protected
                    # workspace paths from this flag, including in parallel mode.
                    "is_local": selected_job["is_local"],
                    "role": "executor",
                    "repo": selected_job["repo"],
                    "branch": selected_job["branch"],
                    "commit_hash": selected_job["commit_hash"],
                    "gh_token": selected_job.get("gh_token"),
                    "env_vars": selected_job.get("env_vars"),
                    "home_worker": selected_job.get("home_worker"),
                    "is_home_worker": (worker_id == selected_job.get("home_worker")),
                    "default_image": DEFAULT_DOCKER_IMAGE,
                    "max_runtime_hours": selected_job.get("max_runtime_hours"),
                    "scheduling_priority": selected_job.get("scheduling_priority") or "normal",
                    "runtime_anchor_at": selected_job.get("runtime_anchor_at"),
                })
            else:
                return jsonify(selected_job)
        else:
            return jsonify({"status": "no_job"})

@app.route('/api/jobs/<job_id>/next_node', methods=['POST'])
def api_next_node(job_id):
    """
    Endpoint pivot d'ordonnancement par nœuds pour les exécuteurs de branche (W2/W4).
    Reçoit le résultat du nœud précédent et renvoie la prochaine action :
    'run' | 'switch_image' | 'yield' | 'finish' | 'wait'
    """
    data = request.get_json() or {}
    data["job_id"] = job_id
    response = handle_next_node(data)
    return jsonify(response)

@app.route('/api/jobs/<job_id>/runner_heartbeat', methods=['POST'])
def api_runner_heartbeat(job_id):
    """
    Enregistre le heartbeat régulier d'un runner pour un job (toutes les 15s).
    """
    data = request.get_json() or {}
    runner_id = data.get("runner_id")
    worker = data.get("worker")
    current_node = data.get("current_node")
    if not runner_id or not worker:
        return jsonify({"error": "runner_id and worker are required"}), 400
    record_runner_heartbeat(job_id, runner_id, worker, current_node)
    return jsonify({"status": "ok"})

_detached_log_relays = {}
_detached_log_relays_lock = threading.Lock()
_RELAY_CHANNEL_RE = re.compile(r"^[A-Za-z0-9_.-]{4,128}$")


def _stop_detached_log_relay(job_id):
    """Terminate any detached Headnode ppng.io log relay spawned for a GHA-handed-off job."""
    with _detached_log_relays_lock:
        proc = _detached_log_relays.pop(job_id, None)
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass


def _start_detached_log_relay(job_id, commit_sha, log_offset=0):
    """Spawn a detached Headnode log_stream_relay.py for a non-local job after GHA timeout handoff."""
    channel_id = str(commit_sha or "").strip()
    if not _RELAY_CHANNEL_RE.match(channel_id):
        raise ValueError(f"Invalid relay channel_id: {commit_sha!r}")

    with get_db_conn() as conn:
        row = conn.execute(
            "SELECT is_local, status FROM jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
    if not row:
        return False, "Job not found", 404
    if row["is_local"]:
        return False, "ppng.io log relay is strictly forbidden for --local jobs", 400
    if row["status"] in ("completed", "failed"):
        return False, "Job already terminated", 200

    relay_script = os.path.join(_repo_root, "src", "runner", "log_stream_relay.py")
    if not os.path.isfile(relay_script):
        return False, "log_stream_relay.py not found on Headnode", 500

    with _detached_log_relays_lock:
        for existing_jid, existing_proc in list(_detached_log_relays.items()):
            if existing_proc.poll() is not None:
                _detached_log_relays.pop(existing_jid, None)
        cur = _detached_log_relays.get(job_id)
        if cur is not None and cur.poll() is None:
            return True, "Detached log relay already running", 200

        safe_jid = re.sub(r"[^a-zA-Z0-9_-]", "-", str(job_id))
        relay_log_file = os.path.join(tempfile.gettempdir(), f"cluster_detached_relay_{safe_jid}.log")
        internal_url = os.environ.get(
            "HEADNODE_INTERNAL_URL",
            f"http://127.0.0.1:{os.environ.get('HEADNODE_PORT', '5000')}",
        )
        cmd = [
            sys.executable, "-u", relay_script,
            "--log-file", relay_log_file,
            "--channel-id", channel_id,
            "--headnode-url", internal_url,
            "--job-id", str(job_id),
            "--initial-log-offset", str(max(0, int(log_offset or 0))),
            "--cleanup-log-file",
        ]
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        _detached_log_relays[job_id] = proc
    app.logger.info(f"📡 Started detached Headnode log relay (pid={proc.pid}) for job {job_id} on channel {channel_id[:12]}...")
    return True, "Detached Headnode log relay started", 200


@app.route('/update_job_status', methods=['POST'])
def update_job_status():
    data = request.json
    job_id = data.get('job_id')

    # Handle GHA detachment (non-draft branch workflow replacement or GHA timeout handoff).
    # We clear gh_run_id so clean_ghosts won't kill the still-running worker job.
    if data.get('detach_gha'):
        with get_db_conn() as conn:
            cursor = conn.cursor()
            cursor.execute('UPDATE jobs SET gh_run_id = NULL WHERE job_id = ?', (job_id,))
            conn.commit()
        if data.get('handoff_log_relay'):
            commit_sha = data.get('commit_sha')
            if not commit_sha:
                with get_db_conn() as conn:
                    r = conn.execute('SELECT commit_hash FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
                    commit_sha = r['commit_hash'] if r else None
            try:
                ok, msg, code = _start_detached_log_relay(job_id, commit_sha, log_offset=data.get('log_offset', 0))
            except ValueError as err:
                return jsonify({"error": str(err)}), 400
            if not ok and code >= 400:
                return jsonify({"error": msg}), code
            app.logger.info(f"🔗 GHA timeout handoff complete for job {job_id} ({msg})")
            return jsonify({"status": "ok", "message": msg, "relay_handed_off": bool(ok)}), 200
        app.logger.info(f"🔗 GHA detached from job {job_id} (worker job continues)")
        return jsonify({"status": "ok", "message": "GHA run detached, worker job preserved"})

    status = data.get('status')
    exit_code = data.get('exit_code')
    commit_hash = data.get('commit_hash')
    viewer_port = data.get('viewer_port')

    with get_db_conn() as conn:
        cursor = conn.cursor()
        
        cursor.execute('SELECT * FROM jobs WHERE job_id = ?', (job_id,))
        job = cursor.fetchone()
        if not job:
            return jsonify({"error": "Job not found"}), 404

        job_dict = dict(job)
        current_status = job_dict['status']
        if current_status in ('failed', 'completed'):
            return jsonify({'status': 'ignored', 'message': 'Job already terminated'}), 200

        has_nodes = cursor.execute('SELECT 1 FROM job_nodes WHERE job_id=? LIMIT 1', (job_id,)).fetchone()
        if not job_dict.get('parallel_mode') and not has_nodes:
            caller_runner = data.get('runner_id')
            caller_worker = data.get('worker_id') or data.get('worker')
            if current_status == 'pending' and (job_dict.get('preempt_count') or 0) > 0:
                # The stopped executor may finish its log-streamer join after
                # the cleanup thread has acknowledged and requeued it. No
                # executor owns a pending job; ignore all late status reports.
                return jsonify({'status': 'ignored', 'message': 'Classic job awaits a new assignment'}), 200
            if job_dict.get('preempting'):
                if caller_runner != job_dict.get('runner_id') or caller_worker != job_dict.get('worker_id'):
                    return jsonify({'error': 'Preemption acknowledgement does not match the runner'}), 409
                if status in ('completed', 'done') and exit_code == 0:
                    cursor.execute('UPDATE jobs SET preempting=0 WHERE job_id=?', (job_id,))
                    status = 'completed'  # Natural completion wins a preemption race.
                elif data.get('failure_reason') == 'JobPreempted' and status == 'failed':
                    cursor.execute("""
                        UPDATE jobs SET status='pending', worker_id=NULL, runner_id=NULL,
                            gpu_ids='[]', preempting=0, preempt_count=COALESCE(preempt_count,0)+1,
                            runtime_anchor_at=NULL,
                            exit_code=NULL, finished_at=NULL, error_message=NULL, failure_reason=NULL
                        WHERE job_id=?
                    """, (job_id,))
                    cursor.execute('UPDATE workers SET assigned_job_id=NULL WHERE worker_id=? AND assigned_job_id=?',
                                   (caller_worker, job_id))
                    cursor.execute('DELETE FROM runner_heartbeats WHERE job_id=? AND runner_id=?', (job_id, caller_runner))
                    conn.commit()
                    return jsonify({'status': 'ok', 'message': 'Classic job preempted and requeued'}), 200
                else:
                    return jsonify({'status': 'ignored', 'message': 'Waiting for physical preemption acknowledgement'}), 200
            elif data.get('failure_reason') == 'JobPreempted':
                return jsonify({'status': 'ignored', 'message': 'No matching pending preemption'}), 200
            elif caller_runner and job_dict.get('runner_id') and caller_runner != job_dict['runner_id']:
                return jsonify({'error': 'Status update belongs to an earlier runner'}), 409
            if status == 'running' and caller_runner:
                cursor.execute('UPDATE jobs SET runner_id=COALESCE(runner_id,?) WHERE job_id=?', (caller_runner,job_id))

        # Interception explicite et prioritaire des nœuds en état 'preempting' :
        # Doit s'exécuter AVANT toute logique d'annulation sur exit_code négatif (ex: SIGTERM -15 ou SIGKILL -9).
        cursor.execute('''
            SELECT node_name, status, retry_count, preempted_by, runner_id, worker_id, exit_code
            FROM job_nodes
            WHERE job_id = ? AND status = 'preempting'
        ''', (job_id,))
        preempting_nodes = cursor.fetchall()
        if not preempting_nodes and data.get('failure_reason') == 'JobPreempted':
            # Retrying a lost HTTP acknowledgement must not cancel or requeue
            # the stage again after its stop has already been processed.
            return jsonify({'status': 'ignored', 'message': 'No matching pending preemption'}), 200

        if preempting_nodes and status in ['failed', 'completed', 'done']:
            caller_worker = data.get('worker_id') or data.get('worker')
            caller_runner = data.get('runner_id')
            matched_nodes = []
            if caller_runner:
                matched_nodes = [p for p in preempting_nodes if p[4] == caller_runner]
            if not caller_runner and caller_worker:
                matched_nodes = [p for p in preempting_nodes if p[5] == caller_worker]
            if not matched_nodes:
                return jsonify({'error': 'Preemption acknowledgement does not match the runner'}), 409

            for p_row in matched_nodes:
                p_name = p_row[0]
                p_preempted_by = p_row[3]
                if p_row[6] == 0 or ((status in ['completed', 'done']) and (exit_code == 0 or exit_code is None)):
                    # Le succès naturel prévaut
                    cursor.execute('''
                        UPDATE job_nodes
                        SET status = 'done', exit_code = 0, finished_at = CURRENT_TIMESTAMP
                        WHERE job_id = ? AND node_name = ?
                    ''', (job_id, p_name))
                else:
                    # Interception préemption : requeue en 'ready', preempt_count + 1, pas de retry, pas de failure_reason
                    handle_node_failure_or_retry(
                        conn,
                        job_id=job_id,
                        node_name=p_name,
                        is_preempted=True,
                        preempted_by=p_preempted_by,
                    )

            try:
                update_dag_ready_states(job_id)
            except Exception as e:
                app.logger.warning(
                    "Erreur lors de la mise à jour des états DAG pour le job %s: %s",
                    job_id, e
                )

            # Libérer le worker / runner appelant
            if caller_worker:
                cursor.execute('UPDATE workers SET assigned_job_id = NULL WHERE worker_id = ? AND assigned_job_id = ?', (caller_worker, job_id))
            if caller_worker:
                remaining = cursor.execute("SELECT COUNT(*) FROM job_nodes WHERE job_id=? AND worker_id=? AND status IN ('running','preempting')", (job_id, caller_worker)).fetchone()[0]
                if not remaining:
                    active = cursor.execute('SELECT active_workers FROM jobs WHERE job_id=?', (job_id,)).fetchone()[0]
                    active = [w for w in json.loads(active or '[]') if w != caller_worker]
                    cursor.execute('UPDATE jobs SET active_workers=? WHERE job_id=?',
                                   (json.dumps(active), job_id))
            if caller_runner:
                cursor.execute('DELETE FROM runner_heartbeats WHERE runner_id = ?', (caller_runner,))
            elif caller_worker:
                cursor.execute('DELETE FROM runner_heartbeats WHERE job_id = ? AND worker_id = ?', (job_id, caller_worker))

            agg_status = get_aggregated_job_status(job_id)
            if agg_status in ['completed', 'failed']:
                cursor.execute('''
                    UPDATE jobs SET
                        status = ?,
                        finished_at = CURRENT_TIMESTAMP,
                        exit_code = COALESCE(?, exit_code),
                        commit_hash = COALESCE(?, commit_hash),
                        error_message = COALESCE(?, error_message),
                        failure_reason = COALESCE(?, failure_reason),
                        gpu_ids = '[]'
                    WHERE job_id = ?
                ''', (agg_status, exit_code, commit_hash, data.get('error_message'), data.get('failure_reason'), job_id))
                cursor.execute('UPDATE workers SET assigned_job_id = NULL WHERE assigned_job_id = ?', (job_id,))
                cursor.execute('DELETE FROM runner_heartbeats WHERE job_id = ?', (job_id,))
                cursor.execute('''
                    UPDATE job_nodes
                    SET status = 'blocked', worker_id = NULL, runner_id = NULL, gpu_ids = '[]', gpu_indices = '[]'
                    WHERE job_id = ? AND status IN ('ready', 'pending', 'running', 'preempting')
                ''', (job_id,))
                _stop_detached_log_relay(job_id)
                cleanup_local_archive(job_id)
            else:
                still_running_nodes = cursor.execute(
                    "SELECT COUNT(*) FROM job_nodes WHERE job_id = ? AND status IN ('running', 'preempting')",
                    (job_id,),
                ).fetchone()[0]
                if still_running_nodes == 0:
                    cursor.execute('''
                        UPDATE jobs SET
                            status = 'running',
                            runtime_anchor_at = NULL,
                            commit_hash = COALESCE(?, commit_hash)
                        WHERE job_id = ?
                    ''', (commit_hash, job_id))
                else:
                    cursor.execute('''
                        UPDATE jobs SET
                            status = 'running',
                            runtime_anchor_at = CURRENT_TIMESTAMP,
                            commit_hash = COALESCE(?, commit_hash)
                        WHERE job_id = ?
                    ''', (commit_hash, job_id))

            conn.commit()
            return jsonify({"status": "ok", "message": "Preemption handled and node requeued cleanly"})

        # Bug 10: Vérifier si le job a des nœuds DAG ou est en mode parallèle
        cursor.execute('SELECT COUNT(*) FROM job_nodes WHERE job_id = ?', (job_id,))
        has_dag_nodes = cursor.fetchone()[0] > 0
        is_parallel_or_dag = bool(job_dict.get('parallel_mode') == 1 or has_dag_nodes)

        # If it's an external cancellation (indicated by negative exit code from signal propagation like GHA TERM)
        # and the job is currently assigned or running, we must route it via cancel_job_cleanly to notify the worker.
        # EXCEPTION : Pour les jobs parallèles v3 ou dotés de nœuds DAG, un signal négatif sur un runner
        # (ex: SIGKILL/SIGTERM suite à préemption) concerne uniquement ce runner et ne doit pas annuler tout le job.
        if not is_parallel_or_dag and status == 'failed' and current_status in ['assigned', 'running'] and exit_code is not None and int(exit_code) < 0:
            conn.commit()  # Release current transaction before calling cancel_job_cleanly to avoid SQLite locks
            app.logger.info(f"🔄 Routing external cancellation signal ({exit_code}) for job {job_id} through cancel_job_cleanly")
            cancel_job_cleanly(job_id, exit_code=exit_code, reason=f"external_signal(exit_code={exit_code})")
            return jsonify({"status": "ok", "message": "Cancellation signal routed cleanly"})

        if status == 'running':
            if is_parallel_or_dag:
                cursor.execute('''
                    UPDATE jobs SET
                        status = ?,
                        started_at = COALESCE(started_at, CURRENT_TIMESTAMP),
                        commit_hash = COALESCE(?, commit_hash),
                        viewer_port = COALESCE(?, viewer_port)
                    WHERE job_id = ?
                ''', (status, commit_hash, viewer_port, job_id))
            else:
                cursor.execute('''
                    UPDATE jobs SET
                        status = ?,
                        started_at = COALESCE(started_at, CURRENT_TIMESTAMP),
                        runtime_anchor_at = COALESCE(runtime_anchor_at, CURRENT_TIMESTAMP),
                        commit_hash = COALESCE(?, commit_hash),
                        viewer_port = COALESCE(?, viewer_port)
                    WHERE job_id = ?
                ''', (status, commit_hash, viewer_port, job_id))
        elif status in ['completed', 'failed']:
            err_msg = data.get('error_message')
            failure_reason = data.get('failure_reason')
            if status == 'failed':
                if not err_msg and exit_code == 137:
                    err_msg = "OOMKilled: Job exceeded memory limit and was killed by system OOM Killer (Exit code 137)"
                elif exit_code == 137 and "OOMKilled" not in (err_msg or ""):
                    err_msg = f"OOMKilled: {err_msg} (Exit code 137)"

            # Bug 10: Vérifier si le job a des nœuds DAG
            cursor.execute('SELECT COUNT(*) FROM job_nodes WHERE job_id = ?', (job_id,))
            has_dag_nodes = cursor.fetchone()[0] > 0
            if job_dict.get('parallel_mode') == 1 or has_dag_nodes:
                caller_worker = data.get('worker_id') or data.get('worker')
                caller_runner = data.get('runner_id')
                max_retries = int(os.environ.get("CLUSTER_CI_MAX_NODE_RETRIES", "2"))
                is_external_stop = (
                    (exit_code is not None and int(exit_code) < 0)
                    or failure_reason in ("Cancelled", "JobCancelled", "JobPreempted")
                )
                active_nodes = []

                # Si le worker rapporte un échec global alors que le job a des nœuds DAG:
                if status == 'failed':
                    # Identifier les nœuds actifs du runner fautif uniquement (ne jamais contaminer
                    # un runner frère sain du même job sur la même machine physique).
                    if caller_runner:
                        cursor.execute('''
                            SELECT node_name, status, retry_count
                            FROM job_nodes
                            WHERE job_id = ? AND runner_id = ? AND status = 'running'
                        ''', (job_id, caller_runner))
                    elif caller_worker:
                        cursor.execute('''
                            SELECT node_name, status, retry_count
                            FROM job_nodes
                            WHERE job_id = ? AND worker_id = ? AND status = 'running'
                        ''', (job_id, caller_worker))
                    else:
                        cursor.execute('''
                            SELECT node_name, status, retry_count
                            FROM job_nodes
                            WHERE job_id = ? AND status = 'running'
                        ''', (job_id,))
                    active_nodes = cursor.fetchall()
                    if not active_nodes and not preempting_nodes and not is_external_stop:
                        # Bootstrap / pre-node crash (e.g. docker run exit 125 / NVML error before
                        # branch_executor.py ever claimed a node via /next_node). Never contaminate
                        # a healthy running sibling node: attribute only to an unclaimed 'ready' node
                        # eligible for caller_worker so retry_count advances and fails fast.
                        cursor.execute('''
                            SELECT node_name, status, retry_count, resources
                            FROM job_nodes
                            WHERE job_id = ? AND status = 'ready'
                            ORDER BY priority DESC, node_name ASC
                        ''', (job_id,))
                        ready_candidates = cursor.fetchall()
                        selected_ready = None
                        if caller_worker and ready_candidates:
                            w_row = cursor.execute(
                                'SELECT worker_id, hostname FROM workers WHERE worker_id = ?',
                                (caller_worker,),
                            ).fetchone()
                            w_ids = {caller_worker}
                            if w_row and w_row["hostname"]:
                                w_ids.add(w_row["hostname"])
                            for rc_row in ready_candidates:
                                try:
                                    rc_res = json.loads(rc_row["resources"] or "{}")
                                except Exception:
                                    rc_res = {}
                                allowed = rc_res.get("workers")
                                if not allowed or any(a in w_ids for a in allowed):
                                    selected_ready = rc_row
                                    break
                        elif ready_candidates and not caller_worker:
                            selected_ready = ready_candidates[0]
                        if selected_ready is not None:
                            active_nodes = [selected_ready]

                    for n_row in active_nodes:
                        n_name = n_row[0]
                        handle_node_failure_or_retry(
                            conn,
                            job_id=job_id,
                            node_name=n_name,
                            failure_reason=failure_reason,
                            error_message=err_msg,
                            exit_code=exit_code,
                            max_retries=max_retries,
                        )

                    try:
                        update_dag_ready_states(job_id)
                    except Exception as e:
                        app.logger.warning(
                            "Erreur lors de la mise à jour des états DAG pour le job %s: %s",
                            job_id, e
                        )

                agg_status = get_aggregated_job_status(job_id)

                # Circuit breaker: derive failure ceiling mathematically from DAG size & max_retries
                # so repeated runner bootstrap crashes can never spin-loop indefinitely.
                new_job_retries = int(job_dict.get('retry_count') or 0)
                if status == 'failed' and not is_external_stop:
                    new_job_retries += 1
                    if agg_status not in ['completed', 'failed']:
                        total_non_skipped = cursor.execute(
                            "SELECT COUNT(*) FROM job_nodes WHERE job_id = ? AND status != 'skipped'",
                            (job_id,),
                        ).fetchone()[0]
                        running_or_done = cursor.execute(
                            "SELECT COUNT(*) FROM job_nodes WHERE job_id = ? AND status IN ('running', 'preempting', 'done')",
                            (job_id,),
                        ).fetchone()[0]
                        bootstrap_limit = max_retries + 1
                        global_limit = max(1, total_non_skipped) * (max_retries + 1)
                        if (running_or_done == 0 and not active_nodes and new_job_retries >= bootstrap_limit) or new_job_retries > global_limit:
                            app.logger.error(
                                f"❌ [FAIL-FAST] Job {job_id} exhausted runner failure budget "
                                f"(retry_count={new_job_retries}, max_retries={max_retries}, running_or_done={running_or_done}); marking failed."
                            )
                            agg_status = 'failed'
                            failure_reason = failure_reason or 'BootstrapRetriesExhausted'
                            if not err_msg:
                                err_msg = (
                                    f"Runner failed {new_job_retries} time(s) during bootstrap/execution "
                                    f"(exit code {exit_code if exit_code is not None else 1}) without stage completion."
                                )

                # Libérer uniquement le runner appelant ; ne vider assigned_job_id sur le worker
                # que s'il n'exécute plus aucun autre nœud actif pour ce job.
                if caller_runner:
                    cursor.execute('DELETE FROM runner_heartbeats WHERE runner_id = ?', (caller_runner,))
                elif caller_worker:
                    cursor.execute('DELETE FROM runner_heartbeats WHERE job_id = ? AND worker_id = ?', (job_id, caller_worker))
                if caller_worker:
                    remaining_on_worker = cursor.execute(
                        "SELECT COUNT(*) FROM job_nodes WHERE job_id = ? AND worker_id = ? AND status IN ('running', 'preempting')",
                        (job_id, caller_worker),
                    ).fetchone()[0]
                    if remaining_on_worker == 0:
                        cursor.execute('UPDATE workers SET assigned_job_id = NULL WHERE worker_id = ? AND assigned_job_id = ?', (caller_worker, job_id))

                if agg_status in ['completed', 'failed']:
                    cursor.execute('''
                        UPDATE jobs SET
                            status = ?,
                            finished_at = CURRENT_TIMESTAMP,
                            exit_code = COALESCE(?, exit_code),
                            commit_hash = COALESCE(?, commit_hash),
                            error_message = COALESCE(?, error_message),
                            failure_reason = COALESCE(?, failure_reason),
                            retry_count = ?,
                            gpu_ids = '[]'
                        WHERE job_id = ?
                    ''', (agg_status, exit_code, commit_hash, err_msg, failure_reason, new_job_retries, job_id))
                    cursor.execute('UPDATE workers SET assigned_job_id = NULL WHERE assigned_job_id = ?', (job_id,))
                    cursor.execute('DELETE FROM runner_heartbeats WHERE job_id = ?', (job_id,))
                    cursor.execute('''
                        UPDATE job_nodes
                        SET status = 'blocked', worker_id = NULL, runner_id = NULL, gpu_ids = '[]', gpu_indices = '[]'
                        WHERE job_id = ? AND status IN ('ready', 'pending', 'running', 'preempting')
                    ''', (job_id,))
                    _stop_detached_log_relay(job_id)
                    cleanup_local_archive(job_id)
                else:
                    cursor.execute('''
                        UPDATE jobs SET
                            status = 'running',
                            commit_hash = COALESCE(?, commit_hash),
                            error_message = COALESCE(?, error_message),
                            failure_reason = COALESCE(?, failure_reason),
                            retry_count = ?
                        WHERE job_id = ?
                    ''', (commit_hash, err_msg, failure_reason, new_job_retries, job_id))
            else:
                cursor.execute('''
                    UPDATE jobs SET
                        status = ?,
                        finished_at = CURRENT_TIMESTAMP,
                        exit_code = COALESCE(?, exit_code),
                        commit_hash = COALESCE(?, commit_hash),
                        error_message = COALESCE(?, error_message),
                        failure_reason = COALESCE(?, failure_reason),
                        gpu_ids = '[]'
                    WHERE job_id = ?
                ''', (status, exit_code, commit_hash, err_msg, failure_reason, job_id))
                cursor.execute('UPDATE workers SET assigned_job_id = NULL WHERE assigned_job_id = ?', (job_id,))
                cursor.execute('DELETE FROM runner_heartbeats WHERE job_id = ?', (job_id,))
                cursor.execute('''
                    UPDATE job_nodes
                    SET status = 'blocked', worker_id = NULL, runner_id = NULL, gpu_ids = '[]', gpu_indices = '[]'
                    WHERE job_id = ? AND status IN ('ready', 'pending', 'running', 'preempting')
                ''', (job_id,))
                _stop_detached_log_relay(job_id)
                cleanup_local_archive(job_id)
        else:
            cursor.execute('UPDATE jobs SET status = ? WHERE job_id = ?', (status, job_id))
        conn.commit()

    if status in ['completed', 'failed']:
        try:
            _sync_job_logs_from_workers(job_id)
        except Exception as e:
            app.logger.warning(f"Failed to sync logs from workers for job {job_id}: {e}")

        if status == 'failed' and err_msg:
            try:
                log_path = os.path.join(HEADNODE_LOGS_DIR, f"{job_id}.log")
                current_tail = ""
                if os.path.exists(log_path):
                    with open(log_path, 'r', encoding='utf-8', errors='replace') as lf:
                        lf.seek(max(0, os.path.getsize(log_path) - 2000))
                        current_tail = lf.read()
                if err_msg not in current_tail:
                    _append_job_logs(job_id, f"\n[CLUSTER-CI ERROR] {err_msg}\n")
            except Exception as e:
                app.logger.warning(f"Failed to append error message to logs for job {job_id}: {e}")

    return jsonify({"status": "ok"})

@app.route('/clean_ghosts', methods=['POST'])
def clean_ghosts():
    """Cleans up ghost jobs (jobs that are pending in DB but their GH workflow is completed/cancelled)"""
    # R1: Retrieve candidates outside of the active transaction loop to avoid SQLite lock contentions
    ghost_candidate_jobs = []
    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT job_id, repo, gh_run_id FROM jobs WHERE status IN ('pending', 'running', 'assigned') AND gh_run_id IS NOT NULL")
        ghost_candidate_jobs = [dict(row) for row in cursor.fetchall()]
        
    cleaned = 0
    errors = []
    gh_token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_PAT")
    headers = {"Authorization": f"token {gh_token}", "Accept": "application/vnd.github.v3+json"} if gh_token else {}
    
    for job in ghost_candidate_jobs:
        url = f"https://api.github.com/repos/{job['repo']}/actions/runs/{job['gh_run_id']}"
        try:
            resp = requests.get(url, headers=headers, timeout=5)
            # R2: Fail-Fast (No Silent Fallback) on rate limiting or auth errors to expose infrastructure issues immediately
            if resp.status_code == 403:
                err_msg = f"❌ GitHub API returned 403 Forbidden for job {job['job_id']}. Rate limit exceeded or invalid GH_TOKEN/GITHUB_PAT."
                app.logger.error(err_msg)
                errors.append(RuntimeError(err_msg))
                continue
                
            if resp.status_code == 200:
                run_data = resp.json()
                status = run_data.get('status')
                conclusion = run_data.get('conclusion')
                if status == 'completed' or conclusion is not None:
                    app.logger.info(f"Ghost job detected: {job['job_id']} (GH status: {status}, conclusion: {conclusion}). Marking as failed & releasing worker resources.")
                    cancel_job_cleanly(job['job_id'], exit_code=-15, reason=f"ghost_cleanup(gh_status={status}, conclusion={conclusion})")
                    cleaned += 1
            elif resp.status_code == 404:
                app.logger.info(f"Ghost job detected (404): {job['job_id']}. Marking as failed & releasing worker resources.")
                cancel_job_cleanly(job['job_id'], exit_code=-15, reason="ghost_cleanup(gh_404)")
                cleaned += 1
            else:
                err_msg = f"Unexpected response status {resp.status_code} from GitHub API for job {job['job_id']}"
                app.logger.error(err_msg)
                errors.append(RuntimeError(err_msg))
        except Exception as e:
            app.logger.error(f"Error checking ghost job {job['job_id']}: {e}")
            errors.append(e)
            
    if errors:
        raise RuntimeError(f"Ghost job reconciliation completed with {len(errors)} error(s). Details: " + "; ".join([str(e) for e in errors]))
            
    return jsonify({"status": "ok", "cleaned_jobs": cleaned})

@app.route('/check_space', methods=['GET'])
def check_space():
    repo_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "repositories")
    if os.path.exists(repo_dir) and os.name != "nt":
        from src.runner.gc_orchestrator import get_free_space as gc_get_free_space
        free_bytes = gc_get_free_space()
    else:
        free_bytes = shutil.disk_usage(repo_dir if os.path.exists(repo_dir) else ".").free
    free_gb = free_bytes / (1024**3)

    return jsonify({
        "free_gb": free_gb,
        "threshold_gb": FREE_SPACE_THRESHOLD_GB,
        "sufficient": free_gb > FREE_SPACE_THRESHOLD_GB
    })

REPOS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "repositories")
os.environ.setdefault("GIT_CEILING_DIRECTORIES", REPOS_DIR)

def find_local_repo(repo_slug, auto_clone=True):
    """Find the local clone of a repo, handling owner name mismatches.
    If not found locally and repo_slug is in owner/repo format, attempts auto-cloning."""
    parts = repo_slug.split('/')
    if len(parts) != 2 or any(part in {'', '.', '..', '_local'} for part in parts):
        return None
    # Try exact match first
    exact = os.path.realpath(os.path.join(REPOS_DIR, repo_slug))
    root = os.path.realpath(REPOS_DIR)
    protected = os.path.realpath(os.path.join(REPOS_DIR, '_local'))
    if os.path.commonpath([root, exact]) != root or os.path.commonpath([protected, exact]) == protected:
        return None
    if os.path.exists(exact) and os.path.exists(os.path.join(exact, ".git")):
        return exact
    
    # Fallback: search by repo name only across all owner dirs
    repo_name = repo_slug.split('/')[-1] if '/' in repo_slug else repo_slug
    if os.path.exists(REPOS_DIR):
        for owner_dir in os.listdir(REPOS_DIR):
            if owner_dir.startswith('_'):  # Skip _tmp_artifacts etc.
                continue
            candidate = os.path.join(REPOS_DIR, owner_dir, repo_name)
            resolved = os.path.realpath(candidate)
            if os.path.commonpath([root, resolved]) != root or os.path.commonpath([protected, resolved]) == protected:
                continue
            if os.path.isdir(candidate) and os.path.exists(os.path.join(candidate, ".git")):
                return candidate

    # Auto-clone if not found and format is owner/repo
    if auto_clone and '/' in repo_slug and not repo_slug.startswith(('_', '.')):
        parts = repo_slug.split('/')
        if len(parts) == 2 and parts[0] and parts[1]:
            pat = os.environ.get("GITHUB_PAT") or os.environ.get("GH_TOKEN")
            repo_url = f"https://github.com/{repo_slug}.git"
            app.logger.info(f"🔄 Repository '{repo_slug}' not found locally in {REPOS_DIR}. Auto-cloning from GitHub...")
            target_dir = os.path.join(REPOS_DIR, repo_slug)
            os.makedirs(os.path.dirname(target_dir), exist_ok=True)
            try:
                res = subprocess.run(
                    ["git", "-c", "credential.helper=", "clone", repo_url, target_dir],
                    capture_output=True, text=True, timeout=60, env=_git_auth_env(pat)
                )
                if res.returncode == 0 and os.path.exists(os.path.join(target_dir, ".git")):
                    app.logger.info(f"✅ Successfully auto-cloned '{repo_slug}' into {target_dir}")
                    return target_dir
                else:
                    err_msg = res.stderr.strip() if res.stderr else "Unknown git clone error"
                    app.logger.warning(f"⚠️ Auto-clone failed for '{repo_slug}': {err_msg}")
                    if os.path.exists(target_dir) and not os.path.exists(os.path.join(target_dir, ".git")):
                        shutil.rmtree(target_dir, ignore_errors=True)
            except Exception as e:
                app.logger.warning(f"⚠️ Exception during auto-clone of '{repo_slug}': {e}")
                if os.path.exists(target_dir) and not os.path.exists(os.path.join(target_dir, ".git")):
                    shutil.rmtree(target_dir, ignore_errors=True)

    return None

@app.route('/artifacts/<repo_owner>/<repo_name>/<rev>/<path:file_path>', methods=['GET'])
def artifacts(repo_owner, repo_name, rev, file_path):
    """
    Unified artifact access API — P2P First architecture.

    Strategy (in order):
      1. Proxy to the worker that ran the job for this exact revision (P2P)
      2. Proxy to any online worker that has run jobs for this repo (P2P)
      3. Fallback: local DVC extraction on headnode (requires remote storage)
    """
    if repo_owner in {'_local', '.', '..'} or repo_name in {'.', '..'}:
        abort(400)
    if os.path.isabs(file_path) or '..' in file_path.replace('\\', '/').split('/'):
        abort(400)
    repo_slug = f"{repo_owner}/{repo_name}"
    if is_local_revision(repo_slug, rev):
        denied = require_local_files()
        if denied is not None:
            return denied
        return local_worker_get(repo_slug, '/api/worker/dvc/get', path=file_path,
                                inline=request.args.get('inline', 'false'))

    # --- Strategy 1 & 2: P2P Worker Proxy (Primary Path) ---
    # Workers have DVC caches from executing jobs — no remote storage needed.
    # Try ALL online workers: the DVC cache may only exist on one specific worker.
    workers_to_try = []
    with get_db_conn() as conn:
        cursor = conn.cursor()
        # Get all distinct online workers that have run jobs for this repo
        cursor.execute('''
            SELECT DISTINCT w.service_url
            FROM jobs j
            JOIN workers w ON j.worker_id = w.worker_id
            WHERE j.repo = ? AND w.status = 'online'
            ORDER BY j.finished_at DESC
        ''', (repo_slug,))
        workers_to_try = [row['service_url'] for row in cursor.fetchall() if row['service_url']]

    inline_param = "&inline=true" if request.args.get("inline") == "true" else ""
    for worker_url_base in workers_to_try:
        worker_url = f"{worker_url_base}/api/worker/dvc/get?repo={repo_slug}&rev={rev}&path={file_path}{inline_param}"
        app.logger.info(f"[P2P] Proxying artifact {file_path}@{rev} to worker {worker_url_base}")
        try:
            resp = proxy_request(worker_url)
            if resp.status_code < 400:
                return resp
            if resp.status_code >= 500:
                app.logger.warning(f"[P2P] Worker {worker_url_base} returned {resp.status_code}, trying next worker")
                continue
            # 404: file not on this worker's cache, try next
            app.logger.info(f"[P2P] Worker {worker_url_base} returned 404, trying next worker")
        except Exception as e:
            app.logger.warning(f"[P2P] Worker {worker_url_base} proxy failed: {e}, trying next worker")

    # --- Strategy 3: Local Headnode DVC Extraction (Last Resort) ---
    request_id = str(uuid.uuid4())
    tmp_dir = os.path.join(REPOS_DIR, "_tmp_artifacts", request_id)
    os.makedirs(tmp_dir, exist_ok=True)

    try:
        local_repo_path = find_local_repo(repo_slug)
        if local_repo_path:
            pat = os.environ.get("GITHUB_PAT") or os.environ.get("GH_TOKEN")
            clean_url = f"https://github.com/{repo_slug}.git"
            subprocess.run(["git", "remote", "set-url", "origin", clean_url], cwd=local_repo_path, capture_output=True, timeout=5)
            subprocess.run(["git", "-c", "credential.helper=", "fetch", "origin"], cwd=local_repo_path, capture_output=True, text=True, env=_git_auth_env(pat))

        source = local_repo_path if local_repo_path else f"https://github.com/{repo_slug}"

        cmd = [dvc_cmd(), "get", source, file_path, "--rev", rev, "--out", tmp_dir]
        result = subprocess.run(cmd, capture_output=True, text=True, env=os.environ.copy())

        if result.returncode == 0:
            filename = os.path.basename(file_path)
            full_path = os.path.join(tmp_dir, filename)

            import mimetypes
            mime_type, _ = mimetypes.guess_type(filename)
            if not mime_type:
                mime_type = 'application/octet-stream'

            disposition = "inline" if request.args.get("inline") == "true" else "attachment"

            def generate():
                try:
                    with open(full_path, 'rb') as f:
                        while True:
                            chunk = f.read(4096)
                            if not chunk:
                                break
                            yield chunk
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)

            return Response(generate(), mimetype=mime_type,
                            headers={"Content-Disposition": f"{disposition}; filename=\"{filename}\""})

        shutil.rmtree(tmp_dir, ignore_errors=True)
        error_msg = result.stderr.strip() if result.stderr else "Unknown DVC error"
        return jsonify({"error": f"No worker available and local extraction failed: {error_msg}"}), 404

    except Exception as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return jsonify({"error": f"Internal error during extraction: {str(e)}"}), 500


@app.route('/notify_cleanup', methods=['POST'])
def notify_cleanup():
    # Fetch all online workers with a service_url
    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT service_url FROM workers WHERE status = 'online' AND service_url IS NOT NULL")
        workers = cursor.fetchall()

    notified = 0
    errors = 0
    for worker in workers:
        service_url = worker['service_url']
        try:
            # Send drain request to each worker
            resp = requests.post(f"{service_url}/webhook/drain_request", timeout=5)
            if resp.status_code == 200:
                notified += 1
            else:
                errors += 1
        except Exception:
            errors += 1

    return jsonify({"status": "ok", "notified": notified, "errors": errors})

# --- History & DVC Exploration APIs ---

@app.route('/api/projects', methods=['GET'])
def api_list_projects():
    if 'user' not in session:
        return jsonify({"error": "Unauthorized"}), 401

    token = session.get('token')
    target_config = os.environ.get("TARGET_REPO", "UNIL-DESI").lower()

    try:
        repos_resp = oauth.github.get('user/repos?per_page=100&sort=updated', token=token, timeout=15.0)
        if not repos_resp.ok:
            return jsonify({"error": "Failed to fetch repositories from GitHub", "details": repos_resp.text}), 502

        repos = repos_resp.json()
        if not isinstance(repos, list):
            return jsonify({"error": "Unexpected response from GitHub"}), 502

        allowed_repos = set()
        for r in repos:
            full_name = r['full_name'].lower()
            owner = r.get('owner', {}).get('login', '').lower()
            # User must have push permission
            if not r.get('permissions', {}).get('push', False):
                continue

            # Match against target organization OR specific repository
            if owner == target_config or full_name == target_config:
                allowed_repos.add(r['full_name'].lower())

        with get_db_conn() as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT DISTINCT repo FROM jobs')
            projects_in_db = [row['repo'] for row in cursor.fetchall()]

        # Only return projects that are in the database AND the user has access to (case-insensitive)
        projects = [p for p in projects_in_db if p.lower() in allowed_repos]
        return jsonify(projects)
    except Exception as e:
        app.logger.error(f"Error fetching repos in API: {e}")
        return jsonify({"error": "Internal server error", "details": str(e)}), 500

@app.route('/api/projects/<path:repo>/runs', methods=['GET'])
def api_list_runs(repo):
    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT job_id, branch, status, commit_hash, created_at, started_at, finished_at, exit_code, custom_web_app, is_local, job_type, is_maintenance
            FROM jobs
            WHERE repo = ?
            ORDER BY created_at DESC
        ''', (repo,))
        runs = [dict(row) for row in cursor.fetchall()]

    local_repo_path = find_local_repo(repo)
    
    if local_repo_path:
        hashes = [run['commit_hash'] for run in runs if run.get('commit_hash')]
        if hashes:
            try:
                res = subprocess.run(
                    ["git", "--no-pager", "show", "-s", "--format=%H|%s"] + hashes,
                    cwd=local_repo_path,
                    capture_output=True,
                    text=True
                )
                title_map = {}
                for line in res.stdout.strip().split('\n'):
                    if '|' in line:
                        h, t = line.split('|', 1)
                        title_map[h] = t
                for run in runs:
                    run['commit_title'] = title_map.get(run.get('commit_hash'), "")
            except Exception:
                for run in runs: run['commit_title'] = ""
    else:
        for run in runs: run['commit_title'] = ""

    return jsonify(redact_secrets(runs))
    
HEADNODE_LOGS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "job_logs"
)
os.makedirs(HEADNODE_LOGS_DIR, exist_ok=True)
_job_logs_lock = threading.Lock()

def _append_job_logs(job_id: str, new_content: str) -> int:
    """Append log lines thread-safely to headnode's job log file, returning the new end offset."""
    log_path = os.path.join(HEADNODE_LOGS_DIR, f"{job_id}.log")
    if not new_content:
        return os.path.getsize(log_path) if os.path.exists(log_path) else 0
    with _job_logs_lock:
        with open(log_path, 'a', encoding='utf-8', errors='replace', newline='') as f:
            f.write(new_content)
            f.flush()
            return f.tell()

def _read_job_logs(job_id: str, offset: int = 0) -> tuple[str, int]:
    """Read logs starting at offset from headnode's local job log file."""
    log_path = os.path.join(HEADNODE_LOGS_DIR, f"{job_id}.log")
    if not os.path.exists(log_path):
        return "", offset
    with _job_logs_lock:
        with open(log_path, 'r', encoding='utf-8', errors='replace', newline='') as f:
            f.seek(offset)
            content = f.read()
            new_offset = f.tell()
            return content, new_offset

def _get_job_worker_urls(job_id: str) -> list[str]:
    """Retrieve service_urls for all workers involved in job_id (home worker first, then auxiliary workers)."""
    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT j.worker_id, j.home_worker, j.active_workers
            FROM jobs j WHERE j.job_id = ?
        ''', (job_id,))
        job_row = cursor.fetchone()
        if not job_row:
            return []

        job_dict = dict(job_row)
        worker_ids = []
        primary_w = job_dict.get('home_worker') or job_dict.get('worker_id')
        if primary_w:
            worker_ids.append(primary_w)
        wid = job_dict.get('worker_id')
        if wid and wid not in worker_ids:
            worker_ids.append(wid)

        raw_active = job_dict.get('active_workers')
        if raw_active:
            try:
                active_list = json.loads(raw_active) if isinstance(raw_active, str) else raw_active
                if isinstance(active_list, list):
                    for w in active_list:
                        if w and str(w) not in worker_ids:
                            worker_ids.append(str(w))
            except Exception:
                pass

        cursor.execute('''
            SELECT DISTINCT worker_id FROM job_nodes WHERE job_id = ? AND worker_id IS NOT NULL
        ''', (job_id,))
        for row in cursor.fetchall():
            node_w = dict(row).get('worker_id')
            if node_w and node_w not in worker_ids:
                worker_ids.append(node_w)

        ordered_urls = []
        direct_url = job_dict.get('service_url') or job_dict.get('worker_service_url')
        if direct_url:
            ordered_urls.append(direct_url)

        if not worker_ids:
            return ordered_urls

        placeholders = ','.join('?' for _ in worker_ids)
        cursor.execute(f'''
            SELECT worker_id, service_url FROM workers WHERE worker_id IN ({placeholders}) AND service_url IS NOT NULL
        ''', worker_ids)
        url_map = {row['worker_id']: row['service_url'] for row in cursor.fetchall()}

        for wid in worker_ids:
            if wid in url_map and url_map[wid] and url_map[wid] not in ordered_urls:
                ordered_urls.append(url_map[wid])
        return ordered_urls

MAX_LOG_SYNC_BYTES = 10 * 1024 * 1024  # 10 MB maximum log sync per job

def _sync_job_logs_from_workers(job_id: str) -> bool:
    """Fetch all available logs from the job's worker(s) and store them in HEADNODE_LOGS_DIR/{job_id}.log."""
    worker_urls = _get_job_worker_urls(job_id)
    if not worker_urls:
        return False

    os.makedirs(HEADNODE_LOGS_DIR, exist_ok=True)
    log_path = os.path.join(HEADNODE_LOGS_DIR, f"{job_id}.log")
    tmp_path = f"{log_path}.tmp.{os.getpid()}"
    synced = False
    total_bytes = 0

    try:
        with open(tmp_path, "w", encoding="utf-8", errors="replace") as out_f:
            for w_url in worker_urls:
                if total_bytes >= MAX_LOG_SYNC_BYTES:
                    out_f.write(f"\n[CLUSTER-CI NOTICE] Log sync capped at {MAX_LOG_SYNC_BYTES // (1024*1024)}MB.\n")
                    break
                try:
                    resp = requests.get(f"{w_url}/job_logs/{job_id}?offset=0", timeout=5, stream=True)
                    if resp.status_code == 200:
                        content_type = resp.headers.get("content-type", "")
                        if "application/json" in content_type:
                            data = resp.json()
                            w_logs = data.get("logs", "")
                            if w_logs:
                                out_f.write(w_logs)
                                if not w_logs.endswith("\n"):
                                    out_f.write("\n")
                                total_bytes += len(w_logs.encode("utf-8"))
                                synced = True
                        else:
                            for chunk in resp.iter_content(chunk_size=65536, decode_unicode=True):
                                if not chunk:
                                    break
                                out_f.write(chunk)
                                total_bytes += len(chunk.encode("utf-8"))
                                synced = True
                                if total_bytes >= MAX_LOG_SYNC_BYTES:
                                    break
                except Exception as req_err:
                    app.logger.warning(f"Failed to sync logs for job {job_id} from worker {w_url}: {req_err}")

        if synced and os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 0:
            with _job_logs_lock:
                existing = ""
                if os.path.exists(log_path):
                    with open(log_path, 'r', encoding='utf-8', errors='replace') as f:
                        existing = f.read()
                if existing and "[CLUSTER-CI ERROR]" in existing:
                    with open(tmp_path, 'r', encoding='utf-8', errors='replace') as tf:
                        new_head = tf.read()
                    if "[CLUSTER-CI ERROR]" not in new_head:
                        err_part = existing[existing.find("[CLUSTER-CI ERROR]"):]
                        with open(tmp_path, 'a', encoding='utf-8', errors='replace') as tf:
                            tf.write(f"\n{err_part}\n")
                shutil.move(tmp_path, log_path)
            return True
        else:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            return False
    except Exception as e:
        app.logger.warning(f"Error consolidating logs for job {job_id}: {e}")
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        return False

@app.route('/api/jobs/<job_id>/logs', methods=['POST'])
@app.route('/job_logs/<job_id>', methods=['POST'])
def ingest_job_logs(job_id):
    """
    Ingestion d'une ou plusieurs lignes de log depuis les exécuteurs du job.
    Supporte JSON: {"logs": str}, {"lines": list[str]}, {"content": str}, {"text": str}
    ou corps texte brut.
    """
    new_content = ""
    if request.is_json:
        data = request.get_json(silent=True) or {}
        if "logs" in data:
            new_content = data["logs"] or ""
        elif "lines" in data:
            lines = data["lines"]
            if isinstance(lines, list):
                new_content = "\n".join(str(l) for l in lines) + ("\n" if lines else "")
            else:
                new_content = str(lines)
        elif "content" in data:
            new_content = data["content"] or ""
        elif "text" in data:
            new_content = data["text"] or ""
    else:
        new_content = request.get_data(as_text=True)

    new_offset = _append_job_logs(job_id, new_content)
    return jsonify({"status": "ok", "offset": new_offset})

@app.route('/api/jobs/<job_id>/logs', methods=['GET'])
@app.route('/job_logs/<job_id>', methods=['GET'])
def api_get_run_logs(job_id):
    """
    Flux UNIQUE, ordonné et sans perte des lignes de logs pour un job.
    - Pour les jobs terminés ou échoués : resynchronise une seule fois depuis les workers si log absent ou tronqué.
    - Pour les jobs en cours : streaming direct depuis le worker (offset préservé sans écrasement local).
    - Supporte le filtrage optionnel par noeud via le paramètre query 'node'.
    """
    try:
        offset = int(request.args.get('offset', 0))
    except (ValueError, TypeError):
        offset = 0

    node_filter = request.args.get('node')
    log_path = os.path.join(HEADNODE_LOGS_DIR, f"{job_id}.log")

    job_status = None
    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT status FROM jobs WHERE job_id = ?', (job_id,))
        job_row = cursor.fetchone()
        if job_row:
            job_status = job_row['status']

    # Resynchronisation UNIQUEMENT pour les jobs terminés ou échoués, une seule fois
    if job_status in ['completed', 'failed']:
        marker_path = f"{log_path}.synced"
        if not os.path.exists(marker_path):
            try:
                open(marker_path, 'w').close()
            except Exception:
                pass
            is_truncated = False
            if os.path.exists(log_path):
                size = os.path.getsize(log_path)
                if size < 2000:
                    try:
                        with open(log_path, 'r', encoding='utf-8', errors='replace') as f:
                            head_txt = f.read()
                        if "[CLUSTER-CI ERROR]" in head_txt and "===STAGE:" not in head_txt and "[Step" not in head_txt:
                            is_truncated = True
                    except Exception:
                        pass
            if not os.path.exists(log_path) or is_truncated:
                _sync_job_logs_from_workers(job_id)

    if os.path.exists(log_path):
        content, new_offset = _read_job_logs(job_id, offset)
        if node_filter and content:
            flines = [l for l in content.splitlines(keepends=True) if f"[{node_filter}@" in l or f"[{node_filter}]" in l]
            return jsonify(redact_secrets({"logs": "".join(flines), "offset": new_offset}))
        return jsonify(redact_secrets({"logs": content, "offset": new_offset}))

    worker_urls = _get_job_worker_urls(job_id)
    if not worker_urls:
        return jsonify(redact_secrets({"logs": "", "offset": offset}))

    worker_url = f"{worker_urls[0]}/job_logs/{job_id}?offset={offset}"
    try:
        resp = requests.get(worker_url, timeout=5)
        if resp.status_code == 200:
            res_json = resp.json()
            if node_filter and res_json.get("logs"):
                flines = [l for l in res_json["logs"].splitlines(keepends=True) if f"[{node_filter}@" in l or f"[{node_filter}]" in l]
                res_json["logs"] = "".join(flines)
            return jsonify(redact_secrets(res_json))
        else:
            return jsonify(redact_secrets({"logs": f"Error fetching logs from worker: {resp.text}", "offset": offset})), 500
    except Exception as e:
        return jsonify(redact_secrets({"logs": f"Connection error to worker: {str(e)}", "offset": offset})), 500

@app.route('/api/runs/<job_id>/files', methods=['GET'])
def api_run_files(job_id):
    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT repo, commit_hash, branch, is_local FROM jobs WHERE job_id = ?', (job_id,))
        job = cursor.fetchone()

    if not job:
        return jsonify({"error": "Job not found"}), 404

    repo = job['repo']
    if job['is_local']:
        denied = require_local_files()
        if denied is not None:
            return denied
        return local_worker_get(repo, '/api/worker/dvc/list', path=request.args.get('path', ''))
    commit_hash = job['commit_hash']
    branch = job['branch'] or 'main'

    if not commit_hash:
        return jsonify({"error": "Commit hash not found"}), 400

    pat = os.environ.get("GITHUB_PAT") or os.environ.get("GH_TOKEN")
    repo_url = f"https://github.com/{repo}.git"

    local_repo_path = find_local_repo(repo)

    # Support subfolder navigation via optional 'path' query parameter
    sub_path = request.args.get('path', '')

    def build_dvc_cmd(source, sub, rev):
        if sub:
            return [dvc_cmd(), "list", source, sub, "--rev", rev, "--dvc-only", "--json"]
        return [dvc_cmd(), "list", source, "--rev", rev, "--dvc-only", "--json"]

    try:
        env = _git_auth_env(pat)

        # Strategy:
        # 1. Try local headnode repo
        # 2. Try proxying to a worker that ran this job
        # 3. Fallback to GitHub URL

        if local_repo_path:
            cmd = build_dvc_cmd(local_repo_path, sub_path, commit_hash)
            result = subprocess.run(cmd, capture_output=True, text=True, env=env)

            if result.returncode != 0 and "unknown Git revision" in result.stderr:
                # Local repo is stale — fetch latest commits
                app.logger.info(f"Fetching latest commits for {repo} (revision {commit_hash[:8]} not found locally)")
                subprocess.run(["git", "remote", "set-url", "origin", repo_url], cwd=local_repo_path,
                               capture_output=True, timeout=5)
                subprocess.run(["git", "-c", "credential.helper=", "fetch", "--all", "--prune"], cwd=local_repo_path,
                               capture_output=True, timeout=30, env=env)
                result = subprocess.run(cmd, capture_output=True, text=True, env=env)

            if result.returncode == 0:
                return Response(result.stdout, mimetype='application/json')

        # Strategy 2: Proxy to worker
        with get_db_conn() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT w.service_url
                FROM jobs j
                JOIN workers w ON j.worker_id = w.worker_id
                WHERE j.job_id = ? AND w.status = 'online'
            ''', (job_id,))
            worker = cursor.fetchone()

        if worker and worker['service_url']:
            worker_url = f"{worker['service_url']}/api/worker/dvc/list?repo={repo}&rev={commit_hash}"
            app.logger.info(f"Proxying DVC list for job {job_id} to worker {worker['service_url']}")
            try:
                return proxy_request(worker_url)
            except Exception as e:
                app.logger.warning(f"Worker proxy failed for DVC list: {e}")

        # Fallback: use GitHub URL directly
        cmd = build_dvc_cmd(repo_url, sub_path, commit_hash)
        result = subprocess.run(cmd, capture_output=True, text=True, env=env)

        if result.returncode != 0:
            return jsonify(redact_secrets({
                "error": "Failed to list DVC files",
                "details": result.stderr
            })), 500

        return Response(result.stdout, mimetype='application/json')
    except Exception as e:
        return jsonify(redact_secrets({"error": str(e)})), 500

# --- Portal & OAuth Routes ---

@app.route('/api/jobs/<job_id>/stop', methods=['POST'])
def api_stop_job(job_id):
    if 'user' not in session and not check_token():
        return jsonify({"error": "Unauthorized"}), 401

    success = cancel_job_cleanly(job_id, exit_code=-1)
    if success:
        return jsonify({"status": "ok", "message": "Job stopped and verified"})
    else:
        return jsonify({"error": "Job not found or not active"}), 404

@app.route('/api/runs/active', methods=['GET'])
def api_active_runs():
    if 'user' not in session:
        return jsonify({"error": "Unauthorized"}), 401
    
    try:
        with get_db_conn() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT * FROM jobs 
                WHERE status IN ('running', 'assigned')
                ORDER BY created_at DESC
            ''')
            runs = [dict(row) for row in cursor.fetchall()]
        return jsonify(redact_secrets(runs))
    except Exception as e:
        app.logger.error(f"Error fetching active runs: {e}")
        return jsonify({"error": "Internal server error"}), 500

@app.route('/api/queue', methods=['GET'])
def api_queue():
    """Returns pending jobs with computed wait reasons for the dashboard."""
    if 'user' not in session:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        with get_db_conn() as conn:
            cursor = conn.cursor()
            # Fetch pending jobs ordered by priority (maintenance first, then FIFO)
            cursor.execute('''
                SELECT job_id, repo, branch, username, ram_required_gb, status, created_at, is_local, job_type, is_maintenance
                FROM jobs
                WHERE status = 'pending'
                ORDER BY (CASE WHEN job_type = 'maintenance' OR is_maintenance = 1 THEN 0 ELSE 1 END) ASC, created_at ASC
            ''')
            pending_jobs = [dict(row) for row in cursor.fetchall()]

            # Fetch running/assigned jobs for reason computation
            cursor.execute('''
                SELECT job_id, repo, branch, username, ram_required_gb, status, worker_id, job_type, is_maintenance
                FROM jobs
                WHERE status IN ('running', 'assigned')
            ''')
            active_jobs = [dict(row) for row in cursor.fetchall()]

            # Fetch online workers
            cursor.execute('''
                SELECT worker_id, hostname, total_ram_gb, status
                FROM workers
                WHERE status = 'online'
            ''')
            workers = [dict(row) for row in cursor.fetchall()]

        running_maint = any(aj.get('job_type') == 'maintenance' or aj.get('is_maintenance') == 1 for aj in active_jobs)

        # Compute wait reason for each pending job
        for job in pending_jobs:
            reasons = []
            is_maint = (job.get('job_type') == 'maintenance' or job.get('is_maintenance') == 1)

            if is_maint:
                active_compute = [aj for aj in active_jobs if aj.get('job_type') != 'maintenance' and not aj.get('is_maintenance')]
                if active_compute:
                    reasons.append("draining_nodes")
                else:
                    reasons.append("ready_for_maintenance")
            else:
                if running_maint:
                    reasons.append("maintenance_barrier")
                else:
                    has_maint_ahead = any(
                        (pj.get('job_type') == 'maintenance' or pj.get('is_maintenance') == 1)
                        for pj in pending_jobs if pj['created_at'] <= job['created_at'] and pj['job_id'] != job['job_id']
                    )
                    if has_maint_ahead:
                        reasons.append("maintenance_barrier")

                job_repo = job['repo']
                job_branch = job['branch'] or ''

                # Check branch exclusivity (another job running/assigned on same repo+branch)
                branch_blocked = any(
                    aj['repo'] == job_repo and aj['branch'] == job_branch
                    for aj in active_jobs
                )
                if branch_blocked:
                    reasons.append("branch_exclusivity")

                # Check resource availability (no worker with enough RAM)
                ram_required = float(job.get('ram_required_gb') or 0.0)
                busy_worker_ids = {aj['worker_id'] for aj in active_jobs if aj.get('worker_id')}
                free_workers = [w for w in workers if w['worker_id'] not in busy_worker_ids]
                compatible_free = [w for w in free_workers if (w['total_ram_gb'] - 2.0) >= ram_required]

                if not compatible_free:
                    if not free_workers:
                        reasons.append("no_free_workers")
                    else:
                        reasons.append("insufficient_ram")

            job['wait_reasons'] = reasons if reasons else ["scheduling"]

        return jsonify(redact_secrets(pending_jobs))
    except Exception as e:
        app.logger.error(f"Error fetching queue: {e}")
        return jsonify({"error": "Internal server error"}), 500


def get_worker_queues(conn=None, target_worker_id=None):
    """
    Computes eligible waiting/pending nodes for each online worker in scheduler selection order.
    Returns a dict mapping worker_id -> list of queued node metadata dicts.
    """
    def _execute(c):
        cursor = c.cursor()
        if target_worker_id:
            cursor.execute("SELECT * FROM workers WHERE worker_id = ? AND status = 'online'", (target_worker_id,))
        else:
            cursor.execute("SELECT * FROM workers WHERE status = 'online'")
        workers = [dict(w) for w in cursor.fetchall()]

        user_machine_counts = get_user_machine_counts(c)

        # Candidates 1: job_nodes from non-finished jobs with status ready or pending
        cursor.execute('''
            SELECT jn.job_id, jn.node_name, jn.status, jn.resources, jn.image, jn.priority, jn.deps,
                   jn.scheduling_priority, jn.preempt_count,
                   j.repo, j.branch, j.created_at, j.parallel_mode, j.is_local, j.username,
                   j.scheduling_priority AS job_scheduling_priority,
                   j.status AS job_status, j.home_worker, j.active_workers, j.worker_id AS job_worker_id
            FROM job_nodes jn
            JOIN jobs j ON jn.job_id = j.job_id
            WHERE jn.status IN ('ready', 'pending')
              AND j.status IN ('pending', 'assigned', 'running')
            ORDER BY j.created_at ASC, (CASE WHEN jn.status = 'ready' THEN 0 ELSE 1 END) ASC, jn.priority DESC, jn.node_name ASC
        ''')
        node_rows = [dict(r) for r in cursor.fetchall()]

        # Candidates 2: classic pending jobs without entries in job_nodes
        cursor.execute('''
            SELECT j.job_id, 'job' AS node_name, 'ready' AS status,
                   0.0 AS priority, '[]' AS deps,
                   j.scheduling_priority, COALESCE(j.preempt_count, 0) AS preempt_count,
                   j.repo, j.branch, j.created_at, j.parallel_mode, j.is_local, j.username,
                   j.scheduling_priority AS job_scheduling_priority,
                   j.ram_required_gb, j.vram_required_gb, j.worker_id, j.allowed_workers,
                   j.status AS job_status, j.home_worker, j.active_workers, j.worker_id AS job_worker_id
            FROM jobs j
            WHERE j.status = 'pending' AND (j.parallel_mode = 0 OR j.parallel_mode IS NULL)
              AND j.job_id NOT IN (SELECT DISTINCT job_id FROM job_nodes)
            ORDER BY j.created_at ASC
        ''')
        classic_rows = cursor.fetchall()
        for cr in classic_rows:
            cr_dict = dict(cr)
            res = classic_job_resources(cr_dict)
            allowed = []
            if cr_dict.get("allowed_workers"):
                try:
                    allowed = json.loads(cr_dict["allowed_workers"])
                except Exception:
                    allowed = [cr_dict["allowed_workers"]]
            elif cr_dict.get("worker_id"):
                allowed = [cr_dict["worker_id"]]
            if allowed:
                res["workers"] = allowed
            cr_dict["resources"] = json.dumps(res)
            cr_dict["image"] = None
            node_rows.append(cr_dict)

        # Scheduler selection ordering: ordonnancement unifié (priorité, équité user, FIFO, conteneur chaud, DAG)
        def _node_sort(r):
            raw_res = r.get("resources")
            try:
                res_dict = json.loads(raw_res) if isinstance(raw_res, str) else (raw_res or {})
            except Exception:
                res_dict = {}
            return scheduling_node_sort_key(
                node=r,
                resources=res_dict,
                user_machine_counts=user_machine_counts
            )

        node_rows.sort(key=_node_sort)

        # Resolve unfinished upstream DAG dependencies for pending nodes so the dashboard
        # can distinguish truly runnable (`ready`) items from DAG-blocked (`pending`) items.
        node_statuses_by_job = {}
        active_job_ids = sorted({n["job_id"] for n in node_rows if n.get("job_id")})
        if active_job_ids:
            placeholders = ",".join(["?"] * len(active_job_ids))
            cursor.execute(
                f"SELECT job_id, node_name, status FROM job_nodes WHERE job_id IN ({placeholders})",
                active_job_ids,
            )
            for sr in cursor.fetchall():
                node_statuses_by_job.setdefault(sr["job_id"], {})[sr["node_name"]] = sr["status"]

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        queues = {w["worker_id"]: [] for w in workers}

        for w in workers:
            w_id = w["worker_id"]
            w_dict = dict(w)
            for n in node_rows:
                raw_res = n.get("resources")
                try:
                    res = json.loads(raw_res) if isinstance(raw_res, str) else (raw_res or {})
                except Exception:
                    res = {}
                if not isinstance(res, dict):
                    res = {}
                res = dict(res)
                res.setdefault("job_id", n["job_id"])

                # Check worker admission against node constraints (allowed_workers, arch, resources)
                try:
                    admissible = is_worker_admissible_for_node(w_dict, res, allocated=None)
                except Exception:
                    admissible = False

                if not admissible:
                    continue

                # Parité stricte avec le scheduler : respect de home_worker et active_workers pour jobs actifs
                j_status = n.get("job_status")
                if j_status in ("assigned", "running"):
                    if n.get("parallel_mode") == 1:
                        # Job DAG / parallèle : restreint strictement à home_worker + active_workers
                        allowed_for_job = set()
                        hw = n.get("home_worker")
                        if hw:
                            allowed_for_job.add(hw)
                        raw_act = n.get("active_workers")
                        if raw_act:
                            try:
                                act_list = json.loads(raw_act) if isinstance(raw_act, str) else raw_act
                                for aw in act_list:
                                    allowed_for_job.add(aw)
                            except Exception:
                                pass
                        if allowed_for_job and w_id not in allowed_for_job:
                            continue
                    else:
                        # Job classique non-parallèle : restreint au worker assigné
                        assigned_w = n.get("job_worker_id") or n.get("worker_id") or n.get("home_worker")
                        if assigned_w and w_id != assigned_w:
                            continue

                wait_s = 0.0
                created_str = n.get("created_at")
                if created_str:
                    try:
                        c_dt = datetime.datetime.strptime(str(created_str).split(".")[0], "%Y-%m-%d %H:%M:%S").replace(tzinfo=datetime.timezone.utc)
                        wait_s = max(0.0, (now_utc - c_dt).total_seconds())
                    except Exception:
                        wait_s = 0.0

                waiting_on = []
                if n.get("status") == "pending":
                    raw_deps = n.get("deps")
                    try:
                        deps_list = json.loads(raw_deps) if isinstance(raw_deps, str) else (raw_deps or [])
                    except Exception:
                        deps_list = []
                    if isinstance(deps_list, list):
                        job_st_map = node_statuses_by_job.get(n["job_id"], {})
                        waiting_on = [
                            str(dep)
                            for dep in deps_list
                            if job_st_map.get(str(dep)) not in ("done", "skipped")
                        ]

                queues[w_id].append({
                    "stage": n["node_name"],
                    "node_name": n["node_name"],
                    "repo": n["repo"] or "",
                    "branch": n["branch"] or "",
                    "job_id": n["job_id"],
                    "job_id_short": (n["job_id"] or "")[:8],
                    "status": n["status"],
                    "waiting_on": waiting_on,
                    "scheduling_priority": n.get("scheduling_priority") or "normal",
                    "preempt_count": int(n.get("preempt_count") or 0),
                    "username": n.get("username") or "",
                    "waiting_seconds": round(wait_s, 1),
                    "waiting_time": format_waiting_time(wait_s),
                    "is_local": int(n.get("is_local") or 0)
                })

        return queues

    if conn is not None:
        return _execute(conn)
    with get_db_conn() as c:
        return _execute(c)


@app.route('/api/workers/queues', methods=['GET'])
def api_workers_queues():
    """Returns queued/pending eligible nodes per worker for the dashboard."""
    has_token = bool(CLUSTER_TOKEN) and check_token()
    if 'user' not in session and not has_token:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        queues = get_worker_queues()
        return jsonify(queues)
    except Exception as e:
        app.logger.error(f"Error fetching worker queues: {e}")
        return jsonify({"error": "Internal server error"}), 500


@app.route('/api/workers/<worker_id>/queue', methods=['GET'])
def api_worker_queue(worker_id):
    """Returns queued/pending eligible nodes for a specific worker."""
    has_token = bool(CLUSTER_TOKEN) and check_token()
    if 'user' not in session and not has_token:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        queues = get_worker_queues(target_worker_id=worker_id)
        return jsonify(queues.get(worker_id, []))
    except Exception as e:
        app.logger.error(f"Error fetching worker queue for {worker_id}: {e}")
        return jsonify({"error": "Internal server error"}), 500


@app.route('/')
def dashboard():
    if 'user' not in session:
        return render_template('login.html')

    return render_template('dashboard.html', user=session['user'])


@app.route('/leaderboard')
def leaderboard_page():
    if 'user' not in session:
        return render_template('login.html')

    return render_template('leaderboard.html', user=session['user'])


@app.route('/api/leaderboard', methods=['GET'])
def api_leaderboard():
    """Returns live cluster leaderboard analytics (local-network dashboard only)."""
    has_token = bool(CLUSTER_TOKEN) and check_token()
    if 'user' not in session and not has_token:
        return jsonify({"error": "Unauthorized"}), 401

    include_tests = request.args.get("include_tests", "0").strip().lower() in ("1", "true", "yes")
    include_bots = request.args.get("include_bots", "0").strip().lower() in ("1", "true", "yes")
    try:
        with get_db_conn() as conn:
            payload = compute_leaderboard(
                conn,
                _repo_root,
                include_tests=include_tests,
                include_bots=include_bots,
            )
        return jsonify(payload)
    except Exception as e:
        app.logger.error(f"Error computing leaderboard analytics: {e}")
        return jsonify({"error": "Internal server error", "details": str(e)}), 500

@app.route('/login')
def login():
    redirect_uri = url_for('authorize', _external=True)
    print(f"DEBUG: Redirecting to GitHub. redirect_uri={redirect_uri}", flush=True)
    return oauth.github.authorize_redirect(redirect_uri)

@app.route('/authorize')
def authorize():
    print(f"DEBUG: /authorize reached. Args: {request.args}", flush=True)
    try:
        print("DEBUG: Fetching access token...", flush=True)
        token = oauth.github.authorize_access_token()
        print(f"DEBUG: Token received. Fetching user info...", flush=True)
        resp = oauth.github.get('user', token=token)
        user = resp.json()
        print(f"DEBUG: User info received: {user.get('login')}. Setting session...", flush=True)
        session['user'] = user
        session['token'] = token
        print("DEBUG: Redirecting to dashboard.", flush=True)
        return redirect(url_for('dashboard'))
    except Exception as e:
        print(f"DEBUG ERROR in /authorize: {str(e)}", flush=True)
        import traceback
        traceback.print_exc()
        return f"Authentication Error: {str(e)}", 500

@app.route('/logout')
def logout():
    session.pop('local_files', None)
    session.pop('user', None)
    session.pop('token', None)
    return redirect(url_for('dashboard'))

# --- Proxy & DVC-Viewer Management ---

DVC_VIEWER_PORT = int(os.environ.get("DVC_VIEWER_PORT", 8686))
DVC_VIEWER_TIMEOUT_MIN = int(os.environ.get("DVC_VIEWER_TIMEOUT_MIN", 30))

# Registry for local dvc-viewer processes
# { repo_full_name: { 'proc': subprocess.Popen, 'port': int, 'last_access': float } }
local_viewers = {}
local_viewers_lock = threading.Lock()

# Registry for remote dvc-viewer processes on workers
# { repo_full_name: { 'worker_id': str, 'worker_url': str, 'port': int, 'last_access': float, 'rev': str } }
remote_viewers = {}
remote_viewers_lock = threading.Lock()

def get_free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(('', 0))
    port = s.getsockname()[1]
    s.close()
    return port

def cleanup_inactive_viewers():
    """Background task to kill local and remote inactive dvc-viewer processes."""
    while True:
        time.sleep(30)
        now = time.time()
        
        # 1. Cleanup local viewers
        to_delete_local = []
        with local_viewers_lock:
            for repo_name, viewer in local_viewers.items():
                if now - viewer['last_access'] > (DVC_VIEWER_TIMEOUT_MIN * 60):
                    print(f"Terminating inactive local dvc-viewer for {repo_name} (port {viewer['port']})")
                    try:
                        viewer['proc'].terminate()
                        viewer['proc'].wait(timeout=5)
                    except Exception as e:
                        print(f"Error terminating process: {e}")
                        try:
                            viewer['proc'].kill()
                        except:
                            pass
                    to_delete_local.append(repo_name)

            for repo_name in to_delete_local:
                del local_viewers[repo_name]
                
        # 2. Cleanup remote viewers (local metadata registry only, process self-destructs on worker)
        to_delete_remote = []
        with remote_viewers_lock:
            for repo_name, viewer in list(remote_viewers.items()):
                # 45 seconds timeout is very safe since worker dvc-viewer self-destructs in 15 seconds of inactivity.
                if now - viewer.get('last_access', 0) > 45:
                    print(f"Removing inactive remote dvc-viewer registry entry for {repo_name} (worker {viewer.get('worker_url')}, port {viewer.get('port')})")
                    to_delete_remote.append(repo_name)
                    
            for repo_name in to_delete_remote:
                remote_viewers.pop(repo_name, None)

def periodic_clean_ghosts():
    """Background task to periodically clean ghost jobs and stale local artifacts."""
    while True:
        time.sleep(60)
        with app.app_context():
            try:
                clean_ghosts()
            except Exception as e:
                app.logger.error(f"Error in background clean_ghosts: {e}")
            for cleanup_fn in (
                _cleanup_stale_local_transfers,
                _cleanup_stale_local_results,
                _cleanup_stale_local_uploads,
                _cleanup_stale_preempt_checkpoints,
            ):
                try:
                    cleanup_fn()
                except Exception as e:
                    app.logger.error(f"Error in {cleanup_fn.__name__}: {e}")

@app.route('/local-view/<owner>/<repo>/')
@app.route('/local-view/<owner>/<repo>/<path:path>')
def view_local_project(owner, repo, path=''):
    return view_project(owner, repo, path)


@app.route('/view/<owner>/<repo>/')
@app.route('/view/<owner>/<repo>/<path:path>')
def view_project(owner, repo, path=''):
    if 'user' not in session:
        return redirect(url_for('dashboard'), code=302)

    repo_full_name = f"{owner}/{repo}"
    requested_rev = request.args.get('rev')
    with get_db_conn() as conn:
        active = conn.execute(
            "SELECT is_local FROM jobs WHERE repo = ? AND status = 'running' ORDER BY started_at DESC LIMIT 1",
            (repo_full_name,),
        ).fetchone()
    local_view = request.path.startswith('/local-view/') or request.args.get('local') == '1' or (is_local_revision(repo_full_name, requested_rev) if requested_rev else bool(active and active['is_local']))
    if local_view:
        denied = require_local_files()
        if denied is not None:
            return denied
        worker = local_worker(repo_full_name)
        if not worker:
            return "Local workspace worker unavailable", 404
        if not path:
            response = requests.post(
                worker + '/api/worker/dvc-viewer/start?local=1', json={'repo': repo_full_name},
                headers={'Authorization': f'Bearer {CLUSTER_TOKEN}'}, timeout=60, allow_redirects=False,
            )
            if response.status_code != 200:
                return "Local viewer unavailable", 502
        return proxy_request(f'{worker}/api/worker/local/view/{owner}/{repo}/{path}',
                             base_href=f'/local-view/{owner}/{repo}/', local_worker_api=True)

    # --- Case 1: Live (Running on a worker) ---
    with get_db_conn() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT j.job_id, j.viewer_port, COALESCE(w1.service_url, w2.service_url) AS service_url
            FROM jobs j
            LEFT JOIN workers w1 ON j.worker_id = w1.worker_id
            LEFT JOIN workers w2 ON j.home_worker = w2.worker_id
            WHERE j.repo = ? AND j.status = 'running' AND COALESCE(j.is_local, 0) = 0
            ORDER BY j.started_at DESC LIMIT 1
        ''', (repo_full_name,))
        job = cursor.fetchone()

    if job and job['service_url']:
        worker_base_url = job['service_url']
        viewer_port = job['viewer_port'] if ('viewer_port' in job.keys() and job['viewer_port'] is not None) else None

        # If viewer_port is not set, trigger on-demand live viewer startup on worker
        if not viewer_port:
            try:
                resp = requests.post(
                    f"{worker_base_url}/api/worker/dvc-viewer/start?live=1",
                    json={"repo": repo_full_name},
                    timeout=30
                )
                if resp.status_code == 200:
                    v_data = resp.json()
                    viewer_port = v_data.get('port')
                    if viewer_port:
                        with get_db_conn() as conn:
                            conn.execute('UPDATE jobs SET viewer_port = ? WHERE job_id = ?', (viewer_port, job['job_id']))
                            conn.commit()
            except Exception as e:
                app.logger.warning(f"Could not trigger live dvc-viewer on {worker_base_url}: {e}")

        viewer_port = viewer_port or DVC_VIEWER_PORT
        parsed = urlparse(worker_base_url)
        target_host = parsed.hostname
        base_href = f"/view/{owner}/{repo}/" if path == '' else None

        # Route through authenticated worker proxy endpoint (Option i)
        target_url = f"{worker_base_url}/api/worker/dvc-viewer/proxy/{viewer_port}/{path}"
        result = proxy_request(target_url, base_href=base_href, local_worker_api=True)
        # Defensive fallback to direct port if worker runs legacy version without proxy endpoint
        if isinstance(result, tuple) and len(result) == 2 and result[1] in (404, 502):
            direct_url = f"http://{target_host}:{viewer_port}/{path}"
            direct_result = proxy_request(direct_url, base_href=base_href)
            if not (isinstance(direct_result, tuple) and len(direct_result) == 2 and direct_result[1] == 502):
                result = direct_result
        # Check if proxy_request returned an error tuple (message, status_code)
        if isinstance(result, tuple) and len(result) == 2 and result[1] == 502:
            # Smart Proxy: App Booting View with Real-time Logs
            with get_db_conn() as conn:
                cursor = conn.cursor()
                cursor.execute('SELECT job_id FROM jobs WHERE repo = ? AND status = "running" ORDER BY started_at DESC LIMIT 1', (repo_full_name,))
                job_row = cursor.fetchone()
                job_id = job_row['job_id'] if job_row else "unknown"

            return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Workspace — Booting...</title>
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0f172a; color: #f1f5f9;
       display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; overflow: hidden; }}
.container {{ background: #1e293b; border-radius: 16px; padding: 2rem; width: 90%; max-width: 900px; box-shadow: 0 25px 50px -12px rgba(0,0,0,0.5); border: 1px solid #334155; }}
.header {{ display: flex; align-items: center; gap: 1rem; margin-bottom: 1.5rem; }}
.spinner {{ width: 24px; height: 24px; border: 3px solid #38bdf8; border-top-color: transparent; border-radius: 50%; animation: spin 1s linear infinite; }}
@keyframes spin {{ to {{ transform: rotate(360deg); }} }}
h1 {{ font-size: 1.25rem; margin: 0; color: #38bdf8; }}
.logs-container {{ background: #020617; border-radius: 8px; padding: 1rem; font-family: "Fira Code", "Cascadia Code", monospace; font-size: 0.85rem; height: 400px; overflow-y: auto; border: 1px solid #1e293b; position: relative; }}
.logs-content {{ white-space: pre-wrap; color: #94a3b8; }}
.status-bar {{ margin-top: 1rem; font-size: 0.75rem; color: #64748b; display: flex; justify-content: space-between; }}
</style></head>
<body><div class="container">
    <div class="header">
        <div class="spinner"></div>
        <h1>🚀 Workspace Booting...</h1>
    </div>
    <p style="margin-top: 0; color: #94a3b8; font-size: 0.9rem;">Your application is starting on the worker. Please wait while we set up the environment.</p>
    <div class="logs-container" id="log-scroll">
        <div class="logs-content" id="logs">Connecting to log stream...</div>
    </div>
    <div class="status-bar">
        <span>Worker: {target_host}:{viewer_port}</span>
        <span id="poll-status">Polling for 200 OK...</span>
    </div>
</div>
<script>
    const logElement = document.getElementById('logs');
    const scrollElement = document.getElementById('log-scroll');
    const statusElement = document.getElementById('poll-status');
    let offset = 0;
    const basePath = '/view/{owner}/{repo}/';

    async function pollLogs() {{
        try {{
            const resp = await fetch(`/api/jobs/{job_id}/logs?offset=${{offset}}`);
            const data = await resp.json();
            if (data.logs) {{
                if (offset === 0) logElement.textContent = '';
                logElement.textContent += data.logs;
                offset = data.offset;
                scrollElement.scrollTop = scrollElement.scrollHeight;
            }}
        }} catch (e) {{ console.error("Log fetch error", e); }}
    }}

    async function sendHeartbeat() {{
        // Keep the dvc-viewer alive by sending heartbeats through the proxy.
        // Without this, the viewer's inactivity daemon would kill it before
        // any real client connects.
        try {{
            await fetch(basePath + 'api/heartbeat', {{ cache: 'no-store' }});
        }} catch (e) {{ /* viewer not ready yet, ignore */ }}
    }}

    async function checkApp() {{
        try {{
            // Use the heartbeat endpoint as a lightweight health check.
            // This avoids the full HTML proxy + session/redirect issues of HEAD requests.
            const resp = await fetch(basePath + 'api/heartbeat', {{ cache: 'no-store' }});
            if (resp.ok) {{
                statusElement.textContent = "✅ App is Ready! Redirecting...";
                statusElement.style.color = "#4ade80";
                setTimeout(() => window.location.href = basePath, 500);
                return;
            }}
        }} catch (e) {{ }}
        setTimeout(checkApp, 2000);
    }}

    setInterval(pollLogs, 2000);
    setInterval(sendHeartbeat, 5000);
    pollLogs();
    sendHeartbeat();
    checkApp();
</script>
</body></html>""", 502
        return result

    # --- Case 2: Historical (Remote Worker) ---
    rev = request.args.get('rev')
    # When no rev is specified, the worker will fetch latest and use origin/main.
    # This ensures we always show the latest state, not a stale job commit.

    cached_viewer = None
    with remote_viewers_lock:
        if repo_full_name in remote_viewers:
            viewer = remote_viewers[repo_full_name]
            if viewer.get('rev') == rev:
                viewer['last_access'] = time.time()
                cached_viewer = dict(viewer)
            else:
                remote_viewers.pop(repo_full_name, None)

    if cached_viewer:
        parsed = urlparse(cached_viewer['worker_url'])
        target_host = parsed.hostname
        target_url = f"http://{target_host}:{cached_viewer['port']}/{path}"
        base_href = f"/view/{owner}/{repo}/" if path == '' else None
        
        res = proxy_request(target_url, base_href=base_href)
        is_error = False
        if isinstance(res, tuple) and len(res) == 2 and res[1] == 502:
            is_error = True
        elif isinstance(res, Response) and res.status_code == 502:
            is_error = True

        if is_error:
            app.logger.warning(f"Remote viewer for {repo_full_name} on {cached_viewer['worker_url']} is unreachable. Purging entry and recreating.")
            with remote_viewers_lock:
                remote_viewers.pop(repo_full_name, None)
        else:
            return res

    # Smart worker selection based on cache locality
    with get_db_conn() as conn:
        cursor = conn.cursor()
        # 1. Try to find the last online worker that ran a job for this repo
        cursor.execute('''
            SELECT w.worker_id, w.service_url
            FROM jobs j
            JOIN workers w ON j.worker_id = w.worker_id
            WHERE j.repo = ? AND w.status = 'online' AND w.service_url IS NOT NULL
            ORDER BY j.finished_at DESC LIMIT 1
        ''', (repo_full_name,))
        worker = cursor.fetchone()

        # 2. Otherwise, fall back to any online worker
        if not worker:
            cursor.execute('''
                SELECT worker_id, service_url
                FROM workers
                WHERE status = 'online' AND service_url IS NOT NULL
                LIMIT 1
            ''')
            worker = cursor.fetchone()

    if not worker:
        return "No online worker available to host the historical visualizer. Please start a worker first.", 503

    worker_id = worker['worker_id']
    worker_url = worker['service_url']

    app.logger.info(f"Requesting worker {worker_url} to start historical dvc-viewer for {repo_full_name} at revision {rev}")
    try:
        resp = requests.post(
            f"{worker_url}/api/worker/dvc-viewer/start",
            json={"repo": repo_full_name, "rev": rev},
            timeout=60
        )
        if resp.status_code != 200:
            with remote_viewers_lock:
                remote_viewers.pop(repo_full_name, None)
            err_detail = ""
            try:
                err_json = resp.json()
                if isinstance(err_json, dict) and "error" in err_json:
                    err_detail = err_json["error"]
                else:
                    err_detail = resp.text
            except Exception:
                err_detail = resp.text
            app.logger.error(f"Failed to start historical dvc-viewer on worker {worker_url} (HTTP {resp.status_code}): {err_detail}")
            return f"Failed to start historical dvc-viewer on worker: {err_detail}", 502
        
        data_resp = resp.json()
        port = data_resp.get('port')
        if not port:
            with remote_viewers_lock:
                remote_viewers.pop(repo_full_name, None)
            return "Failed to start historical dvc-viewer: worker did not return an access port", 502

        with remote_viewers_lock:
            remote_viewers[repo_full_name] = {
                'worker_id': worker_id,
                'worker_url': worker_url,
                'port': port,
                'last_access': time.time(),
                'rev': rev
            }

        parsed = urlparse(worker_url)
        target_host = parsed.hostname
        target_url = f"http://{target_host}:{port}/{path}"
        base_href = f"/view/{owner}/{repo}/" if path == '' else None
        res = proxy_request(target_url, base_href=base_href)
        if (isinstance(res, tuple) and len(res) == 2 and res[1] == 502) or (isinstance(res, Response) and res.status_code == 502):
            with remote_viewers_lock:
                remote_viewers.pop(repo_full_name, None)
        return res

    except Exception as e:
        with remote_viewers_lock:
            remote_viewers.pop(repo_full_name, None)
        app.logger.error(f"Error calling worker {worker_url} to start dvc-viewer for {repo_full_name}: {e}")
        return f"Failed to reach worker to start dvc-viewer: {str(e)}", 502

def proxy_request(target_url, base_href=None, local_worker_api=False):
    """Simple proxy that forwards the request to the target_url.

    Args:
        target_url: The URL to forward the request to.
        base_href: If set, inject a <base href="..."> tag into HTML responses.
                   This fixes relative URL resolution when the viewer is served
                   behind a reverse proxy at a sub-path.
    """
    outgoing_headers = {key: value for key, value in request.headers if key != 'Host'}
    if local_worker_api:
        outgoing_headers.pop('Cookie', None)
        outgoing_headers['Authorization'] = f'Bearer {CLUSTER_TOKEN}' if CLUSTER_TOKEN else ''
    try:
        resp = requests.request(
            method=request.method,
            url=target_url,
            headers=outgoing_headers,
            data=request.get_data(),
            cookies={} if local_worker_api else request.cookies,
            allow_redirects=False,
            params=request.args,
            stream=True,
            timeout=10
        )

        excluded_headers = ['content-encoding', 'content-length', 'transfer-encoding', 'connection']
        headers = [(name, value) for (name, value) in resp.raw.headers.items()
                   if name.lower() not in excluded_headers]

        # Rewrite absolute paths to relative paths in HTML responses
        content_type = resp.headers.get('content-type', '')
        if 'text/html' in content_type:
            body = resp.content.decode('utf-8', errors='replace')
            # The <base href> tag is useless for absolute paths (starting with /).
            # Instead, we directly rewrite the absolute paths in the HTML to relative paths.
            body = body.replace('"/api/', '"api/')
            body = body.replace("'/api/", "'api/")
            body = body.replace('"/static/', '"static/')
            body = body.replace("'/static/", "'static/")
            if base_href:
                body = body.replace('<head>', f'<head><base href="{base_href}">', 1)
            response = Response(body, status=resp.status_code, headers=headers)
            response.headers['Content-Type'] = content_type
            return response

        response = Response(stream_with_context(resp.iter_content(chunk_size=1024)),
                            status=resp.status_code,
                            headers=headers)
        return response
    except Exception as e:
        return f"Proxy Error: {str(e)}", 502

@app.route('/api/projects/<path:repo>/run/<commit>/hydra-params', methods=['GET'])
def api_hydra_params(repo, commit):
    if is_local_revision(repo, commit):
        denied = require_local_files()
        if denied is not None:
            return denied
        # Local pseudo revisions aren't Git commits. Return parameters from the workspace.
        info = {'is_local': 1}
        text = fetch_dvc_file_distributed(repo, commit, 'params.yaml', info)
        return jsonify({'configs': [{'path': 'params.yaml', 'stages': [], 'content': yaml.safe_load(text) or {}}] if text else []})
    """Extract Hydra/YAML config parameters from dvc.yaml deps at a specific revision.

    Scans dvc.yaml stages for .yaml/.yml dependency files, groups them by
    config file, and returns their parsed content. This uses the deps declared
    by researchers rather than guessing the Hydra directory structure.
    """
    if 'user' not in session:
        return jsonify({"error": "Unauthorized"}), 401

    local_repo_path = find_local_repo(repo)
    if not local_repo_path:
        return jsonify({"error": "Repository not found on headnode"}), 404

    try:
        # 1. Get dvc.yaml at this commit
        res = subprocess.run(
            ["git", "show", f"{commit}:dvc.yaml"],
            cwd=local_repo_path, capture_output=True, text=True, timeout=5
        )
        if res.returncode != 0:
            return jsonify({"configs": []})

        dvc_data = yaml.safe_load(res.stdout) or {}
        stages = dvc_data.get("stages", {})

        # 2. Collect all YAML deps across all stages
        yaml_deps = {}  # path -> set of stage names that reference it
        for stage_name, stage_def in stages.items():
            if not isinstance(stage_def, dict):
                continue

            deps_list = stage_def.get("deps", [])
            # Handle foreach/do pattern
            do_block = stage_def.get("do", {})
            if isinstance(do_block, dict):
                deps_list = (deps_list or []) + (do_block.get("deps", []) or [])

            if not deps_list:
                continue

            for dep in deps_list:
                dep_path = dep if isinstance(dep, str) else (list(dep.keys())[0] if isinstance(dep, dict) else None)
                if not dep_path:
                    continue
                # Skip template variables, hash files, and non-YAML deps
                if "${" in dep_path or ".dvc-viewer/" in dep_path:
                    continue
                if dep_path.endswith(('.yaml', '.yml')):
                    if dep_path not in yaml_deps:
                        yaml_deps[dep_path] = set()
                    yaml_deps[dep_path].add(stage_name)

        # 3. Fetch content of each YAML config at the commit
        configs = []
        for config_path, stage_names in sorted(yaml_deps.items()):
            try:
                res_cfg = subprocess.run(
                    ["git", "show", f"{commit}:{config_path}"],
                    cwd=local_repo_path, capture_output=True, text=True, timeout=5
                )
                if res_cfg.returncode == 0 and res_cfg.stdout.strip():
                    parsed = yaml.safe_load(res_cfg.stdout)
                    configs.append({
                        "path": config_path,
                        "stages": sorted(stage_names),
                        "content": parsed if parsed else {}
                    })
            except Exception:
                continue

        return jsonify({"configs": configs})

    except Exception as e:
        app.logger.error(f"Error fetching Hydra params for {repo}@{commit}: {e}")
        return jsonify({"error": str(e)}), 500

def extract_metrics_and_plots_paths(dvc_yaml_data):
    """Extract metrics/plots paths from dvc.yaml, with stage name and type info.
    
    Returns:
        path_info: dict mapping path -> {"stage": str, "type": "metric"|"plot"}
        pattern_info: list of (compiled_regex, stage_name, type_str)
    """
    path_info = {}       # path -> {"stage": stage_name, "type": "metric"|"plot"}
    pattern_info = []    # [(compiled_regex, stage_name, type_str)]
    
    def resolve_item(item, stage_name, artifact_type):
        if not item:
            return
        if isinstance(item, list):
            for x in item:
                resolve_item(x, stage_name, artifact_type)
        elif isinstance(item, dict):
            for k in item.keys():
                if isinstance(k, str):
                    add_path(k, stage_name, artifact_type)
        elif isinstance(item, str):
            add_path(item, stage_name, artifact_type)
            
    def add_path(p, stage_name, artifact_type):
        norm_p = os.path.normpath(p).replace('\\', '/')
        if "${" in norm_p:
            # Transform to regex pattern
            # e.g., "artifacts/metrics-${item}.json" -> "^artifacts/metrics-.*\.json$"
            pattern_str = re.escape(norm_p)
            pattern_str = re.sub(r'\\\$\\\{[^}]+\\\}', '.*', pattern_str)
            try:
                pattern_info.append((re.compile(f"^{pattern_str}$"), stage_name, artifact_type))
            except Exception as e:
                app.logger.warning(f"Failed to compile regex for pattern {norm_p}: {e}")
        else:
            path_info[norm_p] = {"stage": stage_name, "type": artifact_type}

    if isinstance(dvc_yaml_data, dict):
        stages = dvc_yaml_data.get("stages", {})
        if isinstance(stages, dict):
            for stage_name, stage_def in stages.items():
                if not isinstance(stage_def, dict):
                    continue
                
                # Check metrics & plots in stage
                for art_type, key in [("metric", "metrics"), ("plot", "plots")]:
                    resolve_item(stage_def.get(key), stage_name, art_type)
                
                # Check if it is a foreach / do
                do_block = stage_def.get("do", {})
                if isinstance(do_block, dict):
                    for art_type, key in [("metric", "metrics"), ("plot", "plots")]:
                        resolve_item(do_block.get(key), stage_name, art_type)
                    
        # DVC 1.0 or other styles might have top level plots/metrics
        for art_type, key in [("metric", "metrics"), ("plot", "plots")]:
            resolve_item(dvc_yaml_data.get(key), "_top_level", art_type)
        
    return path_info, pattern_info

def is_matching_artifact(file_path, path_info, pattern_info):
    """Check if file_path is a declared artifact. Returns (stage, type) or None."""
    norm_path = os.path.normpath(file_path).replace('\\', '/')
    if norm_path in path_info:
        info = path_info[norm_path]
        return info["stage"], info["type"]
    for pat, stage_name, art_type in pattern_info:
        if pat.match(norm_path):
            return stage_name, art_type
    return None

def _collect_paths(item, paths_set):
    """Recursively collect all path strings from a metrics/plots declaration."""
    if not item:
        return
    if isinstance(item, list):
        for x in item:
            _collect_paths(x, paths_set)
    elif isinstance(item, dict):
        for k in item.keys():
            if isinstance(k, str):
                paths_set.add(os.path.normpath(k).replace('\\', '/'))
    elif isinstance(item, str):
        paths_set.add(os.path.normpath(item).replace('\\', '/'))

def _classify_artifact_type(file_path, path_info, pattern_info,
                            declared_metrics_paths, declared_plots_paths):
    """Determine if a file is a metric, plot, or not an artifact.
    
    Uses multiple strategies:
    1. Exact match in path_info (non-foreach paths from dvc.yaml)
    2. Regex match in pattern_info (foreach paths from dvc.yaml)  
    3. Check if the path matches any declared metric/plot template after variable resolution (${...})
    
    Returns: "metric", "plot", or None (STRICT: no heuristic fallback by extension).
    """
    norm_path = os.path.normpath(file_path).replace('\\', '/')

    # Strategy 1: Exact match from dvc.yaml (non-foreach stages)
    if norm_path in path_info:
        return path_info[norm_path]["type"]
    
    # Strategy 2: Regex pattern match (foreach stages)
    for pat, stage_name, art_type in pattern_info:
        if pat.match(norm_path):
            return art_type
    
    # Strategy 3: Check if file_path matches any declared template ${...}
    for mp in declared_metrics_paths:
        mp_norm = os.path.normpath(mp).replace('\\', '/')
        if "${" in mp_norm:
            parts = mp_norm.split("${")
            prefix = parts[0]
            suffix = parts[-1].split("}")[-1] if "}" in parts[-1] else ""
            if norm_path.startswith(prefix) and norm_path.endswith(suffix):
                return "metric"
    
    for pp in declared_plots_paths:
        pp_norm = os.path.normpath(pp).replace('\\', '/')
        if "${" in pp_norm:
            parts = pp_norm.split("${")
            prefix = parts[0]
            suffix = parts[-1].split("}")[-1] if "}" in parts[-1] else ""
            if norm_path.startswith(prefix) and norm_path.endswith(suffix):
                return "plot"
    
    # STRICT: Return None if not declared in dvc.yaml
    return None

def extract_artifacts_from_lock(dvc_lock_data, dvc_yaml_data):
    """Extract all metrics/plots artifacts from dvc.lock using dvc.yaml for type classification.
    
    dvc.lock contains the resolved paths (no ${item} variables) for each stage.
    dvc.yaml contains the template patterns that tell us if a path is a metric or plot.
    
    Returns:
        list of dicts: [{"path": str, "stage": str, "artifact_type": "metric"|"plot"}, ...]
    """
    # 1. Build type classifier from dvc.yaml (metrics vs plots patterns)
    path_info, pattern_info = extract_metrics_and_plots_paths(dvc_yaml_data)
    
    # 2. Also build a set of all metrics/plots paths declared in dvc.yaml 
    declared_metrics_paths = set()
    declared_plots_paths = set()
    if isinstance(dvc_yaml_data, dict):
        stages = dvc_yaml_data.get("stages", {})
        if isinstance(stages, dict):
            for stage_name, stage_def in stages.items():
                if not isinstance(stage_def, dict):
                    continue
                # Direct stage metrics/plots
                for paths_set, key in [(declared_metrics_paths, "metrics"), (declared_plots_paths, "plots")]:
                    _collect_paths(stage_def.get(key), paths_set)
                # foreach/do block
                do_block = stage_def.get("do", {})
                if isinstance(do_block, dict):
                    for paths_set, key in [(declared_metrics_paths, "metrics"), (declared_plots_paths, "plots")]:
                        _collect_paths(do_block.get(key), paths_set)

    # 3. Extract all outs from dvc.lock stages
    artifacts = []
    seen_paths = set()
    
    if not isinstance(dvc_lock_data, dict):
        return artifacts
        
    lock_stages = dvc_lock_data.get("stages", dvc_lock_data)
    if not isinstance(lock_stages, dict):
        return artifacts
    
    for stage_name, stage_def in lock_stages.items():
        if not isinstance(stage_def, dict):
            continue
            
        outs = stage_def.get("outs", [])
        if not isinstance(outs, list):
            continue
            
        for out_entry in outs:
            if not isinstance(out_entry, dict):
                continue
            file_path = out_entry.get("path")
            if not file_path:
                continue
            norm_file_path = os.path.normpath(file_path).replace('\\', '/')
            if norm_file_path in seen_paths:
                continue
            
            # Classify: is this path a metric or plot?
            artifact_type = _classify_artifact_type(
                norm_file_path, path_info, pattern_info,
                declared_metrics_paths, declared_plots_paths
            )
            
            if artifact_type:
                # Clean stage name: "step_foo@tomplay" -> "step_foo"
                clean_stage = stage_name.split("@")[0] if "@" in stage_name else stage_name
                artifacts.append({
                    "path": norm_file_path,
                    "stage": clean_stage,
                    "artifact_type": artifact_type
                })
                seen_paths.add(norm_file_path)
    
    return artifacts

def fetch_dvc_file_distributed(repo, rev, file_path, job_info=None):
    """
    Fetch a DVC metadata file (dvc.yaml, dvc.lock, *.dvc) using distributed P2P resolution.
    
    Order of resolution:
    1. Local job filesystem / git on headnode (if is_local=1 and local_repo_path exists).
    2. Worker P2P HTTP API (if job ran on worker with online service_url).
    3. Headnode Git clone in REPOS_DIR (with fetch using GITHUB_PAT).
    4. Auto-clone into REPOS_DIR via find_local_repo if needed.
    
    Returns: string content or None
    """
    norm_file_path = os.path.normpath(file_path).replace('\\', '/')
    
    if job_info and job_info.get('is_local'):
        worker = job_info.get('service_url') or local_worker(repo)
        if not worker or not CLUSTER_TOKEN:
            return None
        response = requests.get(
            worker + '/api/worker/dvc/get',
            params={'repo': repo, 'local': '1', 'path': norm_file_path},
            headers={'Authorization': f'Bearer {CLUSTER_TOKEN}'},
            timeout=10, allow_redirects=False,
        )
        return response.text if response.status_code == 200 else None

    # 2. Worker P2P HTTP API check
    worker_url = None
    if job_info and job_info.get('service_url') and job_info.get('worker_status') == 'online':
        worker_url = job_info['service_url']
    elif job_info and job_info.get('worker_id'):
        try:
            with get_db_conn() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT service_url, status FROM workers WHERE worker_id = ?", (job_info['worker_id'],))
                w_row = cursor.fetchone()
                if w_row and w_row['status'] == 'online':
                    worker_url = w_row['service_url']
        except Exception as e:
            app.logger.warning(f"Failed to query worker {job_info.get('worker_id')} status: {e}")

    if not worker_url:
        try:
            with get_db_conn() as conn:
                cursor = conn.cursor()
                cursor.execute('''
                    SELECT DISTINCT w.service_url
                    FROM jobs j
                    JOIN workers w ON j.worker_id = w.worker_id
                    WHERE j.repo = ? AND w.status = 'online' AND w.service_url IS NOT NULL
                    ORDER BY j.finished_at DESC LIMIT 1
                ''', (repo,))
                w_row = cursor.fetchone()
                if w_row:
                    worker_url = w_row['service_url']
        except Exception as e:
            app.logger.warning(f"Failed to find online worker for repo {repo}: {e}")

    if worker_url:
        rev_param = f"&rev={rev}" if rev else ""
        url = f"{worker_url}/api/worker/dvc/get?repo={repo}{rev_param}&path={norm_file_path}"
        app.logger.info(f"🌐 [P2P Resolution] Querying worker {worker_url} for {norm_file_path}@{rev or 'HEAD'}")
        try:
            resp = requests.get(url, timeout=10)
            if resp.status_code == 200 and resp.text.strip():
                return resp.text
            else:
                app.logger.info(f"Worker {worker_url} returned status {resp.status_code} for {norm_file_path}")
        except Exception as e:
            app.logger.warning(f"Worker {worker_url} P2P request failed for {norm_file_path}: {e}")

    # 3. Headnode Git clone fallback (with auto-clone if needed)
    local_repo_path = find_local_repo(repo)
    if local_repo_path:
        pat = os.environ.get("GITHUB_PAT") or os.environ.get("GH_TOKEN")
        clean_url = f"https://github.com/{repo}.git"
        try:
            subprocess.run(["git", "remote", "set-url", "origin", clean_url], cwd=local_repo_path, capture_output=True, timeout=5)
        except Exception:
            pass
        try:
            subprocess.run(["git", "-c", "credential.helper=", "fetch", "--all", "--prune"], cwd=local_repo_path, capture_output=True, timeout=15, env=_git_auth_env(pat))
        except Exception as e:
            app.logger.warning(f"git fetch failed in {local_repo_path}: {e}")

        refs_to_try = []
        if rev:
            refs_to_try.extend([rev, f"origin/{rev}"])
        refs_to_try.extend(["origin/main", "HEAD"])

        for ref in refs_to_try:
            try:
                res = subprocess.run(
                    ["git", "show", f"{ref}:{norm_file_path}"],
                    cwd=local_repo_path, capture_output=True, text=True, timeout=5
                )
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout
            except Exception as e:
                pass

    return None

def parse_dvc_metadata(yaml_content, target_path):
    """Resilient DVC metadata parser for extracting md5 and size of target_path."""
    if not yaml_content:
        return None
    norm_target_path = os.path.normpath(target_path).replace('\\', '/')
    target_base = os.path.basename(norm_target_path)
    try:
        data = yaml.safe_load(yaml_content)
        if isinstance(data, dict):
            if 'outs' in data and isinstance(data['outs'], list):
                for out in data['outs']:
                    if isinstance(out, dict):
                        p = os.path.normpath(out.get('path', '')).replace('\\', '/')
                        if p == norm_target_path or os.path.basename(p) == target_base:
                            return {'md5': out.get('md5'), 'size': out.get('size')}
            if 'stages' in data and isinstance(data['stages'], dict):
                for stage in data['stages'].values():
                    if isinstance(stage, dict):
                        for out_key in ('outs', 'metrics', 'plots'):
                            outs = stage.get(out_key, [])
                            if isinstance(outs, list):
                                for out in outs:
                                    if isinstance(out, dict):
                                        p = os.path.normpath(out.get('path', '')).replace('\\', '/')
                                        if p == norm_target_path or os.path.basename(p) == target_base:
                                            return {'md5': out.get('md5'), 'size': out.get('size')}
                                    elif isinstance(out, str):
                                        p = os.path.normpath(out).replace('\\', '/')
                                        if p == norm_target_path or os.path.basename(p) == target_base:
                                            return {'md5': None, 'size': None}
    except Exception as e:
        app.logger.warning(f"Failed to parse DVC yaml content via yaml.safe_load: {e}")

    # Regex/line fallback
    blocks = []
    current_block = {}
    in_outs = False
    for line in yaml_content.splitlines():
        line_strip = line.strip()
        if not line_strip:
            continue
        if line_strip.startswith('outs:') or line_strip.startswith('metrics:') or line_strip.startswith('plots:'):
            in_outs = True
            continue
        elif in_outs and len(line) - len(line.lstrip()) == 0:
            in_outs = False
        if in_outs or 'outs' in line_strip or 'metrics' in line_strip or 'plots' in line_strip:
            if line_strip.startswith('-') or line_strip.startswith('path:'):
                if current_block and 'path' in current_block:
                    blocks.append(current_block)
                    current_block = {}
            if ':' in line_strip:
                parts = line_strip.split(':', 1)
                key = parts[0].strip().replace('-', '').strip()
                val = parts[1].strip().strip('"').strip("'")
                if key in ['path', 'md5', 'size']:
                    current_block[key] = val
    if current_block and 'path' in current_block:
        blocks.append(current_block)
        
    for b in blocks:
        p = os.path.normpath(b.get('path', '')).replace('\\', '/')
        if p == norm_target_path or os.path.basename(p) == target_base or norm_target_path.endswith('/' + p):
            return {
                'md5': b.get('md5'),
                'size': int(b['size']) if b.get('size') and str(b['size']).isdigit() else None
            }
    return None


@app.route('/api/projects/<path:repo>/branches', methods=['GET'])
def api_project_branches(repo):
    """List all distinct branches that have runs (completed or running) for this project."""
    if 'user' not in session:
        return jsonify({"error": "Unauthorized"}), 401

    branches = []
    try:
        with get_db_conn() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT DISTINCT branch, MAX(created_at) as last_run
                FROM jobs 
                WHERE repo = ? AND status IN ('completed', 'running', 'assigned')
                      AND commit_hash IS NOT NULL
                      AND branch IS NOT NULL
                GROUP BY branch
                ORDER BY last_run DESC
            ''', (repo,))
            branches = [{"name": row["branch"], "last_run": row["last_run"]} for row in cursor.fetchall()]
    except Exception:
        pass

    return jsonify(branches)


# Caching Thread-Safe & Rate Limiting for Artifacts
commit_artifacts_cache = {}
commit_artifacts_lock = threading.Lock()
MAX_COMMIT_CACHE_SIZE = 500

latest_artifacts_cache = {}
latest_artifacts_lock = threading.Lock()
LATEST_ARTIFACTS_TTL = 15.0

last_git_fetch_time = {}
git_fetch_lock = threading.Lock()
GIT_FETCH_MIN_INTERVAL = 60.0


def normalize_iso_utc(date_val):
    """Normalize date representations (SQLite 'YYYY-MM-DD HH:MM:SS', Git '%aI',
    or datetime objects) into strict ISO 8601 UTC ('YYYY-MM-DDTHH:MM:SSZ').
    Returns None if date_val is None or empty. Raises ValueError on malformed inputs.
    """
    if not date_val:
        return None
    if isinstance(date_val, datetime.datetime):
        dt = date_val
    elif isinstance(date_val, str):
        cleaned = date_val.strip()
        if not cleaned:
            return None
        if cleaned.endswith('Z'):
            cleaned = cleaned[:-1] + '+00:00'
        dt = datetime.datetime.fromisoformat(cleaned)
    else:
        raise ValueError(f"Unsupported date type: {type(date_val)}")

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    else:
        dt = dt.astimezone(datetime.timezone.utc)

    if dt.microsecond == 0:
        return dt.strftime('%Y-%m-%dT%H:%M:%SZ')
    else:
        return dt.strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def _extract_branch_artifacts(branch, job_info, repo, local_repo_path):
    """
    Extract artifacts for a single branch, using commit-level caching if rev is an immutable SHA.
    """
    rev = (job_info.get('commit_hash') if job_info else None) or branch
    is_sha = bool((job_info and job_info.get('commit_hash') and job_info.get('commit_hash') == rev) or (rev and re.fullmatch(r'[0-9a-fA-F]{40}', rev)))
    cache_key = f"{repo}::{rev}"

    if is_sha:
        with commit_artifacts_lock:
            if cache_key in commit_artifacts_cache:
                cached_artifacts, cached_date = commit_artifacts_cache[cache_key]
                res = []
                for art in cached_artifacts:
                    norm_p = os.path.normpath(art["path"]).replace('\\', '/')
                    res.append({
                        "path": norm_p,
                        "is_dir": False,
                        "size": 0,
                        "isout": True,
                        "created_at": cached_date,
                        "stage": art["stage"],
                        "artifact_type": art["artifact_type"],
                        "branch": branch
                    })
                return res

    # Distributed P2P retrieval of dvc.yaml and dvc.lock
    dvc_yaml_str = fetch_dvc_file_distributed(repo, rev, "dvc.yaml", job_info)
    dvc_lock_str = fetch_dvc_file_distributed(repo, rev, "dvc.lock", job_info)

    dvc_yaml_data = {}
    if dvc_yaml_str:
        try:
            dvc_yaml_data = yaml.safe_load(dvc_yaml_str) or {}
        except Exception as e:
            app.logger.warning(f"Failed to parse dvc.yaml for {repo}@{branch}: {e}")

    dvc_lock_data = {}
    if dvc_lock_str:
        try:
            dvc_lock_data = yaml.safe_load(dvc_lock_str) or {}
        except Exception as e:
            app.logger.warning(f"Failed to parse dvc.lock for {repo}@{branch}: {e}")

    if not dvc_yaml_data and not dvc_lock_data:
        return []

    artifacts = extract_artifacts_from_lock(dvc_lock_data, dvc_yaml_data)
    if not artifacts:
        return []

    branch_date = job_info.get('created_at') if job_info else None
    if local_repo_path:
        ref = f"origin/{branch}"
        res_check = subprocess.run(
            ["git", "rev-parse", "--verify", ref],
            cwd=local_repo_path, capture_output=True, text=True, timeout=5
        )
        if res_check.returncode == 0:
            res_date = subprocess.run(
                ["git", "log", ref, "-1", "--format=%aI", "--", "dvc.lock"],
                cwd=local_repo_path, capture_output=True, text=True, timeout=5
            )
            if res_date.returncode == 0 and res_date.stdout.strip():
                branch_date = res_date.stdout.strip()

    if branch_date:
        try:
            branch_date = normalize_iso_utc(branch_date)
        except Exception as e:
            app.logger.warning(f"Failed to normalize branch_date {branch_date!r} for {branch}: {e}")
            branch_date = None

    if is_sha:
        with commit_artifacts_lock:
            if len(commit_artifacts_cache) >= MAX_COMMIT_CACHE_SIZE:
                first_key = next(iter(commit_artifacts_cache))
                commit_artifacts_cache.pop(first_key, None)
            commit_artifacts_cache[cache_key] = (artifacts, branch_date)

    branch_artifacts = []
    for artifact in artifacts:
        norm_path = os.path.normpath(artifact["path"]).replace('\\', '/')
        branch_artifacts.append({
            "path": norm_path,
            "is_dir": False,
            "size": 0,
            "isout": True,
            "created_at": branch_date,
            "stage": artifact["stage"],
            "artifact_type": artifact["artifact_type"],
            "branch": branch
        })

    return branch_artifacts


@app.route('/api/projects/<path:repo>/artifacts/latest', methods=['GET'])
def api_latest_artifacts(repo):
    if 'user' not in session:
        return jsonify({"error": "Unauthorized"}), 401

    is_force = request.args.get('force', '').lower() in ['true', '1'] or request.args.get('refresh', '').lower() in ['true', '1']

    # Optional branch filter from query param (comma-separated)
    branch_filter = request.args.get('branches', '').strip()
    cache_key = f"{repo}::{branch_filter}"

    if not is_force:
        now = time.time()
        with latest_artifacts_lock:
            if cache_key in latest_artifacts_cache:
                cached_time, cached_data = latest_artifacts_cache[cache_key]
                if now - cached_time < LATEST_ARTIFACTS_TTL:
                    app.logger.info(f"[Artifacts] Returning {len(cached_data)} cached artifacts for {repo} (cache hit)")
                    return jsonify(cached_data)
    else:
        with latest_artifacts_lock:
            latest_artifacts_cache.pop(cache_key, None)

    selected_branches = [b.strip() for b in branch_filter.split(',') if b.strip()] if branch_filter else None

    # Fetch latest job info per branch from DB
    jobs_by_branch = {}
    all_branches = set()
    try:
        with get_db_conn() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT j.job_id, j.branch, j.commit_hash, j.status, j.worker_id, j.is_local, j.local_repo_path, j.created_at, j.finished_at,
                       w.service_url, w.status as worker_status
                FROM jobs j
                LEFT JOIN workers w ON j.worker_id = w.worker_id
                WHERE j.repo = ?
                ORDER BY j.created_at DESC
            ''', (repo,))
            for row in cursor.fetchall():
                j = dict(row)
                b = j.get('branch')
                if b:
                    all_branches.add(b)
                    if b not in jobs_by_branch:
                        jobs_by_branch[b] = j
    except Exception as e:
        app.logger.warning(f"Failed to fetch jobs for repo {repo}: {e}")

    # Always include main/master
    if 'main' not in all_branches:
        all_branches.add('main')

    branches_to_scan = sorted(list(all_branches))
    if selected_branches:
        branches_to_scan = [b for b in branches_to_scan if b in selected_branches]
        if not branches_to_scan:
            branches_to_scan = selected_branches

    # Headnode local repo (if available, do rate-limited git fetch to refresh refs and file dates)
    local_repo_path = find_local_repo(repo)
    if local_repo_path:
        pat = os.environ.get("GITHUB_PAT") or os.environ.get("GH_TOKEN")
        clean_url = f"https://github.com/{repo}.git"
        try:
            subprocess.run(["git", "remote", "set-url", "origin", clean_url], cwd=local_repo_path, capture_output=True, timeout=5)
        except Exception:
            pass

        should_fetch = is_force
        if not should_fetch:
            now = time.time()
            with git_fetch_lock:
                last_fetch = last_git_fetch_time.get(repo, 0)
                if now - last_fetch >= GIT_FETCH_MIN_INTERVAL:
                    should_fetch = True

        if should_fetch:
            try:
                subprocess.run(["git", "-c", "credential.helper=", "fetch", "--all", "--prune"], cwd=local_repo_path, capture_output=True, timeout=15, env=_git_auth_env(pat))
                with git_fetch_lock:
                    last_git_fetch_time[repo] = time.time()
            except Exception as e:
                app.logger.warning(f"git fetch failed in {local_repo_path}: {e}")

    # Parallel multi-branch extraction
    branch_results = []
    max_workers = min(8, len(branches_to_scan) or 1)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_branch = {
            executor.submit(_extract_branch_artifacts, branch, jobs_by_branch.get(branch), repo, local_repo_path): branch
            for branch in branches_to_scan
        }
        for future in concurrent.futures.as_completed(future_to_branch):
            branch = future_to_branch[future]
            try:
                b_artifacts = future.result()
                if b_artifacts:
                    branch_results.extend(b_artifacts)
            except Exception as e:
                app.logger.warning(f"Failed to extract artifacts for branch {branch}: {e}")

    best_artifacts = {}  # norm_path -> artifact_dict
    for item in branch_results:
        norm_path = item["path"]
        artifact_date = item.get("created_at")

        if norm_path not in best_artifacts or (artifact_date and (
            not best_artifacts[norm_path]["created_at"] or
            artifact_date > best_artifacts[norm_path]["created_at"]
        )):
            best_artifacts[norm_path] = item

    files = list(best_artifacts.values())

    # Cache latest artifacts response
    with latest_artifacts_lock:
        latest_artifacts_cache[cache_key] = (time.time(), files)

    app.logger.info(f"[Artifacts] Returning {len(files)} artifacts for {repo} (scanned {len(branches_to_scan)} branches)")
    return jsonify(files)


@app.route('/api/projects/<path:repo>/artifact/history', methods=['GET'])
def api_artifact_history(repo):
    if 'user' not in session:
        return jsonify({"error": "Unauthorized"}), 401

    file_path = request.args.get('path', '')
    if not file_path:
        return jsonify({"error": "Missing 'path' parameter"}), 400

    norm_file_path = os.path.normpath(file_path).replace('\\', '/')

    # Fetch completed runs from DB with worker routing info
    runs = []
    try:
        with get_db_conn() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT j.job_id, j.branch, j.commit_hash, j.created_at, j.status,
                       j.worker_id, j.is_local, j.local_repo_path,
                       w.service_url, w.status as worker_status
                FROM jobs j
                LEFT JOIN workers w ON j.worker_id = w.worker_id
                WHERE j.repo = ? AND j.status = 'completed' AND j.commit_hash IS NOT NULL
                ORDER BY j.created_at DESC
            ''', (repo,))
            runs = [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        app.logger.warning(f"Failed to fetch completed runs for repo {repo}: {e}")

    if not runs:
        return jsonify([])

    # Map commit titles if local repo available
    local_repo_path = find_local_repo(repo)
    hashes = [run['commit_hash'] for run in runs if run.get('commit_hash')]
    title_map = {}
    if local_repo_path and hashes:
        try:
            res = subprocess.run(
                ["git", "--no-pager", "show", "-s", "--format=%H|%s"] + hashes,
                cwd=local_repo_path,
                capture_output=True,
                text=True
            )
            for line in res.stdout.strip().split('\n'):
                if '|' in line:
                    h, t = line.split('|', 1)
                    title_map[h] = t
        except Exception:
            pass

    history = []

    for run in runs:
        commit = run['commit_hash']
        metadata = None

        # Try direct .dvc file via distributed P2P
        dvc_file_path = norm_file_path + ".dvc"
        dvc_file_content = fetch_dvc_file_distributed(repo, commit, dvc_file_path, run)
        if dvc_file_content:
            metadata = parse_dvc_metadata(dvc_file_content, norm_file_path)

        # Try dvc.lock via distributed P2P
        if not metadata:
            dvc_lock_content = fetch_dvc_file_distributed(repo, commit, "dvc.lock", run)
            if dvc_lock_content:
                metadata = parse_dvc_metadata(dvc_lock_content, norm_file_path)

        if metadata and metadata.get('md5'):
            raw_date = run.get('created_at')
            norm_date = None
            if raw_date:
                try:
                    norm_date = normalize_iso_utc(raw_date)
                except Exception as e:
                    app.logger.warning(f"Failed to normalize run created_at {raw_date!r}: {e}")
            history.append({
                'job_id': run['job_id'],
                'branch': run['branch'],
                'commit_hash': commit,
                'commit_title': title_map.get(commit, commit[:8]),
                'created_at': norm_date,
                'md5': metadata['md5'],
                'size': metadata['size']
            })

    # Sort history chronologically (newest first) by normalized ISO UTC date
    history.sort(
        key=lambda x: x.get('created_at') or '',
        reverse=True
    )

    return jsonify(history)

# Start background threads at import/WSGI startup (so it works under Gunicorn/uWSGI as well)
# We protect it to only run once in Werkzeug's reloader if debug is enabled.
if not app.debug or os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
    try:
        init_db()
    except Exception as e:
        print(f"Error initializing DB at startup: {e}")
    
    threading.Thread(target=cleanup_inactive_viewers, daemon=True).start()
    threading.Thread(target=periodic_clean_ghosts, daemon=True).start()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)
