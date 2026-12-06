"""Prepare one new developer trial after the completed calls of the previous pilot."""

import json
import os
import re
import subprocess
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal

from rca_agent.docker_probe import docker
from rca_agent.local_pilot import (
    STORAGE,
    Blocked,
    prepare,
    private_bytes,
    private_create,
    private_read,
)
from rca_agent.pilot_recovery import docker_snapshot, sha

APPROVAL = "follow-up-approval.json"
RECORDS = (
    "attempt.json",
    "outcome.json",
    "recovery-attempt.json",
    "recovery-dispatch.json",
    "recovery-outcome.json",
)
CLAIMS = (
    "follow-up-attempt.json",
    "follow-up-dispatch.json",
    "follow-up-live-approval.json",
    "follow-up-outcome.json",
)


def journal_rows(volume, context, claim_id):
    # Validate the existing volume before mounting it; do not let Docker create a name implicitly.
    if not isinstance(volume, str) or not re.fullmatch(r"rca-pilot-journal-[a-z0-9-]+", volume):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    prefix = ("--context", context)
    endpoint = json.loads(docker("context", "inspect", context))[0]["Endpoints"]["docker"]["Host"]
    if not endpoint.startswith("unix://"):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    info = json.loads(docker(*prefix, "volume", "inspect", volume))[0]
    if (
        info.get("Name") != volume
        or info.get("Driver") != "local"
        or info.get("Options")
        or info.get("Labels") != {"rca.pilot.journal": "v1", "rca.pilot.recovery": claim_id}
    ):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    code = (
        "import json;from rca_agent.request_journal import readonly_rows;"
        "print(json.dumps(readonly_rows('/journal/requests.sqlite')))"
    )
    return json.loads(
        docker(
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
    )


def usage_summary(rows):
    counts = {"COMPLETED": 0, "MANUAL_REVIEW": 0, "SENT": 0}
    inp = out = 0
    estimate = Decimal(0)
    for row in rows:
        counts[row["state"]] += 1
        if row["usage"] is None:
            if row["state"] == "COMPLETED":
                raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
            continue
        usage = json.loads(row["usage"])
        i, o = usage["input_tokens"], usage["output_tokens"]
        cost = Decimal(usage["cost_usd"])
        if (
            type(i) is not int
            or type(o) is not int
            or min(i, o) < 0
            or not cost.is_finite()
            or cost < 0
        ):
            raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
        inp += i
        out += o
        estimate += cost
    return {
        "journal": {key.lower(): value for key, value in counts.items()},
        "confirmed_input_tokens": inp,
        "confirmed_output_tokens": out,
        "confirmed_token_cost_upper_usd": str(estimate),
    }


def prior_evidence(prepared):
    directory = prepared.root / STORAGE
    files = {name: private_bytes(directory / name) for name in RECORDS}
    attempt = json.loads(files["recovery-attempt.json"])
    dispatch = json.loads(files["recovery-dispatch.json"])
    outcome = json.loads(files["recovery-outcome.json"])
    old_volume = attempt["runtime"]["journal_volume"]
    original_attempt = json.loads(files["attempt.json"])
    if (
        outcome["status"] != "ANALYSIS_FAILED"
        or outcome.get("failure_type") != "usage_unavailable"
        or attempt["state"] != "CLAIMED_MANUAL_REVIEW_UNTIL_SETTLED"
        or dispatch["recovery_id"] != attempt["recovery_id"]
        or old_volume != original_attempt["runtime"]["journal_volume"]
    ):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    artifacts = list((directory / "recovery-artifacts").glob("*.json"))
    if len(artifacts) != 1:
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    artifact_raw = private_bytes(artifacts[0])
    artifact = json.loads(artifact_raw)
    if (
        artifact.get("type") != "broker_failure"
        or artifact["request"]["payload"]["context"]["case_id"] != prepared.case.name
    ):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    snapshot = docker_snapshot(old_volume)
    rows = journal_rows(old_volume, snapshot["active"], dispatch["recovery_id"])
    if len(rows) != 2 or any(
        row["state"] != "COMPLETED"
        or not row["response_id"]
        or row["model"] != prepared.config["model"]
        for row in rows
    ):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    usage = usage_summary(rows)
    settled = artifact["failure"]["settled_usage"]
    if (
        settled["input_tokens"] != usage["confirmed_input_tokens"]
        or settled["output_tokens"] != usage["confirmed_output_tokens"]
        or Decimal(settled["cost_usd"]) != Decimal(usage["confirmed_token_cost_upper_usd"])
    ):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    return {
        "prior_records": {name: sha(data) for name, data in files.items()},
        "prior_artifact": sha(artifact_raw),
        "prior_journal": sha(json.dumps(rows, sort_keys=True, allow_nan=False).encode()),
        "retained_volume": old_volume,
        "docker": snapshot,
    }


def record_follow_up(prepared):
    """Record preparation explicitly requested by the operator, before terminal consent."""
    directory = prepared.root / STORAGE
    if any(os.path.lexists(directory / name) for name in CLAIMS):
        raise Blocked("FOLLOW_UP_ALREADY_CLAIMED")
    private_create(
        directory / APPROVAL,
        {
            "schema": "pilot-follow-up-1",
            "operator_uid": os.getuid(),
            "recorded_at": time.time(),
            "pilot_binding": prepared.binding,
            "journal_volume": "rca-pilot-journal-" + uuid.uuid4().hex,
            **prior_evidence(prepared),
        },
    )


def validate_follow_up(prepared, *, claimed=False):
    directory = prepared.root / STORAGE
    if not claimed and any(os.path.lexists(directory / name) for name in CLAIMS):
        raise Blocked("FOLLOW_UP_ALREADY_CLAIMED")
    try:
        raw = private_bytes(directory / APPROVAL)
    except FileNotFoundError:
        raise Blocked("FOLLOW_UP_NOT_PREPARED") from None
    approval = json.loads(raw)
    if (
        approval["schema"] != "pilot-follow-up-1"
        or approval["operator_uid"] != os.getuid()
        or approval["pilot_binding"] != prepared.binding
        or not re.fullmatch(r"rca-pilot-journal-[0-9a-f]{32}", approval["journal_volume"])
        or approval["journal_volume"] == approval["retained_volume"]
        or any(approval.get(key) != value for key, value in prior_evidence(prepared).items())
    ):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    return {**approval, "approval_sha256": sha(raw)}


def follow_up_status(root):
    directory = root / STORAGE
    if not os.path.lexists(directory / "follow-up-attempt.json"):
        validate_follow_up(prepare(root))
        return {"status": "FOLLOW_UP_READY", "live": "AWAITING_TERMINAL_CONSENT", "journal": None}
    attempt = private_read(directory / "follow-up-attempt.json")
    result = {
        "status": "FOLLOW_UP_STARTED",
        "started_at_utc": datetime.fromtimestamp(attempt["created"], UTC).isoformat(),
        "billing_status": "UNRECONCILED",
        "journal": None,
    }
    outcome_path = directory / "follow-up-outcome.json"
    if os.path.lexists(outcome_path):
        result["outcome"] = private_read(outcome_path)
        result["status"] = "FOLLOW_UP_FINISHED"
        result["finished_at_utc"] = datetime.fromtimestamp(
            outcome_path.stat().st_mtime, UTC
        ).isoformat()
    # A claimed attempt can stop before journal creation. In that case the counts are unknown.
    raw_approval = private_bytes(directory / APPROVAL)
    approval = json.loads(raw_approval)
    if attempt["recovery_approval_sha256"] != sha(raw_approval):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    try:
        rows = journal_rows(
            attempt["runtime"]["journal_volume"],
            approval["docker"]["active"],
            attempt["recovery_id"],
        )
    except (OSError, subprocess.SubprocessError):
        return result
    return {**result, **usage_summary(rows)}
