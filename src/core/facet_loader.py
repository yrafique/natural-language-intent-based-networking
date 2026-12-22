"""Facet loader — serves per-service YANG digests to the resolver prompt.

Facets live at ``src/yang_facets/<vendor>/<service_type>.yaml`` and are small
YAML files distilled from the vendor's YANG bundle (the ones shipped here are hand-written). They enumerate the leaf
paths, param requirements, and anti-patterns the LLM needs to bind a user
intent to concrete ``(path, value)`` tuples — without shipping the full YANG
schema into the prompt.

Public API
----------
load_facet(vendor, service_type) -> dict | None
    Returns the parsed YAML, or None if no facet exists for that pair.

facet_prompt_block(vendor, service_type) -> str
    Returns a compact plain-text block ready to splice into an LLM system or
    user prompt. Empty string when no facet is available, so call sites can
    concatenate unconditionally.

list_facets() -> list[tuple[str, str]]
    Lists all known (vendor, service_type) pairs. Useful for diagnostics.
"""
from __future__ import annotations

import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("ibn-facet-loader")

# Anchored on src/yang_facets regardless of cwd.
_FACETS_ROOT = Path(__file__).resolve().parent.parent / "yang_facets"


# ---------------------------------------------------------------------------
# Minimal YAML loader — avoids hard dep on PyYAML for this narrow use.
# Falls back to PyYAML when available (richer, handles more edge cases).
# ---------------------------------------------------------------------------

def _parse_yaml(text: str) -> Dict[str, Any]:
    try:
        import yaml  # type: ignore
        return yaml.safe_load(text) or {}
    except ImportError:
        # Ship a tiny fallback parser good enough for our facet shape.
        # Supports scalars, lists of scalars, lists of flow-style dicts,
        # block-scalars with `|`, and top-level keys. Not a general parser.
        return _tiny_yaml(text)


def _tiny_yaml(text: str) -> Dict[str, Any]:
    """Very small YAML subset parser for the shape we actually write.

    Handles: top-level `key: value`, `key: |` block scalars, `key:`
    followed by `  - item` list entries (scalars or flow-style `{k: v}`
    dicts). Anything fancier should use PyYAML — this is a backstop.
    """
    import ast
    import re

    out: Dict[str, Any] = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i]
        stripped = raw.rstrip()
        if not stripped or stripped.lstrip().startswith("#"):
            i += 1
            continue
        m = re.match(r"^([A-Za-z_][\w\-]*):\s*(.*)$", stripped)
        if not m:
            i += 1
            continue
        key, rest = m.group(1), m.group(2)
        if rest == "|":
            # Block scalar
            i += 1
            block: List[str] = []
            while i < len(lines):
                line = lines[i]
                if line.startswith("  "):
                    block.append(line[2:])
                    i += 1
                elif line.strip() == "":
                    block.append("")
                    i += 1
                else:
                    break
            out[key] = "\n".join(block).rstrip()
            continue
        if rest == "":
            # Expect a block list of `  - ...` entries.
            items: List[Any] = []
            i += 1
            while i < len(lines):
                line = lines[i]
                lm = re.match(r"^\s*-\s*(.*)$", line)
                if not lm:
                    break
                item = lm.group(1).strip()
                items.append(_coerce_scalar_or_inline(item))
                i += 1
            out[key] = items
            continue
        # Inline scalar on the same line
        out[key] = _coerce_scalar_or_inline(rest.strip())
        i += 1
    return out


def _coerce_scalar_or_inline(val: str) -> Any:
    import ast, re
    if not val:
        return ""
    # Flow-style dict: { path: /foo, type: uint32, mandatory: true }
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        result: Dict[str, Any] = {}
        # naive split on commas not inside brackets
        depth = 0
        cur: List[str] = []
        parts: List[str] = []
        for ch in inner:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
            if ch == "," and depth == 0:
                parts.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
        if cur:
            parts.append("".join(cur).strip())
        for p in parts:
            if ":" not in p:
                continue
            k, _, v = p.partition(":")
            result[k.strip()] = _coerce_scalar_or_inline(v.strip())
        return result
    # Flow-style list
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_coerce_scalar_or_inline(x.strip()) for x in inner.split(",")]
    # Strip trailing inline comments
    val = re.sub(r"\s+#.*$", "", val).strip()
    # Quoted string
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    # Bool / null
    if val.lower() in ("true", "yes"):
        return True
    if val.lower() in ("false", "no"):
        return False
    if val.lower() in ("null", "none", "~"):
        return None
    # Numeric
    try:
        if "." in val:
            return float(val)
        return int(val)
    except ValueError:
        pass
    return val


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

