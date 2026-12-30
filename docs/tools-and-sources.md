# Agent Tools and Knowledge Sources

The triage agent has access to a set of read-only tools defined in `triage/tools.py`. These tools allow the model to explore the extracted bundle, consult official documentation, check source code, and query upstream issues while enforcing strict privacy rules.

---

## 1. Bundle Inspection Tools

All bundle tools operate strictly within the sandbox of the extracted bundle root:

| Tool | Parameters | Description |
|---|---|---|
| `get_resources` | `resource`, `namespace`, `name`, `full` | Queries Kubernetes objects from indexed YAMLs (e.g. `nodes`, `virtualmachines`, `volumes.longhorn.io`). Can return a summary table or full YAML. |
| `list_resource_types` | `namespace` | Lists available Kubernetes resource kinds and counts found in the bundle. |
| `query_timeline` | `contains`, `since`, `until`, `severity`, `limit` | Queries the pre-built UTC timeline (events, conditions, container terminations, migrations, node log alerts). |
| `list_dir` | `path` | Lists files and subdirectories relative to the bundle root. |
| `read_file` | `path`, `offset`, `limit` | Reads lines from any file within the bundle with pagination. |
| `tail_file` | `path`, `lines` | Reads the last N lines of a file (useful for active log investigation). |
| `grep` | `pattern`, `path`, `ignore_case`, `max_matches` | Fast regular expression search across bundle files (uses GNU `ggrep` if installed). |

---

## 2. Official Documentation Search (`search_docs`)

The agent can query official online documentation using Algolia DocSearch:

```python
search_docs(query="replica rebuilding bandwidth limit", source="longhorn")
```

Supported sources:
- `harvester` *(default)*: Official Harvester documentation (`https://docs.harvesterhci.io/`).
- `longhorn`: Official Longhorn documentation (`https://longhorn.io/docs/`).

Results provide hierarchical headings, direct section URLs, and excerpt snippets.

---

## 3. Upstream Issue Search (`search_upstream_issues`)

The agent can query public GitHub issues to check for known bugs and workarounds:

```python
search_upstream_issues(query="instance-manager exit status 2", repo="longhorn")
```

Supported repositories:
- `harvester` (`harvester/harvester`)
- `longhorn` (`longhorn/longhorn`)
- `kubevirt` (`kubevirt/kubevirt`)
- `rancher` (`rancher/rancher`)
- `rke2` (`rancher/rke2`)

---

## 4. Source Code Navigation

When an error message is cryptic, the agent can inspect the Harvester controller code at the exact version tag matching the bundle:

| Tool | Parameters | Description |
|---|---|---|
| `search_harvester_source` | `pattern`, `path` | `git grep` the local Harvester clone (`TRIAGE_HARVESTER_SRC` or `--harvester-src`) at the bundle's release tag. |
| `read_harvester_source` | `path`, `offset`, `limit` | Reads controller source files at the matching tag (e.g. `pkg/controller/master/upgrade/...`). |

---

## 5. Playbooks and Skills (`load_skill`)

Playbooks are stored as `SKILL.md` files following the agentskills standard:
- During Stage 0 (`selector.py`), up to 3 matching playbooks are automatically selected based on cluster facts and ticket keywords, and inlined into the initial prompt.
- If the agent discovers a secondary issue (e.g. an upgrade issue that turns out to be caused by a managed chart failure), it can load additional playbooks on demand:
  ```python
  load_skill(name="harvester-managedchart-failure")
  ```

Skills can be configured via `--skills-dir <path>` or `TRIAGE_SKILLS_DIR`.

---

## 6. Privacy, External Calls, and Data Flow

A core design requirement is that **customer data must never leak to external services**.

```
                       [ Your Laptop / Lab ]
                                │
   ┌────────────────────────────┼────────────────────────────┐
   │                            │                            │
   ▼                            ▼                            ▼
[ Bundle & mapping.tsv ]   [ Python Local Filter ]     [ Local Playbooks & Code ]
(stays on local disk)      (evaluates blocked tokens)  (stays on local disk)
                                │
                    Is query generic & clean?
                     ├── YES ──► External Search (GitHub / Algolia)
                     └── NO  ──► BLOCKED LOCALLY (0 packets sent)
```

### 1. What goes to the LLM?
- **With a sanitized bundle (`--bundle sanitized/`):** The prompt sent to Gemini CLI contains only anonymized placeholders (`node-1`, `example.com`, `<pvc>`, `<uuid>`). No real customer names, IPs, domains, or credentials leave the laptop.
- **With the lab endpoint (`TRIAGE_BACKEND=openai`):** When deployed on the SUSE GPU lab cluster, all traffic stays strictly within the lab network. Bundles and prompts never touch the public internet.

### 2. What external outbound calls can the agent make?
The agent can **only** make two external outbound API calls during triage:
1. `search_upstream_issues`: Queries GitHub Issues API (`https://api.github.com/search/issues`) for public bugs in Harvester, Longhorn, KubeVirt, Rancher, and RKE2.
2. `search_docs`: Queries Algolia DocSearch API for official Harvester (`docs.harvesterhci.io`) and Longhorn (`longhorn.io/docs`) documentation.

No other network requests are ever made by the agent.

### 3. How `mapping.tsv` acts as a local firewall
The `mapping.tsv` file produced by [harvester-bundle-sanitizer](https://github.com/glovecchi0/harvester-bundle-sanitizer) contains the secret lookup table:
```text
original_customer_value <TAB> anonymized_replacement
```

- **`mapping.tsv` is NEVER sent online.** It stays exclusively on your local disk.
- At startup, Python reads `mapping.tsv` and loads all original customer values into a memory blocklist (`blocked_tokens`), alongside all node names, tenant namespaces, and VM names auto-discovered in the bundle.
- **Before any outbound query is sent** to GitHub or Algolia, Python inspects the search text locally:
  - If the query contains an **IPv4 address**, it is **immediately blocked locally**.
  - If the query contains any **original customer token** (hostnames, domains, emails, company names), it is **immediately blocked locally**.
  - No HTTP request is dispatched; the tool returns a local refusal message to the LLM telling it to rephrase using generic technical terms.
  - Only clean, generic technical queries (e.g. `instance-manager exit status 2` or `volume replica rebuild failed`) are allowed out.

### 4. Total "Radio Silence" Mode (`TRIAGE_UPSTREAM_SEARCH=0`)
In air-gapped, high-security, or strictly confidential environments where **no outbound HTTP traffic** is permitted:

```bash
export TRIAGE_UPSTREAM_SEARCH=0
```

When set to `0`:
- `search_upstream_issues` and `search_docs` are completely disabled.
- The agent makes **zero network calls** to GitHub, Algolia, or external documentation.
- All analysis runs 100% offline using the bundle contents and local playbooks (`--skills-dir`).
