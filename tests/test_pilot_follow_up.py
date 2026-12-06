import json
from types import SimpleNamespace

import pytest

from rca_agent import local_pilot as local
from rca_agent import pilot_follow_up as follow_up
from rca_agent import pilot_recovery as recovery
from rca_agent.pilot import parser


@pytest.fixture
def trial(tmp_path, monkeypatch):
    directory = tmp_path / local.STORAGE
    local.private_directory(tmp_path / "pilot-private-results")
    local.private_directory(directory)
    local.private_directory(directory / "recovery-artifacts")
    config = json.loads((local.ROOT / "configs/pilot-preflight-v0.8.json").read_text())
    prepared = SimpleNamespace(
        root=tmp_path,
        binding="a" * 64,
        config=config,
        case=tmp_path / "cases/case",
        budget=object(),
        plan={"estimated_max_model_cost_usd": "0.038"},
    )
    old_volume = "rca-pilot-journal-old"
    values = {
        "attempt.json": {"runtime": {"journal_volume": old_volume}},
        "outcome.json": {"status": "FAILED"},
        "recovery-attempt.json": {
            "runtime": {"journal_volume": old_volume},
            "state": "CLAIMED_MANUAL_REVIEW_UNTIL_SETTLED",
            "recovery_id": "old-id",
        },
        "recovery-dispatch.json": {"recovery_id": "old-id"},
        "recovery-outcome.json": {"status": "ANALYSIS_FAILED", "failure_type": "usage_unavailable"},
        "recovery-artifacts/failure.json": {
            "type": "broker_failure",
            "request": {"payload": {"context": {"case_id": "case"}}},
            "failure": {
                "settled_usage": {"input_tokens": 10, "output_tokens": 4, "cost_usd": "0.02"}
            },
        },
    }
    for name, value in values.items():
        local.private_create(directory / name, value)
    journal = [
        {
            "state": "COMPLETED",
            "response_id": f"resp_{index}",
            "model": config["model"],
            "usage": json.dumps({"input_tokens": 5, "output_tokens": 2, "cost_usd": "0.01"}),
        }
        for index in range(2)
    ]
    monkeypatch.setattr(
        follow_up,
        "docker_snapshot",
        lambda retained: {"active": "local"} if retained == old_volume else {},
    )
    monkeypatch.setattr(follow_up, "journal_rows", lambda *args: journal)
    return prepared, directory, old_volume, values, journal


@pytest.mark.parametrize("change", ["journal_state", "journal_usage", "case", "binding"])
def test_follow_up_rejects_changed_evidence(trial, change):
    prepared, directory, _, _, journal = trial
    follow_up.record_follow_up(prepared)
    if change == "journal_state":
        journal[0]["state"] = "SENT"
    elif change == "journal_usage":
        journal[0]["usage"] = json.dumps(
            {"input_tokens": 7, "output_tokens": 2, "cost_usd": "0.01"}
        )
    elif change == "case":
        prepared.case = prepared.case.with_name("other")
    else:
        prepared.binding = "b" * 64
    with pytest.raises(local.Blocked, match="FOLLOW_UP_EVIDENCE_CHANGED"):
        follow_up.validate_follow_up(prepared)
    assert not (directory / "follow-up-attempt.json").exists()


