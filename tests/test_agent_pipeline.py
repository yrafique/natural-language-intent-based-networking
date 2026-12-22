"""Tests for the extraction pipeline and its renderer.

Three tests:
  1. Unit test: mock the model call and confirm the rest of the pipeline.
  2. Unit test: render_response shape.
  3. Integration-style: hit Ollama if reachable; skip otherwise. Asserts
     symmetry between PE1 and PE2 ops (same count, same path templates).
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

# Make src/ importable the same way test_yang_tools.py does.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from models.base import (  # noqa: E402
    DevicePayload,
    Endpoint,
    GnmiSetOp,
    IntentResponse,
    NormalizedIntent,
    ServiceType,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ollama_reachable() -> bool:
    base = os.environ.get("LLM_API_BASE") or os.environ.get("OLLAMA_HOST") or "http://localhost:11434"
    url = base.rstrip("/").rstrip("/v1") + "/api/tags"
    try:
        with urllib.request.urlopen(url, timeout=2) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
        return False


def _canned_response() -> IntentResponse:
    return IntentResponse(
        intent=NormalizedIntent(
            service_type=ServiceType.VPRN,
            service_name="ACME",
            service_id=200,
            endpoints=[
                Endpoint(device="PE1"),
                Endpoint(device="PE2"),
            ],
            params={"service_name": "ACME", "service_id": 200},
        ),
        per_device=[
            DevicePayload(
                device="PE1",
                ops=[GnmiSetOp(
                    device="PE1",
                    path="/configure/service/vprn[service-name=ACME]",
                    value={"nokia-conf:service-id": 200, "nokia-conf:admin-state": "enable", "nokia-conf:customer": "1"},
                )],
            ),
            DevicePayload(
                device="PE2",
                ops=[GnmiSetOp(
                    device="PE2",
                    path="/configure/service/vprn[service-name=ACME]",
                    value={"nokia-conf:service-id": 200, "nokia-conf:admin-state": "enable", "nokia-conf:customer": "1"},
                )],
            ),
        ],
        notes=["canned test response"],
    )


# ---------------------------------------------------------------------------
# Test 1: mock Agent, confirm run_agent_pipeline returns canned response
# ---------------------------------------------------------------------------

def test_run_agent_pipeline_extracts_then_dispatches_per_device():
    """New architecture: LLM returns IntentExtraction via raw OpenAI-compat
    JSON mode; agent_pipeline loops yang_map in pure Python. We mock
    `_extract_once` to bypass the HTTP call but exercise the real
    yang_map dispatch and validator path."""
    from core import agent_pipeline
    from models.base import IntentExtraction

    extraction = IntentExtraction(
        service_type=ServiceType.VPRN,
        service_name="ACME",
        params={"service_name": "ACME", "service_id": 200},
    )

    with patch.object(agent_pipeline, "_extract_once", return_value=extraction) as m:
        out = agent_pipeline.run_agent_pipeline(
            "Create VPRN ACME on PE1 and PE2 with service-id 200",
            ["PE1", "PE2"],
        )

    # Real yang_map produced the ops — we get a genuine IntentResponse.
    assert out.intent.service_type == ServiceType.VPRN
    assert [dp.device for dp in out.per_device] == ["PE1", "PE2"]
    # Symmetry by construction: both devices have the same op count and
    # same path template.
    assert len(out.per_device[0].ops) == len(out.per_device[1].ops) >= 1
    p1 = out.per_device[0].ops[0].path
    p2 = out.per_device[1].ops[0].path
    assert p1 == p2  # list keys are literal (service-name=ACME) — identical

    # _extract_once was called with a prompt referencing the intent + devices.
    prompt = m.call_args[0][0]
    assert "PE1" in prompt and "PE2" in prompt
    assert "ACME" in prompt
    # First-pass only when the first response validates (happy path).
    assert m.call_count == 1


def test_run_agent_pipeline_rejects_empty_inputs():
    from core import agent_pipeline
    with pytest.raises(ValueError):
        agent_pipeline.run_agent_pipeline("", ["PE1"])
    with pytest.raises(ValueError):
        agent_pipeline.run_agent_pipeline("something", [])


# ---------------------------------------------------------------------------
# Test 2: IntentResponse → rendered config
# ---------------------------------------------------------------------------

def test_render_response_shape():
    """Tuple shape + config rendering. We stub the on-router validator so
    the test runs without live routers (and doesn't vary based on whether
    the lab is up)."""
    from core import agent_pipeline
    from core.agent_pipeline import render_response

    resp = _canned_response()
    with patch.object(agent_pipeline, "_validate_on_router",
                      return_value=("unvalidated", ["stubbed"])):
        gen_cfg, deploy_log, status, target_devices, configs = render_response(
            resp, requested_devices=["PE1", "PE2"]
        )

    # 5-tuple with correct types
    assert isinstance(gen_cfg, str) and "/configure service vprn" in gen_cfg
    assert isinstance(deploy_log, list) and any("PE1" in line for line in deploy_log)
    assert status == "unvalidated"
    assert target_devices == ["PE1", "PE2"]
    assert set(configs.keys()) == {"PE1", "PE2"}

    for dev in ("PE1", "PE2"):
        entry = configs[dev]
        assert entry["validation_status"] == "unvalidated"
        assert isinstance(entry["config"], str)
        # Config is MD-CLI inline-set lines, not JSON
        assert "/configure service vprn" in entry["config"]
        assert "service-id 200" in entry["config"]
        # paths are exposed so post-commit verifier can target them
        assert "paths" in entry and entry["paths"]
        assert entry["paths"][0].startswith("/configure/")


def test_render_response_marks_missing_device():
    """If the agent skipped a requested device, that device should be flagged."""
    from core import agent_pipeline
    from core.agent_pipeline import render_response

    resp = IntentResponse(
        intent=NormalizedIntent(
            service_type=ServiceType.SYSTEM,
            service_name="sysname",
            params={"name": "core"},
        ),
        per_device=[
            DevicePayload(
                device="PE1",
                ops=[GnmiSetOp(device="PE1", path="/configure/system",
                               value={"nokia-conf:name": "core"})],
            ),
            # PE2 intentionally missing
        ],
    )

    with patch.object(agent_pipeline, "_validate_on_router",
                      return_value=("unvalidated", ["stubbed"])):
        _, _, status, target_devices, configs = render_response(
            resp, requested_devices=["PE1", "PE2"]
        )
    assert target_devices == ["PE1", "PE2"]
    assert configs["PE1"]["validation_status"] == "unvalidated"
    assert configs["PE2"]["validation_status"] == "error"
    assert status == "partially_validated"


# ---------------------------------------------------------------------------
# Test 3: integration — actually hit Ollama (skipped if not reachable)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not _ollama_reachable(), reason="ollama not reachable")
def test_agent_pipeline_end_to_end_symmetry():
    """With a real Ollama backend, ensure PE1 and PE2 get the same op shapes.

    Small local models sometimes fail to honor the IntentResponse schema
    (tool-call limitations, JSON compliance, etc.). When that happens we skip
    rather than fail — the wiring is what this test covers; model quality is
    out of scope.
    """
    from core.agent_pipeline import run_agent_pipeline

    try:
        resp = run_agent_pipeline(
            "Create VPRN ACME on PE1 and PE2 with service-id 200",
            ["PE1", "PE2"],
        )
    except RuntimeError as e:
        pytest.skip(f"local model could not satisfy schema: {e}")

    assert isinstance(resp, IntentResponse)
    devs = {p.device for p in resp.per_device}
    assert {"PE1", "PE2"}.issubset(devs), f"missing devices, got {devs}"

    pe1 = next(p for p in resp.per_device if p.device == "PE1")
    pe2 = next(p for p in resp.per_device if p.device == "PE2")

    assert len(pe1.ops) == len(pe2.ops), "op count diverged"
    # Path templates identical (path itself is identical because service_name is shared)
    assert [o.path for o in pe1.ops] == [o.path for o in pe2.ops]
    # And keyset symmetry inside each op's payload
    for a, b in zip(pe1.ops, pe2.ops):
        assert set(a.value.keys()) == set(b.value.keys())
