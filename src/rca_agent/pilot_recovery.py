"""Host-side evidence and one-shot recovery gates for a recorded pre-dispatch failure."""

import hashlib
import json
import os
import re
import time

from rca_agent.docker_probe import docker
from rca_agent.local_pilot import (
    STORAGE,
    Blocked,
    prepare,
    private_bytes,
    private_create,
    private_directory,
    private_read,
    project_approval,
)

RECORDS = ("attempt.json", "outcome.json")
APPROVAL = "recovery-approval.json"
LIVE_APPROVAL = "recovery-live-approval.json"
USAGE_WINDOW = "2026-11-17 03:00–03:45 KST"
CLAIM_FILES = ("recovery-attempt.json", "recovery-dispatch.json", LIVE_APPROVAL, "approval.json")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def versioned_approval_path(prepared):
    if not re.fullmatch(r"[0-9a-f]{64}", prepared.binding):
        raise Blocked("RECOVERY_EVIDENCE_CHANGED")
    return prepared.root / STORAGE / f"recovery-approval-{prepared.binding}.json"


def original_records(directory):
    files = {name: private_bytes(directory / name) for name in RECORDS}
    attempt = json.loads(files["attempt.json"])
    volume = attempt["runtime"]["journal_volume"]
    if (
        attempt["state"] != "CLAIMED_MANUAL_REVIEW_UNTIL_SETTLED"
        or not isinstance(volume, str)
        or not re.fullmatch(r"rca-pilot-journal-[a-z0-9-]+", volume)
        or json.loads(files["outcome.json"])
        != {
            "status": "FAILED",
            "failure_type": "INVALID_CONFIGURATION",
            "billing_status": "UNRECONCILED",
            "actual_cost_usd": None,
        }
    ):
        raise Blocked("RECOVERY_EVIDENCE_CHANGED")
    return volume, {name: sha(data) for name, data in files.items()}


def docker_snapshot(retained_volume=None):
    if {"DOCKER_HOST", "DOCKER_CONTEXT"} & os.environ.keys():
        raise Blocked("RECOVERY_DOCKER_CHANGED")
    active = docker("context", "show")
    names = sorted(docker("context", "ls", "--format", "{{.Name}}").splitlines())
    if active not in names:
        raise Blocked("RECOVERY_DOCKER_CHANGED")
    contexts = {}
    for name in names:
        context = json.loads(docker("context", "inspect", name))[0]
        host = context["Endpoints"]["docker"]["Host"]
        if not host.startswith("unix://"):
            raise Blocked("RECOVERY_DOCKER_CHANGED")
        engine = docker("--context", name, "info", "--format", "{{.ID}}")
        volumes = docker("--context", name, "volume", "ls", "--format", "{{.Name}}").splitlines()
        journals = {volume for volume in volumes if volume.startswith("rca-pilot-journal-")}
        expected = retained_journals(retained_volume)
        if not engine or journals != expected:
            raise Blocked("RECOVERY_DOCKER_CHANGED")
        contexts[name] = {"endpoint": host, "engine": engine}
    if len({context["engine"] for context in contexts.values()}) != 1:
        raise Blocked("RECOVERY_DOCKER_CHANGED")
    return {"active": active, "contexts": contexts}


def record_approval(prepared, receipt):
    """Called after the operator asserts the Usage/Billing finding for this attempt."""
    directory = prepared.root / STORAGE
    private_directory(directory)
    volume, hashes = original_records(directory)
    if (
        receipt["private_record_sha256"] != hashes
        or receipt["recorded_journal_volume"] != volume
        or receipt["report"]["manual_recovery_plan_eligible"] is not True
        or receipt["report"]["api_http_dispatch_on_bound_codepath"] != "NOT_REACHED"
        or any(os.path.lexists(directory / name) for name in CLAIM_FILES)
    ):
        raise Blocked("RECOVERY_EVIDENCE_CHANGED")
    # Write the complete revalidated receipt alongside the approval for local auditing.
    evidence = json.dumps(receipt, sort_keys=True, allow_nan=False).encode()
    original_approval = directory / APPROVAL
    target = (
        versioned_approval_path(prepared)
        if os.path.lexists(original_approval)
        else original_approval
    )
    private_create(
        target,
        {
            "schema": "pilot-recovery-1",
            "approved_by": "workspace user",
            "operator_uid": os.getuid(),
            "recorded_at": time.time(),
            "usage_attestation": {"window": USAGE_WINDOW, "no_requests_or_cost": True},
            "pilot_binding": prepared.binding,
            "journal_volume": volume,
            "original_sha256": hashes,
            "docker": docker_snapshot(),
            "evidence_sha256": sha(evidence),
            "evidence": json.loads(evidence),
        },
    )