def test_follow_up_claims_before_key_and_preserves_prior_attempt(trial, monkeypatch):
    prepared, directory, old_volume, values, _ = trial
    follow_up.record_follow_up(prepared)
    approval = follow_up.validate_follow_up(prepared)
    assert approval["journal_volume"] != old_volume
    monkeypatch.setattr(local, "prepare", lambda *_: prepared)
    monkeypatch.setattr(recovery, "prepare", lambda: prepared)
    monkeypatch.setattr(local, "require_terminal", lambda: None)
    monkeypatch.setattr(local, "run_probe", lambda *args, **kwargs: {"status": "PASS"})
    monkeypatch.setattr(local, "approved_profile", lambda *args, **kwargs: None)
    monkeypatch.setattr(local, "approval_value", lambda *args: {})
    monkeypatch.setattr(local, "read_secret", lambda *_: pytest.fail("key read before consent"))
    monkeypatch.setattr("builtins.input", lambda _: "no")
    with pytest.raises(local.Blocked, match="FINAL_CONSENT_NOT_GIVEN"):
        local.run(prepared, follow_up=True)
    assert not (directory / "follow-up-attempt.json").exists()
    monkeypatch.setattr("builtins.input", lambda _: local.CONFIRM)

    def key_reader(root):
        assert (directory / "follow-up-attempt.json").is_file()
        return bytearray(b"synthetic")

    def invoke(p, live_approval, controls, raw):
        assert controls["journal_volume"] == approval["journal_volume"]
        assert controls["private_output"] == str(directory / "follow-up-artifacts")
        args = parser().parse_args(local.command(p, live_approval, controls, 7)[3:])
        assert args.follow_up and args.live
        assert recovery.claim_dispatch(args, controls, follow_up=True)[2] == old_volume
        with pytest.raises(FileExistsError):
            recovery.claim_dispatch(args, controls, follow_up=True)
        return {"status": "ANALYSIS_SUCCEEDED"}

    monkeypatch.setattr(local, "read_secret", key_reader)
    monkeypatch.setattr(local, "invoke", invoke)
    assert local.run(prepared, follow_up=True) == {"status": "ANALYSIS_SUCCEEDED"}
    with pytest.raises(local.Blocked, match="FOLLOW_UP_ALREADY_CLAIMED"):
        local.run(prepared, follow_up=True)
    with pytest.raises(local.Blocked, match="FOLLOW_UP_ALREADY_CLAIMED"):
        follow_up.record_follow_up(prepared)
    for name, initial in values.items():
        assert local.private_read(directory / name) == initial


def test_follow_up_does_not_create_or_adopt_retained_volume(trial, monkeypatch):
    _, _, old_volume, _, _ = trial
    monkeypatch.setattr(recovery, "docker_snapshot", lambda retained: {"active": "local"})
    monkeypatch.setattr(recovery, "docker", lambda *args: pytest.fail("retained journal mutated"))
    with pytest.raises(local.Blocked, match="RECOVERY_DOCKER_CHANGED"):
        recovery.create_journal(old_volume, {"active": "local"}, "new-id", old_volume)


def test_follow_up_stopped_after_consent_records_a_safe_failure(trial, monkeypatch):
    prepared, directory, _, _, _ = trial
    follow_up.record_follow_up(prepared)
    monkeypatch.setattr(local, "prepare", lambda *_: prepared)
    monkeypatch.setattr(local, "require_terminal", lambda: None)
    monkeypatch.setattr(local, "run_probe", lambda *args, **kwargs: {"status": "PASS"})
    monkeypatch.setattr(local, "approved_profile", lambda *args, **kwargs: None)
    monkeypatch.setattr(local, "approval_value", lambda *args: {})
    monkeypatch.setattr("builtins.input", lambda _: local.CONFIRM)

    def failed_key(root):
        raise local.Blocked("ENV_KEY_INVALID")

    monkeypatch.setattr(local, "read_secret", failed_key)
    monkeypatch.setattr(local, "invoke", lambda *args: pytest.fail("invalid key forwarded"))
    with pytest.raises(local.Blocked, match="ENV_KEY_INVALID"):
        local.run(prepared, follow_up=True)
    assert local.private_read(directory / "follow-up-outcome.json") == {
        "status": "FAILED",
        "failure_type": "MANUAL_REVIEW_REQUIRED",
        "actual_cost_usd": None,
        "billing_status": "UNRECONCILED",
    }
    assert (directory / "follow-up-attempt.json").exists()
    assert not (directory / "follow-up-live-approval.json").exists()


