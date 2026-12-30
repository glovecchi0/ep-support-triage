"""Error signatures: condense hundreds of MB of logs into a short ranked list.

Each error line is reduced to a *signature* (message with ids, numbers, IPs and
volume names replaced by placeholders) and grouped by component. The model
then reads "this error, 1 240 times, from 09:04 to 13:36, on these pods" with
one sample line, instead of the raw logs.
"""

from __future__ import annotations

import bisect
import os
import re
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from datetime import datetime, timedelta
from pathlib import Path

from .bundle import Bundle
from .logparse import iso, iter_lines, parse_k8s_time

# Pre-filter keywords (lowercase, found with str.find), then the precise level check.
KEYWORDS = [
    "error", "fatal", "panic", "fail",
    "timeout", "timed out", "exceeded",
    "oom", "out of memory", "killed process",
    "segfault", "exception", "crash",
    "refused", "rejected", "denied",
    "expired", "corrupt", "unreachable", "hung_task",
]
# Lines with an explicit level are judged by it; lines without one by error words.
LEVEL_ERR_RE = re.compile(
    r'level=(?:error|fatal|panic)\b|"level":\s*"(?:error|fatal|panic)"|^[EF]\d{4} |\[\s*(?:error|fatal)\s*\]'
    r'|\[(?:ERROR|FATAL)\]|\bERROR\b|\bFATAL\b|\bpanic:')
LEVEL_ANY_RE = re.compile(
    r'level=\w+|"level":\s*"\w+"|^[IWEF]\d{4} |\[\s*(?:info|warn|warning|debug|error|fatal)\s*\]'
    r'|\[(?:INFO|WARN|WARNING|DEBUG)\]|\b(?:INFO|WARN|WARNING|DEBUG)\b', re.I)
ERROR_WORD_RE = re.compile(
    r"\b(?:error|failed|failure|fatal|panic|exception|crash|crashed|segfault|"
    r"timeout|timed out|exceeded|out of memory|oom-kill|killed process|"
    r"connection refused|permission denied|certificate has expired|unreachable|hung_task)\b"
    r"(?!\s*[=:]\s*(?:false|nil|<nil>|null|0)\b)", re.I)
KLOG_ERR_LINE_RE = re.compile(r"(?:^|\n)(?:[^\n]{15,50}\s+)?[EF]\d{4}\s")

MSG_RE = re.compile(r'msg="((?:[^"\\]|\\.)*)"')
KLOG_MSG_RE = re.compile(r"^[IWEF]\d{4} [\d:.]+\s+\d+ [^\]]+\] (.*)$")
TS_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z?\s+(?:stdout|stderr)?\s*[FP]?\s*")
JOURNAL_PREFIX_RE = re.compile(r"^[A-Z][a-z]{2} \d{2} [\d:.]+ \S+ [^:]+: ")

NORMALIZERS = [
    (re.compile(r"pvc-[0-9a-f-]{36}(?:-[a-z]-[0-9a-f]{8}|-e-\d+|-r-[0-9a-f]{8})?"), "<pvc>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"), "<uuid>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<ip>"),
    (re.compile(r"\b[0-9a-f]{12,64}\b"), "<hex>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ][\d:.]+Z?\b"), "<time>"),
    (re.compile(r"(?<=-)[a-z0-9]{5}\b"), "<id>"),  # pod/replica suffixes
    (re.compile(r"\b\d+(?:\.\d+)?(?:ms|s|m|h|Gi|Mi|Ki|B)?\b"), "<n>"),
]

POD_HASH_RE = re.compile(r"-(?:[0-9a-f]{8,10}-)?[a-z0-9]{5}$|-[0-9a-f]{32}$")
SKIP_EXTENSIONS = {".gz", ".zip", ".tar", ".tgz", ".xz", ".zst", ".bin", ".iso", ".yaml", ".yml", ".json"}
MAX_FILE_BYTES = 300 * 1024 * 1024


@lru_cache(maxsize=100_000)
def normalize(msg: str, node_rx: re.Pattern | None = None) -> str:
    sig = node_rx.sub("<node>", msg) if node_rx else msg
    for rx, rep in NORMALIZERS:
        sig = rx.sub(rep, sig)
    return sig[:220]


