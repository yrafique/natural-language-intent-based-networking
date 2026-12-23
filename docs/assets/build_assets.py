"""Draws the README pictures: <name>-light.svg, <name>-dark.svg and a -phone- version of each.

    python docs/assets/build_assets.py            # SVGs, and contrast.json
    python docs/assets/build_assets.py --browser   # also social-preview.png and shot-*.webp (needs Playwright, Pillow)

Config lines, refusals and the results grid come from examples/replies.json and the
pipeline itself, so a picture cannot say something the code does not do.
Text that a chip or an arrow has to line up with carries a fixed length, so another
system font cannot move it.
"""
import json
import re
import sys
from base64 import b64encode
from pathlib import Path
from xml.sax.saxutils import escape

OUT = Path(__file__).resolve().parent
ROOT = OUT.parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

import ibn  # noqa: E402
from core import agent_pipeline as ap  # noqa: E402
from core.agent_validators import _CHECKS  # noqa: E402
from core.facet_loader import list_facets  # noqa: E402
from core.yang_tools import _DISPATCH, Refused  # noqa: E402
from models.base import IntentExtraction  # noqa: E402

CASES = json.loads((ROOT / "examples" / "replies.json").read_text())["cases"]
SANS = "-apple-system, BlinkMacSystemFont, 'SF Pro Display', 'Segoe UI', Helvetica, Arial, sans-serif"
MONO = "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
THEMES = {
    "light": dict(bg="#F3F3FA", bg2="#E9E9F6", surface="#FFFFFF", raised="#FFFFFF", ink="#1C1C28", muted="#55566A",
                  line="#D6D6E6", accent="#4F4CCB", fill="#4F4CCB", on="#FFFFFF", soft="#E4E4FB", stop="#B3261E", stopsoft="#FBE6E3",
                  shadow="#1B1A4B", depth=".13"),
    "dark": dict(bg="#12131C", bg2="#191A27", surface="#1D1F2D", raised="#242737", ink="#ECECF6", muted="#A9AAC0",
                 line="#383B52", accent="#A9A7FF", fill="#5452CF", on="#FFFFFF", soft="#302F5C", stop="#FF9C91", stopsoft="#45262B",
                 shadow="#000000", depth=".45"),
}
# Helvetica advance widths, thousandths of an em.
_W = {**dict.fromkeys("abdeghnopqu0123456789_L", 556), **dict.fromkeys("ckszvxyJ", 500), **dict.fromkeys("ft .,/:;I", 278),
      **dict.fromkeys("ijl", 222), **dict.fromkeys("r-()", 333), **dict.fromkeys("ABEKPSVXY", 667),
      **dict.fromkeys("CDHNRUw", 722), **dict.fromkeys("GOQ", 778), **dict.fromkeys("FTZ", 611), "m": 833, "M": 833, "W": 944, "'": 191}
CONTRAST = {}


def width(s, size, mono=False, bold=False):
    return len(s) * size * .6 if mono else sum(_W.get(c, 556) for c in s) * size / 1000 * (1.05 if bold else 1)


def ratio(a, b):
    def lum(h):
        c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in c]
        return .2126 * c[0] + .7152 * c[1] + .0722 * c[2]
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return round((hi + .05) / (lo + .05), 2)


