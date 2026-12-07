"""Bounded comparison of candidate metrics using only one case's blind files."""

import math
from statistics import median

import pyarrow.dataset as ds
import pyarrow.parquet as pq

MAX_CANDIDATES = 3
SIGNALS = ("metrics", "logs", "traces")


def _metric_signal(times, values, boundary):
    points = [
        (t, v)
        for t, v in zip(times, values, strict=True)
        if type(t) is int and type(v) in (int, float) and math.isfinite(v)
    ]
    before = [v for t, v in points if t < boundary]
    after = [(t, v) for t, v in points if t >= boundary]
    if not before or not after:
        return None
    baseline = median(before)
    deviations = [abs(v - baseline) for v in before]
    scale = max(
        median(deviations) * 1.4826,
        abs(baseline) * 0.05,
        max(abs(v) for _, v in points) * 0.01,
        1e-8,
    )
    if not math.isfinite(scale):
        return None
    distances = sorted(abs(v - baseline) / scale for _, v in after)
    score = distances[(9 * (len(distances) - 1)) // 10]
    time, value = max(after, key=lambda point: (abs(point[1] - baseline), -point[0]))
    if not math.isfinite(score):
        return None
    return (score, {"anchor": time, "baseline_value": baseline, "observed_value": value})


def _select_metrics(case, context, limit):
    path = case / "metrics.parquet"
    if path.is_symlink():
        raise ValueError("unsafe metrics input")
    source = pq.ParquetFile(path)
    indicators = [
        name for name in context.candidates if name in source.schema.names and "_" in name
    ]
    table = source.read(columns=["time", *indicators])
    times = table["time"].to_pylist()
    # The first fifth is a uniform, label-independent reference window.
    boundary = context.start + max(1, (context.end - context.start) // 5)
    scores = []
    for name in indicators:
        signal = _metric_signal(times, table[name].to_pylist(), boundary)
        if signal is not None:
            score, evidence = signal
            scores.append((-score, name, evidence))
    chosen = {}
    for _, name, evidence in sorted(scores):
        service = name.split("_", 1)[0]
        if service not in chosen:
            chosen[service] = {"candidate": name, "service": service, **evidence}
        if len(chosen) == limit:
            break
    return list(chosen.values())


def _nearest_signal(case, context, metrics, source):
    logs = source == "logs"
    time, field, scale = (
        ("timestamp", "container_name", 1) if logs else ("startTime", "serviceName", 1_000_000)
    )
    path = case / f"{source}.parquet"
    if path.is_symlink():
        raise ValueError("unsafe aligned signal input")
    nearest = {}
    targets = {row["service"]: row["anchor"] for row in metrics}
    if path.is_file():
        dataset = ds.dataset(path, format="parquet")
        extra = ("message",) if logs else ("operationName", "duration", "statusCode")
        columns = [time, field, *[name for name in extra if name in dataset.schema.names]]
        filters = (
            (ds.field(time) >= context.start * scale)
            & (ds.field(time) < context.end * scale)
            & ds.field(field).isin(list(targets))
        )
        scanner = dataset.scanner(columns=columns, filter=filters, batch_size=2048)
        for batch in scanner.to_batches():
            for row in batch.to_pylist():
                service = row.pop(field)
                key = (abs(row[time] - targets[service] * scale), row[time])
                if service not in nearest or key < nearest[service][0]:
                    nearest[service] = key, row
    results = []
    for metric in metrics:
        service = metric["service"]
        row = {
            "candidate": metric["candidate"],
            "service": service,
            "available": service in nearest,
        }
        if service in nearest:
            _, values = nearest[service]
            for key, value in values.items():
                if isinstance(value, str):
                    row[key] = value[:240]
                    if len(value) > 240:
                        row[f"{key}_truncated"] = True
                else:
                    row[key] = (
                        None if isinstance(value, float) and not math.isfinite(value) else value
                    )
        results.append(row)
    return results


def build_bundle(case, context, max_records):
    limit = min(max_records, MAX_CANDIDATES)
    metrics = _select_metrics(case, context, limit)
    if not metrics:
        raise ValueError("no candidate metric can be compared")
    return {
        "metrics": metrics,
        **{
            source: _nearest_signal(case, context, metrics, source) for source in ("logs", "traces")
        },
    }


def bundle_arguments(context, max_records):
    return {"start": context.start, "end": context.end, "limit": max_records, "multi_review": True}


def is_bundle(observations):
    return any(obs["arguments"].get("multi_review") is True for obs in observations)


def verify_hypotheses(hypotheses, observations):
    by_id = {item["evidence_id"]: item for item in observations}
    candidates = [item["candidate"] for item in hypotheses]
    if len(candidates) > MAX_CANDIDATES or len(candidates) != len(set(candidates)):
        raise ValueError("invalid candidate count")
    for hypothesis in hypotheses:
        metric_claim = False
        claimed = set()
        for claim in hypothesis["claims"]:
            eid = claim["evidence_id"]
            observation = by_id.get(eid)
            if observation is None or not 0 <= claim["record_index"] < len(observation["records"]):
                raise ValueError("claim outside selected observations")
            record = observation["records"][claim["record_index"]]
            if record["candidate"] != hypothesis["candidate"] or record.get("available") is False:
                raise ValueError("claim outside candidate evidence")
            claimed.add(eid)
            if observation["source"] == "metrics" and claim["field"] in {
                "observed_value",
                "baseline_value",
            }:
                metric_claim = True
        if not metric_claim or claimed != set(hypothesis["evidence_ids"]):
            raise ValueError("candidate requires its own metric evidence")
