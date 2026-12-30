# Log Analysis and Error Signatures

One of the core innovations of `ep-support-triage` is its ability to reduce hundreds of megabytes of raw logs into concise, deduplicated, and ranked **error signatures** in seconds.

---

## 1. The Error Signature Engine (`evidence.py`)

In a multi-node Kubernetes cluster, an issue (e.g., a volume disconnection or an authentication failure) often produces tens of thousands of repetitive log lines across multiple pods.

### Normalization
`evidence.py` replaces transient identifiers with semantic placeholders:
- Longhorn PVC volume names: `pvc-54e3a3f7-ee1f...` → `<pvc>`
- UUIDs: `01234567-89ab-cdef-...` → `<uuid>`
- IPv4 addresses: `192.168.122.10:6443` → `<ip>`
- Hex hashes & SHA256: `64e3f...` → `<hex>`
- Timestamps: `2026-01-10T10:04:00Z` → `<time>`
- Pod/replica replica random suffixes: `-r-f3cab374` → `-<id>`
- Quantities and durations: `120s`, `15MiB`, `4` → `<n>`
- Node names: `custnode1` → `<node>`

### The Resulting Signature
Instead of reading 1,500 lines of:
```text
2026-01-10T10:00:01Z level=error msg="no disk for replica pvc-54e3a3f7-ee1f-42e9-8dee-d637fe751261-r-f3cab374 on custnode1"
2026-01-10T10:00:02Z level=error msg="no disk for replica pvc-a9fad024-0b6e-4022-b49a-649e2b2b5fe3-r-e0c9dc87 on custnode2"
...
```
The LLM receives a single ranked entry in its prompt:
```text
- x1500 | 2026-01-10T10:00:01Z..2026-01-10T11:45:00Z | longhorn-system/longhorn-manager | custnode1,custnode2 | no disk for replica <pvc> on <node> | logs/longhorn-system/longhorn-manager-x/longhorn-manager.log:412
```
The entry tells the model:
1. **Count (`x1500`):** Exactly how many times it occurred.
2. **Window:** First and last occurrence in UTC.
3. **Scope:** Namespace and component (`longhorn-system/longhorn-manager`).
4. **Where:** Which pods or nodes experienced it.
5. **Sample:** A clean human-readable excerpt.
6. **Source:** The exact `file:line` pointer for verification via `read_file` or `grep`.

---

## 2. Multi-Format Error Detection

Logs in Harvester originate from different sources and formats. `evidence.py` detects errors using a multi-layer strategy:

1. **Structured Log Levels:** Recognizes `level=error`, `level=fatal`, `level=panic`, `"level":"error"`, `[ERROR]`, `[FATAL]`.
2. **Kubernetes klog Format:** Catches error lines matching `^[EF]\d{4}\s` (e.g. `E0110 10:04:00 ...`), capturing critical issues (such as `x509: certificate has expired` or `mvcc: database space exceeded`) even when the word "error" does not appear in the payload.
3. **System and Kernel Indicators:** Captures kernel OOM kills (`invoked oom-killer`, `Killed process`), NVMe controller resets, I/O timeouts, hung tasks, segfaults, connection timeouts, and certificate expirations.
4. **False Positive Filtering:** Ignores lines where error words appear in benign contexts, such as `failed=false`, `error=nil`, or `error=<nil>`.

---

## 3. Log Span and Year Inference (`logparse.py`)

Systemd journald exports (`Mar 03 05:40:58 host unit: msg`) and klog lines (`E0610 17:25:49 ...`) **do not contain the year**.

Because support bundles often span multiple months or cross the New Year boundary:
1. `logparse.py` reads the bundle creation date from `metadata.yaml` (`bundlecreatedat`).
2. It walks backwards from the last line of the log: the last line belongs to the bundle's creation year.
3. Every time a month jumps forward while going backwards (e.g., from January to December), the inferred year decreases by 1.

---

## 4. Deterministic Node Health (`nodehealth.py`)

`nodehealth.py` extracts node-level evidence that an engineer would typically collect by hand:

- **Unexpected Container Crashes:** Parses `containerd.log` for `TaskExit` events. Catches pods that crashed (e.g., Longhorn `instance-manager` with exit status 2 or 137) and were subsequently recreated by Kubernetes, making them appear healthy in current YAMLs.
- **Kernel Health:** Checks the incident window for physical disk errors vs virtual Longhorn (iSCSI) disk errors, CPU/RAM hardware faults (MCE/EDAC), network interface link down / bonding failover, OOM kills, and hung tasks.
- **Ruled-Out Evidence:** An empty check is treated as positive evidence. If MCE/EDAC has 0 hits and NIC link down has 0 hits, the report explicitly states that hardware and physical network links were ruled out.
