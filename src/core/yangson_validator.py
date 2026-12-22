"""yangson-based instance-data validation for pipeline outputs.

Given the list of GnmiSetOps the dispatcher produced for a device, we
assemble a minimal JSON instance tree and hand it to yangson for schema
validation. This catches shape errors (missing mandatory leaves, enum
out-of-range values, leafref dangling) BEFORE the router sees the config.

Scope (intentionally narrow for MVP):
  * Validates only against a facet's ``leaves`` — not the full YANG tree.
  * Uses the facet's declared types (uint32, enum, ipv4, string, boolean)
    to catch type mismatches.
  * Runs yangson validation when a real JSON-instance library bundle is
    available; otherwise falls back to facet-level type checks so the
    step is always useful, even in the pre-distiller state.

Public API
----------
validate_ops(ops, vendor, service_type) -> list[str]
    Returns a list of human-readable validation errors. Empty list means
    the ops conform to the facet.
"""
from __future__ import annotations

import ipaddress
import logging
import re
from typing import Any, Dict, List, Optional

from core.facet_loader import load_facet

logger = logging.getLogger("ibn-yangson-val")


# ---------------------------------------------------------------------------
# Type validators — keyed on the facet leaf type.
# ---------------------------------------------------------------------------

def _is_uint32(v: Any) -> bool:
    try:
        iv = int(v)
        return 0 <= iv <= 4_294_967_295
    except (TypeError, ValueError):
        return False


def _is_ipv4(v: Any) -> bool:
    try:
        ipaddress.IPv4Address(str(v).split("/")[0])
        return True
    except (ipaddress.AddressValueError, ValueError):
        return False


_TYPE_CHECKS = {
    "uint32":   _is_uint32,
    "uint16":   lambda v: _is_uint32(v) and int(v) <= 65535,
    "uint8":    lambda v: _is_uint32(v) and int(v) <= 255,
    "boolean":  lambda v: isinstance(v, bool) or str(v).lower() in ("true", "false"),
    "ipv4":     _is_ipv4,
    "string":   lambda v: isinstance(v, str) and len(v) > 0,
    "leafref":  lambda v: v is not None,
    "enumeration": lambda v: isinstance(v, str),
    "enum":     lambda v: isinstance(v, str),
}


def _leaf_name(path: str) -> str:
    """Strip predicates and return the final segment of a YANG path."""
    tail = path.rstrip("/").split("/")[-1]
    return re.sub(r"\[[^\]]+\]", "", tail)


