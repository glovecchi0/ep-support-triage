"""Runtime configuration, read from environment variables.

Every setting has a TRIAGE_ prefix so the agent can run as a pod with a
ConfigMap/Secret, or locally with exported variables.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


@dataclass
class Config:
    # "openai": any OpenAI-compatible endpoint (LiteLLM / vLLM / Ollama).
    # "gemini-cli": the local Gemini CLI (`gemini login`), for tests without the lab.
    backend: str = field(default_factory=lambda: _env("TRIAGE_BACKEND", "gemini-cli"))

    # OpenAI-compatible endpoint: LiteLLM (SUSE Inference Endpoint), vLLM or Ollama.
    llm_base_url: str = field(default_factory=lambda: _env("TRIAGE_LLM_BASE_URL", "http://localhost:4000/v1"))
    llm_api_key: str = field(default_factory=lambda: _env("TRIAGE_LLM_API_KEY", "not-set"))
    model: str = field(default_factory=lambda: _env("TRIAGE_MODEL", "triage"))
    temperature: float = field(default_factory=lambda: float(_env("TRIAGE_TEMPERATURE", "0.1")))
    # Context window of the served model, in tokens. Drives how much tool output we keep.
    # Same budget for every backend: a bigger window would only spend more tokens.
    context_tokens: int = field(default_factory=lambda: int(_env("TRIAGE_CONTEXT_TOKENS", "32768")))
    # Tool calls allowed after the initial prompt. Few on purpose: the context is already rich.
    max_steps: int = field(default_factory=lambda: int(_env("TRIAGE_MAX_STEPS", "5")))
    # How much condensed material goes in the single analysis prompt.
    max_signatures: int = field(default_factory=lambda: int(_env("TRIAGE_MAX_SIGNATURES", "60")))
    max_timeline: int = field(default_factory=lambda: int(_env("TRIAGE_MAX_TIMELINE", "120")))

    # Gemini CLI backend
    gemini_bin: str = field(default_factory=lambda: _env("TRIAGE_GEMINI_BIN", "gemini"))
    gemini_model: str = field(default_factory=lambda: _env("TRIAGE_GEMINI_MODEL"))
    gemini_project: str = field(default_factory=lambda: _env("GOOGLE_CLOUD_PROJECT"))
    gemini_timeout: int = field(default_factory=lambda: int(_env("TRIAGE_GEMINI_TIMEOUT", "600")))

    # Local checkouts used as knowledge sources.
    skills_dir: Path = field(default_factory=lambda: Path(_env("TRIAGE_SKILLS_DIR", "../harvester-support")).expanduser())
    harvester_src: Path = field(default_factory=lambda: Path(_env("TRIAGE_HARVESTER_SRC", "../harvester")).expanduser())

    # Optional: kubeconfig of a support-bundle-kit simulator loaded with the bundle.
    sim_kubeconfig: str = field(default_factory=lambda: _env("TRIAGE_SIM_KUBECONFIG"))

    # Optional GitHub token for upstream issue search (higher rate limit).
    github_token: str = field(default_factory=lambda: _env("GITHUB_TOKEN"))
    allow_upstream_search: bool = field(default_factory=lambda: _env("TRIAGE_UPSTREAM_SEARCH", "1") == "1")

    @property
    def model_label(self) -> str:
        if self.backend == "gemini-cli":
            return f"gemini-cli:{self.gemini_model or 'default'}"
        return self.model

    @property
    def tool_output_chars(self) -> int:
        """Max characters of a single tool result: small, so the AI asks precise questions."""
        cap = int(_env("TRIAGE_TOOL_OUTPUT_CHARS", "6000"))
        return min(cap, max(2000, self.context_tokens * 4 // 8))

    @property
    def history_chars(self) -> int:
        """Rough character budget for the whole conversation (~3.2 chars/token, 70%)."""
        return int(self.context_tokens * 3.2 * 0.7)