class Art:
    def __init__(self, w, h, theme, title, desc, css=""):
        self.w, self.h, self.theme, self.t = w, h, theme, THEMES[theme]
        t = self.t
        self.out = [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" role="img" aria-labelledby="t d">'
            f'<title id="t">{escape(title)}</title><desc id="d">{escape(desc)}</desc><defs>'
            f'<linearGradient id="bg" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="{t["bg"]}"/>'
            f'<stop offset="1" stop-color="{t["bg2"]}"/></linearGradient>'
            + "".join(f'<filter id="s{n}" x="-20%" y="-30%" width="140%" height="180%"><feDropShadow dx="0" dy="{a}" '
                      f'stdDeviation="{b}" flood-color="{t["shadow"]}" flood-opacity="{t["depth"]}"/></filter>'
                      for n, a, b in ((1, 3, 5), (2, 14, 18)))
            + "".join(f'<marker id="m-{c}" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" '
                      f'orient="auto-start-reverse"><path d="M1.5 1.5L8 5L1.5 8.5" fill="none" stroke="{t[c]}" stroke-width="2" '
                      f'stroke-linecap="round" stroke-linejoin="round"/></marker>' for c in ("accent", "stop", "muted"))
            + f'</defs>{f"<style>{css}</style>" if css else ""}<rect width="{w}" height="{h}" rx="36" fill="url(#bg)"/>']

    def c(self, name):
        return self.t.get(name, name)

    def rect(self, x, y, w, h, fill="surface", rx=20, stroke="line", sw=1.5, shadow=0, dash="", extra=""):
        self.out.append(f'<rect x="{x:g}" y="{y:g}" width="{w:g}" height="{h:g}" rx="{rx}" fill="{self.c(fill)}"'
                        + (f' stroke="{self.c(stroke)}" stroke-width="{sw}"' if stroke else "")
                        + (f' stroke-dasharray="{dash}"' if dash else "")
                        + (f' filter="url(#s{shadow})"' if shadow else "") + f' {extra}/>')

    def text(self, x, y, s, size=20, fill="ink", weight=400, mono=False, anchor="start", on="surface", fix=False, track=0):
        CONTRAST[f"{self.theme}: {fill} on {on}"] = ratio(self.c(fill), self.c(on))
        self.out.append(
            f'<text x="{x:g}" y="{y:g}" font-family="{MONO if mono else SANS}" font-size="{size}" font-weight="{weight}" '
            f'fill="{self.c(fill)}"' + (f' text-anchor="{anchor}"' if anchor != "start" else "")
            + (f' letter-spacing="{track}"' if track else "") + (' xml:space="preserve"' if mono else "")
            + (f' textLength="{width(s, size, mono, weight > 550):.1f}" lengthAdjust="spacingAndGlyphs"' if fix or mono else "")
            + f'>{escape(s)}</text>')

    def path(self, d, stroke="accent", sw=3, dash="", arrow=True, cls=""):
        self.out.append(f'<path d="{d}" fill="none" stroke="{self.c(stroke)}" stroke-width="{sw}" stroke-linecap="round" '
                        f'stroke-linejoin="round"' + (f' stroke-dasharray="{dash}"' if dash else "")
                        + (f' marker-end="url(#m-{stroke})"' if arrow else "") + (f' {cls}' if cls else "") + "/>")

    def group(self, cls=""):
        self.out.append(f'<g class="{cls}">' if cls else "<g>")

    def end(self):
        self.out.append("</g>")

    def icon(self, x, y, size):
        svg = (OUT / "icon.svg").read_text().replace('viewBox="0 0 512 512"', f'viewBox="0 0 512 512" x="{x}" y="{y}" width="{size}" height="{size}"')
        self.out.append(re.sub(r' role="img" aria-label="[^"]*"', "", svg).strip().replace('id="g"', 'id="ic"').replace("url(#g)", "url(#ic)"))

    def save(self, name):
        (OUT / f"{name}-{self.theme}.svg").write_text("\n".join(self.out) + "\n</svg>\n")


def elbow(*pts, r=16):
    """A path through points with rounded corners."""
    d = f"M{pts[0][0]:g} {pts[0][1]:g}"
    for (ax, ay), (bx, by), (cx, cy) in zip(pts, pts[1:], pts[2:]):
        la, lc = abs(ax - bx) + abs(ay - by), abs(cx - bx) + abs(cy - by)
        q = min(r, la / 2, lc / 2)
        sx, sy = bx + (ax - bx) / la * q, by + (ay - by) / la * q
        ex, ey = bx + (cx - bx) / lc * q, by + (cy - by) / lc * q
        d += f"L{sx:g} {sy:g}Q{bx:g} {by:g} {ex:g} {ey:g}"
    return d + f"L{pts[-1][0]:g} {pts[-1][1]:g}"


# ------------------------------------------------------------------ hero
GOOD = CASES[17]                                        # python ibn.py --replay 18
NO = "Permit 10.0.0.0/8 except 10.1.0.0/16 on PE1, filter 112"
NO_REPLY = {"service_type": "ip_filter", "service_name": "112", "params": {   # Qwen3.5-9B-4bit, 2026-12-23
    "filter_id": 112, "action": "forward", "source_prefix": "10.0.0.0/8", "dest_prefix": "10.1.0.0/16", "default_action": "drop"}}


def refusal():
    real, ap._extract_once = ap._extract_once, lambda _prompt: IntentExtraction(**NO_REPLY)
    try:
        ap.run_agent_pipeline(NO, ["PE1"])
    except Refused as e:
        return str(e)
    finally:
        ap._extract_once = real
    raise SystemExit("the hero's second request is no longer refused")


MOTION = """
.d{stroke-dasharray:1 1.2}
@media (prefers-reduced-motion:no-preference){
.d{animation:d .9s cubic-bezier(.22,1,.36,1) backwards}
.u{animation:u .8s cubic-bezier(.22,1,.36,1) backwards}
.a1{animation-delay:.25s}.a2{animation-delay:.6s}.a3{animation-delay:.85s}.a4{animation-delay:1.1s}
.b1{animation-delay:1.7s}.b2{animation-delay:2s}.b3{animation-delay:2.35s}}
@keyframes d{from{stroke-dashoffset:1.1;opacity:0}}
@keyframes u{from{opacity:0;transform:translateY(12px)}}"""


