"""Checks on the pipeline output.

The agent can produce a structurally-valid IntentResponse (Pydantic parses it)
that is still semantically wrong — wrong devices, asymmetric ops across PE1
and PE2, bogus AS numbers, non-configure paths, etc.

Raising ModelRetry sends the reason back to the model and samples again,
enforced against deterministic domain rules rather than a fuzzy LLM
judge.

The checks run on every agent output regardless of model. They are pure
functions of the IntentResponse — no I/O.
"""
from __future__ import annotations

from collections import Counter
from typing import List

from models.base import IntentResponse, GnmiSetOp
from core.yang_tools import DEVICE_IP


class ModelRetry(Exception):
    """The output failed a check; the message goes back to the model."""


# ---------------------------------------------------------------------------
# Individual checks. Each raises ModelRetry on failure with a message the
# LLM can use to correct itself on the next pass. Kept as separate functions
# so they can be tested independently.
# ---------------------------------------------------------------------------

def check_devices_known(resp: IntentResponse) -> None:
    """Every device in per_device must be one we can actually reach."""
    unknown = [dp.device for dp in resp.per_device if dp.device not in DEVICE_IP]
    if unknown:
        raise ModelRetry(
            f"unknown device(s) {unknown!r}. Valid devices are "
            f"{sorted(DEVICE_IP)}. Call _yang_map_tool with one of these."
        )


def check_paths_are_configure(resp: IntentResponse) -> None:
    """Every op path must target SR OS config tree (/configure/...)."""
    bad: List[str] = []
    for dp in resp.per_device:
        for op in dp.ops:
            if not op.path.startswith("/configure/"):
                bad.append(f"{dp.device}:{op.path}")
    if bad:
        raise ModelRetry(
            f"ops must target the /configure/ tree, got: {bad[:5]}. "
            "Do not target /state/; state is read-only."
        )


def check_ops_device_matches_parent(resp: IntentResponse) -> None:
    """Each op's .device must equal its parent DevicePayload.device."""
    mismatches: List[str] = []
    for dp in resp.per_device:
        for op in dp.ops:
            if op.device != dp.device:
                mismatches.append(f"parent={dp.device} op.device={op.device} path={op.path}")
    if mismatches:
        raise ModelRetry(
            "op.device does not match its DevicePayload.device: "
            f"{mismatches[:3]}. Set op.device = DevicePayload.device."
        )


def check_at_least_one_device(resp: IntentResponse) -> None:
    """Empty per_device means the agent never called the tool. Retry."""
    if not resp.per_device:
        raise ModelRetry(
            "per_device is empty. You MUST call _yang_map_tool once per "
            "target device per service before returning IntentResponse."
        )


def check_every_device_has_ops(resp: IntentResponse) -> None:
    """Each DevicePayload must contain at least one op.

    Catches the failure mode where the agent parses the intent, populates
    per_device with the right device names, but never actually calls the
    tool — so every device has an empty ops list and the response is a
    successful-looking no-op.
    """
    empty = [dp.device for dp in resp.per_device if not dp.ops]
    if empty:
        raise ModelRetry(
            f"devices {empty!r} have zero ops. You must call "
            "_yang_map_tool(device, service_type, params) for EVERY target "
            "device and include the returned ops in that device's "
            "DevicePayload.ops."
        )


def check_symmetry_across_devices(resp: IntentResponse) -> None:
    """If intent applies to 2+ devices, their op shapes must match.

    This is the whole point of the agent-pipeline rewrite. We compute the
    per-device "op signature" — the set of path *templates* with list keys
    stripped — and require all devices to share the same signature.

    Example (PE1 and PE2 both got a VPRN + BGP):
        PE1: {/configure/router[]/bgp, /configure/service/vprn[]}
        PE2: {/configure/router[]/bgp, /configure/service/vprn[]}  ← OK

    If PE1 has a vprn but PE2 only has a bgp, this fails.
    """
    if len(resp.per_device) < 2:
        return

    def _signature(ops: List[GnmiSetOp]) -> tuple:
        # Strip list-key values inside [] to template-match.
        # e.g. "/configure/service/vprn[service-name=ACME]" → ".../vprn[]"
        def strip(p: str) -> str:
            import re
            return re.sub(r"\[[^\]]*\]", "[]", p)
        return tuple(sorted(Counter(strip(o.path) for o in ops).items()))

    sigs = {dp.device: _signature(dp.ops) for dp in resp.per_device}
    unique = set(sigs.values())
    if len(unique) > 1:
        # Format a compact diff for the LLM
        lines = [f"  {dev}: {sig}" for dev, sig in sigs.items()]
        raise ModelRetry(
            "Asymmetric ops across devices — this is what the agent pipeline "
            "exists to prevent. You must call _yang_map_tool with the SAME "
            "service_type and params for every target device.\n"
            "Current per-device op signatures:\n" + "\n".join(lines)
        )


def check_service_params_sane(resp: IntentResponse) -> None:
    """Lightweight semantic checks on common service params.

    Keeps the LLM honest about what it extracted. Adds no new deps.
    """
    params = resp.intent.params or {}

    # BGP AS: private use 64512-65534, public 1-64495, 2-byte max 65535,
    # 4-byte expansion up to 4294967295. We just require > 0 and < 2^32.
    for key in ("as_number", "peer_as", "autonomous_system"):
        if key in params:
            try:
                v = int(params[key])
            except (TypeError, ValueError):
                raise ModelRetry(f"params.{key} must be a positive integer, got {params[key]!r}")
            if not (1 <= v <= 4294967295):
                raise ModelRetry(f"params.{key}={v} is out of range (1..4294967295)")

    # service_id: required for VPRN/Epipe, must be a positive int.
    if "service_id" in params:
        try:
            sid = int(params["service_id"])
        except (TypeError, ValueError):
            raise ModelRetry(f"params.service_id must be a positive integer, got {params['service_id']!r}")
        if sid <= 0:
            raise ModelRetry(f"params.service_id={sid} must be > 0")

    # MTU: reasonable range
    if "mtu" in params:
        try:
            mtu = int(params["mtu"])
        except (TypeError, ValueError):
            raise ModelRetry(f"params.mtu must be an integer, got {params['mtu']!r}")
        if not (576 <= mtu <= 9600):
            raise ModelRetry(f"params.mtu={mtu} outside sane range 576..9600")


# ---------------------------------------------------------------------------
# Aggregator — the single entry point the agent decorator calls.
# ---------------------------------------------------------------------------

_CHECKS = (
    check_at_least_one_device,
    check_every_device_has_ops,
    check_devices_known,
    check_ops_device_matches_parent,
    check_paths_are_configure,
    check_service_params_sane,
    check_symmetry_across_devices,
)


def validate_intent_response(resp: IntentResponse) -> IntentResponse:
    """Run every check in order. First failure raises ModelRetry.

    Returning the same IntentResponse on success keeps the validator a
    pure pass-through.
    """
    for chk in _CHECKS:
        chk(resp)
    return resp
