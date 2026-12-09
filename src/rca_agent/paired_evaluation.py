"""Run bounded variants on the same newly blinded cases."""

import argparse
import json
import resource
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, replace
from decimal import Decimal
from itertools import combinations
from pathlib import Path

from rca_agent import evaluation as ev
from rca_agent.aiops2025 import (
    AIOPS_COUNT,
    AIOPS_HOLDOUT,
    AIOPS_REVISION,
    OFFSET,
    PREFIX_DAYS,
    PREFIX_HOLDOUT,
    PREFIX_REPLICATION_DAYS,
    PREFIX_REPLICATION_HOLDOUT,
    PREFIX_SECONDS,
    score_localization,
    validate_aiops_blind,
    validate_evaluator_storage,
    validate_prefix_pair,
)
from rca_agent.aiops2025_duration import (
    DURATION_CALIBRATION,
    DURATION_HOLDOUT,
    DURATION_WINDOWS,
    case_root,
    validate_duration_pair,
)
from rca_agent.campaign_budget import audit_campaign
from rca_agent.docker_integration import blind_file_hashes, run_session, source_hash
from rca_agent.evaluation_scoring import score_batch, scoring_inputs, verify_scorer
from rca_agent.graph import CaseContext
from rca_agent.holdout import (
    BOUND_HOLDOUT,
    GUARDED_HOLDOUT,
    NETWORK_HOLDOUT,
    OPERATION_HOLDOUT,
    PAIRED_HOLDOUT,
    REFERENCE_COUNT,
    REFERENCE_HOLDOUT,
    TAIL_HOLDOUT,
)
from rca_agent.multi_evidence import (
    GUARDED_TAIL_SELECTION,
    OPERATION_SELECTION,
    TAIL_SELECTION,
    build_bundle,
)
from rca_agent.phase1 import REVISION, validate_blind
from rca_agent.pilot_recovery import verify_empty_journal
from rca_agent.telemetry import EvidenceRegistry, TelemetryTools

ARMS = ("current", "expanded")
DIRECTORY = Path("pilot-private-results/paired-metric-evaluation-v1")
ARM_COST = ev.CASE_COST / len(ARMS)


@dataclass(frozen=True)
class Comparison:
    name: str
    holdout: Path
    directory: Path
    scope: str
    arms: tuple[str, ...]
    count: int
    prior_sources: int
    dataset: str = "RE2-OB"


METRIC_COMPARISON = Comparison("metrics", PAIRED_HOLDOUT, DIRECTORY, "paired", ARMS, ev.COUNT, 60)
REFERENCE_COMPARISON = Comparison(
    "references",
    REFERENCE_HOLDOUT,
    Path("pilot-private-results/paired-reference-evaluation-v1"),
    "reference-paired",
    ("literal", "reference"),
    REFERENCE_COUNT,
    80,
)
BOUND_COMPARISON = Comparison(
    "bound",
    BOUND_HOLDOUT,
    Path("pilot-private-results/paired-bound-claim-v1"),
    "bound-paired",
    ("literal", "bound"),
    10,
    0,
    "RE2-TT",
)

NETWORK_COMPARISON = Comparison(
    "network",
    NETWORK_HOLDOUT,
    Path("pilot-private-results/paired-network-selection-v1"),
    "network-paired",
    ("current", "network"),
    10,
    10,
    "RE2-TT",
)

TAIL_COMPARISON = Comparison(
    "tail",
    TAIL_HOLDOUT,
    Path("pilot-private-results/paired-tail-selection-v1"),
    "tail-paired",
    ("current", "tail"),
    10,
    20,
    "RE2-TT",
)