def sentence(a, x, y, lines, size, lead, stop=()):
    """White text on the accent bubble. [value] becomes a chip."""
    for i, line in enumerate(lines):
        cx, base = x, y + i * lead
        for part in re.findall(r"\[[^\]]+\]|[^\[]+", line):
            chip = part[0] == "["
            s = part.strip("[]")
            w = width(s, size, bold=chip)
            if chip:
                bad = s in stop
                a.rect(cx, base - size * .96, w + 16, size * 1.32, "stopsoft" if bad else "soft", 9, None)
                a.text(cx + 8, base, s, size, "stop" if bad else "accent" if a.theme == "light" else "ink", 650,
                       on="stopsoft" if bad else "soft", fix=True)
                cx += w + 16
            else:
                gap = width(" ", size) * 1.1
                cx += gap if s[0] == " " else 0
                if s.strip():
                    a.text(cx, base, s.strip(), size, "on", 500, on="fill", fix=True)
                    cx += width(s.strip(), size) + (gap if s[-1] == " " else 0)


def config_line(a, x, y, line, size, said, check):
    """One MD-CLI line with the requested values lifted, and the filled-in one dotted."""
    cw = size * .6
    for m in re.finditer("|".join(re.escape(s) for s in said), line):
        a.rect(x + m.start() * cw - 4, y - size * .98, (m.end() - m.start()) * cw + 8, size * 1.34, "soft", 7, None)
    a.text(x, y, line, size, "ink", 400, True)
    if check in line:
        s = x + line.index(check) * cw
        a.path(f"M{s:g} {y + 8:g}H{s + len(check) * cw:g}", "muted", 2.5, "1 6", False)


def hero(theme):
    a = Art(1280, 752, theme, "Natural-Language Intent-Based Networking",
            "Two requests meet one check. Create a VPLS becomes config for PE1 and PE2, with each value traced to its line. "
            "Permit 10.0.0.0/8 except 10.1.0.0/16 is refused, because except is not supported, and no config is produced.", MOTION)
    a.icon(48, 44, 84)
    a.text(154, 84, "Natural-Language Intent-Based Networking", 45, "ink", 700, on="bg", track=-1.1)
    a.text(154, 120, "English in. Router config out, or a refusal that says why.", 25, "muted", on="bg")

    # The gate both requests have to pass.
    a.rect(418, 158, 176, 554, "surface", 28, "line", 1.5, 1)
    a.text(506, 194, "Is all of it", 20, "ink", 650, anchor="middle")
    a.text(506, 220, "in the config?", 20, "ink", 650, anchor="middle")

    lines = GOOD["config"]["PE1"]
    assert GOOD["config"]["PE2"] == lines
    # Accepted: sentence, values through the gate, config.
    a.rect(40, 250, 334, 208, "fill", 26, None, shadow=2)
    sentence(a, 66, 298, ["Create a VPLS broadcast", "domain [BDOM-1] with", "service-id [800] on", "[PE1] and [PE2]."], 25, 42)
    ys = {"PE1": 266, "BDOM-1": 312, "800": 380, "PE2": 482}
    pills = {"PE1": 266, "BDOM-1": 324, "800": 382, "PE2": 440}
    for i, (v, y) in enumerate(pills.items()):
        a.path(f"M374 {354}C400 354 404 {y} 432 {y}", "accent", 3, arrow=False, cls='class="d a1" pathLength="1"')
        a.path(f"M580 {y}C606 {y} 606 {ys[v]} {652 if v == 'PE2' else 636} {ys[v]}", "accent", 3, arrow=False, cls='class="d a3" pathLength="1"')
        a.group("u a2")
        a.rect(432, y - 21, 148, 42, "soft", 21, None)
        a.text(452, y + 7, v, 20, "accent" if theme == "light" else "ink", 650, on="soft")
        a.path(f"M546 {y}l6 6l11 -13", "accent", 3.4, arrow=False)
        a.end()
    a.group("u a3")
    a.rect(652, 300, 588, 202, "raised", 22, "line", 1.5, 1)                  # PE2 sits behind PE1
    a.text(676, 489, "PE2", 20, "accent", 700, on="raised")
    a.text(728, 489, "the same three lines", 20, "muted", on="raised")
    a.end()
    a.group("u a4")
    a.rect(636, 238, 604, 220, "surface", 22, "line", 1.5, 2)
    a.text(660, 274, "PE1", 20, "accent", 700)
    for i, line in enumerate(lines):
        config_line(a, 660, 317 + i * 35, line, 18.4, ("BDOM-1", "800"), "customer 1")
    a.text(660, 435, "customer 1 was not in the request, so it asks you to check.", 20, "muted")
    a.end()

    # Refused: one word stops it.
    a.rect(40, 540, 334, 160, "fill", 26, None, shadow=2)
    sentence(a, 66, 586, ["Permit [10.0.0.0/8]", "[except] [10.1.0.0/16]", "on [PE1], filter [112]"], 25, 42, ("except",))
    a.path("M374 620H428", "stop", 3, arrow=False, cls='class="d b1" pathLength="1"')
    a.group("u b2")
    a.rect(432, 599, 148, 42, "stopsoft", 21, None)
    a.text(452, 627, "except", 20, "stop", 650, on="stopsoft")
    a.path("M548 613l14 14M562 613l-14 14", "stop", 3.4, arrow=False)
    a.end()
    a.group("u b3")
    a.rect(636, 540, 604, 160, "none", 22, "stop", 2, dash="3 9")
    a.text(660, 582, "Refused", 27, "stop", 700, on="bg2", track=-.3)
    a.text(660, 619, refusal(), 20, "ink", 400, True, on="bg2")
    a.text(660, 660, "No config was produced. Without that word, the", 20, "muted", on="bg2")
    a.text(660, 685, "filter would mean something else.", 20, "muted", on="bg2")
    a.end()
    a.save("hero")


