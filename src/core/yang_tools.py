"""Map extracted parameters to SR OS config paths.

The LLM extracts parameters from the request; the pipeline then calls
yang_map(device, service_type, params) for each target device.
This module is a pure function of its arguments — no I/O, no LLM — so the
same inputs always yield the same output, which is how we guarantee that
PE1 and PE2 get symmetric configs.

Covered service types: the keys of _DISPATCH below.

Unsupported types raise ValueError; the agent surfaces that to the caller
rather than silently producing wrong config.
"""
from __future__ import annotations

import ipaddress
import re
from typing import Any

from models.base import GnmiSetOp, ServiceType


# Device → management IP. Kept in sync with topo-2node.clab.yml. PE3
# and PE4 are reserved for a larger lab.
DEVICE_IP: dict[str, str] = {
    "PE1": "172.20.20.10",
    "PE2": "172.20.20.11",
    "PE3": "172.20.20.12",
    "PE4": "172.20.20.13",
}

# Device → Base-router loopback IP (system interface). Used to auto-compute
# router-id when the intent doesn't specify one.
DEVICE_ROUTER_ID: dict[str, str] = {
    "PE1": "10.0.0.1",
    "PE2": "10.0.0.2",
    "PE3": "10.0.0.3",
    "PE4": "10.0.0.4",
}


# ---------------------------------------------------------------------------
# Per-service mappers
# ---------------------------------------------------------------------------

class Refused(ValueError):
    """The request cannot be met in full, so no config is produced."""


