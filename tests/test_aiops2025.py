from datetime import UTC, datetime

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from rca_agent.aiops2025 import (
    OFFSET,
    case_alias,
    query_window,
    score_localization,
    validate_aiops_blind,
    validate_prefix_pair,
)
from rca_agent.aiops2025_adaptive import route, select_eligible
from rca_agent.aiops2025_ingest import APM, export_case, log_category, select_signals
from rca_agent.graph import CaseContext
from rca_agent.local_pilot import digest, private_create
from rca_agent.multi_evidence import build_bundle
from rca_agent.telemetry import EvidenceRegistry, TelemetryTools


def test_adaptive_route_needs_both_observable_conditions(tmp_path):
    pq.write_table(
        pa.table(
            {
                "time": [OFFSET - 120, OFFSET - 60, OFFSET, OFFSET + 60],
                "inside_latency-mean": [1.0, 1.0, 1.0, 1.0],
                "outside_latency-mean": [1.0, 1.0, 5.0, 5.0],
            }
        ),
        tmp_path / "metrics.parquet",
    )
    rows = [
        {"service": service, "candidate": service + "_workload"}
        for service in ("inside", "api", "db")
    ]
    assert route(tmp_path, rows) == "ten"
    assert (
        route(tmp_path, [*rows[:2], {"service": "outside", "candidate": "outside_workload"}])
        == "three"
    )
    assert route(tmp_path, [*rows[:2], {"service": "db", "candidate": "db_error"}]) == "three"


def test_adaptive_selection_preserves_rule_when_no_case_triggers():
    rows = [
        {"id": str(i), "fault": "network delay", "start": i * 2000, "end": i * 2000 + 1000}
        for i in range(10)
    ]
    assert select_eligible(rows, {row["id"]: "three" for row in rows}) == {
        row["id"] for row in rows
    }


def test_blind_export_removes_original_identifiers_and_rejects_raw_logs(tmp_path):
    start = int(datetime(2025, 6, 6, tzinfo=UTC).timestamp())
    cid = "aiops2025-v1-" + "a" * 32
    case = {
        "id": cid,
        "start": start,
        "end": start + 600,
        "fault": "network loss",
        "endpoints": ("frontend", "backend"),
    }
    key = bytes(32)
    metrics = {
        service: [
            {
                "time": datetime.fromtimestamp(tick, UTC).isoformat(),
                **dict.fromkeys(APM.values(), 1),
            }
            for tick in range(start, start + 600, 60)
        ]
        for service in ("frontend", "backend", "cache")
    }
    metrics["aux"] = metrics["frontend"][:2]
    log = tmp_path / "log.parquet"
    pq.write_table(
        pa.table(
            {
                "@timestamp": [datetime.fromtimestamp(start + 1, UTC).isoformat()] * 2,
                "k8_pod": ["frontend-example", "aux-example"],
                "message": ["ERROR sample token never to be emitted", "auxiliary observation"],
            }
        ),
        log,
    )
    signals = {
        "logs": [select_signals(pq.ParquetFile(log), case, "logs")],
        "traces": [
            [
                (start * 1_000_000, start * 1000, 50, "original/route?secret", "frontend"),
                (start * 1_000_000, start * 1000, 50, "auxiliary", "aux"),
            ]
        ],
    }
    blind = tmp_path / "blind"
    blind.mkdir()
    answer = export_case(blind, case, key, metrics, signals)
    validate_aiops_blind(blind, 1)
    expected = "s" + case_alias(key, cid + "-service", "frontend", size=16)
    assert answer["endpoints"][0] == expected
    logs = pq.read_table(blind / cid / "logs.parquet").to_pylist()
    assert logs == [{"timestamp": 1_000_001, "container_name": expected, "message": "error event"}]
    trace = pq.read_table(blind / cid / "traces.parquet").to_pylist()[0]
    assert trace["startTime"] == 1_000_000_000_000 and "original" not in trace["operationName"]
    assert "frontend" not in (blind / cid / "task.json").read_text()
    assert "network loss" not in (blind / cid / "task.json").read_text()
    pq.write_table(
        pa.Table.from_pylist([{**logs[0], "message": "private"}]), blind / cid / "logs.parquet"
    )
    with pytest.raises(ValueError, match="unapproved text"):
        validate_aiops_blind(blind, 1)


def test_query_window_needs_explicit_utc_and_discards_text():
    start, end = query_window("Private query from 2025-06-06T04:06:00Z to 2025-06-06T04:16:00Z")
    assert (end - start).total_seconds() == 600
    with pytest.raises(ValueError, match="UTC window"):
        query_window("2025-06-06T04:06:00 to 2025-06-06T04:16:00")
    assert log_category("warning password secret") == "warning event"