def hero_phone(theme):
    a = Art(640, 1136, theme, "Natural-Language Intent-Based Networking",
            "One request becomes config for PE1 and PE2. Another is refused because it says except, and no config is produced.", MOTION)
    a.icon(36, 40, 92)
    a.text(150, 80, "Natural-Language", 39.5, "ink", 700, on="bg", track=-.9)
    a.text(150, 125, "Intent-Based Networking", 39.5, "ink", 700, on="bg", track=-.9)
    a.text(36, 182, "English in. Router config out, or a refusal", 27, "muted", on="bg")
    a.text(36, 216, "that says why.", 27, "muted", on="bg")
    a.rect(36, 250, 568, 164, "fill", 26, None, shadow=2)
    sentence(a, 64, 298, ["Create a VPLS broadcast domain", "[BDOM-1] with service-id [800] on", "[PE1] and [PE2]."], 30, 44)
    a.path("M320 416V442", "accent", 4, cls='class="d a1" pathLength="1"')
    a.group("u a3")
    a.rect(52, 480, 536, 334, "raised", 22, "line", 1.5, 1)
    a.text(76, 799, "PE2", 24, "accent", 700, on="raised")
    a.text(134, 799, "the same three lines", 24, "muted", on="raised")
    a.end()
    a.group("u a4")
    a.rect(36, 452, 568, 310, "surface", 22, "line", 1.5, 2)
    a.text(62, 494, "PE1", 24, "accent", 700)
    for i, line in enumerate(GOOD["config"]["PE1"]):
        head, tail = re.match(r'(.*?"BDOM-1") (.*)', line).groups()
        config_line(a, 62, 536 + i * 66, head, 22, ("BDOM-1", "800"), "customer 1")
        config_line(a, 88, 564 + i * 66, tail, 22, ("BDOM-1", "800"), "customer 1")
    a.text(62, 740, "customer 1: not in the request, so check.", 24, "muted")
    a.end()
    a.rect(36, 854, 568, 122, "fill", 26, None, shadow=2)
    sentence(a, 64, 900, ["Permit [10.0.0.0/8] [except]", "[10.1.0.0/16] on [PE1], filter [112]"], 30, 44, ("except",))
    a.path("M320 976V994", "stop", 4, arrow=False, cls='class="d b1" pathLength="1"')
    a.group("u b3")
    a.rect(36, 996, 568, 108, "none", 22, "stop", 2.5, dash="3 9")
    a.text(62, 1038, "Refused", 30, "stop", 700, on="bg2")
    a.text(190, 1037, refusal(), 23, "ink", 400, True, on="bg2")
    a.text(62, 1078, "No config was produced.", 25, "muted", on="bg2")
    a.end()
    a.save("hero-phone")


# ------------------------------------------------------------------ architecture
N_MAP, N_CHECK, N_FACET = len(_DISPATCH), len(_CHECKS), len(list_facets())
CARDS = {
    "entry": ("ibn.py or web.py", "One sentence that names", "PE1, PE2 or both"),
    "facet": ("facet_loader.py", f"{N_FACET} YAML digests of the", "SR OS 25.10 config tree"),
    "build": ("yang_fetch.py", "yang_distill.py", "NETCONF :830, then pyang"),
    "prompt": ("_build_enriched_prompt", "Request, digest and the", "real interface names"),
    "model": ("Your model server", "/v1/chat/completions", "JSON mode, temperature 0.1"),
    "extract": ("IntentExtraction", "Pydantic: a service, a", "name and its values"),
    "map": ("yang_map()", f"{N_MAP} mappers in plain Python,", "same values on each router"),
    "valid": ("agent_validators.py", f"{N_CHECK} checks on the typed", "GnmiSetOp list"),
    "check": ("request_check.py", "All of the request is in the", "config, or there is no config"),
    "lint": ("cli_lint.py", "yangson_validator.py", "Notes for you, not a stop"),
    "ssh": ("router_ssh.py", "Optional lab check over SSH:", "validate, then discard"),
    "topo": ("topology_map.py", "Links, ports and roles from", "the containerlab file"),
}