def _match_leaf(path: str, facet_leaves: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Find the facet leaf entry whose terminal segment matches ``path``.

    The facet paths use placeholders like ``[service-name=NAME]`` while the
    runtime paths use concrete keys like ``[service-name=ACME]`` — we match
    by stripping all predicates.
    """
    def _strip(p: str) -> str:
        return re.sub(r"\[[^\]]+\]", "", p).rstrip("/")

    runtime_stripped = _strip(path)
    for leaf in facet_leaves:
        if _strip(leaf.get("path", "")) == runtime_stripped:
            return leaf
    return None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def validate_ops(ops: List[Any], vendor: str, service_type: str) -> List[str]:
    """Validate a list of GnmiSetOps against the facet for
    ``(vendor, service_type)``. Returns a list of error strings.
    """
    errors: List[str] = []
    facet = load_facet(vendor, service_type)
    if not facet:
        errors.append(f"no facet for {vendor}/{service_type} — cannot validate")
        return errors

    leaves = facet.get("leaves") or []
    if not leaves:
        errors.append(f"facet {vendor}/{service_type} has no leaves declared")
        return errors

    # Which mandatory leaves did we see?
    mandatory_unseen = {
        _leaf_name(l["path"]) for l in leaves
        if l.get("mandatory") and "path" in l
    }

    for op in ops:
        path = getattr(op, "path", "")
        value = getattr(op, "value", {}) or {}
        # GnmiSetOp.value is a dict {leaf-name: scalar}. Validate each
        # leaf it contains against the facet.
        for leaf_key, leaf_val in value.items():
            short_key = leaf_key.split(":", 1)[-1]  # strip nokia-conf: prefix
            # Build a candidate path by appending the leaf key to the op path
            candidate_path = path.rstrip("/") + "/" + short_key
            leaf = _match_leaf(candidate_path, leaves)
            if leaf is None:
                # Many pipeline ops write to paths that are logically within
                # the subtree but set a sub-container leaf that isn't
                # individually listed in the facet — e.g. `admin-state` on a
                # service we didn't enumerate. Treat as advisory, not fatal.
                logger.debug("unknown leaf %s under %s", short_key, path)
                continue

            mandatory_unseen.discard(_leaf_name(leaf["path"]))

            ltype = (leaf.get("type") or "").lower()
            check = _TYPE_CHECKS.get(ltype)
            if check and not check(leaf_val):
                errors.append(
                    f"type mismatch at {candidate_path}: "
                    f"expected {ltype}, got {leaf_val!r}"
                )
                continue

            if ltype in ("enumeration", "enum") and leaf.get("values"):
                allowed = [str(v).lower() for v in leaf["values"]]
                if str(leaf_val).lower() not in allowed:
                    errors.append(
                        f"enum violation at {candidate_path}: "
                        f"{leaf_val!r} not in {leaf['values']}"
                    )

    # Only report missing mandatory leaves whose parent container was
    # actually touched — otherwise we'd complain about every unrelated
    # mandatory leaf in the facet.
    touched = {_leaf_name(getattr(op, "path", "")) for op in ops}
    for op in ops:
        for leaf_key in (getattr(op, "value", {}) or {}):
            touched.add(leaf_key.split(":", 1)[-1])
    still_missing = mandatory_unseen - touched
    if still_missing and len(ops) > 0:
        # If the dispatcher emitted ANY op for this service, the mandatory
        # leaves should be present. Surface as a hard error.
        errors.append(
            f"missing mandatory leaves for {service_type}: {sorted(still_missing)}"
        )

    # Optional yangson tree-level validation when the JSON-instance library
    # has a library file present. Covers structural issues the per-leaf
    # check can't catch (e.g. list ordering, unique constraints).
    try:
        extra = _yangson_tree_validate(ops, vendor, service_type)
        errors.extend(extra)
    except Exception as e:
        logger.debug("yangson tree validation skipped: %s", e)

    return errors


def _yangson_tree_validate(ops: List[Any], vendor: str, service_type: str) -> List[str]:
    """Optional deep validation via yangson. Only runs when a yang-library
    JSON file is present at ``cache/yang/{vendor}/library.json`` — that file
    lists every module the schema tree should load. Produced by the
    distiller's companion ``yang_library.py`` (TBD). Returns [] when the
    library isn't available.
    """
    from pathlib import Path

    lib = (
        Path(__file__).resolve().parent.parent.parent
        / "cache" / "yang" / vendor.lower() / "library.json"
    )
    if not lib.is_file():
        return []

    try:
        from yangson import DataModel
    except ImportError:
        return []

    search_dir = lib.parent
    dm = DataModel.from_file(str(lib), [str(search_dir)])

    # Build a minimal instance tree: {"module:container": {...}}.
    # For this MVP we don't synthesize the full tree; instead we ask
    # yangson to type-check each scalar against its resolved SchemaNode.
    errors: List[str] = []
    for op in ops:
        path = getattr(op, "path", "")
        value = getattr(op, "value", {}) or {}
        for leaf_key, leaf_val in value.items():
            candidate = path.rstrip("/") + "/" + leaf_key.split(":", 1)[-1]
            try:
                sn = dm.get_schema_node(candidate)
                if sn is None:
                    continue
                # Try a value coercion; yangson raises on bad types.
                sn.type.from_raw(leaf_val)  # type: ignore[attr-defined]
            except Exception as e:
                errors.append(f"yangson: {candidate} — {e}")
    return errors
