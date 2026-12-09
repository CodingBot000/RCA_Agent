"""Evaluator-side fixed-duration routing and one-model-call AIOps2025 study."""

import argparse
import hashlib
import json
import os
import resource
import secrets
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

import pyarrow.parquet as pq

from rca_agent import evaluation as ev
from rca_agent.aiops2025 import (
    ADAPTIVE_HOLDOUT,
    AIOPS_REVISION,
    CST,
    FAULTS,
    METADATA,
    OFFSET,
    case_alias,
    query_window,
    score_localization,
    validate_aiops_blind,
    validate_evaluator_storage,
)
from rca_agent.aiops2025_duration import (
    DURATION_HOLDOUT,
    PRIOR,
    InsufficientDurationData,
    case_root,
    export_arms,
    validate_duration_pair,
)
from rca_agent.aiops2025_ingest import MICROSECOND, read_day
from rca_agent.campaign_budget import audit_campaign
from rca_agent.docker_integration import blind_file_hashes, run_session, source_hash
from rca_agent.graph import CaseContext
from rca_agent.multi_evidence import _metric_signal, build_bundle
from rca_agent.paired_evaluation import DURATION_COMPARISON, profile_for
from rca_agent.phase1 import read_private_key
from rca_agent.telemetry import EvidenceRegistry, TelemetryTools

RESULTS = Path("pilot-private-results/aiops2025-adaptive-v1")
WINDOWS = {"three": 180, "ten": 600}
MODES = (*FAULTS, "network corrupt")
POLICY = "workload-only-strongest-latency-outside-v1"
COUNT = 10


def metric_bundle(blind, cid):
    tools = TelemetryTools(blind, cid, EvidenceRegistry(cid))
    return build_bundle(
        tools.case, CaseContext.from_tools(tools), 5, expanded=True, baseline_end=OFFSET
    )


def route(three_case, rows):
    """Frozen rule. This function has no access to ten-minute telemetry or answers."""
    if len(rows) != 3 or not all(r["candidate"].endswith("_workload") for r in rows):
        return "three"
    table = pq.read_table(three_case / "metrics.parquet")
    times = table["time"].to_pylist()
    latency = [
        (-signal[0], name)
        for name in table.column_names[1:]
        if name.endswith("_latency-mean")
        and (signal := _metric_signal(times, table[name].to_pylist(), OFFSET, minimum_baseline=2))
    ]
    if latency and min(latency)[1].split("_", 1)[0] not in {r["service"] for r in rows}:
        return "ten"
    return "three"


def candidate_pool(root, inputs, truths, key):
    descriptions = {r["uuid"]: r["Anomaly Description"] for r in inputs}
    labels = {
        r["uuid"]: r for r in truths if r["fault_type"] in MODES and r["instance_type"] == "service"
    }
    query = {uid: query_window(descriptions[uid]) for uid in labels}
    used, earlier = set(), []
    calibration = set()
    for i, (prior, seconds) in enumerate((*PRIOR, (DURATION_HOLDOUT, 600))):
        private = (root / prior) / "private"
        old_key = read_private_key(private / "selection.key")
        ids = set(ev.private_read(private / "answers.json"))
        cal_file = private / "calibration-answers.json"
        cal_ids = set(ev.private_read(cal_file)) if cal_file.exists() else set()
        by_alias = {"aiops2025-v1-" + case_alias(old_key, "case", uid): uid for uid in query}
        if not ids or not (ids | cal_ids) <= set(by_alias) or ids & cal_ids:
            raise ValueError("earlier AIOps2025 identities differ")
        if i == 0:
            calibration.update(by_alias[cid] for cid in cal_ids)
        for cid in ids | cal_ids:
            uid = by_alias[cid]
            used.add(uid)
            a, b = query[uid]
            earlier.append((int(a.timestamp()) - seconds, int(b.timestamp())))
    dev, pool = [], []
    for uid, (a, b) in query.items():
        start, end = int(a.timestamp()), int(b.timestamp())
        day = a.astimezone(CST).date().isoformat()
        if (
            day != datetime.fromtimestamp(start - 600, CST).date().isoformat()
            or b.astimezone(CST).date().isoformat() != day
        ):
            continue
        if uid not in calibration and (
            uid in used or any(start - 600 < hi and lo < end for lo, hi in earlier)
        ):
            continue
        label = labels[uid]
        endpoints = (label["source"], label["destination"])
        if len(set(endpoints)) != 2 or not all(isinstance(x, str) and x for x in endpoints):
            raise ValueError("invalid network endpoints")
        row = {
            "id": "aiops2025-v1-" + case_alias(key, "case", uid),
            "day": day,
            "start": start,
            "end": end,
            "fault": label["fault_type"],
            "endpoints": endpoints,
        }
        (dev if uid in calibration else pool).append(row)
    if len(dev) != 2 or len(pool) < COUNT or len(used) != 40:
        raise ValueError("insufficient independent AIOps2025 inventory")
    return dev, pool, len(used)


