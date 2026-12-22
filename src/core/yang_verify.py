"""YANG-path-targeted post-commit verification.

Maps each YANG path written by the pipeline to the SR OS MD-CLI `show` /
`info` commands a human would run to confirm the change actually landed.
Replaces the old "run show service-using vprn for every intent" generic
verifier so the UI shows commands that are relevant to the intent.

Public API
----------
verify_commands_for_paths(paths: Iterable[str]) -> list[str]
    Returns an ordered, deduplicated list of commands to run for the union
    of paths. Always includes `environment more false` first (disables
    pagination) and `exit all` last (exits config mode if the session
    entered it).
"""
from __future__ import annotations

import re
from typing import Callable, Iterable, List, Match, Tuple


# (pattern, handler(match) -> list[cli]) — first match wins per path.
# Keep handlers returning just the body commands; header/footer added later.
_Handler = Callable[[Match[str]], List[str]]
_RULES: List[Tuple[re.Pattern, _Handler]] = [
    # Whole-box
    (
        re.compile(r"^/configure/system(?:/.*)?$"),
        lambda m: ["/show system information"],
    ),

    # BGP
    (
        re.compile(r"^/configure/router\[router-name=Base\]/bgp(?:/.*)?$"),
        lambda m: [
            "/show router bgp summary",
            "/show router bgp group",
            "/show router bgp neighbor",
        ],
    ),

    # OSPF
    (
        re.compile(r"^/configure/router\[router-name=Base\]/ospf(?:\[[^\]]+\])?(?:/.*)?$"),
        lambda m: [
            "/show router ospf neighbor",
            "/show router ospf interface",
            "/show router ospf status",
        ],
    ),

    # ISIS
    (
        re.compile(r"^/configure/router\[router-name=Base\]/isis(?:\[[^\]]+\])?(?:/.*)?$"),
        lambda m: [
            "/show router isis adjacency",
            "/show router isis interface",
            "/show router isis status",
        ],
    ),

    # Static routes
    (
        re.compile(r"^/configure/router\[router-name=Base\]/static-routes(?:/.*)?$"),
        lambda m: [
            "/show router route-table protocol static",
        ],
    ),

    # Router interfaces (system, to_peX, to_clientY)
    (
        re.compile(r"^/configure/router\[router-name=Base\]/interface\[interface-name=([^\]]+)\]"),
        lambda m: [
            f'/show router interface "{m.group(1)}" detail',
        ],
    ),

    # VPRN — operator wants to see the just-pushed tree + confirm the
    # service is registered in SR OS's service db. `show service
    # service-using` does not accept `service-name` as a filter keyword
    # (MINOR #2201), so we list + use `info` for the per-service detail.
    (
        re.compile(r"^/configure/service/vprn\[service-name=([^\]]+)\]"),
        lambda m: [
            "/show service service-using",
            "/show service sap-using",
            f'info /configure service vprn "{m.group(1)}"',
        ],
    ),

    # Epipe
    (
        re.compile(r"^/configure/service/epipe\[service-name=([^\]]+)\]"),
        lambda m: [
            "/show service service-using",
            "/show service sap-using",
            "/show service sdp-using",
            f'info /configure service epipe "{m.group(1)}"',
        ],
    ),

    # VPLS (multipoint L2)
    (
        re.compile(r"^/configure/service/vpls\[service-name=([^\]]+)\]"),
        lambda m: [
            "/show service service-using",
            "/show service sap-using",
            f'info /configure service vpls "{m.group(1)}"',
        ],
    ),

    # SR-TE LSPs
    (
        re.compile(r"^/configure/router\[router-name=Base\]/mpls/lsp\[lsp-name=([^\]]+)\]"),
        lambda m: [
            "/show router mpls lsp",
            f'info /configure router "Base" mpls lsp "{m.group(1)}"',
        ],
    ),

    # Physical ports
    (
        re.compile(r"^/configure/port\[port-id=([^\]]+)\]"),
        lambda m: [
            f'/show port {m.group(1)}',
        ],
    ),

    # QoS sap-ingress policies — in MD-CLI, `info` is the right verb for
    # showing the just-pushed policy tree. It takes a leading path with a
    # SINGLE slash: `info /configure qos sap-ingress "Gold"`. Using
    # `/info /configure …` (two leading slashes) fails with
    # MINOR #2203 "Invalid element - currently not allowed".
    # For associations use `/show service sap-using qos-sap-ingress` —
    # `/show qos sap-ingress-policy …` is classic-CLI and not present in
    # the MD-CLI show tree (MINOR #2201 "Unknown element").
    (
        re.compile(r"^/configure/qos/sap-ingress\[sap-ingress-policy-name=([^\]]+)\]"),
        lambda m: [
            f'info /configure qos sap-ingress "{m.group(1)}"',
            f'/show service sap-using qos-sap-ingress {m.group(1)}',
        ],
    ),

    # QoS sap-egress policies (future-proof)
    (
        re.compile(r"^/configure/qos/sap-egress\[sap-egress-policy-name=([^\]]+)\]"),
        lambda m: [
            f'info /configure qos sap-egress "{m.group(1)}"',
            f'/show service sap-using qos-sap-egress {m.group(1)}',
        ],
    ),

    # IP filters — `show filter ip` + inline info for the specific filter
    (
        re.compile(r"^/configure/filter/ip-filter\[filter-name=([^\]]+)\]"),
        lambda m: [
            f'/show filter ip {m.group(1)}',
            f'info /configure filter ip-filter {m.group(1)}',
        ],
    ),

    # MPLS (base)
    (
        re.compile(r"^/configure/router\[router-name=Base\]/mpls(?:/.*)?$"),
        lambda m: [
            "/show router mpls status",
            "/show router mpls interface",
        ],
    ),

    # LDP (base)
    (
        re.compile(r"^/configure/router\[router-name=Base\]/ldp(?:/.*)?$"),
        lambda m: [
            "/show router ldp status",
            "/show router ldp session",
            "/show router ldp interface",
        ],
    ),

    # Fallback: any /configure/service/XYZ[name=...] — best-effort lookup
    (
        re.compile(r"^/configure/service/(\w+)\[service-name=([^\]]+)\]"),
        lambda m: [
            f'/show service service-using service-name "{m.group(2)}"',
        ],
    ),
]


