"""Authenticated offline Docker RCA pipeline; no live provider entry point."""

import argparse
import hashlib
import json
import secrets
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from rca_agent.docker_probe import docker
from rca_agent.graph import (
    CaseContext,
    ObservationLimits,
    initial_metric_query,
    initial_signal_queries,
    metric_peak_time,
)
from rca_agent.integrated_worker import IDENTITY, MAXIMUM
from rca_agent.ipc_protocol import IPCError, ReplayCache, validate_request, validate_response
from rca_agent.ipc_runner import ExecutionCounters, FrameReader, FrameWriter, IPCConfig
from rca_agent.llm_reasoner import _parse_json, resolve_reference_response
from rca_agent.model_broker import Budget, Pricing
from rca_agent.multi_evidence import (
    NETWORK_SELECTIONS,
    SIGNALS,
    build_bundle,
    bundle_arguments,
    uses_claim_references,
)
from rca_agent.telemetry import EvidenceRegistry, TelemetryTools

IMAGE = "rca-offline:phase4b3b"


def source_hash():
    digest = hashlib.sha256()
    for path in sorted(Path(__file__).parent.glob("*.py")):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def fixture_budget(fault):
    # Synthetic test settings only. Never an approved live budget.
    return Budget(
        3,
        1,
        1,
        9 if fault == "token_limit" else 100,
        3000,
        4000,
        Decimal(".001") if fault == "cost_limit" else Decimal(10),
        1,
        0,
        1000,
        3,
    )


def stage_blind(destination, source=None, case_id=None):
    if source is None:
        case_id = "re2-ob-v2-" + "a" * 32
        case = destination / case_id
        case.mkdir(parents=True)
        (case / "task.json").write_text(
            json.dumps(
                {
                    "case_id": case_id,
                    "candidates": ["api_cpu"],
                    "evidence": [{"id": "base", "content": "synthetic"}],
                }
            )
        )
        pq.write_table(
            pa.table({"time": [100, 101], "api_cpu": [1.0, 2.0]}), case / "metrics.parquet"
        )
    else:
        from rca_agent.phase1 import BLIND_CASE_ID_PATTERN

        if not case_id or not BLIND_CASE_ID_PATTERN.fullmatch(case_id):
            raise ValueError("invalid case")
        root = Path(source).resolve()
        original = root / case_id
        if original.is_symlink():
            raise ValueError("case symlink forbidden")
        case = destination / case_id
        case.mkdir(parents=True)
        for name in ("task.json", "metrics.parquet"):
            path = original / name
            if name == "metrics.parquet" and not path.exists():
                path = original / "metrics.csv"
                if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
                    raise ValueError("independent metrics source required")
                from pyarrow import csv

                pq.write_table(csv.read_csv(path), case / name)
            else:
                if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
                    raise ValueError("independent blind files required")
                shutil.copyfile(path, case / name)
    task_path = case / "task.json"
    raw_task = json.loads(task_path.read_text())
    if "candidate_indicators" in raw_task and "candidates" not in raw_task:
        # Adapt only approved opaque candidates and case ID. Do not pass dataset metadata,
        # sampling details, injection time, paths, or any evaluator mapping to the Agent.
        task_path.write_text(
            json.dumps(
                {
                    "case_id": raw_task["case_id"],
                    "candidates": raw_task["candidate_indicators"],
                    "evidence": [{"id": "blind-task", "content": "offline blind task context"}],
                }
            )
        )
    if source is not None:
        for signal in ("logs", "traces"):
            path = original / (signal + ".parquet")
            if not path.exists():
                continue
            if path.is_symlink() or path.stat().st_nlink != 1:
                raise ValueError("unsafe signal file")
            shutil.copyfile(path, case / path.name)
    # Docker Desktop needs directories traversable by the non-root Agent only in this staging tree.
    destination.chmod(0o755)
    case.chmod(0o755)
    for path in case.iterdir():
        path.chmod(0o444)
    tools = TelemetryTools(destination, case_id, EvidenceRegistry(case_id))
    context = json.loads(json.dumps(asdict(CaseContext.from_tools(tools))))
    return case_id, context