def card(a, key, x, y, w, h=132, size=20, kind=""):
    title, one, two = CARDS[key]
    big, two_files = kind == "accent", key in ("lint", "build")
    a.rect(x, y, w, h, "fill" if big else "none" if kind == "outside" else "surface", 20,
           None if big else "muted" if kind == "outside" else "line", 2 if kind == "outside" else 1.5,
           0 if kind == "outside" else 1, "7 7" if kind == "outside" else "")
    if key == "check":                       # the step that decides
        a.rect(x, y, w, h, "soft", 20, "accent", 2.5)
    on = "fill" if big else "soft" if key == "check" else "bg2" if kind == "outside" else "surface"
    step = size * 1.42
    top = y + (h - 2 * step) / 2 + size * .36
    a.text(x + 22, top, title, size + 1, "on" if big else "ink", 650,
           mono=key != "model", on=on)
    a.text(x + 22, top + step, one, size, "ink" if two_files else "on" if big else "muted", 650 if two_files else 400,
           mono=two_files, on=on)
    a.text(x + 22, top + 2 * step, two, size, "on" if big else "muted", on=on)


def architecture(theme):
    a = Art(1280, 1066, theme, "Architecture",
            "ibn.py sends the request to the prompt builder, which adds a YANG digest and interface names. A model server returns JSON, "
            "Pydantic checks it, yang_map writes typed operations, and two sets of checks decide. A failed structure check goes back "
            "to the model, up to three times. A failed request check means no config. A lab router can validate and discard.")
    X, W = (40, 474, 908), 332
    card(a, "entry", X[0], 36, W, kind="accent")
    card(a, "facet", X[1], 36, W)
    card(a, "build", X[2], 36, W)
    a.path(f"M{X[2]} 102H{X[1] + W + 6}", "muted")
    a.text(857, 88, "YAML", 20, "muted", anchor="middle", on="bg")
    # pipeline panel
    a.rect(20, 222, 1240, 442, "raised", 32, "line", 1.5, 1)
    a.text(1236, 256, "agent_pipeline.py", 20, "accent", 650, True, "end", on="raised")
    R1, R2 = 276, 502
    a.path(f"M{X[0] + 90} 168V{R1 - 6}")
    a.text(X[0] + 106, 204, "request", 20, "muted", on="bg")
    a.path(elbow((X[1] + 90, 168), (X[1] + 90, 196), (X[0] + 250, 196), (X[0] + 250, R1 - 6)), "muted")
    a.text(X[0] + 340, 186, "digest", 20, "muted", on="bg")
    card(a, "prompt", X[0], R1, W)
    card(a, "model", X[1], R1, W, kind="outside")
    card(a, "extract", X[2], R1, W)
    a.path(f"M{X[0] + W} {R1 + 66}H{X[1] - 6}")
    a.path(f"M{X[1] + W} {R1 + 66}H{X[2] - 6}")
    a.text(423, R1 + 54, "HTTP", 20, "muted", anchor="middle", on="raised")
    a.text(857, R1 + 54, "JSON", 20, "muted", anchor="middle", on="raised")
    card(a, "map", X[2], R2, W)
    card(a, "valid", X[1], R2, W)
    card(a, "check", X[0], R2, W)
    a.path(f"M{X[2] + 250} {R1 + 132}V{R2 - 6}")
    a.text(X[2] + 234, R1 + 186, "values", 20, "muted", anchor="end", on="raised")
    a.path(f"M{X[2]} {R2 + 66}H{X[1] + W + 6}")
    a.text(857, R2 + 54, "paths", 20, "muted", anchor="middle", on="raised")
    a.path(f"M{X[1]} {R2 + 66}H{X[0] + W + 6}")
    a.text(423, R2 + 54, "MD-CLI", 20, "muted", anchor="middle", on="raised")
    # retry
    mid = 455
    a.path(elbow((X[2] + 60, R1 + 132), (X[2] + 60, mid), (X[0] + 180, mid), (X[0] + 180, R1 + 138)), "stop", 3, "2 8")
    a.path(f"M{X[1] + 60} {R2}V{mid}", "stop", 3, "2 8", False)
    a.text(X[1] + 82, 486, "bad reply or failed check: retry, up to 3", 20, "stop", 600, on="raised")
    # after the check
    R3 = 728
    card(a, "lint", X[0], R3, W)
    card(a, "ssh", X[1], R3, W, kind="outside")
    card(a, "topo", X[2], R3, W)
    a.path(f"M{X[0] + 90} {R2 + 132}V{R3 - 6}")
    a.path(f"M{X[0] + W} {R3 + 66}H{X[1] - 6}")
    a.text(423, R3 + 54, "MD-CLI", 20, "muted", anchor="middle", on="bg2")
    a.path(f"M{X[2] + 250} {R3}V{R2 + 138}", "muted")
    a.text(X[2] + 234, 702, "interface names", 20, "muted", anchor="end", on="bg2")
    # result
    a.rect(40, 916, 1200, 110, "fill", 24, None, shadow=1)
    a.text(66, 962, "You read the config, one block per router, and decide.", 25, "on", 650, on="fill")
    a.text(66, 998, "With it: notes on anything you did not ask for, and show commands from yang_verify.py. Nothing is committed.", 20, "on", on="fill")
    a.path(f"M{X[0] + 90} {R3 + 132}V910")
    a.path(f"M{X[1] + 90} {R3 + 132}V910", "accent", 3, "7 7")
    a.save("architecture")


