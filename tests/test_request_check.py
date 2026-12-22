"""Every value in the request reaches the config, or there is no config."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from core import agent_pipeline
from models.base import IntentExtraction


def run(monkeypatch, request, devices, service, name, **params):
    """The pipeline with a fixed model reply. Returns (config per router, notes)."""
    reply = IntentExtraction(service_type=service, service_name=name, params=params)
    monkeypatch.setattr(agent_pipeline, "_extract_once", lambda _prompt: reply)
    response = agent_pipeline.run_agent_pipeline(request, devices)
    return {d.device: agent_pipeline._ops_to_mdcli(d.ops) for d in response.per_device}, response.notes


def refused(monkeypatch, match, *args, **params):
    # The model is asked once: a refusal is final.
    with pytest.raises(ValueError, match=match):
        run(monkeypatch, *args, **params)


# 1. Filters

def test_filter_matches_what_was_asked(monkeypatch):
    config, notes = run(
        monkeypatch,
        "Create ip-filter 101 entry 20 forward tcp from source-prefix 10.0.0.0/8 to dest-prefix 10.9.0.0/16 dest-port 443 on PE1",
        ["PE1"], "ip_filter", "101", filter_id=101, entry_id=20, action="forward", protocol="tcp",
        source_prefix="10.0.0.0/8", dest_prefix="10.9.0.0/16", dest_port=443)
    assert config["PE1"].splitlines() == [
        '/configure filter ip-filter "101" default-action drop',
        '/configure filter ip-filter "101" entry "20" match protocol tcp',
        '/configure filter ip-filter "101" entry "20" match src-ip address 10.0.0.0/8',
        '/configure filter ip-filter "101" entry "20" match dst-ip address 10.9.0.0/16',
        '/configure filter ip-filter "101" entry "20" match dst-port eq 443',
        '/configure filter ip-filter "101" entry "20" action accept',
    ]
    assert any("default-action drop for all other traffic" in n for n in notes)


def test_filter_with_everything_else_dropped(monkeypatch):
    config, _ = run(monkeypatch, "Allow tcp destination port 443 from 10.0.0.0/8 and drop everything else, ip-filter 110 on PE1",
                    ["PE1"], "ip_filter", "110", filter_id=110, action="forward", default_action="drop",
                    protocol="tcp", source_prefix="10.0.0.0/8", dest_port=443)
    assert 'entry "10" action accept' in config["PE1"]
    assert "default-action drop" in config["PE1"]


FILTER = dict(filter_id=101, entry_id=20, action="forward")


@pytest.mark.parametrize("request_text, params, match", [
    # The model dropped the only thing that narrowed the filter.
    ("ip-filter 101 entry 20 forward source-prefix 10.0.0.0/8 on PE1", {}, "needs an address"),
    ("ip-filter 101 entry 20 forward tcp source-prefix 10.0.0.0/8 on PE1",
     {"source_prefix": "10.0.0.0/8"}, "'tcp' did not reach"),
    ("ip-filter 101 entry 20 forward tcp dest-port 20 on PE1", {"protocol": "tcp"}, "port 20 did not reach"),
    # The model swapped source and destination, or the action.
    ("ip-filter 101 entry 20 forward source-prefix 10.0.0.0/8 on PE1",
     {"dest_prefix": "10.0.0.0/8"}, "src-ip 10.0.0.0/8 did not reach"),
    ("ip-filter 101 entry 20 drop source-prefix 10.0.0.0/8 on PE1",
     {"source_prefix": "10.0.0.0/8"}, "not the one asked for"),
    # A real reply: the model read "drop everything else" as the action of the entry.
    ("ip-filter 101 entry 20 allow source-prefix 10.0.0.0/8 and drop everything else on PE1",
     {"source_prefix": "10.0.0.0/8", "action": "drop"}, "not the one asked for"),
    ("ip-filter 101 entry 20 allow source-prefix 10.0.0.0/8 and drop all other traffic on PE1",
     {"source_prefix": "10.0.0.0/8", "default_action": "forward"}, "default action is not"),
    ("ip-filter 101 entry 20 allow source-prefix 10.0.0.0/8 and deny dest-prefix 10.1.0.0/16 on PE1",
     {"source_prefix": "10.0.0.0/8", "dest_prefix": "10.1.0.0/16"}, "two actions"),
    ("ip-filter 101 entry 20 forward tcp port 443 on PE1",
     {"protocol": "tcp", "source_port": 443}, "source or destination port"),
    # Things the mapper cannot say.
    ("ip-filter 101 entry 20 forward source-prefix 10.0.0.0/8 except udp on PE1",
     {"source_prefix": "10.0.0.0/8"}, "'except' is not supported"),
    ("ip-filter 101 entry 20 forward source-prefix 10.0.0.0/8 with syn flag on PE1",
     {"source_prefix": "10.0.0.0/8"}, "'syn' is not understood"),
    ("ip-filter 101 entry 20 forward tcp dest-port 80 dscp 10 on PE1",
     {"protocol": "tcp", "dest_port": 80, "dscp": 10}, "dscp=10 is not supported"),
    ("ip-filter 101 entry 20 forward dest-port 80 on PE1", {"dest_port": 80}, "needs protocol tcp or udp"),
    ("ip-filter 101 entry 20 forward source-prefix 10.0.0.0/99 on PE1",
     {"source_prefix": "10.0.0.0/99"}, "not an IPv4"),
])
def test_filter_refuses(monkeypatch, request_text, params, match):
    refused(monkeypatch, match, request_text, ["PE1"], "ip_filter", "101", **{**FILTER, **params})


# 2. OSPF

def test_ospf_area_and_interfaces_reach_each_router(monkeypatch):
    config, _ = run(monkeypatch, "Enable OSPF area 1 on PE1 and PE2, interface to_pe2, passive system", ["PE1", "PE2"],
                    "ospf", "ospf", area="1", interfaces=["to_pe2"], passive_interfaces=["system"])
    assert '/configure router "Base" ospf "0" area "0.0.0.1" interface "to_pe2" admin-state enable' in config["PE1"]
    assert '/configure router "Base" ospf "0" area "0.0.0.1" interface "to_pe1" admin-state enable' in config["PE2"]
    for text in config.values():
        assert '/configure router "Base" ospf "0" area "0.0.0.1" interface "system" passive true' in text


# 3. Values that belong to one router

def test_two_bgp_peers_for_two_routers_refused(monkeypatch):
    refused(monkeypatch, "peer_ip is different on each router",
            "eBGP group x between PE1 and PE2, peer 10.12.0.2 in AS 65001", ["PE1", "PE2"],
            "bgp", "x", peer_as=65001, peer_ip="10.12.0.2")


def test_peers_the_model_dropped_are_not_hidden_by_router_ids(monkeypatch):
    # 10.0.0.1 and 10.0.0.2 are also the router-ids that the code fills in.
    refused(monkeypatch, "10.0.0.1 did not reach the config; 10.0.0.2 did not reach",
            "iBGP group x in AS 65000 on PE1 and PE2, peers 10.0.0.1 and 10.0.0.2", ["PE1", "PE2"],
            "bgp", "x", peer_as=65000)


def test_bgp_own_as_is_set_on_the_router(monkeypatch):
    config, _ = run(monkeypatch, "On PE1 in AS 65000 add BGP peer 10.12.0.2 in AS 65001, group x", ["PE1"],
                    "bgp", "x", peer_as=65001, autonomous_system=65000, peer_ip="10.12.0.2")
    assert '/configure router "Base" autonomous-system 65000' in config["PE1"]


# 4. Options

def test_vprn_route_target_reaches_the_config(monkeypatch):
    config, _ = run(monkeypatch, "Create VPRN RED service-id 20 with route-target 65000:20 on PE1", ["PE1"],
                    "vprn", "RED", service_id=20, route_target="65000:20")
    assert 'vprn "RED" bgp-ipvpn mpls vrf-target community target:65000:20' in config["PE1"]


@pytest.mark.parametrize("extra, params, match", [
    ("with bandwidth 5 Gbps", {"min_bandwidth": "5Gbps"}, "'bandwidth' is not supported"),
    ("optimized for latency", {}, "'latency' is not supported"),
    ("PCE-initiated via 10.100.0.1", {"init_mode": "pce", "pce_address": "10.100.0.1"}, "PCE-initiated LSPs are not"),
])
def test_srte_options_refused(monkeypatch, extra, params, match):
    refused(monkeypatch, match, f"SR-TE LSP blue on PE1 to 10.0.0.2 {extra}", ["PE1"],
            "srte", "blue", to="10.0.0.2", **params)


def test_plain_srte_works(monkeypatch):
    config, _ = run(monkeypatch, "PCC-initiated SR-TE LSP blue on PE1 to 10.0.0.2", ["PE1"],
                    "srte", "blue", to="10.0.0.2", init_mode="pcc")
    assert 'lsp "blue" to 10.0.0.2' in config["PE1"]


@pytest.mark.parametrize("params, match", [
    ({"service_id": 21, "route_distinguisher": "65000:20"}, "service-id 20 did not reach"),
    ({"service_id": 20, "route_target": "65000:20"}, "route-distinguisher 65000:20 did not reach"),
])
def test_right_number_in_the_wrong_place_refused(monkeypatch, params, match):
    refused(monkeypatch, match, "VPRN RED service-id 20 route-distinguisher 65000:20 on PE1", ["PE1"],
            "vprn", "RED", **params)


def test_two_services_refused(monkeypatch):
    refused(monkeypatch, "also asks for LDP", "Enable MPLS and LDP on interface to_pe2 on PE1", ["PE1"],
            "mpls", "mpls", interfaces=["to_pe2"])


def test_removal_refused(monkeypatch):
    refused(monkeypatch, "'Remove' is not supported", "Remove VPLS RED service-id 20 on PE1", ["PE1"],
            "vpls", "RED", service_id=20)


# 5. Values nobody gave

def test_added_values_are_flagged(monkeypatch):
    _, notes = run(monkeypatch, "Create Epipe RED service-id 20 on PE1", ["PE1"],
                   "epipe", "RED", service_id=20, sap="1/1/c9/1:20", colour="green")
    assert "ignored colour=green: not in the request, not supported" in notes
    assert "PE1: not in the request, so check: customer 1, sap-id 1/1/c9/1:20" in notes
