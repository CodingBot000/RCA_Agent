"""Offline StateGraph orchestration with injected scripted reasoning."""

import hashlib
import json
import math
from copy import deepcopy
from dataclasses import asdict, dataclass
from typing import Any, Protocol, TypedDict

import pyarrow.compute as pc
import pyarrow.parquet as pq
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from rca_agent.contracts import RCAResult
from rca_agent.model_broker import BrokerFailure
from rca_agent.multi_evidence import SIGNALS, build_bundle, bundle_arguments, verify_hypotheses
from rca_agent.telemetry import TelemetryTools, metric_peak_key


@dataclass(frozen=True)
class Limits:
    max_tool_calls: int
    max_iterations: int

    def __post_init__(self):
        if (
            type(self.max_tool_calls) is not int
            or type(self.max_iterations) is not int
            or min(self.max_tool_calls, self.max_iterations) < 1
        ):
            raise ValueError("explicit positive limits are required")


@dataclass(frozen=True)
class ObservationLimits:
    max_records: int
    max_chars: int

    def __post_init__(self):
        if (
            type(self.max_records) is not int
            or not 1 <= self.max_records <= 100
            or type(self.max_chars) is not int
            or self.max_chars < 1
        ):
            raise ValueError("explicit positive observation limits are required")


@dataclass(frozen=True)
class Failure:
    reason: str
    status: str = "failed"


@dataclass(frozen=True)
class CaseContext:
    case_id: str
    candidates: tuple[str, ...]
    services: tuple[str, ...]
    start: int
    end: int

    @classmethod
    def from_tools(cls, tools: TelemetryTools) -> "CaseContext":
        path = tools.case / "metrics.parquet"
        if path.is_symlink() or not path.is_file():
            raise ValueError("metrics data unavailable")
        bounds = pc.min_max(pq.read_table(path, columns=["time"])["time"]).as_py()
        if bounds["min"] is None or bounds["max"] is None:
            raise ValueError("metrics time range unavailable")
        return cls(
            tools.task.case_id,
            tools.task.candidates,
            tuple(sorted(tools.services)),
            int(bounds["min"]),
            int(bounds["max"]) + 1,
        )


def initial_metric_query(context: CaseContext, indicator=None) -> dict:
    indicator = context.candidates[0] if indicator is None else indicator
    if indicator not in context.candidates:
        raise ValueError("unapproved initial indicator")
    return {
        "kind": "metrics",
        "service": indicator.split("_", 1)[0],
        "start": context.start,
        "end": context.end,
        "limit": 1,
        "indicator": indicator,
    }


def initial_signal_queries(
    context: CaseContext, max_records: int, *, evidence_review=False, anchor=None, indicator=None
) -> tuple[dict, ...]:
    metric = {**initial_metric_query(context, indicator), "limit": max_records}
    shared = {k: v for k, v in metric.items() if k not in {"kind", "indicator"}}
    if evidence_review:
        metric["contrast"] = True
        if anchor is not None:
            shared["anchor"] = anchor
    return metric, {"kind": "logs", **shared}, {"kind": "traces", **shared}


def metric_peak_time(context: CaseContext, rows, indicator=None) -> int:
    indicator = initial_metric_query(context, indicator)["indicator"]
    if not rows or any(
        set(row) != {"time", indicator}
        or type(row["time"]) is not int
        or not context.start <= row["time"] < context.end
        or type(row[indicator]) not in (int, float)
        or not math.isfinite(row[indicator])
        for row in rows
    ):
        raise ValueError("invalid peak review sample")
    return min(rows, key=lambda row: metric_peak_key(row, indicator))["time"]


@dataclass(frozen=True)
class Observation:
    case_id: str
    source: str
    call_id: str
    evidence_id: str
    arguments: dict[str, Any]
    records: tuple[dict[str, Any], ...]
    truncated: bool


class Reasoner(Protocol):
    def investigate(self, history: tuple[dict, ...], context: CaseContext) -> dict | None: ...
    def hypothesize(self, history: tuple[dict, ...], context: CaseContext) -> list[dict]: ...


