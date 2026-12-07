"""One-shot local live evaluation of the fixed private RE2-OB benchmark."""

import argparse
import hashlib
import json
import os
import resource
import tempfile
import time
import uuid
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from rca_agent.docker_integration import blind_file_hashes, run_session, source_hash
from rca_agent.docker_probe import docker
from rca_agent.evaluation_scoring import score_batch, scoring_inputs, verify_scorer
from rca_agent.graph import (
    CaseContext,
    ObservationLimits,
    initial_signal_queries,
    metric_peak_time,
)
from rca_agent.live_deployment import LiveDeployment
from rca_agent.local_pilot import (
    ROOT,
    STORAGE,
    digest,
    git_binding,
    image_binding,
    owner_lock,
    private_create,
    private_directory,
    private_read,
    project_approval,
    read_secret,
)
from rca_agent.model_broker import Budget, Pricing
from rca_agent.phase1 import validate_blind
from rca_agent.pilot import CATALOG
from rca_agent.pilot_follow_up import journal_rows, usage_summary
from rca_agent.pilot_recovery import docker_snapshot
from rca_agent.production_provider import LivePermit
from rca_agent.public_report import SAFE_REASONS
from rca_agent.runtime_profile import RuntimeProfile
from rca_agent.telemetry import EvidenceRegistry, TelemetryTools

COUNT = 20
CASE_COST = Decimal("0.05")
TOTAL_COST = Decimal("1.00")
BLIND = Path("phase1-data/blind-private-v2")
DIRECTORY = Path("pilot-private-results/evaluation-re2ob-20-v1")
TOOLS = Path("pilot-private-results/evaluation-tools")
PILOT_CONFIG = Path("configs/pilot-preflight-v0.8.json")


def plan_case(blind, case):
    files = blind_file_hashes(case)
    tools = TelemetryTools(blind, case.name, EvidenceRegistry(case.name))
    context = CaseContext.from_tools(tools)
    services = tools.shared_signal_services(context.start, context.end)
    indicator = next((c for c in context.candidates if c.split("_", 1)[0] in services), None)
    if indicator is None:
        raise ValueError("no common signal service")
    metrics, logs, traces = initial_signal_queries(
        context, 5, evidence_review=True, indicator=indicator
    )
    metrics.pop("kind")
    sample = tools.query_metrics(case.name, **metrics)
    if sample.status != "ok":
        raise ValueError("reviewed metrics unavailable")
    anchor = metric_peak_time(context, sample.records, indicator)
    for query in (logs, traces):
        kind = query.pop("kind")
        if getattr(tools, "query_" + kind)(case.name, **query, anchor=anchor).status != "ok":
            raise ValueError("reviewed signal unavailable")
    if blind_file_hashes(case) != files:
        raise ValueError("evaluation case changed during preparation")
    return {"case_id": case.name, "indicator": indicator, "files": files}


def describe(root):
    blind = root / BLIND
    validate_blind(blind)
    return {
        "source": source_hash(),
        "config_digest": digest(root / PILOT_CONFIG),
        "lock_digest": digest(root / "uv.lock"),
        "case_cost_usd": str(CASE_COST),
        "total_cost_usd": str(TOTAL_COST),
        "cases": [plan_case(blind, case) for case in sorted(blind.iterdir())],
    }


def mock_receipt(directory, description):
    raw = json.dumps(description, sort_keys=True, allow_nan=False).encode()
    return directory / ("mock-" + hashlib.sha256(raw).hexdigest() + ".json")


def run_mock(root, directory, description):
    from rca_agent.mock_egress import MockEgress

    for ordinal, case in enumerate(description["cases"], 1):
        with (
            tempfile.TemporaryDirectory(prefix="rca-benchmark-mock-") as temp,
            MockEgress() as mock,
        ):
            outcome = run_session(
                blind_source=root / BLIND,
                case_id=case["case_id"],
                extension=mock,
                private_output=Path(temp),
                three_signals=True,
                evidence_review=True,
                evaluation_case=case,
            )
        if (
            outcome["status"] != "PASS"
            or outcome["mock_model_calls"] != 1
            or outcome["mock_http_calls"] != 2
            or not outcome["roles_isolated"]
        ):
            raise ValueError("evaluation mock failed")
        print(json.dumps({"mock_case_complete": ordinal, "total_cases": COUNT}), flush=True)
    private_create(mock_receipt(directory, description), {"cases_passed": COUNT})


