"""Node-level evidence an engineer collects by hand, done locally.

- unexpected container exits from containerd logs: catches crashes of pods
  that were recreated afterwards (e.g. a Longhorn instance-manager), which the
  pod YAMLs no longer show
- kernel health per node around the incident window: physical disk errors
  vs Longhorn virtual (iSCSI) disk errors, MCE/EDAC, NIC link down, OOM kills,
  filesystem errors, iSCSI connection errors, hung tasks. An empty check is
  evidence too: it lets the report say what was ruled out.
- OOM kill history per node (whole log span), e.g. a VM killed within its memory limit
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from .bundle import Bundle
from .logparse import iso, iter_lines, parse_k8s_time
from .timeline import _keyword_lines

RECENT_DAYS = 7

# --------------------------------------------------------------------------- containerd

_TIME = re.compile(r'^time="([^"]+)"')
_SANDBOX = re.compile(r'RunPodSandbox for (?:&PodSandboxMetadata\{Name:|name:\\")([^\\",]+).*?'
                      r'[Nn]amespace:\\?"?([a-z0-9-]+).*?returns sandbox id \\"([0-9a-f]{64})')
_CREATE = re.compile(r'CreateContainer within sandbox \\"([0-9a-f]{64})\\" for (?:&ContainerMetadata\{Name:|name:\\")'
                     r'([^\\",]+).*?returns container id \\"([0-9a-f]{64})')
_EXIT = re.compile(r'(?:received exit event|TaskExit event)[^\n]*?container_id:\\"([0-9a-f]{64})\\"\s+'
                   r'id:\\"([0-9a-f]{64})\\"[^\n]*?exit_status:(\d+)')
_STOP = re.compile(r'(?:StopContainer for|Kill container|StopPodSandbox for) \\"([0-9a-f]{64})')
CONTAINERD_KEYS = ["runpodsandbox", "createcontainer within", "exit_status", "stopcontainer", "kill container",
                   "stoppodsandbox"]
EXIT_MEANING = {1: "error", 2: "fatal error / panic (Go programs exit 2 on panic)", 137: "SIGKILL (OOM or forced kill)",
                139: "segfault", 143: "SIGTERM", 255: "unknown / node shutdown"}


def container_exits(b: Bundle) -> list[dict]:
    """Non-zero container exits not requested by kubelet, in the last RECENT_DAYS days."""
    anchor = parse_k8s_time(b.created_at)
    if not anchor:
        return []
    cutoff = anchor - timedelta(days=RECENT_DAYS)
    pods_now = {f"{p['metadata'].get('namespace')}/{p['metadata']['name']}": p["metadata"].get("creationTimestamp")
                for p in b.items("pods")}
    out = []
    for path in sorted((b.root / "nodes").glob("*/logs/containerd.log*")):
        node = path.parts[-3]
        wanted = _keyword_lines(path, CONTAINERD_KEYS)
        if not wanted:
            continue
        sandboxes: dict[str, tuple[str, str]] = {}
        containers: dict[str, tuple[str, str]] = {}  # id -> (sandbox, name)
        stopped: dict[str, datetime] = {}
        sb_of: dict[str, str] = {}
        with open(path, errors="replace") as fh:
            for lineno, line in enumerate(fh, 1):
                if lineno not in wanted:
                    continue
                m = _TIME.match(line)
                ts = parse_k8s_time(m.group(1)[:19] + "Z") if m else None
                if (s := _SANDBOX.search(line)):
                    sandboxes[s.group(3)] = (s.group(2), s.group(1))
                elif (c := _CREATE.search(line)):
                    containers[c.group(3)] = (c.group(1), c.group(2))
                    sb_of[c.group(3)] = c.group(1)
                elif (st := _STOP.search(line)) and ts:
                    stopped[st.group(1)] = ts
                elif (e := _EXIT.search(line)) and ts and e.group(1) == e.group(2):
                    code, cid = int(e.group(3)), e.group(1)
                    if code == 0 or ts < cutoff:
                        continue
                    sb = sb_of.get(cid)
                    asked = stopped.get(cid) or (stopped.get(sb) if sb else None)
                    if asked and timedelta(0) <= ts - asked <= timedelta(minutes=2):
                        continue  # kubelet asked for it: normal stop
                    sbid, cname = containers.get(cid, ("", "?"))
                    ns, pod = sandboxes.get(sbid, ("?", "?"))
                    key = f"{ns}/{pod}"
                    recreated = pods_now.get(key)
                    out.append({
                        "time": iso(ts), "node": node, "pod": key, "container": cname, "exit_code": code,
                        "meaning": EXIT_MEANING.get(code, ""), "source": f"{b.rel(path)}:{lineno}",
                        "pod_created_now": recreated,
                        "pod_recreated_after": bool(recreated and parse_k8s_time(recreated)
                                                    and parse_k8s_time(recreated) >= ts),
                    })
    # one line per (pod, container, code): first time, count
    grouped: dict[tuple, dict] = {}
    for x in sorted(out, key=lambda x: x["time"]):
        k = (x["pod"], x["container"], x["exit_code"])
        if k in grouped:
            grouped[k]["count"] += 1
            grouped[k]["last"] = x["time"]
        else:
            grouped[k] = {**x, "count": 1, "last": x["time"]}
    return sorted(grouped.values(), key=lambda x: x["time"])


# --------------------------------------------------------------------------- kernel

CHECKS: list[tuple[str, str, re.Pattern]] = [
    ("mce_edac", "CPU/memory hardware errors (MCE, EDAC)", re.compile(r"mce: |machine check|EDAC .*(?:CE|UE|error)|Hardware Error", re.I)),
    ("nvme", "NVMe errors", re.compile(r"nvme\S*: .*(?:timeout|reset|error|I/O)", re.I)),
    ("nic_link_down", "NIC link down", re.compile(r"link is down|nic link is down|carrier lost|link down", re.I)),
    ("oom_kill", "OOM kills", re.compile(r"Killed process \d+ \(", re.I)),
    ("fs_error", "filesystem errors / read-only remount", re.compile(
        r"EXT4-fs error|EXT4-fs \(\w+\): .*(?:data loss|error|aborted|Remounting)|XFS .*(?:error|shutdown)|"
        r"Remounting filesystem read-only|journal .*aborted", re.I)),
    ("iscsi_conn", "iSCSI connection errors (Longhorn)", re.compile(r"iSCSI connection \S+ error|detected conn error", re.I)),
    ("hung_task", "hung tasks", re.compile(r"blocked for more than \d+ seconds", re.I)),
    ("panic_bug", "kernel panic / BUG / oops", re.compile(r"Kernel panic|\bBUG:|general protection fault|Oops:", re.I)),
]
_DISK_ERR = re.compile(r"(?:sd (\d+):\d+:\d+:\d+: \[(sd\w+)\].*(?:Medium Error|I/O error|Sense Key)|"
                       r"(?:critical medium error|I/O error), dev (sd\w+))", re.I)
_ISCSI_HOST = re.compile(r"scsi host(\d+): iSCSI Initiator")
_DEV_HOST = re.compile(r"sd (\d+):\d+:\d+:\d+: \[(sd\w+)\]")
_FS_DEV = re.compile(r"(?:EXT4-fs(?: error)? \(device |EXT4-fs \(|XFS \()(sd\w+|dm-\d+)")
SEVERE = re.compile(r"data loss|read-only|aborted|Medium Error|shutdown|panic", re.I)
_OOM_PROC = re.compile(r"Killed process \d+ \(([^)]+)\) total-vm:(\d+)kB")
KERNEL_KEYS = ["mce: ", "machine check", "edac", "hardware error", "nvme", "link is down", "link down", "carrier lost",
               "killed process", "ext4-fs", "xfs ", "read-only", "journal", "iscsi", "blocked for more than",
               "kernel panic", "bug:", "general protection", "oops:", "medium error", "i/o error", "sense key", "logical blocks", "attached scsi"]


def _kernel_lines(b: Bundle, anchor: datetime):
    files = list((b.root / "nodes").glob("*/logs/kernel.log*")) + list((b.root / "nodes").glob("*/logs/iscsid.log*"))
    for path in sorted(files):
        node = path.parts[-3]
        wanted = _keyword_lines(path, KERNEL_KEYS)
        if wanted:
            for ll in iter_lines(path, anchor, wanted):
                yield node, path, ll


def kernel_health(b: Bundle, window: tuple[datetime, datetime] | None) -> dict:
    """Per node: counts of each check inside the window, disk errors split physical / Longhorn, OOM history."""
    anchor = parse_k8s_time(b.created_at)
    if not anchor:
        return {}
    iscsi_hosts: dict[str, set[str]] = defaultdict(set)
    dev_host: dict[tuple[str, str], str] = {}
    # chronological, across rotated files, so device -> SCSI host mappings are the ones in force at that time
    lines = sorted(_kernel_lines(b, anchor), key=lambda x: (x[2].ts or datetime.min.replace(tzinfo=anchor.tzinfo)))

    nodes = sorted({p.parts[-2] for p in (b.root / "nodes").glob("*/logs")})
    per_node: dict[str, dict] = {n: {"window": {}, "samples": {}} for n in nodes}
    ooms: dict[str, list] = defaultdict(list)
    for node, path, ll in lines:
        ts = ll.ts
        if not ts:
            continue
        text = ll.text
        if (m := _ISCSI_HOST.search(text)):
            iscsi_hosts[node].add(m.group(1))
        if (m := _DEV_HOST.search(text)):
            dev_host[(node, m.group(2))] = m.group(1)
        if (m := _OOM_PROC.search(text)):
            ooms[node].append((ts, m.group(1), int(m.group(2))))
        if not window or not (window[0] <= ts <= window[1]):
            continue
        hit = []
        dev = None
        if (m := _DISK_ERR.search(text)):
            dev = m.group(2) or m.group(3)
            host = m.group(1) or dev_host.get((node, dev))
            hit.append("disk_longhorn_iscsi" if host in iscsi_hosts[node] else "disk_physical")
        elif (m := _FS_DEV.search(text)):
            dev = m.group(1)
        for key, _, rx in CHECKS:
            if rx.search(text):
                hit.append(key)
        w, smp = per_node[node]["window"], per_node[node]["samples"]
        for k in hit:
            w[k] = w.get(k, 0) + 1
            score = 0 if SEVERE.search(text) else 1
            if k not in smp or score < smp[k][0]:
                smp[k] = (score, f"{iso(ts)} {text.split(' kernel: ', 1)[-1].strip()[:170]} [{b.rel(path)}:{ll.lineno}]")
            if k == "fs_error" and dev:
                kind = "Longhorn iSCSI" if dev_host.get((node, dev)) in iscsi_hosts[node] else "physical/unknown"
                per_node[node].setdefault("fs_devices", {})[dev] = kind
    for d in per_node.values():
        d["samples"] = {k: v[1] for k, v in d["samples"].items()}
    history = {}
    for node, xs in ooms.items():
        by_month = Counter(t.strftime("%Y-%m") for t, _, _ in xs)
        procs = Counter(p for _, p, _ in xs)
        big = max(xs, key=lambda x: x[2])
        history[node] = {"total": len(xs), "by_month": dict(sorted(by_month.items())),
                         "processes": dict(procs.most_common(3)),
                         "largest": f"{iso(big[0])} {big[1]} total-vm {big[2] // 1024 // 1024} GiB",
                         "first": iso(min(x[0] for x in xs)), "last": iso(max(x[0] for x in xs))}
    return {"window": [iso(window[0]), iso(window[1])] if window else None,
            "nodes": per_node, "oom_history": history}


LABELS = {"disk_physical": "physical disk errors", "disk_longhorn_iscsi": "Longhorn virtual disk (iSCSI) errors",
          **{k: label for k, label, _ in CHECKS}}


def summarize(containers: list[dict], kh: dict) -> list[str]:
    L = []
    if containers:
        L.append(f"- Unexpected container exits (containerd logs, last {RECENT_DAYS} days, not requested by kubelet):")
        for x in containers[:15]:
            extra = ""
            if x["pod_recreated_after"]:
                extra = (f"; pod recreated at {x['pod_created_now']}: the crashed container's log is NOT in the "
                         f"bundle and `kubectl logs --previous` will not have it")
            L.append(f"  - {x['time']} {x['pod']} container {x['container']} on {x['node']}: exit {x['exit_code']}"
                     + (f" ({x['meaning']})" if x["meaning"] else "")
                     + (f", x{x['count']} until {x['last']}" if x["count"] > 1 else "") + f" [{x['source']}]{extra}")
    if kh.get("window"):
        L.append(f"- Node kernel health in {kh['window'][0]} .. {kh['window'][1]} (checks with 0 hits are ruled out):")
        for node, d in kh["nodes"].items():
            found = d["window"]
            none = [LABELS[k] for k in LABELS if k not in found]
            L.append(f"  - {node}: " + ("; ".join(f"{LABELS[k]} x{n}" for k, n in sorted(found.items())) or "no kernel errors")
                     + (f". None of: {', '.join(none)}" if found else ""))
            if d.get("fs_devices"):
                L.append("    - filesystem errors on: " + ", ".join(f"{dv} ({kd})" for dv, kd in sorted(d["fs_devices"].items())))
            for k, smp in d["samples"].items():
                if k in ("disk_physical", "mce_edac", "nic_link_down", "oom_kill", "fs_error", "panic_bug", "nvme"):
                    L.append(f"    - {k}: {smp}")
    if kh.get("oom_history"):
        L.append("- OOM kill history (whole kernel log span):")
        for node, h in kh["oom_history"].items():
            L.append(f"  - {node}: {h['total']} kills {h['first']} .. {h['last']}, by month {h['by_month']}, "
                     f"processes {h['processes']}, largest {h['largest']}")
    return L
