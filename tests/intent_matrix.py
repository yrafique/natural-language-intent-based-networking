"""Run 26 requests through the configured model and record what comes back.

    python tests/intent_matrix.py results.json

Each request ends as a config, a refusal with its reason, or an error. A config
means every check passed, not that a router accepted it. Not collected by pytest,
because it needs a running model.
"""
import json
import platform
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ibn
from core import agent_pipeline as ap
from core.yang_tools import Refused

_extract = ap._extract_once

# (group, name, request, expected service)
CASES = [
    ('underlay', 'system-hostname',
     'Rename PE1 hostname to pe1-prod.',
     'system'),
    ('underlay', 'ospf-area-0',
     'Enable OSPF area 0.0.0.0 on PE1 and PE2 with interfaces system and to_pe2.',
     'ospf'),
    ('underlay', 'ospf-passive-iface',
     'Enable OSPF area 0.0.0.0 on PE1 with passive interface to_client1.',
     'ospf'),
    ('underlay', 'isis-level2',
     'Enable ISIS level-2 with area 49.0001 on PE1 and PE2 with interfaces system and to_pe2.',
     'isis'),
    ('underlay', 'bgp-ibgp-group',
     'Configure iBGP group ibgp on PE1 and PE2 in AS 65000 with neighbors 10.0.0.1 and 10.0.0.2 — peer each end to the other.',
     'bgp'),
    ('underlay', 'bgp-ebgp-neighbor',
     'Configure an eBGP session between PE1 (AS 65000) and PE2 (AS 65001) — peer 10.12.0.1 on PE2 and peer 10.12.0.2 on PE1 in group ebgp-peer.',
     'bgp'),
    ('underlay', 'static-route',
     'Add a static route 10.77.0.0/24 with next-hop 10.12.0.2 on PE1.',
     'static_route'),
    ('underlay', 'static-route-v6',
     'Add a static route 2001:db8:77::/48 with next-hop 2001:db8:12::2 on PE1.',
     'static_route'),
    ('tunnels', 'mpls-interfaces',
     'Enable MPLS on interfaces system and to_pe2 on PE1 and PE2.',
     'mpls'),
    ('tunnels', 'ldp-interfaces',
     'Enable LDP on interface to_pe2 on PE1 and PE2.',
     'ldp'),
    ('tunnels', 'mpls-ldp-combined',
     'Enable MPLS and LDP on interfaces system and to_pe2 on PE1 and PE2.',
     'mpls'),
    ('tunnels', 'srte-pcc-init',
     'Configure a PCC-initiated SR-TE LSP on PE1 to PE2 endpoint 10.0.0.2 with dynamic path.',
     'srte'),
    ('tunnels', 'srte-pce-init',
     'Configure a PCE-initiated SR-TE LSP from PE1 to PE2 endpoint 10.0.0.2 via PCE 10.100.0.1.',
     'srte'),
    ('tunnels', 'srte-bw-opt',
     'Create an SR-TE LSP PE1 to PE2 optimized for bandwidth with min-bandwidth 1 Gbps.',
     'srte'),
    ('tunnels', 'srte-latency-opt',
     'Create an SR-TE LSP PE1 to PE2 optimized for latency using IGP metric te-metric.',
     'srte'),
    ('l2', 'epipe-pseudowire',
     'Build an Epipe pseudowire PLINE-A with service-id 702 between PE1 and PE2, SAP 1/1/c1/1:702.',
     'epipe'),
    ('l2', 'epipe-second',
     'Create a second Epipe service PLINE-B with service-id 705 between PE1 and PE2.',
     'epipe'),
    ('l2', 'vpls-bcast-domain',
     'Create a VPLS broadcast domain BDOM-1 with service-id 800 on PE1 and PE2.',
     'vpls'),
    ('l3', 'vprn-l3vpn-basic',
     'Create L3VPN service ACME-LIVE between PE1 and PE2 with route-distinguisher 65000:1099, customer 1, service-id 1099.',
     'vprn'),
    ('l3', 'vprn-with-rt',
     'Create L3VPN service ACME-RT with RD 65000:2099, route-target target:65000:2099, customer 1, service-id 2099 on PE1 and PE2.',
     'vprn'),
    ('acl', 'ip-filter-drop',
     'Create ip-filter id 100 with entry 10 action drop source-prefix 10.99.0.0/16 dest-prefix 10.88.0.0/16 on PE1.',
     'ip_filter'),
    ('acl', 'ip-filter-permit',
     'Create ip-filter id 101 with entry 20 action forward source-prefix 10.0.0.0/8 on PE1.',
     'ip_filter'),
    ('acl', 'ip-filter-tcp-port',
     'Create ip-filter id 102 with entry 30 action drop protocol tcp dest-port 22 on PE1 and PE2.',
     'ip_filter'),
    ('acl', 'ip-filter-icmp',
     'Create ip-filter id 103 with entry 40 action forward protocol icmp on PE1.',
     'ip_filter'),
    ('qos', 'qos-sap-ingress-gold',
     'Apply QoS sap-ingress policy Gold with queue 1 rate 1000 on PE1.',
     'qos'),
    ('qos', 'qos-sap-ingress-silver',
     'Apply QoS sap-ingress policy Silver with queue 1 rate 2000 on PE1 and PE2.',
     'qos'),
]


def run_case(group, name, intent, expected):
    started = time.time()
    record = {"group": group, "name": name, "intent": intent, "expected": expected}
    replies = []

    def extract(prompt):
        replies.append(_extract(prompt))
        return replies[-1]

    ap._extract_once = extract
    try:
        devices = ibn.target_devices(intent)
        response = ap.run_agent_pipeline(intent, devices)
        _, _, _, _, per_device = ap.render_response(response, requested_devices=devices)
        result = {
            "result": "config",
            "notes": response.notes,
            "router_status": {d: e["validation_status"] for d, e in per_device.items()},
            "warnings": [line for e in per_device.values() for line in e["log"] if "anti-pattern" in line
                         or ("yang-validate" in line and "no facet" not in line)],
            "config": {d: e["config"].splitlines() for d, e in per_device.items()},
        }
    except Refused as e:
        result = {"result": "refused", "reason": str(e)}
    except (ValueError, RuntimeError) as e:
        return {**record, "result": "error", "reason": str(e), "right_service": False}
    reply = replies[-1].model_dump(mode="json")
    return {**record, "right_service": reply["service_type"] == expected, "model_calls": len(replies),
            **result, "reply": reply, "seconds": round(time.time() - started, 1)}


def main(out_path):
    cases = []
    for case in CASES:
        result = run_case(*case)
        cases.append(result)
        print(f"{result['result']:8} {result.get('seconds', 0):5.1f}s  {result['name']}"
              + "".join(f"\n        {p}" for p in [result.get("reason"), *result.get("notes", []), *result.get("warnings", [])] if p))
    count = {k: sum(c["result"] == k for c in cases) for k in ("config", "refused", "error")}
    right = sum(c["right_service"] for c in cases)
    Path(out_path).write_text(json.dumps({
        "date": datetime.now().astimezone().isoformat(timespec="seconds"),
        "model": ap._resolve_model_name(),
        "machine": f"{platform.system()} {platform.machine()}",
        "source": "tests/intent_matrix.py",
        "router": "none" if all(set(c.get("router_status", {}).values()) <= {"unvalidated"} for c in cases) else "lab",
        "right_service": right, **count, "total": len(cases), "cases": cases,
    }, indent=1) + "\n")
    print(f"right service {right}/{len(cases)}, {count} -> {out_path}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "intent_results.json")
