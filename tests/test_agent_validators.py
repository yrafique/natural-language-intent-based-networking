"""Unit tests for the output validators.

Every check should raise ModelRetry with a message the LLM can
understand on the next pass. Pass cases must return the same IntentResponse
unchanged (pure pass-through).
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import pytest

from models.base import (
    DevicePayload,
    GnmiSetOp,
    IntentResponse,
    NormalizedIntent,
    ServiceType,
)
from core.agent_validators import (
    ModelRetry,
    check_at_least_one_device,
    check_devices_known,
    check_every_device_has_ops,
    check_ops_device_matches_parent,
    check_paths_are_configure,
    check_service_params_sane,
    check_symmetry_across_devices,
    validate_intent_response,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _intent(
    service_type: ServiceType = ServiceType.VPRN,
    service_name: str = "ACME",
    service_id: int = 200,
    params_extra: dict | None = None,
) -> NormalizedIntent:
    p = {"service_name": service_name, "service_id": service_id}
    if params_extra:
        p.update(params_extra)
    return NormalizedIntent(
        service_type=service_type,
        service_name=service_name,
        service_id=service_id,
        params=p,
    )


def _op(device: str, path: str) -> GnmiSetOp:
    return GnmiSetOp(device=device, path=path, value={"x": 1})


def _resp(per_device: list[DevicePayload], intent: NormalizedIntent | None = None) -> IntentResponse:
    return IntentResponse(
        intent=intent or _intent(),
        per_device=per_device,
        notes=[],
    )


# ---------------------------------------------------------------------------
# check_at_least_one_device
# ---------------------------------------------------------------------------

def test_empty_per_device_retries():
    with pytest.raises(ModelRetry, match="per_device is empty"):
        check_at_least_one_device(_resp([]))


def test_non_empty_per_device_passes():
    check_at_least_one_device(_resp([
        DevicePayload(device="PE1", ops=[_op("PE1", "/configure/system")])
    ]))


# ---------------------------------------------------------------------------
# check_every_device_has_ops — catches the "agent parsed but didn't call tool" case
# ---------------------------------------------------------------------------

def test_empty_ops_list_retries():
    with pytest.raises(ModelRetry, match="zero ops"):
        check_every_device_has_ops(_resp([
            DevicePayload(device="PE1", ops=[]),
            DevicePayload(device="PE2", ops=[]),
        ]))


def test_partial_empty_ops_retries():
    """One device has ops, another doesn't — still a fail."""
    with pytest.raises(ModelRetry, match="zero ops"):
        check_every_device_has_ops(_resp([
            DevicePayload(device="PE1", ops=[_op("PE1", "/configure/system")]),
            DevicePayload(device="PE2", ops=[]),
        ]))


def test_all_devices_with_ops_pass():
    check_every_device_has_ops(_resp([
        DevicePayload(device="PE1", ops=[_op("PE1", "/configure/system")]),
        DevicePayload(device="PE2", ops=[_op("PE2", "/configure/system")]),
    ]))


# ---------------------------------------------------------------------------
# check_devices_known
# ---------------------------------------------------------------------------

def test_unknown_device_retries():
    with pytest.raises(ModelRetry, match="unknown device"):
        check_devices_known(_resp([
            DevicePayload(device="PE99", ops=[_op("PE99", "/configure/system")])
        ]))


def test_known_device_passes():
    check_devices_known(_resp([
        DevicePayload(device="PE1", ops=[_op("PE1", "/configure/system")]),
        DevicePayload(device="PE2", ops=[_op("PE2", "/configure/system")]),
    ]))


# ---------------------------------------------------------------------------
# check_paths_are_configure
# ---------------------------------------------------------------------------

def test_state_path_retries():
    with pytest.raises(ModelRetry, match="/configure/ tree"):
        check_paths_are_configure(_resp([
            DevicePayload(device="PE1", ops=[_op("PE1", "/state/router")])
        ]))


def test_configure_paths_pass():
    check_paths_are_configure(_resp([
        DevicePayload(device="PE1", ops=[
            _op("PE1", "/configure/system"),
            _op("PE1", "/configure/router[router-name=Base]/bgp"),
        ])
    ]))


# ---------------------------------------------------------------------------
# check_ops_device_matches_parent
# ---------------------------------------------------------------------------

def test_device_mismatch_retries():
    with pytest.raises(ModelRetry, match="does not match"):
        check_ops_device_matches_parent(_resp([
            DevicePayload(device="PE1", ops=[_op("PE2", "/configure/system")])
        ]))


def test_device_match_passes():
    check_ops_device_matches_parent(_resp([
        DevicePayload(device="PE1", ops=[_op("PE1", "/configure/system")]),
        DevicePayload(device="PE2", ops=[_op("PE2", "/configure/system")]),
    ]))


