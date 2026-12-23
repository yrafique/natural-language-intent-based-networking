"""The browser view, using saved model replies. No model and no router."""
import html
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import web
from core import agent_pipeline
from models.base import IntentExtraction

CASES = list(enumerate(web.CASES, 1))


@pytest.fixture
def client(monkeypatch):
    def no_router(*_args):
        raise AssertionError("the web page contacted a router")

    monkeypatch.setattr("core.router_ssh.ssh_to_router", no_router)
    monkeypatch.setitem(web.app.config, "LIVE", False)
    return web.app.test_client()


def page_text(response):
    return html.unescape(re.sub(r"<[^>]+>", "", response.get_data(as_text=True)))


def page_configs(response):
    blocks = re.findall(r'<pre id="config-(\w+)"[^>]*>(.*?)</pre>', response.get_data(as_text=True), re.S)
    return {name: html.unescape(re.sub(r"<[^>]+>", "", body)).strip().splitlines() for name, body in blocks}


@pytest.mark.parametrize("path", ["/", "/pipeline", "/topology", "/yang", "/yang?service=bgp", "/icon.svg",
                                  "/static/style.css", "/static/app.js"])
def test_pages_open(client, path):
    response = client.get(path)
    assert response.status_code == 200
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]


@pytest.mark.parametrize("path", ["/?example=0", "/?example=99", "/?example=x", "/pipeline?example=99", "/yang?service=../x"])
def test_unknown_items_are_404(client, path):
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("n, case", CASES)
def test_page_shows_the_saved_result(client, n, case):
    response = client.get(f"/?example={n}")
    text = page_text(response)
    assert "Recorded reply" in text
    if case["result"] == "refused":
        assert page_configs(response) == {}
        assert "/configure" not in text
        for reason in case["reason"].split("; "):
            assert reason in text
    else:
        assert page_configs(response) == case["config"]
    assert client.get(f"/pipeline?example={n}").status_code == 200


@pytest.mark.parametrize("n, case", [c for c in CASES if c[1]["result"] == "config"])
def test_every_filled_in_value_is_marked(n, case):
    for router in web.replay(n)["routers"]:
        marked = {text.strip('"') for line in router["lines"] for text, mark in line if mark == "filled"}
        assert marked == {f.replace(" for all other traffic", "").split(" ", 1)[1] for f in router["filled"]}


def test_typed_request_uses_its_recorded_reply(client):
    response = client.post("/", data={"intent": web.CASES[15]["intent"]})
    assert page_configs(response) == web.CASES[15]["config"]


def test_gates_say_where_a_request_stopped():
    states = {g["title"]: g["state"] for g in web.replay(14)["gates"]}
    assert states == {"Reply format": "pass", "Mapper": "pass", "Structure": "pass", "Request check": "fail",
                      "Foreign syntax": "none", "YANG digest": "none", "Lab router": "none"}
    assert {g["title"]: g["state"] for g in web.replay(13)["gates"]}["Mapper"] == "fail"
    assert web.replay(16)["gates"][-1]["state"] == "skip"  # never claims a router checked it


@pytest.mark.parametrize("intent, code, message", [
    ("", 400, "Write a request first"),
    ("x" * 501, 400, "Keep the request under 500"),
    ("Create an Epipe NEW with service-id 9 on PE1", 400, "no recorded reply"),
])
def test_bad_input(client, intent, code, message):
    response = client.post("/", data={"intent": intent})
    assert response.status_code == code
    assert message in page_text(response)


def test_oversized_and_foreign_requests_are_rejected(client):
    assert client.post("/", data={"intent": "x" * 9000}).status_code == 413
    assert client.post("/", data={"intent": "x"}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 400


BAD = "<script>alert(1)</script>"


def test_request_text_is_escaped(client):
    body = client.post("/", data={"intent": BAD}).get_data(as_text=True)
    assert BAD not in body
    assert html.escape(BAD) in body


def test_model_text_is_escaped(client, monkeypatch):
    monkeypatch.setitem(web.app.config, "LIVE", True)
    reply = IntentExtraction(service_type="vpls", service_name=BAD, params={"service_id": 7}, notes=[BAD])
    monkeypatch.setattr(agent_pipeline, "_extract_once", lambda _prompt: reply)
    response = client.post("/", data={"intent": f"Create a VPLS {BAD} with service-id 7 on PE1"})
    assert response.status_code == 200
    assert "Live reply from" in page_text(response)
    assert BAD not in response.get_data(as_text=True)


@pytest.mark.parametrize("problem", [ValueError("no server"), TimeoutError("timed out")])
def test_model_that_cannot_be_reached(client, monkeypatch, problem):
    def down(_prompt):
        raise problem

    monkeypatch.setitem(web.app.config, "LIVE", True)
    monkeypatch.setattr(agent_pipeline, "_extract_once", down)
    response = client.post("/", data={"intent": "Rename PE1 hostname to a1."})
    assert response.status_code == 502
    assert "did not give a usable reply" in page_text(response)


def test_the_pipeline_is_put_back_after_a_run():
    before = [getattr(agent_pipeline, name) for name in (*web._STEPS, "_extract_once", "_validate_on_router")]
    web.replay(16)
    web.replay(14)
    assert before == [getattr(agent_pipeline, name) for name in (*web._STEPS, "_extract_once", "_validate_on_router")]


def test_topology_matches_the_lab_file():
    lab = web.lab()
    assert [n["name"] for n in lab["nodes"]] == ["client1", "pe1", "pe2", "client2"]
    assert [str(link["network"]) for link in lab["links"]] == ["192.168.100.0/24", "10.12.0.0/30", "192.168.200.0/24"]
    assert len(lab["rows"]) == 6
