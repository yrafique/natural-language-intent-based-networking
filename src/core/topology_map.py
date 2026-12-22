"""Parse a containerlab topology YAML into a queryable adjacency table.

Replaces the hardcoded per-device port dictionaries previously used by
``src/core/yang_tools.py`` for deciding which local port on a PE faces a
given peer. All lookups are driven by the ``links:`` section of a clab
topology file; role inference is driven by each peer's ``kind:`` field,
with a name-regex fallback for nodes that do not declare a kind.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml

# SR SIM naming convention: the Linux-side interface "eX-Y-cZ-N" is bound
# to SR OS port "X/Y/cZ/N". We translate at parse time so all downstream
# consumers see SR-OS-formatted port identifiers.
_SRSIM_IFACE_RE = re.compile(r"^e(\d+)-(\d+)-c(\d+)-(\d+)$")

# Fallback role inference when a node lacks a `kind:` field in the topo.
_NAME_ROLE_RULES: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"^pe\d+$"), "pe"),
    (re.compile(r"^client\d+$"), "client"),
    (re.compile(r"^rr\d+$"), "rr"),
]

# Map containerlab `kind:` values to an abstract node category.
_KIND_TO_CATEGORY: Dict[str, str] = {
    "nokia_srsim": "pe",
    "nokia_sros": "pe",
    "linux": "client",
}


def _translate_port(raw: str) -> str:
    """Translate a clab endpoint interface token to SR-OS port form.

    ``e1-1-c1-1`` → ``1/1/c1/1``. ``eth1`` and any other literal is
    returned unchanged.
    """
    m = _SRSIM_IFACE_RE.match(raw)
    if m:
        return f"{m.group(1)}/{m.group(2)}/c{m.group(3)}/{m.group(4)}"
    return raw


def _category_for(node: str, kind: Optional[str]) -> str:
    """Classify a node as 'pe' / 'client' / 'rr' / 'unknown'."""
    if kind and kind in _KIND_TO_CATEGORY:
        return _KIND_TO_CATEGORY[kind]
    for pat, cat in _NAME_ROLE_RULES:
        if pat.match(node):
            return cat
    return "unknown"


def _role_from_perspective(self_cat: str, peer_cat: str) -> str:
    """Return the adjacency role recorded on ``self``'s side.

    - PE ↔ PE                → 'backbone' on both sides
    - PE ↔ client            → 'access' on PE side, 'uplink' on client
    - anything ↔ RR          → 'control-plane'
    - otherwise              → 'unknown'
    """
    if "rr" in (self_cat, peer_cat):
        return "control-plane"
    if self_cat == "pe" and peer_cat == "pe":
        return "backbone"
    if self_cat == "pe" and peer_cat == "client":
        return "access"
    if self_cat == "client" and peer_cat == "pe":
        return "uplink"
    return "unknown"


@dataclass
class TopologyMap:
    """Adjacency table built from a containerlab topology file.

    Attributes:
        adjacency: Maps ``(device, local_port)`` → dict with keys
            ``neighbor``, ``neighbor_port``, ``role``.
        node_kinds: Maps ``device`` → clab ``kind:`` value (or None).
    """

    adjacency: Dict[Tuple[str, str], Dict[str, str]] = field(default_factory=dict)
    node_kinds: Dict[str, Optional[str]] = field(default_factory=dict)

    # ------------------------------------------------------------------ #
    # Construction
    # ------------------------------------------------------------------ #

    @classmethod
    def from_clab_yaml(cls, path: str | Path) -> "TopologyMap":
        """Load and parse a containerlab topology YAML file."""
        data = yaml.safe_load(Path(path).read_text())
        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data: Dict) -> "TopologyMap":
        """Build a TopologyMap from an already-parsed clab topology dict."""
        topology = (data or {}).get("topology", {}) or {}
        nodes = topology.get("nodes", {}) or {}
        links = topology.get("links", []) or []

        node_kinds: Dict[str, Optional[str]] = {
            name: (spec or {}).get("kind") for name, spec in nodes.items()
        }

        tm = cls(node_kinds=node_kinds)

        for link in links:
            endpoints = (link or {}).get("endpoints") or []
            if len(endpoints) != 2:
                continue
            try:
                a_node, a_if = endpoints[0].split(":", 1)
                b_node, b_if = endpoints[1].split(":", 1)
            except (ValueError, AttributeError):
                continue

            a_port = _translate_port(a_if)
            b_port = _translate_port(b_if)

            a_cat = _category_for(a_node, node_kinds.get(a_node))
            b_cat = _category_for(b_node, node_kinds.get(b_node))

            tm.adjacency[(a_node, a_port)] = {
                "neighbor": b_node,
                "neighbor_port": b_port,
                "role": _role_from_perspective(a_cat, b_cat),
            }
            tm.adjacency[(b_node, b_port)] = {
                "neighbor": a_node,
                "neighbor_port": a_port,
                "role": _role_from_perspective(b_cat, a_cat),
            }

        return tm

    # ------------------------------------------------------------------ #
    # Queries
    # ------------------------------------------------------------------ #

    def devices(self) -> List[str]:
        """Return the sorted list of devices that have at least one link."""
        return sorted({dev for (dev, _port) in self.adjacency.keys()})

    def port_between(self, device: str, neighbor: str) -> Optional[str]:
        """Return the local port on ``device`` that connects to ``neighbor``.

        Returns None if the two are not directly adjacent. When multiple
        links exist between the pair (parallel links), the first match in
        sorted-port order is returned for determinism.
        """
        matches = [
            port
            for (dev, port), info in self.adjacency.items()
            if dev == device and info["neighbor"] == neighbor
        ]
        if not matches:
            return None
        return sorted(matches)[0]

    def find_port(
        self,
        device: str,
        role: str,
        preferred_neighbor: Optional[str] = None,
    ) -> Optional[str]:
        """Return a local port on ``device`` matching ``role``.

        If ``preferred_neighbor`` is given and a link to that neighbor
        exists with the requested role, its port wins. Otherwise the
        first port in sorted order is returned for stable behaviour on
        full-mesh topologies (e.g. pe1 has 3 backbone neighbours).
        Returns None if no such port exists.
        """
        candidates = [
            (port, info)
            for (dev, port), info in self.adjacency.items()
            if dev == device and info["role"] == role
        ]
        if not candidates:
            return None

        if preferred_neighbor is not None:
            for port, info in candidates:
                if info["neighbor"] == preferred_neighbor:
                    return port
            # Preferred neighbor not found at this role — fall through to
            # the deterministic pick rather than raising, since the caller
            # asked for a role and we have one.

        return sorted(port for port, _ in candidates)[0]
