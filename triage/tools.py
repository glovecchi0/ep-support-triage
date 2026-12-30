"""Tools the agent can call. All of them are read-only.

File tools are confined to the extracted bundle. Source tools read the local
Harvester checkout at the git tag matching the bundle version. The only
external call is the GitHub issue search, guarded against customer identifiers.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from . import timeline as tl
from .bundle import Bundle
from .config import Config
from .skills import Skill


# GNU grep if available (macOS: `brew install grep` gives ggrep); BSD grep is much slower.
GREP = shutil.which("ggrep") or "grep"


def _strip_noise(obj: Any) -> Any:
    """Drop managedFields and last-applied annotations: large and useless for triage."""
    if isinstance(obj, dict):
        meta = obj.get("metadata")
        if isinstance(meta, dict):
            meta.pop("managedFields", None)
            ann = meta.get("annotations")
            if isinstance(ann, dict):
                ann.pop("kubectl.kubernetes.io/last-applied-configuration", None)
        return {k: _strip_noise(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_strip_noise(v) for v in obj]
    return obj


def _status_brief(it: dict) -> str:
    st = it.get("status") or {}
    label_state = (it.get("metadata", {}).get("labels") or {}).get("harvesterhci.io/upgradeState")
    if label_state:
        return f"upgradeState={label_state}"
    for key in ("printableStatus", "phase", "state", "robustness"):
        if key in st:
            extra = f"/{st['robustness']}" if key == "state" and "robustness" in st else ""
            return f"{st[key]}{extra}"
    for c in st.get("conditions") or []:
        if c.get("type") == "Ready":
            return f"Ready={c.get('status')}"
    return ""


@dataclass
class ToolBox:
    cfg: Config
    bundle: Bundle
    timeline: list[dict]
    skills: dict[str, Skill]
    blocked_tokens: set[str] = field(default_factory=set)
    loaded_skills: list[str] = field(default_factory=list)

    # ------------------------------------------------------------------ helpers

    def _limit(self, text: str) -> str:
        n = self.cfg.tool_output_chars
        if len(text) <= n:
            return text
        return text[:n] + f"\n[... truncated {len(text) - n} chars: narrow the query, use offset/limit or a pattern]"

    def _path(self, rel: str) -> Path:
        p = (self.bundle.root / (rel or ".").lstrip("/")).resolve()
        if not p.is_relative_to(self.bundle.root.resolve()):
            raise ValueError("path outside the support bundle")
        if not p.exists():
            raise FileNotFoundError(f"{rel} does not exist (use list_dir)")
        return p

    @property
    def harvester_ref(self) -> str:
        v = self.bundle.versions.get("harvester", "")
        return v if v.startswith("v") else f"v{v}" if v else "HEAD"

    # ------------------------------------------------------------------ tools

    def list_dir(self, path: str = ".") -> str:
        p = self._path(path)
        if p.is_file():
            return f"{path} is a file ({p.stat().st_size} bytes)"
        rows = []
        for c in sorted(p.iterdir()):
            if c.is_dir():
                rows.append(f"{c.name}/  ({sum(1 for _ in c.iterdir())} entries)")
            else:
                rows.append(f"{c.name}  ({c.stat().st_size} bytes)")
        return self._limit("\n".join(rows) or "(empty)")

    def read_file(self, path: str, offset: int = 1, limit: int = 200) -> str:
        p = self._path(path)
        if p.is_dir():
            return self.list_dir(path)
        limit = max(1, min(int(limit), 500))
        offset = max(1, int(offset))
        out, total = [], 0
        with open(p, errors="replace") as fh:
            for i, line in enumerate(fh, 1):
                total = i
                if offset <= i < offset + limit:
                    out.append(f"{i}: {line.rstrip()[:600]}")
        head = f"{path} lines {offset}-{min(offset + limit - 1, total)} of {total}\n"
        return self._limit(head + "\n".join(out))

    def tail_file(self, path: str, lines: int = 100) -> str:
        p = self._path(path)
        total = sum(1 for _ in open(p, errors="replace"))
        return self.read_file(path, offset=max(1, total - int(lines) + 1), limit=lines)

    def grep(self, pattern: str, path: str = ".", ignore_case: bool = True, max_matches: int = 60) -> str:
        p = self._path(path)
        args = [GREP, "-r", "-n", "-E", "-I", "-s"]
        if ignore_case:
            args.append("-i")
        args += ["-m", "20", "--", pattern, str(p)]  # max 20 hits per file
        try:
            res = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=120)
        except subprocess.TimeoutExpired:
            return "grep timed out: narrow the path"
        root = str(self.bundle.root) + "/"
        lines = [ln.replace(root, "")[:500] for ln in res.stdout.splitlines()]
        if not lines:
            return f"no matches for /{pattern}/ in {path}"
        shown = lines[: int(max_matches)]
        more = f"\n[{len(lines) - len(shown)} more matches not shown]" if len(lines) > len(shown) else ""
        return self._limit("\n".join(shown) + more)

    def list_resource_types(self, namespace: str = "") -> str:
        rows = []
        for rf in self.bundle.resources:
            if namespace and rf.namespace != namespace:
                continue
            gv = rf.group or "core"
            rows.append(f"{rf.plural}.{gv}" + (f"  ns={rf.namespace}" if rf.namespace else "  (cluster)"))
        return self._limit("\n".join(sorted(set(rows))))

    def get_resources(self, resource: str, namespace: str = "", name: str = "", full: bool = False) -> str:
        files = self.bundle.find_resource_files(resource, namespace or None)
        if not files:
            return f"no resource files match '{resource}' (use list_resource_types)"
        items = self.bundle.items(resource, namespace or None)
        if name:
            items = [i for i in items if name in (i.get("metadata", {}).get("name") or "")]
        if not items:
            return "no matching objects"
        if len(items) > 1 and not full:
            rows = [f"{len(items)} objects (pass name=... or full=true for YAML):"]
            for it in items[:150]:
                m = it.get("metadata", {})
                rows.append(f"- {(m.get('namespace') + '/') if m.get('namespace') else ''}{m.get('name')}  "
                            f"{_status_brief(it)}  created={m.get('creationTimestamp')}")
            return self._limit("\n".join(rows))
        docs = [yaml.safe_dump(_strip_noise(it), sort_keys=False, width=200) for it in items[:10]]
        return self._limit("\n---\n".join(docs))

    def query_timeline(self, contains: str = "", since: str = "", until: str = "",
                       severity: str = "", limit: int = 80) -> str:
        try:
            rows = tl.query(self.timeline, contains, since, until, severity, min(int(limit), 200))
        except re.error as exc:
            return f"invalid regex: {exc}"
        return self._limit(tl.fmt(rows) or "no timeline entries match")

    def load_skill(self, name: str) -> str:
        s = self.skills.get(name)
        if not s:
            return f"unknown skill '{name}'. Available: {', '.join(self.skills)}"
        if name not in self.loaded_skills:
            self.loaded_skills.append(name)
        return self._limit(
            f"# Skill {name}\nNote: commands like `kubectl get X -n NS` map to get_resources(resource=X, namespace=NS); "
            f"pod logs are under logs/<ns>/<pod>/; node logs under nodes/<node>/logs/.\n\n{s.body()}")

    def kubectl(self, args: str) -> str:
        """Read-only kubectl against the support-bundle-kit simulator, if configured."""
        if not self.cfg.sim_kubeconfig:
            return "simulator not configured: use get_resources / read_file instead"
        argv = shlex.split(args)
        if not argv or argv[0] not in {"get", "describe", "logs", "api-resources", "explain", "top"}:
            return "only read-only verbs are allowed: get, describe, logs, api-resources, explain"
        if any(a in ("--kubeconfig", "--context", "--server", "-s") or a.startswith("--kubeconfig=") for a in argv):
            return "kubeconfig/context/server flags are not allowed"
        res = subprocess.run(["kubectl", "--kubeconfig", self.cfg.sim_kubeconfig, *argv],
                             capture_output=True, text=True, errors="replace", timeout=60)
        return self._limit((res.stdout + res.stderr).strip() or "(no output)")

    UPSTREAM_REPOS = {"harvester": "harvester/harvester", "longhorn": "longhorn/longhorn",
                      "kubevirt": "kubevirt/kubevirt", "rancher": "rancher/rancher", "rke2": "rancher/rke2"}

    def search_upstream_issues(self, query: str, state: str = "all", repo: str = "harvester") -> str:
        if not self.cfg.allow_upstream_search:
            return "upstream search disabled"
        full = self.UPSTREAM_REPOS.get((repo or "harvester").lower().split("/")[-1])
        if not full:
            return f"unknown repo {repo!r}; use one of: {', '.join(self.UPSTREAM_REPOS)}"
        low = query.lower()
        leaked = sorted(t for t in self.blocked_tokens if t.lower() in low)
        if leaked or re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", query):
            return ("query refused: it contains customer identifiers or IPs "
                    f"({', '.join(leaked[:5]) or 'IP address'}). Use generic terms: component, error text, version.")
        q = f"{query} repo:{full} is:issue" + ("" if state == "all" else f" is:{state}")
        url = "https://api.github.com/search/issues?" + urllib.parse.urlencode({"q": q, "per_page": 8})
        req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                                   "User-Agent": "ep-support-triage"})
        if self.cfg.github_token:
            req.add_header("Authorization", f"Bearer {self.cfg.github_token}")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.load(r)
        except Exception as exc:  # network, rate limit
            return f"search failed: {exc}"
        rows = []
        for it in data.get("items", []):
            labels = ",".join(l["name"] for l in it.get("labels", []))[:120]
            body = re.sub(r"\s+", " ", it.get("body") or "")[:300]
            rows.append(f"#{it['number']} [{it['state']}] {it['title']}\n  {it['html_url']}  labels={labels}\n  {body}")
        return self._limit("\n".join(rows) or "no issues found")

    DOC_SOURCES = {
        "harvester": {
            "app_id": "U7QCSJFCWR",
            "api_key": "954c1b1327687e818ef6930a5e8f8770",
            "index": "harvester",
            "name": "Harvester Docs (docs.harvesterhci.io)",
        },
        "longhorn": {
            "app_id": "TS07WNTQHJ",
            "api_key": "9e0cd43a8301a11f0ede922e0cb66625",
            "index": "longhorn",
            "name": "Longhorn Docs (longhorn.io/docs)",
        },
    }

    def search_docs(self, query: str, source: str = "harvester") -> str:
        if not self.cfg.allow_upstream_search:
            return "upstream search disabled"
        src_key = (source or "harvester").lower().strip()
        low = query.lower()
        leaked = sorted(t for t in self.blocked_tokens if t.lower() in low)
        if leaked or re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", query):
            return ("query refused: it contains customer identifiers or IPs "
                    f"({', '.join(leaked[:5]) or 'IP address'}). Use generic terms: component, error text, version.")
        cfg = self.DOC_SOURCES.get(src_key)
        if not cfg:
            return f"unknown source {source!r}; use one of: {', '.join(self.DOC_SOURCES)}"
        app_id, index, name = cfg["app_id"], cfg["index"], cfg["name"]
        url = f"https://{app_id}-dsn.algolia.net/1/indexes/{index}/query"
        payload = json.dumps({"query": query, "hitsPerPage": 5}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={
            "X-Algolia-Application-Id": app_id,
            "X-Algolia-API-Key": cfg["api_key"],
            "Content-Type": "application/json",
            "User-Agent": "ep-support-triage",
        })
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.load(r)
        except Exception as exc:
            return f"doc search failed: {exc}"
        rows = []
        for h in data.get("hits", []):
            hie = h.get("hierarchy", {})
            title = " > ".join(filter(None, [hie.get(f"lvl{i}") for i in range(4)]))
            link = h.get("url", "")
            snippet = re.sub(r"<[^>]+>", "", h.get("content") or "").strip()[:200]
            rows.append(f"- {title}\n  {link}\n  {snippet}" if snippet else f"- {title}\n  {link}")
        return self._limit(f"({name})\n" + ("\n".join(rows) or "no documentation pages found"))

    def search_harvester_source(self, pattern: str, path: str = "pkg") -> str:
        src = self.cfg.harvester_src
        if not (src / ".git").exists():
            return f"harvester source not available at {src}"
        ref = self.harvester_ref
        if subprocess.run(["git", "-C", str(src), "rev-parse", "-q", "--verify", f"{ref}^{{commit}}"],
                          capture_output=True).returncode != 0:
            ref = "HEAD"
        res = subprocess.run(["git", "-C", str(src), "grep", "-n", "-I", "-E", "--max-count=5", pattern, ref,
                              "--", path, ":!vendor", ":!*_test.go"],
                             capture_output=True, text=True, errors="replace", timeout=60)
        out = "\n".join(res.stdout.splitlines()[:60])
        return self._limit(f"(harvester source at {ref})\n" + (out or "no matches"))

    def read_harvester_source(self, path: str, offset: int = 1, limit: int = 150) -> str:
        src = self.cfg.harvester_src
        ref = self.harvester_ref
        res = subprocess.run(["git", "-C", str(src), "show", f"{ref}:{path}"],
                             capture_output=True, text=True, errors="replace", timeout=30)
        if res.returncode != 0:
            res = subprocess.run(["git", "-C", str(src), "show", f"HEAD:{path}"],
                                 capture_output=True, text=True, errors="replace", timeout=30)
            ref = "HEAD"
        lines = res.stdout.splitlines()
        offset, limit = max(1, int(offset)), min(int(limit), 400)
        body = "\n".join(f"{i}: {l}" for i, l in enumerate(lines[offset - 1: offset - 1 + limit], offset))
        return self._limit(f"{path}@{ref} ({len(lines)} lines)\n{body}" if lines else f"cannot read {path}")

    # ------------------------------------------------------------------ registry

    def registry(self) -> dict[str, tuple[Callable[..., str], dict]]:
        S = lambda **props: {"type": "object", "properties": props,  # noqa: E731
                             "required": [k for k, v in props.items() if v.pop("required", False)]}
        str_ = lambda d, req=False: {"type": "string", "description": d, "required": req}  # noqa: E731
        int_ = lambda d: {"type": "integer", "description": d}  # noqa: E731
        reg: dict[str, tuple[Callable[..., str], dict]] = {
            "list_dir": (self.list_dir, {"description": "List a directory of the support bundle.",
                                         "parameters": S(path=str_("path relative to bundle root, e.g. logs/harvester-system"))}),
            "read_file": (self.read_file, {"description": "Read lines of a bundle file.",
                                           "parameters": S(path=str_("file path", True), offset=int_("first line, 1-based"),
                                                           limit=int_("number of lines, max 500"))}),
            "tail_file": (self.tail_file, {"description": "Read the last lines of a bundle file (logs end at bundle time).",
                                           "parameters": S(path=str_("file path", True), lines=int_("lines, max 500"))}),
            "grep": (self.grep, {"description": "Search an extended regex in bundle files (recursive). Returns path:line:text.",
                                 "parameters": S(pattern=str_("POSIX extended regex", True),
                                                 path=str_("file or directory to search, default whole bundle"),
                                                 max_matches=int_("default 60"))}),
            "list_resource_types": (self.list_resource_types, {
                "description": "List the Kubernetes resource types captured in the bundle.",
                "parameters": S(namespace=str_("optional namespace filter"))}),
            "get_resources": (self.get_resources, {
                "description": "Get Kubernetes objects from the bundle YAMLs (like kubectl get). Several objects -> summary table; "
                               "one object or full=true -> YAML.",
                "parameters": S(resource=str_("plural or plural.group, e.g. virtualmachines, volumes.longhorn.io, upgrades.harvesterhci.io", True),
                                namespace=str_("namespace, empty for all"), name=str_("name or substring"),
                                full={"type": "boolean", "description": "return full YAML"})}),
            "query_timeline": (self.query_timeline, {
                "description": "Query the pre-built UTC timeline (events, conditions, restarts, migrations, node log errors).",
                "parameters": S(contains=str_("regex on object/message"), since=str_("ISO time lower bound, e.g. 2026-10-13T00:00:00Z"),
                                until=str_("ISO time upper bound"), severity=str_("error|warning|info|debug"),
                                limit=int_("max rows, default 80"))}),
            "load_skill": (self.load_skill, {"description": "Load a Harvester troubleshooting playbook by name.",
                                             "parameters": S(name=str_("skill name from the catalog", True))}),
            "search_harvester_source": (self.search_harvester_source, {
                "description": "git grep the Harvester source at the bundle's version tag (to understand an error message).",
                "parameters": S(pattern=str_("extended regex, e.g. an error string", True), path=str_("subdirectory, default pkg"))}),
            "read_harvester_source": (self.read_harvester_source, {
                "description": "Read a Harvester source file at the bundle's version tag.",
                "parameters": S(path=str_("repo path, e.g. pkg/controller/master/upgrade/upgrade_controller.go", True),
                                offset=int_("first line"), limit=int_("lines, max 400"))}),
        }
        if self.cfg.allow_upstream_search:
            reg["search_upstream_issues"] = (self.search_upstream_issues, {
                "description": "Search GitHub issues for known bugs in harvester, longhorn, kubevirt, rancher or rke2. "
                               "Use generic terms only (error text, component, exit code, version); customer "
                               "names/IPs are refused. Batch several searches in one turn.",
                "parameters": S(query=str_("search terms", True), state=str_("all|open|closed"),
                                repo=str_("harvester|longhorn|kubevirt|rancher|rke2 (default harvester)"))})
            reg["search_docs"] = (self.search_docs, {
                "description": "Search official documentation for Harvester (docs.harvesterhci.io) or Longhorn (longhorn.io/docs). "
                               "Use generic terms only (feature name, error text, configuration key); customer names/IPs are refused.",
                "parameters": S(query=str_("search terms", True),
                                source=str_("harvester|longhorn (default harvester)"))})
        if self.cfg.sim_kubeconfig:
            reg["kubectl"] = (self.kubectl, {"description": "Read-only kubectl against the bundle simulator.",
                                             "parameters": S(args=str_("e.g. 'get vmi -A -o wide'", True))})
        return reg

    def schemas(self) -> list[dict]:
        return [{"type": "function", "function": {"name": n, **spec}} for n, (_, spec) in self.registry().items()]

    def call(self, name: str, arguments: str | dict) -> str:
        reg = self.registry()
        if name not in reg:
            return f"unknown tool {name}. Available: {', '.join(reg)}"
        try:
            args = json.loads(arguments) if isinstance(arguments, str) and arguments.strip() else (arguments or {})
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
            return reg[name][0](**args)
        except TypeError as exc:
            return f"bad arguments for {name}: {exc}"
        except Exception as exc:  # tool errors go back to the model, not up the stack
            return f"error: {exc.__class__.__name__}: {exc}"
