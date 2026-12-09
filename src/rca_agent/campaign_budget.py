"""Authorize a paired evaluation against the retained project journals."""

import json
import re
from decimal import Decimal

from rca_agent.docker_probe import docker
from rca_agent.pilot import CATALOG

CAMPAIGN_LIMIT = Decimal("10.00")
JOURNAL_READER = """
import json
from pathlib import Path
from rca_agent.request_journal import readonly_rows

rows = []
for directory in Path("/audit").iterdir():
    if any(directory.iterdir()):
        rows.extend(readonly_rows(directory / "requests.sqlite"))
print(json.dumps(rows))
"""


class CampaignBudgetExceeded(ValueError):
    pass


def campaign_totals(rows, reservation):
    if not isinstance(reservation, Decimal) or not reservation.is_finite() or reservation < 0:
        raise ValueError("invalid campaign budget")
    confirmed = pending = Decimal(0)
    for row in rows:
        price = CATALOG[row["model"]]
        input_limit, output_limit = row["input_count"], row["max_output"]
        if any(type(n) is not int or n < 0 for n in (input_limit, output_limit)):
            raise ValueError("invalid campaign token reservation")
        reserved = price["input"] * input_limit + price["output"] * output_limit
        if row["state"] in {"SENT", "MANUAL_REVIEW"}:
            pending += reserved
        elif row["state"] == "COMPLETED":
            usage = json.loads(row["usage"])
            inp, out = usage["input_tokens"], usage["output_tokens"]
            recorded = Decimal(usage["cost_usd"])
            if (
                any(type(n) is not int or n < 0 for n in (inp, out))
                or not recorded.is_finite()
                or recorded < 0
            ):
                raise ValueError("invalid campaign usage")
            confirmed += max(recorded, price["input"] * inp + price["output"] * out)
        else:
            raise ValueError("unrecognized campaign journal state")
    maximum = confirmed + pending + reservation
    if maximum > CAMPAIGN_LIMIT:
        raise CampaignBudgetExceeded("cumulative authorization exceeded")
    return {
        "confirmed_token_cost_usd": str(confirmed),
        "unknown_cost_reserved_usd": str(pending),
        "planned_batch_reserved_usd": str(reservation),
        "total_at_risk_usd": str(maximum),
        "campaign_limit_usd": str(CAMPAIGN_LIMIT),
    }


def audit_campaign(journals, context, reservation):
    if len(journals) != len(set(journals)) or any(
        not re.fullmatch(r"rca-pilot-journal-[a-z0-9-]+", volume) for volume in journals
    ):
        raise ValueError("invalid retained journals")
    prefix = ("--context", context)
    rows = []
    for start in range(0, len(journals), 25):
        names = journals[start : start + 25]
        info = json.loads(docker(*prefix, "volume", "inspect", *names))
        if {item["Name"] for item in info} != set(names) or any(
            item["Driver"] != "local"
            or item.get("Options")
            or (item.get("Labels") or {}).get("rca.pilot.journal") != "v1"
            for item in info
        ):
            raise ValueError("unexpected retained journal")
        mounts = [
            arg
            for index, name in enumerate(names)
            for arg in ("--mount", f"type=volume,src={name},dst=/audit/{index},readonly")
        ]
        rows.extend(
            json.loads(
                docker(
                    *prefix,
                    "run",
                    "--rm",
                    "--pull=never",
                    "--network",
                    "none",
                    "--read-only",
                    "--user",
                    "10005:10002",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--log-driver",
                    "none",
                    *mounts,
                    "rca-egress:mock",
                    "python",
                    "-c",
                    JOURNAL_READER,
                )
            )
        )
    return {**campaign_totals(rows, reservation), "retained_journals": len(journals)}
