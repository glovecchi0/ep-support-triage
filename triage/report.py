"""Submit schema for the model and local Markdown rendering of the report.

The model fills a structured object once; Python lays out the report. This
saves the separate "write the report" call, which would re-send every fact.
"""

from __future__ import annotations

import json
import re
from typing import Any

_str = {"type": "string"}
_strs = {"type": "array", "items": _str}

SUBMIT_TOOL = {
    "type": "function",
    "function": {
        "name": "submit_report",
        "description": "Submit the complete triage report. Call exactly once, at the end.",
        "parameters": {
            "type": "object",
            "properties": {
                "summary_non_technical": {"type": "string", "description": "3-5 plain sentences, no jargon"},
                "summary_technical": {"type": "string", "description": "5-10 sentences: components, versions, objects, mechanism, evidence"},
                "case_type": {"type": "string", "enum": ["ongoing_incident", "rca", "upgrade_issue", "question", "feature_request", "other"]},
                "ongoing": {"type": ["boolean", "null"]},
                "ongoing_reason": _str,
                "blocking": {"type": ["boolean", "null"]},
                "blocking_reason": _str,
                "severity": {"type": "string", "enum": ["critical", "high", "medium", "low"]},
                "components": _strs,
                "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                "confidence_reason": _str,
                "timeline": {"type": "array", "description": "key events, chronological, UTC",
                             "items": {"type": "object", "properties": {"time": _str, "source": _str, "event": _str}}},
                "findings": {"type": "array", "items": {"type": "object", "properties": {"finding": _str, "evidence": _str}}},
                "root_cause": {"type": "string", "description": "main hypothesis or 'undetermined'"},
                "alternative_hypotheses": _strs,
                "ruled_out": {"type": "array", "items": _str,
                              "description": "causes checked and excluded, each with the evidence (e.g. no MCE/EDAC, no NIC link down)"},
                "side_observations": {"type": "array", "items": _str,
                                      "description": "problems found that are not related to this incident"},
                "noise": {"type": "array", "items": _str, "description": "errors seen but judged unrelated, with reason"},
                "known_issues": {"type": "array", "items": {"type": "object", "properties": {"reference": _str, "relevance": _str}}},
                "customer_actions": {"type": "array", "items": _str, "description": "concrete, safe; warn on risky ones"},
                "data_to_request": {"type": "array", "items": {"type": "object", "properties": {
                    "what": _str, "command": _str, "why": _str}}},
                "internal_followup": _strs,
                "tldr": {"type": "array", "items": _str, "description": "max 5 bullets"},
                "email_subject": _str,
                "email_body": {"type": "string", "description": "draft for the customer, in the requested language, no internal speculation"},
            },
            "required": ["summary_non_technical", "summary_technical", "case_type", "severity", "findings",
                         "root_cause", "confidence", "timeline", "data_to_request", "tldr", "email_body"],
        },
    },
}

TYPE_LABEL = {"ongoing_incident": "Ongoing incident", "rca": "Root cause analysis (problem over)",
              "upgrade_issue": "Upgrade issue", "question": "Question / how-to",
              "feature_request": "Feature request", "other": "Other"}


def _yn(v: Any) -> str:
    return {True: "yes", False: "no"}.get(v, "unknown")


def _cell(s: Any) -> str:
    return str(s or "").replace("|", "\\|").replace("\n", " ")


def _items(xs: Any) -> list:
    return xs if isinstance(xs, list) else ([xs] if xs else [])


HEDGES = ("likely", "probably", "possibly", "may ", "might", "suggests", "presumably", "not confirmed", "inferred")


def _text(r: dict) -> str:
    return json.dumps(r, ensure_ascii=False).lower()


NONE = {"", "n/a", "na", "none", "-", "null", "not applicable"}


def _cmd(d: dict) -> str:
    c = str(d.get("command") or "").strip()
    return "" if c.lower() in NONE else c


def check(r: dict, facts: dict) -> list[str]:
    """Deterministic consistency checks on the AI's report. Returns human-readable warnings."""
    w: list[str] = []
    ct, ongoing = r.get("case_type"), r.get("ongoing")
    if ct == "rca" and ongoing is True:
        w.append("case_type is 'rca' (problem over) but ongoing=yes: one of the two is wrong, "
                 "or there are two issues (a past incident and an ongoing one) and the report should say so.")
    if ct == "ongoing_incident" and ongoing is False:
        w.append("case_type is 'ongoing_incident' but ongoing=no.")
    if r.get("blocking") is True and r.get("severity") in ("low", "info"):
        w.append("blocking=yes with a low severity.")
    if r.get("confidence") == "high" and any(h in str(r.get("root_cause", "")).lower() for h in HEDGES):
        w.append("confidence 'high' but the root cause is worded as a hypothesis.")
    txt = _text(r)
    corr = facts.get("correlations") or {}
    unfinished = [u for u in facts.get("upgrades", []) if not any(c.startswith("Completed=True") for c in u.get("conditions", []))]
    if unfinished and "upgrade" not in txt:
        w.append(f"an upgrade is not completed ({unfinished[0]['name']}) but the report never mentions it.")
    drain = corr.get("drain") or {}
    if drain.get("blocking_now") and "pdb" not in txt and "disruption" not in txt:
        w.append(f"{len(drain['blocking_now'])} PodDisruptionBudget(s) block node drain, but the report does not mention them.")
    restarts = corr.get("vm_restarts") or []
    if len(restarts) >= 2:
        missing = [x["vm"] for x in restarts if x["vm"].split("/")[-1].lower() not in txt]
        if len(missing) == len(restarts):
            w.append(f"{len(restarts)} VMs restarted in the last 7 days but none is named in the report.")
    for d in _items(r.get("data_to_request")):
        if isinstance(d, dict) and not _cmd(d) and not re.search(r"screenshot|idrac|ilo|bmc|photo|description|confirm", str(d), re.I):
            w.append(f"data request without a concrete command: {str(d.get('what', ''))[:80]}")
    if not _items(r.get("timeline")):
        w.append("empty timeline.")
    return w


