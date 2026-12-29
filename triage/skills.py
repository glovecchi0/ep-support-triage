"""Load SKILL.md playbooks (agentskills format) from harvester-support.

Only name + description go in the system prompt; the body is loaded on demand
with the load_skill tool (progressive disclosure keeps the context small).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass
class Skill:
    name: str
    description: str
    path: Path

    def body(self) -> str:
        text = self.path.read_text(encoding="utf-8")
        if text.startswith("---"):
            _, _, rest = text[3:].partition("\n---")
            return rest.lstrip("\n")
        return text


# Skills not useful for case triage (security/VEX tooling).
EXCLUDE_PREFIXES = ("harvester-security",)


def discover(skills_dir: Path) -> dict[str, Skill]:
    out: dict[str, Skill] = {}
    if not skills_dir.is_dir():
        return out
    for p in sorted(skills_dir.rglob("SKILL.md")):
        rel = p.relative_to(skills_dir).as_posix()
        if rel.startswith(EXCLUDE_PREFIXES) or "/." in "/" + rel:
            continue
        text = p.read_text(encoding="utf-8")
        meta = {}
        if text.startswith("---"):
            head, _, _ = text[3:].partition("\n---")
            try:
                meta = yaml.safe_load(head) or {}
            except yaml.YAMLError:
                meta = {}
        name = str(meta.get("name") or p.parent.name)
        out[name] = Skill(name, str(meta.get("description", "")).strip(), p)
    return out


def catalog(skills: dict[str, Skill]) -> str:
    if not skills:
        return "(no skills available)"
    return "\n".join(f"- {s.name}: {s.description}" for s in skills.values())
