import copy
import json
from decimal import Decimal

import httpx
import pytest

from rca_agent.egress_proxy import validate_http
from rca_agent.llm_reasoner import MODEL_INSTRUCTION, QUERY
from rca_agent.model_broker import Pricing
from rca_agent.openai_provider import OpenAIProvider


def envelope(operation):
    seen = []

    def handler(request):
        seen.append(
            {"method": request.method, "url": str(request.url), "body": json.loads(request.content)}
        )
        return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": 10})

    provider = OpenAIProvider(
        transport=httpx.MockTransport(handler), pricing=Pricing(Decimal(0), Decimal(0))
    )
    request = provider.prepare(
        {
            "instruction": MODEL_INSTRUCTION,
            "schema": QUERY.json_schema(),
            "phase": "investigate",
            "context": {
                "case_id": "synthetic",
                "services": ["api"],
                "candidates": ["api_cpu"],
                "start": 1,
                "end": 2,
            },
            "observations": [],
        },
        model="gpt-6-luna",
        max_output_tokens=1000,
    )
    if operation == "count":
        provider.input_upper_bound(request)
    else:
        provider.complete(request)
    return seen[0]


@pytest.mark.parametrize("operation", ["count", "complete"])
def test_sdk_requests_accepted_by_proxy(operation):
    assert validate_http(operation, envelope(operation)).startswith("/v1/responses")


@pytest.mark.parametrize(
    "change",
    ["ip", "host", "port", "scheme", "schema", "store", "tools", "extra", "stream", "operation"],
)
def test_proxy_rejects_unapproved_request(change):
    data = copy.deepcopy(envelope("complete"))
    if change == "ip":
        data["url"] = "https://127.0.0.1/v1/responses"
    elif change == "host":
        data["url"] = "https://example.invalid/v1/responses"
    elif change == "port":
        data["url"] = "https://api.openai.com:8443/v1/responses"
    elif change == "scheme":
        data["url"] = "http://api.openai.com/v1/responses"
    elif change == "schema":
        data["body"]["text"] = {}
    elif change == "store":
        data["body"]["store"] = True
    elif change == "tools":
        data["body"]["tools"] = [{"type": "web_search"}]
    elif change == "extra":
        data["body"]["headers"] = {"Authorization": "secret-canary"}
    elif change == "stream":
        data["body"]["stream"] = True
    with pytest.raises(ValueError):
        validate_http("count" if change == "operation" else "complete", data)


def proxy_state(tmp_path, cost="10", uncertain=False):
    from dataclasses import replace

    from rca_agent.docker_integration import fixture_budget
    from rca_agent.egress_proxy import EgressProxy, ProxyModelProvider
    from rca_agent.model_broker import OfflineBroker

    proxy = EgressProxy.__new__(EgressProxy)
    proxy.counts = {}
    proxy.spent = set()
    proxy.count_calls = 0
    proxy.blocked = False
    proxy.calls = proxy.models = 0
    proxy.pricing = Pricing(Decimal(".001"), Decimal(".002"))
    proxy.path = tmp_path / "audit.json"
    proxy.ledger = OfflineBroker(
        ProxyModelProvider(proxy),
        provider_name="egress-mock",
        model="gpt-6-luna",
        code_version="tls-proxy",
        budget=replace(fixture_budget("none"), max_cost_usd=Decimal(cost)),
        pricing=proxy.pricing,
    )
    sent = []

    def forward(operation, data):
        sent.append(operation)
        if operation == "count":
            return {"status": 200, "body": {"input_tokens": 10}}
        if uncertain:
            raise TimeoutError("private-body-must-not-be-logged")
        return {
            "status": 200,
            "body": {
                "status": "completed",
                "usage": {"input_tokens": 10, "output_tokens": 50, "total_tokens": 60},
            },
        }

    proxy.forward = forward
    # Only the ledger audit location is redirected for offline unit tests.
    import rca_agent.egress_proxy as module

    return proxy, sent, module


def test_proxy_independent_budget_blocks_before_network(tmp_path, monkeypatch):
    from rca_agent.model_broker import BrokerFailure

    proxy, sent, module = proxy_state(tmp_path, cost=".001")
    real = module.Path
    monkeypatch.setattr(
        module,
        "Path",
        lambda path: (
            tmp_path / "ledger.json" if str(path) == "/proxychannel/ledger.json" else real(path)
        ),
    )
    proxy("count", envelope("count"))
    with pytest.raises(BrokerFailure, match="cost_limit"):
        proxy("complete", envelope("complete"))
    assert sent == ["count"] and proxy.blocked


