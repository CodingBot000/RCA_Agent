"""Prepare same-case 3/5/10-minute arms without reusing earlier evaluation windows."""

import argparse
import hashlib
import itertools
import json
import os
import secrets
import tempfile
from datetime import datetime
from pathlib import Path

import pyarrow.compute as pc
import pyarrow.parquet as pq

from rca_agent.aiops2025 import (
    AIOPS_HOLDOUT,
    AIOPS_REVISION,
    CALIBRATION_DAY,
    CST,
    FAULTS,
    METADATA,
    OFFSET,
    PREFIX_HOLDOUT,
    PREFIX_REPLICATION_HOLDOUT,
    case_alias,
    query_window,
    validate_aiops_blind,
)
from rca_agent.aiops2025_ingest import MICROSECOND, export_case, read_day
from rca_agent.local_pilot import ROOT, digest, private_create, private_read
from rca_agent.phase1 import read_private_key

DURATION_HOLDOUT = Path("phase1-data/aiops2025-duration-v1")
DURATION_WINDOWS = {"three": 180, "five": 300, "ten": 600}
DURATION_CALIBRATION = 2
PRIOR = ((AIOPS_HOLDOUT, 0), (PREFIX_HOLDOUT, 180), (PREFIX_REPLICATION_HOLDOUT, 180))
SOURCES = (
    ("metrics.parquet", "time", 1),
    ("logs.parquet", "timestamp", 1),
    ("traces.parquet", "startTime", MICROSECOND),
)


class InsufficientDurationData(ValueError):
    pass


def case_root(holdout, arm, *, calibration=False):
    if arm not in DURATION_WINDOWS:
        raise ValueError("unrecognized reference duration")
    return holdout / (("calibration-" if calibration else "blind-") + arm)


def candidate_pool(root, inputs, truths, key):
    query = {row["uuid"]: row["Anomaly Description"] for row in inputs}
    labels = {
        r["uuid"]: r
        for r in truths
        if r["fault_type"] in FAULTS and r["instance_type"] == "service"
    }
    windows = {uid: query_window(query[uid]) for uid in labels}
    used, earlier = set(), []
    for prior, seconds in PRIOR:
        previous_root = root / prior
        private = previous_root / "private"
        previous_key = read_private_key(private / "selection.key")
        scored = private_read(private / "answers.json")
        calibration = private_read(private / "calibration-answers.json")
        if set(scored) & set(calibration) or len(scored) != 10 or len(calibration) != 2:
            raise ValueError("previous study has different provenance")
        identities = {
            "aiops2025-v1-" + case_alias(previous_key, "case", uid): uid for uid in windows
        }
        used.update(identities[cid] for cid in set(scored) | set(calibration))
        for cid in set(scored) | set(calibration):
            start, end = windows[identities[cid]]
            earlier.append((int(start.timestamp()) - seconds, int(end.timestamp())))
    maximum = max(DURATION_WINDOWS.values())
    pool, calibration = [], []
    for uid, (start, end) in windows.items():
        a, b = int(start.timestamp()), int(end.timestamp())
        day = start.astimezone(CST).date().isoformat()
        if (
            datetime.fromtimestamp(a - maximum, CST).date().isoformat() != day
            or end.astimezone(CST).date().isoformat() != day
        ):
            continue
        item = labels[uid]
        endpoints = (item["source"], item["destination"])
        if len(set(endpoints)) != 2 or not all(isinstance(x, str) and x for x in endpoints):
            raise ValueError("invalid network endpoints")
        case = {
            "id": "aiops2025-v1-" + case_alias(key, "case", uid),
            "day": day,
            "start": a,
            "end": b,
            "fault": item["fault_type"],
            "endpoints": endpoints,
        }
        if day == CALIBRATION_DAY:
            calibration.append(case)
        elif uid not in used and not any(a - maximum < hi and lo < b for lo, hi in earlier):
            pool.append(case)
    if len(calibration) != DURATION_CALIBRATION:
        raise ValueError("reference calibration inventory differs")
    if any(sum(case["fault"] == fault for case in pool) < 4 for fault in FAULTS):
        raise ValueError("insufficient independent windows for duration comparison")
    ordered = sorted(calibration + pool, key=lambda case: case["start"])
    if any(a["end"] > b["start"] - maximum for a, b in itertools.pairwise(ordered)):
        raise ValueError("duration cases share an observation window")
    return calibration, pool, len(used)


def validate_duration_pair(shorter, longest, seconds):
    if (shorter / "task.json").read_bytes() != (longest / "task.json").read_bytes():
        raise ValueError("duration changes blind identity or candidates")
    for file, column, scale in SOURCES:
        full = pq.read_table(longest / file)
        short = pq.read_table(shorter / file)
        lower = (OFFSET - seconds) * scale
        if not full.filter(pc.greater_equal(full[column], lower)).equals(short):
            raise ValueError("duration arms disagree on shared telemetry")
        if file == "metrics.parquet" and short.filter(pc.less(short[column], OFFSET)).num_rows < 2:
            raise InsufficientDurationData("not enough baseline metric samples")


