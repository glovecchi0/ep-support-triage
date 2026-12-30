"""End-to-end tests on a tiny synthetic bundle, with a scripted fake LLM."""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import yaml

from triage.agent import Case, TriageAgent
from triage.bundle import open_bundle, sensitive_tokens
from triage.config import Config
from triage.ingest import ingest
from triage.logparse import iter_lines
from triage.skills import discover
from triage.tools import ToolBox


def _write_list(path: Path, items: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"apiVersion": "v1", "items": items}))


def make_bundle(tmp: Path) -> Path:
    root = tmp / "supportbundle_test"
    (root / "nodes").mkdir(parents=True)
    (root / "metadata.yaml").write_text(yaml.safe_dump({
        "bundlename": "bundle-test", "kubernetesversion": "v1.31.4+rke2r1",
        "bundlecreatedat": "2026-01-10T12:00:00Z"}))
    _write_list(root / "yamls/cluster/v1/nodes.yaml", [
        {"kind": "Node", "metadata": {"name": "custnode1", "labels": {"node-role.kubernetes.io/control-plane": "true"}},
         "status": {"conditions": [{"type": "Ready", "status": "True", "lastTransitionTime": "2026-01-01T00:00:00Z"}]}},
        {"kind": "Node", "metadata": {"name": "custnode2"}, "spec": {"unschedulable": True},
         "status": {"conditions": [{"type": "Ready", "status": "False", "lastTransitionTime": "2026-01-10T10:00:00Z",
                                    "reason": "KubeletNotReady"}]}},
    ])
    _write_list(root / "yamls/namespaced/acme/kubevirt.io/v1/virtualmachines.yaml", [
        {"kind": "VirtualMachine", "metadata": {"name": "db01", "namespace": "acme"},
         "status": {"printableStatus": "ErrorUnschedulable"}}])
    _write_list(root / "yamls/namespaced/acme/v1/events.yaml", [
        {"kind": "Event", "type": "Warning", "reason": "FailedScheduling", "message": "0/2 nodes are available",
         "involvedObject": {"kind": "Pod", "name": "virt-launcher-db01-x", "namespace": "acme"},
         "lastTimestamp": "2026-01-10T10:05:00Z", "count": 4}])
    (root / "logs/acme/virt-launcher-db01-x").mkdir(parents=True)
    (root / "logs/acme/virt-launcher-db01-x/compute.log").write_text(
        "2026-01-10T10:04:00Z error: disk I/O failure on vda\n")
    # Node log spanning a year boundary: Dec (previous year) -> Jan (bundle year).
    kernel = ("Dec 30 23:59:00.000001 custnode2 kernel: Linux version 5.14.21\n"
              "Jan 10 09:59:00.000001 custnode2 kernel: nvme nvme0: I/O 12 QID 3 timeout, reset controller\n")
    with zipfile.ZipFile(root / "nodes/custnode2.zip", "w") as zf:
        zf.writestr("custnode2/logs/kernel.log", kernel)
        zf.writestr("custnode2/configs/etc/harvester-release.yaml", "harvester: v1.5.1\nos: Harvester v1.5.1\n")
    return root


def test_year_inference_across_new_year(tmp_path: Path) -> None:
    p = tmp_path / "kernel.log"
    p.write_text("Dec 30 23:59:00.1 h kernel: a\nJan 10 09:59:00.1 h kernel: b\n")
    anchor = datetime(2026, 1, 10, 12, tzinfo=timezone.utc)
    lines = list(iter_lines(p, anchor))
    assert [ll.ts.year for ll in lines] == [2025, 2026]
    wanted = list(iter_lines(p, anchor, wanted={1}))
    assert len(wanted) == 1 and wanted[0].ts.year == 2025


