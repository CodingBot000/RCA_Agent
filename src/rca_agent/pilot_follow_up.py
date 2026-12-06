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
from rca_agent.pilot_recovery import docker_snapshot, retained_journals, sha

APPROVAL = "follow-up-approval.json"
RECORDS = (
    "attempt.json",
    "outcome.json",
    "recovery-attempt.json",
    "recovery-dispatch.json",
    "recovery-outcome.json",
)
CLAIMS = ("attempt.json", "dispatch.json", "live-approval.json", "outcome.json")


def prefix(seeded=False, three_signals=False, evidence_review=False):
    if evidence_review:
        return "evidence-review-"
    return "three-signals-" if three_signals else "seeded-" if seeded else "follow-up-"


def versioned_approval(directory, mode, binding):
    if not re.fullmatch(r"[0-9a-f]{64}", binding):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    return directory / f"{mode}approval-{binding}.json"


def active_approval(directory, mode, binding):
    current = versioned_approval(directory, mode, binding)
    return current if os.path.lexists(current) else directory / (mode + "approval.json")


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


def prior_evidence(prepared, *, additional_volume=None):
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
    retained = retained_journals(additional_volume)
    snapshot = docker_snapshot(tuple(sorted({old_volume} | retained)) if retained else old_volume)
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


def completed_trial_evidence(prepared, mode, *, additional_volumes=()):
    """Bind a consumed follow-up and its earlier journals to a fresh trial."""
    directory = prepared.root / STORAGE
    attempt_name = f"{mode}-attempt.json"
    raw_attempt = private_bytes(directory / attempt_name)
    attempt = json.loads(raw_attempt)
    approval_name = active_approval(directory, mode + "-", attempt["binding"]).name
    files = {
        name: private_bytes(directory / name)
        for name in (approval_name, f"{mode}-dispatch.json", f"{mode}-outcome.json")
    }
    files[attempt_name] = raw_attempt
    previous, dispatch, outcome = (
        json.loads(files[name])
        for name in (approval_name, f"{mode}-dispatch.json", f"{mode}-outcome.json")
    )
    predecessor, tools, failure = {
        "follow-up": (None, 0, "no_new_evidence"),
        "seeded": ("follow-up", 1, "no_new_evidence"),
        # Older graph versions mislabeled a failed three-signal validation.
        "three-signals": ("seeded", 3, "tool_call_limit"),
    }[mode]
    volume = attempt["runtime"]["journal_volume"]
    if (
        previous["schema"] != f"pilot-{mode}-1"
        or previous["journal_volume"] != volume
        or attempt["recovery_approval_sha256"] != sha(files[approval_name])
        or attempt["binding"] != previous["pilot_binding"]
        or attempt["state"] != "CLAIMED_MANUAL_REVIEW_UNTIL_SETTLED"
        or attempt["recovery_id"] != dispatch["recovery_id"]
        or outcome.get("status") != "ANALYSIS_FAILED"
        or outcome.get("failure_type") != failure
        or outcome.get("tool_calls") != tools
        or outcome.get("usage_status") != "CONFIRMED"
        or (
            mode == "three-signals"
            and (
                outcome.get("model_calls") != 1
                or outcome.get("signals_observed") != ["logs", "metrics", "traces"]
            )
        )
    ):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    volumes = (*additional_volumes, volume)
    earlier = (
        completed_trial_evidence(prepared, predecessor, additional_volumes=volumes)
        if predecessor is not None
        else prior_evidence(prepared, additional_volume=volumes)
    )
    retained = earlier.get("retained_volumes", [earlier["retained_volume"]])
    if volume in retained or any(previous.get(k) != v for k, v in earlier.items()):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    rows = journal_rows(volume, earlier["docker"]["active"], attempt["recovery_id"])
    if (
        len(rows) != outcome["model_calls"]
        or not rows
        or any(
            row["state"] != "COMPLETED"
            or not row["response_id"]
            or row["model"] != prepared.config["model"]
            for row in rows
        )
    ):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    usage = usage_summary(rows)
    if (
        outcome["input_tokens"] != usage["confirmed_input_tokens"]
        or outcome["output_tokens"] != usage["confirmed_output_tokens"]
        or Decimal(outcome["token_cost_upper_usd"])
        != Decimal(usage["confirmed_token_cost_upper_usd"])
    ):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    artifacts = list((directory / f"{mode}-artifacts").glob("*.json"))
    if len(artifacts) != 1:
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    label = mode.replace("-", "_")
    return {
        **earlier,
        "retained_volumes": sorted((*retained, volume)),
        f"{label}_records": {name: sha(data) for name, data in files.items()},
        f"{label}_artifact": sha(private_bytes(artifacts[0])),
        f"{label}_journal": sha(json.dumps(rows, sort_keys=True, allow_nan=False).encode()),
    }