def validate_role(info, role, volume, blind, proxy_volume=None):
    uid = {"worker": "10001:10002", "broker": "10002:10002", "agent": "10003:10003"}[role]
    host = info["HostConfig"]
    mounts = info["Mounts"]
    if (
        info["Config"]["User"] != uid
        or host["NetworkMode"] != "none"
        or set(info["NetworkSettings"]["Networks"]) != {"none"}
        or not host["ReadonlyRootfs"]
        or host["CapDrop"] != ["ALL"]
        or host.get("CapAdd")
        or host.get("Privileged")
        or host.get("PortBindings")
        or "no-new-privileges" not in host["SecurityOpt"]
    ):
        raise ValueError("unsafe role configuration")
    if role == "worker" and proxy_volume is not None:
        extra = [m for m in mounts if m["Destination"] == "/proxychannel"]
        if (
            len(extra) != 1
            or extra[0]["Type"] != "volume"
            or extra[0]["Name"] != proxy_volume
            or extra[0]["RW"]
        ):
            raise ValueError("unsafe Proxy channel mount")
        mounts = [m for m in mounts if m["Destination"] != "/proxychannel"]
    if len(mounts) != 1:
        raise ValueError("unexpected mount")
    mount = mounts[0]
    if role == "agent":
        if (
            mount["Type"] != "bind"
            or mount["Source"] != str(blind)
            or mount["Destination"] != "/blind"
            or mount["RW"]
        ):
            raise ValueError("unsafe Agent mount")
    elif (
        mount["Type"] != "volume"
        or mount["Name"] != volume
        or mount["Destination"] != "/channel"
        or mount["RW"] != (role == "worker")
    ):
        raise ValueError("unsafe channel mount")


def validate_ready(message):
    expected = {"private_unavailable", "tcp_denied", "agent_channel_absent", "agent_auth_absent"}
    if (
        set(message) != {"type", "checks"}
        or message["type"] != "ready"
        or not isinstance(message["checks"], dict)
        or set(message["checks"]) != expected
        or any(type(v) is not bool or not v for v in message["checks"].values())
    ):
        raise IPCError("invalid isolation status")


def safe_failure(message, fault, *, max_calls=3):
    from rca_agent.public_report import SAFE_REASONS

    if (
        set(message)
        != {"type", "reason", "calls", "channel_failure", "ledger_failure", "settled_usage"}
        or message["type"] != "error"
        or message["reason"] != "broker_failed"
        or type(message["calls"]) is not int
        or not 0 <= message["calls"] <= max_calls
        or message["channel_failure"]
        not in {"", "socket_path", "peer_identity", "response_auth", "worker_result"}
        or message["ledger_failure"] not in SAFE_REASONS
    ):
        raise IPCError("invalid failure status")
    usage = message["settled_usage"]
    if (
        not isinstance(usage, dict)
        or set(usage) != {"input_tokens", "output_tokens", "total_tokens", "cost_usd"}
        or any(
            type(usage[k]) is not int or usage[k] < 0
            for k in ("input_tokens", "output_tokens", "total_tokens")
        )
        or usage["total_tokens"] != usage["input_tokens"] + usage["output_tokens"]
    ):
        raise IPCError("invalid settled usage")
    cost = Decimal(usage["cost_usd"])
    if not cost.is_finite() or cost < 0:
        raise IPCError("invalid settled cost")
    usage = {**usage, "cost_usd": str(cost)}
    return {
        "status": "EXPECTED_FAILURE" if fault != "none" else "BLOCKED",
        "fault": fault,
        "live": "LIVE_BLOCKED",
        "calls": message["calls"],
        "channel_failure": message["channel_failure"],
        "ledger_failure": message["ledger_failure"],
        "settled_usage": usage,
        "usage_status": "UNAVAILABLE"
        if message["ledger_failure"]
        in {"usage_unavailable", "timeout_usage_unknown", "input_estimate_unavailable"}
        else "CONFIRMED",
    }


def validate_audit(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"http_calls", "model_calls"}
        or any(type(n) is not int or not 0 <= n <= 32 for n in value.values())
    ):
        raise IPCError("invalid mock audit")


