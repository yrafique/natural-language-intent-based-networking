#!/usr/bin/env python3
"""Browser view of the same pipeline as ibn.py, on this computer only.

    python web.py            # recorded model replies: no model, no router
    python web.py --live     # typed requests go to the model set in .env

These pages never contact a router. The router check stays on the command line.
"""
import argparse
import ipaddress
import json
import re
import threading

import yaml
from flask import Flask, abort, render_template, request, send_from_directory

import ibn
from core import agent_pipeline, facet_loader
from core.agent_validators import _CHECKS, ModelRetry
from core.request_check import added, contains
from core.yang_tools import Refused
from core.yang_verify import verify_commands_for_paths
from models.base import IntentExtraction, ServiceType

SAVED = json.loads(ibn.REPLIES.read_text())
CASES = SAVED["cases"]
LAB_FILE = ibn.ROOT / "containerlab" / "topo-2node.clab.yml"
MAX_INTENT = 500

GROUPS = {"underlay": "Underlay", "tunnels": "Tunnels", "l2": "Layer 2 services",
          "l3": "Layer 3 services", "acl": "Filters", "qos": "QoS"}
LABELS = {
    "system-hostname": "Hostname", "ospf-area-0": "OSPF area 0", "ospf-passive-iface": "OSPF passive",
    "isis-level2": "IS-IS level 2", "bgp-ibgp-group": "iBGP group", "bgp-ebgp-neighbor": "eBGP neighbor",
    "static-route": "Static route IPv4", "static-route-v6": "Static route IPv6",
    "mpls-interfaces": "MPLS interfaces", "ldp-interfaces": "LDP interface", "mpls-ldp-combined": "MPLS and LDP",
    "srte-pcc-init": "SR-TE by PCC", "srte-pce-init": "SR-TE by PCE", "srte-bw-opt": "SR-TE bandwidth",
    "srte-latency-opt": "SR-TE latency", "epipe-pseudowire": "Epipe with SAP", "epipe-second": "Second Epipe",
    "vpls-bcast-domain": "VPLS domain", "vprn-l3vpn-basic": "L3VPN", "vprn-with-rt": "L3VPN with route target",
    "ip-filter-drop": "Drop by prefix", "ip-filter-permit": "Allow by prefix", "ip-filter-tcp-port": "Drop SSH",
    "ip-filter-icmp": "Allow ICMP", "qos-sap-ingress-gold": "Gold policy", "qos-sap-ingress-silver": "Silver policy",
}
EXAMPLES = [{"n": n, "label": LABELS.get(c["name"], c["name"]), "group": GROUPS.get(c["group"], c["group"]),
             "refused": c["result"] == "refused"} for n, c in enumerate(CASES, 1)]

# Part of a refusal -> (heading, what it means).
REFUSALS = (
    ("on each router", "Different on each router",
     "One set of values goes to every router named, so this value would be wrong on one of them."),
    ("one service at a time", "More than one service", "Send a separate request for each service."),
    ("not supported", "Not supported", "No mapper can write this, so the config would leave it out."),
    ("did not reach the config", "Lost on the way", "You asked for it, and the config would not contain it."),
)

app = Flask(__name__)
app.config.update(MAX_CONTENT_LENGTH=8 * 1024, TRUSTED_HOSTS=["127.0.0.1", "localhost"], LIVE=False)

# shortcut: one run at a time, because the pipeline's steps are swapped while it runs. Fine for one person.
_RUN = threading.Lock()
_STEPS = ("_dispatch", "validate_intent_response", "_check_against_request")


