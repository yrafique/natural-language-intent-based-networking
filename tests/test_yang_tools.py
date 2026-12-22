"""Unit tests for yang_map — the YANG-mapping tool the agent calls.

The main invariant we test: given identical (service_type, params), the
output for PE1 and PE2 is structurally identical (only `device` and
auto-derived values like router-id differ). This is what makes multi-device
intents symmetric by construction.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Let the tests run from either the repo root or the tests/ dir.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import pytest

from models.base import GnmiSetOp, ServiceType
from core.yang_tools import yang_map


# ---------------------------------------------------------------------------
# Per-service: shape tests
# ---------------------------------------------------------------------------

def test_system_emits_single_set_with_name():
    ops = yang_map("PE1", ServiceType.SYSTEM, {"name": "core-pe"})
    assert len(ops) == 1
    assert ops[0].path == "/configure/system"
    assert ops[0].value["nokia-conf:name"] == "core-pe"


def test_bgp_emits_root_and_group():
    ops = yang_map(
        "PE1", ServiceType.BGP,
        {"group_name": "iBGP", "peer_as": 65000},
    )
    paths = [o.path for o in ops]
    assert "/configure/router[router-name=Base]/bgp" in paths
    assert any("group[group-name=iBGP]" in p for p in paths)


def test_bgp_neighbor_is_added_when_peer_ip_given():
    ops = yang_map(
        "PE1", ServiceType.BGP,
        {"group_name": "iBGP", "peer_as": 65000, "peer_ip": "10.12.0.2"},
    )
    neighbor_ops = [o for o in ops if "neighbor[" in o.path]
    assert len(neighbor_ops) == 1
    assert "ip-address=10.12.0.2" in neighbor_ops[0].path
    assert neighbor_ops[0].value == {"group": "iBGP"}


def test_bgp_auto_router_id_per_device():
    """Same intent on PE1 vs PE2 auto-uses each device's system-IP router-id."""
    p = {"group_name": "iBGP", "peer_as": 65000}
    pe1_ops = yang_map("PE1", ServiceType.BGP, p)
    pe2_ops = yang_map("PE2", ServiceType.BGP, p)
    pe1_root = next(o for o in pe1_ops if o.path.endswith("/bgp"))
    pe2_root = next(o for o in pe2_ops if o.path.endswith("/bgp"))
    assert pe1_root.value["nokia-conf:router-id"] == "10.0.0.1"
    assert pe2_root.value["nokia-conf:router-id"] == "10.0.0.2"


def test_ospf_area_normalization_and_interfaces():
    ops = yang_map(
        "PE1", ServiceType.OSPF,
        {"area": "0", "interfaces": ["system", "to_pe2"],
         "passive_interfaces": ["system"]},
    )
    # Normalized '0' → '0.0.0.0'
    paths = [o.path for o in ops]
    assert any("area[area-id=0.0.0.0]" in p for p in paths)
    # passive flag lands only on 'system'
    sys_iface = next(o for o in ops if "interface-name=system" in o.path)
    to_pe2 = next(o for o in ops if "interface-name=to_pe2" in o.path)
    assert sys_iface.value == {"admin-state": "enable", "passive": True}
    assert to_pe2.value == {"admin-state": "enable"}


def test_vprn_requires_service_id():
    with pytest.raises(ValueError, match="missing required param"):
        yang_map("PE1", ServiceType.VPRN, {"service_name": "ACME"})


def test_vprn_full_shape_with_rd():
    ops = yang_map(
        "PE1", ServiceType.VPRN,
        {"service_name": "ACME", "service_id": 200,
         "customer": "1", "route_distinguisher": "65000:200"},
    )
    assert len(ops) == 2
    main = ops[0]
    rd_op = ops[1]
    assert "vprn[service-name=ACME]" in main.path
    assert main.value["nokia-conf:service-id"] == 200
    assert main.value["nokia-conf:customer"] == "1"
    # RD now lives on /vprn/bgp-ipvpn/mpls (flat leaf, not nested dict).
    assert "bgp-ipvpn/mpls" in rd_op.path
    assert rd_op.value["nokia-conf:route-distinguisher"] == "65000:200"


def test_epipe_basic_back_to_back_two_saps():
    """Default Epipe emits TWO SAPs per device (backbone + client) with
    dot1q tag = service-id, so a back-to-back Epipe over the hybrid
    backbone comes Oper Up without SDPs."""
    ops = yang_map(
        "PE1", ServiceType.EPIPE,
        {"service_name": "PLINE", "service_id": 700},
    )
    assert len(ops) == 3  # container + backbone SAP + client SAP
    container = ops[0]
    assert "epipe[service-name=PLINE]" in container.path
    assert container.value["nokia-conf:service-id"] == 700
    sap_paths = [o.path for o in ops if "/sap[" in o.path]
    assert any("1/1/c1/1:700" in p for p in sap_paths), "backbone SAP missing"
    assert any("1/1/c2/1:700" in p for p in sap_paths), "client SAP missing"


