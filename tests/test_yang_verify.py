"""Unit tests for yang_verify.verify_commands_for_paths.

Guarantees the post-commit verification is YANG-path-aware (not generic).
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from core.yang_verify import verify_commands_for_paths


def _has(cmds, substr):
    return any(substr in c for c in cmds)


def test_system_path_picks_system_show():
    cmds = verify_commands_for_paths(["/configure/system"])
    assert cmds[0] == "environment more false"
    assert cmds[-1] == "exit all"
    assert _has(cmds, "/show system information")
    # No BGP/OSPF/ISIS noise
    assert not _has(cmds, "bgp")
    assert not _has(cmds, "ospf")


def test_bgp_path_picks_bgp_shows():
    cmds = verify_commands_for_paths([
        "/configure/router[router-name=Base]/bgp",
        "/configure/router[router-name=Base]/bgp/group[group-name=iBGP]",
    ])
    assert _has(cmds, "/show router bgp summary")
    assert _has(cmds, "/show router bgp neighbor")
    # The two BGP paths collapse to a single set of commands (dedup).
    assert cmds.count("/show router bgp summary") == 1


def test_ospf_path_picks_ospf_shows():
    cmds = verify_commands_for_paths([
        "/configure/router[router-name=Base]/ospf[ospf-instance=0]/area[area-id=0.0.0.0]/interface[interface-name=system]"
    ])
    assert _has(cmds, "/show router ospf neighbor")
    assert _has(cmds, "/show router ospf interface")


def test_isis_path_picks_isis_shows():
    cmds = verify_commands_for_paths([
        "/configure/router[router-name=Base]/isis[isis-instance=0]"
    ])
    assert _has(cmds, "/show router isis adjacency")


def test_vprn_path_uses_valid_sros_syntax():
    """SR OS does NOT accept `service-using service-name <name>` (MINOR #2201).
    We use the short listing + SAP view, which always validate."""
    cmds = verify_commands_for_paths([
        "/configure/service/vprn[service-name=ACME]"
    ])
    assert _has(cmds, "/show service service-using")
    assert _has(cmds, "/show service sap-using")
    # BGP/OSPF shows should NOT be produced for a VPRN-only intent.
    assert not _has(cmds, "/show router bgp")
    assert not _has(cmds, "/show router ospf")


def test_epipe_path_uses_valid_sros_syntax():
    cmds = verify_commands_for_paths([
        "/configure/service/epipe[service-name=PLINE]"
    ])
    assert _has(cmds, "/show service service-using")
    assert _has(cmds, "/show service sap-using")
    assert _has(cmds, "/show service sdp-using")


def test_static_route_path_picks_route_table():
    cmds = verify_commands_for_paths([
        "/configure/router[router-name=Base]/static-routes/route[ip-prefix=10.99.0.0/16][route-type=unicast]/next-hop[ip-address=10.1.1.1]"
    ])
    assert _has(cmds, "/show router route-table protocol static")


def test_qos_sap_ingress_picks_info_and_associations():
    cmds = verify_commands_for_paths([
        "/configure/qos/sap-ingress[sap-ingress-policy-name=Gold]/queue[queue-id=1]/rate",
    ])
    assert _has(cmds, 'info /configure qos sap-ingress "Gold"')
    assert _has(cmds, '/show service sap-using qos-sap-ingress Gold')
    # No BGP/OSPF/VPRN shows on a QoS-only intent.
    assert not _has(cmds, "/show router bgp")
    assert not _has(cmds, '/show service service-using service-name')


def test_mixed_intents_union_of_commands():
    """A single push may touch BGP + VPRN; verification must cover both."""
    cmds = verify_commands_for_paths([
        "/configure/router[router-name=Base]/bgp",
        "/configure/service/vprn[service-name=ACME]",
    ])
    assert _has(cmds, "/show router bgp summary")
    assert _has(cmds, "/show service service-using")
    assert _has(cmds, "/show service sap-using")


def test_unknown_path_falls_back_to_generic():
    cmds = verify_commands_for_paths(["/configure/weird/unknown/thing"])
    # Safety net: generic shows kept so UI has *something* to display.
    assert _has(cmds, "/show service service-using")
    assert _has(cmds, "/show router interface")


def test_empty_paths_still_returns_safe_block():
    cmds = verify_commands_for_paths([])
    # At minimum we get the header/footer + generic fallback.
    assert cmds[0] == "environment more false"
    assert cmds[-1] == "exit all"
    assert _has(cmds, "/show service service-using")


def test_commands_deduplicated_in_order():
    """First occurrence wins; later dupes are dropped."""
    cmds = verify_commands_for_paths([
        "/configure/router[router-name=Base]/bgp",
        "/configure/router[router-name=Base]/bgp/neighbor[ip-address=10.12.0.2]",
        "/configure/router[router-name=Base]/bgp",
    ])
    # "/show router bgp summary" appears once, and keeps BGP ordering.
    assert cmds.count("/show router bgp summary") == 1
    assert cmds.count("/show router bgp group") == 1
