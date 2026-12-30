# ep-support-triage

L1 AI agent for **SUSE Virtualization (Harvester)** support cases. Given a case
(case.txt with what the customer wrote + support bundle) it produces a first-pass analysis for
the support engineer:

1. summary for non-technical readers and for engineers
2. case classification: ongoing incident / RCA / question / upgrade issue, blocking or not, severity
3. analysis with a UTC timeline of events and evidence (file:line, resources)
4. next steps: actions for the customer, data and commands to request, internal follow-up
5. TL;DR
6. draft email to the customer

**Current phase:** it runs locally on the laptop of whoever clones the repo,
with the local **Gemini CLI** as LLM (`gemini login`, nothing else to set up).
**Next step:** run it on the GPU lab Kubernetes cluster with a local model
(SUSE Inference Endpoint: vLLM + LiteLLM), so bundles never leave the lab. The
`openai` backend is already in place: see [Next step: the lab cluster](#next-step-the-lab-cluster-suse-inference-endpoint).

The report is a draft: a human reviews it, nothing is ever sent to the
customer automatically.

**New here?** Follow [docs/getting-started.md](docs/getting-started.md) for a full walkthrough.  
**Deep Dives:**
- [docs/architecture.md](docs/architecture.md) — Hybrid local + LLM architecture, pipeline stages, and design decisions.
- [docs/log-analysis.md](docs/log-analysis.md) — Error signature engine, year inference, and deterministic node health.
- [docs/tools-and-sources.md](docs/tools-and-sources.md) — Available tools, Algolia documentation search, and privacy safeguards.
- [docs/testing.md](docs/testing.md) — Automated offline test suite and synthetic bundle mocks.

## How it works

Local scripts do the heavy lifting; the model gets condensed facts and spends
as few tokens as possible.

```
case + support bundle
  │
  ├─ 0. ingest (local, no LLM, ~20 s)
  │     facts.json/.md     nodes, VMs, migrations, Longhorn, unhealthy pods, grouped
  │                        warning events, upgrades, firing alerts, version mismatch
  │     timeline.jsonl     events, conditions, restarts, replica failures, migrations,
  │                        node-log errors, all in UTC
  │     signatures.json    every error line of every pod and node log, normalised
  │                        (ids, IPs, volumes, node names -> placeholders) and grouped:
  │                        "this error, N times, first..last, on these pods, file:line"
  │     correlations       what an engineer cross-checks by hand (correlate.py):
  │                        upgrade phase windows and node states, PDBs with 0 allowed
  │                        disruptions hit by eviction loops (drain blockers), VMs
  │                        restarted in the last 7 days with their Longhorn volumes and
  │                        the storage errors around each restart, and the upgrade
  │                        phase the restarts fall into
  │     node health        containerd: unexpected container exits (crashes of pods that
  │                        were recreated, e.g. Longhorn instance-manager exit 2); kernel:
  │                        per-node checks around the incident (physical vs Longhorn iSCSI
  │                        disk errors, MCE/EDAC, NIC link down, OOM, fs errors), so the
  │                        report can say what was ruled out; OOM kill history (nodehealth.py)
  │     playbooks          chosen locally from facts + case text (selector.py)
  │
  ├─ 1. analyse (LLM)      ONE prompt with all of the above (~15k tokens), a few optional
  │                        tool calls to verify, then one structured submit_report
  └─ 2. render (local)     consistency checks on the result (e.g. "rca" but ongoing, PDB
                           blockers or an unfinished upgrade not mentioned, data requests
                           without a command), then report.md (+ result.json, prompt.md, trace.jsonl)
```

Why this shape: every LLM turn re-sends the whole conversation (with Gemini
CLI literally, it is stateless), so cost grows with the number of turns. There
is no separate "classify" or "write the report" call, and tool calls are
capped (`TRIAGE_MAX_STEPS`, default 5), and each tool result is cut at
`TRIAGE_TOOL_OUTPUT_CHARS` (default 6000) so the model asks precise questions.

The model can still dig with read-only tools:

| Tool | What it does |
|---|---|
| `get_resources`, `list_resource_types` | Kubernetes objects from `yamls/` (like `kubectl get`), summary table or YAML |
| `list_dir`, `read_file`, `tail_file`, `grep` | bundle files, confined to the bundle root |
| `query_timeline` | filter the pre-built timeline by regex, time window, severity |
| `load_skill` | troubleshooting playbooks (`SKILL.md`), loaded on demand |
| `search_harvester_source`, `read_harvester_source` | local Harvester checkout, **at the bundle's version tag** |
| `search_upstream_issues` | GitHub issues of harvester/harvester; queries with customer identifiers or IPs are refused |
| `search_docs` | official documentation of Harvester (docs.harvesterhci.io) and Longhorn (longhorn.io/docs) |
| `kubectl` | optional, read-only, against a support-bundle-kit simulator (`TRIAGE_SIM_KUBECONFIG`) |

Node logs (journald/klog) have no year: it is inferred walking back from the
bundle date, because node logs in a bundle often span more than a year.

## Quick start (laptop)

```bash
# 1. Create and activate the virtual environment
python3.12 -m venv .venv
source .venv/bin/activate

# 2. Install the package in editable mode with dev dependencies
pip install -e '.[dev]'
```

Once activated, the `triage` command is available directly in your shell:

```bash
# Facts and timeline only, no LLM:
triage --bundle ~/Downloads/supportbundle_xxx.zip --ingest-only

# See exactly what the model would receive, and its size, without calling it:
triage --bundle ~/Downloads/supportbundle_xxx.zip --case case.txt --dry-run

# Full triage with local Gemini CLI:
triage --backend gemini-cli --bundle ~/Downloads/supportbundle_xxx.zip --case case.txt

# Full triage with a sanitized bundle (customer privacy):
triage --backend gemini-cli --bundle ~/Downloads/sanitized_bundle/ \
  --case case.txt --mapping ~/Downloads/sanitized_bundle/mapping.tsv

# Full triage specifying a custom playbooks directory:
triage --backend gemini-cli --bundle ~/Downloads/supportbundle_xxx.zip --case case.txt --skills-dir /path/to/my-skills
```

`case.txt` is free text: paste what the customer wrote (subject, description,
later updates). Its first line becomes the report title.

**Customer Data Sanitization:** When using `--backend gemini-cli` with real customer data,
sanitize the bundle first using [harvester-bundle-sanitizer](https://github.com/glovecchi0/harvester-bundle-sanitizer)
(e.g. `harvester-bundle-sanitizer --bundle bundle.zip --out sanitized/`).
Passing `--mapping sanitized/mapping.tsv` adds all discovered customer identifiers
(domains, hosts, emails, IPs) to a local blocklist, preventing any accidental leaks
during external documentation or upstream issue searches.

Gemini CLI runs headless in an empty temporary folder, in read-only `plan` mode;
tools go through a JSON text protocol (`gemini_cli.py`). Optional:
`TRIAGE_GEMINI_MODEL`, and `GOOGLE_CLOUD_PROJECT` if your account requires it.
Set `TRIAGE_GEMINI_MODEL` to a fixed model: in auto mode Gemini CLI may add a
router model and its own overhead to every call (`trace.jsonl` shows tokens per model).
Prompts leave the machine: with customer bundles, sanitise them first (see Privacy).

Next step, against the lab endpoint (`TRIAGE_BACKEND=openai`, see `.env.example`):

```bash
set -a; source .env; set +a
.venv/bin/triage --bundle ~/Downloads/supportbundle_xxx.zip \
  --case case.txt --language English
```

Output goes to `runs/<bundle>-<timestamp>/` (git-ignored: it contains customer data).

### CLI Reference

| Option | Description |
|---|---|
| `--bundle PATH` | Support bundle `.zip` or extracted directory *(required)* |
| `--case PATH` | Path to `case.txt` with the customer's problem description |
| `--case-text TEXT` | Inline case description instead of `--case` |
| `--skills-dir PATH` / `--skills PATH` | Directory with custom `SKILL.md` playbooks (default `TRIAGE_SKILLS_DIR` or `../harvester-support`) |
| `--harvester-src PATH` | Path to local Harvester git clone (default `TRIAGE_HARVESTER_SRC` or `../harvester`) |
| `--backend {gemini-cli,openai}` | LLM backend (default `TRIAGE_BACKEND` or `gemini-cli`) |
| `--language LANG` | Language of the customer email draft (default `English`) |
| `--out PATH` | Custom output directory (default `runs/<bundle>-<timestamp>`) |
| `--dry-run` | Build the analysis prompt (`prompt.md`) and estimate token size without calling LLM |
| `--ingest-only` | Extract facts, timeline, and error signatures locally without calling LLM |
| `--mapping PATH` | Sanitizer `mapping.tsv`: its customer values are blocked from external queries |

### Knowledge sources (optional)

The agent can consult external playbooks and source code when available:
- **Playbooks / Skills:** Pass `--skills-dir <path>` or set `TRIAGE_SKILLS_DIR`. If present, relevant playbooks are automatically matched and injected into the prompt, and the agent can load others on demand via `load_skill`.
- **Harvester source:** Pass `--harvester-src <path>` or set `TRIAGE_HARVESTER_SRC`. If a local checkout with git tags is present, `search_harvester_source` reads code at the bundle's exact release version.

Tests (synthetic bundle + scripted fake LLM):

```bash
.venv/bin/python -m pytest -q
```

On macOS, `brew install grep` (GNU `ggrep`) makes the `grep` tool much faster than BSD grep.

## Next step: the lab cluster (SUSE Inference Endpoint)

Use the *SUSE Inference Endpoint* blueprint (vLLM + LiteLLM): OpenAI-compatible
API, virtual keys with budget, PVC model cache. Two things matter:

- **Model.** The agent needs reliable tool calling and ≥32k context. On one
  NVIDIA L2 (24 GB) try `openai/gpt-oss-20b` or a Qwen3 14B AWQ build. Phi-3-mini
  (4k context) is not enough. The two GPUs are on different nodes, so a model
  cannot be split across them: use the second one for a second replica or a
  smaller helper model.
- **vLLM tool calling.** Start vLLM with `--enable-auto-tool-choice` and the
  `--tool-call-parser` matching the model, and set `TRIAGE_CONTEXT_TOKENS` to the
  served `max-model-len`.

Create a LiteLLM virtual key for the agent instead of using the master key. If
LiteLLM's `detect_prompt_injection` callback is on, check it does not reject
log excerpts: bundle content is untrusted text by nature.

## Privacy

- With the local LLM the bundle is analysed as is, inside the lab.
- With `--backend gemini-cli` the prompt (facts, error samples, tool results)
  goes to Google. For customer bundles run [harvester-bundle-sanitizer](https://github.com/glovecchi0/harvester-bundle-sanitizer) first
  and give the sanitized folder to `--bundle`.
- The only external calls are GitHub issue search and official documentation search:
  queries containing node names, tenant namespaces, VM names, or IPs are refused locally.
  Pass `--mapping mapping.tsv` from [harvester-bundle-sanitizer](https://github.com/glovecchi0/harvester-bundle-sanitizer)
  to block every customer value it discovered (domains, hosts, emails, ...).
  Disable external searches completely with `TRIAGE_UPSTREAM_SEARCH=0`.
  See [docs/tools-and-sources.md](docs/tools-and-sources.md#6-privacy-external-calls-and-data-flow)
  for the full data flow and local firewall mechanics.

## Roadmap

**Phase 1: local (now)**

- [x] CLI on the engineer's laptop, with configurable skills and Harvester source checkouts
- [x] Local ingest: facts, timeline, error signatures, playbook selection
- [x] Single-prompt analysis with few tool calls, report rendered locally
- [x] Gemini CLI backend (`gemini login`)
- [x] Local correlations (upgrade phases, drain blockers, VM restarts and volumes) and report consistency checks
- [ ] Tune prompts and token usage on 3-5 real cases (evaluation cases in the gitignored `cases/` folder)
- [ ] Optional anonymisation step with [harvester-bundle-sanitizer](https://github.com/glovecchi0/harvester-bundle-sanitizer) before sending prompts to Gemini

**Phase 2: lab cluster (next step)**

- [ ] Deploy the SUSE Inference Endpoint blueprint with a tool-calling model (e.g. gpt-oss-20b) and a LiteLLM virtual key
- [ ] Container image + Kubernetes manifests (namespace, PVC for runs, Secret for the key)
- [ ] support-bundle-kit simulator in the pod, so playbooks can run `kubectl` as written
- [ ] Simple web UI to submit a case and read the report

**Later**

- [ ] Evaluation set: past cases with the engineer's real conclusion, to compare models and prompts
