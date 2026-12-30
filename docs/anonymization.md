# In-Flight Anonymization and Reverse-Mapping

This document explains the architecture and design of the native, in-memory anonymization engine in `ep-support-triage`.

---

## 1. The Problem with Offline Sanitizers

Historically, analyzing support bundles with external LLMs required an offline preprocessing step with separate disk sanitizers:

1. **Disk and I/O Overhead:** An engineer had to unpack, rewrite, and repack multi-gigabyte archives on disk just to replace a few dozen customer strings.
2. **Double Work for Engineers:** The final report returned by the model contained artificial names (`node-01`, `vm-alpha`). To reply to the customer, the support engineer had to manually cross-reference and translate every artificial entity back to the customer's real infrastructure.
3. **Tool Incompatibility:** If the model decided to use tools (like `grep` or `read_file`) searching for the artificial names it saw in the prompt, those queries failed against the real bundle.

---

## 2. The In-Flight Architecture

`ep-support-triage` performs bidirectional anonymization **in memory (in-flight)**. The bundle on disk remains untouched, and all network interactions with cloud LLMs are automatically sanitized and restored.

```
                  [ Real Support Bundle on Disk ]
                                │
               Phase 0: Local Ingest (Facts, Signatures)
                                │
                                ▼
                       [ Anonymizer Engine ]
                     (generates mapping in RAM)
                                │
                    Anonymize Prompt in Memory
                                │
                                ▼
                       [ LLM (Gemini CLI) ]
                    (sees only node-01, vm-01...)
                                │
                        Calls Tool (e.g. grep)
                                │
             ┌──────────────────┴──────────────────┐
             ▼                                     ▼
      [ Tool Proxy ]                        [ Tool Proxy ]
   (translates arguments:                (translates results:
    node-01 -> real_node)                 real_node -> node-01)
             │                                     ▲
             └────────► Real Bundle Read ──────────┘
                                │
                     Submits submit_report
                                │
             ┌──────────────────┴──────────────────┐
             ▼                                     ▼
  [ report_anonymized.md ]               [ Reverse-Mapping ]
 (audit / compliance copy)                         │
                                                   ▼
                                             [ report.md ]
                                      (real customer names,
                                       ready for the ticket)
```

---

## 3. How the Entity Mapping is Generated

At startup, Python scans the bundle facts and case text to build a bidirectional translation dictionary:

1. **Node Names:** Real server names (`prod-server-01`, `custnode1`) are mapped to clean identifiers (`node-01`, `node-02`).
2. **Virtual Machine and VMI Names:** Customer VM and VMI names (`database-worker-01`, `db01`) are mapped to predictable entities (`vm-01`, `vm-02`).
3. **Tenant Namespaces:** User namespaces (excluding system namespaces such as `kube-*`, `cattle-*`, `harvester-*`, `longhorn-*`, `fleet-*`, `monitoring`, `default`) are mapped to (`tenant-a`, `tenant-b`).
4. **User Pods:** Pods running within tenant namespaces are mapped to (`app-pod-01`, `app-pod-02`). Virt-launcher pods inherit the masked VM identifier automatically.
5. **IP Addresses:** Customer IPv4 addresses discovered in facts, logs, and ticket text are deterministically mapped to simulated RFC 1918 addresses (`192.168.10.x`).
6. **Corporate Domains:** Any customer corporate domain or internal cluster suffix (e.g. `company.corp`, `internal.lan`) is replaced with `customer.local`.

### Longest-Match-First Replacement
To prevent short entity names from corrupting compound identifiers (for example, a node named `db` replacing part of the word `database`), the replacement engine:
- Sorts all search keys by length descending.
- Uses word boundaries (`\b`) for alphanumeric tokens.

---

## 4. Transparent Tool Call Proxy

When the LLM decides to investigate with tools (`grep`, `read_file`, `get_resources`, etc.):

1. **Argument Translation (De-anonymization):** The model passes arguments using anonymous names (e.g. `grep(pattern="node-02")`). The proxy translates this to the real entity name (`grep(pattern="prod-server-02")`) before executing the tool.
2. **Execution:** The tool runs against the real, uncompressed bundle on disk.
3. **Result Translation (Re-anonymization):** Before the tool output is returned to the model, the proxy passes the output through the anonymizer. Real node names, tenant names, IPs, and corporate domains are masked again.

The model never sees real customer identifiers, and the local bundle tools work without error.

---

## 5. Dual Report Artifacts for Compliance and Audit

Every run with in-flight anonymization produces two sets of artifacts in `runs/<case>/`:

| File | Audience & Purpose |
|---|---|
| `report_anonymized.md` | **Audit & Compliance:** Exactly what the LLM produced. Contains zero customer identifiers. Safe to share with DPOs, use in internal training, or file in team knowledge bases. |
| `result_anonymized.json` | The raw structured JSON payload returned by the model. |
| `prompt_anonymized.md` | The exact prompt sent across the wire to the model. |
| `mapping.json` | The secret translation table generated for this run (stored locally only). |
| `report.md` | **Customer Ticket Response:** The restored report with all real customer server names, VM names, and storage volumes, ready for the support engineer to review and send to the customer. |
| `result.json` | The restored structured JSON payload. |

---

## 6. Configuration

In-flight anonymization is enabled by default when using cloud backends like Gemini CLI:

```bash
# Default: anonymization is active, dual reports are produced
triage --bundle bundle.zip --case case.txt

# Explicitly disable anonymization (e.g. for air-gapped lab runs)
triage --bundle bundle.zip --case case.txt --no-anonymize
```
