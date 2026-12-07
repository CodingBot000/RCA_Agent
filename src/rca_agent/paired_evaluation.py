"""Run two bounded variants on the same newly blinded cases."""

import argparse
import json
import resource
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path

from rca_agent import evaluation as ev
from rca_agent.docker_integration import blind_file_hashes, run_session, source_hash
from rca_agent.evaluation_scoring import score_batch, scoring_inputs, verify_scorer
from rca_agent.graph import CaseContext
from rca_agent.holdout import PAIRED_HOLDOUT, REFERENCE_COUNT, REFERENCE_HOLDOUT
from rca_agent.multi_evidence import build_bundle
from rca_agent.phase1 import REVISION, validate_blind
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
    arms: tuple[str, str]
    count: int
    prior_sources: int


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


def variants(ordinal, comparison=METRIC_COMPARISON):
    return comparison.arms if ordinal % 2 else comparison.arms[::-1]


def profile_for(root, comparison=METRIC_COMPARISON):
    profile, settings = ev.runtime_profile(root, "holdout")
    budget = replace(profile.case_budget, max_cost_usd=ARM_COST)
    if (
        len(comparison.arms) * budget.max_cost_usd != ev.CASE_COST
        or not 1 <= comparison.count <= ev.COUNT
        or comparison.count * len(comparison.arms) * budget.max_cost_usd > ev.TOTAL_COST
    ):
        raise ValueError("invalid paired comparison budget")
    return replace(profile, case_budget=budget, total_budget=budget), settings


def describe(root, comparison=METRIC_COMPARISON):
    holdout = root / comparison.holdout
    receipt = ev.private_read(holdout / "receipt.json")
    if (
        receipt["dataset_revision"] != REVISION
        or receipt["case_count"] != comparison.count
        or receipt["overlaps"] != 0
        or receipt["excluded_prior_sources"] < comparison.prior_sources
    ):
        raise ValueError("paired holdout receipt invalid")
    blind = holdout / "blind"
    validate_blind(blind, count=comparison.count)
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
        cases.append(
            {
                "case_id": case.name,
                "files": frozen,
                "multi_review": True,
                "output_tokens": profile.case_budget.output_tokens_per_call,
            }
        )
    return {
        "comparison": comparison.name,
        "source": source_hash(),
        "config_digest": ev.digest(root / ev.PILOT_CONFIG),
        "multi_config_digest": ev.digest(root / ev.MULTI_CONFIG),
        "lock_digest": ev.digest(root / "uv.lock"),
        "model": profile.model,
        "holdout_receipt": ev.digest(holdout / "receipt.json"),
        "arm_cost_usd": str(ARM_COST),
        "total_cost_usd": str(ev.TOTAL_COST),
        "planned_reservation_usd": str(ev.CASE_COST * comparison.count),
        "cases": cases,
    }


def case_variant(case, arm, comparison=METRIC_COMPARISON):
    if arm not in comparison.arms:
        raise ValueError("unexpected comparison arm")
    if comparison == REFERENCE_COMPARISON:
        return {**case, "expanded_metrics": True, "reference_claims": arm == "reference"}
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


def mock_batch(root, directory, description, comparison=METRIC_COMPARISON):
    dev = ev.describe(root, "development")["cases"][0]
    dev = {**dev, "output_tokens": description["cases"][0]["output_tokens"]}
    for arm in comparison.arms:
        mock_one(root / ev.DEV, dev, arm, comparison)
    for ordinal, case in enumerate(description["cases"], 1):
        for arm in variants(ordinal, comparison):
            mock_one(root / comparison.holdout / "blind", case, arm, comparison)
        print(json.dumps({"mock_pairs_complete": ordinal}), flush=True)
    ev.private_create(
        ev.mock_receipt(directory, description), {"development": 2, "pairs": comparison.count}
    )


def preflight(root, directory, description, comparison=METRIC_COMPARISON):
    if ev.private_read(ev.mock_receipt(directory, description)) != {
        "development": 2,
        "pairs": comparison.count,
    }:
        raise ValueError("paired mock rehearsal incomplete")
    scoring_inputs(root, root / comparison.holdout, count=comparison.count)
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
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    binding = ev.digest(directory / "plan.json")
    ev.private_create(directory / "attempt.json", {"plan_digest": binding, "created": time.time()})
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
                    comparison.scope,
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


def paired_hits(current, expanded, *, arms=ARMS):
    def metric(rows, axis, top):
        return {
            row["case_id"]: row[f"{axis}_rank"] is not None and row[f"{axis}_rank"] <= top
            for row in rows
        }

    comparison = {}
    for axis in ("service", "indicator"):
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


def score(root, directory, comparison=METRIC_COMPARISON):
    finish = ev.private_read(directory / "finished.json")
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
    outcomes = {arm: ev.private_read(directory / arm / "finished.json") for arm in comparison.arms}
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
        if not (arm_dir / "score.json").exists():
            score_batch(
                root,
                arm_dir,
                root / ev.TOOLS,
                outcomes[arm],
                plan,
                holdout=root / comparison.holdout,
            )
        scored = ev.private_read(arm_dir / "score.json")
        summary[arm] = {
            **ev.public_summary(outcomes[arm]),
            "score": scored["summary"],
        }
        rows[arm] = scored["cases"]
    current, expanded = comparison.arms
    aggregate = {
        "variants": summary,
        "paired": paired_hits(rows[current], rows[expanded], arms=comparison.arms),
    }
    ev.private_create(directory / "aggregate-score.json", aggregate)
    return aggregate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode in ("mock", "prepare-live", "run-live", "score"):
        modes.add_argument("--" + mode, action="store_true")
    parser.add_argument("--comparison", choices=("metrics", "references"), default="metrics")
    args = parser.parse_args()
    root = ev.ROOT
    comparison = REFERENCE_COMPARISON if args.comparison == "references" else METRIC_COMPARISON
    directory = root / comparison.directory
    try:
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
            else:
                result = score(root, directory, comparison)
        print(json.dumps(result, sort_keys=True))
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - no private error details
        print(json.dumps({"status": "PAIRED_BLOCKED", "error_class": type(exc).__name__}))
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
