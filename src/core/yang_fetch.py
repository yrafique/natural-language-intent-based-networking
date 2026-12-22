"""First-contact YANG fetch helper.

Three paths are supported:

  1. **Capabilities exchange** (works on every NETCONF 1.0 server): parse
     the ``<hello>`` capabilities URIs and extract ``module=NAME&revision=REV``
     tokens. Returns a list of advertised modules without downloading YANG
     text. Always works.

  2. **<get-schema>** (IETF RFC 6022 NETCONF-monitoring): downloads each
     module's YANG source directly from the device. Nokia SR OS 25.10
     supports this fully — the RPC namespace must be
     ``urn:ietf:params:xml:ns:yang:ietf-netconf-monitoring`` (the
     ``yang:`` prefix is essential; the older
     ``urn:ietf:params:xml:ns:netconf:monitoring`` form is rejected
     with "Unknown namespace"). SR OS wraps the module body in
     ``<![CDATA[...]]>`` inside the ``<data>`` element.

  3. **GitHub bundle** (``fetch_nokia_bundle``): fallback when the
     device is unreachable. Pulls the published YANG bundle from
     https://github.com/nokia/7x50_YangModels keyed on SR OS release.

Bastion transport: Docker-for-Mac rarely forwards clab container ports
reliably, so ``fetch_via_docker_bastion`` proxies the NETCONF session
through a sibling container on the clab network.

Cache layout: ``cache/yang/{vendor}/{module}@{revision}.yang``.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger("ibn-yang-fetch")

_CACHE_ROOT = Path(__file__).resolve().parent.parent.parent / "cache" / "yang"


def _ensure_dir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)


def probe_device_via_bastion(
    bastion_container: str,
    host: str,
    username: str,
    password: str,
    *,
    port: int = 830,
    timeout: int = 15,
) -> Tuple[Optional[str], List[Tuple[str, str]]]:
    """One-shot device probe: open a NETCONF session through a bastion
    container, return ``(sros_release, capabilities)`` from the banner +
    <hello>. Either value may be None/empty on transport failure.
    """
    import shlex
    import subprocess

    cmd = (
        f"sshpass -p {shlex.quote(password)} "
        f"ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
        f"-s -p {port} {shlex.quote(username)}@{host} netconf"
    )
    try:
        proc = subprocess.run(
            ["docker", "exec", "-i", bastion_container, "sh", "-c", cmd],
            input=_HELLO.encode(),
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        logger.warning("probe timed out against %s", host)
        return None, []
    text = proc.stdout.decode(errors="replace")
    return sros_release_from_banner(text), _parse_capabilities(text)


def discover_capabilities_via_bastion(
    bastion_container: str,
    host: str,
    username: str,
    password: str,
    *,
    port: int = 830,
    timeout: int = 15,
) -> List[Tuple[str, str]]:
    """Open a NETCONF session through ``bastion_container`` and return the
    advertised ``(module, revision)`` pairs parsed from the ``<hello>``.

    Returns an empty list on any transport error.
    """
    import shlex
    import subprocess

    cmd = (
        f"sshpass -p {shlex.quote(password)} "
        f"ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
        f"-s -p {port} {shlex.quote(username)}@{host} netconf"
    )
    try:
        proc = subprocess.run(
            ["docker", "exec", "-i", bastion_container, "sh", "-c", cmd],
            input=_HELLO.encode(),
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        logger.warning("capabilities probe timed out against %s", host)
        return []
    text = proc.stdout.decode(errors="replace")
    return _parse_capabilities(text)


_CAP_RE = re.compile(r"module=([A-Za-z0-9_\-]+)(?:&(?:amp;)?revision=(\d{4}-\d{2}-\d{2}))?")


def _parse_capabilities(hello_text: str) -> List[Tuple[str, str]]:
    seen: List[Tuple[str, str]] = []
    for m in _CAP_RE.finditer(hello_text):
        entry = (m.group(1), m.group(2) or "unknown")
        if entry not in seen:
            seen.append(entry)
    return seen


def fetch_via_docker_bastion(
    bastion_container: str,
    host: str,
    username: str,
    password: str,
    modules: List[str],
    *,
    port: int = 830,
    vendor: str = "nokia",
    timeout: int = 30,
) -> Tuple[Path, List[str]]:
    """Fetch YANG modules via a NETCONF session proxied through a Docker
    container that has network access to ``host``.

    On Mac, ``containerlab`` rarely exposes container ports to the host
    reliably — but a sibling container on the clab management network
    always can reach the router. This helper shells into
    ``bastion_container`` (typically ``clab-ibn-2node-client1``),
    opens an SSH ``netconf`` subsystem session, drafts the <get-schema>
    RPC, and streams each module's YANG text back to the host cache dir.
    """
    import shlex
    import subprocess

    cache_dir = _CACHE_ROOT / vendor
    _ensure_dir(cache_dir)

    # Skip modules already cached
    to_fetch = [m for m in modules if not any(cache_dir.glob(f"{m}*.yang"))]
    if not to_fetch:
        return cache_dir, modules

    fetched: List[str] = []
    for mod in to_fetch:
        rpc = _build_get_schema_rpc(mod)
        cmd = (
            f"sshpass -p {shlex.quote(password)} "
            f"ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
            f"-s -p {port} {shlex.quote(username)}@{host} netconf"
        )
        proc = subprocess.run(
            ["docker", "exec", "-i", bastion_container, "sh", "-c", cmd],
            input=rpc.encode(),
            capture_output=True,
            timeout=timeout,
        )
        out = proc.stdout.decode(errors="replace")
        yang_text = _extract_yang_from_netconf_stream(out)
        if not yang_text:
            logger.warning("no schema returned for %s: stderr=%s", mod,
                           proc.stderr.decode()[:200])
            continue
        rev = _extract_revision(yang_text) or "unknown"
        out_path = cache_dir / f"{mod}@{rev}.yang"
        out_path.write_text(yang_text, encoding="utf-8")
        fetched.append(mod)
        logger.info("cached %s (%d bytes) via %s", out_path, len(yang_text), bastion_container)

    return cache_dir, fetched


_HELLO = """<?xml version="1.0" encoding="UTF-8"?>
<hello xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">
  <capabilities>
    <capability>urn:ietf:params:netconf:base:1.0</capability>
  </capabilities>