def signature(line: str, node_rx: re.Pattern | None = None) -> tuple[str, str]:
    """Return (signature, readable message) for a log line."""
    m = MSG_RE.search(line)
    if m:
        msg = m.group(1).replace('\\"', '"')
        err = re.search(r'error="((?:[^"\\]|\\.)*)"', line)
        if err and err.group(1) not in msg:
            msg += f" | error={err.group(1)}"
    else:
        k = KLOG_MSG_RE.match(TS_PREFIX_RE.sub("", line))
        msg = k.group(1) if k else JOURNAL_PREFIX_RE.sub("", TS_PREFIX_RE.sub("", line))
    msg = msg.strip()[:400]
    return normalize(msg, node_rx), msg


def component(pod_dir: str) -> str:
    return POD_HASH_RE.sub("", pod_dir)


def _error_lines(text: str) -> list[tuple[int, str]]:
    """(1-based line number, line) of error lines, found fast with str.find and klog regex."""
    low = text.lower()
    starts: set[int] = set()
    for k in KEYWORDS:
        i = low.find(k)
        while i != -1:
            starts.add(low.rfind("\n", 0, i) + 1)
            i = low.find(k, i + 1)
    for m in KLOG_ERR_LINE_RE.finditer(text):
        s = m.start()
        starts.add(s + 1 if text[s] == "\n" else s)
    if not starts:
        return []
    newlines = [m.start() for m in re.finditer("\n", text)] if len(starts) > 50 else None
    out = []
    for s in sorted(starts):
        e = text.find("\n", s)
        line = text[s: e if e != -1 else len(text)]
        core = TS_PREFIX_RE.sub("", JOURNAL_PREFIX_RE.sub("", line))
        if LEVEL_ERR_RE.search(core) or (not LEVEL_ANY_RE.search(core) and ERROR_WORD_RE.search(core)):
            lineno = bisect.bisect_left(newlines, s) + 1 if newlines is not None else text.count("\n", 0, s) + 1
            out.append((lineno, line))
    return out


@dataclass
class Sig:
    scope: str  # "harvester-system/longhorn-manager" or "node:kubelet"
    sig: str
    sample: str
    source: str  # first file:line seen, to read context
    count: int = 0
    first: str = ""
    last: str = ""
    where: set[str] = field(default_factory=set)  # pods or nodes

    def add(self, ts: str, where: str) -> None:
        self.count += 1
        if ts:
            self.first = min(self.first, ts) if self.first else ts
            self.last = max(self.last, ts)
        self.where.add(where)


def _scan_file(kind: str, path: str, rel: str, scope: str, where: str,
               node_pattern: str | None, created_at: str) -> dict[tuple[str, str], Sig]:
    """Signatures of one log file. Top-level so it can run in a worker process."""
    node_rx = re.compile(node_pattern) if node_pattern else None
    out: dict[tuple[str, str], Sig] = {}

    def add(line: str, ts: str, lineno: int) -> None:
        sg, msg = signature(line, node_rx)
        key = (scope, sg)
        if key not in out:
            out[key] = Sig(scope, sg, msg, f"{rel}:{lineno}")
        out[key].add(ts, where)

    text = Path(path).read_text(errors="replace")
    hits = _error_lines(text)
    if not hits:
        return out
    if kind == "pod":  # pod log lines start with RFC3339
        for lineno, line in hits:
            add(line, line[:19] + "Z" if line[:4].isdigit() and line[10:11] == "T" else "", lineno)
    else:  # node logs: journald/klog, year inferred from the bundle date
        anchor = parse_k8s_time(created_at) or datetime.now().astimezone()
        for ll in iter_lines(Path(path), anchor, wanted={n for n, _ in hits}):
            add(ll.text, iso(ll.ts), ll.lineno)
    return out