def test_scoring_waits_for_seal_and_counts_either_endpoint(tmp_path):
    cid = "aiops2025-v1-" + "a" * 32
    source, destination = "s" + "b" * 16, "s" + "c" * 16
    case = tmp_path / "blind" / cid
    case.mkdir(parents=True)
    task = case / "task.json"
    private_create(
        task,
        {
            "case_id": cid,
            "candidates": [destination + "_error"],
            "evidence": [{"id": "base", "content": "synthetic"}],
        },
    )
    plan = {"cases": [{"case_id": cid, "files": {"task.json": digest(task)}}]}
    with pytest.raises(ValueError, match="not sealed"):
        score_localization(tmp_path, tmp_path, plan, {"status": "STOPPED"})
    (tmp_path / "private").mkdir(mode=0o700)
    answers = tmp_path / "private" / "answers.json"
    private_create(answers, {cid: {"fault": "network loss", "endpoints": [source, destination]}})
    receipt = tmp_path / "receipt.json"
    private_create(receipt, {"answers_sha256": digest(answers)})
    plan["holdout_receipt"] = digest(receipt)
    path = tmp_path / "artifacts.json"
    private_create(
        path,
        {
            "failure": "",
            "history": [
                {"observation": {"source": name, "case_id": cid, "evidence_id": name}}
                for name in ("metrics", "logs", "traces")
            ],
            "result": {
                "case_id": cid,
                "tool_calls": [],
                "ranking": [
                    {
                        "candidate": destination + "_error",
                        "explanation": "observed error",
                        "evidence_ids": ["metrics"],
                    }
                ],
            },
        },
    )
    records = {
        "status": "COMPLETE",
        "outcomes": [
            {
                "case_id": cid,
                "status": "LIVE_COMPLETED",
                "artifact": path.name,
                "artifact_digest": digest(path),
            }
        ],
    }
    score = score_localization(tmp_path, tmp_path, plan, records)
    assert score["summary"]["service"] == {"AC@1": 1.0, "AC@3": 1.0}
    assert score["cases"][0]["endpoint_hits_at_3"] == 1


def test_three_minute_reference_keeps_the_query_window_and_anchors(tmp_path):
    start = int(datetime(2025, 6, 6, tzinfo=UTC).timestamp())
    cid = "aiops2025-v1-" + "a" * 32
    query = {
        "id": cid,
        "start": start,
        "end": start + 600,
        "fault": "network delay",
        "endpoints": ("frontend", "backend"),
    }
    metrics = {
        name: [
            {
                "time": datetime.fromtimestamp(t, UTC).isoformat(),
                **dict.fromkeys(APM.values(), 1 if t < start else 9),
            }
            for t in range(start - 180, start + 600, 60)
        ]
        for name in ("frontend", "backend", "cache")
    }
    logs = [
        (start - 1, "frontend-abc", "warning event"),
        (start, "frontend-abc", "application event"),
    ]
    traces = [[(start * 1_000_000, start * 1000, 30, "check", "frontend")]]
    zero, three = tmp_path / "zero", tmp_path / "three"
    for path in (zero, three):
        path.mkdir()
    original = export_case(zero, query, bytes(32), metrics, {"logs": [logs[1:]], "traces": traces})
    earlier = {**query, "start": start - 180, "query_start": start}
    assert (
        export_case(three, earlier, bytes(32), metrics, {"logs": [logs], "traces": traces})
        == original
    )
    validate_prefix_pair(zero / cid, three / cid)
    validate_aiops_blind(three, 1, prefix_seconds=180)
    tools = TelemetryTools(three, cid, EvidenceRegistry(cid))
    ctx = CaseContext.from_tools(tools)
    bundle = build_bundle(tools.case, ctx, 5, expanded=True, baseline_end=OFFSET)
    assert all(row["anchor"] >= OFFSET and row["baseline_value"] == 1 for row in bundle["metrics"])
    assert all(row.get("message") != "warning event" for row in bundle["logs"])
    with pytest.raises(ValueError, match="reference end"):
        build_bundle(tools.case, ctx, 5, expanded=True, baseline_end=OFFSET - 180)


def test_prefix_replication_preserves_arm_settings_and_uses_disjoint_dates(tmp_path):
    from rca_agent.aiops2025 import CALIBRATION_DAY, HOLDOUT_DAYS
    from rca_agent.evaluation import blind_source
    from rca_agent.paired_evaluation import (
        PREFIX_COMPARISON,
        PREFIX_REPLICATION,
        PREFIX_STUDIES,
        case_variant,
        profile_for,
    )

    before, newer = PREFIX_COMPARISON, PREFIX_REPLICATION
    earlier_dates = set(HOLDOUT_DAYS) | set(PREFIX_STUDIES[before]) | {CALIBRATION_DAY}
    assert earlier_dates.isdisjoint(PREFIX_STUDIES[newer])
    case = {
        "case_id": "case",
        "files": {"task.json": "zero"},
        "prefixed_files": {"task.json": "three"},
    }
    assert before.arms == newer.arms == ("zero", "three")
    assert all(
        case_variant(case, arm, before) == case_variant(case, arm, newer) for arm in newer.arms
    )
    from rca_agent.local_pilot import ROOT

    assert profile_for(ROOT, before) == profile_for(ROOT, newer)
    assert blind_source(tmp_path, newer.scope) == tmp_path / newer.holdout / "blind"
    assert (
        blind_source(tmp_path, newer.scope + "-extended")
        == tmp_path / newer.holdout / "blind-prefixed"
    )


def test_duration_arms_rotate_and_keep_budget_and_boundary(tmp_path):
    from decimal import Decimal

    from rca_agent.evaluation import blind_source
    from rca_agent.local_pilot import ROOT
    from rca_agent.paired_evaluation import (
        DURATION_COMPARISON,
        case_variant,
        live_scope,
        profile_for,
        variants,
    )

    comparison = DURATION_COMPARISON
    assert [variants(i, comparison)[0] for i in range(1, 4)] == list(comparison.arms)
    profile, _ = profile_for(ROOT, comparison)
    assert profile.case_budget.max_cost_usd * len(comparison.arms) <= Decimal("0.05")
    case = {
        "case_id": "case",
        "duration_files": {arm: {"task.json": arm} for arm in comparison.arms},
    }
    for arm in comparison.arms:
        variant = case_variant(case, arm, comparison)
        assert variant["baseline_end"] == OFFSET and variant["reference_claims"] == "bound"
        assert variant["files"] == case["duration_files"][arm]
        assert (
            blind_source(tmp_path, live_scope(comparison, arm))
            == tmp_path / comparison.holdout / f"blind-{arm}"
        )