def select_eligible(cases, choices):
    """Keep the remaining delay/loss cases, then seek ten-minute routes and controls."""
    ordered = sorted(
        cases,
        key=lambda case: (case["fault"] not in FAULTS, choices[case["id"]] != "ten", case["id"]),
    )
    selected = []
    for row in ordered:
        if any(row["start"] - 600 < x["end"] and x["start"] - 600 < row["end"] for x in selected):
            continue
        selected.append(row)
        if len(selected) == COUNT:
            break
    if len(selected) != COUNT:
        raise ValueError("too few nonoverlapping cases for the fresh cohort")
    return {row["id"] for row in selected}


def prepare(root):
    holdout = root / ADAPTIVE_HOLDOUT
    private = holdout / "private"
    ev.private_directory(holdout)
    ev.private_directory(private)
    prior = [root / p / "private" / "upstream" for p, _ in (*PRIOR, (DURATION_HOLDOUT, 600))]
    metadata = prior[0]
    outputs = [holdout / "receipt.json", private / "answers.json"] + [
        case_root(holdout, arm, calibration=cal) for arm in WINDOWS for cal in (False, True)
    ]
    if any(os.path.lexists(x) for x in outputs):
        raise ValueError("adaptive data already prepared")
    for name, sha in METADATA.items():
        path = metadata / name
        if path.is_symlink() or ev.digest(path) != sha:
            raise ValueError("published AIOps2025 metadata differs")
    checks = {
        name: md5
        for md5, name in (
            line.split()
            for line in (metadata / "checksums.md5").read_text().splitlines()
            if line.strip()
        )
    }
    key_path = private / "selection.key"
    if not os.path.lexists(key_path):
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(secrets.token_bytes(32))
    key = read_private_key(key_path)
    inputs = json.loads((metadata / "input.json").read_text())
    truths = [
        json.loads(line) for line in (metadata / "groundtruth.jsonl").read_text().splitlines()
    ]
    dev, pool, excluded = candidate_pool(root, inputs, truths, key)
    dev_ids = {x["id"] for x in dev}
    daily = defaultdict(list)
    for x in dev + pool:
        daily[x["day"]].append(x)
    with tempfile.TemporaryDirectory(prefix="adaptive-", dir=holdout) as temp:
        stage = Path(temp)
        answers = {}
        choices = {}
        skipped = 0
        for day, cases in sorted(daily.items()):
            name = day + ".tar.gz"
            archive = next(item for upstream in prior if (item := upstream / name).is_file())
            if archive.is_symlink():
                raise ValueError("unsafe AIOps2025 archive")
            with archive.open("rb") as stream:
                if hashlib.file_digest(stream, "md5").hexdigest() != checks[name]:
                    raise ValueError("adaptive archive checksum differs")
            metrics, signals = read_day(
                archive, [{**case, "start": case["start"] - 600} for case in cases]
            )
            for case in cases:
                cid = case["id"]
                data = signals.get(cid, {})
                if not all(
                    any(
                        row[0] >= case["start"] * (MICROSECOND if kind == "traces" else 1)
                        for segment in data.get(kind, ())
                        for row in segment
                    )
                    for kind in ("logs", "traces")
                ):
                    if cid in dev_ids:
                        raise ValueError("calibration lacks signals")
                    skipped += 1
                    continue
                candidate = stage / cid
                for arm in WINDOWS:
                    (candidate / arm).mkdir(parents=True, mode=0o700)
                try:
                    answer = export_arms(candidate, case, key, metrics, data, windows=WINDOWS)
                    bundles = {arm: metric_bundle(candidate / arm, cid) for arm in WINDOWS}
                except ValueError as error:
                    if cid in dev_ids or (
                        not isinstance(error, InsufficientDurationData)
                        and str(error) != "missing approved AIOps2025 signals"
                    ):
                        raise
                    skipped += 1
                    continue
                if any(len(bundle["metrics"]) != 3 for bundle in bundles.values()):
                    if cid in dev_ids:
                        raise ValueError("adaptive calibration shortlist incomplete")
                    skipped += 1
                    continue
                answers[cid] = answer
                if cid not in dev_ids:
                    choices[cid] = route(candidate / "three" / cid, bundles["three"]["metrics"])
        qualified = [case for case in pool if case["id"] in choices]
        print(
            json.dumps(
                {"data_eligible": len(qualified), "routing_pool": dict(Counter(choices.values()))}
            ),
            flush=True,
        )
        selected = select_eligible(qualified, choices)
        for cal, ids in ((False, selected), (True, dev_ids)):
            for arm, seconds in WINDOWS.items():
                out = case_root(stage, arm, calibration=cal)
                out.mkdir(mode=0o700)
                for cid in sorted(ids):
                    (stage / cid / arm / cid).rename(out / cid)
                validate_aiops_blind(out, len(ids), prefix_seconds=seconds)
        answer_file = stage / "answers.json"
        ev.private_create(answer_file, {cid: answers[cid] for cid in sorted(selected)})
        receipt = {
            "dataset": "AIOps2025",
            "dataset_revision": AIOPS_REVISION,
            "case_count": COUNT,
            "excluded_prior_sources": excluded,
            "eligible_cases": len(qualified),
            "skipped_inputs": skipped,
            "policy": POLICY,
            "windows": WINDOWS,
            "routing_pool": dict(Counter(choices.values())),
            "answers_sha256": ev.digest(answer_file),
        }
        answer_file.rename(private / "answers.json")
        for cal in (False, True):
            for arm in WINDOWS:
                case_root(stage, arm, calibration=cal).rename(
                    case_root(holdout, arm, calibration=cal)
                )
        ev.private_create(holdout / "receipt.json", receipt)
    return {"status": "ADAPTIVE_PREPARED", "cases": COUNT}


