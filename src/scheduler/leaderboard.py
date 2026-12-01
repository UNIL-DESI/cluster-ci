"""Live leaderboard analytics computed from SQLite jobs/job_nodes and Git history.

All statistics are computed dynamically from real database rows and Git commits.
No hardcoded user metrics, fake fallback records, or confidential local paths are emitted.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
from collections import Counter, defaultdict
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple


PRIORITY_ORDER: Tuple[str, ...] = ("extra_low", "low", "normal", "high")
PRIORITY_WEIGHTS: Dict[str, float] = {
    "extra_low": 0.0,
    "low": 1.0,
    "normal": 2.0,
    "high": 3.0,
}

_SYNTHETIC_TEST_USER_RE = re.compile(
    r"^(?:alice|bob|ci-test.*|test_.*|job_[a-z]_.*|nominal_.*|recette_.*|gpu_user_\d+|label-smoke-user)$",
    re.IGNORECASE,
)

_BOT_IDENTITY_RE = re.compile(
    r"(?:\[bot\]|cluster-ci-bot|^cluster-ci$|bot@cluster-ci\.io|cluster-ci@cluster\.local|github-actions|dependabot|renovate)",
    re.IGNORECASE,
)

_GITHUB_NOREPLY_RE = re.compile(
    r"^(?:\d+\+)?([^@]+)@users\.noreply\.github\.com$",
    re.IGNORECASE,
)

_WEEKDAY_LABELS: Tuple[str, ...] = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def is_synthetic_test_user(username: Optional[str]) -> bool:
    """Return True if a username belongs to automated CI/E2E test fixtures."""
    if not username:
        return False
    return bool(_SYNTHETIC_TEST_USER_RE.match(username.strip()))


def normalize_priority(raw: Optional[str]) -> str:
    """Normalize a scheduling_priority value into one of the 4 canonical levels."""
    val = (raw or "normal").strip().lower()
    if val in PRIORITY_WEIGHTS:
        return val
    return "normal"


def _parse_ts(raw: Optional[str]) -> Optional[dt.datetime]:
    """Parse SQLite UTC timestamp strings cleanly."""
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    text = text.replace("T", " ").rstrip("Z")
    if "." in text:
        text = text.split(".", 1)[0]
    try:
        return dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def build_user_normalizer(
    raw_usernames: Iterable[Optional[str]],
) -> Callable[[Optional[str]], Optional[str]]:
    """Build a dynamic username normalizer from observed database usernames.

    - Empty / 'unknown' values normalize to None.
    - Case-insensitive variants consolidate under the most frequent exact casing.
    - Hyphenated local experiment labels (e.g. '<user>-training-...') dynamically roll up
      under '<user>' whenever '<user>' also exists as a standalone single-token username.
    """
    counts: Counter[str] = Counter()
    casing_votes: Dict[str, Counter[str]] = defaultdict(Counter)

    for raw in raw_usernames:
        if not raw:
            continue
        cleaned = str(raw).strip()
        if not cleaned or cleaned.lower() == "unknown":
            continue
        low = cleaned.lower()
        counts[low] += 1
        casing_votes[low][cleaned] += 1

    canonical_case: Dict[str, str] = {
        low: votes.most_common(1)[0][0]
        for low, votes in casing_votes.items()
    }

    # Standalone single-token usernames act as dynamic prefixes for '<user>-<experiment>' labels.
    standalone_bases = {low for low in counts if "-" not in low and len(low) >= 3}

    def _normalize(raw: Optional[str]) -> Optional[str]:
        if not raw:
            return None
        cleaned = str(raw).strip()
        if not cleaned or cleaned.lower() == "unknown":
            return None
        low = cleaned.lower()
        if "-" in low:
            prefix = low.split("-", 1)[0]
            if prefix in standalone_bases:
                return canonical_case[prefix]
        return canonical_case.get(low, cleaned)

    return _normalize


def _is_bot_author(name: str, email: str) -> bool:
    return bool(_BOT_IDENTITY_RE.search(name or "") or _BOT_IDENTITY_RE.search(email or ""))


def compute_git_contributors(
    repo_dir: str,
    include_bots: bool = False,
) -> Dict[str, Any]:
    """Compute live code contributors from the repository Git history.

    Uses a dynamic Union-Find over (name, email, github-noreply-login) tokens to merge
    duplicate Git identities belonging to the same person without hardcoding names.
    """
    git_dir = os.path.join(repo_dir, ".git")
    if not os.path.exists(git_dir):
        return {
            "available": False,
            "total_commits": 0,
            "bot_commits": 0,
            "contributors": [],
        }

    res = subprocess.run(
        ["git", "-C", repo_dir, "log", "HEAD", "--format=%an\x1f%ae\x1f%ai"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git log failed ({res.returncode}): {res.stderr.strip()}")

    records: List[Tuple[str, str, str, bool]] = []
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\x1f")
        if len(parts) < 3:
            continue
        name = parts[0].strip()
        email = parts[1].strip()
        iso_date = parts[2].strip()[:10]
        if not name and not email:
            continue
        records.append((name or email, email.lower(), iso_date, _is_bot_author(name, email)))

    if not records:
        return {
            "available": True,
            "total_commits": 0,
            "bot_commits": 0,
            "contributors": [],
        }

    # Union-Find over normalized author identity tokens
    parent: Dict[str, str] = {}

    def find(x: str) -> str:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    def author_tokens(name: str, email: str) -> List[str]:
        tokens: List[str] = []
        n_low = " ".join(name.lower().split())
        if n_low:
            tokens.append(f"name:{n_low}")
            # Single-token handle (e.g. 'hjamet', 'JohannesDav') links to noreply GitHub login
            if " " not in n_low and not _BOT_IDENTITY_RE.search(n_low):
                tokens.append(f"gh:{n_low}")
        if email:
            tokens.append(f"email:{email}")
            m = _GITHUB_NOREPLY_RE.match(email)
            if m:
                tokens.append(f"gh:{m.group(1).lower()}")
        return tokens

    record_primary_key: List[str] = []
    for name, email, _, _ in records:
        toks = author_tokens(name, email)
        first = toks[0]
        parent.setdefault(first, first)
        for t in toks[1:]:
            parent.setdefault(t, t)
            union(first, t)
        record_primary_key.append(first)

    grouped: Dict[str, Dict[str, Any]] = {}
    for (name, email, iso_date, is_bot), pkey in zip(records, record_primary_key):
        root = find(pkey)
        entry = grouped.get(root)
        if entry is None:
            entry = {
                "commits": 0,
                "name_counts": Counter(),
                "aliases": set(),
                "first_commit": iso_date,
                "last_commit": iso_date,
                "is_bot": is_bot,
            }
            grouped[root] = entry
        entry["commits"] += 1
        entry["name_counts"][name] += 1
        entry["aliases"].add(f"{name} <{email}>")
        if iso_date and iso_date < entry["first_commit"]:
            entry["first_commit"] = iso_date
        if iso_date and iso_date > entry["last_commit"]:
            entry["last_commit"] = iso_date
        entry["is_bot"] = entry["is_bot"] and is_bot

    bot_commits = sum(g["commits"] for g in grouped.values() if g["is_bot"])

    contributors_raw: List[Dict[str, Any]] = []
    for g in grouped.values():
        if g["is_bot"] and not include_bots:
            continue
        # Prefer human full names (containing a space) over bare handles, then most frequent
        def _display_rank(item: Tuple[str, int]) -> Tuple[int, int, int]:
            nm, cnt = item
            has_space = 1 if " " in nm else 0
            return (has_space, cnt, len(nm))

        display_name = max(g["name_counts"].items(), key=_display_rank)[0]
        contributors_raw.append(
            {
                "name": display_name,
                "commits": g["commits"],
                "aliases_count": len(g["aliases"]),
                "first_commit": g["first_commit"],
                "last_commit": g["last_commit"],
                "is_bot": g["is_bot"],
            }
        )

    contributors_raw.sort(key=lambda c: (-c["commits"], c["name"].lower()))
    total_visible = sum(c["commits"] for c in contributors_raw)
    for c in contributors_raw:
        c["share_pct"] = round((c["commits"] / total_visible) * 100.0, 1) if total_visible > 0 else 0.0

    return {
        "available": True,
        "total_commits": total_visible,
        "bot_commits": bot_commits,
        "contributors": contributors_raw,
    }


def _priority_profile_label(avg_score: Optional[float]) -> str:
    if avg_score is None:
        return "N/A"
    if avg_score >= 2.45:
        return "High-driven"
    if avg_score >= 2.05:
        return "Priority booster"
    if avg_score >= 1.95:
        return "Balanced (normal)"
    if avg_score >= 1.4:
        return "Good citizen"
    return "Zen background"


def compute_leaderboard(
    conn: Any,
    repo_dir: str,
    include_tests: bool = False,
    include_bots: bool = False,
) -> Dict[str, Any]:
    """Compute all live leaderboard metrics from SQLite and Git."""
    cursor = conn.cursor()
    now_utc = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)

    # Fetch all compute jobs (excluding maintenance jobs)
    cursor.execute(
        """
        SELECT job_id, username, status, scheduling_priority,
               created_at, started_at, finished_at,
               exit_code, failure_reason, is_local,
               COALESCE(preempt_count, 0) AS preempt_count
        FROM jobs
        WHERE COALESCE(is_maintenance, 0) = 0
          AND COALESCE(job_type, 'compute') = 'compute'
        """
    )
    job_rows = [dict(r) for r in cursor.fetchall()]

    # Fetch all stage nodes belonging to compute jobs
    cursor.execute(
        """
        SELECT n.job_id, n.node_name, n.status, n.duration_s,
               n.scheduling_priority, COALESCE(n.preempt_count, 0) AS preempt_count,
               j.username
        FROM job_nodes n
        JOIN jobs j ON j.job_id = n.job_id
        WHERE COALESCE(j.is_maintenance, 0) = 0
          AND COALESCE(j.job_type, 'compute') = 'compute'
        """
    )
    node_rows = [dict(r) for r in cursor.fetchall()]

    normalizer = build_user_normalizer(r.get("username") for r in job_rows)

    users: Dict[str, Dict[str, Any]] = {}
    user_raw_aliases: Dict[str, set] = defaultdict(set)

    def _ensure_user(uname: str) -> Dict[str, Any]:
        u = users.get(uname)
        if u is None:
            u = {
                "username": uname,
                "alias_count": 1,
                "wall_hours": 0.0,
                "stage_hours": 0.0,
                "total_jobs": 0,
                "completed_jobs": 0,
                "failed_jobs": 0,
                "cancelled_jobs": 0,
                "running_jobs": 0,
                "total_stages": 0,
                "done_stages": 0,
                "failed_stages": 0,
                "skipped_stages": 0,
                "oom_kills": 0,
                "preempt_count": 0,
                "local_jobs": 0,
                "gitops_jobs": 0,
                "max_single_job_hours": 0.0,
                "priorities": {p: 0 for p in PRIORITY_ORDER},
                "stage_priorities": {p: 0 for p in PRIORITY_ORDER},
                "is_test_account": is_synthetic_test_user(uname),
            }
            users[uname] = u
        return u

    monthly_map: Dict[str, Dict[str, Any]] = {}
    weekday_map: Dict[int, Dict[str, Any]] = {
        i: {"day_index": i, "label": _WEEKDAY_LABELS[i], "jobs": 0, "wall_hours": 0.0}
        for i in range(7)
    }
    hourly_map: Dict[int, Dict[str, Any]] = {
        h: {"hour": h, "label": f"{h:02d}h", "jobs": 0}
        for h in range(24)
    }

    cluster_job_priorities: Dict[str, int] = {p: 0 for p in PRIORITY_ORDER}
    cluster_stage_priorities: Dict[str, int] = {p: 0 for p in PRIORITY_ORDER}

    anonymous_jobs = 0
    excluded_test_jobs = 0
    total_jobs_counted = 0
    total_wall_hours = 0.0
    total_preemptions = 0
    min_dt: Optional[dt.datetime] = None
    max_dt: Optional[dt.datetime] = None

    for row in job_rows:
        raw_user = row.get("username")
        norm_user = normalizer(raw_user)

        if norm_user is not None and is_synthetic_test_user(norm_user) and not include_tests:
            excluded_test_jobs += 1
            continue

        created_dt = _parse_ts(row.get("created_at"))
        started_dt = _parse_ts(row.get("started_at"))
        finished_dt = _parse_ts(row.get("finished_at"))
        status = (row.get("status") or "").strip().lower()
        prio = normalize_priority(row.get("scheduling_priority"))
        preempts = int(row.get("preempt_count") or 0)

        duration_h = 0.0
        if started_dt is not None:
            end_dt = finished_dt if finished_dt is not None else (now_utc if status == "running" else None)
            if end_dt is not None:
                delta_s = (end_dt - started_dt).total_seconds()
                if delta_s > 0:
                    duration_h = delta_s / 3600.0

        total_jobs_counted += 1
        total_wall_hours += duration_h
        total_preemptions += preempts
        cluster_job_priorities[prio] += 1

        if created_dt is not None:
            if min_dt is None or created_dt < min_dt:
                min_dt = created_dt
            if max_dt is None or created_dt > max_dt:
                max_dt = created_dt

            ym = created_dt.strftime("%Y-%m")
            m_entry = monthly_map.get(ym)
            if m_entry is None:
                m_entry = {
                    "month": ym,
                    "label": created_dt.strftime("%b %Y"),
                    "jobs": 0,
                    "wall_hours": 0.0,
                    "completed_jobs": 0,
                    "failed_jobs": 0,
                }
                monthly_map[ym] = m_entry
            m_entry["jobs"] += 1
            m_entry["wall_hours"] += duration_h
            if status == "completed":
                m_entry["completed_jobs"] += 1
            elif status == "failed":
                m_entry["failed_jobs"] += 1

            wd = created_dt.weekday()  # 0=Mon .. 6=Sun
            weekday_map[wd]["jobs"] += 1
            weekday_map[wd]["wall_hours"] += duration_h
            hourly_map[created_dt.hour]["jobs"] += 1

        if norm_user is None:
            anonymous_jobs += 1
            continue

        u = _ensure_user(norm_user)
        if raw_user:
            user_raw_aliases[norm_user].add(str(raw_user).strip())
        u["total_jobs"] += 1
        u["wall_hours"] += duration_h
        if duration_h > u["max_single_job_hours"]:
            u["max_single_job_hours"] = duration_h
        if status == "completed":
            u["completed_jobs"] += 1
        elif status == "failed":
            u["failed_jobs"] += 1
        elif status in ("cancelled", "stopped"):
            u["cancelled_jobs"] += 1
        elif status in ("running", "assigned", "pending"):
            u["running_jobs"] += 1

        if row.get("failure_reason") == "OOMKilled" or row.get("exit_code") == 137:
            u["oom_kills"] += 1

        u["preempt_count"] += preempts
        if row.get("is_local"):
            u["local_jobs"] += 1
        else:
            u["gitops_jobs"] += 1
        u["priorities"][prio] += 1

    total_stages_counted = 0
    for nrow in node_rows:
        norm_user = normalizer(nrow.get("username"))
        if norm_user is not None and is_synthetic_test_user(norm_user) and not include_tests:
            continue

        total_stages_counted += 1
        n_prio = normalize_priority(nrow.get("scheduling_priority"))
        cluster_stage_priorities[n_prio] += 1
        n_preempts = int(nrow.get("preempt_count") or 0)
        total_preemptions += n_preempts

        if norm_user is None:
            continue

        u = _ensure_user(norm_user)
        u["total_stages"] += 1
        u["stage_priorities"][n_prio] += 1
        u["preempt_count"] += n_preempts
        n_status = (nrow.get("status") or "").strip().lower()
        if n_status == "done":
            u["done_stages"] += 1
        elif n_status == "failed":
            u["failed_stages"] += 1
        elif n_status == "skipped":
            u["skipped_stages"] += 1
        dur_s = nrow.get("duration_s")
        if dur_s is not None and float(dur_s) > 0:
            u["stage_hours"] += float(dur_s) / 3600.0

    researchers: List[Dict[str, Any]] = []
    for uname, u in users.items():
        u["alias_count"] = max(1, len(user_raw_aliases.get(uname, {uname})))
        u["wall_hours"] = round(u["wall_hours"], 2)
        u["stage_hours"] = round(u["stage_hours"], 2)
        u["max_single_job_hours"] = round(u["max_single_job_hours"], 2)

        terminal_jobs = u["completed_jobs"] + u["failed_jobs"]
        u["job_failure_rate_pct"] = (
            round((u["failed_jobs"] / terminal_jobs) * 100.0, 1) if terminal_jobs > 0 else 0.0
        )
        u["job_success_rate_pct"] = (
            round((u["completed_jobs"] / terminal_jobs) * 100.0, 1) if terminal_jobs > 0 else 0.0
        )

        terminal_stages = u["done_stages"] + u["failed_stages"]
        u["stage_failure_rate_pct"] = (
            round((u["failed_stages"] / terminal_stages) * 100.0, 1) if terminal_stages > 0 else 0.0
        )

        if u["total_jobs"] > 0:
            weighted = sum(u["priorities"][p] * PRIORITY_WEIGHTS[p] for p in PRIORITY_ORDER)
            u["avg_priority_score"] = round(weighted / u["total_jobs"], 2)
        else:
            u["avg_priority_score"] = None
        u["avg_priority_label"] = _priority_profile_label(u["avg_priority_score"])

        if u["total_stages"] > 0:
            s_weighted = sum(u["stage_priorities"][p] * PRIORITY_WEIGHTS[p] for p in PRIORITY_ORDER)
            u["stage_avg_priority_score"] = round(s_weighted / u["total_stages"], 2)
        else:
            u["stage_avg_priority_score"] = None

        researchers.append(u)

    researchers.sort(key=lambda r: (-r["wall_hours"], -r["total_jobs"], r["username"].lower()))

    def _top_podium(metric_key: str) -> List[Dict[str, Any]]:
        ranked = sorted(
            [r for r in researchers if r[metric_key] > 0],
            key=lambda r: (-r[metric_key], -r["wall_hours"], r["username"].lower()),
        )[:3]
        return [
            {
                "rank": idx + 1,
                "username": r["username"],
                "value": r[metric_key],
                "wall_hours": r["wall_hours"],
                "total_jobs": r["total_jobs"],
                "total_stages": r["total_stages"],
                "alias_count": r["alias_count"],
                "job_success_rate_pct": r["job_success_rate_pct"],
            }
            for idx, r in enumerate(ranked)
        ]

    podiums = {
        "hours": _top_podium("wall_hours"),
        "jobs": _top_podium("total_jobs"),
        "stages": _top_podium("total_stages"),
    }

    code_contributors = compute_git_contributors(repo_dir, include_bots=include_bots)

    # Dynamic fun awards (strictly derived from real non-zero metrics)
    fun_awards: List[Dict[str, Any]] = []
    if podiums["hours"]:
        top_h = podiums["hours"][0]
        fun_awards.append(
            {
                "id": "gpu_monarch",
                "icon": "👑",
                "title": "GPU Monarch",
                "winner": top_h["username"],
                "stat": f"{top_h['wall_hours']:,.1f} h",
                "subtitle": "Most cumulative compute hours",
                "accent": "warning",
            }
        )

    crashes_ranked = sorted(
        [r for r in researchers if r["failed_jobs"] > 0 or r["failed_stages"] > 0],
        key=lambda r: (-r["failed_jobs"], -r["failed_stages"], r["username"].lower()),
    )
    if crashes_ranked:
        top_crash = crashes_ranked[0]
        fun_awards.append(
            {
                "id": "crash_champion",
                "icon": "💥",
                "title": "Crash Test Champion",
                "winner": top_crash["username"],
                "stat": f"{top_crash['failed_jobs']:,} failed jobs",
                "subtitle": f"{top_crash['failed_stages']:,} failed stages · {top_crash['oom_kills']} OOMs",
                "accent": "danger",
            }
        )

    sniper_candidates = [
        r for r in researchers if (r["completed_jobs"] + r["failed_jobs"]) >= 10 and r["completed_jobs"] > 0
    ]
    if sniper_candidates:
        best_sniper = max(
            sniper_candidates,
            key=lambda r: (r["job_success_rate_pct"], r["completed_jobs"]),
        )
        fun_awards.append(
            {
                "id": "precision_sniper",
                "icon": "🎯",
                "title": "Precision Sniper",
                "winner": best_sniper["username"],
                "stat": f"{best_sniper['job_success_rate_pct']:.1f}% success",
                "subtitle": f"{best_sniper['completed_jobs']}/{best_sniper['completed_jobs'] + best_sniper['failed_jobs']} jobs succeeded",
                "accent": "success",
            }
        )

    prio_candidates = [r for r in researchers if r["total_jobs"] >= 5 and r["avg_priority_score"] is not None]
    if prio_candidates:
        good_citizen = min(
            prio_candidates,
            key=lambda r: (
                r["avg_priority_score"],
                -(r["priorities"]["extra_low"] + r["priorities"]["low"]),
                -r["total_jobs"],
            ),
        )
        low_total = good_citizen["priorities"]["low"] + good_citizen["priorities"]["extra_low"]
        fun_awards.append(
            {
                "id": "good_citizen",
                "icon": "😇",
                "title": "Cluster Good Citizen",
                "winner": good_citizen["username"],
                "stat": f"Avg {good_citizen['avg_priority_score']:.2f} / 3",
                "subtitle": f"{low_total} low / extra_low jobs",
                "accent": "info",
            }
        )

        deadline_warrior = max(
            prio_candidates,
            key=lambda r: (r["avg_priority_score"], r["priorities"]["high"], r["total_jobs"]),
        )
        if deadline_warrior["priorities"]["high"] > 0:
            fun_awards.append(
                {
                    "id": "deadline_warrior",
                    "icon": "🚨",
                    "title": "Deadline Warrior",
                    "winner": deadline_warrior["username"],
                    "stat": f"Avg {deadline_warrior['avg_priority_score']:.2f} / 3",
                    "subtitle": f"{deadline_warrior['priorities']['high']} high-priority jobs",
                    "accent": "primary",
                }
            )

    preempt_survivors = [r for r in researchers if r["preempt_count"] > 0]
    if preempt_survivors:
        top_surv = max(preempt_survivors, key=lambda r: (r["preempt_count"], r["wall_hours"]))
        fun_awards.append(
            {
                "id": "preemption_survivor",
                "icon": "🔄",
                "title": "Preemption Survivor",
                "winner": top_surv["username"],
                "stat": f"{top_surv['preempt_count']} preemptions",
                "subtitle": "Gracefully yielded & resumed",
                "accent": "info",
            }
        )

    if code_contributors["contributors"]:
        top_dev = code_contributors["contributors"][0]
        fun_awards.append(
            {
                "id": "code_architect",
                "icon": "💻",
                "title": "Code Architect",
                "winner": top_dev["name"],
                "stat": f"{top_dev['commits']:,} commits",
                "subtitle": f"{top_dev['share_pct']:.1f}% of cluster-ci history",
                "accent": "primary",
            }
        )

    monthly_series = [
        {
            **m,
            "wall_hours": round(m["wall_hours"], 1),
        }
        for _, m in sorted(monthly_map.items())
    ]
    weekday_series = [
        {
            **weekday_map[i],
            "wall_hours": round(weekday_map[i]["wall_hours"], 1),
        }
        for i in range(7)
    ]
    hourly_series = [hourly_map[h] for h in range(24)]

    by_researcher_prio = sorted(
        researchers,
        key=lambda r: (-r["total_jobs"], r["username"].lower()),
    )

    return {
        "summary": {
            "total_compute_hours": round(total_wall_hours, 1),
            "total_jobs": total_jobs_counted,
            "total_stages": total_stages_counted,
            "total_researchers": len(researchers),
            "total_commits": code_contributors["total_commits"],
            "total_preemptions": total_preemptions,
            "anonymous_jobs": anonymous_jobs,
            "excluded_test_jobs": excluded_test_jobs,
            "include_tests": include_tests,
            "include_bots": include_bots,
            "date_range": {
                "min": min_dt.strftime("%Y-%m-%d") if min_dt else None,
                "max": max_dt.strftime("%Y-%m-%d") if max_dt else None,
            },
            "generated_at": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        },
        "podiums": podiums,
        "fun_awards": fun_awards,
        "researchers": researchers,
        "hall_of_crashes": crashes_ranked,
        "code_contributors": code_contributors,
        "activity": {
            "monthly": monthly_series,
            "weekday": weekday_series,
            "hourly": hourly_series,
        },
        "priority_stats": {
            "order": list(PRIORITY_ORDER),
            "weights": PRIORITY_WEIGHTS,
            "cluster_job_totals": cluster_job_priorities,
            "cluster_stage_totals": cluster_stage_priorities,
            "by_researcher": [
                {
                    "username": r["username"],
                    "total_jobs": r["total_jobs"],
                    "priorities": r["priorities"],
                    "avg_priority_score": r["avg_priority_score"],
                    "avg_priority_label": r["avg_priority_label"],
                    "total_stages": r["total_stages"],
                    "stage_priorities": r["stage_priorities"],
                    "stage_avg_priority_score": r["stage_avg_priority_score"],
                }
                for r in by_researcher_prio
            ],
        },
    }
