import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest

from rca_agent.aiops2025 import OFFSET
from rca_agent.multi_evidence import _metric_signal
from rca_agent.offline_spike import compare_case, compare_hits, latency_peak_score


@pytest.mark.parametrize("final, expected", [(5.0, 80), (1.0, 0), (0.0, 0)])
def test_spike_only_adds_upward_latency_evidence(final, expected):
    times = list(range(OFFSET - 3, OFFSET + 12))
    values = [1.0] * (len(times) - 1) + [final]
    existing, _ = _metric_signal(times, values, OFFSET, minimum_baseline=2)
    assert existing == 0
    assert latency_peak_score(times, values, existing) == expected


def test_identical_ten_minute_view_uses_fixed_route_then_changes_only_candidates(tmp_path):
    ticks = list(range(OFFSET - 600, OFFSET + 600, 60))
    metrics = {
        "time": ticks,
        "alpha_workload": [1.0] * 10 + [2.0] * 10,
        "beta_workload": [1.0] * 10 + [2.0] * 10,
        "gamma_workload": [1.0] * 10 + [2.0] * 10,
        "steady_latency-mean": [1.0] * 10 + [1.2] * 10,
        "spike_latency-mean": [1.0] * 19 + [5.0],
        "error_error": [1.0] * 19 + [9.0],
    }
    ten = pa.table(metrics)
    baseline = tmp_path / "three"
    extended = tmp_path / "ten"
    baseline.mkdir()
    extended.mkdir()
    three = ten.filter(pc.greater_equal(ten["time"], OFFSET - 180))
    pq.write_table(three, baseline / "metrics.parquet")
    pq.write_table(ten, extended / "metrics.parquet")
    pair = compare_case(baseline, extended, "case")
    assert pair == {
        "duration": "ten",
        "reference": ["alpha_workload", "beta_workload", "gamma_workload"],
        "spike": ["spike_latency-mean", "alpha_workload", "beta_workload"],
    }

    pq.write_table(three.slice(1), baseline / "metrics.parquet")
    with pytest.raises(ValueError, match="Shared observations differ"):
        compare_case(baseline, extended, "case")

    metrics["alpha_workload"] = [1.0] * 20
    ten = pa.table(metrics)
    pq.write_table(ten.slice(7), baseline / "metrics.parquet")
    pq.write_table(ten, extended / "metrics.parquet")
    assert compare_case(baseline, extended, "case") == {"duration": "three"}


def test_paired_gains_losses_and_empty_denominator():
    pair = {"duration": "ten", "reference": ["source_workload"], "spike": ["new_latency-mean"]}
    assert compare_hits({"gain": pair, "loss": pair}, {"gain": "new", "loss": "source"}) == {
        "cases": 2,
        "reference_hits": 1,
        "spike_hits": 1,
        "gains": 1,
        "losses": 1,
    }
    assert compare_hits({}, {}) == {
        "cases": 0,
        "reference_hits": 0,
        "spike_hits": 0,
        "gains": 0,
        "losses": 0,
    }
    with pytest.raises(ValueError, match="inventories differ"):
        compare_hits({"orphan": pair}, {})
