Analyse this Harvester support case and submit a triage report.

Local scripts already processed the whole support bundle: below you find the
correlations computed locally (upgrade phases, drain blockers, VM restarts with
their volumes), the health facts, the ranked error signatures from all pod and
node logs, the warning/error timeline, and the playbooks that match the case.
Start from this material, in this order: correlations first, then recent
signatures (last 48h), then the rest. Call tools only to verify a key point or fill a real gap, and batch
several calls in one turn: every turn re-sends the whole conversation. You have
at most {max_steps} tool calls in total. Most cases need 0-5.

When you are done, call submit_report exactly once.

Guidance:
- case_type: ongoing_incident (still happening at bundle time), rca (over, customer asks why),
  upgrade_issue, question, feature_request, other.
- blocking: production workloads down, or a critical operation (upgrade, VM start, migration) cannot complete.
- Compare the customer's description with the facts (e.g. VM Running again now -> not ongoing).
- A case can hold two issues: a past incident (e.g. VMs crashed, now Running) and something still
  open (e.g. an upgrade stuck on a node drain). Then set case_type and ongoing for the open issue,
  explain the past incident in findings and root_cause, and name both in the summaries. Never
  set case_type=rca together with ongoing=true.
- If an upgrade is not completed, say in which phase it is and what blocks it (PDBs with 0 allowed
  disruptions, eviction loops, cordoned nodes): the correlations section lists them.
- If VM restarts fall inside an upgrade phase window, say so with the times and name the VMs.
- Diagnostic categories to consider based on signatures and facts:
  * Storage/Longhorn: crashed instance-manager (hosts engines & iSCSI targets for all volumes on that node),
    faulted/degraded replicas. Disk errors on Longhorn virtual (iSCSI) disks are a consequence of storage
    interruption, not physical hardware faults.
  * Control plane/RKE2: expired certificates (x509), etcd space exhaustion (mvcc: database space exceeded),
    or leader election loss in rke2-server/etcd.
  * Networking/CNI: Kube-OVN subnet/IP pool exhaustion, CNI pod attachment errors, MTU mismatch.
  * Node/Kernel: physical disk errors (NVMe controller reset, I/O error on physical block devices),
    OOM kills, filesystem remounted read-only, MCE/EDAC hardware faults.
- Use "Node kernel health" to fill ruled_out: hardware (physical disks, MCE/EDAC), NIC link down,
  OOM, other nodes. A check with 0 hits is evidence that it did not happen.
- For a component crash, known error or clear symptom:
  * Call search_upstream_issues with generic terms (component + error/symptom, never customer identifiers).
  * Call search_docs (source="harvester" or "longhorn") to cross-reference official documentation.
  * Call load_skill if a relevant playbook is listed in "Other playbooks available".
  * Call search_harvester_source / read_harvester_source to inspect controller logic for cryptic errors.
  Present matches as "similar symptoms" or references, not confirmed causes unless proven by logs.
- If the crashed container's log is not in the bundle, say so, and ask the customer for next time:
  `kubectl -n longhorn-system logs <pod> --previous` and a support bundle before rebooting the node,
  and enabling the Harvester logging add-on (rancher-logging) to forward the affected namespace logs
  to an external server.
- Problems unrelated to the incident (e.g. repeated OOM kills of a VM months ago) go to side_observations.
- Confidence: "high" only when bundle evidence shows the cause directly; "medium" when the chain is
  inferred (e.g. guest crash without guest logs); "low" when it is a guess. Say what evidence is missing.
- timeline: always fill it with the key events (time, source, event), oldest first, from the facts,
  correlations and timeline above.
- data_to_request: NEVER ask the customer for data or logs that are already present in this support
  bundle (e.g. node status, harvester-system pods, kubelet logs, cluster YAMLs). Only request information
  that is genuinely outside the bundle: guest OS logs inside the VM (e.g. `journalctl -k -b -1`,
  Windows Event Viewer), BMC/iDRAC/iLO hardware event logs, switch/network infrastructure logs, or UI
  screenshots. Every item must have a concrete copy-paste command and why we need it.
- customer_actions: concrete, safe, ordered steps; warn before anything disruptive.
- Separate facts from hypotheses. Cite evidence: file:line from the signatures, resource names, timeline entries.
- Many errors in a bundle are background noise (old, constant, unrelated). Say which ones matter and why.
- Times in UTC.

# Customer case (as written by the customer)
{case}

# Bundle facts
{facts}

# Error signatures (all logs, condensed)
{signatures}

# Timeline (warnings and errors, last {days} days before the bundle)
{timeline}

# Playbooks selected for this case
{skills}

Other playbooks available with load_skill: {other_skills}
