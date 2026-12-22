"""Extraction pipeline: one LLM call, deterministic multi-device
dispatch.

Why this module exists
----------------------
The previous per-device LLM loop produced asymmetric configs: PE1 got a
VPRN, PE2 got a different BGP group. Earlier we tried a tool-call agent
(LLM decides to call yang_map once per device), but that put the model in
charge of *orchestrating* the call loop — and small local models slip
there: they forget a param, they call the tool for only one device, they
exhaust retries.

The right abstraction for this problem is:

  1. ONE LLM call. Its job is ONLY parameter extraction — natural
     language -> IntentExtraction (service_type, service_name, params).
     Narrow schema, easy to satisfy. Pydantic validates it and malformed
     JSON is retried. No tools.

  2. Pure Python for-loop calls `yang_map(device, service_type, params)`
     once per target device with the SAME extracted params. Symmetry is
     a property of `for` — not a prompt instruction the model must
     follow.

  3. Validators run on the assembled IntentResponse. If a check fails
     (unknown device, out-of-range param, asymmetric paths), we re-run
     the LLM ONCE with the error appended to the prompt ("reanalyze and
     act"). Bounded — one refinement attempt, then we surface the
     failure. No multi-hop retry cliffs.

Public entry points
-------------------
run_agent_pipeline(intent_text, target_devices) -> IntentResponse
render_response(resp, ...) -> config text, log and check results per device
"""
from __future__ import annotations

import json
import os
import re as _re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from pydantic import ValidationError
from models.base import (
    DevicePayload,
    GnmiSetOp,
    IntentExtraction,
    IntentResponse,
    NormalizedIntent,
    ServiceType,
)
from core.request_check import added, contains, lost
from core.yang_tools import Refused, TrackedParams, one_router_only, yang_map
from core.agent_validators import ModelRetry, validate_intent_response
from core.cli_lint import check_anti_patterns
from core.facet_loader import facet_prompt_block


# ---------------------------------------------------------------------------
# Model wiring
# ---------------------------------------------------------------------------

def _resolve_model_name() -> str:
    return (
        os.environ.get("IBN_LLM_MODEL")
        or os.environ.get("LLM_MODEL")
        or "llama3.1:8b"
    )


def _resolve_api_base() -> str:
    base = (
        os.environ.get("LLM_API_BASE")
        or os.environ.get("OLLAMA_HOST")
        or "http://localhost:11434"
    )
    if not base.rstrip("/").endswith("/v1"):
        base = base.rstrip("/") + "/v1"
    return base


def _chat_completions_url() -> str:
    return _resolve_api_base().rstrip("/") + "/chat/completions"


# ---------------------------------------------------------------------------
# System prompt — narrow, extraction-only
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You are IBN's network intent extractor.

Given a natural-language network intent, output an IntentExtraction with
three fields: service_type, service_name, and params.