def render(r: dict, subject: str, facts: dict, skills: list[tuple[str, str]], footer: str,
           warnings: list[str] | None = None) -> str:
    v = facts.get("versions", {})
    ver = v.get("harvester", "?")
    if v.get("harvester_node_release") and v["harvester_node_release"] != ver:
        ver += f" (nodes on {v['harvester_node_release']})"
    L = [f"# Triage report: {subject}", ""]
    L += ["## 1. Summary", "### For non-technical readers", r.get("summary_non_technical", ""), "",
          "### For engineers", r.get("summary_technical", ""), ""]
    L += ["## 2. Case classification", "| Field | Value |", "|---|---|",
          f"| Type | {TYPE_LABEL.get(r.get('case_type'), _cell(r.get('case_type')))} |",
          f"| Ongoing at bundle time | {_yn(r.get('ongoing'))}: {_cell(r.get('ongoing_reason'))} |",
          f"| Blocking | {_yn(r.get('blocking'))}: {_cell(r.get('blocking_reason'))} |",
          f"| Severity | {_cell(r.get('severity'))} |",
          f"| Components | {_cell(', '.join(_items(r.get('components'))))} |",
          f"| Harvester version | {_cell(ver)} |",
          f"| Bundle generated | {_cell(facts.get('bundle', {}).get('created_at'))} |",
          f"| Confidence | {_cell(r.get('confidence'))}: {_cell(r.get('confidence_reason'))} |",
          f"| Playbooks used | {_cell('; '.join(f'{s} ({why})' for s, why in skills) or 'none')} |", ""]
    L += ["## 3. Analysis", "### Timeline of events (UTC)", "| Time | Source | Event |", "|---|---|---|"]
    for e in _items(r.get("timeline")):
        if isinstance(e, dict):
            L.append(f"| {_cell(e.get('time'))} | {_cell(e.get('source'))} | {_cell(e.get('event'))} |")
    L += ["", "### Findings"]
    for i, f in enumerate(_items(r.get("findings")), 1):
        if isinstance(f, dict):
            L.append(f"{i}. {f.get('finding', '')}  \n   _Evidence:_ {f.get('evidence', '')}")
        else:
            L.append(f"{i}. {f}")
    L += ["", "### Root cause / main hypothesis", r.get("root_cause", "undetermined")]
    if _items(r.get("alternative_hypotheses")):
        L += ["", "Alternative hypotheses:"] + [f"- {h}" for h in _items(r.get("alternative_hypotheses"))]
    if _items(r.get("ruled_out")):
        L += ["", "What we ruled out:"] + [f"- {x}" for x in _items(r.get("ruled_out"))]
    if _items(r.get("side_observations")):
        L += ["", "Other observations (not related to this incident):"] + [f"- {x}" for x in _items(r.get("side_observations"))]
    if _items(r.get("noise")):
        L += ["", "Errors judged unrelated (noise):"] + [f"- {n}" for n in _items(r.get("noise"))]
    L += ["", "### Known issues and code references"]
    ki = _items(r.get("known_issues"))
    L += [f"- {k.get('reference')}: {k.get('relevance')}" if isinstance(k, dict) else f"- {k}" for k in ki] or ["None found."]
    L += ["", "## 4. Next steps", "### Suggested actions for the customer"]
    L += [f"{i}. {a}" for i, a in enumerate(_items(r.get("customer_actions")), 1)] or ["None."]
    L += ["", "### Data and commands we need from the customer"]
    for i, d in enumerate(_items(r.get("data_to_request")), 1):
        if isinstance(d, dict):
            L.append(f"{i}. {d.get('what', '')}" + (f": {d['why']}" if d.get("why") else ""))
            if _cmd(d):
                L += ["", "   ```bash", "   " + _cmd(d).replace("\n", "\n   "), "   ```"]
        else:
            L.append(f"{i}. {d}")
    if not _items(r.get("data_to_request")):
        L.append("None.")
    L += ["", "### Internal follow-up"] + ([f"- {x}" for x in _items(r.get("internal_followup"))] or ["None."])
    L += ["", "## 5. TL;DR"] + [f"- {x}" for x in _items(r.get("tldr"))]
    L += ["", "## 6. Draft email to the customer"]
    if r.get("email_subject"):
        L += [f"**Subject:** {r['email_subject']}", ""]
    L += [r.get("email_body", "")]
    if warnings:
        L += ["", "## Automatic consistency checks", "_The local checker found these points to review before using the report:_"]
        L += [f"- {x}" for x in warnings]
    L += ["", "---", footer]
    return "\n".join(L) + "\n"
