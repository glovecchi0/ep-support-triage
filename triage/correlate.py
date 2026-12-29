"""Cross-object correlations a support engineer does by hand, done locally.

- upgrade progress: phase windows from Upgrade conditions, per-node state
- drain blockers: PodDisruptionBudgets with 0 allowed disruptions, matched
  with eviction errors (e.g. Rancher retrying to evict an instance-manager)
- VM restarts: VMIs recreated recently (VMI creationTimestamp newer than the VM)
- storage around each restart: the VM's Longhorn volumes, their state, and the
  Longhorn log lines that mention them in a window around the restart
- incident window: cluster of restarts, and the upgrade phase it falls into

The result is small and goes at the top of the facts given to the model.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from . import nodehealth
from .bundle import Bundle
from .logparse import iso, parse_k8s_time

# Order of Harvester (v1) upgrade conditions and the phase each one closes.
UPGRADE_PHASES = [
    ("LogReady", "upgrade log set up"),
    ("ImageReady", "upgrade image downloaded"),
    ("RepoReady", "upgrade repo ready"),
    ("NodesPrepared", "images preloaded on nodes"),
    ("SystemServicesUpgraded", "system services upgraded (Rancher, Harvester, Longhorn, KubeVirt charts)"),
    ("NodesUpgraded", "nodes upgraded one by one (drain, OS upgrade, reboot)"),
]

RECENT_DAYS = 7
STORAGE_WINDOW_BEFORE = timedelta(minutes=10)
STORAGE_WINDOW_AFTER = timedelta(minutes=2)
GUEST_PATTERNS = re.compile(
    r"kernel panic|I/O error|Remounting filesystem read-only|blocked for more than|EXT4-fs error|XFS .*error|Call Trace",
    re.I)


def upgrade_progress(b: Bundle) -> list[dict]:
    out = []
    for u in b.items("upgrades.harvesterhci.io"):
        state = u["metadata"].get("labels", {}).get("harvesterhci.io/upgradeState")
        if state == "Succeeded":
            continue
        st = u.get("status") or {}
        conds = {c.get("type"): c for c in st.get("conditions") or []}
        phases, prev = [], u["metadata"].get("creationTimestamp")
        for ctype, label in UPGRADE_PHASES:
            c = conds.get(ctype)
            if not c:
                continue
            end = c.get("lastUpdateTime") if c.get("status") == "True" else None
            phases.append({"phase": label, "condition": ctype, "status": c.get("status"),
                           "start": prev, "end": end,
                           "message": (c.get("message") or c.get("reason") or "")[:200]})
            if end:
                prev = end
        out.append({
            "name": u["metadata"]["name"], "from": st.get("previousVersion"),
            "to": (u.get("spec") or {}).get("version"), "state": state,
            "created": u["metadata"].get("creationTimestamp"), "phases": phases,
            "node_states": {n: s.get("state") + (f" ({s.get('reason') or s.get('message')})"
                                                  if s.get("reason") or s.get("message") else "")
                            for n, s in (st.get("nodeStatuses") or {}).items()},
        })
    return out


def drain_blockers(b: Bundle, signatures: list) -> dict:
    """PDBs that cannot be disrupted, and which of them eviction loops are hitting."""
    evicting: dict[str, dict] = {}
    for s in signatures:
        m = re.search(r'evicting pods?/"?([a-z0-9-]+)"?', s.sample)
        if m:
            evicting[m.group(1)] = {"count": s.count, "first": s.first, "last": s.last, "by": s.scope,
                                    "sample": s.sample[:200], "source": s.source}
    cordoned = {n["metadata"]["name"] for n in b.items("nodes") if (n.get("spec") or {}).get("unschedulable")}

    pdbs = []
    for p in b.items("poddisruptionbudgets"):
        st = p.get("status") or {}
        if st.get("disruptionsAllowed", 1) != 0:
            continue
        labels = ((p.get("spec") or {}).get("selector") or {}).get("matchLabels") or {}
        name = p["metadata"]["name"]
        node = labels.get("longhorn.io/node")
        pdbs.append({
            "pdb": f"{p['metadata'].get('namespace')}/{name}", "node": node,
            "image": labels.get("longhorn.io/instance-manager-image"),
            "created": p["metadata"].get("creationTimestamp"),
            "on_cordoned_node": node in cordoned if node else None,
            "eviction_errors": evicting.get(name),
        })
    # Several instance-manager images on the same node: the old one lingers after an upgrade.
    by_node: dict[str, set] = {}
    for x in pdbs:
        if x["node"] and x["image"]:
            by_node.setdefault(x["node"], set()).add(x["image"])
    blocking = [x for x in pdbs if x["eviction_errors"] or x["on_cordoned_node"]]
    return {
        "zero_disruption_pdbs": len(pdbs),
        "blocking_now": blocking,
        "nodes_with_multiple_instance_manager_images": {n: sorted(i) for n, i in by_node.items() if len(i) > 1},
        "eviction_loops": evicting,
    }


def _volume_names(b: Bundle, ns: str, claims: list[str]) -> dict[str, str]:
    pvcs = {p["metadata"]["name"]: p for p in b.items("persistentvolumeclaims", ns)}
    return {c: (pvcs.get(c, {}).get("spec") or {}).get("volumeName", "") for c in claims}


def vm_restarts(b: Bundle) -> list[dict]:
    anchor = parse_k8s_time(b.created_at)
    if not anchor:
        return []
    cutoff = anchor - timedelta(days=RECENT_DAYS)
    vms = {f"{v['metadata']['namespace']}/{v['metadata']['name']}": v for v in b.items("virtualmachines")}
    out = []
    for vmi in b.items("virtualmachineinstances"):
        m = vmi["metadata"]
        key = f"{m['namespace']}/{m['name']}"
        created = parse_k8s_time(m.get("creationTimestamp"))
        vm_created = parse_k8s_time(vms.get(key, {}).get("metadata", {}).get("creationTimestamp"))
        if not created or created < cutoff or (vm_created and created - vm_created < timedelta(minutes=5)):
            continue  # old VMI, or a VM that was just created
        claims = [v["persistentVolumeClaim"]["claimName"] for v in (vmi.get("spec") or {}).get("volumes") or []
                  if "persistentVolumeClaim" in v]
        st = vmi.get("status") or {}
        out.append({
            "vm": key, "vmi_created": iso(created), "node_now": st.get("nodeName"), "phase": st.get("phase"),
            "run_strategy": vms.get(key, {}).get("metadata", {}).get("annotations", {}).get("harvesterhci.io/vmRunStrategy"),
            "volumes": _volume_names(b, m["namespace"], claims),
        })
    return sorted(out, key=lambda r: r["vmi_created"])


STRONG_ERR = re.compile(r"refused|reset by peer|unstage|I/O error|no backend|timeout|timed out|failed|error", re.I)


def _storage_mentions(b: Bundle, restarts: list[dict], max_samples: int = 2) -> None:
    """For each restarted VM: Longhorn log lines mentioning its volumes around the restart (in place).

    Samples prefer real errors (level=error, connection refused, I/O error...) closest to the restart.
    """
    from .evidence import signature
    vol_to_vm: dict[str, list[dict]] = {}
    for r in restarts:
        for vol in r["volumes"].values():
            if vol:
                vol_to_vm.setdefault(vol, []).append(r)
        r["storage_log"] = {}
    if not vol_to_vm:
        return
    rx = re.compile("|".join(map(re.escape, vol_to_vm)))
    cands: dict[tuple[str, str], list[tuple]] = {}
    for path in (b.root / "logs/longhorn-system").glob("*/*"):
        if not path.is_file():
            continue
        with open(path, errors="replace") as fh:
            for lineno, line in enumerate(fh, 1):
                mm = rx.search(line)
                if not mm or not line[:4].isdigit():
                    continue
                ts = parse_k8s_time(line.split(" ", 1)[0][:19] + "Z")
                if not ts:
                    continue
                for r in vol_to_vm[mm.group(0)]:
                    t0 = parse_k8s_time(r["vmi_created"])
                    if not (t0 - STORAGE_WINDOW_BEFORE <= ts <= t0 + STORAGE_WINDOW_AFTER):
                        continue
                    e = r["storage_log"].setdefault(mm.group(0), {"lines": 0, "errors": 0, "samples": []})
                    e["lines"] += 1
                    level_err = "level=error" in line
                    strong = bool(STRONG_ERR.search(line))
                    if level_err or strong:
                        e["errors"] += 1
                        score = (0 if level_err else 1, abs((t0 - ts).total_seconds()))
                        _, msg = signature(line)
                        cands.setdefault((r["vm"], mm.group(0)), []).append(
                            (score, f"{iso(ts)} {msg[:170]} [{b.rel(path)}:{lineno}]"))
    for r in restarts:
        for vol, e in r["storage_log"].items():
            seen, best = set(), []
            for _, txt in sorted(cands.get((r["vm"], vol), [])):
                key = txt[21:80]
                if key not in seen:
                    seen.add(key)
                    best.append(txt)
                if len(best) >= max_samples:
                    break
            e["samples"] = best


def _volume_state(b: Bundle, restarts: list[dict]) -> None:
    vols = {v["metadata"]["name"]: v for v in b.items("volumes.longhorn.io")}
    for r in restarts:
        r["volume_state_now"] = {}
        for vol in r["volumes"].values():
            v = vols.get(vol)
            if v:
                st, sp = v.get("status") or {}, v.get("spec") or {}
                r["volume_state_now"][vol] = f"{st.get('state')}/{st.get('robustness')} replicas={sp.get('numberOfReplicas')}"


def _guest_console(b: Bundle, restarts: list[dict]) -> None:
    for r in restarts:
        ns, name = r["vm"].split("/", 1)
        hits = []
        for p in (b.root / "logs" / ns).glob(f"virt-launcher-{name}-*/guest-console-log.log"):
            if p.stat().st_size == 0:
                continue
            for lineno, line in enumerate(open(p, errors="replace"), 1):
                if GUEST_PATTERNS.search(line) and len(hits) < 3:
                    hits.append(f"{b.rel(p)}:{lineno} {line.strip()[:200]}")
        r["guest_console"] = hits or "no guest console evidence in the bundle (log empty or pod recreated)"


def vm_pauses(b: Bundle) -> list[dict]:
    """VMs paused now (e.g. PausedIOError: a disk returned I/O errors), with the node they run on."""
    vmis = {f"{v['metadata']['namespace']}/{v['metadata']['name']}": v for v in b.items("virtualmachineinstances")}
    out = []
    for vm in b.items("virtualmachines"):
        key = f"{vm['metadata']['namespace']}/{vm['metadata']['name']}"
        for c in (vm.get("status") or {}).get("conditions") or []:
            if c.get("type") == "Paused" and c.get("status") == "True":
                vst = (vmis.get(key) or {}).get("status") or {}
                out.append({"vm": key, "since": c.get("lastTransitionTime"), "reason": c.get("reason"),
                            "message": (c.get("message") or "")[:120], "node": vst.get("nodeName")})
    return sorted(out, key=lambda x: x["since"] or "")


def incident_window(restarts: list[dict], upgrades: list[dict], pauses: list[dict] | None = None,
                    crashes: list[dict] | None = None) -> dict | None:
    events = [(parse_k8s_time(r["vmi_created"]), "VM restart") for r in restarts]
    events += [(parse_k8s_time(p["since"]), "VM paused") for p in pauses or []]
    events += [(parse_k8s_time(c["time"]), "container crash") for c in crashes or []
               if c["pod"].startswith(("longhorn-system/", "harvester-system/", "kube-system/"))]
    events = sorted((t, k) for t, k in events if t)
    if not events:
        return None
    # densest cluster: events within 30 minutes of the first one in the biggest group
    best: list[tuple] = []
    for i, (t, _) in enumerate(events):
        group = [x for x in events[i:] if x[0] - t <= timedelta(minutes=30)]
        if len(group) > len(best):
            best = group
    start, end = best[0][0], best[-1][0]
    kinds = Counter(k for _, k in best)
    w = {"start": iso(start - timedelta(minutes=5)), "end": iso(end), "events": dict(kinds),
         "first_restart": iso(start), "last_restart": iso(end), "during_upgrade_phase": None}
    for u in upgrades:
        for ph in u["phases"]:
            s, e = parse_k8s_time(ph["start"]), parse_k8s_time(ph["end"]) or datetime.max.replace(tzinfo=start.tzinfo)
            if s and s <= start <= e:
                w["during_upgrade_phase"] = f"{u['name']} {u['from']}->{u['to']}: {ph['phase']} ({ph['start']} -> {ph['end'] or 'ongoing'})"
    return w


def collect(b: Bundle, signatures: list) -> dict:
    ups = upgrade_progress(b)
    restarts = vm_restarts(b)
    _volume_state(b, restarts)
    _storage_mentions(b, restarts)
    _guest_console(b, restarts)
    pauses = vm_pauses(b)
    crashes = nodehealth.container_exits(b)
    w = incident_window(restarts, ups, pauses, crashes)
    win = (parse_k8s_time(w["first_restart"]) - timedelta(minutes=30),
           parse_k8s_time(w["last_restart"]) + timedelta(minutes=30)) if w else None
    return {"upgrades_in_progress": ups, "drain": drain_blockers(b, signatures),
            "vm_restarts": restarts, "vm_pauses": pauses, "container_exits": crashes,
            "kernel_health": nodehealth.kernel_health(b, win), "incident_window": w}


def summarize(c: dict, max_chars: int = 9000) -> str:
    L = ["## Correlations (computed locally)"]
    w = c.get("incident_window")
    if w:
        ev = ", ".join(f"{n} {k}" for k, n in w["events"].items())
        L.append(f"- Incident window: {ev} between {w['first_restart']} and {w['last_restart']}"
                 + (f", during upgrade phase: {w['during_upgrade_phase']}" if w["during_upgrade_phase"] else ""))
    for u in c.get("upgrades_in_progress", []):
        L.append(f"- Upgrade {u['name']} {u['from']} -> {u['to']} (state {u['state']}, created {u['created']}). Phases:")
        for ph in u["phases"]:
            L.append(f"  - {ph['start']} -> {ph['end'] or 'NOT DONE'}: {ph['phase']} [{ph['condition']}={ph['status']}]"
                     + (f" {ph['message']}" if ph["message"] else ""))
        states: dict[str, list[str]] = {}
        for n, s in u["node_states"].items():
            states.setdefault(s, []).append(n)
        L.append("  - Node states: " + "; ".join(f"{s}: {', '.join(sorted(ns))}" for s, ns in states.items()))
    d = c.get("drain", {})
    if d.get("blocking_now"):
        L.append(f"- Drain blockers: {d['zero_disruption_pdbs']} PDBs with 0 allowed disruptions; blocking now:")
        for x in d["blocking_now"]:
            ev = x["eviction_errors"]
            L.append(f"  - {x['pdb']} (node {x['node']}, image {x['image']}, created {x['created']})"
                     + (f": eviction retried x{ev['count']} {ev['first']}..{ev['last']} by {ev['by']} [{ev['source']}]" if ev else ""))
    if d.get("nodes_with_multiple_instance_manager_images"):
        L.append("- Nodes with old + new instance-manager PDBs: "
                 + "; ".join(f"{n}: {', '.join(i)}" for n, i in d["nodes_with_multiple_instance_manager_images"].items()))
    if c.get("vm_pauses"):
        L.append("- VMs paused now:")
        L += [f"  - since {p['since']} {p['vm']} on {p['node']}: {p['reason']} ({p['message']})" for p in c["vm_pauses"]]
    L += nodehealth.summarize(c.get("container_exits") or [], c.get("kernel_health") or {})
    if c.get("vm_restarts"):
        L.append(f"- VM restarts in the last {RECENT_DAYS} days (VMI recreated):")
        for r in c["vm_restarts"]:
            L.append(f"  - {r['vmi_created']} {r['vm']} now on {r['node_now']} ({r['phase']}), runStrategy {r['run_strategy']}")
            for vol, state in r.get("volume_state_now", {}).items():
                sl = r.get("storage_log", {}).get(vol)
                L.append(f"    - volume {vol}: now {state}"
                         + (f"; Longhorn logs in [-10m,+2m]: {sl['lines']} lines, {sl['errors']} errors" if sl else ""))
                for smp in (sl or {}).get("samples", [])[:1]:
                    L.append(f"      e.g. {smp}")
            if isinstance(r.get("guest_console"), list):
                L += [f"    - guest console: {h}" for h in r["guest_console"]]
        L.append("  - Guest console logs from before the restarts are not in the bundle unless listed above.")
    text = "\n".join(L)
    return text if len(text) <= max_chars else text[:max_chars] + "\n[... truncated]"