def test_ingest_facts_and_timeline(tmp_path: Path) -> None:
    ing = ingest(make_bundle(tmp_path), tmp_path / "run")
    f = ing.facts
    assert f["versions"]["harvester"] == "v1.5.1"
    bad = [n for n in f["nodes"] if n["ready"] != "True"]
    assert bad and bad[0]["name"] == "custnode2" and bad[0]["unschedulable"]
    assert f["vms"]["not_running_or_stopped"][0]["status"] == "ErrorUnschedulable"
    msgs = [e["message"] for e in ing.timeline]
    assert any("nvme" in m for m in msgs)
    assert any("FailedScheduling" in m for m in msgs)
    assert [e["ts"] for e in ing.timeline] == sorted(e["ts"] for e in ing.timeline)
    assert (tmp_path / "run/facts.md").exists() and (tmp_path / "run/timeline.jsonl").exists()


def test_tools_sandbox_and_privacy(tmp_path: Path) -> None:
    b = open_bundle(make_bundle(tmp_path), tmp_path / "w")
    tb = ToolBox(Config(), b, [], {}, sensitive_tokens(b))
    assert "outside" in tb.call("read_file", {"path": "../../../etc/passwd"})
    assert "refused" in tb.call("search_upstream_issues", {"query": "custnode2 nvme timeout"})
    assert "refused" in tb.call("search_upstream_issues", {"query": "db01 crash"})
    assert "refused" in tb.call("search_upstream_issues", {"query": "error from 10.1.2.3"})
    assert "ErrorUnschedulable" in tb.call("get_resources", {"resource": "virtualmachines"})
    assert "I/O failure" in tb.call("grep", {"pattern": "I/O failure", "path": "logs"})
    assert "unknown tool" in tb.call("rm_rf", {})


SUBMIT = {
    "summary_non_technical": "A server stopped working and one database VM could not start.",
    "summary_technical": "custnode2 NotReady since 10:00; nvme timeout in kernel log.",
    "case_type": "ongoing_incident", "ongoing": True, "ongoing_reason": "node still NotReady",
    "blocking": True, "blocking_reason": "db01 down", "severity": "high", "components": ["node", "vm"],
    "confidence": "medium", "timeline": [{"time": "2026-01-10T09:59:00Z", "source": "kernel.log", "event": "nvme timeout"}],
    "findings": [{"finding": "custnode2 NotReady", "evidence": "nodes.yaml"}],
    "root_cause": "nvme timeout on custnode2",
    "data_to_request": [{"what": "NVMe health", "command": "nvme smart-log /dev/nvme0", "why": "disk errors"}],
    "tldr": ["node down"], "email_subject": "Your case", "email_body": "Dear customer, ...",
}


