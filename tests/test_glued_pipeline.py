"""The steps after the model call, joined together. No model and no router."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from core.agent_pipeline import (
    _build_enriched_prompt,
    _dispatch,
    _preclassify_service_type,
    render_response,
)
from models.base import IntentExtraction, ServiceType


EXAMPLES = [
    {
        "name": "vprn l3vpn",
        "intent": "Create L3VPN service ACME between PE1 and PE2 with "
                  "route-distinguisher 65000:1001 on customer 1.",
        "expected_service": "vprn",
        "extraction": IntentExtraction(
            service_type=ServiceType.VPRN,
            service_name="ACME",
            params={"service_id": 1001, "customer": "1",
                    "route_distinguisher": "65000:1001"},
            notes=[],
        ),
    },
    {
        "name": "bgp ibgp",
        "intent": "Configure iBGP between PE1 and PE2 in AS 65000, "
                  "peer-ip 10.12.0.2 from PE1 side.",
        "expected_service": "bgp",
        "extraction": IntentExtraction(
            service_type=ServiceType.BGP,
            service_name="ibgp",
            params={"group_name": "ibgp", "peer_as": 65000},
            notes=[],
        ),
    },
    {
        "name": "system hostname",
        "intent": "Rename PE1 hostname to pe1-lab and PE2 to pe2-lab.",
        "expected_service": "system",
        "extraction": IntentExtraction(
            service_type=ServiceType.SYSTEM,
            service_name="rename",
            params={"name": "pe1-lab"},
            notes=[],
        ),
    },
    {
        "name": "epipe pseudowire",
        "intent": "Build an Epipe pseudowire PLINE with service-id 700 "
                  "between PE1 and PE2.",
        "expected_service": "epipe",
        "extraction": IntentExtraction(
            service_type=ServiceType.EPIPE,
            service_name="PLINE",
            params={"service_id": 700, "customer": "1"},
            notes=[],
        ),
    },
]


@pytest.mark.parametrize("ex", EXAMPLES, ids=lambda ex: ex["name"])
def test_request_to_config(ex, monkeypatch):
    # No password means no router check, whatever the developer's .env says.
    monkeypatch.setattr("core.router_ssh.ROUTER_PASS", "")

    assert _preclassify_service_type(ex["intent"]) == ex["expected_service"]

    prompt = _build_enriched_prompt(ex["intent"], ["PE1", "PE2"])
    assert "TARGET DEVICES" in prompt
    assert "INTENT:" in prompt
    assert "YANG DIGEST" in prompt

    resp = _dispatch(ex["extraction"], ["PE1", "PE2"])
    assert len(resp.per_device) == 2
    pe1, pe2 = (sorted(op.path for op in d.ops) for d in resp.per_device)
    assert pe1 == pe2

    _, log, _, devices, configs = render_response(resp, requested_devices=["PE1", "PE2"])
    assert devices == ["PE1", "PE2"]
    assert all(configs[d]["config"] for d in devices)
    assert not [line for line in log if "anti-pattern" in line]