def runtime_profile(root):
    config = json.loads((root / PILOT_CONFIG).read_text())
    values = dict(config["case_and_total_budget"])
    if (
        Decimal(values.pop("max_cost_usd")) != CASE_COST
        or values["max_concurrency"] != 1
        or values["max_retries"] != 0
        or config["observation_limits"]["max_records"] != 5
    ):
        raise ValueError("evaluation policy changed")
    budget = replace(
        Budget(**values, max_cost_usd=CASE_COST),
        max_calls=1,
        max_output_tokens=values["output_tokens_per_call"],
    )
    rates = CATALOG[config["model"]]
    r = config["runtime"]
    return RuntimeProfile(
        config["model"],
        budget,
        budget,
        Pricing(rates["input"], rates["output"]),
        LivePermit(True, True, True, True),
        r["session_timeout"],
        r["http_timeout"],
        ObservationLimits(**config["observation_limits"]),
    ), r


def local_journals():
    return sorted(
        volume
        for volume in docker("volume", "ls", "--format", "{{.Name}}").splitlines()
        if volume.startswith("rca-pilot-journal-")
    )


def prepare_live(root, directory, description):
    if private_read(mock_receipt(directory, description)) != {"cases_passed": COUNT}:
        raise ValueError("complete offline rehearsal required")
    profile, _ = runtime_profile(root)
    journals = local_journals()
    plan = {
        **description,
        "commit": git_binding(root),
        "images": image_binding(),
        "project_consent": project_approval(root),
        "model": profile.model,
        "retained_journals": journals,
        "docker": docker_snapshot(journals),
    }
    scoring_inputs(root)
    verify_scorer(root / TOOLS)
    private_create(directory / "plan.json", plan)
    return {"status": "READY_FOR_EVALUATION", "cases": COUNT, "model": profile.model}


def check_environment(root, plan):
    if (
        plan["commit"] != git_binding(root)
        or plan["images"] != image_binding()
        or plan["project_consent"] != project_approval(root)
        or plan["source"] != source_hash()
        or plan["config_digest"] != digest(root / PILOT_CONFIG)
        or plan["lock_digest"] != digest(root / "uv.lock")
    ):
        raise ValueError("evaluation binding changed")


def case_claim(directory, ordinal, case, profile):
    """Reserve the full per-case cap, even if a crash leaves usage unknown."""
    reserved = Decimal(ordinal) * profile.case_budget.max_cost_usd
    if not 1 <= ordinal <= COUNT or reserved > TOTAL_COST:
        raise ValueError("evaluation total budget exceeded")
    case_dir = directory / f"case-{ordinal:02d}"
    case_dir.mkdir(mode=0o700)
    claim = {
        "case_id": case["case_id"],
        "volume": "rca-pilot-journal-" + uuid.uuid4().hex,
        "id": uuid.uuid4().hex,
        "reserved_total_usd": str(reserved),
    }
    private_create(case_dir / "attempt.json", claim)
    return case_dir, claim


def execute_case(root, case_dir, case, claim, profile, settings, snapshot, retained):
    read_fd, write_fd = os.pipe()
    raw = None
    try:
        raw = read_secret(root)
        if os.write(write_fd, raw) != len(raw):
            raise ValueError("credential pipe failed")
        os.close(write_fd)
        write_fd = None
        raw[:] = b"\0" * len(raw)
        with LiveDeployment(
            profile,
            credential_fd=read_fd,
            journal_volume=claim["volume"],
            lease_seconds=settings["dns_lease"],
            refresh_seconds=settings["dns_refresh"],
            dns_timeout=settings["dns_timeout"],
            family_policy=settings["family_policy"],
            recovery=(snapshot, claim["id"], retained),
        ) as deployment:
            result = run_session(
                blind_source=root / BLIND,
                case_id=case["case_id"],
                extension=deployment,
                private_output=case_dir,
                runtime=profile,
                three_signals=True,
                evidence_review=True,
                evaluation_case=case,
            )
        return result
    finally:
        if raw is not None:
            raw[:] = b"\0" * len(raw)
        if write_fd is not None:
            os.close(write_fd)
        os.close(read_fd)


def settle_case(directory, case_dir, claim, profile, snapshot, result):
    rows = journal_rows(claim["volume"], snapshot["active"], claim["id"])
    usage = usage_summary(rows)
    if (
        usage["journal"] != {"completed": 1, "sent": 0, "manual_review": 0}
        or not rows[0]["response_id"]
        or rows[0]["model"] != profile.model
        or Decimal(usage["confirmed_token_cost_upper_usd"]) > CASE_COST
        or usage["confirmed_input_tokens"] > profile.case_budget.max_input_tokens
        or usage["confirmed_output_tokens"] > profile.case_budget.max_output_tokens
    ):
        raise ValueError("evaluation usage unresolved")
    artifacts = [p for p in case_dir.glob("*.json") if p.name != "attempt.json"]
    if len(artifacts) != 1:
        raise ValueError("evaluation artifact missing")
    artifact = artifacts[0]
    status = result["status"]
    failure = result.get("failure_type") or result.get("ledger_failure") or ""
    settled = result.get("settled_usage")
    journal_only = (
        failure == "invalid_model_response" and result.get("usage_status") == "JOURNAL_REQUIRED"
    )
    if (
        status not in {"LIVE_COMPLETED", "ANALYSIS_FAILED"}
        or failure not in SAFE_REASONS
        or (
            not journal_only
            and (
                result.get("usage_status") != "CONFIRMED"
                or settled is None
                or settled["input_tokens"] != usage["confirmed_input_tokens"]
                or settled["output_tokens"] != usage["confirmed_output_tokens"]
                or Decimal(settled["cost_usd"]) != Decimal(usage["confirmed_token_cost_upper_usd"])
            )
        )
    ):
        raise ValueError("evaluation result and journal differ")
    return {
        "case_id": claim["case_id"],
        "status": status,
        "failure": failure,
        **usage,
        "artifact": str(artifact.relative_to(directory)),
        "artifact_digest": digest(artifact),
    }