def test_uncertain_proxy_request_cannot_be_reauthorized(tmp_path, monkeypatch):
    from rca_agent.model_broker import BrokerFailure

    proxy, sent, module = proxy_state(tmp_path, uncertain=True)
    real = module.Path
    monkeypatch.setattr(
        module,
        "Path",
        lambda path: (
            tmp_path / "ledger.json" if str(path) == "/proxychannel/ledger.json" else real(path)
        ),
    )
    proxy("count", envelope("count"))
    with pytest.raises(BrokerFailure):
        proxy("complete", envelope("complete"))
    with pytest.raises(ValueError, match="blocked"):
        proxy("count", envelope("count"))
    assert sent == ["count", "complete"] and proxy.blocked and proxy.ledger.blocked


def test_successful_proxy_request_is_spent_for_new_ids(tmp_path, monkeypatch):
    proxy, sent, module = proxy_state(tmp_path)
    real = module.Path
    monkeypatch.setattr(
        module,
        "Path",
        lambda path: (
            tmp_path / "ledger.json" if str(path) == "/proxychannel/ledger.json" else real(path)
        ),
    )
    proxy("count", envelope("count"))
    proxy("complete", envelope("complete"))
    with pytest.raises(ValueError, match="spent"):
        proxy("count", envelope("count"))
    assert sent == ["count", "complete"] and proxy.ledger.summary()["cost_usd"] == "0.110"


def test_proxy_error_and_count_bodies_cannot_reflect_credentials():
    from rca_agent.egress_proxy import sanitize_upstream

    raw = {
        "error": {
            "message": "private-api-credential-canary",
            "api_key": "private-api-credential-canary",
        }
    }
    assert "private-api-credential-canary" not in json.dumps(sanitize_upstream("count", 401, raw))
    count = {
        "object": "response.input_tokens",
        "input_tokens": 10,
        "diagnostic": "private-api-credential-canary",
    }
    assert sanitize_upstream("count", 200, count) == {
        "object": "response.input_tokens",
        "input_tokens": 10,
    }
    with pytest.raises(ValueError):
        sanitize_upstream("count", 200, {"input_tokens": 10})


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (401, "invalid_api_key", "HTTP_401"),
        (403, "permission_denied", "HTTP_403"),
        (404, "model_not_found", "MODEL_NOT_FOUND"),
        (404, "route_not_found", "HTTP_ERROR"),
        (429, "insufficient_quota", "API_QUOTA_EXCEEDED"),
        (429, "rate_limit_exceeded", "HTTP_429"),
    ],
)
def test_provider_failures_have_fixed_diagnostics_without_echoing_metadata(status, code, expected):
    from rca_agent.egress_proxy import sanitize_upstream, upstream_error_code

    body = {"error": {"code": code, "message": "synthetic-private-detail"}}
    assert upstream_error_code(status, body) == expected
    assert sanitize_upstream("count", status, body) == {"error": {"type": "upstream_http_error"}}


@pytest.mark.parametrize("timeout", [20, 0.25])
def test_explicit_http_timeout_reaches_socket_and_total_deadline(tmp_path, monkeypatch, timeout):
    import socket

    from rca_agent import egress_proxy as module

    seen = {}
    client, peer = socket.socketpair()

    class Connection:
        def __init__(self, *args):
            self.timeout = 1  # PinnedTLS constructor default must not override operator settings.
            self.sock = client

        def request(self, *args, **kwargs):
            seen["socket_timeout"] = self.timeout

        def getresponse(self):
            return self

        status = 200

        def read(self, maximum):
            return b'{"object":"response.input_tokens","input_tokens":10}'

        def close(self):
            self.sock.close()

    class Deadline:
        def __init__(self, seconds, stop):
            seen["total_deadline"] = seconds

        def start(self):
            pass

        def cancel(self):
            pass

    monkeypatch.setattr(module, "PinnedTLS", Connection)
    monkeypatch.setattr(module.threading, "Timer", Deadline)
    proxy = module.EgressProxy.__new__(module.EgressProxy)
    proxy.ip, proxy.port, proxy.context = "127.0.0.1", 8443, None
    proxy.calls = proxy.models = 0
    proxy.path = tmp_path / "audit.json"
    proxy.forward_timeout = timeout
    try:
        assert proxy.forward("count", envelope("count"))["body"]["input_tokens"] == 10
        assert seen == {"socket_timeout": timeout, "total_deadline": timeout}
    finally:
        client.close()
        peer.close()
