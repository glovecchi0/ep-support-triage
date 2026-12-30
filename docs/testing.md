# Testing Guide

`ep-support-triage` includes an automated test suite implemented with `pytest`. Tests run completely offline and finish in less than 1 second, without requiring real support bundles or live LLM credentials.

---

## 1. Running Tests

From the repository root (with your virtual environment activated):

```bash
# Run all tests
pytest -q

# Run with verbose test names
pytest -v
```

---

## 2. Test Architecture

The test suite is located in `tests/test_pipeline.py` and is built on deterministic synthetic primitives:

### In-Memory Synthetic Bundle (`make_bundle`)
Rather than shipping multi-hundred-megabyte real bundles in git:
- `make_bundle(tmp)` builds a minimal, valid Harvester bundle directory structure.
- It writes simulated node YAMLs (`yamls/cluster/v1/nodes.yaml`), VM objects (`virtualmachines.yaml`), Longhorn volumes and replicas, Prometheus alerts, and nested `nodes/custnodeX.zip` archives with synthetic log files.
- It tests realistic edge cases, such as logs crossing year boundaries (Dec 31 → Jan 01) to verify year inference.

### Scripted Fake LLM (`FakeChat`)
The end-to-end agent test (`test_agent_end_to_end`) uses a deterministic mock chat client:
- It verifies that the initial prompt receives all local facts, condensed error signatures, and selected playbooks.
- It validates the tool protocol by requesting a tool call (e.g. `get_resources`) and asserting that the tool output is returned in the next turn.
- It simulates the structured `submit_report` call and ensures the pipeline produces a rendered `report.md` with no extra LLM rounds.

---

## 3. What the Tests Verify

| Test Case | Scope |
|---|---|
| `test_year_inference_across_new_year` | Verifies that journald and klog timestamps without years correctly infer year boundaries backwards from `bundlecreatedat`. |
| `test_ingest_facts_and_timeline` | Tests Stage 0 extraction of node conditions, unhealthy pods, VM states, Longhorn health, and chronologically ordered UTC timeline. |
| `test_tools_sandbox_and_privacy` | Asserts that file tools are strictly confined to the bundle root (path traversal attacks rejected) and that external queries with customer tokens or IPs are refused. |
| `test_agent_end_to_end` | Runs the full pipeline from bundle ingest to markdown report generation with the scripted model. |
| `test_selector_uses_facts_and_text` | Checks deterministic playbook matching based on ticket keywords and cluster anomalies. |
| `test_error_signatures_group_and_normalize` | Validates that UUIDs, PVC names, IP addresses, and hex hashes are normalized to placeholders and error lines are deduplicated. |
| `test_text_tool_protocol` | Tests the JSON text protocol used by models without native function calling (including Gemini CLI). |
| `test_gemini_cli_backend_with_fake_binary` | Validates headless subprocess interaction with the Gemini CLI binary. |
| `test_correlations_and_report_checks` | Tests upgrade phase window matching, PDB drain blockers, and report heuristic consistency warnings. |
| `test_node_health_container_crash_and_ruled_out` | Tests parsing of containerd exit codes and kernel hardware checks (MCE, NIC link, NVMe). |
| `test_bundle_wide_log_scanning_and_error_signatures` | Verifies scanning of non-standard node logs (e.g. `cloud-init`), klog certificate expiry errors, and bundle generation errors. |
| `test_cli_skills_and_harvester_src_flags` | Tests CLI argument parsing for `--skills-dir` and `--harvester-src`. |
| `test_search_docs_privacy_and_sources` | Tests official documentation search schemas and privacy enforcement. |
