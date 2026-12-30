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

## 6. Privacy and Data Leak Prevention

Whenever an external query is made (`search_docs` or `search_upstream_issues`):

1. **Blocked Tokens Check:** The query is compared against customer identifiers discovered during bundle indexing (node names, customer VM names, tenant namespaces). If any customer token appears in the query, the tool **refuses the call locally** without making an HTTP request.
2. **IP Address Protection:** Queries containing IPv4 addresses (`\b\d{1,3}(\.\d{1,3}){3}\b`) are immediately rejected.
3. **Mapping Sanitization (`--mapping`):** If a `mapping.tsv` file produced by [harvester-bundle-sanitizer](https://github.com/glovecchi0/harvester-bundle-sanitizer) is provided, all customer hostnames, emails, and custom tokens are added to the blocked token list.
4. **Kill Switch:** External searches can be completely disabled by setting `TRIAGE_UPSTREAM_SEARCH=0`.
