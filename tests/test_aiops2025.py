from datetime import UTC, datetime

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from rca_agent.aiops2025 import case_alias, query_window, score_localization, validate_aiops_blind
from rca_agent.aiops2025_ingest import APM, export_case, log_category, select_signals
from rca_agent.local_pilot import digest, private_create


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
    log = tmp_path / "log.parquet"
    pq.write_table(
        pa.table(
            {
                "@timestamp": [datetime.fromtimestamp(start + 1, UTC).isoformat()],
                "k8_pod": ["frontend-example"],
                "message": ["ERROR sample token never to be emitted"],
            }
        ),
        log,
    )
    signals = {
        "logs": [select_signals(pq.ParquetFile(log), case, "logs")],
        "traces": [[(start * 1_000_000, start * 1000, 50, "original/route?secret", "frontend")]],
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
