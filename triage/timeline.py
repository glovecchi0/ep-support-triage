"""Build a single UTC timeline from Kubernetes objects and node logs.

Every entry: {"ts", "source", "object", "severity", "message"}.
Kept deterministic so the LLM receives facts, not guesses.
"""

from __future__ import annotations

import bisect
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from .bundle import Bundle, load_yaml
from .logparse import iso, iter_lines, parse_k8s_time

# Node-log patterns worth putting on the timeline. Everything else stays
# reachable through the grep tool.
NODE_LOG_PATTERNS: dict[str, list[tuple[str, str]]] = {
    "kernel": [
        (r"Out of memory|oom-kill|oom_reaper|invoked oom-killer", "error"),
        (r"I/O error|blk_update_request|Buffer I/O error|EXT4-fs error|XFS .*error", "error"),
        (r"blocked for more than [0-9]+ seconds|hung_task", "error"),
        (r"segfault|general protection|Kernel panic|BUG:|Oops", "error"),
        (r"NETDEV WATCHDOG|Link is Down|link down|bond.*(down|failover)", "warning"),
        (r"nvme.*(timeout|reset|error)|mce:|Machine check|EDAC .*error", "error"),
        (r"Linux version [0-9]", "info"),  # boot marker
        (r"session recovery timed out|iscsi.*(error|conn error)|detected conn error", "warning"),
    ],
    "kubelet": [
        (r"Node became not ready|NodeNotReady|PLEG is not healthy|eviction manager: (attempting|pods .* evicted)", "warning"),
    ],
    "rke2-server": [
        (r"etcd.*(leader changed|took too long|apply request took too long)|failed to reach etcd|mvcc: database space exceeded|certificate has expired|x509: certificate", "error"),
    ],
    "iscsid": [
        (r"Kernel reported iSCSI connection .* error|conn error|session recovery", "warning"),
    ],
}

# Literal, lowercase keywords: a fast `grep -F` prefilter for the patterns above
# (the precise regexes then run only on the matching lines).
NODE_LOG_KEYWORDS: dict[str, list[str]] = {
    "kernel": ["out of memory", "oom", "i/o error", "blk_update", "ext4-fs error", "xfs", "blocked for more",
               "hung_task", "segfault", "general protection", "panic", "bug:", "oops", "netdev watchdog",
               "link is down", "link down", "bond", "nvme", "mce:", "machine check", "edac", "linux version",
               "session recovery", "iscsi", "conn error"],
    "kubelet": ["not ready", "notready", "pleg", "eviction manager"],
    "rke2-server": ["etcd", "space exceeded", "certificate", "x509"],
    "iscsid": ["conn", "session recovery"],
}

MAX_PER_PATTERN_PER_NODE = 30

# Normal events that only add noise to the condensed timeline.
ROUTINE_REASONS = {
    "Pulled", "Pulling", "Created", "Started", "Scheduled", "AddedInterface", "SuccessfulCreate",
    "SuccessfulDelete", "ScalingReplicaSet", "Killing", "SuccessfulAttachVolume", "SuccessfulMountVolume",
    "LeaderElection", "Completed", "SawCompletedJob", "Syncing", "Create", "Delete",
}


def _event_entries(b: Bundle) -> list[dict]:
    out = []
    for rf in b.find_resource_files("events"):
        if rf.group_version != "v1":  # events.k8s.io duplicates core events
            continue
        for ev in (load_yaml(rf.path) or {}).get("items") or []:
            ts = (parse_k8s_time(ev.get("lastTimestamp")) or parse_k8s_time(ev.get("eventTime"))
                  or parse_k8s_time(ev.get("firstTimestamp"))
                  or parse_k8s_time(ev.get("metadata", {}).get("creationTimestamp")))
            obj = ev.get("involvedObject", {})
            count = ev.get("count") or 1
            first = parse_k8s_time(ev.get("firstTimestamp"))
            msg = f"{ev.get('reason', '')}: {(ev.get('message') or '').strip()}"
            if count and count > 1:
                msg += f" (x{count}" + (f" since {iso(first)}" if first else "") + ")"
            out.append({
                "ts": iso(ts),
                "source": f"event/{obj.get('namespace') or rf.namespace or ''}",
                "object": f"{obj.get('kind', '')}/{obj.get('name', '')}",
                "severity": "warning" if ev.get("type") == "Warning"
                else ("debug" if ev.get("reason") in ROUTINE_REASONS else "info"),
                "message": msg[:500],
            })
    return out


