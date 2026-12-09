"""Explicit evaluator-only preparation of a fresh RE2-OB holdout."""

import json
import tempfile
from pathlib import Path

from rca_agent.development import private_json, source_identities
from rca_agent.local_pilot import ROOT, private_create, private_directory
from rca_agent.phase1 import (
    REVISION,
    export_blind,
    prepare,
    valid_source_case,
    validate_blind,
    validate_private_sample,
)
from rca_agent.rcaeval_compat import build_export

NEW_HOLDOUT = Path("phase1-data/re2-ob-heldout-v3")
PAIRED_HOLDOUT = Path("phase1-data/re2-ob-heldout-v4")
REFERENCE_HOLDOUT = Path("phase1-data/re2-ob-heldout-v5")
REFERENCE_COUNT = 10
BOUND_HOLDOUT = Path("phase1-data/re2-tt-bound-holdout-v1")
NETWORK_HOLDOUT = Path("phase1-data/re2-tt-network-holdout-v1")
TAIL_HOLDOUT = Path("phase1-data/re2-tt-tail-holdout-v1")
GUARDED_HOLDOUT = Path("phase1-data/re2-tt-guarded-tail-holdout-v1")
OPERATION_HOLDOUT = Path("phase1-data/re2-tt-operation-holdout-v1")