def export_arms(stage, case, key, metrics, signals, *, windows=None):
    windows = DURATION_WINDOWS if windows is None else windows
    answers = []
    for arm, seconds in windows.items():
        start = case["start"] - seconds
        cropped = {
            kind: [
                [row for row in batch if row[0] >= start * (MICROSECOND if kind == "traces" else 1)]
                for batch in segments
            ]
            for kind, segments in signals.items()
        }
        answers.append(
            export_case(
                stage / arm,
                {**case, "start": start, "query_start": case["start"]},
                key,
                metrics,
                cropped,
            )
        )
    if any(answer != answers[0] for answer in answers):
        raise ValueError("duration changes endpoint aliases")
    for arm, seconds in windows.items():
        validate_duration_pair(stage / arm / case["id"], stage / "ten" / case["id"], seconds)
    return answers[0]


def prepare_duration(root):
    holdout = root / DURATION_HOLDOUT
    private = holdout / "private"
    if holdout.is_symlink() or private.is_symlink():
        raise ValueError("unsafe local duration storage")
    previous_sources = [root / prior / "private" / "upstream" for prior, _ in PRIOR]
    metadata = previous_sources[0]
    for name, sha in METADATA.items():
        path = metadata / name
        if path.is_symlink() or digest(path) != sha:
            raise ValueError("pinned AIOps2025 metadata differs")
    outputs = [holdout / "receipt.json", private / "answers.json"] + [
        case_root(holdout, arm, calibration=calibration)
        for calibration in (False, True)
        for arm in DURATION_WINDOWS
    ]
    if any(os.path.lexists(p) for p in outputs):
        raise ValueError("duration cohort already prepared")
    checks = {
        name: md5
        for md5, name in (
            s.split() for s in (metadata / "checksums.md5").read_text().splitlines() if s.strip()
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
    dev_ids = {r["id"] for r in dev}
    cases = dev + pool
    days = sorted({case["day"] for case in cases})
    maximum = max(DURATION_WINDOWS.values())
    with tempfile.TemporaryDirectory(prefix="duration-", dir=holdout) as temporary:
        staging = Path(temporary)
        pending = {}
        missing = 0
        for day in days:
            name = day + ".tar.gz"
            source = next(
                path
                for source in (private / "upstream", *previous_sources)
                if (path := source / name).is_file()
            )
            if source.is_symlink():
                raise ValueError("unsafe AIOps2025 archive")
            with source.open("rb") as stream:
                if hashlib.file_digest(stream, "md5").hexdigest() != checks[name]:
                    raise ValueError("AIOps2025 duration archive checksum differs")
            daily = [case for case in cases if case["day"] == day]
            metrics, signals = read_day(
                source, [{**case, "start": case["start"] - maximum} for case in daily]
            )
            for case in daily:
                cid = case["id"]
                data = signals.get(cid, {})
                if not all(
                    any(
                        row[0] >= case["start"] * (MICROSECOND if k == "traces" else 1)
                        for segment in data.get(k, ())
                        for row in segment
                    )
                    for k in ("logs", "traces")
                ):
                    if cid in dev_ids:
                        raise ValueError("calibration window lacks incident signals")
                    missing += 1
                    continue
                stage = staging / cid
                stage.mkdir(mode=0o700)
                for arm in DURATION_WINDOWS:
                    (stage / arm).mkdir(mode=0o700)
                try:
                    pending[cid] = export_arms(stage, case, key, metrics, data)
                except InsufficientDurationData:
                    if cid in dev_ids:
                        raise
                    missing += 1
        groups = {
            fault: sorted(
                cid
                for cid, answer in pending.items()
                if cid not in dev_ids and answer["fault"] == fault
            )
            for fault in FAULTS
        }
        width = min(5, *(len(group) for group in groups.values()))
        if width < 4:
            raise ValueError("insufficient paired windows after data availability checks")
        selected = {cid for group in groups.values() for cid in group[:width]}
        for calibration, ids in ((False, selected), (True, dev_ids)):
            for arm, seconds in DURATION_WINDOWS.items():
                dest = case_root(staging, arm, calibration=calibration)
                dest.mkdir(mode=0o700)
                for cid in sorted(ids):
                    (staging / cid / arm / cid).rename(dest / cid)
                validate_aiops_blind(dest, len(ids), prefix_seconds=seconds)
        answers = {cid: pending[cid] for cid in sorted(selected)}
        answer_path = staging / "answers.json"
        private_create(answer_path, answers)
        receipt = {
            "dataset": "AIOps2025",
            "dataset_revision": AIOPS_REVISION,
            "case_count": len(answers),
            "overlaps": 0,
            "excluded_prior_sources": excluded,
            "calibration_count": len(dev_ids),
            "excluded_missing_signals": missing,
            "windows": DURATION_WINDOWS,
            "archive_dates": days,
            "answers_sha256": digest(answer_path),
        }
        answer_path.rename(private / "answers.json")
        for calibration in (False, True):
            for arm in DURATION_WINDOWS:
                case_root(staging, arm, calibration=calibration).rename(
                    case_root(holdout, arm, calibration=calibration)
                )
        private_create(holdout / "receipt.json", receipt)
    return {"status": "DURATION_PREPARED", "cases": len(answers), "calibration": len(dev_ids)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare", action="store_true", required=True)
    parser.parse_args()
    try:
        print(json.dumps(prepare_duration(ROOT), sort_keys=True))
    except (OSError, ValueError, KeyError, TypeError, StopIteration) as error:
        print(json.dumps({"status": "DURATION_BLOCKED", "error_class": type(error).__name__}))
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