GUARDED_COMPARISON = Comparison(
    "guarded",
    GUARDED_HOLDOUT,
    Path("pilot-private-results/paired-guarded-tail-v1"),
    "guarded-tail-paired",
    ("current", "guarded"),
    20,
    30,
    "RE2-TT",
)
OPERATION_COMPARISON = Comparison(
    "operation",
    OPERATION_HOLDOUT,
    Path("pilot-private-results/paired-operation-v1"),
    "operation-paired",
    ("current", "operation"),
    10,
    50,
    "RE2-TT",
)
AIOPS_COMPARISON = Comparison(
    "aiops2025",
    AIOPS_HOLDOUT,
    Path("pilot-private-results/paired-aiops2025-v1"),
    "aiops2025-paired",
    ("current", "operation"),
    AIOPS_COUNT,
    0,
    "AIOps2025",
)
PREFIX_COMPARISON = Comparison(
    "aiops2025-prefix",
    PREFIX_HOLDOUT,
    Path("pilot-private-results/paired-aiops2025-prefix-v1"),
    "aiops2025-prefix-paired",
    ("zero", "three"),
    AIOPS_COUNT,
    0,
    "AIOps2025",
)
PREFIX_REPLICATION = replace(
    PREFIX_COMPARISON,
    name="aiops2025-prefix-replication",
    holdout=PREFIX_REPLICATION_HOLDOUT,
    directory=Path("pilot-private-results/paired-aiops2025-prefix-v2"),
    scope="aiops2025-prefix-replication",
)
PREFIX_STUDIES = {PREFIX_COMPARISON: PREFIX_DAYS, PREFIX_REPLICATION: PREFIX_REPLICATION_DAYS}
DURATION_COMPARISON = Comparison(
    "aiops2025-duration",
    DURATION_HOLDOUT,
    Path("pilot-private-results/paired-aiops2025-duration-v1"),
    "aiops2025-duration",
    tuple(DURATION_WINDOWS),
    AIOPS_COUNT,
    32,
    "AIOps2025",
)


def duration_study(comparison):
    return comparison.name == DURATION_COMPARISON.name


NETWORK_VARIANTS = {
    "aiops2025": OPERATION_SELECTION,
    "operation": OPERATION_SELECTION,
    "network": True,
    "tail": TAIL_SELECTION,
    "guarded": GUARDED_TAIL_SELECTION,
}


def variants(ordinal, comparison=METRIC_COMPARISON):
    if duration_study(comparison):
        shift = (ordinal - 1) % len(comparison.arms)
        return comparison.arms[shift:] + comparison.arms[:shift]
    return comparison.arms if ordinal % 2 else comparison.arms[::-1]


def profile_for(root, comparison=METRIC_COMPARISON):
    profile, settings = ev.runtime_profile(root, "holdout")
    arm_cost = Decimal("0.0166") if duration_study(comparison) else ARM_COST
    budget = replace(profile.case_budget, max_cost_usd=arm_cost)
    if (
        len(comparison.arms) * budget.max_cost_usd > ev.CASE_COST
        or not 1 <= comparison.count <= ev.COUNT
        or comparison.count * len(comparison.arms) * budget.max_cost_usd > ev.TOTAL_COST
    ):
        raise ValueError("invalid paired comparison budget")
    return replace(profile, case_budget=budget, total_budget=budget), settings