def architecture_phone(theme):
    groups = (("What the model is told", ("build", "facet", "topo"), "muted"),
              ("From sentence to config", ("entry", "prompt", "model", "extract", "map", "valid", "check"), "accent"),
              ("Before you read it", ("lint", "ssh"), "accent"))
    H, G, HEAD = 138, 34, 58
    height = 40 + sum(HEAD + len(k) * (H + G) + 10 for _, k, _ in groups) + 130
    a = Art(640, height, theme, "Architecture", "The same modules as the wide diagram, in the order they run.")
    y = 40
    for name, keys, colour in groups:
        a.text(36, y + 30, name, 27, "ink", 700, on="bg")
        y += HEAD
        for key in keys:
            card(a, key, 36, y, 568, H, 25, "accent" if key == "entry" else "outside" if key in ("model", "ssh") else "")
            y += H + G
            if not name.startswith("What") or key == "build":
                a.path(f"M320 {y - G + 3}V{y - 7}", colour, 3.5)
        y += 10
    a.rect(36, y, 568, 104, "fill", 22, None, shadow=1)
    a.text(62, y + 44, "You read the config and decide.", 28, "on", 650, on="fill")
    a.text(62, y + 80, "Nothing is committed.", 25, "on", on="fill")
    a.save("architecture-phone")


# ------------------------------------------------------------------ flow
# kind, title, where, left exit (back to the model), right exit (style, title, detail)
FLOW = (
    ("end", "Your request, in English", "", "", None),
    ("gate", "Does it name a lab router?", "ibn.py", "", ("stop", "Error", "name PE1 or PE2")),
    ("step", "Ask the model for JSON", "agent_pipeline.py", "", ("stop", "Error", "no usable reply in 4 tries")),
    ("gate", "Is it a valid IntentExtraction?", "models/base.py", "not valid", None),
    ("gate", "Can a mapper write it?", "yang_tools.py", "value missing", ("stop", "Refused", "not something it can write")),
    ("gate", f"Do the {N_CHECK} structure checks pass?", "agent_validators.py", "check failed", ("stop", "Refused", "still failing after 4 tries")),
    ("gate", "Is all of the request in it?", "request_check.py", "", ("stop", "Refused", "at once, with no retry")),
    ("step", "Add notes for you", "cli_lint, yangson_validator", "", None),
    ("gate", "Can it reach the lab router?", "router_ssh.py", "", ("calm", "unvalidated", "config printed, not checked")),
    ("gate", "Does validate accept it?", "configure private, discard", "", ("stop", "failed", "config and router's message")),
    ("end", "validated, never committed", "", "", None),
)


