"""Pydantic data models.

These are the structures that carry intent through the
pipeline: NLP → NormalizedIntent → yang_map(...) → GnmiSetOp.

The same NormalizedIntent on PE1 and PE2 produces structurally identical
GnmiSetOps (only device-keyed values differ), which is how we get
symmetric multi-device configs by construction.
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class ServiceType(str, Enum):
    SYSTEM = "system"
    BGP = "bgp"
    OSPF = "ospf"
    ISIS = "isis"
    VPRN = "vprn"
    EPIPE = "epipe"
    VPLS = "vpls"
    EVPN = "evpn"
    INTERFACE = "interface"
    STATIC_ROUTE = "static_route"
    QOS = "qos"
    IP_FILTER = "ip_filter"
    MPLS = "mpls"
    LDP = "ldp"
    SRTE = "srte"


class Vendor(str, Enum):
    NOKIA_SROS = "nokia_sros"
    NOKIA_SRLINUX = "nokia_srlinux"
    CISCO_IOSXR = "cisco_iosxr"
    JUNIPER_JUNOS = "juniper_junos"


# ---------------------------------------------------------------------------
# Intent
# ---------------------------------------------------------------------------

class Endpoint(BaseModel):
    """A device + optional interface reference in the intent."""
    device: str = Field(..., description="Device name, e.g. 'PE1'")
    port: Optional[str] = Field(
        None, description="Port ID on SR OS, e.g. '1/1/c2/1'. None for router-level services."
    )
    ipv4_address: Optional[str] = Field(
        None, description="IP with prefix length, e.g. '192.168.100.254/24'"
    )


class NormalizedIntent(BaseModel):
    """Single source of truth for a parsed intent.

    The LLM produces this in *one* call by calling the `extract_intent` tool.
    Downstream steps are deterministic."""
    service_type: ServiceType
    service_name: str = Field(..., description="Human-readable service identifier")
    service_id: Optional[int] = Field(
        None, description="Numeric SR OS service-id (required for VPRN/Epipe/etc.)"
    )
    endpoints: list[Endpoint] = Field(default_factory=list)
    params: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Service-specific parameters: as_number, route_target, vni, area, "
            "peer_as, peer_ip, customer, mtu, rate, etc."
        ),
    )


class IntentExtraction(BaseModel):
    """Minimal structured output the LLM must produce.

    The LLM is only responsible for turning free-form text into this tiny
    object. Everything else — device iteration, YANG path rendering,
    symmetry — is pure Python downstream. This is deliberately narrow so
    even small local models can satisfy the schema reliably.
    """
    service_type: ServiceType = Field(
        ...,
        description=(
            "One of: system, bgp, ospf, isis, vprn, epipe, static_route."
        ),
    )
    service_name: str = Field(
        "default",
        description="A short service identifier (e.g. 'ACME', 'iBGP', 'core-pe').",
    )
    params: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Service-specific params. SAME dict used for every target "
            "device — yang_map will substitute device-keyed values "
            "(router-id, etc.) automatically."
        ),
    )
    notes: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Output: per-device gNMI SET operations
# ---------------------------------------------------------------------------

class GnmiSetOp(BaseModel):
    """A single gNMI SET operation produced by yang_map.

    Ready to be pushed via gnmic:
        gnmic -a <device-ip> set --update-path <path> --update-value <JSON value>
    """
    device: str = Field(..., description="Target device, e.g. 'PE1'")
    path: str = Field(
        ..., description="gNMI/YANG path, e.g. '/configure/service/vprn[service-name=ACME]'"
    )
    value: dict[str, Any] = Field(
        ...,
        description="JSON payload (keys use the 'nokia-conf:' prefix for SR OS SET).",
    )
    operation: Literal["update", "replace", "delete"] = "update"


class DevicePayload(BaseModel):
    """All gNMI SET ops for a single device, grouped for easy push-per-device."""
    device: str
    ops: list[GnmiSetOp]


class IntentResponse(BaseModel):
    """Final envelope the agent returns.

    Per-device ops are symmetric for symmetric intents because yang_map is
    a pure function of (service_type, device, params): same service_type,
    same params → same ops schema on every device."""
    intent: NormalizedIntent
    per_device: list[DevicePayload]
    notes: list[str] = Field(default_factory=list)
