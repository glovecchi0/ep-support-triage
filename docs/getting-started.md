# Getting Started with ep-support-triage

This guide walks you through setting up and running `ep-support-triage` on your laptop to analyze a SUSE Virtualization (Harvester) support case.

---

## 1. Prerequisites

- **Python 3.11+** (Python 3.12 recommended)
- **Gemini CLI** (for local triage via Google Gemini):
  Install and authenticate with:
  ```bash
  gemini login
  ```
  *(Alternatively, you can point to any local or lab OpenAI-compatible endpoint like vLLM / LiteLLM).*
- **GNU grep** (optional, recommended on macOS for faster `grep` tool performance):
  ```bash
  brew install grep
  ```

---

## 2. Installation and Environment Setup

Clone the repository and set up a virtual environment in the project root:

```bash
cd ep-support-triage

# 1. Create the virtual environment
python3.12 -m venv .venv

# 2. Activate the virtual environment
source .venv/bin/activate

# 3. Install the project in editable mode with dev dependencies
pip install -e '.[dev]'
```

> **Why activate?**  
> Running `source .venv/bin/activate` adds `.venv/bin` to your shell's `$PATH`.  
> Once activated, the `triage` command is globally available in that terminal session, so you can simply run `triage ...` instead of typing `.venv/bin/triage ...`.

---

## 3. Preparing a Case

To triage a support case, you need two things:
1. **The Support Bundle:** A `.zip` archive downloaded from the Harvester UI (or an extracted directory), e.g. `supportbundle_cluster1_2026-01-10.zip`.
2. **The Case Description (`case.txt`):** A plain text file containing everything the customer wrote (ticket subject, problem description, observed symptoms, timeline):
   ```text
   Subject: VMs in production cluster failed to restart after upgrade stuck
   
   Customer description:
   We started an upgrade from v1.4.0 to v1.4.1 this morning.
   The upgrade got stuck on draining node-02.
   When we checked the dashboard, VM "db-prod-01" was stopped and cannot start.
   Error on VM page says: volume pvc-xxx is degraded.
   ```

---

## 4. Running Triage

### A. Local Ingest Only (No LLM, ~20s)
Extract facts, unified UTC timeline, and ranked error signatures without sending anything to an LLM:

```bash
triage --bundle ~/Downloads/supportbundle_xxx.zip --ingest-only
```
This produces `facts.json`, `facts.md`, `timeline.jsonl`, and `signatures.json` inside `runs/<bundle-name>-<timestamp>/`.

### B. Dry Run (Inspect Prompt and Token Budget)
See the exact prompt, condensed signatures, selected playbooks, and token estimation without calling the model:

```bash
triage --bundle ~/Downloads/supportbundle_xxx.zip --case case.txt --dry-run
```
Inspect the generated `prompt.md` in the run directory.

### C. Full Triage with Gemini CLI (Default)
Perform full first-pass triage using your local Gemini CLI:

```bash
triage --backend gemini-cli --bundle ~/Downloads/supportbundle_xxx.zip --case case.txt
```

If you have custom troubleshooting playbooks:
```bash
triage --backend gemini-cli --bundle ~/Downloads/supportbundle_xxx.zip --case case.txt --skills-dir /path/to/skills
```

### D. In-Flight Anonymization (Enabled by Default)
When using cloud models like Gemini CLI, in-flight anonymization is enabled automatically. All node names, VM names, VMIs, tenant namespaces, user pods, IP addresses, and corporate domains are masked in memory before leaving your machine. Tool calls are proxied and de-anonymized locally, and the final response is reverse-mapped:
- `report_anonymized.md`: Clean, anonymous report for compliance, audit, or team sharing.
- `report.md`: Restored report containing real customer names, ready for the engineer and customer.

To disable anonymization (e.g. inside an air-gapped lab):
```bash
triage --bundle ~/Downloads/supportbundle_xxx.zip --case case.txt --no-anonymize
```
See [docs/anonymization.md](anonymization.md) for a full architectural deep dive.

### E. Full Triage with Lab Endpoint (vLLM / LiteLLM / OpenAI)
Export your endpoint settings (or copy `.env.example` to `.env`):

```bash
export TRIAGE_BACKEND=openai
export TRIAGE_LLM_BASE_URL="http://localhost:4000/v1"
export TRIAGE_LLM_API_KEY="your-api-key"
export TRIAGE_MODEL="gpt-oss-20b"

triage --bundle ~/Downloads/supportbundle_xxx.zip --case case.txt --language English
```

---

## 5. Output Artifacts

Every run creates a dedicated directory under `runs/<bundle>-<timestamp>/`:

| File | Purpose |
|---|---|
| `report.md` | **The final draft report for the engineer**: restored with real customer names, root cause, evidence (file:line), customer actions, and draft email. |
| `report_anonymized.md` | **Compliance & Audit report**: identical analysis with all customer identities anonymized. |
| `result.json` | The restored structured output submitted by the LLM (`submit_report` payload). |
| `result_anonymized.json` | The raw anonymized structured output submitted by the LLM. |
| `mapping.json` | The secret translation table generated for this run (stored locally only). |
| `facts.md` / `facts.json` | Deterministic health facts (nodes, versions, VMs, Longhorn, unhealthy pods, firing alerts). |
| `timeline.jsonl` | Complete chronological UTC timeline from K8s events, conditions, container terminations, and node log warnings. |
| `signatures.json` | All error lines across all pod and node logs, normalized and deduplicated with occurrence counts. |
| `prompt.md` / `prompt_anonymized.md` | The full initial prompt sent to the LLM (raw and anonymized). |
| `trace.jsonl` | Step-by-step trace of model reasoning, tool invocations, arguments, outputs, and token counts. |
