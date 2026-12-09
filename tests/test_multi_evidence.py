import json
from dataclasses import asdict

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from rca_agent.docker_integration import validate_bundle
from rca_agent.graph import CaseContext
from rca_agent.ipc_protocol import IPCError
from rca_agent.multi_evidence import (
    GUARDED_TAIL_SELECTION,
    OPERATION_SELECTION,
    TAIL_SELECTION,
    bound_claim_options,
    build_bundle,
    bundle_arguments,
    verify_hypotheses,
)

pytest_plugins = ("test_telemetry",)


def build_fixture(tools):
    task_path = tools.case / "task.json"
    task = json.loads(task_path.read_text())
    candidates = ["api_cpu", "api_mem", "db_cpu", "worker_latency", "idle_cpu"]
    task["candidates"] = candidates
    task_path.write_text(json.dumps(task))
    pq.write_table(
        pa.table(
            {
                "time": list(range(100, 125)),
                "api_cpu": [10.0] * 5 + [90.0] * 20,
                "api_mem": [10.0] * 5 + [85.0] * 20,
                "db_cpu": [10.0] * 5 + [2.0] * 20,
                "worker_latency": [20.0] * 5 + [30.0] * 20,
                "idle_cpu": [10.0] * 25,
            }
        ),
        tools.case / "metrics.parquet",
    )
    pq.write_table(
        pa.table(
            {
                "timestamp": [99, 104, 106, 120],
                "container_name": ["api", "api", "db", "idle"],
                "message": ["outside", "baseline", "aligned", "different service"],
            }
        ),
        tools.case / "logs.parquet",
    )
    pq.write_table(
        pa.table(
            {
                "startTime": [98_000_000, 104_900_000, 110_000_000],
                "serviceName": ["api", "api", "db"],
                "duration": [1, 20, 30],
            }
        ),
        tools.case / "traces.parquet",
    )
    return CaseContext(
        tools.task.case_id, tuple(candidates), ("api", "db", "worker", "idle"), 100, 125
    )


def test_selects_distinct_services_and_preserves_signal_absence(tools):
    ctx = build_fixture(tools)
    bundle = build_bundle(tools.case, ctx, 5)
    rows = {row["candidate"]: row for row in bundle["metrics"]}
    assert set(rows) == {"api_cpu", "db_cpu", "worker_latency"}
    assert rows["db_cpu"]["observed_value"] == 2.0
    assert rows["db_cpu"]["baseline_value"] == 10.0
    logs = {row["service"]: row for row in bundle["logs"]}
    assert logs["api"]["timestamp"] == 104
    assert logs["worker"]["available"] is False
    traces = {row["service"]: row for row in bundle["traces"]}
    assert traces["api"]["startTime"] == 104_900_000
    assert traces["worker"]["available"] is False


def test_host_rejects_changed_records_and_cross_candidate_claims(tools):
    ctx = build_fixture(tools)
    bundle = build_bundle(tools.case, ctx, 5)
    args = bundle_arguments(ctx, 5)
    observations = []
    for source, records in bundle.items():
        evidence = tools.record_bundle(source, args, records)
        observations.append(
            {
                "source": source,
                "case_id": ctx.case_id,
                "arguments": args,
                "records": records,
                "truncated": True,
                "evidence_id": evidence.evidence_id,
                "call_id": evidence.call_id,
            }
        )
    payload = {"phase": "hypothesize", "observations": observations}
    validate_bundle({"payload": payload}, asdict(ctx), 5, bundle)
    first = bundle["metrics"][0]
    eid = observations[0]["evidence_id"]
    hypothesis = {
        "candidate": first["candidate"],
        "evidence_ids": [eid],
        "claims": [
            {
                "evidence_id": eid,
                "record_index": 0,
                "field": "observed_value",
                "value": first["observed_value"],
            }
        ],
    }
    verify_hypotheses([hypothesis], observations)
    hypothesis["candidate"] = bundle["metrics"][1]["candidate"]
    with pytest.raises(ValueError, match="outside candidate"):
        verify_hypotheses([hypothesis], observations)
    observations[0]["records"] = [dict(row) for row in bundle["metrics"]]
    observations[0]["records"][0]["observed_value"] += 1
    with pytest.raises(IPCError, match="observations changed"):
        validate_bundle({"payload": payload}, asdict(ctx), 5, bundle)