def seeded_evidence(prepared):
    return completed_trial_evidence(prepared, "follow-up")


def approval_evidence(prepared, seeded, three_signals, evidence_review=False):
    if evidence_review:
        return completed_trial_evidence(prepared, "three-signals")
    if three_signals:
        return completed_trial_evidence(prepared, "seeded")
    return seeded_evidence(prepared) if seeded else prior_evidence(prepared)


def record_follow_up(
    prepared, *, seeded=False, three_signals=False, evidence_review=False, refresh=False
):
    """Record preparation explicitly requested by the operator, before terminal consent."""
    directory = prepared.root / STORAGE
    mode = prefix(seeded, three_signals, evidence_review)
    if any(os.path.lexists(directory / (mode + name)) for name in CLAIMS):
        raise Blocked("FOLLOW_UP_ALREADY_CLAIMED")
    evidence = approval_evidence(prepared, seeded, three_signals, evidence_review)
    path = directory / (mode + "approval.json")
    volume = "rca-pilot-journal-" + uuid.uuid4().hex
    if refresh:
        previous = private_read(path)
        if (
            previous["schema"] != f"pilot-{mode}1"
            or previous["operator_uid"] != os.getuid()
            or any(previous.get(key) != value for key, value in evidence.items())
        ):
            raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
        volume = previous["journal_volume"]
        if (
            not isinstance(volume, str)
            or not re.fullmatch(r"rca-pilot-journal-[0-9a-f]{32}", volume)
            or volume in evidence.get("retained_volumes", [evidence["retained_volume"]])
        ):
            raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
        path = versioned_approval(directory, mode, prepared.binding)
    private_create(
        path,
        {
            "schema": f"pilot-{mode}1",
            "operator_uid": os.getuid(),
            "recorded_at": time.time(),
            "pilot_binding": prepared.binding,
            "journal_volume": volume,
            **evidence,
        },
    )


def validate_follow_up(
    prepared, *, claimed=False, seeded=False, three_signals=False, evidence_review=False
):
    directory = prepared.root / STORAGE
    mode = prefix(seeded, three_signals, evidence_review)
    if not claimed and any(os.path.lexists(directory / (mode + name)) for name in CLAIMS):
        raise Blocked("FOLLOW_UP_ALREADY_CLAIMED")
    try:
        raw = private_bytes(active_approval(directory, mode, prepared.binding))
    except FileNotFoundError:
        raise Blocked("FOLLOW_UP_NOT_PREPARED") from None
    approval = json.loads(raw)
    if (
        approval["schema"] != f"pilot-{mode}1"
        or approval["operator_uid"] != os.getuid()
        or approval["pilot_binding"] != prepared.binding
        or not re.fullmatch(r"rca-pilot-journal-[0-9a-f]{32}", approval["journal_volume"])
        or approval["journal_volume"]
        in approval.get("retained_volumes", [approval["retained_volume"]])
    ):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    evidence = approval_evidence(prepared, seeded, three_signals, evidence_review)
    if any(approval.get(key) != value for key, value in evidence.items()):
        raise Blocked("FOLLOW_UP_EVIDENCE_CHANGED")
    return {**approval, "approval_sha256": sha(raw)}


def follow_up_status(root, *, seeded=False, three_signals=False, evidence_review=False):
    directory = root / STORAGE
    mode = prefix(seeded, three_signals, evidence_review)
    if not os.path.lexists(directory / (mode + "attempt.json")):
        validate_follow_up(
            prepare(root),
            seeded=seeded,
            three_signals=three_signals,
            evidence_review=evidence_review,
        )
        return {"status": "FOLLOW_UP_READY", "live": "AWAITING_TERMINAL_CONSENT", "journal": None}
    attempt = private_read(directory / (mode + "attempt.json"))
    result = {
        "status": "FOLLOW_UP_STARTED",
        "started_at_utc": datetime.fromtimestamp(attempt["created"], UTC).isoformat(),
        "billing_status": "UNRECONCILED",
        "journal": None,
    }
    outcome_path = directory / (mode + "outcome.json")
    if os.path.lexists(outcome_path):
        result["outcome"] = private_read(outcome_path)
        result["status"] = "FOLLOW_UP_FINISHED"
        result["finished_at_utc"] = datetime.fromtimestamp(
            outcome_path.stat().st_mtime, UTC
        ).isoformat()
    # A claimed attempt can stop before journal creation. In that case the counts are unknown.
    raw_approval = private_bytes(active_approval(directory, mode, attempt["binding"]))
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