def describe(root, comparison=METRIC_COMPARISON):
    holdout = root / comparison.holdout
    receipt = ev.private_read(holdout / "receipt.json")
    if (
        receipt["dataset_revision"]
        != (AIOPS_REVISION if comparison.dataset == "AIOps2025" else REVISION)
        or receipt["case_count"] != comparison.count
        or receipt["overlaps"] != 0
        or receipt["excluded_prior_sources"] < comparison.prior_sources
        or receipt.get("dataset", "RE2-OB") != comparison.dataset
        or (comparison == OPERATION_COMPARISON and receipt.get("operation_focus") is not True)
        or (duration_study(comparison) and receipt.get("windows") != DURATION_WINDOWS)
        or (
            comparison in PREFIX_STUDIES
            and (
                receipt.get("prefix_seconds") != PREFIX_SECONDS
                or receipt.get("archive_dates") != list(PREFIX_STUDIES[comparison])
            )
        )
        or (
            comparison.name in NETWORK_VARIANTS
            and comparison.dataset != "AIOps2025"
            and (
                receipt.get("network_focus") is not True
                or receipt.get("excluded_train_ticket_sources") != comparison.prior_sources
            )
        )
    ):
        raise ValueError("paired holdout receipt invalid")
    blind = holdout / "blind"
    if duration_study(comparison):
        blind = case_root(holdout, "three")
        ids = {item.name for item in blind.iterdir()}
        for arm, seconds in DURATION_WINDOWS.items():
            path = case_root(holdout, arm)
            validate_aiops_blind(path, comparison.count, prefix_seconds=seconds)
            if {item.name for item in path.iterdir()} != ids:
                raise ValueError("duration study case inventory differs")
    elif comparison.dataset == "AIOps2025":
        validate_aiops_blind(blind, comparison.count)
    else:
        validate_blind(blind, count=comparison.count)
    prefixed = holdout / "blind-prefixed"
    if comparison in PREFIX_STUDIES:
        validate_aiops_blind(prefixed, comparison.count, prefix_seconds=PREFIX_SECONDS)
        if {p.name for p in blind.iterdir()} != {p.name for p in prefixed.iterdir()}:
            raise ValueError("prefix case inventories differ")
    profile, _ = profile_for(root, comparison)
    cases = []
    for case in sorted(blind.iterdir()):
        frozen = blind_file_hashes(case)
        tools = TelemetryTools(blind, case.name, EvidenceRegistry(case.name))
        context = CaseContext.from_tools(tools)
        legacy = build_bundle(case, context, profile.observation_limits.max_records)
        expanded = build_bundle(
            case, context, profile.observation_limits.max_records, expanded=True
        )
        if [r["candidate"] for r in legacy["metrics"]] != [
            r["candidate"] for r in expanded["metrics"]
        ] or frozen != blind_file_hashes(case):
            raise ValueError("paired primary candidates or input changed")
        if comparison.name in NETWORK_VARIANTS:
            enhanced = build_bundle(
                case,
                context,
                profile.observation_limits.max_records,
                expanded=True,
                network_selection=NETWORK_VARIANTS[comparison.name],
            )
            if any(expanded[signal][:2] != enhanced[signal][:2] for signal in expanded):
                raise ValueError("network selection changed protected candidates")
        additional = {}
        if duration_study(comparison):
            additional["duration_files"] = describe_duration_case(
                holdout,
                case.name,
                profile.observation_limits.max_records,
            )
        if comparison in PREFIX_STUDIES:
            variant = prefixed / case.name
            validate_prefix_pair(case, variant)
            variant_tools = TelemetryTools(prefixed, case.name, EvidenceRegistry(case.name))
            variant_context = CaseContext.from_tools(variant_tools)
            bundle = build_bundle(
                variant,
                variant_context,
                profile.observation_limits.max_records,
                expanded=True,
                baseline_end=OFFSET,
            )
            if len(bundle["metrics"]) != 3 or any(
                row["anchor"] < OFFSET for row in bundle["metrics"]
            ):
                raise ValueError("invalid prefix diagnostics")
            additional["prefixed_files"] = blind_file_hashes(variant)
        cases.append(
            {
                **additional,
                "case_id": case.name,
                "files": frozen,
                "multi_review": True,
                "output_tokens": profile.case_budget.output_tokens_per_call,
            }
        )
    return {
        "comparison": comparison.name,
        "dataset": comparison.dataset,
        "source": source_hash(),
        "config_digest": ev.digest(root / ev.PILOT_CONFIG),
        "multi_config_digest": ev.digest(root / ev.MULTI_CONFIG),
        "lock_digest": ev.digest(root / "uv.lock"),
        "model": profile.model,
        "holdout_receipt": ev.digest(holdout / "receipt.json"),
        "arm_cost_usd": str(profile.case_budget.max_cost_usd),
        "total_cost_usd": str(ev.TOTAL_COST),
        "planned_reservation_usd": str(
            profile.case_budget.max_cost_usd * len(comparison.arms) * comparison.count
            if duration_study(comparison)
            else ev.CASE_COST * comparison.count
        ),
        "cases": cases,
    }


