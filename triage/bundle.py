"""Open a Harvester support bundle and index its contents.

Layout produced by rancher/support-bundle-kit:

    metadata.yaml, bundleGenerationError.log, prometheus-alerts.json
    yamls/cluster/<group>/<version>/<plural>.yaml           (or yamls/cluster/v1/...)
    yamls/namespaced/<ns>/<group>/<version>/<plural>.yaml   (or .../<ns>/v1/...)
    logs/<ns>/<pod>/<container>.log
    nodes/<node>.zip  ->  <node>/logs/*.log, <node>/configs/...
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

try:  # libyaml is ~10x faster on big pods.yaml files
    _Loader = yaml.CSafeLoader
except AttributeError:  # pragma: no cover
    _Loader = yaml.SafeLoader


def _safe_extract(zf: zipfile.ZipFile, dest: Path) -> None:
    """Extract a zip refusing absolute paths and '..' (zip slip)."""
    dest = dest.resolve()
    for member in zf.infolist():
        target = (dest / member.filename).resolve()
        if not target.is_relative_to(dest):
            raise ValueError(f"unsafe path in archive: {member.filename}")
    zf.extractall(dest)


@lru_cache(maxsize=256)
def load_yaml(path: Path) -> Any:
    with open(path, "rb") as fh:
        return yaml.load(fh, Loader=_Loader)


@dataclass(frozen=True)
class ResourceFile:
    path: Path
    namespace: str | None  # None for cluster-scoped
    group_version: str  # "v1", "kubevirt.io/v1", ...
    plural: str  # "virtualmachines"

    @property
    def group(self) -> str:
        return self.group_version.rsplit("/", 1)[0] if "/" in self.group_version else ""


@dataclass
class Bundle:
    root: Path
    metadata: dict
    nodes: list[str]
    versions: dict[str, str]
    resources: list[ResourceFile] = field(default_factory=list)

    @property
    def created_at(self) -> str:
        return str(self.metadata.get("bundlecreatedat", ""))

    def rel(self, path: Path) -> str:
        return str(path.relative_to(self.root))

    # ---- resource access -------------------------------------------------

    def find_resource_files(self, resource: str, namespace: str | None = None) -> list[ResourceFile]:
        """Match by plural ('virtualmachines'), plural.group ('volumes.longhorn.io') or kind ('VirtualMachine')."""
        r = resource.lower().strip()
        name, _, group = r.partition(".")
        out = []
        for rf in self.resources:
            if namespace is not None and rf.namespace != namespace:
                continue
            plural = rf.plural.lower()
            if group and not rf.group.lower().startswith(group):
                continue
            if plural == name or plural == name + "s" or plural == name + "es" or plural.rstrip("s") == name.rstrip("s"):
                out.append(rf)
        # "nodes" / "pods" without a group mean the core API, not nodes.longhorn.io or metrics.
        if not group and any(rf.group == "" for rf in out):
            out = [rf for rf in out if rf.group == ""]
        return out

    def items(self, resource: str, namespace: str | None = None) -> list[dict]:
        items: list[dict] = []
        for rf in self.find_resource_files(resource, namespace):
            data = load_yaml(rf.path) or {}
            for it in data.get("items") or []:
                if isinstance(it, dict):
                    items.append(it)
        return items

    def node_log_files(self) -> list[Path]:
        return sorted(p for p in (self.root / "nodes").glob("*/logs/**/*") if p.is_file())


def _index_resources(root: Path) -> list[ResourceFile]:
    out: list[ResourceFile] = []
    ydir = root / "yamls"
    for p in sorted(ydir.rglob("*.yaml")):
        parts = p.relative_to(ydir).parts
        if parts[0] == "cluster":
            ns, rest = None, parts[1:]
        elif parts[0] == "namespaced" and len(parts) >= 3:
            ns, rest = parts[1], parts[2:]
        else:
            continue
        gv = "/".join(rest[:-1])
        out.append(ResourceFile(p, ns, gv, p.stem))
    return out


def _detect_versions(root: Path, metadata: dict) -> dict[str, str]:
    versions: dict[str, str] = {}
    for rel in sorted((root / "nodes").glob("*/configs/etc/harvester-release.yaml")):
        data = load_yaml(rel) or {}
        versions.update({k: str(v) for k, v in data.items()})
        if "harvester" in versions:
            versions["harvester_node_release"] = versions["harvester"]
        break
    if metadata.get("kubernetesversion"):
        versions.setdefault("kubernetes", str(metadata["kubernetesversion"]))
    # server-version setting is the authoritative running Harvester version
    settings = root / "yamls/cluster/harvesterhci.io/v1beta1/settings.yaml"
    if settings.exists():
        for it in (load_yaml(settings) or {}).get("items") or []:
            if it.get("metadata", {}).get("name") == "server-version" and it.get("value"):
                versions["harvester"] = str(it["value"])
    return versions


def open_bundle(src: Path, workdir: Path) -> Bundle:
    """Accept a .zip or an already extracted directory. Node zips are extracted in place."""
    src = src.expanduser().resolve()
    if src.is_file():
        dest = workdir / "bundle"
        if not dest.exists():
            dest.mkdir(parents=True)
            with zipfile.ZipFile(src) as zf:
                _safe_extract(zf, dest)
        search = dest
    else:
        search = src

    meta_files = sorted(search.rglob("metadata.yaml"), key=lambda p: len(p.parts))
    if not meta_files:
        raise FileNotFoundError(f"no metadata.yaml found under {search}: not a support bundle?")
    root = meta_files[0].parent
    metadata = load_yaml(meta_files[0]) or {}

    nodes = []
    for z in sorted((root / "nodes").glob("*.zip")):
        node = z.stem
        nodes.append(node)
        if not (root / "nodes" / node).exists():
            with zipfile.ZipFile(z) as zf:
                _safe_extract(zf, root / "nodes")

    return Bundle(
        root=root,
        metadata=metadata,
        nodes=nodes,
        versions=_detect_versions(root, metadata),
        resources=_index_resources(root),
    )


def mapping_tokens(path: Path) -> set[str]:
    """Customer values from a harvester-bundle-sanitizer mapping.tsv (original<TAB>replacement...)."""
    out = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        original = line.split("\t", 1)[0].strip()
        if len(original) >= 3:
            out.add(original)
    return out


def sensitive_tokens(b: Bundle, mapping: Path | None = None) -> set[str]:
    """Names that identify the customer: node names, tenant namespaces, VM names.

    Used to keep customer identifiers out of queries sent to external services.
    With a harvester-bundle-sanitizer mapping.tsv the much richer discovery of
    that tool (domains, hosts, IPs, emails, images, ...) is added on top.
    """
    toks = set(b.nodes)
    if mapping and mapping.exists():
        toks |= mapping_tokens(mapping)
    for rf in b.resources:
        if rf.namespace and not rf.namespace.startswith(("cattle-", "kube-", "harvester-", "longhorn-", "fleet-")):
            toks.add(rf.namespace)
    for vm in b.items("virtualmachines"):
        n = vm.get("metadata", {}).get("name")
        if n:
            toks.add(n)
    return {t for t in toks if len(t) >= 3}