def run(intent, extract):
    """Run the real pipeline and note how each step ended."""
    devices = ibn.target_devices(intent)
    seen, prompts, replies = {}, [], []

    def reply_to(prompt):
        seen.clear()
        prompts.append(prompt)
        replies.append(extract(prompt))
        return replies[-1]

    def watch(name, step):
        def call(*args):
            try:
                out = step(*args)
            except (ModelRetry, Refused) as e:
                seen[name] = {"error": str(e)}
                raise
            seen[name] = {"out": out}
            return out
        return call

    response, refusal, per_device = None, None, {}
    with _RUN:
        real = {name: getattr(agent_pipeline, name) for name in (*_STEPS, "_extract_once", "_validate_on_router")}
        try:
            for name in _STEPS:
                setattr(agent_pipeline, name, watch(name, real[name]))
            agent_pipeline._extract_once = reply_to
            agent_pipeline._validate_on_router = lambda device, ops: ("unvalidated", [])
            response = agent_pipeline.run_agent_pipeline(intent, devices)
            per_device = agent_pipeline.render_response(response, requested_devices=devices)[4]
        except Refused as e:
            refusal = str(e)
        finally:
            for name, step in real.items():
                setattr(agent_pipeline, name, step)

    reply = replies[-1].model_dump(mode="json")
    routers = []
    for dp in response.per_device if response else []:
        text = per_device[dp.device]["config"]
        filled = added(intent, dp.ops)
        routers.append({"name": dp.device, "text": text, "filled": filled,
                        "lines": [mark_config(line, intent, filled) for line in text.splitlines()]})
    mapped = seen.get("_dispatch", {}).get("out")
    return {
        "intent": intent, "devices": devices, "reply": reply, "prompt": prompts[-1], "attempts": len(replies),
        "refusal": explain(refusal) if refusal else None, "routers": routers,
        "marked": mark_request(intent, reply, "\n".join(r["text"] for r in routers), refusal or ""),
        "paths": {dp.device: [op.path for op in dp.ops] for dp in mapped.per_device} if mapped else {},
        "gates": gates(seen, reply, per_device),
        "notes": [n for n in response.notes if "not in the request, so check" not in n] if response else [],
        "verify": verify_commands_for_paths(next(iter(per_device.values()))["paths"])[1:-1] if per_device else [],
    }


def gates(seen, reply, per_device):
    """Each check, how it ended, and why."""
    values = len(reply["params"])
    rows = [("Reply format", "models/base.py", "pass",
             f"A valid IntentExtraction: {reply['service_type']} with {values} value{'' if values == 1 else 's'}.")]
    for name, title, where, passed in (
        ("_dispatch", "Mapper", "core/yang_tools.py", "The values map to SR OS config paths."),
        ("validate_intent_response", "Structure", "core/agent_validators.py",
         f"All {len(_CHECKS)} passed, from value ranges to matching routers."),
        ("_check_against_request", "Request check", "core/request_check.py",
         "Every number and address you gave is in the config."),
    ):
        step = seen.get(name)
        rows.append((title, where, "none", "Not reached.") if step is None
                    else (title, where, "fail", step["error"]) if "error" in step
                    else (title, where, "pass", passed))
    logs = [line for entry in per_device.values() for line in entry["log"]]
    foreign = [line for line in logs if "anti-pattern" in line]
    digest = [line for line in logs if "yang-validate" in line]
    if not per_device:
        rows += [(title, where, "none", "Not reached.") for title, where in
                 (("Foreign syntax", "core/cli_lint.py"), ("YANG digest", "core/yangson_validator.py"),
                  ("Lab router", "core/router_ssh.py"))]
    else:
        rows.append(("Foreign syntax", "core/cli_lint.py", "warn" if foreign else "pass",
                     "; ".join(foreign) or "No syntax from other router systems."))
        missing = any("no facet" in line for line in digest)
        rows.append(("YANG digest", "core/yangson_validator.py", "skip" if missing else "warn" if digest else "pass",
                     f"Not checked: there is no digest for {reply['service_type']}." if missing else "; ".join(digest)
                     or "Types and required settings agree. Settings the digest does not list are not checked."))
        rows.append(("Lab router", "core/router_ssh.py", "skip",
                     "Not run. This page never contacts a router."))
    return [dict(zip(("title", "where", "state", "reason"), row)) for row in rows]