class TrackedParams(dict):
    """Remembers which values a mapper read, so an ignored one can be caught."""

    def __init__(self, *args):
        super().__init__(*args)
        self.read = set()

    def __getitem__(self, key):
        self.read.add(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self.read.add(key)
        return super().get(key, default)


# One set of values goes to every router, but these belong to a single router.
_ONE_ROUTER_ONLY = {
    ServiceType.SYSTEM: ("name",),
    ServiceType.BGP: ("peer_ip", "neighbors", "neighbor", "router_id"),
    ServiceType.SRTE: ("to", "endpoint", "dest", "to_ip"),
    ServiceType.STATIC_ROUTE: ("next_hop", "nexthop", "gateway", "via"),
    ServiceType.INTERFACE: ("ipv4_address", "address"),
}


def one_router_only(service_type: ServiceType, params: dict[str, Any], devices: list[str]) -> list[str]:
    """Values that cannot be right on more than one of these routers."""
    return [
        f"{key} is different on each router, and this request names {' and '.join(devices)} "
        "(name one router per request)"
        for key in _ONE_ROUTER_ONLY.get(service_type, ()) if len(devices) > 1 and params.get(key)
    ]


def _first(params: dict[str, Any], *keys: str) -> Any:
    """Return the first present key's value — tolerates small-model variance
    (e.g. 'system_name' vs 'name', 'area_id' vs 'area'). Raises KeyError
    mentioning all tried aliases if none are present."""
    for k in keys:
        if k in params and params[k] is not None:
            return params[k]
    raise KeyError(f"none of {keys!r} present in params")


def _only_one(values, what: str) -> Any:
    """The single distinct value in a list. Refuses rather than pick one."""
    distinct = list(dict.fromkeys(values))
    if len(distinct) != 1:
        raise Refused(f"only one {what} per router is supported, got {distinct}")
    return distinct[0]


def _system_map(device: str, params: dict[str, Any]) -> list[GnmiSetOp]:
    """Set system name.

    Required params: name  (aliases accepted: system_name, hostname)

    Note: /configure/system has no top-level `description` leaf in SR OS
    25.x YANG, so we don't emit one even if the intent mentions it. If a
    user asks to set a description, the right path is
    /configure/system/location or similar — we can add later.
    """
    name = _first(params, "name", "system_name", "hostname")
    return [GnmiSetOp(
        device=device,
        path="/configure/system",
        value={"nokia-conf:name": name},
    )]


def _bgp_map(device: str, params: dict[str, Any]) -> list[GnmiSetOp]:
    """Configure BGP group + optionally a neighbor.

    Required params: group_name, peer_as
    Optional params: router_id (defaults to DEVICE_ROUTER_ID[device]), peer_ip,
                     family (list, defaults to ['ipv4']), autonomous_system,
                     export_policy
    """
    ops: list[GnmiSetOp] = []
    group = _first(params, "group_name", "name", "group")
    peer_as = int(_first(params, "peer_as", "peer_asn", "remote_as"))
    router_id = params.get("router_id") or DEVICE_ROUTER_ID.get(device, "0.0.0.0")

    # 1. Enable BGP + router-id at the container level
    bgp_root: dict[str, Any] = {
        "nokia-conf:admin-state": "enable",
        "nokia-conf:router-id": router_id,
    }
    if "autonomous_system" in params:
        ops.append(GnmiSetOp(
            device=device,
            path="/configure/router[router-name=Base]",
            value={"nokia-conf:autonomous-system": int(params["autonomous_system"])},
        ))
    ops.append(GnmiSetOp(
        device=device,
        path="/configure/router[router-name=Base]/bgp",
        value=bgp_root,
    ))

    # 2. Group
    group_payload: dict[str, Any] = {"peer-as": peer_as}
    if "family" in params:
        family_list = params["family"] if isinstance(params["family"], list) else [params["family"]]
        group_payload["family"] = {f: True for f in family_list}
    else:
        group_payload["family"] = {"ipv4": True}
    ops.append(GnmiSetOp(
        device=device,
        path=f"/configure/router[router-name=Base]/bgp/group[group-name={group}]",
        value=group_payload,
    ))

    # 3. Optional export policy
    if "export_policy" in params:
        ops.append(GnmiSetOp(
            device=device,
            path=f"/configure/router[router-name=Base]/bgp/group[group-name={group}]/export",
            value={"policy": [params["export_policy"]]},
        ))

    # 4. Optional neighbor (auto-bound to this group)
    if peer_ip := params.get("peer_ip"):
        ops.append(GnmiSetOp(
            device=device,
            path=f"/configure/router[router-name=Base]/bgp/neighbor[ip-address={peer_ip}]",
            value={"group": group},
        ))

    return ops


def _ospf_map(device: str, params: dict[str, Any]) -> list[GnmiSetOp]:
    """Configure OSPF area and member interfaces.

    Required params: area (string, e.g. '0' or '0.0.0.0')
    Optional params: interfaces (list of interface names, defaults to ['system']),
                     passive_interfaces (list)
    """
    ops: list[GnmiSetOp] = []
    area = str(_first(params, "area", "area_id"))
    # Area 0 is 0.0.0.0 and area 1 is 0.0.0.1.
    area = str(ipaddress.IPv4Address(int(area) if area.isdigit() else area))

    passive = _clean_interfaces(params, device, "passive_interfaces")
    interfaces = _clean_interfaces(params, device)
    interfaces = list(dict.fromkeys(interfaces + passive)) or ["system"]

    # 1. Enable OSPF
    ops.append(GnmiSetOp(
        device=device,
        path="/configure/router[router-name=Base]/ospf[ospf-instance=0]",
        value={"nokia-conf:admin-state": "enable"},
    ))

    # 2. Area + per-interface membership
    for ifname in interfaces:
        iface_value: dict[str, Any] = {"admin-state": "enable"}
        if ifname in passive:
            iface_value["passive"] = True
        ops.append(GnmiSetOp(
            device=device,
            path=(
                "/configure/router[router-name=Base]/ospf[ospf-instance=0]"
                f"/area[area-id={area}]/interface[interface-name={ifname}]"
            ),
            value=iface_value,
        ))

    return ops


def _vprn_map(device: str, params: dict[str, Any]) -> list[GnmiSetOp]:
    """Create a VPRN service.

    Required params: service_name, service_id
    Optional params: customer (defaults to '1'), router_id, autonomous_system,
                     route_distinguisher, route_target (one, import and export)
    """
    name = _first(params, "service_name", "name", "vprn_name")
    svc_id = int(_first(params, "service_id", "id", "svc_id"))

    value: dict[str, Any] = {
        "nokia-conf:admin-state": "enable",
        "nokia-conf:customer": str(params.get("customer", "1")),
        "nokia-conf:service-id": svc_id,
    }
    if "router_id" in params:
        value["nokia-conf:router-id"] = params["router_id"]
    if "autonomous_system" in params:
        value["nokia-conf:autonomous-system"] = int(params["autonomous_system"])

    ops = [GnmiSetOp(
        device=device,
        path=f"/configure/service/vprn[service-name={name}]",
        value=value,
    )]

    # route-distinguisher lives under bgp-ipvpn/mpls in SR OS 25.x YANG.
    # Emit as a leaf on the mpls container so the MD-CLI serializer produces
    # a flat set statement (nested-dict values get block syntax which SR OS
    # sometimes rejects for list-key context).
    if rd := params.get("route_distinguisher"):
        ops.append(GnmiSetOp(
            device=device,
            path=f"/configure/service/vprn[service-name={name}]/bgp-ipvpn/mpls",
            value={
                "nokia-conf:admin-state": "enable",
                "nokia-conf:route-distinguisher": str(rd),
            },
        ))

    if target := params.get("route_target") or params.get("vrf_target"):
        if isinstance(target, (list, tuple)):
            target = _only_one(target, "route target")
        ops.append(GnmiSetOp(
            device=device,
            path=f"/configure/service/vprn[service-name={name}]/bgp-ipvpn/mpls/vrf-target",
            value={"community": f"target:{str(target).removeprefix('target:')}"},
        ))

    return ops


# Default ports for back-to-back Epipe in the 2-node lab:
#   - "backbone": the wired link between PE1 and PE2 (hybrid-mode port)
#   - "client":   the local customer-facing port (hybrid-mode port)
# Both are in hybrid mode with dot1q encap, so the Epipe SAP uses a
# dot1q tag equal to the service-id, and the existing Base-router
# interfaces coexist on tag 1.
_DEFAULT_BACKBONE_PORT: dict[str, str] = {
    "PE1": "1/1/c1/1", "PE2": "1/1/c1/1", "PE3": "1/1/c1/1", "PE4": "1/1/c1/1",
}
_DEFAULT_CLIENT_PORT: dict[str, str] = {
    "PE1": "1/1/c2/1", "PE2": "1/1/c2/1", "PE3": "1/1/c2/1", "PE4": "1/1/c2/1",
}


def _epipe_map(device: str, params: dict[str, Any]) -> list[GnmiSetOp]:
    """Create an Epipe (L2 point-to-point) service.

    Required params: service_name, service_id
    Optional params:
        customer           (default '1')
        sap, sap_per_device, port
            Explicit SAP overrides. When ANY of these are set, we use
            them verbatim and DO NOT auto-emit backbone + client SAPs.
        spoke_sdp          e.g. '1:700' — binds a far-end spoke-SDP
        backbone_port      override the default 1/1/c1/1 backbone port
        client_port        override the default 1/1/c2/1 client port

    DEFAULT BEHAVIOR (back-to-back, no overrides):
        Emits TWO SAPs per device — a backbone SAP and a client SAP,
        both tagged with dot1q=<service-id>:
            sap 1/1/c1/1:<sid>   (faces the remote PE, tag matches → L2 adj)
            sap 1/1/c2/1:<sid>   (faces the local client)

        With matching tags on the backbone, frames cross-connect:
            client1 → PE1 c2/1:<sid> → PE1 c1/1:<sid> → wire →
            PE2 c1/1:<sid> → PE2 c2/1:<sid> → client2

        SR OS brings the service Oper Up once both SAPs + their parent
        ports are up. No SDPs, no MPLS, no IGP required for the Epipe
        itself (OSPF still helps everything else).

    EXPLICIT BEHAVIOR: if `sap` / `sap_per_device` / `port` is set, we
    honor that exactly and skip the automatic backbone+client pair.
    """
    name = _first(params, "service_name", "name", "epipe_name")
    svc_id = int(_first(params, "service_id", "id", "svc_id"))
    base = f"/configure/service/epipe[service-name={name}]"

    ops: list[GnmiSetOp] = [
        GnmiSetOp(
            device=device,
            path=base,
            value={
                "nokia-conf:admin-state": "enable",
                "nokia-conf:customer": str(params.get("customer", "1")),
                "nokia-conf:service-id": svc_id,
            },
        ),
    ]

    explicit_sap = (
        params.get("sap")
        or (isinstance(params.get("sap_per_device"), dict)
            and params["sap_per_device"].get(device))
        or params.get("port")
    )

    if explicit_sap:
        # Single-SAP mode: emit exactly what the intent specified.
        # Small LLMs sometimes return `sap` as a list rather than a bare string.
        def _coerce_sap(v) -> str:
            return str(_only_one(v, "SAP") if isinstance(v, (list, tuple)) else v)
        ppd = params.get("sap_per_device") or {}
        if isinstance(ppd, dict) and device in ppd:
            sap_id = _coerce_sap(ppd[device])
        elif params.get("sap"):
            s = _coerce_sap(params["sap"])
            sap_id = s if ":" in s else f"{s}:0"
        else:
            sap_id = f"{_coerce_sap(params['port'])}:0"
        ops.append(GnmiSetOp(
            device=device,
            path=f"{base}/sap[sap-id={sap_id}]",
            value={"nokia-conf:admin-state": "enable"},
        ))
    else:
        # Default: back-to-back with two SAPs — backbone + client, both
        # tagged with the service-id. This is what makes the Epipe come
        # Oper Up in the lab without needing MPLS/SDPs.
        backbone_port = params.get("backbone_port") or _DEFAULT_BACKBONE_PORT.get(device.upper())
        client_port   = params.get("client_port")   or _DEFAULT_CLIENT_PORT.get(device.upper())
        for port in (backbone_port, client_port):
            if not port:
                continue
            ops.append(GnmiSetOp(
                device=device,
                path=f"{base}/sap[sap-id={port}:{svc_id}]",
                value={"nokia-conf:admin-state": "enable"},
            ))

    if spoke := params.get("spoke_sdp") or params.get("spoke-sdp"):
        ops.append(GnmiSetOp(
            device=device,
            path=f"{base}/spoke-sdp[sdp-bind-id={spoke}]",
            value={"nokia-conf:admin-state": "enable"},
        ))

    return ops


_ISIS_LEVEL_MAP = {
    "level-1": "1",
    "level-2": "2",
    "level-1-2": "1/2",
    "1": "1", "2": "2", "1/2": "1/2",
    "l1": "1", "l2": "2", "l1-2": "1/2",
}


def _isis_map(device: str, params: dict[str, Any]) -> list[GnmiSetOp]:
    """Configure ISIS.

    Required params: area_address (e.g. '49.0001')
    Optional params:
        level  ('level-1' | 'level-2' | 'level-1-2'; default 'level-2')
        interfaces (list, default ['system'])

    SR OS `level-capability` enum is literal ``1|2|1/2``, not ``level-2``.
    We translate any of the common spellings.
    """
    ops: list[GnmiSetOp] = []
    area = _first(params, "area_address", "area", "area_id")
    level_in = str(params.get("level") or "level-2").lower()
    if level_in not in _ISIS_LEVEL_MAP:
        raise Refused(f"IS-IS level {level_in!r} is not supported")
    level = _ISIS_LEVEL_MAP[level_in]
    interfaces = _clean_interfaces(params, device) or ["system"]

    # 1. Enable ISIS root + area-address + level-capability
    ops.append(GnmiSetOp(
        device=device,
        path="/configure/router[router-name=Base]/isis[isis-instance=0]",
        value={
            "nokia-conf:admin-state": "enable",
            "nokia-conf:area-address": [str(area)],
            "nokia-conf:level-capability": level,
        },
    ))
    # 2. Per-interface membership
    for ifname in interfaces:
        ops.append(GnmiSetOp(
            device=device,
            path=(
                "/configure/router[router-name=Base]/isis[isis-instance=0]"
                f"/interface[interface-name={ifname}]"
            ),
            value={"nokia-conf:admin-state": "enable"},
        ))
    return ops


def _static_route_map(device: str, params: dict[str, Any]) -> list[GnmiSetOp]:
    """Install a single IPv4 static route.

    Required params: prefix (e.g. '10.99.0.0/16'), next_hop (e.g. '10.1.1.1')
    """
    prefix = _first(params, "prefix", "destination", "dest")
    next_hop = _first(params, "next_hop", "nexthop", "gateway", "via")
    return [GnmiSetOp(
        device=device,
        path=(
            "/configure/router[router-name=Base]/static-routes"
            f"/route[ip-prefix={prefix}][route-type=unicast]"
            f"/next-hop[ip-address={next_hop}]"
        ),
        value={"nokia-conf:admin-state": "enable"},
    )]


_QOS_POLICY_ID_WELL_KNOWN = {
    "gold": 100,
    "silver": 200,
    "bronze": 300,
    "platinum": 50,
    "default": 1,
}


def _derive_policy_id(name: str) -> int:
    """Pick a stable sap-ingress policy-id from the policy name.

    SR OS requires a numeric policy-id (1..65535) unless
    `configure qos md-auto-id qos-policy-id-range` is set globally. We
    derive one deterministically from the name so PE1 and PE2 agree (this
    is what makes the symmetry tests still pass) while avoiding collisions
    with default policies 1/2 (reserved by SR OS).
    """
    key = name.strip().lower()
    if key in _QOS_POLICY_ID_WELL_KNOWN:
        return _QOS_POLICY_ID_WELL_KNOWN[key]
    import hashlib
    # 10..9999 range, stable across Python processes (hashlib, not hash()).
    h = int(hashlib.sha256(name.encode()).hexdigest(), 16)
    return (h % 9990) + 10


def _qos_map(device: str, params: dict[str, Any]) -> list[GnmiSetOp]:
    """Create/adjust a Nokia SR OS QoS sap-ingress policy.

    Required params: name  (aliases: policy_name, policy, sap_ingress_policy)
    Optional params:
        policy_id (default: derived from name; see _derive_policy_id)
        queue_id  (default 1; aliases: queue)
        rate      (kbps; becomes {pir: <rate>} on the queue's rate container)
        description

    Emits:
      1. Policy container with policy-id (required by SR OS — without it
         the router rejects with 'QOS #267: policy-id required').
      2. Queue rate leaf (auto-creates parent queue container).
    """
    name = _first(params, "name", "policy_name", "policy", "sap_ingress_policy")
    queue_id = int(params.get("queue_id") or params.get("queue") or 1)
    rate = params.get("rate")
    policy_id = int(params.get("policy_id") or params.get("id") or _derive_policy_id(name))

    base = f"/configure/qos/sap-ingress[sap-ingress-policy-name={name}]"
    ops: list[GnmiSetOp] = [
        GnmiSetOp(
            device=device,
            path=base,
            value={"nokia-conf:policy-id": policy_id},
        ),
    ]

    if desc := params.get("description"):
        ops.append(GnmiSetOp(
            device=device,
            path=base,
            value={"nokia-conf:description": desc},
        ))

    # Queue + rate. Writing the leaf auto-creates parents in SR OS MD-CLI.
    if rate is not None:
        ops.append(GnmiSetOp(
            device=device,
            path=f"{base}/queue[queue-id={queue_id}]/rate",
            value={"pir": int(rate)},
        ))

    return ops


def _interface_map(device: str, params: dict[str, Any]) -> list[GnmiSetOp]:
    """Create/adjust a Base-router IP interface.

    Required: name  (aliases: interface_name, if_name)
    Optional: port, ipv4_address (CIDR or bare), prefix_length, admin_state ('enable'|'disable')
    Empty/missing optional fields are not emitted (SR OS rejects empty leaves).
    """
    name = _first(params, "name", "interface_name", "if_name")
    value: dict[str, Any] = {}
    admin = params.get("admin_state")
    if admin and str(admin).strip():
        value["nokia-conf:admin-state"] = admin
    else:
        # Default: enable (always a good default — SR OS requires something)
        value["nokia-conf:admin-state"] = "enable"
    port = params.get("port")
    if port and str(port).strip():
        value["nokia-conf:port"] = port

    ops = [GnmiSetOp(
        device=device,
        path=f"/configure/router[router-name=Base]/interface[interface-name={name}]",
        value=value,
    )]
    addr = params.get("ipv4_address") or params.get("address")
    if addr:
        ipaddress.IPv4Interface(addr)  # raises ValueError for anything else
        # Accept "10.0.0.1/32" or just "10.0.0.1" with a prefix_length leaf.
        if "/" in addr:
            ip, _, plen = addr.partition("/")
            plen = int(plen)
        else:
            ip = addr
            plen = int(params.get("prefix_length") or 32)
        ops.append(GnmiSetOp(
            device=device,
            path=(
                f"/configure/router[router-name=Base]/interface[interface-name={name}]"
                "/ipv4/primary"
            ),
            value={"nokia-conf:address": ip, "nokia-conf:prefix-length": plen},
        ))
    return ops


_FILTER_ACTIONS = {
    **dict.fromkeys(("drop", "deny", "discard", "block", "reject"), "drop"),
    **dict.fromkeys(("accept", "forward", "permit", "allow"), "accept"),
}
_FILTER_PROTOCOLS = ("tcp", "udp", "tcp-udp", "icmp", "igmp", "gre", "rsvp")


def _filter_action(raw: Any) -> str:
    if str(raw).lower() not in _FILTER_ACTIONS:
        raise Refused(f"filter action {raw!r} is not supported")
    return _FILTER_ACTIONS[str(raw).lower()]


def _ip_filter_map(device: str, params: dict[str, Any]) -> list[GnmiSetOp]:
    """Create an IPv4 filter with at most one entry.

    Required: filter_id  (aliases: id, number, filter_num)
    Optional:
        action          what the entry does, or the default action if nothing is matched
        entry_id        default 10 when there is something to match
        source_prefix, dest_prefix, protocol, source_port, dest_port
        default_action  what happens to everything else, drop unless given
    """
    fid = int(_first(params, "filter_id", "id", "number", "filter_num"))
    base = f"/configure/filter/ip-filter[filter-name={fid}]"
    action = _filter_action(params.get("action") or "drop")

    match: list[tuple[str, dict[str, Any]]] = []
    protocol = params.get("protocol")
    if protocol is not None:
        protocol = str(protocol).lower()
        if protocol not in _FILTER_PROTOCOLS and not (protocol.isdigit() and int(protocol) <= 255):
            raise Refused(f"filter protocol {protocol!r} is not supported")
        match.append(("", {"protocol": protocol}))
    for key, leaf in (("source_prefix", "src-ip"), ("dest_prefix", "dst-ip")):
        if prefix := params.get(key):
            try:
                ipaddress.IPv4Network(prefix, strict=False)
            except ValueError as e:
                raise Refused(f"{key} {prefix!r} is not an IPv4 address or prefix") from e
            match.append((f"/{leaf}", {"address": prefix}))
    for key, leaf in (("source_port", "src-port"), ("dest_port", "dst-port")):
        if (port := params.get(key)) is not None:
            if not str(port).isdigit() or not 0 <= int(port) <= 65535:
                raise Refused(f"{key} {port!r} is not a single port number")
            if protocol not in ("tcp", "udp", "tcp-udp", "6", "17"):
                raise Refused(f"{key} needs protocol tcp or udp")
            match.append((f"/{leaf}", {"eq": int(port)}))

    entry_id = params.get("entry_id") or params.get("entry")
    if not match:
        if entry_id:
            raise Refused("a filter entry needs an address, protocol or port to match")
        default = _filter_action(params.get("default_action") or action)
        return [GnmiSetOp(device=device, path=base, value={"nokia-conf:default-action": default})]

    entry = f"{base}/entry[entry-id={int(entry_id or 10)}]"
    default = _filter_action(params.get("default_action") or "drop")
    ops = [GnmiSetOp(device=device, path=base, value={"nokia-conf:default-action": default})]
    if desc := params.get("description"):
        ops.append(GnmiSetOp(device=device, path=entry, value={"nokia-conf:description": desc}))
    ops += [GnmiSetOp(device=device, path=f"{entry}/match{sub}", value=value) for sub, value in match]
    # [None] is how gNMI JSON writes a setting that has a name and no value.
    ops.append(GnmiSetOp(device=device, path=f"{entry}/action", value={action: [None]}))
    return ops


_DEVICE_NAME_RE = re.compile(r"^(PE|CE|P|RR)\d+$", re.IGNORECASE)


# Matches backbone/client interface names (to_pe1, to_pe2, to_client1, …).
# SR OS is case-sensitive on interface names; the partials only create
# lowercase ones, but small LLMs like to emit `to_PE2` / `to_CLIENT1`.
# Normalize those back to the real canonical form.
_IFNAME_NORMALIZE_RE = re.compile(r"^to_(pe|client|p|rr)(\d+)$", re.IGNORECASE)


def _normalize_ifname(name: str) -> str:
    """Lowercase the `to_PE2` / `to_Client1` family so the generated
    config references the actual interface name on the SR OS routers.
    Leaves unrelated names (`system`, `ge-1/0/0`, etc.) untouched.
    """
    if not name:
        return name
    m = _IFNAME_NORMALIZE_RE.match(str(name))
    return f"to_{m.group(1).lower()}{m.group(2)}" if m else str(name)


def _clean_interfaces(params: dict[str, Any], device: str = "", key: str = "interfaces") -> list[str]:
    """Filter + normalize a flat `interfaces` list from the LLM, with
    per-device peer-name translation.

    Three cleanups, in order:

    1. **Drop device names the LLM mistakenly put in `interfaces`.**
       E.g. "Enable MPLS on PE1 and PE2" sometimes produces
       ``params={"interfaces":["PE1","PE2"]}``. PE1/PE2 are devices,
       not interfaces.

    2. **Normalize casing** of the `to_(pe|client|p|rr)N` family so
       `to_PE2` → `to_pe2`.

    3. **Translate peer-facing names per device.** The LLM emits ONE
       params dict that gets applied to every target. For an intent
       like "Enable LDP on to_pe2 on PE1 and PE2", the name `to_pe2`
       only exists on PE1; on PE2 the analogous backbone interface is
       `to_pe1`. When the ``device`` arg names a PE whose neighbour
       set doesn't include peN, we rewrite `to_peN` to the current
       device's backbone interface. This is why we also supply
       ``params["_topology_ifs"]`` via ``yang_map(..., interface_map=…)``
       from the dispatcher — when present, it's the authoritative
       per-device interface set.
    """
    raw = params.get(key) or []
    interface_map = params.get("_interface_map") or {}   # {role: ifname}
    known = set(params.get("_known_interfaces") or [])   # device's real ifs

    out: list[str] = []
    for s in raw:
        if not s or _DEVICE_NAME_RE.match(str(s)):
            continue
        name = _normalize_ifname(str(s))

        # Per-device translation: if we have a `_known_interfaces` set and
        # this name isn't in it, try to rewrite.
        if known and name not in known:
            # Is it a `to_peX` where peX is not a neighbour of this device?
            m = _IFNAME_NORMALIZE_RE.match(name)
            if m:
                role = "backbone" if m.group(1).lower() in ("pe", "p", "rr") else "access"
                substitute = interface_map.get(role)
                if substitute and substitute in known:
                    name = substitute
                else:
                    raise Refused(f"{device} has no interface {name}")
        out.append(name)
    return list(dict.fromkeys(out))


def _mpls_map(device: str, params: dict[str, Any]) -> list[GnmiSetOp]:
    """Enable base MPLS (with companion RSVP).

    SR OS 25.x refuses `mpls admin-state enable` unless RSVP is also
    enabled (MINOR #4001: 'RSVP needs to be present along with MPLS').
    We emit RSVP first so the pair validates together.

    If the caller provides `interfaces`, they're added under both mpls/
    and rsvp/. Device-name-shaped entries (PE1/PE2) are filtered out —
    a common LLM mistake.
    """
    ops: list[GnmiSetOp] = [
        GnmiSetOp(
            device=device,
            path="/configure/router[router-name=Base]/rsvp",
            value={"nokia-conf:admin-state": "enable"},
        ),
        GnmiSetOp(
            device=device,
            path="/configure/router[router-name=Base]/mpls",
            value={"nokia-conf:admin-state": "enable"},
        ),
    ]
    for ifname in _clean_interfaces(params, device):
        ops.append(GnmiSetOp(
            device=device,
            path=(
                "/configure/router[router-name=Base]/rsvp"
                f"/interface[interface-name={ifname}]"
            ),
            value={"nokia-conf:admin-state": "enable"},
        ))
        ops.append(GnmiSetOp(
            device=device,
            path=(
                "/configure/router[router-name=Base]/mpls"
                f"/interface[interface-name={ifname}]"
            ),
            value={"nokia-conf:admin-state": "enable"},
        ))
    return ops


def _ldp_map(device: str, params: dict[str, Any]) -> list[GnmiSetOp]:
    """Enable LDP + (optionally) interface-parameters interfaces.

    Drops entries that look like device names (common LLM mistake).
    """
    ops: list[GnmiSetOp] = [
        GnmiSetOp(
            device=device,
            path="/configure/router[router-name=Base]/ldp",
            value={"nokia-conf:admin-state": "enable"},
        ),
    ]
    for ifname in _clean_interfaces(params, device):
        ops.append(GnmiSetOp(
            device=device,
            path=(
                "/configure/router[router-name=Base]/ldp/interface-parameters"
                f"/interface[ip-int-name={ifname}]"
            ),
            value={"nokia-conf:admin-state": "enable"},
        ))
    return ops


def _vpls_map(device: str, params: dict[str, Any]) -> list[GnmiSetOp]:
    """Create a VPLS (Virtual Private LAN Service) — multipoint L2 broadcast
    domain. Minimum viable: service-id + customer + admin-state enable on
    each PE. Multi-endpoint SAPs are typically added per-device; if `sap`
    or `sap_per_device` is supplied we honour it.
    """
    name = _first(params, "service_name", "name", "vpls_name")
    svc_id = int(_first(params, "service_id", "id", "svc_id"))
    customer = str(params.get("customer", "1"))
    base = f"/configure/service/vpls[service-name={name}]"
    ops: list[GnmiSetOp] = [
        GnmiSetOp(
            device=device,
            path=base,
            value={
                "nokia-conf:admin-state": "enable",
                "nokia-conf:customer": customer,
                "nokia-conf:service-id": svc_id,
            },
        ),
    ]
    # Accept the same sap shapes the epipe mapper does.
    ppd = params.get("sap_per_device") or {}
    if isinstance(ppd, dict) and device in ppd:
        sap_raw = ppd[device]
    else:
        sap_raw = params.get("sap") or params.get("port")
    if sap_raw:
        if isinstance(sap_raw, (list, tuple)):
            sap_raw = _only_one(sap_raw, "SAP")
        s = str(sap_raw)
        sap_id = s if ":" in s else f"{s}:{svc_id}"
        ops.append(GnmiSetOp(
            device=device,
            path=f"{base}/sap[sap-id={sap_id}]",
            value={"nokia-conf:admin-state": "enable"},
        ))
    return ops


def _srte_map(device: str, params: dict[str, Any]) -> list[GnmiSetOp]:
    """Create a Segment-Routing-TE LSP on SR OS 25.10.

    Minimum viable shape that passes `configure private … validate`:

        /configure router "Base" rsvp admin-state enable   # required by SR OS
        /configure router "Base" mpls admin-state enable   # even for SR-TE
        /configure router "Base" mpls path "empty" admin-state enable
        /configure router "Base" mpls lsp "<name>" {
            admin-state enable
            type  p2p-sr-te         # NOT "sr-te"
            to    10.0.0.2
            primary "empty" { admin-state enable }    # list keyed on path-name
        }

    Gotchas this version handles (the earlier speculative impl failed on
    these against the live SR SIM):
      * MPLS enable is rejected by SR OS unless RSVP is ALSO admin-state
        enable at the router level. We emit both (RSVP config is harmless
        for pure-SR-TE use — rsvp is just the "signalling module
        present" flag).
      * `primary` is a list keyed on `path-name`. The referenced path
        must already exist under `mpls/path[path-name=…]`; we emit a
        named path (default "empty") first.
      * `type` enum is `p2p-sr-te` — not `sr-te`.

    Bandwidth, metric and controller (PCE) settings are not mapped. The
    pipeline refuses a request that needs them.
    """
    name = _first(
        params, "service_name", "lsp_name", "name", "tunnel_name",
    )
    endpoint = (
        params.get("to") or params.get("endpoint")
        or params.get("dest") or params.get("to_ip")
    )
    if str(params.get("init_mode") or "pcc").lower() != "pcc":
        raise Refused("PCE-initiated LSPs are not supported")
    # The model may answer with the router's name: use its loopback.
    endpoint = DEVICE_ROUTER_ID.get(str(endpoint).upper(), endpoint)
    try:
        ipaddress.IPv4Address(endpoint)
    except ValueError as e:
        raise Refused(f"an SR-TE LSP needs an IPv4 endpoint, got {endpoint!r}") from e
    path_name = str(params.get("path_name") or params.get("path") or "empty")

    base_router = "/configure/router[router-name=Base]"
    mpls_base = f"{base_router}/mpls"
    lsp_path = f"{mpls_base}/lsp[lsp-name={name}]"

    ops: list[GnmiSetOp] = [
        # 1. RSVP must be admin-state enable alongside MPLS (SR OS rule).
        GnmiSetOp(device=device, path=f"{base_router}/rsvp",
                  value={"nokia-conf:admin-state": "enable"}),
        # 2. MPLS itself.
        GnmiSetOp(device=device, path=mpls_base,
                  value={"nokia-conf:admin-state": "enable"}),
        # 3. Named path the LSP will reference.
        GnmiSetOp(device=device,
                  path=f"{mpls_base}/path[path-name={path_name}]",
                  value={"nokia-conf:admin-state": "enable"}),
        # 4. LSP with type + endpoint.
        GnmiSetOp(
            device=device,
            path=lsp_path,
            value={
                "nokia-conf:admin-state": "enable",
                "nokia-conf:type":        "p2p-sr-te",
                "nokia-conf:to":          str(endpoint),
            },
        ),
        # 5. Bind primary to the named path.
        GnmiSetOp(
            device=device,
            path=f"{lsp_path}/primary[path-name={path_name}]",
            value={"nokia-conf:admin-state": "enable"},
        ),
    ]
    return ops


_DISPATCH = {
    ServiceType.SYSTEM: _system_map,
    ServiceType.BGP: _bgp_map,
    ServiceType.OSPF: _ospf_map,
    ServiceType.ISIS: _isis_map,
    ServiceType.VPRN: _vprn_map,
    ServiceType.EPIPE: _epipe_map,
    ServiceType.VPLS:  _vpls_map,
    ServiceType.STATIC_ROUTE: _static_route_map,
    ServiceType.QOS: _qos_map,
    ServiceType.INTERFACE: _interface_map,
    ServiceType.IP_FILTER: _ip_filter_map,
    ServiceType.MPLS: _mpls_map,
    ServiceType.LDP: _ldp_map,
    ServiceType.SRTE: _srte_map,
}


# ---------------------------------------------------------------------------
# Public tool entry point
# ---------------------------------------------------------------------------

def yang_map(
    device: str,
    service_type: ServiceType,
    params: dict[str, Any],
) -> list[GnmiSetOp]:
    """Map a structured service request to gNMI SET operations for one device.

    The function stays pure: same inputs → same outputs. This is what
    gives us symmetric per-device ops without the LLM being in charge of
    the loop.
    """
    if device not in DEVICE_IP:
        raise ValueError(f"unknown device {device!r}; known: {sorted(DEVICE_IP)}")

    st = ServiceType(service_type) if not isinstance(service_type, ServiceType) else service_type

    mapper = _DISPATCH.get(st)
    if mapper is None:
        raise ValueError(
            f"no yang_map rule for service_type={st.value!r}. "
            f"Supported: {[s.value for s in _DISPATCH]}"
        )
    try:
        return mapper(device, params)
    except KeyError as e:
        raise ValueError(
            f"missing required param for {st.value} on {device}: {e.args[0]}"
        ) from e