def describe_duration_case(holdout, case_id, max_records, *, calibration=False):
    full = case_root(holdout, "ten", calibration=calibration) / case_id
    frozen = {}
    for arm, seconds in DURATION_WINDOWS.items():
        root = case_root(holdout, arm, calibration=calibration)
        case = root / case_id
        validate_duration_pair(case, full, seconds)
        tools = TelemetryTools(root, case_id, EvidenceRegistry(case_id))
        context = CaseContext.from_tools(tools)
        bundle = build_bundle(case, context, max_records, expanded=True, baseline_end=OFFSET)
        if len(bundle["metrics"]) != 3 or any(row["anchor"] < OFFSET for row in bundle["metrics"]):
            raise ValueError("invalid duration diagnostics")
        frozen[arm] = blind_file_hashes(case)
    return frozen


def case_variant(case, arm, comparison=METRIC_COMPARISON):
    if arm not in comparison.arms:
        raise ValueError("unexpected comparison arm")
    if duration_study(comparison):
        return {
            **case,
            "files": case["duration_files"][arm],
            "baseline_end": OFFSET,
            "expanded_metrics": True,
            "reference_claims": "bound",
        }
    if comparison == REFERENCE_COMPARISON:
        return {**case, "expanded_metrics": True, "reference_claims": arm == "reference"}
    if comparison in PREFIX_STUDIES:
        changes = (
            {"files": case["prefixed_files"], "baseline_end": OFFSET} if arm == "three" else {}
        )
        return {**case, "expanded_metrics": True, "reference_claims": "bound", **changes}
    if comparison.name in NETWORK_VARIANTS:
        return {
            **case,
            "expanded_metrics": True,
            "reference_claims": "bound",
            "network_selection": NETWORK_VARIANTS.get(arm, False),
        }
    if comparison.name == "bound":
        return {
            **case,
            "expanded_metrics": True,
            "reference_claims": "bound" if arm == "bound" else False,
        }
    return {**case, "expanded_metrics": arm == "expanded"}


def mock_one(blind, case, arm, comparison=METRIC_COMPARISON):
    from rca_agent.mock_egress import MockEgress

    with tempfile.TemporaryDirectory(prefix="rca-paired-mock-") as temp, MockEgress() as mock:
        result = run_session(
            blind_source=blind,
            case_id=case["case_id"],
            extension=mock,
            private_output=Path(temp),
            three_signals=True,
            evidence_review=True,
            evaluation_case=case_variant(case, arm, comparison),
        )
    if (result["status"], result["mock_http_calls"], result["mock_model_calls"]) != ("PASS", 2, 1):
        raise ValueError("paired mock exchange failed")


def prefix_arm_path(path, arm, comparison):
    return (
        path.with_name(path.name + "-prefixed")
        if comparison in PREFIX_STUDIES and arm == "three"
        else path
    )


def mock_duration(root, directory, description, comparison):
    holdout = root / comparison.holdout
    cap = description["cases"][0]["output_tokens"]
    calibration_ids = {
        path.name for path in case_root(holdout, "three", calibration=True).iterdir()
    }
    for arm, seconds in DURATION_WINDOWS.items():
        calibration = case_root(holdout, arm, calibration=True)
        validate_aiops_blind(calibration, DURATION_CALIBRATION, prefix_seconds=seconds)
        if {path.name for path in calibration.iterdir()} != calibration_ids:
            raise ValueError("duration calibration case inventory differs")
    for cid in sorted(calibration_ids):
        dev = {
            "case_id": cid,
            "output_tokens": cap,
            "multi_review": True,
            "duration_files": describe_duration_case(holdout, cid, 5, calibration=True),
        }
        for arm in comparison.arms:
            mock_one(case_root(holdout, arm, calibration=True), dev, arm, comparison)
    for ordinal, case in enumerate(description["cases"], 1):
        for arm in variants(ordinal, comparison):
            mock_one(case_root(holdout, arm), case, arm, comparison)
        print(json.dumps({"mock_pairs_complete": ordinal}), flush=True)
    ev.private_create(
        ev.mock_receipt(directory, description),
        {"development": DURATION_CALIBRATION * len(comparison.arms), "pairs": comparison.count},
    )