def explain(refusal):
    """Group the pipeline's reasons under what they mean."""
    groups = {}
    for reason in refusal.split("; "):
        title, meaning = next((r[1:] for r in REFUSALS if r[0] in reason), ("Refused", ""))
        groups.setdefault(title, {"title": title, "meaning": meaning, "reasons": []})["reasons"].append(reason)
    return list(groups.values())


def mark_config(line, intent, filled):
    """Split a config line into (text, mark): 'said' is in the request, 'filled' came from the code."""
    pairs = {f.replace(" for all other traffic", "") for f in filled}
    values = {p.split(" ", 1)[1] for p in pairs}
    out, previous = [], ""
    for token in re.findall(r'"[^"]*"|\s+|[^\s"]+', line):
        value, quoted = token.strip('"[]'), token.startswith('"')
        mark = ""
        if value.strip():
            if f"{previous} {value}" in pairs or (quoted and value in values):
                mark = "filled"
            elif (quoted or re.search(r"\d", value)) and contains(value, intent):
                mark = "said"
            previous = value
        out.append((token, mark))
    return out


def mark_request(intent, reply, config, refusal):
    """Split the request into (text, mark): 'said' reached the config, 'lost' stopped it."""
    lost = {(a or b or c).lower() for a, b, c in re.findall(
        r"(?:^|; )(?:'([^']+)'|it also asks for ([^:;]+)|(?:[a-z-]+ )?(\S+) did not reach)", refusal)}
    values = {str(v).lower() for v in agent_pipeline._flat([reply["service_name"], reply["params"]])}
    out = []
    for token in re.findall(r"\s+|\S+", intent):
        word = token.strip('.,;:"()')
        mark = ""
        if word.lower() in lost:
            mark = "lost"
        elif word and not re.fullmatch(r"PE\d+", word, re.I) and contains(word, config) \
                and (re.search(r"\d", word) or word.lower() in values):
            mark = "said"
        before, _, after = token.partition(word) if word else (token, "", "")
        out += [(text, m) for text, m in ((before, ""), (word, mark), (after, "")) if text]
    return out


def replay(n):
    """Saved request n through the pipeline, with the model's saved reply."""
    if not 1 <= n <= len(CASES):
        abort(404)
    case = CASES[n - 1]
    result = run(case["intent"], lambda _prompt: IntentExtraction(**case["reply"]))
    return {**result, "example": n, "source": f"Recorded reply from {SAVED['model']}, {SAVED['date'][:10]}"}


def example_number(default=None):
    value = request.args.get("example", default)
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        abort(404)


app.jinja_env.filters["json_pretty"] = lambda value: json.dumps(value, indent=2, ensure_ascii=False)


@app.context_processor
def shared():
    return {"live": app.config["LIVE"], "model": agent_pipeline._resolve_model_name(), "saved": SAVED,
            "examples": EXAMPLES, "max_intent": MAX_INTENT}


@app.after_request
def headers(response):
    response.headers["Content-Security-Policy"] = \
        "default-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.get("/")
def intent_page():
    n = example_number()
    return render_template("intent.html", page="intent", result=replay(n) if n is not None else None)


@app.post("/")
def intent_submit():
    if request.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
        abort(403)  # another site must not use the local model
    text = " ".join(request.form.get("intent", "").split())
    result, error, code = None, None, 400
    saved = next((n for n, c in enumerate(CASES, 1) if c["intent"].lower() == text.lower()), None)
    if not text:
        error = "Write a request first, or choose an example."
    elif len(text) > MAX_INTENT:
        error = f"Keep the request under {MAX_INTENT} characters. This one has {len(text)}."
    elif not app.config["LIVE"] and saved is None:
        error = ("There is no recorded reply for this request. Choose an example, "
                 "or run python web.py --live with your own model.")
    else:
        try:
            if app.config["LIVE"]:
                result = run(text, agent_pipeline._extract_once)
                result["source"] = f"Live reply from {agent_pipeline._resolve_model_name()}"
            else:
                result = replay(saved)
            code = 200
        except ValueError as e:
            error = str(e)[:1].upper() + str(e)[1:] + "."
        except (RuntimeError, OSError) as e:  # OSError: the model server timed out or hung up
            error, code = f"The model did not give a usable reply. {e}", 502
    return render_template("intent.html", page="intent", result=result, error=error, text=text[:MAX_INTENT]), code


