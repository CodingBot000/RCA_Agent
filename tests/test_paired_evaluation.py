from decimal import Decimal

import pytest

from rca_agent import paired_evaluation as paired


def test_order_and_reserved_budget_are_paired():
    assert paired.variants(1) == ("current", "expanded")
    assert paired.variants(2) == ("expanded", "current")
    profile, _ = paired.profile_for(paired.ev.ROOT)
    assert profile.case_budget.max_cost_usd == Decimal("0.025")
    assert paired.ev.COUNT * len(paired.ARMS) * profile.case_budget.max_cost_usd == Decimal(1)
    assert profile.case_budget.max_calls == 1
    assert profile.case_budget.output_tokens_per_call == 2000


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
