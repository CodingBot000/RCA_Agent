import json
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from rca_agent import evaluation as ev
from rca_agent import evaluation_scoring
from rca_agent.docker_integration import validate_evaluation_artifact
from rca_agent.ipc_protocol import IPCError

pytest_plugins = ("test_telemetry",)


def test_service_selection_skips_missing_trace(tools):
    task = tools.case / "task.json"
    data = json.loads(task.read_text())
    data["candidates"] = ["db_cpu", "api_cpu"]
    task.write_text(json.dumps(data))
    pq.write_table(
        pa.table({"time": [100, 101, 102], "api_cpu": [1.0, 2.0, 3.0], "db_cpu": [0, 1, 2]}),
        tools.case / "metrics.parquet",
    )
    case = ev.plan_case(tools.case.parent, tools.case)
    assert case["indicator"] == "api_cpu" and len(case["files"]) == 4
    assert json.loads(task.read_text())["candidates"] == ["db_cpu", "api_cpu"]


def test_case_claim_is_exclusive_and_enforces_batch_limit(tmp_path):
    profile, _ = ev.runtime_profile(ev.ROOT)
    case = {"case_id": "case"}
    directory, claim = ev.case_claim(tmp_path, 20, case, profile)
    assert claim["reserved_total_usd"] == "1.00"
    assert ev.private_read(directory / "attempt.json") == claim
    with pytest.raises(FileExistsError):
        ev.case_claim(tmp_path, 20, case, profile)
    with pytest.raises(ValueError, match="total budget"):
        ev.case_claim(tmp_path, 21, case, profile)


def test_artifact_cannot_add_a_different_model_rank():
    payload = {"context": {"case_id": "case"}, "observations": [{"records": [{"cpu": 1}]}]}
    rank = {"candidate": "api_cpu", "explanation": "observed", "evidence_ids": ["id"]}
    exchange = ({"payload": payload}, {"content": json.dumps({"hypotheses": [rank]})})
    artifact = {
        "result": {"case_id": "case", "ranking": [rank]},
        "history": [{"observation": payload["observations"][0]}],
    }
    validate_evaluation_artifact(artifact, exchange)
    artifact["result"]["ranking"] = [{**rank, "candidate": "db_cpu"}]
    with pytest.raises(IPCError, match="differs"):
        validate_evaluation_artifact(artifact, exchange)


def test_scorer_does_not_open_inputs_before_terminal_record(tmp_path, monkeypatch):
    monkeypatch.setattr(
        evaluation_scoring, "scoring_inputs", lambda *_: pytest.fail("opened scoring input")
    )
    with pytest.raises(FileNotFoundError):
        evaluation_scoring.score_batch(tmp_path, tmp_path, tmp_path, {}, {})


def test_settlement_stops_on_uncertain_usage(tmp_path, monkeypatch):
    profile, _ = ev.runtime_profile(ev.ROOT)
    case_dir, claim = ev.case_claim(tmp_path, 1, {"case_id": "case"}, profile)
    monkeypatch.setattr(ev, "journal_rows", lambda *_: [{"state": "MANUAL_REVIEW", "usage": None}])
    with pytest.raises(ValueError, match="usage unresolved"):
        ev.settle_case(tmp_path, case_dir, claim, profile, {"active": "mock"}, {})


def test_batch_stops_and_cannot_be_run_twice(tmp_path, monkeypatch):
    profile, settings = ev.runtime_profile(ev.ROOT)
    sample = {
        "cases": [{"case_id": str(i)} for i in range(ev.COUNT)],
        "case_cost_usd": str(ev.CASE_COST),
        "total_cost_usd": str(ev.TOTAL_COST),
    }
    snapshot = {"active": "mock"}
    batch = {**sample, "retained_journals": ["older"], "docker": snapshot}
    ev.private_create(tmp_path / "plan.json", batch)
    ev.private_create(ev.mock_receipt(tmp_path, sample), {"cases_passed": ev.COUNT})
    monkeypatch.setattr(ev, "describe", lambda *_: sample)
    monkeypatch.setattr(ev, "runtime_profile", lambda *_: (profile, settings))
    monkeypatch.setattr(ev, "check_environment", lambda *_: None)
    monkeypatch.setattr(ev, "verify_scorer", lambda *_: None)
    monkeypatch.setattr(ev, "scoring_inputs", lambda *_: None)
    monkeypatch.setattr(ev, "resource", SimpleNamespace(RLIMIT_CORE=0, setrlimit=lambda *_: None))
    monkeypatch.setattr(ev, "docker_snapshot", lambda *_: snapshot)
    calls = []

    def call(*args):
        assert ev.private_read(tmp_path / "case-01/attempt.json")["case_id"] == "0"
        calls.append(1)
        raise TimeoutError

    monkeypatch.setattr(ev, "execute_case", call)
    result = ev.run_live(tmp_path, tmp_path, batch)
    assert result["status"] == "STOPPED" and result["confirmed_model_calls"] == 0
    assert ev.private_read(tmp_path / "stop.json")["ordinal"] == 1
    with pytest.raises(FileExistsError):
        ev.run_live(tmp_path, tmp_path, batch)
    assert calls == [1]
