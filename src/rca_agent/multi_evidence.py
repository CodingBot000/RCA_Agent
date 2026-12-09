"""Bounded comparison of candidate metrics using only one case's blind files."""

import hashlib
import math
import re
from collections import Counter, defaultdict
from statistics import median

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.parquet as pq

MAX_CANDIDATES = 3
SIGNALS = ("metrics", "logs", "traces")
METRICS_PER_SERVICE = 3
MIN_LATENCY_RATIO = 1.3
TAIL_SELECTION = "p99"
GUARDED_TAIL_SELECTION = "p99-guarded"
TAIL_SELECTIONS = (TAIL_SELECTION, GUARDED_TAIL_SELECTION)
OPERATION_SELECTION = "operation-p90"
NETWORK_SELECTIONS = (*TAIL_SELECTIONS, OPERATION_SELECTION)
MAX_OPERATION_GROUPS = 4096


class EvidenceViolation(ValueError):
    def __init__(self, reason, message):
        self.reason = reason
        super().__init__(message)


def _metric_signal(times, values, boundary, *, minimum_baseline=1):
    points = [
        (t, v)
        for t, v in zip(times, values, strict=True)
        if type(t) is int and type(v) in (int, float) and math.isfinite(v)
    ]
    before = [v for t, v in points if t < boundary]
    after = [(t, v) for t, v in points if t >= boundary]
    if len(before) < minimum_baseline or not after:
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