def validate_seed(request, context):
    expected = initial_metric_query(CaseContext(**context))
    expected.pop("kind")
    payload = request["payload"]
    observations = payload["observations"]
    if (
        payload["phase"] != "investigate"
        or len(observations) != 1
        or observations[0]["source"] != "metrics"
        or observations[0]["arguments"] != expected
        or len(observations[0]["records"]) != 1
    ):
        raise IPCError("invalid initial evidence")


def validate_three_signals(request, context, max_records, *, evidence_review=False, indicator=None):
    payload = request["payload"]
    rows = payload["observations"]
    if payload["phase"] != "hypothesize" or len(rows) != 3:
        raise IPCError("expected three initial observations")
    case = CaseContext(**context)
    anchor = None
    if evidence_review:
        try:
            anchor = metric_peak_time(case, rows[0]["records"], indicator)
        except ValueError:
            raise IPCError("invalid reviewed metric observation") from None
    expected = initial_signal_queries(
        case, max_records, evidence_review=evidence_review, anchor=anchor, indicator=indicator
    )
    for observation, query in zip(rows, expected, strict=True):
        arguments = {key: value for key, value in query.items() if key != "kind"}
        if (
            observation["source"] != query["kind"]
            or observation["case_id"] != context["case_id"]
            or observation["arguments"] != arguments
            or not 1 <= len(observation["records"]) <= max_records
        ):
            raise IPCError("invalid initial observation")


def blind_file_hashes(case):
    hashes = {}
    for name in ("task.json", "metrics.parquet", "logs.parquet", "traces.parquet"):
        path = case / name
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("unsafe evaluation input")
        with path.open("rb") as source:
            hashes[name] = hashlib.file_digest(source, "sha256").hexdigest()
    return hashes