def collect(b: Bundle, workers: int | None = None) -> list[Sig]:
    # Node names are customer-specific and split one error into many signatures.
    names = set(b.nodes) | {n.get("metadata", {}).get("name", "") for n in b.items("nodes")}
    names = {n for n in names if len(n) >= 3}
    node_pattern = (r"\b(?:" + "|".join(sorted(map(re.escape, names), key=len, reverse=True)) + r")\b") if names else None

    jobs: list[tuple] = []
    # Pod logs: logs/<ns>/<pod>/<container>.log[.N]
    for path in (b.root / "logs").glob("*/*/*"):
        if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            continue
        if path.suffix.lower() in SKIP_EXTENSIONS:
            continue
        ns, pod = path.parts[-3], path.parts[-2]
        container = re.sub(r"\.log(\.\d+)?$", "", path.name)
        scope = f"{ns}/{component(pod)}" + (f"/{container}" if container != component(pod) else "")
        jobs.append(("pod", str(path), b.rel(path), scope, pod))
    # Node service and system logs: all logs collected per node (services, kernel, system, cloud-init, etc.)
    for path in b.node_log_files():
        if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            continue
        if path.suffix.lower() in SKIP_EXTENSIONS:
            continue
        node = path.parts[path.parts.index("nodes") + 1] if "nodes" in path.parts else path.parts[-3]
        stem = re.sub(r"\.log(\.\d+)?$", "", path.name)
        jobs.append(("node", str(path), b.rel(path), f"node:{stem}", node))
    # Bundle generation errors (if any were recorded by support-bundle-kit)
    gen_err = b.root / "bundleGenerationError.log"
    if gen_err.is_file() and 0 < gen_err.stat().st_size <= MAX_FILE_BYTES:
        jobs.append(("bundle", str(gen_err), b.rel(gen_err), "bundle:generation", "bundle"))
    jobs.sort(key=lambda j: -Path(j[1]).stat().st_size)  # big files first: better balance

    args = [(*j, node_pattern, b.created_at) for j in jobs]
    if len(args) < 16 or workers == 1:
        parts = [_scan_file(*a) for a in args]
    else:
        with ProcessPoolExecutor(max_workers=workers or os.cpu_count()) as ex:
            parts = list(ex.map(_scan_file, *zip(*args), chunksize=4))

    merged: dict[tuple[str, str], Sig] = {}
    for part in parts:
        for key, sg in part.items():
            m = merged.get(key)
            if m is None:
                merged[key] = sg
                continue
            m.count += sg.count
            m.where |= sg.where
            m.first = min(x for x in (m.first, sg.first) if x) if (m.first or sg.first) else ""
            m.last = max(m.last, sg.last)
    return list(merged.values())


def rank(sigs: list[Sig], created_at: str, recent_hours: int = 48) -> list[Sig]:
    """Recent errors first (last seen within `recent_hours` of the bundle), then by count."""
    anchor = parse_k8s_time(created_at)
    cutoff = iso(anchor - timedelta(hours=recent_hours)) if anchor else ""
    return sorted(sigs, key=lambda s: (not (s.last and s.last >= cutoff), -s.count))


def render(sigs: list[Sig], created_at: str, max_items: int = 60, max_chars: int = 14000) -> str:
    ranked = rank(sigs, created_at)
    lines = [f"{len(sigs)} distinct error signatures; top {min(max_items, len(ranked))} "
             "(recent first, then by count). Format: count | first..last | scope | where | sample | source"]
    for s in ranked[:max_items]:
        where = ",".join(sorted(s.where)[:3]) + (f" +{len(s.where) - 3}" if len(s.where) > 3 else "")
        lines.append(f"- x{s.count} | {s.first or '?'}..{s.last or '?'} | {s.scope} | {where} | "
                     f"{s.sample[:240]} | {s.source}")
    text = "\n".join(lines)
    return text if len(text) <= max_chars else text[:max_chars] + "\n[... truncated]"


def to_json(sigs: list[Sig]) -> list[dict]:
    return [{"scope": s.scope, "signature": s.sig, "count": s.count, "first": s.first, "last": s.last,
             "where": sorted(s.where), "sample": s.sample, "source": s.source} for s in sigs]


def write(sigs: list[Sig], created_at: str, path: Path) -> None:
    import json
    path.write_text(json.dumps(to_json(rank(sigs, created_at)), indent=1, ensure_ascii=False))
