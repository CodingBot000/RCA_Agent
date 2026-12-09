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

from rca_agent.aiops2025 import (
    ADAPTIVE_HOLDOUT,
    AIOPS_HOLDOUT,
    PREFIX_HOLDOUT,
    PREFIX_REPLICATION_HOLDOUT,
)
from rca_agent.aiops2025_duration import DURATION_HOLDOUT, DURATION_WINDOWS, case_root
from rca_agent.docker_integration import blind_file_hashes, run_session, source_hash
from rca_agent.docker_probe import docker
from rca_agent.evaluation_scoring import score_batch, scoring_inputs, verify_scorer
from rca_agent.graph import (
    CaseContext,
    ObservationLimits,
    initial_signal_queries,
    metric_peak_time,
)
from rca_agent.holdout import (
    BOUND_HOLDOUT,
    GUARDED_HOLDOUT,
    NETWORK_HOLDOUT,
    NEW_HOLDOUT,
    OPERATION_HOLDOUT,
    PAIRED_HOLDOUT,
    REFERENCE_HOLDOUT,
    TAIL_HOLDOUT,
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
from rca_agent.multi_evidence import build_bundle
from rca_agent.phase1 import REVISION, validate_blind
from rca_agent.pilot import CATALOG, development_case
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
MULTI_DIRECTORY = Path("pilot-private-results/evaluation-re2ob-20-v2")
DEV_DIRECTORY = Path("pilot-private-results/multi-candidate-development")
RECHECK_DIRECTORY = Path("pilot-private-results/multi-candidate-development-recheck")
REFERENCE_DIRECTORY = Path("pilot-private-results/reference-claims-development")
REFERENCE_RECHECK_DIRECTORY = Path("pilot-private-results/reference-claims-recheck")
BOUND_DIRECTORY = Path("pilot-private-results/candidate-bound-development")
DEV = Path("development-data/pilot-v1/cases")
TOOLS = Path("pilot-private-results/evaluation-tools")
PILOT_CONFIG = Path("configs/pilot-preflight-v0.8.json")
MULTI_CONFIG = Path("configs/multi-candidate-review.json")
REFERENCE_SCOPES = {"reference-development", "reference-recheck", "bound-development"}
DEVELOPMENT_SCOPES = {"development", "development-recheck"} | REFERENCE_SCOPES
COMPARISON_SCOPES = {"development-recheck", "holdout"} | REFERENCE_SCOPES


def output_limit(root):
    config = json.loads((root / MULTI_CONFIG).read_text())
    limit = config["output_tokens_per_call"]
    if (
        set(config) != {"output_tokens_per_call"}
        or type(limit) is not int
        or limit not in {1000, 2000}
    ):
        raise ValueError("invalid comparison output limit")
    return limit


def plan_case(blind, case, *, multi=False):
    files = blind_file_hashes(case)
    tools = TelemetryTools(blind, case.name, EvidenceRegistry(case.name))
    context = CaseContext.from_tools(tools)
    if multi:
        bundle = build_bundle(case, context, 5)
        if blind_file_hashes(case) != files:
            raise ValueError("multi-candidate input changed")
        return {
            "case_id": case.name,
            "multi_review": True,
            "files": files,
            "candidate_count": len(bundle["metrics"]),
        }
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


def blind_source(root, scope):
    if scope in ("aiops2025-adaptive-three", "aiops2025-adaptive-ten"):
        return case_root(root / ADAPTIVE_HOLDOUT, scope.rsplit("-", 1)[1])
    duration_arm = scope.removeprefix("aiops2025-duration-")
    if duration_arm != scope and duration_arm in DURATION_WINDOWS:
        return case_root(root / DURATION_HOLDOUT, duration_arm)
    return (
        root
        / {
            "baseline": BLIND,
            "holdout": NEW_HOLDOUT / "blind",
            "paired": PAIRED_HOLDOUT / "blind",
            "reference-paired": REFERENCE_HOLDOUT / "blind",
            "bound-paired": BOUND_HOLDOUT / "blind",
            "network-paired": NETWORK_HOLDOUT / "blind",
            "tail-paired": TAIL_HOLDOUT / "blind",
            "guarded-tail-paired": GUARDED_HOLDOUT / "blind",
            "operation-paired": OPERATION_HOLDOUT / "blind",
            "aiops2025-paired": AIOPS_HOLDOUT / "blind",
            "aiops2025-prefix-paired": PREFIX_HOLDOUT / "blind",
            "aiops2025-prefix-paired-extended": PREFIX_HOLDOUT / "blind-prefixed",
            "aiops2025-prefix-replication": PREFIX_REPLICATION_HOLDOUT / "blind",
            "aiops2025-prefix-replication-extended": PREFIX_REPLICATION_HOLDOUT / "blind-prefixed",
            "development": DEV,
            "development-recheck": DEV,
            "reference-development": DEV,
            "reference-recheck": DEV,
            "bound-development": DEV,
        }[scope]
    )


def describe(root, scope="baseline"):
    blind = blind_source(root, scope)
    binding = {}
    if scope in DEVELOPMENT_SCOPES:
        manifest = blind / "manifest.json"
        case = blind / private_read(manifest)["directory"]
        proof = blind.parent / "private/provenance.json"
        development_case(
            blind,
            case,
            manifest,
            provenance=proof,
            evaluation_mapping=root / "phase1-data/official-evaluator-private-v2/selection.json",
        )
        cases = [case]
        binding["provenance"] = digest(proof)
    else:
        validate_blind(blind)
        cases = sorted(blind.iterdir())
    if scope == "holdout":
        receipt = root / NEW_HOLDOUT / "receipt.json"
        info = private_read(receipt)
        if (
            info["overlaps"] != 0
            or info["dataset_revision"] != REVISION
            or info["case_count"] != COUNT
        ):
            raise ValueError("invalid holdout provenance")
        binding["holdout_receipt"] = digest(receipt)
    if scope != "baseline":
        binding["scope"] = scope
    planned = [plan_case(blind, case, multi=scope != "baseline") for case in cases]
    if scope in COMPARISON_SCOPES:
        binding["multi_config_digest"] = digest(root / MULTI_CONFIG)
        for case in planned:
            case["output_tokens"] = output_limit(root)
            if scope in REFERENCE_SCOPES:
                case.update(
                    expanded_metrics=True,
                    reference_claims="bound" if scope == "bound-development" else True,
                )
    return {
        **binding,
        "source": source_hash(),
        "config_digest": digest(root / PILOT_CONFIG),
        "lock_digest": digest(root / "uv.lock"),
        "case_cost_usd": str(CASE_COST),
        "total_cost_usd": str(CASE_COST * len(cases)),
        "cases": planned,
    }


def mock_receipt(directory, description):
    raw = json.dumps(description, sort_keys=True, allow_nan=False).encode()
    return directory / ("mock-" + hashlib.sha256(raw).hexdigest() + ".json")


def run_mock(root, directory, description):
    from rca_agent.mock_egress import MockEgress

    count = len(description["cases"])
    for ordinal, case in enumerate(description["cases"], 1):
        with (
            tempfile.TemporaryDirectory(prefix="rca-benchmark-mock-") as temp,
            MockEgress() as mock,
        ):
            outcome = run_session(
                blind_source=blind_source(root, description.get("scope", "baseline")),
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
        print(json.dumps({"mock_case_complete": ordinal, "total_cases": count}), flush=True)
    private_create(mock_receipt(directory, description), {"cases_passed": count})


def runtime_profile(root, scope="baseline"):
    config = json.loads((root / PILOT_CONFIG).read_text())
    values = dict(config["case_and_total_budget"])
    if (
        Decimal(values.pop("max_cost_usd")) != CASE_COST
        or values["max_concurrency"] != 1
        or values["max_retries"] != 0
        or config["observation_limits"]["max_records"] != 5
    ):
        raise ValueError("evaluation policy changed")
    cap = output_limit(root) if scope in COMPARISON_SCOPES else values["output_tokens_per_call"]
    cost = CASE_COST
    if scope == "development-recheck" or scope in REFERENCE_SCOPES:
        used = verify_failed_development(root)
        cost -= used
    if scope in REFERENCE_SCOPES:
        cost -= verified_development_cost(
            root, RECHECK_DIRECTORY, status="LIVE_COMPLETED", failure=""
        )
    if scope in {"reference-recheck", "bound-development"}:
        cost -= verified_development_cost(
            root,
            REFERENCE_DIRECTORY,
            status="ANALYSIS_FAILED",
            failure="evidence_reference_invalid",
        )
    if scope == "bound-development":
        cost -= verified_development_cost(
            root, REFERENCE_RECHECK_DIRECTORY, status="LIVE_COMPLETED", failure=""
        )
    budget = replace(
        Budget(**values, max_cost_usd=cost),
        max_calls=1,
        max_output_tokens=cap,
        output_tokens_per_call=cap,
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
    count = len(description["cases"])
    if private_read(mock_receipt(directory, description)) != {"cases_passed": count}:
        raise ValueError("complete offline rehearsal required")
    profile, _ = runtime_profile(root, description.get("scope", "baseline"))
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
    preflight_scoring(root, description)
    private_create(directory / "plan.json", plan)
    return {"status": "READY_FOR_EVALUATION", "cases": count, "model": profile.model}


def preflight_scoring(root, plan):
    scope = plan.get("scope", "baseline")
    if scope not in DEVELOPMENT_SCOPES:
        scoring_inputs(root, root / NEW_HOLDOUT if scope == "holdout" else None)
        verify_scorer(root / TOOLS)
    if scope == "holdout":
        dev = root / RECHECK_DIRECTORY
        validation = private_read(dev / "finished.json")
        dev_plan = private_read(dev / "plan.json")
        if (
            dev_plan["source"] != plan["source"]
            or dev_plan["multi_config_digest"] != plan["multi_config_digest"]
            or validation["status"] != "COMPLETE"
            or public_summary(validation)["accepted_rankings"] != 1
            or dev_plan["cases"][0]["candidate_count"] < 2
        ):
            raise ValueError("multi-candidate live development verification required")


def verify_failed_development(root):
    """Bind the one permitted recheck to a completed, unchanged prior attempt."""
    return verified_development_cost(
        root, DEV_DIRECTORY, status="ANALYSIS_FAILED", failure="output_token_limit"
    )


def verified_development_cost(root, directory, *, status, failure):
    earlier = root / directory
    plan = private_read(earlier / "plan.json")
    finished = private_read(earlier / "finished.json")
    if (
        finished["status"] != "COMPLETE"
        or len(finished["outcomes"]) != 1
        or finished["plan_digest"] != digest(earlier / "plan.json")
    ):
        raise ValueError("development result not sealed")
    outcome = finished["outcomes"][0]
    claim = private_read(earlier / "case-01/attempt.json")
    artifact = earlier / outcome["artifact"]
    planned = plan["cases"][0]
    if (
        outcome["failure"] != failure
        or outcome["status"] != status
        or claim["case_id"] != planned["case_id"]
        or outcome["case_id"] != planned["case_id"]
        or outcome != private_read(earlier / "case-01/outcome.json")
        or digest(artifact) != outcome["artifact_digest"]
        or blind_file_hashes(root / DEV / planned["case_id"]) != planned["files"]
    ):
        raise ValueError("development recheck evidence changed")
    rows = journal_rows(claim["volume"], plan["docker"]["active"], claim["id"])
    usage = usage_summary(rows)
    if (
        usage["journal"] != {"completed": 1, "sent": 0, "manual_review": 0}
        or rows[0]["model"] != plan["model"]
        or not rows[0]["response_id"]
        or any(usage[key] != outcome[key] for key in usage)
    ):
        raise ValueError("development usage changed")
    return Decimal(usage["confirmed_token_cost_upper_usd"])


def check_environment(root, plan):
    if (
        plan["commit"] != git_binding(root)
        or plan["images"] != image_binding()
        or plan["project_consent"] != project_approval(root)
        or plan["source"] != source_hash()
        or plan["config_digest"] != digest(root / PILOT_CONFIG)
        or plan["lock_digest"] != digest(root / "uv.lock")
        or (
            "multi_config_digest" in plan
            and plan["multi_config_digest"] != digest(root / MULTI_CONFIG)
        )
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


def execute_case(
    root,
    case_dir,
    case,
    claim,
    profile,
    settings,
    snapshot,
    retained,
    scope="baseline",
    *,
    reuse_empty_journal=False,
):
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
            reuse_empty_journal=reuse_empty_journal,
        ) as deployment:
            result = run_session(
                blind_source=blind_source(root, scope),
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
    inp, out = usage["confirmed_input_tokens"], usage["confirmed_output_tokens"]
    cost = Decimal(usage["confirmed_token_cost_upper_usd"])
    if (
        usage["journal"] != {"completed": 1, "sent": 0, "manual_review": 0}
        or not rows[0]["response_id"]
        or rows[0]["model"] != profile.model
        or cost != profile.pricing.cost(inp, out)
        or cost > profile.case_budget.max_cost_usd
        or inp > min(rows[0]["input_count"], profile.case_budget.max_input_tokens)
        or out > min(rows[0]["max_output"], profile.case_budget.max_output_tokens)
        or inp + out > profile.case_budget.max_total_tokens
    ):
        raise ValueError("evaluation usage unresolved")
    artifacts = [p for p in case_dir.glob("*.json") if p.name != "attempt.json"]
    if len(artifacts) != 1:
        raise ValueError("evaluation artifact missing")
    artifact = artifacts[0]
    status = result["status"]
    failure = result.get("failure_type") or result.get("ledger_failure") or ""
    saved = private_read(artifact)
    broker_rejected = (
        status == "ANALYSIS_FAILED"
        and saved.get("type") == "broker_failure"
        and saved["failure"].get("channel_failure") in {"", "worker_result"}
        and saved["failure"].get("ledger_failure")
        in {"", "usage_unavailable", "provider_error", "invalid_provider_response"}
    )
    if broker_rejected:
        failure = (
            "worker_result_rejected"
            if saved["failure"]["channel_failure"]
            else (failure or "broker_response_rejected")
        )
    settled = result.get("settled_usage")
    journal_only = broker_rejected or (
        failure == "invalid_model_response" and result.get("usage_status") == "JOURNAL_REQUIRED"
    )
    if (
        status not in {"LIVE_COMPLETED", "ANALYSIS_FAILED"}
        or failure not in SAFE_REASONS | {"worker_result_rejected", "broker_response_rejected"}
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
    scope = plan.get("scope", "baseline")
    count = 1 if scope in DEVELOPMENT_SCOPES else COUNT
    if len(plan["cases"]) != count or len({c["case_id"] for c in plan["cases"]}) != count:
        raise ValueError("unexpected evaluation sample")
    description = describe(root, scope)
    if (
        plan["case_cost_usd"] != str(CASE_COST)
        or plan["total_cost_usd"] != str(CASE_COST * count)
        or private_read(mock_receipt(directory, description)) != {"cases_passed": count}
        or any(plan[k] != v for k, v in description.items())
    ):
        raise ValueError("evaluation plan changed")
    profile, settings = runtime_profile(root, scope)
    check_environment(root, plan)
    preflight_scoring(root, plan)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    retained = list(plan["retained_journals"])
    snapshot = plan["docker"]
    if snapshot != docker_snapshot(retained):
        raise ValueError("evaluation Docker context changed")
    private_create(
        directory / "attempt.json",
        {"plan_digest": digest(directory / "plan.json"), "created": time.time()},
    )
    return run_remaining(root, directory, directory, plan, profile, settings, [], retained)


def run_remaining(root, directory, segment, plan, profile, settings, outcomes, retained):
    snapshot = plan["docker"]
    start = len(outcomes)
    count = len(plan["cases"])
    for ordinal, case in enumerate(plan["cases"][start:], start + 1):
        try:
            check_environment(root, plan)
            case_dir, claim = case_claim(directory, ordinal, case, profile)
            result = execute_case(
                root,
                case_dir,
                case,
                claim,
                profile,
                settings,
                snapshot,
                retained,
                plan.get("scope", "baseline"),
            )
            outcome = settle_case(directory, case_dir, claim, profile, snapshot, result)
            retained.append(claim["volume"])
            private_create(case_dir / "outcome.json", outcome)
        except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - never retry ambiguous dispatch
            private_create(
                segment / "stop.json", {"ordinal": ordinal, "error_class": type(exc).__name__}
            )
            break
        outcomes.append(outcome)
        print(
            json.dumps(
                {"settled_cases": ordinal, "total_cases": count, "case_status": outcome["status"]}
            ),
            flush=True,
        )
    finish = {
        "status": "COMPLETE" if len(outcomes) == count else "STOPPED",
        "outcomes": outcomes,
        "plan_digest": digest(segment / "plan.json"),
        "finished_at": time.time(),
    }
    private_create(segment / "finished.json", finish)
    return public_summary(finish)


def continued_plan(root, directory, old_plan):
    """Reconcile paid attempts and bind a continuation of only the untouched cases."""
    if (directory / "score.json").exists():
        raise ValueError("evaluation was already scored")
    previous = private_read(directory / "finished.json")
    stop = private_read(directory / "stop.json")
    completed = len(previous["outcomes"])
    if (
        previous["status"] != "STOPPED"
        or stop["ordinal"] != completed + 1
        or stop["ordinal"] >= COUNT
        or previous["plan_digest"] != digest(directory / "plan.json")
    ):
        raise ValueError("unexpected continuation boundary")
    expected_dirs = {f"case-{n:02d}" for n in range(1, stop["ordinal"] + 1)}
    if {p.name for p in directory.glob("case-*")} != expected_dirs:
        raise ValueError("later evaluation case already claimed")
    description = describe(root, old_plan.get("scope", "baseline"))
    if any(old_plan[k] != v for k, v in description.items() if k != "source") or (
        private_read(mock_receipt(directory, description)) != {"cases_passed": COUNT}
    ):
        raise ValueError("evaluation inputs or rehearsal changed")
    profile, settings = runtime_profile(root, old_plan.get("scope", "baseline"))
    snapshot = old_plan["docker"]
    retained = list(old_plan["retained_journals"])
    claims = []
    for ordinal, case in enumerate(old_plan["cases"][: stop["ordinal"]], 1):
        case_dir = directory / f"case-{ordinal:02d}"
        claim = private_read(case_dir / "attempt.json")
        if (
            claim["case_id"] != case["case_id"]
            or claim["volume"] in retained
            or Decimal(claim["reserved_total_usd"]) != ordinal * CASE_COST
        ):
            raise ValueError("invalid previous claim")
        retained.append(claim["volume"])
        claims.append((case_dir, claim))
    if snapshot != docker_snapshot(retained):
        raise ValueError("evaluation Docker context changed")
    outcomes = previous["outcomes"].copy()
    for (case_dir, claim), outcome in zip(claims[:-1], outcomes, strict=True):
        if (
            outcome != private_read(case_dir / "outcome.json")
            or outcome["case_id"] != claim["case_id"]
            or digest(directory / outcome["artifact"]) != outcome["artifact_digest"]
            or usage_summary(journal_rows(claim["volume"], snapshot["active"], claim["id"]))
            != {
                key: outcome[key]
                for key in (
                    "journal",
                    "confirmed_input_tokens",
                    "confirmed_output_tokens",
                    "confirmed_token_cost_upper_usd",
                )
            }
        ):
            raise ValueError("previous evaluation record changed")
    case_dir, claim = claims[-1]
    outcomes.append(
        settle_case(directory, case_dir, claim, profile, snapshot, {"status": "ANALYSIS_FAILED"})
    )
    plan = {
        **old_plan,
        **description,
        "commit": git_binding(root),
        "images": image_binding(),
        "retained_journals": retained,
        "earlier_results": digest(directory / "finished.json"),
    }
    check_environment(root, plan)
    preflight_scoring(root, plan)
    return plan, profile, settings, outcomes, retained


def continue_live(root, directory, old_plan):
    plan, profile, settings, outcomes, retained = continued_plan(root, directory, old_plan)
    segment = directory / "continuation"
    segment.mkdir(mode=0o700)
    private_create(segment / "plan.json", plan)
    private_create(segment / "reconciled.json", outcomes[-1])
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    return run_remaining(root, directory, segment, plan, profile, settings, outcomes, retained)


def public_summary(finish):
    outcomes = finish["outcomes"]
    return {
        "status": finish["status"],
        "confirmed_model_calls": len(outcomes),
        "accepted_rankings": sum(item["status"] == "LIVE_COMPLETED" for item in outcomes),
        "failure_types": dict(
            Counter(
                item["failure"] or "broker_response_rejected"
                for item in outcomes
                if item["status"] == "ANALYSIS_FAILED"
            )
        ),
        "input_tokens": sum(item["confirmed_input_tokens"] for item in outcomes),
        "output_tokens": sum(item["confirmed_output_tokens"] for item in outcomes),
        "token_cost_upper_usd": str(
            sum(Decimal(item["confirmed_token_cost_upper_usd"]) for item in outcomes)
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode in ("mock", "prepare-live", "run-live", "continue-live", "score", "status"):
        modes.add_argument("--" + mode, action="store_true")
    parser.add_argument(
        "--scope",
        choices=(
            "baseline",
            "development",
            "development-recheck",
            "reference-development",
            "reference-recheck",
            "bound-development",
            "holdout",
        ),
        default="baseline",
    )
    args = parser.parse_args()
    try:
        root = ROOT
        directory = (
            root
            / {
                "baseline": DIRECTORY,
                "development": DEV_DIRECTORY,
                "development-recheck": RECHECK_DIRECTORY,
                "reference-development": REFERENCE_DIRECTORY,
                "reference-recheck": REFERENCE_RECHECK_DIRECTORY,
                "bound-development": BOUND_DIRECTORY,
                "holdout": MULTI_DIRECTORY,
            }[args.scope]
        )
        private_directory(root / "pilot-private-results")
        private_directory(directory)
        with owner_lock(root / STORAGE):
            if args.mock or args.prepare_live:
                description = describe(root, args.scope)
                if args.mock:
                    run_mock(root, directory, description)
                    return
                output = prepare_live(root, directory, description)
            else:
                plan = private_read(directory / "plan.json")
                if plan.get("scope", "baseline") != args.scope:
                    raise ValueError("evaluation scope changed")
                if args.run_live:
                    output = run_live(root, directory, plan)
                elif args.continue_live:
                    output = continue_live(root, directory, plan)
                else:
                    segment = directory / "continuation"
                    if not segment.exists():
                        segment = directory
                    finish_path = segment / "finished.json"
                    finish = private_read(finish_path)
                    if finish["plan_digest"] != digest(segment / "plan.json"):
                        raise ValueError("sealed evaluation plan differs")
                    output = public_summary(finish)
                    if args.score:
                        if args.scope in DEVELOPMENT_SCOPES:
                            raise ValueError("development cases have no benchmark score")
                        output["score"] = score_batch(
                            root,
                            directory,
                            root / TOOLS,
                            finish,
                            plan,
                            finish_path=finish_path,
                            holdout=root / NEW_HOLDOUT if args.scope == "holdout" else None,
                        )
        print(json.dumps(output, sort_keys=True))
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - do not print private details
        print(json.dumps({"status": "EVALUATION_BLOCKED"}))
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
