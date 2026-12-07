import json
from copy import deepcopy
from decimal import Decimal

import httpx
import pytest

from rca_agent.docker_integration import validate_evaluation_artifact
from rca_agent.egress_proxy import validate_http
from rca_agent.ipc_protocol import (
    EvidenceValidationError,
    IPCError,
    validate_model_payload,
    validate_response,
)
from rca_agent.llm_reasoner import (
    Hypotheses,
    ReferenceHypotheses,
    hypothesis_type,
    model_instruction,
    resolve_reference_response,
)
from rca_agent.model_broker import Pricing
from rca_agent.multi_evidence import bound_claim_options
from rca_agent.openai_provider import OpenAIProvider

METRIC_ID = "a" * 64


def sample():
    context = {
        "case_id": "sample",
        "start": 100,
        "end": 105,
        "services": ["api", "db"],
        "candidates": ["api_cpu", "api_mem", "db_cpu"],
    }
    arguments = {
        "start": 100,
        "end": 105,
        "limit": 3,
        "multi_review": True,
        "expanded_metrics": True,
        "reference_claims": True,
    }
    observations = [
        {
            "source": source,
            "case_id": "sample",
            "evidence_id": eid * 64,
            "call_id": eid * 32,
            "arguments": dict(arguments),
            "truncated": True,
            "records": [record],
        }
        for source, eid, record in (
            (
                "metrics",
                "a",
                {
                    "candidate": "api_cpu",
                    "observed_value": 1.0,
                    "alternative_1_candidate": "api_mem",
                    "alternative_1_observed_value": 2.0,
                },
            ),
            ("logs", "b", {"candidate": "api_cpu", "available": False}),
            ("traces", "c", {"candidate": "api_cpu", "available": True, "duration": 5}),
        )
    ]
    payload = {
        "phase": "hypothesize",
        "context": context,
        "observations": observations,
        "instruction": model_instruction(observations),
        "schema": ReferenceHypotheses.model_json_schema(),
    }
    hypothesis = {
        "candidate": "api_cpu",
        "explanation": "candidate-local evidence",
        "claims": [{"evidence_id": "metrics", "record_index": 0, "field": "observed_value"}],
    }
    return payload, {"hypotheses": [hypothesis]}


def exchange(payload, data):
    metadata = {
        "provider": "fake",
        "model": "ipc-fixture",
        "code_version": "ipc-test",
        "calls": 1,
        "input_tokens": 10,
        "output_tokens": 10,
        "total_tokens": 20,
        "cost_usd": "0.02",
        "failure": "",
    }
    return (
        {"version": 1, "type": "request", "request_id": "a" * 32, "payload": payload},
        {
            "version": 1,
            "type": "response",
            "request_id": "a" * 32,
            "content": json.dumps(data),
            "metadata": metadata,
            "case_metadata": metadata,
        },
    )


def test_reference_resolves_exact_value_and_hosts_checked_artifact():
    payload, data = sample()
    response = exchange(payload, data)
    validate_model_payload(payload)
    validate_response(*response)
    (ranking,) = resolve_reference_response(payload, data)
    assert ranking["evidence_ids"] == [METRIC_ID]
    assert type(ranking["claims"][0]["value"]) is float and ranking["claims"][0]["value"] == 1.0
    assert "value" not in data["hypotheses"][0]["claims"][0]
    artifact = {
        "result": {
            "case_id": "sample",
            "ranking": [
                {key: ranking[key] for key in ("candidate", "explanation", "evidence_ids")}
            ],
        },
        "history": [{"observation": item} for item in payload["observations"]],
    }
    validate_evaluation_artifact(artifact, response)
    artifact["result"]["ranking"][0]["evidence_ids"] = ["b" * 64]
    with pytest.raises(IPCError, match="differs"):
        validate_evaluation_artifact(artifact, response)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"record_index": 1}, "evidence_row_invalid"),
        ({"field": "baseline_value"}, "evidence_field_invalid"),
        ({"field": "alternative_1_observed_value"}, "evidence_candidate_mismatch"),
    ],
)
def test_reference_retains_candidate_and_field_validation(change, error):
    payload, data = sample()
    data["hypotheses"][0]["claims"][0].update(change)
    with pytest.raises(EvidenceValidationError, match=error):
        validate_response(*exchange(payload, data))


@pytest.mark.parametrize(
    "change",
    [
        {"value": 1.0},
        {"record_index": True},
        {"record_index": -1},
        {"record_index": 3},
        {"evidence_id": "f" * 64},
        {"field": "missing"},
        {"evidence_id": "logs"},
    ],
)
def test_reference_output_schema_rejects_model_supplied_value_and_invalid_index(change):
    payload, data = sample()
    data["hypotheses"][0]["claims"][0].update(change)
    with pytest.raises(IPCError, match="invalid model response"):
        validate_response(*exchange(payload, data))


def test_reference_cannot_use_observations_from_another_case():
    payload, data = sample()
    payload["observations"][0]["case_id"] = "other"
    with pytest.raises(EvidenceValidationError, match="evidence_reference_invalid"):
        validate_response(*exchange(payload, data))