_HEADER = "environment more false"
_FOOTER = "exit all"


def verify_commands_for_paths(paths: Iterable[str]) -> List[str]:
    """Return the ordered, deduplicated CLI commands that confirm the paths
    were applied. Safe to send to a router via SSH as a single multiline
    input.

    Examples
    --------
    >>> verify_commands_for_paths(["/configure/service/vprn[service-name=ACME]"])
    ['environment more false',
     '/show service service-using',
     '/show service sap-using',
     'info /configure service vprn "ACME"',
     'exit all']

    >>> verify_commands_for_paths(["/configure/router[router-name=Base]/bgp"])
    ['environment more false',
     '/show router bgp summary',
     '/show router bgp group',
     '/show router bgp neighbor',
     'exit all']
    """
    seen: List[str] = []

    def _add(cmd: str) -> None:
        if cmd not in seen:
            seen.append(cmd)

    _add(_HEADER)

    matched_any = False
    for path in paths:
        path = (path or "").strip()
        if not path:
            continue
        for pattern, handler in _RULES:
            m = pattern.match(path)
            if m:
                matched_any = True
                for cli in handler(m):
                    _add(cli)
                break

    if not matched_any:
        # Safety net: if we don't recognize any of the paths, fall back to
        # the old generic shows so the UI at least shows *something*.
        for cli in (
            "/show service service-using",
            "/show router interface",
        ):
            _add(cli)

    _add(_FOOTER)
    return seen