def _percentile_90(values):
    ordered = sorted(values)
    return ordered[(9 * (len(ordered) - 1)) // 10]


def _network_metric_change(times, values, context, boundary):
    before, after = [], []
    for timestamp, value in zip(times, values, strict=True):
        if (
            type(timestamp) is int
            and context.start <= timestamp < context.end
            and type(value) in (int, float)
            and math.isfinite(value)
            and value >= 0
        ):
            (before if timestamp < boundary else after).append(value)
    if len(before) < 5 or len(after) < 5:
        return 0, 0
    return _percentile_90(before), _percentile_90(after)


def _trace_latency_signals(case, context, boundary, services, *, tail=False, by_operation=False):
    path = case / "traces.parquet"
    if path.is_symlink():
        raise ValueError("unsafe traces input")
    if not path.is_file():
        return {}
    dataset = ds.dataset(path, format="parquet")
    fields = ["serviceName", "startTime", "duration"]
    if by_operation:
        fields.append("operationName")
    if not set(fields) <= set(dataset.schema.names):
        return {}
    if not pa.types.is_integer(dataset.schema.field("duration").type):
        return {}
    scale = 1_000_000
    step = math.log(1.1)
    duration = ds.field("duration")
    time = ds.field("startTime")
    scanner = dataset.scanner(
        columns=fields,
        filter=(
            (time >= context.start * scale)
            & (time < context.end * scale)
            & (duration > 0)
            & ds.field("serviceName").isin(sorted(services))
        ),
        batch_size=8192,
    )
    counts = defaultdict(Counter)
    groups_seen = set()
    # Aggregate duration into fixed 10% buckets so storage is independent of span count.
    for batch in scanner.to_batches():
        columns = {
            "service": batch["serviceName"],
            "after": pc.greater_equal(batch["startTime"], boundary * scale),
            "bucket": pc.cast(pc.floor(pc.divide(pc.ln(batch["duration"]), step)), pa.int16()),
        }
        keys = ["service", "after", "bucket"]
        if by_operation:
            columns["operation"] = batch["operationName"]
            keys.append("operation")
        grouped = pa.table(columns).group_by(keys).aggregate([("bucket", "count")])
        for item in grouped.to_pylist():
            operation = item.get("operation")
            if by_operation and not operation:
                continue
            key = (item["service"], operation)
            if by_operation:
                groups_seen.add(key)
                if len(groups_seen) > MAX_OPERATION_GROUPS:
                    return {}
            counts[key, item["after"]][item["bucket"]] += item["bucket_count"]

    def tail_bucket(histogram, percentile):
        total = sum(histogram.values())
        minimum = 50 if by_operation else (200 if percentile == 99 else 20)
        if total < minimum:
            return None
        index = (percentile * (total - 1)) // 100
        for bucket, count in sorted(histogram.items()):
            if index < count:
                return bucket
            index -= count
        raise ValueError("invalid trace histogram")

    signals = {}
    pairs = groups_seen if by_operation else ((service, None) for service in services)
    for service, operation in pairs:
        key = (service, operation)
        earlier, later = counts[key, False], counts[key, True]
        p90_before, p90_after = tail_bucket(earlier, 90), tail_bucket(later, 90)
        if p90_before is None or p90_after is None:
            continue
        p90 = 1.1 ** (p90_after - p90_before)
        ratio, score = p90, p90
        if tail:
            before, after = tail_bucket(earlier, 99), tail_bucket(later, 99)
            ratio, score = (
                (None, None)
                if before is None or after is None
                else (1.1 ** (after - before), 1.1**after - 1.1**before)
            )
        if not by_operation or p90 > signals.get(service, (0, 0, 0))[2]:
            signals[service] = ratio, score, p90
    return signals


def _network_shortlist(
    case,
    context,
    boundary,
    groups,
    chosen,
    times,
    table,
    *,
    tail=False,
    guard=False,
    by_operation=False,
):
    if len(chosen) < 2 or len(groups) <= len(chosen):
        return chosen
    trace = _trace_latency_signals(
        case, context, boundary, groups, tail=tail, by_operation=by_operation
    )
    signals = []
    for service in groups:
        error = service + "_error"
        latency = service + "_latency-90"
        corroborated = False
        if not by_operation and error in table.column_names:
            before, after = _network_metric_change(
                times, table[error].to_pylist(), context, boundary
            )
            corroborated = after > before
        trace_signal = trace.get(service)
        ratio, score, _ = trace_signal or (None, None, None)
        if ratio is not None and ratio >= MIN_LATENCY_RATIO:
            signals.append((0, -score * (1.25 if corroborated else 1), service))
        elif ratio is None and corroborated and latency in table.column_names:
            before, after = _network_metric_change(
                times, table[latency].to_pylist(), context, boundary
            )
            if before > 0 and after / before >= MIN_LATENCY_RATIO:
                signals.append((1, -(after / before), service))
    if not signals:
        return chosen
    _, _, service = min(signals)
    if service in chosen:
        return chosen
    if guard:
        current = trace.get(next(reversed(chosen)))
        challenger = trace.get(service)
        if (
            current
            and current[2] >= MIN_LATENCY_RATIO
            and (challenger is None or current[2] > challenger[2])
        ):
            return chosen
    # Only extend the weakest slot, then prefer evidence for the observed network shift.
    group = sorted(
        groups[service],
        key=lambda row: not row["candidate"].endswith(("_latency-90", "_error")),
    )
    return {**dict(list(chosen.items())[:-1]), service: group}


def _select_metrics(case, context, limit, width, *, network_selection=False, baseline_end=None):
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
    if baseline_end is not None and (
        type(baseline_end) is not int or not context.start < baseline_end < context.end
    ):
        raise ValueError("reference end outside authorized case window")
    boundary = (
        baseline_end
        if baseline_end is not None
        else context.start + max(1, (context.end - context.start) // 5)
    )
    # Case contexts can be narrower than the underlying file.
    in_scope = [
        i
        for i, time in enumerate(times)
        if type(time) is int and context.start <= time < context.end
    ]
    scoped_times = [times[i] for i in in_scope]
    scores = []
    for name in indicators:
        values = table[name].to_pylist()
        signal = _metric_signal(
            scoped_times,
            [values[i] for i in in_scope],
            boundary,
            minimum_baseline=2 if baseline_end is not None else 1,
        )
        if signal is not None:
            score, evidence = signal
            scores.append((-score, name, evidence))
    ranked = {}
    max_width = None if network_selection else width
    for _, name, evidence in sorted(scores):
        service = name.split("_", 1)[0]
        group = ranked.setdefault(service, [])
        if max_width is None or len(group) < max_width:
            group.append({"candidate": name, "service": service, **evidence})
    chosen = {name: group[:width] for name, group in list(ranked.items())[:limit]}
    if network_selection:
        chosen = _network_shortlist(
            case,
            context,
            boundary,
            ranked,
            chosen,
            times,
            table,
            tail=network_selection in TAIL_SELECTIONS,
            guard=network_selection == GUARDED_TAIL_SELECTION,
            by_operation=network_selection == OPERATION_SELECTION,
        )
    return list(chosen.values())


def _nearest_signal(case, context, metrics, source, *, after=None):
    logs = source == "logs"
    time, field, scale = (
        ("timestamp", "container_name", 1) if logs else ("startTime", "serviceName", 1_000_000)
    )
    path = case / f"{source}.parquet"
    if path.is_symlink():
        raise ValueError("unsafe aligned signal input")
    nearest = {}
    targets = {}
    for row in metrics:
        targets.setdefault(row["service"], []).append((row["candidate"], row["anchor"]))
    if path.is_file():
        dataset = ds.dataset(path, format="parquet")
        extra = ("message",) if logs else ("operationName", "duration", "statusCode")
        columns = [time, field, *[name for name in extra if name in dataset.schema.names]]
        filters = (
            (ds.field(time) >= (after if after is not None else context.start) * scale)
            & (ds.field(time) < context.end * scale)
            & ds.field(field).isin(list(targets))
        )
        scanner = dataset.scanner(columns=columns, filter=filters, batch_size=2048)
        for batch in scanner.to_batches():
            for row in batch.to_pylist():
                service = row.pop(field)
                for candidate, anchor in targets[service]:
                    key = (abs(row[time] - anchor * scale), row[time])
                    if candidate not in nearest or key < nearest[candidate][0]:
                        nearest[candidate] = key, row
    results = []
    for metric in metrics:
        service = metric["service"]
        candidate = metric["candidate"]
        row = {
            "candidate": candidate,
            "service": service,
            "available": candidate in nearest,
        }
        if candidate in nearest:
            _, values = nearest[candidate]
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


def _group_rows(groups, rows):
    by_candidate = {row["candidate"]: row for row in rows}
    records = []
    for group in groups:
        primary, *alternatives = [by_candidate[row["candidate"]] for row in group]
        record = dict(primary)
        for index, alternative in enumerate(alternatives, 1):
            record.update(
                {
                    f"alternative_{index}_{key}": value
                    for key, value in alternative.items()
                    if key != "service"
                }
            )
        records.append(record)
    return records


def build_bundle(
    case, context, max_records, *, expanded=False, network_selection=False, baseline_end=None
):
    limit = min(max_records, MAX_CANDIDATES)
    if type(network_selection) is not bool and network_selection not in NETWORK_SELECTIONS:
        raise ValueError("invalid service candidate selection")
    if network_selection and not expanded:
        raise ValueError("network selection requires expanded metrics")
    width = METRICS_PER_SERVICE if expanded else 1
    groups = _select_metrics(
        case, context, limit, width, network_selection=network_selection, baseline_end=baseline_end
    )
    groups = [group[:width] for group in groups]
    if not groups:
        raise ValueError("no candidate metric can be compared")
    metrics = [row for group in groups for row in group]
    return {
        "metrics": _group_rows(groups, metrics),
        **{
            source: _group_rows(
                groups, _nearest_signal(case, context, metrics, source, after=baseline_end)
            )
            for source in ("logs", "traces")
        },
    }


def bundle_arguments(context, max_records, *, expanded=False, references=False):
    args = {"start": context.start, "end": context.end, "limit": max_records, "multi_review": True}
    if expanded:
        args["expanded_metrics"] = True
    if references:
        args["reference_claims"] = references
    return args


def is_bundle(observations):
    return any(obs["arguments"].get("multi_review") is True for obs in observations)


def is_expanded(observations):
    return any(obs.get("arguments", {}).get("expanded_metrics") is True for obs in observations)


def uses_claim_references(observations):
    return uses_bound_claims(observations) or any(
        obs.get("arguments", {}).get("reference_claims") is True for obs in observations
    )


def uses_bound_claims(observations):
    return any(obs.get("arguments", {}).get("reference_claims") == "bound" for obs in observations)


def claim_field(record, field):
    """Resolve the candidate bound to a primitive field in its service row."""
    match = re.match(r"^(alternative_[12]_)", field)
    prefix = match[1] if match else ""
    return record.get(prefix + "candidate"), record.get(prefix + "available"), field[len(prefix) :]


def bound_claim_options(observations):
    """Derive request-local IDs for the numeric cells eligible for citation."""
    metrics = [item for item in observations if item["source"] == "metrics"]
    if len(metrics) != 1 or not 1 <= len(metrics[0]["records"]) <= MAX_CANDIDATES:
        raise EvidenceViolation("evidence_reference_invalid", "invalid metrics for bound claims")
    item = metrics[0]
    options = {}
    for index, row in enumerate(item["records"]):
        for prefix in ("", "alternative_1_", "alternative_2_"):
            candidate = row.get(prefix + "candidate")
            if not isinstance(candidate, str) or not candidate:
                continue
            for field in (prefix + "observed_value", prefix + "baseline_value"):
                value = row.get(field)
                if type(value) not in (int, float) or not math.isfinite(value):
                    continue
                ref = f"{item['case_id']}\0{item['evidence_id']}\0{index}\0{field}\0{candidate}"
                alias = "m" + hashlib.sha256(ref.encode()).hexdigest()[:16]
                if alias in options:
                    raise EvidenceViolation("evidence_reference_invalid", "ambiguous claim ID")
                options[alias] = {"candidate": candidate, "record_index": index, "field": field}
    if not options:
        raise EvidenceViolation("evidence_reference_invalid", "no numeric bound claims")
    return options


def verify_hypotheses(hypotheses, observations):
    by_id = {item["evidence_id"]: item for item in observations}
    candidates = [item["candidate"] for item in hypotheses]
    if len(candidates) > MAX_CANDIDATES or len(candidates) != len(set(candidates)):
        raise EvidenceViolation("evidence_rank_invalid", "invalid candidate count")
    if is_expanded(observations) and len({c.split("_", 1)[0] for c in candidates}) != len(
        candidates
    ):
        raise EvidenceViolation("evidence_rank_invalid", "duplicate service rank")
    for hypothesis in hypotheses:
        metric_claim = False
        claimed = set()
        for claim in hypothesis["claims"]:
            eid = claim["evidence_id"]
            observation = by_id.get(eid)
            if observation is None or not 0 <= claim["record_index"] < len(observation["records"]):
                raise EvidenceViolation("evidence_reference_invalid", "claim outside observations")
            record = observation["records"][claim["record_index"]]
            candidate, available, field = claim_field(record, claim["field"])
            if candidate != hypothesis["candidate"] or available is False:
                raise EvidenceViolation("evidence_candidate_mismatch", "claim outside candidate")
            claimed.add(eid)
            if observation["source"] == "metrics" and field in {
                "observed_value",
                "baseline_value",
            }:
                metric_claim = True
        if not metric_claim or claimed != set(hypothesis["evidence_ids"]):
            raise EvidenceViolation("evidence_claim_missing", "candidate needs a metric claim")


def hydrate_references(hypotheses, observations, context):
    """Build exact internal claims from the observations carried by this request."""
    by_id = {item["evidence_id"]: item for item in observations}
    if len(by_id) != len(observations) or any(
        item["case_id"] != context["case_id"] for item in observations
    ):
        raise EvidenceViolation("evidence_reference_invalid", "invalid request evidence")
    by_source = {item["source"]: item for item in observations}
    if len(by_source) != len(observations):
        raise EvidenceViolation("evidence_reference_invalid", "invalid request sources")
    hydrated = []
    for hypothesis in hypotheses:
        if hypothesis["candidate"] not in context["candidates"]:
            raise EvidenceViolation("evidence_candidate_mismatch", "candidate outside case")
        claims = []
        for ref in hypothesis["claims"]:
            source, index, field = ref["evidence_id"], ref["record_index"], ref["field"]
            item = by_source.get(source)
            if item is None:
                raise EvidenceViolation("evidence_reference_invalid", "invalid evidence alias")
            if not 0 <= index < len(item["records"]):
                raise EvidenceViolation("evidence_row_invalid", "invalid record reference")
            row = item["records"][index]
            if field not in row:
                raise EvidenceViolation("evidence_field_invalid", "invalid field reference")
            value = row[field]
            if type(value) not in (int, float) or (
                type(value) is float and not math.isfinite(value)
            ):
                raise EvidenceViolation("evidence_field_invalid", "invalid metric value")
            claims.append(
                {
                    "evidence_id": item["evidence_id"],
                    "record_index": index,
                    "field": field,
                    "value": value,
                }
            )
        hydrated.append(
            {
                **hypothesis,
                "claims": claims,
                "evidence_ids": list(dict.fromkeys(claim["evidence_id"] for claim in claims)),
            }
        )
    verify_hypotheses(hydrated, observations)
    return hydrated