def _condition_entries(b: Bundle) -> list[dict]:
    """lastTransitionTime of conditions that are in a 'bad' state now."""
    out = []
    specs = [
        ("nodes", {"Ready": "True", "MemoryPressure": "False", "DiskPressure": "False", "PIDPressure": "False"}),
        ("virtualmachines", {"Ready": "True", "Failure": "False", "Paused": "False"}),
        ("virtualmachineinstances", {"Ready": "True", "Paused": "False"}),
        ("volumes.longhorn.io", {"Scheduled": "True", "Restore": None, "TooManySnapshots": "False"}),
        ("nodes.longhorn.io", {"Ready": "True", "Schedulable": "True"}),
    ]
    for res, healthy in specs:
        for it in b.items(res):
            meta = it.get("metadata", {})
            name = f"{meta.get('namespace') + '/' if meta.get('namespace') else ''}{meta.get('name')}"
            for c in (it.get("status") or {}).get("conditions") or []:
                ctype, status = c.get("type"), str(c.get("status"))
                want = healthy.get(ctype, "__any__")
                if want is None or want == "__any__" or status == want:
                    continue
                ts = parse_k8s_time(c.get("lastTransitionTime"))
                out.append({
                    "ts": iso(ts),
                    "source": f"condition/{res}",
                    "object": f"{it.get('kind', res)}/{name}",
                    "severity": "warning",
                    "message": f"{ctype}={status} {c.get('reason') or ''} {(c.get('message') or '')[:300]}".strip(),
                })
    return out


def _pod_entries(b: Bundle) -> list[dict]:
    out = []
    for pod in b.items("pods", None):
        if pod.get("kind") not in (None, "Pod"):
            continue
        meta = pod.get("metadata", {})
        name = f"{meta.get('namespace')}/{meta.get('name')}"
        node = (pod.get("spec") or {}).get("nodeName", "")
        for cs in (pod.get("status") or {}).get("containerStatuses") or []:
            term = (cs.get("lastState") or {}).get("terminated")
            if term and term.get("reason") not in (None, "Completed"):
                out.append({
                    "ts": iso(parse_k8s_time(term.get("finishedAt"))),
                    "source": "pod/lastState",
                    "object": f"Pod/{name}",
                    "severity": "warning",
                    "message": f"container {cs.get('name')} terminated: {term.get('reason')} exit={term.get('exitCode')} "
                               f"restarts={cs.get('restartCount')} node={node}",
                })
    return out


def _longhorn_replica_entries(b: Bundle) -> list[dict]:
    out = []
    for r in b.items("replicas.longhorn.io"):
        spec = r.get("spec") or {}
        failed = parse_k8s_time(spec.get("failedAt"))
        if failed:
            out.append({
                "ts": iso(failed),
                "source": "longhorn/replica",
                "object": f"Replica/{r['metadata']['name']}",
                "severity": "warning",
                "message": f"replica failed: volume={spec.get('volumeName')} node={spec.get('nodeID')}",
            })
    return out


def _migration_entries(b: Bundle) -> list[dict]:
    out = []
    for m in b.items("virtualmachineinstancemigrations"):
        meta, st = m.get("metadata", {}), m.get("status") or {}
        ms = st.get("migrationState") or {}
        ts = parse_k8s_time(ms.get("endTimestamp")) or parse_k8s_time(ms.get("startTimestamp")) \
            or parse_k8s_time(meta.get("creationTimestamp"))
        out.append({
            "ts": iso(ts),
            "source": "kubevirt/migration",
            "object": f"VMIM/{meta.get('namespace')}/{meta.get('name')}",
            "severity": "warning" if st.get("phase") == "Failed" or ms.get("failed") else "info",
            "message": f"vmi={(m.get('spec') or {}).get('vmiName')} phase={st.get('phase')} "
                       f"{ms.get('sourceNode', '')}->{ms.get('targetNode', '')} "
                       f"{('failure: ' + str(ms.get('failureReason'))) if ms.get('failureReason') else ''}".strip(),
        })
    return out