def run_live(root, directory, plan):
    if len(plan["cases"]) != COUNT or len({c["case_id"] for c in plan["cases"]}) != COUNT:
        raise ValueError("unexpected evaluation sample")
    description = describe(root)
    if (
        plan["case_cost_usd"] != str(CASE_COST)
        or plan["total_cost_usd"] != str(TOTAL_COST)
        or private_read(mock_receipt(directory, description)) != {"cases_passed": COUNT}
        or any(plan[k] != v for k, v in description.items())
    ):
        raise ValueError("evaluation plan changed")
    profile, settings = runtime_profile(root)
    check_environment(root, plan)
    scoring_inputs(root)
    verify_scorer(root / TOOLS)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    retained = list(plan["retained_journals"])
    snapshot = plan["docker"]
    if snapshot != docker_snapshot(retained):
        raise ValueError("evaluation Docker context changed")
    private_create(
        directory / "attempt.json",
        {"plan_digest": digest(directory / "plan.json"), "created": time.time()},
    )
    outcomes = []
    for ordinal, case in enumerate(plan["cases"], 1):
        try:
            check_environment(root, plan)
            case_dir, claim = case_claim(directory, ordinal, case, profile)
            result = execute_case(
                root, case_dir, case, claim, profile, settings, snapshot, retained
            )
            outcome = settle_case(directory, case_dir, claim, profile, snapshot, result)
            retained.append(claim["volume"])
            private_create(case_dir / "outcome.json", outcome)
        except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - never retry ambiguous dispatch
            private_create(
                directory / "stop.json", {"ordinal": ordinal, "error_class": type(exc).__name__}
            )
            break
        outcomes.append(outcome)
        print(
            json.dumps(
                {"settled_cases": ordinal, "total_cases": COUNT, "case_status": outcome["status"]}
            ),
            flush=True,
        )
    finish = {
        "status": "COMPLETE" if len(outcomes) == COUNT else "STOPPED",
        "outcomes": outcomes,
        "plan_digest": digest(directory / "plan.json"),
        "finished_at": time.time(),
    }
    private_create(directory / "finished.json", finish)
    return public_summary(finish)


def public_summary(finish):
    outcomes = finish["outcomes"]
    return {
        "status": finish["status"],
        "confirmed_model_calls": len(outcomes),
        "accepted_rankings": sum(item["status"] == "LIVE_COMPLETED" for item in outcomes),
        "failure_types": dict(Counter(item["failure"] for item in outcomes if item["failure"])),
        "input_tokens": sum(item["confirmed_input_tokens"] for item in outcomes),
        "output_tokens": sum(item["confirmed_output_tokens"] for item in outcomes),
        "token_cost_upper_usd": str(
            sum(Decimal(item["confirmed_token_cost_upper_usd"]) for item in outcomes)
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode in ("mock", "prepare-live", "run-live", "score", "status"):
        modes.add_argument("--" + mode, action="store_true")
    args = parser.parse_args()
    try:
        root = ROOT
        directory = root / DIRECTORY
        private_directory(root / "pilot-private-results")
        private_directory(directory)
        with owner_lock(root / STORAGE):
            if args.mock or args.prepare_live:
                description = describe(root)
                if args.mock:
                    run_mock(root, directory, description)
                    return
                output = prepare_live(root, directory, description)
            else:
                plan = private_read(directory / "plan.json")
                if args.run_live:
                    output = run_live(root, directory, plan)
                else:
                    finish = private_read(directory / "finished.json")
                    if finish["plan_digest"] != digest(directory / "plan.json"):
                        raise ValueError("sealed evaluation plan differs")
                    output = public_summary(finish)
                    if args.score:
                        output["score"] = score_batch(root, directory, root / TOOLS, finish, plan)
        print(json.dumps(output, sort_keys=True))
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - do not print private details
        print(json.dumps({"status": "EVALUATION_BLOCKED"}))
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