def test_epipe_explicit_sap_uses_single_sap_mode():
    """If the intent specifies a SAP explicitly, skip the auto back-to-back
    pair and emit exactly what was requested."""
    ops = yang_map("PE1", ServiceType.EPIPE, {
        "service_name": "PLINE", "service_id": 700,
        "sap": "1/1/c3/1:100",
    })
    sap_ops = [o for o in ops if "/sap[" in o.path]
    assert len(sap_ops) == 1
    assert "sap-id=1/1/c3/1:100" in sap_ops[0].path


def test_epipe_sap_per_device_overrides_default():
    sap_map = {"PE1": "1/1/c2/1:10", "PE2": "1/1/c2/1:20"}
    ops_pe1 = yang_map("PE1", ServiceType.EPIPE, {
        "service_name": "PLINE", "service_id": 700,
        "sap_per_device": sap_map,
    })
    ops_pe2 = yang_map("PE2", ServiceType.EPIPE, {
        "service_name": "PLINE", "service_id": 700,
        "sap_per_device": sap_map,
    })
    assert any("sap-id=1/1/c2/1:10" in o.path for o in ops_pe1)
    assert any("sap-id=1/1/c2/1:20" in o.path for o in ops_pe2)
    # Override suppresses the auto back-to-back pair — just 1 SAP each.
    assert sum(1 for o in ops_pe1 if "/sap[" in o.path) == 1
    assert sum(1 for o in ops_pe2 if "/sap[" in o.path) == 1


def test_epipe_with_spoke_sdp():
    ops = yang_map("PE1", ServiceType.EPIPE, {
        "service_name": "PLINE", "service_id": 700,
        "spoke_sdp": "1:700",
    })
    spoke_ops = [o for o in ops if "spoke-sdp" in o.path]
    assert len(spoke_ops) == 1
    assert "sdp-bind-id=1:700" in spoke_ops[0].path


def test_epipe_custom_backbone_client_ports():
    """Let callers override the default ports without falling into
    single-SAP explicit mode."""
    ops = yang_map("PE1", ServiceType.EPIPE, {
        "service_name": "PLINE", "service_id": 700,
        "backbone_port": "1/1/c4/1", "client_port": "1/1/c5/1",
    })
    sap_paths = [o.path for o in ops if "/sap[" in o.path]
    assert any("1/1/c4/1:700" in p for p in sap_paths)
    assert any("1/1/c5/1:700" in p for p in sap_paths)


def test_isis_level2_default():
    ops = yang_map("PE1", ServiceType.ISIS,
                   {"area_address": "49.0001"})
    assert len(ops) == 2  # root + one iface default
    root = ops[0]
    assert "isis[isis-instance=0]" in root.path
    assert root.value["nokia-conf:area-address"] == ["49.0001"]
    # SR OS enum is literal "1"/"2"/"1/2" — we translate from the user-
    # friendly spellings.
    assert root.value["nokia-conf:level-capability"] == "2"
    assert "interface[interface-name=system]" in ops[1].path


def test_isis_multiple_interfaces():
    ops = yang_map("PE1", ServiceType.ISIS, {
        "area_address": "49.0001",
        "level": "level-1-2",
        "interfaces": ["system", "to_pe2", "to_pe3"],
    })
    assert len(ops) == 4  # root + 3 interfaces
    assert ops[0].value["nokia-conf:level-capability"] == "1/2"


def test_isis_level_variants():
    """Accepts many spellings, normalizes to SR OS enum."""
    for variant in ("level-1", "L1", "1"):
        ops = yang_map("PE1", ServiceType.ISIS,
                       {"area_address": "49.0001", "level": variant})
        assert ops[0].value["nokia-conf:level-capability"] == "1"
    for variant in ("level-2", "L2", "2"):
        ops = yang_map("PE1", ServiceType.ISIS,
                       {"area_address": "49.0001", "level": variant})
        assert ops[0].value["nokia-conf:level-capability"] == "2"


def test_static_route_basic():
    ops = yang_map("PE1", ServiceType.STATIC_ROUTE, {
        "prefix": "10.99.0.0/16",
        "next_hop": "10.1.1.1",
    })
    assert len(ops) == 1
    assert "static-routes/route[ip-prefix=10.99.0.0/16][route-type=unicast]" in ops[0].path
    assert "next-hop[ip-address=10.1.1.1]" in ops[0].path


def test_qos_sap_ingress_with_queue_rate():
    """Regression for the intent:
       'Apply QoS sap-ingress policy Gold with queue 1 rate 1000000 on PE1'.

    Must emit BOTH the policy-id (required by SR OS, else QOS #267) AND
    the queue rate leaf.
    """
    ops = yang_map("PE1", ServiceType.QOS, {
        "name": "Gold",
        "queue_id": 1,
        "rate": 1000000,
    })
    assert len(ops) == 2
    # Op 1: policy-id on the policy container
    assert 'sap-ingress-policy-name=Gold' in ops[0].path
    assert ops[0].value == {"nokia-conf:policy-id": 100}  # "gold" → well-known 100
    # Op 2: queue rate
    assert 'queue[queue-id=1]' in ops[1].path
    assert ops[1].path.endswith('/rate')
    assert ops[1].value == {"pir": 1000000}


