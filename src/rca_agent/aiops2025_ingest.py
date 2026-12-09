"""Minimize AIOps2025 telemetry before it leaves evaluator-owned storage."""

import hashlib
import json
import math
import os
import re
import secrets
import tarfile
import tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import PurePosixPath

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from rca_agent.aiops2025 import (
    AIOPS_COUNT,
    AIOPS_REVISION,
    CST,
    FAULTS,
    HOLDOUT_DAYS,
    METADATA,
    OFFSET,
    PREFIX_DAYS,
    PREFIX_REPLICATION_DAYS,
    PREFIX_SECONDS,
    case_alias,
    select_cases,
    validate_aiops_blind,
    validate_prefix_pair,
)
from rca_agent.local_pilot import digest, private_create
from rca_agent.phase1 import read_private_key

MICROSECOND = 1_000_000
ARCHIVE_MEMBER_LIMIT = 128 * 1024**2
APM = {"latency-mean": "rrt", "workload": "request", "error": "error_ratio"}
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
APM_FILE = re.compile(r"service_([a-z0-9-]+)_\d{4}-\d{2}-\d{2}\.parquet")
HOUR = re.compile(r"(20\d{2}-\d{2}-\d{2})_(\d{2})-00-00\.parquet$")
ERROR = re.compile(r"\b(?:error|fatal|exception|timeout|failed)\b", re.IGNORECASE)
WARNING = re.compile(r"\bwarn(?:ing)?\b", re.IGNORECASE)


def unix_time(value):
    dt = datetime.fromisoformat(value)
    if dt.utcoffset() is None:
        raise ValueError("telemetry timestamp has no timezone")
    return dt.timestamp()


def log_category(message):
    if isinstance(message, str) and ERROR.search(message):
        return "error event"
    if isinstance(message, str) and WARNING.search(message):
        return "warning event"
    return "application event"


def hourly_cases(path, cases):
    match = HOUR.search(path.name)
    if not match:
        return []
    hour = int(
        datetime.fromisoformat(f"{match[1]}T{match[2]}:00:00").replace(tzinfo=CST).timestamp()
    )
    return [case for case in cases if case["start"] < hour + 3600 and hour < case["end"]]


def matching_service(name, services):
    if not isinstance(name, str):
        return None
    if name in services:
        return name
    return next(
        (s for s in sorted(services, key=lambda s: (-len(s), s)) if name.startswith(s + "-")), None
    )


def member_parquet(tar, member):
    if not member.isfile() or not 0 < member.size <= ARCHIVE_MEMBER_LIMIT:
        raise ValueError("unsafe AIOps2025 archive member")
    with tar.extractfile(member) as stream:
        return pq.ParquetFile(pa.BufferReader(stream.read()))


def read_day(archive, cases):
    day = cases[0]["day"]
    if any(case["day"] != day for case in cases):
        raise ValueError("mixed AIOps2025 archive dates")
    metrics = {}
    raw_signals = defaultdict(dict)
    # One streaming pass over the checksummed archive. Never extract archive paths.
    with tarfile.open(archive, "r|gz") as stream:
        selected = set()
        for member in stream:
            path = PurePosixPath(member.name)
            if not path.parts or path.parts[0] != day or ".." in path.parts:
                continue
            matched = APM_FILE.fullmatch(path.name)
            kind = None
            if matched and path.parts[1:-1] == ("metric-parquet", "apm", "service"):
                kind = "metrics"
            elif path.parts[1:-1] == ("log-parquet",) and path.name.startswith(
                "log_filebeat-server_"
            ):
                kind = "logs"
            elif path.parts[1:-1] == ("trace-parquet",) and path.name.startswith(
                "trace_jaeger-span_"
            ):
                kind = "traces"
            if kind is None:
                continue
            within = hourly_cases(path, cases) if kind != "metrics" else None
            if within == []:
                continue
            if member.name in selected:
                raise ValueError("duplicate AIOps2025 archive member")
            selected.add(member.name)
            data = member_parquet(stream, member)
            if kind == "metrics":
                service = matched[1]
                table = data.read(columns=["object_id", "time", *APM.values()])
                if set(table["object_id"].to_pylist()) != {service} or service in metrics:
                    raise ValueError("APM service identity differs")
                metrics[service] = table.to_pylist()
            else:
                for case in within:
                    raw_signals[case["id"]].setdefault(kind, []).append(
                        select_signals(data, case, kind)
                    )
    return metrics, raw_signals


