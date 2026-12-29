"""Chat backend that drives the local Gemini CLI in headless mode.

Gemini CLI is not an OpenAI-compatible API, so tools are exposed with a plain
text protocol: the tool list goes in the prompt and the model answers with a
JSON object, either {"tool_calls": [...]} or {"content": "..."}. The CLI is
stateless here: every call sends the whole conversation on stdin.

The same text protocol works for any model without native tool calling.

Privacy: this backend sends prompts (bundle excerpts included) to Google.
Use it with lab bundles or with bundles anonymised by harvester-bundle-sanitizer.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .config import Config

PROTOCOL = """\
# How to answer

You cannot call tools natively. Do NOT use any built-in tool of your own environment
(no file reads, shell or web): only the tools listed below exist for this task.

Reply with ONE JSON object and nothing else (no prose, no code fences):
- to call tools:   {"tool_calls": [{"name": "<tool>", "arguments": {...}}]}
  (one or more calls; results come back in the next turn)
- to answer:       {"content": "<your answer>"}

# Available tools
"""


def _render_tools(tools: list[dict]) -> str:
    rows = []
    for t in tools:
        f = t["function"]
        params = f.get("parameters", {})
        props = {k: (v.get("type", ""), v.get("description", "")) for k, v in params.get("properties", {}).items()}
        req = set(params.get("required", []))
        args = ", ".join(f"{k}{'' if k in req else '?'}: {typ}" + (f" ({d})" if d else "")
                         for k, (typ, d) in props.items())
        rows.append(f"- {f['name']}({args})\n  {f.get('description', '')}")
        nested = {k: v for k, v in params.get("properties", {}).items() if v.get("type") in ("array", "object")}
        if nested:  # show the shape of arrays/objects (e.g. submit_report)
            rows.append("  shapes: " + json.dumps({k: v.get("items", v.get("properties", {})) for k, v in nested.items()},
                                                   separators=(",", ":")))
    return "\n".join(rows)


def render_prompt(messages: list[dict], tools: list[dict] | None, json_mode: bool) -> str:
    parts: list[str] = []
    names: dict[str, str] = {}  # tool_call_id -> tool name, for readable results
    for m in messages:
        role = m["role"]
        if role == "system":
            parts.append(f"# System instructions\n{m['content']}")
        elif role == "user":
            parts.append(f"# USER\n{m['content']}")
        elif role == "assistant":
            if m.get("tool_calls"):
                names.update({c["id"]: c["function"]["name"] for c in m["tool_calls"]})
                calls = [{"name": c["function"]["name"], "arguments": c["function"]["arguments"]}
                         for c in m["tool_calls"]]
                parts.append(f"# ASSISTANT (tool calls)\n{json.dumps({'tool_calls': calls}, ensure_ascii=False)}")
            elif m.get("content"):
                parts.append(f"# ASSISTANT\n{m['content']}")
        elif role == "tool":
            parts.append(f"# TOOL RESULT ({names.get(m.get('tool_call_id', ''), 'tool')})\n{m['content']}")
    if tools:
        parts.append(PROTOCOL + _render_tools(tools))
    elif json_mode:
        parts.append("# How to answer\nReply with the JSON object only: no prose, no code fences.")
    else:
        parts.append("# How to answer\nReply with the requested text directly (Markdown allowed). "
                     "Do not use any built-in tool of your own environment.")
    return "\n\n".join(parts)


def _extract_json(text: str) -> Any:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.S)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise
        return json.loads(m.group(0))


def parse_reply(text: str, tools: list[dict] | None) -> dict:
    """Turn the model text into an OpenAI-style assistant message."""
    out: dict[str, Any] = {"role": "assistant", "content": text}
    if not tools:
        return out
    try:
        data = _extract_json(text)
    except (json.JSONDecodeError, ValueError):
        return out  # free text: the agent nudges the model to use the protocol
    if isinstance(data, dict) and isinstance(data.get("tool_calls"), list):
        calls = []
        for c in data["tool_calls"]:
            if not isinstance(c, dict) or "name" not in c:
                continue
            args = c.get("arguments", {})
            calls.append({"id": f"call_{uuid.uuid4().hex[:8]}", "type": "function",
                          "function": {"name": c["name"],
                                       "arguments": args if isinstance(args, str) else json.dumps(args)}})
        if calls:
            return {"role": "assistant", "content": "", "tool_calls": calls}
    if isinstance(data, dict) and "content" in data:
        out["content"] = str(data["content"])
    return out


class GeminiCLIChat:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        # Empty working folder: Gemini CLI's own tools find nothing to read there.
        self.cwd = Path(tempfile.mkdtemp(prefix="triage-gemini-"))

    def complete(self, messages: list[dict], tools: list[dict] | None = None, json_mode: bool = False) -> dict:
        prompt = render_prompt(messages, tools, json_mode)
        argv = [self.cfg.gemini_bin, "-p", " ", "-o", "json", "--approval-mode", "plan", "--skip-trust"]
        if self.cfg.gemini_model:
            argv += ["-m", self.cfg.gemini_model]
        env = dict(os.environ)
        if self.cfg.gemini_project:
            env["GOOGLE_CLOUD_PROJECT"] = self.cfg.gemini_project
        res = subprocess.run(argv, input=prompt, capture_output=True, text=True, cwd=self.cwd, env=env,
                             timeout=self.cfg.gemini_timeout)
        try:
            payload = json.loads(res.stdout)
        except json.JSONDecodeError:
            err = (res.stderr or res.stdout).strip().splitlines()[-3:]
            raise RuntimeError(f"gemini CLI failed (exit {res.returncode}): {' | '.join(err)}")
        if payload.get("error"):
            raise RuntimeError(f"gemini CLI error: {payload['error']}")
        text = payload.get("response") or ""
        msg = parse_reply(text, tools)
        msg["_usage"] = _usage(payload, len(prompt), len(text))
        return msg


def _usage(payload: dict, prompt_chars: int, reply_chars: int) -> dict:
    """Token counts from the CLI stats when present, else a chars/4 estimate.

    Gemini CLI may call more than one model per request (e.g. a router model in
    auto mode): the per-model breakdown is kept for the trace.
    """
    p = c = 0
    per_model = {}
    for name, m in (payload.get("stats", {}).get("models") or {}).items():
        tok = m.get("tokens") or {}
        mp = tok.get("prompt") or tok.get("input") or 0
        mc = tok.get("candidates") or tok.get("output") or 0
        per_model[name] = {"prompt": mp, "completion": mc, "cached": tok.get("cached", 0),
                           "requests": (m.get("api") or {}).get("totalRequests")}
        p += mp
        c += mc
    return {"prompt": p or prompt_chars // 4, "completion": c or reply_chars // 4,
            "prompt_chars": prompt_chars, "models": per_model}