class ScriptedReasoner:
    """Offline scripted queries and hypotheses; `$latest` references a successful call."""

    def __init__(self, queries: list[dict], hypotheses: list[dict]):
        self._queries = deepcopy(queries)
        self._hypotheses = deepcopy(hypotheses)

    def investigate(self, history: tuple[dict, ...], candidates: tuple[str, ...]) -> dict | None:
        return deepcopy(self._queries[len(history)]) if len(history) < len(self._queries) else None

    def hypothesize(self, history: tuple[dict, ...], candidates: tuple[str, ...]) -> list[dict]:
        latest = next(
            (
                item["evidence_id"]
                for item in reversed(history)
                if item.get("status") == "ok" and item.get("evidence_id")
            ),
            None,
        )
        hypotheses = deepcopy(self._hypotheses)
        for hypothesis in hypotheses:
            hypothesis["evidence_ids"] = [
                latest if eid == "$latest" else eid for eid in hypothesis.get("evidence_ids", [])
            ]
            for claim in hypothesis.get("claims", []):
                if claim.get("evidence_id") == "$latest":
                    claim["evidence_id"] = latest
                if claim.get("value") == "$observed":
                    obs = next(
                        (
                            item.get("observation")
                            for item in reversed(history)
                            if item.get("evidence_id") == claim.get("evidence_id")
                        ),
                        None,
                    )
                    index, field = claim.get("record_index"), claim.get("field")
                    if (
                        obs
                        and type(index) is int
                        and 0 <= index < len(obs.records)
                        and field in obs.records[index]
                    ):
                        claim["value"] = obs.records[index][field]

        return hypotheses


class State(TypedDict):
    history: list[dict]
    hypotheses: list[dict]
    calls: int
    iterations: int
    failure: str
    result: RCAResult | None
    evidence: list[str]