def validate_bundle(request, context, maximum, bundle, *, expanded=False, references=False):
    payload = request["payload"]
    observations = payload["observations"]
    args = bundle_arguments(
        CaseContext(**context), maximum, expanded=expanded, references=references
    )
    if payload["phase"] != "hypothesize" or tuple(o["source"] for o in observations) != SIGNALS:
        raise IPCError("invalid multi-candidate request")
    for observation in observations:
        rows = bundle[observation["source"]]
        content = {
            "source": observation["source"],
            "call_id": observation["call_id"],
            **args,
            "records": rows,
            "truncated": True,
        }
        digest = hashlib.sha256(
            json.dumps(content, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
        ).hexdigest()
        if (
            observation["case_id"] != context["case_id"]
            or observation["arguments"] != args
            or observation["records"] != rows
            or observation["truncated"] is not True
            or observation["evidence_id"] != digest
        ):
            raise IPCError("multi-candidate observations changed")


def validate_evaluation_artifact(message, exchange):
    """Bind successful private rankings to the observations and validated model response."""
    result = message["result"]
    if result is None:
        return
    if exchange is None:
        raise IPCError("evaluation artifact without model response")
    request, response = exchange
    payload = request["payload"]
    observed = [row.get("observation") for row in message["history"]]
    data = _parse_json(response["content"])
    hypotheses = (
        resolve_reference_response(payload, data)
        if uses_claim_references(payload["observations"])
        else data["hypotheses"]
    )
    rankings = [{k: h[k] for k in ("candidate", "explanation", "evidence_ids")} for h in hypotheses]
    if (
        observed != payload["observations"]
        or result["case_id"] != payload["context"]["case_id"]
        or not rankings
        or result["ranking"] != rankings
    ):
        raise IPCError("evaluation artifact differs from model exchange")


def run_session(
    fault="none",
    blind_source=None,
    case_id=None,
    *,
    extension=None,
    all_signals=False,
    private_output=None,
    runtime=None,
    seed_metrics=False,
    three_signals=False,
    evidence_review=False,
    evaluation_case=None,
):
    if fault not in {
        "none",
        "count_failure",
        "token_limit",
        "cost_limit",
        "delay",
        "unknown_usage",
        "worker_stop",
        "bad_auth",
        "bad_ipc",
        "symlink",
        "wrong_permissions",
        "imposter",
        "uds_replay",
    }:
        raise ValueError("unknown fault")
    if runtime is not None and fault != "none":
        raise ValueError("faults forbidden in live execution")
    if evidence_review and not three_signals:
        raise ValueError("evidence review requires three initial signals")
    review_indicator = None
    multi_review = False
    expanded_metrics = False
    network_selection = False
    baseline_end = None
    reference_claims = False
    if evaluation_case is not None:
        if not evidence_review or case_id != evaluation_case["case_id"]:
            raise ValueError("invalid evaluation case binding")
        multi_review = evaluation_case.get("multi_review") is True
        expanded_metrics = evaluation_case.get("expanded_metrics") is True
        reference_claims = evaluation_case.get("reference_claims", False)
        network_selection = evaluation_case.get("network_selection", False)
        baseline_end = evaluation_case.get("baseline_end")
        if baseline_end is not None and (
            type(baseline_end) is not int or reference_claims != "bound"
        ):
            raise ValueError("explicit reference end requires bound claims")
        if (
            type(network_selection) is not bool and network_selection not in NETWORK_SELECTIONS
        ) or (network_selection and reference_claims != "bound"):
            raise ValueError("network selection requires bound claims")
        if (
            reference_claims is not False
            and reference_claims is not True
            and reference_claims != "bound"
        ):
            raise ValueError("invalid claim reference mode")
        review_indicator = evaluation_case.get("indicator")
        if expanded_metrics and not multi_review:
            raise ValueError("expanded metrics require multi-candidate review")
        if reference_claims and not expanded_metrics:
            raise ValueError("claim references require expanded metrics")
        if not multi_review and review_indicator is None:
            raise ValueError("missing evaluation indicator")
    if runtime is not None and (
        extension is None or getattr(extension, "production", False) is not True
    ):
        raise ValueError("live runtime cannot use a Mock or missing deployment")
    identity = runtime.identity if runtime is not None else IDENTITY
    all_signals = all_signals or three_signals
    expected_mock_calls = 1 if three_signals else (4 if seed_metrics else 6) if all_signals else 2
    started = time.monotonic()
    prefix = "rca-e2e-" + uuid.uuid4().hex
    volume = prefix + "-channel"
    names = []
    processes = []
    volume_created = False
    result = None
    try:
        image_info = json.loads(docker("image", "inspect", IMAGE))[0]
        if image_info["Config"].get("Labels", {}).get("org.rca.source") != source_hash():
            raise ValueError("rebuild offline image after source changes")
        image = image_info["Id"]
        volume_created = True
        docker(
            "volume",
            "create",
            "--driver",
            "local",
            "--opt",
            "type=tmpfs",
            "--opt",
            "device=tmpfs",
            "--opt",
            "o=size=1m,uid=10001,gid=10002,mode=0750",
            volume,
        )
        with tempfile.TemporaryDirectory(prefix="rca-e2e-") as tmp:
            root = Path(tmp)
            blind = root / "blind"
            case_id, context = stage_blind(blind, blind_source, case_id)
            if evaluation_case is not None and (
                blind_file_hashes(blind / case_id) != evaluation_case["files"]
                or (not multi_review and review_indicator not in context["candidates"])
            ):
                raise ValueError("evaluation case changed")
            private = []
            for label in ("answer", "mapping", "key"):
                path = root / label
                path.write_text("synthetic-only")
                private.append(str(path))
            b = runtime.case_budget if runtime is not None else fixture_budget(fault)
            if all_signals and runtime is None:
                b = replace(b, max_calls=7, max_tool_calls=3, max_iterations=3)
            if evaluation_case is not None and "output_tokens" in evaluation_case:
                cap = evaluation_case["output_tokens"]
                if runtime is None:
                    b = replace(b, output_tokens_per_call=cap)
                elif b.output_tokens_per_call != cap:
                    raise ValueError("evaluation output limit changed")
            total = runtime.total_budget if runtime is not None else b
            if three_signals and min(b.max_tool_calls, total.max_tool_calls) < 3:
                raise ValueError("three initial queries require three tool calls")
            seed_rows = (
                runtime.observation_limits.max_records
                if runtime is not None
                else (5 if evidence_review else 1)
            )
            bundle = (
                build_bundle(
                    blind / case_id,
                    CaseContext(**context),
                    seed_rows,
                    expanded=expanded_metrics,
                    network_selection=network_selection,
                    baseline_end=baseline_end,
                )
                if multi_review
                else None
            )
            common = {
                "case_id": case_id,
                "case_budget": {**asdict(b), "max_cost_usd": str(b.max_cost_usd)},
                "total_budget": {**asdict(total), "max_cost_usd": str(total.max_cost_usd)},
                "private_paths": private,
                "fault": fault,
                "all_signals": all_signals,
                "signals": ["metrics", "logs", "traces"] if all_signals else ["metrics"],
                "private_artifact": private_output is not None,
                "seed_metrics": seed_metrics,
                "three_signals": three_signals,
                "evidence_review": evidence_review,
                "review_indicator": review_indicator,
                "multi_review": multi_review,
                "expanded_metrics": expanded_metrics,
                "reference_claims": reference_claims,
                "network_selection": network_selection,
                "baseline_end": baseline_end,
            }
            if runtime is not None:
                common.update(runtime.public_role_config())
            auth = {"session": secrets.token_hex(16), "key": secrets.token_hex(32)}
            if extension is not None:
                extension.signals = common["signals"]
                extension.start(private, total)
            endpoints = {}
            for role in ("worker", "broker", "agent"):
                name = prefix + "-" + role
                names.append(name)
                uid = {"worker": "10001:10002", "broker": "10002:10002", "agent": "10003:10003"}[
                    role
                ]
                args = [
                    "create",
                    "-i",
                    "--name",
                    name,
                    "--network",
                    "none",
                    "--read-only",
                    "--user",
                    uid,
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--pids-limit",
                    "64",
                    "--memory",
                    "512m",
                    "--cpus",
                    "1",
                    "--log-driver",
                    "none",
                ]
                if role == "agent":
                    args += ["--mount", f"type=bind,src={blind},dst=/blind,readonly"]
                else:
                    args += [
                        "--mount",
                        f"type=volume,src={volume},dst=/channel"
                        + (",readonly" if role == "broker" else ""),
                    ]
                if role == "worker" and extension is not None:
                    args += [
                        "--mount",
                        f"type=volume,src={extension.volume},dst=/proxychannel,readonly",
                    ]
                docker(*args, image, "python", "-B", "-m", "rca_agent.integrated_worker", role)
                validate_role(
                    json.loads(docker("inspect", name))[0],
                    role,
                    volume,
                    blind,
                    extension.volume if extension is not None else None,
                )
                proc = subprocess.Popen(
                    ["docker", "start", "--attach", "--interactive", name],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    bufsize=0,
                )
                processes.append(proc)
                reader, writer = FrameReader(proc.stdout, MAXIMUM), FrameWriter(proc.stdin, MAXIMUM)
                config = {**common, **(auth if role != "agent" else {})}
                if role == "worker":
                    config["audit_path"] = "/channel/audit.json"
                    if extension is not None:
                        config["egress"] = extension.credentials
                if fault == "bad_auth" and role == "broker":
                    config["key"] = "00" * 32
                writer.write(config, 5)
                ready = reader.read(15)
                validate_ready(ready)
                endpoints[role] = (reader, writer)
                if role == "broker" and fault == "none":
                    docker(
                        "exec",
                        name,
                        "python",
                        "-c",
                        "import os,errno;\ntry: os.rename('/channel/worker.sock','/channel/stolen.sock')\nexcept OSError as e: assert e.errno in (errno.EROFS,errno.EACCES,errno.EPERM)\nelse: raise SystemExit(1)",
                    )
                    code = """
import sys,socket,json
from rca_agent.secure_uds import Credentials
from rca_agent.ipc_protocol import encode_frame
config=json.loads(sys.stdin.readline()); c=Credentials(config['session'],bytes.fromhex(config['key']))
body={'session':c.session,'id':'d'*32,'sequence':0,'operation':'count','data':{}}
with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as conn:
 conn.settimeout(2);conn.connect('/channel/worker.sock')
 try:
  conn.sendall(encode_frame(c.sign(body,'request'),262144)); response=conn.recv(4096)
 except (ConnectionResetError,BrokenPipeError): response=b''
 assert response==b''
print('wrong_uid_denied')
"""
                    check = subprocess.run(
                        [
                            "docker",
                            "exec",
                            "--interactive",
                            "--user",
                            "10004:10002",
                            name,
                            "python",
                            "-c",
                            code,
                        ],
                        input=json.dumps(auth) + "\n",
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=True,
                    )
                    if check.stdout.strip() != "wrong_uid_denied":
                        raise IPCError("peer UID test failed")

                if role == "worker":
                    docker(
                        "exec",
                        name,
                        "python",
                        "-c",
                        "import os,time;\nfor i in range(30):\n if os.path.exists('/channel/worker.sock'): break\n time.sleep(.1)\nelse: raise SystemExit(1)",
                    )
                    if fault == "symlink":
                        docker(
                            "exec",
                            name,
                            "python",
                            "-c",
                            "import os;os.rename('/channel/worker.sock','/channel/real.sock');os.symlink('real.sock','/channel/worker.sock')",
                        )
                    if fault == "wrong_permissions":
                        docker(
                            "exec",
                            name,
                            "python",
                            "-c",
                            "import os;os.chmod('/channel/worker.sock',0o666)",
                        )
                    if fault == "imposter":
                        docker(
                            "exec",
                            name,
                            "python",
                            "-c",
                            "import os;os.rename('/channel/worker.sock','/channel/real.sock')",
                        )
                        docker(
                            "exec",
                            "--detach",
                            name,
                            "python",
                            "-c",
                            "import socket,os;s=socket.socket(socket.AF_UNIX);s.bind('/channel/worker.sock');os.chmod('/channel/worker.sock',0o660);s.listen();c,_=s.accept();c.recv(262144);c.sendall(b'{\"mac\":\"wrong\"}\\n');c.close()",
                        )
                        docker(
                            "exec",
                            name,
                            "python",
                            "-c",
                            "import os,time;\nfor i in range(30):\n if os.path.exists('/channel/worker.sock'): break\n time.sleep(.1)\nelse: raise SystemExit(1)",
                        )
                    if fault == "worker_stop":
                        docker("kill", name)
            ar, aw = endpoints["agent"]
            br, bw = endpoints["broker"]
            cache = ReplayCache(8)
            cfg = IPCConfig(
                MAXIMUM,
                8,
                8,
                1,
                5,
                b,
                total,
                ObservationLimits(1, 4000),
                Pricing(Decimal(".001"), Decimal(".002")),
            )
            counters = ExecutionCounters(cfg)
            unique = transmitted = 0
            last_metadata = None
            evaluation_exchange = None
            seeded = False
            for _ in range(
                (2 * total.max_calls + 3)
                if runtime is not None
                else (10 if (all_signals or private_output is not None) else 8)
            ):
                if runtime is not None and getattr(extension, "failed", False):
                    raise IPCError("DNS guardian failed")
                if runtime is not None and time.monotonic() - started > runtime.session_timeout:
                    raise IPCError("session deadline")
                timeout = (
                    min(
                        b.timeout_seconds + 5,
                        runtime.session_timeout - (time.monotonic() - started),
                    )
                    if runtime is not None
                    else 10
                )
                message = ar.read(timeout)
                if message.get("type") == "artifact":
                    if private_output is None or set(message) != {
                        "type",
                        "result",
                        "history",
                        "model_metadata",
                        "failure",
                    }:
                        raise IPCError("unexpected private artifact")
                    from rca_agent.private_artifact import write_artifact

                    if evaluation_case is not None:
                        validate_evaluation_artifact(message, evaluation_exchange)
                    write_artifact(private_output, message)
                    continue
                if message.get("type") == "done":
                    if runtime is not None:
                        from rca_agent.public_report import SAFE_REASONS

                        if message.get("success") is False:
                            if (
                                set(message) != {"type", "success", "failure"}
                                or message["failure"] not in SAFE_REASONS
                            ):
                                raise IPCError("invalid failure envelope")
                            result = {
                                "status": "ANALYSIS_FAILED",
                                "failure_type": message["failure"],
                                "live": "AUTHORIZED_RUN",
                                "calls": unique,
                                "settled_usage": {
                                    k: last_metadata[k]
                                    for k in (
                                        "input_tokens",
                                        "output_tokens",
                                        "total_tokens",
                                        "cost_usd",
                                    )
                                }
                                if last_metadata is not None
                                else None,
                                "usage_status": "CONFIRMED"
                                if last_metadata is not None
                                else "UNAVAILABLE",
                                "tool_calls": sum(counters.tool_calls.values()),
                                "iterations": sum(counters.iterations.values()),
                                "signals_observed": (
                                    ["logs", "metrics", "traces"] if three_signals else ["metrics"]
                                )
                                if seeded
                                else [],
                            }
                            break
                        if (
                            set(message)
                            != {"type", "success", "calls", "replay_equal", "signals_observed"}
                            or message["success"] is not True
                            or type(message["calls"]) is not int
                            or message["calls"] != unique
                            or transmitted != unique
                            or not isinstance(message["signals_observed"], list)
                            or any(
                                s not in ("metrics", "logs", "traces")
                                for s in message["signals_observed"]
                            )
                        ):
                            raise IPCError("invalid live result")
                        result = {
                            "status": "LIVE_COMPLETED",
                            "live": "AUTHORIZED_RUN",
                            "mode": "LIVE",
                            "calls": unique,
                            "settled_usage": {
                                k: last_metadata[k]
                                for k in (
                                    "input_tokens",
                                    "output_tokens",
                                    "total_tokens",
                                    "cost_usd",
                                )
                            },
                            "usage_status": "CONFIRMED",
                            "pricing": "conservative-token-upper-cost",
                            "tool_calls": sum(counters.tool_calls.values()),
                            "iterations": sum(counters.iterations.values()),
                            "signals_observed": message["signals_observed"],
                        }
                        break

                    if (
                        set(message)
                        != {"type", "success", "replay_equal", "calls", "signals_observed"}
                        or message["success"] is not True
                        or message["replay_equal"] is not True
                        or type(message["calls"]) is not int
                        or message["calls"] != expected_mock_calls
                        or unique != expected_mock_calls
                        or transmitted != expected_mock_calls + 1
                        or message["signals_observed"]
                        != (["logs", "metrics", "traces"] if all_signals else ["metrics"])
                    ):
                        raise IPCError("graph or replay failed")
                    result = {
                        "status": "PASS",
                        "live": "LIVE_BLOCKED",
                        "calls": message["calls"],
                        "unique_requests": unique,
                        "transmissions": transmitted,
                        "roles_isolated": True,
                        "signals_observed": message["signals_observed"],
                        "mode": "OFFLINE_MOCK",
                        "settled_usage": {
                            k: last_metadata[k]
                            for k in ("input_tokens", "output_tokens", "total_tokens", "cost_usd")
                        },
                        "usage_status": "CONFIRMED",
                        "pricing": "synthetic-test-only",
                        "tool_calls": sum(counters.tool_calls.values()),
                        "iterations": sum(counters.iterations.values()),
                    }
                    break
                validate_request(message)
                if message["payload"]["context"] != context:
                    raise IPCError("unapproved context")
                if seed_metrics and not seeded:
                    validate_seed(message, context)
                    counters.tool_calls[case_id] = 1
                    seeded = True
                previous = cache.lookup(message)
                if three_signals and previous is None:
                    if seeded:
                        raise IPCError("only one model request is allowed in this trial")
                    if multi_review:
                        validate_bundle(
                            message,
                            context,
                            seed_rows,
                            bundle,
                            expanded=expanded_metrics,
                            references=reference_claims,
                        )
                    else:
                        validate_three_signals(
                            message,
                            context,
                            seed_rows,
                            evidence_review=evidence_review,
                            indicator=review_indicator,
                        )
                    counters.tool_calls[case_id] = 3
                    seeded = True
                if previous is None:
                    counters.begin(message)
                bw.write({"invalid": "frame"} if fault == "bad_ipc" else message, 5)
                response = br.read((b.timeout_seconds + 5) if runtime is not None else 6)
                if response.get("type") == "error":
                    result = safe_failure(response, fault, max_calls=total.max_calls)
                    if private_output is not None:
                        from rca_agent.private_artifact import write_artifact

                        write_artifact(
                            private_output,
                            {"type": "broker_failure", "request": message, "failure": result},
                        )
                    if runtime is not None:
                        result["status"] = "ANALYSIS_FAILED"
                        result["live"] = "AUTHORIZED_RUN"
                    break
                try:
                    validate_response(message, response, identity=identity)
                except IPCError:
                    if evaluation_case is None or runtime is None or private_output is None:
                        raise
                    from rca_agent.private_artifact import write_artifact

                    write_artifact(private_output, {"type": "evaluation_model_response_rejected"})
                    result = {
                        "status": "ANALYSIS_FAILED",
                        "failure_type": "invalid_model_response",
                        "usage_status": "JOURNAL_REQUIRED",
                    }
                    break
                if evaluation_case is not None:
                    evaluation_exchange = (message, response)
                last_metadata = response["metadata"]
                if previous is not None and previous != response:
                    raise IPCError("replay mismatch")
                if previous is None:
                    counters.response(message, response)
                    cache.store(message, response)
                    unique += 1
                transmitted += 1
                aw.write(response, 5)
            if result is None:
                raise IPCError("message limit")
            if fault != "worker_stop" and runtime is None:
                audit = json.loads(
                    docker(
                        "exec",
                        prefix + "-worker",
                        "python",
                        "-c",
                        "from pathlib import Path;print(Path('/channel/audit.json').read_text())",
                    )
                )
                validate_audit(audit)
                result["mock_http_calls"] = audit["http_calls"]
                result["mock_model_calls"] = audit["model_calls"]
                if (
                    result["status"] == "PASS"
                    and fault in ("none", "uds_replay")
                    and (
                        audit["model_calls"] != expected_mock_calls
                        or audit["http_calls"] != 2 * expected_mock_calls
                    )
                ):
                    raise IPCError("mock/replay accounting failed")
                if (
                    fault
                    in {
                        "count_failure",
                        "token_limit",
                        "cost_limit",
                        "bad_auth",
                        "bad_ipc",
                        "symlink",
                        "wrong_permissions",
                        "imposter",
                    }
                    and audit["model_calls"] != 0
                ):
                    raise IPCError("model called despite preflight failure")
    finally:
        failures = []
        for name in reversed(names):
            try:
                docker("rm", "--force", name)
            except (OSError, subprocess.SubprocessError):
                failures.append("container cleanup")
        for proc in processes:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                failures.append("attach cleanup")
            for stream in (proc.stdin, proc.stdout):
                stream.close()
        if volume_created:
            try:
                docker("volume", "rm", volume)
            except (OSError, subprocess.SubprocessError):
                failures.append("volume cleanup")
        if failures:
            raise RuntimeError("; ".join(failures))
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fault", default="none")
    parser.add_argument("--suite", action="store_true")
    parser.add_argument("--blind-source", type=Path)
    parser.add_argument("--case-id")
    parser.add_argument("--all-signals", action="store_true")
    parser.add_argument("--private-output", type=Path)
    args = parser.parse_args()
    try:
        if args.suite:
            results = []
            for fault in (
                "none",
                "uds_replay",
                "count_failure",
                "token_limit",
                "cost_limit",
                "unknown_usage",
                "delay",
                "worker_stop",
                "bad_auth",
                "bad_ipc",
                "symlink",
                "wrong_permissions",
                "imposter",
            ):
                item = run_session(fault)
                expected = "PASS" if fault in ("none", "uds_replay") else "EXPECTED_FAILURE"
                if item["status"] != expected:
                    raise IPCError("suite scenario failed")
                results.append(item)
                print(json.dumps(item, sort_keys=True), flush=True)
            print(
                json.dumps(
                    {"offline_suite": "PASS", "scenarios": len(results), "live": "LIVE_BLOCKED"}
                )
            )
            return
        result = run_session(
            args.fault,
            args.blind_source,
            args.case_id,
            all_signals=args.all_signals,
            private_output=args.private_output,
        )
    except Exception:  # noqa: BLE001 - CLI must not print telemetry or credential exception bodies
        print(
            json.dumps(
                {
                    "status": "BLOCKED",
                    "reason": "integration or cleanup failed",
                    "live": "LIVE_BLOCKED",
                }
            )
        )
        raise SystemExit(2) from None
    print(json.dumps(result, sort_keys=True))
    if result["status"] == "BLOCKED":
        raise SystemExit(2)


if __name__ == "__main__":
    main()
