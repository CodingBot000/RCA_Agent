"""Local official scoring, isolated from model execution."""

import json
import os
import stat
import subprocess
import tempfile
from pathlib import Path

from rca_agent.contracts import RCAInput, RCAResult, read_jsonl
from rca_agent.local_pilot import digest, private_create, private_read
from rca_agent.phase1 import load_task
from rca_agent.rcaeval_compat import (
    OFFICIAL_COMMIT,
    _official_check,
    official_to_input,
    validate_bindings,
    validate_official_blind,
)

SCORER = """
import json, socket, sys
from RCAEval.agent.predictions import evaluate, load_answers, load_predictions
with socket.socket() as probe:
    try:
        probe.connect(('127.0.0.1', 1))
    except PermissionError:
        pass
    else:
        raise RuntimeError('scorer network policy missing')
answers = load_answers(sys.argv[1])
predictions = load_predictions(sys.argv[2], [a['case_id'] for a in answers])
summary, rows = evaluate(answers, predictions)
print(json.dumps({'summary': summary, 'cases': rows}, allow_nan=False))
"""


def official_score(tools, answers, predictions):
    source = tools / "RCAEval"
    python = tools / "venv/bin/python"
    _official_check(source)
    result = subprocess.run(
        [
            "sandbox-exec",
            "-p",
            "(version 1)(allow default)(deny network*)",
            str(python),
            "-B",
            "-s",
            "-c",
            SCORER,
            str(answers),
            str(predictions),
        ],
        cwd=source,
        env={"PYTHONPATH": str(source), "OPENBLAS_NUM_THREADS": "1"},
        timeout=60,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def verify_scorer(tools):
    with tempfile.TemporaryDirectory(prefix="rca-score-check-") as temp:
        root = Path(temp)
        answers = root / "answers.jsonl"
        answers.write_text(
            "".join(
                json.dumps(
                    {
                        "case_id": str(i),
                        "service": "api",
                        "indicator": "cpu",
                        "fault": "cpu",
                        "n_candidate_services": 2,
                        "n_candidate_indicators": 3,
                        "answer_in_candidates": True,
                        "indicator_in_candidates": True,
                    }
                )
                + "\n"
                for i in range(3)
            )
        )
        predictions = root / "predictions.jsonl"
        predictions.write_text(
            '{"case_id":"0","ranks":["api_cpu"]}\n'
            '{"case_id":"1","ranks":["db_cpu","db_mem","api_cpu"]}\n'
        )
        summary = official_score(tools, answers, predictions)["summary"]
        if summary["n_predicted"] != 2 or any(
            summary[level]["AC@1"] != 1 / 3 or summary[level]["AC@3"] != 2 / 3
            for level in ("service", "indicator")
        ):
            raise ValueError("official scorer verification failed")


def _official_rank(candidate, task):
    candidate = candidate.strip().lower()
    if candidate in task.candidates:
        return candidate
    if candidate.endswith("_latency-90"):
        normalized = candidate.removesuffix("-90")
        if normalized in task.candidates:
            return normalized
    if candidate.endswith("_latency-50"):
        # The official export drops p50. Preserve the service rank without p90 credit.
        service = candidate.split("_", 1)[0].replace("-db", "")
        if service in task.candidates:
            return service
    raise ValueError("candidate has no official representation")


def checked_ranks(artifact, case_id, official_task, *, phase_task=None):
    task = official_to_input(official_task, case_id)
    observations = [item["observation"] for item in artifact["history"]]
    if (
        [item["source"] for item in observations] != ["metrics", "logs", "traces"]
        or any(item["case_id"] != case_id or not item["records"] for item in observations)
        or artifact["failure"]
    ):
        raise ValueError("invalid evaluation evidence")
    evidence = [
        {"id": item["evidence_id"], "content": "validated runtime observation"}
        for item in observations
    ]
    scoped_task = RCAInput.parse(
        {
            "case_id": case_id,
            "candidates": list((phase_task or task).candidates),
            "evidence": evidence,
        }
    )
    result = RCAResult.parse(artifact["result"], scoped_task)
    return [_official_rank(rank.candidate, task) for rank in result.ranking]


def scoring_inputs(root, holdout=None, *, count=20, dataset="RE2-OB"):
    """Check scoring layout without reading real answers or mappings."""
    blind = root / "phase1-data/official-blind-private-v2"
    evaluator = root / "phase1-data/official-evaluator-private-v2"
    if holdout is not None:
        blind, evaluator = holdout / "official-blind", holdout / "evaluator"
    info = evaluator.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("unsafe evaluator directory")
    if dataset not in {"RE2-OB", "RE2-TT"}:
        raise ValueError("unapproved scoring dataset")
    for name in (dataset.lower() + ".answers.jsonl", "id-map.json", "selection.json"):
        info = (evaluator / name).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("unsafe evaluator input")
    validate_official_blind(blind, count=count)
    if dataset == "RE2-TT":
        manifest = json.loads((blind / "manifest.json").read_text())
        if manifest.get("dataset") != "re2-tt" or any(
            not case.startswith("re2-tt-v2-") for case in manifest["case_ids"]
        ):
            raise ValueError("Train Ticket scoring manifest mismatch")
    return blind, evaluator


def score_batch(root, directory, tools, finish, plan, *, finish_path=None, holdout=None):
    """Open real answers only after the host's immutable terminal record exists."""
    if finish != private_read(finish_path or directory / "finished.json") or finish[
        "status"
    ] not in {
        "COMPLETE",
        "STOPPED",
    }:
        raise ValueError("evaluation is not sealed")
    count = len(plan["cases"])
    dataset = plan.get("dataset", "RE2-OB")
    blind, evaluator = scoring_inputs(root, holdout, count=count, dataset=dataset)
    mapping = json.loads((evaluator / "id-map.json").read_text())
    selection = json.loads((evaluator / "selection.json").read_text())
    answer_path = evaluator / (dataset.lower() + ".answers.jsonl")
    answers = read_jsonl(answer_path)
    if dataset == "RE2-TT" and any(answer.get("dataset") != "re2-tt" for answer in answers):
        raise ValueError("Train Ticket answers differ from the evaluation dataset")
    validate_bindings(mapping, selection, answers, count=count, dataset=dataset)
    manifest = json.loads((blind / "manifest.json").read_text())["case_ids"]
    phase_to_official = {item["phase_id"]: item["official_id"] for item in mapping}
    if [item["case_id"] for item in answers] != manifest or set(phase_to_official) != {
        case["case_id"] for case in plan["cases"]
    }:
        raise ValueError("evaluation sample mismatch")
    predictions = []
    cases = {case["case_id"]: case for case in plan["cases"]}
    for outcome in finish["outcomes"]:
        if outcome["status"] != "LIVE_COMPLETED":
            continue
        case_id = outcome["case_id"]
        path = directory / outcome["artifact"]
        if digest(path) != outcome["artifact_digest"]:
            raise ValueError("evaluation result changed")
        artifact = private_read(path)
        official_id = phase_to_official[case_id]
        task = json.loads((blind / "cases" / official_id / "task.json").read_text())
        phase_task = None
        if holdout is not None:
            phase_case = holdout / "blind" / case_id
            if digest(phase_case / "task.json") != cases[case_id]["files"]["task.json"]:
                raise ValueError("frozen blind task changed")
            phase_task = load_task(phase_case)
        ranks = checked_ranks(artifact, case_id, task, phase_task=phase_task)
        predictions.append({"case_id": official_id, "ranks": ranks})
    with tempfile.TemporaryDirectory(prefix="rca-score-", dir=directory) as temp:
        path = Path(temp) / "predictions.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in predictions))
        scored = official_score(tools, answer_path, path)
    private_create(directory / "score.json", {"official_commit": OFFICIAL_COMMIT, **scored})
    return scored["summary"]