def select_signals(parquet, case, kind):
    if kind == "traces":
        columns = ("startTime", "startTimeMillis", "duration", "operationName", "process")
        table = parquet.read(columns=columns)
        mask = pc.and_(
            pc.greater_equal(table["startTime"], case["start"] * MICROSECOND),
            pc.less(table["startTime"], case["end"] * MICROSECOND),
        )
        table = table.filter(mask)
        return list(
            zip(
                table["startTime"].to_pylist(),
                table["startTimeMillis"].to_pylist(),
                table["duration"].to_pylist(),
                table["operationName"].to_pylist(),
                pc.struct_field(table["process"], "serviceName").to_pylist(),
                strict=True,
            )
        )
    start = datetime.fromtimestamp(case["start"]).astimezone(CST)
    from datetime import UTC

    low = start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    high = datetime.fromtimestamp(case["end"], UTC).strftime("%Y-%m-%dT%H:%M:%S")
    table = parquet.read(columns=["@timestamp", "k8_pod", "message"])
    mask = pc.and_(pc.greater_equal(table["@timestamp"], low), pc.less(table["@timestamp"], high))
    result = []
    for row in table.filter(mask).to_pylist():
        second = int(unix_time(row["@timestamp"]))
        if case["start"] <= second < case["end"]:
            result.append((second, row["k8_pod"], log_category(row["message"])))
    return result


