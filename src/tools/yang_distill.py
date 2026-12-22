"""YANG distiller: module(s) -> per-service facet YAML.

Uses pyang to parse YANG modules and walk the resolved schema tree, then
emits the compact facet format consumed by core.facet_loader. The facet
contains only what the LLM needs to bind an intent to concrete paths:
root, a short summary, leaf paths + types + enums + mandatory flags.

CLI
---
    python3 -m tools.yang_distill \
        --search-path /path/to/yang/bundle \
        --module nokia-conf-service-vprn \
        --root /nokia-conf:configure/service/vprn \
        --vendor nokia \
        --service vprn \
        --os-version 25.10 \
        --out src/yang_facets/nokia/vprn.yaml

In-process API
--------------
    distill(search_paths, modules, root_xpath, *, vendor, service, os_version)
        -> dict     # facet dict, ready to yaml.safe_dump
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger("ibn-yang-distill")


def _load_pyang_context(search_paths: Iterable[str], modules: Iterable[str]):
    """Return a pyang context with the requested modules parsed and validated."""
    import pyang  # noqa: F401  (side-effect: plugin registry)
    from pyang import repository, context

    repo = repository.FileRepository(":".join(search_paths) or ".")
    ctx = context.Context(repo)
    parsed = []
    for name in modules:
        mod = ctx.search_module(None, name)
        if mod is None:
            mod = ctx.add_module(f"{name}.yang", _read_module_text(search_paths, name))
        if mod is not None:
            parsed.append(mod)
    ctx.validate()
    if not parsed:
        raise RuntimeError(f"no modules parsed from {list(modules)}")
    return ctx, parsed


def _read_module_text(search_paths: Iterable[str], name: str) -> str:
    """Find a module by name across search paths (exact filename or name@rev.yang)."""
    for p in search_paths:
        root = Path(p)
        for cand in [root / f"{name}.yang", *root.glob(f"{name}@*.yang")]:
            if cand.is_file():
                return cand.read_text(encoding="utf-8")
    raise FileNotFoundError(f"module {name!r} not found under {list(search_paths)}")


# ---------------------------------------------------------------------------
# Schema walk
# ---------------------------------------------------------------------------

def _statement_path(stmt) -> str:
    """Build the schema path for a statement by walking to the root module."""
    parts: List[str] = []
    cur = stmt
    while cur is not None and cur.keyword != "module":
        if cur.keyword in ("container", "list", "leaf", "leaf-list", "choice", "case"):
            parts.append(cur.arg)
        cur = cur.parent
    return "/" + "/".join(reversed(parts))


def _find_root(parsed_modules, root_xpath: str):
    """Locate the statement whose resolved path matches root_xpath.

    root_xpath may be given as `/module:container/child` or
    `/container/child`. We match on the non-prefixed tail.
    """
    # Strip module prefix on first segment
    tail = root_xpath.lstrip("/")
    if ":" in tail.split("/", 1)[0]:
        tail = "/" + tail.split(":", 1)[1]
    else:
        tail = "/" + tail
    tail = tail.rstrip("/")

    def _walk(stmt):
        if _statement_path(stmt) == tail:
            return stmt
        for sub in getattr(stmt, "i_children", []) or []:
            hit = _walk(sub)
            if hit is not None:
                return hit
        return None

    for mod in parsed_modules:
        for child in getattr(mod, "i_children", []) or []:
            hit = _walk(child)
            if hit is not None:
                return hit
    return None


def _collect_leaves(root_stmt, list_keys: Dict[str, str], max_depth: int = 8) -> List[Dict[str, Any]]:
    """Walk the subtree under root_stmt and emit one entry per leaf/leaf-list.

    list_keys maps list-node-path → key-name so we can render
    `[key=VALUE]` predicates in the emitted facet paths, matching the
    SR OS / gnmic path convention.
    """
    leaves: List[Dict[str, Any]] = []
    root_path = _statement_path(root_stmt)

    def _rel(stmt) -> str:
        p = _statement_path(stmt)
        return p[len(root_path):] if p.startswith(root_path) else p

    def _seg(node) -> str:
        """Render one segment, adding `[key=NAME]` if node is a list."""
        name = node.arg
        if node.keyword == "list":
            key = list_keys.get(_statement_path(node))
            if key:
                return f"{name}[{key}=NAME]"
        return name

    def _render_path(stmt) -> str:
        """Build the facet path from the leaf up to (and including) the root
        node, rendering list-keys as [key=NAME] predicates along the way."""
        chain: List = []
        cur = stmt
        while cur is not None and cur.keyword != "module":
            p = _statement_path(cur)
            if not p.startswith(root_path):
                break
            chain.append(cur)
            if p == root_path:
                break
            cur = cur.parent
        # chain: [leaf, ..., root]; reverse to [root, ..., leaf]
        segments = [_seg(n) for n in reversed(chain)]
        # Build the prefix path up to the root's parent (strip trailing root segment)
        prefix = root_path.rsplit("/", 1)[0] if "/" in root_path else ""
        return prefix + "/" + "/".join(segments)

    def _visit(stmt, depth: int) -> None:
        if depth > max_depth:
            return
        if stmt.keyword in ("leaf", "leaf-list"):
            type_stmt = stmt.search_one("type")
            type_name = type_stmt.arg if type_stmt is not None else "unknown"
            entry: Dict[str, Any] = {
                "path": _render_path(stmt),
                "type": type_name,
            }
            mand = stmt.search_one("mandatory")
            if mand is not None and mand.arg == "true":
                entry["mandatory"] = True
            if type_stmt is not None and type_name == "enumeration":
                enums = [e.arg for e in type_stmt.search("enum")]
                if enums:
                    entry["values"] = enums
            default = stmt.search_one("default")
            if default is not None:
                entry["default"] = default.arg
            leaves.append(entry)
        for sub in getattr(stmt, "i_children", []) or []:
            _visit(sub, depth + 1)

    # Record list keys for subsequent path rendering
    def _index_list_keys(stmt):
        if stmt.keyword == "list":
            key = stmt.search_one("key")
            if key is not None:
                list_keys[_statement_path(stmt)] = key.arg.split()[0]
        for sub in getattr(stmt, "i_children", []) or []:
            _index_list_keys(sub)

    _index_list_keys(root_stmt)
    for sub in getattr(root_stmt, "i_children", []) or []:
        _visit(sub, 1)

    return leaves


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _direct_leaves(stmt) -> List[Dict[str, Any]]:
    """Return leaf/leaf-list entries that are DIRECT children of ``stmt``
    (non-recursive), rendered as relative paths from ``stmt``."""
    out: List[Dict[str, Any]] = []
    for sub in getattr(stmt, "i_children", []) or []:
        if sub.keyword in ("leaf", "leaf-list"):
            type_stmt = sub.search_one("type")
            type_name = type_stmt.arg if type_stmt is not None else "unknown"
            entry: Dict[str, Any] = {"path": sub.arg, "type": type_name}
            mand = sub.search_one("mandatory")
            if mand is not None and mand.arg == "true":
                entry["mandatory"] = True
            if type_stmt is not None and type_name == "enumeration":
                enums = [e.arg for e in type_stmt.search("enum")]
                if enums:
                    entry["values"] = enums
            out.append(entry)
    return out


def _build_nested(stmt, depth_remaining: int) -> List[Dict[str, Any]]:
    """Walk direct container/list children and emit a facet ``nested:``
    block. Stops when ``depth_remaining`` hits 0."""
    if depth_remaining <= 0:
        return []
    out: List[Dict[str, Any]] = []
    for sub in getattr(stmt, "i_children", []) or []:
        if sub.keyword not in ("container", "list"):
            continue
        node: Dict[str, Any] = {"name": sub.arg}
        if sub.keyword == "list":
            node["is_list"] = True
            key_stmt = sub.search_one("key")
            if key_stmt is not None:
                node["key"] = key_stmt.arg.split()[0]
        else:
            node["is_list"] = False
        leaves = _direct_leaves(sub)
        if leaves:
            node["leaves"] = leaves
        child_nested = _build_nested(sub, depth_remaining - 1)
        if child_nested:
            node["nested"] = child_nested
        out.append(node)
    return out


def distill(
    search_paths: List[str],
    modules: List[str],
    root_xpath: str,
    *,
    vendor: str,
    service: str,
    os_version: str = "",
    summary: str = "",
    required_params: Optional[List[Any]] = None,
    optional_params: Optional[List[Any]] = None,
    anti_patterns: Optional[List[str]] = None,
    nested_until_depth: int = 0,
) -> Dict[str, Any]:
    """Parse modules and emit a facet dict for one service subtree.

    When ``nested_until_depth > 0``, also emit a ``nested:`` block by
    walking container/list children from the root down to that depth.
    """
    _ctx, parsed = _load_pyang_context(search_paths, modules)
    root = _find_root(parsed, root_xpath)
    if root is None:
        raise RuntimeError(
            f"root {root_xpath!r} not found in modules {modules}"
        )
    list_keys: Dict[str, str] = {}
    leaves = _collect_leaves(root, list_keys)
    facet: Dict[str, Any] = {
        "service_type": service,
        "vendor": vendor,
        "os_version": os_version or "",
        "root": root_xpath,
        "summary": summary or f"{service} subtree distilled from {','.join(modules)}",
        "leaves": leaves,
    }
    # If the root itself is a list, surface its key at the top level
    # for consumers that want to render [key=NAME] predicates.
    if root.keyword == "list":
        key_stmt = root.search_one("key")
        if key_stmt is not None:
            facet["key"] = key_stmt.arg.split()[0]
    if nested_until_depth > 0:
        nested = _build_nested(root, nested_until_depth)
        if nested:
            facet["nested"] = nested
    if required_params:
        facet["required_params"] = required_params
    if optional_params:
        facet["optional_params"] = optional_params
    if anti_patterns:
        facet["anti_patterns"] = anti_patterns
    return facet


def write_facet_yaml(facet: Dict[str, Any], out_path: Path) -> None:
    import yaml
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # safe_dump but preserve key order so a diff is readable
    yaml.add_representer(
        str,
        lambda d, v: d.represent_scalar(
            "tag:yaml.org,2002:str", v, style="|" if "\n" in v else None,
        ),
    )
    out_path.write_text(yaml.dump(facet, sort_keys=False, allow_unicode=True))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="YANG -> facet distiller")
    ap.add_argument("--search-path", action="append", default=[],
                    help="directory containing .yang modules (repeatable)")
    ap.add_argument("--module", action="append", required=True,
                    help="module name to parse (repeatable)")
    ap.add_argument("--root", required=True, help="root xpath, e.g. "
                    "/nokia-conf:configure/service/vprn")
    ap.add_argument("--vendor", required=True)
    ap.add_argument("--service", required=True)
    ap.add_argument("--os-version", default="")
    ap.add_argument("--summary", default="")
    ap.add_argument("--out", required=True, help="output YAML path")
    ap.add_argument("--nested-until-depth", type=int, default=0,
                    help="emit a nested: block by walking container/list "
                         "children to this depth (0 = flat, the default)")
    args = ap.parse_args(argv)

    facet = distill(
        search_paths=args.search_path,
        modules=args.module,
        root_xpath=args.root,
        vendor=args.vendor,
        service=args.service,
        os_version=args.os_version,
        summary=args.summary,
        nested_until_depth=args.nested_until_depth,
    )
    write_facet_yaml(facet, Path(args.out))
    print(f"wrote facet: {args.out} ({len(facet['leaves'])} leaves)")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
