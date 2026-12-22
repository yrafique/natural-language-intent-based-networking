"""Compare the request with the generated config. Anything lost means no config."""
import ipaddress
import re

# These change what a request means, and the mappers cannot express any of them.
_NEVER = r"remove|delete|undo|except|excluding|unless|without|not|don't|other than|instead"

# If the request uses the word, the config has to match the pattern.
_NEEDS = {
    r"tcp": r"protocol (tcp|6)\b",
    r"udp": r"protocol (udp|17)\b",
    r"icmp": r"protocol (icmp|1)\b",
    r"igmp": r"protocol (igmp|2)\b",
    r"gre": r"protocol (gre|47)\b",
    r"passive": r"passive true",
    r"neighbou?rs?": r"bgp neighbor ",
    r"route[- ]targets?|vrf[- ]target|rt": r"vrf-target",
    r"disabled?|shut ?down": r"admin-state disable",
}
# A labelled value has to sit under its own label: the 702 in "sap 1/1/c1/1:702" is not a service-id.
_LABELLED = {
    r"service[- ]id": "service-id",
    r"route[- ]distinguisher|rd": "route-distinguisher",
    r"route[- ]target|vrf[- ]target|rt": "community target:",
    r"customer(?:[- ]id)?": "customer",
    r"next[- ]hop": "next-hop",
    r"entry(?:[- ]id)?": "entry",
    r"queue(?:[- ]id)?": "queue",
    r"rate": "pir",
}
# Options no mapper supports.
_UNSUPPORTED = (
    r"latency|delay|(?:min-)?bandwidth|metric|cost|priority|preference|pce(?:-initiated)?|cspf|explicit path"
    r"|mtu|log|logging|established|fragments?|dscp|icmp[- ]type|range|esp|ah|sctp|cir|[kmg]bps|bfd"
    r"|authentication|password|hello|timers?|import|bidirectional|egress|ospfv3|stub|nssa"
)
_SERVICES = {
    "system": r"hostname",
    "bgp": r"[ie]?bgp",
    "ospf": r"ospf(?:v[23])?",
    "isis": r"is-?is",
    "vprn": r"vprn|l3vpn|vrf",
    "epipe": r"epipe",
    "vpls": r"vpls|e-lan",
    "srte": r"sr-?te|segment[- ]routing",
    "static_route": r"static[- ]routes?",
    "qos": r"qos",
    "ip_filter": r"ip[- ]filter|filter|acl",
    "mpls": r"mpls",
    "ldp": r"ldp",
}
# Words with a digit in them that are not values.
_NOT_VALUES = r"PE\d+|l[23]-?vpn|ipv4|layer-?[23]|l[12]|level-?[12](?:-2)?|ospfv2|dot1q"


def _has(word, text):
    return re.search(rf"(?<![\w-])(?:{word})(?![\w-])", text, re.I)


def contains(value, text):
    """Whether value stands on its own in text, so 70 is not found in 700."""
    return bool(re.search(rf"(?<![\w.]){re.escape(str(value))}(?![\w])(?!\.\w)", text, re.I))


def lost(request, service, name, config):
    """What the request asks for that the config does not contain."""
    text = re.sub(rf"(?<![\w-]){re.escape(name)}(?![\w-])", " ", request, flags=re.I) if name else request
    problems = [f"'{m.group(0)}' is not supported" for m in
                re.finditer(rf"(?<![\w-])(?:{_NEVER}|{_UNSUPPORTED})(?![\w-])", text, re.I)]
    problems += [f"'{_has(word, text).group(0)}' did not reach the config" for word, pattern in _NEEDS.items()
                 if _has(word, text) and not re.search(pattern, config)]
    # An SR-TE tunnel is configured under MPLS, so naming both is one request.
    problems += [f"it also asks for {_has(word, text).group(0)}: one service at a time"
                 for other, word in _SERVICES.items()
                 if other != service and _has(word, text) and (service, other) != ("srte", "mpls")]
    if service == "ip_filter":
        problems += _filter_problems(text, config)
    for label, setting in _LABELLED.items():
        for value in re.findall(rf"(?<![\w-])(?:{label})[ :=]+(?:target:)?(\d[\w.:/]*)", text, re.I):
            value = value.rstrip(".:/")
            if not re.search(rf'\b{setting}[ "]*{re.escape(value)}(?![\w.:/])', config):
                problems.append(f"{setting.split(' ')[0]} {value} did not reach the config")
    # Numbers the code filled in must not stand in for numbers the request gave.
    for label in ("router-id", "policy-id", "customer", "entry", "ospf", "isis"):
        if not re.search(rf"{label.replace('-', '[- ]')}(?:[- ]id)? \W?\d", request, re.I):
            config = re.sub(rf'\b{label} "?[\d.]+"?', label, config)
    for token in re.findall(r"[\w.:/-]*\d[\w.:/-]*", request):
        token = token.strip(".:-/")
        if re.fullmatch(_NOT_VALUES, token, re.I) or contains(token, config):
            continue
        if service == "ospf" and token.isdigit() and contains(ipaddress.IPv4Address(int(token) % 2**32), config):
            continue
        # An interface address is written as two settings: address and prefix length.
        if service == "interface" and all(contains(part, config) for part in token.split("/")):
            continue
        problems.append(f"{token} did not reach the config")
    return list(dict.fromkeys(problems))