def export_case(destination, case, key, metrics, signals):
    aliases = {
        name: "s" + case_alias(key, case["id"] + "-service", name, size=16)
        for name in metrics
        if NAME.fullmatch(name)
    }
    if len(set(aliases.values())) != len(aliases):
        raise ValueError("AIOps2025 service alias collision")
    values = {}
    for service, alias in aliases.items():
        for canonical, raw in APM.items():
            column = {}
            for row in metrics[service]:
                second = int(unix_time(row["time"]))
                number = row[raw]
                if (
                    case["start"] <= second < case["end"]
                    and type(number) in (int, float)
                    and math.isfinite(number)
                    and number >= 0
                ):
                    if second in column:
                        raise ValueError("ambiguous APM time point")
                    column[second] = float(number)
            if sum(t >= case.get("query_start", case["start"]) for t in column) >= 5:
                values[alias + "_" + canonical] = column
    approved = {name.split("_", 1)[0] for name in values}
    if len(approved) < 3:
        raise ValueError("insufficient eligible APM services")
    # A signal for a service with no eligible metric would expose an unapproved identifier.
    aliases = {service: alias for service, alias in aliases.items() if alias in approved}
    ticks = sorted({second for column in values.values() for second in column})
    if len(ticks) < 8:
        raise ValueError("insufficient APM time points")
    shift = OFFSET - case.get("query_start", case["start"])

    def rel(second):
        return second + shift

    logs = set()
    for batch in signals.get("logs", []):
        for second, pod, category in batch:
            service = matching_service(pod, aliases)
            if service:
                logs.add((rel(second), aliases[service], category))
    traces = []
    for batch in signals.get("traces", []):
        for start, millis, duration, operation, service in batch:
            if type(millis) is not int or abs(start // 1000 - millis) > 1:
                raise ValueError("trace timestamp unit differs")
            identifier = aliases.get(service)
            if (
                identifier
                and type(duration) is int
                and duration > 0
                and isinstance(operation, str)
                and operation
            ):
                traces.append(
                    (
                        start + shift * MICROSECOND,
                        identifier,
                        duration,
                        "o" + case_alias(key, case["id"] + "-operation", operation, size=16),
                    )
                )
    if not logs or not traces:
        raise ValueError("missing approved AIOps2025 signals")
    task = {
        "case_id": case["id"],
        "candidates": sorted(values),
        "evidence": [{"id": "blind-task", "content": "three approved telemetry signals"}],
    }
    target = destination / case["id"]
    target.mkdir(mode=0o700)
    pq.write_table(
        pa.table(
            {
                "time": [rel(tick) for tick in ticks],
                **{
                    name: [column.get(tick) for tick in ticks]
                    for name, column in sorted(values.items())
                },
            }
        ),
        target / "metrics.parquet",
    )
    for signal, names, rows in (
        ("logs", ("timestamp", "container_name", "message"), sorted(logs)),
        ("traces", ("startTime", "serviceName", "duration", "operationName"), sorted(traces)),
    ):
        columns = dict(zip(names, zip(*rows, strict=True), strict=True))
        pq.write_table(pa.table(columns), target / f"{signal}.parquet")
    (target / "inject_time.txt").write_text(str(OFFSET))
    private_create(target / "task.json", task)
    return {
        "fault": case["fault"],
        "endpoints": [
            "s" + case_alias(key, case["id"] + "-service", endpoint, size=16)
            for endpoint in case["endpoints"]
        ],
    }


def prepare_aiops(root, *, prefix=False, replication=False):
    if replication and not prefix:
        raise ValueError("replication requires a prefix comparison")
    study_days = PREFIX_REPLICATION_DAYS if replication else PREFIX_DAYS if prefix else HOLDOUT_DAYS
    private = root / "private"
    if root.is_symlink() or private.is_symlink():
        raise ValueError("unsafe AIOps2025 storage")
    upstream = private / "upstream"
    for name, expected in METADATA.items():
        path = upstream / name
        if path.is_symlink() or digest(path) != expected:
            raise ValueError("pinned AIOps2025 metadata differs")
    if any(
        os.path.lexists(p)
        for p in (
            root / "receipt.json",
            root / "blind",
            root / "calibration",
            private / "answers.json",
        )
    ):
        raise ValueError("AIOps2025 dataset already prepared")
    checks = {
        name: checksum
        for checksum, name in (
            line.split()
            for line in (upstream / "checksums.md5").read_text().splitlines()
            if line.strip()
        )
    }
    key_path = private / "selection.key"
    if not os.path.lexists(key_path):
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(secrets.token_bytes(32))
    key = read_private_key(key_path)
    inputs = json.loads((upstream / "input.json").read_text())
    labels = [json.loads(row) for row in (upstream / "groundtruth.jsonl").read_text().splitlines()]
    calibration, holdout = select_cases(inputs, labels, key, holdout_days=study_days)
    calibration_ids = {row["id"] for row in calibration}
    days = sorted({row["day"] for row in calibration + holdout})
    with tempfile.TemporaryDirectory(prefix="aiops2025-", dir=root) as temporary:
        from pathlib import Path

        stage = Path(temporary)
        published = (
            ("blind", "calibration", "blind-prefixed", "calibration-prefixed")
            if prefix
            else ("blind", "calibration")
        )
        temporary_dirs = ("eligible", "eligible-prefixed") if prefix else ("eligible",)
        for name in (*published, *temporary_dirs):
            (stage / name).mkdir(mode=0o700)
        answers = {}
        calibration_answers = {}
        missing_signals = 0
        for day in days:
            cases = [row for row in calibration + holdout if row["day"] == day]
            name = day + ".tar.gz"
            path = upstream / name
            if path.is_symlink():
                raise ValueError("unsafe AIOps2025 archive")
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "md5").hexdigest() != checks[name]:
                    raise ValueError("AIOps2025 archive checksum differs")
            query_cases = {
                case["id"]: {
                    **case,
                    "start": case["start"] - PREFIX_SECONDS,
                    "query_start": case["start"],
                }
                if prefix
                else case
                for case in cases
            }
            kept = [
                q
                for q in query_cases.values()
                if datetime.fromtimestamp(q["start"], CST).date().isoformat() == day
            ]
            if not kept:
                missing_signals += len(cases)
                continue
            metrics, observed = read_day(path, kept)
            for case in cases:
                is_calibration = case["id"] in calibration_ids
                data = observed.get(case["id"], {})
                current = {
                    k: [
                        [
                            row
                            for row in batch
                            if row[0] >= case["start"] * (MICROSECOND if k == "traces" else 1)
                        ]
                        for batch in rows
                    ]
                    for k, rows in data.items()
                }
                if not is_calibration and (
                    not any(current.get("logs", ())) or not any(current.get("traces", ()))
                ):
                    missing_signals += 1
                    continue
                destination = stage / ("calibration" if is_calibration else "eligible")
                labels = calibration_answers if is_calibration else answers
                labels[case["id"]] = export_case(destination, case, key, metrics, current)
                if prefix:
                    prefix_dest = stage / (destination.name + "-prefixed")
                    if (
                        export_case(prefix_dest, query_cases[case["id"]], key, metrics, data)
                        != labels[case["id"]]
                    ):
                        raise ValueError("prefix changes answer alias")
                    validate_prefix_pair(destination / case["id"], prefix_dest / case["id"])
        selected = {}
        for fault in FAULTS:
            ordered = sorted(
                case_id for case_id, label in answers.items() if label["fault"] == fault
            )
            if len(ordered) < AIOPS_COUNT // len(FAULTS):
                raise ValueError("insufficient holdout windows with all signals")
            for case_id in ordered[: AIOPS_COUNT // len(FAULTS)]:
                (stage / "eligible" / case_id).rename(stage / "blind" / case_id)
                if prefix:
                    (stage / "eligible-prefixed" / case_id).rename(
                        stage / "blind-prefixed" / case_id
                    )
                selected[case_id] = answers[case_id]
        answers = selected
        validate_aiops_blind(stage / "blind", AIOPS_COUNT)
        validate_aiops_blind(stage / "calibration", len(calibration))
        if prefix:
            validate_aiops_blind(
                stage / "blind-prefixed", AIOPS_COUNT, prefix_seconds=PREFIX_SECONDS
            )
            validate_aiops_blind(
                stage / "calibration-prefixed", len(calibration), prefix_seconds=PREFIX_SECONDS
            )
        private_create(stage / "answers.json", answers)
        private_create(stage / "calibration-answers.json", calibration_answers)
        receipt = {
            "dataset": "AIOps2025",
            "dataset_revision": AIOPS_REVISION,
            "case_count": AIOPS_COUNT,
            "overlaps": 0,
            "excluded_prior_sources": 0,
            "calibration_count": len(calibration),
            "excluded_missing_signals": missing_signals,
            **(
                {"prefix_seconds": PREFIX_SECONDS, "archive_dates": list(study_days)}
                if prefix
                else {}
            ),
            "answers_sha256": digest(stage / "answers.json"),
        }
        (stage / "answers.json").rename(private / "answers.json")
        (stage / "calibration-answers.json").rename(private / "calibration-answers.json")
        for name in published:
            (stage / name).rename(root / name)
        private_create(root / "receipt.json", receipt)
    return {"status": "AIOPS2025_PREPARED", "cases": AIOPS_COUNT, "calibration": len(calibration)}