def mock_batch(root, directory, description, comparison=METRIC_COMPARISON):
    if duration_study(comparison):
        mock_duration(root, directory, description, comparison)
        return
    cap = description["cases"][0]["output_tokens"]
    if comparison.dataset == "AIOps2025":
        calibration = root / comparison.holdout / "calibration"
        validate_aiops_blind(calibration, 2)
        development = [
            (
                calibration,
                {"case_id": case.name, "files": blind_file_hashes(case), "multi_review": True},
            )
            for case in sorted(calibration.iterdir())
        ]
    else:
        development = [(root / ev.DEV, ev.describe(root, "development")["cases"][0])]
    if comparison in PREFIX_STUDIES:
        extended = calibration.with_name("calibration-prefixed")
        validate_aiops_blind(extended, 2, prefix_seconds=PREFIX_SECONDS)
        for _, dev in development:
            validate_prefix_pair(calibration / dev["case_id"], extended / dev["case_id"])
            dev["prefixed_files"] = blind_file_hashes(extended / dev["case_id"])
    for blind, dev in development:
        for arm in comparison.arms:
            mock_one(
                prefix_arm_path(blind, arm, comparison),
                {**dev, "output_tokens": cap},
                arm,
                comparison,
            )
    for ordinal, case in enumerate(description["cases"], 1):
        for arm in variants(ordinal, comparison):
            blind = prefix_arm_path(root / comparison.holdout / "blind", arm, comparison)
            mock_one(blind, case, arm, comparison)
        print(json.dumps({"mock_pairs_complete": ordinal}), flush=True)
    ev.private_create(
        ev.mock_receipt(directory, description),
        {"development": len(development) * len(comparison.arms), "pairs": comparison.count},
    )


def preflight(root, directory, description, comparison=METRIC_COMPARISON):
    if ev.private_read(ev.mock_receipt(directory, description)) != {
        "development": 2 * len(comparison.arms) if comparison.dataset == "AIOps2025" else 2,
        "pairs": comparison.count,
    }:
        raise ValueError("paired mock rehearsal incomplete")
    if comparison.dataset == "AIOps2025":
        validate_evaluator_storage(root / comparison.holdout)
        return
    scoring_inputs(
        root, root / comparison.holdout, count=comparison.count, dataset=comparison.dataset
    )
    verify_scorer(root / ev.TOOLS)


def prepare_live(root, directory, comparison=METRIC_COMPARISON):
    description = describe(root, comparison)
    preflight(root, directory, description, comparison)
    journals = ev.local_journals()
    ev.private_create(
        directory / "plan.json",
        {
            **description,
            "commit": ev.git_binding(root),
            "images": ev.image_binding(),
            "project_consent": ev.project_approval(root),
            "docker": ev.docker_snapshot(journals),
            "retained_journals": journals,
        },
    )
    return {
        "status": "READY_FOR_PAIRED_EVALUATION",
        "cases": comparison.count,
        "model_requests": len(comparison.arms) * comparison.count,
    }


def live_scope(comparison, arm):
    if duration_study(comparison):
        return comparison.scope + "-" + arm
    if comparison in PREFIX_STUDIES and arm == "three":
        return comparison.scope + "-extended"
    return comparison.scope