def describe(root):
    holdout = root / ADAPTIVE_HOLDOUT
    receipt = ev.private_read(holdout / "receipt.json")
    if (
        receipt["dataset"] != "AIOps2025"
        or receipt["dataset_revision"] != AIOPS_REVISION
        or receipt["case_count"] != COUNT
        or receipt["policy"] != POLICY
        or receipt["windows"] != WINDOWS
    ):
        raise ValueError("adaptive receipt differs")
    validate_evaluator_storage(holdout)
    paths = {arm: case_root(holdout, arm) for arm in WINDOWS}
    ids = {x.name for x in paths["three"].iterdir()}
    for arm, seconds in WINDOWS.items():
        validate_aiops_blind(paths[arm], COUNT, prefix_seconds=seconds)
        if {x.name for x in paths[arm].iterdir()} != ids:
            raise ValueError("adaptive blind case inventories differ")
    profile, _ = profile_for(root, DURATION_COMPARISON)
    cases = []
    for cid in sorted(ids):
        validate_duration_pair(paths["three"] / cid, paths["ten"] / cid, WINDOWS["three"])
        files = {arm: blind_file_hashes(path / cid) for arm, path in paths.items()}
        bundle = metric_bundle(paths["three"], cid)
        arm = route(paths["three"] / cid, bundle["metrics"])
        if any(old != blind_file_hashes(paths[k] / cid) for k, old in files.items()):
            raise ValueError("adaptive input changed while routing")
        cases.append(
            {
                "case_id": cid,
                "duration_arm": arm,
                "duration_files": files,
                "files": files[arm],
                "multi_review": True,
                "expanded_metrics": True,
                "reference_claims": "bound",
                "baseline_end": OFFSET,
                "output_tokens": profile.case_budget.output_tokens_per_call,
            }
        )
    if any(case["duration_arm"] not in WINDOWS for case in cases):
        raise ValueError("adaptive cohort has an invalid route")
    return {
        "comparison": "aiops2025-adaptive",
        "source": source_hash(),
        "policy": POLICY,
        "config_digest": ev.digest(root / ev.PILOT_CONFIG),
        "multi_config_digest": ev.digest(root / ev.MULTI_CONFIG),
        "lock_digest": ev.digest(root / "uv.lock"),
        "model": profile.model,
        "holdout_receipt": ev.digest(holdout / "receipt.json"),
        "single_call_cost_usd": str(profile.case_budget.max_cost_usd),
        "cases": cases,
    }