def flow(theme, phone=False):
    if phone:
        W, cx, cw, rx, rw, bus, size, H, G = 720, 58, 372, 474, 226, 24, 22, 92, 38
    else:
        W, cx, cw, rx, rw, bus, size, H, G = 1280, 392, 476, 948, 292, 120, 21, 84, 36
    top = 40
    height = top * 2 + len(FLOW) * (H + G) - G
    a = Art(W, height, theme, "What happens to a request",
            "Each gate and its way out: a bad reply or failed structure check goes back to the model, up to three times. "
            "A request the config would not meet in full is refused at once. A reachable lab router validates and discards.")
    mid, rows = cx + cw / 2, {}
    for i, (kind, title, where, back, out) in enumerate(FLOW):
        y = top + i * (H + G)
        rows[title] = y
        if kind == "gate":
            c = 22
            a.out.append(f'<path d="M{cx + c} {y}H{cx + cw - c}L{cx + cw} {y + H / 2}L{cx + cw - c} {y + H}H{cx + c}L{cx} {y + H / 2}Z" '
                         f'fill="{a.c("surface")}" stroke="{a.c("accent")}" stroke-width="2.2" stroke-linejoin="round" filter="url(#s1)"/>')
        else:
            a.rect(cx, y, cw, H, "fill" if kind == "end" else "surface", H / 2 if kind == "end" else 18, None if kind == "end" else "line", shadow=1)
        end = kind == "end"
        a.text(mid, y + (H / 2 + 8 if end else H / 2 - 7), title, size + (3 if end else 1), "on" if end else "ink", 650, anchor="middle",
               on="fill" if end else "surface")
        if where:
            a.text(mid, y + H / 2 + 22, where, size - 1 if not phone else 21, "muted", mono=True, anchor="middle")
        if i < len(FLOW) - 1:
            a.path(f"M{mid:g} {y + H + 2}V{y + H + G - 6}", "accent", 3)
            if kind == "gate":
                a.text(mid + 14, y + H + 25, "yes", size - 1 if not phone else 21, "muted", on="bg")
        if out:
            style, head, detail = out
            stop = style == "stop"
            a.rect(rx, y + 4, rw, H - 8, "stopsoft" if stop else "surface", 18, None if stop else "line")
            on = "stopsoft" if stop else "surface"
            if phone:
                words, l1 = detail.split(), ""
                while words and width(l1 + words[0], 21) < rw - 34:
                    l1 += words.pop(0) + " "
                a.text(rx + 16, y + 30, head, 22, "stop" if stop else "ink", 700, on=on)
                a.text(rx + 16, y + 54, l1.strip(), 21, "ink", on=on)
                a.text(rx + 16, y + 77, " ".join(words), 21, "ink", on=on)
            else:
                a.text(rx + 20, y + 36, head, 22, "stop" if stop else "ink", 700, on=on)
                a.text(rx + 20, y + 63, detail, 20, "ink", on=on)
            a.path(f"M{cx + cw + 2} {y + H / 2:g}H{rx - 6}", "stop" if stop else "muted", 3)
            if kind == "gate" and not phone:
                a.text((cx + cw + rx) / 2 - 2, y + H / 2 - 12, "no", 20, "muted", anchor="middle", on="bg")
    # The retry bus.
    ask = rows["Ask the model for JSON"] + H / 2
    backs = [(rows[t] + H / 2, b) for _, t, _, b, _ in FLOW if b]
    a.path(elbow((cx - 2, backs[-1][0]), (bus, backs[-1][0]), (bus, ask), (cx - 8, ask), r=24), "stop", 3, "2 8")
    for y, label in backs:
        if y != backs[-1][0]:
            a.path(f"M{cx - 2} {y:g}H{bus}", "stop", 3, "2 8", False)
        if not phone:
            a.text(bus + 22, y - 12, label, 20, "stop", 600, on="bg")
    if phone:
        y = rows["Is it a valid IntentExtraction?"]
        for i, line in enumerate(("Dotted line: back to", "the model with the", "reason, up to 3 times")):
            a.text(rx + 2, y + 27 + i * 26, line, 21, "stop", 600, on="bg")
    else:
        a.text(bus + 22, ask - 40, "Back to the model with", 20, "ink", 600, on="bg")
        a.text(bus + 22, ask - 14, "the reason, up to 3 times", 20, "ink", 600, on="bg")
    a.save("flow-phone" if phone else "flow")


# ------------------------------------------------------------------ the 26 requests
LABELS = ("Hostname", "OSPF in area 0", "OSPF passive", "IS-IS level 2", "iBGP group", "eBGP neighbor", "Static route IPv4",
          "Static route IPv6", "MPLS interfaces", "LDP interface", "MPLS and LDP", "SR-TE by PCC", "SR-TE by PCE",
          "SR-TE bandwidth", "SR-TE latency", "Epipe with SAP", "Second Epipe", "VPLS domain", "L3VPN", "L3VPN route target",
          "Drop by prefix", "Allow by prefix", "Drop SSH", "Allow ICMP", "QoS Gold", "QoS Silver")
# Request number -> short reason, and the words in the saved refusal that back it.
WHY = {5: ("values lost", "did not reach the config"), 6: ("two routers", "name one router per request"),
       11: ("two services", "one service at a time"), 12: ("two routers", "name one router per request"),
       13: ("no PCE", "PCE-initiated LSPs are not supported"), 14: ("no bandwidth", "'bandwidth' is not supported"),
       15: ("no latency", "'latency' is not supported")}
SECTIONS = (("Underlay", ("underlay",)), ("Tunnels", ("tunnels",)), ("Layer 2 and Layer 3 services", ("l2", "l3")), ("Filters and QoS", ("acl", "qos")))


