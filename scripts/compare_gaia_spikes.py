"""Classify all TVDiag GAIA cases, then score sealed nonoverlapping 10-minute cases."""

import argparse
import csv
import secrets
import tempfile
from array import array
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import accumulate
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from rca_agent.aiops2025 import OFFSET, case_alias
from rca_agent.local_pilot import digest, private_create, private_read
from rca_agent.offline_spike import compare_case, compare_hits


@dataclass
class Series:
    times: array
    requests: array
    duration: array
    errors: array

    @classmethod
    def read(cls, path):
        table = pq.read_table(path)
        return cls(
            array("q", table["time"].to_pylist()),
            *(
                array("q", accumulate(table[name].to_pylist(), initial=0))
                for name in ("requests", "duration_us", "errors")
            ),
        )

    def binned(self, start):
        edges = [bisect_left(self.times, start + offset) for offset in range(-600, 601, 60)]
        # TVDiag truncates event timestamps to seconds and uses a strict lower bound
        # for the post-fault view. The start second belongs to neither scope.
        if edges[10] < len(self.times) and self.times[edges[10]] == start:
            post = edges[10] + 1
        else:
            post = edges[10]
        starts = [*edges[:10], post, *edges[11:-1]]
        requests, delay, error = [], [], []
        for left, right in zip(starts, edges[1:], strict=True):
            count = self.requests[right] - self.requests[left]
            requests.append(count if count else None)
            delay.append((self.duration[right] - self.duration[left]) / count if count else None)
            error.append((self.errors[right] - self.errors[left]) / count if count else None)
        return requests, delay, error


def load_cases(label_file):
    events = defaultdict(set)
    with label_file.open(newline="") as stream:
        for row in csv.DictReader(stream):
            start = int(datetime.fromisoformat(row["st_time"]).replace(tzinfo=UTC).timestamp())
            events[start].add(row["instance"])
    return events


def normalize(series, start, case_id, key):
    data = {}
    aliases = {}
    for service, telemetry in series.items():
        counts, delay, error = telemetry.binned(start)
        if (
            sum(v is not None for v in counts[7:10]) < 2
            or sum(v is not None for v in counts[10:]) < 5
        ):
            continue
        alias = "s" + case_alias(key, case_id + "-service", service, size=16)
        aliases[service] = alias
        for kind, values in zip(
            ("workload", "latency-mean", "error"), (counts, delay, error), strict=True
        ):
            data[alias + "_" + kind] = pa.array(values, type=pa.float64())
    if len(aliases) < 4:
        return {}, None
    observed = {
        i
        for values in data.values()
        for i, item in enumerate(values.to_pylist())
        if item is not None
    }
    if len(observed) != 20:
        return {}, None
    return aliases, pa.table(
        {
            "time": list(range(OFFSET - 600, OFFSET + 600, 60)),
            **dict(sorted(data.items())),
        }
    )


def classify(series_dir, labels, workdir):
    series = {path.stem: Series.read(path) for path in sorted(series_dir.glob("*.parquet"))}
    if len(series) != 10:
        raise ValueError("Ten named GAIA services are required")
    cases = load_cases(labels)
    counts = Counter(publisher_rows=sum(len(values) for values in cases.values()))
    key = secrets.token_bytes(32)
    with (workdir / "selection.key").open("xb") as stream:
        stream.write(key)
    paired = {}
    answers = {}
    windows = {}
    with tempfile.TemporaryDirectory(prefix="gaia-scored-", dir=workdir) as temporary:
        first = Path(temporary) / "three"
        last = Path(temporary) / "ten"
        first.mkdir()
        last.mkdir()
        for start, labels_at_time in sorted(cases.items()):
            if len(labels_at_time) != 1:
                counts["ambiguous_label"] += len(labels_at_time)
                continue
            (service,) = labels_at_time
            if service not in series:
                counts["unknown_label_service"] += 1
                continue
            cid = case_alias(key, "gaia-tvdiag-case", str(start))
            aliases, ten = normalize(series, start, cid, key)
            if ten is None or service not in aliases:
                counts["inadequate_metric_coverage"] += 1
                continue
            pq.write_table(
                ten.filter(pc.greater_equal(ten["time"], OFFSET - 180)), first / "metrics.parquet"
            )
            pq.write_table(ten, last / "metrics.parquet")
            pair = compare_case(first, last, cid)
            counts[pair["duration"]] += 1
            if pair["duration"] == "ten":
                paired[cid] = pair
                answers[cid] = aliases[service]
                windows[cid] = (start - 600, start + 600)
    # All routes are classified first. Make the scored transition windows disjoint
    # by earliest finishing time, a choice that never inspects either ranking.
    disjoint = {}
    end = None
    for cid, (start, finish) in sorted(windows.items(), key=lambda x: x[1][1]):
        if end is not None and start < end:
            counts["transition_overlap_excluded"] += 1
            continue
        disjoint[cid] = paired[cid]
        end = finish
    frozen_answers = {cid: answers[cid] for cid in disjoint}
    private_create(workdir / "predictions.json", disjoint)
    private_create(workdir / "answers.json", frozen_answers)
    private_create(
        workdir / "seal.json",
        {
            "counts": dict(counts),
            "predictions_sha256": digest(workdir / "predictions.json"),
            "answers_sha256": digest(workdir / "answers.json"),
        },
    )
    return dict(counts)


def score(workdir):
    seal = private_read(workdir / "seal.json")
    predictions = workdir / "predictions.json"
    answers = workdir / "answers.json"
    if (
        digest(predictions) != seal["predictions_sha256"]
        or digest(answers) != seal["answers_sha256"]
    ):
        raise ValueError("Offline classification seal differs")
    value = compare_hits(private_read(predictions), private_read(answers))
    private_create(workdir / "comparison.json", {"screen": seal["counts"], "comparison": value})
    return value


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    stages = cli.add_subparsers(dest="mode", required=True)
    freeze = stages.add_parser("classify")
    freeze.add_argument("series", type=Path)
    freeze.add_argument("labels", type=Path)
    freeze.add_argument("output", type=Path)
    read = stages.add_parser("score")
    read.add_argument("output", type=Path)
    args = cli.parse_args()
    if args.mode == "classify":
        args.output.mkdir(mode=0o700)
        print(classify(args.series, args.labels, args.output), flush=True)
    else:
        print(score(args.output), flush=True)


if __name__ == "__main__":
    main()
