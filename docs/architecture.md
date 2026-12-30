# System Architecture

`ep-support-triage` is an AI agent designed for L1 support triage of **SUSE Virtualization (Harvester)** clusters. It follows a **hybrid architecture**: local deterministic Python scripts perform the heavy data reduction upfront, allowing the LLM to operate within a single, condensed context window and spend as few tokens as possible.

```
case.txt + support bundle (.zip)
  │
  ├─ Phase 0: Local Ingest (deterministic, no LLM, ~20s)
  │   ├── Unpack bundle & nested node zips (bundle.py)
  │   ├── Cluster facts & health summary (facts.py)
  │   ├── Unified UTC chronological timeline (timeline.py)
  │   ├── Error signatures from all pod and node logs (evidence.py)
  │   ├── Correlations & node health (correlate.py, nodehealth.py)
  │   └── Playbook auto-selection (selector.py)
  │
  ├─ Phase 1: LLM Reasoning & Verification (agent.py)
  │   ├── Single comprehensive prompt (~15k tokens)
  │   ├── Few targeted read-only tool calls (0-5 rounds, tools.py)
  │   └── Single structured submission via submit_report
  │
  └─ Phase 2: Consistency Validation & Report Rendering (report.py)
      ├── Local rule-based checks on LLM output
      └── Render Markdown report (report.md) + trace.jsonl
```

---

## 1. Why a Hybrid Architecture?

A typical Harvester support bundle is between 100 MB and 2 GB uncompressed, containing thousands of YAML manifests, hundreds of pod log files, and gigabytes of journald/klog node exports.

Passing raw logs to an LLM:
- Slashes context windows and incurs massive latency.
- Multiplies financial and token costs, especially since stateless backends (like Gemini CLI) re-send the full conversation on every turn.
- Suffers from the "needle-in-a-haystack" problem, leading to hallucinations or missed evidence.

In contrast, `ep-support-triage` uses Python to do what code does best (sorting, parsing timestamps, aggregating counts, relational joins across YAMLs) and uses the LLM for what neural models do best (synthesizing evidence, diagnosing mechanisms, explaining root causes, and drafting customer communications).

---

## 2. Pipeline Phases

### Phase 0: Local Ingest (`ingest.py`)
No LLM is called during this phase. Execution takes approximately 15-25 seconds:

1. **Bundle Indexing (`bundle.py`):** Unpacks the main zip and any nested `nodes/<node>.zip` archives. Indexes all Kubernetes resource YAMLs (`yamls/cluster/` and `yamls/namespaced/`).
2. **Deterministic Facts (`facts.py`):** Summarizes node states, versions, unhealthy pods, VM states, Longhorn volume health, and firing Prometheus alerts.
3. **Unified Timeline (`timeline.py`):** Builds a single UTC sequence from K8s warning events, pod container termination states, Longhorn replica failures, VMI migrations, and critical node log entries.
4. **Log Error Signatures (`evidence.py`):** Scans all container logs, node service logs (`kubelet`, `rke2-server`, `containerd`, etc.), kernel logs, and bundle generation errors. Replaces transient identifiers (IPs, UUIDs, PVC names, hashes) with placeholders to deduplicate hundreds of thousands of error lines into a compact ranked list.
5. **Cross-Object Correlations (`correlate.py` & `nodehealth.py`):**
   - Matches VM restart timestamps against active Harvester upgrade phases.
   - Correlates Longhorn storage volumes with VM crashes.
   - Detects PodDisruptionBudgets (PDBs) with 0 allowed disruptions blocking node drains.
   - Inspects `containerd.log` to find unexpected container exits (e.g., exit code 2 or 137) of pods that were subsequently recreated and appear healthy in current YAMLs.
   - Inspects kernel health around the incident window to rule out physical disk errors, MCE/EDAC hardware faults, or NIC link flapping.
6. **Playbook Selection (`selector.py`):** Matches keywords from `case.txt` and cluster facts against available playbooks (`SKILL.md`) without calling an LLM.

### Phase 1: LLM Reasoning (`agent.py`)
The agent receives:
- The customer's ticket text (`case.txt`).
- The cluster facts, version overview, and correlations.
- The top error signatures (last 48 hours first).
- The warning/error timeline.
- The inlined text of up to 3 automatically selected playbooks.

The agent is granted a small budget of read-only tool calls (`TRIAGE_MAX_STEPS`, default 5) to verify specific hypotheses (e.g., grepping for a specific volume ID or checking an upstream issue).

When finished, the agent invokes `submit_report` with a structured JSON schema containing:
- Non-technical and technical summaries
- Case classification (`case_type`, `blocking`, `ongoing`, `severity`)
- Component list and confidence level
- Root cause, chronological timeline, findings with file:line citations
- Ruled out factors, side observations, customer actions, data to request, and draft email

### Phase 2: Validation and Rendering (`report.py`)
Python validates the structured JSON submitted by the LLM:
- **Heuristic consistency checks:** Alerts if the model marked a case as "RCA" while also marking `ongoing=true`, or if an upgrade is stuck but never mentioned in the report, or if data is requested without copy-pasteable commands.
- **Rendering:** Generates the final, engineer-ready `report.md` with headers, tables, code blocks, and consistency warnings at the top.

---

## 3. Supported LLM Backends

- **Gemini CLI (`gemini-cli`):** Runs the local `gemini` command headlessly in read-only mode. Uses a structured text protocol over stdin/stdout to execute tools. Zero setup beyond `gemini login`.
- **OpenAI / vLLM / LiteLLM (`openai`):** Compatible with any OpenAI API v1 endpoint. Intended for lab clusters running local open-weights models (e.g., `gpt-oss-20b`, `Qwen 2.5 14B/32B`) ensuring customer bundles never leave the lab.
