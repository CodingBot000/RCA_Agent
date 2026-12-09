from decimal import Decimal

import pytest

from rca_agent import paired_evaluation as paired
from rca_agent import pilot_recovery as recovery
from rca_agent.campaign_budget import CampaignBudgetExceeded, campaign_totals
from rca_agent.multi_evidence import GUARDED_TAIL_SELECTION, TAIL_SELECTION
from rca_agent.pilot_errors import Blocked


def test_order_and_reserved_budget_are_paired():
    assert paired.variants(1) == ("current", "expanded")
    assert paired.variants(2) == ("expanded", "current")
    profile, _ = paired.profile_for(paired.ev.ROOT)
    assert profile.case_budget.max_cost_usd == Decimal("0.025")
    assert paired.ev.COUNT * len(paired.ARMS) * profile.case_budget.max_cost_usd == Decimal(1)
    assert profile.case_budget.max_calls == 1
    assert profile.case_budget.output_tokens_per_call == 2000


def test_reference_pair_keeps_same_expanded_evidence_and_budget():
    design = paired.REFERENCE_COMPARISON
    case = {"case_id": "fixture", "files": {"task.json": "digest"}, "multi_review": True}
    literal = paired.case_variant(case, "literal", design)
    reference = paired.case_variant(case, "reference", design)
    assert literal == {**reference, "reference_claims": False}
    assert literal["expanded_metrics"] and reference["reference_claims"]
    assert paired.variants(1, design) == ("literal", "reference")
    assert paired.variants(2, design) == ("reference", "literal")
    p, _ = paired.profile_for(paired.ev.ROOT, design)
    assert p.case_budget.output_tokens_per_call == 2000
    assert p.case_budget.max_cost_usd * 2 == Decimal("0.05")
    assert p.case_budget.max_cost_usd * 2 * design.count == Decimal("0.50")


def test_bound_pair_changes_only_the_citation_mode():
    design = paired.BOUND_COMPARISON
    a = paired.case_variant({"case_id": "case"}, "literal", design)
    b = paired.case_variant({"case_id": "case"}, "bound", design)
    assert a == {**b, "reference_claims": False}
    assert b["expanded_metrics"] and b["reference_claims"] == "bound"
    assert design.dataset == "RE2-TT"


def test_network_pair_only_changes_candidate_selection():
    design = paired.NETWORK_COMPARISON
    current = paired.case_variant({"case_id": "case"}, "current", design)
    network = paired.case_variant({"case_id": "case"}, "network", design)
    assert current == {**network, "network_selection": False}
    assert network["network_selection"] is True
    assert network["expanded_metrics"] and network["reference_claims"] == "bound"
    profile, _ = paired.profile_for(paired.ev.ROOT, design)
    assert (profile.case_budget.max_calls, profile.case_budget.max_tool_calls) == (1, 3)
    assert profile.case_budget.max_cost_usd * 2 * design.count == Decimal("0.50")


def test_tail_pair_keeps_bound_claims_and_same_budget():
    design = paired.TAIL_COMPARISON
    case = {"case_id": "case"}
    tail = paired.case_variant(case, "tail", design)
    assert tail["network_selection"] == TAIL_SELECTION
    assert tail["reference_claims"] == "bound"
    assert paired.case_variant(case, "current", design) == {**tail, "network_selection": False}
    assert design.prior_sources == 20


def test_campaign_budget_retains_unsettled_reservations_and_blocks_before_dispatch():
    completed = {
        "model": "gpt-6-luna",
        "input_count": 10000,
        "max_output": 1000,
        "state": "COMPLETED",
        "usage": '{"input_tokens":1000,"output_tokens":100,"cost_usd":"19.49"}',
    }
    unsettled = {**completed, "state": "MANUAL_REVIEW", "usage": None}
    rows = [completed, unsettled]
    receipt = campaign_totals(rows, Decimal(".50"))
    assert Decimal(receipt["unknown_cost_reserved_usd"]) == Decimal("0.00575")
    assert Decimal(receipt["total_at_risk_usd"]) == Decimal("19.99575")
    assert receipt["campaign_limit_usd"] == "20.00"
    with pytest.raises(CampaignBudgetExceeded):
        campaign_totals(rows, Decimal(".51"))


def test_paired_scores_classify_each_case_in_the_same_sample():
    control = [
        {"case_id": "a", "service_rank": 1, "indicator_rank": None},
        {"case_id": "b", "service_rank": None, "indicator_rank": None},
    ]
    expanded = [
        {"case_id": "b", "service_rank": 1, "indicator_rank": 1},
        {"case_id": "a", "service_rank": 2, "indicator_rank": None},
    ]
    combined = paired.paired_hits(control, expanded)
    assert combined["service_top1"] == {
        "both": 0,
        "current_only": 1,
        "expanded_only": 1,
        "neither": 0,
    }
    assert combined["service_top3"]["both"] == 1
    with pytest.raises(ValueError, match="unpaired"):
        paired.paired_hits(control, expanded[:1])


def test_paired_labels_are_unavailable_until_both_runs_finish(tmp_path, monkeypatch):
    (tmp_path / "finished.json").write_text('{"status":"STOPPED"}')
    (tmp_path / "finished.json").chmod(0o600)
    monkeypatch.setattr(paired, "score_batch", lambda *_args, **_kw: pytest.fail("opened labels"))
    with pytest.raises(ValueError, match="both variants"):
        paired.score(tmp_path, tmp_path)


def test_original_journal_recovery_requires_empty_unused_volume(monkeypatch):
    snapshot = {"active": "local"}
    calls = []
    monkeypatch.setattr(
        recovery, "docker_snapshot", lambda names: snapshot if names == ["old", "volume"] else {}
    )
    monkeypatch.setattr(recovery, "check_journal", lambda *args: None)

    def docker(*args):
        calls.append(args)
        return "" if "ps" in args else "journal_never_opened"

    monkeypatch.setattr(recovery, "docker", docker)
    recovery.verify_empty_journal("volume", snapshot, "claim", ["old"])
    assert "--read-only" in calls[1]
    assert "type=volume,src=volume,dst=/journal,readonly" in calls[1]
    assert "none" in calls[1]
    monkeypatch.setattr(recovery, "docker", lambda *_args: "in use")
    with pytest.raises(Blocked, match="RECOVERY_JOURNAL_IN_USE"):
        recovery.verify_empty_journal("volume", snapshot, "claim", ["old"])
    monkeypatch.setattr(recovery, "docker", lambda *args: "" if "ps" in args else "not empty")
    with pytest.raises(Blocked, match="RECOVERY_JOURNAL_NOT_EMPTY"):
        recovery.verify_empty_journal("volume", snapshot, "claim", ["old"])


def test_paired_recovery_remains_one_shot(tmp_path):
    (tmp_path / "recovery").mkdir()
    with pytest.raises(ValueError, match="already claimed"):
        paired.recover_unsent_last(tmp_path, tmp_path, paired.REFERENCE_COMPARISON)


def test_guarded_replication_excludes_all_prior_train_ticket_cases():
    design = paired.GUARDED_COMPARISON
    case = {"case_id": "case"}
    variant = paired.case_variant(case, "guarded", design)
    assert variant["network_selection"] == GUARDED_TAIL_SELECTION
    assert paired.case_variant(case, "current", design) == {**variant, "network_selection": False}
    assert design.prior_sources == 30
    profile, _ = paired.profile_for(paired.ev.ROOT, design)
    assert profile.case_budget.max_cost_usd * 2 * design.count == Decimal("1.00")
