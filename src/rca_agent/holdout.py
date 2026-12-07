"""Explicit evaluator-only preparation of a fresh RE2-OB holdout."""

import json
import tempfile
from pathlib import Path

from rca_agent.development import private_json, source_identities
from rca_agent.local_pilot import ROOT, private_create, private_directory
from rca_agent.phase1 import (
    CASE_PATTERN,
    REVISION,
    export_blind,
    prepare,
    validate_blind,
    validate_private_sample,
)
from rca_agent.rcaeval_compat import build_export

NEW_HOLDOUT = Path("phase1-data/re2-ob-heldout-v3")
PAIRED_HOLDOUT = Path("phase1-data/re2-ob-heldout-v4")
REFERENCE_HOLDOUT = Path("phase1-data/re2-ob-heldout-v5")
REFERENCE_COUNT = 10
BOUND_HOLDOUT = Path("phase1-data/re2-tt-bound-holdout-v1")


def prepare_holdout(root, *, paired=False, references=False, train_ticket_count=None):
    if sum((paired, references, train_ticket_count is not None)) > 1:
        raise ValueError("choose one holdout scope")
    relative = REFERENCE_HOLDOUT if references else (PAIRED_HOLDOUT if paired else NEW_HOLDOUT)
    count = REFERENCE_COUNT if references else 20
    dataset = "RE2-OB"
    if train_ticket_count is not None:
        if train_ticket_count not in {10, 20}:
            raise ValueError("invalid Train Ticket cohort size")
        count, dataset, relative = train_ticket_count, "RE2-TT", BOUND_HOLDOUT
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
    if not all(CASE_PATTERN.fullmatch(case) for case in excluded):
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
        )
        private = staged / "private"
        mapping, _ = validate_private_sample(private, count=count, dataset=dataset)
        if {row["source_case"] for row in mapping} & excluded:
            raise ValueError("prior source selected")
        blind = staged / "blind"
        export_blind(private / "raw", blind, count=count, dataset=dataset)
        validate_blind(blind, count=count)
        build_export(
            private,
            staged / "official-blind",
            staged / "evaluator",
            tools / "RCAEval",
            tools / "venv/bin/python",
            count=count,
            dataset=dataset,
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
    args = parser.parse_args()
    try:
        print(
            json.dumps(
                prepare_holdout(
                    ROOT,
                    paired=args.paired,
                    references=args.references,
                    train_ticket_count=args.train_ticket_count,
                ),
                sort_keys=True,
            )
        )
    except Exception as exc:  # noqa: BLE001 - selected sources remain evaluator-only
        print(json.dumps({"status": "HOLDOUT_BLOCKED", "error_class": type(exc).__name__}))
        raise SystemExit(2) from None