@app.get("/pipeline")
def pipeline_page():
    result = replay(example_number(16))
    service = agent_pipeline._preclassify_service_type(result["intent"])
    return render_template("pipeline.html", page="pipeline", result=result, service=service,
                           digest=facet_loader.load_facet("nokia", service) if service else None,
                           checks=[c.__name__[len("check_"):].replace("_", " ") for c in _CHECKS])


@app.get("/topology")
def topology_page():
    return render_template("topology.html", page="topology", **lab())


def lab():
    """The lab as its files describe it. Nothing here asks a router."""
    spec = yaml.safe_load(LAB_FILE.read_text())
    nodes, tm = spec["topology"]["nodes"], agent_pipeline._load_topology()
    routers = [d for d in tm.devices() if d.startswith("pe")]
    rows, addresses, systems = [], {}, {}
    for router in routers:
        text = (LAB_FILE.parent / nodes[router]["startup-config"]).read_text()
        systems[router] = re.search(r"autonomous-system (\d+)", text).group(1)
        for name, body, address, length in re.findall(
                r'interface "([^"]+)" \{(.*?)address (\S+)\s+prefix-length (\d+)', text, re.S):
            port = re.search(r"port (\S+)", body)
            info = tm.adjacency.get((router, port.group(1)), {}) if port else {}
            address = f"{address}/{length}"
            addresses[router, port.group(1) if port else name] = address
            rows.append({"router": router.upper(), "name": name, "port": port.group(1) if port else "",
                         "role": info.get("role", "loopback"), "address": address,
                         "neighbor": info.get("neighbor", "")})
    for name, node in nodes.items():
        for address, port in re.findall(r"ip address add (\S+) dev (\S+)", " ".join(node.get("exec", []))):
            addresses[name, port] = address

    def client(router):
        return next(i["neighbor"] for (d, _), i in tm.adjacency.items() if d == router and i["role"] == "access")

    chain = [client(routers[0]), *routers, client(routers[-1])]
    links = []
    for a, b in zip(chain, chain[1:]):
        ports = tm.port_between(a, b), tm.port_between(b, a)
        ends = addresses[a, ports[0]], addresses[b, ports[1]]
        links.append({"ports": ports, "ends": ends, "network": ipaddress.ip_interface(ends[0]).network,
                      "role": "backbone" if a in routers and b in routers else "access"})
    return {
        "lab_name": spec["name"], "links": links, "rows": rows,
        "nodes": [{"name": n, "router": n in routers, "kind": nodes[n]["kind"], "mgmt": nodes[n]["mgmt-ipv4"],
                   "system": addresses.get((n, "system")), "asn": systems.get(n)} for n in chain],
        "context": agent_pipeline._build_device_context([r.upper() for r in routers]),
    }


@app.get("/yang")
def yang_page():
    services = [name for _, name in facet_loader.list_facets()]
    service = request.args.get("service", "vprn")
    if service not in services:
        abort(404)
    return render_template("yang.html", page="yang", services=services, service=service,
                           without=[s.value for s in ServiceType if s.value not in services],
                           facet=facet_loader.load_facet("nokia", service),
                           prompt=facet_loader.facet_prompt_block("nokia", service))


@app.get("/icon.svg")
def icon():
    return send_from_directory(ibn.ROOT / "docs" / "assets", "icon.svg")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true", help="send typed requests to the model set in .env")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    app.config["LIVE"] = args.live
    app.run(host="127.0.0.1", port=args.port, debug=False)


if __name__ == "__main__":
    main()
