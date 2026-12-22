"""Catch syntax from other router systems in the generated text."""
from __future__ import annotations

from typing import List

ANTI_PATTERNS: List[str] = [
    "ethernet-1/",            # SR Linux port naming
    "network-instance",       # SR Linux VRF naming
    "subinterface",           # SR Linux subinterface
    "set protocols",          # Junos style
    "router bgp",            # Cisco/Arista flat CLI
    "ip route ",             # Cisco static route
    "interface Ethernet",    # Arista/Cisco interface
    "interface GigabitEthernet",  # Cisco IOS
    " ip address ",          # Cisco IP assignment
    "vrf definition",        # Cisco VRF
    "address-family ",       # Cisco address-family
    "neighbor { address",    # Wrong BGP neighbor syntax (should be neighbor "IP" { })
    "neighbor { ip",         # Wrong BGP neighbor syntax
    "source-address",        # Wrong ip-filter match (use src-ip { address } instead)
    "match { source",        # Wrong ip-filter match (use src-ip { address } instead)
    "match { destination",   # Wrong ip-filter match (use dst-ip { address } instead)
]


def check_anti_patterns(config_text: str) -> List[str]:
    """Return every pattern found in ``config_text``; empty means clean."""
    return [p for p in ANTI_PATTERNS if p in config_text]