def _keyword_lines(path: Path, keywords: list[str]) -> set[int]:
    """1-based line numbers containing any keyword (case-insensitive).

    Pure Python but fast: str.find over the lowercased file runs in C. Avoids
    depending on the platform grep (BSD grep is very slow with many -e -i).
    """
    with open(path, "r", errors="replace") as fh:
        text = fh.read().lower()
    positions: list[int] = []
    for k in keywords:
        i = text.find(k)
        while i != -1:
            positions.append(i)
            i = text.find(k, i + 1)
    if not positions:
        return set()
    newlines = [m.start() for m in re.finditer("\n", text)]
    return {bisect.bisect_left(newlines, pos) + 1 for pos in positions}


def _node_log_entries(b: Bundle, anchor: datetime) -> list[dict]:
    out = []
    for path in b.node_log_files():
        node = path.parts[-3]
        stem = re.sub(r"\.log(\.[0-9]+)?$", "", path.name)
        pats = NODE_LOG_PATTERNS.get(stem)
        if not pats:
            continue
        hits = _keyword_lines(path, NODE_LOG_KEYWORDS[stem])
        if not hits:
            continue
        compiled = [(re.compile(p, re.I), sev) for p, sev in pats]
        counts: dict[int, int] = {}
        for ll in iter_lines(path, anchor, wanted=hits):
            for i, (rx, sev) in enumerate(compiled):
                if rx.search(ll.text):
                    counts[i] = counts.get(i, 0) + 1
                    if counts[i] <= MAX_PER_PATTERN_PER_NODE:
                        out.append({
                            "ts": iso(ll.ts),
                            "source": f"node/{node}/{path.name}:{ll.lineno}",
                            "object": f"Node/{node}",
                            "severity": sev,
                            "message": ll.text[:400] + (" [year inferred]" if ll.year_inferred else ""),
                        })
                    break
    return out


def build_timeline(b: Bundle) -> list[dict]:
    anchor = parse_k8s_time(b.created_at) or datetime.now().astimezone()
    entries = (_event_entries(b) + _condition_entries(b) + _pod_entries(b)
               + _longhorn_replica_entries(b) + _migration_entries(b) + _node_log_entries(b, anchor))
    entries.append({"ts": iso(anchor), "source": "bundle", "object": "SupportBundle",
                    "severity": "info", "message": "support bundle generated"})
    seen, uniq = set(), []
    for e in entries:
        key = (e["ts"], e["object"], e["message"])
        if key not in seen:
            seen.add(key)
            uniq.append(e)
    uniq.sort(key=lambda e: e["ts"] or "0000")
    return uniq


def write_timeline(entries: list[dict], path: Path) -> None:
    with open(path, "w") as fh:
        for e in entries:
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")


def query(entries: list[dict], contains: str = "", since: str = "", until: str = "",
          severity: str = "", limit: int = 80) -> list[dict]:
    rx = re.compile(contains, re.I) if contains else None
    out = []
    for e in entries:
        if since and e["ts"] and e["ts"] < since:
            continue
        if until and e["ts"] and e["ts"] > until:
            continue
        if severity and e["severity"] != severity:
            continue
        if rx and not rx.search(f"{e['object']} {e['message']} {e['source']}"):
            continue
        out.append(e)
    return out[-limit:] if len(out) > limit else out


def recent_window(entries: list[dict], anchor_iso: str, days: int = 7) -> list[dict]:
    anchor = parse_k8s_time(anchor_iso)
    if not anchor:
        return entries
    cutoff = iso(anchor - timedelta(days=days))
    return [e for e in entries if not e["ts"] or e["ts"] >= cutoff]


def fmt(entries: list[dict]) -> str:
    return "\n".join(f"{e['ts'] or '????-??-??'} [{e['severity'][:4]}] {e['object']} | {e['message']}"
                     for e in entries)