def test_qos_well_known_names_get_stable_ids():
    for name, expected in (("Gold", 100), ("Silver", 200), ("Bronze", 300),
                           ("Platinum", 50), ("Default", 1)):
        ops = yang_map("PE1", ServiceType.QOS, {"name": name, "rate": 1000})
        assert ops[0].value["nokia-conf:policy-id"] == expected


def test_qos_unknown_name_gets_deterministic_id():
    """Same name → same policy-id across devices (symmetry requirement)."""
    a = yang_map("PE1", ServiceType.QOS, {"name": "custom-xyz", "rate": 1000})
    b = yang_map("PE2", ServiceType.QOS, {"name": "custom-xyz", "rate": 1000})
    assert a[0].value["nokia-conf:policy-id"] == b[0].value["nokia-conf:policy-id"]
    assert 10 <= a[0].value["nokia-conf:policy-id"] <= 9999


def test_qos_explicit_policy_id_wins():
    ops = yang_map("PE1", ServiceType.QOS,
                   {"name": "Gold", "policy_id": 500, "rate": 1000000})
    assert ops[0].value["nokia-conf:policy-id"] == 500


def test_qos_accepts_policy_alias_keys():
    # The LLM sometimes emits "policy_name" or "policy" instead of "name".
    for key in ("name", "policy_name", "policy", "sap_ingress_policy"):
        ops = yang_map("PE1", ServiceType.QOS, {key: "Silver", "rate": 500000})
        assert any('sap-ingress-policy-name=Silver' in o.path for o in ops), \
            f"alias {key!r} should produce policy-name=Silver in path"


def test_qos_without_rate_still_creates_policy():
    """Without a rate value we still create the policy (policy-id op only),
    never empty — otherwise the 'every device has ops' validator trips."""
    ops = yang_map("PE1", ServiceType.QOS, {"name": "Bronze", "queue_id": 2})
    assert len(ops) >= 1
    assert 'sap-ingress-policy-name=Bronze' in ops[0].path
    assert "nokia-conf:policy-id" in ops[0].value


# ---------------------------------------------------------------------------
# Symmetry: the whole point of this refactor
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("service_type,params", [
    (ServiceType.SYSTEM, {"name": "core-pe"}),
    (ServiceType.BGP,    {"group_name": "iBGP", "peer_as": 65000}),
    (ServiceType.OSPF,   {"area": "0"}),
    (ServiceType.ISIS,   {"area_address": "49.0001"}),
    (ServiceType.VPRN,   {"service_name": "ACME", "service_id": 200}),
    (ServiceType.EPIPE,  {"service_name": "PLINE", "service_id": 700}),
    (ServiceType.STATIC_ROUTE, {"prefix": "10.99.0.0/16", "next_hop": "10.1.1.1"}),
    (ServiceType.QOS,    {"name": "Gold", "queue_id": 1, "rate": 1000000}),
])
def test_symmetry_pe1_pe2_same_op_shape(service_type, params):
    """
    Given identical params, PE1 and PE2 produce the same *shape* of ops:
    same count, same path templates, same payload keys (only device-dependent
    values like router-id differ).
    """
    ops_pe1 = yang_map("PE1", service_type, params)
    ops_pe2 = yang_map("PE2", service_type, params)

    assert len(ops_pe1) == len(ops_pe2), f"op count diverged for {service_type}"

    for a, b in zip(ops_pe1, ops_pe2):
        assert a.device == "PE1" and b.device == "PE2"
        assert a.path == b.path, f"path diverged for {service_type}: {a.path} vs {b.path}"
        assert set(a.value.keys()) == set(b.value.keys()), \
            f"payload keyset diverged for {service_type} at {a.path}"


# ---------------------------------------------------------------------------
# Error cases
# ---------------------------------------------------------------------------

def test_unknown_device():
    with pytest.raises(ValueError, match="unknown device"):
        yang_map("PE99", ServiceType.SYSTEM, {"name": "x"})


def test_unsupported_service_type():
    # EVPN still not implemented — mapper dispatch should raise.
    with pytest.raises(ValueError, match="no yang_map rule"):
        yang_map("PE1", ServiceType.EVPN, {})


def test_output_is_pure_gnmi_set_op():
    """Every op is a valid GnmiSetOp Pydantic model with required fields."""
    ops = yang_map("PE1", ServiceType.BGP,
                   {"group_name": "iBGP", "peer_as": 65000})
    for op in ops:
        assert isinstance(op, GnmiSetOp)
        assert op.device == "PE1"
        assert op.path.startswith("/")
        assert isinstance(op.value, dict)
        assert op.operation in ("update", "replace", "delete")
