import json
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from rca_agent import evaluation as ev
from rca_agent import evaluation_scoring
from rca_agent.contracts import RCAInput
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


def test_broker_rejection_with_confirmed_journal_can_be_reconciled(tmp_path, monkeypatch):
    profile, _ = ev.runtime_profile(ev.ROOT)
    case_dir, claim = ev.case_claim(tmp_path, 1, {"case_id": "case"}, profile)
    ev.private_create(
        case_dir / "failure.json",
        {
            "type": "broker_failure",
            "failure": {"channel_failure": "worker_result", "ledger_failure": "usage_unavailable"},
        },
    )
    rows = [
        {
            "state": "COMPLETED",
            "model": profile.model,
            "response_id": "resp_test",
            "input_count": 2000,
            "max_output": 1000,
            "usage": json.dumps(
                {
                    "input_tokens": 2000,
                    "output_tokens": 1000,
                    "cost_usd": "0.00175000",
                }
            ),
        }
    ]
    monkeypatch.setattr(ev, "journal_rows", lambda *_: rows)
    result = ev.settle_case(
        tmp_path,
        case_dir,
        claim,
        profile,
        {"active": "local"},
        {"status": "ANALYSIS_FAILED", "usage_status": "UNAVAILABLE"},
    )
    assert result["failure"] == "worker_result_rejected"
    assert result["confirmed_output_tokens"] == 1000
    rows[0]["state"] = "MANUAL_REVIEW"
    with pytest.raises(ValueError, match="usage unresolved"):
        ev.settle_case(
            tmp_path, case_dir, claim, profile, {"active": "local"}, {"status": "ANALYSIS_FAILED"}
        )


def test_continuation_calls_only_unattempted_cases(tmp_path, monkeypatch):
    profile, settings = ev.runtime_profile(ev.ROOT)
    case = [{"case_id": str(i)} for i in range(2)]
    plan = {"cases": case, "docker": {"active": "mock"}}
    initial = [
        {
            "case_id": "0",
            "status": "ANALYSIS_FAILED",
            "failure": "worker_result_rejected",
            "confirmed_input_tokens": 10,
            "confirmed_output_tokens": 20,
            "confirmed_token_cost_upper_usd": "0.00002",
        }
    ]
    segment = tmp_path / "continuation"
    segment.mkdir()
    ev.private_create(segment / "plan.json", plan)
    calls = []
    monkeypatch.setattr(ev, "check_environment", lambda *_: None)
    monkeypatch.setattr(ev, "settle_case", lambda *_: {**initial[0], "case_id": "1"})
    monkeypatch.setattr(
        ev, "execute_case", lambda _root, _folder, case, *_: calls.append(case["case_id"])
    )
    monkeypatch.setattr(ev, "COUNT", 2)
    result = ev.run_remaining(
        tmp_path, tmp_path, segment, plan, profile, settings, initial, ["old"]
    )
    assert calls == ["1"] and result["status"] == "COMPLETE"
    assert not (tmp_path / "case-01").exists()


def test_recheck_uses_remaining_development_budget(tmp_path, monkeypatch):
    config = tmp_path / ev.PILOT_CONFIG
    config.parent.mkdir()
    config.write_bytes((ev.ROOT / ev.PILOT_CONFIG).read_bytes())
    (tmp_path / ev.MULTI_CONFIG).write_text('{"output_tokens_per_call": 2000}')
    monkeypatch.setattr(ev, "verify_failed_development", lambda _: ev.Decimal("0.001641"))
    prior, _ = ev.runtime_profile(tmp_path)
    recheck, _ = ev.runtime_profile(tmp_path, "development-recheck")
    holdout, _ = ev.runtime_profile(tmp_path, "holdout")
    assert prior.case_budget.output_tokens_per_call == 1000
    assert (
        recheck.case_budget.output_tokens_per_call
        == holdout.case_budget.output_tokens_per_call
        == 2000
    )
    assert recheck.case_budget.max_cost_usd == ev.Decimal("0.048359")
    assert holdout.case_budget.max_cost_usd == ev.Decimal("0.05")


def test_bound_development_reserves_one_request_after_all_prior_usage(tmp_path, monkeypatch):
    config = tmp_path / ev.PILOT_CONFIG
    config.parent.mkdir()
    config.write_bytes((ev.ROOT / ev.PILOT_CONFIG).read_bytes())
    (tmp_path / ev.MULTI_CONFIG).write_text('{"output_tokens_per_call": 2000}')
    monkeypatch.setattr(ev, "verify_failed_development", lambda _: ev.Decimal("0.001641"))
    verified = {
        ev.RECHECK_DIRECTORY: ("LIVE_COMPLETED", "", "0.00165975"),
        ev.REFERENCE_DIRECTORY: ("ANALYSIS_FAILED", "evidence_reference_invalid", "0.00241125"),
        ev.REFERENCE_RECHECK_DIRECTORY: ("LIVE_COMPLETED", "", "0.00208200"),
    }

    def prior_cost(_root, directory, *, status, failure):
        expected_status, expected_failure, cost = verified[directory]
        assert (status, failure) == (expected_status, expected_failure)
        return ev.Decimal(cost)

    monkeypatch.setattr(ev, "verified_development_cost", prior_cost)
    profile, _ = ev.runtime_profile(tmp_path, "bound-development")
    assert profile.case_budget.max_cost_usd == ev.Decimal("0.042206")
    assert profile.case_budget.max_calls == 1
    assert profile.case_budget.max_retries == 0
    assert profile.case_budget.output_tokens_per_call == 2000


@pytest.mark.parametrize("p90", ["api_latency-90", "API_latency-90"])
def test_scoring_translates_only_the_official_latency_equivalences(p90):
    from rca_agent.phase1 import case_id

    cid = case_id(b"x" * 32, "test", "fixture")
    official = {
        "candidate_services": ["api", "db"],
        "candidate_indicators": ["api_latency", "db_latency"],
    }
    phase = RCAInput.parse(
        {
            "case_id": cid,
            "candidates": [p90, "db_latency-50"],
            "evidence": [{"id": "metadata", "content": "blind"}],
        }
    )
    evidence = ["metrics", "logs", "traces"]
    artifact = {
        "failure": "",
        "history": [
            {
                "observation": {
                    "source": source,
                    "case_id": cid,
                    "records": [{"value": 1}],
                    "evidence_id": source,
                }
            }
            for source in evidence
        ],
        "result": {
            "case_id": cid,
            "tool_calls": [],
            "ranking": [
                {"candidate": p90, "evidence_ids": ["metrics"], "explanation": "hit"},
                {
                    "candidate": "db_latency-50",
                    "evidence_ids": ["metrics"],
                    "explanation": "support",
                },
            ],
        },
    }
    assert evaluation_scoring.checked_ranks(artifact, cid, official, phase_task=phase) == [
        "api_latency",
        "db",
    ]
    artifact["result"]["ranking"][1]["candidate"] = "db_latency-90"
    with pytest.raises(ValueError, match="unknown candidate"):
        evaluation_scoring.checked_ranks(artifact, cid, official, phase_task=phase)