def run_agent(
    tools: TelemetryTools,
    reasoner: Reasoner,
    limits: Limits,
    observation_limits: ObservationLimits,
    *,
    seed_metrics: bool = False,
    three_signals: bool = False,
    evidence_review: bool = False,
    review_indicator: str | None = None,
    multi_review: bool = False,
    expanded_metrics: bool = False,
    reference_claims: bool | str = False,
    network_selection: bool | str = False,
    baseline_end: int | None = None,
) -> dict[str, Any]:
    """No network/model calls; reasoning and tools are supplied by the caller."""
    if (
        not isinstance(tools, TelemetryTools)
        or not isinstance(limits, Limits)
        or not isinstance(observation_limits, ObservationLimits)
    ):
        raise TypeError("TelemetryTools, Limits and ObservationLimits required")
    if (evidence_review and not three_signals) or (review_indicator and not evidence_review):
        raise ValueError("evidence review requires three initial signals")
    if multi_review and (not three_signals or review_indicator is not None):
        raise ValueError("multi-candidate review requires its own three-signal selection")
    if expanded_metrics and not multi_review:
        raise ValueError("expanded metrics require multi-candidate review")
    if reference_claims and not expanded_metrics:
        raise ValueError("claim references require expanded metrics")
    if network_selection and reference_claims != "bound":
        raise ValueError("network selection requires bound claims")
    if baseline_end is not None and reference_claims != "bound":
        raise ValueError("explicit reference end requires bound claims")
    budget_limits = getattr(reasoner, "execution_limits", None)
    if callable(budget_limits):
        allowed_calls, allowed_iterations = budget_limits()
        if limits.max_tool_calls > allowed_calls or limits.max_iterations > allowed_iterations:
            metadata = reasoner.public_summary()
            metadata["failure"] = "execution_limit_mismatch"
            return {
                "history": [],
                "hypotheses": [],
                "calls": 0,
                "iterations": 0,
                "failure": "execution_limit_mismatch",
                "result": None,
                "evidence": [],
                "failure_envelope": Failure("execution_limit_mismatch"),
                "model_metadata": metadata,
            }
    try:
        context = CaseContext.from_tools(tools)
    except (OSError, ValueError, KeyError):
        return {
            "history": [],
            "hypotheses": [],
            "calls": 0,
            "iterations": 0,
            "failure": "case_context_error",
            "result": None,
            "evidence": [],
            "failure_envelope": Failure("case_context_error"),
            "model_metadata": (
                {**reasoner.public_summary(), "failure": "case_context_error"}
                if callable(getattr(reasoner, "public_summary", None))
                else None
            ),
        }
    registry = tools.registry
    # Never allow evidence that pre-dates this run to authorize a result.
    observed: dict[str, str] = {}
    observations: dict[str, Observation] = {}

    def execute_query(s: State, request: dict, iteration: int, bundle_rows=None):
        if s["calls"] >= limits.max_tool_calls:
            return {"failure": "tool_call_limit", "iterations": iteration}
        calls = s["calls"] + 1
        try:
            if not isinstance(request, dict):
                raise TypeError("invalid query")
            kind = request.get("kind")
            method = {
                "metrics": tools.query_metrics,
                "logs": tools.query_logs,
                "traces": tools.query_traces,
            }.get(kind)
            if method is None:
                raise ValueError("unknown tool")
            args = {k: v for k, v in request.items() if k != "kind"}
            response = (
                method(case_id=tools.task.case_id, **args)
                if bundle_rows is None
                else tools.record_bundle(kind, args, bundle_rows)
            )
            record = {
                "kind": kind,
                "call_id": response.call_id,
                "status": response.status,
                "arguments": args,
                "evidence_id": response.evidence_id,
            }
            if response.status == "ok" and response.evidence_id:
                entry = registry._records.get(response.evidence_id)
                if (
                    entry is None
                    or entry.case_id != context.case_id
                    or entry.call_id != response.call_id
                    or entry.source != kind
                    or hashlib.sha256(entry.content.encode()).hexdigest() != response.evidence_id
                ):
                    raise ValueError("invalid observation provenance")
                content = json.loads(entry.content)
                if (
                    content.get("records") != list(response.records)
                    or content.get("call_id") != response.call_id
                    or content.get("source") != kind
                    or any(
                        content.get(field) != args.get(field)
                        for field in (
                            "service",
                            "start",
                            "end",
                            "contrast",
                            "anchor",
                            "multi_review",
                            "expanded_metrics",
                            "reference_claims",
                        )
                    )
                    or content.get("truncated") != response.truncated
                ):
                    raise ValueError("observation does not match registry")
                rows = []
                for row in response.records:
                    if len(rows) >= observation_limits.max_records:
                        break
                    candidate = [*rows, row]
                    if (
                        len(json.dumps(candidate, ensure_ascii=False, allow_nan=False))
                        > observation_limits.max_chars
                    ):
                        break
                    rows = candidate
                if not rows:
                    return {
                        "iterations": iteration,
                        "calls": calls,
                        "history": [*s["history"], record],
                        "failure": "observation_limit",
                    }
                observation = Observation(
                    context.case_id,
                    kind,
                    response.call_id,
                    response.evidence_id,
                    deepcopy(args),
                    tuple(deepcopy(rows)),
                    response.truncated or len(rows) < len(response.records),
                )
                observations[response.evidence_id] = observation
                record["observation"] = observation
                observed[response.evidence_id] = response.call_id
            return {
                "iterations": iteration,
                "calls": calls,
                "history": [*s["history"], record],
                "failure": "tool_error" if response.status == "error" else "",
            }
        except Exception:  # noqa: BLE001 - reasoner/tool boundary returns a failure envelope
            return {
                "iterations": iteration,
                "calls": calls,
                "history": [*s["history"], {"status": "error", "evidence_id": None}],
                "failure": "tool_error",
            }

    def seed(s: State):
        result = execute_query(s, initial_metric_query(context), s["iterations"])
        if not result["failure"] and not result["history"][-1].get("observation"):
            result["failure"] = "seed_evidence_unavailable"
        return result

    def collect_signals(s: State):
        if multi_review:
            if limits.max_tool_calls < len(SIGNALS):
                return {"failure": "tool_call_limit"}
            try:
                bundle = build_bundle(
                    tools.case,
                    context,
                    observation_limits.max_records,
                    expanded=expanded_metrics,
                    network_selection=network_selection,
                    baseline_end=baseline_end,
                )
            except (ValueError, OSError, KeyError, TypeError):
                return {"failure": "seed_evidence_unavailable"}
            args = bundle_arguments(
                context,
                observation_limits.max_records,
                expanded=expanded_metrics,
                references=reference_claims,
            )
            state = s
            for kind in SIGNALS:
                updates = execute_query(
                    state, {"kind": kind, **args}, s["iterations"], bundle[kind]
                )
                if updates["failure"]:
                    return updates
                state = {**state, **updates}
            return updates
        requests = initial_signal_queries(
            context,
            observation_limits.max_records,
            evidence_review=evidence_review,
            indicator=review_indicator,
        )
        if limits.max_tool_calls < len(requests):
            return {"failure": "tool_call_limit"}
        state = s
        updates = {}
        anchor = None
        for request in requests:
            if anchor is not None:
                request = {**request, "anchor": anchor}
            updates = execute_query(state, request, state["iterations"])
            if updates["failure"]:
                return updates
            observation = updates["history"][-1].get("observation")
            if observation is None:
                return {**updates, "failure": "seed_evidence_unavailable"}
            if evidence_review and observation.source == "metrics":
                try:
                    anchor = metric_peak_time(context, observation.records, review_indicator)
                except ValueError:
                    return {**updates, "failure": "invalid_observation"}
            state = {**state, **updates}
        return updates

    def investigation(s: State):
        if s["iterations"] >= limits.max_iterations:
            return {"failure": "iteration_limit"}
        iteration = s["iterations"] + 1
        try:
            request = reasoner.investigate(tuple(deepcopy(s["history"])), context)
        except BrokerFailure as exc:
            return {"failure": exc.reason, "iterations": iteration}
        except Exception:  # noqa: BLE001 - reasoner/tool boundary returns a failure envelope
            return {"failure": "reasoner_error", "iterations": iteration}
        if request is None:
            return {"iterations": iteration, "failure": ""}
        return execute_query(s, request, iteration)

    def hypothesis(s: State):
        try:
            h = reasoner.hypothesize(tuple(deepcopy(s["history"])), context)
            if not isinstance(h, list):
                raise TypeError("invalid hypotheses")
            return {"hypotheses": h}
        except BrokerFailure as exc:
            return {"failure": exc.reason}
        except Exception:  # noqa: BLE001 - reasoner/tool boundary returns a failure envelope
            return {"failure": "reasoner_error"}

    def validation(s: State):
        valid = bool(s["hypotheses"])
        used = []
        for h in s["hypotheses"]:
            if (
                not isinstance(h, dict)
                or h.get("candidate") not in tools.task.candidates
                or not isinstance(h.get("evidence_ids"), list)
                or not h["evidence_ids"]
                or not isinstance(h.get("explanation"), str)
                or not h["explanation"].strip()
            ):
                valid = False
                break
            for eid in h["evidence_ids"]:
                record = registry._records.get(eid) if isinstance(eid, str) else None
                if (
                    record is None
                    or eid not in observed
                    or record.case_id != tools.task.case_id
                    or record.call_id != observed[eid]
                    or hashlib.sha256(record.content.encode()).hexdigest() != eid
                ):
                    valid = False
                    break
                used.append(eid)
            claims = h.get("claims")
            if not isinstance(claims, list) or not claims:
                valid = False
                break
            for claim in claims:
                if not isinstance(claim, dict) or set(claim) != {
                    "evidence_id",
                    "record_index",
                    "field",
                    "value",
                }:
                    valid = False
                    break
                eid = claim["evidence_id"]
                obs = observations.get(eid) if isinstance(eid, str) else None
                index = claim["record_index"]
                field = claim["field"]
                if (
                    obs is None
                    or eid not in h["evidence_ids"]
                    or type(index) is not int
                    or not 0 <= index < len(obs.records)
                    or not isinstance(field, str)
                    or field not in obs.records[index]
                    or type(obs.records[index][field]) is not type(claim["value"])
                    or obs.records[index][field] != claim["value"]
                ):
                    valid = False
                    break
        failure = ""
        if valid and multi_review:
            try:
                verify_hypotheses(s["hypotheses"], [asdict(o) for o in observations.values()])
            except ValueError:
                valid = False
        if (evidence_review or multi_review) and not s["hypotheses"]:
            failure = "empty_hypotheses"
        elif not valid and multi_review:
            failure = "evidence_validation_failed"
        elif not valid and three_signals:
            failure = "invalid_or_insufficient_evidence"
        elif not valid:
            failure = (
                "tool_call_limit"
                if s["calls"] >= limits.max_tool_calls
                else (
                    "iteration_limit"
                    if s["iterations"] >= limits.max_iterations
                    else "invalid_or_insufficient_evidence"
                )
            )
        return {"evidence": used if valid else [], "failure": failure}

    def ranking(s: State):
        calls = [
            {"name": x["kind"], "arguments": x["arguments"], "result_summary": x["status"]}
            for x in s["history"]
            if "kind" in x and "arguments" in x
        ]
        raw = {
            "case_id": tools.task.case_id,
            "ranking": [
                {k: h[k] for k in ("candidate", "explanation", "evidence_ids")}
                for h in s["hypotheses"]
            ],
            "tool_calls": calls,
        }
        status, result = registry.finalize(raw, tools.task)
        return {"result": result, "failure": "" if status == "ok" else status}

    def failure(s: State):
        return {"result": None}

    graph = StateGraph(State)
    for name, node in (
        ("investigation", investigation),
        ("hypothesis", hypothesis),
        ("validation", validation),
        ("ranking", ranking),
        ("failure", failure),
    ):
        graph.add_node(name, node)
    if three_signals:
        graph.add_node("collect_signals", collect_signals)
        graph.add_edge(START, "collect_signals")
        graph.add_conditional_edges(
            "collect_signals", lambda s: "failure" if s["failure"] else "hypothesis"
        )
    elif seed_metrics:
        graph.add_node("seed", seed)
        graph.add_edge(START, "seed")
        graph.add_conditional_edges(
            "seed", lambda s: "failure" if s["failure"] else "investigation"
        )
    else:
        graph.add_edge(START, "investigation")
    graph.add_conditional_edges(
        "investigation", lambda s: "failure" if s["failure"] else "hypothesis"
    )
    graph.add_conditional_edges("hypothesis", lambda s: "failure" if s["failure"] else "validation")
    graph.add_conditional_edges(
        "validation",
        lambda s: (
            "investigation"
            if s["failure"]
            and not three_signals
            and s["iterations"] < limits.max_iterations
            and s["calls"] < limits.max_tool_calls
            else ("failure" if s["failure"] else "ranking")
        ),
    )
    graph.add_conditional_edges("ranking", lambda s: "failure" if s["failure"] else END)
    graph.add_edge("failure", END)
    initial = {
        "history": [],
        "hypotheses": [],
        "calls": 0,
        "iterations": 0,
        "failure": "",
        "result": None,
        "evidence": [],
    }
    begin_run = getattr(reasoner, "begin_run", None)
    end_run = getattr(reasoner, "end_run", None)
    if callable(begin_run) and (not callable(end_run) or not begin_run()):
        metadata = reasoner.public_summary()
        metadata["failure"] = "concurrency_limit"
        return {
            **initial,
            "failure": "concurrency_limit",
            "failure_envelope": Failure("concurrency_limit"),
            "model_metadata": metadata,
        }
    try:
        with tracing_context(enabled=False):
            state = graph.compile().invoke(
                initial, config={"recursion_limit": 5 * limits.max_iterations + 10}
            )
    finally:
        if callable(begin_run) and callable(end_run):
            end_run()
    metadata = None
    summary = getattr(reasoner, "public_summary", None)
    if callable(summary):
        raw_summary = summary()
        metadata = {
            k: raw_summary[k]
            for k in (
                "provider",
                "model",
                "code_version",
                "calls",
                "input_tokens",
                "output_tokens",
                "total_tokens",
                "cost_usd",
                "failure",
            )
        }
        if state["failure"]:
            metadata["failure"] = state["failure"]
    return {
        **state,
        "failure_envelope": Failure(state["failure"]) if state["failure"] else None,
        "model_metadata": metadata,
    }