@lru_cache(maxsize=64)
def load_facet(vendor: str, service_type: str) -> Optional[Dict[str, Any]]:
    """Load and parse a facet.

    Lookup order:
      1. Pre-committed YAML at ``src/yang_facets/{vendor}/{service}.yaml``.
      2. Auto-generated cache at ``cache/facets/{vendor}/{service}.yaml``
         (written by :func:`auto_generate_facet`).

    Returns None if neither exists. First-contact discovery (fetch YANG
    from a live device + distill) is triggered by calling
    :func:`auto_generate_facet` explicitly — we don't do it on the hot
    path because NETCONF sessions are slow and may hang.
    """
    if not vendor or not service_type:
        return None
    candidates = [
        _FACETS_ROOT / vendor.lower() / f"{service_type.lower()}.yaml",
        _AUTO_FACETS_ROOT / vendor.lower() / f"{service_type.lower()}.yaml",
    ]
    for path in candidates:
        if path.is_file():
            try:
                return _parse_yaml(path.read_text(encoding="utf-8"))
            except Exception as e:
                logger.warning("failed to parse facet %s: %s", path, e)
    logger.debug("no facet for %s/%s", vendor, service_type)
    return None


# Auto-generated facets live next to the YANG cache so a single sweep
# can regenerate both.
_AUTO_FACETS_ROOT = Path(__file__).resolve().parent.parent.parent / "cache" / "facets"


