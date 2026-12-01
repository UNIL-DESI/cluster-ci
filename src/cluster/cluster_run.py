#!/usr/bin/env python3
"""Cluster-CI Run CLI

Helps researchers submit jobs via "Shadow Push" to a draft branch.
Compatible with Windows, macOS, and Linux.
"""

import sys
import os
import re
import time
import json
import atexit
import signal
import tempfile
import argparse
import subprocess
import threading
import queue
import urllib.request
import urllib.error
import tarfile
import hashlib
import zipfile
import shutil
import uuid
from typing import List

try:
    from src.runner.cluster_http import cluster_urlopen
except ImportError:
    # install.sh also installs this file alone; keep its transport self-contained.
    class _NoRedirects(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    def cluster_urlopen(request, timeout):
        return urllib.request.build_opener(_NoRedirects()).open(request, timeout=timeout)

# Source de vérité des défauts v3 (spec_v3_interfaces §1, W1 src/config/defaults.py)
try:
    from src.config.defaults import (
        DEFAULT_RESOURCES,
        DEFAULT_CPUS,
        DEFAULT_GPUS,
        DEFAULT_STORAGE_GB,
    )
    DEFAULT_RAM_GB = float(DEFAULT_RESOURCES["ram_gb"])
except ImportError:
    try:
        from config.defaults import (
            DEFAULT_RESOURCES,
            DEFAULT_CPUS,
            DEFAULT_GPUS,
            DEFAULT_STORAGE_GB,
        )
        DEFAULT_RAM_GB = float(DEFAULT_RESOURCES["ram_gb"])
    except ImportError:
        try:
            from scheduler.defaults import DEFAULT_RAM_GB
            DEFAULT_CPUS = 2
            DEFAULT_GPUS = 0
            DEFAULT_STORAGE_GB = 0.0
        except ImportError:
            DEFAULT_RAM_GB = 10.0
            DEFAULT_CPUS = 2
            DEFAULT_GPUS = 0
            DEFAULT_STORAGE_GB = 0.0

try:
    from src.scheduler.submit_job import (
        run_planner_for_submission,
        format_nodes_status_summary,
        print_final_dag_summary,
        check_repo_remote_matches,
        NetworkRetryTracker,
    )
except ImportError:
    try:
        from submit_job import (
            run_planner_for_submission,
            format_nodes_status_summary,
            print_final_dag_summary,
            check_repo_remote_matches,
            NetworkRetryTracker,
        )
    except ImportError:
        def check_repo_remote_matches(repo_dir, expected_repo):
            return True, None, None
        NetworkRetryTracker = None

        def run_planner_for_submission(repo_dir="."):
            import subprocess
            cluster_ci_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
            target_repo = os.path.abspath(repo_dir)
            planner_mod = os.environ.get("CLUSTER_CI_PLANNER_MODULE", "src.planner.stage_plan")
            if planner_mod != "src.planner.stage_plan" and not os.environ.get("CLUSTER_CI_PLANNER_MODULE"):
                print("❌ Error: Module du planificateur doit être 'src.planner.stage_plan'. Aucun repli autorisé.", file=sys.stderr)
                sys.exit(1)
            cmd = (
                ["uv", "run", "--no-project", "--with", "dvc==3.67.1", "python", "-m", planner_mod, "--repo", target_repo, "--json"]
                if shutil.which("uv")
                else [sys.executable, "-m", planner_mod, "--repo", target_repo, "--json"]
            )
            env = os.environ.copy()
            pythonpath = env.get("PYTHONPATH", "")
            existing_paths = [p for p in pythonpath.split(os.pathsep) if p]
            all_paths = [cluster_ci_root, target_repo] + [p for p in existing_paths if p not in (cluster_ci_root, target_repo)]
            env["PYTHONPATH"] = os.pathsep.join(all_paths)
            proc = subprocess.run(cmd, cwd=target_repo, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if proc.returncode != 0:
                print(f"❌ Error: Échec du planificateur W1 ({proc.returncode}): {proc.stderr or proc.stdout}", file=sys.stderr)
                sys.exit(proc.returncode or 1)
            try:
                return json.loads(proc.stdout)
            except Exception as e:
                print(f"❌ Error: Sortie JSON invalide du planificateur W1: {e}", file=sys.stderr)
                sys.exit(1)

        def format_nodes_status_summary(nodes):
            if not nodes:
                return None, []
            node_list = []
            if isinstance(nodes, dict):
                if "nodes" in nodes and isinstance(nodes["nodes"], list):
                    node_list = nodes["nodes"]
                else:
                    for k, v in nodes.items():
                        if isinstance(v, dict):
                            node_list.append({"name": k, **v})
                        else:
                            node_list.append({"name": k, "status": str(v)})
            elif isinstance(nodes, list):
                node_list = nodes
            if not node_list:
                return None, []
            counts = {"done": 0, "running": 0, "ready": 0, "failed": 0, "blocked": 0, "missing_deps": 0, "pending": 0, "skipped": 0}
            running_nodes, failed_nodes, blocked_nodes = [], [], []
            for n in node_list:
                name = n.get("name") or n.get("node_name") or "unknown"
                st = (n.get("status") or "pending").lower()
                worker = n.get("worker_id") or n.get("worker")
                if st in ("done", "completed"):
                    counts["done"] += 1
                elif st == "running":
                    counts["running"] += 1
                    running_nodes.append(f"{name}@{worker}" if worker else name)
                elif st == "ready":
                    counts["ready"] += 1
                elif st == "failed":
                    counts["failed"] += 1
                    failed_nodes.append(name)
                elif st == "blocked":
                    counts["blocked"] += 1
                    blocked_nodes.append(name)
                elif st in ("missing_deps", "missing-deps"):
                    counts["missing_deps"] += 1
                    blocked_nodes.append(f"{name} (missing_deps)")
                elif st == "skipped":
                    counts["skipped"] += 1
                else:
                    counts["pending"] += 1
            summary_line = (
                f"📊 [Nœuds] done={counts['done']}, running={counts['running']}, "
                f"ready={counts['ready']}, failed={counts['failed']}, blocked={counts['blocked']}"
            )
            if counts["missing_deps"]:
                summary_line += f", missing_deps={counts['missing_deps']}"
            if counts["skipped"]:
                summary_line += f", skipped={counts['skipped']}"
            if counts["pending"]:
                summary_line += f", pending={counts['pending']}"
            details = []
            if running_nodes:
                details.append(f"▶️  En cours: {', '.join(running_nodes)}")
            if failed_nodes:
                details.append(f"❌ Échoués: {', '.join(failed_nodes)}")
            if blocked_nodes:
                details.append(f"⛔ Bloqués: {', '.join(blocked_nodes)}")
            return summary_line, details

        def print_final_dag_summary(nodes, job_id):
            if not nodes:
                return
            summary_line, details = format_nodes_status_summary(nodes)
            if not summary_line:
                return
            print("\n" + "=" * 60)
            print(f"📊 RÉSUMÉ D'EXÉCUTION DES NŒUDS (Job: {job_id})")
            print(f"   {summary_line}")
            if details:
                for d in details:
                    print(f"   {d}")
            print("=" * 60)


# Global variables for cleanup and resilient detach handling
RUN_ID = None
BRANCH = None
COMMIT_SHA = None
USER_INTERRUPTED = False
REPO_FULL_NAME = "UNIL-DESI/cluster-ci"
STATE_FILE = ".cluster-ci-run.json"
_CLEANUP_DONE = False
RUN_IS_LOCAL = None  # Selected in memory before any fallible submission work.
RUN_RESILIENT = False
DETACH_ON_INTERRUPT = False
_DETACHED = False
_RETURN_TO_MENU_ON_INTERRUPT = False
_ACTIVE_STREAM_PROC = None
PPNG_BASE_URL = os.environ.get("CLUSTER_CI_PPNG_URL", "https://ppng.io").rstrip("/")
HEARTBEAT_RE = re.compile(r"^♥(?:\s+(\d+))?$")

# Global variables and regex for tqdm and stream log optimizations
_LAST_WAS_TQDM = False
TQDM_REGEX = re.compile(r"\d+%%\s*\|[█░■□▊▋▌▍▎▏\s\-]*\|?\s*\d+/\d+\s*\[\d+:\d+")
_LAST_SYNC_ERROR_TIME = 0



# Log redirection settings
_LOG_LINE_COUNT = 0
_LOG_TEMP_FILE = None
_LOG_TEMP_FILEPATH = None


def init_log_redirection():
    """Create a unique temporary log file for the current run.

    The file is placed in the local .cluster-ci-logs/ directory,
    which is automatically added to .gitignore if not already present.
    Only the 5 most recent log files are kept (older ones are rotated out).
    """
    global _LOG_TEMP_FILE, _LOG_TEMP_FILEPATH, _LOG_LINE_COUNT
    _LOG_LINE_COUNT = 0
    
    # 1. Ensure local log directory exists
    log_dir = os.path.join(os.getcwd(), ".cluster-ci-logs")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except Exception as e:
        print(f"⚠️  Could not create log directory {log_dir}: {e}", file=sys.stderr)
        _LOG_TEMP_FILE = None
        _LOG_TEMP_FILEPATH = None
        return

    # 2. Automatically update .gitignore if necessary
    gitignore_path = os.path.join(os.getcwd(), ".gitignore")
    try:
        has_entry = False
        if os.path.exists(gitignore_path):
            with open(gitignore_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
                # Check for various formats: with/without leading slash, with/without trailing slash
                if re.search(r"^\.?cluster-ci-logs/?$", content, re.MULTILINE):
                    has_entry = True
        if not has_entry:
            with open(gitignore_path, "a", encoding="utf-8") as f:
                f.write("\n# Cluster-CI run logs\n.cluster-ci-logs/\n")
    except Exception as e:
        print(f"⚠️  Could not update .gitignore: {e}", file=sys.stderr)

    # 3. Create unique log file
    try:
        _LOG_TEMP_FILE = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix="cluster-ci-run-", suffix=".log",
            delete=False, dir=log_dir
        )
        _LOG_TEMP_FILEPATH = _LOG_TEMP_FILE.name
        print(f"\n📄 Logs are duplicated to: {_LOG_TEMP_FILEPATH}")
    except Exception as e:
        print(f"⚠️  Could not create log file: {e}", file=sys.stderr)
        _LOG_TEMP_FILE = None
        _LOG_TEMP_FILEPATH = None
        return

    # 4. Rotate logs: keep only the 5 most recent log files
    try:
        log_files = [
            os.path.join(log_dir, f) for f in os.listdir(log_dir)
            if f.startswith("cluster-ci-run-") and f.endswith(".log")
        ]
        # Sort by modification time (oldest first)
        log_files.sort(key=os.path.getmtime)
        # Delete oldest files if total count exceeds 5
        if len(log_files) > 5:
            files_to_delete = log_files[:-5]
            for f_path in files_to_delete:
                try:
                    os.remove(f_path)
                except Exception:
                    pass
    except Exception as e:
        print(f"⚠️  Could not rotate log files: {e}", file=sys.stderr)


def close_log_redirection():
    """Close the temporary log file handle."""
    global _LOG_TEMP_FILE
    if _LOG_TEMP_FILE:
        try:
            _LOG_TEMP_FILE.close()
        except Exception:
            pass
        _LOG_TEMP_FILE = None


def print_log_summary():
    """Print a final summary pointing to the log file."""
    if _LOG_TEMP_FILEPATH:
        print(f"\n{'='*80}")
        print(f"📋 Total log output: {_LOG_LINE_COUNT} lines.")
        print(f"📂 Full logs saved to: {_LOG_TEMP_FILEPATH}")
        print(f"{'='*80}")


def _iter_env_candidate_files():
    """Yield candidate .env files in precedence order: CWD, user home, installed cluster-ci root."""
    candidates = [
        os.path.join(os.getcwd(), ".env"),
        os.path.expanduser("~/.cluster-ci/.env"),
        os.path.expanduser("~/.cluster-ci.env"),
        os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".env")),
    ]
    seen = set()
    for path in candidates:
        norm = os.path.normcase(os.path.abspath(path))
        if norm not in seen and os.path.isfile(path):
            seen.add(norm)
            yield path


