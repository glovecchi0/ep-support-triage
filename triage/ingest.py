"""Stage 0: open the bundle and produce facts + timeline, without any LLM."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import correlate, evidence
from . import facts as facts_mod
from . import timeline as tl
from .bundle import Bundle, open_bundle


@dataclass
class Ingested:
    bundle: Bundle
    facts: dict
    timeline: list[dict]
    signatures: list[evidence.Sig]


def ingest(src: Path, workdir: Path) -> Ingested:
    workdir.mkdir(parents=True, exist_ok=True)
    b = open_bundle(src, workdir)
    f = facts_mod.collect(b)
    t = tl.build_timeline(b)
    sigs = evidence.collect(b)
    evidence.write(sigs, b.created_at, workdir / "signatures.json")
    f["correlations"] = correlate.collect(b, sigs)
    facts_mod.write(f, workdir / "facts.json")
    tl.write_timeline(t, workdir / "timeline.jsonl")
    (workdir / "facts.md").write_text(facts_mod.summarize(f, max_chars=10**9))
    return Ingested(b, f, t, sigs)