def mock_case(blind, case):
    from rca_agent.mock_egress import MockEgress

    with tempfile.TemporaryDirectory(prefix="adaptive-mock-") as temp, MockEgress() as mock:
        report = run_session(
            blind_source=blind,
            case_id=case["case_id"],
            extension=mock,
            private_output=Path(temp),
            three_signals=True,
            evidence_review=True,
            evaluation_case=case,
        )
    if (report["status"], report["mock_http_calls"], report["mock_model_calls"]) != ("PASS", 2, 1):
        raise ValueError("adaptive mock exchange differs")


def mock(root, directory, description):
    holdout = root / ADAPTIVE_HOLDOUT
    calibration = 0
    cap = description["cases"][0]["output_tokens"]
    for arm, seconds in WINDOWS.items():
        path = case_root(holdout, arm, calibration=True)
        validate_aiops_blind(path, 2, prefix_seconds=seconds)
        for case in sorted(path.iterdir()):
            mock_case(
                path,
                {
                    "case_id": case.name,
                    "files": blind_file_hashes(case),
                    "multi_review": True,
                    "expanded_metrics": True,
                    "reference_claims": "bound",
                    "baseline_end": OFFSET,
                    "output_tokens": cap,
                },
            )
            calibration += 1
    positive_control_mock = 0
    previous = root / DURATION_HOLDOUT
    for control in sorted(case_root(previous, "three").iterdir()):
        if route(control, metric_bundle(control.parent, control.name)["metrics"]) != "ten":
            continue
        path = case_root(previous, "ten")
        validate_duration_pair(control, path / control.name, WINDOWS["three"])
        mock_case(
            path,
            {
                "case_id": control.name,
                "files": blind_file_hashes(path / control.name),
                "multi_review": True,
                "expanded_metrics": True,
                "reference_claims": "bound",
                "baseline_end": OFFSET,
                "output_tokens": cap,
            },
        )
        positive_control_mock += 1
    if positive_control_mock != 1:
        raise ValueError("historical positive routing control changed")
    for i, case in enumerate(description["cases"], 1):
        mock_case(case_root(holdout, case["duration_arm"]), case)
        print(json.dumps({"mock_cases_complete": i}), flush=True)
    ev.private_create(
        ev.mock_receipt(directory, description),
        {
            "cases": COUNT,
            "calibration": calibration,
            "positive_routing_control": positive_control_mock,
        },
    )
    return {"status": "ADAPTIVE_MOCK_PASS", "cases": COUNT, "calibration": calibration}


def verify_mock(directory, description):
    if ev.private_read(ev.mock_receipt(directory, description)) != {
        "cases": COUNT,
        "calibration": 4,
        "positive_routing_control": 1,
    }:
        raise ValueError("adaptive mock rehearsal differs")


def prepare_live(root, directory, description):
    verify_mock(directory, description)
    journals = ev.local_journals()
    plan = {
        **description,
        "commit": ev.git_binding(root),
        "images": ev.image_binding(),
        "project_consent": ev.project_approval(root),
        "retained_journals": journals,
        "docker": ev.docker_snapshot(journals),
    }
    ev.private_create(directory / "plan.json", plan)
    return {
        "status": "READY_FOR_ADAPTIVE_EVALUATION",
        "cases": COUNT,
        "routing": dict(Counter(c["duration_arm"] for c in description["cases"])),
    }