def validate_recovery(prepared, *, claimed=False):
    directory = prepared.root / STORAGE
    if not claimed and any(os.path.lexists(directory / name) for name in CLAIM_FILES):
        raise Blocked("RECOVERY_ALREADY_CLAIMED")
    path = versioned_approval_path(prepared)
    if not os.path.lexists(path):
        path = directory / APPROVAL
    try:
        raw = private_bytes(path)
    except FileNotFoundError:
        raise Blocked("RECOVERY_NOT_APPROVED") from None
    approval = json.loads(raw)
    volume, hashes = original_records(directory)
    evidence = approval["evidence"]
    if (
        approval["schema"] != "pilot-recovery-1"
        or approval["operator_uid"] != os.getuid()
        or approval["usage_attestation"] != {"window": USAGE_WINDOW, "no_requests_or_cost": True}
        or approval["pilot_binding"] != prepared.binding
        or approval["original_sha256"] != hashes
        or approval["journal_volume"] != volume
        or evidence["private_record_sha256"] != hashes
        or evidence["recorded_journal_volume"] != volume
        or evidence["report"]["manual_recovery_plan_eligible"] is not True
        or evidence["report"]["api_http_dispatch_on_bound_codepath"] != "NOT_REACHED"
        or approval["evidence_sha256"]
        != sha(json.dumps(evidence, sort_keys=True, allow_nan=False).encode())
    ):
        raise Blocked("RECOVERY_EVIDENCE_CHANGED")
    if docker_snapshot() != approval["docker"]:
        raise Blocked("RECOVERY_DOCKER_CHANGED")
    return {**approval, "approval_sha256": sha(raw)}


def claim_dispatch(
    args, controls, *, follow_up=False, seeded=False, three_signals=False, evidence_review=False
):
    """Check the final approval's scope and consume the dispatch gate before deployment."""
    prepared = prepare()
    directory = prepared.root / STORAGE
    prefix = "recovery-"
    if follow_up or seeded or three_signals or evidence_review:
        from rca_agent.pilot_follow_up import prefix as trial_prefix
        from rca_agent.pilot_follow_up import validate_follow_up

        prefix = trial_prefix(seeded, three_signals, evidence_review)
        recovery = validate_follow_up(
            prepared,
            claimed=True,
            seeded=seeded,
            three_signals=three_signals,
            evidence_review=evidence_review,
        )
    else:
        recovery = validate_recovery(prepared, claimed=True)
    claim = private_read(directory / (prefix + "attempt.json"))
    if (
        "project_approval_sha256" in claim
        and project_approval(prepared.root) != claim["project_approval_sha256"]
    ):
        raise Blocked("PROJECT_APPROVAL_INVALID")
    expected_runtime = {
        **prepared.config["runtime"],
        "journal_volume": recovery["journal_volume"],
        "private_output": str(directory / (prefix + "artifacts")),
    }
    if (
        args.approval_file != directory / (prefix + "live-approval.json")
        or args.case_directory.resolve() != prepared.case.resolve()
        or args.provenance_file.resolve()
        != prepared.root / "development-data/pilot-v1/private/provenance.json"
        or args.development_root.resolve() != prepared.case.parent.resolve()
        or args.development_manifest.resolve() != prepared.case.parent / "manifest.json"
        or args.evaluation_mapping.resolve()
        != prepared.root / "phase1-data/official-evaluator-private-v2/selection.json"
        or controls != expected_runtime
        or claim["runtime"] != controls
        or claim["binding"] != prepared.binding
        or claim["recovery_approval_sha256"] != recovery["approval_sha256"]
        or claim["state"] != "CLAIMED_MANUAL_REVIEW_UNTIL_SETTLED"
        or not re.fullmatch(r"[0-9a-f]{32}", claim["recovery_id"])
    ):
        raise Blocked("RECOVERY_EVIDENCE_CHANGED")
    private_create(
        directory / (prefix + "dispatch.json"),
        {"recovery_id": claim["recovery_id"], "created": time.time()},
    )
    parameters = (recovery["docker"], claim["recovery_id"])
    if seeded or three_signals or evidence_review:
        return (*parameters, recovery["retained_volumes"])
    return (*parameters, recovery["retained_volume"]) if follow_up else parameters