def _discover_env_value(keys):
    """Find first non-empty value for any key in process env or candidate .env files."""
    for key in keys:
        val = os.environ.get(key)
        if val and val.strip():
            return val.strip().strip('"').strip("'")
    for env_file in _iter_env_candidate_files():
        try:
            with open(env_file, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    if k.strip() in keys:
                        cleaned = v.strip().strip('"').strip("'")
                        if cleaned:
                            return cleaned
        except Exception:
            pass
    return None


def discover_headnode_url():
    """Discover the headnode URL from env vars, project .env, home config, or cluster-ci .env."""
    url = _discover_env_value(("HEADNODE_URL",))
    if url:
        return url.rstrip("/")
    ip = _discover_env_value(("HEADNODE_IP",))
    if ip:
        return f"http://{ip}:5000"
    return None


def discover_cluster_token():
    """Discover CLUSTER_TOKEN from env vars, project .env, home config, or cluster-ci .env."""
    token = _discover_env_value(("CLUSTER_TOKEN", "CLUSTER_CI_TOKEN"))
    if token:
        os.environ["CLUSTER_TOKEN"] = token
    return token


def _fetch_scheduler_status(headnode_url, cluster_token=None, timeout=10):
    """Fetch GET /scheduler_status JSON from headnode."""
    if not headnode_url:
        return None
    req = urllib.request.Request(f"{headnode_url.rstrip('/')}/scheduler_status")
    if cluster_token:
        req.add_header("Authorization", f"Bearer {cluster_token}")
    with cluster_urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def resolve_headnode_job_id(headnode_url, query_id, cluster_token=None):
    """Resolve a full job_id or short hex prefix against active/pending jobs on the headnode."""
    if not headnode_url or not query_id:
        return query_id
    q = str(query_id).strip().lower()
    try:
        data = _fetch_scheduler_status(headnode_url, cluster_token=cluster_token) or {}
    except Exception:
        return query_id
    matches = []
    for item in data.get("queue", []) or []:
        jid = str(item.get("job_id") or "")
        if jid.lower() == q:
            return jid
        if jid.lower().startswith(q):
            matches.append(jid)
    for w in data.get("workers", []) or []:
        aj = w.get("active_job")
        if isinstance(aj, dict):
            jid = str(aj.get("job_id") or "")
            if jid.lower() == q:
                return jid
            if jid.lower().startswith(q) and jid not in matches:
                matches.append(jid)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        print(f"❌ Ambiguous job ID prefix '{query_id}': matches {', '.join(matches)}", file=sys.stderr)
        sys.exit(1)
    return query_id


def find_job_id_from_headnode(headnode_url, repo, branch=None, username=None, cluster_token=None, timeout=10):
    """Query the headnode to find an active/pending job_id for a repo (exact branch, or fallback by user)."""
    if not headnode_url:
        return None
    # 1. Check /scheduler_status first (covers pending queue & running workers across all branches including main)
    try:
        status_data = _fetch_scheduler_status(headnode_url, cluster_token=cluster_token, timeout=timeout) or {}
        all_active = list(status_data.get("queue", []) or [])
        for w in status_data.get("workers", []) or []:
            if isinstance(w.get("active_job"), dict):
                all_active.append(w["active_job"])
        if branch:
            for item in all_active:
                if item.get("repo") == repo and item.get("branch") == branch:
                    return item.get("job_id")
        if username:
            for item in all_active:
                if item.get("repo") == repo and item.get("username") == username:
                    return item.get("job_id")
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
        # Headnode unreachable (e.g. off VPN) — do not waste another timeout on the fallback route.
        return None
    except Exception:
        pass
    # 2. Fallback to project runs endpoint
    try:
        url = f"{headnode_url.rstrip('/')}/api/projects/{repo}/runs"
        req = urllib.request.Request(url)
        if cluster_token:
            req.add_header("Authorization", f"Bearer {cluster_token}")
        with cluster_urlopen(req, timeout=min(5, timeout)) as resp:
            runs = json.loads(resp.read().decode())
            if branch:
                for run in runs:
                    if run.get("status") in ("running", "assigned", "pending") and run.get("branch") == branch:
                        return run.get("job_id")
            if username:
                for run in runs:
                    if run.get("status") in ("running", "assigned", "pending") and run.get("username") == username:
                        return run.get("job_id")
    except Exception:
        pass
    return None


def print_cluster_queue(headnode_url, cluster_token=None):
    """Print live cluster workers and pending queue from headnode /scheduler_status."""
    data = _fetch_scheduler_status(headnode_url, cluster_token=cluster_token)
    workers = data.get("workers", []) or []
    queue_items = data.get("queue", []) or []

    print(f"🖥️  Cluster Workers ({len(workers)}) — {headnode_url}")
    print("=" * 88)
    if not workers:
        print("  (no workers registered)")
    for w in workers:
        host = w.get("hostname") or w.get("worker_id", "?")[:8]
        st = w.get("status", "?")
        gpu_name = w.get("gpu_name") or "CPU"
        gpus_alloc = w.get("gpus_allocated", 0)
        gpus_tot = w.get("gpus_total", w.get("gpu_count", 0))
        ram_tot = w.get("total_ram_gb") or 0
        holders = w.get("gpu_holders") or {}
        aj = w.get("active_job")
        if aj:
            aj_desc = f"RUNNING {str(aj.get('job_id',''))[:8]} | {aj.get('username','?')} | {aj.get('repo','?')}@{aj.get('branch','?')}"
        elif holders:
            flat_holders = [h for vals in holders.values() for h in (vals if isinstance(vals, list) else [vals])]
            aj_desc = f"GPU HELD: {', '.join(str(x) for x in flat_holders)}"
        else:
            aj_desc = "IDLE"
        print(f"  {host:<10} [{st}] {gpu_name:<26} GPU {gpus_alloc}/{gpus_tot} | RAM {ram_tot:.0f}GB | {aj_desc}")

    print(f"\n📋 Pending Queue ({len(queue_items)})")
    print("=" * 88)
    if not queue_items:
        print("  (queue is empty)")
    else:
        for idx, item in enumerate(queue_items, 1):
            jid = str(item.get("job_id") or "")[:8]
            prio = item.get("scheduling_priority") or item.get("priority") or "normal"
            user = item.get("username") or "?"
            repo = item.get("repo") or "?"
            br = item.get("branch") or "?"
            ram = item.get("ram_required_gb") or 0
            created = item.get("created_at") or ""
            m_tag = " [MAINTENANCE]" if item.get("is_maintenance") or item.get("job_type") == "maintenance" else ""
            print(f"  #{idx:<2} {jid} [{prio:<9}] {user:<12} {repo}@{br} (RAM {ram:.0f}GB, {created}){m_tag}")
    print("\n💡 Cancel a job: cluster-run cancel --job-id <job_id_prefix>")

def should_skip_line(line):
    """Determine if a log line should be filtered out from displays and logs."""
    if not line:
        return True
    line = line.strip()
    if not line:
        return True

    # Skip tmux status bar lines (e.g. '0:bash*   ...')
    if re.match(r"^\d+:.*\*\s", line) or "bash*" in line:
        return True
    # Skip script header/footer and SSH connection status messages
    if line.startswith("Script ") and ("started" in line or "done" in line):
        return True
    if "Connection to" in line and "closed" in line:
        return True
    if "[server exited]" in line or "[lost server]" in line:
        return True
    if "size 80x23 from a smaller client" in line:
        return True
    
    # Skip DVC progress bar fragments and artifacts
    if line == "!" or line.startswith("! ") or line.startswith("Checking out"):
        return True
    if "file/s]" in line or "files/s]" in line or "B/s]" in line:
        return True
    if re.match(r"^Checking out .+:\s+\d+%", line):
        return True
    return False

def print_line(line, force=False):
    global _LOG_LINE_COUNT, _LAST_WAS_TQDM
    if should_skip_line(line):
        return
    line = line.strip()


    # TQDM progress spam filtering and optimization
    is_tqdm = bool(TQDM_REGEX.search(line))
    if is_tqdm:
        # Interactive carriage return display to keep console clean
        print(f"\r{line}", end="", flush=True)
        
        # Avoid flooding log file with intermediate frames — only write final completion (100%)
        if "100%" in line and _LOG_TEMP_FILE:
            try:
                _LOG_TEMP_FILE.write(line + "\n")
                _LOG_TEMP_FILE.flush()
                _LOG_LINE_COUNT += 1
            except Exception:
                pass
        
        _LAST_WAS_TQDM = True
        return
    else:
        if _LAST_WAS_TQDM:
            # Append a physical newline before displaying standard log after a progress bar
            print()
            _LAST_WAS_TQDM = False

    # Always write to log file if redirection is active
    if _LOG_TEMP_FILE and "[Network]" not in line and ("[R" + chr(0xe9) + "seau]") not in line:
        try:
            _LOG_TEMP_FILE.write(line + "\n")
            _LOG_TEMP_FILE.flush()
            try:
                os.fsync(_LOG_TEMP_FILE.fileno())
            except Exception:
                pass
        except Exception:
            pass
        _LOG_LINE_COUNT += 1

    # Display to console (always, no limit)
    print(line, flush=True)

def check_dependencies(require_gh=True):
    """Verify that git (and optionally gh) are installed and accessible."""
    # Robust PATH check for Windows: add standard GitHub CLI path if not present but exists
    if sys.platform == "win32":
        standard_path = r"C:\Program Files\GitHub CLI"
        if os.path.exists(os.path.join(standard_path, "gh.exe")):
            paths = os.environ.get("PATH", "").split(os.pathsep)
            if standard_path not in paths:
                os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + standard_path

    try:
        subprocess.run(["git", "--version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        print("❌ Error: git is not installed or not in PATH.", file=sys.stderr)
        sys.exit(1)

    if require_gh:
        try:
            subprocess.run(["gh", "--version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        except (subprocess.CalledProcessError, FileNotFoundError):
            print("❌ Error: github-cli (gh) is not installed.", file=sys.stderr)
            print("Please install it: https://cli.github.com/", file=sys.stderr)
            sys.exit(1)

    # Check if in a git repository
    res = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0 or res.stdout.strip() != "true":
        print("❌ Error: Not in a git repository.", file=sys.stderr)
        sys.exit(1)

def check_gh_auth():
    """Ensure user is logged in to GitHub CLI."""
    res = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        print("🔐 GitHub CLI not authenticated. Starting login...")
        subprocess.run(["gh", "auth", "login"], check=True)

def get_current_user():
    """Retrieve GitHub username."""
    try:
        res = subprocess.run(["gh", "api", "user", "-q", ".login"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
        if res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    # Fallback to gh auth status
    try:
        res = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        match = re.search(r"account\s+([A-Za-z0-9_-]+)", res.stdout + " " + res.stderr)
        if match:
            return match.group(1)
    except Exception:
        pass
    # Fallback to git config
    try:
        res = subprocess.run(["git", "config", "user.name"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return "hjamet"

def get_repo_full_name():
    """Find the GitHub repository name from remote origin URL."""
    global REPO_FULL_NAME
    try:
        res = subprocess.run(["git", "config", "--get", "remote.origin.url"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
        url = res.stdout.strip()
        # Extract owner/repo from URL (HTTPS or SSH)
        match = re.search(r"github\.com[:/]([^/]+/[^/.]+)(?:\.git)?", url)
        if match:
            REPO_FULL_NAME = match.group(1)
    except Exception:
        # Fallback to default
        pass
    return REPO_FULL_NAME

def read_run_state():
    """Read persisted local run state file if present and valid."""
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None

def save_run_state(
    run_id,
    branch,
    commit_sha,
    job_id=None,
    headnode_url=None,
    is_local=False,
    resilient=False,
    repo=None,
):
    """Persist active run info to a state file for orphan detection and resilient resume."""
    try:
        state = {
            "run_id": run_id,
            "branch": branch,
            "commit_sha": commit_sha,
            "pid": os.getpid(),
            "job_id": job_id,
            "headnode_url": headnode_url,
            "cluster_token": os.environ.get("CLUSTER_TOKEN"),
            "is_local": is_local,
            "resilient": bool(resilient),
            "detached": False,
            "repo": repo or REPO_FULL_NAME,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.chmod(STATE_FILE, 0o600)
    except Exception as e:
        print(f"⚠️  Could not save run state: {e}", file=sys.stderr)

def mark_run_state_detached():
    """Mark persisted resilient run state as intentionally detached (job stays running)."""
    state = read_run_state()
    if not state:
        return
    try:
        state["detached"] = True
        state["pid"] = None
        state["resilient"] = True
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.chmod(STATE_FILE, 0o600)
    except Exception:
        pass

def clear_run_state():
    """Remove the state file after successful cleanup."""
    try:
        if os.path.exists(STATE_FILE):
            os.remove(STATE_FILE)
    except Exception:
        pass

def update_run_state_fields(**fields):
    """Update arbitrary fields inside the active run state file."""
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
            state.update(fields)
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(state, f)
    except Exception:
        pass


def update_run_state_job_id(job_id):
    """Update job_id inside the active run state file."""
    update_run_state_fields(job_id=job_id)

def _terminate_active_stream_proc():
    """Terminate any active local curl log-stream process cleanly."""
    global _ACTIVE_STREAM_PROC
    proc = _ACTIVE_STREAM_PROC
    _ACTIVE_STREAM_PROC = None
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass

def _print_detached_banner(run_id=None, job_id=None, is_local=False):
    """Print ergonomic resume and manual cancellation commands after a resilient detach."""
    print("\n🔌 Detached from run — the job continues running on the cluster.")
    if is_local:
        jid_short = str(job_id)[:12] if job_id else ""
        print(f"   Resume live logs : cluster-run --local attach{(' ' + jid_short) if jid_short else ''}")
        print("   Manage / stop    : cluster-run --local jobs")
        print(f"   Cancel now       : cluster-run --local cancel{(' ' + jid_short) if jid_short else ''}")
    else:
        rid_str = str(run_id) if run_id else ""
        print(f"   Resume live logs (any PC, no VPN) : cluster-run attach{(' ' + rid_str) if rid_str else ''}")
        print("   Manage / stop jobs interactively  : cluster-run jobs")
        print(f"   Cancel immediately (no VPN)       : cluster-run cancel{(' ' + rid_str) if rid_str else ''}")

def _headnode_stop_job(job_id, headnode_url, cluster_token, timeout=10, quiet_unreachable=False):
    """Contact the headnode to stop a job (kills Docker containers, releases RAM). Returns True on success."""
    if not job_id or not headnode_url:
        return False
    try:
        url = f"{headnode_url.rstrip('/')}/api/jobs/{job_id}/stop"
        data = json.dumps({}).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        if cluster_token:
            req.add_header("Authorization", f"Bearer {cluster_token}")
        with cluster_urlopen(req, timeout=timeout) as resp:
            result = json.loads(resp.read().decode())
            print(f"   Headnode: {result.get('message', 'Job stopped')}")
            return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print(f"   Headnode: job {job_id[:12]} not found or already inactive (HTTP 404)")
            return False
        print(f"   ❌ Headnode stop failed (HTTP {e.code}): {e.reason}", file=sys.stderr)
        if e.code == 401:
            print("   💡 Hint: configure CLUSTER_TOKEN in env, .env, or ~/.cluster-ci/.env.", file=sys.stderr)
        return False
    except Exception as e:
        if not quiet_unreachable:
            print(f"   ❌ Could not reach headnode: {e}", file=sys.stderr)
        return False

def cancel_and_cleanup_run(run_id, branch, commit_sha=None, job_id=None, headnode_url=None, cluster_token=None, is_local=False):
    """Cancel a run, sync partial results. Branch is preserved for artifact access.
    
    This is the single source of truth for run teardown, used by:
    - Normal cleanup after shadow_run() / local_run()
    - Orphan recovery at startup
    - Signal handlers (Ctrl+C, SIGTERM)
    """
    # 0. Stop job on headnode FIRST (kills Docker containers, releases worker RAM)
    if job_id and headnode_url:
        print("🔌 Stopping job on cluster headnode...")
        _headnode_stop_job(job_id, headnode_url, cluster_token, timeout=10 if is_local else 2, quiet_unreachable=not is_local)

    # 1. Sync partial results before anything else
    try:
        if is_local:
            if job_id and headnode_url:
                print("📥 Syncing any partial local results before cleanup...")
                fetch_local_results(job_id, headnode_url, cluster_token)
        else:
            print("📥 Syncing any partial results before cleanup...")
            fetch_cluster_results(branch, commit_sha)
    except Exception as e:
        print(f"⚠️  Error during partial results sync: {e}", file=sys.stderr)

    # 2. Cancel the GHA run if still active (skip for local runs)
    if run_id and not is_local:
        try:
            res = subprocess.run(
                ["gh", "run", "view", str(run_id), "--json", "status"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            if res.returncode == 0:
                status = json.loads(res.stdout).get("status")
                if status not in ("completed", "success", "failure", "cancelled"):
                    print(f"🛑 Cancelling GitHub Actions run {run_id}...")
                    subprocess.run(
                        ["gh", "run", "cancel", str(run_id)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
        except Exception as e:
            print(f"⚠️  Error cancelling GHA run: {e}", file=sys.stderr)

    # NOTE: Draft branch is intentionally NOT deleted.
    # It persists so the cross-branch artifact viewer can access its results.
    # The next cluster-run will overwrite it via --force push.

    # 3. Remove state file
    clear_run_state()

def _state_is_local(state, branch):
    """Old/ambiguous state must not silently choose a publishing workflow."""
    if str(branch or '').startswith('local-draft/'):
        return True
    if isinstance(state.get('is_local'), bool):
        return state['is_local']
    return not str(branch or '').startswith('cluster-draft/')


def cleanup():
    """Cleanup handler: sync results, cancel run (skipped when detached in resilient mode)."""
    global _CLEANUP_DONE
    if _CLEANUP_DONE:
        return
    if _DETACHED or (RUN_RESILIENT and USER_INTERRUPTED):
        _CLEANUP_DONE = True
        return
    _CLEANUP_DONE = True
    if BRANCH:
        # Load job_id and headnode_url from state file for headnode contact
        job_id = None
        headnode_url = None
        cluster_token = None
        is_local = RUN_IS_LOCAL if RUN_IS_LOCAL is not None else _state_is_local({}, BRANCH)
        try:
            if os.path.exists(STATE_FILE):
                with open(STATE_FILE, "r", encoding="utf-8") as f:
                    state = json.load(f)
                    job_id = state.get("job_id")
                    headnode_url = state.get("headnode_url")
                    cluster_token = state.get("cluster_token")
                    if RUN_IS_LOCAL is None:
                        is_local = _state_is_local(state, BRANCH)
        except Exception as e:
            print(f"⚠️  Error reading state file during cleanup: {e}", file=sys.stderr)
        cancel_and_cleanup_run(
            RUN_ID if USER_INTERRUPTED else None, BRANCH, COMMIT_SHA,
            job_id=job_id if USER_INTERRUPTED else None,
            headnode_url=headnode_url if USER_INTERRUPTED else None,
            cluster_token=cluster_token if USER_INTERRUPTED else None,
            is_local=is_local,
        )

def recover_orphaned_run():
    """Detect and clean up a non-resilient run left behind by a force-killed process.

    Resilient runs (--resilient) are NEVER auto-cancelled on local disconnect/reboot:
    if a resilient run already completed while offline, its results are synced and its
    state file is cleared; if still active, it is preserved untouched.
    """
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        orphan_run_id = state.get("run_id")
        orphan_branch = state.get("branch")
        orphan_sha = state.get("commit_sha")
        orphan_pid = state.get("pid")
        orphan_job_id = state.get("job_id")
        orphan_headnode_url = state.get("headnode_url")
        orphan_cluster_token = state.get("cluster_token")
        orphan_is_local = _state_is_local(state, orphan_branch)
        is_resilient = bool(state.get("resilient"))

        if is_resilient:
            # Never auto-cancel resilient runs! Only sync & clear state if already finished.
            finished = False
            if orphan_is_local:
                if orphan_job_id and orphan_headnode_url:
                    try:
                        req = urllib.request.Request(f"{orphan_headnode_url.rstrip('/')}/job_status/{orphan_job_id}")
                        if orphan_cluster_token:
                            req.add_header("Authorization", f"Bearer {orphan_cluster_token}")
                        with cluster_urlopen(req, timeout=3) as resp:
                            jdata = json.loads(resp.read().decode("utf-8"))
                            if jdata.get("status") in ("completed", "failed"):
                                finished = True
                    except urllib.error.HTTPError as e:
                        if e.code == 404:
                            finished = True
                    except Exception:
                        pass
                if finished:
                    print(f"📥 Previous resilient local run ({str(orphan_job_id)[:12]}) already completed; syncing results...")
                    fetch_local_results(orphan_job_id, orphan_headnode_url, orphan_cluster_token)
                    clear_run_state()
            elif orphan_run_id:
                if state.get("gha_detached"):
                    if orphan_job_id and orphan_headnode_url:
                        try:
                            req = urllib.request.Request(f"{orphan_headnode_url.rstrip('/')}/job_status/{orphan_job_id}")
                            if orphan_cluster_token:
                                req.add_header("Authorization", f"Bearer {orphan_cluster_token}")
                            with cluster_urlopen(req, timeout=3) as resp:
                                jdata = json.loads(resp.read().decode("utf-8"))
                                if jdata.get("status") in ("completed", "failed"):
                                    finished = True
                        except urllib.error.HTTPError as e:
                            if e.code == 404:
                                finished = True
                        except Exception:
                            pass
                else:
                    try:
                        res = subprocess.run(
                            ["gh", "run", "view", str(orphan_run_id), "--json", "status,conclusion"],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
                        )
                        if res.returncode == 0:
                            info = json.loads(res.stdout)
                            if info.get("status") == "completed":
                                finished = True
                    except Exception:
                        pass
                if finished:
                    print(f"📥 Previous resilient run ({orphan_run_id}) already completed; syncing results...")
                    fetch_cluster_results(orphan_branch, orphan_sha, silent_if_no_changes=True)
                    clear_run_state()
            return

        # Check if the process that wrote this state is still alive
        if orphan_pid:
            try:
                import psutil
                if psutil.pid_exists(orphan_pid):
                    # Process is still alive — this is not an orphan
                    return
            except ImportError:
                # Fallback if psutil is not available
                try:
                    if os.name == "nt":
                        import ctypes
                        kernel32 = ctypes.windll.kernel32
                        SYNCHRONIZE = 0x100000
                        process = kernel32.OpenProcess(SYNCHRONIZE, 0, orphan_pid)
                        if process != 0:
                            kernel32.CloseHandle(process)
                            return
                    else:
                        os.kill(orphan_pid, 0)
                        return
                except (OSError, ProcessLookupError, Exception):
                    pass  # Process is dead — this IS an orphan

        print(f"\n⚠️  Detected orphaned run from a previous force-killed session.")
        print(f"   Run ID: {orphan_run_id} | Branch: {orphan_branch}")
        print(f"   Cleaning up automatically...")
        cancel_and_cleanup_run(
            orphan_run_id, orphan_branch, orphan_sha,
            job_id=orphan_job_id, headnode_url=orphan_headnode_url,
            cluster_token=orphan_cluster_token, is_local=orphan_is_local,
        )
        print("✅ Orphaned run cleaned up.\n")
    except Exception as e:
        print(f"⚠️  Could not recover orphaned run state: {e}", file=sys.stderr)
        clear_run_state()

def check_and_redirect_cwd():
    """If the current directory does not have a .cluster-ci file, check other projects in db.json."""
    if os.path.exists(".cluster-ci"):
        return

    # Try to find db.json
    possible_db_paths = [
        r"C:\Users\hjamet\Documents\code\antigravity-apk\server\db.json",
        os.path.expanduser(r"~\Documents\code\antigravity-apk\server\db.json")
    ]
    for db_path in possible_db_paths:
        if os.path.exists(db_path):
            try:
                with open(db_path, "r", encoding="utf-8") as f:
                    db = json.load(f)
                projects = db.get("projects", [])
                for proj in projects:
                    proj_path = proj.get("path")
                    if proj_path and os.path.exists(os.path.join(proj_path, ".cluster-ci")):
                        print(f"[CWD Redirect] Redirecting cluster-run to Cluster-CI project: {proj_path}")
                        os.chdir(proj_path)
                        return
            except Exception as e:
                print(f"[Warning] Could not read projects from db.json: {e}", file=sys.stderr)

    # If no redirection occurred and still no .cluster-ci, warn and exit
    if not os.path.exists(".cluster-ci"):
        print("Error: Not in a Cluster-CI project (file .cluster-ci not found) and no fallback project found.", file=sys.stderr)
        sys.exit(1)

def _signal_handler(signum, frame):
    """Handle SIGTERM/SIGINT/SIGBREAK: detach safely in resilient/attach mode, or cancel in default mode."""
    global USER_INTERRUPTED, _DETACHED, _CLEANUP_DONE
    if _RETURN_TO_MENU_ON_INTERRUPT and signum == signal.SIGINT:
        _terminate_active_stream_proc()
        raise KeyboardInterrupt()
    if DETACH_ON_INTERRUPT:
        _DETACHED = True
        _CLEANUP_DONE = True
        _terminate_active_stream_proc()
        close_log_redirection()
        state = read_run_state() or {}
        if RUN_RESILIENT:
            mark_run_state_detached()
        _print_detached_banner(
            run_id=RUN_ID or state.get("run_id"),
            job_id=state.get("job_id"),
            is_local=bool(RUN_IS_LOCAL if RUN_IS_LOCAL is not None else state.get("is_local")),
        )
        sys.exit(0)
    USER_INTERRUPTED = True
    _terminate_active_stream_proc()
    print(f"\n🛑 Received signal {signum}, cleaning up...")
    cleanup()
    sys.exit(128 + signum)

def check_curl():
    """Verify if curl is installed."""
    try:
        subprocess.run(["curl", "--version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError, Exception):
        return False

def _request_ppng_session(commit_sha, offset=0, timeout=8.0, stop_event=None):
    """Request a dedicated multi-PC ppng.io log stream session from log_stream_relay.py.

    Returns the dedicated stream URL on success, or None if the runner does not yet
    expose the v2 control channel (allowing clean fallback to the legacy channel).
    """
    ctl_url = f"{PPNG_BASE_URL}/cluster-ci-ctl-{commit_sha}"
    sid = uuid.uuid4().hex[:12]
    payload = json.dumps({"session": sid, "offset": max(0, int(offset))}).encode("utf-8")

    for attempt in range(2):
        if stop_event is not None and stop_event.is_set():
            return None
        try:
            req = urllib.request.Request(
                ctl_url,
                data=payload,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                _ = resp.read()
                if getattr(resp, "status", 200) == 200:
                    return f"{PPNG_BASE_URL}/cluster-ci-log-{commit_sha}-{sid}"
        except urllib.error.HTTPError as e:
            # HTTP 400 on ppng.io means another PC posted to ctl at the exact same instant; retry briefly.
            if e.code == 400 and attempt == 0:
                time.sleep(0.4)
                continue
            return None
        except Exception:
            return None
    return None

def stream_logs(run_id, commit_sha, branch=None, resilient=False, detach_on_interrupt=False, gha_detached_initial=False):
    """Monitor a GHA-delegated run and stream live logs via the ppng.io tunnel (no VPN required).

    GitHub Actions only publishes logs after job completion, so live monitoring uses
    the secondary ppng.io relay exclusively:
    - Tries the v2 multi-PC control channel (`cluster-ci-ctl-<sha>`) first for instant
      multi-PC attach and exact byte-offset reconnection (`♥ <offset>`).
    - Falls back cleanly to the legacy channel (`cluster-ci-log-<sha>`) if connecting
      to an older runner or while GHA is still provisioning.
    """
    global _ACTIVE_STREAM_PROC
    init_log_redirection()
    has_curl = check_curl()

    # Resolve branch name
    if not branch:
        branch = BRANCH
    if not branch:
        try:
            user = get_current_user()
            branch = f"cluster-draft/{user}"
        except Exception:
            branch = "main"

    stop_connecting = threading.Event()
    try:
        q = queue.Queue()
        current_proc = [None]
        stream_active = [False]
        connecting = [False]
        MAX_STREAM_RECONNECT_ATTEMPTS = 50
        reconnect_attempts = 0
        last_reconnect_time = 0.0
        reconnect_failed_reported = False
        recent_lines_history: List[str] = []
        recent_lines_max = 2000
        in_reconnect_sync = False
        received_data = False
        server_byte_offset = 0
        last_activity_time = time.time()
        last_wait_status = None
        headnode_unreachable_until = 0.0
        cached_headnode_url = discover_headnode_url()

        def _spawn_curl_reader(stream_url):
            global _ACTIVE_STREAM_PROC
            if stop_connecting.is_set():
                stream_active[0] = False
                return
            try:
                p = subprocess.Popen(
                    ["curl", "-s", "-N", "--keepalive-time", "10", stream_url],
                    stdout=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
                current_proc[0] = p
                _ACTIVE_STREAM_PROC = p
                stream_active[0] = True

                def log_reader_thread():
                    buffer = []
                    while True:
                        try:
                            char = p.stdout.read(1)
                        except Exception:
                            char = None
                        if not char:
                            if buffer:
                                q.put("".join(buffer))
                            break
                        buffer.append(char)
                        if char in ('\n', '\r'):
                            q.put("".join(buffer))
                            buffer = []
                    stream_active[0] = False

                reader_thread = threading.Thread(target=log_reader_thread, daemon=True)
                reader_thread.start()
            except Exception:
                stream_active[0] = False

        def start_stream_proc(offset=0):
            if not (has_curl and commit_sha) or connecting[0]:
                return
            connecting[0] = True

            def _connect_worker():
                try:
                    # Prefer the v2 multi-PC control channel (instant resume, exact byte offset, no zombie lock).
                    session_url = _request_ppng_session(
                        commit_sha, offset=offset, timeout=8.0, stop_event=stop_connecting
                    )
                    if stop_connecting.is_set():
                        return
                    target_url = session_url or f"{PPNG_BASE_URL}/cluster-ci-log-{commit_sha}"
                    _spawn_curl_reader(target_url)
                finally:
                    connecting[0] = False

            threading.Thread(target=_connect_worker, daemon=True).start()

        if has_curl and commit_sha:
            start_stream_proc(offset=0)

        last_sync_time = time.time()
        last_synced_sha = commit_sha
        last_gha_poll_time = 0.0
        last_nodes_summary = None
        gha_detached = bool(gha_detached_initial or (read_run_state() or {}).get("gha_detached"))
        GHA_DETACHED_MARKER = "[CLUSTER-CI] GHA_DETACHED_CONTINUING_ON_CLUSTER"
        JOB_TERMINAL_RE = re.compile(r"\[CLUSTER-CI\]\s+JOB_TERMINAL\s+status=(completed|failed)\s+exit_code=(-?\d+)")

        while True:
            # Periodic intermediate synchronization (every 10s) once live stream is active
            if received_data and time.time() - last_sync_time > 10:
                success, remote_sha = fetch_cluster_results(branch, last_synced_sha, silent_if_no_changes=True)
                if success and remote_sha:
                    last_synced_sha = remote_sha
                last_sync_time = time.time()

            try:
                line = q.get(timeout=1)
                line_stripped = line.rstrip('\r\n')
                if "has been established already" in line_stripped:
                    continue

                # Heartbeat filtering: server sends `♥` (legacy) or `♥ <byte_offset>` (v2) every 10s.
                hb_match = HEARTBEAT_RE.match(line_stripped.strip())
                if hb_match:
                    if hb_match.group(1) is not None:
                        server_byte_offset = max(server_byte_offset, int(hb_match.group(1)))
                    now = time.time()
                    last_activity_time = now
                    last_gha_poll_time = now
                    reconnect_attempts = 0
                    reconnect_failed_reported = False
                    if not received_data:
                        print("\n🟢 Live stream connected.")
                        received_data = True
                    continue

                now = time.time()
                last_activity_time = now

                if not received_data:
                    print("\n🟢 Live stream connected.")
                    received_data = True

                # Deduplication logic upon reconnection (covers overlap since last offset heartbeat)
                if in_reconnect_sync and line_stripped:
                    recent_tail = recent_lines_history[-300:] if len(recent_lines_history) > 300 else recent_lines_history
                    if line_stripped in recent_tail:
                        last_gha_poll_time = now
                        continue
                    else:
                        in_reconnect_sync = False
                        if reconnect_attempts > 0:
                            print("\n✅ [Stream] Reconnected to live log stream.", file=sys.stderr, flush=True)
                        reconnect_attempts = 0
                        reconnect_failed_reported = False

                recent_lines_history.append(line_stripped)
                if len(recent_lines_history) > recent_lines_max:
                    recent_lines_history.pop(0)

                print_line(line_stripped, force=True)

                # Immediate sync trigger: when DVC-Git-Helper pushes metrics/plots on the cluster,
                # pull them locally right away so the user sees files appear in real-time.
                if "[DVC-Git-Helper] All changes pushed successfully" in line_stripped:
                    success, remote_sha = fetch_cluster_results(branch, last_synced_sha, silent_if_no_changes=True)
                    if success and remote_sha:
                        last_synced_sha = remote_sha
                    last_sync_time = time.time()

                # Extract job_id from logs if available to keep client and state file fully synchronized
                if "Job submitted successfully! ID:" in line_stripped:
                    m = re.search(r"Job submitted successfully!\s+ID:\s*([a-f0-9\-]+)", line_stripped, re.IGNORECASE)
                    if m:
                        extracted_job_id = m.group(1)
                        update_run_state_job_id(extracted_job_id)

                # Detect GHA timeout handoff to Headnode detached relay (unlimited extra_low / >24h low)
                if GHA_DETACHED_MARKER in line_stripped and not gha_detached:
                    gha_detached = True
                    server_byte_offset = 0
                    update_run_state_fields(gha_detached=True)
                    m_det = re.search(r"job_id=([a-f0-9\-]+)", line_stripped, re.IGNORECASE)
                    if m_det:
                        update_run_state_job_id(m_det.group(1))

                # Detect terminal job status emitted by Headnode detached log relay (works off VPN)
                term_match = JOB_TERMINAL_RE.search(line_stripped)
                if term_match:
                    term_status = term_match.group(1)
                    term_code = int(term_match.group(2))
                    stop_connecting.set()
                    _terminate_active_stream_proc()
                    if term_status == "completed" or term_code == 0:
                        print("\n✅ Cluster-CI run completed successfully!")
                        close_log_redirection()
                        print_log_summary()
                        return 0
                    print(f"\n❌ [ERROR] Execution completed with status: {term_status} (Exit code: {term_code})")
                    close_log_redirection()
                    print_log_summary()
                    return term_code if term_code != 0 else 1

                last_gha_poll_time = now
            except queue.Empty:
                now = time.time()

                # 60s silent-socket watchdog (only after stream connected): catches silent Wi-Fi drops / laptop sleep-wake.
                if (
                    received_data
                    and not connecting[0]
                    and current_proc[0] is not None
                    and current_proc[0].poll() is None
                    and (now - last_activity_time > 60.0)
                ):
                    print(
                        "\n⚠️  [Stream] No log or heartbeat received for 60s; reconnecting live tunnel...",
                        file=sys.stderr,
                        flush=True,
                    )
                    try:
                        current_proc[0].terminate()
                    except Exception:
                        pass
                    stream_active[0] = False
                    last_activity_time = now
                    last_gha_poll_time = 0.0  # Trigger immediate status + reconnect check below

                if now - last_gha_poll_time > 5:
                    gha_completed = False
                    gha_status_label = None

                    # Optional Headnode health check (fast 2s timeout + 120s backoff when off VPN)
                    job_id = None
                    st = read_run_state()
                    if st and (not run_id or str(st.get("run_id")) == str(run_id)):
                        job_id = st.get("job_id")

                    if cached_headnode_url and job_id and now >= headnode_unreachable_until:
                        try:
                            url = f"{cached_headnode_url}/job_status/{job_id}"
                            req = urllib.request.Request(url)
                            with cluster_urlopen(req, timeout=2) as resp:
                                job_data = json.loads(resp.read().decode())
                                status_val = job_data.get("status")
                                job_active = status_val in ("running", "assigned", "pending")
                                job_finished_normally = status_val in ("completed", "failed")

                                # Suivi en direct de l'état des nœuds DAG (v3 multi-nœuds)
                                nodes_data = job_data.get("nodes") or job_data.get("job_nodes")
                                if nodes_data:
                                    summary_line, details = format_nodes_status_summary(nodes_data)
                                    if summary_line and summary_line != last_nodes_summary:
                                        print_line(summary_line, force=True)
                                        for d in details:
                                            print_line(f"   {d}", force=True)
                                        last_nodes_summary = summary_line

                                if job_finished_normally:
                                    drain_deadline = time.time() + 5
                                    while time.time() < drain_deadline:
                                        try:
                                            line = q.get(timeout=0.2)
                                            line_stripped = line.rstrip('\r\n')
                                            if line_stripped and "has been established already" not in line_stripped and not HEARTBEAT_RE.match(line_stripped.strip()):
                                                print_line(line_stripped, force=True)
                                        except queue.Empty:
                                            break
                                    stop_connecting.set()
                                    _terminate_active_stream_proc()

                                    print_final_dag_summary(nodes_data, job_id)
                                    exit_code = job_data.get("exit_code")
                                    if status_val == "completed" or exit_code == 0:
                                        print("\n✅ Cluster-CI run completed successfully!")
                                        close_log_redirection()
                                        print_log_summary()
                                        return 0
                                    else:
                                        ret_code = exit_code if (exit_code is not None and str(exit_code).lstrip("-").isdigit()) else 1
                                        job_error = job_data.get("error_message") or job_data.get("error")
                                        has_node_failure = False

                                        if nodes_data and isinstance(nodes_data, list):
                                            failed_nodes = [nd for nd in nodes_data if isinstance(nd, dict) and nd.get("status") == "failed"]
                                            done_nodes = [nd for nd in nodes_data if isinstance(nd, dict) and nd.get("status") in ("done", "completed")]
                                            running_nodes = [nd for nd in nodes_data if isinstance(nd, dict) and nd.get("status") == "running"]
                                            blocked_nodes = [nd for nd in nodes_data if isinstance(nd, dict) and nd.get("status") == "blocked"]
                                            pending_nodes = [nd for nd in nodes_data if isinstance(nd, dict) and nd.get("status") == "pending"]

                                            if failed_nodes:
                                                has_node_failure = True
                                                for nd in failed_nodes:
                                                    node_err = nd.get("error_message") or f"non-zero exit code ({nd.get('exit_code', 'unknown')})"
                                                    print(f"❌ Failed node: '{nd.get('name', 'unknown')}' -> {node_err}")
                                            elif not done_nodes and not running_nodes and (blocked_nodes or pending_nodes):
                                                has_node_failure = True
                                                cause_desc = job_error or (
                                                    f"DAG plan interrupted before start ({len(blocked_nodes)} blocked, {len(pending_nodes)} pending out of {len(nodes_data)} node(s)); "
                                                    f"verify that submitted dvc.yaml corresponds to stages in target repo"
                                                )
                                                print(f"\n❌ v3 job failed: no node started: {cause_desc}")

                                        if job_error and not has_node_failure:
                                            print(f"\n❌ Error message: {job_error}")

                                        if isinstance(ret_code, int) and ret_code < 0:
                                            sig = -ret_code
                                            sig_desc = "SIGKILL (forcefully killed / external stop)" if sig == 9 else ("SIGTERM (interrupted / cancellation requested)" if sig == 15 else f"signal {sig}")
                                            if not has_node_failure and not job_error:
                                                print(f"\n❌ [ERROR] Execution was stopped by {sig_desc} (Exit code: {ret_code})")
                                            else:
                                                print(f"ℹ️  Executing process stopped by {sig_desc} (Exit code: {ret_code})")
                                        else:
                                            if not has_node_failure and not job_error:
                                                print(f"\n❌ [ERROR] Execution completed with status: failed (Exit code: {ret_code})")
                                        close_log_redirection()
                                        print_log_summary()
                                        return int(ret_code)

                                if not job_active and not job_finished_normally:
                                    print("\n❌ [INFRASTRUCTURE ERROR] Job stopped abruptly on headnode scheduler (OOM-killer or SIGKILL).")
                                    print("🔌 Closing local cluster-run command and releasing terminal.")
                                    stop_connecting.set()
                                    _terminate_active_stream_proc()
                                    close_log_redirection()
                                    print_log_summary()
                                    return 1
                        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
                            headnode_unreachable_until = time.time() + 120.0
                        except Exception:
                            pass

                    # GHA status check (works everywhere without VPN; skipped once handed off to Headnode relay)
                    if not gha_detached:
                        try:
                            res = subprocess.run(
                                ["gh", "run", "view", str(run_id), "--json", "status,conclusion,url"],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
                            )
                            if res.returncode == 0:
                                info = json.loads(res.stdout)
                                status = info.get("status")
                                conclusion = info.get("conclusion")
                                url = info.get("url", "URL non disponible")
                                gha_status_label = status
                                if status == "completed" or conclusion:
                                    drain_deadline = time.time() + 5
                                    while time.time() < drain_deadline:
                                        try:
                                            line = q.get(timeout=0.2)
                                            line_stripped = line.rstrip('\r\n')
                                            if line_stripped and "has been established already" not in line_stripped and not HEARTBEAT_RE.match(line_stripped.strip()):
                                                print_line(line_stripped, force=True)
                                                if GHA_DETACHED_MARKER in line_stripped:
                                                    gha_detached = True
                                                    server_byte_offset = 0
                                                    update_run_state_fields(gha_detached=True)
                                                    m_det = re.search(r"job_id=([a-f0-9\-]+)", line_stripped, re.IGNORECASE)
                                                    if m_det:
                                                        update_run_state_job_id(m_det.group(1))
                                        except queue.Empty:
                                            break
                                    if gha_detached:
                                        # GHA exited cleanly after handing off live log relay to Headnode; keep streaming!
                                        _terminate_active_stream_proc()
                                        stream_active[0] = False
                                        reconnect_attempts = 0
                                        last_reconnect_time = 0.0
                                    else:
                                        gha_completed = True
                                        stop_connecting.set()
                                        _terminate_active_stream_proc()
                                        if conclusion == "success":
                                            print("\n✅ Cluster-CI run completed successfully!")
                                            close_log_redirection()
                                            print_log_summary()
                                            return 0
                                        elif conclusion == "cancelled":
                                            print("\n⚠️ [ERROR] Execution was cancelled.")
                                            print("❓ WHY: Common reasons (new command launched cancelling the previous one, timeout, or manual cancellation).")
                                            print(f"🔧 HOW TO RESOLVE: Check remote logs: {url}")
                                            close_log_redirection()
                                            print_log_summary()
                                            return 1
                                        else:
                                            print(f"\n❌ [ERROR] Execution completed with status: {conclusion or 'failed'}")
                                            print("❓ WHY: An error occurred during execution (dependency issue, error in code, or infrastructure failure).")
                                            print(f"🔧 HOW TO RESOLVE: Check remote logs to see the full error trace: {url}")
                                            close_log_redirection()
                                            print_log_summary()
                                            return 1
                        except Exception:
                            pass

                    if not received_data:
                        status_msg = f"⏳ Waiting for live log tunnel (Run {run_id}, GHA status: {gha_status_label or 'pending'})..."
                        if status_msg != last_wait_status:
                            print(status_msg, flush=True)
                            last_wait_status = status_msg

                    # Resilient reconnect: if job is still active on GHA and stream died, reconnect via v2 control channel!
                    if has_curl and commit_sha and not gha_completed and not connecting[0]:
                        proc_dead = current_proc[0] is None or current_proc[0].poll() is not None or not stream_active[0]
                        if proc_dead:
                            if reconnect_attempts >= MAX_STREAM_RECONNECT_ATTEMPTS:
                                if not reconnect_failed_reported:
                                    reconnect_failed_reported = True
                                    print(
                                        f"\n❌ [STREAM DISCONNECTED] Log stream disconnected after {MAX_STREAM_RECONNECT_ATTEMPTS} failed reconnect attempts.\n"
                                        f"   The remote job continues executing on the cluster, and you can re-attach anytime with 'cluster-run attach {run_id}'.",
                                        file=sys.stderr,
                                        flush=True,
                                    )
                            else:
                                now_r = time.time()
                                backoff = min(10.0, 1.0 * (1.5 ** min(reconnect_attempts, 6)))
                                if now_r - last_reconnect_time >= backoff:
                                    reconnect_attempts += 1
                                    last_reconnect_time = now_r
                                    if received_data:
                                        in_reconnect_sync = True
                                        print(
                                            f"\n🔄 [Stream] Reconnecting live log tunnel ({reconnect_attempts}/{MAX_STREAM_RECONNECT_ATTEMPTS}, offset={server_byte_offset})...",
                                            file=sys.stderr,
                                            flush=True,
                                        )
                                    start_stream_proc(offset=server_byte_offset)

                    last_gha_poll_time = time.time()

    except KeyboardInterrupt:
        stop_connecting.set()
        _terminate_active_stream_proc()
        close_log_redirection()
        if not detach_on_interrupt and not resilient:
            print_log_summary()
        raise
    finally:
        stop_connecting.set()
        _terminate_active_stream_proc()

def check_gitattributes_safety():
    """Verify that .gitattributes is safe and doesn't corrupt binary files."""
    if not os.path.exists(".gitattributes"):
        return

    try:
        with open(".gitattributes", "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()

        has_global_text = False
        declared_binaries = set()

        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            # Check if global text normalization is active
            if re.match(r"^\*\s+text(\s+|$|=)", line):
                has_global_text = True
            
            # Check for binary file extensions declared
            match = re.match(r"^([\w\.\*\-\?]+)\s+(binary|-text)", line)
            if match:
                pattern = match.group(1)
                # Normalize extension (e.g. *.png -> .png)
                ext = pattern.replace("*", "")
                declared_binaries.add(ext)

        if has_global_text:
            critical_extensions = {".png", ".jpg", ".jpeg", ".gif", ".npy", ".pkl", ".cluster", ".pt"}
            missing_extensions = critical_extensions - declared_binaries
            
            if missing_extensions:
                print("⚠️  [SAFETY WARNING] Global text normalization is enabled in .gitattributes (* text),")
                print("   but the following critical binary file extensions are NOT protected:")
                print(f"   {', '.join(sorted(missing_extensions))}")
                print("   This will corrupt these files during automatic Git synchronization from the cluster!")
                print("   Fixing .gitattributes automatically...")
                
                # Append missing protections to .gitattributes
                with open(".gitattributes", "a", encoding="utf-8") as f:
                    f.write("\n# Added automatically by cluster-run to prevent binary file corruption under global text normalization\n")
                    for ext in sorted(missing_extensions):
                        f.write(f"*{ext} binary\n")
                
                print("✅ .gitattributes updated with safety locks for binary files.")
    except Exception as e:
        print(f"⚠️  Could not verify .gitattributes safety: {e}")

def clean_old_results():
    """Purge untracked stale result/log files before execution without deleting Git-tracked or DVC-locked files."""
    import glob
    patterns = [
        "results/**/*.log",
        "results/**/*.json",
        "results/**/*.csv",
        "results/**/*.txt",
        "results/**/*.pt",
        "artifacts/**/*.log",
        "artifacts/**/*.json",
        "artifacts/**/*.csv",
        "artifacts/**/*.txt",
        "artifacts/**/*.png",
        "artifacts/**/*.pt",
        "metrics/**/*.log",
        "metrics/**/*.json",
        "logs/**/*.log"
    ]

    # Never delete Git-tracked files (e.g., DVC {cache: false} metrics/plots committed in Git)
    # or DVC-locked outputs: deleting them dirties the workspace and commits deletions to
    # cluster-draft/<user>, invalidating cached DVC stages and breaking downstream deps.
    res = subprocess.run(["git", "ls-files", "-z"], capture_output=True, check=True)
    protected_files = {
        p.replace("\\", "/").lstrip("./")
        for p in res.stdout.decode("utf-8", errors="replace").split("\0")
        if p
    }
    protected_dirs = set()
    if os.path.isfile("dvc.lock"):
        with open("dvc.lock", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r"^\s*-\s*path:\s*(.+?)\s*$", line)
                if m:
                    raw = m.group(1).strip().strip("'\"").replace("\\", "/").lstrip("./")
                    if raw.endswith("/"):
                        protected_dirs.add(raw)
                    elif raw:
                        protected_files.add(raw)

    removed = 0
    for pattern in patterns:
        for path in glob.glob(pattern, recursive=True):
            if not os.path.isfile(path):
                continue
            rel = os.path.relpath(path, ".").replace("\\", "/").lstrip("./")
            if rel in protected_files or any(rel.startswith(d) for d in protected_dirs):
                continue
            os.remove(path)
            removed += 1

    if removed > 0:
        print(f"🧹 Purged {removed} untracked old result file(s) to ensure a fresh start.")

def fetch_cluster_results(branch, commit_sha=None, silent_if_no_changes=False):
    """Fetch and checkout files modified by the cluster from the draft branch.

    Returns (success, remote_sha) if sync succeeded, (False, None) otherwise.
    """
    try:
        # 1. Fetch the latest commits on the draft branch
        subprocess.run(
            ["git", "fetch", "origin", branch],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
        )

        # Get the remote commit SHA
        res_sha = subprocess.run(
            ["git", "rev-parse", f"origin/{branch}"],
            capture_output=True, text=True, check=True
        )
        remote_sha = res_sha.stdout.strip()

        # 2. Determine base ref for diff
        if not commit_sha:
            if not silent_if_no_changes:
                print("ℹ️ Run was cancelled before initialization. Nothing to sync.")
            return False, None
            
        base_ref = commit_sha

        if base_ref == remote_sha:
            if not silent_if_no_changes:
                print("ℹ️ No changes in metrics, plots or dvc.lock detected on the cluster.")
            return True, remote_sha

        # Safety check: Ensure the remote branch actually contains our shadow commit.
        # If the user cancels before the push completes, remote_sha will point to an old run.
        # Diffing against an old run would detect local code changes as "modifications to revert".
        res_ancestor = subprocess.run(
            ["git", "merge-base", "--is-ancestor", base_ref, remote_sha],
            capture_output=True
        )
        if res_ancestor.returncode != 0:
            if not silent_if_no_changes:
                print("ℹ️ Run was cancelled before push completed. No new results to sync.")
            return False, None

        # 3. Detect files modified by the execution on the cluster
        res_diff = subprocess.run(
            ["git", "diff", base_ref, f"origin/{branch}", "--name-only", "--diff-filter=AM"],
            capture_output=True, text=True,
        )
        if res_diff.returncode != 0:
            print(
                f"⚠️  Could not diff against origin/{branch} (exit code {res_diff.returncode}).",
                file=sys.stderr,
            )
            return False, None

        cluster_files = []
        user_visible_files = []
        for line in res_diff.stdout.splitlines():
            name = line.strip()
            if name and not name.startswith(".cluster-ci"):
                cluster_files.append(name)
                is_hidden = name.startswith(".dvc-viewer/hashes/") or name == "dvc.lock"
                if not is_hidden:
                    user_visible_files.append(name)

        if cluster_files:
            # Force checkout of these files, overwriting any local copy
            subprocess.run(
                ["git", "checkout", f"origin/{branch}", "--"] + cluster_files,
                check=True,
            )
            if user_visible_files:
                print(f"\n✨ [Auto-sync] Successfully fetched {len(user_visible_files)} metrics/plots file(s):")
                for f in user_visible_files:
                    print(f"   🎉 {f}")
                print()
            elif not silent_if_no_changes:
                print("ℹ️ No changes in metrics or plots detected on the cluster (internal config updated).")
        elif not silent_if_no_changes:
            print("ℹ️ No changes in metrics, plots or dvc.lock detected on the cluster.")
        return True, remote_sha
    except Exception as e:
        global _LAST_SYNC_ERROR_TIME
        current_time = time.time()
        if current_time - _LAST_SYNC_ERROR_TIME > 60:
            _LAST_SYNC_ERROR_TIME = current_time
            print(f"⚠️  Failed to auto-sync results from cluster: {e}", file=sys.stderr)
            print("💡 [Info] In case of persistent network failure, you can synchronize your results manually using the command:", file=sys.stderr)
            print("   cluster-run sync", file=sys.stderr)
        return False, None



def shadow_run(skip_code: bool = False, priority: str = None, resilient: bool = False):
    """Package current workspace changes, shadow commit, shadow push, and stream logs."""
    global RUN_ID, BRANCH, COMMIT_SHA, USER_INTERRUPTED, RUN_IS_LOCAL, RUN_RESILIENT, DETACH_ON_INTERRUPT, _DETACHED, _CLEANUP_DONE
    RUN_IS_LOCAL = False
    RUN_RESILIENT = bool(resilient)
    DETACH_ON_INTERRUPT = bool(resilient)
    _DETACHED = False

    check_gitattributes_safety()
    check_gh_auth()
    user = get_current_user()
    repo = get_repo_full_name()
    BRANCH = f"cluster-draft/{user}"

    # Guard against accidentally overwriting an active resilient run by the same user on this repo
    guard_action = _confirm_or_attach_existing_resilient_run(is_local=False, user=user, repo=repo)
    if guard_action == "handled":
        _CLEANUP_DONE = True
        return

    clean_old_results()

    mode_label = " [RESILIENT]" if resilient else ""
    print(f"🏗️  Preparing shadow push for user: {user}{mode_label} (including untracked files)")

    # Create temporary file for Git index to prevent polluting the user's workspace index
    fd, temp_index_path = tempfile.mkstemp()
    os.close(fd)

    commit_sha = None
    env = os.environ.copy()
    env["GIT_INDEX_FILE"] = temp_index_path

    try:
        # 1. git read-tree HEAD
        subprocess.run(["git", "read-tree", "HEAD"], env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # 2. git add --all (adds tracked, modified, and untracked files)
        subprocess.run(["git", "add", "--all"], env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # 3. git write-tree
        res_tree = subprocess.run(["git", "write-tree"], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
        tree = res_tree.stdout.strip()
        # 4. git commit-tree tree -p HEAD -m "Shadow commit..."
        commit_msg = f"Shadow commit for {user}"
        if skip_code:
            commit_msg += " [skip-code-invalidation]"
        if priority:
            commit_msg += f" [priority={priority}]"
        if resilient:
            commit_msg += " [resilient]"
        res_commit = subprocess.run(
            ["git", "commit-tree", tree, "-p", "HEAD", "-m", commit_msg],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True
        )
        commit_sha = res_commit.stdout.strip()
        COMMIT_SHA = commit_sha
    finally:
        try:
            os.remove(temp_index_path)
        except Exception:
            pass

    if not commit_sha:
        print("❌ Error: Failed to create shadow commit.", file=sys.stderr)
        sys.exit(1)

    target_tag = "cluster-run-skip-code" if skip_code else "cluster-run"

    # Detect the last active GHA run ID before pushing to avoid checking a stale run
    last_known_run_id = None
    try:
        res = subprocess.run(["gh", "run", "list", "--branch", target_tag, "--limit", "1", "--json", "databaseId"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.returncode == 0:
            runs = json.loads(res.stdout)
            if runs:
                last_known_run_id = runs[0].get("databaseId")
    except Exception:
        pass

    print(f"🚀 Shadow pushing to origin/{BRANCH} and triggering CI via tag {target_tag}...")
    subprocess.run(["git", "push", "origin", f"{commit_sha}:refs/heads/{BRANCH}", "--force", "--quiet"], check=True)
    subprocess.run(["git", "push", "origin", f"{commit_sha}:refs/tags/{target_tag}", "--force", "--quiet"], check=True)

    # Find the triggered GHA run
    print("⏳ Waiting for GitHub Actions to trigger...")
    time.sleep(4)
    run_id = None

    for attempt in range(30):
        try:
            res = subprocess.run(["gh", "run", "list", "--branch", target_tag, "--limit", "1", "--json", "databaseId,status"], capture_output=True, text=True, encoding="utf-8", errors="replace")
            if res.returncode == 0:
                runs = json.loads(res.stdout)
                if runs:
                    curr_id = runs[0].get("databaseId")
                    curr_status = runs[0].get("status")
                    if curr_id != last_known_run_id and curr_status != "completed":
                        run_id = curr_id
                        break
        except Exception:
            pass
        time.sleep(2)

    # Fallback to the latest run on the tag if we couldn't find a freshly triggered one
    if not run_id:
        try:
            res = subprocess.run(["gh", "run", "list", "--branch", target_tag, "--limit", "1", "--json", "databaseId"], capture_output=True, text=True, encoding="utf-8", errors="replace")
            if res.returncode == 0:
                runs = json.loads(res.stdout)
                if runs and runs[0].get("databaseId") != last_known_run_id:
                    run_id = runs[0].get("databaseId")
        except Exception:
            pass

    if not run_id:
        print("❌ Error: Could not find the triggered workflow run.", file=sys.stderr)
        sys.exit(1)

    RUN_ID = run_id

    # Persist run state (fast 2s headnode probe so off-VPN startup stays snappy)
    headnode_url = discover_headnode_url()
    cluster_token = discover_cluster_token()
    job_id = (
        find_job_id_from_headnode(headnode_url, REPO_FULL_NAME, BRANCH, cluster_token=cluster_token, timeout=2)
        if headnode_url
        else None
    )
    save_run_state(
        run_id,
        BRANCH,
        commit_sha,
        job_id=job_id,
        headnode_url=headnode_url,
        is_local=False,
        resilient=resilient,
        repo=repo,
    )

    if resilient:
        print(f"🛡️  Resilient mode active (Run {run_id}): closing this terminal, pressing Ctrl+C, or shutting down your PC will NOT stop the cluster job.")
        print(f"   Resume from any PC (no VPN): cluster-run attach  |  Manage / stop: cluster-run jobs  |  Cancel: cluster-run cancel {run_id}")
        print(f"📺 Streaming live logs for run {run_id} (Ctrl+C to detach without cancelling)...")
    else:
        print(f"📺 Streaming logs for run {run_id} (Ctrl+C to cancel)...")

    try:
        stream_logs(run_id, commit_sha, BRANCH, resilient=resilient, detach_on_interrupt=resilient)
    except KeyboardInterrupt:
        if resilient:
            _DETACHED = True
            _CLEANUP_DONE = True
            mark_run_state_detached()
            _print_detached_banner(run_id=run_id, job_id=(read_run_state() or {}).get("job_id"), is_local=False)
            sys.exit(0)
        USER_INTERRUPTED = True
        print("\n🛑 Execution interrupted by user.")
        # cleanup() (called via finally in main) will sync results and cancel the GHA run.
        sys.exit(130)

    # Check final status
    conclusion = "unknown"
    url = "URL non disponible"
    for _ in range(5):
        try:
            res = subprocess.run(["gh", "run", "view", str(run_id), "--json", "conclusion,url"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3)
            if res.returncode == 0:
                info = json.loads(res.stdout)
                conclusion = info.get("conclusion", "unknown")
                url = info.get("url", "URL non disponible")
                if conclusion and conclusion != "null":
                    break
        except Exception:
            pass
        time.sleep(1)

    # Always sync results back, regardless of success or failure.
    # Even on failure, earlier stages may have produced valuable metrics,
    # plots, and dvc.lock updates that must be preserved locally.
    print("📥 Fetching updated results (metrics, plots, dvc.lock) from cluster...")
    sync_success, _ = fetch_cluster_results(BRANCH, COMMIT_SHA)
    clear_run_state()
    _CLEANUP_DONE = True

    if conclusion != "success":
        if sync_success:
            print("ℹ️  Results from completed stages have been synced despite the failure.")
        print(f"❌ Run finished with conclusion: {conclusion}")
        sys.exit(1)


def get_local_username():
    """Return the operating-system username without contacting GitHub."""
    return (
        os.environ.get("USER")
        or os.environ.get("USERNAME")
        or os.environ.get("LOGNAME")
        or "local_user"
    )


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _delete_local_transfer(headnode_url, transfer_id, cluster_token=None):
    if not transfer_id:
        return
    req = urllib.request.Request(
        f"{headnode_url.rstrip('/')}/api/local_transfers/{transfer_id}", method="DELETE"
    )
    if cluster_token:
        req.add_header("Authorization", f"Bearer {cluster_token}")
    try:
        with cluster_urlopen(req, timeout=30):
            pass
    except Exception:
        pass


def upload_local_file_in_chunks(path, headnode_url, purpose, cluster_token=None, job_id=None):
    """Upload a local-mode archive in authenticated, checksum-verified chunks."""
    total_size = os.path.getsize(path)
    payload = {
        "purpose": purpose,
        "total_size": total_size,
        "sha256": _sha256_file(path),
    }
    if job_id:
        payload["job_id"] = job_id

    create_req = urllib.request.Request(
        f"{headnode_url.rstrip('/')}/api/local_transfers",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    if cluster_token:
        create_req.add_header("Authorization", f"Bearer {cluster_token}")
    with cluster_urlopen(create_req, timeout=30) as response:
        transfer = json.loads(response.read().decode("utf-8"))

    transfer_id = transfer["transfer_id"]
    chunk_size = int(transfer["chunk_size"])
    chunk_count = (total_size + chunk_size - 1) // chunk_size
    try:
        with open(path, "rb") as source:
            for chunk_index in range(chunk_count):
                chunk = source.read(chunk_size)
                chunk_hash = hashlib.sha256(chunk).hexdigest()
                chunk_url = (
                    f"{headnode_url.rstrip('/')}/api/local_transfers/"
                    f"{transfer_id}/chunks/{chunk_index}"
                )
                for attempt in range(1, 4):
                    try:
                        chunk_req = urllib.request.Request(
                            chunk_url,
                            data=chunk,
                            method="PUT",
                            headers={
                                "Content-Type": "application/octet-stream",
                                "X-Chunk-SHA256": chunk_hash,
                            },
                        )
                        if cluster_token:
                            chunk_req.add_header("Authorization", f"Bearer {cluster_token}")
                        with cluster_urlopen(chunk_req, timeout=120):
                            pass
                        break
                    except Exception:
                        if attempt == 3:
                            raise
                        time.sleep(attempt)
                print(
                    f"📤 Uploaded chunk {chunk_index + 1}/{chunk_count} "
                    f"({min((chunk_index + 1) * chunk_size, total_size) / (1024 * 1024):.1f}/"
                    f"{total_size / (1024 * 1024):.1f} MB)"
                )

        complete_req = urllib.request.Request(
            f"{headnode_url.rstrip('/')}/api/local_transfers/{transfer_id}/complete",
            data=b"{}",
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        if cluster_token:
            complete_req.add_header("Authorization", f"Bearer {cluster_token}")
        with cluster_urlopen(complete_req, timeout=600) as response:
            result = json.loads(response.read().decode("utf-8"))
        result["transfer_id"] = transfer_id
        return result
    except Exception:
        _delete_local_transfer(headnode_url, transfer_id, cluster_token)
        raise


LOCAL_INCLUDE_FILE = ".cluster-ci-local-include"


def _explicit_local_files(project_dir):
    """List ignored files explicitly opted into a local-mode snapshot."""
    project_root = os.path.realpath(project_dir)
    include_path = os.path.join(project_root, LOCAL_INCLUDE_FILE)
    if not os.path.isfile(include_path):
        return []

    selected = set()
    with open(include_path, "r", encoding="utf-8", errors="strict") as handle:
        entries = [line.strip() for line in handle if line.strip() and not line.lstrip().startswith("#")]

    for entry in entries:
        normalized = entry.replace("\\", "/").rstrip("/")
        if not normalized or normalized.startswith("/") or ".." in normalized.split("/"):
            raise ValueError(f"Unsafe path in {LOCAL_INCLUDE_FILE}: {entry}")
        full_path = os.path.realpath(os.path.join(project_root, normalized))
        try:
            common = os.path.commonpath([project_root, full_path])
        except ValueError:
            common = ""
        if common != project_root:
            raise ValueError(f"Path leaves the project in {LOCAL_INCLUDE_FILE}: {entry}")
        if os.path.islink(os.path.join(project_root, normalized)):
            raise ValueError(f"Symlinks are not allowed in {LOCAL_INCLUDE_FILE}: {entry}")
        if os.path.isfile(full_path):
            selected.add(os.path.relpath(full_path, project_root).replace("\\", "/"))
        elif os.path.isdir(full_path):
            for root, directories, filenames in os.walk(full_path):
                directories[:] = [
                    name for name in directories
                    if not os.path.islink(os.path.join(root, name))
                ]
                for filename in filenames:
                    candidate = os.path.join(root, filename)
                    if not os.path.islink(candidate) and os.path.isfile(candidate):
                        selected.add(os.path.relpath(candidate, project_root).replace("\\", "/"))
        else:
            raise ValueError(f"Path does not exist in {LOCAL_INCLUDE_FILE}: {entry}")
    return sorted(selected)


def package_local_source(project_dir="."):
    """Package Git-visible and explicitly included local files into tar.gz."""
    cmd = ["git", "ls-files", "--cached", "--others", "--exclude-standard"]
    try:
        res = subprocess.run(cmd, cwd=project_dir, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
        files = set(res.stdout.splitlines())
        files.update(_explicit_local_files(project_dir))
    except Exception as e:
        print(f"❌ Error selecting local workspace files: {e}", file=sys.stderr)
        sys.exit(1)

    excluded_prefixes = (
        ".git/",
        ".dvc/cache/",
        "__pycache__/",
        ".cluster-ci-logs/",
        ".venv/",
        "venv/",
        ".pytest_cache/",
        ".mypy_cache/",
    )
    excluded_filenames = (".cluster-ci-run.json",)

    fd, archive_path = tempfile.mkstemp(prefix="cluster-ci-source-", suffix=".tar.gz")
    os.close(fd)
    count = 0
    try:
        with tarfile.open(archive_path, mode="w:gz") as tar:
            for rel_path in sorted(files):
                rel_path = rel_path.strip()
                if not rel_path:
                    continue
                norm_path = rel_path.replace("\\", "/")
                if any(norm_path.startswith(prefix) or f"/{prefix}" in norm_path for prefix in excluded_prefixes):
                    continue
                path_parts = [part for part in norm_path.split("/") if part]
                if (
                    norm_path in excluded_filenames
                    or norm_path.endswith(".pyc")
                    or any(part == ".env" or part.startswith(".env.") for part in path_parts)
                ):
                    continue

                full_path = os.path.join(project_dir, rel_path)
                if os.path.isfile(full_path):
                    tar.add(full_path, arcname=rel_path)
                    count += 1
        archive_size = os.path.getsize(archive_path)
        print(
            f"📦 Packaged {count} workspace files into local source archive "
            f"({archive_size / (1024 * 1024):.2f} MB)"
        )
        return archive_path
    except Exception:
        if os.path.exists(archive_path):
            os.remove(archive_path)
        raise


def parse_cluster_ci_config(project_dir=".", priority_override=None):
    """Parse workspace .cluster-ci file for RAM, VRAM, MAX_RUNTIME_HOURS, EXPOSED_PORT, CUSTOM_WEB_APP, ALLOWED_WORKERS."""
    ci_file = os.path.join(project_dir, ".cluster-ci")
    content = ""
    if os.path.exists(ci_file):
        try:
            with open(ci_file, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        except Exception as e:
            print(f"⚠️  Could not read .cluster-ci file: {e}", file=sys.stderr)

    # Parse PRIORITY / DEFAULT_PRIORITY first so MAX_RUNTIME_HOURS validation uses effective priority
    priority_req = "normal"
    if priority_override is not None:
        raw_p = str(priority_override).strip().lower()
        if raw_p in ("high", "normal", "low", "extra_low"):
            priority_req = raw_p
        else:
            print(f"❌ Error: Invalid priority '{priority_override}'. Must be 'high', 'normal', 'low', or 'extra_low'.", file=sys.stderr)
            sys.exit(1)
    else:
        prio_match = re.search(r'^\s*(?:DEFAULT_PRIORITY|PRIORITY)\s*=\s*(.+)', content, re.MULTILINE)
        if prio_match:
            raw_p = prio_match.group(1).split("#")[0].strip().strip('"\'').lower()
            if raw_p in ("high", "normal", "low", "extra_low"):
                priority_req = raw_p
            else:
                print(f"❌ Error: Invalid PRIORITY in .cluster-ci: {raw_p}. Must be 'high', 'normal', 'low', or 'extra_low'.", file=sys.stderr)
                sys.exit(1)

    # Parse RAM
    ram_req = DEFAULT_RAM_GB
    match_env = re.search(r'REQUIRED_RAM\s*=\s*(\d+(?:\.\d+)?)(?:GB|G)?', content)
    if match_env:
        ram_req = float(match_env.group(1))
    else:
        match_ram = re.search(r'--ram\s+(\d+(?:\.\d+)?)', content)
        if match_ram:
            ram_req = float(match_ram.group(1))

    # Parse MAX_RUNTIME_HOURS (optional: defaults to 24h for high/normal, 48h for low, unlimited for extra_low)
    runtime_match = re.search(r'^\s*MAX_RUNTIME_HOURS\s*=\s*([^\s#]+)', content, re.MULTILINE)
    raw_runtime = runtime_match.group(1) if runtime_match else None
    try:
        from src.config.defaults import resolve_max_runtime_hours
    except ImportError:
        def resolve_max_runtime_hours(raw_val, prio="normal"):
            limits = {"high": 24.0, "normal": 24.0, "low": 48.0, "extra_low": None}
            lim = limits.get(prio, 24.0)
            if raw_val is None or not str(raw_val).strip():
                return lim
            tok = str(raw_val).strip().strip('"\'').lower()
            if tok in ("unlimited", "none", "inf", "infinite", "0", "0.0"):
                if lim is None:
                    return None
                raise ValueError(f"Unlimited MAX_RUNTIME_HOURS is only allowed for 'extra_low' priority (max {lim:g}h for '{prio}').")
            val = float(tok)
            if val <= 0 or (lim is not None and val > lim):
                raise ValueError(f"MAX_RUNTIME_HOURS={val:g}h exceeds limit for priority '{prio}' ({lim}h).")
            return val
    try:
        max_runtime = resolve_max_runtime_hours(raw_runtime, priority_req)
    except ValueError as exc:
        print(f"❌ Error: {exc}", file=sys.stderr)
        sys.exit(1)

    # Parse EXPOSED_PORT
    exposed_port = None
    port_match = re.search(r'EXPOSED_PORT\s*=\s*(\d+)', content)
    if port_match:
        exposed_port = int(port_match.group(1))

    # Parse REQUIRED_VRAM
    vram_req = 0.0
    vram_match = re.search(r'REQUIRED_VRAM\s*=\s*(\d+(?:\.\d+)?)(?:GB|G)?', content)
    if vram_match:
        vram_req = float(vram_match.group(1))

    # Parse CUSTOM_WEB_APP
    custom_web_app = False
    custom_app_match = re.search(r'CUSTOM_WEB_APP\s*=\s*(true|1)', content, re.IGNORECASE)
    if custom_app_match:
        custom_web_app = True

    # Parse ALLOWED_WORKERS
    allowed_workers = None
    aw_match = re.search(r'ALLOWED_WORKERS\s*=\s*(.+)', content)
    if aw_match:
        allowed_workers = [h.strip() for h in aw_match.group(1).split(',') if h.strip()]

    # Parse REQUIRED_CPUS (A16)
    cpus_req = DEFAULT_CPUS
    cpus_match = re.search(r'REQUIRED_CPUS\s*=\s*(\d+)', content)
    if cpus_match:
        cpus_req = int(cpus_match.group(1))

    # Parse REQUIRED_GPUS (A16)
    gpus_req = DEFAULT_GPUS
    gpus_match = re.search(r'REQUIRED_GPUS\s*=\s*(\d+)', content)
    if gpus_match:
        gpus_req = int(gpus_match.group(1))
    elif vram_req > 0:
        gpus_req = 1

    # Parse REQUIRED_STORAGE / REQUIRED_DISK (A16)
    storage_req = DEFAULT_STORAGE_GB
    storage_match = re.search(r'(?:REQUIRED_STORAGE|REQUIRED_DISK)\s*=\s*(\d+(?:\.\d+)?)(?:GB|G)?', content)
    if storage_match:
        storage_req = float(storage_match.group(1))

    # Parse PARALLEL_STAGES: enabled by default whenever dvc.yaml exists (opt-out with PARALLEL_STAGES=false|0)
    ps_explicit_false = re.search(r'^\s*PARALLEL_STAGES\s*=\s*(false|0)\b', content, re.IGNORECASE | re.MULTILINE)
    ps_explicit_true = re.search(r'^\s*PARALLEL_STAGES\s*=\s*(true|1)\b', content, re.IGNORECASE | re.MULTILINE)
    if ps_explicit_false:
        parallel_stages = False
    elif ps_explicit_true:
        parallel_stages = True
    else:
        parallel_stages = os.path.isfile(os.path.join(project_dir, "dvc.yaml"))

    return {
        "ram_required_gb": ram_req,
        "vram_required_gb": vram_req,
        "cpus_required": cpus_req,
        "gpus_required": gpus_req,
        "storage_required_gb": storage_req,
        "cpus": cpus_req,
        "gpus": gpus_req,
        "storage_gb": storage_req,
        "max_runtime_hours": max_runtime,
        "exposed_port": exposed_port,
        "custom_web_app": custom_web_app,
        "allowed_workers": allowed_workers,
        "parallel_stages": parallel_stages,
        "priority": priority_req,
        "scheduling_priority": priority_req,
    }


def fetch_local_results(job_id, headnode_url, cluster_token=None):
    """Fetch metrics and results archive from Headnode and extract locally."""
    if not job_id or not headnode_url:
        return False
    try:
        url = f"{headnode_url}/api/jobs/{job_id}/results"
        req = urllib.request.Request(url)
        if cluster_token:
            req.add_header("Authorization", f"Bearer {cluster_token}")
        with cluster_urlopen(req, timeout=600) as resp:
            if resp.status == 200:
                fd, archive_path = tempfile.mkstemp(prefix="cluster-ci-results-", suffix=".zip")
                os.close(fd)
                try:
                    with open(archive_path, "wb") as destination:
                        shutil.copyfileobj(resp, destination, length=1024 * 1024)

                    if not zipfile.is_zipfile(archive_path):
                        print("⚠️  Invalid ZIP result archive received from headnode.", file=sys.stderr)
                        return False

                    with zipfile.ZipFile(archive_path, "r") as archive:
                        extracted_files = archive.namelist()
                        reserved = {'.git', '.env', '.cluster-ci', '.cluster-ci-run.json', '.cluster-ci-logs'}
                        for member in archive.infolist():
                            normalized = member.filename.replace('\\', '/')
                            parts = [part for part in normalized.split('/') if part not in ('', '.')]
                            unix_mode = (member.external_attr >> 16) & 0o170000
                            if (
                                normalized.startswith('/')
                                or '..' in parts
                                or (
                                    parts
                                    and (parts[0] in reserved or parts[0].startswith('.env.'))
                                )
                                or unix_mode == 0o120000
                            ):
                                print(f"⚠️  Unsafe result archive member rejected: {member.filename}", file=sys.stderr)
                                return False
                        archive.extractall(".")
                finally:
                    if os.path.exists(archive_path):
                        os.remove(archive_path)

                if extracted_files:
                    print(f"\n✨ [Auto-sync] Local results retrieved successfully ({len(extracted_files)} file(s)):")
                    for f in extracted_files:
                        print(f"   🎉 {f}")

                delete_req = urllib.request.Request(url, method="DELETE")
                if cluster_token:
                    delete_req.add_header("Authorization", f"Bearer {cluster_token}")
                try:
                    with cluster_urlopen(delete_req, timeout=30) as delete_resp:
                        if delete_resp.status != 200:
                            print("⚠️  Results were retrieved but headnode cleanup failed.", file=sys.stderr)
                except Exception as cleanup_error:
                    print(f"⚠️  Results were retrieved but headnode cleanup failed: {cleanup_error}", file=sys.stderr)
                return True
    except urllib.error.HTTPError as e:
        if e.code != 404:
            print(f"⚠️  Could not fetch local results (HTTP {e.code}): {e.reason}", file=sys.stderr)
    except Exception as e:
        print(f"⚠️  Failed to fetch results from headnode: {e}", file=sys.stderr)
    return False


_job_logs_fallback_warned = False


def _fetch_headnode_logs(job_id, headnode_url, offset, cluster_token=None, is_parallel=True):
    """Fetch logs from headnode with priority on /job_logs/{job_id} when parallel, and /api/jobs/{job_id}/logs when classic."""
    global _job_logs_fallback_warned
    if is_parallel:
        routes = [
            f"{headnode_url}/job_logs/{job_id}?offset={offset}",
            f"{headnode_url}/api/jobs/{job_id}/logs?offset={offset}",
        ]
    else:
        routes = [
            f"{headnode_url}/api/jobs/{job_id}/logs?offset={offset}",
        ]
    for idx, url in enumerate(routes):
        try:
            req = urllib.request.Request(url)
            if cluster_token:
                req.add_header("Authorization", f"Bearer {cluster_token}")
            with cluster_urlopen(req, timeout=5) as resp:
                status_code = getattr(resp, "status", getattr(resp, "code", None))
                if status_code == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    return data.get("logs", ""), data.get("offset", offset)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                if idx == 0 and not _job_logs_fallback_warned:
                    print(
                        f"⚠️ Avertissement : Route /job_logs/{job_id} introuvable (HTTP 404), "
                        f"bascule de repli vers /api/jobs/{job_id}/logs.",
                        file=sys.stderr,
                    )
                    _job_logs_fallback_warned = True
                continue
            break
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            raise
        except Exception:
            break
    return "", offset


def format_multi_machine_log_line(line, nodes_data=None):
    """Garantit que chaque ligne est préfixée [nœud@machine] lorsque plusieurs nœuds tournent en parallèle."""
    import re
    if not line or not line.strip():
        return line

    stripped = line.strip()
    if not nodes_data or not isinstance(nodes_data, list):
        return line

    active_nodes = [
        n for n in nodes_data
        if isinstance(n, dict) and n.get("status") in ("running", "assigned")
    ]
    candidates = active_nodes if active_nodes else [n for n in nodes_data if isinstance(n, dict)]

    # 1. La ligne commence par un préfixe entre crochets [tag]
    m_bracket = re.match(r"^\[([^\]]+)\]\s*(.*)$", stripped)
    if m_bracket:
        tag = m_bracket.group(1).strip()
        rest = m_bracket.group(2)
        for nd in candidates:
            n_name = nd.get("name") or nd.get("node_name")
            machine = nd.get("machine") or nd.get("worker_id") or "worker"
            if not n_name:
                continue
            if tag == f"{n_name}@{machine}":
                return line  # Déjà préfixé avec nœud et machine
            if tag == n_name:
                return f"[{n_name}@{machine}] {rest}"
        # Si le tag se termine déjà par une machine connue
        machines_all = {
            nd.get("machine") or nd.get("worker_id")
            for nd in candidates
            if (nd.get("machine") or nd.get("worker_id"))
        }
        for m in machines_all:
            if tag.endswith(f"@{m}"):
                return line
        return line

    # 2. La ligne commence par "node_name: ..."
    for nd in candidates:
        n_name = nd.get("name") or nd.get("node_name")
        if n_name and stripped.startswith(f"{n_name}:"):
            rest = stripped[len(n_name) + 1:].lstrip()
            machine = nd.get("machine") or nd.get("worker_id") or "worker"
            return f"[{n_name}@{machine}] {rest}"

    # 3. Plusieurs nœuds tournent en parallèle sur des machines distinctes
    machines = {
        nd.get("machine") or nd.get("worker_id")
        for nd in active_nodes
        if (nd.get("machine") or nd.get("worker_id"))
    }
    if len(active_nodes) > 1 and len(machines) > 1:
        for nd in active_nodes:
            n_name = nd.get("name") or nd.get("node_name")
            if n_name and n_name in stripped:
                machine = nd.get("machine") or nd.get("worker_id") or "worker"
                return f"[{n_name}@{machine}] {stripped}"
        first_node = active_nodes[0].get("name") or "parallel"
        first_mach = active_nodes[0].get("machine") or active_nodes[0].get("worker_id") or "cluster"
        return f"[{first_node}@{first_mach}] {stripped}"

    return line


def stream_local_job_logs_and_wait(job_id, headnode_url, cluster_token=None, is_parallel=False, cancel_on_interrupt=True):
    """Poll job status and stream live logs directly from headnode API for a local run.
    
    En mode parallèle (job soumis avec plan), utilise GET /job_logs/<job_id>?offset=
    (logs agrégés [nœud@machine], offset sans perte ni doublon) et résumé par nœud.
    En mode classique, utilise l'ancien endpoint /api/jobs/<job_id>/logs?offset=.
    When cancel_on_interrupt=True (default), Ctrl+C cancels the job via POST /api/jobs/<job_id>/stop.
    When cancel_on_interrupt=False (--resilient or attach), Ctrl+C detaches without stopping the job.
    """
    try:
        return _stream_local_job_logs_and_wait_impl(job_id, headnode_url, cluster_token, is_parallel)
    except KeyboardInterrupt:
        close_log_redirection()
        if cancel_on_interrupt:
            global USER_INTERRUPTED
            USER_INTERRUPTED = True
            print(f"\n🛑 Interruption utilisateur (Ctrl+C). Annulation du job complet {job_id} sur le cluster...")
            _headnode_stop_job(job_id, headnode_url, cluster_token)
        raise


def _stream_local_job_logs_and_wait_impl(job_id, headnode_url, cluster_token=None, is_parallel=False):
    """Implémentation du suivi et streaming des logs."""
    init_log_redirection()
    offset = 0
    last_status_msg = ""
    last_nodes_summary = None
    current_nodes_data = None
    log_retry_tracker = (
        NetworkRetryTracker(max_retries=10, max_downtime_seconds=900.0)
        if NetworkRetryTracker
        else None
    )
    status_retry_tracker = (
        NetworkRetryTracker(max_retries=10, max_downtime_seconds=900.0)
        if NetworkRetryTracker
        else None
    )

    while True:
        # 1. Fetch latest logs from Headnode API (priorité /job_logs, repli /api/jobs/{id}/logs)
        try:
            new_logs, offset = _fetch_headnode_logs(job_id, headnode_url, offset, cluster_token, is_parallel=is_parallel)
            if new_logs and isinstance(new_logs, str):
                if log_retry_tracker:
                    log_retry_tracker.record_success()
                for line in new_logs.splitlines():
                    formatted_line = format_multi_machine_log_line(line, current_nodes_data)
                    print_line(formatted_line)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            if log_retry_tracker:
                is_exhausted, err_msg = log_retry_tracker.record_error(
                    error=e,
                    endpoint_desc="job logs from headnode",
                    target_url=headnode_url,
                    job_id=job_id,
                )
                sys.stderr.write(err_msg)
                if is_exhausted:
                    close_log_redirection()
                    return 1
            else:
                sys.stderr.write(f"\n⚠️ [Réseau] Échec temporaire de récupération des logs ({e})\n")
        except Exception:
            # Silently continue on temporary formatting glitches while polling logs
            pass

        # 2. Check job status
        try:
            status_url = f"{headnode_url}/job_status/{job_id}"
            req = urllib.request.Request(status_url)
            if cluster_token:
                req.add_header("Authorization", f"Bearer {cluster_token}")
            with cluster_urlopen(req, timeout=5) as resp:
                if resp.status == 200:
                    if status_retry_tracker:
                        status_retry_tracker.record_success()
                    job_data = json.loads(resp.read().decode("utf-8"))
                    status = job_data.get("status")
                    exit_code = job_data.get("exit_code")

                    # Suivi en direct des nœuds (v3 multi-nœuds)
                    nodes_data = job_data.get("nodes") or job_data.get("job_nodes")
                    if nodes_data:
                        is_parallel = True
                        current_nodes_data = nodes_data
                        summary_line, details = format_nodes_status_summary(nodes_data)
                        if summary_line and summary_line != last_nodes_summary:
                            print_line(summary_line)
                            for d in details:
                                print_line(f"   {d}")
                            last_nodes_summary = summary_line

                    if status in ("pending", "assigned"):
                        msg = f"⏳ Job status: {status}..."
                        if msg != last_status_msg:
                            print_line(msg)
                            last_status_msg = msg

                    elif status in ("completed", "failed"):
                        # Drain any remaining logs one final time
                        try:
                            final_logs, offset = _fetch_headnode_logs(job_id, headnode_url, offset, cluster_token, is_parallel=is_parallel)
                            if final_logs and isinstance(final_logs, str):
                                for line in final_logs.splitlines():
                                    formatted_line = format_multi_machine_log_line(line, current_nodes_data)
                                    print_line(formatted_line)
                        except Exception:
                            pass

                        # Fetch metrics & results from headnode
                        fetch_local_results(job_id, headnode_url, cluster_token)
                        print_final_dag_summary(nodes_data, job_id)
                        close_log_redirection()
                        print_log_summary()

                        if status == "completed":
                            ret_code = exit_code if (exit_code is not None and str(exit_code).lstrip("-").isdigit()) else 0
                            print(f"\n✅ Cluster-CI local run completed successfully! (Exit code: {ret_code})")
                            return int(ret_code)
                        else:
                            ret_code = exit_code if (exit_code is not None and str(exit_code).lstrip("-").isdigit() and int(exit_code) != 0) else 1
                            job_error = job_data.get("error_message") or job_data.get("error")
                            has_node_failure = False

                            if nodes_data and isinstance(nodes_data, list):
                                failed_nodes = [nd for nd in nodes_data if isinstance(nd, dict) and nd.get("status") == "failed"]
                                done_nodes = [nd for nd in nodes_data if isinstance(nd, dict) and nd.get("status") in ("done", "completed")]
                                running_nodes = [nd for nd in nodes_data if isinstance(nd, dict) and nd.get("status") == "running"]
                                blocked_nodes = [nd for nd in nodes_data if isinstance(nd, dict) and nd.get("status") == "blocked"]
                                pending_nodes = [nd for nd in nodes_data if isinstance(nd, dict) and nd.get("status") == "pending"]

                                if failed_nodes:
                                    has_node_failure = True
                                    for nd in failed_nodes:
                                        node_err = nd.get("error_message") or f"non-zero exit code ({nd.get('exit_code', 'unknown')})"
                                        print(f"❌ Failed node: '{nd.get('name', 'unknown')}' -> {node_err}", file=sys.stderr)
                                elif not done_nodes and not running_nodes and (blocked_nodes or pending_nodes):
                                    has_node_failure = True
                                    cause_desc = job_error or (
                                        f"DAG plan interrupted before start ({len(blocked_nodes)} blocked, {len(pending_nodes)} pending out of {len(nodes_data)} node(s)); "
                                        f"verify that submitted dvc.yaml corresponds to stages in target repo"
                                    )
                                    print(f"\n❌ v3 job failed: no node started: {cause_desc}", file=sys.stderr)

                            if job_error and not has_node_failure:
                                print(f"❌ Error message: {job_error}", file=sys.stderr)

                            if isinstance(ret_code, int) and ret_code < 0:
                                sig = -ret_code
                                sig_desc = "SIGKILL (forcefully killed / external stop)" if sig == 9 else ("SIGTERM (interrupted / cancellation requested)" if sig == 15 else f"signal {sig}")
                                if not has_node_failure and not job_error:
                                    print(f"\n❌ [ERROR] Local job interrupted by {sig_desc} (Exit code: {ret_code})", file=sys.stderr)
                                else:
                                    print(f"ℹ️  Local process stopped by {sig_desc} (Exit code: {ret_code})", file=sys.stderr)
                            else:
                                if not has_node_failure and not job_error:
                                    print(f"\n❌ [ERROR] Local job completed with status: {status} (Exit code: {ret_code})", file=sys.stderr)
                            return int(ret_code)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            if status_retry_tracker:
                is_exhausted, err_msg = status_retry_tracker.record_error(
                    error=e,
                    endpoint_desc="job status from headnode",
                    target_url=headnode_url,
                    job_id=job_id,
                )
                sys.stderr.write(err_msg)
                if is_exhausted:
                    close_log_redirection()
                    return 1
            else:
                consecutive_status_errors = getattr(stream_local_job_logs_and_wait, "_status_errs", 0) + 1
                stream_local_job_logs_and_wait._status_errs = consecutive_status_errors
                if consecutive_status_errors >= 10:
                    close_log_redirection()
                    return 1
                sys.stderr.write(f"\n⚠️ [Réseau] Échec temporaire de vérification du statut ({e})\n")
        except Exception:
            # Status check temporary error
            pass

        if log_retry_tracker and status_retry_tracker:
            sleep_int = max(log_retry_tracker.get_sleep_interval(), status_retry_tracker.get_sleep_interval())
        else:
            sleep_int = 2
        time.sleep(sleep_int)


def local_run(skip_code: bool = False, priority: str = None, resilient: bool = False):
    """Package local workspace source, submit to headnode via HTTP, and stream logs directly."""
    global BRANCH, COMMIT_SHA, USER_INTERRUPTED, _CLEANUP_DONE, RUN_IS_LOCAL, RUN_RESILIENT, DETACH_ON_INTERRUPT, _DETACHED
    RUN_IS_LOCAL = True
    RUN_RESILIENT = bool(resilient)
    DETACH_ON_INTERRUPT = bool(resilient)
    _DETACHED = False
    os.environ['DVC_NO_ANALYTICS'] = '1'

    headnode_url = discover_headnode_url()
    if not headnode_url:
        print("❌ Error: HEADNODE_URL could not be discovered. Please set HEADNODE_URL environment variable or configure .env.", file=sys.stderr)
        sys.exit(1)

    cluster_token = discover_cluster_token()

    config = parse_cluster_ci_config(".", priority_override=priority)
    repo = get_repo_full_name()
    username = get_local_username()
    BRANCH = f"local-draft/{username}"
    COMMIT_SHA = "local-snapshot"

    guard_action = _confirm_or_attach_existing_resilient_run(
        is_local=True, user=username, repo=repo, headnode_url=headnode_url, cluster_token=cluster_token
    )
    if guard_action == "handled":
        _CLEANUP_DONE = True
        return

    clean_old_results()

    if skip_code:
        print("[cluster-run] Realigning local dvc.lock for code-only changes (--skip-code)...")
        from src.runner.dvc_realign import realign_dvc_lock
        realign_dvc_lock(".", strict_guardrails=True)

    job_priority = priority or config.get("priority", "normal")
    if job_priority:
        job_priority = str(job_priority).strip().lower()
        if job_priority not in ("high", "normal", "low", "extra_low"):
            print(f"❌ Error: Invalid priority '{job_priority}'. Must be 'high', 'normal', 'low', or 'extra_low'.", file=sys.stderr)
            sys.exit(1)
    else:
        job_priority = "normal"

    mode_label = " [RESILIENT]" if resilient else ""
    print(f"🏠 [LOCAL MODE]{mode_label} Submitting job for user: {username} (repo: {repo}, branch: {BRANCH}, priority: {job_priority})")

    archive_path = package_local_source(".")
    source_transfer_id = None
    try:
        print("📤 Uploading local workspace through the chunked transfer API...")
        transfer_result = upload_local_file_in_chunks(
            archive_path,
            headnode_url,
            purpose="source",
            cluster_token=cluster_token,
        )
        source_transfer_id = transfer_result["transfer_id"]
    finally:
        if os.path.exists(archive_path):
            os.remove(archive_path)

    plan = None
    if config.get("parallel_stages"):
        matches, actual_remote, error_detail = check_repo_remote_matches(".", repo)
        if not matches:
            print(
                f"❌ [A17] Target repository validation error for v3 planning:\n"
                f"Local directory has remote origin '{actual_remote}', "
                f"which does not match submitted repository '{repo}'.\n"
                f"Cause: Remote mismatch ({error_detail}).\n"
                f"Remedy: Run cluster-run from the root of target repository.",
                file=sys.stderr,
            )
            sys.exit(1)
        if not os.path.isfile("dvc.yaml"):
            print(
                f"❌ [A17] DVC pipeline validation error for v3 planning:\n"
                f"File dvc.yaml not found in local directory.\n"
                f"Cause: PARALLEL_STAGES=true is enabled but target repository '{repo}' does not contain dvc.yaml.\n"
                f"Remedy: Create a dvc.yaml file defining pipeline stages or remove PARALLEL_STAGES in .cluster-ci.",
                file=sys.stderr,
            )
            sys.exit(1)
        print("🧩 PARALLEL_STAGES enabled and dvc.yaml validated: generating plan via W1 planner...")
        plan = run_planner_for_submission(".")
        print(f"✅ Plan generated successfully ({len(plan.get('nodes', []))} node(s)).")

    payload = {
        "repo": repo,
        "branch": BRANCH,
        "username": username,
        "commit_hash": COMMIT_SHA,
        "ram_required_gb": config["ram_required_gb"],
        "vram_required_gb": config["vram_required_gb"],
        "max_runtime_hours": config["max_runtime_hours"],
        "exposed_port": config["exposed_port"],
        "custom_web_app": config["custom_web_app"],
        "allowed_workers": config["allowed_workers"],
        "priority": job_priority,
        "scheduling_priority": job_priority,
        "is_local": True,
        "source_transfer_id": source_transfer_id,
    }
    if config.get("cpus") is not None:
        payload["cpus"] = config["cpus"]
    if config.get("gpus") is not None:
        payload["gpus"] = config["gpus"]
    if config.get("storage_gb") is not None:
        payload["storage_gb"] = config["storage_gb"]
    if plan is not None:
        if "defaults" not in plan or not isinstance(plan["defaults"], dict):
            plan["defaults"] = {}
        if not plan["defaults"].get("priority"):
            plan["defaults"]["priority"] = job_priority
        if job_priority != "normal":
            for n in plan.get("nodes", []):
                if n.get("scheduling_priority") in (None, "normal") and n.get("resources", {}).get("priority") in (None, "normal"):
                    n["scheduling_priority"] = job_priority
        payload["plan"] = plan
    if skip_code:
        payload["skip_code_invalidation"] = True
        if "env_vars" not in payload:
            payload["env_vars"] = {}
        payload["env_vars"]["SKIP_CODE_INVALIDATION"] = "1"

    submit_url = f"{headnode_url}/submit_job"
    data_bytes = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(submit_url, data=data_bytes, method="POST")
    req.add_header("Content-Type", "application/json")
    if cluster_token:
        req.add_header("Authorization", f"Bearer {cluster_token}")

    print(f"🚀 Sending local workspace archive to Headnode at {headnode_url}...")
    try:
        with cluster_urlopen(req, timeout=60) as resp:
            res_data = json.loads(resp.read().decode("utf-8"))
            job_id = res_data.get("job_id")
            if not job_id:
                print(f"❌ Error: Headnode submit_job response missing job_id: {res_data}", file=sys.stderr)
                sys.exit(1)
            print(f"✅ Job submitted successfully! Job ID: {job_id}")
    except urllib.error.HTTPError as e:
        _delete_local_transfer(headnode_url, source_transfer_id, cluster_token)
        error_body = ""
        try:
            error_body = e.read().decode("utf-8")
        except Exception:
            pass
        err_msg = error_body
        try:
            err_json = json.loads(error_body)
            if isinstance(err_json, dict) and "error" in err_json:
                err_msg = err_json["error"]
        except Exception:
            pass
        print(f"❌ Error submitting local job (HTTP {e.code}): {err_msg}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        _delete_local_transfer(headnode_url, source_transfer_id, cluster_token)
        print(f"❌ Connection error to Headnode submit_job ({submit_url}): {e}", file=sys.stderr)
        sys.exit(1)

    save_run_state(
        run_id=None,
        branch=BRANCH,
        commit_sha=COMMIT_SHA,
        job_id=job_id,
        headnode_url=headnode_url,
        is_local=True,
        resilient=resilient,
        repo=repo,
    )

    if resilient:
        print(f"🛡️  Resilient local mode active (Job {job_id[:12]}): closing this terminal, pressing Ctrl+C, or shutting down your PC will NOT stop the cluster job.")
        print(f"   Resume: cluster-run --local attach {job_id[:12]}  |  Manage / stop: cluster-run --local jobs  |  Cancel: cluster-run --local cancel {job_id[:12]}")
        print(f"📺 Polling status & streaming logs for local job {job_id[:12]}... (Ctrl+C to detach without cancelling)")
    else:
        print(f"📺 Polling status & streaming logs for local job {job_id[:12]}... (Ctrl+C to cancel)")

    try:
        ret_code = stream_local_job_logs_and_wait(
            job_id,
            headnode_url,
            cluster_token,
            is_parallel=(plan is not None),
            cancel_on_interrupt=not resilient,
        )
        clear_run_state()
        _CLEANUP_DONE = True
        if ret_code != 0:
            sys.exit(ret_code)
    except KeyboardInterrupt:
        if resilient:
            _DETACHED = True
            _CLEANUP_DONE = True
            mark_run_state_detached()
            _print_detached_banner(run_id=None, job_id=job_id, is_local=True)
            sys.exit(0)
        USER_INTERRUPTED = True
        print("\n🛑 Execution interrupted by user.")
        _headnode_stop_job(job_id, headnode_url, cluster_token)
        cleanup()
        sys.exit(130)


# ---------------------------------------------------------------------------
# Multi-PC Run Discovery, Resilient Attach & Interactive Job Management Menu
# ---------------------------------------------------------------------------

_ACTIVE_GHA_STATUSES = {"in_progress", "queued", "waiting", "pending", "requested"}


def _is_active_gha_status(status):
    return str(status or "").lower() in _ACTIVE_GHA_STATUSES


def _list_gha_runs(limit=15):
    """Fetch recent Cluster-CI workflow runs via GitHub CLI (works outside VPN)."""
    try:
        res = subprocess.run(
            [
                "gh", "run", "list",
                "--workflow", "Cluster-CI Execution",
                "--limit", str(limit),
                "--json", "databaseId,status,conclusion,headBranch,headSha,displayTitle,createdAt,url",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            return data if isinstance(data, list) else []
    except Exception:
        pass
    return []


def _is_resilient_run(run_info, local_state=None):
    title = str((run_info or {}).get("displayTitle") or "")
    if "[resilient]" in title.lower():
        return True
    if local_state and local_state.get("resilient"):
        if str(local_state.get("run_id")) == str((run_info or {}).get("databaseId")):
            return True
    return False


def _classify_gha_run_mode(run_info, local_state=None):
    """Classify a GitHub Actions run mode for CLI menus and attach banners."""
    if _is_resilient_run(run_info, local_state):
        return "[resilient]"
    title = str((run_info or {}).get("displayTitle") or "")
    if "Shadow commit for " in title:
        return "shadow"
    return "[commit/tag]"


def _resolve_real_branch_for_commit(head_sha):
    """Resolve the real Git branch containing head_sha (mirrors run_research_pipeline.sh)."""
    if head_sha:
        try:
            res = subprocess.run(
                ["git", "branch", "-r", "--contains", str(head_sha)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            )
            if res.returncode == 0:
                for raw in res.stdout.splitlines():
                    line = raw.strip()
                    if not line or "->" in line:
                        continue
                    if line.startswith("origin/"):
                        br = line[len("origin/"):].strip()
                    else:
                        br = line
                    if br and br not in ("HEAD", "cluster-run", "cluster-run-skip-code") and not br.startswith("cluster-draft/"):
                        return br
        except Exception:
            pass
        try:
            res = subprocess.run(
                ["git", "branch", "--contains", str(head_sha)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            )
            if res.returncode == 0:
                for raw in res.stdout.splitlines():
                    br = raw.lstrip("*").strip()
                    if br and not br.startswith("(") and not br.startswith("cluster-draft/"):
                        return br
        except Exception:
            pass
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
        )
        cur = res.stdout.strip()
        if res.returncode == 0 and cur and cur != "HEAD" and not cur.startswith("cluster-draft/"):
            return cur
    except Exception:
        pass
    return "main"


def _resolve_branch_for_run(run_info, default_user):
    """Infer the Git branch to sync metrics/plots from for a given GHA run."""
    title = str((run_info or {}).get("displayTitle") or "")
    m = re.search(r"Shadow commit for\s+([A-Za-z0-9_.-]+)", title)
    if m:
        return f"cluster-draft/{m.group(1)}"
    local_state = read_run_state()
    if local_state and str(local_state.get("run_id")) == str((run_info or {}).get("databaseId")) and local_state.get("branch"):
        return local_state["branch"]
    head_branch = str((run_info or {}).get("headBranch") or "").strip()
    if head_branch and head_branch not in ("cluster-run", "cluster-run-skip-code"):
        return head_branch
    # Normal commit/tag runs (git tag -f cluster-run) target a real Git branch, never cluster-draft/<user>.
    return _resolve_real_branch_for_commit((run_info or {}).get("headSha"))


def _find_active_gha_runs(username=None):
    """Return active GHA runs sorted with current user's resilient/shadow runs first."""
    runs = _list_gha_runs(limit=20)
    active = [r for r in runs if _is_active_gha_status(r.get("status"))]
    local_state = read_run_state()

    def _sort_key(r):
        title = str(r.get("displayTitle") or "")
        is_mine = bool(username and (f"Shadow commit for {username}" in title or (local_state and str(local_state.get("run_id")) == str(r.get("databaseId")))))
        is_res = _is_resilient_run(r, local_state)
        return (0 if is_mine else 1, 0 if is_res else 1)

    active.sort(key=_sort_key)
    return active


def _find_active_local_jobs(headnode_url, repo=None, username=None, cluster_token=None, timeout=5):
    """Query Headnode /scheduler_status for active/queued jobs (local-mode safe, zero GitHub calls)."""
    if not headnode_url:
        return []
    try:
        data = _fetch_scheduler_status(headnode_url, cluster_token=cluster_token, timeout=timeout) or {}
    except Exception:
        return []

    jobs = []
    seen = set()
    for w in data.get("workers", []) or []:
        aj = w.get("active_job")
        if isinstance(aj, dict) and aj.get("job_id"):
            jid = str(aj["job_id"])
            if jid not in seen:
                seen.add(jid)
                item = dict(aj)
                item["_display_status"] = f"running@{w.get('hostname') or 'worker'}"
                item["_active"] = True
                jobs.append(item)
    for q_item in data.get("queue", []) or []:
        if isinstance(q_item, dict) and q_item.get("job_id"):
            jid = str(q_item["job_id"])
            if jid not in seen:
                seen.add(jid)
                item = dict(q_item)
                item["_display_status"] = "queued"
                item["_active"] = True
                jobs.append(item)

    if repo:
        repo_matches = [j for j in jobs if j.get("repo") == repo]
        if repo_matches:
            jobs = repo_matches
    if username:
        jobs.sort(key=lambda j: (0 if j.get("username") == username else 1, 0 if str(j.get("branch") or "").startswith("local-draft/") else 1))
    return jobs


def _cancel_gha_run_clean(run_id, branch=None, headnode_url=None, cluster_token=None, repo=None, user=None):
    """Stop a GHA-triggered run cleanly (works both on VPN and off VPN).

    When Headnode is reachable (fast 2s probe), stops the cluster job immediately first.
    Always calls `gh run cancel <run_id>`, which signals submit_job.py inside the cluster
    to call POST /api/jobs/<id>/stop even when this laptop is completely off VPN.
    """
    draft_branch = f"cluster-draft/{user}" if user else branch
    local_state = read_run_state()
    headnode_stopped = False

    if headnode_url:
        job_id = None
        if local_state and (not run_id or str(local_state.get("run_id")) == str(run_id)):
            job_id = local_state.get("job_id")
        if not job_id and repo and branch:
            job_id = find_job_id_from_headnode(headnode_url, repo, branch=branch, cluster_token=cluster_token, timeout=2)
        if not job_id and repo and draft_branch and draft_branch != branch:
            job_id = find_job_id_from_headnode(headnode_url, repo, branch=draft_branch, cluster_token=cluster_token, timeout=2)
        if not job_id and repo and user:
            job_id = find_job_id_from_headnode(headnode_url, repo, username=user, cluster_token=cluster_token, timeout=2)
        if job_id:
            print(f"🔌 Stopping job {job_id[:12]}... on cluster headnode...")
            headnode_stopped = _headnode_stop_job(job_id, headnode_url, cluster_token, timeout=2, quiet_unreachable=True)

    print(f"🛑 Cancelling GitHub Actions run {run_id} (cluster runner will stop containers cleanly)...")
    res = subprocess.run(["gh", "run", "cancel", str(run_id)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        print(f"⚠️  gh run cancel returned code {res.returncode}: {err}", file=sys.stderr)
    else:
        print(f"✅ Cancellation sent for run {run_id}.")
        if not headnode_stopped and branch and not str(branch).startswith("cluster-draft/"):
            print("ℹ️  Note: on commit/tag branches, cancelling the GHA run detaches monitoring while keeping the worker job alive (use VPN/Dashboard or 'cluster-run cancel --job-id <id>' to terminate the worker container).")

    if local_state and str(local_state.get("run_id")) == str(run_id):
        clear_run_state()
    return res.returncode == 0


def _attach_gha_run(run_info, default_user, branch_override=None, return_on_detach=False):
    """Attach to an active GHA run from any PC (no VPN required) via the ppng.io relay."""
    global RUN_ID, BRANCH, COMMIT_SHA, DETACH_ON_INTERRUPT, _RETURN_TO_MENU_ON_INTERRUPT, _DETACHED, _CLEANUP_DONE
    run_id = str(run_info.get("databaseId") or "")
    head_sha = run_info.get("headSha")
    status = run_info.get("status")
    branch = branch_override or _resolve_branch_for_run(run_info, default_user)

    gha_detached_live = False
    if not _is_active_gha_status(status):
        res = subprocess.run(["gh", "run", "view", run_id, "--log"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        archived_stdout = res.stdout if res.returncode == 0 else ""
        if head_sha and "[CLUSTER-CI] GHA_DETACHED_CONTINUING_ON_CLUSTER" in archived_stdout:
            # GHA finished after handing off the live ppng.io relay to the Headnode: probe if still active.
            if _request_ppng_session(head_sha, offset=0, timeout=2.5) is not None:
                gha_detached_live = True
                print(f"🔄 Run {run_id} detached from GHA and is still streaming live from Headnode relay.")
        if not gha_detached_live:
            print(f"ℹ️  Run {run_id} is already {status} ({run_info.get('conclusion') or 'done'}). Showing archived logs...")
            init_log_redirection()
            try:
                if res.returncode == 0:
                    for line in archived_stdout.splitlines():
                        parts = line.split("\t")
                        content = parts[2] if len(parts) >= 3 else line
                        content = content.replace("\ufeff", "")
                        content = re.sub(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z ", "", content)
                        content = content.replace("##[group]", "▶️  ").replace("##[endgroup]", "")
                        print_line(content)
                else:
                    print(f"❌ Failed to fetch completed logs (exit code {res.returncode})", file=sys.stderr)
            finally:
                close_log_redirection()
                print_log_summary()
            return 0

    prev_detach = DETACH_ON_INTERRUPT
    prev_return = _RETURN_TO_MENU_ON_INTERRUPT
    prev_run_id = RUN_ID
    prev_branch = BRANCH
    prev_sha = COMMIT_SHA
    DETACH_ON_INTERRUPT = True
    _RETURN_TO_MENU_ON_INTERRUPT = return_on_detach
    RUN_ID = run_id
    BRANCH = branch
    COMMIT_SHA = head_sha

    mode_label = _classify_gha_run_mode(run_info, read_run_state())
    print(f"📺 Attaching to live run {run_id} {mode_label} ({branch}) via ppng.io tunnel... (Ctrl+C to detach without cancelling)")
    try:
        ret = stream_logs(
            run_id,
            head_sha,
            branch,
            resilient=True,
            detach_on_interrupt=True,
            gha_detached_initial=gha_detached_live,
        )
        print("📥 Fetching updated results (metrics, plots, dvc.lock) from cluster...")
        fetch_cluster_results(branch, head_sha)
        local_state = read_run_state()
        if local_state and str(local_state.get("run_id")) == str(run_id):
            clear_run_state()
        _CLEANUP_DONE = True
        return ret
    except KeyboardInterrupt:
        if return_on_detach:
            print(f"\n🔌 Detached from run {run_id} (job continues running on the cluster). Returning to jobs menu.\n")
            return 0
        _DETACHED = True
        _CLEANUP_DONE = True
        _print_detached_banner(run_id=run_id, job_id=(read_run_state() or {}).get("job_id"), is_local=False)
        return 0
    finally:
        DETACH_ON_INTERRUPT = prev_detach
        _RETURN_TO_MENU_ON_INTERRUPT = prev_return
        RUN_ID = prev_run_id
        BRANCH = prev_branch
        COMMIT_SHA = prev_sha


def _attach_local_job(job_id, headnode_url, cluster_token, return_on_detach=False):
    """Attach to a running Headnode job (local or VPN) with safe Ctrl+C detach."""
    global DETACH_ON_INTERRUPT, _RETURN_TO_MENU_ON_INTERRUPT, _DETACHED, _CLEANUP_DONE, RUN_IS_LOCAL
    prev_detach = DETACH_ON_INTERRUPT
    prev_return = _RETURN_TO_MENU_ON_INTERRUPT
    DETACH_ON_INTERRUPT = True
    _RETURN_TO_MENU_ON_INTERRUPT = return_on_detach
    RUN_IS_LOCAL = True

    print(f"📺 Attaching to Headnode job {job_id[:12]} on {headnode_url}... (Ctrl+C to detach without cancelling)")
    try:
        ret_code = stream_local_job_logs_and_wait(
            job_id, headnode_url, cluster_token, cancel_on_interrupt=False
        )
        local_state = read_run_state()
        if local_state and str(local_state.get("job_id")) == str(job_id):
            clear_run_state()
        _CLEANUP_DONE = True
        return ret_code
    except KeyboardInterrupt:
        if return_on_detach:
            print(f"\n🔌 Detached from job {job_id[:12]} (job continues running on the cluster). Returning to jobs menu.\n")
            return 0
        _DETACHED = True
        _CLEANUP_DONE = True
        _print_detached_banner(run_id=None, job_id=job_id, is_local=True)
        return 0
    finally:
        DETACH_ON_INTERRUPT = prev_detach
        _RETURN_TO_MENU_ON_INTERRUPT = prev_return


def _confirm_or_attach_existing_resilient_run(is_local, user, repo, headnode_url=None, cluster_token=None):
    """Guard against accidentally superseding an active resilient run when running cluster-run."""
    local_state = read_run_state()

    if is_local:
        active_job_id = None
        if local_state and local_state.get("resilient") and local_state.get("is_local") and local_state.get("job_id"):
            active_jobs = _find_active_local_jobs(headnode_url, repo=repo, username=user, cluster_token=cluster_token, timeout=3)
            for j in active_jobs:
                if str(j.get("job_id")) == str(local_state.get("job_id")):
                    active_job_id = str(j.get("job_id"))
                    break
        if not active_job_id:
            return "continue"

        if not sys.stdin.isatty():
            print(f"ℹ️  Active resilient local job {active_job_id[:12]} detected (use 'cluster-run --local attach' to resume). Proceeding with new submission...")
            return "continue"

        print(f"\n⚠️  An active resilient local job is already running for this project: {active_job_id[:12]}")
        print("   [a] Attach / resume live logs (default)")
        print("   [n] Launch a new job anyway")
        print("   [c] Cancel the active job")
        print("   [q] Quit")
        try:
            choice = input("Choice [a/n/c/q] (default: a): ").strip().lower() or "a"
        except (EOFError, KeyboardInterrupt):
            print()
            return "handled"

        if choice in ("a", "attach", "r", "resume"):
            ret = _attach_local_job(active_job_id, headnode_url, cluster_token)
            if ret != 0:
                sys.exit(ret)
            return "handled"
        if choice in ("c", "cancel", "k", "kill"):
            _headnode_stop_job(active_job_id, headnode_url, cluster_token)
            clear_run_state()
            return "handled"
        if choice in ("q", "quit"):
            return "handled"
        return "continue"

    # GitOps mode (works from any PC without VPN!)
    active_runs = _find_active_gha_runs(username=user)
    mine_resilient = [
        r for r in active_runs
        if _is_resilient_run(r, local_state)
        and (
            f"Shadow commit for {user}" in str(r.get("displayTitle") or "")
            or (local_state and str(local_state.get("run_id")) == str(r.get("databaseId")))
        )
    ]
    if not mine_resilient:
        return "continue"

    active_run = mine_resilient[0]
    rid = str(active_run.get("databaseId"))
    if not sys.stdin.isatty():
        print(f"ℹ️  Active resilient run {rid} detected (use 'cluster-run attach' to resume). Proceeding with new submission...")
        return "continue"

    print("\n⚠️  An active resilient run is already running for this repository:")
    print(f"   Run ID  : {rid} | Status: {active_run.get('status')} | Started: {active_run.get('createdAt', '')}")
    print(f"   Title   : {active_run.get('displayTitle', '')}")
    print("   [a] Attach / resume live logs (default)")
    print("   [n] Launch a new run anyway (overwrites origin/cluster-draft branch)")
    print("   [c] Cancel the active run")
    print("   [q] Quit")
    try:
        choice = input("Choice [a/n/c/q] (default: a): ").strip().lower() or "a"
    except (EOFError, KeyboardInterrupt):
        print()
        return "handled"

    if choice in ("a", "attach", "r", "resume"):
        ret = _attach_gha_run(active_run, default_user=user)
        if ret != 0:
            sys.exit(ret)
        return "handled"
    if choice in ("c", "cancel", "k", "kill"):
        _cancel_gha_run_clean(
            rid,
            branch=_resolve_branch_for_run(active_run, user),
            headnode_url=discover_headnode_url(),
            cluster_token=discover_cluster_token(),
            repo=repo,
            user=user,
        )
        return "handled"
    if choice in ("q", "quit"):
        return "handled"
    return "continue"


def _format_status_badge(status, conclusion=None):
    st = str(status or "").lower()
    conc = str(conclusion or "").lower()
    if st in ("in_progress", "running") or st.startswith("running@"):
        return f"🟢 {status}"
    if st in ("queued", "pending", "waiting", "assigned", "requested"):
        return f"🟡 {status}"
    if conc == "success" or st == "completed":
        return "✅ completed"
    if conc == "cancelled":
        return "🛑 cancelled"
    if conc in ("failure", "timed_out") or st == "failed":
        return f"❌ {conc or st}"
    return status or "?"


def run_jobs_menu(is_local=False):
    """Interactive CLI job manager (`cluster-run jobs`): list, attach/resume, cancel, and sync."""
    if is_local:
        headnode_url = discover_headnode_url()
        if not headnode_url:
            print("❌ Error: HEADNODE_URL could not be discovered. Set HEADNODE_URL or configure .env.", file=sys.stderr)
            sys.exit(1)
        cluster_token = discover_cluster_token()
        user = get_local_username()
        repo = get_repo_full_name() if os.path.exists(".cluster-ci") else None

        while True:
            jobs = _find_active_local_jobs(headnode_url, repo=repo, username=user, cluster_token=cluster_token, timeout=5)
            local_state = read_run_state()
            print(f"\n📋 Cluster-CI Local Jobs — {headnode_url}" + (f" ({repo})" if repo else ""))
            print("=" * 92)
            if not jobs:
                print("  (no active or queued jobs found on Headnode)")
            else:
                for idx, j in enumerate(jobs, 1):
                    jid = str(j.get("job_id") or "")
                    badge = _format_status_badge(j.get("_display_status") or j.get("status"))
                    is_res = bool(local_state and local_state.get("resilient") and str(local_state.get("job_id")) == jid)
                    mode_tag = "[resilient]" if is_res else "[local]"
                    created = str(j.get("created_at") or "")[:19]
                    print(f"  {idx:>2}. {badge:<20} {jid[:12]}  {mode_tag:<11} {j.get('username','?'):<12} {j.get('repo','?')}@{j.get('branch','?')} ({created})")
            print("=" * 92)

            if not sys.stdin.isatty():
                print("💡 Attach: cluster-run --local attach <job_id>  |  Cancel: cluster-run --local cancel <job_id>")
                return

            print("Actions: [a N] Attach logs  |  [k N] Kill / Cancel job  |  [r] Refresh  |  [q] Quit")
            try:
                raw = input("Action (default: q): ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return
            if not raw or raw.lower() in ("q", "quit", "exit"):
                return
            parts = raw.split()
            cmd = parts[0].lower()
            if cmd in ("r", "refresh"):
                continue
            if not jobs:
                print("ℹ️  No jobs available.")
                continue
            target_idx = 1
            if len(parts) >= 2 and parts[1].isdigit():
                target_idx = int(parts[1])
            elif cmd.isdigit():
                target_idx = int(cmd)
                cmd = "a"
            if target_idx < 1 or target_idx > len(jobs):
                print(f"⚠️  Invalid job number '{target_idx}' (valid: 1..{len(jobs)}).")
                continue
            selected = jobs[target_idx - 1]
            sel_jid = str(selected.get("job_id"))
            if cmd in ("a", "attach", "resume", "v", "view"):
                _attach_local_job(sel_jid, headnode_url, cluster_token, return_on_detach=True)
            elif cmd in ("k", "kill", "c", "cancel", "stop"):
                try:
                    confirm = input(f"Confirm cancel local job {sel_jid[:12]} ({selected.get('repo')}@{selected.get('branch')})? [y/N]: ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    print()
                    continue
                if confirm in ("y", "yes", "o", "oui"):
                    _headnode_stop_job(sel_jid, headnode_url, cluster_token)
                    if local_state and str(local_state.get("job_id")) == sel_jid:
                        clear_run_state()
                else:
                    print("Cancelled action aborted.")
            else:
                print(f"⚠️  Unknown action '{raw}'. Use a [N], k [N], r, or q.")
        return

    # GitOps mode (works from any PC, ZERO VPN required!)
    check_gh_auth()
    user = get_current_user()
    repo = get_repo_full_name()
    headnode_url = discover_headnode_url()
    cluster_token = discover_cluster_token()

    while True:
        runs = _list_gha_runs(limit=12)
        local_state = read_run_state()
        print(f"\n📋 Cluster-CI Jobs — {repo} ({user})")
        print("=" * 98)
        if not runs:
            print("  (no workflow runs found)")
        else:
            for idx, r in enumerate(runs, 1):
                rid = str(r.get("databaseId") or "")
                badge = _format_status_badge(r.get("status"), r.get("conclusion"))
                mode_tag = _classify_gha_run_mode(r, local_state)
                created = str(r.get("createdAt") or "").replace("T", " ").replace("Z", "")
                title = str(r.get("displayTitle") or "")
                if len(title) > 40:
                    title = title[:37] + "..."
                print(f"  {idx:>2}. {badge:<16} {rid:<13} {mode_tag:<12} {created:<19}  {title}")
        print("=" * 98)

        if not sys.stdin.isatty():
            print("💡 Watch live logs: cluster-run attach [run_id]  |  Cancel: cluster-run cancel [run_id]  |  Sync: cluster-run sync [run_id]")
            return

        active_indices = [i for i, r in enumerate(runs, 1) if _is_active_gha_status(r.get("status"))]
        default_idx = active_indices[0] if active_indices else 1
        print(f"Actions: [a N] Watch live logs (attach)  |  [k N] Kill / Cancel job  |  [s N] Sync results  |  [r] Refresh  |  [q] Quit  (default #{default_idx})")
        try:
            raw = input("Action (default: q): ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not raw or raw.lower() in ("q", "quit", "exit"):
            return
        parts = raw.split()
        cmd = parts[0].lower()
        if cmd in ("r", "refresh"):
            continue
        if not runs:
            print("ℹ️  No runs available.")
            continue

        target_idx = default_idx
        if len(parts) >= 2 and parts[1].isdigit():
            target_idx = int(parts[1])
        elif cmd.isdigit():
            target_idx = int(cmd)
            cmd = "a"
        if target_idx < 1 or target_idx > len(runs):
            print(f"⚠️  Invalid run number '{target_idx}' (valid: 1..{len(runs)}).")
            continue

        selected = runs[target_idx - 1]
        sel_rid = str(selected.get("databaseId"))
        sel_branch = _resolve_branch_for_run(selected, user)

        if cmd in ("a", "attach", "resume", "v", "view"):
            _attach_gha_run(selected, default_user=user, branch_override=sel_branch, return_on_detach=True)
        elif cmd in ("k", "kill", "c", "cancel", "stop"):
            if not _is_active_gha_status(selected.get("status")):
                print(f"ℹ️  Run {sel_rid} is already {selected.get('status')} ({selected.get('conclusion') or 'done'}).")
                continue
            try:
                confirm = input(f"Confirm cancel run {sel_rid} ({selected.get('displayTitle', '')})? [y/N]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                continue
            if confirm in ("y", "yes", "o", "oui"):
                _cancel_gha_run_clean(
                    sel_rid,
                    branch=sel_branch,
                    headnode_url=headnode_url,
                    cluster_token=cluster_token,
                    repo=repo,
                    user=user,
                )
            else:
                print("Cancellation aborted.")
        elif cmd in ("s", "sync"):
            print(f"📥 Syncing results from origin/{sel_branch}...")
            fetch_cluster_results(sel_branch, selected.get("headSha"))
        else:
            print(f"⚠️  Unknown action '{raw}'. Use a [N], k [N], s [N], r, or q.")


def main():
    global DETACH_ON_INTERRUPT
    # Force standard output streams to use UTF-8 to prevent UnicodeEncodeError under Windows CMD/PowerShell
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")

    # Register signal handlers for graceful shutdown
    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)
    if hasattr(signal, "SIGBREAK"):  # Windows Ctrl+Break
        signal.signal(signal.SIGBREAK, _signal_handler)
    atexit.register(cleanup)

    cli_epilog = """Commands:
  (no command)           Submit a shadow run (or use --local for LAN-only confidential runs).
  jobs                   Interactive job manager: list active & recent runs ([resilient], [commit/tag],
                         shadow), watch live logs off-VPN [a], sync results [s], or cancel jobs [k].
  attach [id]            Attach to live logs from any PC without VPN (alias: resume). Works for BOTH
                         'cluster-run --resilient' runs AND normal Git commit/tag runs ('git tag -f cluster-run').
                         Ctrl+C detaches safely without stopping the job.
  view [id]              Stream live logs if the run is active (or handed off to Headnode), else show archived logs.
  cancel [id]            Cancel an active run (by GHA run_id, Headnode --job-id, or auto-detected active run).
  sync [run_id]          Manually fetch metrics, plots, and dvc.lock from the run's remote branch (--branch override).
  queue                  Show live cluster workers (GPU/RAM/active jobs) and pending queue (requires UNIL LAN/VPN).
  list                   List recent GitHub Actions Cluster-CI workflow runs.

Live logs without VPN:
  Every GitOps run (shadow 'cluster-run', '--resilient', and normal Git tag 'git tag -f cluster-run')
  exposes a multi-PC ppng.io live relay. Use 'cluster-run jobs' or 'cluster-run attach' from any PC
  to watch live logs and sync results. Sensitive data runs ('--local') stay strictly on the UNIL Headnode.
"""
    parser = argparse.ArgumentParser(
        description="Cluster-CI Command Line Interface — submit, monitor live logs, and manage cluster jobs.",
        epilog=cli_epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "command",
        nargs="?",
        default=None,
        choices=["list", "view", "cancel", "sync", "attach", "resume", "queue", "jobs"],
        help="Action to perform (default: submit a new shadow run or local run; see Commands below)",
    )
    parser.add_argument(
        "run_id",
        nargs="?",
        default=None,
        help="Target GHA run ID for 'attach'/'view'/'cancel'/'sync', or Headnode job ID (full or prefix) for 'cancel'/'attach'",
    )
    parser.add_argument(
        "--job-id",
        dest="job_id",
        default=None,
        help="Explicit Headnode job ID (full UUID or short prefix) for 'cancel' or 'attach'",
    )
    parser.add_argument(
        "--branch",
        default=None,
        help="Target branch override (e.g. main) when resolving a Headnode job in 'cancel' or 'attach'",
    )
    parser.add_argument("--local", action="store_true", help="Submit local workspace without Git push")
    parser.add_argument(
        "--resilient",
        action="store_true",
        help="Keep the cluster job running if Ctrl+C is pressed, the terminal closes, or the PC shuts down (resume later from any PC with 'cluster-run attach' or manage via 'cluster-run jobs')",
    )
    parser.add_argument(
        "--skip-code-invalidation",
        "--skip-code",
        action="store_true",
        help="Realign dvc.lock for code-only changes without invalidating pipeline stages",
    )
    parser.add_argument(
        "--priority",
        choices=["high", "normal", "low", "extra_low"],
        default=None,
        help="Scheduling priority (high, normal, low, extra_low)",
    )

    args = parser.parse_args()

    has_explicit_headnode_job = bool(args.job_id) or (args.run_id is not None and not str(args.run_id).isdigit())

    if args.local and args.command not in (None, "attach", "resume", "queue", "cancel", "jobs"):
        parser.error("--local supports submission, attach/resume, jobs, queue, and cancel; GitHub commands are not available in local mode")

    # Commands that talk directly to the Headnode with an explicit job ID do not require being inside a .cluster-ci repository
    is_direct_headnode_cmd = (
        args.command == "queue"
        or (args.command in ("attach", "resume") and has_explicit_headnode_job)
        or (args.command == "cancel" and has_explicit_headnode_job)
        or (args.command == "jobs" and args.local and not os.path.exists(".cluster-ci"))
    )
    if not is_direct_headnode_cmd:
        check_and_redirect_cwd()
        check_dependencies(require_gh=not args.local)

    # Recover any orphaned non-resilient run ONLY before launching a new run
    if args.command is None:
        recover_orphaned_run()

    if args.command == "queue":
        headnode_url = discover_headnode_url()
        if not headnode_url:
            print("❌ Error: HEADNODE_URL could not be discovered. Set HEADNODE_URL or configure .env.", file=sys.stderr)
            sys.exit(1)
        cluster_token = discover_cluster_token()
        try:
            print_cluster_queue(headnode_url, cluster_token=cluster_token)
        except Exception as e:
            print(f"❌ Error querying cluster queue at {headnode_url}: {e}", file=sys.stderr)
            sys.exit(1)

    elif args.command == "jobs":
        run_jobs_menu(is_local=args.local)

    elif args.command == "list":
        subprocess.run(["gh", "run", "list", "--workflow", "Cluster-CI Execution"])

    elif args.command == "view":
        check_gh_auth()
        user = get_current_user()
        run_id = args.run_id
        selected_run = None

        if not run_id:
            active = _find_active_gha_runs(username=user)
            if active:
                selected_run = active[0]
                run_id = str(selected_run.get("databaseId"))
            else:
                recent = _list_gha_runs(limit=1)
                if recent:
                    selected_run = recent[0]
                    run_id = str(selected_run.get("databaseId"))
            if not run_id:
                print("Usage: cluster-run view [run_id]", file=sys.stderr)
                sys.exit(1)

        if not selected_run:
            try:
                res = subprocess.run(
                    ["gh", "run", "view", str(run_id), "--json", "databaseId,status,conclusion,headSha,headBranch,displayTitle,url"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
                )
                if res.returncode == 0:
                    selected_run = json.loads(res.stdout)
            except Exception:
                pass

        if selected_run:
            ret = _attach_gha_run(selected_run, default_user=user, branch_override=args.branch)
            if ret != 0:
                sys.exit(ret)
            return

        # Fallback when run metadata could not be fetched via gh run view --json
        init_log_redirection()
        try:
            res = subprocess.run(["gh", "run", "view", str(run_id), "--log"], capture_output=True, text=True, encoding="utf-8", errors="replace")
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = line.split("\t")
                    content = parts[2] if len(parts) >= 3 else line
                    content = content.replace("\ufeff", "")
                    content = re.sub(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z ", "", content)
                    content = content.replace("##[group]", "▶️  ").replace("##[endgroup]", "")
                    print_line(content)
            else:
                print(f"❌ Failed to fetch logs (exit code {res.returncode})", file=sys.stderr)
        finally:
            close_log_redirection()
            print_log_summary()

    elif args.command == "sync":
        check_gh_auth()
        user = get_current_user()
        branch = args.branch
        commit_sha = None

        if args.run_id and str(args.run_id).isdigit():
            res = subprocess.run(
                ["gh", "run", "view", str(args.run_id), "--json", "databaseId,headSha,headBranch,displayTitle"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            )
            if res.returncode == 0 and res.stdout.strip():
                run_info = json.loads(res.stdout)
                commit_sha = run_info.get("headSha")
                if not branch:
                    branch = _resolve_branch_for_run(run_info, user)

        if not commit_sha:
            local_state = read_run_state()
            if local_state and local_state.get("commit_sha") and (not branch or local_state.get("branch") == branch):
                commit_sha = local_state.get("commit_sha")
                if not branch:
                    branch = local_state.get("branch")

        if not commit_sha:
            recent_runs = _list_gha_runs(limit=10)
            for r in recent_runs:
                r_branch = _resolve_branch_for_run(r, user)
                if not branch or r_branch == branch:
                    commit_sha = r.get("headSha")
                    if not branch:
                        branch = r_branch
                    break

        if not branch:
            branch = f"cluster-draft/{user}"
        if not commit_sha:
            res_head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True)
            if res_head.returncode == 0:
                commit_sha = res_head.stdout.strip()

        print(f"📥 Manual sync from origin/{branch}...")
        success, _ = fetch_cluster_results(branch, commit_sha=commit_sha)
        if not success:
            sys.exit(1)

    elif args.command == "cancel":
        headnode_url = discover_headnode_url()
        cluster_token = discover_cluster_token()
        explicit_job_id = args.job_id
        run_id = args.run_id

        # If positional argument is a UUID or non-numeric hex prefix (e.g. 82b9aa7b), treat it as a Headnode job_id
        if not explicit_job_id and run_id and not str(run_id).isdigit():
            explicit_job_id = run_id
            run_id = None

        # In --local mode without explicit job_id, resolve from local state file or active Headnode jobs
        if args.local and not explicit_job_id:
            local_state = read_run_state()
            if local_state and local_state.get("is_local") and local_state.get("job_id"):
                explicit_job_id = local_state.get("job_id")
            elif headnode_url:
                repo = get_repo_full_name()
                local_user = get_local_username()
                active_local = _find_active_local_jobs(headnode_url, repo=repo, username=local_user, cluster_token=cluster_token, timeout=5)
                if active_local:
                    explicit_job_id = active_local[0].get("job_id")
            if not explicit_job_id:
                print("❌ No active local job found to cancel. Specify --job-id <id> or inspect with 'cluster-run --local jobs'.", file=sys.stderr)
                sys.exit(1)

        if explicit_job_id:
            if not headnode_url:
                print("❌ Error: HEADNODE_URL could not be discovered. Set HEADNODE_URL or configure .env.", file=sys.stderr)
                sys.exit(1)
            resolved_jid = resolve_headnode_job_id(headnode_url, explicit_job_id, cluster_token=cluster_token)
            print(f"🔌 Stopping job {resolved_jid[:12]}... on cluster headnode ({headnode_url})...")
            stopped = _headnode_stop_job(resolved_jid, headnode_url, cluster_token)
            if not args.local and run_id and str(run_id).isdigit():
                print(f"🛑 Cancelling GHA run {run_id}...")
                subprocess.run(["gh", "run", "cancel", str(run_id)])
            if not stopped:
                sys.exit(1)
            clear_run_state()
            return

        check_gh_auth()
        user = get_current_user()
        repo = get_repo_full_name()
        draft_branch = f"cluster-draft/{user}"
        target_branch = args.branch

        if not run_id:
            # 1. Prefer active GHA runs across ALL trigger tags (cluster-run, cluster-run-skip-code, etc.)
            active_runs = _find_active_gha_runs(username=user)
            if active_runs:
                run_id = str(active_runs[0].get("databaseId"))
                if not target_branch:
                    target_branch = _resolve_branch_for_run(active_runs[0], user)
            else:
                # 2. Fallback to persisted local state file if present
                local_state = read_run_state()
                if local_state and local_state.get("run_id"):
                    run_id = str(local_state.get("run_id"))
                    if not target_branch:
                        target_branch = local_state.get("branch")

            if not run_id:
                print("ℹ️  No active Cluster-CI run found to cancel. Use 'cluster-run jobs' to inspect runs or pass a run_id / --job-id.", file=sys.stderr)
                sys.exit(1)

        if not target_branch:
            try:
                br_res = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True)
                if br_res.returncode == 0 and br_res.stdout.strip() and br_res.stdout.strip() != "HEAD":
                    target_branch = br_res.stdout.strip()
            except Exception:
                pass
            target_branch = target_branch or draft_branch

        _cancel_gha_run_clean(
            run_id,
            branch=target_branch,
            headnode_url=headnode_url,
            cluster_token=cluster_token,
            repo=repo,
            user=user,
        )
        print(f"ℹ️  Branch origin/{target_branch} preserved (results accessible via dashboard).")

    elif args.command in ("attach", "resume"):
        # Case 1: Explicit Headnode job_id (UUID/prefix) or --local mode
        if args.local or has_explicit_headnode_job:
            headnode_url = discover_headnode_url()
            if not headnode_url:
                print("❌ Error: HEADNODE_URL could not be discovered. Please set HEADNODE_URL environment variable or configure .env.", file=sys.stderr)
                sys.exit(1)
            cluster_token = discover_cluster_token()
            job_id = args.job_id or (args.run_id if (args.run_id and not str(args.run_id).isdigit()) else None)
            if not job_id:
                local_state = read_run_state()
                if local_state and local_state.get("is_local") and local_state.get("job_id"):
                    job_id = local_state.get("job_id")
                else:
                    repo = get_repo_full_name()
                    local_user = get_local_username()
                    active_local = _find_active_local_jobs(headnode_url, repo=repo, username=local_user, cluster_token=cluster_token, timeout=5)
                    if active_local:
                        job_id = active_local[0].get("job_id")
            if not job_id:
                print("❌ No active local job found to attach to. Inspect with 'cluster-run --local jobs' or pass <job_id>.", file=sys.stderr)
                sys.exit(1)
            job_id = resolve_headnode_job_id(headnode_url, job_id, cluster_token=cluster_token)
            ret_code = _attach_local_job(job_id, headnode_url, cluster_token)
            if ret_code != 0:
                sys.exit(ret_code)
            return

        # Case 2: GitOps / multi-PC attach outside VPN (via ppng.io live relay!)
        check_gh_auth()
        user = get_current_user()
        selected_run = None

        if args.run_id and str(args.run_id).isdigit():
            res = subprocess.run(
                ["gh", "run", "view", str(args.run_id), "--json", "databaseId,status,conclusion,headSha,headBranch,displayTitle,createdAt,url"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            )
            if res.returncode != 0:
                print(f"❌ Could not inspect run {args.run_id}: {(res.stderr or res.stdout).strip()}", file=sys.stderr)
                sys.exit(1)
            selected_run = json.loads(res.stdout)
        else:
            active_runs = _find_active_gha_runs(username=user)
            if not active_runs:
                # Check if a local resilient run already finished while we were away
                local_state = read_run_state()
                if local_state and local_state.get("resilient") and local_state.get("run_id"):
                    print(f"ℹ️  Previous resilient run {local_state['run_id']} is no longer active; syncing any completed results...")
                    fetch_cluster_results(local_state.get("branch") or f"cluster-draft/{user}", local_state.get("commit_sha"))
                    clear_run_state()
                    return
                print("ℹ️  No active Cluster-CI run found for this repository. Use 'cluster-run jobs' to inspect recent runs.")
                return

            if len(active_runs) == 1 or not sys.stdin.isatty():
                selected_run = active_runs[0]
            else:
                print("\n📋 Multiple active Cluster-CI runs found:")
                for idx, r in enumerate(active_runs, 1):
                    badge = _format_status_badge(r.get("status"))
                    tag = _classify_gha_run_mode(r, read_run_state())
                    print(f"  {idx}. {badge:<15} {r.get('databaseId')} {tag:<12} {r.get('displayTitle', '')}")
                try:
                    raw_pick = input("Select run to attach [1] (default: 1): ").strip() or "1"
                    pick_idx = int(raw_pick)
                    selected_run = active_runs[pick_idx - 1]
                except Exception:
                    selected_run = active_runs[0]

        ret_code = _attach_gha_run(selected_run, default_user=user, branch_override=args.branch)
        if ret_code != 0:
            sys.exit(ret_code)

    else:
        # Submit run
        skip_code = getattr(args, "skip_code_invalidation", False)
        priority = getattr(args, "priority", None)
        resilient = getattr(args, "resilient", False)
        if args.local:
            try:
                local_run(skip_code=skip_code, priority=priority, resilient=resilient)
            finally:
                cleanup()
        else:
            try:
                shadow_run(skip_code=skip_code, priority=priority, resilient=resilient)
            finally:
                cleanup()

if __name__ == "__main__":
    main()