def run_live(root, directory, description):
    plan = ev.private_read(directory / "plan.json")
    if any(plan[k] != v for k, v in description.items()):
        raise ValueError("adaptive comparison plan changed")
    verify_mock(directory, description)
    ev.check_environment(root, plan)
    retained = list(plan["retained_journals"])
    if plan["docker"] != ev.docker_snapshot(retained):
        raise ValueError("adaptive Docker context changed")
    profile, settings = profile_for(root, DURATION_COMPARISON)
    campaign = audit_campaign(
        retained, plan["docker"]["active"], profile.case_budget.max_cost_usd * COUNT
    )
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    binding = ev.digest(directory / "plan.json")
    ev.private_create(
        directory / "attempt.json",
        {"plan_digest": binding, "created": time.time(), "campaign_budget": campaign},
    )
    outcomes = []
    status = "COMPLETE"
    try:
        for ordinal, case in enumerate(plan["cases"], 1):
            ev.check_environment(root, plan)
            case_dir, claim = ev.case_claim(directory, ordinal, case, profile)
            result = ev.execute_case(
                root,
                case_dir,
                case,
                claim,
                profile,
                settings,
                plan["docker"],
                retained,
                "aiops2025-adaptive-" + case["duration_arm"],
            )
            outcome = ev.settle_case(directory, case_dir, claim, profile, plan["docker"], result)
            retained.append(claim["volume"])
            ev.private_create(case_dir / "outcome.json", outcome)
            outcomes.append(outcome)
            print(json.dumps({"live_cases_complete": ordinal}), flush=True)
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 -- retain private failure artifacts
        status = "STOPPED"
        ev.private_create(
            directory / "stop.json", {"ordinal": ordinal, "error_class": type(exc).__name__}
        )
    ev.private_create(
        directory / "finished.json",
        {"status": status, "plan_digest": binding, "outcomes": outcomes},
    )
    return {"status": status, "completed": len(outcomes)}


def evaluate(root, directory):
    finish = ev.private_read(directory / "finished.json")
    if finish["status"] != "COMPLETE" or finish["plan_digest"] != ev.digest(
        directory / "plan.json"
    ):
        raise ValueError("adaptive comparison is not sealed")
    plan = ev.private_read(directory / "plan.json")
    holdout = root / ADAPTIVE_HOLDOUT
    result = score_localization(holdout, directory, plan, finish)
    answers = ev.private_read(holdout / "private" / "answers.json")
    scores = {row["case_id"]: row for row in result["cases"]}
    groups = defaultdict(Counter)
    for case in plan["cases"]:
        cid = case["case_id"]
        selected = case["duration_arm"]
        target = set(answers[cid]["endpoints"])
        hits = {}
        for arm in WINDOWS:
            path = case_root(holdout, arm)
            if blind_file_hashes(path / cid) != case["duration_files"][arm]:
                raise ValueError("adaptive shortlist data changed")
            shortlist = metric_bundle(path, cid)["metrics"]
            hits[arm] = bool(target & {row["service"] for row in shortlist})
        rank = scores[cid]["service_rank"]
        for group in ("overall", selected, answers[cid]["fault"]):
            row = groups[group]
            row["cases"] += 1
            row["three_candidates_hit"] += hits["three"]
            row["ten_candidates_hit"] += hits["ten"]
            row["routed_candidates_hit"] += hits[selected]
            row["live_top1"] += rank == 1
            row["live_top3"] += rank is not None and rank <= 3
    report = {
        **ev.public_summary(finish),
        "routing_evaluation": groups,
        "both_endpoints_top3": result["summary"]["both_endpoints_top3"],
    }
    ev.private_create(directory / "score.json", result)
    ev.private_create(directory / "aggregate-score.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    for method in ("prepare", "mock", "prepare-live", "run-live", "score"):
        modes.add_argument("--" + method, action="store_true")
    args = parser.parse_args()
    root = ev.ROOT
    directory = root / RESULTS
    try:
        ev.private_directory(root / "pilot-private-results")
        ev.private_directory(directory)
        with ev.owner_lock(root / ev.STORAGE):
            if args.prepare:
                result = prepare(root)
            elif args.score:
                result = evaluate(root, directory)
            else:
                description = describe(root)
                if args.mock:
                    result = mock(root, directory, description)
                elif args.prepare_live:
                    result = prepare_live(root, directory, description)
                else:
                    result = run_live(root, directory, description)
        print(json.dumps(result, sort_keys=True))
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 -- external output is aggregate only
        print(json.dumps({"status": "ADAPTIVE_BLOCKED", "error_class": type(exc).__name__}))
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
