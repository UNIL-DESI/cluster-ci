#!/usr/bin/env python3
"""Multi-client live log relay over ppng.io for Cluster-CI GHA delegation mode.

Architecture:
- Reads the delegation log file written by submit_job.py (never mutates it).
- Runs two concurrent loops over standard HTTPS (no VPN required on clients):
  1. Legacy/primary channel: POST <base>/cluster-ci-log-<channel_id>
     Streams the log file + live tail + `♥` heartbeats. Automatically loops on
     client disconnect so another client can reconnect immediately.
  2. Multi-PC control channel: GET <base>/cluster-ci-ctl-<channel_id>
     Accepts lightweight JSON session requests `{"session": "<sid>", "offset": <bytes>}`
     from any number of PCs (up to --max-sessions concurrently) and immediately spawns
     a dedicated `POST <base>/cluster-ci-log-<channel_id>-<sid>` streaming from `offset`
     with offset-tagged heartbeats (`♥ <byte_offset>`).

NEVER used in --local mode (enforced by run_research_pipeline.sh).
Pure Python standard library — zero external dependencies.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Set

DEFAULT_RELAY_BASE_URL = os.environ.get("CLUSTER_CI_PPNG_URL", "https://ppng.io").rstrip("/")
DEFAULT_HEARTBEAT_INTERVAL = 10.0
DEFAULT_MAX_SESSIONS = 8
DEFAULT_MAX_INITIAL_BYTES = 512 * 1024
LARGE_LOG_THRESHOLD_BYTES = 2 * 1024 * 1024
HEADER_PRESERVE_BYTES = 4096
POLL_INTERVAL_SECONDS = 0.15
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
CHANNEL_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{4,128}$")


class ProcessRegistry:
    """Thread-safe tracker for spawned curl subprocesses so shutdown never leaks zombies."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: Set[subprocess.Popen] = set()
        self._ctl_proc: subprocess.Popen | None = None

    def register(self, proc: subprocess.Popen, is_control: bool = False) -> None:
        with self._lock:
            self._procs.add(proc)
            if is_control:
                self._ctl_proc = proc

    def unregister(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.discard(proc)
            if self._ctl_proc is proc:
                self._ctl_proc = None

    def terminate_control(self) -> None:
        with self._lock:
            proc = self._ctl_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def terminate_all(self) -> None:
        with self._lock:
            procs = list(self._procs)
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        deadline = time.monotonic() + 1.0
        for proc in procs:
            if proc.poll() is None:
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    proc.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass


def _write_all(pipe, data: bytes) -> bool:
    """Write bytes to curl stdin and flush. Returns False if peer disconnected."""
    if not data:
        return True
    try:
        pipe.write(data)
        pipe.flush()
        return True
    except (BrokenPipeError, OSError, ValueError):
        return False


def _stream_file_to_url(
    log_file: str,
    url: str,
    offset: int,
    include_offset: bool,
    heartbeat_interval: float,
    max_initial_bytes: int,
    stop_event: threading.Event,
    registry: ProcessRegistry,
) -> None:
    """Stream log_file starting from offset to a single ppng.io POST URL until disconnect or shutdown."""
    proc = subprocess.Popen(
        [
            "curl",
            "-s",
            "-N",
            "-X",
            "POST",
            "-H",
            "Content-Type: text/plain",
            "-T",
            "-",
            "--connect-timeout",
            "10",
            "--keepalive-time",
            "10",
            url,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )
    registry.register(proc)

    try:
        assert proc.stdin is not None
        while not os.path.exists(log_file):
            if stop_event.is_set() or proc.poll() is not None:
                return
            stop_event.wait(0.1)

        with open(log_file, "rb") as f:
            file_size = os.fstat(f.fileno()).st_size
            at_line_boundary = True

            if offset > 0:
                pos = min(offset, file_size)
                f.seek(pos)
            elif file_size <= LARGE_LOG_THRESHOLD_BYTES:
                pos = 0
                f.seek(0)
            else:
                # Preserve initial header (contains Job ID & submission info), then jump to recent tail.
                header = f.read(HEADER_PRESERVE_BYTES)
                last_nl = header.rfind(b"\n")
                if last_nl != -1:
                    header = header[: last_nl + 1]
                if not _write_all(proc.stdin, header):
                    return
                tail_start = max(len(header), file_size - max_initial_bytes)
                skipped_mb = max(0.0, (tail_start - len(header)) / (1024 * 1024))
                notice = (
                    f"\n... [stream resumed: skipped {skipped_mb:.1f} MB of earlier logs; "
                    f"showing latest {max_initial_bytes // 1024} KB + live output] ...\n"
                ).encode("utf-8")
                if not _write_all(proc.stdin, notice):
                    return
                f.seek(tail_start)
                if tail_start > 0:
                    # Align to the next full line so we don't emit a broken UTF-8 fragment.
                    f.readline()
                pos = f.tell()

            last_send = time.monotonic()
            sent_initial_offset = False

            while True:
                chunk = f.read(16384)
                if chunk:
                    if not _write_all(proc.stdin, chunk):
                        return
                    pos += len(chunk)
                    at_line_boundary = chunk.endswith(b"\n") or chunk.endswith(b"\r")
                    last_send = time.monotonic()
                    continue

                # Reached current EOF: emit an immediate offset anchor once for v2 sessions.
                if include_offset and not sent_initial_offset and pos > 0:
                    prefix = b"" if at_line_boundary else b"\n"
                    if not _write_all(proc.stdin, prefix + f"♥ {pos}\n".encode("utf-8")):
                        return
                    sent_initial_offset = True
                    at_line_boundary = True
                    last_send = time.monotonic()

                if stop_event.is_set():
                    # All bytes written before shutdown have now been drained to the client.
                    return

                if proc.poll() is not None:
                    # Client disconnected (ppng.io closed the paired POST).
                    return

                now = time.monotonic()
                if now - last_send >= heartbeat_interval:
                    prefix = b"" if at_line_boundary else b"\n"
                    hb_line = f"♥ {pos}\n" if include_offset else "♥\n"
                    if not _write_all(proc.stdin, prefix + hb_line.encode("utf-8")):
                        return
                    at_line_boundary = True
                    last_send = now

                stop_event.wait(POLL_INTERVAL_SECONDS)
    finally:
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc.poll() is None:
            if stop_event.is_set():
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
            else:
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
        registry.unregister(proc)


def _legacy_loop(
    log_file: str,
    channel_id: str,
    relay_base_url: str,
    heartbeat_interval: float,
    max_initial_bytes: int,
    stop_event: threading.Event,
    registry: ProcessRegistry,
) -> None:
    """Maintain the backward-compatible primary stream, restarting cleanly after disconnects."""
    url = f"{relay_base_url}/cluster-ci-log-{channel_id}"
    while not stop_event.is_set():
        _stream_file_to_url(
            log_file=log_file,
            url=url,
            offset=0,
            include_offset=False,
            heartbeat_interval=heartbeat_interval,
            max_initial_bytes=max_initial_bytes,
            stop_event=stop_event,
            registry=registry,
        )
        if not stop_event.is_set():
            stop_event.wait(0.5)


def _control_loop(
    log_file: str,
    channel_id: str,
    relay_base_url: str,
    heartbeat_interval: float,
    max_sessions: int,
    max_initial_bytes: int,
    stop_event: threading.Event,
    registry: ProcessRegistry,
    session_threads: list[threading.Thread],
    sessions_lock: threading.Lock,
) -> None:
    """Listen on the ppng.io control channel and spawn dedicated per-client session streams."""
    ctl_url = f"{relay_base_url}/cluster-ci-ctl-{channel_id}"
    while not stop_event.is_set():
        proc = subprocess.Popen(
            [
                "curl",
                "-s",
                "--max-time",
                "60",
                "--connect-timeout",
                "10",
                ctl_url,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        registry.register(proc, is_control=True)
        try:
            out, _ = proc.communicate()
        finally:
            registry.unregister(proc)

        if stop_event.is_set():
            break

        body = (out or b"").decode("utf-8", errors="replace").strip()
        if not body:
            # curl exit 28 = normal 60s idle poll timeout; sleep briefly on other transient errors.
            if proc.returncode != 28:
                stop_event.wait(1.0)
            continue

        try:
            req = json.loads(body)
        except json.JSONDecodeError:
            continue

        if not isinstance(req, dict):
            continue

        sid = str(req.get("session") or "").strip()
        if not SESSION_ID_RE.match(sid):
            continue

        try:
            offset = max(0, int(req.get("offset", 0)))
        except (TypeError, ValueError):
            offset = 0

        with sessions_lock:
            session_threads[:] = [t for t in session_threads if t.is_alive()]
            if len(session_threads) >= max_sessions:
                continue
            session_url = f"{relay_base_url}/cluster-ci-log-{channel_id}-{sid}"
            t = threading.Thread(
                target=_stream_file_to_url,
                args=(
                    log_file,
                    session_url,
                    offset,
                    True,
                    heartbeat_interval,
                    max_initial_bytes,
                    stop_event,
                    registry,
                ),
                daemon=True,
                name=f"ppng-session-{sid[:8]}",
            )
            session_threads.append(t)
            t.start()


def main() -> int:
    parser = argparse.ArgumentParser(description="Cluster-CI multi-PC ppng.io log stream relay")
    parser.add_argument("--log-file", required=True, help="Path to the delegation log file to stream")
    parser.add_argument("--channel-id", required=True, help="Unique channel identifier (CALLER_COMMIT_SHA)")
    parser.add_argument("--relay-base-url", default=DEFAULT_RELAY_BASE_URL, help="Piping Server base URL")
    parser.add_argument("--heartbeat-interval", type=float, default=DEFAULT_HEARTBEAT_INTERVAL)
    parser.add_argument("--max-sessions", type=int, default=DEFAULT_MAX_SESSIONS)
    parser.add_argument("--max-initial-bytes", type=int, default=DEFAULT_MAX_INITIAL_BYTES)
    args = parser.parse_args()

    if not CHANNEL_ID_RE.match(args.channel_id):
        print(f"Error: invalid channel-id: {args.channel_id!r}", file=sys.stderr)
        return 2
    if args.heartbeat_interval <= 0:
        print("Error: --heartbeat-interval must be positive", file=sys.stderr)
        return 2
    if args.max_sessions <= 0:
        print("Error: --max-sessions must be positive", file=sys.stderr)
        return 2

    relay_base_url = args.relay_base_url.rstrip("/")
    stop_event = threading.Event()
    registry = ProcessRegistry()
    session_threads: list[threading.Thread] = []
    sessions_lock = threading.Lock()

    def _handle_stop(signum, frame):
        stop_event.set()
        registry.terminate_control()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    t_legacy = threading.Thread(
        target=_legacy_loop,
        args=(
            args.log_file,
            args.channel_id,
            relay_base_url,
            args.heartbeat_interval,
            args.max_initial_bytes,
            stop_event,
            registry,
        ),
        daemon=True,
        name="ppng-legacy",
    )
    t_ctl = threading.Thread(
        target=_control_loop,
        args=(
            args.log_file,
            args.channel_id,
            relay_base_url,
            args.heartbeat_interval,
            args.max_sessions,
            args.max_initial_bytes,
            stop_event,
            registry,
            session_threads,
            sessions_lock,
        ),
        daemon=True,
        name="ppng-control",
    )

    t_legacy.start()
    t_ctl.start()

    while not stop_event.is_set():
        stop_event.wait(0.5)

    # Give connected session streams up to 2.5s to flush remaining log bytes cleanly.
    drain_deadline = time.monotonic() + 2.5
    with sessions_lock:
        active_sessions = list(session_threads)
    for t in active_sessions:
        remaining = max(0.0, drain_deadline - time.monotonic())
        t.join(timeout=remaining)

    # Terminate any unpaired/idle curl processes (such as an unused legacy POST).
    registry.terminate_all()
    t_ctl.join(timeout=1.0)
    t_legacy.join(timeout=1.0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
