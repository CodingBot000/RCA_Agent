import json
import subprocess
from types import SimpleNamespace

import pytest

from rca_agent import local_pilot as local
from rca_agent import pilot_recovery as recovery


@pytest.fixture
def approved(tmp_path, monkeypatch):
    config = json.loads((local.ROOT / "configs/pilot-preflight-v0.8.json").read_text())
    prepared = SimpleNamespace(
        root=tmp_path,
        binding="a" * 64,
        config=config,
        case=tmp_path / "cases/case",
        budget=object(),
        plan={"estimated_max_model_cost_usd": "0.038"},
    )
    local.private_directory(tmp_path / "pilot-private-results")
    directory = tmp_path / local.STORAGE
    local.private_directory(directory)
    volume = "rca-pilot-journal-recorded-fixture"
    local.private_create(
        directory / "attempt.json",
        {"state": "CLAIMED_MANUAL_REVIEW_UNTIL_SETTLED", "runtime": {"journal_volume": volume}},
    )
    local.private_create(
        directory / "outcome.json",
        {
            "status": "FAILED",
            "failure_type": "INVALID_CONFIGURATION",
            "billing_status": "UNRECONCILED",
            "actual_cost_usd": None,
        },
    )
    original = {name: local.private_bytes(directory / name) for name in recovery.RECORDS}
    snapshot = {
        "active": "local",
        "contexts": {"local": {"endpoint": "unix:///local", "engine": "test"}},
    }
    monkeypatch.setattr(recovery, "docker_snapshot", lambda: snapshot)
    receipt = {
        "private_record_sha256": {name: recovery.sha(data) for name, data in original.items()},
        "recorded_journal_volume": volume,
        "report": {
            "manual_recovery_plan_eligible": True,
            "api_http_dispatch_on_bound_codepath": "NOT_REACHED",
        },
    }
    recovery.record_approval(prepared, receipt)
    return prepared, directory, volume, original, snapshot


@pytest.mark.parametrize(
    "change", ["original", "checkout", "engine", "no_approval", "old_live_approval"]
)
def test_recovery_blocks_changed_evidence(approved, monkeypatch, change):
    prepared, directory, _, _, _ = approved
    if change == "original":
        with (directory / "attempt.json").open("ab") as stream:
            stream.write(b"\n")
    elif change == "checkout":
        prepared.binding = "changed"
    elif change == "engine":
        monkeypatch.setattr(recovery, "docker_snapshot", dict)
    elif change == "no_approval":
        (directory / recovery.APPROVAL).unlink()
    else:
        local.private_create(directory / "approval.json", {})
    with pytest.raises(local.Blocked, match="RECOVERY_"):
        recovery.validate_recovery(prepared)


def test_normal_run_stays_blocked_and_recovery_needs_final_consent(approved, monkeypatch):
    prepared, directory, _, original, _ = approved
    monkeypatch.setattr(local, "require_terminal", lambda: None)
    monkeypatch.setattr(local, "run_probe", lambda *args, **kwargs: {"status": "PASS"})
    monkeypatch.setattr(local, "read_secret", lambda *_: pytest.fail("key read"))
    monkeypatch.setattr("builtins.input", lambda _: "no")
    with pytest.raises(local.Blocked, match="RECOVERY_MODE_REQUIRED"):
        local.run(prepared)
    with pytest.raises(local.Blocked, match="FINAL_CONSENT_NOT_GIVEN"):
        local.run(prepared, recover=True)
    assert not (directory / "recovery-attempt.json").exists()
    assert {name: local.private_bytes(directory / name) for name in original} == original


def test_ready_status_distinguishes_pending_recovery_from_missing_journal(approved, monkeypatch):
    prepared, directory, _, _, _ = approved
    monkeypatch.setattr(local, "prepare", lambda root: prepared)
    monkeypatch.setattr(
        local.subprocess, "check_output", lambda *args, **kwargs: pytest.fail("journal mounted")
    )
    result = local.status(prepared.root)
    assert result["status"] == "RECOVERY_READY"
    assert result["run_option"] == "--recover" and result["journal"] is None
    assert result["recovery_attempt_started"] is False
    assert not (directory / "recovery-attempt.json").exists()


def test_started_recovery_with_missing_journal_stays_blocked(approved, monkeypatch):
    prepared, directory, _, _, _ = approved
    local.private_create(directory / "recovery-attempt.json", {})

    def fail_inspect(*args, **kwargs):
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(local.subprocess, "check_output", fail_inspect)
    with pytest.raises(local.Blocked, match="JOURNAL_UNAVAILABLE_MANUAL_REVIEW"):
        local.status(prepared.root)


