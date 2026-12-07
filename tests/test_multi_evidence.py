import json
from dataclasses import asdict

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from rca_agent.docker_integration import validate_bundle
from rca_agent.graph import CaseContext
from rca_agent.ipc_protocol import IPCError
from rca_agent.multi_evidence import build_bundle, bundle_arguments, verify_hypotheses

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