def run_live(root, directory, plan, comparison=METRIC_COMPARISON):
    description = describe(root, comparison)
    if any(plan[k] != v for k, v in description.items()):
        raise ValueError("paired plan changed")
    preflight(root, directory, description, comparison)
    ev.check_environment(root, plan)
    retained = list(plan["retained_journals"])
    if plan["docker"] != ev.docker_snapshot(retained):
        raise ValueError("paired Docker context changed")
    profile, settings = profile_for(root, comparison)
    reservation = profile.case_budget.max_cost_usd * len(comparison.arms) * comparison.count
    campaign = audit_campaign(retained, plan["docker"]["active"], reservation)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    binding = ev.digest(directory / "plan.json")
    ev.private_create(
        directory / "attempt.json",
        {"plan_digest": binding, "created": time.time(), "campaign_budget": campaign},
    )
    outcomes = {arm: [] for arm in comparison.arms}
    for arm in comparison.arms:
        (directory / arm).mkdir(mode=0o700)
    try:
        for ordinal, case in enumerate(plan["cases"], 1):
            for arm in variants(ordinal, comparison):
                ev.check_environment(root, plan)
                arm_dir = directory / arm
                config = case_variant(case, arm, comparison)
                case_dir, claim = ev.case_claim(arm_dir, ordinal, config, profile)
                result = ev.execute_case(
                    root,
                    case_dir,
                    config,
                    claim,
                    profile,
                    settings,
                    plan["docker"],
                    retained,
                    live_scope(comparison, arm),
                )
                outcome = ev.settle_case(arm_dir, case_dir, claim, profile, plan["docker"], result)
                retained.append(claim["volume"])
                ev.private_create(case_dir / "outcome.json", outcome)
                outcomes[arm].append(outcome)
            print(json.dumps({"live_pairs_complete": ordinal}), flush=True)
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - preserve unknown dispatch
        ev.private_create(
            directory / "stop.json",
            {
                "ordinal": ordinal,
                "arm": arm,
                "error_class": type(exc).__name__,
            },
        )
    status = (
        "COMPLETE"
        if all(len(rows) == comparison.count for rows in outcomes.values())
        else "STOPPED"
    )
    for arm, rows in outcomes.items():
        ev.private_create(
            directory / arm / "finished.json",
            {
                "status": status,
                "outcomes": rows,
                "plan_digest": binding,
            },
        )
    finish = {"status": status, "plan_digest": binding, "finished_at": time.time()}
    ev.private_create(directory / "finished.json", finish)
    return finish


def paired_hits(current, expanded, *, arms=ARMS, axes=("service", "indicator")):
    def metric(rows, axis, top):
        return {
            row["case_id"]: row[f"{axis}_rank"] is not None and row[f"{axis}_rank"] <= top
            for row in rows
        }

    comparison = {}
    for axis in axes:
        for k in (1, 3):
            a, b = metric(current, axis, k), metric(expanded, axis, k)
            if a.keys() != b.keys() or not a:
                raise ValueError("unpaired official scores")
            comparison[f"{axis}_top{k}"] = {
                "both": sum(a[key] and b[key] for key in a),
                f"{arms[0]}_only": sum(a[key] and not b[key] for key in a),
                f"{arms[1]}_only": sum(b[key] and not a[key] for key in a),
                "neither": sum(not a[key] and not b[key] for key in a),
            }
    return comparison


