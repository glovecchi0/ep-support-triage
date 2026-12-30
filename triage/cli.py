"""Command line entry point.

    triage --bundle SB.zip --case case.txt [--out runs/CASE]
    triage --bundle SB.zip --ingest-only        # facts + timeline, no LLM
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from . import skills as skills_mod
from .agent import Case, TriageAgent, make_chat
from .anonymize import build_anonymizer
from .bundle import sensitive_tokens
from .config import Config
from .ingest import ingest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="triage", description="First-pass triage of a Harvester support case")
    ap.add_argument("--bundle", required=True, type=Path, help="support bundle .zip or extracted directory")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--case", type=Path, help="case.txt: everything the customer wrote (subject, description, updates)")
    g.add_argument("--case-text", default="", help="the case as inline text, instead of --case")
    ap.add_argument("--language", default="English", help="language of the customer email draft")
    ap.add_argument("--out", type=Path, help="output directory (default runs/<bundle-name>-<timestamp>)")
    ap.add_argument("--mapping", type=Path,
                    help="optional mapping.tsv: customer values to block from external searches")
    ap.add_argument("--backend", choices=["openai", "gemini-cli"], help="LLM backend (default TRIAGE_BACKEND or gemini-cli)")
    ap.add_argument("--skills-dir", "--skills", type=Path,
                    help="directory with SKILL.md playbooks (default TRIAGE_SKILLS_DIR or ../harvester-support)")
    ap.add_argument("--harvester-src", type=Path,
                    help="path to local harvester git checkout (default TRIAGE_HARVESTER_SRC or ../harvester)")
    ap.add_argument("--no-anonymize", action="store_true",
                    help="disable in-flight anonymization of customer identifiers")
    ap.add_argument("--dry-run", action="store_true",
                    help="build the analysis prompt (prompt.md) and estimate its size, without calling the LLM")
    ap.add_argument("--ingest-only", action="store_true", help="only build facts and timeline (no LLM)")
    args = ap.parse_args(argv)

    case_text = (args.case.read_text() if args.case else args.case_text).strip()
    if not args.ingest_only and not case_text:
        print("error: give --case case.txt (or --case-text), or use --ingest-only", file=sys.stderr)
        return 2

    cfg = Config()
    if args.backend:
        cfg.backend = args.backend
    if args.skills_dir:
        cfg.skills_dir = args.skills_dir.expanduser()
    if args.harvester_src:
        cfg.harvester_src = args.harvester_src.expanduser()
    name = args.bundle.name.removesuffix(".zip")[:60]
    out = args.out or Path("runs") / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}"
    out.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    print(f"[0/2] reading support bundle {args.bundle} ...")
    ing = ingest(args.bundle, out)
    v = ing.bundle.versions
    node_rel = v.get("harvester_node_release")
    ver = v.get("harvester", "?") + (f" (node OS release {node_rel})" if node_rel and node_rel != v.get("harvester") else "")
    print(f"      Harvester {ver}, {len(ing.bundle.nodes)} nodes, "
          f"{len(ing.timeline)} timeline entries, {len(ing.signatures)} error signatures "
          f"({time.time() - t0:.0f}s) -> {out}/")
    if args.ingest_only:
        return 0

    skills = skills_mod.discover(cfg.skills_dir)
    where = "local Gemini CLI (prompts go to Google)" if cfg.backend == "gemini-cli" else cfg.llm_base_url
    print(f"      {len(skills)} skills from {cfg.skills_dir}; model {cfg.model_label} via {where}")
    case = Case(case_text, args.language)
    anonymizer = None if args.no_anonymize else build_anonymizer(ing.bundle, case.text)
    if anonymizer:
        print(f"      in-flight anonymization: {len(anonymizer.real_to_anon)} entities protected (dual reports enabled)")

    if args.dry_run:
        from .selector import select
        chosen = select(ing.bundle, ing.facts, case.text, set(skills))
        agent = TriageAgent(cfg, None, ing, skills, out, anonymizer=anonymizer)  # type: ignore[arg-type]
        raw_text = agent.system + "\n\n" + agent.build_prompt(case, chosen)
        if anonymizer:
            text = anonymizer.anonymize_text(raw_text)
            (out / "prompt_anonymized.md").write_text(text)
            (out / "prompt.md").write_text(raw_text)
            anonymizer.save(out / "mapping.json")
        else:
            text = raw_text
            (out / "prompt.md").write_text(text)
        target = "prompt_anonymized.md" if anonymizer else "prompt.md"
        print(f"      playbooks: {', '.join(n for n, _ in chosen) or 'none'}")
        print(f"      prompt: {len(text)} chars, ~{len(text) // 4} tokens (+ tool schemas) -> {out / target}")
        return 0
    agent = TriageAgent(cfg, make_chat(cfg), ing, skills, out,
                        blocked_tokens=sensitive_tokens(ing.bundle, args.mapping),
                        anonymizer=anonymizer)
    report = agent.run(case)
    print(f"\nReport: {report}\nTrace:  {out / 'trace.jsonl'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
