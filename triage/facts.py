"""Deterministic health summary of the bundle (no LLM).

The output is small on purpose: it is the first thing the model reads, and
everything in it can be verified with the tools.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from .bundle import Bundle
from .logparse import iso, parse_k8s_time

RESTART_THRESHOLD = 3


def _name(it: dict) -> str:
    m = it.get("metadata", {})
    return f"{m['namespace']}/{m['name']}" if m.get("namespace") else str(m.get("name"))


def _cond(it: dict, ctype: str) -> dict:
    for c in (it.get("status") or {}).get("conditions") or []:
        if c.get("type") == ctype:
            return c
    return {}


def nodes(b: Bundle) -> list[dict]:
    out = []
    for n in b.items("nodes"):
        st = n.get("status") or {}
        ready = _cond(n, "Ready")
        bad = [f"{c['type']}={c['status']}" for c in st.get("conditions") or []
               if (c["type"] == "Ready") != (c["status"] == "True")]
        labels = n.get("metadata", {}).get("labels", {})
        out.append({
            "name": n["metadata"]["name"],
            "ready": ready.get("status"),
            "ready_since": ready.get("lastTransitionTime"),
            "unschedulable": bool((n.get("spec") or {}).get("unschedulable")),
            "taints": [f"{t.get('key')}:{t.get('effect')}" for t in (n.get("spec") or {}).get("taints") or []],
            "roles": sorted(k.split("/", 1)[1] for k in labels if k.startswith("node-role.kubernetes.io/")),
            "kubelet": (st.get("nodeInfo") or {}).get("kubeletVersion"),
            "bad_conditions": bad,
            "maintenance": n.get("metadata", {}).get("annotations", {}).get("harvesterhci.io/maintain-status"),
        })
    return out


def unhealthy_pods(b: Bundle) -> list[dict]:
    out = []
    for p in b.items("pods"):
        st = p.get("status") or {}
        phase = st.get("phase")
        issues = []
        if phase not in ("Running", "Succeeded"):
            issues.append(f"phase={phase}")
        for cs in st.get("containerStatuses") or []:
            waiting = (cs.get("state") or {}).get("waiting")
            if waiting:
                issues.append(f"{cs['name']} waiting: {waiting.get('reason')}")
            elif phase == "Running" and not cs.get("ready"):
                issues.append(f"{cs['name']} not ready")
            if (cs.get("restartCount") or 0) >= RESTART_THRESHOLD:
                term = (cs.get("lastState") or {}).get("terminated") or {}
                issues.append(f"{cs['name']} restarts={cs['restartCount']} last={term.get('reason')}@{term.get('finishedAt')}")
        if issues:
            out.append({"pod": _name(p), "node": (p.get("spec") or {}).get("nodeName"), "issues": issues})
    return out


def vms(b: Bundle) -> dict:
    vmis = {_name(v): v for v in b.items("virtualmachineinstances")}
    rows, status_count = [], Counter()
    for vm in b.items("virtualmachines"):
        st = vm.get("status") or {}
        ps = st.get("printableStatus", "Unknown")
        status_count[ps] += 1
        vmi = vmis.get(_name(vm)) or {}
        vst = vmi.get("status") or {}
        row = {
            "vm": _name(vm),
            "status": ps,
            "runStrategy": (vm.get("spec") or {}).get("runStrategy")
            or vm.get("metadata", {}).get("annotations", {}).get("harvesterhci.io/vmRunStrategy"),
            "node": vst.get("nodeName"),
            "vmi_phase": vst.get("phase"),
        }
        bad = [f"{c['type']}={c['status']} {c.get('reason', '')}".strip() for c in st.get("conditions") or []
               if (c["type"] in ("Ready",)) != (c["status"] == "True") and c["type"] in ("Ready", "Failure", "Paused")]
        if bad:
            row["conditions"] = bad
        rows.append(row)
    not_running = [r for r in rows if r["status"] not in ("Running", "Stopped")]
    return {"count": len(rows), "by_status": dict(status_count), "not_running_or_stopped": not_running, "all": rows}


def migrations(b: Bundle) -> list[dict]:
    out = []
    for m in b.items("virtualmachineinstancemigrations"):
        st = m.get("status") or {}
        ms = st.get("migrationState") or {}
        out.append({
            "name": _name(m), "vmi": (m.get("spec") or {}).get("vmiName"), "phase": st.get("phase"),
            "source": ms.get("sourceNode"), "target": ms.get("targetNode"),
            "start": ms.get("startTimestamp"), "end": ms.get("endTimestamp"),
            "failed": ms.get("failed"), "failureReason": ms.get("failureReason"),
        })
    return out


def longhorn(b: Bundle) -> dict:
    vols, by_rob = [], Counter()
    for v in b.items("volumes.longhorn.io"):
        st = v.get("status") or {}
        rob = st.get("robustness", "unknown")
        by_rob[f"{st.get('state')}/{rob}"] += 1
        if rob not in ("healthy",) and not (st.get("state") == "detached" and rob == "unknown"):
            ks = st.get("kubernetesStatus") or {}
            vols.append({
                "volume": v["metadata"]["name"], "state": st.get("state"), "robustness": rob,
                "node": st.get("currentNodeID"), "pvc": f"{ks.get('namespace')}/{ks.get('pvcName')}",
                "workloads": [w.get("podName") for w in ks.get("workloadsStatus") or []][:3],
            })
    failed_replicas = [
        {"replica": r["metadata"]["name"], "volume": (r.get("spec") or {}).get("volumeName"),
         "node": (r.get("spec") or {}).get("nodeID"), "failedAt": (r.get("spec") or {}).get("failedAt")}
        for r in b.items("replicas.longhorn.io") if parse_k8s_time((r.get("spec") or {}).get("failedAt"))
    ]
    lh_nodes = []
    for n in b.items("nodes.longhorn.io"):
        bad = [f"{c['type']}={c['status']} {c.get('reason', '')}".strip()
               for c in (n.get("status") or {}).get("conditions") or [] if c.get("status") != "True"]
        if bad:
            lh_nodes.append({"node": n["metadata"]["name"], "conditions": bad})
    return {"volumes_by_state": dict(by_rob), "unhealthy_volumes": vols, "failed_replicas": failed_replicas,
            "unhealthy_nodes": lh_nodes}


def warning_events(b: Bundle, top: int = 40) -> list[dict]:
    from .bundle import load_yaml
    groups: dict[tuple, dict] = {}
    for rf in b.find_resource_files("events"):
        if rf.group_version != "v1":
            continue
        for ev in (load_yaml(rf.path) or {}).get("items") or []:
            if ev.get("type") != "Warning":
                continue
            obj = ev.get("involvedObject", {})
            key = (ev.get("reason"), obj.get("kind"), obj.get("namespace"), obj.get("name"))
            ts = ev.get("lastTimestamp") if ev.get("lastTimestamp") not in (None, "null") else ev.get("eventTime")
            g = groups.setdefault(key, {"reason": key[0], "object": f"{key[1]}/{key[2] or ''}/{key[3]}",
                                        "count": 0, "last": "", "message": ""})
            g["count"] += ev.get("count") or 1
            if str(ts) > g["last"]:
                g["last"], g["message"] = str(ts), (ev.get("message") or "")[:300]
    return sorted(groups.values(), key=lambda g: g["last"], reverse=True)[:top]


def upgrades(b: Bundle) -> list[dict]:
    out = []
    for u in b.items("upgrades.harvesterhci.io"):
        st = u.get("status") or {}
        out.append({
            "name": u["metadata"]["name"], "version": (u.get("spec") or {}).get("version"),
            "created": u["metadata"].get("creationTimestamp"),
            "labels_state": u["metadata"].get("labels", {}).get("harvesterhci.io/upgradeState"),
            "conditions": [f"{c['type']}={c['status']} {c.get('reason', '')}".strip() for c in st.get("conditions") or []],
        })
    return out


def alerts(b: Bundle) -> list[dict]:
    p = b.root / "prometheus-alerts.json"
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text())
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = data.get("data", {}).get("alerts", data.get("alerts", []))
    groups: dict[tuple, dict] = {}
    for a in data or []:
        lab = a.get("Labels") or a.get("labels") or {}
        state = a.get("State") or a.get("state")
        sev = lab.get("severity", "")
        if state != "firing" or sev in ("none", "info"):
            continue
        key = (lab.get("alertname"), sev)
        g = groups.setdefault(key, {"alert": key[0], "severity": sev, "count": 0, "since": "",
                                    "example": (a.get("Annotations") or a.get("annotations") or {}).get("description", "")[:250]})
        g["count"] += 1
        act = a.get("activeAt") or ""
        if not g["since"] or act < g["since"]:
            g["since"] = act
    return sorted(groups.values(), key=lambda g: (g["severity"] != "critical", -g["count"]))


def bundle_errors(b: Bundle) -> int:
    p = b.root / "bundleGenerationError.log"
    return sum(1 for _ in open(p, errors="replace")) if p.exists() else 0


def collect(b: Bundle) -> dict:
    return {
        "bundle": {"created_at": b.created_at, "name": b.metadata.get("bundlename"),
                   "description": b.metadata.get("issuedescription"), "generation_errors": bundle_errors(b)},
        "versions": b.versions,
        "nodes": nodes(b),
        "vms": vms(b),
        "migrations": migrations(b),
        "longhorn": longhorn(b),
        "unhealthy_pods": unhealthy_pods(b),
        "warning_events": warning_events(b),
        "upgrades": upgrades(b),
        "firing_alerts": alerts(b),
    }


def summarize(f: dict, max_chars: int = 12000) -> str:
    """Compact Markdown view of the facts for the prompt."""
    L = []
    v = f["versions"]
    L.append(f"Bundle generated at {f['bundle']['created_at']} (all times UTC).")
    L.append("Versions: " + ", ".join(f"{k}={v[k]}" for k in ("harvester", "harvester_node_release", "kubernetes", "rancher", "kubevirt", "os") if k in v))
    if v.get("harvester_node_release") and v.get("harvester_node_release") != v.get("harvester"):
        L.append("NOTE: cluster version (server-version) differs from the node release file: an upgrade may be in progress.")
    if f.get("correlations"):
        from .correlate import summarize as corr_summary
        corr = corr_summary(f["correlations"], max_chars=max(3000, max_chars // 2))
        if "\n" in corr.strip():  # header only: nothing correlated, leave it out
            L.append("\n" + corr)
    L.append(f"\n## Nodes ({len(f['nodes'])})")
    for n in f["nodes"]:
        flags = []
        if n["ready"] != "True":
            flags.append(f"NOT READY since {n['ready_since']}")
        if n["unschedulable"]:
            flags.append("cordoned")
        if n["maintenance"]:
            flags.append(f"maintenance={n['maintenance']}")
        if n["bad_conditions"]:
            flags.append(" ".join(n["bad_conditions"]))
        L.append(f"- {n['name']} [{','.join(n['roles']) or 'worker'}] {'; '.join(flags) or 'Ready'}")
    vm = f["vms"]
    L.append(f"\n## VMs: {vm['count']} total, by status {vm['by_status']}")
    for r in vm["not_running_or_stopped"][:30]:
        L.append(f"- {r['vm']} status={r['status']} node={r['node']} vmi={r['vmi_phase']} {r.get('conditions', '')}")
    if f["migrations"]:
        L.append(f"\n## Live migrations ({len(f['migrations'])})")
        for m in f["migrations"][-15:]:
            L.append(f"- {m['name']} phase={m['phase']} {m['source']}->{m['target']} start={m['start']} end={m['end']}"
                     + (f" failure={m['failureReason']}" if m["failureReason"] else ""))
    lh = f["longhorn"]
    L.append(f"\n## Longhorn: volumes by state/robustness {lh['volumes_by_state']}")
    for x in lh["unhealthy_volumes"][:25]:
        L.append(f"- {x['volume']} {x['state']}/{x['robustness']} node={x['node']} pvc={x['pvc']}")
    if lh["failed_replicas"]:
        L.append(f"Failed replicas: {len(lh['failed_replicas'])} (latest: "
                 + ", ".join(f"{r['volume']}@{r['node']} {r['failedAt']}"
                             for r in sorted(lh['failed_replicas'], key=lambda r: r['failedAt'])[-5:]) + ")")
    for n in lh["unhealthy_nodes"]:
        L.append(f"- longhorn node {n['node']}: {n['conditions']}")
    if f["upgrades"]:
        L.append("\n## Harvester upgrades")
        for u in f["upgrades"]:
            L.append(f"- {u['name']} -> {u['version']} created={u['created']} state={u['labels_state']} {u['conditions']}")
    L.append(f"\n## Unhealthy pods ({len(f['unhealthy_pods'])})")
    for p in f["unhealthy_pods"][:30]:
        L.append(f"- {p['pod']} on {p['node']}: {'; '.join(p['issues'])}")
    L.append("\n## Warning events (grouped, most recent first)")
    for e in f["warning_events"][:25]:
        L.append(f"- {e['last']} {e['reason']} {e['object']} x{e['count']}: {e['message']}")
    if f["firing_alerts"]:
        L.append("\n## Firing Prometheus alerts (severity >= warning)")
        for a in f["firing_alerts"][:20]:
            L.append(f"- {a['alert']} [{a['severity']}] x{a['count']} since {a['since']}: {a['example']}")
    text = "\n".join(L)
    return text if len(text) <= max_chars else text[:max_chars] + "\n[... truncated: use tools for details]"


def write(f: dict, path: Path) -> None:
    path.write_text(json.dumps(f, indent=2, ensure_ascii=False, default=str))