def test_expansion_preserves_services_and_binds_alternative_claim(tools):
    ctx = build_fixture(tools)
    narrow = build_bundle(tools.case, ctx, 5)
    bundle = build_bundle(tools.case, ctx, 5, expanded=True)
    assert [r["candidate"] for r in narrow["metrics"]] == [
        r["candidate"] for r in bundle["metrics"]
    ]
    index, row = next((i, r) for i, r in enumerate(bundle["metrics"]) if r["service"] == "api")
    assert row["alternative_1_candidate"] == "api_mem"
    assert row["alternative_1_observed_value"] == 85.0
    assert bundle["logs"][index]["alternative_1_timestamp"] == 104
    args = bundle_arguments(ctx, 5, expanded=True)
    observations = []
    for source, records in bundle.items():
        e = tools.record_bundle(source, args, records)
        observations.append(
            {
                "source": source,
                "case_id": ctx.case_id,
                "arguments": args,
                "records": records,
                "truncated": True,
                "evidence_id": e.evidence_id,
                "call_id": e.call_id,
            }
        )
    validate_bundle(
        {"payload": {"phase": "hypothesize", "observations": observations}},
        asdict(ctx),
        5,
        bundle,
        expanded=True,
    )
    eid = observations[0]["evidence_id"]
    claim = {
        "evidence_id": eid,
        "record_index": index,
        "field": "alternative_1_observed_value",
        "value": 85.0,
    }
    hypothesis = {"candidate": "api_mem", "evidence_ids": [eid], "claims": [claim]}
    verify_hypotheses([hypothesis], observations)
    claim["field"] = "observed_value"
    with pytest.raises(ValueError, match="outside candidate"):
        verify_hypotheses([hypothesis], observations)


@pytest.mark.parametrize("signal", ["trace", "metrics", "outside", "no_error"])
def test_network_challenger_requires_in_scope_delay_or_corroborated_error(tools, signal):
    ctx = build_fixture(tools)
    path = tools.case / "metrics.parquet"
    metrics = pq.read_table(path)
    metrics = metrics.append_column("idle_latency-90", pa.array([100] * 5 + [120] * 20))
    if signal in {"metrics", "no_error"}:
        index = metrics.schema.get_field_index("idle_latency-90")
        metrics = metrics.set_column(index, "idle_latency-90", pa.array([100] * 5 + [135] * 20))
        metrics = metrics.append_column(
            "idle_error", pa.array([0.1] * 5 + [0.11 if signal == "metrics" else 0.1] * 20)
        )
    pq.write_table(metrics, path)
    ctx = CaseContext(ctx.case_id, tuple(metrics.column_names[1:]), ctx.services, 100, 125)
    if signal in {"trace", "outside"}:
        after = 110 if signal == "trace" else 125
        pq.write_table(
            pa.table(
                {
                    "startTime": [101_000_000] * 20 + [after * 1_000_000] * 20,
                    "serviceName": ["idle"] * 40,
                    "duration": [100] * 20 + [300] * 20,
                }
            ),
            tools.case / "traces.parquet",
        )
    current = build_bundle(tools.case, ctx, 5, expanded=True)
    enhanced = build_bundle(tools.case, ctx, 5, expanded=True, network_selection=True)
    assert all(current[key][:2] == enhanced[key][:2] for key in current)
    assert all(len(rows) == 3 for rows in enhanced.values())
    if signal in {"outside", "no_error"}:
        assert enhanced == current
        return
    assert enhanced["metrics"][-1]["candidate"] == "idle_latency-90"
    args = bundle_arguments(ctx, 5, expanded=True, references="bound")
    observations = []
    for source, records in enhanced.items():
        item = tools.record_bundle(source, args, records)
        observations.append(
            {
                "source": source,
                "case_id": ctx.case_id,
                "arguments": args,
                "records": records,
                "truncated": True,
                "evidence_id": item.evidence_id,
                "call_id": item.call_id,
            }
        )
    options = bound_claim_options(observations)
    assert any(claim["candidate"] == "idle_latency-90" for claim in options.values())
    request = {"payload": {"phase": "hypothesize", "observations": observations}}
    validate_bundle(request, asdict(ctx), 5, enhanced, expanded=True, references="bound")
    with pytest.raises(IPCError, match="observations changed"):
        validate_bundle(request, asdict(ctx), 5, current, expanded=True, references="bound")


