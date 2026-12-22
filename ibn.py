#!/usr/bin/env python3
"""Turn a plain-English network request into SR OS config for a person to review.

    python ibn.py "Create an Epipe PLINE-A with service-id 702 between PE1 and PE2"
    python ibn.py --replay 17      # saved model reply: no model, no router

Nothing is ever committed. If the lab is running, each router checks the config
with `validate` and then discards it.
"""
import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

import core.config  # noqa: E402,F401  loads .env before anything reads it
from core import agent_pipeline  # noqa: E402
from core.yang_tools import Refused  # noqa: E402
from core.yang_verify import verify_commands_for_paths  # noqa: E402
from models.base import IntentExtraction  # noqa: E402

REPLIES = ROOT / "examples" / "replies.json"


def target_devices(intent):
    """Routers named in the request; ValueError if none, or one not in the lab."""
    lab = [d.upper() for d in agent_pipeline._load_topology().devices() if d.startswith("pe")]
    if re.search(r"\b(all|every)\s+(routers?|devices?|PEs?)\b", intent, re.I):
        return lab
    # The lookarounds skip names such as "pe1-prod" and "to_pe2".
    named = list(dict.fromkeys(d.upper() for d in re.findall(r"(?<![\w-])PE\d+(?![\w-])", intent, re.I)))
    unknown = [d for d in named if d not in lab]
    if unknown or not named:
        raise ValueError(f"name at least one router from {', '.join(lab)}"
                         + (f"; not in the lab: {', '.join(unknown)}" if unknown else ""))
    return named


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("intent", nargs="?", help="the request, naming PE1 and/or PE2")
    ap.add_argument("--replay", type=int, metavar="N", help="use saved request and model reply N (1-26)")
    args = ap.parse_args(argv)
    if (args.intent is None) == (args.replay is None):
        ap.error("give a request or --replay N")

    intent = args.intent
    if args.replay is not None:
        saved = json.loads(REPLIES.read_text())
        if not 1 <= args.replay <= len(saved["cases"]):
            ap.error(f"--replay takes 1 to {len(saved['cases'])}")
        case = saved["cases"][args.replay - 1]
        intent = case["intent"]
        agent_pipeline._extract_once = lambda _prompt: IntentExtraction(**case["reply"])
        print(f"Saved reply from {saved['model']}, {saved['date'][:10]}\n")

    try:
        devices = target_devices(intent)
        response = agent_pipeline.run_agent_pipeline(intent, devices)
    except Refused as e:
        print(f"Request   {intent}\nRefused   {e}\n\nNo config was produced.")
        return 1
    except (ValueError, RuntimeError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    _, _, status, _, per_device = agent_pipeline.render_response(response, requested_devices=devices)
    values = {k: v for k, v in response.intent.params.items()
              if not k.startswith("_") and not (k in agent_pipeline.NAME_ALIASES and v == response.intent.service_name)}
    print(f"Request   {intent}")
    print(f"Read as   {response.intent.service_type.value} \"{response.intent.service_name}\"  "
          + "  ".join(f"{k}={v}" for k, v in values.items()))
    for note in response.notes:
        print(f"Note      {note}")
    for device, entry in per_device.items():
        print(f"\n{device}  ({entry['validation_status']})")
        print(entry["config"] or "(no config)")
        for line in entry["log"][1:]:
            print(f"  # {line}")

    print("\nAfter you apply it, confirm with:")
    for command in verify_commands_for_paths(next(iter(per_device.values())).get("paths", []))[1:-1]:
        print(f"  {command}")
    print("\nNothing was committed.")
    return 1 if status in ("failed", "partially_validated") else 0


if __name__ == "__main__":
    sys.exit(main())