def auto_generate_facet(
    vendor: str,
    service_type: str,
    *,
    host: Optional[str] = None,
    username: Optional[str] = None,
    password: Optional[str] = None,
    port: int = 830,
    root_xpath: Optional[str] = None,
    bastion_container: Optional[str] = None,
    sros_release: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """First-contact facet bootstrap. Tries, in order:

      1. NETCONF ``<get-schema>`` (works for RFC 6022-compliant servers).
      2. Nokia GitHub YANG bundle download (fallback for SR OS, which
         does not implement get-schema).
      3. A probe through ``bastion_container`` when direct NETCONF can't
         reach ``host`` (Docker-for-Mac port-forward workaround).

    Whichever path returns YANG text first is distilled into a facet,
    cached at ``cache/facets/{vendor}/{service}.yaml``, and returned.
    Returns None if every path fails.
    """
    from core.yang_fetch import (
        fetch_modules, modules_for_service,
        fetch_via_docker_bastion, fetch_nokia_bundle,
        probe_device_via_bastion,
    )
    from tools.yang_distill import distill, write_facet_yaml

    modules = modules_for_service(vendor, service_type)
    if not modules:
        logger.info("no module list registered for %s/%s", vendor, service_type)
        return None

    search_path: Optional[Any] = None
    fetched: List[str] = []

    # ---- Path 1: direct NETCONF get-schema --------------------------------
    if host and username:
        try:
            search_path, fetched = fetch_modules(
                host=host, username=username, password=password or "",
                modules=modules, port=port, vendor=vendor,
            )
        except Exception as e:
            logger.info("direct NETCONF fetch failed: %s", e)

    # ---- Path 2: bastion get-schema ---------------------------------------
    if not fetched and bastion_container and host and username:
        try:
            search_path, fetched = fetch_via_docker_bastion(
                bastion_container=bastion_container,
                host=host, username=username, password=password or "",
                modules=modules, port=port, vendor=vendor,
            )
        except Exception as e:
            logger.info("bastion NETCONF fetch failed: %s", e)

    # ---- Path 3: Nokia GitHub bundle --------------------------------------
    if not fetched and vendor.lower() == "nokia":
        release = sros_release
        if release is None and bastion_container and host:
            release, _caps = probe_device_via_bastion(
                bastion_container=bastion_container,
                host=host,
                username=username or "admin",
                password=password or "",
                port=port,
            )
        release = release or "25.10"  # sensible default for 25.x labs
        try:
            search_path, fetched = fetch_nokia_bundle(
                sros_release=release, modules=modules, vendor=vendor,
            )
        except Exception as e:
            logger.warning("nokia bundle fetch failed: %s", e)

    # Reuse an existing cache even if no new modules were fetched this call.
    from core.yang_fetch import _CACHE_ROOT as _YANG_CACHE
    if search_path is None:
        search_path = _YANG_CACHE / vendor.lower()
    if not any(Path(search_path).glob("*.yang")):
        logger.warning("no YANG modules available for %s after all paths", vendor)
        return None

    # Root xpath per service — sensible defaults for Nokia SR OS.
    if root_xpath is None:
        root_xpath = _default_root_xpath(vendor, service_type)
        if root_xpath is None:
            logger.info("no default root xpath for %s/%s", vendor, service_type)
            return None

    try:
        facet = distill(
            search_paths=[str(search_path)],
            modules=modules,
            root_xpath=root_xpath,
            vendor=vendor,
            service=service_type,
        )
    except Exception as e:
        logger.warning("distill failed for %s/%s: %s", vendor, service_type, e)
        return None

    out = _AUTO_FACETS_ROOT / vendor.lower() / f"{service_type.lower()}.yaml"
    try:
        write_facet_yaml(facet, out)
        logger.info("auto-facet written: %s (%d leaves)", out, len(facet.get("leaves", [])))
    except Exception as e:
        logger.warning("write_facet_yaml failed: %s", e)

    load_facet.cache_clear()
    return facet


def _default_root_xpath(vendor: str, service_type: str) -> Optional[str]:
    if vendor.lower() != "nokia":
        return None
    table = {
        "vprn":   "/nokia-conf:configure/service/vprn",
        "epipe":  "/nokia-conf:configure/service/epipe",
        "bgp":    "/nokia-conf:configure/router/bgp",
        "ospf":   "/nokia-conf:configure/router/ospf",
        "isis":   "/nokia-conf:configure/router/isis",
        "system": "/nokia-conf:configure/system",
    }
    return table.get(service_type.lower())


def facet_prompt_block(
    vendor: str,
    service_type: str,
    *,
    max_leaves: int = 25,
) -> str:
    """Render the facet as a compact prompt snippet. Empty string when no
    facet exists — callers can concatenate unconditionally.

    When a facet has more than ``max_leaves`` leaves (typical for raw
    pyang distillation of a full vendor subtree — Nokia's nokia-conf
    VPRN has ~4500), we keep all mandatory leaves plus the first
    ``max_leaves - #mandatory`` non-mandatory leaves and append a
    truncation note. Keeps the prompt budget bounded regardless of how
    exhaustive the source YANG is.
    """
    facet = load_facet(vendor, service_type)
    if not facet:
        return ""

    lines: List[str] = []
    lines.append(
        f"YANG DIGEST ({facet.get('vendor','?')} {facet.get('os_version','')} — "
        f"{facet.get('service_type','?')}):"
    )
    root = facet.get("root")
    if root:
        lines.append(f"  root: {root}")
    summary = facet.get("summary")
    if summary:
        for s in summary.splitlines():
            if s.strip():
                lines.append(f"  note: {s.strip()}")

    req = facet.get("required_params") or []
    if req:
        lines.append("  required_params:")
        for p in req:
            lines.append(f"    - {_fmt_param(p)}")

    opt = facet.get("optional_params") or []
    if opt:
        lines.append("  optional_params:")
        for p in opt:
            lines.append(f"    - {_fmt_param(p)}")

    key = facet.get("key")
    if key:
        lines.append(f"  key: {key}")

    # Collect all leaves across the top level + nested tree, annotating
    # each with a breadcrumb so the LLM sees the tree shape.
    all_leaves: List[Dict[str, Any]] = []
    for leaf in (facet.get("leaves") or []):
        if isinstance(leaf, dict):
            all_leaves.append({**leaf, "_crumb": ""})
        else:
            all_leaves.append({"path": str(leaf), "_crumb": ""})

    def _walk_nested(nodes: List[Any], crumb: str) -> None:
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            name = node.get("name", "?")
            seg = f"{name}[{node['key']}=*]" if node.get("is_list") and node.get("key") else name
            sub_crumb = f"{crumb}/{seg}" if crumb else seg
            for leaf in (node.get("leaves") or []):
                if isinstance(leaf, dict):
                    all_leaves.append({**leaf, "_crumb": sub_crumb})
                else:
                    all_leaves.append({"path": str(leaf), "_crumb": sub_crumb})
            _walk_nested(node.get("nested") or [], sub_crumb)

    _walk_nested(facet.get("nested") or [], "")

    if all_leaves:
        lines.append("  allowed_leaves (crumb → leaf):")
        kept = _select_leaves(all_leaves, max_leaves)
        for leaf in kept:
            lines.append(f"    - {_fmt_leaf(leaf)}")
        dropped = len(all_leaves) - len(kept)
        if dropped > 0:
            lines.append(
                f"    (... {dropped} more leaves across the full schema, "
                f"not shown to keep the prompt compact)"
            )

    # Summarise nested tree shape in one compact line per top-level branch.
    nested = facet.get("nested") or []
    if nested:
        shape_parts: List[str] = []
        def _shape(nodes: List[Any]) -> List[str]:
            out: List[str] = []
            for node in nodes or []:
                if not isinstance(node, dict):
                    continue
                tag = "[]" if node.get("is_list") else ""
                name = f"{node.get('name','?')}{tag}"
                subs = _shape(node.get("nested") or [])
                if subs:
                    name = f"{name}->({'|'.join(subs)})"
                out.append(name)
            return out
        shape_parts = _shape(nested)
        if shape_parts:
            lines.append(f"  nested_shape: {', '.join(shape_parts)}")

    ap = facet.get("anti_patterns") or []
    if ap:
        lines.append("  anti_patterns:")
        for a in ap:
            lines.append(f"    - {a}")

    return "\n".join(lines)


def _select_leaves(leaves: List[Any], limit: int) -> List[Any]:
    """Pick up to ``limit`` leaves: mandatory first, then shortest-path
    (shallower leaves tend to be the top-level knobs), stable-sorted so
    output is deterministic."""
    if len(leaves) <= limit:
        return leaves
    mandatory: List[Any] = [l for l in leaves if isinstance(l, dict) and l.get("mandatory")]
    optional: List[Any] = [l for l in leaves if l not in mandatory]
    # Among optional, prefer shallower paths (fewer '/')
    optional_sorted = sorted(
        optional,
        key=lambda l: (
            (l.get("path", "").count("/") if isinstance(l, dict) else 99),
            l.get("path", "") if isinstance(l, dict) else str(l),
        ),
    )
    remaining = max(0, limit - len(mandatory))
    return mandatory + optional_sorted[:remaining]


def list_facets() -> List[Tuple[str, str]]:
    """Return all available (vendor, service_type) pairs."""
    pairs: List[Tuple[str, str]] = []
    if not _FACETS_ROOT.is_dir():
        return pairs
    for vendor_dir in sorted(_FACETS_ROOT.iterdir()):
        if not vendor_dir.is_dir():
            continue
        for f in sorted(vendor_dir.glob("*.yaml")):
            pairs.append((vendor_dir.name, f.stem))
    return pairs


def _fmt_param(p: Any) -> str:
    if isinstance(p, dict) and len(p) == 1:
        k, v = next(iter(p.items()))
        return f"{k}: {v}"
    return str(p)


def _fmt_leaf(leaf: Any) -> str:
    if not isinstance(leaf, dict):
        return str(leaf)
    path = leaf.get("path", "?")
    typ = leaf.get("type", "")
    extras = []
    if leaf.get("mandatory"):
        extras.append("mandatory")
    if leaf.get("values"):
        extras.append(f"values={leaf['values']}")
    suffix = f" ({typ}{'; ' + ', '.join(extras) if extras else ''})" if typ or extras else ""
    crumb = leaf.get("_crumb") or ""
    prefix = f"{crumb} :: " if crumb else ""
    return f"{prefix}{path}{suffix}"