</hello>
]]>]]>
"""


def _build_get_schema_rpc(module: str) -> str:
    # RFC 6022 defines the <get-schema> RPC in the
    # urn:ietf:params:xml:ns:yang:ietf-netconf-monitoring namespace.
    # Earlier we used urn:ietf:params:xml:ns:netconf:monitoring — close,
    # but SR OS rejects it with "Unknown namespace".
    return (
        _HELLO
        + f'<rpc message-id="1" xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">'
          f'<get-schema xmlns="urn:ietf:params:xml:ns:yang:ietf-netconf-monitoring">'
          f'<identifier>{module}</identifier>'
          f'<format>yang</format>'
          f'</get-schema></rpc>\n]]>]]>\n'
    )


def _extract_yang_from_netconf_stream(stream: str) -> str:
    """Pull the YANG text out of the <data>...</data> block in a NETCONF
    rpc-reply.

    SR OS wraps get-schema output in a CDATA section:
        <data ...><![CDATA[module nokia-conf { ... }]]></data>
    so handle that path first. Falls back to XML-entity unescape when
    the server streams the module text directly (some other vendors do).
    """
    m = re.search(r"<data[^>]*>(.*?)</data>", stream, flags=re.DOTALL)
    if not m:
        return ""
    body = m.group(1).strip()
    cdata = re.match(r"^<!\[CDATA\[(.*?)\]\]>\s*$", body, flags=re.DOTALL)
    if cdata:
        return cdata.group(1).strip()
    return (
        body.replace("&lt;", "<").replace("&gt;", ">")
        .replace("&amp;", "&").replace("&quot;", '"').replace("&apos;", "'")
        .strip()
    )


def fetch_modules(
    host: str,
    username: str,
    password: str,
    modules: List[str],
    *,
    port: int = 830,
    vendor: str = "nokia",
    timeout: int = 30,
) -> Tuple[Path, List[str]]:
    """Pull ``modules`` from the device via NETCONF <get-schema>.

    Returns (search_path, fetched_module_names). Modules that already exist
    in the cache are NOT re-fetched. Raises RuntimeError on connection
    failure so callers can fall back to hand-curated facets.
    """
    try:
        from ncclient import manager
    except ImportError as e:
        raise RuntimeError(f"ncclient not installed: {e}")

    cache_dir = _CACHE_ROOT / vendor
    _ensure_dir(cache_dir)

    # Skip modules already cached (any revision counts as a hit).
    to_fetch: List[str] = []
    for m in modules:
        if any(cache_dir.glob(f"{m}*.yang")):
            logger.debug("cache hit: %s", m)
            continue
        to_fetch.append(m)

    if not to_fetch:
        return cache_dir, modules

    fetched: List[str] = []
    # Re-use cached modules on disk; only open a NETCONF session if we
    # actually need something.
    with manager.connect(
        host=host,
        port=port,
        username=username,
        password=password,
        hostkey_verify=False,
        allow_agent=False,
        look_for_keys=False,
        timeout=timeout,
        device_params={"name": "default"},
    ) as mgr:
        for mod in to_fetch:
            try:
                reply = mgr.get_schema(mod)
                text = _extract_schema_text(str(reply))
                if not text:
                    logger.warning("empty schema for %s", mod)
                    continue
                revision = _extract_revision(text) or "unknown"
                out = cache_dir / f"{mod}@{revision}.yang"
                out.write_text(text, encoding="utf-8")
                fetched.append(mod)
                logger.info("cached %s (%d bytes)", out, len(text))
            except Exception as e:
                logger.warning("get-schema %s failed: %s", mod, e)

    return cache_dir, fetched


# ---------------------------------------------------------------------------
# Vendor YANG bundle fetchers. The primary path is NETCONF
# <get-schema>. When the device is unreachable we fall back to pulling the bundle directly from Nokia's public
# repo, keyed on the release derived from the NETCONF <hello> banner or an
# explicit ``sros_release`` argument.
# ---------------------------------------------------------------------------

_NOKIA_GITHUB_RAW = (
    "https://raw.githubusercontent.com/nokia/7x50_YangModels/master/"
    "latest_sros_{release}/nokia-combined/{module}.yang"
)


def fetch_nokia_bundle(
    sros_release: str,
    *,
    modules: Optional[List[str]] = None,
    vendor: str = "nokia",
    timeout: int = 120,
) -> Tuple[Path, List[str]]:
    """Download Nokia SR OS YANG bundle(s) from the public GitHub repo.

    ``sros_release`` is e.g. ``"25.10"``. ``modules`` defaults to
    ``["nokia-conf"]`` — the authoritative combined config module that the
    distiller needs for ``/configure/...`` paths. ``nokia-state`` is also
    available for operational-state facets.

    Skips download when the file already exists at cache_dir/{module}@{rev}.yang.
    """
    import urllib.request
    modules = modules or ["nokia-conf"]
    cache_dir = _CACHE_ROOT / vendor
    _ensure_dir(cache_dir)
    fetched: List[str] = []

    for mod in modules:
        if any(cache_dir.glob(f"{mod}*.yang")):
            logger.debug("bundle cache hit: %s", mod)
            continue
        url = _NOKIA_GITHUB_RAW.format(release=sros_release, module=mod)
        logger.info("downloading %s", url)
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                body = r.read().decode("utf-8", errors="replace")
        except Exception as e:
            logger.warning("bundle fetch failed for %s: %s", url, e)
            continue
        rev = _extract_revision(body) or "unknown"
        out = cache_dir / f"{mod}@{rev}.yang"
        out.write_text(body, encoding="utf-8")
        fetched.append(mod)
        logger.info("cached %s (%d bytes)", out, len(body))

    return cache_dir, fetched


_RELEASE_BANNER_RE = re.compile(r"TiMOS-[A-Z]-(\d+\.\d+)\.R\d+")


def sros_release_from_banner(netconf_stream: str) -> Optional[str]:
    """Extract e.g. '25.10' from the SR OS banner that precedes the
    NETCONF <hello>. Returns None when not found."""
    m = _RELEASE_BANNER_RE.search(netconf_stream)
    return m.group(1) if m else None


_REVISION_RE = re.compile(r'revision\s+"?(\d{4}-\d{2}-\d{2})"?')


def _extract_revision(yang_text: str) -> Optional[str]:
    m = _REVISION_RE.search(yang_text)
    return m.group(1) if m else None


def _extract_schema_text(reply_xml: str) -> str:
    """ncclient wraps the schema in <data> inside <rpc-reply>. Strip the
    envelope to get the raw YANG text."""
    m = re.search(
        r"<data[^>]*>(.*?)</data>",
        reply_xml,
        flags=re.DOTALL,
    )
    if not m:
        return ""
    inner = m.group(1)
    # XML-unescape the common entities
    return (
        inner.replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&amp;", "&")
        .replace("&quot;", '"')
        .replace("&apos;", "'")
        .strip()
    )


# ---------------------------------------------------------------------------
# Service → required modules mapping. Kept deliberately small: a service
# rarely needs more than 1–2 modules. Unknown services return an empty list
# and the caller falls back to the hand-curated facet.
# ---------------------------------------------------------------------------

NOKIA_SERVICE_MODULES: Dict[str, List[str]] = {
    "vprn":   ["nokia-conf"],
    "epipe":  ["nokia-conf"],
    "bgp":    ["nokia-conf"],
    "ospf":   ["nokia-conf"],
    "isis":   ["nokia-conf"],
    "system": ["nokia-conf"],
}


def modules_for_service(vendor: str, service_type: str) -> List[str]:
    if vendor.lower() == "nokia":
        return NOKIA_SERVICE_MODULES.get(service_type.lower(), [])
    return []
