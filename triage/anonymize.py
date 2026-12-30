"""In-flight bidirectional anonymization and tool call proxy.

Replaces customer identifiers (nodes, VMs, tenant namespaces, IPs) with generic
placeholders before sending prompts to external LLMs, proxies tool calls, and
reverse-maps the structured response so the final report contains real names.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .bundle import Bundle

SYSTEM_NAMESPACES = (
    "cattle-", "kube-", "harvester-", "longhorn-", "fleet-", "default", "monitoring"
)

IPV4_RE = re.compile(r"\b(?!(?:127\.0\.0\.1|0\.0\.0\.0)\b)(?:\d{1,3}\.){3}\d{1,3}\b")

COMMON_DOMAINS = {
    "cluster.local", "k8s.io", "kubernetes.io", "github.com", "suse.com",
    "rancher.io", "harvesterhci.io", "longhorn.io", "google.com", "quay.io",
    "docker.io", "docker.com", "gcr.io", "registry.k8s.io"
}

DOMAIN_RE = re.compile(
    r"\b[a-zA-Z0-9][-a-zA-Z0-9]{1,62}\.(?:corp|internal|lan|local|intra|private|[a-z]{2,6})\b",
    re.I
)


@dataclass
class Anonymizer:
    real_to_anon: dict[str, str] = field(default_factory=dict)
    anon_to_real: dict[str, str] = field(default_factory=dict)
    _real_rx: re.Pattern | None = None
    _anon_rx: re.Pattern | None = None

    def __post_init__(self) -> None:
        self._compile()

    def _compile(self) -> None:
        if self.real_to_anon:
            pats = [re.escape(k) for k in sorted(self.real_to_anon.keys(), key=len, reverse=True)]
            self._real_rx = re.compile(r"(?<![A-Za-z0-9_-])(?:" + "|".join(pats) + r")(?![A-Za-z0-9_-])", re.I)
        else:
            self._real_rx = None

        if self.anon_to_real:
            pats = [re.escape(k) for k in sorted(self.anon_to_real.keys(), key=len, reverse=True)]
            self._anon_rx = re.compile(r"(?<![A-Za-z0-9_-])(?:" + "|".join(pats) + r")(?![A-Za-z0-9_-])", re.I)
        else:
            self._anon_rx = None

    def add(self, real: str, anon: str) -> None:
        real_clean = real.strip()
        anon_clean = anon.strip()
        if len(real_clean) >= 2 and real_clean.lower() != anon_clean.lower():
            self.real_to_anon[real_clean] = anon_clean
            self.anon_to_real[anon_clean] = real_clean
            self._compile()

    def anonymize_text(self, text: str) -> str:
        if not text or not self._real_rx:
            return text
        def repl(m: re.Match) -> str:
            val = m.group(0)
            for k, v in self.real_to_anon.items():
                if k.lower() == val.lower():
                    return v
            return val
        return self._real_rx.sub(repl, text)

    def deanonymize_text(self, text: str) -> str:
        if not text or not self._anon_rx:
            return text
        def repl(m: re.Match) -> str:
            val = m.group(0)
            for k, v in self.anon_to_real.items():
                if k.lower() == val.lower():
                    return v
            return val
        return self._anon_rx.sub(repl, text)

    def deanonymize_obj(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.deanonymize_text(obj)
        if isinstance(obj, dict):
            return {
                (self.deanonymize_text(k) if isinstance(k, str) else k): self.deanonymize_obj(v)
                for k, v in obj.items()
            }
        if isinstance(obj, list):
            return [self.deanonymize_obj(x) for x in obj]
        return obj

    def to_dict(self) -> dict[str, str]:
        return dict(self.real_to_anon)

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(self.real_to_anon, indent=2, ensure_ascii=False))


class AnonymizedToolBox:
    """Proxy around ToolBox that translates args (anon -> real) and results (real -> anon)."""

    def __init__(self, tools: Any, anonymizer: Anonymizer):
        self.tools = tools
        self.anonymizer = anonymizer

    def schemas(self) -> list[dict]:
        return self.tools.schemas()

    def call(self, name: str, args: Any) -> str:
        real_args = self.anonymizer.deanonymize_obj(args)
        raw_result = self.tools.call(name, real_args)
        return self.anonymizer.anonymize_text(raw_result)

    def __getattr__(self, item: str) -> Any:
        return getattr(self.tools, item)


def build_anonymizer(bundle: Bundle, case_text: str = "") -> Anonymizer:
    anon = Anonymizer()

    # 1. Nodes (e.g. prod-server-01 -> node-01)
    for i, node in enumerate(sorted(bundle.nodes), 1):
        anon.add(node, f"node-{i:02d}")

    # 2. Virtual machines and VMIs (e.g. db-worker-01 -> vm-01)
    vm_names = set()
    for kind in ("virtualmachines", "virtualmachineinstances"):
        for vm in bundle.items(kind):
            name = vm.get("metadata", {}).get("name")
            if name:
                vm_names.add(name)
    for i, vm in enumerate(sorted(vm_names), 1):
        anon.add(vm, f"vm-{i:02d}")

    # 3. Tenant namespaces (non-system namespaces -> tenant-a, tenant-b...)
    tenant_namespaces = set()
    for rf in bundle.resources:
        ns = rf.namespace
        if ns and not any(ns.startswith(sys) for sys in SYSTEM_NAMESPACES):
            tenant_namespaces.add(ns)
    for i, ns in enumerate(sorted(tenant_namespaces)):
        anon.add(ns, f"tenant-{chr(ord('a') + (i % 26))}")

    # 4. User pods in tenant namespaces
    pod_names = set()
    for pod in bundle.items("pods"):
        ns = pod.get("metadata", {}).get("namespace")
        if ns in tenant_namespaces:
            name = pod.get("metadata", {}).get("name")
            if name and not name.startswith("virt-launcher-"):
                pod_names.add(name)
    for i, p in enumerate(sorted(pod_names), 1):
        anon.add(p, f"app-pod-{i:02d}")

    # 5. IP addresses
    ips = set()
    if case_text:
        ips.update(IPV4_RE.findall(case_text))
    for n in bundle.items("nodes"):
        for addr in (n.get("status") or {}).get("addresses") or []:
            ip_val = addr.get("address")
            if ip_val and IPV4_RE.match(ip_val):
                ips.add(ip_val)
    for i, ip in enumerate(sorted(ips), 1):
        anon.add(ip, f"192.168.10.{10 + i}")

    # 6. Customer corporate domains (e.g. company.corp, internal.lan -> customer.local)
    raw_text = (case_text or "") + " " + json.dumps(bundle.metadata or {})
    found_domains = set()
    for d in DOMAIN_RE.findall(raw_text):
        d_lower = d.lower()
        if d_lower not in COMMON_DOMAINS and not d_lower.endswith((".cluster.local", ".k8s.io")):
            found_domains.add(d)
    for i, d in enumerate(sorted(found_domains), 1):
        anon.add(d, f"customer-{i}.local" if len(found_domains) > 1 else "customer.local")

    return anon