def prepare_holdout(
    root,
    *,
    paired=False,
    references=False,
    train_ticket_count=None,
    network_focus=False,
    tail_focus=False,
    guarded_focus=False,
    operation_focus=False,
):
    if (
        sum(
            (
                paired,
                references,
                train_ticket_count is not None,
                network_focus,
                tail_focus,
                guarded_focus,
                operation_focus,
            )
        )
        > 1
    ):
        raise ValueError("choose one holdout scope")
    relative = REFERENCE_HOLDOUT if references else (PAIRED_HOLDOUT if paired else NEW_HOLDOUT)
    count = REFERENCE_COUNT if references else 20
    dataset = "RE2-OB"
    if train_ticket_count is not None:
        if train_ticket_count not in {10, 20}:
            raise ValueError("invalid Train Ticket cohort size")
        count, dataset, relative = train_ticket_count, "RE2-TT", BOUND_HOLDOUT
    if network_focus:
        count, dataset, relative = 10, "RE2-TT", NETWORK_HOLDOUT
    if tail_focus:
        count, dataset, relative = 10, "RE2-TT", TAIL_HOLDOUT
        network_focus = True
    if guarded_focus:
        count, dataset, relative = 20, "RE2-TT", GUARDED_HOLDOUT
        network_focus = True
    if operation_focus:
        count, dataset, relative = 10, "RE2-TT", OPERATION_HOLDOUT
        network_focus = "remaining-network"
    destination = root / relative
    if destination.exists() or destination.is_symlink():
        raise ValueError("holdout already exists")
    phase1 = root / "phase1-data"
    prior = phase1 / "re2-ob-private-v2/private"
    previous = set(
        source_identities(
            private_json(phase1 / "official-evaluator-private-v2/selection.json")
        ).values()
    )
    legacy = set(
        source_identities(
            private_json(phase1 / "re2-ob-20/private/mapping.json"), legacy=True
        ).values()
    )
    paths = list((root / "development-data").glob("*/private/provenance.json"))
    if not paths:
        raise ValueError("prior development provenance unavailable")
    development = {private_json(path)["source_case"] for path in paths}
    excluded = previous | legacy | development
    if paired or references:
        excluded.update(
            source_identities(
                private_json(root / NEW_HOLDOUT / "evaluator/selection.json")
            ).values()
        )
    if references:
        excluded.update(
            source_identities(
                private_json(root / PAIRED_HOLDOUT / "evaluator/selection.json")
            ).values()
        )
    previous_tt = set()
    if network_focus:
        previous_mapping, _ = validate_private_sample(
            root / BOUND_HOLDOUT / "private", count=10, dataset="RE2-TT"
        )
        previous_tt = {row["source_case"] for row in previous_mapping}
        if len(previous_tt) != 10 or any(not case.startswith("re2tt_") for case in previous_tt):
            raise ValueError("previous Train Ticket provenance unavailable")
        if tail_focus or guarded_focus or operation_focus:
            network_mapping, _ = validate_private_sample(
                root / NETWORK_HOLDOUT / "private", count=10, dataset="RE2-TT", network_focus=True
            )
            previous_tt.update(row["source_case"] for row in network_mapping)
            if len(previous_tt) != 20:
                raise ValueError("earlier Train Ticket cohorts overlap")
        if guarded_focus or operation_focus:
            tail_mapping, _ = validate_private_sample(
                root / TAIL_HOLDOUT / "private", count=10, dataset="RE2-TT", network_focus=True
            )
            previous_tt.update(row["source_case"] for row in tail_mapping)
            if len(previous_tt) != 30:
                raise ValueError("earlier Train Ticket cohorts overlap")
        if operation_focus:
            guarded_mapping, _ = validate_private_sample(
                root / GUARDED_HOLDOUT / "private", count=20, dataset="RE2-TT", network_focus=True
            )
            previous_tt.update(row["source_case"] for row in guarded_mapping)
            if len(previous_tt) != 50:
                raise ValueError("earlier Train Ticket cohorts overlap")
        excluded.update(previous_tt)
    if not all(valid_source_case(case) for case in excluded):
        raise ValueError("invalid previous source")
    tools = root / "pilot-private-results/evaluation-tools"
    with tempfile.TemporaryDirectory(prefix="rca-holdout-", dir=phase1) as temp:
        staged = Path(temp) / "data"
        prepare(
            staged,
            index_source=prior / "cases.parquet",
            excluded=tuple(excluded),
            count=count,
            dataset=dataset,
            network_focus=network_focus,
        )
        private = staged / "private"
        mapping, _ = validate_private_sample(
            private, count=count, dataset=dataset, network_focus=network_focus
        )
        if {row["source_case"] for row in mapping} & excluded:
            raise ValueError("prior source selected")
        blind = staged / "blind"
        export_blind(
            private / "raw", blind, count=count, dataset=dataset, network_focus=network_focus
        )
        validate_blind(blind, count=count)
        build_export(
            private,
            staged / "official-blind",
            staged / "evaluator",
            tools / "RCAEval",
            tools / "venv/bin/python",
            count=count,
            dataset=dataset,
            network_focus=network_focus,
        )
        private_directory(staged)
        private_create(
            staged / "receipt.json",
            {
                "dataset_revision": REVISION,
                "dataset": dataset,
                "case_count": len(mapping),
                "excluded_prior_sources": len(excluded),
                "overlaps": 0,
                **({"operation_focus": True} if operation_focus else {}),
                **(
                    {"network_focus": True, "excluded_train_ticket_sources": len(previous_tt)}
                    if network_focus
                    else {}
                ),
            },
        )
        staged.rename(destination)
    return {"status": "HOLDOUT_PREPARED", "cases": count, "overlap": 0}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paired", action="store_true")
    parser.add_argument("--references", action="store_true")
    parser.add_argument("--train-ticket-count", choices=(10, 20), type=int)
    parser.add_argument("--network-focus", action="store_true")
    parser.add_argument("--tail-focus", action="store_true")
    parser.add_argument("--guarded-focus", action="store_true")
    parser.add_argument("--operation-focus", action="store_true")
    args = parser.parse_args()
    try:
        print(
            json.dumps(
                prepare_holdout(
                    ROOT,
                    paired=args.paired,
                    references=args.references,
                    train_ticket_count=args.train_ticket_count,
                    network_focus=args.network_focus,
                    tail_focus=args.tail_focus,
                    guarded_focus=args.guarded_focus,
                    operation_focus=args.operation_focus,
                ),
                sort_keys=True,
            )
        )
    except Exception as exc:  # noqa: BLE001 - selected sources remain evaluator-only
        print(json.dumps({"status": "HOLDOUT_BLOCKED", "error_class": type(exc).__name__}))
        raise SystemExit(2) from None
