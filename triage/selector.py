"""Pick troubleshooting playbooks locally, from facts and case text (no LLM call)."""

from __future__ import annotations

import re

from .bundle import Bundle

RULES: list[tuple[str, str]] = [
    # (skill name, keyword regex on the case text)
    ("harvester-upgrade-failures", r"upgrad"),
    ("harvester-upgrade-v2-failures", r"upgrade ?plan|upgrade-manager"),
    ("harvester-maintenance-mode-failure", r"maintenance|drain|cordon|evict"),
    ("harvester-vm-failure", r"\bvms?\b|virtual machine|crash|migrat|boot|guest|freez|pause"),
    ("harvester-longhorn-failure", r"volume|disk|storage|longhorn|replica|backing image|i/o|degraded|faulted"),
    ("harvester-managedchart-failure", r"managedchart|managed chart|fleet|bundle deployment"),
]


def select(b: Bundle, facts: dict, case_text: str, available: set[str],
           max_skills: int = 3) -> list[tuple[str, str]]:
    """Return [(skill, reason)] ordered by relevance."""
    text = case_text.lower()
    scores: dict[str, float] = {}
    reasons: dict[str, list[str]] = {}

    def vote(skill: str, weight: float, reason: str) -> None:
        if skill in available:
            scores[skill] = scores.get(skill, 0) + weight
            reasons.setdefault(skill, []).append(reason)

    for skill, rx in RULES:
        if re.search(rx, text):
            vote(skill, 2, "mentioned in the case")

    v = facts.get("versions", {})
    ups = [u for u in facts.get("upgrades", []) if u.get("labels_state") not in ("Succeeded", None)]
    if ups:
        vote("harvester-upgrade-failures", 3, f"upgrade {ups[0]['name']} in state {ups[0]['labels_state']}")
    if v.get("harvester_node_release") and v.get("harvester_node_release") != v.get("harvester"):
        vote("harvester-upgrade-failures", 1, "node release differs from cluster version")
    if b.find_resource_files("upgradeplans"):
        vote("harvester-upgrade-v2-failures", 3, "UpgradePlan objects present")

    cordoned = [n["name"] for n in facts.get("nodes", []) if n.get("unschedulable") or n.get("maintenance")]
    if cordoned:
        vote("harvester-maintenance-mode-failure", 2, f"cordoned/maintenance nodes: {', '.join(cordoned[:3])}")
    if any(n.get("ready") != "True" for n in facts.get("nodes", [])):
        vote("harvester-maintenance-mode-failure", 0.5, "node not ready")

    vms = facts.get("vms", {})
    if vms.get("not_running_or_stopped"):
        vote("harvester-vm-failure", 3, f"{len(vms['not_running_or_stopped'])} VMs not Running/Stopped")
    if any(m.get("phase") == "Failed" for m in facts.get("migrations", [])):
        vote("harvester-vm-failure", 1, "failed live migrations")

    lh = facts.get("longhorn", {})
    if lh.get("unhealthy_volumes"):
        vote("harvester-longhorn-failure", 3, f"{len(lh['unhealthy_volumes'])} unhealthy volumes")
    if lh.get("failed_replicas"):
        vote("harvester-longhorn-failure", 1, f"{len(lh['failed_replicas'])} failed replicas")

    ranked = sorted(scores, key=lambda s: -scores[s])[:max_skills]
    return [(s, "; ".join(reasons[s])) for s in ranked]
