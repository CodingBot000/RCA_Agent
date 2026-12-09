"""Evaluator-side preparation and network localization scoring for AIOps2025."""

import argparse
import hashlib
import hmac
import itertools
import json
import os
import re
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from rca_agent.local_pilot import ROOT, digest, private_read
from rca_agent.phase1 import AIOPS_CASE_ID_PATTERN, load_task, validate_blind

AIOPS_HOLDOUT = Path("phase1-data/aiops2025-v1")
ADAPTIVE_HOLDOUT = Path("phase1-data/aiops2025-adaptive-v1")
AIOPS_REVISION = "2d0de04d966ae585c93601c6691348d91905d59c"
AIOPS_COUNT = 10
PREFIX_HOLDOUT = Path("phase1-data/aiops2025-prefix-v1")
PREFIX_SECONDS = 180
PREFIX_DAYS = tuple(f"2025-06-{day}" for day in range(10, 15))
PREFIX_REPLICATION_HOLDOUT = Path("phase1-data/aiops2025-prefix-v2")
PREFIX_REPLICATION_DAYS = tuple(f"2025-06-{day}" for day in (17, 19, 20, 21, 27))
OFFSET = 1_000_000
LOG_CATEGORIES = {"application event", "warning event", "error event"}
CALIBRATION_DAY = "2025-06-06"
HOLDOUT_DAYS = ("2025-06-07", "2025-06-08", "2025-06-09")
FAULTS = ("network delay", "network loss")
CST = timezone(timedelta(hours=8))
UTC_TIME = re.compile(r"20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
METADATA = {
    "input.json": "db10c6d517ca5a8ab8fb73f203b345f729bdc396581e9d9d55afd92d6591f0e9",
    "groundtruth.jsonl": "e79a77f610b4a0d08f23c3a6d6aa96576035e4b7f5ec481abae90801d5e70eb0",
    "checksums.md5": "d56b44e56b8efcd1e735c3537a0f15ff193f822cdf42aaa65d44f375018dd141",
}


def case_alias(key, domain, value, size=32):
    return hmac.new(key, (domain + "\0" + value).encode(), hashlib.sha256).hexdigest()[:size]


def query_window(description):
    times = UTC_TIME.findall(description)
    if len(times) != 2:
        raise ValueError("AIOps2025 input does not identify a UTC window")
    start, end = map(datetime.fromisoformat, times)
    if not timedelta(minutes=8) <= end - start <= timedelta(minutes=35):
        raise ValueError("AIOps2025 query duration outside approved range")
    return start, end


def select_cases(inputs, labels, key, *, holdout_days=HOLDOUT_DAYS):
    queries = {r["uuid"]: r["Anomaly Description"] for r in inputs}
    answers = {r["uuid"]: r for r in labels}
    if (
        len(inputs) != len(queries)
        or len(labels) != len(answers)
        or queries.keys() != answers.keys()
    ):
        raise ValueError("AIOps2025 input and label inventories differ")
    groups = {(day, fault): [] for day in (CALIBRATION_DAY, *holdout_days) for fault in FAULTS}
    for identity, answer in answers.items():
        if answer["fault_type"] not in FAULTS or answer["instance_type"] != "service":
            continue
        start, end = query_window(queries[identity])
        day = start.astimezone(CST).date().isoformat()
        group = (day, answer["fault_type"])
        if group not in groups or end.astimezone(CST).date().isoformat() != day:
            continue
        endpoints = (answer["source"], answer["destination"])
        if len(set(endpoints)) != 2 or any(not isinstance(x, str) or not x for x in endpoints):
            raise ValueError("invalid network endpoint labels")
        groups[group].append(
            {
                "id": "aiops2025-v1-" + case_alias(key, "case", identity),
                "day": day,
                "start": int(start.timestamp()),
                "end": int(end.timestamp()),
                "fault": answer["fault_type"],
                "endpoints": endpoints,
            }
        )
    calibration = []
    holdout = []
    for fault in FAULTS:
        calibration_options = sorted(groups[CALIBRATION_DAY, fault], key=lambda row: row["id"])
        options = sorted(
            (row for day in holdout_days for row in groups[day, fault]), key=lambda row: row["id"]
        )
        if not calibration_options or len(options) < AIOPS_COUNT // len(FAULTS):
            raise ValueError("insufficient eligible independent windows")
        calibration.append(calibration_options[0])
        holdout.extend(options)
    ordered = sorted(calibration + holdout, key=lambda row: row["start"])
    if any(left["end"] > right["start"] for left, right in itertools.pairwise(ordered)):
        raise ValueError("selected query windows overlap")
    return calibration, holdout


def validate_aiops_blind(path, count, *, prefix_seconds=0):
    validate_blind(path, count=count, id_pattern=AIOPS_CASE_ID_PATTERN)
    for case in path.iterdir():
        task = load_task(case)
        if not task.case_id.startswith("aiops2025-v1-") or any(
            not re.fullmatch(r"s[0-9a-f]{16}_(?:latency-mean|workload|error)", item)
            for item in task.candidates
        ):
            raise ValueError("AIOps2025 blind candidate namespace differs")
        if (
            len(task.evidence) != 1
            or task.evidence[0].id != "blind-task"
            or task.evidence[0].content != "three approved telemetry signals"
            or (case / "inject_time.txt").read_text() != str(OFFSET)
        ):
            raise ValueError("AIOps2025 blind task exposes unapproved context")
        services = {k.split("_", 1)[0] for k in task.candidates}
        metrics = pq.ParquetFile(case / "metrics.parquet")
        if metrics.schema_arrow.names != ["time", *task.candidates] or any(
            not pa.types.is_floating(metrics.schema_arrow.field(k).type) for k in task.candidates
        ):
            raise ValueError("AIOps2025 blind metric fields differ")
        for name, time, service, kind, scale in (
            ("metrics", "time", None, None, 1),
            ("logs", "timestamp", "container_name", "message", 1),
            ("traces", "startTime", "serviceName", "operationName", 1_000_000),
        ):
            parquet = pq.ParquetFile(case / (name + ".parquet"))
            expected = {
                "logs": [time, service, kind],
                "traces": [time, service, "duration", kind],
            }.get(name)
            if expected and parquet.schema_arrow.names != expected:
                raise ValueError("AIOps2025 blind signal fields differ")
            cols = [time, service, kind] if service else [time]
            if not parquet.metadata.num_rows:
                raise ValueError("AIOps2025 blind signal is empty")
            for batch in parquet.iter_batches(columns=cols, batch_size=8192):
                if any(
                    type(t) is not int
                    or not (OFFSET - prefix_seconds) * scale <= t < (OFFSET + 2100) * scale
                    for t in batch[time].to_pylist()
                ):
                    raise ValueError("AIOps2025 blind timestamp is outside its relative range")
                if service and not set(batch[service].to_pylist()) <= services:
                    raise ValueError("AIOps2025 blind signal service differs")
                if name == "logs" and not set(batch[kind].to_pylist()) <= LOG_CATEGORIES:
                    raise ValueError("AIOps2025 blind log contains unapproved text")
                if name == "traces" and any(
                    not isinstance(op, str) or not re.fullmatch(r"o[0-9a-f]{16}", op)
                    for op in set(batch[kind].to_pylist())
                ):
                    raise ValueError("AIOps2025 blind trace contains unapproved operation")


def validate_prefix_pair(zero, three):
    if (zero / "task.json").read_bytes() != (three / "task.json").read_bytes():
        raise ValueError("prefix changes case identity or candidate set")
    for file, column, scale in (
        ("metrics.parquet", "time", 1),
        ("logs.parquet", "timestamp", 1),
        ("traces.parquet", "startTime", 1_000_000),
    ):
        current = pq.read_table(zero / file)
        expanded = pq.read_table(three / file)
        prior = pc.less(expanded[column], OFFSET * scale)
        if not expanded.filter(pc.invert(prior)).equals(current):
            raise ValueError("prefix changes the official observation window")
        if file == "metrics.parquet" and expanded.filter(prior).num_rows < 2:
            raise ValueError("prefix lacks baseline metric time points")
    return True


def score_localization(holdout, directory, plan, outcomes, *, prefixed=False, duration_arm=None):
    receipt_path = holdout / "receipt.json"
    if outcomes["status"] != "COMPLETE" or digest(receipt_path) != plan["holdout_receipt"]:
        raise ValueError("AIOps2025 comparison is not sealed")
    receipt = private_read(receipt_path)
    answers_path = holdout / "private" / "answers.json"
    if digest(answers_path) != receipt["answers_sha256"]:
        raise ValueError("sealed AIOps2025 answers changed")
    answers = private_read(answers_path)
    cases = {row["case_id"]: row for row in plan["cases"]}
    ordered = [row["case_id"] for row in outcomes["outcomes"]]
    if list(cases) != ordered or set(cases) != set(answers):
        raise ValueError("AIOps2025 score ID mismatch")
    result = []
    for outcome in outcomes["outcomes"]:
        case_id = outcome["case_id"]
        answer = answers[case_id]
        endpoints = answer["endpoints"]
        if len(set(endpoints)) != 2 or any(
            not re.fullmatch(r"s[0-9a-f]{16}", s) for s in endpoints
        ):
            raise ValueError("AIOps2025 endpoint labels differ")
        ranks = []
        if outcome["status"] == "LIVE_COMPLETED":
            from rca_agent.contracts import RCAInput, RCAResult

            artifact_path = directory / outcome["artifact"]
            case = holdout / ("blind-prefixed" if prefixed else "blind") / case_id
            files = cases[case_id]["prefixed_files" if prefixed else "files"]
            selected_arm = duration_arm or cases[case_id].get("duration_arm")
            if selected_arm is not None:
                from rca_agent.aiops2025_duration import case_root

                case = case_root(holdout, selected_arm) / case_id
                files = cases[case_id]["duration_files"][selected_arm]
            if (
                digest(artifact_path) != outcome["artifact_digest"]
                or digest(case / "task.json") != files["task.json"]
            ):
                raise ValueError("AIOps2025 scored inputs changed")
            artifact = private_read(artifact_path)
            evidence = [h["observation"] for h in artifact["history"]]
            if [row["source"] for row in evidence] != ["metrics", "logs", "traces"]:
                raise ValueError("AIOps2025 scored evidence is incomplete")
            if artifact["failure"] or any(o["case_id"] != case_id for o in evidence):
                raise ValueError("AIOps2025 scored evidence binding differs")
            task = RCAInput.parse(
                {
                    "case_id": case_id,
                    "candidates": list(load_task(case).candidates),
                    "evidence": [
                        {"id": row["evidence_id"], "content": "validated blind observation"}
                        for row in evidence
                    ],
                }
            )
            ranks = list(
                dict.fromkeys(
                    row.candidate.split("_", 1)[0]
                    for row in RCAResult.parse(artifact["result"], task).ranking
                )
            )
        result.append(
            {
                "case_id": case_id,
                "fault": answer["fault"],
                "service_rank": next((i for i, s in enumerate(ranks, 1) if s in endpoints), None),
                "endpoint_hits_at_3": len(set(ranks[:3]).intersection(endpoints)),
                "top5": ranks,
            }
        )
    return {
        "cases": result,
        "summary": {
            "n_cases": len(result),
            "service": {
                f"AC@{k}": sum(
                    row["service_rank"] is not None and row["service_rank"] <= k for row in result
                )
                / len(result)
                for k in (1, 3)
            },
            "both_endpoints_top3": sum(row["endpoint_hits_at_3"] == 2 for row in result),
            "per_fault_top3": {
                fault: sum(
                    row["fault"] == fault
                    and row["service_rank"] is not None
                    and row["service_rank"] <= 3
                    for row in result
                )
                for fault in dict.fromkeys((*FAULTS, *(row["fault"] for row in result)))
            },
        },
    }


def validate_evaluator_storage(holdout):
    directory = holdout / "private"
    d = directory.lstat()
    f = (directory / "answers.json").lstat()
    if (
        not stat.S_ISDIR(d.st_mode)
        or d.st_uid != os.getuid()
        or stat.S_IMODE(d.st_mode) != 0o700
        or not stat.S_ISREG(f.st_mode)
        or f.st_uid != os.getuid()
        or stat.S_IMODE(f.st_mode) != 0o600
        or f.st_nlink != 1
    ):
        raise ValueError("AIOps2025 evaluator storage is unsafe")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare", action="store_true", required=True)
    study = parser.add_mutually_exclusive_group()
    study.add_argument("--prefix", action="store_true")
    study.add_argument("--replicate", action="store_true")
    args = parser.parse_args()
    from rca_agent.aiops2025_ingest import prepare_aiops

    study_root = (
        PREFIX_REPLICATION_HOLDOUT
        if args.replicate
        else PREFIX_HOLDOUT
        if args.prefix
        else AIOPS_HOLDOUT
    )
    try:
        print(
            json.dumps(
                prepare_aiops(
                    ROOT / study_root,
                    prefix=args.prefix or args.replicate,
                    replication=args.replicate,
                ),
                sort_keys=True,
            )
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(json.dumps({"status": "AIOPS2025_BLOCKED", "error_class": type(error).__name__}))
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