def test_tail_selection_surfaces_rare_delays_with_sufficient_spans(tools):
    ctx = build_fixture(tools)
    trace = tools.case / "traces.parquet"
    for samples in (100, 300):
        pq.write_table(
            pa.table(
                {
                    "startTime": [101_000_000] * samples + [110_000_000] * samples,
                    "serviceName": ["idle"] * (samples * 2),
                    "duration": [100] * (samples * 2 - 12) + [1_000] * 12,
                }
            ),
            trace,
        )
        current = build_bundle(tools.case, ctx, 5, expanded=True)
        result = build_bundle(tools.case, ctx, 5, expanded=True, network_selection=TAIL_SELECTION)
        assert all(current[k][:2] == result[k][:2] for k in current)
        assert (result["metrics"][-1]["service"] == "idle") is (samples == 300)
        if samples == 300:
            assert (
                build_bundle(tools.case, ctx, 5, expanded=True, network_selection=True) == current
            )


@pytest.mark.parametrize("incumbent_samples", [75, 300])
def test_tail_guard_keeps_candidate_with_stronger_sustained_delay(tools, incumbent_samples):
    ctx = build_fixture(tools)
    samples = 300
    period = [101_000_000] * samples + [110_000_000] * samples
    incumbent_period = [101_000_000] * incumbent_samples + [110_000_000] * incumbent_samples
    pq.write_table(
        pa.table(
            {
                "startTime": incumbent_period + period,
                "serviceName": ["worker"] * (incumbent_samples * 2) + ["idle"] * (samples * 2),
                "duration": [100] * incumbent_samples
                + [350] * incumbent_samples
                + [100] * 588
                + [1_000] * 12,
            }
        ),
        tools.case / "traces.parquet",
    )
    current = build_bundle(tools.case, ctx, 5, expanded=True)
    assert current["metrics"][-1]["service"] == "worker"
    tail = build_bundle(tools.case, ctx, 5, expanded=True, network_selection=TAIL_SELECTION)
    assert tail["metrics"][-1]["service"] == "idle"
    assert (
        build_bundle(tools.case, ctx, 5, expanded=True, network_selection=GUARDED_TAIL_SELECTION)
        == current
    )


def test_operation_selection_separates_operation_mix_from_within_operation_delay(tools):
    ctx = build_fixture(tools)
    period = [101_000_000] * 50 + [110_000_000] * 50
    pq.write_table(
        pa.table(
            {
                "startTime": period * 3,
                "serviceName": ["idle"] * 300,
                "operationName": ["slow"] * 200 + ["affected"] * 100,
                "duration": [1_000] * 200 + [100] * 50 + [300] * 50,
            }
        ),
        tools.case / "traces.parquet",
    )
    current = build_bundle(tools.case, ctx, 5, expanded=True)
    assert build_bundle(tools.case, ctx, 5, expanded=True, network_selection=True) == current
    changed = build_bundle(tools.case, ctx, 5, expanded=True, network_selection=OPERATION_SELECTION)
    assert all(current[source][:2] == changed[source][:2] for source in current)
    assert changed["metrics"][-1]["service"] == "idle"