def test_new_binding_preserves_prior_approval_and_blocks_after_claim(approved):
    prepared, directory, _, original, _ = approved
    previous = local.private_bytes(directory / recovery.APPROVAL)
    evidence = json.loads(previous)["evidence"]
    prepared.binding = "b" * 64
    with pytest.raises(local.Blocked, match="RECOVERY_EVIDENCE_CHANGED"):
        recovery.validate_recovery(prepared)
    recovery.record_approval(prepared, evidence)
    assert recovery.validate_recovery(prepared)["pilot_binding"] == "b" * 64
    assert local.private_bytes(directory / recovery.APPROVAL) == previous
    assert {name: local.private_bytes(directory / name) for name in original} == original
    local.private_create(directory / "recovery-attempt.json", {})
    prepared.binding = "c" * 64
    with pytest.raises(local.Blocked, match="RECOVERY_EVIDENCE_CHANGED"):
        recovery.record_approval(prepared, evidence)
    assert not recovery.versioned_approval_path(prepared).exists()


@pytest.mark.parametrize("child_fails", [False, True])
def test_recovery_preserves_originals_and_consumes_one_dispatch(approved, monkeypatch, child_fails):
    prepared, directory, volume, original, snapshot = approved
    monkeypatch.setattr(local, "require_terminal", lambda: None)
    monkeypatch.setattr(local, "run_probe", lambda *args, **kwargs: {"status": "PASS"})
    monkeypatch.setattr(local, "prepare", lambda *_: prepared)
    monkeypatch.setattr(recovery, "prepare", lambda: prepared)
    monkeypatch.setattr(local, "notice", lambda _: "synthetic approval")
    monkeypatch.setattr("builtins.input", lambda _: local.CONFIRM)
    monkeypatch.setattr(local, "approved_profile", lambda *args, **kw: None)
    monkeypatch.setattr(local, "approval_value", lambda *args: {"synthetic": True})

    def read_secret(root):
        assert (directory / "recovery-attempt.json").exists()
        return bytearray(b"synthetic")

    def invoke(p, approval, controls, raw):
        from rca_agent.pilot import parser

        argv = local.command(p, approval, controls, 7)
        args = parser().parse_args(argv[3:])
        assert args.recover and args.live and args.journal_volume == volume
        assert approval == directory / recovery.LIVE_APPROVAL
        assert controls["private_output"] == str(directory / "recovery-artifacts")
        assert recovery.claim_dispatch(args, controls)[0] == snapshot
        with pytest.raises(FileExistsError):
            recovery.claim_dispatch(args, controls)
        if child_fails:
            raise subprocess.SubprocessError("synthetic child failed")
        return {"status": "ANALYSIS_SUCCEEDED"}

    monkeypatch.setattr(local, "read_secret", read_secret)
    monkeypatch.setattr(local, "invoke", invoke)
    if child_fails:
        with pytest.raises(subprocess.SubprocessError):
            local.run(prepared, recover=True)
    else:
        assert local.run(prepared, recover=True)["status"] == "ANALYSIS_SUCCEEDED"
    assert not (directory / recovery.LIVE_APPROVAL).exists()
    assert (directory / "recovery-outcome.json").exists() is (not child_fails)
    with pytest.raises(local.Blocked, match="RECOVERY_ALREADY_CLAIMED"):
        local.run(prepared, recover=True)
    assert {name: local.private_bytes(directory / name) for name in original} == original


def test_recovery_volume_cannot_adopt_racing_volume(approved, monkeypatch):
    _, _, volume, _, snapshot = approved
    called = []

    def docker(*args):
        called.append(args)
        if args == ("context", "show"):
            return "local"
        if args[:2] == ("context", "inspect"):
            return '[{"Endpoints":{"docker":{"Host":"unix:///local"}}}]'
        if "info" in args:
            return "test"
        if "create" in args:
            assert args[-1] == volume
            return volume
        return json.dumps(
            [{"Name": volume, "Driver": "local", "Labels": {"rca.pilot.journal": "v1"}}]
        )

    monkeypatch.setattr(recovery, "docker", docker)
    with pytest.raises(local.Blocked, match="RECOVERY_DOCKER_CHANGED"):
        recovery.create_journal(volume, snapshot, "synthetic")
    assert sum("create" in args for args in called) == 1
    assert not any("run" in args or "rm" in args for args in called)


def test_docker_snapshot_rejects_existing_journal(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)

    def docker(*args):
        if args in (("context", "show"), ("context", "ls", "--format", "{{.Name}}")):
            return "local"
        if args[:2] == ("context", "inspect"):
            return '[{"Endpoints":{"docker":{"Host":"unix:///local"}}}]'
        if "info" in args:
            return "engine"
        return "rca-pilot-journal-present"

    monkeypatch.setattr(recovery, "docker", docker)
    with pytest.raises(local.Blocked, match="RECOVERY_DOCKER_CHANGED"):
        recovery.docker_snapshot()