def test_only_reference_contract_eliminates_number_type_mismatch():
    payload, canonical = sample()
    old = deepcopy(payload)
    for observation in old["observations"]:
        observation["arguments"].pop("reference_claims")
    old["schema"] = Hypotheses.model_json_schema()
    old["instruction"] = model_instruction(old["observations"])
    output = deepcopy(canonical)
    output["hypotheses"][0]["evidence_ids"] = [METRIC_ID]
    output["hypotheses"][0]["claims"][0]["evidence_id"] = METRIC_ID
    output["hypotheses"][0]["claims"][0]["value"] = 1
    validate_model_payload(old)
    with pytest.raises(EvidenceValidationError, match="evidence_type_mismatch"):
        validate_response(*exchange(old, output))
    validate_response(*exchange(payload, canonical))


def test_alternative_reference_is_mapped_to_original_evidence_id():
    payload, data = sample()
    hypothesis = data["hypotheses"][0]
    hypothesis["candidate"] = "api_mem"
    hypothesis["claims"][0]["field"] = "alternative_1_observed_value"
    validate_response(*exchange(payload, data))
    (result,) = resolve_reference_response(payload, data)
    assert result["claims"][0]["evidence_id"] == METRIC_ID
    assert type(result["claims"][0]["value"]) is float and result["claims"][0]["value"] == 2.0


def bound_sample(case_id="sample"):
    payload, _ = sample()
    observations = payload["observations"]
    payload["context"]["case_id"] = case_id
    for item in observations:
        item["case_id"] = case_id
        item["arguments"]["reference_claims"] = "bound"
    options = bound_claim_options(observations)
    payload["schema"] = hypothesis_type(observations).model_json_schema()
    payload["instruction"] = model_instruction(observations)
    alias = next(key for key, item in options.items() if item["candidate"] == "api_mem")
    return payload, {"hypotheses": [{"claim_id": alias, "explanation": "fixture"}]}


def test_bound_id_recovers_the_matching_candidate_and_alternative_field():
    payload, data = bound_sample()
    validate_model_payload(payload)
    validate_response(*exchange(payload, data))
    (rank,) = resolve_reference_response(payload, data)
    assert rank["candidate"] == "api_mem"
    assert rank["claims"] == [
        {
            "evidence_id": METRIC_ID,
            "record_index": 0,
            "field": "alternative_1_observed_value",
            "value": 2.0,
        }
    ]


def test_bound_id_rejects_other_case_and_separate_candidate_override():
    payload, data = bound_sample()
    _, other_response = bound_sample("different")
    with pytest.raises(IPCError, match="invalid model response"):
        validate_response(*exchange(payload, other_response))
    data["hypotheses"][0]["candidate"] = "api_cpu"
    with pytest.raises(IPCError, match="invalid model response"):
        validate_response(*exchange(payload, data))


def test_bound_id_keeps_distinct_service_ranking_guard():
    payload, data = bound_sample()
    options = bound_claim_options(payload["observations"])
    data["hypotheses"].append(
        {
            "claim_id": next(
                key for key, item in options.items() if item["candidate"] == "api_cpu"
            ),
            "explanation": "same service",
        }
    )
    with pytest.raises(EvidenceValidationError, match="evidence_rank_invalid"):
        validate_response(*exchange(payload, data))


@pytest.mark.parametrize("bound", [False, True])
def test_count_and_completion_use_the_same_closed_reference_schema(bound):
    payload, data = bound_sample() if bound else sample()
    requests = []

    def mock(request):
        body = json.loads(request.content)
        requests.append(body)
        validate_http(
            "count" if request.url.path.endswith("input_tokens") else "complete",
            {"method": request.method, "url": str(request.url), "body": body},
        )
        if request.url.path.endswith("input_tokens"):
            return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": 10})
        return httpx.Response(
            200,
            json={
                "object": "response",
                "id": "resp_fixture",
                "created_at": 0,
                "model": "gpt-6-luna",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "id": "msg_fixture",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {"type": "output_text", "text": json.dumps(data), "annotations": []}
                        ],
                    }
                ],
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "total_tokens": 15,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0},
                },
            },
        )

    p = OpenAIProvider(
        transport=httpx.MockTransport(mock), pricing=Pricing(Decimal("0.01"), Decimal("0.02"))
    )
    prepared = p.prepare(payload, model="gpt-6-luna", max_output_tokens=2000)
    assert p.input_upper_bound(prepared) == 10
    assert json.loads(p.complete(prepared).content) == data
    common = ("text", "input", "instructions", "model")
    assert all(requests[0][k] == requests[1][k] for k in common)
    defs = requests[0]["text"]["format"]["schema"]["$defs"]
    if bound:
        claim = defs["BoundHypothesis"]
        options = bound_claim_options(payload["observations"])
        assert set(claim["required"]) == {"claim_id", "explanation"}
        assert claim["additionalProperties"] is False
        assert set(claim["properties"]["claim_id"]["enum"]) == options.keys()
        assert json.loads(requests[0]["input"])["claim_options"] == options
        forged = deepcopy(requests[0])
        data = json.loads(forged["input"])
        next(iter(data["claim_options"].values()))["record_index"] = 2
        forged["input"] = json.dumps(data)
        with pytest.raises(ValueError, match="unapproved claim options"):
            validate_http(
                "count",
                {
                    "method": "POST",
                    "url": "https://api.openai.com/v1/responses/input_tokens",
                    "body": forged,
                },
            )
        return
    claim = defs["ClaimReference"]
    assert claim["additionalProperties"] is False
    assert set(claim["required"]) == {"evidence_id", "record_index", "field"}