SERVICE TYPES AND REQUIRED PARAMS:

  system:        params = {"name": "<hostname>"}
  bgp:           params = {"group_name": "<name>", "peer_as": <int>,
                           "peer_ip": "<ip>" (optional),
                           "autonomous_system": <int> (optional, this router's own AS),
                           "family": ["ipv4"] (optional)}
  ospf:          params = {"area": "0.0.0.0",
                           "interfaces": [...] (optional, defaults ["system"]),
                           "passive_interfaces": [...] (optional)}
  isis:          params = {"area_address": "49.0001",
                           "level": "level-2" (optional),
                           "interfaces": [...] (optional)}
  vprn:          params = {"service_name": "<name>", "service_id": <int>,
                           "customer": "1" (default),
                           "route_distinguisher": "<rd>" (optional),
                           "route_target": "<rt>" (optional)}
  epipe:         params = {"service_name": "<name>", "service_id": <int>,
                           "customer": "1" (default)}
  vpls:          params = {"service_name": "<name>", "service_id": <int>,
                           "customer": "1" (default)}
                 Trigger words: "VPLS", "broadcast domain", "E-LAN",
                 "multipoint L2".
  srte:          params = {"service_name": "<lsp-name>",
                           "to": "<endpoint-ipv4>",
                           "init_mode": "pcc"|"pce" (default "pcc"),
                           "pce_address": "<ip>" (only when init_mode=pce),
                           "min_bandwidth": "<N>Gbps" (opt),
                           "metric": "igp"|"te"|"latency" (opt)}
                 Triggered by "SR-TE LSP", "segment-routing TE",
                 "PCC-initiated", "PCE-initiated", "optimized for
                 bandwidth", "optimized for latency".
  static_route:  params = {"prefix": "a.b.c.d/m", "next_hop": "a.b.c.d"}
  qos:           params = {"name": "<policy-name>",
                           "queue_id": <int, default 1>,
                           "rate": <kbps, becomes pir on the queue>}
                 (aliases: policy_name/policy ↔ name, queue ↔ queue_id)
                 Triggered by phrases like "apply QoS sap-ingress policy …",
                 "queue N rate M", "Gold/Silver/Bronze QoS policy".
  interface:     params = {"name": "<if-name>", "port": "1/1/cX/Y" (opt),
                           "ipv4_address": "<addr>[/<plen>]" (opt),
                           "admin_state": "enable"|"disable" (opt)}
  ip_filter:     params = {"filter_id": <int>,
                           "entry_id": <int> (opt),
                           "action": "drop"|"deny"|"forward" (what happens to
                             the traffic that matches),
                           "source_prefix": "a/b", "dest_prefix": "a/b" (opt),
                           "protocol": "tcp"|"udp"|"icmp"|... (opt),
                           "source_port": <int>, "dest_port": <int> (opt),
                           "default_action": "drop"|"forward" (only if the
                             intent says what happens to all other traffic)}
  mpls:          params = {"interfaces": ["<if-name>", ...] (opt)}
  ldp:           params = {"interfaces": ["<if-name>", ...] (opt)}
                 NOTE: if user says "MPLS and LDP" pick mpls as primary;
                 the current pipeline handles one service per intent.

RULES:
  - Include every value the intent gives. Do not add values it does not give.
  - Pick the single best service_type for the intent. If multiple services
    are needed, pick the primary one.
  - Use the SAME params dict for every target device — yang_map applies
    per-device values automatically.
  - Numeric params MUST be numbers (not strings).
  - If the user doesn't specify service_id, derive from trailing digits of
    the service name (e.g. "VPN200" -> 200), else default to 100.
  - If the user doesn't specify a group_name for BGP, default to "ibgp".
  - For OSPF area '0', use "0.0.0.0".
"""


# ---------------------------------------------------------------------------
# Raw OpenAI-compat JSON-mode extraction.
#
# Structured output is often done with tool calls. Small local models
# struggle with that protocol; they produce perfectly valid JSON when asked via
# `response_format: {"type":"json_object"}` but fail when asked via a
# tool-call wrapper. We target the native JSON mode directly and validate
# the reply with Pydantic. Deterministic, portable, no framework magic.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Keyword pre-classifier — picks the likely service_type before the main LLM
# call so we can load the right YANG facet into the prompt. Keeps us to ONE
# LLM round-trip. The LLM is still free to pick a different service_type; the
# facet just biases the context it sees.
# ---------------------------------------------------------------------------

_SERVICE_KEYWORDS: Dict[str, List[str]] = {
    "system":       ["hostname", "system name", "system-name", "rename"],
    "bgp":          ["bgp", "peer-as", "peer as", "autonomous-system", "neighbor"],
    "ospf":         ["ospf", "area 0", "ospfv2"],
    "isis":         ["isis", "is-is", "level-2"],
    "vprn":         ["vprn", "l3vpn", "vrf", "route-distinguisher"],
    "epipe":        ["epipe", "pseudowire", "e-line", "p2p l2vpn"],
    "vpls":         ["vpls", "broadcast domain", "e-lan", "multipoint l2"],
    "srte":         ["sr-te", "srte", "segment-routing te", "segment routing te",
                     "pcc-initiated", "pcc init", "pce-initiated", "pce init",
                     "optimized for bandwidth", "optimized for latency",
                     "min-bandwidth", "te-metric"],
    "static_route": ["static route", "next-hop", "static-route"],
    "qos":          ["qos", "sap-ingress", "gold", "silver", "bronze", "policy rate"],
    "interface":    ["ipv4 address", "admin-state", "configure port"],
    "ip_filter":    ["acl", "filter", "deny", "permit"],
    "mpls":         ["mpls", "rsvp", "lsp"],
    "ldp":          ["ldp"],
}


def _preclassify_service_type(intent_text: str) -> Optional[str]:
    """Cheap keyword match → best-guess service_type for facet selection.

    Returns None when nothing scores. Ties are broken by declaration order in
    _SERVICE_KEYWORDS (system first, so ambiguous hostname-y intents win).
    """
    text = (intent_text or "").lower()
    best: Optional[str] = None
    best_score = 0
    for svc, kws in _SERVICE_KEYWORDS.items():
        score = sum(1 for kw in kws if kw in text)
        if score > best_score:
            best_score = score
            best = svc
    return best


def _build_enriched_prompt(
    intent_text: str,
    target_devices: List[str],
    vendor: str = "nokia",
) -> str:
    """Assemble the user-prompt packet: intent + YANG facet + light
    device context. Works without a facet for the service.
    """
    parts: List[str] = [
        f"TARGET DEVICES: {target_devices}",
    ]

    svc = _preclassify_service_type(intent_text)
    if svc:
        block = facet_prompt_block(vendor, svc)
        if block:
            parts.append(block)

    # Device context: which interfaces EXIST on each target. This
    # is the cure for LLM hallucination (e.g. "all interfaces on PE1"
    # making the model invent "to_pe3" on a 2-node topo).
    # Derived from the active containerlab YAML via TopologyMap — same
    # source of truth the dispatcher uses.
    ctx_block = _build_device_context(target_devices)
    if ctx_block:
        parts.append(ctx_block)

    parts.append(
        "Target devices are Nokia SR OS 25.10 routers. "
        "Use SR OS MD-CLI paths only (NOT SR Linux / network-instance). "
        "Only reference interfaces explicitly listed in DEVICE CONTEXT above — "
        "do NOT invent names."
    )

    parts.append(f"\nINTENT:\n{intent_text.strip()}")
    return "\n\n".join(parts)


def _build_device_context(target_devices: List[str]) -> str:
    """Compose a DEVICE CONTEXT block listing the real interfaces and
    port-roles for each target, pulled from the active clab topology.
    Keeps the LLM grounded to names that actually exist.
    """
    try:
        from core.topology_map import TopologyMap
    except Exception:
        return ""
    from pathlib import Path
    base = Path(__file__).resolve().parent.parent.parent / "containerlab"
    for name in ("topo-2node.clab.yml",):
        path = base / name
        if not path.is_file():
            continue
        try:
            tm = TopologyMap.from_clab_yaml(str(path))
        except Exception:
            continue
        lines: List[str] = ["DEVICE CONTEXT (real interfaces — do not invent names):"]
        for dev in target_devices:
            dev_lc = dev.lower()
            if dev_lc not in tm.devices():
                continue
            # Every entry in tm.adjacency that has this device as the
            # local side. Add the implicit `system` loopback.
            ifs = [("system", None, "loopback")]
            for (local_dev, local_port), info in tm.adjacency.items():
                if local_dev != dev_lc:
                    continue
                iface_name = _iface_name_hint(info["neighbor"], info["role"])
                ifs.append((iface_name, local_port, info["role"]))
            # Render:  PE1: system(loopback), to_pe2(1/1/c1/1, backbone→pe2), ...
            pretty = ", ".join(
                f"{n}({p}, {r})" if p else f"{n}({r})"
                for (n, p, r) in ifs
            )
            lines.append(f"  {dev.upper()}: {pretty}")
        return "\n".join(lines) if len(lines) > 1 else ""
    return ""


def _iface_name_hint(neighbor: str, role: str) -> str:
    """Best-guess interface name from a neighbor + role. The real lab
    uses `to_pe<N>` / `to_client<N>` / `system` conventions — reflect
    that so the LLM sees realistic names, not container ids.
    """
    n = (neighbor or "").lower()
    if n.startswith("pe") or n.startswith("p") or n.startswith("rr"):
        return f"to_{n}"
    if n.startswith("client"):
        return f"to_{n}"
    return f"to_{n}" if n else role


def _extract_once(user_prompt: str, timeout: int = 90) -> IntentExtraction:
    body = {
        "model": _resolve_model_name(),
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0.1,
        "max_tokens": int(os.environ.get("LLM_MAX_TOKENS", "700")),
    }
    api_key = os.environ.get("OPENAI_API_KEY") or "ollama"
    req = urllib.request.Request(
        _chat_completions_url(),
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = json.loads(resp.read())

    content = raw["choices"][0]["message"]["content"]
    # Some small models wrap JSON in markdown fences even in json_object mode.
    content = content.strip()
    if content.startswith("```"):
        content = content.split("```", 2)[1]
        if content.startswith("json\n"):
            content = content[5:]
        content = content.strip("` \n")
    return IntentExtraction.model_validate_json(content)


# ---------------------------------------------------------------------------
# Deterministic dispatch
# ---------------------------------------------------------------------------

NAME_ALIASES = ("service_name", "name", "policy_name", "policy",
                "sap_ingress_policy", "group_name", "epipe_name", "vprn_name")


def _merge_top_level_into_params(extraction: IntentExtraction) -> Dict[str, Any]:
    """Merge IntentExtraction top-level fields into params so mappers that
    look for service_name/name/policy-name etc inside params find them
    regardless of where the LLM placed them.

    Small local models are inconsistent: sometimes they emit
        {"service_name":"PLINE","params":{"service_id":700,"customer":"1"}}
    and sometimes
        {"service_name":"PLINE","params":{"service_name":"PLINE","service_id":700}}
    Either is schema-valid. We normalize to the second form downstream.
    """
    # Strip None / empty-string values — small models love emitting null
    # placeholders for optional params, and mapper helpers then mistake
    # `"entry_id" in params` (True, value=None) for "entry_id was set".
    params: Dict[str, Any] = {
        k: v for k, v in (extraction.params or {}).items()
        if v is not None and v != ""
    }
    if extraction.service_name:
        # Only supply as a fallback — don't override an explicit params key.
        for alias in NAME_ALIASES:
            params.setdefault(alias, extraction.service_name)
    return params


def _load_topology():
    """Return a TopologyMap for the active clab topo, or None."""
    try:
        from core.topology_map import TopologyMap
    except Exception:
        return None
    from pathlib import Path
    base = Path(__file__).resolve().parent.parent.parent / "containerlab"
    for name in ("topo-2node.clab.yml",):
        path = base / name
        if path.is_file():
            try:
                return TopologyMap.from_clab_yaml(str(path))
            except Exception:
                continue
    return None


def _resolve_device_interfaces(dev: str, tm=None) -> tuple[list, dict]:
    """Return (known_interfaces, interface_map) for a device.

    * known_interfaces: every interface name that actually exists on
      the device, e.g. ["system", "to_pe2", "to_client1"] on 2-node PE1.
    * interface_map: role → interface name, e.g.
      {"backbone": "to_pe2", "access": "to_client1", "loopback": "system"}.

    Used by _clean_interfaces in the mapper to rewrite per-device:
    an LLM `interfaces: ["to_pe2"]` applied to PE2 gets translated to
    PE2's backbone interface (`to_pe1`) rather than pushing a
    guaranteed-fail interface reference.
    """
    tm = tm or _load_topology()
    if tm is None:
        return [], {}
    dev_lc = dev.lower()
    if dev_lc not in tm.devices():
        return [], {}
    known = ["system"]
    role_if: dict[str, str] = {"loopback": "system"}
    for (local_dev, local_port), info in tm.adjacency.items():
        if local_dev != dev_lc:
            continue
        neighbour = (info.get("neighbor") or "").lower()
        role = info.get("role", "unknown")
        ifname = f"to_{neighbour}" if neighbour else f"if_{local_port}"
        known.append(ifname)
        # First-seen wins per role: enough for the two-router lab.
        role_if.setdefault(role, ifname)
    return known, role_if


def _dispatch(extraction: IntentExtraction, target_devices: List[str]) -> IntentResponse:
    """Run yang_map for each target device with the same params.

    This is the pure-Python step that replaces the previous tool-call loop.
    Symmetry is guaranteed because every device is handled by the same
    function with the same inputs (except `device` itself).
    """
    per_device: List[DevicePayload] = []
    errors: List[str] = []

    base_params = _merge_top_level_into_params(extraction)
    tm = _load_topology()

    for dev in target_devices:
        # Per-device topology enrichment: _clean_interfaces uses these to
        # translate peer-facing names (e.g. "to_pe2" on PE2 → "to_pe1"
        # because PE2's backbone neighbour is pe1, not pe2).
        known_ifs, interface_map = _resolve_device_interfaces(dev, tm=tm)
        params = TrackedParams(base_params)
        params["_known_interfaces"] = known_ifs
        params["_interface_map"] = interface_map
        try:
            ops = yang_map(dev, extraction.service_type, params)
        except Refused:
            raise
        except ValueError as e:
            errors.append(f"{dev}: {e}")
            continue
        per_device.append(DevicePayload(device=dev, ops=ops))

    if errors:
        # One router without config is not a partial success.
        raise ModelRetry("; ".join(errors))
    params["_unread"] = [
        k for k, v in params.items()
        if not k.startswith("_") and k not in params.read
        and not (k in NAME_ALIASES and v == extraction.service_name)
    ]

    intent = NormalizedIntent(
        service_type=extraction.service_type,
        service_name=extraction.service_name,
        service_id=params.get("service_id"),
        params=params,
    )
    notes = list(extraction.notes)
    return IntentResponse(intent=intent, per_device=per_device, notes=notes)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

# Tunable retry budget. Default 3 (initial + 3 refinements = up to 4 LLM
# calls) is reasonable: small local models sometimes
# need one targeted nudge to emit valid JSON, and bumping past 3 rarely
# helps. Override with IBN_MAX_RETRIES.
_MAX_REANALYSE_RETRIES = int(os.environ.get("IBN_MAX_RETRIES", "3"))


def _check_against_request(intent_text: str, response: IntentResponse) -> None:
    """Refuse if anything asked for is missing. Note anything nobody asked for."""
    params = response.intent.params
    service = response.intent.service_type.value
    problems = one_router_only(response.intent.service_type, params, [d.device for d in response.per_device])
    for key in params.pop("_unread", []):
        # A value the request gave must be used. One the model made up can go.
        if any(contains(v, intent_text) for v in _flat(params[key])):
            problems.append(f"{key}={params[key]} is not supported for {service}")
        else:
            response.notes.append(f"ignored {key}={params.pop(key)}: not in the request, not supported")
    config = "\n".join(_ops_to_mdcli(d.ops) for d in response.per_device)
    problems += lost(intent_text, service, response.intent.service_name, config)
    if problems:
        raise Refused("; ".join(problems))
    for dp in response.per_device:
        extra = added(intent_text, dp.ops)
        if extra:
            response.notes.append(f"{dp.device}: not in the request, so check: {', '.join(extra)}")


def _flat(value: Any) -> List[Any]:
    if isinstance(value, dict):
        value = list(value.values())
    return [x for v in value for x in _flat(v)] if isinstance(value, list) else [value]


def _targeted_correction(extraction, validator_msg: str) -> str:
    """Build a retry-time correction string pinpointing what the LLM got
    wrong. Helps small models converge faster than a generic
    'the validator failed' nudge.
    """
    lines: list[str] = []
    if extraction is None or getattr(extraction, "service_type", None) is None:
        lines.append(
            "⚠ You returned service_type=None. Pick ONE of: "
            "system, bgp, ospf, isis, vprn, epipe, vpls, qos, ip_filter, "
            "static_route, mpls, ldp, srte, interface. Return valid JSON "
            "matching the IntentExtraction schema."
        )
    if extraction is not None and not getattr(extraction, "service_name", None):
        lines.append(
            "⚠ service_name was empty. Give it a short identifier "
            "(e.g. 'ACME', 'PLINE-1', 'ibgp', or a hostname)."
        )
    if validator_msg:
        lines.append(f"⚠ Validator error from previous attempt: {validator_msg}")
    return "\n".join(lines) or f"Validator failed: {validator_msg}"


def run_agent_pipeline(
    intent_text: str,
    target_devices: List[str],
) -> IntentResponse:
    """Extract, dispatch, validate. Up to 1 + IBN_MAX_RETRIES extraction
    passes — each re-extraction is fed a TARGETED correction (not just
    the raw validator message) so small local models converge.

    Raises RuntimeError on transport failure, and Refused when the config
    would not say everything the request says. There is no partial output.
    """
    if not intent_text or not intent_text.strip():
        raise ValueError("intent_text is empty")
    if not target_devices:
        raise ValueError("target_devices is empty")

    base_prompt = _build_enriched_prompt(intent_text, target_devices)
    prompt = base_prompt
    extraction = None
    response: Optional[IntentResponse] = None
    last_err: Optional[str] = None

    # 1 initial pass + up to N refinements.
    for attempt in range(_MAX_REANALYSE_RETRIES + 1):
        try:
            extraction = _extract_once(prompt)
        except (urllib.error.URLError, ValidationError, KeyError, ValueError) as e:
            snippet = intent_text.strip().replace("\n", " ")[:80]
            # Transport / JSON-parse failure: record, retry with shorter
            # prompt on the next loop iteration.
            last_err = f"extract error: {_error_chain(e)}"
            if attempt == _MAX_REANALYSE_RETRIES:
                raise RuntimeError(
                    f"agent extraction failed after {attempt + 1} attempts "
                    f"(model={_resolve_model_name()}, base={_resolve_api_base()}, "
                    f"intent={snippet!r}): {last_err}"
                ) from e
            prompt = f"{base_prompt}\n\n⚠ Previous attempt errored: {last_err}\n" \
                     f"Return ONLY valid JSON matching IntentExtraction."
            continue

        try:
            response = _dispatch(extraction, target_devices)
            validate_intent_response(response)
            # No retry here: pushed to fit a value in, a model may put it in the wrong place.
            _check_against_request(intent_text, response)
            if attempt:
                # Tag the response so operators see the retry happened.
                response.notes.append(
                    f"pipeline converged after {attempt} retr"
                    + ("ies" if attempt > 1 else "y")
                )
            return response
        except ModelRetry as fail:
            last_err = str(fail)
            if attempt == _MAX_REANALYSE_RETRIES:
                raise Refused(last_err) from fail
            # Next-attempt prompt with a TARGETED correction.
            correction = _targeted_correction(extraction, last_err)
            prompt = f"{base_prompt}\n\n{correction}\n" \
                     f"Emit the same IntentExtraction JSON schema."
            continue

    # Defensive — loop should always return or raise.
    raise RuntimeError(f"pipeline exhausted without resolution: last={last_err}")


def _error_chain(e: BaseException) -> str:
    msgs: List[str] = []
    cur: Optional[BaseException] = e
    depth = 0
    while cur is not None and depth < 4:
        m = str(cur)
        if m and m not in msgs:
            msgs.append(m[:300])
        cur = cur.__cause__ or cur.__context__
        depth += 1
    return " | ".join(msgs)


# ---------------------------------------------------------------------------
# Rendering: IntentResponse -> MD-CLI text plus per-device checks.
# ---------------------------------------------------------------------------

def _split_yang_path(path: str) -> List[str]:
    """Split a YANG-style path on '/' but NOT on '/' inside '[key=value]'.

    Handles list keys whose values contain slashes, e.g.:
        /configure/router[router-name=Base]/static-routes/route[ip-prefix=10.99.0.0/16]/next-hop[ip-address=10.1.1.1]
    """
    parts: List[str] = []
    depth = 0
    cur: List[str] = []
    for ch in path.strip("/"):
        if ch == "[":
            depth += 1
            cur.append(ch)
        elif ch == "]":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "/" and depth == 0:
            if cur:
                parts.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append("".join(cur))
    return parts


def _fmt_scalar(v: Any) -> str:
    """Format a single MD-CLI scalar value for SR OS."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    # Quote strings that have whitespace or non-SR-OS-token characters.
    # Plain tokens (enum values like 'enable', CIDRs, IPs, names) stay unquoted
    # which SR OS MD-CLI accepts in either form.
    if _re.search(r"\s", s) or not _re.match(r"^[\w.\-/:+]+$", s):
        return f'"{s}"'
    return s


def _ops_to_mdcli(ops: List[GnmiSetOp]) -> str:
    """Serialize GnmiSetOps to SR OS MD-CLI set statements (one per leaf)."""
    out: List[str] = []
    for op in ops:
        segs: List[str] = []
        for part in _split_yang_path(op.path):
            m = _re.match(r"^([\w][\w-]*)((?:\[[^\]]+\])+)?$", part)
            if not m:
                segs.append(part)
                continue
            name = m.group(1)
            keys = m.group(2) or ""
            # Parse each [k=v] pair — SR OS MD-CLI wants the PRIMARY key as
            # a bare positional argument and any SECONDARY keys as explicit
            # `key-name value` pairs (e.g. `route 10.99.0.0/16 route-type unicast`
            # not `route "10.99.0.0/16" "unicast"`).
            pairs = _re.findall(r"\[([^=]+)=([^\]]+)\]", keys)
            if not pairs:
                segs.append(name)
            elif len(pairs) == 1:
                segs.append(f'{name} "{pairs[0][1]}"')
            else:
                head = f'{name} "{pairs[0][1]}"'
                tail = " ".join(f'{k} "{v}"' for k, v in pairs[1:])
                segs.append(f"{head} {tail}")
        prefix = "/" + " ".join(segs)
        if not op.value:
            raise ValueError(f"nothing to write for {op.path}")
        for k, v in op.value.items():
            leaf = k.split(":", 1)[-1]  # strip 'nokia-conf:' etc.
            # Skip empty strings — SR OS rejects e.g. `port ""`.
            if isinstance(v, str) and not v.strip():
                continue
            if isinstance(v, list):
                # Empty list → skip; non-empty → [a b c] unquoted unless needed.
                if not v:
                    continue
                if v == [None]:  # a setting with a name and no value
                    out.append(f"{prefix} {leaf}")
                    continue
                body = " ".join(_fmt_scalar(x) for x in v)
                out.append(f"{prefix} {leaf} [{body}]")
                continue
            if isinstance(v, dict):
                # Nested container — flatten one level (rare in our mappers).
                for sk, sv in v.items():
                    if isinstance(sv, str) and not sv.strip():
                        continue
                    sleaf = sk.split(":", 1)[-1]
                    out.append(f"{prefix} {leaf} {{ {sleaf} {_fmt_scalar(sv)} }}")
                continue
            out.append(f"{prefix} {leaf} {_fmt_scalar(v)}")
    # One statement per line: a line break inside a model-supplied value must not
    # reach the router session as a command of its own.
    return "\n".join(" ".join(line.split()) for line in out)


def _ops_to_text(ops: List[GnmiSetOp]) -> str:
    """Render a device's ops as MD-CLI set commands — human-readable and
    ready for an operator to review and paste."""
    return _ops_to_mdcli(ops)


_ERROR_MARKERS = ("MINOR:", "MAJOR:", "Error:", "Invalid", "Unknown element")


def _validate_on_router(device: str, ops: List[GnmiSetOp]) -> Tuple[str, List[str]]:
    """Run MD-CLI validate-only on the target router via SSH.

    Returns (status, log_lines) where status is one of:
        - "validated"   : router accepted the config in configure private
        - "failed"      : router returned errors
        - "unvalidated" : SSH unreachable / no ops / env not configured
    """
    try:
        from core.router_ssh import ROUTER_MAP, ssh_to_router
    except Exception as e:
        return "unvalidated", [f"{device}: validator import error: {e}"]

    ip = ROUTER_MAP.get(device)
    if not ip:
        return "unvalidated", [f"{device}: no mgmt IP in ROUTER_MAP"]
    cmds = _ops_to_mdcli(ops)
    if not cmds.strip():
        return "unvalidated", [f"{device}: no ops to validate"]

    out = ssh_to_router(ip, f"configure private\n{cmds}\nvalidate\ndiscard\nexit all")
    if not out:
        return "unvalidated", [f"{device}: router unreachable (lab not running, or ROUTER_PASS not set)"]
    if any(marker in out for marker in _ERROR_MARKERS):
        errs = [
            line.strip() for line in out.splitlines()
            if any(m in line for m in _ERROR_MARKERS)
        ][:5]
        return "failed", [f"VALIDATION FAILED on {device}:"] + errs
    return "validated", [f"VALIDATED on {device} — ready for review"]


def render_response(
    resp: IntentResponse,
    *,
    requested_devices: Optional[List[str]] = None,
) -> Tuple[Optional[str], List[str], str, List[str], Dict[str, Dict[str, Any]]]:
    """Return (config, log, status, devices, per-device details).

    Per-device configs are validated on the target router (configure private
    + validate + discard) when the lab is up, so the
    status comes from the device and not only from local checks.
    """
    deploy_log: List[str] = [
        f"Agent parsed intent: service_type={resp.intent.service_type.value}, "
        f"service_name={resp.intent.service_name}, "
        f"devices={[dp.device for dp in resp.per_device]}"
    ]
    for note in resp.notes:
        deploy_log.append(f"note: {note}")

    configs_per_device: Dict[str, Dict[str, Any]] = {}
    for dp in resp.per_device:
        cfg_text = _ops_to_text(dp.ops)
        per_log = [f"{dp.device}: {len(dp.ops)} op(s) generated"]

        # Anti-pattern linter (SR Linux syntax leaking into SR OS output,
        # wrong port style, etc.). Non-fatal — surfaces as notes.
        for w in check_anti_patterns(cfg_text):
            per_log.append(f"{dp.device}: anti-pattern — {w}")

        # yangson / facet-based schema validation. Catches type
        # mismatches, enum violations, and missing mandatory leaves
        # BEFORE the router sees the config. Non-fatal for now —
        # surfaces as log entries so the caller can display them.
        try:
            from core.yangson_validator import validate_ops
            schema_errors = validate_ops(
                dp.ops, vendor="nokia",
                service_type=resp.intent.service_type.value,
            )
            for err in schema_errors:
                per_log.append(f"{dp.device}: yang-validate — {err}")
        except Exception as e:
            per_log.append(f"{dp.device}: yang-validate skipped: {e}")

        status, val_log = _validate_on_router(dp.device, dp.ops)
        per_log.extend(val_log)
        configs_per_device[dp.device] = {
            "config": cfg_text,
            "validation_status": status,
            "log": per_log,
            # Expose the raw YANG paths so post-commit verification can
            # produce targeted `show` commands (see yang_verify.py).
            "paths": [op.path for op in dp.ops],
        }
        deploy_log.extend(per_log)

    # Keep any explicitly-requested device in the return list even if the
    # agent somehow dropped it. It gets an empty config with "error" status
    # rather than silently pretending the device didn't exist.
    devs_seen = [dp.device for dp in resp.per_device]
    target_devices = devs_seen[:]
    missing_device_count = 0
    if requested_devices:
        for d in requested_devices:
            if d not in target_devices:
                target_devices.append(d)
                configs_per_device.setdefault(d, {
                    "config": "",
                    "validation_status": "error",
                    "log": [f"{d}: agent returned no ops for this device"],
                })
                missing_device_count += 1

    # Aggregate per-device validation_status into one overall status.
    # Rule: "error" or "failed" on some devices while others succeed →
    #       partially_validated (e.g. agent skipped one device).
    statuses = [e.get("validation_status", "unvalidated")
                for e in configs_per_device.values()]
    bad = {"error", "failed"}
    ok = {"validated", "unvalidated", "partially_validated"}
    if not statuses:
        validation_status = "failed"
    elif all(s == "validated" for s in statuses):
        validation_status = "validated"
    elif all(s in bad for s in statuses):
        validation_status = "failed"
    elif any(s in bad for s in statuses) and any(s in ok for s in statuses):
        validation_status = "partially_validated"
    else:
        validation_status = "unvalidated"

    # generated_config: concat for backward compat with single-device path
    generated_config = "\n\n".join(
        f"# {d}\n{configs_per_device[d]['config']}"
        for d in target_devices
        if configs_per_device.get(d, {}).get("config")
    )

    return generated_config, deploy_log, validation_status, target_devices, configs_per_device