def recover_unsent_last(root, directory, comparison):
    """Complete one last missing arm on its original, verified empty journal."""
    recovery = directory / "recovery"
    if (
        recovery.exists()
        or (directory / "aggregate-score.json").exists()
        or comparison != REFERENCE_COMPARISON
    ):
        raise ValueError("paired recovery already claimed or unsupported")
    plan_path = directory / "plan.json"
    original = ev.private_read(plan_path)
    binding = ev.digest(plan_path)
    prior = ev.private_read(directory / "finished.json")
    stop = ev.private_read(directory / "stop.json")
    arm = stop["arm"]
    if (
        prior["status"] != "STOPPED"
        or prior["plan_digest"] != binding
        or stop["ordinal"] != comparison.count
        or stop["error_class"] != "TimeoutExpired"
        or arm not in comparison.arms
        or any((directory / name / "score.json").exists() for name in comparison.arms)
    ):
        raise ValueError("unexpected stopped comparison")
    description = describe(root, comparison)
    if any(original[k] != value for k, value in description.items() if k != "source"):
        raise ValueError("recovery input policy changed")
    preflight(root, directory, description, comparison)
    active = {
        **original,
        "source": description["source"],
        "commit": ev.git_binding(root),
        "images": ev.image_binding(),
    }
    ev.check_environment(root, active)
    order = [case["case_id"] for case in original["cases"]]
    retained = list(original["retained_journals"])
    by_arm = {}
    for name in comparison.arms:
        finish = ev.private_read(directory / name / "finished.json")
        expected = order[:-1] if name == arm else order
        if (
            finish["status"] != "STOPPED"
            or finish["plan_digest"] != binding
            or [row["case_id"] for row in finish["outcomes"]] != expected
        ):
            raise ValueError("previous paired results changed")
        by_arm[name] = finish["outcomes"]
        for i, outcome in enumerate(finish["outcomes"], 1):
            case_dir = directory / name / f"case-{i:02d}"
            prior_claim = ev.private_read(case_dir / "attempt.json")
            rows = ev.journal_rows(
                prior_claim["volume"], original["docker"]["active"], prior_claim["id"]
            )
            usage = ev.usage_summary(rows)
            if (
                outcome != ev.private_read(case_dir / "outcome.json")
                or outcome["case_id"] != prior_claim["case_id"]
                or any(outcome[key] != value for key, value in usage.items())
                or ev.digest(directory / name / outcome["artifact"]) != outcome["artifact_digest"]
            ):
                raise ValueError("previous arm evidence changed")
            retained.append(prior_claim["volume"])
    case_dir = directory / arm / f"case-{comparison.count:02d}"
    claim = ev.private_read(case_dir / "attempt.json")
    if (
        claim["case_id"] != order[-1]
        or Decimal(claim["reserved_total_usd"]) != ARM_COST * comparison.count
        or len(retained) != len(set(retained))
        or {p.name for p in case_dir.iterdir()} != {"attempt.json"}
    ):
        raise ValueError("last request reservation or evidence changed")
    verify_empty_journal(claim["volume"], original["docker"], claim["id"], retained)
    profile, settings = profile_for(root, comparison)
    recovery.mkdir(mode=0o700)
    ev.private_create(
        recovery / "attempt.json",
        {
            "previous_plan_digest": binding,
            "previous_finish_digest": ev.digest(directory / "finished.json"),
            "retained_case_claim_digest": ev.digest(case_dir / "attempt.json"),
            "commit": active["commit"],
            "source": active["source"],
            "arm": arm,
        },
    )
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    config = case_variant(original["cases"][-1], arm, comparison)
    result = ev.execute_case(
        root,
        case_dir,
        config,
        claim,
        profile,
        settings,
        original["docker"],
        retained,
        comparison.scope,
        reuse_empty_journal=True,
    )
    outcome = ev.settle_case(directory / arm, case_dir, claim, profile, original["docker"], result)
    by_arm[arm].append(outcome)
    for name, rows in by_arm.items():
        ev.private_create(
            recovery / f"{name}-finished.json",
            {
                "status": "COMPLETE",
                "outcomes": rows,
                "plan_digest": binding,
            },
        )
    final = {"status": "COMPLETE", "plan_digest": binding, "finished_at": time.time()}
    ev.private_create(recovery / "finished.json", final)
    return final