class FakeChat:
    """Scripted model: one tool call, then submit_report."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def complete(self, messages, tools=None, json_mode=False):
        self.calls.append({"messages": messages, "tools": tools})
        last = messages[-1]
        if last["role"] != "tool":
            return {"role": "assistant", "content": "", "tool_calls": [{
                "id": "c1", "type": "function",
                "function": {"name": "get_resources", "arguments": json.dumps({"resource": "nodes"})}}]}
        assert "custnode2" in last["content"]  # the tool result reached the model
        return {"role": "assistant", "content": "", "tool_calls": [{
            "id": "c2", "type": "function",
            "function": {"name": "submit_report", "arguments": json.dumps(SUBMIT)}}]}


def _skills(tmp: Path) -> Path:
    d = tmp / "skills/harvester-vm-failure"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: harvester-vm-failure\ndescription: vm playbook\n---\n# Steps\ncheck the vm\n")
    return tmp / "skills"


def test_agent_end_to_end(tmp_path: Path) -> None:
    run = tmp_path / "run"
    ing = ingest(make_bundle(tmp_path), run)
    chat = FakeChat()
    agent = TriageAgent(Config(), chat, ing, discover(_skills(tmp_path)), run, log=lambda *a: None)
    report = agent.run(Case("Subject: VM db01 down\nOur database VM does not start since this morning.")).read_text()
    assert len(chat.calls) == 2  # one tool round + submit: no separate classify/report calls
    first_prompt = chat.calls[0]["messages"][1]["content"]
    assert "check the vm" in first_prompt  # playbook selected locally and inlined
    assert "error signatures" in first_prompt and "I/O failure" in first_prompt
    for section in ("## 1. Summary", "## 2. Case classification", "## 3. Analysis", "## 4. Next steps",
                    "## 5. TL;DR", "## 6. Draft email"):
        assert section in report
    assert "nvme smart-log /dev/nvme0" in report and "| Blocking | yes" in report
    assert json.loads((run / "result.json").read_text())["root_cause"] == "nvme timeout on custnode2"
    kinds = [json.loads(l)["kind"] for l in (run / "trace.jsonl").read_text().splitlines()]
    assert kinds[-1] == "done" and "tool" in kinds and "submit" in kinds


def test_selector_uses_facts_and_text(tmp_path: Path) -> None:
    from triage.selector import select
    b = open_bundle(make_bundle(tmp_path), tmp_path / "w")
    from triage.facts import collect
    avail = {"harvester-vm-failure", "harvester-maintenance-mode-failure", "harvester-longhorn-failure"}
    chosen = dict(select(b, collect(b), "VM down", avail))
    assert "harvester-vm-failure" in chosen and "harvester-maintenance-mode-failure" in chosen  # cordoned node


def test_error_signatures_group_and_normalize(tmp_path: Path) -> None:
    from triage import evidence
    root = make_bundle(tmp_path)
    log = root / "logs/longhorn-system/longhorn-manager-abc12/longhorn-manager.log"
    log.parent.mkdir(parents=True)
    log.write_text(
        '2026-01-10T10:00:00Z time="x" level=error msg="no disk for replica pvc-54e3a3f7-ee1f-42e9-8dee-d637fe751261-r-f3cab374 on custnode1"\n'
        '2026-01-10T11:00:00Z time="x" level=error msg="no disk for replica pvc-a9fad024-0b6e-4022-b49a-649e2b2b5fe3-r-e0c9dc87 on custnode2"\n'
        '2026-01-10T11:30:00Z time="x" level=info msg="all good, failed=false"\n')
    b = open_bundle(root, tmp_path / "w")
    sigs = [s for s in evidence.collect(b) if s.scope == "longhorn-system/longhorn-manager"]
    assert len(sigs) == 1 and sigs[0].count == 2
    assert sigs[0].first == "2026-01-10T10:00:00Z" and sigs[0].last == "2026-01-10T11:00:00Z"
    assert "<pvc>" in sigs[0].sig and "<node>" in sigs[0].sig


def test_text_tool_protocol() -> None:
    from triage.gemini_cli import parse_reply, render_prompt
    tools = [{"type": "function", "function": {"name": "grep", "description": "search",
              "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}}, "required": ["pattern"]}}}]
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "type": "function",
             "function": {"name": "grep", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "a", "content": "RESULT"}]
    text = render_prompt(msgs, tools, False)
    assert "TOOL RESULT (grep)" in text and "- grep(pattern: string" in text
    m = parse_reply('```json\n{"tool_calls": [{"name": "grep", "arguments": {"pattern": "x"}}]}\n```', tools)
    assert m["tool_calls"][0]["function"]["name"] == "grep"
    assert json.loads(m["tool_calls"][0]["function"]["arguments"]) == {"pattern": "x"}
    assert parse_reply('{"content": "done"}', tools)["content"] == "done"
    assert parse_reply("not json at all", tools)["content"] == "not json at all"


def test_gemini_cli_backend_with_fake_binary(tmp_path: Path) -> None:
    from triage.gemini_cli import GeminiCLIChat
    fake = tmp_path / "gemini"
    fake.write_text("#!/bin/sh\ncat > " + str(tmp_path / "stdin.txt") + "\n"
                    "echo '{\"response\": \"{\\\"tool_calls\\\": [{\\\"name\\\": \\\"grep\\\", "
                    "\\\"arguments\\\": {\\\"pattern\\\": \\\"oom\\\"}}]}\", "
                    "\"stats\": {\"models\": {\"m\": {\"tokens\": {\"prompt\": 123, \"candidates\": 7}}}}}'\n")
    fake.chmod(0o755)
    cfg = Config()
    cfg.gemini_bin = str(fake)
    tools = [{"type": "function", "function": {"name": "grep", "parameters": {"type": "object", "properties": {}}}}]
    out = GeminiCLIChat(cfg).complete([{"role": "user", "content": "hello"}], tools=tools)
    assert out["tool_calls"][0]["function"]["name"] == "grep"
    assert out["_usage"]["prompt"] == 123 and out["_usage"]["completion"] == 7
    assert out["_usage"]["models"]["m"]["prompt"] == 123
    assert "hello" in (tmp_path / "stdin.txt").read_text()


def test_correlations_and_report_checks(tmp_path: Path) -> None:
    from triage import correlate
    from triage.evidence import Sig
    from triage.report import check
    root = make_bundle(tmp_path)
    _write_list(root / "yamls/cluster/harvesterhci.io/v1beta1/upgrades.yaml", [
        {"kind": "Upgrade", "metadata": {"name": "hvst-upgrade-x", "namespace": "harvester-system",
                                         "creationTimestamp": "2026-01-10T08:00:00Z",
                                         "labels": {"harvesterhci.io/upgradeState": "UpgradingNodes"}},
         "spec": {"version": "v1.5.1"},
         "status": {"previousVersion": "v1.4.2", "conditions": [
             {"type": "NodesPrepared", "status": "True", "lastUpdateTime": "2026-01-10T09:00:00Z"},
             {"type": "SystemServicesUpgraded", "status": "True", "lastUpdateTime": "2026-01-10T09:20:00Z"},
             {"type": "NodesUpgraded", "status": "Unknown"}],
             "nodeStatuses": {"custnode2": {"state": "Pre-drained"}}}}])
    _write_list(root / "yamls/namespaced/longhorn-system/policy/v1/poddisruptionbudgets.yaml", [
        {"kind": "PodDisruptionBudget", "metadata": {"name": "instance-manager-abc", "namespace": "longhorn-system"},
         "spec": {"selector": {"matchLabels": {"longhorn.io/node": "custnode2"}}},
         "status": {"disruptionsAllowed": 0}}])
    _write_list(root / "yamls/namespaced/acme/kubevirt.io/v1/virtualmachines.yaml", [
        {"kind": "VirtualMachine", "metadata": {"name": "db01", "namespace": "acme",
                                                "creationTimestamp": "2025-06-01T00:00:00Z"},
         "status": {"printableStatus": "Running"}}])
    _write_list(root / "yamls/namespaced/acme/kubevirt.io/v1/virtualmachineinstances.yaml", [
        {"kind": "VirtualMachineInstance", "metadata": {"name": "db01", "namespace": "acme",
                                                        "creationTimestamp": "2026-01-10T09:10:00Z"},
         "spec": {"volumes": [{"name": "d", "persistentVolumeClaim": {"claimName": "db01-root"}}]},
         "status": {"phase": "Running", "nodeName": "custnode1"}}])
    _write_list(root / "yamls/namespaced/acme/v1/persistentvolumeclaims.yaml", [
        {"kind": "PersistentVolumeClaim", "metadata": {"name": "db01-root", "namespace": "acme"},
         "spec": {"volumeName": "pvc-1111"}}])
    (root / "logs/longhorn-system/instance-manager-x").mkdir(parents=True)
    (root / "logs/longhorn-system/instance-manager-x/instance-manager.log").write_text(
        "2026-01-10T09:09:30.123Z level=error msg=\"I/O error on pvc-1111: no backend available\"\n")
    sig = Sig("cattle-system/rancher", 'error evicting pods/"instance-manager-abc"', 'error evicting pods/"instance-manager-abc"',
              "logs/cattle-system/rancher/rancher.log:10", 5, "2026-01-10T10:00:00Z", "2026-01-10T11:00:00Z", ["rancher"])

    b = open_bundle(root, tmp_path / "work")
    c = correlate.collect(b, [sig])
    assert c["upgrades_in_progress"][0]["to"] == "v1.5.1"
    assert c["drain"]["blocking_now"][0]["pdb"] == "longhorn-system/instance-manager-abc"
    r = c["vm_restarts"][0]
    assert r["vm"] == "acme/db01" and r["volumes"] == {"db01-root": "pvc-1111"}
    assert r["storage_log"]["pvc-1111"]["errors"] == 1
    assert "system services" in c["incident_window"]["during_upgrade_phase"]
    text = correlate.summarize(c)
    assert "instance-manager-abc" in text and "acme/db01" in text

    facts = {"upgrades": [{"name": "hvst-upgrade-x", "conditions": ["NodesUpgraded=Unknown"]}], "correlations": c}
    bad = {"case_type": "rca", "ongoing": True, "confidence": "high", "root_cause": "probably storage",
           "timeline": [], "data_to_request": [{"what": "logs"}]}
    w = " ".join(check(bad, facts))
    for needle in ("ongoing=yes", "hypothesis", "upgrade", "PodDisruptionBudget", "command", "timeline"):
        assert needle in w, needle


def test_node_health_container_crash_and_ruled_out(tmp_path: Path) -> None:
    from triage import nodehealth
    root = make_bundle(tmp_path)
    sb, cid = "a" * 64, "b" * 64
    containerd = "\n".join([
        f'time="2026-01-01T07:00:00.1Z" level=info msg="RunPodSandbox for name:\\"instance-manager-x\\"  uid:\\"u\\"  namespace:\\"longhorn-system\\" returns sandbox id \\"{sb}\\""',
        f'time="2026-01-01T07:00:01.1Z" level=info msg="CreateContainer within sandbox \\"{sb}\\" for name:\\"instance-manager\\" returns container id \\"{cid}\\""',
        f'time="2026-01-10T09:00:00.1Z" level=info msg="received exit event container_id:\\"{cid}\\"  id:\\"{cid}\\"  exit_status:2  exited_at:{{seconds:1}}"',
    ]) + "\n"
    kernel = "\n".join([
        "Jan 01 07:00:02.000001 custnode1 kernel: scsi host7: iSCSI Initiator over TCP/IP",
        "Jan 01 07:00:02.100001 custnode1 kernel: sd 7:0:0:1: [sdb] 2048 512-byte logical blocks: (1 MB)",
        "Jan 10 09:00:01.000001 custnode1 kernel: critical medium error, dev sdb, sector 8 op 0x1:(WRITE)",
        "Jan 10 09:00:30.000001 custnode1 kernel: EXT4-fs (sdb): Remounting filesystem read-only",
        "Jan 05 10:00:00.000001 custnode1 kernel: Memory cgroup out of memory: Killed process 42 (qemu-system-x86) total-vm:1048576kB, anon-rss:1kB",
    ]) + "\n"
    with zipfile.ZipFile(root / "nodes/custnode1.zip", "w") as zf:
        zf.writestr("custnode1/logs/containerd.log", containerd)
        zf.writestr("custnode1/logs/kernel.log", kernel)
    b = open_bundle(root, tmp_path / "work")
    exits = nodehealth.container_exits(b)
    assert exits[0]["pod"] == "longhorn-system/instance-manager-x" and exits[0]["exit_code"] == 2
    t0 = datetime(2026, 1, 10, 8, 30, tzinfo=timezone.utc)
    kh = nodehealth.kernel_health(b, (t0, t0.replace(hour=9, minute=30)))
    n1 = kh["nodes"]["custnode1"]
    assert n1["window"].get("disk_longhorn_iscsi") == 1 and "disk_physical" not in n1["window"]
    assert n1["fs_devices"] == {"sdb": "Longhorn iSCSI"}
    assert kh["oom_history"]["custnode1"]["total"] == 1
    text = "\n".join(nodehealth.summarize(exits, kh))
    assert "exit 2" in text and "None of:" in text and "NIC link down" in text


def test_bundle_wide_log_scanning_and_error_signatures(tmp_path: Path) -> None:
    from triage import evidence, timeline
    root = make_bundle(tmp_path)
    # 1. Non-standard node log (cloud-init.log) and klog cert expiry in rke2-server.log
    cloud_init = "Jan 10 09:30:00.000001 custnode1 cloud-init: failed to run module cc_set_hostname\n"
    rke2 = "Jan 10 09:35:00.000001 custnode1 rke2: E0110 09:35:00.123456 1 cert.go:50] x509: certificate has expired or is not yet valid\n"
    with zipfile.ZipFile(root / "nodes/custnode1.zip", "w") as zf:
        zf.writestr("custnode1/logs/cloud-init.log", cloud_init)
        zf.writestr("custnode1/logs/rke2-server.log", rke2)

    # 2. Bundle-level generation error
    (root / "bundleGenerationError.log").write_text(
        "2026-01-10T09:40:00Z error: timeout collecting namespace monitoring\n")

    b = open_bundle(root, tmp_path / "work_wide")
    sigs = evidence.collect(b)
    scopes = {s.scope for s in sigs}

    assert "node:cloud-init" in scopes
    assert "node:rke2-server" in scopes
    assert "bundle:generation" in scopes

    cert_sig = next(s for s in sigs if s.scope == "node:rke2-server")
    assert "certificate has expired" in cert_sig.sample

    cloud_sig = next(s for s in sigs if s.scope == "node:cloud-init")
    assert "cc_set_hostname" in cloud_sig.sample

    gen_sig = next(s for s in sigs if s.scope == "bundle:generation")
    assert "timeout" in gen_sig.sample

    # 3. Check timeline picks up rke2 cert expiry
    tl = timeline.build_timeline(b)
    rke2_entries = [e for e in tl if "certificate has expired" in e["message"]]
    assert len(rke2_entries) == 1 and rke2_entries[0]["severity"] == "error"


def test_cli_skills_and_harvester_src_flags(tmp_path: Path) -> None:
    from triage.cli import main
    root = make_bundle(tmp_path)
    custom_skills = tmp_path / "my_skills"
    custom_skills.mkdir()
    custom_src = tmp_path / "my_harvester"
    custom_src.mkdir()

    ret = main([
        "--bundle", str(root),
        "--ingest-only",
        "--skills-dir", str(custom_skills),
        "--harvester-src", str(custom_src),
    ])
    assert ret == 0


def test_search_docs_privacy_and_sources(tmp_path: Path) -> None:
    b = open_bundle(make_bundle(tmp_path), tmp_path / "work_tools")
    blocked = {"custnode1", "custnode2", "acme"}
    tools = ToolBox(Config(), b, [], {}, blocked_tokens=blocked)

    # 1. Refusal on customer identifier
    res = tools.search_docs("error on custnode1", source="harvester")
    assert "query refused" in res and "custnode1" in res

    # 2. Refusal on IP address
    res = tools.search_docs("timeout connecting to 192.168.1.50", source="longhorn")
    assert "query refused" in res and "IP address" in res

    # 3. Refusal on unknown source
    res = tools.search_docs("upgrade failure", source="invalid_doc")
    assert "unknown source" in res

    # 4. Registered in schemas
    schemas = {s["function"]["name"]: s["function"] for s in tools.schemas()}
    assert "search_docs" in schemas
    assert "source" in schemas["search_docs"]["parameters"]["properties"]


def test_anonymizer_and_tool_proxy(tmp_path: Path) -> None:
    from triage.anonymize import AnonymizedToolBox, build_anonymizer
    b = open_bundle(make_bundle(tmp_path), tmp_path / "work_anon")

    anon = build_anonymizer(b, case_text="Problem on 10.0.0.15 with vm db01 at acme-corp.com")
    mapping = anon.to_dict()

    assert "custnode2" in mapping
    assert "db01" in mapping
    assert "acme" in mapping  # tenant namespace
    assert "acme-corp.com" in mapping
    assert "10.0.0.15" in mapping

    text = "Node custnode2 has VM db01 in namespace acme with IP 10.0.0.15 for acme-corp.com"
    anonymized = anon.anonymize_text(text)
    assert "custnode2" not in anonymized
    assert "db01" not in anonymized
    assert "acme" not in anonymized
    assert "acme-corp.com" not in anonymized
    assert "10.0.0.15" not in anonymized

    # Reverse mapping
    restored = anon.deanonymize_text(anonymized)
    assert restored == text

    # Tool proxy testing
    tools = ToolBox(Config(), b, [], {}, blocked_tokens=set())
    proxy = AnonymizedToolBox(tools, anon)
    anon_ns = mapping["acme"]
    res = proxy.call("get_resources", {"resource": "virtualmachines", "namespace": anon_ns})
    assert "db01" not in res
    assert mapping["db01"] in res


def test_agent_end_to_end_with_dual_reports(tmp_path: Path) -> None:
    from triage.anonymize import build_anonymizer
    root = make_bundle(tmp_path)
    ing = ingest(root, tmp_path / "work_e2e_anon")
    run = tmp_path / "run_dual"
    run.mkdir()

    case_text = "Subject: VM db01 down\nOur database VM does not start on custnode2."
    anon = build_anonymizer(ing.bundle, case_text)

    class AnonChat:
        def __init__(self):
            self.calls = []

        def complete(self, messages, tools=None, json_mode=False):
            self.calls.append({"messages": messages, "tools": tools})
            anon_node = anon.real_to_anon["custnode2"]
            anon_vm = anon.real_to_anon["db01"]
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "submit_report",
                        "arguments": json.dumps({
                            "summary_technical": f"Issue on {anon_node} with {anon_vm}",
                            "summary_non_technical": f"{anon_vm} stopped",
                            "case_type": "rca",
                            "severity": "high",
                            "confidence": "high",
                            "components": ["KubeVirt"],
                            "timeline": [],
                            "findings": [{"finding": f"VM {anon_vm} failed", "evidence": "log:1"}],
                            "root_cause": f"Storage crash on {anon_node}",
                            "ruled_out": [],
                            "noise": [],
                            "customer_actions": [f"Restart {anon_vm}"],
                            "data_to_request": [],
                            "tldr": [f"Reboot {anon_node}"],
                            "email_subject": f"RCA: {anon_vm} on {anon_node}",
                            "email_body": f"Dear customer, {anon_vm} on {anon_node} crashed."
                        })
                    }
                }]
            }

    agent = TriageAgent(Config(), AnonChat(), ing, {}, run, anonymizer=anon, log=lambda *a: None)
    report_path = agent.run(Case(case_text))

    assert report_path.name == "report.md"
    real_report = (run / "report.md").read_text()
    anon_report = (run / "report_anonymized.md").read_text()

    # Real report contains real customer names
    assert "custnode2" in real_report
    assert "db01" in real_report

    # Anonymized report contains only anonymous placeholders
    assert "custnode2" not in anon_report
    assert "db01" not in anon_report
    assert anon.real_to_anon["custnode2"] in anon_report
    assert anon.real_to_anon["db01"] in anon_report

    # Both prompt, result and mapping files were generated
    assert (run / "mapping.json").is_file()
    assert (run / "prompt_anonymized.md").is_file()
    assert (run / "result_anonymized.json").is_file()



