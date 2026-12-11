"""Paired offline spike comparison using the unchanged adaptive selector."""

import math
from collections import Counter
from statistics import median

import pyarrow.compute as pc
import pyarrow.parquet as pq

from rca_agent.aiops2025 import OFFSET
from rca_agent.aiops2025_adaptive import route
from rca_agent.graph import CaseContext
from rca_agent.multi_evidence import (
    MAX_CANDIDATES,
    METRICS_PER_SERVICE,
    _metric_signal,
    _select_metrics,
)


def latency_peak_score(times, values, existing):
    finite = [
        (time, value)
        for time, value in zip(times, values, strict=True)
        if type(value) in (float, int) and math.isfinite(value)
    ]
    before = [value for time, value in finite if time < OFFSET]
    after = [value for time, value in finite if time >= OFFSET]
    center = median(before)
    scale = max(
        1.4826 * median(abs(value - center) for value in before),
        abs(center) * 0.05,
        max(abs(value) for _, value in finite) * 0.01,
        1e-8,
    )
    return max(existing, (max(after) - center) / scale)


def _representatives(path, table, case_id):
    times = table["time"].to_pylist()
    if any(type(time) is not int for time in times) or times != sorted(set(times)):
        raise ValueError("Comparison requires ordered, unique integer times")
    if len(times) < 3 or not times[0] < OFFSET <= times[-1]:
        raise ValueError("Missing reference or official observations")
    columns = tuple(name for name in table.column_names if name != "time")
    services = tuple(sorted({name.split("_", 1)[0] for name in columns}))
    context = CaseContext(case_id, columns, services, times[0], times[-1] + 1)
    groups = _select_metrics(
        path, context, MAX_CANDIDATES, METRICS_PER_SERVICE, baseline_end=OFFSET
    )
    return [group[0] for group in groups]


def compare_case(three_path, ten_path, case_id):
    """Freeze duration with 3-minute reference metrics before scoring an alternative."""
    three = pq.read_table(three_path / "metrics.parquet")
    ten = pq.read_table(ten_path / "metrics.parquet")
    if not ten.filter(pc.greater_equal(ten["time"], OFFSET - 180)).equals(three):
        raise ValueError("Shared observations differ")
    if ten.num_rows == three.num_rows or pc.min(ten["time"]).as_py() < OFFSET - 600:
        raise ValueError("Invalid extended baseline")
    reps = _representatives(three_path, three, case_id)
    if len(reps) != MAX_CANDIDATES:
        raise ValueError("Incomplete routing shortlist")
    selected = route(three_path, reps)
    if selected != "ten":
        return {"duration": selected}

    reps = _representatives(ten_path, ten, case_id)
    if len(reps) != MAX_CANDIDATES:
        raise ValueError("Incomplete comparison shortlist")
    times = ten["time"].to_pylist()
    ranked = []
    for name in ten.column_names:
        if name == "time":
            continue
        values = ten[name].to_pylist()
        signal = _metric_signal(times, values, OFFSET, minimum_baseline=2)
        if signal is None:
            continue
        score, _ = signal
        if name.endswith("_latency-mean"):
            score = latency_peak_score(times, values, score)
        ranked.append((-score, name))
    spike = {}
    for _, name in sorted(ranked):
        service = name.split("_", 1)[0]
        spike.setdefault(service, name)
    return {
        "duration": selected,
        "reference": [row["candidate"] for row in reps],
        "spike": list(spike.values())[:MAX_CANDIDATES],
    }


def compare_hits(paired, answers):
    """Return count-based paired results, including a zero denominator."""
    if set(paired) != set(answers):
        raise ValueError("Candidate and answer inventories differ")
    counts = Counter(cases=0, reference_hits=0, spike_hits=0, gains=0, losses=0)
    for case, ranking in paired.items():
        if ranking["duration"] != "ten":
            raise ValueError("Comparison accepts 10-minute transitions only")
        truth = answers[case]
        old, new = (
            truth in {name.split("_", 1)[0] for name in ranking[method]}
            for method in ("reference", "spike")
        )
        counts.update(
            cases=1,
            reference_hits=old,
            spike_hits=new,
            gains=new and not old,
            losses=old and not new,
        )
    return dict(counts)