def test_chat_approval_runs_without_tty_or_confirmation(trial, monkeypatch):
    prepared, directory, _, _, _ = trial
    follow_up.record_follow_up(prepared)
    monkeypatch.setattr(local, "prepare", lambda *_: prepared)
    monkeypatch.setattr(local, "require_terminal", lambda: pytest.fail("terminal required"))
    monkeypatch.setattr(local, "run_probe", lambda *args, **kwargs: {"status": "PASS"})
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("approval requested again"))
    monkeypatch.setattr(local, "approved_profile", lambda *args, **kwargs: None)
    monkeypatch.setattr(local, "approval_value", lambda *args: {})
    monkeypatch.setattr(local, "read_secret", lambda *_: pytest.fail("key read without approval"))
    with pytest.raises(local.Blocked, match="PROJECT_APPROVAL_NOT_RECORDED"):
        local.run(prepared, follow_up=True, chat_approved=True)
    assert not (directory / "follow-up-attempt.json").exists()
    grant = local.record_project_approval(prepared.root)
    assert "expires" not in local.private_read(directory / local.PROJECT_APPROVAL)
    assert local.record_project_approval(prepared.root) == grant
    monkeypatch.setattr(local, "read_secret", lambda *_: bytearray(b"synthetic"))
    monkeypatch.setattr(local, "invoke", lambda *args: {"status": "ANALYSIS_SUCCEEDED"})
    assert local.run(prepared, follow_up=True, chat_approved=True)["status"] == "ANALYSIS_SUCCEEDED"
    assert (
        local.private_read(directory / "follow-up-attempt.json")["project_approval_sha256"] == grant
    )
    local.private_create(directory / local.PROJECT_REVOCATION, {"revoked_at": 1})
    with pytest.raises(local.Blocked, match="PROJECT_APPROVAL_REVOKED"):
        local.project_approval(prepared.root)
    assert (directory / local.PROJECT_APPROVAL).exists()


def test_refresh_preserves_old_preparation_and_same_unused_journal(trial):
    prepared, directory, _, _, _ = trial
    follow_up.record_follow_up(prepared)
    original = local.private_bytes(directory / follow_up.APPROVAL)
    reserved = json.loads(original)["journal_volume"]
    prepared.binding = "c" * 64
    follow_up.record_follow_up(prepared, refresh=True)
    assert follow_up.validate_follow_up(prepared)["journal_volume"] == reserved
    assert local.private_bytes(directory / follow_up.APPROVAL) == original