# ---------------------------------------------------------------------------
# check_symmetry_across_devices — the key invariant
# ---------------------------------------------------------------------------

def test_single_device_never_asymmetric():
    # One device alone is trivially symmetric with itself.
    check_symmetry_across_devices(_resp([
        DevicePayload(device="PE1", ops=[_op("PE1", "/configure/system")])
    ]))


def test_symmetric_two_devices_pass():
    check_symmetry_across_devices(_resp([
        DevicePayload(device="PE1", ops=[
            _op("PE1", "/configure/service/vprn[service-name=ACME]"),
            _op("PE1", "/configure/router[router-name=Base]/bgp"),
        ]),
        DevicePayload(device="PE2", ops=[
            _op("PE2", "/configure/service/vprn[service-name=ACME]"),
            _op("PE2", "/configure/router[router-name=Base]/bgp"),
        ]),
    ]))


def test_different_list_keys_still_symmetric():
    """PE1 vprn[ACME] vs PE2 vprn[ACME] should match even if the key value
    differed — list keys are stripped to [] for the signature."""
    check_symmetry_across_devices(_resp([
        DevicePayload(device="PE1", ops=[_op("PE1", "/configure/service/vprn[service-name=A]")]),
        DevicePayload(device="PE2", ops=[_op("PE2", "/configure/service/vprn[service-name=A]")]),
    ]))


def test_asymmetric_ops_retries():
    """PE1 gets vprn+bgp, PE2 only gets bgp → retry."""
    with pytest.raises(ModelRetry, match="Asymmetric"):
        check_symmetry_across_devices(_resp([
            DevicePayload(device="PE1", ops=[
                _op("PE1", "/configure/service/vprn[service-name=ACME]"),
                _op("PE1", "/configure/router[router-name=Base]/bgp"),
            ]),
            DevicePayload(device="PE2", ops=[
                _op("PE2", "/configure/router[router-name=Base]/bgp"),
            ]),
        ]))


def test_different_op_counts_retry():
    """Same path but PE1 has it twice, PE2 once — retry."""
    with pytest.raises(ModelRetry, match="Asymmetric"):
        check_symmetry_across_devices(_resp([
            DevicePayload(device="PE1", ops=[
                _op("PE1", "/configure/router[router-name=Base]/bgp"),
                _op("PE1", "/configure/router[router-name=Base]/bgp"),
            ]),
            DevicePayload(device="PE2", ops=[
                _op("PE2", "/configure/router[router-name=Base]/bgp"),
            ]),
        ]))


# ---------------------------------------------------------------------------
# check_service_params_sane
# ---------------------------------------------------------------------------

def test_negative_as_retries():
    intent = _intent(params_extra={"as_number": -1})
    with pytest.raises(ModelRetry, match="as_number"):
        check_service_params_sane(_resp([
            DevicePayload(device="PE1", ops=[_op("PE1", "/configure/router[router-name=Base]/bgp")])
        ], intent=intent))


def test_non_numeric_service_id_retries():
    intent = _intent(params_extra={"service_id": "abc"})
    with pytest.raises(ModelRetry, match="service_id"):
        check_service_params_sane(_resp([
            DevicePayload(device="PE1", ops=[_op("PE1", "/configure/service/vprn[service-name=A]")])
        ], intent=intent))


def test_insane_mtu_retries():
    intent = _intent(params_extra={"mtu": 99999})
    with pytest.raises(ModelRetry, match="mtu"):
        check_service_params_sane(_resp([
            DevicePayload(device="PE1", ops=[_op("PE1", "/configure/system")])
        ], intent=intent))


def test_sane_params_pass():
    intent = _intent(params_extra={
        "as_number": 65000,
        "service_id": 200,
        "mtu": 9000,
    })
    check_service_params_sane(_resp([
        DevicePayload(device="PE1", ops=[_op("PE1", "/configure/system")])
    ], intent=intent))


# ---------------------------------------------------------------------------
# Aggregator
# ---------------------------------------------------------------------------

def test_aggregator_happy_path_returns_same_object():
    r = _resp([
        DevicePayload(device="PE1", ops=[_op("PE1", "/configure/system")]),
        DevicePayload(device="PE2", ops=[_op("PE2", "/configure/system")]),
    ])
    out = validate_intent_response(r)
    assert out is r


def test_aggregator_first_failure_short_circuits():
    # Put an unknown device AND an asymmetric layout. Unknown-device check
    # runs before symmetry, so we should see *unknown device* message, not
    # the symmetry message.
    with pytest.raises(ModelRetry, match="unknown device"):
        validate_intent_response(_resp([
            DevicePayload(device="PE99", ops=[_op("PE99", "/configure/system")]),
            DevicePayload(device="PE1",  ops=[
                _op("PE1", "/configure/system"),
                _op("PE1", "/configure/router[router-name=Base]/bgp"),
            ]),
        ]))
