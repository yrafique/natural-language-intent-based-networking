"""The command line, using saved model replies. No model and no router."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ibn
from core import agent_pipeline
from models.base import GnmiSetOp

SAVED = json.loads(ibn.REPLIES.read_text())


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr("core.router_ssh.ROUTER_PASS", "")
    monkeypatch.setattr(agent_pipeline, "_extract_once", agent_pipeline._extract_once)  # restored after --replay


@pytest.mark.parametrize("intent, expected", [
    ("rename pe1 to edge", ["PE1"]),
    ("between PE2 and PE1", ["PE2", "PE1"]),
    ("on all routers", ["PE1", "PE2"]),
    ("Set hostname pe1-prod on PE2", ["PE2"]),
])
def test_target_devices(intent, expected):
    assert ibn.target_devices(intent) == expected


@pytest.mark.parametrize("intent", ["create a VPRN", "create a VPRN on PE1 and PE9"])
def test_target_devices_refuses(intent):
    with pytest.raises(ValueError):
        ibn.target_devices(intent)


@pytest.mark.parametrize("n", range(1, len(SAVED["cases"]) + 1))
def test_replay_gives_the_saved_result(n, capsys):
    case = SAVED["cases"][n - 1]
    code = ibn.main(["--replay", str(n)])
    out = capsys.readouterr().out
    if case["result"] == "refused":
        assert code == 1
        assert case["reason"] in out
        assert "/configure" not in out
        return
    for lines in case["config"].values():
        assert "\n".join(lines) in out
    assert "Nothing was committed." in out


def test_line_break_in_a_value_stays_on_one_line():
    op = GnmiSetOp(device="PE1", path="/configure/system", value={"nokia-conf:name": "x\ncommit"})
    assert agent_pipeline._ops_to_mdcli([op]) == '/configure system name "x commit"'