def test_follow_ups_preserve_completed_paid_journals(trial, monkeypatch):
    prepared, directory, first_volume, _, first_rows = trial
    follow_up.record_follow_up(prepared)
    previous = follow_up.validate_follow_up(prepared)
    second_volume = previous["journal_volume"]
    local.private_create(
        directory / "follow-up-attempt.json",
        {
            "runtime": {"journal_volume": second_volume},
            "binding": prepared.binding,
            "state": "CLAIMED_MANUAL_REVIEW_UNTIL_SETTLED",
            "recovery_id": "follow-up-test-id",
            "recovery_approval_sha256": previous["approval_sha256"],
        },
    )
    local.private_create(
        directory / "follow-up-dispatch.json", {"recovery_id": "follow-up-test-id"}
    )
    local.private_create(
        directory / "follow-up-outcome.json",
        {
            "status": "ANALYSIS_FAILED",
            "failure_type": "no_new_evidence",
            "tool_calls": 0,
            "usage_status": "CONFIRMED",
            "model_calls": 2,
            "input_tokens": 10,
            "output_tokens": 4,
            "token_cost_upper_usd": "0.02",
        },
    )
    local.private_directory(directory / "follow-up-artifacts")
    local.private_create(
        directory / "follow-up-artifacts/result.json", {"history": [], "result": None}
    )
    second_rows = [dict(row) for row in first_rows]
    seen = []

    def snapshot(retained):
        assert set(retained) == {first_volume, second_volume}
        return previous["docker"]

    def rows(volume, *_):
        seen.append(volume)
        return first_rows if volume == first_volume else second_rows

    monkeypatch.setattr(follow_up, "docker_snapshot", snapshot)
    monkeypatch.setattr(follow_up, "journal_rows", rows)
    follow_up.record_follow_up(prepared, seeded=True)
    approval = follow_up.validate_follow_up(prepared, seeded=True)
    assert set(approval["retained_volumes"]) == {first_volume, second_volume}
    assert approval["journal_volume"] not in approval["retained_volumes"]
    assert seen == [first_volume, second_volume, first_volume, second_volume]
    third_volume = approval["journal_volume"]
    local.private_create(
        directory / "seeded-attempt.json",
        {
            "runtime": {"journal_volume": third_volume},
            "binding": prepared.binding,
            "state": "CLAIMED_MANUAL_REVIEW_UNTIL_SETTLED",
            "recovery_id": "seeded-test-id",
            "recovery_approval_sha256": approval["approval_sha256"],
        },
    )
    local.private_create(directory / "seeded-dispatch.json", {"recovery_id": "seeded-test-id"})
    local.private_create(
        directory / "seeded-outcome.json",
        {
            **local.private_read(directory / "follow-up-outcome.json"),
            "tool_calls": 1,
        },
    )
    local.private_directory(directory / "seeded-artifacts")
    local.private_create(
        directory / "seeded-artifacts/result.json", {"history": [{}], "result": None}
    )
    original_snapshot = snapshot

    def with_third(retained):
        if third_volume not in retained:
            return original_snapshot(retained)
        assert set(retained) == {first_volume, second_volume, third_volume}
        return previous["docker"]

    monkeypatch.setattr(follow_up, "docker_snapshot", with_third)
    follow_up.record_follow_up(prepared, three_signals=True)
    three = follow_up.validate_follow_up(prepared, three_signals=True)
    assert set(three["retained_volumes"]) == {first_volume, second_volume, third_volume}
    assert three["journal_volume"] not in three["retained_volumes"]
    assert local.private_read(directory / "seeded-approval.json")["journal_volume"] == third_volume
    second_rows[0]["state"] = "MANUAL_REVIEW"
    with pytest.raises(local.Blocked, match="FOLLOW_UP_EVIDENCE_CHANGED"):
        follow_up.validate_follow_up(prepared, three_signals=True)
    second_rows[0]["state"] = "COMPLETED"

    prepared.binding = "b" * 64
    follow_up.record_follow_up(prepared, three_signals=True, refresh=True)
    refreshed = follow_up.validate_follow_up(prepared, three_signals=True)
    fourth_volume = refreshed["journal_volume"]
    assert fourth_volume == three["journal_volume"]
    earlier_volumes = {first_volume, second_volume, third_volume, fourth_volume}
    fourth_rows = [dict(first_rows[0])]
    local.private_create(
        directory / "three-signals-attempt.json",
        {
            "runtime": {"journal_volume": fourth_volume},
            "binding": prepared.binding,
            "state": "CLAIMED_MANUAL_REVIEW_UNTIL_SETTLED",
            "recovery_id": "three-signals-test-id",
            "recovery_approval_sha256": refreshed["approval_sha256"],
        },
    )
    local.private_create(
        directory / "three-signals-dispatch.json", {"recovery_id": "three-signals-test-id"}
    )
    local.private_create(
        directory / "three-signals-outcome.json",
        {
            **local.private_read(directory / "follow-up-outcome.json"),
            "failure_type": "tool_call_limit",
            "tool_calls": 3,
            "model_calls": 1,
            "input_tokens": 5,
            "output_tokens": 2,
            "token_cost_upper_usd": "0.01",
            "signals_observed": ["logs", "metrics", "traces"],
        },
    )
    local.private_directory(directory / "three-signals-artifacts")
    artifact = directory / "three-signals-artifacts/result.json"
    local.private_create(artifact, {"history": [{}] * 3, "result": None})
    monkeypatch.setattr(
        follow_up,
        "docker_snapshot",
        lambda retained: previous["docker"] if set(retained) == earlier_volumes else {},
    )
    monkeypatch.setattr(
        follow_up,
        "journal_rows",
        lambda volume, *args: fourth_rows if volume == fourth_volume else rows(volume, *args),
    )
    prepared.binding = "c" * 64
    follow_up.record_follow_up(prepared, evidence_review=True)
    review = follow_up.validate_follow_up(prepared, evidence_review=True)
    assert set(review["retained_volumes"]) == earlier_volumes
    assert review["journal_volume"] not in earlier_volumes
    assert f"three-signals-approval-{'b' * 64}.json" in review["three_signals_records"]
    fourth_rows[0]["state"] = "SENT"
    with pytest.raises(local.Blocked, match="FOLLOW_UP_EVIDENCE_CHANGED"):
        follow_up.validate_follow_up(prepared, evidence_review=True)
