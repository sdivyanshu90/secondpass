"""Opt-in integration checks using real framework processes and the local HTTP API."""

import json
import os
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
FRAMEWORK_PYTHON = os.getenv("SECONDPASS_FRAMEWORK_PYTHON")
pytestmark = pytest.mark.skipif(
    not FRAMEWORK_PYTHON,
    reason="Set SECONDPASS_FRAMEWORK_PYTHON to an interpreter with examples/frameworks/requirements.txt",
)

# Fail the subprocess even if a framework catches errors from its telemetry exporter.
NETWORK_GUARD = """\
import os
import sys
from urllib.parse import urlsplit

endpoint = urlsplit(os.environ["SECONDPASS_URL"])

def only_secondpass(event, args):
    if event == "socket.getaddrinfo":
        address = args[:2]
    elif event == "socket.connect":
        address = args[1]
    else:
        return
    if address != (endpoint.hostname, endpoint.port):
        sys.stderr.write(f"Unexpected {event} for {address!r}\\n")
        os._exit(86)
    if event == "socket.connect":
        with open(os.environ["TEST_CONNECTION_LOG"], "a", encoding="utf8") as log:
            print(address[0], file=log)

sys.addaudithook(only_secondpass)
"""


@pytest.mark.parametrize(
    "module,agent,version",
    [
        ("langgraph_agent", "langgraph-shipment", "langgraph/1.2.24"),
        ("openai_agents", "agents-sdk-shipment", "openai-agents/0.26.0"),
    ],
)
@pytest.mark.parametrize("order", ["SP-100", "SP-404"])
def test_framework_run_reaches_local_project(service, tmp_path, module, agent, version, order):
    (tmp_path / "sitecustomize.py").write_text(NETWORK_GUARD, encoding="utf8")
    connections = tmp_path / "connections.txt"
    command = [FRAMEWORK_PYTHON, "-m", f"examples.frameworks.{module}", "--order", order]
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(tmp_path),
        "TEST_CONNECTION_LOG": str(connections),
        "SECONDPASS_URL": service.url,
        "SECONDPASS_INGEST_KEY": service.keys["ingest"],
        "LANGSMITH_TRACING": "true",
        "LANGSMITH_API_KEY": "example-only",
        "OPENAI_API_KEY": "example-only",
    }
    completed = subprocess.run(
        command, cwd=ROOT, env=env, capture_output=True, text=True, timeout=30
    )
    assert completed.returncode == 0, completed.stderr
    assert connections.read_text().splitlines() == ["127.0.0.1"]
    receipt = json.loads(completed.stdout)
    assert receipt["accepted"] == 1 and receipt["duplicates"] == 0

    listing = service.client.get("/api/traces", params={"agent": agent}).raise_for_status().json()
    (row,) = listing["items"]
    trace = service.client.get(f"/api/traces/{row['id']}").raise_for_status().json()
    assert trace["agent"] == agent and trace["version"] == version and trace["mode"] == "simulated"
    assert trace["conversation"] == trace["session"]
    assert all(trace[field] is None for field in ("input_tokens", "output_tokens", "cost_usd"))

    found = order == "SP-100"
    if found:
        answer = "Your shipment is in transit. The delivery date is unconfirmed."
        expected_output = {"ok": True, "status": "in transit", "eta": None}
    else:
        answer = "I could not find your order."
        expected_output = {"ok": False, "error": "missing or unknown order"}
    assert receipt["answer"] == answer
    assert trace["messages"] == [
        {"role": "user", "content": f"Where is order {order}?"},
        {"role": "assistant", "content": answer},
    ]
    (root,) = [s for s in trace["spans"] if s["parent"] is None]
    (tool,) = [s for s in trace["spans"] if s["kind"] == "tool"]
    assert root["kind"] == "agent" and root["duration_ms"] == trace["duration_ms"] > 0
    assert tool["name"] == "shipment_status" and tool["input"] == {"order": order}
    assert tool["output"] == expected_output
    assert tool["status"] == ("ok" if found else "error")
    assert 0 <= tool["offset_ms"] <= trace["duration_ms"] and tool["duration_ms"] >= 0
    errors = [f["span"] for f in trace["findings"] if f["category"] == "tool_error"]
    assert errors == ([] if found else [tool["id"]])

    if module == "langgraph_agent":
        (node,) = [s for s in trace["spans"] if s["name"] == "check_shipment"]
        assert node["parent"] == root["id"] and tool["parent"] == node["id"]
    else:
        generations = [s for s in trace["spans"] if s["kind"] == "llm"]
        assert len(generations) == 2 and all(s["parent"] == root["id"] for s in generations)
        assert tool["parent"] == root["id"]