def retained_journals(retained_volume):
    if retained_volume is None:
        return set()
    if isinstance(retained_volume, str):
        return {retained_volume}
    return set(retained_volume)


def create_journal(volume, expected_docker, recovery_id, retained_volume=None):
    """Create only the recorded, absent name and verify this creation owns its label."""
    snapshot = docker_snapshot() if retained_volume is None else docker_snapshot(retained_volume)
    if volume in retained_journals(retained_volume) or snapshot != expected_docker:
        raise Blocked("RECOVERY_DOCKER_CHANGED")
    prefix = ("--context", expected_docker["active"])
    docker(
        *prefix,
        "volume",
        "create",
        "--label",
        "rca.pilot.journal=v1",
        "--label",
        "rca.pilot.recovery=" + recovery_id,
        volume,
    )
    check_journal(volume, expected_docker, recovery_id)


def check_journal(volume, expected_docker, recovery_id, retained_volume=None):
    if volume in retained_journals(retained_volume):
        raise Blocked("RECOVERY_DOCKER_CHANGED")
    active = expected_docker["active"]
    if (
        docker("context", "show") != active
        or json.loads(docker("context", "inspect", active))[0]["Endpoints"]["docker"]["Host"]
        != expected_docker["contexts"][active]["endpoint"]
        or docker("--context", active, "info", "--format", "{{.ID}}")
        != expected_docker["contexts"][active]["engine"]
    ):
        raise Blocked("RECOVERY_DOCKER_CHANGED")
    info = json.loads(docker("--context", active, "volume", "inspect", volume))[0]
    if (
        info.get("Name") != volume
        or info.get("Driver") != "local"
        or info.get("Options")
        or info.get("Labels") != {"rca.pilot.journal": "v1", "rca.pilot.recovery": recovery_id}
    ):
        raise Blocked("RECOVERY_DOCKER_CHANGED")


def verify_empty_journal(volume, expected_docker, recovery_id, retained):
    """A stopped deployment can recover only the original, never-opened journal."""
    if docker_snapshot([*retained, volume]) != expected_docker:
        raise Blocked("RECOVERY_DOCKER_CHANGED")
    check_journal(volume, expected_docker, recovery_id, retained)
    prefix = ("--context", expected_docker["active"])
    if docker(*prefix, "ps", "-a", "--filter", f"volume={volume}", "-q"):
        raise Blocked("RECOVERY_JOURNAL_IN_USE")
    code = (
        "from pathlib import Path; p=Path('/journal'); "
        "assert p.stat().st_uid == 10005 and p.stat().st_mode & 0o777 == 0o700; "
        "assert not list(p.iterdir()); print('journal_never_opened')"
    )
    result = docker(
        *prefix,
        "run",
        "--rm",
        "--pull=never",
        "--network",
        "none",
        "--read-only",
        "--user",
        "10005:10002",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--log-driver",
        "none",
        "--mount",
        f"type=volume,src={volume},dst=/journal,readonly",
        "rca-egress:mock",
        "python",
        "-c",
        code,
    )
    if result != "journal_never_opened":
        raise Blocked("RECOVERY_JOURNAL_NOT_EMPTY")
