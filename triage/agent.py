"""The triage pipeline, built to spend as few tokens as possible.

Local scripts do the heavy work (facts, timeline, error signatures, playbook
selection). The model gets that condensed material in ONE prompt, may verify a
few points with tools, and submits a structured result once; Python renders
the Markdown report. Works with any OpenAI-compatible endpoint or Gemini CLI.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any, Protocol

from . import evidence
from . import facts as facts_mod
from . import timeline as tl
from .anonymize import Anonymizer, AnonymizedToolBox
from .config import Config
from .ingest import Ingested
from .report import SUBMIT_TOOL, check as check_report
from .report import render as render_report
from .selector import select as select_skills
from .skills import Skill
from .tools import ToolBox


def prompt(name: str, **kw: Any) -> str:
    text = resources.files("triage.prompts").joinpath(f"{name}.md").read_text(encoding="utf-8")
    for k, v in kw.items():  # plain replace: the templates contain JSON braces
        text = text.replace("{" + k + "}", str(v))
    return text


class ChatClient(Protocol):
    def complete(self, messages: list[dict], tools: list[dict] | None = None,
                 json_mode: bool = False) -> dict: ...


class OpenAIChat:
    def __init__(self, cfg: Config):
        from openai import OpenAI
        self.cfg = cfg
        self.client = OpenAI(base_url=cfg.llm_base_url, api_key=cfg.llm_api_key, timeout=600)

    def complete(self, messages: list[dict], tools: list[dict] | None = None, json_mode: bool = False) -> dict:
        kw: dict[str, Any] = {"model": self.cfg.model, "messages": messages, "temperature": self.cfg.temperature}
        if tools:
            kw["tools"] = tools
            kw["tool_choice"] = "auto"
        if json_mode:
            kw["response_format"] = {"type": "json_object"}
        try:
            r = self.client.chat.completions.create(**kw)
        except Exception:
            if not json_mode:
                raise
            kw.pop("response_format")  # some servers reject json mode: rely on the prompt
            r = self.client.chat.completions.create(**kw)
        msg = r.choices[0].message
        out: dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
        if msg.tool_calls:
            out["tool_calls"] = [{"id": tc.id, "type": "function",
                                  "function": {"name": tc.function.name, "arguments": tc.function.arguments or "{}"}}
                                 for tc in msg.tool_calls]
        usage = getattr(r, "usage", None)
        out["_usage"] = {"prompt": getattr(usage, "prompt_tokens", 0), "completion": getattr(usage, "completion_tokens", 0)}
        return out


def make_chat(cfg: Config) -> ChatClient:
    if cfg.backend == "gemini-cli":
        from .gemini_cli import GeminiCLIChat
        return GeminiCLIChat(cfg)
    if cfg.backend == "openai":
        return OpenAIChat(cfg)
    raise ValueError(f"unknown TRIAGE_BACKEND {cfg.backend!r} (openai | gemini-cli)")


@dataclass
class Trace:
    path: Path
    started: float = field(default_factory=time.time)
    tokens: dict = field(default_factory=lambda: {"prompt": 0, "completion": 0, "calls": 0})
    models: set = field(default_factory=set)  # models that actually answered (Gemini CLI may route)

    def log(self, kind: str, **data: Any) -> None:
        with open(self.path, "a") as fh:
            fh.write(json.dumps({"t": round(time.time() - self.started, 1), "kind": kind, **data},
                                ensure_ascii=False, default=str) + "\n")

    def usage(self, msg: dict) -> dict:
        u = msg.pop("_usage", None) or {}
        self.tokens["prompt"] += u.get("prompt") or 0
        self.tokens["completion"] += u.get("completion") or 0
        self.tokens["calls"] += 1
        self.models.update(u.get("models") or {})
        return u


@dataclass
class Case:
    text: str  # everything the customer wrote (subject, description, follow-ups), as in case.txt
    language: str = "English"

    @property
    def title(self) -> str:
        """First non-empty line of the case, for the report heading."""
        for raw in self.text.splitlines():
            line = re.sub(r"^(subject|oggetto|description|descrizione)\s*:?\s*", "", raw.strip(), flags=re.I)
            if line:
                return line[:120]
        return "support case"


def _parse_args(args: Any) -> dict:
    if isinstance(args, dict):
        return args
    try:
        return json.loads(args)
    except (json.JSONDecodeError, TypeError):
        m = re.search(r"\{.*\}", str(args), re.S)
        return json.loads(m.group(0)) if m else {}


class TriageAgent:
    """One analysis conversation: rich local context up front, few tool rounds, one structured submit."""

    def __init__(self, cfg: Config, chat: ChatClient, ing: Ingested, skills: dict[str, Skill],
                 workdir: Path, blocked_tokens: set[str] | None = None,
                 anonymizer: Anonymizer | None = None, log=print):
        self.cfg, self.chat, self.ing, self.skills, self.workdir = cfg, chat, ing, skills, workdir
        raw_tools = ToolBox(cfg, ing.bundle, ing.timeline, skills, blocked_tokens or set())
        self.anonymizer = anonymizer
        self.tools: Any = AnonymizedToolBox(raw_tools, anonymizer) if anonymizer else raw_tools
        self.trace = Trace(workdir / "trace.jsonl")
        self.log = log
        self.system = prompt("system")

    # ------------------------------------------------------------------ context

    def build_prompt(self, case: Case, chosen: list[tuple[str, str]]) -> str:
        budget = self.cfg.history_chars
        facts_text = facts_mod.summarize(self.ing.facts, max_chars=int(budget * 0.32))
        sig_text = evidence.render(self.ing.signatures, self.ing.bundle.created_at,
                                   max_items=self.cfg.max_signatures, max_chars=int(budget * 0.18))
        days = 7
        recent = tl.recent_window(self.ing.timeline, self.ing.bundle.created_at, days=days)
        important = [e for e in recent if e["severity"] in ("warning", "error")]
        tl_text = tl.fmt(important[-self.cfg.max_timeline:]) or "(none)"
        tl_text = tl_text[-int(budget * 0.12):]
        skill_text = "\n\n".join(f"## Playbook {name} (selected because: {why})\n{self.skills[name].body()}"
                                 for name, why in chosen) or "(none matched)"
        others = ", ".join(n for n in self.skills if n not in dict(chosen)) or "none"
        return prompt("analyze", max_steps=self.cfg.max_steps, case=case.text,
                      facts=facts_text, signatures=sig_text, timeline=tl_text, days=days,
                      skills=skill_text, other_skills=others)

    def _prune(self, msgs: list[dict]) -> None:
        """Replace old tool results with a stub when over budget; keep the last 4 messages intact."""
        def size() -> int:
            return sum(len(m.get("content") or "") + len(json.dumps(m.get("tool_calls", ""))) for m in msgs)
        i = 2
        while size() > self.cfg.history_chars and i < len(msgs) - 4:
            m = msgs[i]
            if m["role"] == "tool" and not m["content"].startswith("[elided"):
                m["content"] = f"[elided to save context; was {len(m['content'])} chars]"
            i += 1

    # ------------------------------------------------------------------ loop

    def analyze(self, case: Case, chosen: list[tuple[str, str]]) -> dict:
        tools = self.tools.schemas() + [SUBMIT_TOOL]
        raw_user = self.build_prompt(case, chosen)
        if self.anonymizer:
            user = self.anonymizer.anonymize_text(raw_user)
            (self.workdir / "prompt_anonymized.md").write_text(user)
            (self.workdir / "prompt.md").write_text(raw_user)
            self.anonymizer.save(self.workdir / "mapping.json")
        else:
            user = raw_user
            (self.workdir / "prompt.md").write_text(user)
        msgs: list[dict] = [{"role": "system", "content": self.system}, {"role": "user", "content": user}]
        self.log(f"      prompt: {len(user) // 1000}k chars (~{len(user) // 4000}k tokens)")
        steps, nudges = 0, 0
        while True:
            last_round = steps >= self.cfg.max_steps
            self._prune(msgs)
            out = self.chat.complete(msgs, tools=[SUBMIT_TOOL] if last_round else tools)
            u = self.trace.usage(out)
            calls = out.get("tool_calls") or []
            self.trace.log("llm", usage=u, tool_calls=[c["function"]["name"] for c in calls],
                           content=(out.get("content") or "")[:1000])
            msgs.append({k: v for k, v in out.items() if not k.startswith("_")})
            submit = next((c for c in calls if c["function"]["name"] == "submit_report"), None)
            if submit:
                result = _parse_args(submit["function"]["arguments"])
                self.trace.log("submit", steps=steps)
                return result
            if not calls:
                nudges += 1
                if nudges > 2:
                    self.log("      model did not submit a report: keeping its text")
                    return {"summary_technical": out.get("content", ""), "summary_non_technical": "",
                            "case_type": "other", "severity": "medium", "findings": [], "root_cause": "undetermined",
                            "confidence": "low", "tldr": ["The model did not return a structured report."],
                            "email_body": ""}
                msgs.append({"role": "user", "content": "Call tools if you need more evidence, otherwise call submit_report now."})
                continue
            for tc in calls:
                name, args = tc["function"]["name"], tc["function"]["arguments"]
                if last_round or steps >= self.cfg.max_steps:
                    result = "tool budget exhausted: call submit_report with what you have"
                else:
                    steps += 1
                    self.log(f"      tool {steps}/{self.cfg.max_steps}: {name} {str(args)[:110]}")
                    result = self.tools.call(name, args)
                self.trace.log("tool", name=name, args=args, result=result[:4000], chars=len(result))
                msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
            if steps >= self.cfg.max_steps:
                msgs.append({"role": "user", "content": "Tool budget exhausted. Call submit_report now."})

    # ------------------------------------------------------------------ all

    def run(self, case: Case) -> Path:
        chosen = select_skills(self.ing.bundle, self.ing.facts, case.text, set(self.skills))
        for name, _ in chosen:
            self.tools.loaded_skills.append(name)
        self.log(f"[1/2] analysing (playbooks: {', '.join(n for n, _ in chosen) or 'none'}) ...")
        raw_result = self.analyze(case, chosen)
        self.log("[2/2] rendering the report ...")
        t = self.trace.tokens
        model = self.cfg.model_label + (f" -> {', '.join(sorted(self.trace.models))}" if self.trace.models else "")
        footer = (f"_Generated by ep-support-triage (model `{model}`, "
                  f"{round(time.time() - self.trace.started)} s, {t['calls']} LLM calls, "
                  f"tokens in/out {t['prompt']}/{t['completion']}). "
                  f"First-pass analysis: verify before sending anything to the customer._")

        if self.anonymizer:
            (self.workdir / "result_anonymized.json").write_text(json.dumps(raw_result, indent=2, ensure_ascii=False))
            anon_facts_str = self.anonymizer.anonymize_text(json.dumps(self.ing.facts))
            anon_facts = json.loads(anon_facts_str)
            anon_warnings = check_report(raw_result, anon_facts)
            anon_title = self.anonymizer.anonymize_text(case.title)
            (self.workdir / "report_anonymized.md").write_text(
                render_report(raw_result, anon_title, anon_facts, chosen, footer, anon_warnings))
            result = self.anonymizer.deanonymize_obj(raw_result)
        else:
            result = raw_result

        (self.workdir / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
        warnings = check_report(result, self.ing.facts)
        for w in warnings:
            self.log(f"      check: {w}")
        self.trace.log("checks", warnings=warnings)
        path = self.workdir / "report.md"
        path.write_text(render_report(result, case.title, self.ing.facts, chosen, footer, warnings))
        self.trace.log("done", tokens=t)
        self.log(f"      {t['calls']} LLM calls, tokens in/out {t['prompt']}/{t['completion']}")
        return path