_DROP = "drop|deny|block|reject|discard"
_ACCEPT = "accept|allow|permit|forward"
# A filter that means less than the request is dangerous, so any other word stops it.
_FILTER_WORDS = set("""
a an the create add make build set configure apply install new please ip ipv4 filter ip-filter acl id number
with entry rule using that and of on for in to from is as router routers all any other everything else only
traffic packets default default-action action drop deny block reject discard accept allow permit forward
source src destination dest dst address prefix network port ports protocol tcp udp icmp igmp gre
source-prefix src-prefix dest-prefix destination-prefix dst-prefix source-address dest-address destination-address
source-port src-port dest-port destination-port dst-port source-ip dest-ip destination-ip
""".split())


def _filter_problems(text, config):
    """The entry must do what was asked, in the direction that was asked."""
    problems = [f"'{w}' is not understood in a filter" for w in re.findall(r"[a-z][\w'-]*", text, re.I)
                if w.lower() not in _FILTER_WORDS and not _has(f"{_NEVER}|{_UNSUPPORTED}", w) and not re.fullmatch(r"PE\d+", w, re.I)]

    # Split off "drop everything else", so each action is checked in its own place.
    rest = re.search(rf"\b({_DROP}|{_ACCEPT}) (?:everything else|(?:all|any) other(?: traffic| packets)?)"
                     rf"|\bdefault(?:-action| action)?(?: is| to)? ({_DROP}|{_ACCEPT})\b", text, re.I)
    main = text.replace(rest.group(0), " ") if rest else text
    entry = re.search(r'entry "\d+" action (\w+)', config)
    default = re.search(r"default-action (\w+)", config)
    asked = {action for action, words in (("drop", _DROP), ("accept", _ACCEPT)) if _has(words, main)}
    if len(asked) > 1:
        problems.append("it asks for two actions: one per request")
    elif asked and asked != {(entry or default).group(1)}:
        problems.append("the action is not the one asked for")
    if rest:
        wanted = "drop" if re.fullmatch(_DROP, rest.group(1) or rest.group(2), re.I) else "accept"
        if default.group(1) != wanted:
            problems.append("the default action is not the one asked for")
    problems += [f"say whether port {n} is the source or destination port" for n in
                 re.findall(r"(?<!source.)(?<!src.)(?<!destination.)(?<!dest.)(?<!dst.)\bports?[ :=]+(\d+)", text, re.I)]
    for word, side in ((r"source|src|from", "src"), (r"dest|destination|dst|to", "dst")):
        for prefix, leaf in ((r"[- ](?:prefix|address|ip|network)", "ip"), (r"[- ]port", "port")):
            m = re.search(rf"\b(?:{word}){prefix}?s?[ :=]+([\d./]+\d)" if leaf == "ip"
                          else rf"\b(?:{word}){prefix}s?[ :=]+(\d+)", text, re.I)
            if m and (leaf == "port" or "." in m.group(1)) \
                    and not re.search(rf"{side}-{leaf} \w+ {re.escape(m.group(1))}(?![\w.])", config):
                problems.append(f"{side}-{leaf} {m.group(1)} did not reach the config")
    return problems


def added(request, ops):
    """Settings in the config whose value the request never gave."""
    routine = {"enable", "True", "Base", "unicast", "empty", "p2p-sr-te"}
    out = []
    for op in ops:
        pairs = re.findall(r"\[([\w-]+)=([^\]]+)\]", op.path)
        for key, value in (op.value or {}).items():
            values = value if isinstance(value, list) else value if isinstance(value, dict) else [value]
            pairs += [(key.split(":")[-1], str(v)) for v in values if v is not None]
        for key, value in pairs:
            if key == "default-action":
                given = _has("default(?:-action)?|everything else|all other", request)
            elif key in ("address", "prefix-length", "level-capability", "community"):
                # Written differently in the request: 10.0.0.1/24, level-2, 65000:1.
                given = contains(value.replace("target:", ""), request)
            else:
                given = re.search(rf"(?<![\w./:-]){re.escape(value)}(?![\w/:-])(?!\.\w)", request, re.I)
            if value not in routine and not key.endswith("-instance") and not given:
                out.append(f"{key} {value}" + (" for all other traffic" if key == "default-action" else ""))
    return list(dict.fromkeys(out))