def score(root, directory, comparison=METRIC_COMPARISON):
    recovery = directory / "recovery"
    finish = ev.private_read((recovery if recovery.exists() else directory) / "finished.json")
    if finish["status"] != "COMPLETE" or finish["plan_digest"] != ev.digest(
        directory / "plan.json"
    ):
        raise ValueError("both variants must be complete before opening labels")
    plan = ev.private_read(directory / "plan.json")
    if (
        plan.get("comparison", "metrics") != comparison.name
        or len(plan["cases"]) != comparison.count
    ):
        raise ValueError("paired score scope differs")
    finish_paths = {
        arm: recovery / f"{arm}-finished.json"
        if recovery.exists()
        else directory / arm / "finished.json"
        for arm in comparison.arms
    }
    outcomes = {arm: ev.private_read(finish_paths[arm]) for arm in comparison.arms}
    order = [case["case_id"] for case in plan["cases"]]
    if any(
        f["status"] != "COMPLETE"
        or f["plan_digest"] != finish["plan_digest"]
        or [row["case_id"] for row in f["outcomes"]] != order
        for f in outcomes.values()
    ):
        raise ValueError("paired prediction records differ")
    summary, rows = {}, {}
    for arm in comparison.arms:
        arm_dir = directory / arm
        if not (arm_dir / "score.json").exists() and comparison.dataset == "AIOps2025":
            ev.private_create(
                arm_dir / "score.json",
                score_localization(
                    root / comparison.holdout,
                    arm_dir,
                    plan,
                    outcomes[arm],
                    prefixed=comparison in PREFIX_STUDIES and arm == "three",
                    duration_arm=arm if duration_study(comparison) else None,
                ),
            )
        elif not (arm_dir / "score.json").exists():
            score_batch(
                root,
                arm_dir,
                root / ev.TOOLS,
                outcomes[arm],
                plan,
                holdout=root / comparison.holdout,
                finish_path=finish_paths[arm],
            )
        scored = ev.private_read(arm_dir / "score.json")
        summary[arm] = {
            **ev.public_summary(outcomes[arm]),
            "score": scored["summary"],
            "rank_count_histogram": dict(Counter(len(row["top5"]) for row in scored["cases"])),
        }
        rows[arm] = scored["cases"]
    axes = ("service",) if comparison.dataset == "AIOps2025" else ("service", "indicator")
    pairs = {
        f"{first}_vs_{second}": paired_hits(
            rows[first], rows[second], arms=(first, second), axes=axes
        )
        for first, second in combinations(comparison.arms, 2)
    }
    aggregate = {
        "variants": summary,
        "paired": pairs if duration_study(comparison) else next(iter(pairs.values())),
    }
    ev.private_create(directory / "aggregate-score.json", aggregate)
    return aggregate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode in ("mock", "prepare-live", "run-live", "recover-unsent", "score"):
        modes.add_argument("--" + mode, action="store_true")
    parser.add_argument(
        "--comparison",
        choices=(
            "metrics",
            "references",
            "bound",
            DURATION_COMPARISON.name,
            *(p.name for p in PREFIX_STUDIES),
            *NETWORK_VARIANTS,
        ),
        default="metrics",
    )
    parser.add_argument("--bound-count", type=int, choices=(10, 20), default=10)
    args = parser.parse_args()
    root = ev.ROOT
    comparison = {
        "metrics": METRIC_COMPARISON,
        "references": REFERENCE_COMPARISON,
        "bound": replace(BOUND_COMPARISON, count=args.bound_count),
        "network": NETWORK_COMPARISON,
        "tail": TAIL_COMPARISON,
        "guarded": GUARDED_COMPARISON,
        "operation": OPERATION_COMPARISON,
        "aiops2025": AIOPS_COMPARISON,
        **{p.name: p for p in PREFIX_STUDIES},
        DURATION_COMPARISON.name: DURATION_COMPARISON,
    }[args.comparison]
    directory = root / comparison.directory
    try:
        if duration_study(comparison):
            count = ev.private_read(root / comparison.holdout / "receipt.json")["case_count"]
            if type(count) is not int or count not in (8, 10):
                raise ValueError("invalid duration sample size")
            comparison = replace(comparison, count=count)
        ev.private_directory(root / "pilot-private-results")
        ev.private_directory(directory)
        with ev.owner_lock(root / ev.STORAGE):
            if args.mock:
                mock_batch(root, directory, describe(root, comparison), comparison)
                return
            if args.prepare_live:
                result = prepare_live(root, directory, comparison)
            elif args.run_live:
                result = run_live(
                    root, directory, ev.private_read(directory / "plan.json"), comparison
                )
            elif args.recover_unsent:
                result = recover_unsent_last(root, directory, comparison)
            else:
                result = score(root, directory, comparison)
        print(json.dumps(result, sort_keys=True))
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - no private error details
        print(json.dumps({"status": "PAIRED_BLOCKED", "error_class": type(exc).__name__}))
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