def results(theme, phone=False):
    cols, w, tw, th, gap = (4, 640, 140, 168, 12) if phone else (8, 1280, 140, 160, 12)
    left = (w - cols * tw - (cols - 1) * gap) / 2
    rows = [(name, [(n, c) for n, c in enumerate(CASES) if c["group"] in groups]) for name, groups in SECTIONS]
    height = 36 + sum(44 + -(-len(cs) // cols) * (th + gap) + 14 for _, cs in rows) + 4
    longest = max(len(line) for c in CASES for lines in c.get("config", {}).values() for line in lines)
    a = Art(w, height, theme, "26 example requests",
            f"{sum(c['result'] == 'config' for c in CASES)} became config and {sum(c['result'] == 'refused' for c in CASES)} were refused.")
    y = 36
    for name, cases in rows:
        a.text(left, y + 24, name, 24, "ink", 700, on="bg", track=-.2)
        y += 44
        for i, (n, case) in enumerate(cases):
            x, ty = left + i % cols * (tw + gap), y + i // cols * (th + gap)
            ok = case["result"] == "config"
            a.rect(x, ty, tw, th, "surface" if ok else "none", 16, "line" if ok else "stop", 1.5 if ok else 2, 1 if ok else 0, "" if ok else "3 8")
            on = "surface" if ok else "bg2"
            one, two = LABELS[n], ""
            while width(one, 20, bold=True) > tw - 26:
                one, _, last = one.rpartition(" ")
                two = f"{last} {two}".strip()
            a.text(x + 13, ty + 30, one, 19.5, "ink", 600, on=on)
            a.text(x + 13, ty + 54, two, 19.5, "ink", 600, on=on) if two else None
            if ok:
                for k, line in enumerate(next(iter(case["config"].values()))):
                    a.rect(x + 13, ty + 74 + k * 13, len(line) / longest * (tw - 26), 6, "accent", 3, None)
            else:
                why, proof = WHY[n + 1]
                assert proof in case["reason"], case["reason"]
                a.text(x + 13, ty + th - 42, "refused:", 19.5, "stop", 650, on=on)
                a.text(x + 13, ty + th - 18, why, 19.5, "stop", 400, on=on)
        y += -(-len(cases) // cols) * (th + gap) + 14
    a.save("results-phone" if phone else "results")


def browser_pictures():
    """The social preview, and the app screenshots set in one frame."""
    from io import BytesIO

    from PIL import Image
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page(viewport={"width": 1280, "height": 640}, reduced_motion="reduce")
        page.set_content(f'<body style="margin:0;background:{THEMES["light"]["bg"]};display:grid;place-items:center;height:640px">'
                         f'<div style="width:1060px">{(OUT / "hero-light.svg").read_text()}</div>')
        page.screenshot(path=str(OUT / "social-preview.png"))
        page = b.new_page(viewport={"width": 830, "height": 543}, device_scale_factor=2)
        for screen in sorted(OUT.glob("screen-*-*.png")):
            name, mode = screen.stem[len("screen-"):].rsplit("-", 1)
            w, h = (300, 713) if name == "phone" else (766, 543)
            page.set_viewport_size({"width": 830, "height": h})
            t = THEMES[mode]
            url = "data:image/png;base64," + b64encode(screen.read_bytes()).decode()
            page.set_content(
                f'<body style="margin:0;background:transparent"><div style="box-sizing:border-box;height:{h}px;padding:32px;'
                f'border-radius:23px;background:linear-gradient({t["bg"]},{t["bg2"]})"><img src="{url}" style="display:block;margin:auto;width:{w}px;'
                f'border-radius:13px;outline:1px solid {t["line"]};box-shadow:0 18px 40px -8px {t["shadow"]}{"99" if mode == "dark" else "3d"}"></div>')
            page.wait_for_function("document.images[0].complete")
            shot = Image.open(BytesIO(page.screenshot(omit_background=True)))
            shot.save(OUT / f"shot-{name}-{mode}.webp", quality=90, method=6)
        b.close()


if __name__ == "__main__":
    for mode in THEMES:
        hero(mode), hero_phone(mode), architecture(mode), architecture_phone(mode)
        for phone in (False, True):
            flow(mode, phone), results(mode, phone)
    low = {k: v for k, v in CONTRAST.items() if v < 4.5}
    assert not low, low
    (OUT / "contrast.json").write_text(json.dumps({
        "what": "WCAG contrast of each text colour on the surface behind it; the build fails under 4.5",
        "source": "docs/assets/build_assets.py", "ratios": dict(sorted(CONTRAST.items()))}, indent=1) + "\n")
    if "--browser" in sys.argv:
        browser_pictures()
    print("lowest contrast", min(CONTRAST.values()))
